"""Admissions queries. Every result is a frozen dataclass, never a model instance (R1).

Row-level security limits every query to the organisation of the transaction (TR-DAT-07),
so a record of another organisation reads as missing (TR-API-07).

The functions under "For other modules" are calls 7, 10a to 10c, 11, 12 and 13 of decision
note 001, in the shapes of the wave 1 plan, Revision 1 §4 (L34).
"""

import base64
import binascii
import uuid
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from decimal import Decimal

from django.db.models import Count, Q, QuerySet
from django.utils import timezone

from campus.accounts import selectors as account_selectors
from campus.admissions import domain
from campus.admissions.domain import ApplicationStatus, DocumentStatus
from campus.admissions.models import (
    Application,
    ApplicationDocument,
    Enquiry,
    Intake,
    Offer,
    Programme,
    SeatHold,
    Section,
    Student,
)
from campus.core.errors import ApiError
from campus.core.models import DEFAULT_ORG_TIME_ZONE, Organization
from campus.core.pagination import paginate
from campus.core.settings_rows import SettingMissing, get_setting
from campus.core.tenancy import current_org_id

STUCK_AFTER_DAYS_SETTING = "admissions.stuck_after_days"  # D-54
OFFICER_ROLE = "admissions_officer"  # docs/02 §3; REQ-ADM-02: who may own an application

# --- Views -------------------------------------------------------------------------------


@dataclass(frozen=True)
class DuplicateWarning:
    """REQ-ADM-01: a record that may be the same person, and why."""

    record_type: str  # enquiry or application
    record_id: uuid.UUID
    application_no: str  # empty for an enquiry
    same_mobile: bool
    same_name_and_date_of_birth: bool
    exact_repeat: bool


@dataclass(frozen=True)
class EnquiryView:
    id: uuid.UUID
    source: str
    full_name: str
    mobile: str
    date_of_birth: date | None
    owner_id: uuid.UUID
    next_contact_date: date | None
    created_at: datetime
    version: int  # sent back in If-Match by PATCH /enquiries/{id} (TR-API-03)


@dataclass(frozen=True)
class DocumentView:
    """REQ-ADM-05, REQ-ADM-06: the current file of one kind, with the return reason. A
    checklist kind with no file is `missing`, with no id, file fields or version (K-19)."""

    id: uuid.UUID | None
    application_id: uuid.UUID
    kind: str
    status: str
    return_reason: str
    uploaded_at: datetime | None
    decided_at: datetime | None
    # Lock L52(e): the typed values the officer confirmed; blank (None) until then.
    name_on_document: str
    class_12_percent: Decimal | None
    identity_last_four: str  # REQ-ADM-19
    version: int | None  # sent back in If-Match by the document decision (TR-API-03, REQ-GEN-08)
    issue_date: date | None  # REQ-ADM-05, D-48: typed by the officer when verifying


@dataclass(frozen=True)
class RuleView:
    """REQ-ADM-08: one rule with its value and result."""

    rule: str
    value: str
    result: str


@dataclass(frozen=True)
class ApplicationSummary:
    """docs/03 §5.2 "Application list"; waiting_days as lock L52(i) defines it. The fields
    after next_action are the website's (decision note 013, K-44): for an applicant's or
    student's own row, owner_name and officer_next_action are None (R21)."""

    application_no: str
    full_name: str
    status: str
    stage: str  # D-44
    waiting_days: int
    next_action: str  # REQ-ADM-20: the applicant's line
    officer_next_action: str | None  # D-46
    owner_id: uuid.UUID  # S9-3, S1-5
    owner_name: str | None  # None also when no user of this organisation has that id
    programme_id: uuid.UUID  # S9-6, S1-3
    intake_id: uuid.UUID
    recommended: bool  # S2-6
    last_reminder_at: datetime | None  # REQ-ADM-22, D-47
    student_id: uuid.UUID | None  # Student S2; None before enrolment
    student_no: str | None


