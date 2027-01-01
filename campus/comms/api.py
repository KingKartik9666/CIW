"""ParentConnect endpoints (docs/03 §5.2, row "Comms"), shown in Swagger under the tag "comms".

Mounted once in campus/config/api.py (decision note 001). Each endpoint declares its
permission with auth=Permission(...) from campus.accounts.permissions (TR-SEC-03); errors use
the one body of TR-API-06 with the codes of docs/03 §5.1.
"""

import uuid
from dataclasses import replace
from datetime import date, datetime, time
from decimal import Decimal
from typing import Literal

from django.http import HttpRequest
from ninja import Field, Query, Router, Schema, Status
from pydantic import ConfigDict

from campus.accounts.permissions import (
    Capability,
    Permission,
    Scope,
    check_object_access,
    has_permission,
    signed_in_user,
)
from campus.comms import selectors, services
from campus.comms.selectors import (
    NOTICE_STATUSES,
    ConsentView,
    GuardianView,
    LinkView,
    NoticeView,
)
from campus.core import clock
from campus.core.audit import record_audit
from campus.core.errors import ApiError, ErrorOut
from campus.core.locking import IF_MATCH_HEADER, parse_if_match, read_if_match
from campus.core.models import ActorType
from campus.core.money import rupees
from campus.core.pagination import PageParams, check_filters
from campus.finance.selectors import LedgerView
from campus.timetable.selectors import PublishedTimetable

router = Router(tags=["comms"])


class LinkOut(Schema):
    """A guardian link. `verified` is true while `verified_email` is the guardian's current
    address (REQ-COM-01, D-14); `paused` is true once the student is 18 (lock L41)."""

    id: uuid.UUID
    guardian_id: uuid.UUID
    application_id: uuid.UUID
    student_id: uuid.UUID | None
    relation: str
    verified: bool
    paused: bool
    verified_email: str
    verified_at: datetime | None
    verified_by: uuid.UUID | None
    version: int


@router.post(
    "/guardian-links/{link_id}/verify",
    auth=Permission(Capability.GUARDIAN_CONTACTS),
    response={200: LinkOut, 401: ErrorOut, 403: ErrorOut, 404: ErrorOut, 409: ErrorOut},
    summary="Verify a guardian link with the guardian's email (REQ-COM-01, D-14)",
)
def verify_guardian_link(request: HttpRequest, link_id: uuid.UUID) -> LinkView:
    """Staff verify the guardian's current email address together with the link; messages
    about the student may go to the guardian only after this (REQ-COM-01). A link already
    verified with the current address is answered as it is, and nothing changes (decision
    note 016).

    - 403 `FORBIDDEN`: only staff verify links (L-13); applicants, students and guardians hold
      "Guardian contacts" for their own records only (docs/02 §3).
    - 404 `NOT_FOUND`: no such link in your organisation (TR-API-07).
    - 409 `VERSION_CHANGED`: an `If-Match` was sent and the link has changed since (L53).
    """
    user = signed_in_user(request)
    # Scope.ALL only: no check is given for "own", so own-scope roles are refused (TR-SEC-04).
    check_object_access(
        user,
        Capability.GUARDIAN_CONTACTS,
        {},
        object_type="guardian_link",
        object_id=link_id,
    )
    # Lock L53: If-Match is optional on action routes and checked when it is sent.
    seen_version = parse_if_match(request.headers.get(IF_MATCH_HEADER))
    return services.verify_link(link_id=link_id, actor_id=user.id, seen_version=seen_version)


class LinkPage(Schema):
    items: list[LinkOut]
    next_cursor: str | None


