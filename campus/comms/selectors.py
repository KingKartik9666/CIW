"""Queries of ParentConnect (TR-ARC-02). They return frozen dataclasses, never model rows.

Other modules are read only through their selectors (note 001): admissions through
`application_facts` (call 11), `subject_dates_of_birth` (call 13) and, for the portal, the
student's summary (call 12); finance's ledger (call 14) and timetable's published version
(call 15) for the portal's parts, each asked only after comms' own link and consent checks
(REQ-COM-11, L43). `guardian_reason` and `guardian_students` read the date of birth through
call 13 and pass it to `recipient_reason` and `topics_consented_now`.
"""

import uuid
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import date, datetime
from typing import cast

from django.db.models import Q

from campus.admissions import selectors as admissions_selectors
from campus.comms import domain
from campus.comms.models import (
    Delivery,
    DeliveryStatus,
    Guardian,
    GuardianConsent,
    GuardianLink,
    Notice,
    NoticeStatus,
)
from campus.core import clock
from campus.core.models import Organization
from campus.core.pagination import Page, decode_cursor, encode_cursor, paginate
from campus.core.settings_rows import SettingMissing, get_setting
from campus.finance import selectors as finance_selectors
from campus.timetable import selectors as timetable_selectors


@dataclass(frozen=True)
class LinkView:
    """A guardian link (REQ-COM-01). `verified` is worked out from the addresses (D-14);
    `paused` from `paused_at`, set once the student is 18 (lock L41, L57(c))."""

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


@dataclass(frozen=True)
class ConsentView:
    """One stored consent entry (REQ-COM-02); `seq` is its place in insertion order."""

    id: uuid.UUID
    link_id: uuid.UUID
    seq: int
    topic: str
    granted: bool
    given_by: str
    notice_version: str
    recorded_at: datetime


@dataclass(frozen=True)
class GuardianView:
    """A guardian's contact (docs/02 §4.1), for staff who hold guardian contacts."""

    id: uuid.UUID
    full_name: str
    email: str
    mobile: str
    user_id: uuid.UUID
    version: int


def guardian_view(row: Guardian) -> GuardianView:
    return GuardianView(
        id=row.id,
        full_name=row.full_name,
        email=row.email,
        mobile=row.mobile,
        user_id=row.user_id,
        version=row.version,
    )


@dataclass(frozen=True)
class GuardianDetailView:
    """A guardian's contact with each link and whether it is verified, so staff can contact
    the guardian outside the app (013 W-10; K-49 R64: no account, no version)."""

    id: uuid.UUID
    full_name: str
    email: str
    mobile: str
    links: list[LinkView]


def guardian_detail(guardian_id: uuid.UUID) -> GuardianDetailView | None:
    """W-10: None when there is no such guardian in the organisation (TR-API-07)."""
    row = Guardian.objects.filter(pk=guardian_id).first()
    if row is None:
        return None
    links = GuardianLink.objects.select_related("guardian").filter(guardian=row)
    return GuardianDetailView(
        id=row.id,
        full_name=row.full_name,
        email=row.email,
        mobile=row.mobile,
        links=[link_view(link) for link in links.order_by("created_at", "id")],
    )


def link_view(row: GuardianLink) -> LinkView:
    return LinkView(
        id=row.id,
        guardian_id=row.guardian_id,
        application_id=row.application_id,
        student_id=row.student_id,
        relation=row.relation,
        verified=row.is_verified,
        paused=row.paused_at is not None,
        verified_email=row.verified_email,
        verified_at=row.verified_at,
        verified_by=row.verified_by,
        version=row.version,
    )


def consent_view(row: GuardianConsent) -> ConsentView:
    return ConsentView(
        id=row.id,
        link_id=row.link_id,
        seq=row.seq,
        topic=row.topic,
        granted=row.granted,
        given_by=row.given_by,
        notice_version=row.notice_version,
        recorded_at=row.recorded_at,
    )


# Lock L57(e): the settings key of the consent text (demo text, L-09).
CONSENT_NOTICE = "comms.consent_notice"


@dataclass(frozen=True)
class ConsentNoticeView:
    """The approved consent text (Guardian B, Student S5; 013). `notice_version` is what a
    consent entry given now stores (lock L57(e))."""

    text: str
    revision: int
    notice_version: str