@dataclass(frozen=True)
class ApplicationDetail:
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
    documents: list[DocumentView]
    missing_documents: list[str]
    eligibility: list[RuleView]
    next_action: str
    # REQ-ADM-18: document kinds whose confirmed name differs from full_name, for a person
    # to check; never a reason to reject.
    names_to_check: list[str]
    # Gates addendum 20 F-1: the application's Student record (REQ-GEN-01); None before
    # enrolment.
    student_id: uuid.UUID | None
    student_no: str | None
    last_reminder_at: datetime | None  # REQ-ADM-22, D-47
    section_id: uuid.UUID | None  # Student S1 (R57): the Student row's section
    offer: "OfferPart | None"  # S2-5, S10-2: present whenever an offer exists (R23)


@dataclass(frozen=True)
class OfferPart:
    """S2-5, S10-2: the offer on the application body (section, reply time, hold end)."""

    offer_id: uuid.UUID
    section_id: uuid.UUID
    section_name: str
    reply_by: datetime
    seat_hold_expires_at: datetime


@dataclass(frozen=True)
class OfferView:
    """REQ-ADM-14. The offer route adds the fee plan from finance (call 2, D-05)."""

    offer_id: uuid.UUID
    application_id: uuid.UUID
    application_no: str
    status: str
    section_id: uuid.UUID
    section_name: str
    reply_by: datetime
    seat_hold_expires_at: datetime


@dataclass(frozen=True)
class SectionView:
    """Call 7 (faculty, timetable; L78): a section with its name, capacity and enrolment."""

    section_id: uuid.UUID
    name: str
    programme_id: uuid.UUID
    intake_id: uuid.UUID
    capacity: int
    enrolled: int


@dataclass(frozen=True)
class StudentView:
    """Call 10b: one student of a section (REQ-GEN-01)."""

    student_id: uuid.UUID
    student_no: str
    application_id: uuid.UUID
    section_id: uuid.UUID
    user_id: uuid.UUID | None
    full_name: str
    date_of_birth: date


@dataclass(frozen=True)
class StudentSummary:
    """Call 12 (comms): one student with the name of their section."""

    student_id: uuid.UUID
    student_no: str
    full_name: str
    date_of_birth: date
    section_id: uuid.UUID
    section_name: str
    user_id: uuid.UUID | None
    application_id: uuid.UUID


@dataclass(frozen=True)
class GuardianApplicationView:
    """Call 11 (comms, D-01): the declared guardian of an application."""

    application_id: uuid.UUID
    application_no: str
    applicant_user_id: uuid.UUID | None
    date_of_birth: date
    guardian_name: str
    guardian_relation: str
    guardian_email: str
    guardian_mobile: str
    status: str
    student_id: uuid.UUID | None


# --- Small reads used by the services ----------------------------------------------------


def organization_time_zone() -> str:
    """TR-DAT-03: the time zone of the transaction's organisation."""
    org_id = current_org_id()
    if org_id is None:
        return DEFAULT_ORG_TIME_ZONE
    zone = Organization.objects.filter(pk=org_id).values_list("time_zone", flat=True).first()
    return zone or DEFAULT_ORG_TIME_ZONE


def document_statuses(application_id: uuid.UUID) -> dict[str, DocumentStatus]:
    """The status of the current file of each kind (a kind with no file is missing)."""
    rows = ApplicationDocument.objects.filter(application_id=application_id, is_current=True)
    return {row.kind: DocumentStatus(row.status) for row in rows}


def enrolled_count(section_id: uuid.UUID) -> int:
    """REQ-ADM-13: enrolled students of a section."""
    return Student.objects.filter(section_id=section_id).count()


def active_hold_count(section_id: uuid.UUID, now: datetime) -> int:
    """REQ-ADM-13, D-19: holds not ended whose reply time is still ahead of `now`."""
    return SeatHold.objects.filter(
        section_id=section_id, ended_at__isnull=True, expires_at__gt=now
    ).count()


def free_seats(section_id: uuid.UUID, now: datetime) -> int:
    """REQ-ADM-13, AC-ADM-05: capacity - enrolled - active holds."""
    section = Section.objects.get(pk=section_id)
    return domain.free_seats(
        section.capacity, enrolled_count(section_id), active_hold_count(section_id, now)
    )


