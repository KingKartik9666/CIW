"""ParentConnect (CI-M3) rules as pure functions (TR-ARC-03).

No Django, no database, no clock. The caller passes the current time and every policy
value, which it reads from settings rows (TR-ARC-09). Times are timezone-aware datetimes
(stored in UTC); the organisation's time zone is passed by name, for example
"Asia/Kolkata" (TR-DAT-03).
"""

import re
from collections import Counter
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from string import Template
from typing import Literal
from zoneinfo import ZoneInfo

# REQ-COM-02
TOPICS = ("fees", "timetable", "attendance", "notices")

# D-13: the two P0 notice types, each with the topic a guardian must have consented to.
NOTICE_TOPICS = {"enrolment_confirmed": "fees", "timetable_change": "timetable"}

# REQ-COM-03, D-01
ADULT_AGE = 18

# Why a message is not sent (REQ-COM-04 preview) and the delivery status at send time.
SKIPPED_LINK = "skipped_link"  # REQ-COM-01; the name is chosen here, docs/02 gives none
SKIPPED_CONSENT = "skipped_consent"  # REQ-COM-05

# Why a consent entry may not be stored. The names are chosen here; docs/02 gives none.
NO_CONSENT_LINK_NOT_VERIFIED = "link_not_verified"  # REQ-COM-02
NO_CONSENT_UNDER_18 = "student_under_18"  # docs/02 §3, "own (18+)"

# REQ-COM-09: the P0 channels. The portal copy (in-app) always exists.
IN_APP = "in_app"
EMAIL = "email"
CHANNELS = (IN_APP, EMAIL)

# REQ-COM-09, TR-INT-03: the email copy.
EMAIL_ATTEMPTS = 3  # TR-INT-03: attempts in total
EMAIL_SENT = "sent"
EMAIL_DELAYED = "email_delayed"  # shown as "Email delayed" (REQ-COM-09)

Giver = Literal["guardian", "student"]


def _local(moment: datetime, time_zone: str) -> datetime:
    """The same moment on the organisation's wall clock (TR-DAT-03)."""
    if moment.tzinfo is None:
        raise ValueError("time must carry a time zone (TR-DAT-03)")
    return moment.astimezone(ZoneInfo(time_zone))


@dataclass(frozen=True)
class ConsentEntry:
    """One guardian_consent row (REQ-COM-02).

    given_by is whose decision it is: the guardian, or the student from 18 (docs/02 §3). During
    the application the applicant is the "student" here (D-01).
    """

    topic: str
    granted: bool
    given_by: Giver
    recorded_at: datetime

    def __post_init__(self) -> None:
        if self.topic not in TOPICS:
            raise ValueError(f"unknown topic {self.topic!r} (REQ-COM-02)")
        if self.recorded_at.tzinfo is None:
            raise ValueError("recorded_at must carry a time zone (TR-DAT-03)")


# --- REQ-COM-03: age ---------------------------------------------------------------------------


def age_on(date_of_birth: date, day: date) -> int:
    """Age in whole years on a given day."""
    had_birthday = (day.month, day.day) >= (date_of_birth.month, date_of_birth.day)
    return day.year - date_of_birth.year - (0 if had_birthday else 1)


def adult_from(date_of_birth: date) -> date:
    """The 18th birthday: the first day on which age_on() is ADULT_AGE."""
    year = date_of_birth.year + ADULT_AGE
    try:
        return date_of_birth.replace(year=year)
    except ValueError:  # born on 29 February and that year has none; age_on() agrees
        return date(year, 3, 1)


# --- REQ-COM-01, D-14: a verified link ----------------------------------------------------------


def _same_email(first: str, second: str) -> bool:
    """Compared as accounts stores emails: lower case, no spaces around."""
    return first.strip().lower() == second.strip().lower()


