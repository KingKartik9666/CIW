"""Admissions endpoints (docs/03 §5.2 row "Admissions"), shown in Swagger under "admissions".

Each endpoint declares its permission (TR-SEC-03) with a capability of docs/02 §3; "own"
records are checked here per object (TR-SEC-04), and another applicant's application
answers 404, like a missing one (T-12, TR-API-07). Errors use the one body of TR-API-06.
Mounted once in campus/config/api.py (decision note 001).
"""

import uuid
from datetime import date, datetime
from decimal import Decimal
from typing import Any, Literal

from django.http import HttpRequest
from ninja import Field, File, Form, Query, Router, Schema, Status, UploadedFile
from ninja.errors import AuthorizationError
from pydantic import AwareDatetime, ConfigDict

from campus.accounts.permissions import (
    FORBIDDEN_MESSAGE,
    Capability,
    Permission,
    Scope,
    check_object_access,
    has_permission,
    require_permission,
    scopes_for,
    signed_in_user,
)
from campus.admissions import selectors, services
from campus.admissions.domain import ApplicationStatus, Stage, fee_plan_shown
from campus.core import clock
from campus.core.errors import ApiError, ErrorOut
from campus.core.idempotency import run_once
from campus.core.jobs import JobAcceptedOut, accepted
from campus.core.locking import IF_MATCH_HEADER, read_if_match
from campus.core.money import rupees
from campus.core.pagination import PageParams, check_filters
from campus.core.throttles import AI_TASK_THROTTLES
from campus.finance import selectors as finance_selectors

router = Router(tags=["admissions"])


def errors(*statuses: int) -> dict[int, type[ErrorOut]]:
    """The documented error answers of a route (TR-API-06, docs/03 §5.1)."""
    return dict.fromkeys((401, 403, *statuses), ErrorOut)


# --- Schemas -----------------------------------------------------------------------------


class DuplicateOut(Schema):
    record_type: str
    record_id: uuid.UUID
    application_no: str
    same_mobile: bool
    same_name_and_date_of_birth: bool
    exact_repeat: bool


class EnquiryIn(Schema):
    model_config = ConfigDict(extra="forbid")
    source: Literal["form", "phone", "walk_in"]
    full_name: str = Field(min_length=1, max_length=120)
    mobile: str = Field(min_length=1, max_length=20)
    date_of_birth: date | None = None
    next_contact_date: date | None = None


class EnquiryOut(Schema):
    id: uuid.UUID
    source: str
    full_name: str
    mobile: str
    date_of_birth: date | None
    owner_id: uuid.UUID
    next_contact_date: date | None
    created_at: datetime
    version: int


class EnquiryChangeIn(Schema):
    """D24 Q32(a): only the fields sent change."""

    model_config = ConfigDict(extra="forbid")
    full_name: str | None = Field(None, min_length=1, max_length=120)
    mobile: str | None = Field(None, min_length=1, max_length=20)
    date_of_birth: date | None = None
    next_contact_date: date | None = None
    owner_id: uuid.UUID | None = None


class ApplicationChangeIn(Schema):
    """D24 Q32(a): only the fields sent change. The email is the sign-in name, kept by
    accounts, and the status changes only through its routes (REQ-GEN-06)."""

    model_config = ConfigDict(extra="forbid")
    full_name: str | None = Field(None, min_length=1, max_length=120)
    date_of_birth: date | None = None
    mobile: str | None = Field(None, min_length=1, max_length=20)
    address: str | None = Field(None, min_length=1, max_length=500)
    pin_code: str | None = Field(None, min_length=1, max_length=6)
    class_12_percent: Decimal | None = Field(None, ge=0, le=100, max_digits=5, decimal_places=2)
    guardian_name: str | None = Field(None, max_length=120)
    guardian_relation: str | None = Field(None, max_length=40)
    guardian_email: str | None = Field(None, max_length=254)
    guardian_mobile: str | None = Field(None, max_length=20)
    owner_id: uuid.UUID | None = None
    # L52(f), L-02: the one-time code for the stored or the new mobile; checked, not stored.
    mobile_code: str | None = Field(None, min_length=1, max_length=12)


def _optional_if_match(request: HttpRequest) -> int | None:
    """Lock L53: If-Match is optional on an action route and checked when sent."""
    return read_if_match(request) if IF_MATCH_HEADER in request.headers else None


def _changes(payload: Schema, nullable: frozenset[str] = frozenset()) -> dict[str, Any]:
    """The fields the client sent; null only where the column may be empty."""
    changes: dict[str, Any] = payload.model_dump(exclude_unset=True)
    for name, value in changes.items():
        if value is None and name not in nullable:
            raise ApiError(
                "MALFORMED_REQUEST",
                f"{name} cannot be empty.",
                fields=[{"name": name, "problem": "required"}],
            )
    return changes


