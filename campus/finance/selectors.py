"""Campus Finance queries (TR-ARC-02). Every result is a frozen dataclass, never a model (R1).
Money is integer paise (TR-DAT-02)."""

import uuid
from dataclasses import dataclass
from datetime import date, datetime

from django.db.models import F, Func, Max, Q, Sum, TextField, Value

from campus.core import clock
from campus.core.models import Approval, ApprovalStatus, Organization
from campus.core.pagination import paginate
from campus.core.tenancy import current_org_id
from campus.finance import domain
from campus.finance.models import (
    BankAccount,
    FeePlan,
    FeeStructure,
    MatchSuggestion,
    Payment,
    PaymentAllocation,
    Receipt,
    Refund,
    StatementImport,
)


@dataclass(frozen=True)
class InstalmentView:
    instalment_id: uuid.UUID
    number: int
    amount_paise: int
    due_date: date
    amount_due_paise: int  # REQ-FIN-13: what is still due
    status: str


@dataclass(frozen=True)
class FeePlanView:
    fee_plan_id: uuid.UUID
    application_id: uuid.UUID
    application_no: str
    student_id: uuid.UUID | None
    total_paise: int
    scholarship_paise: int
    payable_paise: int
    deposit_paise: int
    instalments: tuple[InstalmentView, ...]


def _plan_view(plan: FeePlan) -> FeePlanView:
    allocated = dict(
        PaymentAllocation.objects.filter(fee_plan=plan)
        .values("instalment_id")
        .annotate(total=Sum("amount_paise"))
        .values_list("instalment_id", "total")
    )
    return FeePlanView(
        fee_plan_id=plan.id,
        application_id=plan.application_id,
        application_no=plan.application_no,
        student_id=plan.student_id,
        total_paise=plan.total_paise,
        scholarship_paise=plan.scholarship_paise,
        payable_paise=plan.payable_paise,
        deposit_paise=plan.deposit_paise,
        instalments=tuple(
            InstalmentView(
                instalment_id=i.id,
                number=i.number,
                amount_paise=i.amount_paise,
                due_date=i.due_date,
                amount_due_paise=i.amount_paise - allocated.get(i.id, 0),
                status=i.status,
            )
            for i in plan.instalments.order_by("number")
        ),
    )


def fee_plan_for_application(application_id: uuid.UUID) -> FeePlanView | None:
    """Call 2 (note 001): the application's fee plan, which the offer response shows (D-05)."""
    plan = FeePlan.objects.filter(application_id=application_id).first()
    return None if plan is None else _plan_view(plan)


def _balance_credit_deposit_held(
    view: FeePlanView, rows: list[PaymentAllocation], deposit_paise: int
) -> tuple[int, int, int]:
    """REQ-FIN-13, REQ-FIN-12 (L51), REQ-FIN-03 (L19): what is still due on the instalments,
    the credit kept on the plan and the deposit held. `rows` are all the plan's allocation
    rows. The ledger and the fee-plan read both use this, so they cannot disagree."""
    first = next((i for i in view.instalments if i.number == 1), None)
    allocated_to_first = 0 if first is None else first.amount_paise - first.amount_due_paise
    return (
        sum(i.amount_due_paise for i in view.instalments),
        sum(row.amount_paise for row in rows if row.instalment_id is None),
        domain.deposit_from_instalment_1_paise(allocated_to_first, deposit_paise),
    )


@dataclass(frozen=True)
class FeePlanSummaryView:
    """Note 013 S3-1, L-1: one fee plan in the search list."""

    fee_plan_id: uuid.UUID
    application_id: uuid.UUID
    application_no: str
    student_id: uuid.UUID | None  # None before enrolment
    student_no: str  # empty before enrolment
    payer_names: tuple[str, ...]  # the applicant first, then the guardians (D-01)
    payable_paise: int
    balance_paise: int  # REQ-FIN-13


