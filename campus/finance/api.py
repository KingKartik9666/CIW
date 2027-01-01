"""Finance endpoints (docs/03 §5.2, row "Finance"). Mounted once in campus/config/api.py.

Every endpoint declares its permission (TR-SEC-03). Money crosses the API as decimal rupees
with "currency": "INR" and is integer paise inside (TR-DAT-02), converted only by core's
money helper (L46). Errors use the shared body
(TR-API-06) with the docs/03 §5.1 codes.
"""

import uuid
from datetime import date, datetime
from decimal import Decimal
from typing import Literal

from django.http import Http404, HttpRequest
from ninja import Field, File, Form, Query, Router, Schema, Status, UploadedFile
from pydantic import ConfigDict

from campus.accounts.permissions import (
    Capability,
    Permission,
    Scope,
    check_object_access,
    scopes_for,
    signed_in_user,
)
from campus.core.errors import ApiError, ErrorOut
from campus.core.idempotency import run_once
from campus.core.jobs import JobAcceptedOut, accepted
from campus.core.locking import IF_MATCH_HEADER, read_if_match
from campus.core.money import paise, rupees
from campus.core.pagination import PageParams, check_filters
from campus.finance import selectors, services
from campus.finance.domain import PaymentStatus, RefundStatus

router = Router(tags=["finance"])

Currency = Literal["INR"]

STUDENT_ROLE = "student"  # docs/02 §3: the account's role from enrolment on (D-20)


RupeeAmount = Field(gt=0, max_digits=12, decimal_places=2)


def _staff_only(request: HttpRequest, object_type: str, object_id: uuid.UUID | None) -> None:
    """docs/02 §3 row 5: the payment list and queue are for finance staff (scope ALL). The
    registrar's "view summary" (D-32, L43) is the ledger summary on GET /students/{id}/ledger
    and holds no payment lines, so here the registrar is refused like every scope other than
    ALL (L43; deny by default, TR-SEC-04)."""
    check_object_access(
        signed_in_user(request),
        Capability.FINANCE_VIEW,
        {},
        object_type=object_type,
        object_id=object_id,
    )


# --- Bank statements -------------------------------------------------------------------------


class StatementIn(Schema):
    """The form fields sent with the file (REQ-FIN-04: the balances come with the file)."""

    bank_account_id: uuid.UUID
    opening_balance: Decimal = Field(max_digits=14, decimal_places=2)
    closing_balance: Decimal = Field(max_digits=14, decimal_places=2)


@router.post(
    "/bank-statements",
    auth=Permission(Capability.BANK_STATEMENTS_IMPORT),
    summary="Import a bank statement: checked now, written by a job (REQ-FIN-04, REQ-FIN-05, L47)",
    description="Multipart: `file` (the K17 CSV, at most 10 MB and at most 5,000 lines after "
    "its header, L-29; scanned before it is read, TR-SEC-16; a larger or longer file is 400 "
    "MALFORMED_REQUEST naming `file`) and the opening and closing balances. Malformed rows "
    "(422 BAD_ROW, with the file line numbers) and a balance that does not add up (422 "
    "TOTAL_MISMATCH, with the difference) are refused here and nothing is queued. Otherwise "
    "202 with `job_id`; GET "
    "/jobs/{id} gives the report: lines, already known, payments, matched, in queue.",
    response={
        202: JobAcceptedOut,
        400: ErrorOut,
        401: ErrorOut,
        403: ErrorOut,
        404: ErrorOut,
        422: ErrorOut,
    },
)
def import_bank_statement(request: HttpRequest, file: File[UploadedFile], form: Form[StatementIn]):
    job = services.queue_statement_import(
        bank_account_id=form.bank_account_id,
        # TR-SEC-16: one byte past the limit is enough for the size check to refuse a larger
        # file, so a large upload is never read whole (F4).
        content=file.read(services.STATEMENT_MAX_BYTES + 1),
        opening_balance_paise=paise(form.opening_balance),
        closing_balance_paise=paise(form.closing_balance),
        actor_id=signed_in_user(request).id,
    )
    return accepted(job)


class StatementImportOut(Schema):
    id: uuid.UUID
    bank_account_id: uuid.UUID
    created_at: datetime  # real time, not story time (TR-ARC-06)
    line_count: int
    duplicate_count: int  # lines whose bank reference was already known (REQ-FIN-05, D-16)


class StatementImportPageOut(Schema):
    items: list[StatementImportOut]
    next_cursor: str | None