@router.get(
    "/guardian-links",
    auth=Permission(Capability.GUARDIAN_CONTACTS),
    response={200: LinkPage, 400: ErrorOut, 401: ErrorOut, 403: ErrorOut},
    summary="List the guardian links of an application or a student (REQ-COM-01)",
)
def list_guardian_links(
    request: HttpRequest,
    page: Query[PageParams],
    application_id: uuid.UUID | None = None,
    student_id: uuid.UUID | None = None,
) -> dict[str, object]:
    """Staff (admissions officer, registrar, accounts officer) see the links of one
    application or one student, oldest first and a page at a time (TR-API-02), with whether
    each is verified (gates addendum 9 D21).

    - 400 `MALFORMED_REQUEST`: give `application_id` or `student_id`.
    - 400 `UNKNOWN_FILTER`: any other query parameter (TR-API-02).
    - 403 `FORBIDDEN`: applicants, students and guardians (L-13).
    """
    user = signed_in_user(request)
    check_filters(request, allowed=["application_id", "student_id"])
    # Scope ALL only: the own-scope roles (applicant, student, guardian) are refused (L-13).
    check_object_access(
        user, Capability.GUARDIAN_CONTACTS, {}, object_type="guardian_link", object_id=None
    )
    if application_id is None and student_id is None:
        raise ApiError(
            "MALFORMED_REQUEST",
            "Give application_id or student_id.",
            fields=[{"name": "application_id", "problem": "or student_id: one is required"}],
        )
    result = selectors.links_for(
        application_id=application_id,
        student_id=student_id,
        page_size=page.page_size,
        cursor=page.cursor,
    )
    return {"items": result.items, "next_cursor": result.next_cursor}


class LinkIn(Schema):
    model_config = ConfigDict(extra="forbid")

    application_id: uuid.UUID
    guardian_user_id: uuid.UUID  # D-24: the guardian's existing account


@router.post(
    "/guardian-links",
    auth=Permission(Capability.GUARDIAN_CONTACTS),
    response={
        201: LinkOut,
        400: ErrorOut,
        401: ErrorOut,
        403: ErrorOut,
        404: ErrorOut,
        409: ErrorOut,
    },
    summary="Link the application's declared guardian to their account (REQ-COM-01, D-24)",
)
def create_guardian_link(request: HttpRequest, body: LinkIn) -> Status[LinkView]:
    """Staff link the guardian named on the application (D-01); the link starts unverified.
    It names the guardian's existing account: if there is none, the admissions officer
    creates it first through `POST /admin/users` (D-24, D-40); this route creates none.

    - 400 `MALFORMED_REQUEST`: no `guardian_user_id`, an account without the guardian role
      (both name `guardian_user_id`), or an application with no declared guardian (names
      `application_id`).
    - 403 `FORBIDDEN`: applicants, students and guardians (L-13).
    - 404 `NOT_FOUND`: no such application or account in your organisation (TR-API-07).
    - 409 `POSSIBLE_DUPLICATE`: this guardian is already linked, or another guardian has
      the declared email address.
    """
    user = signed_in_user(request)
    # Scope ALL only: the own-scope roles (applicant, student, guardian) are refused (L-13).
    check_object_access(
        user, Capability.GUARDIAN_CONTACTS, {}, object_type="guardian_link", object_id=None
    )
    link = services.create_link(
        application_id=body.application_id,
        guardian_user_id=body.guardian_user_id,
        facts=selectors.application_facts(body.application_id),  # call 11
        actor_id=user.id,
    )
    return Status(201, link)


class ConsentIn(Schema):
    model_config = ConfigDict(extra="forbid")

    link_id: uuid.UUID
    topic: str
    granted: bool


class ConsentOut(Schema):
    """One stored consent entry; the newest entry for a topic counts (decision note 003)."""

    id: uuid.UUID
    link_id: uuid.UUID
    seq: int
    topic: str
    granted: bool
    given_by: str
    notice_version: str
    recorded_at: datetime


@router.post(
    "/consents",
    auth=Permission(Capability.CONSENTS_GIVE),
    response={
        201: ConsentOut,
        400: ErrorOut,
        401: ErrorOut,
        403: ErrorOut,
        404: ErrorOut,
        409: ErrorOut,
    },
    summary="Record consent for one topic on a guardian link (REQ-COM-02, REQ-COM-03)",
)
def give_consent(request: HttpRequest, body: ConsentIn) -> Status[ConsentView]:
    """The guardian records consent on their own link; the student, or the applicant during
    the application (D-01), records it from 18 (docs/02 §3). The person is told the approved
    consent text, whose revision is stored with the entry (lock L57(e)). Checked in this
    order (lock L57(i)):

    - 404 `NOT_FOUND`: not your link, or no such link (TR-API-07).
    - 403 `FORBIDDEN`: a student or applicant under 18.
    - 409 `LINK_NOT_VERIFIED`: staff have not verified the link yet (REQ-COM-02).
    - 400 `MALFORMED_REQUEST`: an unknown topic.
    """
    user = signed_in_user(request)
    found = selectors.link_guardian_user(body.link_id)
    guardian_user_id, application_id = found if found is not None else (None, None)

    def own_application() -> bool:
        facts = None if application_id is None else selectors.application_facts(application_id)
        return facts is not None and facts.applicant_user_id == user.id

    check_object_access(
        user,
        Capability.CONSENTS_GIVE,
        {
            Scope.OWN: lambda: guardian_user_id == user.id,
            Scope.OWN_18_PLUS: own_application,  # the age is the service's 403, after this
        },
        object_type="guardian_link",
        object_id=body.link_id,
        hide_as_not_found=True,
    )
    assert application_id is not None  # the check above passed, so the link exists
    given_by: Literal["guardian", "student"] = (
        "guardian" if guardian_user_id == user.id else "student"
    )
    facts = selectors.application_facts(application_id)
    if facts is None:  # the application left the organisation's view (TR-API-07)
        raise ApiError("NOT_FOUND", "Not found.")
    consent = services.record_consent(
        link_id=body.link_id,
        topic=body.topic,
        granted=body.granted,
        given_by=given_by,
        notice_version=services.consent_notice_version(),
        date_of_birth=facts.date_of_birth,
        actor_id=user.id,
    )
    return Status(201, consent)


