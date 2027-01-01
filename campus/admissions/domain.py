"""Admissions business rules as pure functions (TR-ARC-03).

No Django, no database, no clock: the current date or time is always an argument.
Policy values (eligibility rules, the document checklist) are arguments too, because they
come from approved settings rows at runtime (REQ-ADM-09, TR-ARC-09).
"""

import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from enum import StrEnum
from zoneinfo import ZoneInfo

# --- Statuses ---------------------------------------------------------------------------


class ApplicationStatus(StrEnum):
    """REQ-ADM-11 (rejected: D-09)."""

    DRAFT = "draft"
    SUBMITTED = "submitted"
    IN_REVIEW = "in_review"
    ELIGIBLE = "eligible"
    NOT_ELIGIBLE = "not_eligible"
    OFFERED = "offered"
    ACCEPTED = "accepted"
    ENROLLED = "enrolled"
    WITHDRAWN = "withdrawn"
    EXPIRED = "expired"
    REJECTED = "rejected"


class DocumentStatus(StrEnum):
    """REQ-ADM-05."""

    MISSING = "missing"
    UPLOADED = "uploaded"
    VERIFIED = "verified"
    RETURNED = "returned"


S = ApplicationStatus  # a short name for the tables below

# REQ-ADM-11, D-09, D-10. A final status has no way out. Every other status is open, and
# an open status may also go to withdrawn.
FINAL_STATUSES = frozenset({S.ENROLLED, S.WITHDRAWN, S.EXPIRED, S.REJECTED})

APPLICATION_TRANSITIONS: dict[ApplicationStatus, frozenset[ApplicationStatus]] = {
    S.DRAFT: frozenset({S.SUBMITTED, S.WITHDRAWN}),
    S.SUBMITTED: frozenset({S.IN_REVIEW, S.WITHDRAWN}),
    S.IN_REVIEW: frozenset({S.ELIGIBLE, S.NOT_ELIGIBLE, S.WITHDRAWN}),
    # D-09: in_review is the registrar's query, rejected the registrar's rejection.
    S.ELIGIBLE: frozenset({S.OFFERED, S.IN_REVIEW, S.REJECTED, S.WITHDRAWN}),
    # D-09: only a person sets not_eligible (REQ-ADM-10, see below).
    S.NOT_ELIGIBLE: frozenset({S.REJECTED, S.WITHDRAWN}),
    # D-10: accepted and enrolled come only from the first instalment (see below).
    S.OFFERED: frozenset({S.ACCEPTED, S.EXPIRED, S.WITHDRAWN}),
    S.ACCEPTED: frozenset({S.ENROLLED, S.WITHDRAWN}),
    S.ENROLLED: frozenset(),
    S.WITHDRAWN: frozenset(),
    S.EXPIRED: frozenset(),
    S.REJECTED: frozenset(),
}

# Statuses that a job or an AI agent may never set: not_eligible (REQ-ADM-10), offered
# (REQ-GEN-04) and rejected (D-09).
STATUSES_SET_ONLY_BY_A_PERSON = frozenset({S.NOT_ELIGIBLE, S.OFFERED, S.REJECTED})

# D-10, REQ-ADM-17: statuses that no person sets; only the first-instalment handler does.
STATUSES_SET_ONLY_ON_FIRST_INSTALMENT = frozenset({S.ACCEPTED, S.ENROLLED})

# REQ-ADM-05, REQ-ADM-06. A new upload replaces the current file (its history is kept).
# D-31: a verified document may be returned until the offer is made (the service checks the
# offer, L52(l)).
DOCUMENT_TRANSITIONS: dict[DocumentStatus, frozenset[DocumentStatus]] = {
    DocumentStatus.MISSING: frozenset({DocumentStatus.UPLOADED}),
    DocumentStatus.UPLOADED: frozenset(
        {DocumentStatus.UPLOADED, DocumentStatus.VERIFIED, DocumentStatus.RETURNED}
    ),
    DocumentStatus.RETURNED: frozenset({DocumentStatus.UPLOADED}),
    DocumentStatus.VERIFIED: frozenset({DocumentStatus.RETURNED}),
}


def can_change_status(current: ApplicationStatus, target: ApplicationStatus) -> bool:
    """REQ-ADM-11, REQ-GEN-06."""
    return target in APPLICATION_TRANSITIONS[current]


def needs_a_person(target: ApplicationStatus) -> bool:
    """REQ-ADM-10, REQ-GEN-04, D-09: True if a job or an AI agent may never set this status."""
    return target in STATUSES_SET_ONLY_BY_A_PERSON


