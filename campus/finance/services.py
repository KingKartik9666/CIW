"""Campus Finance commands (TR-ARC-02). Other apps call only this module and `selectors`.

Every command runs inside the caller's organisation transaction (campus.core.tenancy), writes
its audit rows (REQ-GEN-05) and changes a status only through `change_status` with finance's
transition tables (REQ-GEN-06). A command that can refuse with 409 or 422 does its writes in
its own `transaction.atomic()` and records the refusal after that block has rolled back, so a
refusal leaves only its audit row (decision note 005, rule R2).
"""

import csv
import uuid
from collections.abc import Callable, Sequence
from dataclasses import asdict, dataclass
from datetime import date
from typing import Any

from django.db import transaction
from django.db.models import F, Sum
from django.utils import timezone

from campus.core import clock, files
from campus.core.approvals import request_approval
from campus.core.audit import record_audit
from campus.core.corrections import require_correction_reason
from campus.core.errors import ApiError, get_or_404
from campus.core.jobs import enqueue_job
from campus.core.locking import save_with_version
from campus.core.models import ActorType, Approval, ApprovalStatus, Job, Organization
from campus.core.money import format_rupees
from campus.core.outbox import emit
from campus.core.tenancy import current_org_id, system_user_id
from campus.core.transitions import change_status
from campus.finance import domain
from campus.finance.domain import (
    FEE_STRUCTURE_TRANSITIONS,
    INSTALMENT_TRANSITIONS,
    PAYMENT_TRANSITIONS,
    REFUND_TRANSITIONS,
    FeeStructureStatus,
    InstalmentStatus,
    LineStatus,
    PaymentStatus,
    RefundStatus,
)
from campus.finance.events import FirstInstalmentPaid
from campus.finance.models import (
    BankAccount,
    FeeHead,
    FeePlan,
    FeeStructure,
    Instalment,
    MatchSuggestion,
    Payment,
    PaymentAllocation,
    Receipt,
    ReceiptCounter,
    Refund,
    StatementImport,
    StatementLine,
)

# Approval kinds finance registers with core (campus/finance/apps.py).
FEE_STRUCTURE_APPROVAL = "fee_structure"  # D-22: decided by the registrar
REFUND_APPROVAL = "refund"  # REQ-FIN-15: decided by the finance head
REVERSAL_APPROVAL = "reversal"  # REQ-FIN-14, REQ-GEN-04, L50(b): decided by the finance head
REGISTRAR = "registrar"
FINANCE_HEAD = "finance_head"

# L47, TR-ARC-05: the job that writes a checked statement.
IMPORT_STATEMENT_JOB = "finance.import_statement"

# TR-SEC-16: the largest statement file accepted. Project-defined: the same 10 MB limit as
# master-data CSV imports (campus/core/CLAUDE.md); no document gives a number.
STATEMENT_MAX_BYTES = 10 * 1024 * 1024

# TR-SEC-16, L-29 (scan finding F5): the most data lines a statement file may hold, counted
# after the K17 header. Unreadable rows count; blank lines do not (the reader skips them, so
# they make no row and give the import job no work).
STATEMENT_MAX_LINES = 5000

# REQ-FIN-10 as {status: allowed next statuses}, the form campus.core.transitions reads.
_PAYMENT_TRANSITIONS = {str(s): {str(t) for t in nxt} for s, nxt in PAYMENT_TRANSITIONS.items()}


# ---------------------------------------------------------------------------------------------
# Shared helpers
# ---------------------------------------------------------------------------------------------


def _organization_id() -> uuid.UUID:
    organization_id = current_org_id()
    if organization_id is None:
        raise RuntimeError("Finance commands run inside an organisation transaction.")
    return organization_id


def _business_today() -> date:
    """Decision note 003: the business date in the organisation's time zone (TR-DAT-03)."""
    time_zone = Organization.objects.values_list("time_zone", flat=True).get(pk=_organization_id())
    return clock.today(time_zone)


def _audit(
    actor_id: uuid.UUID,
    action: str,
    object_type: str,
    object_id: uuid.UUID | None,
    *,
    changes: dict[str, Any] | None = None,
    reason: str = "",
    actor_type: ActorType = ActorType.PERSON,
) -> None:
    record_audit(
        organization_id=_organization_id(),
        actor_type=actor_type,
        actor_id=actor_id,
        action=action,
        object_type=object_type,
        object_id=object_id,
        changes=changes,
        reason=reason,
    )


def _refusable[T](
    work: Callable[[], T],
    *,
    actor_id: uuid.UUID,
    action: str,
    object_type: str,
    object_id: Any,
    audited: tuple[int, ...] = (409, 422),
) -> T:
    """Rule R2, decision note 005: run `work` in its own savepoint. A refusal whose status is in
    `audited` undoes its writes, then its audit row is written and the refusal raised again."""
    try:
        with transaction.atomic():
            return work()
    except ApiError as refusal:
        if refusal.status in audited:
            _audit(actor_id, action, object_type, object_id, reason=str(refusal))
        raise


def _require_rejection_note(approval: Approval, approved: bool) -> None:
    """D-50 (note 013 W-09): core has stored the decision's note on the approval before it
    calls the handler; a refusal here undoes the decision (decision note 005)."""
    if domain.rejection_note_missing(approved=approved, note=approval.note):
        raise ApiError(
            "REASON_REQUIRED",
            "A reason is needed to reject this request.",
            fields=[{"name": "note", "problem": "required to reject"}],
        )


def _bad_field(name: str, problem: str) -> ApiError:
    return ApiError("MALFORMED_REQUEST", problem, fields=[{"name": name, "problem": problem}])


# ---------------------------------------------------------------------------------------------
# Fee structures: REQ-FIN-01, D-22
# ---------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class FeeHeadInput:
    code: str
    amount_paise: int
    refundable: bool = False