@router.get(
    "/bank-statements",
    auth=Permission(Capability.FINANCE_VIEW),
    summary="List the accepted statement imports with their counts (REQ-FIN-04, REQ-FIN-05)",
    description="Read-only addition S3-5 of note 013: for finance staff (L43). Oldest first "
    "(core paging); `created_at` is real time, not story time (TR-ARC-06). The number of new "
    "payments is not stored and not given.",
    response={200: StatementImportPageOut, 400: ErrorOut, 401: ErrorOut, 403: ErrorOut},
)
def list_statement_imports(request: HttpRequest, page: Query[PageParams]) -> StatementImportPageOut:
    check_filters(request, allowed=[])  # TR-API-02
    _staff_only(request, "statement_import", None)
    items, next_cursor = selectors.statement_imports_page(
        page_size=page.page_size, cursor=page.cursor
    )
    return StatementImportPageOut(
        items=[
            StatementImportOut(
                id=v.statement_import_id,
                bank_account_id=v.bank_account_id,
                created_at=v.created_at,
                line_count=v.line_count,
                duplicate_count=v.duplicate_count,
            )
            for v in items
        ],
        next_cursor=next_cursor,
    )


class BankAccountOut(Schema):
    id: uuid.UUID
    name: str  # a name only: no bank login or password (TR-INT-01)


class BankAccountPageOut(Schema):
    items: list[BankAccountOut]
    next_cursor: str | None


@router.get(
    "/bank-accounts",
    auth=Permission(Capability.FINANCE_VIEW),
    summary="List the bank accounts a statement can be imported for (REQ-FIN-04, TR-INT-01)",
    description="Read-only addition S3-6 of note 013: for finance staff (L43). Oldest first.",
    response={200: BankAccountPageOut, 400: ErrorOut, 401: ErrorOut, 403: ErrorOut},
)
def list_bank_accounts(request: HttpRequest, page: Query[PageParams]) -> BankAccountPageOut:
    check_filters(request, allowed=[])  # TR-API-02
    _staff_only(request, "bank_account", None)
    items, next_cursor = selectors.bank_accounts_page(page_size=page.page_size, cursor=page.cursor)
    return BankAccountPageOut(
        items=[BankAccountOut(id=v.bank_account_id, name=v.name) for v in items],
        next_cursor=next_cursor,
    )


# --- Payments and the exception queue ------------------------------------------------------


class PaymentAllocationOut(Schema):
    id: uuid.UUID
    fee_plan_id: uuid.UUID
    application_no: str
    instalment_id: uuid.UUID | None  # null: kept as credit on the student's account (L51)
    amount: Decimal  # below 0 on a reversal row (REQ-FIN-14)
    currency: Currency = "INR"
    receipt_number: str | None
    reversed_by: uuid.UUID | None  # the row that reverses this one


class PaymentOut(Schema):
    id: uuid.UUID
    bank_reference: str
    value_date: date
    amount: Decimal
    currency: Currency = "INR"
    narration: str
    payer_name: str
    status: str
    version: int  # TR-API-03: send it back in If-Match
    note: str
    allocations: list[PaymentAllocationOut]
    receipt_numbers: list[str]
    age_days: int  # D-51: days since the value date on the business clock, never below 0
    top_score: int | None  # docs/03 §4.2: the best candidate's total; null with none
    pending_approval_id: uuid.UUID | None  # note 013 L-5: a reversal waiting for a decision
    pending_kind: str | None


def _payment_out(view: selectors.PaymentView) -> PaymentOut:
    return PaymentOut(
        id=view.payment_id,
        bank_reference=view.bank_reference,
        value_date=view.value_date,
        amount=rupees(view.amount_paise),
        narration=view.narration,
        payer_name=view.payer_name,
        status=view.status,
        version=view.version,
        note=view.note,
        allocations=[
            PaymentAllocationOut(
                id=a.allocation_id,
                fee_plan_id=a.fee_plan_id,
                application_no=a.application_no,
                instalment_id=a.instalment_id,
                amount=rupees(a.amount_paise),
                receipt_number=a.receipt_number,
                reversed_by=a.reversed_by_id,
            )
            for a in view.allocations
        ],
        receipt_numbers=list(view.receipt_numbers),
        age_days=view.age_days,
        top_score=view.top_score,
        pending_approval_id=view.pending_approval_id,
        pending_kind=view.pending_kind,
    )


class PaymentPageOut(Schema):
    items: list[PaymentOut]
    next_cursor: str | None


# K-44 R48: a filter amount is decimal rupees (R9) of at least 0 with two places at most.
FilterAmount = Field(None, ge=0, max_digits=12, decimal_places=2)


class PaymentFilters(Schema):
    """Note 013 W-11 and docs/03 §5.2 "Finance reads". A bad value is 400 MALFORMED_REQUEST
    naming the field (K-44 R48)."""

    status: PaymentStatus | Literal["unmatched"] | None = None
    value_date_from: date | None = None
    value_date_to: date | None = None
    amount_min: Decimal | None = FilterAmount
    amount_max: Decimal | None = FilterAmount
    min_score: int | None = Field(None, ge=0, le=100)
    age_min: int | None = Field(None, ge=0)