class EnquiryCreatedOut(Schema):
    enquiry: EnquiryOut
    warnings: list[DuplicateOut]


class EnquiryPage(Schema):
    items: list[EnquiryOut]
    next_cursor: str | None


class ApplicationIn(Schema):
    """docs/02 §4.1 fields; `password` is the applicant's initial password (REQ-GEN-03)."""

    model_config = ConfigDict(extra="forbid")
    enquiry_id: uuid.UUID
    programme_id: uuid.UUID
    intake_id: uuid.UUID
    full_name: str = Field(min_length=1, max_length=120)
    date_of_birth: date
    mobile: str = Field(min_length=1, max_length=20)
    email: str = Field(min_length=1, max_length=254)
    address: str = Field(min_length=1, max_length=500)
    pin_code: str = Field(min_length=1, max_length=6)
    class_12_percent: Decimal = Field(ge=0, le=100, max_digits=5, decimal_places=2)
    guardian_name: str = Field(default="", max_length=120)
    guardian_relation: str = Field(default="", max_length=40)
    guardian_email: str = Field(default="", max_length=254)
    guardian_mobile: str = Field(default="", max_length=20)
    password: str = Field(min_length=1, max_length=128)
    # docs/02 §4.1 mobile row, L52(f): the one-time code the officer enters (L-02).
    mobile_code: str = Field(default="", max_length=12)


class DocumentOut(Schema):
    """A document with its file: the upload and decision answers."""

    id: uuid.UUID
    application_id: uuid.UUID
    kind: str
    status: str
    return_reason: str
    uploaded_at: datetime
    decided_at: datetime | None
    name_on_document: str
    class_12_percent: Decimal | None
    identity_last_four: str
    version: int  # TR-API-03: the If-Match of the document decision
    issue_date: date | None  # REQ-ADM-05, D-48


class ChecklistDocumentOut(Schema):
    """REQ-ADM-05: one checklist kind of an application. A kind with no file is `missing`:
    its id, file fields and version are empty (K-19)."""

    id: uuid.UUID | None
    application_id: uuid.UUID
    kind: str
    status: str
    return_reason: str
    uploaded_at: datetime | None
    decided_at: datetime | None
    name_on_document: str
    class_12_percent: Decimal | None
    identity_last_four: str
    version: int | None
    issue_date: date | None  # REQ-ADM-05, D-48


class RuleOut(Schema):
    rule: str
    value: str
    result: str


class OfferInstalmentOut(Schema):
    due: date
    amount: Decimal  # L46: rupees with two places, e.g. "28600.00"


class OfferFeePlanOut(Schema):
    """D-05, A2: the plan made with the offer, in the field names of the PRD offer example;
    amounts in rupees (L46)."""

    total: Decimal
    scholarship: Decimal
    payable: Decimal
    currency: Literal["INR"] = "INR"
    instalments: list[OfferInstalmentOut]


class ApplicationOfferOut(Schema):
    """S2-5, S10-2: the offer on the application body. `fee_plan` is filled only on an
    applicant's own read while offered, accepted or enrolled (W-06, D-45, R55)."""

    offer_id: uuid.UUID
    section_id: uuid.UUID
    section_name: str
    reply_by: datetime
    seat_hold_expires_at: datetime
    fee_plan: OfferFeePlanOut | None = None


class ApplicationOut(Schema):
    id: uuid.UUID
    application_no: str
    status: str
    version: int
    programme_id: uuid.UUID
    intake_id: uuid.UUID
    enquiry_id: uuid.UUID | None
    full_name: str
    date_of_birth: date
    mobile: str
    email: str
    address: str
    pin_code: str
    class_12_percent: Decimal
    guardian_name: str
    guardian_relation: str
    guardian_email: str
    guardian_mobile: str
    owner_id: uuid.UUID
    applicant_user_id: uuid.UUID | None
    recommended_by: uuid.UUID | None
    recommended_at: datetime | None
    rejection_reason: str
    query_note: str
    waitlisted_at: datetime | None
    mobile_verified_at: datetime | None
    not_eligible_reason: str
    documents: list[ChecklistDocumentOut]
    missing_documents: list[str]
    eligibility: list[RuleOut]
    next_action: str
    names_to_check: list[str]  # REQ-ADM-18
    # Gates addendum 20 F-1 (REQ-FIN-17): the Student record made from this application, so
    # a student can find their ledger; null before enrolment.
    student_id: uuid.UUID | None
    student_no: str | None
    last_reminder_at: datetime | None  # REQ-ADM-22, D-47 (real time, R22)
    section_id: uuid.UUID | None  # Student S1 (R57): null before enrolment
    offer: ApplicationOfferOut | None  # S2-5, S10-2: present whenever an offer exists