def enquiry_view(enquiry: Enquiry) -> EnquiryView:
    return EnquiryView(
        id=enquiry.id,
        source=enquiry.source,
        full_name=enquiry.full_name,
        mobile=enquiry.mobile,
        date_of_birth=enquiry.date_of_birth,
        owner_id=enquiry.owner_id,
        next_contact_date=enquiry.next_contact_date,
        created_at=enquiry.created_at,
        version=enquiry.version,
    )


def document_view(document: ApplicationDocument) -> DocumentView:
    return DocumentView(
        id=document.id,
        application_id=document.application_id,
        kind=document.kind,
        status=document.status,
        return_reason=document.return_reason,
        uploaded_at=document.created_at,
        decided_at=document.decided_at,
        name_on_document=document.name_on_document,
        class_12_percent=document.class_12_percent,
        identity_last_four=document.identity_last_four,
        version=document.version,
        issue_date=document.issue_date,
    )


def missing_document(application_id: uuid.UUID, kind: str) -> DocumentView:
    """REQ-ADM-05: a checklist kind with no file (K-19)."""
    return DocumentView(
        id=None,
        application_id=application_id,
        kind=kind,
        status=DocumentStatus.MISSING,
        return_reason="",
        uploaded_at=None,
        decided_at=None,
        name_on_document="",
        class_12_percent=None,
        identity_last_four="",
        version=None,
        issue_date=None,
    )


# --- Enquiries and applications ----------------------------------------------------------


def enquiries_page(*, page_size: int, cursor: str | None) -> tuple[list[EnquiryView], str | None]:
    page = paginate(Enquiry.objects.all(), page_size=page_size, cursor=cursor)
    return [enquiry_view(row) for row in page.items], page.next_cursor


def application_owner(application_no: str) -> tuple[uuid.UUID, uuid.UUID | None]:
    """(id, applicant_user_id) of an application, for the endpoint's "own" check
    (TR-SEC-04). 404 when it does not exist in this organisation (TR-API-07)."""
    row = (
        Application.objects.filter(application_no=application_no)
        .values_list("id", "applicant_user_id")
        .first()
    )
    if row is None:
        raise ApiError("NOT_FOUND", "Not found.")
    return row


def document_owner(document_id: uuid.UUID) -> uuid.UUID | None:
    """The applicant_user_id of a document's application, for the "own" check (TR-SEC-04).
    404 when the document does not exist in this organisation (TR-API-07)."""
    row = (
        ApplicationDocument.objects.filter(pk=document_id)
        .values_list("application__applicant_user_id")
        .first()
    )
    if row is None:
        raise ApiError("NOT_FOUND", "Not found.")
    applicant_user_id: uuid.UUID | None = row[0]
    return applicant_user_id


def _next_action(application: Application, statuses: dict[str, DocumentStatus]) -> str:
    checklist = application.programme.document_checklist
    hold = (
        SeatHold.objects.filter(application=application, ended_at__isnull=True)
        .values_list("expires_at", flat=True)
        .first()
    )
    return domain.next_action(
        ApplicationStatus(application.status),
        missing=[kind for kind in checklist if kind not in statuses],
        returned=[kind for kind in checklist if statuses.get(kind) == DocumentStatus.RETURNED],
        reply_by=hold,
        time_zone=organization_time_zone(),
        rejection_reason=application.rejection_reason,
    )


def _checklist_documents(
    application: Application, documents: list[ApplicationDocument]
) -> list[DocumentView]:
    """REQ-ADM-05: each checklist kind once, in checklist order, as its current file or as
    `missing` (K-19). A file of a kind taken off the checklist later is listed after them."""
    checklist = application.programme.document_checklist
    current = {row.kind: row for row in documents}
    rows = [
        document_view(current[kind]) if kind in current else missing_document(application.id, kind)
        for kind in checklist
    ]
    return rows + [document_view(row) for row in documents if row.kind not in checklist]