def _paise_or_none(amount: Decimal | None) -> int | None:
    return None if amount is None else paise(amount)


@router.get(
    "/payments",
    auth=Permission(Capability.FINANCE_VIEW),
    summary="List payments with the queue filters, age and top score (REQ-FIN-08, REQ-FIN-10, "
    "D-51)",
    description="Filters: `status` (a payment status, or `unmatched`: in_queue and "
    "waiting_for_guardian), `value_date_from`, `value_date_to`, `amount_min` and `amount_max` "
    "(decimal rupees), `min_score` (0 to 100) and `age_min` (days). Any other key is 400 "
    "UNKNOWN_FILTER (note 013 W-11).",
    response={200: PaymentPageOut, 400: ErrorOut, 401: ErrorOut, 403: ErrorOut},
)
def list_payments(
    request: HttpRequest, page: Query[PageParams], filters: Query[PaymentFilters]
) -> PaymentPageOut:
    check_filters(request, allowed=PaymentFilters.model_fields)  # TR-API-02
    _staff_only(request, "payment", None)
    items, next_cursor = selectors.payments_page(
        status=filters.status,
        page_size=page.page_size,
        cursor=page.cursor,
        value_date_from=filters.value_date_from,
        value_date_to=filters.value_date_to,
        amount_min_paise=_paise_or_none(filters.amount_min),
        amount_max_paise=_paise_or_none(filters.amount_max),
        min_score=filters.min_score,
        age_min=filters.age_min,
    )
    return PaymentPageOut(items=[_payment_out(v) for v in items], next_cursor=next_cursor)


@router.get(
    "/payments/{payment_id}",
    auth=Permission(Capability.FINANCE_VIEW),
    summary="One payment with its allocations and any pending reversal (REQ-FIN-14, REQ-FIN-10)",
    description="Read-only addition A-3 of note 013: for finance staff (L43).",
    response={200: PaymentOut, 401: ErrorOut, 403: ErrorOut, 404: ErrorOut},
)
def read_payment(request: HttpRequest, payment_id: uuid.UUID) -> PaymentOut:
    _staff_only(request, "payment", payment_id)
    view = selectors.payment(payment_id)
    if view is None:
        raise ApiError("NOT_FOUND", "Not found.")
    return _payment_out(view)


class CandidateOut(Schema):
    rank: int
    fee_plan_id: uuid.UUID
    instalment_id: uuid.UUID
    instalment_number: int
    application_no: str
    payer_name: str
    score: int
    parts: dict[str, int]
    name_similarity: float
    reasons: list[str]
    version: str  # docs/03 §4.2: the scoring formula version


@router.get(
    "/payments/{payment_id}/candidates",
    auth=Permission(Capability.FINANCE_VIEW),
    summary="Ranked match candidates of a payment, with reasons (REQ-FIN-07, REQ-FIN-08)",
    response={200: list[CandidateOut], 401: ErrorOut, 403: ErrorOut, 404: ErrorOut},
)
def payment_candidates(request: HttpRequest, payment_id: uuid.UUID) -> list[CandidateOut]:
    _staff_only(request, "payment", payment_id)
    found = selectors.candidates(payment_id)
    if found is None:
        raise ApiError("NOT_FOUND", "Not found.")
    return [
        CandidateOut(
            rank=c.rank,
            fee_plan_id=c.fee_plan_id,
            instalment_id=c.instalment_id,
            instalment_number=c.instalment_number,
            application_no=c.application_no,
            payer_name=c.payer_name,
            score=c.total,
            parts={
                "amount": c.amount_points,
                "reference": c.reference_points,
                "name": c.name_points,
                "date": c.date_points,
            },
            name_similarity=c.name_similarity,
            reasons=list(c.reasons),
            version=c.formula_version,
        )
        for c in found
    ]


class AllocationIn(Schema):
    model_config = ConfigDict(extra="forbid")

    instalment_id: uuid.UUID
    amount: Decimal = RupeeAmount


class CreditIn(Schema):
    model_config = ConfigDict(extra="forbid")

    fee_plan_id: uuid.UUID
    amount: Decimal = RupeeAmount


class AllocateIn(Schema):
    model_config = ConfigDict(extra="forbid")

    allocations: list[AllocationIn] = Field(default=[])
    credit: list[CreditIn] = Field(default=[])  # REQ-FIN-12, L51: kept on the student's account
    note: str = Field(default="", max_length=1000)  # REQ-FIN-09