class ApplicationCreatedOut(Schema):
    application: ApplicationOut
    warnings: list[DuplicateOut]


class ApplicationSummaryOut(Schema):
    """docs/03 §5.2 "Application list" (decision note 013, K-44)."""

    application_no: str
    full_name: str
    status: str
    stage: str  # D-44
    waiting_days: int
    next_action: str  # REQ-ADM-20
    officer_next_action: str | None  # D-46; null on an applicant's own row (R21)
    owner_id: uuid.UUID
    owner_name: str | None  # null on an applicant's own row (R21)
    programme_id: uuid.UUID
    intake_id: uuid.UUID
    recommended: bool
    last_reminder_at: datetime | None  # REQ-ADM-22
    student_id: uuid.UUID | None  # Student S2
    student_no: str | None


class ApplicationPage(Schema):
    items: list[ApplicationSummaryOut]
    next_cursor: str | None


class FileLinkOut(Schema):
    document_id: uuid.UUID
    kind: str
    url: str
    expires_at: datetime


class DecisionIn(Schema):
    model_config = ConfigDict(extra="forbid")
    decision: Literal["verify", "return"]
    reason: str = Field(default="", max_length=1000)
    # Lock L52(e), with "verify" only: the reader's suggestion to accept, and the typed
    # values the officer confirms (a value sent here corrects the suggestion's).
    suggestion_id: uuid.UUID | None = None
    name_on_document: str | None = Field(None, max_length=120)
    class_12_percent: Decimal | None = Field(None, ge=0, le=100, max_digits=5, decimal_places=2)
    identity_last_four: str | None = Field(None, pattern=r"^[0-9]{4}$")  # REQ-ADM-19
    # REQ-ADM-05, D-48: with "verify" only; not later than the business date.
    issue_date: date | None = None


TYPED_VALUES = {"name_on_document", "class_12_percent", "identity_last_four"}


class ReadDocumentIn(Schema):
    model_config = ConfigDict(extra="forbid")
    document_id: uuid.UUID


class EligibilityIn(Schema):
    """D-30, L52(k): evaluate the rules again, or confirm not_eligible with a reason."""

    model_config = ConfigDict(extra="forbid")
    decision: Literal["evaluate", "confirm_not_eligible"] = "evaluate"
    reason: str = Field(default="", max_length=1000)


class OfferIn(Schema):
    """TR-CON-01, A1: the offer's fee structure and scholarship are required; an empty
    scholarship_code means no scholarship."""

    model_config = ConfigDict(extra="forbid")
    section_id: uuid.UUID
    reply_by: AwareDatetime
    fee_structure_id: uuid.UUID
    scholarship_code: str = Field(max_length=32)


class OfferOut(Schema):
    offer_id: uuid.UUID
    application_no: str
    status: str
    section_id: uuid.UUID
    section_name: str
    reply_by: datetime
    seat_hold_expires_at: datetime
    fee_plan: OfferFeePlanOut | None  # null only if finance has no plan for it (call 2)


def _fee_plan_out(application_id: uuid.UUID) -> OfferFeePlanOut | None:
    """Call 2 (note 001): the fee plan finance made with the offer (D-05)."""
    plan = finance_selectors.fee_plan_for_application(application_id)
    if plan is None:
        return None
    return OfferFeePlanOut(
        total=rupees(plan.total_paise),
        scholarship=rupees(plan.scholarship_paise),
        payable=rupees(plan.payable_paise),
        instalments=[
            OfferInstalmentOut(due=i.due_date, amount=rupees(i.amount_paise))
            for i in plan.instalments
        ],
    )


class ReasonIn(Schema):
    model_config = ConfigDict(extra="forbid")
    reason: str = Field(default="", max_length=1000)


class NoteIn(Schema):
    model_config = ConfigDict(extra="forbid")
    note: str = Field(default="", max_length=1000)


class ReminderIn(Schema):
    """REQ-ADM-22: an optional note of at most 500 characters."""

    model_config = ConfigDict(extra="forbid")
    note: str = Field(default="", max_length=500)


# --- Enquiries ---------------------------------------------------------------------------


@router.post(
    "/enquiries",
    auth=Permission(Capability.APPLICATIONS_EDIT),
    response={201: EnquiryCreatedOut, **errors(400)},
    summary="Record an enquiry; possible duplicates come back as warnings (REQ-ADM-01, -02)",
)
def create_enquiry(request: HttpRequest, payload: EnquiryIn) -> Status[Any]:
    user = signed_in_user(request)
    # Merge note M1: enquiries are office records; an "own" scope covers none.
    check_object_access(
        user, Capability.APPLICATIONS_EDIT, {}, object_type="enquiry", object_id=None
    )
    created = services.create_enquiry(
        user.id,
        source=payload.source,
        full_name=payload.full_name,
        mobile=payload.mobile,
        date_of_birth=payload.date_of_birth,
        next_contact_date=payload.next_contact_date,
    )
    return Status(201, created)