def link_is_verified(*, verified_email: str | None, current_email: str) -> bool:
    """REQ-COM-01, D-14: staff verify the guardian's email address together with the link.

    verified_email is the address staff verified with the link (None until they do). The link
    counts as verified only while the guardian's current address is that same address, so a
    changed address makes the link unverified again. Email goes only to verified_email
    (REQ-COM-09). A blank verified_email is no address, so it never verifies a link.
    """
    if verified_email is None or not verified_email.strip():
        return False
    return _same_email(verified_email, current_email)


# --- REQ-COM-02, D-01: when a consent entry may be stored ---------------------------------------


def consent_refusal(
    *, link_verified: bool, given_by: Giver, date_of_birth: date, now: datetime, time_zone: str
) -> str | None:
    """None means the consent entry may be stored; otherwise the reason it may not.

    REQ-COM-02: only on a verified link. docs/02 §3: the student, or the applicant during the
    application (D-01), gives consent from 18; the guardian at any age. `now` is business
    time from the demo clock (decision note 003). Lock L57(i): the age is checked before
    the link.
    """
    adult = can_give_consent(date_of_birth=date_of_birth, now=now, time_zone=time_zone)
    if given_by == "student" and not adult:
        return NO_CONSENT_UNDER_18
    if not link_verified:
        return NO_CONSENT_LINK_NOT_VERIFIED
    return None


def can_give_consent(*, date_of_birth: date, now: datetime, time_zone: str) -> bool:
    """docs/02 §3, D-01: the student, or the applicant during the application, gives consent
    from 18, on the organisation's local date (TR-DAT-03). Student S4's `can_consent` (013)."""
    return age_on(date_of_birth, _local(now, time_zone).date()) >= ADULT_AGE


# --- REQ-COM-02, REQ-COM-03: which topics are consented now -------------------------------------


def _latest(entries: Iterable[ConsentEntry], topic: str, given_by: Giver) -> ConsentEntry | None:
    """The entry stored last for one topic from one giver (decision note 003: insertion
    order, so no clock can reorder consents)."""
    found: ConsentEntry | None = None
    for entry in entries:
        if entry.topic == topic and entry.given_by == given_by:
            found = entry
    return found


def consented_topics(
    entries: Iterable[ConsentEntry], *, date_of_birth: date, now: datetime, time_zone: str
) -> frozenset[str]:
    """Topics on which the guardian may be told about the student at this moment.

    `entries` are every consent entry of the link, in the order they were stored (decision
    note 003). Call it again just before each message leaves, with entries read at that
    moment (REQ-COM-05). There is no exception for a legal duty to inform (D-14).

    recorded_at is real time and the 18th birthday is business time (decision note 003), so
    they are never compared here. A student entry exists only if consent_refusal() allowed
    it, and that already refuses a student under 18 on business time.
    """
    entries = list(entries)
    is_adult = _local(now, time_zone).date() >= adult_from(date_of_birth)
    topics: set[str] = set()
    for topic in TOPICS:
        guardian = _latest(entries, topic, "guardian")
        student = _latest(entries, topic, "student")
        # REQ-COM-02, REQ-COM-05: a guardian whose latest word is "no" gets nothing.
        if guardian is not None and not guardian.granted:
            continue
        if is_adult:
            # REQ-COM-03: the student decides; a guardian's grant alone is paused.
            if student is None or not student.granted:
                continue
        elif guardian is None:  # REQ-COM-02: default is no message
            continue
        topics.add(topic)
    return frozenset(topics)


# --- D-13: the two P0 notice types ----------------------------------------------------------------


def notice_topic(notice_type: str) -> str:
    """The topic whose consent a guardian needs for this notice type (D-13)."""
    if notice_type not in NOTICE_TOPICS:
        raise ValueError(f"unknown notice type {notice_type!r} (D-13)")
    return NOTICE_TOPICS[notice_type]


# --- REQ-COM-01, REQ-COM-04, REQ-COM-05, REQ-COM-11: who receives and who sees -------------------