class ConsentStateOut(Schema):
    """One topic and whether it is consented now (Guardian A, Student S4; 013)."""

    topic: str
    granted: bool


class OwnLinkOut(Schema):
    """013 Student S4: no email or mobile of the guardian (docs/03 §5.2)."""

    link_id: uuid.UUID
    guardian_full_name: str
    relation: str
    verified: bool  # REQ-COM-01: consent is recorded only on a verified link
    paused: bool  # lock L41
    can_consent: bool  # 18 or over on the business date (docs/02 §3, D-01)
    consents: list[ConsentStateOut]


@router.get(
    "/me/guardian-links",
    auth=Permission(Capability.CONSENTS_GIVE),
    response={200: list[OwnLinkOut], 400: ErrorOut, 401: ErrorOut, 403: ErrorOut, 404: ErrorOut},
    summary="Your own guardian links and their consents (013 Student S4, REQ-COM-03, D-01)",
)
def my_guardian_links(request: HttpRequest) -> list[selectors.OwnLinkView]:
    """An applicant or student sees the guardian links of their own applications, what is
    consented now and whether they may consent themselves (from 18; REQ-COM-03, D-01).

    - 400 `UNKNOWN_FILTER`: this list takes no query parameter.
    - 403 `FORBIDDEN`: staff.
    - 404 `NOT_FOUND`: guardians, who give consent through their own links (owner ruling K-92).
    """
    user = signed_in_user(request)
    check_filters(request, allowed=[])
    # Only the scope applicants and students hold (docs/02 §3); the guardian's own scope is
    # for their own links and is refused here as not found (K-92), with an audit row
    # (TR-SEC-09).
    check_object_access(
        user,
        Capability.CONSENTS_GIVE,
        {Scope.OWN_18_PLUS: lambda: True},
        object_type="guardian_link",
        object_id=None,
        hide_as_not_found=True,
    )
    return selectors.own_guardian_links(user.id, now=clock.now())


class ConsentNoticeOut(Schema):
    """The approved consent text; `notice_version` is what `POST /consents` stores now
    (lock L57(e))."""

    text: str
    revision: int
    notice_version: str


@router.get(
    "/consents/notice",
    auth=Permission(Capability.CONSENTS_GIVE),
    response={200: ConsentNoticeOut, 401: ErrorOut, 403: ErrorOut, 404: ErrorOut},
    summary="The approved consent text and its revision (REQ-COM-02; 013 Guardian B, Student S5)",
)
def consent_text(request: HttpRequest) -> selectors.ConsentNoticeView:
    """What the person who consents is told (REQ-COM-02, lock L57(e); K-44 R19).

    - 403 `FORBIDDEN`: only applicants, students and guardians give consent (docs/02 §3).
    - 404 `NOT_FOUND`: no consent text is approved yet.
    """
    found = selectors.consent_notice()
    if found is None:
        raise ApiError("NOT_FOUND", "No approved consent text.")
    return found


class GuardianOut(Schema):
    """A guardian's contact (docs/02 §4.1). `version` goes back in If-Match (TR-API-03)."""

    id: uuid.UUID
    full_name: str
    email: str
    mobile: str
    user_id: uuid.UUID
    version: int