@router.get(
    "/enquiries",
    auth=Permission(Capability.APPLICATIONS_VIEW),
    response={200: EnquiryPage, **errors(400)},
    summary="List enquiries, oldest first (REQ-ADM-02, TR-API-02)",
)
def list_enquiries(request: HttpRequest, page: Query[PageParams]) -> dict[str, Any]:
    user = signed_in_user(request)
    # docs/02 §3: enquiries are office records; an applicant's "own" covers no enquiry.
    check_object_access(
        user, Capability.APPLICATIONS_VIEW, {}, object_type="enquiry", object_id=None
    )
    check_filters(request, allowed=[])
    items, next_cursor = selectors.enquiries_page(page_size=page.page_size, cursor=page.cursor)
    return {"items": items, "next_cursor": next_cursor}


@router.patch(
    "/enquiries/{enquiry_id}",
    auth=Permission(Capability.APPLICATIONS_EDIT),
    response={200: EnquiryOut, **errors(400, 404, 409)},
    summary="Edit an enquiry with If-Match; old and new values go to the audit history "
    "(REQ-ADM-02, REQ-GEN-07, REQ-GEN-08, D24 Q32)",
)
def change_enquiry(request: HttpRequest, enquiry_id: uuid.UUID, payload: EnquiryChangeIn) -> Any:
    user = signed_in_user(request)
    check_object_access(  # enquiries are office records (merge note M1)
        user, Capability.APPLICATIONS_EDIT, {}, object_type="enquiry", object_id=enquiry_id
    )
    return services.change_enquiry(
        user.id,
        enquiry_id=enquiry_id,
        seen_version=read_if_match(request),
        changes=_changes(payload, nullable=frozenset({"date_of_birth", "next_contact_date"})),
    )


# --- Applications ------------------------------------------------------------------------


@router.post(
    "/applications",
    auth=Permission(Capability.APPLICATIONS_EDIT),
    response={201: ApplicationCreatedOut, **errors(400, 404, 409, 422)},
    summary="Create an application and the applicant's account from an enquiry "
    "(REQ-GEN-03, REQ-ADM-01, L-10)",
)
def create_application(request: HttpRequest, payload: ApplicationIn) -> Any:
    user = signed_in_user(request)
    # Merge note M1: a new application is an office record; an "own" scope covers none, and
    # is refused before any lookup or duplicate check can name another applicant.
    check_object_access(
        user, Capability.APPLICATIONS_EDIT, {}, object_type="application", object_id=None
    )
    fields = services.ApplicationFields(
        **payload.model_dump(
            exclude={"enquiry_id", "programme_id", "intake_id", "password", "mobile_code"}
        )
    )

    def create() -> tuple[int, Any]:
        created = services.create_application(
            user.id,
            enquiry_id=payload.enquiry_id,
            programme_id=payload.programme_id,
            intake_id=payload.intake_id,
            fields=fields,
            password=payload.password,
            mobile_code=payload.mobile_code,
        )
        return 201, ApplicationCreatedOut.model_validate(created).model_dump()

    return run_once(request, create)  # REQ-GEN-09, TR-API-04


@router.get(
    "/applications",
    auth=Permission(Capability.APPLICATIONS_VIEW),
    response={200: ApplicationPage, **errors(400)},
    summary="Search applications by status, stage, programme, intake, owner, waiting days, "
    "stuck or the waiting list; an applicant sees only their own (docs/03 §5.2, REQ-ADM-20, "
    "D-44, D-54, L52(h), L52(i))",
)
def list_applications(
    request: HttpRequest,
    page: Query[PageParams],
    status: ApplicationStatus | None = None,
    stage: Stage | None = None,
    programme_id: uuid.UUID | None = None,
    intake_id: uuid.UUID | None = None,
    owner: str | None = None,
    q: str | None = Query(None, max_length=120),
    waiting_days_gt: int | None = Query(None, ge=0),
    waitlisted: bool | None = None,
    stuck: bool | None = None,
) -> dict[str, Any]:
    user = signed_in_user(request)
    check_filters(
        request,
        allowed=[
            "status",
            "stage",
            "programme_id",
            "intake_id",
            "owner",
            "q",
            "waiting_days_gt",
            "waitlisted",
            "stuck",
        ],
    )
    own_only = Scope.ALL not in scopes_for(user, Capability.APPLICATIONS_VIEW)
    items, next_cursor = selectors.applications_page(
        page_size=page.page_size,
        cursor=page.cursor,
        status=status,
        stage=stage,
        programme_id=programme_id,
        intake_id=intake_id,
        owner_id=_owner_filter(owner, user.id),
        applicant_user_id=user.id if own_only else None,
        text=q,
        waiting_days_gt=waiting_days_gt,
        waitlisted=waitlisted,
        stuck=stuck is True,  # R20: stuck=false is no filter
    )
    return {"items": items, "next_cursor": next_cursor}