def notice_version_of(revision: int) -> str:
    """Lock L57(e): the `notice_version` of a consent entry told this revision of the text."""
    return f"{CONSENT_NOTICE} revision {revision}"


def consent_notice() -> ConsentNoticeView | None:
    """The newest approved consent text (REQ-COM-02, TR-ARC-09); None when none is approved
    (the route's 404, K-44 R19)."""
    try:
        row = get_setting(CONSENT_NOTICE)
    except SettingMissing:
        return None
    return ConsentNoticeView(str(row.value), row.revision, notice_version_of(row.revision))


def organization_time_zone(organization_id: uuid.UUID) -> str:
    """The organisation's time zone name, for quiet hours and birthdays (TR-DAT-03)."""
    return Organization.objects.values_list("time_zone", flat=True).get(pk=organization_id)


def link(link_id: uuid.UUID) -> LinkView | None:
    """The link, or None when it does not exist or belongs to another organisation
    (row-level security, TR-API-07)."""
    row = GuardianLink.objects.select_related("guardian").filter(pk=link_id).first()
    return None if row is None else link_view(row)


def link_guardian_user(link_id: uuid.UUID) -> tuple[uuid.UUID, uuid.UUID] | None:
    """(the guardian's account, the application) of a link, for the own checks of
    TR-SEC-04; None when there is no such link in the organisation (TR-API-07)."""
    return (
        GuardianLink.objects.filter(pk=link_id)
        .values_list("guardian__user_id", "application_id")
        .first()
    )


def links_for(
    *,
    application_id: uuid.UUID | None = None,
    student_id: uuid.UUID | None = None,
    page_size: int,
    cursor: str | None,
) -> Page:
    """One page of the links of one application or one student (REQ-COM-01, TR-API-02),
    oldest first. Row-level security leaves out other organisations' links."""
    rows = GuardianLink.objects.select_related("guardian")
    if application_id is not None:
        rows = rows.filter(application_id=application_id)
    if student_id is not None:
        rows = rows.filter(student_id=student_id)
    page = paginate(rows, page_size=page_size, cursor=cursor)
    return Page([link_view(row) for row in page.items], page.next_cursor)


def topics_consented_now(
    link_id: uuid.UUID, *, date_of_birth: date, now: datetime
) -> frozenset[str]:
    """REQ-COM-02, REQ-COM-03: the topics the guardian may be told about now. The entries are
    read from the database at the moment of the call, never from an earlier result.

    `date_of_birth` is the student's (or applicant's, D-01); `now` is business time from
    `campus.core.clock.now()` (decision note 003).
    """
    row = GuardianLink.objects.get(pk=link_id)
    return _consented(row, date_of_birth=date_of_birth, now=now)


def recipient_reason(
    link_id: uuid.UUID, topic: str, *, date_of_birth: date, now: datetime
) -> str | None:
    """REQ-COM-04, REQ-COM-05: None means the guardian receives a message on `topic`;
    otherwise the reason not (domain.SKIPPED_LINK, domain.SKIPPED_CONSENT).

    Call it for the preview and again just before each message leaves: each call reads the
    link, the guardian's current address and the consent entries from the database, so a
    withdrawal or an address change after the preview is seen (REQ-COM-05, D-14).
    """
    row = GuardianLink.objects.select_related("guardian").get(pk=link_id)
    return domain.recipient_check(
        link_verified=row.is_verified,
        topic=topic,
        consented_topics=_consented(row, date_of_birth=date_of_birth, now=now),
    )


def _consented(row: GuardianLink, *, date_of_birth: date, now: datetime) -> frozenset[str]:
    entries = [
        domain.ConsentEntry(
            topic=entry.topic,
            granted=entry.granted,
            given_by=cast(domain.Giver, entry.given_by),  # the database checks the value
            recorded_at=entry.recorded_at,
        )
        for entry in GuardianConsent.objects.filter(link=row).order_by("seq")
    ]
    return domain.consented_topics(
        entries,
        date_of_birth=date_of_birth,
        now=now,
        time_zone=organization_time_zone(row.organization_id),
    )


@dataclass(frozen=True)
class DeclaredGuardian:
    """The guardian named on the application (docs/02 §4.1, D-01)."""

    full_name: str
    relation: str
    email: str
    mobile: str


