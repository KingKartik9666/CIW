"""Commands of ParentConnect (TR-ARC-02).

Each command runs in one transaction with its audit row (REQ-GEN-05) and, where decision
note 002 names one, its outbox event (TR-ARC-04). A refusal writes nothing inside its own
`transaction.atomic()` block; its audit row is written after the block and then the error is
raised, so the row stays when the request commits on the 4xx (decision note 005).

The facts that come from admissions are read through `selectors.application_facts` (call
11) and `selectors.subject_dates_of_birth` (call 13); the event handlers read the students
through admissions' `student_summary` (call 12) and `students_in_sections` (call 10b).
`record_consent` takes the date of birth from its caller.
"""

import hashlib
import uuid
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta

from django.conf import settings
from django.core.exceptions import ImproperlyConfigured, ValidationError
from django.core.mail import send_mail
from django.core.validators import validate_email
from django.db import connection, transaction
from django.db.models import F, Q
from django.utils import timezone

from campus.accounts import selectors as accounts_selectors
from campus.admissions import selectors as admissions_selectors
from campus.admissions.events import StudentEnrolled
from campus.comms import domain, selectors
from campus.comms.events import ConsentChanged
from campus.comms.models import (
    Delivery,
    DeliveryStatus,
    Guardian,
    GuardianConsent,
    GuardianLink,
    Notice,
    NoticeStatus,
    NoticeTemplate,
)
from campus.comms.selectors import (
    HELD_WEEKLY_CAP,
    ApplicationFacts,
    ConsentView,
    GuardianView,
    LinkView,
    consent_view,
    guardian_view,
    link_view,
    organization_time_zone,
)
from campus.core import clock, outbox
from campus.core.approvals import request_approval
from campus.core.audit import record_audit
from campus.core.errors import ApiError
from campus.core.jobs import enqueue_job, retry_delay
from campus.core.locking import save_with_version
from campus.core.models import ActorType, Approval, Job
from campus.core.outbox import emit
from campus.core.settings_rows import get_setting
from campus.core.tenancy import current_org_id, system_user_id
from campus.core.transitions import change_status
from campus.faculty import selectors as faculty_selectors
from campus.timetable import selectors as timetable_selectors
from campus.timetable.events import TimetablePublished


def _locked_link(link_id: uuid.UUID) -> GuardianLink:
    """The link row, locked until the transaction ends (TR-CON-04); 404 when it does not
    exist or belongs to another organisation (TR-API-07)."""
    row = (
        GuardianLink.objects.select_for_update(of=("self",))
        .select_related("guardian")
        .filter(pk=link_id)
        .first()
    )
    if row is None:
        raise ApiError("NOT_FOUND", "Not found.")
    return row


def _audit_refusal(
    *,
    organization_id: uuid.UUID,
    actor_id: uuid.UUID,
    action: str,
    link_id: uuid.UUID,
    error: ApiError,
) -> None:
    record_audit(
        organization_id=organization_id,
        actor_type=ActorType.PERSON,
        actor_id=actor_id,
        action=action,
        object_type="guardian_link",
        object_id=link_id,
        reason=f"{error.code}: {error.message}",
    )


def verify_link(
    *, link_id: uuid.UUID, actor_id: uuid.UUID, seen_version: int | None = None
) -> LinkView:
    """REQ-COM-01, D-14: staff verify the guardian's current email address together with the
    link. The address is stored as `verified_email`; email goes only to it (REQ-COM-09).

    `seen_version` is the If-Match version when the client sent one (lock L53), checked
    first: a stale one is 409 VERSION_CHANGED (TR-API-03). A link that is already verified
    with the current address is returned as it is, with no write and no audit row (decision
    note 016, owner decision). The caller checks that the actor is staff (L-13).
    """
    with transaction.atomic():
        row = _locked_link(link_id)
        refusal = None
        if seen_version is not None and seen_version != row.version:
            refusal = ApiError(
                "VERSION_CHANGED",
                "Someone else changed this link after you loaded it.",
                current_version=row.version,
            )
        elif not row.is_verified:  # already verified: no write, no audit row (note 016)
            before = (row.verified_email, row.verified_at, row.verified_by)
            row.verified_email = row.guardian.email
            row.verified_at = timezone.now()  # a row timestamp: real time (decision note 003)
            row.verified_by = actor_id
            row.version += 1
            row.updated_by = actor_id
            row.save(
                update_fields=[
                    "verified_email",
                    "verified_at",
                    "verified_by",
                    "version",
                    "updated_by",
                    "updated_at",
                ]
            )
            record_audit(
                organization_id=row.organization_id,
                actor_type=ActorType.PERSON,
                actor_id=actor_id,
                action="guardian_link_verified",
                object_type="guardian_link",
                object_id=row.id,
                changes={
                    "verified_email": [before[0], row.verified_email],
                    "verified_at": [before[1], row.verified_at],
                    "verified_by": [before[2], row.verified_by],
                },
            )
    if refusal is not None:
        _audit_refusal(
            organization_id=row.organization_id,
            actor_id=actor_id,
            action="guardian_link_verify_refused",
            link_id=row.id,
            error=refusal,
        )
        raise refusal
    return link_view(row)