@dataclass(frozen=True)
class ProposedFeeStructure:
    fee_structure_id: uuid.UUID
    approval_id: uuid.UUID


def create_fee_structure(
    *,
    programme_id: uuid.UUID,
    intake_id: uuid.UUID,
    name: str,
    source: str,
    heads: Sequence[FeeHeadInput],
    scholarship_code: str,
    scholarship_head_code: str,
    scholarship_percent: int,
    instalment_shares: Sequence[int],
    later_due_dates: Sequence[date],
    actor_id: uuid.UUID,
) -> ProposedFeeStructure:
    """Call 1b (note 001 addendum), D-22: propose a fee structure; the registrar approves it
    through POST /approvals/{id}/decision. `programme_id` and `intake_id` are trusted IDs
    passed in by the caller (decision note 004); finance cannot read admissions.

    Refuses with 400 MALFORMED_REQUEST naming the argument at fault (TR-API-06)."""
    rule = (
        domain.ScholarshipRule(scholarship_head_code, scholarship_percent)
        if scholarship_code
        else None
    )
    domain_heads = [domain.FeeHead(h.code, h.amount_paise, h.refundable) for h in heads]
    problem = domain.fee_structure_problem(
        domain_heads, rule, instalment_shares, later_due_dates=len(later_due_dates)
    )
    if problem is not None:
        raise _bad_field(*problem)
    organization_id = _organization_id()
    structure = FeeStructure.objects.create(
        organization_id=organization_id,
        programme_id=programme_id,
        intake_id=intake_id,
        name=name,
        source=source,
        scholarship_code=scholarship_code,
        scholarship_head_code=scholarship_head_code if scholarship_code else "",
        scholarship_percent=scholarship_percent if scholarship_code else 0,
        instalment_shares=list(instalment_shares),
        later_due_dates=list(later_due_dates),
        created_by=actor_id,
        updated_by=actor_id,
    )
    FeeHead.objects.bulk_create(
        FeeHead(
            organization_id=organization_id,
            fee_structure=structure,
            code=h.code,
            amount_paise=h.amount_paise,
            refundable=h.refundable,
            created_by=actor_id,
            updated_by=actor_id,
        )
        for h in heads
    )
    approval = request_approval(
        organization_id=organization_id,
        kind=FEE_STRUCTURE_APPROVAL,
        object_type="fee_structure",
        object_id=structure.id,
        approver_role=REGISTRAR,
        requested_by=actor_id,
    )
    _audit(actor_id, "fee_structure_proposed", "fee_structure", structure.id, reason=name)
    return ProposedFeeStructure(structure.id, approval.id)


def on_fee_structure_decision(approval: Approval, approved: bool, decided_by: uuid.UUID) -> None:
    """Approval handler (D-22, REQ-GEN-04): core has checked the registrar role and that the
    decider did not propose it."""
    to_status = FeeStructureStatus.APPROVED if approved else FeeStructureStatus.REJECTED
    extra = {"approved_by": decided_by, "approved_at": timezone.now()} if approved else {}
    change = change_status(
        FeeStructure,
        pk=approval.object_id,
        to_status=to_status,
        allowed=FEE_STRUCTURE_TRANSITIONS,
        user_id=decided_by,
        changes=extra,
    )
    _audit(
        decided_by,
        "status_change",
        "fee_structure",
        approval.object_id,
        changes={"status": [change.from_status, change.to_status]},
    )


# ---------------------------------------------------------------------------------------------
# Fee plans: REQ-FIN-02, REQ-FIN-03, D-05 (decision note 001, calls 1 and 4)
# ---------------------------------------------------------------------------------------------


def create_fee_plan(
    *,
    application_id: uuid.UUID,
    application_no: str,
    programme_id: uuid.UUID,
    intake_id: uuid.UUID,
    fee_structure_id: uuid.UUID,
    scholarship_code: str,
    reply_date: date,
    payer_names: Sequence[str],
    applicant_user_id: uuid.UUID,
    actor_id: uuid.UUID,
) -> uuid.UUID:
    """Call 1 (note 001). Runs inside admissions' offer transaction (TR-CON-01).
    `payer_names[0]` is the applicant, the rest are guardians (D-01, REQ-FIN-07).
    `reply_date` is the reply date in the organisation's time zone: instalment 1 is due then.

    Refusals (L45): 404 NOT_FOUND when the structure is missing or of another organisation
    (TR-API-07); 400 MALFORMED_REQUEST naming `fee_structure_id` when it is not approved or is
    for another programme or intake, or naming `scholarship_code` (REQ-FIN-01). Any of these
    rolls back the caller's offer. Returns the plan ID.
    """
    structure = get_or_404(FeeStructure.objects, pk=fee_structure_id)
    if (
        structure.status != FeeStructureStatus.APPROVED
        or structure.programme_id != programme_id
        or structure.intake_id != intake_id
    ):
        raise _bad_field(
            "fee_structure_id", "not an approved fee structure of this programme and intake"
        )
    if scholarship_code and scholarship_code != structure.scholarship_code:
        raise _bad_field("scholarship_code", "not a scholarship of this fee structure")
    if not payer_names:
        raise _bad_field("payer_names", "the applicant's name is needed")
    heads = [
        domain.FeeHead(h.code, h.amount_paise, h.refundable)
        for h in structure.heads.order_by("code")
    ]
    rule = (
        domain.ScholarshipRule(structure.scholarship_head_code, structure.scholarship_percent)
        if scholarship_code
        else None
    )
    figures = domain.fee_plan(
        heads, rule, structure.instalment_shares, [reply_date, *structure.later_due_dates]
    )
    organization_id = _organization_id()
    plan = FeePlan.objects.create(
        organization_id=organization_id,
        fee_structure=structure,
        application_id=application_id,
        application_no=application_no,
        applicant_user_id=applicant_user_id,
        payer_names=list(payer_names),
        scholarship_code=scholarship_code,
        total_paise=figures.total_paise,
        scholarship_paise=figures.scholarship_paise,
        payable_paise=figures.payable_paise,
        deposit_paise=figures.refundable_paise,
        created_by=actor_id,
        updated_by=actor_id,
    )
    Instalment.objects.bulk_create(
        Instalment(
            organization_id=organization_id,
            fee_plan=plan,
            number=planned.number,
            amount_paise=planned.amount_paise,
            due_date=planned.due_date,
            created_by=actor_id,
            updated_by=actor_id,
        )
        for planned in figures.instalments
    )
    _audit(
        actor_id,
        "fee_plan_created",
        "fee_plan",
        plan.id,
        changes={
            "payable_paise": [None, figures.payable_paise],
            "instalments_paise": [None, [i.amount_paise for i in figures.instalments]],
        },
    )
    return plan.id