@dataclass(frozen=True)
class ApplicationFacts:
    """What comms reads about one application from admissions (call 11): the applicant's
    account (the same account once the applicant is a student, D-20), the date of birth, the
    declared guardian (None when the application names none) and the student, once enrolled
    (REQ-COM-01: from enrolment the link names the student)."""

    applicant_user_id: uuid.UUID | None
    date_of_birth: date
    guardian: DeclaredGuardian | None
    student_id: uuid.UUID | None = None


def application_facts(application_id: uuid.UUID) -> ApplicationFacts | None:
    """Call 11, `admissions.selectors.application_for_guardian`: None when there is no such
    application in the organisation (TR-API-07).

    Gates addendum 15 C3: the guardian counts as declared only when the name, the relation
    and the email are all filled in; otherwise `guardian` is None, which `create_link`
    refuses with 400 naming `application_id` (L57(j)).
    """
    found = admissions_selectors.application_for_guardian(application_id)
    if found is None:
        return None
    guardian = None
    if (
        found.guardian_name.strip()
        and found.guardian_relation.strip()
        and found.guardian_email.strip()
    ):
        guardian = DeclaredGuardian(
            full_name=found.guardian_name,
            relation=found.guardian_relation,
            email=found.guardian_email,
            mobile=found.guardian_mobile,
        )
    return ApplicationFacts(
        applicant_user_id=found.applicant_user_id,
        date_of_birth=found.date_of_birth,
        guardian=guardian,
        student_id=found.student_id,
    )


def subject_dates_of_birth(application_ids: Iterable[uuid.UUID]) -> dict[uuid.UUID, date]:
    """Call 13, `admissions.selectors.dates_of_birth`: the applicant's (later the student's)
    date of birth for each application, for the consent check (REQ-COM-02, REQ-COM-03,
    REQ-COM-05) and the pause at 18 (lock L41). Unknown applications are left out, and the
    callers then send nothing. With no application to ask about, admissions is not asked."""
    ids = set(application_ids)
    if not ids:
        return {}
    return admissions_selectors.dates_of_birth(ids)


@dataclass(frozen=True)
class ConsentState:
    """One topic and whether it is consented now (Guardian A, Student S4; 013)."""

    topic: str
    granted: bool


def consent_states(topics: Iterable[str]) -> list[ConsentState]:
    """Each topic of REQ-COM-02 in `domain.TOPICS` order (K-49 R65), granted when it is
    among `topics`, the topics consented now."""
    consented = set(topics)
    return [ConsentState(topic, topic in consented) for topic in domain.TOPICS]


@dataclass(frozen=True)
class PortalStudent:
    """A student on the guardian's portal: the name and section from admissions (call 12)
    and the topics the guardian may see now. The section is for the timetable part (call
    15); the list does not show it. Guardian A (013): the link, whether it is paused (its
    `paused_at`, lock L41, K-44 R19) and the state of each topic."""

    student_id: uuid.UUID
    full_name: str
    relation: str
    topics: list[str]
    section_id: uuid.UUID
    link_id: uuid.UUID
    paused: bool
    consents: list[ConsentState]


def guardian_students(
    user_id: uuid.UUID, *, now: datetime, student_id: uuid.UUID | None = None
) -> list[PortalStudent]:
    """REQ-COM-11, lock L43: the students the guardian is linked to through a verified link,
    oldest link first, each with the topics consented now (REQ-COM-02, REQ-COM-03); with
    `student_id`, only that student. The links are picked from comms' own rows before
    admissions is asked for anything (calls 12 and 13). A student admissions does not know
    is left out (gates addendum 15 C5)."""
    links = GuardianLink.objects.select_related("guardian").filter(
        guardian__user_id=user_id, student_id__isnull=False
    )
    if student_id is not None:
        links = links.filter(student_id=student_id)
    rows = [row for row in links.order_by("created_at", "id") if row.is_verified]
    births = subject_dates_of_birth([row.application_id for row in rows])  # call 13
    students = []
    for row in rows:
        assert row.student_id is not None  # filtered above
        summary = admissions_selectors.student_summary(row.student_id)  # call 12
        if summary is None:
            continue
        born = births.get(row.application_id)
        topics = (
            frozenset()
            if born is None
            else topics_consented_now(row.id, date_of_birth=born, now=now)
        )
        students.append(
            PortalStudent(
                row.student_id,
                summary.full_name,
                row.relation,
                sorted(topics),
                summary.section_id,
                link_id=row.id,
                paused=row.paused_at is not None,
                consents=consent_states(topics),
            )
        )
    return students