def recipient_check(
    *, link_verified: bool, topic: str, consented_topics: frozenset[str]
) -> str | None:
    """None means send; otherwise the reason it is not sent. Used for the preview and again
    at send time (REQ-COM-04, REQ-COM-05). The link is checked first (REQ-COM-01).

    None counts the guardian as "to send" whatever happens to the email, because the portal
    copy always exists (REQ-COM-04, REQ-COM-09). No argument can skip the consent check: no
    legal-duty exception (D-14), and urgency does not count here.
    """
    if topic not in TOPICS:
        raise ValueError(f"unknown topic {topic!r} (REQ-COM-02)")
    if not link_verified:
        return SKIPPED_LINK
    if topic not in consented_topics:
        return SKIPPED_CONSENT
    return None


@dataclass(frozen=True)
class NoticePreview:
    """REQ-COM-04: how many receive the notice, how many do not, and why."""

    to_send: int
    not_sent: int
    reasons: dict[str, int]


def preview_counts(reasons: Iterable[str | None]) -> NoticePreview:
    """Count the results of recipient_check() for every guardian of the chosen students."""
    results = list(reasons)
    not_sent = Counter(reason for reason in results if reason is not None)
    return NoticePreview(
        to_send=results.count(None), not_sent=sum(not_sent.values()), reasons=dict(not_sent)
    )


def visible_topics(*, link_verified: bool, consented_topics: frozenset[str]) -> frozenset[str]:
    """REQ-COM-11: what a guardian may see about one student. Without a verified link,
    nothing, and the caller answers as if the page did not exist (TR-API-07)."""
    if not link_verified:
        return frozenset()
    return consented_topics


# --- REQ-COM-09, TR-INT-03: the email copy ------------------------------------------------------


def email_status(*, delivered: bool) -> str:
    """What the delivery shows for its email copy. The portal copy stays either way."""
    if delivered:
        return EMAIL_SENT
    return EMAIL_DELAYED


def retry_email(*, attempts_made: int, delivered: bool) -> bool:
    """True when a failed email is tried again (TR-INT-03: EMAIL_ATTEMPTS in total).

    Each attempt is a message leaving, so the caller checks the link and the consent again
    first (REQ-COM-01, REQ-COM-05).
    """
    return not delivered and attempts_made < EMAIL_ATTEMPTS


# --- REQ-COM-08: no amount in an email -----------------------------------------------------------

# A currency mark written next to a number makes that number an amount: "₹28,600",
# "Rs. 28,600.00", "INR 286", "28,600 INR", "50 paise". Commas and paise come after the first
# digit, so the mark and one digit beside it are enough. \b keeps "Mrs 5" and "18 yrs" out.
# ₹ and ₨ (U+20A8) are both rupee signs. Between a mark and its number there may be spaces and
# the punctuation people put there: "Rs. 28,600", "Rs: 28,600", "Rs-28,600", "(₹): 28,600".
# The "/-" ending ("28,600/-") means whole rupees, so it is a currency mark on its own.
_MARK_BEFORE_NUMBER = re.compile(r"(₹|₨|\bRs|\bINR|\brupees?|\bpaise)[\s.:()\-]*\d", re.IGNORECASE)
_MARK_AFTER_NUMBER = re.compile(r"\d\s*(₹|₨|Rs\b|INR\b|rupees?\b|paise\b)", re.IGNORECASE)
_SLASH_DASH_ENDING = re.compile(r"\d/-")


def email_body_has_amount(body: str) -> bool:
    """REQ-COM-08: True when an email body holds an amount, so it must not leave by email.

    Every email template (REQ-COM-10) must give False here. A number with no currency mark
    (a date, a time, APP-, STU- or RCT- numbers) is not an amount.
    """
    return bool(
        _MARK_BEFORE_NUMBER.search(body)
        or _MARK_AFTER_NUMBER.search(body)
        or _SLASH_DASH_ENDING.search(body)
    )


# --- REQ-COM-06: quiet hours --------------------------------------------------------------------