def application_detail(application_no: str) -> ApplicationDetail:
    application = (
        Application.objects.select_related("programme")
        .filter(application_no=application_no)
        .first()
    )
    if application is None:
        raise ApiError("NOT_FOUND", "Not found.")
    documents = list(
        ApplicationDocument.objects.filter(application=application, is_current=True).order_by(
            "created_at"
        )
    )
    statuses = {row.kind: DocumentStatus(row.status) for row in documents}
    student = Student.objects.filter(application=application).first()  # None before enrolment
    return ApplicationDetail(
        id=application.id,
        application_no=application.application_no,
        status=application.status,
        version=application.version,
        programme_id=application.programme_id,
        intake_id=application.intake_id,
        enquiry_id=application.enquiry_id,
        full_name=application.full_name,
        date_of_birth=application.date_of_birth,
        mobile=application.mobile,
        email=application.email,
        address=application.address,
        pin_code=application.pin_code,
        class_12_percent=application.class_12_percent,
        guardian_name=application.guardian_name,
        guardian_relation=application.guardian_relation,
        guardian_email=application.guardian_email,
        guardian_mobile=application.guardian_mobile,
        owner_id=application.owner_id,
        applicant_user_id=application.applicant_user_id,
        recommended_by=application.recommended_by,
        recommended_at=application.recommended_at,
        rejection_reason=application.rejection_reason,
        query_note=application.query_note,
        waitlisted_at=application.waitlisted_at,
        mobile_verified_at=application.mobile_verified_at,
        not_eligible_reason=application.not_eligible_reason,
        documents=_checklist_documents(application, documents),
        missing_documents=domain.unverified_documents(
            application.programme.document_checklist, statuses
        ),
        eligibility=_latest_rule_results(application),
        next_action=_next_action(application, statuses),
        names_to_check=domain.names_to_check(
            application.full_name,
            {row.kind: row.name_on_document for row in documents if row.name_on_document},
        ),
        student_id=student.id if student else None,
        student_no=student.student_no if student else None,
        last_reminder_at=application.last_reminder_at,
        section_id=student.section_id if student else None,
        offer=_offer_part(application),
    )


def _offer_part(application: Application) -> OfferPart | None:
    """S2-5, S10-2: the application's offer (one at most: an offer never returns to
    eligible, REQ-ADM-11), with its section and seat hold; None before the offer."""
    offer = (
        Offer.objects.select_related("section", "seat_hold")
        .filter(application=application)
        .order_by("-created_at", "-id")
        .first()
    )
    if offer is None:
        return None
    return OfferPart(
        offer_id=offer.id,
        section_id=offer.section_id,
        section_name=offer.section.name,
        reply_by=offer.reply_by,
        seat_hold_expires_at=offer.seat_hold.expires_at,
    )


def _latest_rule_results(application: Application) -> list[RuleView]:
    """REQ-ADM-08: each rule with its latest result; an evaluation after a query (D-30)
    replaces the earlier one, which stays stored."""
    latest: dict[str, RuleView] = {}
    for row in application.eligibility_results.order_by("created_at", "id"):
        latest[row.rule] = RuleView(row.rule, row.value, row.result)
    return list(latest.values())