class AllocationLineOut(Schema):
    id: uuid.UUID
    instalment_id: uuid.UUID | None  # null: credit (L51)
    fee_plan_id: uuid.UUID
    amount: Decimal
    currency: Currency = "INR"


class AllocationOut(Schema):
    payment_id: uuid.UUID
    status: str
    receipt_number: str
    allocations: list[AllocationLineOut]
    events: list[str]  # note 002: only first_instalment_paid; enrolment follows (D-11)


@router.post(
    "/payments/{payment_id}/allocations",
    auth=Permission(Capability.FINANCE_EDIT),
    summary="Allocate a queued payment to instalments and issue the receipt "
    "(REQ-FIN-09, REQ-FIN-11, REQ-FIN-12, REQ-FIN-13, AC-FIN-04)",
    description="The allocations and the credit (kept on a student's account, L51) add up to "
    "the payment. Takes an optional Idempotency-Key header (REQ-GEN-09, TR-API-04).",
    response={
        201: AllocationOut,
        400: ErrorOut,
        401: ErrorOut,
        403: ErrorOut,
        404: ErrorOut,
        409: ErrorOut,
        422: ErrorOut,
    },
)
def allocate(request: HttpRequest, payment_id: uuid.UUID, body: AllocateIn):
    user = signed_in_user(request)

    def create() -> tuple[int, object]:
        result = services.allocate_payment(
            payment_id=payment_id,
            allocations=[(a.instalment_id, paise(a.amount)) for a in body.allocations],
            credit=[(c.fee_plan_id, paise(c.amount)) for c in body.credit],
            note=body.note,
            actor_id=user.id,
        )
        out = AllocationOut(
            payment_id=result.payment_id,
            status=result.payment_status,
            receipt_number=result.receipt_number,
            allocations=[
                AllocationLineOut(
                    id=line.allocation_id,
                    instalment_id=line.instalment_id,
                    fee_plan_id=line.fee_plan_id,
                    amount=rupees(line.amount_paise),
                )
                for line in result.allocations
            ],
            events=list(result.events),
        )
        return 201, out.model_dump(mode="json")

    return run_once(request, create)  # R7: allocations are a REQ-GEN-09 create


class DecisionIn(Schema):
    model_config = ConfigDict(extra="forbid")

    note: str = Field(default="", max_length=1000)  # REQ-FIN-09


QUEUE_DECISION_RESPONSES = {
    200: PaymentOut,
    400: ErrorOut,
    401: ErrorOut,
    403: ErrorOut,
    404: ErrorOut,
    409: ErrorOut,
}


def _payment_now(payment_id: uuid.UUID) -> PaymentOut:
    view = selectors.payment(payment_id)
    if view is None:
        raise Http404
    return _payment_out(view)


def _if_match_when_sent(request: HttpRequest) -> int | None:
    """L53: If-Match is optional on action routes. When it is sent it must be a version
    (400 otherwise), and a stale one gives 409 VERSION_CHANGED (TR-API-03)."""
    if IF_MATCH_HEADER not in request.headers:
        return None
    return read_if_match(request)


@router.post(
    "/payments/{payment_id}/not-a-fee",
    auth=Permission(Capability.FINANCE_EDIT),
    summary="Mark a queued payment as not a fee (REQ-FIN-09, REQ-FIN-10)",
    description="If-Match is optional; when sent, a stale version gives 409 (L53, TR-API-03).",
    response=QUEUE_DECISION_RESPONSES,
)
def not_a_fee(request: HttpRequest, payment_id: uuid.UUID, body: DecisionIn) -> PaymentOut:
    services.mark_not_a_fee(
        payment_id=payment_id,
        note=body.note,
        seen_version=_if_match_when_sent(request),
        actor_id=signed_in_user(request).id,
    )
    return _payment_now(payment_id)


@router.post(
    "/payments/{payment_id}/ask-guardian",
    auth=Permission(Capability.FINANCE_EDIT),
    summary="Wait for the guardian's answer: a status change only (REQ-FIN-09, D-13)",
    description="Nothing is sent: the officer contacts the guardian outside the app. If-Match "
    "is optional; when sent, a stale version gives 409 (L53, TR-API-03).",
    response=QUEUE_DECISION_RESPONSES,
)
def ask_guardian(request: HttpRequest, payment_id: uuid.UUID, body: DecisionIn) -> PaymentOut:
    services.ask_guardian(
        payment_id=payment_id,
        note=body.note,
        seen_version=_if_match_when_sent(request),
        actor_id=signed_in_user(request).id,
    )
    return _payment_now(payment_id)