def closed_to_documents(status: ApplicationStatus) -> bool:
    """Owner ruling K-21 and A5 (REQ-ADM-11, D-09, TR-AI-06): a withdrawn or rejected
    application takes no new file, no document decision and no reading."""
    return status in (S.WITHDRAWN, S.REJECTED)


def set_only_on_first_instalment(target: ApplicationStatus) -> bool:
    """D-10: True if no person may ask for this status (there is no accept action)."""
    return target in STATUSES_SET_ONLY_ON_FIRST_INSTALMENT


def can_change_document_status(current: DocumentStatus, target: DocumentStatus) -> bool:
    """REQ-ADM-05, REQ-ADM-06."""
    return target in DOCUMENT_TRANSITIONS[current]


def reason_given(text: str) -> bool:
    """True if the text is not blank.

    Used for the reason of a returned document (REQ-ADM-06) and of a rejection
    (REQ-ADM-11, D-09), and for the note of a query (D-09).
    """
    return text.strip() != ""


def documents_not_uploaded(
    checklist: Iterable[str], statuses: Mapping[str, DocumentStatus]
) -> list[str]:
    """REQ-ADM-04, L52(b): the checklist kinds with no file to check (missing, or returned
    and not uploaded again), in checklist order. Submission waits for them."""
    waiting = (DocumentStatus.MISSING, DocumentStatus.RETURNED)
    return [kind for kind in checklist if statuses.get(kind, DocumentStatus.MISSING) in waiting]


def unverified_documents(
    checklist: Iterable[str], statuses: Mapping[str, DocumentStatus]
) -> list[str]:
    """REQ-ADM-12, REQ-ADM-14 (and the start condition of REQ-ADM-08).

    Returns the checklist kinds that are not verified, in checklist order. A kind with
    no document row counts as missing.
    """
    return [
        kind
        for kind in checklist
        if statuses.get(kind, DocumentStatus.MISSING) != DocumentStatus.VERIFIED
    ]


# --- Time (TR-DAT-03) -------------------------------------------------------------------


def _require_time_zone(moment: datetime) -> None:
    if moment.tzinfo is None or moment.utcoffset() is None:
        raise ValueError("A time must carry its time zone (TR-DAT-03).")


def local_date(now: datetime, time_zone: str) -> date:
    """TR-DAT-03: the organisation's calendar date at the moment `now`."""
    _require_time_zone(now)
    return now.astimezone(ZoneInfo(time_zone)).date()


def deadline_passed(deadline: datetime, now: datetime) -> bool:
    """True once `now` has reached `deadline`.

    A seat hold ends at the reply time (REQ-ADM-16, D-10), and an offer needs a reply
    time still in the future (REQ-ADM-14). Both are active while now < deadline.
    """
    _require_time_zone(deadline)
    _require_time_zone(now)
    return now >= deadline


def waiting_days(status_set_at: datetime, now: datetime) -> int:
    """Lock L52(i): whole days of real time since the application's status was set."""
    return max(0, (now - status_set_at).days)


def age_on(date_of_birth: date, on: date) -> int:
    """Completed years on a date (REQ-ADM-08, docs/02 §4.1)."""
    years = on.year - date_of_birth.year
    if (on.month, on.day) < (date_of_birth.month, date_of_birth.day):
        years -= 1
    return years


# --- Seats (REQ-ADM-13, REQ-ADM-14, REQ-ADM-16, TR-CON-01) -----------------------------


def free_seats(capacity: int, enrolled: int, active_holds: int) -> int:
    """REQ-ADM-13."""
    return capacity - enrolled - active_holds


def seat_is_free(free: int) -> bool:
    """REQ-ADM-14 seat check, made inside the section lock (TR-CON-01: NO_SEAT otherwise)."""
    return free > 0


def offer_expires(status: ApplicationStatus, reply_by: datetime, now: datetime) -> bool:
    """REQ-ADM-16, D-10, AC-ADM-03: an offer still unpaid at its reply time expires."""
    return status == S.OFFERED and deadline_passed(reply_by, now)


# --- Eligibility (REQ-ADM-08, REQ-ADM-09, REQ-ADM-10) -----------------------------------

MET = "met"
NOT_MET = "not met"
NOT_APPLICABLE = "not applicable"


@dataclass(frozen=True)
class EligibilityRules:
    """One programme's rules, read from an approved settings row (REQ-ADM-09, TR-ARC-09).

    An age limit is None when the programme sets none; DCA sets none (REQ-ADM-08,
    docs/02 §4.1).
    """

    min_class_12_percent: Decimal
    min_age_years: int | None = None
    max_age_years: int | None = None