def update_guardian(
    *,
    guardian_id: uuid.UUID,
    seen_version: int,
    email: str | None,
    mobile: str | None,
    actor_id: uuid.UUID,
) -> GuardianView:
    """REQ-COM-01, D-34, lock L57(c): staff change a guardian's email address or mobile
    number. The audit row keeps the old and new values (REQ-GEN-05; the mobile is masked by
    its field name, TR-SEC-15), and every link of the guardian becomes unverified at once:
    its verification is cleared, so staff verify the new contact again (D-14).

    An address another guardian has (ignoring case, one row per address, REQ-COM-11) is 409
    POSSIBLE_DUPLICATE, as in `create_link`; a stale version is 409 VERSION_CHANGED. Those
    refusals and 404 write an audit row first (L34, L9).
    """
    changes: dict[str, str] = {}
    if email is not None:
        changes["email"] = _checked_email(email)
    if mobile is not None:
        changes["mobile"] = mobile.strip()
    if not changes:
        raise ApiError("MALFORMED_REQUEST", "Give a new email or mobile.", fields=_field("email"))
    refusal = None
    with transaction.atomic():
        _one_guardian_change_at_a_time()
        others = Guardian.objects.exclude(pk=guardian_id)
        if "email" in changes and others.filter(email__iexact=changes["email"]).exists():
            refusal = ApiError("POSSIBLE_DUPLICATE", "Another guardian has this email address.")
        else:
            try:
                saved = save_with_version(
                    Guardian,
                    pk=guardian_id,
                    seen_version=seen_version,
                    changes=changes,
                    user_id=actor_id,
                )
            except ApiError as error:  # NOT_FOUND or VERSION_CHANGED; nothing was written
                refusal = error
            else:
                guardian = Guardian.objects.get(pk=guardian_id)
                record_audit(
                    organization_id=guardian.organization_id,
                    actor_type=ActorType.PERSON,
                    actor_id=actor_id,
                    action="guardian_contact_changed",
                    object_type="guardian",
                    object_id=guardian.id,
                    changes=saved.changes,
                )
                if saved.changes:
                    for link in GuardianLink.objects.select_for_update().filter(guardian=guardian):
                        _clear_verification(link, actor_id)
    if refusal is not None:
        record_audit(
            organization_id=current_org(),
            actor_type=ActorType.PERSON,
            actor_id=actor_id,
            action="guardian_contact_change_refused",
            object_type="guardian",
            object_id=guardian_id,
            reason=f"{refusal.code}: {refusal.message}",
        )
        raise refusal
    return guardian_view(guardian)


EMAIL_LENGTH = 254  # the guardian.email column


def _checked_email(email: str) -> str:
    """TR-SEC-05: an address the column can hold and email can reach, or 400 naming `email`."""
    email = email.strip()
    try:
        validate_email(email)
    except ValidationError:
        email = ""
    if not email or len(email) > EMAIL_LENGTH:
        raise ApiError(
            "MALFORMED_REQUEST",
            "Give a valid email address.",
            fields=_field("email", f"An email address of at most {EMAIL_LENGTH} characters."),
        )
    return email


def _clear_verification(link: GuardianLink, actor_id: uuid.UUID) -> None:
    """D-34: the link goes back to unverified (REQ-COM-01's path verified -> unverified)."""
    if not link.verified_email:
        return  # never verified, nothing to clear
    before = (link.verified_email, link.verified_at, link.verified_by)
    GuardianLink.objects.filter(pk=link.pk).update(
        verified_email="",
        verified_at=None,
        verified_by=None,
        version=F("version") + 1,
        updated_by=actor_id,
        updated_at=timezone.now(),
    )
    record_audit(
        organization_id=link.organization_id,
        actor_type=ActorType.PERSON,
        actor_id=actor_id,
        action="guardian_link_unverified",
        object_type="guardian_link",
        object_id=link.id,
        changes={
            "verified_email": [before[0], ""],
            "verified_at": [before[1], None],
            "verified_by": [before[2], None],
        },
    )


def create_link(
    *,
    application_id: uuid.UUID,
    guardian_user_id: uuid.UUID,
    facts: ApplicationFacts | None,
    actor_id: uuid.UUID,
) -> LinkView:
    """REQ-COM-01, D-01: link the application's declared guardian, unverified. `facts` is
    what admissions says about the application (call 11), None when there is none in the
    organisation (404, TR-API-07); an application with no declared guardian is 400 naming
    `application_id` (L57(j)). Once the applicant is enrolled the link names the student.

    D-24, lock L57(n): the link names an existing account with the guardian role, checked
    through accounts (call 6a); comms creates no account. A guardian of two students keeps
    one guardian row (REQ-COM-11). The caller checks that the actor is staff (L-13). Every
    refusal writes its audit row first (L34, L9).
    """
    refusal = None
    with transaction.atomic():
        _one_guardian_change_at_a_time()
        declared = None if facts is None else facts.guardian
        roles = accounts_selectors.user_roles(guardian_user_id)
        guardian = Guardian.objects.filter(user_id=guardian_user_id).first()
        same_email = Guardian.objects.filter(
            email__iexact="" if declared is None else declared.email.strip()
        )
        if facts is None:
            refusal = ApiError("NOT_FOUND", "Not found.")
        elif declared is None:
            refusal = ApiError(
                "MALFORMED_REQUEST",
                "The application names no guardian.",
                fields=_field("application_id", "No guardian is declared."),
            )
        elif roles is None:  # missing or another organisation's account (L34, TR-API-07)
            refusal = ApiError("NOT_FOUND", "Not found.", fields=_field("guardian_user_id"))
        elif "guardian" not in roles:
            refusal = ApiError(
                "MALFORMED_REQUEST",
                "The account does not have the guardian role.",
                fields=_field("guardian_user_id"),
            )
        elif guardian is None and same_email.exists():
            # Another account's guardian row has this address (one row per address).
            refusal = ApiError("POSSIBLE_DUPLICATE", "Another guardian has this email address.")
        elif (
            guardian is not None
            and GuardianLink.objects.filter(
                application_id=application_id, guardian=guardian
            ).exists()
        ):
            refusal = ApiError("POSSIBLE_DUPLICATE", "This guardian is already linked.")
        else:
            if guardian is None:
                guardian = Guardian.objects.create(
                    organization_id=current_org(),
                    full_name=declared.full_name,
                    email=declared.email.strip(),
                    mobile=declared.mobile,
                    user_id=guardian_user_id,
                    created_by=actor_id,
                    updated_by=actor_id,
                )
            row = GuardianLink.objects.create(
                organization_id=guardian.organization_id,
                guardian=guardian,
                application_id=application_id,
                student_id=facts.student_id,
                relation=declared.relation,
                created_by=actor_id,
                updated_by=actor_id,
            )
            record_audit(
                organization_id=row.organization_id,
                actor_type=ActorType.PERSON,
                actor_id=actor_id,
                action="guardian_link_created",
                object_type="guardian_link",
                object_id=row.id,
                changes={
                    "application_id": [None, str(application_id)],
                    "guardian_id": [None, str(guardian.id)],
                    "student_id": [None, None if row.student_id is None else str(row.student_id)],
                    "relation": [None, declared.relation],
                },
            )
    if refusal is not None:
        record_audit(
            organization_id=current_org(),
            actor_type=ActorType.PERSON,
            actor_id=actor_id,
            action="guardian_link_refused",
            object_type="guardian_link",
            reason=f"{refusal.code}: {refusal.message}",
        )
        raise refusal
    return link_view(row)  # row.guardian is the row created or found above