@router.post(
    "/payments/{payment_id}/guardian-reply",
    auth=Permission(Capability.FINANCE_EDIT),
    summary="Note the guardian's reply: the payment goes back to the queue (REQ-FIN-09, L50)",
    description="waiting_for_guardian -> in_queue, with the officer's note. If-Match is "
    "optional; when sent, a stale version gives 409 (L53, TR-API-03).",
    response=QUEUE_DECISION_RESPONSES,
)
def guardian_reply(request: HttpRequest, payment_id: uuid.UUID, body: DecisionIn) -> PaymentOut:
    services.note_guardian_reply(
        payment_id=payment_id,
        note=body.note,
        seen_version=_if_match_when_sent(request),
        actor_id=signed_in_user(request).id,
    )
    return _payment_now(payment_id)


# --- Reversals ------------------------------------------------------------------------------


class ReversalIn(Schema):
    model_config = ConfigDict(extra="forbid")

    reason: str = Field(max_length=1000)  # REQ-GEN-07: a correction after approval


class ReversalOut(Schema):
    payment_id: uuid.UUID
    allocation_id: uuid.UUID
    approval_id: uuid.UUID  # decided at POST /approvals/{id}/decision by the finance head


@router.post(
    "/allocations/{allocation_id}/reversal",
    auth=Permission(Capability.FINANCE_EDIT),
    summary="Request the reversal of a receipted payment for the finance head's approval "
    "(REQ-FIN-14, REQ-FIN-10, L50)",
    description="A wrong match or a returned cheque. When approved, the payment's allocations "
    "get negative rows, the instalments reopen and the payment goes back to the queue. "
    "If-Match (the payment's version) is optional; when sent, a stale one gives 409 (L53).",
    response={
        201: ReversalOut,
        400: ErrorOut,
        401: ErrorOut,
        403: ErrorOut,
        404: ErrorOut,
        409: ErrorOut,
        422: ErrorOut,
    },
)
def request_reversal(
    request: HttpRequest, allocation_id: uuid.UUID, body: ReversalIn
) -> Status[ReversalOut]:
    requested = services.request_reversal(
        allocation_id=allocation_id,
        reason=body.reason,
        seen_version=_if_match_when_sent(request),
        actor_id=signed_in_user(request).id,
    )
    return Status(
        201,
        ReversalOut(
            payment_id=requested.payment_id,
            allocation_id=requested.allocation_id,
            approval_id=requested.approval_id,
        ),
    )


# --- Refunds --------------------------------------------------------------------------------


class RefundIn(Schema):
    model_config = ConfigDict(extra="forbid")

    fee_plan_id: uuid.UUID
    amount: Decimal = RupeeAmount
    reason: str = Field(default="", max_length=1000)


class RefundOut(Schema):
    id: uuid.UUID
    fee_plan_id: uuid.UUID
    amount: Decimal
    currency: Currency = "INR"
    reason: str
    status: str
    approval_id: uuid.UUID  # decided at POST /approvals/{id}/decision by the finance head


@router.post(
    "/refunds",
    auth=Permission(Capability.REFUNDS_REQUEST),
    summary="Request a refund for the finance head's approval (REQ-FIN-15, AC-FIN-05)",
    response={201: RefundOut, 400: ErrorOut, 401: ErrorOut, 403: ErrorOut, 404: ErrorOut},
)
def request_refund(request: HttpRequest, body: RefundIn) -> Status[RefundOut]:
    view = services.request_refund(
        fee_plan_id=body.fee_plan_id,
        amount_paise=paise(body.amount),
        reason=body.reason,
        actor_id=signed_in_user(request).id,
    )
    return Status(
        201,
        RefundOut(
            id=view.refund_id,
            fee_plan_id=view.fee_plan_id,
            amount=rupees(view.amount_paise),
            reason=view.reason,
            status=view.status,
            approval_id=view.approval_id,
        ),
    )


class RefundDetailOut(RefundOut):
    """Note 013 A-2, A-4: the request as POST /refunds answers it, plus who made it and when,
    and the plan's application and student (for the link to the ledger)."""

    requested_by: uuid.UUID  # the creator, who may never approve it (REQ-FIN-15)
    created_at: datetime  # real time (TR-ARC-06)
    student_id: uuid.UUID | None  # null before enrolment
    application_no: str


def _refund_out(view: selectors.RefundRecordView) -> RefundDetailOut:
    return RefundDetailOut(
        id=view.refund_id,
        fee_plan_id=view.fee_plan_id,
        amount=rupees(view.amount_paise),
        reason=view.reason,
        status=view.status,
        approval_id=view.approval_id,
        requested_by=view.requested_by,
        created_at=view.created_at,
        student_id=view.student_id,
        application_no=view.application_no,
    )


class RefundFilters(Schema):
    fee_plan_id: uuid.UUID | None = None
    status: RefundStatus | None = None