def applications_page(
    *,
    page_size: int,
    cursor: str | None,
    status: str | None = None,
    stage: domain.Stage | None = None,
    programme_id: uuid.UUID | None = None,
    intake_id: uuid.UUID | None = None,
    owner_id: uuid.UUID | None = None,
    applicant_user_id: uuid.UUID | None = None,
    text: str | None = None,
    waiting_days_gt: int | None = None,
    waitlisted: bool | None = None,
    stuck: bool = False,
) -> tuple[list[ApplicationSummary], str | None]:
    """docs/03 §5.2 "Application list": filters status, stage (D-44), programme, intake,
    owner, q (name or number), waiting_days_gt, waitlisted and stuck (D-54); every filter
    given applies (R53, R60). `applicant_user_id` limits an applicant or student to their
    own (TR-SEC-04), and their rows carry no owner name and no officer's line (R21).

    `waitlisted=True` gives the waiting list (eligible applications with waitlisted_at),
    oldest first per intake (lock L52(h)), paged like every list (TR-API-02). Waiting days
    use real time (L52(i)).
    """
    now = timezone.now()
    rows = Application.objects.select_related("programme")
    if status is not None:
        rows = rows.filter(status=status)
    if stage is not None:
        rows = rows.filter(_stage_filter(stage))
    if programme_id is not None:
        rows = rows.filter(programme_id=programme_id)
    if intake_id is not None:
        rows = rows.filter(intake_id=intake_id)
    if owner_id is not None:
        rows = rows.filter(owner_id=owner_id)
    if applicant_user_id is not None:
        rows = rows.filter(applicant_user_id=applicant_user_id)
    if text:
        rows = rows.filter(Q(full_name__icontains=text) | Q(application_no__icontains=text))
    if waiting_days_gt is not None:
        rows = rows.filter(_waited_more_than(waiting_days_gt, now))
    if stuck:  # D-54: open applications that waited longer than the threshold
        rows = rows.filter(_waited_more_than(stuck_after_days(), now))
        rows = rows.filter(status__in=domain.STUCK_STATUSES)
    if waitlisted is False:
        rows = rows.filter(waitlisted_at__isnull=True)
    if waitlisted:
        rows = rows.filter(status=ApplicationStatus.ELIGIBLE, waitlisted_at__isnull=False)
        found, next_cursor = _waiting_list_page(rows, page_size=page_size, cursor=cursor)
    else:
        page = paginate(rows, page_size=page_size, cursor=cursor)
        found, next_cursor = page.items, page.next_cursor
    own_rows = applicant_user_id is not None
    owners = account_selectors.user_contacts({row.owner_id for row in found})  # call 6c
    students = {  # Student S2: (student_id, student_no) by application
        row[0]: row[1:]
        for row in Student.objects.filter(application__in=found).values_list(
            "application_id", "id", "student_no"
        )
    }
    items = []
    for application in found:
        statuses = document_statuses(application.pk)
        owner = owners.get(application.owner_id)
        student_id, student_no = students.get(application.pk, (None, None))
        items.append(
            ApplicationSummary(
                application_no=application.application_no,
                full_name=application.full_name,
                status=application.status,
                stage=domain.stage_of(
                    ApplicationStatus(application.status),
                    waitlisted=application.waitlisted_at is not None,
                ),
                waiting_days=domain.waiting_days(application.status_changed_at, now),
                next_action=_next_action(application, statuses),
                officer_next_action=None
                if own_rows
                else _officer_next_action(application, statuses),
                owner_id=application.owner_id,
                owner_name=None if own_rows or owner is None else owner.full_name,
                programme_id=application.programme_id,
                intake_id=application.intake_id,
                recommended=application.recommended_by is not None,
                last_reminder_at=application.last_reminder_at,
                student_id=student_id,
                student_no=student_no,
            )
        )
    return items, next_cursor


def _stage_filter(stage: domain.Stage) -> Q:
    """D-44 as a query: every (status, waiting-list flag) pair whose stage is `stage`."""
    condition = Q()
    for status in ApplicationStatus:
        for waitlisted in (False, True):
            if domain.stage_of(status, waitlisted=waitlisted) == stage:
                condition |= Q(status=status, waitlisted_at__isnull=not waitlisted)
    return condition


def _waited_more_than(days: int, now: datetime) -> Q:
    """Lock L52(i): whole days > n means at least n + 1 days since the status was set."""
    return Q(status_changed_at__lte=now - timedelta(days=days + 1))


def stuck_after_days() -> int:
    """D-54, R20, R61: the approved `admissions.stuck_after_days`, else 7."""
    try:
        value = get_setting(STUCK_AFTER_DAYS_SETTING).value
    except SettingMissing:
        value = None
    return domain.stuck_after_days(value)


def _officer_next_action(application: Application, statuses: dict[str, DocumentStatus]) -> str:
    checklist = application.programme.document_checklist
    return domain.officer_next_action(
        ApplicationStatus(application.status),
        missing=[kind for kind in checklist if kind not in statuses],
        returned=[kind for kind in checklist if statuses.get(kind) == DocumentStatus.RETURNED],
        to_verify=[kind for kind in checklist if statuses.get(kind) == DocumentStatus.UPLOADED],
        recommended=application.recommended_by is not None,
    )