def attach_student(
    *, application_id: uuid.UUID, student_id: uuid.UUID, student_no: str, actor_id: uuid.UUID
) -> None:
    """Call 4 (note 001): admissions records the new student on the
    plan inside the enrolment transaction (REQ-GEN-01, REQ-FIN-06). Safe to repeat."""
    plan = FeePlan.objects.select_for_update().filter(application_id=application_id).first()
    if plan is None:
        raise ApiError("NOT_FOUND", "No fee plan for this application.")
    if plan.student_id == student_id and plan.student_no == student_no:
        return
    changes = {
        "student_id": [plan.student_id, student_id],
        "student_no": [plan.student_no, student_no],
    }
    plan.student_id = student_id
    plan.student_no = student_no
    plan.version += 1
    plan.updated_by = actor_id
    plan.save(update_fields=["student_id", "student_no", "version", "updated_by", "updated_at"])
    _audit(actor_id, "fee_plan_student_attached", "fee_plan", plan.id, changes=changes)


# ---------------------------------------------------------------------------------------------
# Bank accounts and statements: REQ-FIN-04, REQ-FIN-05, TR-CON-03, TR-SEC-16, D-16
# ---------------------------------------------------------------------------------------------


def create_bank_account(*, name: str, actor_id: uuid.UUID) -> uuid.UUID:
    """The account statements come from (TR-INT-01: a name only, no bank login)."""
    account = BankAccount.objects.create(
        organization_id=_organization_id(), name=name, created_by=actor_id, updated_by=actor_id
    )
    _audit(actor_id, "bank_account_created", "bank_account", account.id, reason=name)
    return account.id


@dataclass(frozen=True)
class ImportResult:
    statement_import_id: uuid.UUID
    lines: int
    already_known: int  # REQ-FIN-05: lines skipped because their reference is known
    payments: int  # new payments
    matched: int  # matched automatically (REQ-FIN-08)
    in_queue: int


@dataclass(frozen=True)
class CheckedStatement:
    """A statement file that passed every REQ-FIN-04 check in the request (L47)."""

    bank_account_id: uuid.UUID
    opening_balance_paise: int
    closing_balance_paise: int
    rows: tuple[domain.StatementFileRow, ...]


def read_statement_file(content: bytes) -> domain.StatementFile:
    """TR-SEC-16, lock K17: size limit, then the scan interface on the raw bytes, then CSV
    only, then the line cap (L-29). Each refusal is 400 MALFORMED_REQUEST naming `file`."""
    if len(content) > STATEMENT_MAX_BYTES:
        raise _bad_field("file", "the statement file is larger than 10 MB")
    if files.scan_for_malware(content) != files.CLEAN:
        raise _bad_field("file", "the statement file did not pass the scan")
    try:
        text = content.decode("utf-8-sig")  # also accepts a spreadsheet's byte-order mark
    except UnicodeDecodeError:
        raise _bad_field("file", "the statement file is not UTF-8 text") from None
    if "\x00" in text:  # TR-SEC-05: the job's payload (jsonb) cannot hold U+0000
        raise _bad_field("file", "the statement file contains the NUL character")
    try:
        statement = domain.read_statement_csv(text)
    except csv.Error:  # e.g. a cell longer than the csv module's field limit
        raise _bad_field("file", "the statement file is not a readable CSV") from None
    if statement is None:
        header = ",".join(domain.STATEMENT_HEADER)
        raise _bad_field("file", f"the statement file must be a CSV with the header {header}")
    # L-29: counted from the one parse, before any row is checked or scored.
    if len(statement.rows) + len(statement.unreadable) > STATEMENT_MAX_LINES:
        raise _bad_field("file", f"the statement file has more than {STATEMENT_MAX_LINES} lines")
    return statement


def check_statement(
    *,
    bank_account_id: uuid.UUID,
    content: bytes,
    opening_balance_paise: int,
    closing_balance_paise: int,
    actor_id: uuid.UUID,
) -> CheckedStatement:
    """REQ-FIN-04, TR-CON-03, L47: check the whole file in the request, rows before totals.

    Refusals: 404 (bank account), 400 MALFORMED_REQUEST (file), 422 BAD_ROW with the file
    line numbers, 422 TOTAL_MISMATCH with the difference. A refused file (400 or 422) writes
    only its audit row (L47).
    """
    account = get_or_404(BankAccount.objects, pk=bank_account_id)

    def work() -> CheckedStatement:
        statement = read_statement_file(content)
        today = _business_today()  # decision note 003: the value-date check reads the clock
        problems = dict(statement.unreadable)  # file line number -> why (F13)
        for row in statement.rows:
            found = domain.row_problems(row.as_checked_row(), today=today)
            if found:
                problems[row.line_number] = "; ".join(found)
        bad = sorted(problems)
        if bad:
            raise ApiError(
                "BAD_ROW",
                "Malformed rows on lines "
                + ", ".join(str(n) for n in bad)
                + ". Nothing was imported.",
                fields=[{"name": f"line {n}", "problem": problems[n]} for n in bad],
            )
        difference = domain.statement_difference_paise(
            opening_balance_paise,
            (row.credit_paise for row in statement.rows if row.credit_paise is not None),
            (row.debit_paise for row in statement.rows if row.debit_paise is not None),
            closing_balance_paise,
        )
        if difference:
            shown = format_rupees(abs(difference))  # AC-FIN-08: the difference is shown
            raise ApiError(
                "TOTAL_MISMATCH",
                f"The statement does not balance: it differs by {shown}. Nothing was imported.",
            )
        return CheckedStatement(
            account.id, opening_balance_paise, closing_balance_paise, statement.rows
        )

    return _refusable(
        work,
        actor_id=actor_id,
        action="statement_refused",
        object_type="bank_account",
        object_id=account.id,
        audited=(400, 422),  # L47: a refused file writes only its audit row
    )