class GuardianPatchIn(Schema):
    """Send only what changes (D-34)."""

    model_config = ConfigDict(extra="forbid")

    email: str | None = None
    mobile: str | None = Field(default=None, max_length=20)


@router.patch(
    "/guardians/{guardian_id}",
    auth=Permission(Capability.GUARDIAN_CONTACTS),
    response={
        200: GuardianOut,
        400: ErrorOut,
        401: ErrorOut,
        403: ErrorOut,
        404: ErrorOut,
        409: ErrorOut,
    },
    summary="Change a guardian's email or mobile; every link becomes unverified (D-34)",
)
def update_guardian(
    request: HttpRequest, guardian_id: uuid.UUID, body: GuardianPatchIn
) -> GuardianView:
    """Staff change the guardian's email address or mobile number. The old and new values
    go into the audit history, and every link of the guardian becomes unverified until
    staff verify it again (REQ-COM-01, D-14, D-34).

    - 400 `MALFORMED_REQUEST`: no `If-Match` header (TR-API-03), a blank email, or nothing
      to change.
    - 403 `FORBIDDEN`: applicants, students and guardians (L-13).
    - 404 `NOT_FOUND`: no such guardian in your organisation (TR-API-07).
    - 409 `VERSION_CHANGED`: someone changed the guardian after you loaded it.
    """
    user = signed_in_user(request)
    # Scope ALL only: the own-scope roles (applicant, student, guardian) are refused (L-13).
    check_object_access(
        user, Capability.GUARDIAN_CONTACTS, {}, object_type="guardian", object_id=guardian_id
    )
    seen_version = read_if_match(request)
    return services.update_guardian(
        guardian_id=guardian_id,
        seen_version=seen_version,
        email=body.email,
        mobile=body.mobile,
        actor_id=user.id,
    )


class GuardianLinkOut(Schema):
    id: uuid.UUID
    application_id: uuid.UUID
    student_id: uuid.UUID | None
    relation: str
    verified: bool  # REQ-COM-01, D-14


class GuardianDetailOut(Schema):
    """013 W-10, K-49 R64: the guardian's contact and each link's `verified` flag."""

    id: uuid.UUID
    full_name: str
    email: str
    mobile: str
    links: list[GuardianLinkOut]


@router.get(
    "/guardians/{guardian_id}",
    auth=Permission(Capability.GUARDIAN_CONTACTS),
    response={200: GuardianDetailOut, 401: ErrorOut, 403: ErrorOut, 404: ErrorOut},
    summary="A guardian's name, email, mobile and links, to contact them (013 W-10, REQ-COM-01)",
)
def guardian_contact(request: HttpRequest, guardian_id: uuid.UUID) -> selectors.GuardianDetailView:
    """Staff (admissions officer, registrar, accounts officer) read the contact to reach the
    guardian outside the app (013 W-10). Reads are not audited (K-44 R19).

    - 403 `FORBIDDEN`: applicants, students and guardians (L-13) and every other role.
    - 404 `NOT_FOUND`: no such guardian in your organisation (TR-API-07).
    """
    user = signed_in_user(request)
    # Scope ALL only: the own-scope roles (applicant, student, guardian) are refused (L-13).
    check_object_access(
        user, Capability.GUARDIAN_CONTACTS, {}, object_type="guardian", object_id=guardian_id
    )
    found = selectors.guardian_detail(guardian_id)
    if found is None:
        raise ApiError("NOT_FOUND", "Not found.")
    return found


# --- The guardian portal (REQ-COM-11, lock L43) --------------------------------------------------


class PortalStudentOut(Schema):
    """A linked student and the topics the guardian may see now (REQ-COM-02, REQ-COM-03).
    Guardian A (013; docs/03 §5.2 notes): the link, whether it is paused (lock L41) and each
    topic's state, in the order of REQ-COM-02's topics."""

    student_id: uuid.UUID
    full_name: str
    relation: str
    topics: list[str]
    link_id: uuid.UUID
    paused: bool
    consents: list[ConsentStateOut]


def _guardian(request: HttpRequest) -> uuid.UUID:
    """The signed-in guardian's account. Lock L43: the guardian portal admits only the
    guardian role; anyone else gets 403 and an audit row (TR-SEC-09)."""
    user = signed_in_user(request)
    if "guardian" not in user.roles:
        record_audit(
            organization_id=user.organization_id,
            actor_type=ActorType.PERSON,
            actor_id=user.id,
            action="access_denied",
            object_type="guardian_portal",
            reason="needs the guardian role",
        )
        raise ApiError("FORBIDDEN", "Only guardians use the guardian portal.")
    return user.id