def _waiting_list_page(
    rows: QuerySet[Application], *, page_size: int, cursor: str | None
) -> tuple[list[Application], str | None]:
    """TR-API-02 for the waiting list: ordered by intake, then oldest first (L52(h)). The
    cursor names the last row of the page: its intake, waitlisted_at and id."""
    rows = rows.order_by("intake_id", "waitlisted_at", "id")
    if cursor:
        intake_id, waitlisted_at, row_id = _decode_waiting_cursor(cursor)
        rows = rows.filter(
            Q(intake_id__gt=intake_id)
            | Q(intake_id=intake_id, waitlisted_at__gt=waitlisted_at)
            | Q(intake_id=intake_id, waitlisted_at=waitlisted_at, id__gt=row_id)
        )
    found = list(rows[: page_size + 1])  # one extra row tells whether a next page exists
    if len(found) <= page_size:
        return found, None
    last = found[page_size - 1]
    assert last.waitlisted_at is not None  # the filter above keeps waiting rows only
    raw = f"{last.intake_id}|{last.waitlisted_at.isoformat()}|{last.id}"
    return found[:page_size], base64.urlsafe_b64encode(raw.encode()).decode()


def _decode_waiting_cursor(cursor: str) -> tuple[uuid.UUID, datetime, uuid.UUID]:
    try:
        intake_id, waitlisted_at, row_id = base64.urlsafe_b64decode(cursor).decode().split("|")
        return uuid.UUID(intake_id), datetime.fromisoformat(waitlisted_at), uuid.UUID(row_id)
    except (ValueError, binascii.Error, UnicodeDecodeError):
        raise ApiError(
            "MALFORMED_REQUEST",
            "The cursor is not valid. Start again without one.",
            fields=[{"name": "cursor", "problem": "not a cursor from this API"}],
        ) from None


def offer_view(offer_id: uuid.UUID) -> OfferView:
    offer = Offer.objects.select_related("application", "section", "seat_hold").get(pk=offer_id)
    return OfferView(
        offer_id=offer.id,
        application_id=offer.application_id,
        application_no=offer.application.application_no,
        status=offer.application.status,
        section_id=offer.section_id,
        section_name=offer.section.name,
        reply_by=offer.reply_by,
        seat_hold_expires_at=offer.seat_hold.expires_at,
    )


# --- Lists for the website's screens (decision note 013, K-44) --------------------------


@dataclass(frozen=True)
class Assignee:
    """W-03: an active admissions officer, for the owner picker (no email)."""

    id: uuid.UUID
    full_name: str


@dataclass(frozen=True)
class IntakeView:
    id: uuid.UUID
    label: str
    year: int
    is_open: bool


@dataclass(frozen=True)
class ProgrammeView:
    """S9-6, S1-3, S8-9: a programme with its intakes; `department` is a label (D-53)."""

    id: uuid.UUID
    code: str
    name: str
    document_checklist: list[str]
    department: str | None
    intakes: list[IntakeView]


@dataclass(frozen=True)
class SectionSeats:
    """S2-3, S8-9: a section with its seats (REQ-ADM-13)."""

    id: uuid.UUID
    name: str
    programme_id: uuid.UUID
    intake_id: uuid.UUID
    capacity: int
    enrolled: int
    active_holds: int
    free_seats: int


def assignees_page(*, page_size: int, cursor: str | None) -> tuple[list[Assignee], str | None]:
    """W-03, R54: the active admissions officers of this organisation (call R3), ordered by
    full name, then id. The list is sorted again here, so that the cursor (the last row's
    full name and id) compares exactly as the order does."""
    officers = sorted(
        (
            Assignee(id=contact.user_id, full_name=contact.full_name)
            for contact in account_selectors.users_with_role(OFFICER_ROLE)
        ),
        key=lambda officer: (officer.full_name, officer.id),
    )
    if cursor:
        after = _decode_name_cursor(cursor)
        officers = [officer for officer in officers if (officer.full_name, officer.id) > after]
    if len(officers) <= page_size:
        return officers, None
    last = officers[page_size - 1]
    raw = f"{last.id}|{last.full_name}"
    return officers[:page_size], base64.urlsafe_b64encode(raw.encode()).decode()