def queue_statement_import(
    *,
    bank_account_id: uuid.UUID,
    content: bytes,
    opening_balance_paise: int,
    closing_balance_paise: int,
    actor_id: uuid.UUID,
) -> Job:
    """L47, TR-ARC-05: check the file now, then queue the job that writes it, carrying the
    checked rows. The officer reads the report at GET /jobs/{id}."""
    checked = check_statement(
        bank_account_id=bank_account_id,
        content=content,
        opening_balance_paise=opening_balance_paise,
        closing_balance_paise=closing_balance_paise,
        actor_id=actor_id,
    )
    payload = {
        "bank_account_id": str(checked.bank_account_id),
        "opening_balance_paise": checked.opening_balance_paise,
        "closing_balance_paise": checked.closing_balance_paise,
        "rows": [{**asdict(row), "value_date": row.value_date.isoformat()} for row in checked.rows],
    }
    return enqueue_job(
        organization_id=_organization_id(),
        kind=IMPORT_STATEMENT_JOB,
        created_by=actor_id,
        payload=payload,
    )


def run_statement_import(job: Job) -> dict[str, Any]:
    """Job handler for `finance.import_statement` (L47): write the checked statement."""
    payload = job.payload
    checked = CheckedStatement(
        bank_account_id=uuid.UUID(payload["bank_account_id"]),
        opening_balance_paise=payload["opening_balance_paise"],
        closing_balance_paise=payload["closing_balance_paise"],
        rows=tuple(
            domain.StatementFileRow(**{**row, "value_date": date.fromisoformat(row["value_date"])})
            for row in payload["rows"]
        ),
    )
    result = write_statement(checked, actor_id=job.created_by)
    return {**asdict(result), "statement_import_id": str(result.statement_import_id)}


def write_statement(checked: CheckedStatement, *, actor_id: uuid.UUID) -> ImportResult:
    """REQ-FIN-05, TR-CON-03, L48: in one transaction, lock the bank account, write the
    statement and every line (`new` or `duplicate`, D-16) and a payment for each new credit,
    then score each payment and match it automatically only under REQ-FIN-08."""
    account = BankAccount.objects.select_for_update().get(pk=checked.bank_account_id)
    organization_id = _organization_id()
    known = set(
        StatementLine.objects.filter(bank_account=account, status=LineStatus.NEW).values_list(
            "bank_reference", flat=True
        )
    )
    rows = checked.rows
    statuses = domain.classify_statement_lines([r.bank_reference for r in rows], known)
    imported = StatementImport.objects.create(
        organization_id=organization_id,
        bank_account=account,
        opening_balance_paise=checked.opening_balance_paise,
        closing_balance_paise=checked.closing_balance_paise,
        line_count=len(rows),
        duplicate_count=statuses.count(LineStatus.DUPLICATE),
        created_by=actor_id,
        updated_by=actor_id,
    )
    payments = []
    for row, status in zip(rows, statuses, strict=True):
        line = StatementLine.objects.create(
            organization_id=organization_id,
            statement_import=imported,
            bank_account=account,
            line_number=row.line_number,
            value_date=row.value_date,
            narration=row.narration,
            bank_reference=row.bank_reference,
            credit_paise=row.credit_paise,
            debit_paise=row.debit_paise,
            status=status,
            created_by=actor_id,
            updated_by=actor_id,
        )
        if status == LineStatus.NEW and row.credit_paise is not None:
            payments.append(
                Payment.objects.create(
                    organization_id=organization_id,
                    bank_account=account,
                    statement_line=line,
                    bank_reference=row.bank_reference,
                    value_date=row.value_date,
                    amount_paise=row.credit_paise,
                    narration=row.narration,
                    payer_name=domain.payer_name_from_narration(row.narration),
                    created_by=actor_id,
                    updated_by=actor_id,
                )
            )
    _audit(
        actor_id,
        "statement_imported",
        "statement_import",
        imported.id,
        changes={
            "lines": [None, len(rows)],
            "already_known": [None, imported.duplicate_count],
            "payments": [None, len(payments)],
        },
    )
    matched = sum(1 for payment in payments if score_and_route(payment))
    return ImportResult(
        statement_import_id=imported.id,
        lines=len(rows),
        already_known=imported.duplicate_count,
        payments=len(payments),
        matched=matched,
        in_queue=len(payments) - matched,
    )


# ---------------------------------------------------------------------------------------------
# Scoring and the automatic match: REQ-FIN-06, REQ-FIN-07, REQ-FIN-08, D-03, D-18
# ---------------------------------------------------------------------------------------------


def _amount_due(instalment: Instalment) -> int:
    """REQ-FIN-11, lock L29: the amount still due on an instalment."""
    allocated = instalment.allocations.aggregate(total=Sum("amount_paise"))["total"] or 0
    return instalment.amount_paise - allocated