def _one_guardian_change_at_a_time() -> None:
    """Link creations and guardian contact changes in one organisation run one after another
    until their transactions end.

    Without this, requests sent at the same moment would all read "no such guardian, link or
    address" and the losers would stop at a unique constraint (a 500). Waiting here, each one
    reads what the one before it committed and answers as it would alone: done, or 409
    POSSIBLE_DUPLICATE (REQ-COM-01, REQ-COM-11, D-34, TR-API-06).
    """
    digest = hashlib.sha256(f"comms.guardian:{current_org()}".encode()).digest()
    key = int.from_bytes(digest[:8], "big", signed=True)  # PostgreSQL lock keys are bigint
    with connection.cursor() as cursor:
        cursor.execute("SELECT pg_advisory_xact_lock(%s)", [key])


def _field(name: str, problem: str = "Check this value.") -> list[dict[str, str]]:
    return [{"name": name, "problem": problem}]


def current_org() -> uuid.UUID:
    """The organisation of the current transaction (row-level security sets it)."""
    organization_id = current_org_id()
    if organization_id is None:
        raise RuntimeError("comms services run inside an organisation's transaction.")
    return organization_id


def _consent_refusal_error(reason: str) -> ApiError:
    """docs/03 §5.1 and §5.2 notes: consent on an unverified link is 409 LINK_NOT_VERIFIED; a
    student under 18 recording consent is 403 FORBIDDEN."""
    if reason == domain.NO_CONSENT_LINK_NOT_VERIFIED:
        return ApiError("LINK_NOT_VERIFIED", "Consent is recorded only on a verified link.")
    return ApiError("FORBIDDEN", "A student records consent from the age of 18.")


CONSENT_NOTICE = selectors.CONSENT_NOTICE  # lock L57(e): the consent text (demo text, L-09)


def consent_notice_version() -> str:
    """Lock L57(e): what the person was told is the approved revision of the consent text
    (REQ-COM-02, TR-ARC-09)."""
    return selectors.notice_version_of(get_setting(CONSENT_NOTICE).revision)


def record_consent(
    *,
    link_id: uuid.UUID,
    topic: str,
    granted: bool,
    given_by: domain.Giver,
    notice_version: str,
    date_of_birth: date,
    actor_id: uuid.UUID,
) -> ConsentView:
    """REQ-COM-02, REQ-COM-03: store one new consent entry on a verified link.

    Entries are only ever added; the newest one for a topic counts (decision note 003).
    `given_by` is "guardian", or "student" for the student or the applicant (D-01), who may
    give consent from 18 (docs/02 §3). `date_of_birth` is the student's or applicant's; the
    age is read on business time (`campus.core.clock`). `notice_version` names what the person
    was told (REQ-COM-02). The caller checks that the actor may act for this link.
    Emits `consent_changed` (decision note 002).
    """
    if topic not in domain.TOPICS:
        raise ApiError(
            "MALFORMED_REQUEST",
            "Unknown topic.",
            fields=[{"name": "topic", "problem": f"Use one of: {', '.join(domain.TOPICS)}."}],
        )
    if not notice_version.strip():
        raise ApiError(
            "MALFORMED_REQUEST",
            "Say what the person was told.",
            fields=[{"name": "notice_version", "problem": "Must not be blank."}],
        )
    with transaction.atomic():
        row = _locked_link(link_id)  # one consent at a time per link keeps seq in order
        reason = domain.consent_refusal(
            link_verified=row.is_verified,
            given_by=given_by,
            date_of_birth=date_of_birth,
            now=clock.now(),
            time_zone=organization_time_zone(row.organization_id),
        )
        if reason is None:
            consent = GuardianConsent.objects.create(
                organization_id=row.organization_id,
                link=row,
                topic=topic,
                granted=granted,
                given_by=given_by,
                notice_version=notice_version,
                recorded_at=timezone.now(),  # real time (TR-ARC-06, decision note 003)
                created_by=actor_id,
                updated_by=actor_id,
            )
            record_audit(
                organization_id=row.organization_id,
                actor_type=ActorType.PERSON,
                actor_id=actor_id,
                action="consent_recorded",
                object_type="guardian_link",
                object_id=row.id,
                changes={
                    "topic": [None, topic],
                    "granted": [None, granted],
                    "given_by": [None, given_by],
                    "notice_version": [None, notice_version],
                },
            )
            emit(
                ConsentChanged(
                    guardian_link_id=row.id,
                    topic=topic,
                    granted=granted,
                    recorded_at=consent.recorded_at,
                )
            )
    if reason is not None:
        error = _consent_refusal_error(reason)
        _audit_refusal(
            organization_id=row.organization_id,
            actor_id=actor_id,
            action="consent_refused",
            link_id=row.id,
            error=error,
        )
        raise error
    return consent_view(consent)


# --- Notices: prepare, send, the send-time check (REQ-COM-04 to REQ-COM-10, D-13, D-25) -------

# REQ-COM-10 (D-29): the notice's status path.
NOTICE_TRANSITIONS: dict[str, set[str]] = {
    NoticeStatus.DRAFT: {NoticeStatus.PENDING_APPROVAL, NoticeStatus.SENDING},
    NoticeStatus.PENDING_APPROVAL: {NoticeStatus.APPROVED, NoticeStatus.REJECTED},
    NoticeStatus.APPROVED: {NoticeStatus.SENDING},
    NoticeStatus.SENDING: {NoticeStatus.SENT},
}

# REQ-COM-05 (D-29, D-41): the delivery's status path; a later email success sets `sent`.
DELIVERY_TRANSITIONS: dict[str, set[str]] = {
    DeliveryStatus.QUEUED: {
        DeliveryStatus.SENT,
        DeliveryStatus.SKIPPED_LINK,
        DeliveryStatus.SKIPPED_CONSENT,
        DeliveryStatus.HELD,
        DeliveryStatus.FAILED,
    },
    DeliveryStatus.FAILED: {DeliveryStatus.SENT},
}

# Why the email of a `held` delivery stays back (REQ-COM-05): HELD_WEEKLY_CAP (REQ-COM-07:
# waits for the week's summary, lock L63; named in selectors, which shows it) or HELD_AMOUNT.
HELD_AMOUNT = "amount_in_email"  # REQ-COM-08 (the name is chosen here)
NO_EMAIL_ADDRESS = "no_email_address"  # a student or teacher account with no active address