@dataclass(frozen=True)
class RuleResult:
    """REQ-ADM-08: one rule with its value and its result (MET, NOT_MET or NOT_APPLICABLE)."""

    rule: str
    value: Decimal | int
    result: str


def age_check(rules: EligibilityRules, date_of_birth: date, today: date) -> str:
    """REQ-ADM-08, docs/02 §4.1: the age is checked only if the programme sets limits."""
    if rules.min_age_years is None and rules.max_age_years is None:
        return NOT_APPLICABLE
    age = age_on(date_of_birth, today)
    too_young = rules.min_age_years is not None and age < rules.min_age_years
    too_old = rules.max_age_years is not None and age > rules.max_age_years
    if too_young or too_old:
        return NOT_MET
    return MET


def evaluate_eligibility(
    rules: EligibilityRules, *, class_12_percent: Decimal, date_of_birth: date, today: date
) -> list[RuleResult]:
    """REQ-ADM-08. The caller runs it only when every required document is verified.

    `today` is the organisation's local date. Free seats are not a rule here; they are
    checked when the offer is approved (REQ-ADM-14).
    """
    # NaN never meets the rule; comparing a Decimal NaN with >= would raise an error.
    percent_met = not class_12_percent.is_nan() and class_12_percent >= rules.min_class_12_percent
    return [
        RuleResult("class_12_percent", class_12_percent, MET if percent_met else NOT_MET),
        RuleResult("age", age_on(date_of_birth, today), age_check(rules, date_of_birth, today)),
    ]


def all_rules_met(results: Iterable[RuleResult]) -> bool:
    """REQ-ADM-08: True means the application may become eligible.

    A rule that is not applicable does not block. False never sets a status:
    not_eligible needs a person to confirm it (REQ-ADM-10).
    """
    return all(result.result != NOT_MET for result in results)


# --- Offer (REQ-ADM-14, TR-CON-01) ------------------------------------------------------


class OfferProblem(StrEnum):
    """REQ-ADM-14, L52(c): why an offer is refused before the seat is looked at."""

    STATUS_NOT_ELIGIBLE = "status_not_eligible"
    DOCUMENT_MISSING = "document_missing"
    NOT_RECOMMENDED = "not_recommended"  # L52(c): nobody recommended the offer
    RECOMMENDER_DECIDES = "recommender_decides"  # D-07, REQ-GEN-04
    REPLY_DATE_NOT_IN_FUTURE = "reply_date_not_in_future"


@dataclass(frozen=True)
class OfferRefusal:
    problem: OfferProblem
    documents: tuple[str, ...] = ()  # REQ-ADM-14: DOCUMENT_MISSING names each one


@dataclass(frozen=True)
class Deciders:
    """L52(c), D-07: who recommended the offer (None if nobody did) and who approves it."""

    recommended_by: object | None
    approver: object


def offer_refusal(
    status: ApplicationStatus,
    checklist: Iterable[str],
    document_statuses: Mapping[str, DocumentStatus],
    *,
    reply_by: datetime,
    now: datetime,
    deciders: Deciders | None = None,
) -> OfferRefusal | None:
    """REQ-ADM-14, TR-CON-01: the checks made first, in the order of L52(c): status,
    documents, recommendation, reply date. The service always passes `deciders`; without
    them only the three REQ-ADM-14 checks run.

    None means the offer may go on to the seat check (seat_is_free) inside the lock.
    """
    if status != S.ELIGIBLE:
        return OfferRefusal(OfferProblem.STATUS_NOT_ELIGIBLE)
    missing = unverified_documents(checklist, document_statuses)
    if missing:
        return OfferRefusal(OfferProblem.DOCUMENT_MISSING, tuple(missing))
    if deciders is not None and deciders.recommended_by is None:
        return OfferRefusal(OfferProblem.NOT_RECOMMENDED)
    if deciders is not None and deciders.recommended_by == deciders.approver:
        return OfferRefusal(OfferProblem.RECOMMENDER_DECIDES)
    if deadline_passed(reply_by, now):
        return OfferRefusal(OfferProblem.REPLY_DATE_NOT_IN_FUTURE)
    return None


# --- Enrolment and readable numbers (REQ-ADM-17, D-10, TR-DAT-04) -----------------------


class FirstInstalmentOutcome(StrEnum):
    """REQ-ADM-17, D-10: what admissions does when first_instalment_paid arrives (D-11)."""

    ENROL = "enrol"  # offered -> accepted -> enrolled in one step
    # No status change; an audit entry records the payment (finance keeps the receipt).
    KEEP_STATUS_AND_AUDIT = "keep_status_and_audit"
    NO_CHANGE = "no_change"  # enrolled: the same event delivered again (TR-ARC-04)