class RefundPageOut(Schema):
    items: list[RefundDetailOut]
    next_cursor: str | None


@router.get(
    "/refunds",
    auth=Permission(Capability.FINANCE_VIEW),
    summary="List refund requests, optionally of one plan or one status (REQ-FIN-15)",
    description="Read-only addition L-4 of note 013: for finance staff (L43). Oldest first.",
    response={200: RefundPageOut, 400: ErrorOut, 401: ErrorOut, 403: ErrorOut},
)
def list_refunds(
    request: HttpRequest, page: Query[PageParams], filters: Query[RefundFilters]
) -> RefundPageOut:
    check_filters(request, allowed=RefundFilters.model_fields)  # TR-API-02
    _staff_only(request, "refund", None)
    items, next_cursor = selectors.refunds_page(
        fee_plan_id=filters.fee_plan_id,
        status=filters.status,
        page_size=page.page_size,
        cursor=page.cursor,
    )
    return RefundPageOut(items=[_refund_out(v) for v in items], next_cursor=next_cursor)


@router.get(
    "/refunds/{refund_id}",
    auth=Permission(Capability.FINANCE_VIEW),
    summary="A refund request with its approval and student (REQ-FIN-15)",
    description="Read-only additions A-2 and A-4 of note 013: for finance staff (L43).",
    response={200: RefundDetailOut, 401: ErrorOut, 403: ErrorOut, 404: ErrorOut},
)
def read_refund(request: HttpRequest, refund_id: uuid.UUID) -> RefundDetailOut:
    _staff_only(request, "refund", refund_id)
    view = selectors.refund(refund_id)
    if view is None:
        raise ApiError("NOT_FOUND", "Not found.")
    return _refund_out(view)


# --- Ledger ---------------------------------------------------------------------------------


class LedgerInstalmentOut(Schema):
    """In the registrar's summary only the ID, number and status are given; the rest is null."""

    id: uuid.UUID
    number: int
    amount: Decimal | None
    amount_due: Decimal | None
    due_date: date | None
    status: str


class LedgerAllocationOut(Schema):
    """Note 013 L-3: an allocation row of this plan, for a reversal (REQ-FIN-14)."""

    id: uuid.UUID
    instalment_id: uuid.UUID | None  # null: credit (L51)
    amount: Decimal  # below 0 on a reversal row
    receipt_number: str | None  # null on a reversal row
    reversed_by: uuid.UUID | None  # the row that reverses this one


class LedgerPaymentOut(Schema):
    payment_id: uuid.UUID
    value_date: date
    amount: Decimal
    allocated: Decimal  # given to this plan, credit included, net of reversals
    status: str
    receipt_numbers: list[str]
    allocations: list[LedgerAllocationOut] | None  # finance staff only (K-44 R27)


class LedgerReceiptOut(Schema):
    number: str
    amount: Decimal
    issued_at: datetime


class LedgerOut(Schema):
    """The full ledger, or the registrar's summary (D-32, L43): the plan total, each
    instalment's status and the balance, with every other figure and the payment lines left
    null. The summary's plan total is `payable`; `total` is null (gates addendum 13 P1)."""

    student_id: uuid.UUID
    fee_plan_id: uuid.UUID
    application_no: str
    currency: Currency = "INR"
    total: Decimal | None
    scholarship: Decimal | None
    payable: Decimal
    deposit: Decimal | None
    balance: Decimal  # REQ-FIN-13
    instalments: list[LedgerInstalmentOut]
    deposit_held: Decimal | None  # REQ-FIN-03
    credit: Decimal | None  # REQ-FIN-12, L51
    payments: list[LedgerPaymentOut] | None
    receipts: list[LedgerReceiptOut] | None