class AssigneeOut(Schema):
    id: uuid.UUID
    full_name: str


class AssigneePage(Schema):
    items: list[AssigneeOut]
    next_cursor: str | None


class StageCountsOut(Schema):
    """S1-1, D-44, R23: the number of applications in each stage."""

    new: int
    documents: int
    review: int
    offered: int
    enrolled: int
    closed: int


def _office_records_only(request: HttpRequest, object_type: str) -> None:
    """docs/02 §3: an applicant's or student's "own" covers no office list, so scope OWN
    is refused here (403 and an access_denied row), as on GET /enquiries."""
    user = signed_in_user(request)
    check_object_access(
        user, Capability.APPLICATIONS_VIEW, {}, object_type=object_type, object_id=None
    )


# Declared before GET /applications/{application_no}, whose path would take these names.
@router.get(
    "/applications/assignees",
    auth=Permission(Capability.APPLICATIONS_VIEW),
    response={200: AssigneePage, **errors(400)},
    summary="The active admissions officers, for the owner picker (REQ-ADM-02, TR-API-02)",
)
def list_assignees(request: HttpRequest, page: Query[PageParams]) -> dict[str, Any]:
    _office_records_only(request, "app_user")
    check_filters(request, allowed=[])
    items, next_cursor = selectors.assignees_page(page_size=page.page_size, cursor=page.cursor)
    return {"items": items, "next_cursor": next_cursor}


@router.get(
    "/applications/counts",
    auth=Permission(Capability.APPLICATIONS_VIEW),
    response={200: StageCountsOut, **errors(400)},
    summary="The number of applications in each stage, by programme, intake or department "
    "(D-44, D-53)",
)
def count_applications(
    request: HttpRequest,
    programme_id: uuid.UUID | None = None,
    intake_id: uuid.UUID | None = None,
    department: str | None = Query(None, max_length=100),
) -> dict[str, int]:
    _office_records_only(request, "application")
    check_filters(request, allowed=["programme_id", "intake_id", "department"])
    return selectors.application_counts(
        programme_id=programme_id, intake_id=intake_id, department=department
    )


def _owner_filter(owner: str | None, user_id: uuid.UUID) -> uuid.UUID | None:
    if owner is None:
        return None
    if owner == "me":
        return user_id
    try:
        return uuid.UUID(owner)
    except ValueError:
        raise ApiError(
            "MALFORMED_REQUEST",
            "owner is 'me' or a user ID.",
            fields=[{"name": "owner", "problem": "not 'me' or a user ID"}],
        ) from None


def _check_own(request: HttpRequest, capability: Capability, application_no: str) -> uuid.UUID:
    """TR-SEC-04, T-12: staff with ALL pass; an applicant or student only for their own
    application; anyone else's answers 404 and is audited."""
    user = signed_in_user(request)
    application_id, applicant_user_id = selectors.application_owner(application_no)
    check_object_access(
        user,
        capability,
        {Scope.OWN: lambda: applicant_user_id == user.id},
        object_type="application",
        object_id=application_id,
        hide_as_not_found=True,
    )
    return user.id


@router.get(
    "/applications/{application_no}",
    auth=Permission(Capability.APPLICATIONS_VIEW),
    response={200: ApplicationOut, **errors(404)},
    summary="One application with its documents, rule results and next action "
    "(REQ-ADM-08, REQ-ADM-20)",
)
def get_application(request: HttpRequest, application_no: str) -> Any:
    _check_own(request, Capability.APPLICATIONS_VIEW, application_no)
    detail = selectors.application_detail(application_no)
    out = ApplicationOut.model_validate(detail)
    if out.offer is not None and _reads_own_fee_plan(request, detail.status):
        out.offer.fee_plan = _fee_plan_out(detail.id)
    return out


def _reads_own_fee_plan(request: HttpRequest, status: str) -> bool:
    """W-06, D-45, R55: only the applicant's own read (after enrolment the same person as a
    student) carries the plan, while the status is offered, accepted or enrolled; staff
    read plans through finance's routes. _check_own has already refused anyone else's."""
    user = signed_in_user(request)
    own_reader = Scope.ALL not in scopes_for(user, Capability.APPLICATIONS_VIEW)
    return (
        own_reader
        and Scope.OWN in scopes_for(user, Capability.FINANCE_VIEW)
        and fee_plan_shown(ApplicationStatus(status))
    )