def _decode_name_cursor(cursor: str) -> tuple[str, uuid.UUID]:
    try:
        row_id, full_name = base64.urlsafe_b64decode(cursor).decode().split("|", 1)
        return full_name, uuid.UUID(row_id)
    except (ValueError, binascii.Error, UnicodeDecodeError):
        raise ApiError(
            "MALFORMED_REQUEST",
            "The cursor is not valid. Start again without one.",
            fields=[{"name": "cursor", "problem": "not a cursor from this API"}],
        ) from None


def application_counts(
    *,
    programme_id: uuid.UUID | None = None,
    intake_id: uuid.UUID | None = None,
    department: str | None = None,
) -> dict[str, int]:
    """S1-1, D-44, R23: the number of applications in each stage, in stage order. One query
    groups by status and counts the waiting-list entries of each status."""
    rows = Application.objects.all()
    if programme_id is not None:
        rows = rows.filter(programme_id=programme_id)
    if intake_id is not None:
        rows = rows.filter(intake_id=intake_id)
    if department:
        rows = rows.filter(programme__department=department)  # exact match (D-53)
    groups = rows.values("status").annotate(
        total=Count("id"), waiting=Count("id", filter=Q(waitlisted_at__isnull=False))
    )
    counts = dict.fromkeys(domain.Stage, 0)
    for group in groups:
        status = ApplicationStatus(group["status"])
        counts[domain.stage_of(status, waitlisted=True)] += group["waiting"]
        counts[domain.stage_of(status, waitlisted=False)] += group["total"] - group["waiting"]
    return {stage.value: count for stage, count in counts.items()}


def programmes_page(
    *, page_size: int, cursor: str | None, department: str | None = None
) -> tuple[list[ProgrammeView], str | None]:
    """S9-6, S1-3, S8-9: programmes with their intakes, oldest first (TR-API-02); the
    department filter is an exact match (D-53)."""
    rows = Programme.objects.prefetch_related("intakes")
    if department:
        rows = rows.filter(department=department)
    page = paginate(rows, page_size=page_size, cursor=cursor)
    return [
        ProgrammeView(
            id=row.id,
            code=row.code,
            name=row.name,
            document_checklist=list(row.document_checklist),
            department=row.department,
            intakes=[
                IntakeView(id=i.id, label=i.label, year=i.year, is_open=i.is_open)
                for i in sorted(row.intakes.all(), key=lambda i: (i.year, i.label))
            ],
        )
        for row in page.items
    ], page.next_cursor


def sections_page(
    *, page_size: int, cursor: str | None, now: datetime, intake_id: uuid.UUID | None = None
) -> tuple[list[SectionSeats], str | None]:
    """S2-3, S8-9: sections with capacity, enrolled, active holds at business time `now`
    (D-19) and free seats (REQ-ADM-13), oldest first (TR-API-02)."""
    rows = Section.objects.select_related("intake")
    if intake_id is not None:
        rows = rows.filter(intake_id=intake_id)
    page = paginate(rows, page_size=page_size, cursor=cursor)
    items = []
    for row in page.items:
        enrolled = enrolled_count(row.id)
        holds = active_hold_count(row.id, now)
        items.append(
            SectionSeats(
                id=row.id,
                name=row.name,
                programme_id=row.intake.programme_id,
                intake_id=row.intake_id,
                capacity=row.capacity,
                enrolled=enrolled,
                active_holds=holds,
                free_seats=domain.free_seats(row.capacity, enrolled, holds),
            )
        )
    return items, page.next_cursor


# --- For other modules (decision note 001; plan Revision 1 §4, L34) ---------------------


def _section_view(section: Section) -> SectionView:
    return SectionView(
        section_id=section.id,
        name=section.name,
        programme_id=section.intake.programme_id,
        intake_id=section.intake_id,
        capacity=section.capacity,
        enrolled=enrolled_count(section.id),
    )