APPROVAL_KIND = "notice"  # REQ-COM-10, D-07: core's approvals route
SEND_JOB = "comms.send_notice"
RETRY_EMAIL_JOB = "comms.retry_email"  # TR-INT-03
RELEASE_SCHEDULE = "comms.release_notices"  # REQ-COM-06: queued deliveries whose time came
RELEASE_EVERY = timedelta(minutes=5)

# Hosts of the local mail catcher (TR-INT-03, L-06): email goes nowhere else.
LOCAL_MAIL_HOSTS = ("localhost", "127.0.0.1", "::1")


def shown_status(row: Delivery) -> str:
    """What a delivery shows (REQ-COM-09: `failed`, and a failed weekly summary, show "Email
    delayed"; gates addendum 15 C2)."""
    return selectors.shown(row)


def prepare_notice(
    *,
    notice_type: str,
    link_ids: Iterable[uuid.UUID],
    urgent: bool,
    actor_id: uuid.UUID,
    student_user_ids: Iterable[uuid.UUID] = (),
    teacher_user_ids: Iterable[uuid.UUID] = (),
    placeholders: dict[str, str] | None = None,
    student_id: uuid.UUID | None = None,
    application_id: uuid.UUID | None = None,
    section_ids: Iterable[uuid.UUID] = (),
) -> uuid.UUID:
    """Lock L57(a): a draft notice of one of the two P0 types (D-13), from the newest approved
    template revision, with one queued delivery per recipient: the guardians through their
    links, students and teachers through their accounts (D-25, D-30). Nothing leaves until
    someone sends it after the preview (REQ-COM-04)."""
    topic = "" if notice_type == CONSENT_AGAIN else domain.notice_topic(notice_type)
    template = current_template(notice_type)
    if template is None:
        raise ApiError(
            "NOT_FOUND", "No approved template for this notice type.", fields=_field("notice_type")
        )
    links = list(GuardianLink.objects.filter(pk__in=list(link_ids)).order_by("created_at", "id"))
    notice = Notice.objects.create(
        organization_id=current_org(),
        template=template,
        notice_type=notice_type,
        topic=topic,
        urgent=urgent,
        placeholders=placeholders or {},
        student_id=student_id,
        application_id=application_id,
        section_ids=[str(section_id) for section_id in section_ids],
        created_by=actor_id,
        updated_by=actor_id,
    )
    common = {
        "organization_id": notice.organization_id,
        "notice": notice,
        "created_by": actor_id,
        "updated_by": actor_id,
    }
    rows = [Delivery(recipient_kind="guardian", link=link, **common) for link in links]
    rows += [Delivery(recipient_kind="student", user_id=u, **common) for u in student_user_ids]
    rows += [Delivery(recipient_kind="teacher", user_id=u, **common) for u in teacher_user_ids]
    Delivery.objects.bulk_create(rows)
    record_audit(
        organization_id=notice.organization_id,
        actor_type=ActorType.PERSON,
        actor_id=actor_id,
        action="notice_prepared",
        object_type="notice",
        object_id=notice.id,
        changes={
            "status": [None, notice.status],
            "notice_type": [None, notice_type],
            "template_revision": [None, template.revision],
            "recipients": [None, len(rows)],
        },
    )
    return notice.id


def current_template(notice_type: str) -> NoticeTemplate | None:
    """The newest approved revision of the notice type's template (REQ-COM-10)."""
    return NoticeTemplate.objects.filter(notice_type=notice_type).order_by("-revision").first()


def send_notice(
    *, notice_id: uuid.UUID, actor_id: uuid.UUID, actor_roles: Iterable[str]
) -> tuple[Job | None, Approval | None]:
    """REQ-COM-10: send a draft after its preview. A notice with an empty placeholder is
    refused (400 naming each one). An urgent notice, or one to more than 100 people counting
    every recipient (D-25), goes to the registrar for approval through core's route (D-07,
    D-33); the registrar's own send is the approval (D-43, L-19). Otherwise the send job is
    queued (202). The consent is checked again as each message leaves (REQ-COM-05).
    """
    refusal = None
    job = approval = None
    with transaction.atomic():
        notice = (
            Notice.objects.select_for_update(of=("self",))
            .select_related("template")
            .filter(pk=notice_id)
            .first()
        )
        if notice is None:
            raise ApiError("NOT_FOUND", "Not found.")
        empty = _empty_placeholders(notice)
        if notice.status != NoticeStatus.DRAFT:  # REQ-GEN-06
            refusal = ApiError("INVALID_TRANSITION", f"The notice is {notice.status}, not a draft.")
        elif empty:
            refusal = ApiError(
                "MALFORMED_REQUEST",
                "Fill in every placeholder before sending.",
                fields=[{"name": name, "problem": "Must not be empty."} for name in empty],
            )
        else:
            needs_approval = domain.send_needs_approval(
                urgent=notice.urgent,
                recipient_count=notice.deliveries.count(),
                limit=domain.LARGE_NOTICE,
                sender_is_registrar="registrar" in set(actor_roles),
            )
            changes: dict[str, object] = {"sent_by": actor_id}
            if needs_approval:
                approval = request_approval(
                    organization_id=notice.organization_id,
                    kind=APPROVAL_KIND,
                    object_type="notice",
                    object_id=notice.id,
                    approver_role="registrar",
                    requested_by=actor_id,
                )
                changes["approval_id"] = approval.id
            to_status = NoticeStatus.PENDING_APPROVAL if needs_approval else NoticeStatus.SENDING
            _change_notice(notice, to_status, actor_id, ActorType.PERSON, changes=changes)
            if not needs_approval:
                job = _queue_send(notice, actor_id)
    if refusal is not None:
        record_audit(
            organization_id=notice.organization_id,
            actor_type=ActorType.PERSON,
            actor_id=actor_id,
            action="notice_send_refused",
            object_type="notice",
            object_id=notice.id,
            reason=f"{refusal.code}: {refusal.message}",
        )
        raise refusal
    return job, approval


def _empty_placeholders(notice: Notice) -> list[str]:
    names = domain.placeholder_names(notice.template.subject + "\n" + notice.template.body)
    return domain.empty_placeholders({name: notice.placeholders.get(name) for name in names})