@router.patch(
    "/applications/{application_no}",
    auth=Permission(Capability.APPLICATIONS_EDIT),
    response={200: ApplicationOut, **errors(400, 404, 409)},
    summary="Edit an application with If-Match; old and new values go to the audit history "
    "(REQ-GEN-07, REQ-GEN-08, D24 Q32)",
)
def change_application(
    request: HttpRequest, application_no: str, payload: ApplicationChangeIn
) -> Any:
    user_id = _check_own(request, Capability.APPLICATIONS_EDIT, application_no)
    changes = _changes(payload)
    mobile_code = changes.pop("mobile_code", "")  # checked by the service, never stored
    return services.change_application(
        user_id,
        application_no=application_no,
        seen_version=read_if_match(request),
        changes=changes,
        mobile_code=mobile_code,
    )


@router.post(
    "/applications/{application_no}/submit",
    auth=Permission(Capability.APPLICATIONS_EDIT),
    response={200: ApplicationOut, **errors(400, 404, 409, 422)},
    summary="Submit a draft after the docs/02 §4.1 checks, the mobile code and every "
    "checklist file (REQ-ADM-04, L52(b))",
)
def submit(request: HttpRequest, application_no: str) -> Any:
    user_id = _check_own(request, Capability.APPLICATIONS_EDIT, application_no)
    return services.submit(
        user_id, application_no=application_no, seen_version=_optional_if_match(request)
    )


@router.post(
    "/applications/{application_no}/eligibility",
    auth=Permission(Capability.APPLICATIONS_EDIT),
    response={200: ApplicationOut, **errors(404, 409, 422)},
    summary="Evaluate eligibility again, or confirm not_eligible with a reason (REQ-ADM-10, D-30)",
)
def decide_eligibility(request: HttpRequest, application_no: str, payload: EligibilityIn) -> Any:
    user_id = _check_own(request, Capability.APPLICATIONS_EDIT, application_no)
    return services.decide_eligibility(
        user_id,
        application_no=application_no,
        confirm_not_eligible=payload.decision == "confirm_not_eligible",
        reason=payload.reason,
        seen_version=_optional_if_match(request),
    )


# --- Documents ---------------------------------------------------------------------------


@router.post(
    "/applications/{application_no}/documents",
    auth=Permission(Capability.DOCUMENTS_UPLOAD),
    response={201: DocumentOut, **errors(400, 404, 409)},
    summary="Upload a checklist document: PDF, JPG or PNG, at most 10 MB (REQ-ADM-05, TR-SEC-06)",
)
def upload_document(
    request: HttpRequest,
    application_no: str,
    kind: Form[str],
    file: File[UploadedFile],
) -> Status[Any]:
    user_id = _check_own(request, Capability.DOCUMENTS_UPLOAD, application_no)
    document = services.upload_document(
        user_id, application_no=application_no, kind=kind, upload=file
    )
    return Status(201, document)


class DocumentViewPermission(Permission):
    """DOCUMENTS_VIEW (TR-SEC-03), checked like Permission, except that the refusal row
    names the document asked for (T-13, L52(d)); Permission's row names no record."""

    def __init__(self) -> None:
        super().__init__(Capability.DOCUMENTS_VIEW)

    def authenticate(self, request: HttpRequest, key: str | None) -> Any:
        if not request.user.is_authenticated:
            return None  # not signed in: Ninja answers 401
        user = signed_in_user(request)
        if not has_permission(user, self.capability):
            services.record_document_refusal(
                organization_id=user.organization_id,
                user_id=user.id,
                document_id=_path_uuid(request, "document_id"),
            )
            raise AuthorizationError(message=FORBIDDEN_MESSAGE)
        return user


def _path_uuid(request: HttpRequest, name: str) -> uuid.UUID | None:
    match = request.resolver_match
    try:
        return uuid.UUID(str(match.kwargs[name])) if match is not None else None
    except (KeyError, ValueError):
        return None


@router.get(
    "/application-documents/{document_id}/file",
    auth=DocumentViewPermission(),
    response={200: FileLinkOut, **errors(404)},
    summary="A 5-minute link to a document's file; another applicant's file answers 404 "
    "(TR-SEC-06, T-12, T-13)",
)
def document_file(request: HttpRequest, document_id: uuid.UUID) -> Any:
    user = signed_in_user(request)
    applicant_user_id = selectors.document_owner(document_id)
    check_object_access(
        user,
        Capability.DOCUMENTS_VIEW,
        {Scope.OWN: lambda: applicant_user_id == user.id},
        object_type="application_document",
        object_id=document_id,
        hide_as_not_found=True,
    )
    return services.document_file_link(user.id, document_id=document_id)