@router.get(
    "/guardian/students",
    auth=Permission(Capability.SIGNED_IN),
    response={200: list[PortalStudentOut], 401: ErrorOut, 403: ErrorOut},
    summary="The students linked to you, with the topics you may see (REQ-COM-11)",
)
def guardian_students(request: HttpRequest) -> list[selectors.PortalStudent]:
    """Only students linked to you through a verified link (REQ-COM-01), each with the
    topics consented now.

    - 403 `FORBIDDEN`: only guardians (lock L43).
    """
    return selectors.guardian_students(_guardian(request), now=clock.now())


class PortalInstalmentOut(Schema):
    id: uuid.UUID
    number: int
    amount: Decimal
    amount_due: Decimal
    due_date: date
    status: str


class PortalPaymentOut(Schema):
    payment_id: uuid.UUID
    value_date: date
    amount: Decimal
    allocated: Decimal  # given to this plan, credit included, net of reversals
    status: str
    receipt_numbers: list[str]


class PortalReceiptOut(Schema):
    number: str
    amount: Decimal
    issued_at: datetime


class PortalFeesOut(Schema):
    """REQ-FIN-17, AC-COM-05: the fields of the student's own full ledger (finance's ledger
    route), amounts as rupee strings next to the currency (L46)."""

    student_id: uuid.UUID
    fee_plan_id: uuid.UUID
    application_no: str
    currency: Literal["INR"] = "INR"
    total: Decimal
    scholarship: Decimal
    payable: Decimal
    deposit: Decimal
    balance: Decimal  # REQ-FIN-13
    instalments: list[PortalInstalmentOut]
    deposit_held: Decimal  # REQ-FIN-03
    credit: Decimal  # REQ-FIN-12, L51
    payments: list[PortalPaymentOut]
    receipts: list[PortalReceiptOut]


class PortalMeetingOut(Schema):
    """One meeting as call 15 gives it: course and teacher IDs (gates addendum 15 C6) and
    their names (W-22, D-45: read from call 15, no faculty call, K-44 R5; "" for an ID faculty
    does not know). `group_label` is a laboratory group, or "*" for the whole section."""

    day: int
    period: int
    starts_at: time
    ends_at: time
    hours: int
    course_id: uuid.UUID
    room_name: str
    teacher_id: uuid.UUID
    group_label: str
    course_name: str
    teacher_name: str


class PortalTimetableOut(Schema):
    """REQ-TT-08: the published version's meetings of the student's section."""

    number: int
    term: str
    meetings: list[PortalMeetingOut]


class PortalPageOut(Schema):
    """A linked student's page. `fees` and `timetable` are null unless that topic is
    consented now; `fees` is also null when the student has no fee plan (gates addendum 15
    C5), and `timetable` while nothing is published."""

    student_id: uuid.UUID
    full_name: str
    relation: str
    topics: list[str]
    link_id: uuid.UUID  # Guardian A, as on the list
    paused: bool
    consents: list[ConsentStateOut]
    fees: PortalFeesOut | None
    timetable: PortalTimetableOut | None


@router.get(
    "/guardian/students/{student_id}",
    auth=Permission(Capability.SIGNED_IN),
    response={200: PortalPageOut, 401: ErrorOut, 403: ErrorOut, 404: ErrorOut},
    summary="One linked student's page, showing only consented topics (REQ-COM-11, AC-COM-03, "
    "REQ-FIN-17, REQ-TT-08)",
)
def guardian_student(request: HttpRequest, student_id: uuid.UUID) -> PortalPageOut:
    """The link and the consent are decided before anything else is read (REQ-COM-11). With
    "fees" consented, the page shows the student's fee plan, payments and receipts
    (REQ-FIN-17, AC-COM-05); with "timetable" consented, the published meetings of the
    student's section (REQ-TT-08).

    - 403 `FORBIDDEN`: only guardians (lock L43).
    - 404 `NOT_FOUND`: a student you are not linked to through a verified link; the same
      answer as for a page that does not exist (TR-API-07).
    """
    guardian_id = _guardian(request)
    user = signed_in_user(request)
    page = selectors.guardian_student_page(
        guardian_id,
        student_id,
        now=clock.now(),
        may_see_fees=has_permission(user, Capability.FINANCE_VIEW),
        may_see_timetable=has_permission(user, Capability.TIMETABLE_READ),
    )
    if page is None:
        raise ApiError("NOT_FOUND", "Not found.")
    student = page.student
    return PortalPageOut(
        student_id=student.student_id,
        full_name=student.full_name,
        relation=student.relation,
        topics=student.topics,
        link_id=student.link_id,
        paused=student.paused,
        consents=[ConsentStateOut(topic=c.topic, granted=c.granted) for c in student.consents],
        fees=None if page.fees is None else _fees_out(page.fees),
        timetable=None if page.timetable is None else _timetable_out(page.timetable),
    )