def _change_notice(
    notice: Notice,
    to_status: str,
    actor_id: uuid.UUID,
    actor_type: ActorType,
    *,
    changes: dict[str, object] | None = None,
) -> None:
    """REQ-GEN-06 through core's compare-and-set, with its audit row (REQ-GEN-05)."""
    user_id = actor_id if actor_type == ActorType.PERSON else system_user_id(current_org())
    change = change_status(
        Notice,
        pk=notice.id,
        to_status=to_status,
        allowed=NOTICE_TRANSITIONS,
        user_id=user_id,
        changes=changes,
    )
    notice.status = to_status
    record_audit(
        organization_id=notice.organization_id,
        actor_type=actor_type,
        actor_id=actor_id,
        action=f"notice_{to_status}",
        object_type="notice",
        object_id=notice.id,
        changes={"status": [change.from_status, change.to_status]},
    )


def _queue_send(notice: Notice, created_by: uuid.UUID) -> Job:
    return enqueue_job(
        organization_id=notice.organization_id,
        kind=SEND_JOB,
        created_by=created_by,
        payload={"notice_id": str(notice.id)},
    )


def on_notice_decision(approval: Approval, approved: bool, decided_by: uuid.UUID) -> None:
    """Core's approval handler for kind "notice" (REQ-COM-10, D-07): `approved` queues the
    send job; `rejected` ends the notice and nothing leaves."""
    notice = Notice.objects.select_for_update(of=("self",)).get(pk=approval.object_id)
    if approved:
        _change_notice(notice, NoticeStatus.APPROVED, decided_by, ActorType.PERSON)
        _queue_send(notice, decided_by)
    else:
        _change_notice(notice, NoticeStatus.REJECTED, decided_by, ActorType.PERSON)


def run_send_notice(job: Job) -> dict[str, object]:
    """The send job: an approved notice starts sending, then every due delivery leaves."""
    notice = (
        Notice.objects.select_for_update(of=("self",))
        .select_related("template")
        .get(pk=uuid.UUID(job.payload["notice_id"]))
    )
    if notice.status == NoticeStatus.APPROVED:
        _change_notice(notice, NoticeStatus.SENDING, job.id, ActorType.JOB)
    if notice.status != NoticeStatus.SENDING:
        return {"status": notice.status}
    _send_due(notice, job.id)
    return {"status": notice.status}


@dataclass(frozen=True)
class _Moment:
    """What one sending round reads once: business time and the organisation's policy."""

    now: datetime
    time_zone: str
    quiet_start: time
    quiet_end: time
    weekly_cap: int


def _moment(organization_id: uuid.UUID) -> _Moment:
    quiet = get_setting("comms.quiet_hours").value  # TR-ARC-09
    return _Moment(
        now=clock.now(),
        time_zone=organization_time_zone(organization_id),
        quiet_start=time.fromisoformat(quiet["start"]),
        quiet_end=time.fromisoformat(quiet["end"]),
        weekly_cap=int(get_setting("comms.weekly_cap").value),
    )


def release_due_deliveries(job_id: uuid.UUID | None = None) -> int:
    """REQ-COM-06, lock L57(o): the deliveries kept back by quiet hours leave once their
    `send_after` has come (business time). Runs every 5 minutes (TR-ARC-06, lock L40). It
    also sends the weekly summaries of the messages held by the cap (lock L63)."""
    now = clock.now()
    notice_ids = set(
        Delivery.objects.filter(
            status=DeliveryStatus.QUEUED,
            send_after__lte=now,
            notice__status=NoticeStatus.SENDING,
        ).values_list("notice_id", flat=True)
    )
    for notice in (
        Notice.objects.select_for_update(of=("self",))
        .select_related("template")
        .filter(pk__in=notice_ids)
        .order_by("created_at", "id")
    ):
        if notice.status != NoticeStatus.SENDING:
            continue  # another run sent it while this one waited for the lock
        _send_due(notice, job_id)
    waiting = Delivery.objects.filter(
        status=DeliveryStatus.HELD,
        reason=HELD_WEEKLY_CAP,
        summarised_at__isnull=True,
        email_attempts__lt=domain.EMAIL_ATTEMPTS,  # gates addendum 15 C2: then it stops
    )
    if waiting.exists():  # the policy settings are read only when there is work (TR-ARC-09)
        organization_id = current_org()
        _send_weekly_summaries(_moment(organization_id), organization_id, job_id)
    return len(notice_ids)


# Lock L63: the summary email's subject (demo text, L-09).
SUMMARY_SUBJECT = "Your messages of last week"


def _send_weekly_summaries(
    moment: _Moment, organization_id: uuid.UUID, job_id: uuid.UUID | None
) -> None:
    """Lock L63, REQ-COM-07: one email per guardian combining the messages held by the cap
    in an earlier week. Each message passes the link and consent check now (REQ-COM-05)
    and the amount rule (REQ-COM-08). A summary is a normal message, so it waits for the
    end of quiet hours (REQ-COM-06); it is not counted in the new week's cap. A failed email
    is tried again on the next run, up to TR-INT-03's three attempts (lock L57(g)); the
    in-app copies stay either way (REQ-COM-09). Gates addendum 15 C2: `summarised_at` is set
    only when the summary left or nothing was left to send, so after the last failed attempt
    it stays empty and the messages show "Email delayed" (`selectors.shown`)."""
    if domain.in_quiet_hours(
        moment.now, moment.time_zone, quiet_start=moment.quiet_start, quiet_end=moment.quiet_end
    ):
        return
    rows = (
        Delivery.objects.select_for_update(of=("self",))
        .select_related("notice__template", "link__guardian")
        .filter(
            status=DeliveryStatus.HELD,
            reason=HELD_WEEKLY_CAP,
            summarised_at__isnull=True,
            email_attempts__lt=domain.EMAIL_ATTEMPTS,
            delivered_at__lt=domain.week_start(moment.now, moment.time_zone),
        )
        .order_by("created_at", "id")
    )
    by_guardian: dict[uuid.UUID, list[Delivery]] = {}
    for row in rows:
        if row.link is not None:  # the cap holds guardians' messages only
            by_guardian.setdefault(row.link.guardian_id, []).append(row)
    for guardian_id, held in by_guardian.items():
        parts = []
        address = ""
        for row in held:
            assert row.link is not None
            if selectors.guardian_reason(row.link, row.notice.topic, now=moment.now) is None:
                subject, body = selectors.rendered(row.notice)
                if not domain.email_body_has_amount(subject + "\n" + body):
                    parts.append(f"{subject}\n{body}")
                    address = row.link.verified_email
        attempts = max(row.email_attempts for row in held) + 1
        sent = bool(parts) and _summary_email(parts, address)
        retry = bool(parts) and domain.retry_email(attempts_made=attempts, delivered=sent)
        columns: dict[str, object] = {"email_attempts": attempts} if parts else {}
        if sent or not parts:
            columns["summarised_at"] = moment.now
        Delivery.objects.filter(pk__in=[row.pk for row in held]).update(**columns)
        if sent:
            action = "weekly_summary_sent"
        elif retry:
            action = "weekly_summary_email_failed"
        else:
            action = "weekly_summary_not_sent"
        record_audit(
            organization_id=organization_id,
            actor_type=ActorType.JOB,
            actor_id=job_id,
            action=action,
            object_type="guardian",
            object_id=guardian_id,
            changes={"messages": [len(held), len(parts)]},
        )