@router.get(
    "/students/{student_id}/ledger",
    auth=Permission(Capability.FINANCE_VIEW),
    summary="A student's fee plan, payments, receipts, credit and balance (REQ-FIN-17, "
    "REQ-FIN-03, REQ-FIN-12)",
    description="Finance staff see every student and a student their own; the registrar gets "
    "the summary (plan total, instalment statuses, balance; no payment lines; D-32). Anyone "
    "else gets 404. A guardian reads the ledger through comms after its link and consent "
    "checks (decision note 001, call 14).",
    response={200: LedgerOut, 401: ErrorOut, 403: ErrorOut, 404: ErrorOut},
)
def student_ledger(request: HttpRequest, student_id: uuid.UUID) -> LedgerOut:
    ledger = selectors.ledger_for_student(student_id)
    user = signed_in_user(request)

    def own() -> bool:
        # REQ-FIN-17: the student's own ledger. An applicant also holds scope OWN, for the
        # plan of their own offer only (W-06, D-45); the account becomes a student at
        # enrolment (D-20), so before that the ledger is not theirs to read (docs/03 §5.2).
        return (
            ledger is not None
            and ledger.applicant_user_id == user.id
            and STUDENT_ROLE in user.roles
        )

    # TR-SEC-04: anyone who may not see it gets the same 404 as for a missing student (T-12
    # pattern), with an access_denied audit row. L43: the registrar's scope is the summary.
    check_object_access(
        user,
        Capability.FINANCE_VIEW,
        {Scope.OWN: own, Scope.SUMMARY: lambda: ledger is not None},
        object_type="student",
        object_id=student_id,
        hide_as_not_found=True,
    )
    if ledger is None:
        raise ApiError("NOT_FOUND", "Not found.")
    staff = Scope.ALL in scopes_for(user, Capability.FINANCE_VIEW)
    full = staff or own()
    plan = ledger.plan
    return LedgerOut(
        student_id=ledger.student_id,
        fee_plan_id=plan.fee_plan_id,
        application_no=plan.application_no,
        total=rupees(plan.total_paise) if full else None,
        scholarship=rupees(plan.scholarship_paise) if full else None,
        payable=rupees(plan.payable_paise),
        deposit=rupees(plan.deposit_paise) if full else None,
        balance=rupees(ledger.balance_paise),
        instalments=[
            LedgerInstalmentOut(
                id=i.instalment_id,
                number=i.number,
                amount=rupees(i.amount_paise) if full else None,
                amount_due=rupees(i.amount_due_paise) if full else None,
                due_date=i.due_date if full else None,
                status=i.status,
            )
            for i in plan.instalments
        ],
        deposit_held=rupees(ledger.deposit_held_paise) if full else None,
        credit=rupees(ledger.credit_paise) if full else None,
        payments=[
            LedgerPaymentOut(
                payment_id=p.payment_id,
                value_date=p.value_date,
                amount=rupees(p.amount_paise),
                allocated=rupees(p.allocated_paise),
                status=p.status,
                receipt_numbers=list(p.receipt_numbers),
                allocations=[
                    LedgerAllocationOut(
                        id=a.allocation_id,
                        instalment_id=a.instalment_id,
                        amount=rupees(a.amount_paise),
                        receipt_number=a.receipt_number,
                        reversed_by=a.reversed_by_id,
                    )
                    for a in p.allocations
                ]
                if staff
                else None,
            )
            for p in ledger.payments
        ]
        if full
        else None,
        receipts=[
            LedgerReceiptOut(number=r.number, amount=rupees(r.amount_paise), issued_at=r.issued_at)
            for r in ledger.receipts
        ]
        if full
        else None,
    )


# --- Fee plans (note 013 read-only additions S3-1, L-1, S3-2, L-2) --------------------------


class FeePlanSearch(Schema):
    q: str = Field("", max_length=100)  # K-44 R52


class FeePlanSummaryOut(Schema):
    fee_plan_id: uuid.UUID
    application_id: uuid.UUID
    application_no: str
    student_id: uuid.UUID | None  # null before enrolment
    student_no: str  # empty before enrolment
    payer_names: list[str]  # the applicant first, then the guardians (D-01)
    currency: Currency = "INR"
    payable: Decimal
    balance: Decimal  # REQ-FIN-13


class FeePlanSearchPageOut(Schema):
    items: list[FeePlanSummaryOut]
    next_cursor: str | None


@router.get(
    "/fee-plans",
    auth=Permission(Capability.FINANCE_VIEW),
    summary="Find fee plans by application number, student number or payer name (REQ-FIN-06, "
    "REQ-FIN-02)",
    description="Read-only addition S3-1 of note 013: for finance staff (L43). `q` (at most 100 "
    "characters) is matched anywhere, ignoring case; % and _ match literally; an empty `q` "
    "lists every plan (K-44 R52).",
    response={200: FeePlanSearchPageOut, 400: ErrorOut, 401: ErrorOut, 403: ErrorOut},
)
def find_fee_plans(
    request: HttpRequest, page: Query[PageParams], search: Query[FeePlanSearch]
) -> FeePlanSearchPageOut:
    check_filters(request, allowed=["q"])  # TR-API-02
    _staff_only(request, "fee_plan", None)
    items, next_cursor = selectors.fee_plans_page(
        q=search.q, page_size=page.page_size, cursor=page.cursor
    )
    return FeePlanSearchPageOut(
        items=[
            FeePlanSummaryOut(
                fee_plan_id=v.fee_plan_id,
                application_id=v.application_id,
                application_no=v.application_no,
                student_id=v.student_id,
                student_no=v.student_no,
                payer_names=list(v.payer_names),
                payable=rupees(v.payable_paise),
                balance=rupees(v.balance_paise),
            )
            for v in items
        ],
        next_cursor=next_cursor,
    )