def _timetable_out(published: PublishedTimetable) -> PortalTimetableOut:
    """Call 15's answer as it is, without the room's ID."""
    return PortalTimetableOut(
        number=published.number,
        term=published.term,
        meetings=[
            PortalMeetingOut(
                day=m.day,
                period=m.period,
                starts_at=m.starts_at,
                ends_at=m.ends_at,
                hours=m.hours,
                course_id=m.course_id,
                room_name=m.room_name,
                teacher_id=m.teacher_id,
                group_label=m.group_label,
                course_name=m.course_name,
                teacher_name=m.teacher_name,
            )
            for m in published.meetings
        ],
    )


def _fees_out(ledger: LedgerView) -> PortalFeesOut:
    """Call 14's answer in rupees (L46), as the student's own full ledger shows it."""
    plan = ledger.plan
    return PortalFeesOut(
        student_id=ledger.student_id,
        fee_plan_id=plan.fee_plan_id,
        application_no=plan.application_no,
        total=rupees(plan.total_paise),
        scholarship=rupees(plan.scholarship_paise),
        payable=rupees(plan.payable_paise),
        deposit=rupees(plan.deposit_paise),
        balance=rupees(ledger.balance_paise),
        instalments=[
            PortalInstalmentOut(
                id=i.instalment_id,
                number=i.number,
                amount=rupees(i.amount_paise),
                amount_due=rupees(i.amount_due_paise),
                due_date=i.due_date,
                status=i.status,
            )
            for i in plan.instalments
        ],
        deposit_held=rupees(ledger.deposit_held_paise),
        credit=rupees(ledger.credit_paise),
        payments=[
            PortalPaymentOut(
                payment_id=p.payment_id,
                value_date=p.value_date,
                amount=rupees(p.amount_paise),
                allocated=rupees(p.allocated_paise),
                status=p.status,
                receipt_numbers=list(p.receipt_numbers),
            )
            for p in ledger.payments
        ],
        receipts=[
            PortalReceiptOut(number=r.number, amount=rupees(r.amount_paise), issued_at=r.issued_at)
            for r in ledger.receipts
        ],
    )


# --- Notices (REQ-COM-04 to REQ-COM-10, D-25, lock L57(m)) --------------------------------------


class NoticePreviewIn(Schema):
    model_config = ConfigDict(extra="forbid")

    notice_id: uuid.UUID


class GuardianCountsOut(Schema):
    """`reason_labels` gives the words each reason shows (Staff N4, 013; docs/03 §5.2 notes)."""

    to_send: int
    not_sent: int
    reasons: dict[str, int]
    reason_labels: dict[str, str]


class NoticePreviewOut(Schema):
    """REQ-COM-04, AC-COM-01: guardians counted on their own; `recipients` counts everyone
    (D-25). `needs_approval` says whether your send would go to the registrar (REQ-COM-10)."""

    notice_id: uuid.UUID
    status: str
    recipients: int
    guardians: GuardianCountsOut
    needs_approval: bool


class NoticeSendOut(Schema):
    """202: `job_id` when the notice is sending, `approval_id` when it waits for the
    registrar (REQ-COM-10, D-07)."""

    job_id: uuid.UUID | None
    approval_id: uuid.UUID | None


class DeliveryOut(Schema):
    id: uuid.UUID
    recipient_kind: str
    status: str
    shown: str
    reason: str


class CopyOut(Schema):
    subject: str
    body: str
    delivered_at: datetime
    email: str