def score_and_route(payment: Payment) -> bool:
    """Score an `imported` payment against every open instalment and store the suggestions
    (REQ-FIN-07). Match it automatically only under REQ-FIN-08; otherwise it goes to the
    queue. Returns True when it was matched.

    Every instalment's score is stored; the rule itself looks at one candidate per fee plan,
    the plan's best instalment (L49).
    """
    open_instalments = list(
        Instalment.objects.filter(status=InstalmentStatus.OPEN)
        .select_related("fee_plan")
        .order_by("due_date", "fee_plan__application_no", "number")
    )
    due = {i.id: _amount_due(i) for i in open_instalments}
    plan_due: dict[uuid.UUID, int] = {}
    for instalment in open_instalments:
        plan_due[instalment.fee_plan_id] = (
            plan_due.get(instalment.fee_plan_id, 0) + due[instalment.id]
        )
    facts = domain.PaymentFacts(
        payment.amount_paise, payment.value_date, payment.narration, payment.payer_name
    )
    scored = []
    for instalment in open_instalments:
        plan = instalment.fee_plan
        score = domain.score_match(
            facts,
            domain.InstalmentFacts(due[instalment.id], instalment.due_date),
            domain.StudentFacts(
                name=plan.payer_names[0],
                application_number=plan.application_no,
                student_number=plan.student_no,
                total_due_paise=plan_due[plan.id],
            ),
            plan.payer_names[1:],
        )
        scored.append((instalment, score))
    ranked = sorted(scored, key=lambda pair: -pair[1].total)  # stable: due date breaks ties
    MatchSuggestion.objects.bulk_create(
        MatchSuggestion(
            organization_id=payment.organization_id,
            payment=payment,
            instalment=instalment,
            fee_plan=instalment.fee_plan,
            rank=rank,
            total=score.total,
            amount_points=score.amount_points,
            reference_points=score.reference_points,
            name_points=score.name_points,
            date_points=score.date_points,
            name_similarity=score.name_similarity,
            reasons=list(score.reasons),
            formula_version=score.version,
            created_by=payment.created_by,
            updated_by=payment.created_by,
        )
        for rank, (instalment, score) in enumerate(ranked, start=1)
    )
    per_plan = domain.best_instalment_per_plan([(i.fee_plan_id, s.total) for i, s in scored])
    chosen = domain.choose_automatic_match([scored[k][1].total for k in per_plan])
    system_user = system_user_id(payment.organization_id)
    if chosen is None:
        _change_payment(payment, PaymentStatus.IN_QUEUE, system_user, actor_type=ActorType.JOB)
        return False
    # REQ-FIN-11: the money goes to the earliest-due open instalment of the matched plan first.
    plan = scored[per_plan[chosen]][0].fee_plan
    plan_instalments = [i for i in open_instalments if i.fee_plan_id == plan.id]
    allocation_plan = domain.allocate_earliest_first(
        payment.amount_paise,
        [domain.InstalmentDue(i.id, i.due_date, due[i.id]) for i in plan_instalments],
    )
    _change_payment(payment, PaymentStatus.MATCHED, system_user, actor_type=ActorType.JOB)
    _allocate(
        payment,
        [(a.instalment_id, a.amount_paise) for a in allocation_plan.allocations],
        credit=[(plan.id, allocation_plan.credit_paise)] if allocation_plan.credit_paise else [],
        note="",
        actor_id=system_user,
        actor_type=ActorType.JOB,
    )
    return True


def _change_payment(
    payment: Payment,
    to_status: PaymentStatus,
    actor_id: uuid.UUID,
    *,
    from_status: PaymentStatus | None = None,
    note: str | None = None,
    seen_version: int | None = None,
    actor_type: ActorType = ActorType.PERSON,
) -> None:
    """REQ-FIN-10, REQ-GEN-06, TR-CON-04: the only way a payment's status changes.

    `from_status` narrows the change to that one REQ-FIN-10 step, for a route that only
    starts from one status (the guardian's reply starts from waiting_for_guardian)."""
    allowed = _PAYMENT_TRANSITIONS
    if from_status is not None:
        allowed = {from_status: _PAYMENT_TRANSITIONS[from_status] & {to_status}}
    change = change_status(
        Payment,
        pk=payment.id,
        to_status=to_status,
        allowed=allowed,
        user_id=actor_id,
        seen_version=seen_version,
        changes={} if note is None else {"note": note},
    )
    payment.status = to_status
    payment.version = change.version
    _audit(
        actor_id,
        "status_change",
        "payment",
        payment.id,
        changes={"status": [change.from_status, change.to_status]},
        reason=note or "",
        actor_type=actor_type,
    )


# ---------------------------------------------------------------------------------------------
# Allocation and receipts: REQ-FIN-11, REQ-FIN-13, TR-CON-02, AC-FIN-04, AC-FIN-06
# ---------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class AllocationLine:
    allocation_id: uuid.UUID
    instalment_id: uuid.UUID | None  # None: kept as credit on the plan's student (L51)
    fee_plan_id: uuid.UUID
    amount_paise: int


@dataclass(frozen=True)
class AllocationResult:
    payment_id: uuid.UUID
    payment_status: str
    receipt_number: str
    allocations: tuple[AllocationLine, ...]
    events: tuple[str, ...]  # note 002: only first_instalment_paid