def in_quiet_hours(at: datetime, time_zone: str, *, quiet_start: time, quiet_end: time) -> bool:
    """Quiet from quiet_start (included) to quiet_end (not included), on the organisation's
    clock. At quiet_end the notices waiting for the morning go out (deliveries stay `queued`
    with `send_after`, lock L57(o)), so quiet_end itself is not quiet."""
    clock = _local(at, time_zone).time()
    if quiet_start > quiet_end:  # the window crosses midnight, for example 20:00 to 08:00
        return clock >= quiet_start or clock < quiet_end
    return quiet_start <= clock < quiet_end


def next_send_time(
    at: datetime, time_zone: str, *, urgent: bool, quiet_start: time, quiet_end: time
) -> datetime:
    """The earliest moment (UTC) at which a notice may leave, asked at moment `at`.

    `urgent` means an approved urgent notice: approved by the registrar, or sent by the
    registrar, whose send is the approval (REQ-COM-10, D-43, L-19).
    """
    if urgent or not in_quiet_hours(at, time_zone, quiet_start=quiet_start, quiet_end=quiet_end):
        return at
    local = _local(at, time_zone)
    release_day = local.date()
    if local.time() >= quiet_end:  # evening part of the window: release tomorrow morning
        release_day += timedelta(days=1)
    release = datetime.combine(release_day, quiet_end, tzinfo=ZoneInfo(time_zone))
    return release.astimezone(UTC)


# --- REQ-COM-07: weekly cap ---------------------------------------------------------------------


def week_start(at: datetime, time_zone: str) -> datetime:
    """The moment (UTC) at which the week containing `at` began, on the organisation's clock.

    REQ-COM-07, decision note 009 (accepted 2026-12-27): a week starts on Monday at 00:00 in
    the organisation's time zone. Changing the start day changes only the marked line.
    """
    local = _local(at, time_zone)
    days_since_start = local.weekday()  # REQ-COM-07, decision note 009: Monday is 0
    first_day = local.date() - timedelta(days=days_since_start)
    return datetime.combine(first_day, time(0, 0), tzinfo=ZoneInfo(time_zone)).astimezone(UTC)


def goes_into_summary(*, urgent: bool, normal_messages_this_week: int, weekly_cap: int) -> bool:
    """True when this message must wait for the guardian's summary instead of going alone.

    The cap counts normal messages only. The caller counts the normal messages already
    sent since week_start() (REQ-COM-07).
    """
    if urgent:
        return False
    return normal_messages_this_week >= weekly_cap


# --- REQ-COM-10: checks before a notice may be sent -------------------------------------------


def empty_placeholders(values: Mapping[str, str | None]) -> list[str]:
    """Names of placeholders with no text; a notice with any of them cannot be sent."""
    return sorted(name for name, value in values.items() if value is None or not value.strip())


def needs_registrar_approval(recipient_count: int, *, limit: int) -> bool:
    return recipient_count > limit


# Lock L57(h): "more than 100 people" (REQ-COM-10) is a constant, counting every recipient
# (D-25).
LARGE_NOTICE = 100


def send_needs_approval(
    *, urgent: bool, recipient_count: int, limit: int, sender_is_registrar: bool
) -> bool:
    """REQ-COM-10, D-33: an urgent notice, or one to more than `limit` people, waits for the
    registrar's approval. D-43, L-19: the registrar's own send is the approval."""
    if sender_is_registrar:
        return False
    return urgent or needs_registrar_approval(recipient_count, limit=limit)


def placeholder_names(body: str) -> list[str]:
    """The $placeholders of a template body (REQ-COM-10), sorted."""
    return sorted(set(Template(body).get_identifiers()))


def render(body: str, values: Mapping[str, str]) -> str:
    """The template body with each $placeholder replaced; a missing one raises KeyError, so
    check empty_placeholders() first (REQ-COM-10)."""
    return Template(body).substitute(values)


def render_draft(body: str, values: Mapping[str, str]) -> str:
    """The staff view of a draft (013 Staff N2, K-49 R66): like render(), but a placeholder
    with no value stays as written instead of raising. Messages are sent with render()."""
    return Template(body).safe_substitute(values)