def programme_intake_ids(code: str, label: str) -> tuple[uuid.UUID | None, uuid.UUID | None]:
    """K-16 (the evaluation loader): the ids of the programme with this code and of its
    intake with this label. (None, None) when this organisation has no such programme;
    (programme_id, None) when the programme has no such intake."""
    programme_id = Programme.objects.filter(code=code).values_list("id", flat=True).first()
    if programme_id is None:
        return None, None
    intake_id = (
        Intake.objects.filter(programme_id=programme_id, label=label)
        .values_list("id", flat=True)
        .first()
    )
    return programme_id, intake_id


def sections(intake_id: uuid.UUID | None = None) -> list[SectionView]:
    """Call 7: the organisation's sections by name, or one intake's."""
    rows = Section.objects.select_related("intake").order_by("name")
    if intake_id is not None:
        rows = rows.filter(intake_id=intake_id)
    return [_section_view(row) for row in rows]


def section(section_id: uuid.UUID) -> SectionView | None:
    """Call 7: None when it does not exist in this organisation (L34)."""
    row = Section.objects.select_related("intake").filter(pk=section_id).first()
    return None if row is None else _section_view(row)


def section_sizes(section_ids: Iterable[uuid.UUID]) -> dict[uuid.UUID, int]:
    """Call 10a: enrolled students per section (REQ-TT-01); unknown IDs are left out."""
    ids = list(section_ids)
    sizes = dict.fromkeys(Section.objects.filter(pk__in=ids).values_list("id", flat=True), 0)
    for section_id in Student.objects.filter(section_id__in=ids).values_list(
        "section_id", flat=True
    ):
        sizes[section_id] += 1
    return sizes


def _student_view(student: Student) -> StudentView:
    return StudentView(
        student_id=student.id,
        student_no=student.student_no,
        application_id=student.application_id,
        section_id=student.section_id,
        user_id=student.application.applicant_user_id,
        full_name=student.application.full_name,
        date_of_birth=student.application.date_of_birth,
    )


def students_in_sections(section_ids: Iterable[uuid.UUID]) -> list[StudentView]:
    """Call 10b: in student-number order (REQ-GEN-01); unknown IDs are left out."""
    rows = (
        Student.objects.select_related("application")
        .filter(section_id__in=list(section_ids))
        .order_by("student_no")
    )
    return [_student_view(row) for row in rows]


def student_summary(student_id: uuid.UUID) -> StudentSummary | None:
    """Call 12: None when the student does not exist in this organisation (L34)."""
    row = Student.objects.select_related("application", "section").filter(pk=student_id).first()
    if row is None:
        return None
    return StudentSummary(
        student_id=row.id,
        student_no=row.student_no,
        full_name=row.application.full_name,
        date_of_birth=row.application.date_of_birth,
        section_id=row.section_id,
        section_name=row.section.name,
        user_id=row.application.applicant_user_id,
        application_id=row.application_id,
    )


def dates_of_birth(application_ids: Iterable[uuid.UUID]) -> dict[uuid.UUID, date]:
    """Call 13 (L41): each application's date of birth; unknown IDs are left out."""
    rows = Application.objects.filter(pk__in=list(application_ids))
    return dict(rows.values_list("id", "date_of_birth"))


def section_of_student_user(user_id: uuid.UUID) -> uuid.UUID | None:
    """Call 10c: the section of the student who signs in as user_id; None if not a student."""
    return (
        Student.objects.filter(application__applicant_user_id=user_id)
        .values_list("section_id", flat=True)
        .first()
    )


def application_for_guardian(application_id: uuid.UUID) -> GuardianApplicationView | None:
    """Call 11 (D-01, REQ-COM-01): None when it does not exist in this organisation."""
    application = Application.objects.filter(pk=application_id).first()
    if application is None:
        return None
    student_id = (
        Student.objects.filter(application=application).values_list("id", flat=True).first()
    )
    return GuardianApplicationView(
        application_id=application.id,
        application_no=application.application_no,
        applicant_user_id=application.applicant_user_id,
        date_of_birth=application.date_of_birth,
        guardian_name=application.guardian_name,
        guardian_relation=application.guardian_relation,
        guardian_email=application.guardian_email,
        guardian_mobile=application.guardian_mobile,
        status=application.status,
        student_id=student_id,
    )