@dataclass(frozen=True)
class OwnLinkView:
    """A guardian link of the applicant's or student's own application, without the
    guardian's email or mobile (013 Student S4; docs/03 §5.2). `can_consent` is the 18+ rule
    of `domain.can_give_consent`; `consents` are the topics consented now (K-49 R67)."""

    link_id: uuid.UUID
    guardian_full_name: str
    relation: str
    verified: bool
    paused: bool
    can_consent: bool
    consents: list[ConsentState]


# K-49 R67: the person's applications are read a page at a time through admissions' cursor.
OWN_APPLICATIONS_PAGE = 100


def own_guardian_links(user_id: uuid.UUID, *, now: datetime) -> list[OwnLinkView]:
    """Student S4: the links of every application whose applicant is `user_id` (the same
    account once enrolled, D-20), oldest first, read through admissions' list (K-44 R19)."""
    application_ids = []
    cursor = None
    while True:
        page, cursor = admissions_selectors.applications_page(
            applicant_user_id=user_id, page_size=OWN_APPLICATIONS_PAGE, cursor=cursor
        )
        for summary in page:
            application_ids.append(
                admissions_selectors.application_owner(summary.application_no)[0]
            )
        if cursor is None:
            break
    rows = GuardianLink.objects.select_related("guardian").filter(
        application_id__in=application_ids
    )
    births = subject_dates_of_birth(application_ids)  # call 13
    links = []
    for row in rows.order_by("created_at", "id"):
        born = births.get(row.application_id)
        topics: frozenset[str] = frozenset()
        can_consent = False
        if born is not None:
            topics = topics_consented_now(row.id, date_of_birth=born, now=now)
            can_consent = domain.can_give_consent(
                date_of_birth=born, now=now, time_zone=organization_time_zone(row.organization_id)
            )
        links.append(
            OwnLinkView(
                link_id=row.id,
                guardian_full_name=row.guardian.full_name,
                relation=row.relation,
                verified=row.is_verified,
                paused=row.paused_at is not None,
                can_consent=can_consent,
                consents=consent_states(topics),
            )
        )
    return links


@dataclass(frozen=True)
class PortalPage:
    """One student's portal page. A part is None when its topic is not consented now, the
    guardian lacks the capability, or the other module has nothing (no fee plan, C5)."""

    student: PortalStudent
    fees: finance_selectors.LedgerView | None
    timetable: timetable_selectors.PublishedTimetable | None


def guardian_student_page(
    user_id: uuid.UUID,
    student_id: uuid.UUID,
    *,
    now: datetime,
    may_see_fees: bool,
    may_see_timetable: bool,
) -> PortalPage | None:
    """One student's portal page for the guardian; None (the caller's 404, TR-API-07) when
    the guardian has no verified link to the student or admissions does not know the
    student (REQ-COM-11, C5). The other modules are asked only after the link, each only
    for a topic consented now and a capability the caller found (L43): finance for "fees"
    (call 14, REQ-FIN-17) and timetable for "timetable", for the student's section (call
    15, REQ-TT-08)."""
    found = guardian_students(user_id, now=now, student_id=student_id)
    if not found:
        return None
    student = found[0]
    fees = timetable = None
    if may_see_fees and "fees" in student.topics:
        fees = finance_selectors.ledger_for_student(student_id)  # call 14
    if may_see_timetable and "timetable" in student.topics:
        timetable = timetable_selectors.published_for_section(student.section_id)  # call 15
    return PortalPage(student, fees, timetable)


@dataclass(frozen=True)
class NoticePreviewView:
    """REQ-COM-04: who receives the notice. Guardians are counted separately (D-25), so
    AC-COM-01's numbers are guardians only; `recipients` counts every recipient (D-25)."""

    notice_id: uuid.UUID
    status: str
    recipients: int
    to_send: int
    not_sent: int
    reasons: dict[str, int]
    reason_labels: dict[str, str]  # Staff N4 (013, docs/03 §5.2 notes): `SHOWN` per reason
    needs_approval: bool


@dataclass(frozen=True)
class DeliveryView:
    id: uuid.UUID
    recipient_kind: str
    status: str
    shown: str  # what the status shows (REQ-COM-09: `failed` shows "Email delayed")
    reason: str


@dataclass(frozen=True)
class CopyView:
    """A recipient's own in-app copy (REQ-COM-09, D-25)."""

    subject: str
    body: str
    delivered_at: datetime
    email: str  # what the email copy shows