class FeePlanOut(Schema):
    """Before or after enrolment; no payment lines (the ledger holds them after enrolment)."""

    fee_plan_id: uuid.UUID
    application_id: uuid.UUID
    application_no: str
    student_id: uuid.UUID | None  # null before enrolment
    student_no: str  # empty before enrolment
    payer_names: list[str]  # the applicant first, then the guardians (D-01)
    currency: Currency = "INR"
    total: Decimal
    scholarship: Decimal
    payable: Decimal
    deposit: Decimal
    balance: Decimal  # REQ-FIN-13
    instalments: list[LedgerInstalmentOut]
    deposit_held: Decimal  # REQ-FIN-03
    credit: Decimal  # REQ-FIN-12, L51


@router.get(
    "/fee-plans/{fee_plan_id}",
    auth=Permission(Capability.FINANCE_VIEW),
    summary="A fee plan by id, before or after enrolment (REQ-FIN-02, REQ-FIN-13)",
    description="Read-only addition S3-2 of note 013: for finance staff (L43). Gives the "
    "application id, and the student once enrolled.",
    response={200: FeePlanOut, 401: ErrorOut, 403: ErrorOut, 404: ErrorOut},
)
def read_fee_plan(request: HttpRequest, fee_plan_id: uuid.UUID) -> FeePlanOut:
    _staff_only(request, "fee_plan", fee_plan_id)
    found = selectors.fee_plan_by_id(fee_plan_id)
    if found is None:
        raise ApiError("NOT_FOUND", "Not found.")
    plan = found.plan
    return FeePlanOut(
        fee_plan_id=plan.fee_plan_id,
        application_id=plan.application_id,
        application_no=plan.application_no,
        student_id=plan.student_id,
        student_no=found.student_no,
        payer_names=list(found.payer_names),
        total=rupees(plan.total_paise),
        scholarship=rupees(plan.scholarship_paise),
        payable=rupees(plan.payable_paise),
        deposit=rupees(plan.deposit_paise),
        balance=rupees(found.balance_paise),
        instalments=[
            LedgerInstalmentOut(
                id=i.instalment_id,
                number=i.number,
                amount=rupees(i.amount_paise),
                amount_due=rupees(i.amount_due_paise),
                due_date=i.due_date,
                status=i.status,
            )
            for i in plan.instalments
        ],
        deposit_held=rupees(found.deposit_held_paise),
        credit=rupees(found.credit_paise),
    )


# --- Fee structures (note 013 W-07, D-49) -----------------------------------------------------


class FeeStructureFilters(Schema):
    programme_id: uuid.UUID | None = None
    intake_id: uuid.UUID | None = None


class FeeStructureOut(Schema):
    id: uuid.UUID
    name: str
    programme_id: uuid.UUID
    intake_id: uuid.UUID
    total: Decimal  # the sum of the fee heads
    currency: Currency = "INR"
    scholarship_code: str  # empty: no scholarship rule (D-22)
    scholarship_percent: int
    instalment_shares: list[int]  # whole percents, one per instalment
    later_due_dates: list[date]  # instalment 1 is due on the reply date


class FeeStructurePageOut(Schema):
    items: list[FeeStructureOut]
    next_cursor: str | None


@router.get(
    "/fee-structures",
    auth=Permission(Capability.FEE_STRUCTURES_VIEW),
    summary="List approved fee structures for the offer form and administration (REQ-FIN-01, D-49)",
    description="Note 013 W-07: approved structures only, to the registrar, the accounts "
    "officer, the finance head and the system administrator. Fee plans and payments stay "
    "under finance.view.",
    response={200: FeeStructurePageOut, 400: ErrorOut, 401: ErrorOut, 403: ErrorOut},
)
def list_fee_structures(
    request: HttpRequest, page: Query[PageParams], filters: Query[FeeStructureFilters]
) -> FeeStructurePageOut:
    check_filters(request, allowed=FeeStructureFilters.model_fields)  # TR-API-02
    items, next_cursor = selectors.fee_structures_page(
        programme_id=filters.programme_id,
        intake_id=filters.intake_id,
        page_size=page.page_size,
        cursor=page.cursor,
    )
    return FeeStructurePageOut(
        items=[
            FeeStructureOut(
                id=v.id,
                name=v.name,
                programme_id=v.programme_id,
                intake_id=v.intake_id,
                total=rupees(v.total_paise),
                scholarship_code=v.scholarship_code,
                scholarship_percent=v.scholarship_percent,
                instalment_shares=list(v.instalment_shares),
                later_due_dates=list(v.later_due_dates),
            )
            for v in items
        ],
        next_cursor=next_cursor,
    )