def fee_plans_page(
    *, q: str, page_size: int, cursor: str | None
) -> tuple[list[FeePlanSummaryView], str | None]:
    """Note 013 S3-1, L-1 (REQ-FIN-06 references): plans whose application number, student
    number or a payer name contains `q`, ignoring case; an empty `q` lists all (K-44 R52).
    The names are joined by a line break, so a search never runs across two names. `icontains`
    escapes % and _, so they match literally."""
    rows = FeePlan.objects.annotate(
        names=Func(
            F("payer_names"), Value("\n"), function="array_to_string", output_field=TextField()
        )
    )
    if q:
        rows = rows.filter(
            Q(application_no__icontains=q) | Q(student_no__icontains=q) | Q(names__icontains=q)
        )
    page = paginate(rows, page_size=page_size, cursor=cursor)
    items = []
    for plan in page.items:
        view = _plan_view(plan)
        items.append(
            FeePlanSummaryView(
                fee_plan_id=plan.id,
                application_id=plan.application_id,
                application_no=plan.application_no,
                student_id=plan.student_id,
                student_no=plan.student_no,
                payer_names=tuple(plan.payer_names),
                payable_paise=plan.payable_paise,
                balance_paise=sum(i.amount_due_paise for i in view.instalments),
            )
        )
    return items, page.next_cursor


@dataclass(frozen=True)
class FeePlanDetailView:
    """Note 013 S3-2, L-2: a fee plan by id, before or after enrolment; no payment lines (the
    ledger holds those after enrolment). Money in paise."""

    plan: FeePlanView
    student_no: str  # empty before enrolment
    payer_names: tuple[str, ...]  # the applicant first, then the guardians (D-01)
    balance_paise: int  # REQ-FIN-13
    credit_paise: int  # REQ-FIN-12, L51
    deposit_held_paise: int  # REQ-FIN-03, L19


def fee_plan_by_id(fee_plan_id: uuid.UUID) -> FeePlanDetailView | None:
    """Note 013 S3-2, L-2. None when there is no such plan here (another organisation too)."""
    plan = FeePlan.objects.filter(pk=fee_plan_id).first()
    if plan is None:
        return None
    view = _plan_view(plan)
    rows = list(PaymentAllocation.objects.filter(fee_plan=plan))
    balance, credit, deposit_held = _balance_credit_deposit_held(view, rows, plan.deposit_paise)
    return FeePlanDetailView(
        plan=view,
        student_no=plan.student_no,
        payer_names=tuple(plan.payer_names),
        balance_paise=balance,
        credit_paise=credit,
        deposit_held_paise=deposit_held,
    )


def _receipt_number(receipt: Receipt | None) -> str | None:
    return None if receipt is None else domain.format_receipt_number(receipt.year, receipt.number)


@dataclass(frozen=True)
class PaymentAllocationView:
    allocation_id: uuid.UUID
    fee_plan_id: uuid.UUID
    application_no: str  # the plan's application (lock L62(d), the eval contract)
    instalment_id: uuid.UUID | None  # None: credit on the plan's student (L51)
    amount_paise: int  # below 0 on a reversal row (REQ-FIN-14)
    receipt_number: str | None  # None on a reversal row
    reversed_by_id: uuid.UUID | None  # the row that reverses this one


@dataclass(frozen=True)
class LedgerPayment:
    payment_id: uuid.UUID
    value_date: date
    amount_paise: int  # the whole payment
    allocated_paise: int  # the part given to this plan, credit included, net of reversals
    status: str  # REQ-FIN-10
    receipt_numbers: tuple[str, ...]
    allocations: tuple[PaymentAllocationView, ...]  # note 013 L-3: this plan's rows only


@dataclass(frozen=True)
class LedgerReceipt:
    number: str  # RCT-<year>-<number> (REQ-FIN-13)
    amount_paise: int  # what the receipt gave to this plan
    issued_at: datetime  # real time of issue (TR-ARC-06: row timestamps)


@dataclass(frozen=True)
class LedgerView:
    """Call 14 (plan Revision 1 §4): what a student, and a consenting guardian through comms,
    may see of the student's fees (REQ-FIN-17). Money in paise."""

    student_id: uuid.UUID
    plan: FeePlanView
    applicant_user_id: uuid.UUID  # the student's own account (D-20), for the OWN check
    payments: tuple[LedgerPayment, ...]
    receipts: tuple[LedgerReceipt, ...]
    balance_paise: int  # REQ-FIN-13: what is still due on the instalments
    credit_paise: int  # REQ-FIN-12, L51: money kept on the student's account
    deposit_held_paise: int  # REQ-FIN-03: the deposit taken from instalment 1 so far (L19)