@dataclass(frozen=True)
class NoticeView:
    id: uuid.UUID
    notice_type: str
    topic: str
    urgent: bool
    status: str
    version: int
    created_at: datetime
    deliveries: list[DeliveryView] | None = None  # staff who send notices
    own_copy: CopyView | None = None  # the signed-in recipient's own copy
    # Staff N2, N3 (013; docs/03 §5.2 notes): for staff who send notices only, else None.
    subject: str | None = None
    body: str | None = None
    placeholders: dict[str, str] | None = None
    approval_id: uuid.UUID | None = None


# REQ-COM-05, REQ-COM-09 (D-41): what each delivery status shows.
SHOWN = {
    "queued": "Queued",
    "sent": "Sent",
    "skipped_link": "Not sent: the guardian link is not verified",
    "skipped_consent": "Not sent: no consent for the topic",
    "held": "Email held back",
    "failed": "Email delayed",
}

# REQ-COM-07, lock L63: the reason of a message held for the week's summary (the name is
# chosen here; services stores it).
HELD_WEEKLY_CAP = "weekly_cap"


def shown(row: Delivery) -> str:
    """What a delivery shows (REQ-COM-05, REQ-COM-09). Gates addendum 15 C2: a message held
    for the weekly summary (L63) whose summary email has failed, and that no summary has
    covered since, shows "Email delayed" too; it stays `held` (no new status, D-29)."""
    if (
        row.status == DeliveryStatus.HELD
        and row.reason == HELD_WEEKLY_CAP
        and row.email_attempts > 0
        and row.summarised_at is None
    ):
        return SHOWN[DeliveryStatus.FAILED]
    return SHOWN[row.status]


def notice_view(row: Notice, *, with_deliveries: bool = False, staff: bool = False) -> NoticeView:
    """With `staff`, also the rendered text, the placeholder values and the approval (Staff
    N2, N3); a draft with a placeholder not yet filled in shows it as written (K-49 R66)."""
    subject = body = placeholders = approval_id = None
    if staff:
        placeholders = row.placeholders
        subject = domain.render_draft(row.template.subject, placeholders)
        body = domain.render_draft(row.template.body, placeholders)
        approval_id = row.approval_id
    deliveries = None
    if with_deliveries:
        deliveries = [
            DeliveryView(
                id=d.id,
                recipient_kind=d.recipient_kind,
                status=d.status,
                shown=shown(d),
                reason=d.reason,
            )
            for d in row.deliveries.order_by("created_at", "id")
        ]
    return NoticeView(
        id=row.id,
        notice_type=row.notice_type,
        topic=row.topic,
        urgent=row.urgent,
        status=row.status,
        version=row.version,
        created_at=row.created_at,
        deliveries=deliveries,
        subject=subject,
        body=body,
        placeholders=placeholders,
        approval_id=approval_id,
    )


# REQ-COM-10 (D-29): the notice statuses, for the list filter.
NOTICE_STATUSES = tuple(NoticeStatus.values)


def notice(notice_id: uuid.UUID, *, with_deliveries: bool = True) -> NoticeView | None:
    """One notice, with its deliveries and the staff fields (Staff N2, N3) for staff who send
    notices (lock L57(m)); None when there is no such notice in the organisation
    (TR-API-07)."""
    row = Notice.objects.select_related("template").filter(pk=notice_id).first()
    if row is None:
        return None
    return notice_view(row, with_deliveries=with_deliveries, staff=with_deliveries)


def notices(*, status: str | None = None, page_size: int, cursor: str | None) -> Page:
    """One page of the organisation's notices for staff who send notices, oldest first, with
    the staff fields (lock L57(m), TR-API-02; Staff N2, N3)."""
    rows = Notice.objects.select_related("template")
    if status is not None:
        rows = rows.filter(status=status)
    page = paginate(rows, page_size=page_size, cursor=cursor)
    return Page([notice_view(row, staff=True) for row in page.items], page.next_cursor)


def _mine(user_id: uuid.UUID) -> Q:
    """The user's deliveries: as a guardian through a link, or as a student or teacher
    through the account (D-25)."""
    return Q(user_id=user_id) | Q(link__guardian__user_id=user_id)