def _summary_email(parts: list[str], address: str) -> bool:
    """One attempt at the summary email (TR-INT-03, L-06); True when it left."""
    _local_catcher_only()
    try:
        send_mail(SUMMARY_SUBJECT, "\n\n".join(parts), None, [address])
    except OSError:  # smtplib's errors are OSErrors
        return False
    return True


def run_release(job: Job) -> dict[str, object]:
    return {"notices": release_due_deliveries(job.id)}


# REQ-COM-03, lock L40: the pause at 18 runs every hour on business today (never daily_at).
PAUSE_SCHEDULE = "comms.pause_adult_links"
PAUSE_EVERY = timedelta(hours=1)
# D-36: the in-app notice that asks the student for consent again. It is not one of D-13's
# two guardian notice types, so it has no guardian topic (the name is chosen here).
CONSENT_AGAIN = "consent_again"


def pause_adult_links(job_id: uuid.UUID | None = None) -> int:
    """REQ-COM-03, lock L41: guardian access pauses once the student (or applicant, D-01) is
    18 on business today; from then on the student's own consent decides (domain
    `consented_topics`). Each pause sets `paused_at` with an audit row, and the student gets
    one draft in-app notice asking for consent again (D-36). Safe to repeat: a paused link
    is not looked at again, and a missed run catches up on the next one."""
    today = clock.today(organization_time_zone(current_org()))
    rows = list(
        GuardianLink.objects.select_for_update(of=("self",))
        .filter(paused_at__isnull=True)
        .order_by("created_at", "id")
    )
    births = selectors.subject_dates_of_birth([row.application_id for row in rows])  # call 13
    paused = [
        row
        for row in rows
        if row.application_id in births
        and domain.age_on(births[row.application_id], today) >= domain.ADULT_AGE
    ]
    system_user = system_user_id(current_org())
    for row in paused:
        paused_at = timezone.now()  # a row timestamp: real time (decision note 003)
        GuardianLink.objects.filter(pk=row.pk).update(
            paused_at=paused_at,
            version=F("version") + 1,
            updated_by=system_user,
            updated_at=paused_at,
        )
        record_audit(
            organization_id=row.organization_id,
            actor_type=ActorType.JOB,
            actor_id=job_id,
            action="guardian_link_paused",
            object_type="guardian_link",
            object_id=row.id,
            changes={"paused_at": [None, paused_at]},
        )
    for application_id in dict.fromkeys(row.application_id for row in paused):
        facts = selectors.application_facts(application_id)  # call 11: the student's account
        if facts is not None and facts.applicant_user_id is not None:
            prepare_notice(
                notice_type=CONSENT_AGAIN,
                link_ids=[],
                urgent=False,
                actor_id=system_user,
                student_user_ids=[facts.applicant_user_id],
                application_id=application_id,
            )
    return len(paused)


def run_pause(job: Job) -> dict[str, object]:
    return {"paused": pause_adult_links(job.id)}


def _send_due(notice: Notice, job_id: uuid.UUID | None) -> None:
    moment = _moment(notice.organization_id)
    due = (
        Delivery.objects.select_for_update(of=("self",))
        .filter(notice=notice, status=DeliveryStatus.QUEUED)
        .filter(Q(send_after__isnull=True) | Q(send_after__lte=moment.now))
        .order_by("created_at", "id")
    )
    for row in due:
        _deliver(row, notice, moment, job_id)
    if not Delivery.objects.filter(notice=notice, status=DeliveryStatus.QUEUED).exists():
        _change_notice(notice, NoticeStatus.SENT, job_id or uuid.UUID(int=0), ActorType.JOB)


def _deliver(row: Delivery, notice: Notice, moment: _Moment, job_id: uuid.UUID | None) -> None:
    """One message leaves: quiet hours (REQ-COM-06), then, for a guardian, the link and the
    consent read from the database now (REQ-COM-01, REQ-COM-05, D-14) and the weekly cap
    (REQ-COM-07); then the amount rule (REQ-COM-08) and the email (REQ-COM-09)."""
    send_at = domain.next_send_time(
        moment.now,
        moment.time_zone,
        urgent=notice.urgent,  # an urgent notice that is sending was approved (REQ-COM-10)
        quiet_start=moment.quiet_start,
        quiet_end=moment.quiet_end,
    )
    if send_at > moment.now:
        Delivery.objects.filter(pk=row.pk).update(send_after=send_at)
        return
    reason, address, guardian_id = _recipient(row, notice.topic, moment.now)
    if reason is not None:
        _set_delivery(row, reason, job_id, reason=reason)
        return
    if guardian_id is not None and domain.goes_into_summary(
        urgent=notice.urgent,
        normal_messages_this_week=_normal_this_week(guardian_id, moment),
        weekly_cap=moment.weekly_cap,
    ):
        _set_delivery(
            row, DeliveryStatus.HELD, job_id, reason=HELD_WEEKLY_CAP, delivered_at=moment.now
        )
        return
    subject, body = selectors.rendered(notice)
    if domain.email_body_has_amount(subject + "\n" + body):
        _set_delivery(row, DeliveryStatus.HELD, job_id, reason=HELD_AMOUNT, delivered_at=moment.now)
    elif not address:
        _set_delivery(
            row, DeliveryStatus.SENT, job_id, reason=NO_EMAIL_ADDRESS, delivered_at=moment.now
        )
    else:
        _email(row, subject, body, address, moment.now, job_id)