def allocate_payment(
    *,
    payment_id: uuid.UUID,
    allocations: Sequence[tuple[uuid.UUID, int]],
    credit: Sequence[tuple[uuid.UUID, int]] = (),
    note: str,
    actor_id: uuid.UUID,
) -> AllocationResult:
    """REQ-FIN-09, REQ-FIN-11, REQ-FIN-12, TR-CON-02: the accounts officer allocates a queued
    payment to one or more instalments, of one student or several. `allocations` holds
    (instalment ID, amount in paise) pairs; `credit` holds (fee plan ID, amount in paise) pairs
    kept as credit on that plan's student (L51). Together they add up to the payment.

    Refusals: 400 MALFORMED_REQUEST naming `allocations` (the parts do not add up to the
    payment, REQ-FIN-12), 404, 409 ALREADY_MATCHED (already matched or receipted), 409
    INVALID_TRANSITION (any other status but in_queue), 409 INSTALMENT_PAID, 422 OVER_ALLOCATED.
    A 409 or 422 refusal writes only its audit row (decision note 005).
    """
    amounts = [amount for _, amount in [*allocations, *credit]]
    if not amounts or min(amounts) <= 0:
        raise _bad_field("allocations", "at least one allocation, each above 0")

    def work() -> AllocationResult:
        payment = get_or_404(Payment.objects.select_for_update(), pk=payment_id)
        if payment.status in (PaymentStatus.MATCHED, PaymentStatus.RECEIPTED):
            raise ApiError("ALREADY_MATCHED", "This payment is already matched.")
        if payment.status != PaymentStatus.IN_QUEUE:
            raise ApiError(
                "INVALID_TRANSITION", f"A payment in status {payment.status} cannot be allocated."
            )
        _change_payment(payment, PaymentStatus.MATCHED, actor_id, note=note)
        return _allocate(payment, allocations, credit=credit, note=note, actor_id=actor_id)

    return _refusable(
        work,
        actor_id=actor_id,
        action="allocation_refused",
        object_type="payment",
        object_id=payment_id,
    )


def _allocate(
    payment: Payment,
    allocations: Sequence[tuple[uuid.UUID, int]],
    *,
    credit: Sequence[tuple[uuid.UUID, int]],
    note: str,
    actor_id: uuid.UUID,
    actor_type: ActorType = ActorType.PERSON,
) -> AllocationResult:
    """TR-CON-02: lock the instalments, recheck what is still due, write the allocations, the
    credit, the receipt and the event, and receipt the payment. Runs with the payment already
    `matched` and locked, inside the caller's savepoint."""
    ids = sorted({instalment_id for instalment_id, _ in allocations})
    locked = {
        i.id: i for i in Instalment.objects.select_for_update().filter(pk__in=ids).order_by("id")
    }
    credit_plans = {plan.id: plan for plan in FeePlan.objects.filter(pk__in=[p for p, _ in credit])}
    if len(locked) != len(ids) or len(credit_plans) != len({p for p, _ in credit}):
        raise ApiError("NOT_FOUND", "Not found.")
    if any(i.status == InstalmentStatus.PAID for i in locked.values()):
        raise ApiError("INSTALMENT_PAID", "An instalment in this allocation is already paid.")
    due = {i.id: _amount_due(i) for i in locked.values()}
    refusal = domain.check_allocations(
        payment.amount_paise,
        [domain.Allocation(instalment_id, amount) for instalment_id, amount in allocations],
        due,
        credit_paise=sum(amount for _, amount in credit),
    )
    if refusal == domain.OVER_ALLOCATED:
        raise ApiError(
            "OVER_ALLOCATED",
            "The allocations exceed the payment or the amount still due on an instalment.",
        )
    parts = [amount for _, amount in [*allocations, *credit]]
    if not domain.split_adds_up(payment.amount_paise, parts):  # REQ-FIN-12
        shown = format_rupees(payment.amount_paise)
        raise _bad_field("allocations", f"the parts must add up to the payment, {shown}")

    receipt = _issue_receipt(payment, actor_id)
    lines = []
    for instalment_id, amount in allocations:
        instalment = locked[instalment_id]
        row = _allocation_row(payment, instalment.fee_plan_id, instalment, receipt, amount, note)
        lines.append(row)
        due[instalment_id] -= amount
    for fee_plan_id, amount in credit:  # REQ-FIN-12, L51: credit is a row with no instalment
        lines.append(_allocation_row(payment, fee_plan_id, None, receipt, amount, note))
    events = []
    for instalment in locked.values():
        if due[instalment.id] == 0:
            change_status(
                Instalment,
                pk=instalment.id,
                to_status=InstalmentStatus.PAID,
                allowed=INSTALMENT_TRANSITIONS,
                user_id=actor_id,
            )
            _audit(
                actor_id,
                "status_change",
                "instalment",
                instalment.id,
                changes={"status": [InstalmentStatus.OPEN, InstalmentStatus.PAID]},
                actor_type=actor_type,
            )
            if instalment.number == 1:  # REQ-FIN-13, REQ-ADM-17
                plan = instalment.fee_plan
                emit(
                    FirstInstalmentPaid(
                        application_id=plan.application_id,
                        fee_plan_id=plan.id,
                        instalment_id=instalment.id,
                        paid_at=clock.now(),
                    )
                )
                events.append(FirstInstalmentPaid.EVENT_TYPE)
    _audit(
        actor_id,
        "payment_allocated",
        "payment",
        payment.id,
        changes={"allocations_paise": [None, [line.amount_paise for line in lines]]},
        reason=note,
        actor_type=actor_type,
    )
    _change_payment(payment, PaymentStatus.RECEIPTED, actor_id, actor_type=actor_type)
    return AllocationResult(
        payment_id=payment.id,
        payment_status=payment.status,
        receipt_number=domain.format_receipt_number(receipt.year, receipt.number),
        allocations=tuple(lines),
        events=tuple(events),
    )