# D-10: the statuses the first instalment moves an offered application through, in order.
FIRST_INSTALMENT_STEPS = (S.ACCEPTED, S.ENROLLED)


def first_instalment_outcome(status: ApplicationStatus) -> FirstInstalmentOutcome:
    """REQ-ADM-17, D-10: only an application that is still offered is enrolled.

    D-19: before calling this, the handler applies the expiry boundary on business time
    with offer_expires, as the expiry job does (REQ-ADM-16). An offer whose reply time
    has passed therefore arrives here as expired.

    Expired and withdrawn (G0 addendum 2) get KEEP_STATUS_AND_AUDIT, and so does any
    other status that cannot normally receive a payment, so that no payment which
    changes nothing goes unrecorded. Only enrolled, a repeated event, gets NO_CHANGE.
    """
    if status == S.OFFERED:
        return FirstInstalmentOutcome.ENROL
    if status == S.ENROLLED:
        return FirstInstalmentOutcome.NO_CHANGE
    return FirstInstalmentOutcome.KEEP_STATUS_AND_AUDIT


def application_number(year: int, sequence: int) -> str:
    """TR-DAT-04, for example APP-2026-0187."""
    return f"APP-{year:04d}-{sequence:04d}"


def student_number(intake_year: int, sequence: int) -> str:
    """REQ-ADM-17, TR-DAT-04, for example STU-27-0034 for the January 2027 intake."""
    return f"STU-{intake_year % 100:02d}-{sequence:04d}"


# --- Names (REQ-ADM-01, REQ-ADM-18) -----------------------------------------------------


def same_name(a: str, b: str) -> bool:
    """Names are the same when they match ignoring capitals and extra spaces."""
    return " ".join(a.split()).casefold() == " ".join(b.split()).casefold()


def names_to_check(full_name: str, names_on_documents: Mapping[str, str]) -> list[str]:
    """REQ-ADM-18: document kinds whose name differs from the application's full name.

    The result is only a flag for a person; it never changes a status.
    """
    return [kind for kind, name in names_on_documents.items() if not same_name(name, full_name)]


# --- Duplicates (REQ-ADM-01) ------------------------------------------------------------

EXACT_REPEAT = "exact_repeat"  # refused with POSSIBLE_DUPLICATE (docs/03 §3.2 unique key)
LOOSER_MATCH = "looser_match"  # the officer is only warned


@dataclass(frozen=True)
class PersonRecord:
    """An enquiry or application as the duplicate check sees it (REQ-ADM-01).

    `programme` and `intake` are the IDs of an application's programme and intake.
    """

    record_id: str
    full_name: str
    date_of_birth: date | None
    mobile: str
    is_application: bool = False
    programme: str = ""
    intake: str = ""


@dataclass(frozen=True)
class PossibleDuplicate:
    record_id: str
    same_mobile: bool
    same_name_and_date_of_birth: bool
    match: str  # EXACT_REPEAT or LOOSER_MATCH


def _same_text(a: str, b: str) -> bool:
    """Equal and not empty: empty values never match (REQ-ADM-01)."""
    return a.strip() != "" and a.strip() == b.strip()


def _same_birth_date(a: PersonRecord, b: PersonRecord) -> bool:
    return a.date_of_birth is not None and a.date_of_birth == b.date_of_birth


def _same_name_and_birth_date(a: PersonRecord, b: PersonRecord) -> bool:
    return _same_birth_date(a, b) and same_name(a.full_name, b.full_name)


def _same_application_key(a: PersonRecord, b: PersonRecord) -> bool:
    """The unique key of an application in docs/03 §3.2 (the organisation is the same)."""
    return (
        a.is_application
        and b.is_application
        and _same_text(a.programme, b.programme)
        and _same_text(a.intake, b.intake)
        and _same_text(a.mobile, b.mobile)
        and _same_birth_date(a, b)
    )


def duplicate_match(new: PersonRecord, record: PersonRecord) -> str | None:
    """REQ-ADM-01: EXACT_REPEAT, LOOSER_MATCH or None."""
    if _same_application_key(new, record):
        return EXACT_REPEAT
    if _same_text(new.mobile, record.mobile) or _same_name_and_birth_date(new, record):
        return LOOSER_MATCH
    return None


def possible_duplicates(
    new: PersonRecord, existing: Iterable[PersonRecord]
) -> list[PossibleDuplicate]:
    """REQ-ADM-01: the records to show the officer, each with why it matched."""
    found = []
    for record in existing:
        match = duplicate_match(new, record)
        if match is not None:
            found.append(
                PossibleDuplicate(
                    record_id=record.record_id,
                    same_mobile=_same_text(new.mobile, record.mobile),
                    same_name_and_date_of_birth=_same_name_and_birth_date(new, record),
                    match=match,
                )
            )
    return found