class NoticeOut(Schema):
    """Staff who send notices see `deliveries`; a recipient sees `own_copy`, their own in-app copy
    (D-25, lock L57(m)). Staff also see the rendered `subject` and `body`, the `placeholders`
    and the registrar's `approval_id` (Staff N2, N3; docs/03 §5.2 notes); for a recipient they
    are null. `topic` is as stored ("" for D-36's notice at 18, K-49 R65)."""

    id: uuid.UUID
    notice_type: str
    topic: str
    urgent: bool
    status: str
    version: int
    created_at: datetime
    deliveries: list[DeliveryOut] | None
    own_copy: CopyOut | None
    subject: str | None
    body: str | None
    placeholders: dict[str, str] | None
    approval_id: uuid.UUID | None


class NoticePage(Schema):
    items: list[NoticeOut]
    next_cursor: str | None


class NoticeComposeIn(Schema):
    """013 W-23, L-27: the notice type and the sections; no free text (unknown fields 400)."""

    model_config = ConfigDict(extra="forbid")

    notice_type: str
    section_ids: list[uuid.UUID] = Field(min_length=1)


@router.post(
    "/notices",
    auth=Permission(Capability.NOTICES_SEND),
    response={201: NoticeOut, 400: ErrorOut, 401: ErrorOut, 403: ErrorOut, 404: ErrorOut},
    summary="Draft the approved timetable change notice for chosen sections (013 W-23, D-57)",
)
def compose_notice(request: HttpRequest, body: NoticeComposeIn) -> Status[NoticeView]:
    """A draft of the approved `timetable_change` template for the sections you pick, to the
    people the automatic notice would reach (K-44 R18, K-49 R63). Then preview and send it as
    any draft; the consent is checked again as each message leaves (REQ-COM-05).

    - 400 `MALFORMED_REQUEST`: a type other than `timetable_change` (names `notice_type`), an
      unknown field or an empty `section_ids`, or sections with nobody to tell (names
      `section_ids`).
    - 403 `FORBIDDEN`: only staff who send notices (docs/02 §3).
    - 404 `NOT_FOUND`: a section not in your organisation (names `section_ids`), or no
      approved template (names `notice_type`).
    """
    user = signed_in_user(request)
    notice_id = services.compose_section_notice(
        notice_type=body.notice_type, section_ids=body.section_ids, actor_id=user.id
    )
    view = selectors.notice(notice_id)
    assert view is not None  # made in this request
    return Status(201, view)


@router.post(
    "/notices/preview",
    auth=Permission(Capability.NOTICES_SEND),
    response={200: NoticePreviewOut, 400: ErrorOut, 401: ErrorOut, 403: ErrorOut, 404: ErrorOut},
    summary="Preview who receives a notice and why others do not (REQ-COM-04, AC-COM-01)",
)
def preview_notice(request: HttpRequest, body: NoticePreviewIn) -> dict[str, object]:
    """Counts the guardians who would receive the draft now and, for the others, the reason
    (link not verified, no consent). The same check runs again as each message leaves
    (REQ-COM-05).

    - 403 `FORBIDDEN`: only staff who send notices (docs/02 §3).
    - 404 `NOT_FOUND`: no such notice in your organisation (TR-API-07).
    """
    user = signed_in_user(request)
    preview = selectors.notice_preview(
        body.notice_id, sender_is_registrar="registrar" in user.roles
    )
    if preview is None:
        raise ApiError("NOT_FOUND", "Not found.")
    return {
        "notice_id": preview.notice_id,
        "status": preview.status,
        "recipients": preview.recipients,
        "guardians": {
            "to_send": preview.to_send,
            "not_sent": preview.not_sent,
            "reasons": preview.reasons,
            "reason_labels": preview.reason_labels,
        },
        "needs_approval": preview.needs_approval,
    }


@router.post(
    "/notices/{notice_id}/send",
    auth=Permission(Capability.NOTICES_SEND),
    response={
        202: NoticeSendOut,
        400: ErrorOut,
        401: ErrorOut,
        403: ErrorOut,
        404: ErrorOut,
        409: ErrorOut,
    },
    summary="Send a draft notice, or ask the registrar to approve it (REQ-COM-10)",
)
def send_notice(request: HttpRequest, notice_id: uuid.UUID) -> Status[dict[str, object]]:
    """An urgent notice, or one to more than 100 people, waits for the registrar's approval
    unless the registrar sends it (D-33, D-43, L-19). Quiet hours, the weekly cap and the
    amount rule apply as each message leaves (REQ-COM-06 to REQ-COM-08).

    - 400 `MALFORMED_REQUEST`: a placeholder is empty; `fields` names each one.
    - 403 `FORBIDDEN`: only staff who send notices.
    - 404 `NOT_FOUND`: no such notice in your organisation.
    - 409 `INVALID_TRANSITION`: the notice is not a draft (REQ-GEN-06).
    """
    user = signed_in_user(request)
    job, approval = services.send_notice(
        notice_id=notice_id, actor_id=user.id, actor_roles=user.roles
    )
    return Status(
        202,
        {
            "job_id": None if job is None else job.id,
            "approval_id": None if approval is None else approval.id,
        },
    )