def _allocation_row(
    payment: Payment,
    fee_plan_id: uuid.UUID,
    instalment: Instalment | None,
    receipt: Receipt,
    amount: int,
    note: str,
) -> AllocationLine:
    """One allocation row, written by the receipt's issuer (the officer or the system user)."""
    row = PaymentAllocation.objects.create(
        organization_id=payment.organization_id,
        payment=payment,
        fee_plan_id=fee_plan_id,
        instalment=instalment,
        receipt=receipt,
        amount_paise=amount,
        note=note,
        formula_version=domain.MATCH_FORMULA_VERSION,
        created_by=receipt.created_by,
        updated_by=receipt.created_by,
    )
    return AllocationLine(row.id, row.instalment_id, fee_plan_id, amount)


def _issue_receipt(payment: Payment, actor_id: uuid.UUID) -> Receipt:
    """REQ-FIN-13, TR-DAT-04: the next number of the business year, under a row lock.

    The year's counter is made on first use with INSERT ... ON CONFLICT DO NOTHING, so two
    first receipts of a year at the same moment both find it (TR-CON-02)."""
    year = _business_today().year
    ReceiptCounter.objects.bulk_create(
        [
            ReceiptCounter(
                organization_id=payment.organization_id,
                year=year,
                created_by=actor_id,
                updated_by=actor_id,
            )
        ],
        ignore_conflicts=True,
    )
    counter = ReceiptCounter.objects.select_for_update().get(year=year)
    counter.last_number += 1
    counter.version += 1
    counter.updated_by = actor_id
    counter.save(update_fields=["last_number", "version", "updated_by", "updated_at"])
    return Receipt.objects.create(
        organization_id=payment.organization_id,
        payment=payment,
        year=year,
        number=counter.last_number,
        created_by=actor_id,
        updated_by=actor_id,
    )


# ---------------------------------------------------------------------------------------------
# Queue decisions without money: REQ-FIN-09, D-13
# ---------------------------------------------------------------------------------------------


def mark_not_a_fee(
    *, payment_id: uuid.UUID, note: str, seen_version: int | None, actor_id: uuid.UUID
) -> None:
    """REQ-FIN-09: in_queue -> not_a_fee, with the officer's note. `seen_version` is the
    If-Match version when the client sent one (L53)."""
    _queue_decision(
        payment_id, PaymentStatus.IN_QUEUE, PaymentStatus.NOT_A_FEE, note, seen_version, actor_id
    )


def ask_guardian(
    *, payment_id: uuid.UUID, note: str, seen_version: int | None, actor_id: uuid.UUID
) -> None:
    """REQ-FIN-09, D-13: in_queue -> waiting_for_guardian. A status change only: the officer
    contacts the guardian outside the app; finance sends nothing."""
    _queue_decision(
        payment_id,
        PaymentStatus.IN_QUEUE,
        PaymentStatus.WAITING_FOR_GUARDIAN,
        note,
        seen_version,
        actor_id,
    )


def note_guardian_reply(
    *, payment_id: uuid.UUID, note: str, seen_version: int | None, actor_id: uuid.UUID
) -> None:
    """REQ-FIN-09, L50(a): the officer notes the guardian's reply; waiting_for_guardian ->
    in_queue, so the payment can be matched."""
    _queue_decision(
        payment_id,
        PaymentStatus.WAITING_FOR_GUARDIAN,
        PaymentStatus.IN_QUEUE,
        note,
        seen_version,
        actor_id,
    )


def _queue_decision(
    payment_id: uuid.UUID,
    from_status: PaymentStatus,
    to_status: PaymentStatus,
    note: str,
    seen_version: int | None,
    actor_id: uuid.UUID,
) -> None:
    payment = get_or_404(Payment.objects, pk=payment_id)
    _refusable(
        lambda: _change_payment(
            payment,
            to_status,
            actor_id,
            from_status=from_status,
            note=note,
            seen_version=seen_version,
        ),
        actor_id=actor_id,
        action="status_change_refused",
        object_type="payment",
        object_id=payment_id,
    )


# ---------------------------------------------------------------------------------------------
# Reversals: REQ-FIN-14, REQ-FIN-10, L50(b), (c), D-07
# ---------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class ReversalRequest:
    payment_id: uuid.UUID
    allocation_id: uuid.UUID
    approval_id: uuid.UUID  # decided at POST /approvals/{id}/decision by the finance head


def request_reversal(
    *, allocation_id: uuid.UUID, reason: str, seen_version: int | None, actor_id: uuid.UUID
) -> ReversalRequest:
    """REQ-FIN-14, L50(b), (c): the accounts officer asks to reverse the payment of this
    allocation (a wrong match, or a returned cheque). The finance head decides it. The reason
    is stored as the payment's note (L51); `seen_version` is the payment's If-Match version.

    Refusals: 404; 422 REASON_REQUIRED (a receipted payment is approved, REQ-GEN-07); 409
    INVALID_TRANSITION when the payment is not receipted, the row is a reversal or already
    reversed, or a reversal is already pending (checked before `request_approval`, L50); 409
    VERSION_CHANGED. A 409 refusal writes only its audit row (decision note 005).
    """
    allocation = get_or_404(PaymentAllocation.objects, pk=allocation_id)
    reason = require_correction_reason(approved=True, reason=reason)

    def work() -> ReversalRequest:
        payment = Payment.objects.select_for_update().get(pk=allocation.payment_id)
        row = PaymentAllocation.objects.select_for_update().get(pk=allocation_id)
        pending = Approval.objects.filter(
            kind=REVERSAL_APPROVAL, object_id=payment.id, status=ApprovalStatus.PENDING
        ).exists()
        if (
            payment.status != PaymentStatus.RECEIPTED
            or row.amount_paise < 0
            or row.reversed_by_id is not None
            or pending
        ):
            raise ApiError(
                "INVALID_TRANSITION",
                "Only an allocation of a receipted payment with no reversal pending can be "
                "reversed.",
            )
        saved = save_with_version(
            Payment,
            pk=payment.id,
            seen_version=payment.version if seen_version is None else seen_version,
            changes={"note": reason},
            user_id=actor_id,
        )
        approval = request_approval(
            organization_id=payment.organization_id,
            kind=REVERSAL_APPROVAL,
            object_type="payment",
            object_id=payment.id,
            approver_role=FINANCE_HEAD,
            requested_by=actor_id,
        )
        _audit(actor_id, "reversal_requested", "payment", payment.id, changes=saved.changes)
        return ReversalRequest(payment.id, row.id, approval.id)

    return _refusable(
        work,
        actor_id=actor_id,
        action="reversal_refused",
        object_type="payment",
        object_id=allocation.payment_id,
    )