def refused_as_duplicate(found: Iterable[PossibleDuplicate]) -> bool:
    """REQ-ADM-01: only an exact repeat is refused; looser matches only warn."""
    return any(duplicate.match == EXACT_REPEAT for duplicate in found)


# --- Identity digits (REQ-ADM-19) -------------------------------------------------------


def last_four_digits(identity_number: str) -> str:
    """REQ-ADM-19: the only part of an identity number that is stored."""
    digits = [char for char in identity_number if char in "0123456789"]
    if len(digits) < 4:
        raise ValueError("An identity number needs at least four digits.")
    return "".join(digits[-4:])


# --- Minimal document reader: fixed patterns (D-04, L-11, REQ-ADM-07, TR-AI-08) ---------

# Each pattern reads one typed field from a line of the PDF text layer. Anything else in
# the text, instructions included, matches no pattern and is dropped (T-16).
# [^\S\n] is white space other than a line break: a pattern never runs over lines, so a
# text of many blank lines is read in linear time (D-04: the reader has 60 seconds).
# A "+" after a repeat ({0,119}+, *+) keeps everything it took and never gives any back:
# the spaces at the end of a line are taken once, not split in every possible way.
_NAME_LINE = re.compile(
    r"^[^\S\n]*name[^\S\n]*[:\-][^\S\n]*([A-Za-z][A-Za-z .']{0,119}+)[^\S\n]*$", re.I | re.M
)
_PERCENT_LINE = re.compile(
    r"^[^\S\n]*percentage[^\S\n]*[:\-][^\S\n]*(\d{1,3}(?:\.\d{1,2})?)[^\S\n]*+%?[^\S\n]*+$",
    re.I | re.M,
)
_IDENTITY_LINE = re.compile(
    r"^[^\S\n]*identity number[^\S\n]*[:\-][^\S\n]*+([0-9 X-]{4,20})[^\S\n]*$", re.I | re.M
)


@dataclass(frozen=True)
class DocumentFields:
    """The reader's only output: typed fields, each None when not found (REQ-ADM-07)."""

    name_on_document: str | None
    class_12_percent: Decimal | None
    identity_last_four: str | None  # REQ-ADM-19: never the whole number


def read_typed_fields(text: str) -> DocumentFields:
    """D-04: the fixed-pattern reader of a PDF's text layer. The output is a suggestion
    that a person accepts or corrects; it never changes a status (REQ-GEN-12, T-16)."""
    name = _NAME_LINE.search(text)
    percent = _PERCENT_LINE.search(text)
    identity = _IDENTITY_LINE.search(text)
    class_12_percent = Decimal(percent.group(1)) if percent else None
    if class_12_percent is not None and class_12_percent > 100:
        class_12_percent = None
    try:
        identity_last_four = last_four_digits(identity.group(1)) if identity else None
    except ValueError:  # fewer than four digits: not an identity number
        identity_last_four = None
    return DocumentFields(
        name_on_document=" ".join(name.group(1).split()) if name else None,
        class_12_percent=class_12_percent,
        identity_last_four=identity_last_four,
    )


# --- Application form (REQ-ADM-04, docs/02 §4.1) ----------------------------------------

ADULT_AGE_YEARS = 18  # docs/02 §4.1, guardian row
# docs/02 §4.1 mobile row, L-02, TR-SEC-14 (stub): the fixed development one-time code that
# the officer enters. The value is a project choice; no SMS is sent.
DEVELOPMENT_MOBILE_CODE = "123456"
_PIN_CODE = re.compile(r"[1-9][0-9]{5}")

# docs/02 §4.1 email row. The pieces of an address, as Django's validate_email reads them
# (accounts.services.create_user uses it), written here without Django (TR-ARC-03).
# One word of the part before the "@": the characters allowed in an unquoted address.
_EMAIL_LOCAL_WORD = re.compile(r"[A-Za-z0-9!#$%&'*+/=?^_`{|}~-]+")
# One label of the part after the "@": letters, digits and inner hyphens, 1 to 63 long.
_EMAIL_DOMAIN_LABEL = re.compile(r"[A-Za-z0-9]([A-Za-z0-9-]{0,61}[A-Za-z0-9])?")
# The last label (the top-level domain): letters only, for example "org" or "in", or the
# ASCII form of a top-level domain in another script: "xn--" and 1 to 59 letters or digits,
# for example "xn--h2brj9c" (V-spec-adm-r2-01).
_EMAIL_TOP_LEVEL_LABEL = re.compile(r"[A-Za-z]{2,63}|[Xx][Nn]--[A-Za-z0-9]{1,59}")
_EMAIL_MAX_LENGTH = 320  # RFC 3696 section 3, the same limit Django uses