def ledger_for_student(student_id: uuid.UUID) -> LedgerView | None:
    """Call 14 (note 001): REQ-FIN-17. Comms calls it only after its own link and "fees"
    consent checks (L43); finance's ledger route serves staff, the student and the registrar's
    summary. None when the student has no plan here (another organisation looks the same)."""
    plan = FeePlan.objects.filter(student_id=student_id).first()
    if plan is None:
        return None
    view = _plan_view(plan)
    rows = list(
        PaymentAllocation.objects.filter(fee_plan=plan)
        .select_related("payment", "receipt")
        .order_by("payment__value_date", "created_at")
    )
    by_payment: dict[uuid.UUID, list[PaymentAllocation]] = {}
    by_receipt: dict[uuid.UUID, list[PaymentAllocation]] = {}
    for row in rows:
        by_payment.setdefault(row.payment_id, []).append(row)
        if row.receipt_id is not None:
            by_receipt.setdefault(row.receipt_id, []).append(row)
    payments = tuple(
        LedgerPayment(
            payment_id=payment_id,
            value_date=allocations[0].payment.value_date,
            amount_paise=allocations[0].payment.amount_paise,
            allocated_paise=sum(a.amount_paise for a in allocations),
            status=allocations[0].payment.status,
            receipt_numbers=tuple(
                sorted(
                    {
                        domain.format_receipt_number(a.receipt.year, a.receipt.number)
                        for a in allocations
                        if a.receipt is not None
                    }
                )
            ),
            allocations=tuple(
                PaymentAllocationView(
                    allocation_id=a.id,
                    fee_plan_id=a.fee_plan_id,
                    application_no=plan.application_no,
                    instalment_id=a.instalment_id,
                    amount_paise=a.amount_paise,
                    receipt_number=_receipt_number(a.receipt),
                    reversed_by_id=a.reversed_by_id,
                )
                for a in allocations
            ),
        )
        for payment_id, allocations in by_payment.items()
    )
    receipts = tuple(
        LedgerReceipt(
            number=domain.format_receipt_number(given[0].receipt.year, given[0].receipt.number),
            amount_paise=sum(a.amount_paise for a in given),
            issued_at=given[0].receipt.created_at,
        )
        for given in by_receipt.values()
        if given[0].receipt is not None
    )
    balance, credit, deposit_held = _balance_credit_deposit_held(view, rows, plan.deposit_paise)
    return LedgerView(
        student_id=student_id,
        plan=view,
        applicant_user_id=plan.applicant_user_id,
        payments=payments,
        receipts=receipts,
        balance_paise=balance,
        credit_paise=credit,
        deposit_held_paise=deposit_held,
    )


@dataclass(frozen=True)
class PaymentView:
    payment_id: uuid.UUID
    bank_reference: str
    value_date: date
    amount_paise: int
    narration: str
    payer_name: str
    status: str
    version: int
    note: str
    allocations: tuple[PaymentAllocationView, ...]
    receipt_numbers: tuple[str, ...]
    age_days: int  # D-51, docs/03 §4.2: on the business clock, never below 0
    top_score: int | None  # docs/03 §4.2: the best suggestion's total; None with none
    pending_approval_id: uuid.UUID | None  # note 013 L-5: a reversal waiting for a decision
    pending_kind: str | None  # that approval's kind


def _business_today() -> date:
    """D-51, decision note 003: the business date in the organisation's time zone (TR-DAT-03).
    A copy of the services helper, so queries do not call commands (K-44 R50)."""
    organization_id = current_org_id()
    if organization_id is None:
        raise RuntimeError("Finance reads run inside an organisation transaction.")
    time_zone = Organization.objects.values_list("time_zone", flat=True).get(pk=organization_id)
    return clock.today(time_zone)


# docs/03 §4.2: a payment's top score, the highest total among its suggestions (NULL with none).
TOP_SCORE = Max("suggestions__total")