@router.post(
    "/application-documents/{document_id}/decision",
    auth=Permission(Capability.DOCUMENTS_VERIFY),
    response={200: DocumentOut, **errors(400, 404, 409, 422)},
    summary="Verify a document, or return it with a reason; verifying may accept the "
    "reader's suggestion and keep the typed values (REQ-ADM-05, REQ-ADM-06, REQ-ADM-08, L52(e))",
)
def decide_document(request: HttpRequest, document_id: uuid.UUID, payload: DecisionIn) -> Any:
    user = signed_in_user(request)
    return services.decide_document(
        user.id,
        document_id=document_id,
        verify=payload.decision == "verify",
        reason=payload.reason,
        seen_version=_optional_if_match(request),
        suggestion_id=payload.suggestion_id,
        typed=payload.model_dump(include=TYPED_VALUES, exclude_unset=True),
        issue_date=payload.issue_date,
    )


@router.post(
    "/ai/read-document",
    auth=Permission(Capability.DOCUMENTS_VERIFY),
    throttle=AI_TASK_THROTTLES,
    response={202: JobAcceptedOut, **errors(400, 404)},
    summary="Read a document's typed fields as a suggestion, in a job; the result, or "
    '"could not read", is read with GET /jobs/{id} (REQ-ADM-07, D-04, L-11)',
)
def read_document(request: HttpRequest, payload: ReadDocumentIn) -> Status[Any]:
    job = services.request_document_reading(
        signed_in_user(request).id, document_id=payload.document_id
    )
    return accepted(job)


# --- Programmes and sections (REQ-GEN-11; S9-6, S1-3, S2-3, S8-9) ------------------------


class MasterDataReadPermission(Permission):
    """R1, S8-9: the programme and section lists serve the office (APPLICATIONS_VIEW, the
    capability declared for TR-SEC-03) and the system administrator (MASTER_DATA_IMPORT).
    Either way the check is require_permission's, which refuses the organisation's system
    user first and writes the refusal row (L35, core-1c-A)."""

    def __init__(self) -> None:
        super().__init__(Capability.APPLICATIONS_VIEW)

    def authenticate(self, request: HttpRequest, key: str | None) -> Any:
        if not request.user.is_authenticated:
            return None  # not signed in: Ninja answers 401
        user = signed_in_user(request)
        administrator = has_permission(user, Capability.MASTER_DATA_IMPORT) and not (
            has_permission(user, Capability.APPLICATIONS_VIEW)
        )
        require_permission(
            user,
            Capability.MASTER_DATA_IMPORT if administrator else Capability.APPLICATIONS_VIEW,
        )
        return user


def _office_or_administrator(request: HttpRequest, object_type: str) -> None:
    """The system administrator reads master data (R1); for everyone else the list is an
    office record that scope OWN does not cover."""
    if not has_permission(signed_in_user(request), Capability.MASTER_DATA_IMPORT):
        _office_records_only(request, object_type)


class IntakeOut(Schema):
    id: uuid.UUID
    label: str
    year: int
    is_open: bool


class ProgrammeOut(Schema):
    id: uuid.UUID
    code: str
    name: str
    document_checklist: list[str]
    department: str | None  # D-53: a label only
    intakes: list[IntakeOut]


class ProgrammePage(Schema):
    items: list[ProgrammeOut]
    next_cursor: str | None


class SectionSeatsOut(Schema):
    id: uuid.UUID
    name: str
    programme_id: uuid.UUID
    intake_id: uuid.UUID
    capacity: int
    enrolled: int
    active_holds: int
    free_seats: int  # REQ-ADM-13: capacity - enrolled - active holds


class SectionSeatsPage(Schema):
    items: list[SectionSeatsOut]
    next_cursor: str | None


@router.get(
    "/programmes",
    auth=MasterDataReadPermission(),
    response={200: ProgrammePage, **errors(400)},
    summary="Programmes with their intakes; department is an exact-match label filter "
    "(REQ-GEN-11, D-53)",
)
def list_programmes(
    request: HttpRequest,
    page: Query[PageParams],
    department: str | None = Query(None, max_length=100),
) -> dict[str, Any]:
    _office_or_administrator(request, "programme")
    check_filters(request, allowed=["department"])
    items, next_cursor = selectors.programmes_page(
        page_size=page.page_size, cursor=page.cursor, department=department
    )
    return {"items": items, "next_cursor": next_cursor}


@router.get(
    "/sections",
    auth=MasterDataReadPermission(),
    response={200: SectionSeatsPage, **errors(400)},
    summary="Sections with capacity, enrolled, active holds and free seats (REQ-ADM-13, "
    "REQ-GEN-11)",
)
def list_sections(
    request: HttpRequest, page: Query[PageParams], intake_id: uuid.UUID | None = None
) -> dict[str, Any]:
    _office_or_administrator(request, "section")
    check_filters(request, allowed=["intake_id"])
    items, next_cursor = selectors.sections_page(
        page_size=page.page_size, cursor=page.cursor, now=clock.now(), intake_id=intake_id
    )
    return {"items": items, "next_cursor": next_cursor}