@router.get(
    "/notices",
    auth=Permission(Capability.NOTICES_SEND),
    response={200: NoticePage, 400: ErrorOut, 401: ErrorOut, 403: ErrorOut},
    summary="List notices, oldest first, optionally by status (REQ-COM-10, TR-API-02)",
)
def list_notices(
    request: HttpRequest, page: Query[PageParams], status: str | None = None
) -> dict[str, object]:
    """A page at a time (TR-API-02).

    - 400 `MALFORMED_REQUEST`: an unknown status; 400 `UNKNOWN_FILTER`: another filter.
    - 403 `FORBIDDEN`: only staff who send notices."""
    check_filters(request, allowed=["status"])
    if status is not None and status not in NOTICE_STATUSES:
        raise ApiError(
            "MALFORMED_REQUEST",
            "Unknown status.",
            fields=[{"name": "status", "problem": f"Use one of: {', '.join(NOTICE_STATUSES)}."}],
        )
    result = selectors.notices(status=status, page_size=page.page_size, cursor=page.cursor)
    return {"items": result.items, "next_cursor": result.next_cursor}


class MyNoticeOut(Schema):
    """One delivered in-app copy (013 W-21); `notice_id` opens `GET /notices/{id}` (K-44 R17);
    `topic` is "" for D-36's notice at 18 (K-49 R65)."""

    notice_id: uuid.UUID
    subject: str
    body: str
    delivered_at: datetime
    topic: str


class MyNoticePage(Schema):
    items: list[MyNoticeOut]
    next_cursor: str | None


@router.get(
    "/me/notices",
    auth=Permission(Capability.SIGNED_IN),
    response={200: MyNoticePage, 400: ErrorOut, 401: ErrorOut, 403: ErrorOut},
    summary="Your own delivered notices, newest first (013 W-21, REQ-COM-09, D-25)",
)
def my_notices(request: HttpRequest, page: Query[PageParams]) -> dict[str, object]:
    """The in-app copies delivered to you, newest first and a page at a time (TR-API-02),
    one item per delivery; there is no read marker (013 W-21, K-44 R17). A message skipped at
    send time (no verified link, no consent) was never delivered, so it is not listed
    (REQ-COM-05).

    - 400 `UNKNOWN_FILTER`: any query parameter but `page_size` and `cursor`.
    - 400 `MALFORMED_REQUEST`: a cursor this list did not give.
    """
    user = signed_in_user(request)
    check_filters(request, allowed=[])
    result = selectors.own_notices(user.id, page_size=page.page_size, cursor=page.cursor)
    return {"items": result.items, "next_cursor": result.next_cursor}


@router.get(
    "/notices/{notice_id}",
    auth=Permission(Capability.SIGNED_IN),
    response={200: NoticeOut, 401: ErrorOut, 404: ErrorOut},
    summary="A notice: its deliveries for staff, your own copy for a recipient (D-25)",
)
def get_notice(request: HttpRequest, notice_id: uuid.UUID) -> NoticeView:
    """Any signed-in user may ask, because every role can be a recipient (docs/03 §5.2).

    - 404 `NOT_FOUND`: no such notice, or you neither send notices nor received this one
      (TR-API-07); the refusal is written to the audit history (TR-SEC-09).
    """
    user = signed_in_user(request)
    if has_permission(user, Capability.NOTICES_SEND):
        view = selectors.notice(notice_id)
        if view is None:
            raise ApiError("NOT_FOUND", "Not found.")
        return view
    copy = selectors.own_copy(notice_id, user.id)
    view = selectors.notice(notice_id, with_deliveries=False)
    if copy is None or view is None:
        check_object_access(
            user,
            Capability.NOTICES_SEND,
            {},
            object_type="notice",
            object_id=notice_id,
            hide_as_not_found=True,
        )
        raise ApiError("NOT_FOUND", "Not found.")  # not reached: the check above refuses
    return replace(view, own_copy=copy)