def email_is_valid(address: str) -> bool:
    """docs/02 §4.1 email row: True if the address is valid.

    Both parts are split on dots and every piece must match its pattern, so an empty
    piece fails: this refuses "..", a leading or trailing dot in either part and a dot
    after the domain. The rule never accepts an address Django's validate_email refuses;
    it refuses a few rare forms Django allows (a quoted name, an IP address or a name
    without a dot after the "@", letters outside A to Z, a hyphen in a letters-only
    top-level domain).
    """
    if len(address) > _EMAIL_MAX_LENGTH or address.count("@") != 1:
        return False
    local_part, domain = address.split("@")
    labels = domain.split(".")
    return (
        all(_EMAIL_LOCAL_WORD.fullmatch(word) for word in local_part.split("."))
        and len(labels) >= 2
        and all(_EMAIL_DOMAIN_LABEL.fullmatch(label) for label in labels)
        and _EMAIL_TOP_LEVEL_LABEL.fullmatch(labels[-1]) is not None
    )


@dataclass(frozen=True)
class ApplicationForm:
    full_name: str
    date_of_birth: date | None
    mobile: str
    mobile_verified: bool
    email: str
    address: str
    pin_code: str
    class_12_percent: Decimal | None
    # docs/02 §4.1 guardian row: name, relation, email; mobile optional.
    guardian_name: str = ""
    guardian_relation: str = ""
    guardian_email: str = ""
    guardian_mobile: str = ""


@dataclass(frozen=True)
class FieldProblem:
    """One entry of the error body's "fields" list (TR-API-06)."""

    name: str
    problem: str


def validate_application(
    form: ApplicationForm, rules: EligibilityRules, *, today: date, intake_open: bool
) -> list[FieldProblem]:
    """REQ-ADM-04: problems that block submission; an empty list means the form is valid.

    `rules` are the programme's rules (for its age limits, if any). `today` is the
    organisation's local date (see local_date). Whether the email is already used in the
    organisation is checked by the service, not here.
    """
    problems = []

    if not 2 <= len(form.full_name.strip()) <= 120:
        problems.append(FieldProblem("full_name", "bad_length"))

    if form.date_of_birth is None:
        problems.append(FieldProblem("date_of_birth", "required"))
    elif form.date_of_birth >= today:
        problems.append(FieldProblem("date_of_birth", "not_in_past"))
    elif age_check(rules, form.date_of_birth, today) == NOT_MET:
        problems.append(FieldProblem("date_of_birth", "age_outside_limits"))

    if form.mobile.strip() == "":
        problems.append(FieldProblem("mobile", "required"))
    elif not form.mobile_verified:
        problems.append(FieldProblem("mobile", "not_verified"))

    if form.email.strip() == "":
        problems.append(FieldProblem("email", "required"))
    elif not email_is_valid(form.email.strip()):
        problems.append(FieldProblem("email", "bad_format"))

    if form.address.strip() == "":
        problems.append(FieldProblem("address", "required"))

    if not _PIN_CODE.fullmatch(form.pin_code):
        problems.append(FieldProblem("pin_code", "bad_format"))

    if not intake_open:
        problems.append(FieldProblem("intake", "intake_closed"))

    if form.class_12_percent is None:
        problems.append(FieldProblem("class_12_percent", "required"))
    # NaN ("not a number") is not in 0 to 100. It is checked first because comparing a
    # Decimal NaN with <= raises an error (V-spec-adm-r2-02).
    elif form.class_12_percent.is_nan() or not 0 <= form.class_12_percent <= 100:
        problems.append(FieldProblem("class_12_percent", "out_of_range"))

    # docs/02 §4.1 guardian row, at any age. A guardian counts as given when any guardian
    # field is filled in, the mobile included.
    under_18 = (
        form.date_of_birth is not None
        and form.date_of_birth < today
        and age_on(form.date_of_birth, today) < ADULT_AGE_YEARS
    )
    guardian_fields = [
        form.guardian_name,
        form.guardian_relation,
        form.guardian_email,
        form.guardian_mobile,
    ]
    guardian_given = any(value.strip() != "" for value in guardian_fields)
    if under_18 or guardian_given:
        if form.guardian_name.strip() == "":
            problems.append(FieldProblem("guardian_name", "required"))
        if form.guardian_relation.strip() == "":
            problems.append(FieldProblem("guardian_relation", "required"))
        if form.guardian_email.strip() == "":
            problems.append(FieldProblem("guardian_email", "required"))
        elif not email_is_valid(form.guardian_email.strip()):
            problems.append(FieldProblem("guardian_email", "bad_format"))

    return problems