def _pending_approvals(payment_ids: list[uuid.UUID]) -> dict[uuid.UUID, Approval]:
    """Note 013 L-5: the pending approval about each payment (a reversal, L50(b)), one query."""
    pending = Approval.objects.filter(
        object_type="payment", object_id__in=payment_ids, status=ApprovalStatus.PENDING
    )
    return {approval.object_id: approval for approval in pending}


def _payment_view(payment: Payment, *, today: date, pending: Approval | None) -> PaymentView:
    allocations = payment.allocations.select_related("fee_plan", "receipt").order_by("created_at")
    receipts = Receipt.objects.filter(payment=payment).order_by("year", "number")
    return PaymentView(
        payment_id=payment.id,
        bank_reference=payment.bank_reference,
        value_date=payment.value_date,
        amount_paise=payment.amount_paise,
        narration=payment.narration,
        payer_name=payment.payer_name,
        status=payment.status,
        version=payment.version,
        note=payment.note,
        allocations=tuple(
            PaymentAllocationView(
                allocation_id=a.id,
                fee_plan_id=a.fee_plan_id,
                application_no=a.fee_plan.application_no,
                instalment_id=a.instalment_id,
                amount_paise=a.amount_paise,
                receipt_number=_receipt_number(a.receipt),
                reversed_by_id=a.reversed_by_id,
            )
            for a in allocations
        ),
        receipt_numbers=tuple(domain.format_receipt_number(r.year, r.number) for r in receipts),
        age_days=domain.payment_age_days(payment.value_date, today=today),
        top_score=payment.top_score,  # type: ignore[attr-defined]  # annotated: TOP_SCORE
        pending_approval_id=None if pending is None else pending.id,
        pending_kind=None if pending is None else pending.kind,
    )


def payment(payment_id: uuid.UUID) -> PaymentView | None:
    found = Payment.objects.annotate(top_score=TOP_SCORE).filter(pk=payment_id).first()
    if found is None:
        return None
    pending = _pending_approvals([found.id]).get(found.id)
    return _payment_view(found, today=_business_today(), pending=pending)


def payments_page(
    *,
    status: str | None,
    page_size: int,
    cursor: str | None,
    value_date_from: date | None = None,
    value_date_to: date | None = None,
    amount_min_paise: int | None = None,
    amount_max_paise: int | None = None,
    min_score: int | None = None,
    age_min: int | None = None,
) -> tuple[list[PaymentView], str | None]:
    """REQ-FIN-08, REQ-FIN-10: payments, oldest first, with the filters of note 013 W-11
    (`unmatched` is in_queue and waiting_for_guardian). A payment with no suggestion has no
    top score, so no `min_score` keeps it (K-44 R27)."""
    today = _business_today()
    rows = Payment.objects.annotate(top_score=TOP_SCORE)
    if status == "unmatched":
        rows = rows.filter(status__in=domain.UNMATCHED_STATUSES)
    elif status:
        rows = rows.filter(status=status)
    if value_date_from is not None:
        rows = rows.filter(value_date__gte=value_date_from)
    if value_date_to is not None:
        rows = rows.filter(value_date__lte=value_date_to)
    if amount_min_paise is not None:
        rows = rows.filter(amount_paise__gte=amount_min_paise)
    if amount_max_paise is not None:
        rows = rows.filter(amount_paise__lte=amount_max_paise)
    if min_score is not None:
        rows = rows.filter(top_score__gte=min_score)
    if age_min is not None:
        rows = rows.filter(value_date__lte=domain.value_date_cutoff(today, age_min=age_min))
    page = paginate(rows, page_size=page_size, cursor=cursor)
    pending = _pending_approvals([p.id for p in page.items])
    views = [_payment_view(p, today=today, pending=pending.get(p.id)) for p in page.items]
    return views, page.next_cursor


@dataclass(frozen=True)
class CandidateView:
    rank: int
    fee_plan_id: uuid.UUID
    instalment_id: uuid.UUID
    instalment_number: int
    application_no: str
    payer_name: str  # the applicant's name as given to finance (D-01)
    total: int
    amount_points: int
    reference_points: int
    name_points: int
    date_points: int
    name_similarity: float
    reasons: tuple[str, ...]
    formula_version: str