def _recipient(
    row: Delivery, topic: str, now: datetime
) -> tuple[str | None, str, uuid.UUID | None]:
    """(why not sent or None, email address or "", the guardian's ID for a guardian).

    A guardian: the link and the consent are read from the database now (REQ-COM-01,
    REQ-COM-05, D-14), and email goes only to the address verified with the link
    (REQ-COM-09). A student or teacher: the account's address while it is active (call 6c).
    """
    if row.link_id is not None:
        link = GuardianLink.objects.select_related("guardian").get(pk=row.link_id)
        reason = selectors.guardian_reason(link, topic, now=now)
        return reason, link.verified_email, link.guardian_id
    if row.user_id is None:  # the database's delivery_recipient_named check forbids this
        raise ValueError("A student or teacher delivery names an account.")
    contact = accounts_selectors.user_contacts([row.user_id]).get(row.user_id)
    address = contact.email if contact is not None and contact.active else ""
    return None, address, None


def _normal_this_week(guardian_id: uuid.UUID, moment: _Moment) -> int:
    """REQ-COM-07: the guardian's normal messages delivered since Monday 00:00 (business
    time, decision note 009); messages already held for the summary do not count."""
    return (
        Delivery.objects.filter(
            recipient_kind="guardian",
            link__guardian_id=guardian_id,
            notice__urgent=False,
            delivered_at__gte=domain.week_start(moment.now, moment.time_zone),
        )
        .exclude(reason=HELD_WEEKLY_CAP)
        .count()
    )


def _set_delivery(
    row: Delivery,
    to_status: str,
    job_id: uuid.UUID | None,
    *,
    reason: str = "",
    delivered_at: datetime | None = None,
    changes: dict[str, object] | None = None,
) -> None:
    """REQ-GEN-06 through core's compare-and-set; the audit row has the status change and
    the reason (REQ-GEN-05)."""
    columns: dict[str, object] = {"reason": reason, **(changes or {})}
    if delivered_at is not None and row.delivered_at is None:
        columns["delivered_at"] = delivered_at
    change = change_status(
        Delivery,
        pk=row.pk,
        to_status=to_status,
        allowed=DELIVERY_TRANSITIONS,
        user_id=system_user_id(row.organization_id),
        changes=columns,
    )
    record_audit(
        organization_id=row.organization_id,
        actor_type=ActorType.JOB,
        actor_id=job_id,
        action=f"delivery_{to_status}",
        object_type="delivery",
        object_id=row.id,
        changes={"status": [change.from_status, change.to_status]},
        reason=reason,
    )


def _local_catcher_only() -> None:
    """TR-INT-03, L-06: email goes only to the local mail catcher (Mailpit) in development;
    tests use Django's in-memory outbox."""
    if settings.EMAIL_BACKEND == "django.core.mail.backends.smtp.EmailBackend" and (
        settings.EMAIL_HOST not in LOCAL_MAIL_HOSTS
    ):
        raise ImproperlyConfigured("Email goes only to the local mail catcher (TR-INT-03).")


def _email(
    row: Delivery,
    subject: str,
    body: str,
    address: str,
    now: datetime,
    job_id: uuid.UUID | None,
) -> None:
    """One email attempt (REQ-COM-09, TR-INT-03). A failure never raises (lock L57(g)): the
    delivery shows "Email delayed" and a retry job is queued while attempts are left."""
    _local_catcher_only()
    attempts = row.email_attempts + 1
    try:
        send_mail(subject, body, None, [address])
        delivered = True
    except OSError:  # smtplib's errors are OSErrors
        delivered = False
    if row.status == DeliveryStatus.FAILED and not delivered:
        Delivery.objects.filter(pk=row.pk).update(email_attempts=attempts)
        record_audit(
            organization_id=row.organization_id,
            actor_type=ActorType.JOB,
            actor_id=job_id,
            action="delivery_email_failed",
            object_type="delivery",
            object_id=row.id,
            changes={"email_attempts": [row.email_attempts, attempts]},
        )
    else:
        to_status = DeliveryStatus.SENT if delivered else DeliveryStatus.FAILED
        _set_delivery(
            row, to_status, job_id, delivered_at=now, changes={"email_attempts": attempts}
        )
    if domain.retry_email(attempts_made=attempts, delivered=delivered):
        enqueue_job(
            organization_id=row.organization_id,
            kind=RETRY_EMAIL_JOB,
            created_by=system_user_id(row.organization_id),
            payload={"delivery_id": str(row.id)},
            run_after=timezone.now() + retry_delay(attempts),  # a job runs on real time
        )


def run_retry_email(job: Job) -> dict[str, object]:
    """TR-INT-03: try a failed email again. It is a message leaving, so a guardian's link
    and consent are checked again first (REQ-COM-01, REQ-COM-05); if either fails, nothing
    leaves and no further attempt is made (the delivery stays `failed`, D-41)."""
    row = (
        Delivery.objects.select_for_update(of=("self",))
        .select_related("notice__template")
        .get(pk=uuid.UUID(job.payload["delivery_id"]))
    )
    if row.status != DeliveryStatus.FAILED:
        return {"status": row.status}
    now = clock.now()
    reason, address, _ = _recipient(row, row.notice.topic, now)
    if reason is not None:
        Delivery.objects.filter(pk=row.pk).update(reason=reason)
        record_audit(
            organization_id=row.organization_id,
            actor_type=ActorType.JOB,
            actor_id=job.id,
            action="delivery_retry_stopped",
            object_type="delivery",
            object_id=row.id,
            reason=reason,
        )
        return {"status": row.status, "reason": reason}
    if address:
        subject, body = selectors.rendered(row.notice)
        _email(row, subject, body, address, now, job.id)
    return {"status": Delivery.objects.values_list("status", flat=True).get(pk=row.pk)}


# --- Events (decision note 002, L38) ------------------------------------------------------------


def on_student_enrolled(event: StudentEnrolled, delivery: outbox.Delivery) -> None:
    """REQ-COM-01, D-01: the application's links now name the student too. D-13, REQ-ADM-17,
    AC-ADM-04: the "enrolment confirmed" notice (topic "fees") is prepared as a draft for the
    student's guardians and the student's own account (D-30, D-42), which call 12 gives;
    staff preview and send it, and the consent is checked as each message leaves
    (REQ-COM-05). A student with no account gets no delivery row (gates addendum 15 C4)."""
    actor_id = delivery.system_user_id
    links = list(
        GuardianLink.objects.select_for_update(of=("self",))
        .filter(application_id=event.application_id)
        .order_by("created_at", "id")
    )
    for link in links:
        if link.student_id is None:
            GuardianLink.objects.filter(pk=link.pk).update(
                student_id=event.student_id,
                version=F("version") + 1,
                updated_by=actor_id,
                updated_at=timezone.now(),
            )
            record_audit(
                organization_id=link.organization_id,
                actor_type=ActorType.JOB,
                actor_id=delivery.event_id,
                action="guardian_link_enrolled",
                object_type="guardian_link",
                object_id=link.id,
                changes={"student_id": [None, str(event.student_id)]},
            )
    student = admissions_selectors.student_summary(event.student_id)  # call 12
    _prepare_from_event(
        "enrolment_confirmed",
        delivery,
        link_ids=[link.id for link in links],
        student_user_ids=[] if student is None or student.user_id is None else [student.user_id],
        student_id=event.student_id,
        application_id=event.application_id,
    )