# --- Commands and their transitions (REQ-ADM-11, REQ-GEN-06) ----------------------------
# Each command may make only these moves; every one is also in APPLICATION_TRANSITIONS.

SUBMIT_MOVE = {S.DRAFT: frozenset({S.SUBMITTED})}  # REQ-ADM-04
REVIEW_MOVE = {S.SUBMITTED: frozenset({S.IN_REVIEW})}  # D-30: the first document decision
ELIGIBLE_MOVE = {S.IN_REVIEW: frozenset({S.ELIGIBLE})}  # REQ-ADM-08, AC-ADM-06
NOT_ELIGIBLE_MOVE = {S.IN_REVIEW: frozenset({S.NOT_ELIGIBLE})}  # REQ-ADM-10: a person confirms
OFFER_MOVE = {S.ELIGIBLE: frozenset({S.OFFERED})}  # REQ-ADM-14
QUERY_MOVE = {S.ELIGIBLE: frozenset({S.IN_REVIEW})}  # D-09
REJECT_MOVE = {S.ELIGIBLE: frozenset({S.REJECTED}), S.NOT_ELIGIBLE: frozenset({S.REJECTED})}
EXPIRE_MOVE = {S.OFFERED: frozenset({S.EXPIRED})}  # REQ-ADM-16, D-10
WITHDRAW_MOVE = {  # REQ-ADM-11: withdrawn from any open status
    status: frozenset({S.WITHDRAWN})
    for status, targets in APPLICATION_TRANSITIONS.items()
    if S.WITHDRAWN in targets
}
# REQ-ADM-12: an application the officer may still recommend for an offer.
RECOMMENDABLE_STATUSES = frozenset({S.IN_REVIEW, S.ELIGIBLE})


def hold_is_active(expires_at: datetime, ended_at: datetime | None, now: datetime) -> bool:
    """REQ-ADM-13, D-19: a hold counts until it is ended or its reply time is reached."""
    return ended_at is None and not deadline_passed(expires_at, now)


# --- What the applicant does next (REQ-ADM-20) ------------------------------------------


def document_label(kind: str) -> str:
    """A checklist kind as words, for example transfer_certificate -> transfer certificate."""
    return kind.replace("_", " ")


def next_action(
    status: ApplicationStatus,
    *,
    missing: Iterable[str],
    returned: Iterable[str],
    reply_by: datetime | None,
    time_zone: str,
    rejection_reason: str = "",
) -> str:
    """REQ-ADM-20: the one line "What you need to do next" for an application.

    `missing` are checklist kinds with no file yet and `returned` those the officer returned
    (REQ-ADM-06); `reply_by` is the offer's reply time, shown in the organisation's time zone
    (TR-DAT-03).
    """
    returned = [document_label(kind) for kind in returned]
    missing = [document_label(kind) for kind in missing]
    if status in (S.DRAFT, S.SUBMITTED, S.IN_REVIEW):
        if returned:
            return "Upload again: " + ", ".join(returned) + " (returned; see the reason)."
        if missing:
            return "Upload: " + ", ".join(missing) + "."
        if status == S.DRAFT:
            return "Wait: the admissions officer will submit your application."
        return "Wait: the admissions office is checking your application."
    if status == S.ELIGIBLE:
        return "Wait: the registrar is deciding on your offer."
    if status == S.NOT_ELIGIBLE:
        return "Contact the admissions office: an eligibility rule is not met."
    if status == S.OFFERED and reply_by is not None:
        _require_time_zone(reply_by)
        local = reply_by.astimezone(ZoneInfo(time_zone))
        return f"Pay the first instalment by {local:%d %B %Y, %H:%M}."
    if status in (S.ACCEPTED, S.ENROLLED):
        return "Nothing: you are enrolled."
    if status == S.WITHDRAWN:
        return "Nothing: this application was withdrawn."
    if status == S.EXPIRED:
        return "Contact the admissions office: the reply time of your offer has passed."
    if status == S.REJECTED:
        return f"Read the registrar's reason: {rejection_reason}"
    return "Contact the admissions office."


# --- The website's admissions screens (decision note 013, K-44) --------------------------


class Stage(StrEnum):
    """D-44: the board column of an application."""

    NEW = "new"
    DOCUMENTS = "documents"
    REVIEW = "review"
    OFFERED = "offered"
    ENROLLED = "enrolled"
    CLOSED = "closed"