def on_reversal_decision(approval: Approval, approved: bool, decided_by: uuid.UUID) -> None:
    """Approval handler (REQ-FIN-14, L50(b), REQ-GEN-04). Core has checked the finance head's
    role and that the decider did not request it; a rejection changes nothing here.

    An approval moves the payment receipted -> reversed, writes a negative row for each of its
    allocations (the reversed row points to it, so both stay visible), reopens each instalment
    that has money due again and puts the payment back in the queue. That queue entry, with
    its audit rows, is how the accounts officer is told; nothing goes to the student (L50(c)).
    The deposit follows from what is left on instalment 1 (L19)."""
    _require_rejection_note(approval, approved)
    if not approved:
        return
    payment = Payment.objects.select_for_update().get(pk=approval.object_id)
    _change_payment(payment, PaymentStatus.REVERSED, decided_by, note=payment.note)
    rows = list(
        PaymentAllocation.objects.select_for_update()
        .filter(payment=payment, amount_paise__gt=0, reversed_by__isnull=True)
        .order_by("id")
    )
    instalment_ids = sorted({row.instalment_id for row in rows if row.instalment_id})
    instalments = list(
        Instalment.objects.select_for_update().filter(pk__in=instalment_ids).order_by("id")
    )
    for row in rows:
        reversal = PaymentAllocation.objects.create(
            organization_id=payment.organization_id,
            payment=payment,
            fee_plan_id=row.fee_plan_id,
            instalment_id=row.instalment_id,
            receipt=None,
            amount_paise=-row.amount_paise,
            note=payment.note,
            formula_version=row.formula_version,
            created_by=decided_by,
            updated_by=decided_by,
        )
        PaymentAllocation.objects.filter(pk=row.pk).update(
            reversed_by=reversal,
            version=F("version") + 1,
            updated_by=decided_by,
            updated_at=timezone.now(),
        )
    for instalment in instalments:
        if instalment.status == InstalmentStatus.PAID and _amount_due(instalment) > 0:
            change_status(
                Instalment,
                pk=instalment.id,
                to_status=InstalmentStatus.OPEN,
                allowed=INSTALMENT_TRANSITIONS,
                user_id=decided_by,
            )
            _audit(
                decided_by,
                "status_change",
                "instalment",
                instalment.id,
                changes={"status": [InstalmentStatus.PAID, InstalmentStatus.OPEN]},
            )
    _audit(
        decided_by,
        "payment_reversed",
        "payment",
        payment.id,
        changes={"allocations_paise": [None, [-row.amount_paise for row in rows]]},
        reason=payment.note,
    )
    _change_payment(payment, PaymentStatus.IN_QUEUE, decided_by, note=payment.note)


# ---------------------------------------------------------------------------------------------
# Refunds: REQ-FIN-15, D-17 (the request and its approval only), D-07
# ---------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class RefundView:
    refund_id: uuid.UUID
    fee_plan_id: uuid.UUID
    amount_paise: int
    reason: str
    status: str
    approval_id: uuid.UUID


def request_refund(
    *, fee_plan_id: uuid.UUID, amount_paise: int, reason: str, actor_id: uuid.UUID
) -> RefundView:
    """REQ-FIN-15: the accounts officer requests a refund; the finance head decides it through
    POST /approvals/{id}/decision (D-07)."""
    plan = get_or_404(FeePlan.objects, pk=fee_plan_id)
    refund = Refund.objects.create(
        organization_id=plan.organization_id,
        fee_plan=plan,
        amount_paise=amount_paise,
        reason=reason,
        created_by=actor_id,
        updated_by=actor_id,
    )
    approval = request_approval(
        organization_id=plan.organization_id,
        kind=REFUND_APPROVAL,
        object_type="refund",
        object_id=refund.id,
        approver_role=FINANCE_HEAD,
        requested_by=actor_id,
    )
    _audit(
        actor_id,
        "refund_requested",
        "refund",
        refund.id,
        changes={"amount_paise": [None, amount_paise]},
        reason=reason,
    )
    return RefundView(refund.id, plan.id, amount_paise, reason, RefundStatus.REQUESTED, approval.id)


def on_refund_decision(approval: Approval, approved: bool, decided_by: uuid.UUID) -> None:
    """Approval handler (REQ-FIN-15, REQ-GEN-04). Core has already refused a decision by the
    requester; this checks the refund's creator again, and the database check
    `refund_approver_not_creator` is the last barrier."""
    _require_rejection_note(approval, approved)
    refund = Refund.objects.select_for_update().get(pk=approval.object_id)
    if not domain.refund_approval_allowed(created_by=refund.created_by, approver=decided_by):
        raise ApiError("FORBIDDEN", "The person who created a refund cannot decide it.")
    to_status = RefundStatus.APPROVED if approved else RefundStatus.REJECTED
    change = change_status(
        Refund,
        pk=refund.id,
        to_status=to_status,
        allowed=REFUND_TRANSITIONS,
        user_id=decided_by,
        changes={"approved_by": decided_by} if approved else {},
    )
    _audit(
        decided_by,
        "status_change",
        "refund",
        refund.id,
        changes={"status": [change.from_status, change.to_status]},
    )