def on_timetable_published(event: TimetablePublished, delivery: outbox.Delivery) -> None:
    """REQ-TT-11, D-13: the "timetable change" notice is prepared as a draft for the affected
    people only (D-17, D-30, D-42): the payload's teachers (call 16, emails through call 6c),
    the sections' students (call 10b) and every guardian link of those students. Links that
    are unverified, paused or without consent stay in the draft, so the preview shows each
    one's reason (REQ-COM-04, AC-COM-01). A student with no account gets no delivery row
    (gates addendum 15 C4)."""
    people = _timetable_change_recipients(event.section_ids, event.teacher_ids)
    _prepare_from_event(
        "timetable_change",
        delivery,
        link_ids=people.link_ids,
        student_user_ids=people.student_user_ids,
        teacher_user_ids=people.teacher_user_ids,
        section_ids=event.section_ids,
    )


@dataclass(frozen=True)
class _Recipients:
    link_ids: list[uuid.UUID]
    student_user_ids: list[uuid.UUID]
    teacher_user_ids: list[uuid.UUID]


def _timetable_change_recipients(
    section_ids: Iterable[uuid.UUID], teacher_ids: Iterable[uuid.UUID]
) -> _Recipients:
    """REQ-TT-11, REQ-COM-04, D-25, D-42: who the "timetable change" notice goes to: the
    teachers (call 16), the sections' students with an account (call 10b; gates addendum 15
    C4) and every guardian link of those students, verified or not. Used by the event and by
    a staff draft (013 W-23, K-44 R18)."""
    teachers = faculty_selectors.teacher_contacts(teacher_ids)  # call 16
    students = admissions_selectors.students_in_sections(section_ids)  # call 10b
    link_ids = GuardianLink.objects.filter(
        student_id__in=[student.student_id for student in students]
    ).values_list("id", flat=True)
    return _Recipients(
        link_ids=list(link_ids),
        student_user_ids=[s.user_id for s in students if s.user_id is not None],
        teacher_user_ids=[teacher.user_id for teacher in teachers],
    )


# 013 W-23, D-57, L-27: the only notice type staff compose; the others come from events.
COMPOSED_NOTICE_TYPE = "timetable_change"


def compose_section_notice(
    *, notice_type: str, section_ids: Iterable[uuid.UUID], actor_id: uuid.UUID
) -> uuid.UUID:
    """013 W-23, D-57: a draft of the approved "timetable change" notice for the sections the
    sender picks, with no free text (L-27). The recipients are those of the automatic notice
    for those sections (K-44 R18), with the teachers of the sections' meetings in the live
    published timetable (call 15, K-49 R63). Preview, approval and the consent check at send
    time are unchanged (REQ-COM-04, REQ-COM-05, REQ-COM-10).

    - 400 naming `notice_type`: any other type (013 W-23).
    - 404 naming `section_ids`: a section not in the organisation (K-44 R18).
    - 400 naming `section_ids`: nobody to tell (K-44 R18).
    - 404 naming `notice_type`: no approved template (`prepare_notice`).
    """
    if notice_type != COMPOSED_NOTICE_TYPE:
        raise ApiError(
            "MALFORMED_REQUEST",
            f"Staff compose only the {COMPOSED_NOTICE_TYPE} notice.",
            fields=_field("notice_type", f"Use {COMPOSED_NOTICE_TYPE}."),
        )
    chosen = list(dict.fromkeys(section_ids))  # K-49 R68: repeats removed, first order kept
    teacher_ids: set[uuid.UUID] = set()
    for section_id in chosen:
        if admissions_selectors.section(section_id) is None:  # call 7
            raise ApiError("NOT_FOUND", "No such section.", fields=_field("section_ids"))
        published = timetable_selectors.published_for_section(section_id)  # call 15
        if published is not None:
            teacher_ids.update(meeting.teacher_id for meeting in published.meetings)
    people = _timetable_change_recipients(chosen, teacher_ids)
    if not (people.link_ids or people.student_user_ids or people.teacher_user_ids):
        raise ApiError(
            "MALFORMED_REQUEST",
            "These sections have nobody to tell.",
            fields=_field("section_ids", "No student, guardian or teacher."),
        )
    return prepare_notice(
        notice_type=notice_type,
        link_ids=people.link_ids,
        urgent=False,
        actor_id=actor_id,
        student_user_ids=people.student_user_ids,
        teacher_user_ids=people.teacher_user_ids,
        section_ids=chosen,
    )


def _prepare_from_event(
    notice_type: str,
    delivery: outbox.Delivery,
    *,
    link_ids: list[uuid.UUID],
    student_user_ids: Iterable[uuid.UUID] = (),
    teacher_user_ids: Iterable[uuid.UUID] = (),
    student_id: uuid.UUID | None = None,
    application_id: uuid.UUID | None = None,
    section_ids: Iterable[uuid.UUID] = (),
) -> None:
    """A draft when there is someone to tell and an approved template; otherwise an audit
    row says why no notice was prepared."""
    student_user_ids = list(student_user_ids)
    teacher_user_ids = list(teacher_user_ids)
    reason = ""
    if not link_ids and not student_user_ids and not teacher_user_ids:
        reason = "no recipients"
    elif current_template(notice_type) is None:
        reason = "no approved template"
    if reason:
        record_audit(
            organization_id=delivery.organization_id,
            actor_type=ActorType.JOB,
            actor_id=delivery.event_id,
            action="notice_not_prepared",
            object_type="notice",
            reason=f"{notice_type}: {reason}",
        )
        return
    prepare_notice(
        notice_type=notice_type,
        link_ids=link_ids,
        urgent=False,
        actor_id=delivery.system_user_id,
        student_user_ids=student_user_ids,
        teacher_user_ids=teacher_user_ids,
        student_id=student_id,
        application_id=application_id,
        section_ids=section_ids,
    )