STAGE_OF_STATUS: dict[ApplicationStatus, Stage] = {
    S.DRAFT: Stage.NEW,
    S.SUBMITTED: Stage.NEW,
    S.IN_REVIEW: Stage.DOCUMENTS,
    S.ELIGIBLE: Stage.REVIEW,
    S.OFFERED: Stage.OFFERED,
    S.ACCEPTED: Stage.OFFERED,
    S.ENROLLED: Stage.ENROLLED,
    S.NOT_ELIGIBLE: Stage.CLOSED,
    S.WITHDRAWN: Stage.CLOSED,
    S.EXPIRED: Stage.CLOSED,
    S.REJECTED: Stage.CLOSED,
}


def stage_of(status: ApplicationStatus, *, waitlisted: bool) -> Stage:
    """D-44: the stage of a status; an eligible application on the waiting list (not a
    status, REQ-ADM-14) is closed. The flag counts for eligible only."""
    if status == S.ELIGIBLE and waitlisted:
        return Stage.CLOSED
    return STAGE_OF_STATUS[status]


def officer_next_action(
    status: ApplicationStatus,
    *,
    missing: Iterable[str],
    returned: Iterable[str],
    to_verify: Iterable[str],
    recommended: bool,
) -> str:
    """D-46, R21: the officer's line on the board card. `missing` are checklist kinds with no
    file, `returned` those returned, `to_verify` those uploaded and not yet decided."""
    returned = [document_label(kind) for kind in returned]
    missing = [document_label(kind) for kind in missing]
    to_verify = [document_label(kind) for kind in to_verify]
    if status in (S.DRAFT, S.SUBMITTED, S.IN_REVIEW, S.ELIGIBLE):
        if returned:
            return "Wait for the applicant to upload again: " + ", ".join(returned) + "."
        if missing:
            return "Wait for the applicant to upload: " + ", ".join(missing) + "."
        if status == S.DRAFT:
            return "Submit the application."
        if to_verify:
            return "Verify: " + ", ".join(to_verify) + "."
    if status == S.SUBMITTED:
        return "Verify the documents."
    if status == S.IN_REVIEW:
        return "Evaluate eligibility again, or confirm not eligible."
    if status == S.ELIGIBLE:
        if recommended:
            return "Wait: the registrar is deciding on the offer."
        return "Recommend for an offer."
    if status == S.NOT_ELIGIBLE:
        return "Wait: the registrar may reject the application."
    if status == S.OFFERED:
        return "Wait: the applicant pays the first instalment."
    if status in (S.ACCEPTED, S.ENROLLED):
        return "Nothing: enrolled."
    if status == S.WITHDRAWN:
        return "Nothing: withdrawn."
    if status == S.EXPIRED:
        return "Nothing: the offer expired."
    return "Nothing: rejected."


# REQ-ADM-22, D-47: the statuses in which an officer records a reminder.
REMINDER_STATUSES = frozenset({S.DRAFT, S.SUBMITTED, S.IN_REVIEW, S.OFFERED})


def can_remind(status: ApplicationStatus) -> bool:
    """REQ-ADM-22, D-47."""
    return status in REMINDER_STATUSES


def issue_date_is_future(issue_date: date, today: date) -> bool:
    """REQ-ADM-05, D-48: an issue date may not be later than the business date `today`."""
    return issue_date > today


# D-45: the applicant sees the fee plan of their own offer in these statuses.
FEE_PLAN_SHOWN_STATUSES = frozenset({S.OFFERED, S.ACCEPTED, S.ENROLLED})


def fee_plan_shown(status: ApplicationStatus) -> bool:
    """D-45 (W-06): null after expired, withdrawn or rejected."""
    return status in FEE_PLAN_SHOWN_STATUSES


DEPARTMENT_MAX_LENGTH = 100  # D-53


def department_label(text: str | None) -> str | None:
    """D-53, R59: a programme's department label, stripped; blank means none."""
    value = (text or "").strip()
    return value or None


# D-54: the open statuses an application can be stuck in, and the threshold while no
# approved `admissions.stuck_after_days` exists.
STUCK_STATUSES = frozenset({S.DRAFT, S.SUBMITTED, S.IN_REVIEW, S.ELIGIBLE, S.OFFERED})
DEFAULT_STUCK_AFTER_DAYS = 7


def stuck_after_days(value: object) -> int:
    """D-54, R20, R61: the approved value when it is a whole number (an int, not a bool)
    from 1 to 365; anything else, or no approved value (None), means 7."""
    if isinstance(value, int) and not isinstance(value, bool) and 1 <= value <= 365:
        return value
    return DEFAULT_STUCK_AFTER_DAYS