def own_copy(notice_id: uuid.UUID, user_id: uuid.UUID) -> CopyView | None:
    """The user's own delivered in-app copy of the notice: as a guardian through a link, or
    as a student or teacher through the account (D-25, lock L57(m)). None if there is none."""
    row = (
        Delivery.objects.select_related("notice__template")
        .filter(_mine(user_id), notice_id=notice_id, delivered_at__isnull=False)
        .first()
    )
    if row is None or row.delivered_at is None:
        return None
    subject, body = rendered(row.notice)
    return CopyView(subject=subject, body=body, delivered_at=row.delivered_at, email=shown(row))


@dataclass(frozen=True)
class MyNoticeView:
    """One delivered in-app copy on the recipient's own list (013 W-21, K-44 R17). `topic`
    is as stored: "" for D-36's notice at 18 (K-49 R65)."""

    notice_id: uuid.UUID
    subject: str
    body: str
    delivered_at: datetime
    topic: str


def own_notices(user_id: uuid.UUID, *, page_size: int, cursor: str | None) -> Page:
    """013 W-21, K-44 R17: one page of the user's delivered copies, newest first, one item per
    delivery. A delivery skipped at send time has no `delivered_at`, so it is never listed
    (REQ-COM-05). Core's paging is oldest first, so the cursor here is the last item's
    (delivered_at, id), made with core's helpers."""
    rows = (
        Delivery.objects.select_related("notice__template")
        .filter(_mine(user_id), delivered_at__isnull=False)
        .order_by("-delivered_at", "-id")
    )
    if cursor:
        delivered_at, row_id = decode_cursor(cursor)
        rows = rows.filter(
            Q(delivered_at__lt=delivered_at) | Q(delivered_at=delivered_at, id__lt=row_id)
        )
    found = list(rows[: page_size + 1])  # one extra row tells whether a next page exists
    next_cursor = None
    if len(found) > page_size:
        found = found[:page_size]
        last = found[-1]
        assert last.delivered_at is not None  # filtered above
        next_cursor = encode_cursor(last.delivered_at, last.id)
    items = []
    for row in found:
        assert row.delivered_at is not None  # filtered above
        subject, body = rendered(row.notice)
        items.append(MyNoticeView(row.notice_id, subject, body, row.delivered_at, row.notice.topic))
    return Page(items, next_cursor)


def rendered(notice: Notice) -> tuple[str, str]:
    """The notice's subject and body with its placeholders filled in (REQ-COM-10)."""
    values = notice.placeholders
    return (
        domain.render(notice.template.subject, values),
        domain.render(notice.template.body, values),
    )


def guardian_reason(row: GuardianLink, topic: str, *, now: datetime) -> str | None:
    """REQ-COM-04, REQ-COM-05: None means the guardian receives a message on `topic` now;
    otherwise the reason not. `row` is read from the database by the caller at this moment.
    The age comes from admissions (call 13); with no date of birth known, nothing is sent
    (REQ-COM-02: default is no message)."""
    if not row.is_verified:
        return domain.SKIPPED_LINK
    date_of_birth = subject_dates_of_birth([row.application_id]).get(row.application_id)
    if date_of_birth is None:
        return domain.SKIPPED_CONSENT
    return recipient_reason(row.id, topic, date_of_birth=date_of_birth, now=now)


def notice_preview(notice_id: uuid.UUID, *, sender_is_registrar: bool) -> NoticePreviewView | None:
    """REQ-COM-04, AC-COM-01: who would receive the notice now and why the others would not.
    Guardians are counted on their own; every recipient counts for "more than 100" (D-25).
    None when there is no such notice (TR-API-07)."""
    notice = Notice.objects.filter(pk=notice_id).first()
    if notice is None:
        return None
    rows = list(notice.deliveries.select_related("link__guardian"))
    now = clock.now()
    reasons = [
        guardian_reason(row.link, notice.topic, now=now) for row in rows if row.link is not None
    ]
    counts = domain.preview_counts(reasons)
    return NoticePreviewView(
        notice_id=notice.id,
        status=notice.status,
        recipients=len(rows),
        to_send=counts.to_send,
        not_sent=counts.not_sent,
        reasons=counts.reasons,
        reason_labels={reason: SHOWN[reason] for reason in counts.reasons},
        needs_approval=domain.send_needs_approval(
            urgent=notice.urgent,
            recipient_count=len(rows),
            limit=domain.LARGE_NOTICE,
            sender_is_registrar=sender_is_registrar,
        ),
    )