# --- Recommend and the registrar's decisions ---------------------------------------------


@router.post(
    "/applications/{application_no}/recommend",
    auth=Permission(Capability.OFFERS_RECOMMEND),
    response={200: ApplicationOut, **errors(404, 409, 422)},
    summary="Recommend an offer; refused with DOCUMENT_MISSING naming each unverified "
    "document (REQ-ADM-12, AC-ADM-02)",
)
def recommend(request: HttpRequest, application_no: str) -> Any:
    return services.recommend(
        signed_in_user(request).id,
        application_no=application_no,
        seen_version=_optional_if_match(request),
    )


@router.post(
    "/applications/{application_no}/offer",
    auth=Permission(Capability.OFFERS_DECIDE),
    response={201: OfferOut, **errors(400, 404, 409, 422)},
    summary="Approve an offer and hold a seat in one transaction; NO_SEAT when none is free "
    "(REQ-ADM-14, TR-CON-01, D-07)",
)
def approve_offer(request: HttpRequest, application_no: str, payload: OfferIn) -> Any:
    user = signed_in_user(request)

    def create() -> tuple[int, Any]:
        offer = services.approve_offer(
            user.id,
            application_no=application_no,
            section_id=payload.section_id,
            reply_by=payload.reply_by,
            fee_structure_id=payload.fee_structure_id,
            scholarship_code=payload.scholarship_code,
            seen_version=_optional_if_match(request),
        )
        out = OfferOut(
            offer_id=offer.offer_id,
            application_no=offer.application_no,
            status=offer.status,
            section_id=offer.section_id,
            section_name=offer.section_name,
            reply_by=offer.reply_by,
            seat_hold_expires_at=offer.seat_hold_expires_at,
            fee_plan=_fee_plan_out(offer.application_id),
        )
        return 201, out.model_dump()  # run_once stores this whole body (REQ-GEN-09)

    return run_once(request, create)  # REQ-GEN-09: a second call returns the first offer


@router.post(
    "/applications/{application_no}/reject",
    auth=Permission(Capability.OFFERS_DECIDE),
    response={200: ApplicationOut, **errors(400, 404, 409, 422)},
    summary="Reject with a reason the applicant sees; final (REQ-ADM-11, D-09, AC-ADM-08)",
)
def reject(request: HttpRequest, application_no: str, payload: ReasonIn) -> Any:
    user = signed_in_user(request)
    return services.reject(
        user.id,
        application_no=application_no,
        reason=payload.reason,
        seen_version=_optional_if_match(request),
    )


@router.post(
    "/applications/{application_no}/query",
    auth=Permission(Capability.OFFERS_DECIDE),
    response={200: ApplicationOut, **errors(400, 404, 409, 422)},
    summary="Send an eligible application back to review with a note (D-09, AC-ADM-08)",
)
def query(request: HttpRequest, application_no: str, payload: NoteIn) -> Any:
    user = signed_in_user(request)
    return services.query(
        user.id,
        application_no=application_no,
        note=payload.note,
        seen_version=_optional_if_match(request),
    )


@router.post(
    "/applications/{application_no}/waitlist",
    auth=Permission(Capability.OFFERS_DECIDE),
    response={200: ApplicationOut, **errors(404, 409)},
    summary="Put an application on the waiting list after NO_SEAT; not a status (REQ-ADM-14, D-09)",
)
def waitlist(request: HttpRequest, application_no: str) -> Any:
    return services.waitlist(
        signed_in_user(request).id,
        application_no=application_no,
        seen_version=_optional_if_match(request),
    )


@router.post(
    "/applications/{application_no}/withdraw",
    auth=Permission(Capability.APPLICATIONS_EDIT),
    response={200: ApplicationOut, **errors(404, 409)},
    summary="Withdraw an open application; an offered seat is free again (REQ-ADM-11)",
)
def withdraw(request: HttpRequest, application_no: str) -> Any:
    user_id = _check_own(request, Capability.APPLICATIONS_EDIT, application_no)  # M1
    return services.withdraw(
        user_id, application_no=application_no, seen_version=_optional_if_match(request)
    )


@router.post(
    "/applications/{application_no}/reminders",
    auth=Permission(Capability.APPLICATIONS_EDIT),
    response={200: ApplicationOut, **errors(400, 404, 409)},
    summary="Record a reminder with an optional note; nothing is sent, and the applicant sees "
    "the date, not the note (REQ-ADM-22, D-47)",
)
def remind(request: HttpRequest, application_no: str, payload: ReminderIn) -> Any:
    user_id = _check_own(request, Capability.APPLICATIONS_EDIT, application_no)
    return services.remind(
        user_id,
        application_no=application_no,
        note=payload.note,
        seen_version=_optional_if_match(request),
    )