def candidates(payment_id: uuid.UUID) -> list[CandidateView] | None:
    """REQ-FIN-07, REQ-FIN-08: a payment's candidates, best first, one per fee plan (its
    best-ranked instalment, L49); None if the payment does not exist."""
    if not Payment.objects.filter(pk=payment_id).exists():
        return None
    suggestions = []
    seen_plans = set()
    for s in (
        MatchSuggestion.objects.filter(payment_id=payment_id)
        .select_related("fee_plan", "instalment")
        .order_by("rank")
    ):
        if s.fee_plan_id not in seen_plans:
            seen_plans.add(s.fee_plan_id)
            suggestions.append(s)
    return [
        CandidateView(
            rank=s.rank,
            fee_plan_id=s.fee_plan_id,
            instalment_id=s.instalment_id,
            instalment_number=s.instalment.number,
            application_no=s.fee_plan.application_no,
            payer_name=s.fee_plan.payer_names[0],
            total=s.total,
            amount_points=s.amount_points,
            reference_points=s.reference_points,
            name_points=s.name_points,
            date_points=s.date_points,
            name_similarity=s.name_similarity,
            reasons=tuple(s.reasons),
            formula_version=s.formula_version,
        )
        for s in suggestions
    ]


@dataclass(frozen=True)
class FeeHeadView:
    code: str
    amount_paise: int
    refundable: bool


@dataclass(frozen=True)
class FeeStructureView:
    id: uuid.UUID
    name: str
    heads: tuple[FeeHeadView, ...]  # in the order they were created
    scholarship_code: str
    scholarship_head_code: str
    scholarship_percent: int
    instalment_shares: tuple[int, ...]
    later_due_dates: tuple[date, ...]


def approved_fee_structures(
    programme_id: uuid.UUID, intake_id: uuid.UUID
) -> list[FeeStructureView]:
    """K-16: for config's evaluation loader, which passes the ID on to admissions' approve_offer."""
    return [
        FeeStructureView(
            id=s.id,
            name=s.name,
            heads=tuple(
                FeeHeadView(h.code, h.amount_paise, h.refundable)
                for h in s.heads.order_by("created_at")
            ),
            scholarship_code=s.scholarship_code,
            scholarship_head_code=s.scholarship_head_code,
            scholarship_percent=s.scholarship_percent,
            instalment_shares=tuple(s.instalment_shares),
            later_due_dates=tuple(s.later_due_dates),
        )
        for s in FeeStructure.objects.filter(
            programme_id=programme_id,
            intake_id=intake_id,
            status=domain.FeeStructureStatus.APPROVED,
        ).order_by("created_at")
    ]


def bank_account_id(name: str) -> uuid.UUID | None:
    """K-16: for config's evaluation loader; the name is unique in an organisation."""
    found = BankAccount.objects.filter(name=name).first()
    return None if found is None else found.id


@dataclass(frozen=True)
class RefundRecordView:
    """Note 013 L-4, A-2, A-4: a refund request with its approval (REQ-FIN-15, D-07)."""

    refund_id: uuid.UUID
    fee_plan_id: uuid.UUID
    amount_paise: int
    reason: str
    status: str
    approval_id: uuid.UUID  # decided by the finance head at POST /approvals/{id}/decision
    requested_by: uuid.UUID  # the refund's creator, who may never approve it
    created_at: datetime  # real time (TR-ARC-06: row timestamps)
    student_id: uuid.UUID | None  # the plan's student, None before enrolment (A-4)
    application_no: str


def _refund_views(refunds: list[Refund]) -> list[RefundRecordView]:
    """One query for the approvals of all the refunds (each refund has exactly one)."""
    approvals = dict(
        Approval.objects.filter(
            object_type="refund", object_id__in=[r.id for r in refunds]
        ).values_list("object_id", "id")
    )
    return [
        RefundRecordView(
            refund_id=r.id,
            fee_plan_id=r.fee_plan_id,
            amount_paise=r.amount_paise,
            reason=r.reason,
            status=r.status,
            approval_id=approvals[r.id],
            requested_by=r.created_by,
            created_at=r.created_at,
            student_id=r.fee_plan.student_id,
            application_no=r.fee_plan.application_no,
        )
        for r in refunds
    ]


def refunds_page(
    *, fee_plan_id: uuid.UUID | None, status: str | None, page_size: int, cursor: str | None
) -> tuple[list[RefundRecordView], str | None]:
    """Note 013 L-4: refunds, oldest first, optionally of one plan or one status."""
    rows = Refund.objects.select_related("fee_plan")
    if fee_plan_id is not None:
        rows = rows.filter(fee_plan_id=fee_plan_id)
    if status:
        rows = rows.filter(status=status)
    page = paginate(rows, page_size=page_size, cursor=cursor)
    return _refund_views(page.items), page.next_cursor


def refund(refund_id: uuid.UUID) -> RefundRecordView | None:
    """Note 013 A-2, A-4. None when there is no such refund here (another organisation too)."""
    found = Refund.objects.select_related("fee_plan").filter(pk=refund_id).first()
    return None if found is None else _refund_views([found])[0]


@dataclass(frozen=True)
class StatementImportView:
    """Note 013 S3-5: one accepted statement file (REQ-FIN-04, REQ-FIN-05)."""

    statement_import_id: uuid.UUID
    bank_account_id: uuid.UUID
    created_at: datetime  # real time (TR-ARC-06: row timestamps)
    line_count: int
    duplicate_count: int  # lines whose bank reference was already known (D-16)


def statement_imports_page(
    *, page_size: int, cursor: str | None
) -> tuple[list[StatementImportView], str | None]:
    """Note 013 S3-5: oldest first, through core paging (K-44 R27)."""
    page = paginate(StatementImport.objects.all(), page_size=page_size, cursor=cursor)
    views = [
        StatementImportView(
            statement_import_id=s.id,
            bank_account_id=s.bank_account_id,
            created_at=s.created_at,
            line_count=s.line_count,
            duplicate_count=s.duplicate_count,
        )
        for s in page.items
    ]
    return views, page.next_cursor


@dataclass(frozen=True)
class BankAccountView:
    """Note 013 S3-6: a name only (TR-INT-01)."""

    bank_account_id: uuid.UUID
    name: str


def bank_accounts_page(
    *, page_size: int, cursor: str | None
) -> tuple[list[BankAccountView], str | None]:
    """Note 013 S3-6: the accounts a statement can be uploaded for, oldest first."""
    page = paginate(BankAccount.objects.all(), page_size=page_size, cursor=cursor)
    return [BankAccountView(a.id, a.name) for a in page.items], page.next_cursor


@dataclass(frozen=True)
class ApprovedFeeStructureView:
    """Note 013 W-07, D-49, K-44 R26: an approved structure for the offer form and the
    administration tab; the total of its heads, no heads listed."""

    id: uuid.UUID
    name: str
    programme_id: uuid.UUID
    intake_id: uuid.UUID
    total_paise: int  # the sum of the fee heads (docs/02 §5.1)
    scholarship_code: str
    scholarship_percent: int
    instalment_shares: tuple[int, ...]
    later_due_dates: tuple[date, ...]  # instalment 1 is due on the reply date


def fee_structures_page(
    *,
    programme_id: uuid.UUID | None,
    intake_id: uuid.UUID | None,
    page_size: int,
    cursor: str | None,
) -> tuple[list[ApprovedFeeStructureView], str | None]:
    """Note 013 W-07: approved structures only (REQ-FIN-01, D-22), oldest first."""
    rows = FeeStructure.objects.filter(status=domain.FeeStructureStatus.APPROVED)
    if programme_id is not None:
        rows = rows.filter(programme_id=programme_id)
    if intake_id is not None:
        rows = rows.filter(intake_id=intake_id)
    page = paginate(rows.prefetch_related("heads"), page_size=page_size, cursor=cursor)
    views = [
        ApprovedFeeStructureView(
            id=s.id,
            name=s.name,
            programme_id=s.programme_id,
            intake_id=s.intake_id,
            total_paise=sum(h.amount_paise for h in s.heads.all()),
            scholarship_code=s.scholarship_code,
            scholarship_percent=s.scholarship_percent,
            instalment_shares=tuple(s.instalment_shares),
            later_due_dates=tuple(s.later_due_dates),
        )
        for s in page.items
    ]
    return views, page.next_cursor
