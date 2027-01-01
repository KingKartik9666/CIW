"""Admissions commands (REQ-ADM-01 to REQ-ADM-20; TR-CON-01).

Rules used by every command here:
- Status changes go through campus.core.transitions.change_status with one of the moves of
  domain.py (REQ-GEN-06, TR-CON-04), and each change writes an audit row (REQ-GEN-05).
- A command that can refuse with 409 or 422 does its writes in its own transaction.atomic()
  block; a refusal undoes them and leaves only its audit row (decision note 005).
- Business times (reply time, hold expiry, the year in APP-...) come from campus.core.clock
  (TR-ARC-06, decision note 003); record times stay on real time.
- Results are frozen dataclasses (campus.admissions.selectors), never model instances.
"""

import re
import subprocess
import sys
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import pydantic
from django.core.exceptions import ValidationError
from django.core.files.uploadedfile import UploadedFile
from django.db import IntegrityError, transaction
from django.db.models import F, Q, QuerySet
from django.utils import timezone

from campus.accounts import selectors as account_selectors
from campus.accounts import services as account_services
from campus.admissions import domain, selectors
from campus.admissions.domain import ApplicationStatus, DocumentStatus
from campus.admissions.events import OfferApproved, StudentEnrolled
from campus.admissions.models import (
    Application,
    ApplicationDocument,
    EligibilityResult,
    Enquiry,
    HoldEnd,
    Intake,
    NumberCounter,
    Offer,
    Programme,
    SeatHold,
    Section,
    Student,
)
from campus.core import clock
from campus.core.ai.cost import CostLevel, daily_cost_status, seconds_until_next_day
from campus.core.ai.gateway import INTERACTIVE_TIMEOUT_S, AiTask, run_task
from campus.core.ai.prompts import load_prompt
from campus.core.ai.suggestions import accept_suggestion, reject_suggestion, suggestions_for
from campus.core.audit import AuditAction, record_audit
from campus.core.errors import ApiError, get_or_404
from campus.core.files import LINK_VALID_SECONDS, issue_file_link, store_upload, upload_path
from campus.core.imports import RowProblem
from campus.core.jobs import enqueue_job
from campus.core.locking import save_with_version
from campus.core.models import (
    ActorType,
    AiSuggestionStatus,
    AuditEvent,
    Job,
    Organization,
    StoredFile,
)
from campus.core.outbox import Delivery, emit
from campus.core.settings_rows import SettingMissing, get_setting
from campus.core.tenancy import current_org_id, system_user_id
from campus.core.transitions import change_status
from campus.finance import services as finance_services
from campus.finance.events import FirstInstalmentPaid

S = ApplicationStatus

APPLICANT_ROLE = "applicant"  # docs/02 §3; the only role this module creates (REQ-GEN-03)
OFFICER_ROLE = selectors.OFFICER_ROLE  # REQ-ADM-02: who may own an enquiry or application
# REQ-GEN-07 as ruled in gates addendum 15 A6: the office edits the form until eligibility
# is decided and while the application is eligible (an edit there is evaluated again).
FORM_EDIT_STATUSES = frozenset({S.DRAFT, S.SUBMITTED, S.IN_REVIEW, S.ELIGIBLE})
ELIGIBILITY_FIELDS = frozenset({"class_12_percent", "date_of_birth"})  # what REQ-ADM-08 reads
OFFER_REFUSED = "offer_refused"  # audit action of a refused offer (TR-CON-01, note 005)
NO_SEAT = "NO_SEAT"
WAITING_LIST_SUGGESTED = "waiting_list_suggested"  # audit action naming a waiting application
EXPIRY_SCHEDULE = "admissions.end_expired_seat_holds"  # TR-ARC-06: every 5 minutes


def _org_id() -> uuid.UUID:
    org_id = current_org_id()
    if org_id is None:
        raise RuntimeError("Admissions commands run inside an organisation's transaction.")
    return org_id


def _audit(
    actor_id: uuid.UUID,
    action: str,
    record: Any,
    *,
    changes: Mapping[str, Any] | None = None,
    reason: str = "",
    actor_type: ActorType = ActorType.PERSON,
) -> None:
    record_audit(
        organization_id=_org_id(),
        actor_type=actor_type,
        actor_id=actor_id,
        action=action,
        object_type=record._meta.db_table,
        object_id=record.pk,
        changes=changes,
        reason=reason,
    )


def _table(moves: Mapping[Any, frozenset[Any]]) -> dict[str, frozenset[str]]:
    """A transition table of domain.py in the plain-text form change_status takes."""
    return {
        str(source): frozenset(str(target) for target in targets)
        for source, targets in moves.items()
    }


def _check_seen_version(record: Any, seen_version: int | None) -> None:
    """Lock L53, TR-API-03, REQ-GEN-08: If-Match is optional on an action route and checked
    when sent; a stale version is refused with the current one."""
    if seen_version is not None and seen_version != record.version:
        raise ApiError(
            "VERSION_CHANGED",
            "Someone else changed this record since you loaded it.",
            current_version=record.version,
        )


def _update(model: Any, pk: uuid.UUID, user_id: uuid.UUID, **changes: Any) -> None:
    """Write columns of one row and add 1 to its version (TR-DAT-05)."""
    model.objects.filter(pk=pk).update(
        version=F("version") + 1, updated_by=user_id, updated_at=timezone.now(), **changes
    )


# --- Readable numbers (TR-DAT-04) --------------------------------------------------------


def next_number(kind: str, year: int, user_id: uuid.UUID) -> int:
    """The next number of `kind` in `year`; the counter row is locked until commit."""
    counter, _ = NumberCounter.objects.select_for_update().get_or_create(
        organization_id=_org_id(),
        kind=kind,
        year=year,
        defaults={"created_by": user_id, "updated_by": user_id},
    )
    counter.last_value += 1
    counter.version += 1
    counter.updated_by = user_id
    counter.save(update_fields=["last_value", "version", "updated_by", "updated_at"])
    return counter.last_value


def set_counter(kind: str, year: int, last_value: int, user_id: uuid.UUID) -> None:
    """Seed only (decision note 003): the next number will be last_value + 1."""
    NumberCounter.objects.update_or_create(
        organization_id=_org_id(),
        kind=kind,
        year=year,
        defaults={"last_value": last_value, "updated_by": user_id},
        create_defaults={"last_value": last_value, "created_by": user_id, "updated_by": user_id},
    )


# --- Master data (REQ-GEN-11) ------------------------------------------------------------


def create_programme(
    user_id: uuid.UUID,
    *,
    code: str,
    name: str,
    document_checklist: list[str],
    department: str | None = None,
) -> Programme:
    """REQ-GEN-11. `department` is an optional label (D-53): stripped, blank stored as
    NULL, at most 100 characters (R59)."""
    label = domain.department_label(department)
    if label is not None and len(label) > domain.DEPARTMENT_MAX_LENGTH:
        raise ApiError(
            "MALFORMED_REQUEST",
            f"A department has at most {domain.DEPARTMENT_MAX_LENGTH} characters.",
            fields=[{"name": "department", "problem": "too long"}],
        )
    programme = Programme.objects.create(
        organization_id=_org_id(),
        code=code,
        name=name,
        document_checklist=document_checklist,
        department=label,
        created_by=user_id,
        updated_by=user_id,
    )
    changes = {"code": [None, code]}
    if label is not None:
        changes["department"] = [None, label]
    _audit(user_id, "programme_created", programme, changes=changes)
    return programme


def create_intake(
    user_id: uuid.UUID, *, programme: Programme, label: str, year: int, is_open: bool = True
) -> Intake:
    intake = Intake.objects.create(
        organization_id=_org_id(),
        programme=programme,
        label=label,
        year=year,
        is_open=is_open,
        created_by=user_id,
        updated_by=user_id,
    )
    _audit(user_id, "intake_created", intake, changes={"label": [None, label]})
    return intake


def create_section(user_id: uuid.UUID, *, intake: Intake, name: str, capacity: int) -> Section:
    section = Section.objects.create(
        organization_id=_org_id(),
        intake=intake,
        name=name,
        capacity=capacity,
        created_by=user_id,
        updated_by=user_id,
    )
    _audit(user_id, "section_created", section, changes={"capacity": [None, capacity]})
    return section


def create_intake_for(
    user_id: uuid.UUID, *, programme_id: uuid.UUID, label: str, year: int, is_open: bool = True
) -> uuid.UUID:
    """K-16 (the evaluation loader): create_intake for a caller that holds only the id.
    404 when the programme is not in this organisation (TR-API-07)."""
    programme = get_or_404(Programme.objects, id=programme_id)
    intake = create_intake(user_id, programme=programme, label=label, year=year, is_open=is_open)
    return intake.id


def create_section_in(
    user_id: uuid.UUID, *, intake_id: uuid.UUID, name: str, capacity: int
) -> uuid.UUID:
    """K-16 (the evaluation loader): create_section for a caller that holds only the id.
    404 when the intake is not in this organisation (TR-API-07)."""
    intake = get_or_404(Intake.objects, id=intake_id)
    section = create_section(user_id, intake=intake, name=name, capacity=capacity)
    return section.id


def change_master_record(
    user_id: uuid.UUID,
    *,
    record: Programme | Intake | Section,
    seen_version: int,
    changes: Mapping[str, Any],
) -> None:
    """A change to a programme, intake or section from the admin site (REQ-GEN-11): saved only
    if nobody saved since the page was opened (TR-DAT-05), with an audit row (REQ-GEN-05)."""
    saved = save_with_version(
        type(record), pk=record.pk, seen_version=seen_version, changes=changes, user_id=user_id
    )
    _audit(user_id, f"{record._meta.db_table}_changed", record, changes=saved.changes)


# --- Master data import from CSV (REQ-GEN-11) --------------------------------------------
#
# Importers of core's POST /admin/imports/{kind} (campus/core/imports.py), registered in
# apps.py. Each row is checked before it is saved, so no database error can occur; core
# undoes the whole file when any row has a problem. Columns:
#   programmes: code, name, document_checklist (document kinds separated by ";"), and an
#               optional department label (D-53)
#   intakes:    programme_code, label, year, is_open (yes or no; empty means yes)
#   sections:   programme_code, intake_label, name, capacity

KIND_PATTERN = re.compile(r"[a-z0-9_]{1,40}")
YES_NO = {"": True, "yes": True, "no": False}


def _cell(
    row: Mapping[str, str], column: str, max_length: int, number: int, problems: list[RowProblem]
) -> str:
    """The trimmed text of a required column, or "" with a problem added."""
    value = (row.get(column) or "").strip()
    if not value:
        problems.append(RowProblem(number, column, "required"))
    elif len(value) > max_length:
        problems.append(RowProblem(number, column, f"at most {max_length} characters"))
        return ""
    return value


def _whole_number(text: str) -> int | None:
    return int(text) if text.isascii() and text.isdigit() else None


def import_programmes(
    rows: Sequence[Mapping[str, str]], *, organization_id: uuid.UUID, user_id: uuid.UUID
) -> list[RowProblem]:
    problems: list[RowProblem] = []
    for number, row in enumerate(rows, start=1):
        found: list[RowProblem] = []
        code = _cell(row, "code", 20, number, found)
        name = _cell(row, "name", 200, number, found)
        kinds = [kind.strip() for kind in (row.get("document_checklist") or "").split(";")]
        kinds = [kind for kind in kinds if kind]
        if not kinds or not all(KIND_PATTERN.fullmatch(kind) for kind in kinds):
            found.append(
                RowProblem(number, "document_checklist", "document kinds such as photo; identity")
            )
        if code and Programme.objects.filter(code=code).exists():
            found.append(RowProblem(number, "code", "a programme with this code exists"))
        department = domain.department_label(row.get("department"))  # optional (D-53, R59)
        if department is not None and len(department) > domain.DEPARTMENT_MAX_LENGTH:
            limit = domain.DEPARTMENT_MAX_LENGTH
            found.append(RowProblem(number, "department", f"at most {limit} characters"))
        if not found:
            create_programme(
                user_id, code=code, name=name, document_checklist=kinds, department=department
            )
        problems += found
    return problems


def import_intakes(
    rows: Sequence[Mapping[str, str]], *, organization_id: uuid.UUID, user_id: uuid.UUID
) -> list[RowProblem]:
    problems: list[RowProblem] = []
    for number, row in enumerate(rows, start=1):
        found: list[RowProblem] = []
        code = _cell(row, "programme_code", 20, number, found)
        label = _cell(row, "label", 40, number, found)
        year = _whole_number((row.get("year") or "").strip())
        is_open = YES_NO.get((row.get("is_open") or "").strip().lower())
        programme = Programme.objects.filter(code=code).first() if code else None
        if code and programme is None:
            found.append(RowProblem(number, "programme_code", "no programme has this code"))
        if year is None or not 2000 <= year <= 2100:
            found.append(RowProblem(number, "year", "a year such as 2027"))
        if is_open is None:
            found.append(RowProblem(number, "is_open", "yes or no"))
        if programme and label and Intake.objects.filter(programme=programme, label=label).exists():
            found.append(
                RowProblem(number, "label", "this programme has an intake with this label")
            )
        if not found and programme is not None and year is not None and is_open is not None:
            create_intake(user_id, programme=programme, label=label, year=year, is_open=is_open)
        problems += found
    return problems


def import_sections(
    rows: Sequence[Mapping[str, str]], *, organization_id: uuid.UUID, user_id: uuid.UUID
) -> list[RowProblem]:
    problems: list[RowProblem] = []
    for number, row in enumerate(rows, start=1):
        found: list[RowProblem] = []
        code = _cell(row, "programme_code", 20, number, found)
        label = _cell(row, "intake_label", 40, number, found)
        name = _cell(row, "name", 40, number, found)
        capacity = _whole_number((row.get("capacity") or "").strip())
        intake = (
            Intake.objects.filter(programme__code=code, label=label).first()
            if code and label
            else None
        )
        if code and label and intake is None:
            found.append(RowProblem(number, "intake_label", "no intake of this programme has it"))
        if capacity is None or capacity < 1:
            found.append(RowProblem(number, "capacity", "a whole number above 0"))
        if intake and name and Section.objects.filter(intake=intake, name=name).exists():
            found.append(RowProblem(number, "name", "this intake has a section with this name"))
        if not found and intake is not None and capacity is not None:
            create_section(user_id, intake=intake, name=name, capacity=capacity)
        problems += found
    return problems


# --- Duplicates (REQ-ADM-01) -------------------------------------------------------------


def possible_duplicates(
    *,
    full_name: str,
    mobile: str,
    date_of_birth: date | None,
    programme_id: uuid.UUID | None = None,
    intake_id: uuid.UUID | None = None,
) -> list[selectors.DuplicateWarning]:
    """Enquiries and applications with the same mobile, or the same name and date of birth.

    With a programme and intake, the new record is an application, and an application with
    the same unique key is an exact repeat (domain.duplicate_match).
    """
    new = domain.PersonRecord(
        record_id="new",
        full_name=full_name,
        date_of_birth=date_of_birth,
        mobile=mobile,
        is_application=programme_id is not None,
        programme=str(programme_id or ""),
        intake=str(intake_id or ""),
    )
    near = Q(mobile=mobile)
    if date_of_birth is not None:
        near |= Q(date_of_birth=date_of_birth)
    found: dict[str, selectors.DuplicateWarning] = {}
    records: list[tuple[domain.PersonRecord, str, str]] = []
    for enquiry in Enquiry.objects.filter(near):
        person = domain.PersonRecord(
            str(enquiry.id), enquiry.full_name, enquiry.date_of_birth, enquiry.mobile
        )
        records.append((person, "enquiry", ""))
    for application in Application.objects.filter(near):
        person = domain.PersonRecord(
            str(application.id),
            application.full_name,
            application.date_of_birth,
            application.mobile,
            is_application=True,
            programme=str(application.programme_id),
            intake=str(application.intake_id),
        )
        records.append((person, "application", application.application_no))
    kinds = {person.record_id: (kind, number) for person, kind, number in records}
    for duplicate in domain.possible_duplicates(new, [person for person, _, _ in records]):
        kind, number = kinds[duplicate.record_id]
        found[duplicate.record_id] = selectors.DuplicateWarning(
            record_type=kind,
            record_id=uuid.UUID(duplicate.record_id),
            application_no=number,
            same_mobile=duplicate.same_mobile,
            same_name_and_date_of_birth=duplicate.same_name_and_date_of_birth,
            exact_repeat=duplicate.match == domain.EXACT_REPEAT,
        )
    return list(found.values())


# --- Enquiries (REQ-ADM-01, REQ-ADM-02) --------------------------------------------------


@dataclass(frozen=True)
class EnquiryCreated:
    enquiry: selectors.EnquiryView
    warnings: list[selectors.DuplicateWarning]


def create_enquiry(
    user_id: uuid.UUID,
    *,
    source: str,
    full_name: str,
    mobile: str,
    date_of_birth: date | None,
    next_contact_date: date | None,
) -> EnquiryCreated:
    """REQ-ADM-02: the officer who records the enquiry is its owner."""
    warnings = possible_duplicates(full_name=full_name, mobile=mobile, date_of_birth=date_of_birth)
    enquiry = Enquiry.objects.create(
        organization_id=_org_id(),
        source=source,
        full_name=full_name,
        mobile=mobile,
        date_of_birth=date_of_birth,
        owner_id=user_id,
        next_contact_date=next_contact_date,
        created_by=user_id,
        updated_by=user_id,
    )
    _audit(user_id, "enquiry_created", enquiry, changes={"source": [None, source]})
    return EnquiryCreated(selectors.enquiry_view(enquiry), warnings)


def _check_owner(owner_id: uuid.UUID) -> None:
    """REQ-ADM-02: an owner is an admissions officer, read through call 6a (lock L71).
    An unknown user answers 404 (TR-API-07); another role, 400 naming owner_id."""
    roles = account_selectors.user_roles(owner_id)
    if roles is None:
        raise ApiError("NOT_FOUND", "No such user.")
    if OFFICER_ROLE not in roles:
        raise ApiError(
            "MALFORMED_REQUEST",
            "The owner must be an admissions officer.",
            fields=[{"name": "owner_id", "problem": "not an admissions officer"}],
        )


def change_enquiry(
    user_id: uuid.UUID, *, enquiry_id: uuid.UUID, seen_version: int, changes: Mapping[str, Any]
) -> selectors.EnquiryView:
    """D24 Q32(a), REQ-GEN-08: the officer edits an enquiry loaded at `seen_version`; the
    audit row keeps each old and new value (REQ-GEN-07)."""
    enquiry = get_or_404(Enquiry.objects, id=enquiry_id)
    if "owner_id" in changes:
        _check_owner(changes["owner_id"])
    with transaction.atomic():
        saved = save_with_version(
            Enquiry, pk=enquiry.pk, seen_version=seen_version, changes=changes, user_id=user_id
        )
        _audit(user_id, "enquiry_changed", enquiry, changes=saved.changes)
    enquiry.refresh_from_db()
    return selectors.enquiry_view(enquiry)


# --- Applications (REQ-ADM-01, REQ-GEN-03, docs/02 §4.1) ---------------------------------


@dataclass(frozen=True)
class ApplicationFields:
    """The docs/02 §4.1 fields of a new application (the documents come later)."""

    full_name: str
    date_of_birth: date
    mobile: str
    email: str
    address: str
    pin_code: str
    class_12_percent: Decimal
    guardian_name: str = ""
    guardian_relation: str = ""
    guardian_email: str = ""
    guardian_mobile: str = ""


@dataclass(frozen=True)
class ApplicationCreated:
    application: selectors.ApplicationDetail
    warnings: list[selectors.DuplicateWarning]


def _field_problems(error: ValidationError) -> list[dict[str, str]]:
    return [
        {"name": name, "problem": " ".join(messages)}
        for name, messages in error.message_dict.items()
    ]


def _is_unique_key_violation(error: IntegrityError) -> bool:
    diag = getattr(error.__cause__, "diag", None)
    return getattr(diag, "constraint_name", None) == "application_unique_key"


def create_application(
    user_id: uuid.UUID,
    *,
    enquiry_id: uuid.UUID,
    programme_id: uuid.UUID,
    intake_id: uuid.UUID,
    fields: ApplicationFields,
    password: str,
    mobile_code: str = "",
) -> ApplicationCreated:
    """The officer turns an enquiry into a draft application and creates the applicant's
    account with an initial password, in one transaction (REQ-ADM-02, REQ-GEN-03, L-10).

    REQ-ADM-01: an exact repeat of the unique key is refused with 409 POSSIBLE_DUPLICATE;
    looser matches come back as warnings. The §4.1 checks run at submission (REQ-ADM-04).
    `mobile_code`, when given, must be the fixed development code; it verifies the mobile
    (L52(f), L-02, TR-SEC-14). Without it the mobile stays unverified until the officer
    enters the code on an edit; submit refuses until then.
    """
    _check_mobile_code(mobile_code)
    enquiry = get_or_404(Enquiry.objects, id=enquiry_id)
    programme = get_or_404(Programme.objects, id=programme_id)
    intake = get_or_404(Intake.objects, id=intake_id)
    if intake.programme_id != programme.id:
        raise ApiError(
            "MALFORMED_REQUEST",
            "The intake is not an intake of this programme.",
            fields=[{"name": "intake_id", "problem": "not an intake of the programme"}],
        )
    # REQ-ADM-02: the enquiry the application is made from is not a duplicate of it.
    warnings = [
        warning
        for warning in possible_duplicates(
            full_name=fields.full_name,
            mobile=fields.mobile,
            date_of_birth=fields.date_of_birth,
            programme_id=programme.id,
            intake_id=intake.id,
        )
        if warning.record_id != enquiry.id
    ]
    repeat = next((warning for warning in warnings if warning.exact_repeat), None)
    if repeat is not None:
        raise _duplicate(repeat.application_no)
    try:
        with transaction.atomic():
            applicant_user_id = account_services.create_user_for(  # call 6b (L35)
                user_id,
                email=fields.email,
                full_name=fields.full_name,
                roles=[APPLICANT_ROLE],
                password=password,
            )
            # The application keeps the sign-in name as accounts stored it (call 6c).
            email = account_selectors.user_contacts([applicant_user_id])[applicant_user_id].email
            year = clock.today(selectors.organization_time_zone()).year
            number = domain.application_number(year, next_number("APP", year, user_id))
            application = Application.objects.create(
                organization_id=_org_id(),
                application_no=number,
                enquiry=enquiry,
                programme=programme,
                intake=intake,
                full_name=fields.full_name,
                date_of_birth=fields.date_of_birth,
                mobile=fields.mobile,
                email=email,
                address=fields.address,
                pin_code=fields.pin_code,
                class_12_percent=fields.class_12_percent,
                guardian_name=fields.guardian_name,
                guardian_relation=fields.guardian_relation,
                guardian_email=fields.guardian_email,
                guardian_mobile=fields.guardian_mobile,
                owner_id=user_id,
                applicant_user_id=applicant_user_id,
                mobile_verified_at=timezone.now() if mobile_code else None,
                created_by=user_id,
                updated_by=user_id,
            )
            _audit(
                user_id,
                "application_created",
                application,
                changes={"application_no": [None, number], "status": [None, S.DRAFT.value]},
            )
    except ValidationError as error:  # from create_user: email or password
        raise ApiError(
            "MALFORMED_REQUEST", "The account could not be created.", fields=_field_problems(error)
        ) from None
    except IntegrityError as error:  # the same key saved by another request a moment ago
        if not _is_unique_key_violation(error):
            raise
        raise _duplicate("") from None
    return ApplicationCreated(selectors.application_detail(application.application_no), warnings)


def _check_mobile_code(mobile_code: str) -> None:
    """L52(f), L-02, TR-SEC-14: a code, when given, is the fixed development code."""
    if mobile_code and mobile_code != domain.DEVELOPMENT_MOBILE_CODE:
        raise ApiError(
            "MALFORMED_REQUEST",
            "The mobile code is wrong.",
            fields=[{"name": "mobile_code", "problem": "does not match the one-time code"}],
        )


def change_application(
    user_id: uuid.UUID,
    *,
    application_no: str,
    seen_version: int,
    changes: Mapping[str, Any],
    mobile_code: str = "",
) -> selectors.ApplicationDetail:
    """D24 Q32(a), REQ-GEN-08: the officer edits an application loaded at `seen_version`;
    the audit row keeps each old and new value (REQ-GEN-07).

    The owner may change while the application is open. The form fields change in
    FORM_EDIT_STATUSES (gates addendum 15 A6). On an eligible application, an edit that
    changes a field the rules read is evaluated again on the saved values in the same
    transaction (REQ-ADM-08, REQ-ADM-09): it is kept while every rule is met, and the status
    stays eligible. An edit that fails a rule, or finds no approved rules, is refused with 409
    and nothing of it is kept, and no status moves here; the refusal of a failed rule names
    the registrar's query, the only way back to review (P2b default (iii), L-20). A changed
    mobile needs its code again, and the officer enters the code here: with a new mobile or
    for the stored one (L52(f)). The code is checked, never stored.
    """
    _check_mobile_code(mobile_code)
    application = get_or_404(Application.objects, application_no=application_no)
    if "owner_id" in changes:
        _check_owner(changes["owner_id"])
    if (set(changes) - {"owner_id"} or mobile_code) and application.status not in (
        FORM_EDIT_STATUSES
    ):
        raise ApiError(
            "INVALID_TRANSITION",
            f"The form of an application that is {application.status} stays as it is.",
        )
    changes = dict(changes)
    if mobile_code:
        changes["mobile_verified_at"] = timezone.now()
    elif changes.get("mobile", application.mobile) != application.mobile:
        changes["mobile_verified_at"] = None
    try:
        with transaction.atomic():
            saved = save_with_version(
                Application,
                pk=application.pk,
                seen_version=seen_version,
                changes=changes,
                user_id=user_id,
            )
            _audit(user_id, "application_changed", application, changes=saved.changes)
            if application.status == S.ELIGIBLE and ELIGIBILITY_FIELDS & set(saved.changes):
                _evaluate_edited(user_id, application.pk)
    except IntegrityError as error:  # REQ-ADM-01: the edit repeats another application's key
        if not _is_unique_key_violation(error):
            raise
        raise _duplicate("") from None
    return selectors.application_detail(application_no)


def _evaluate_edited(user_id: uuid.UUID, application_id: uuid.UUID) -> None:
    """A6: evaluate the rules again on the saved values (read back from the row); a failed
    rule or no approved rules refuses the edit, which undoes it. A failed rule's message
    names the registrar's query (gates addendum 15 P2b default (iii), L-20)."""
    application = Application.objects.select_related("programme").get(pk=application_id)
    results = _evaluate(user_id, application)
    if results is None:
        raise ApiError("INVALID_TRANSITION", "The programme has no approved eligibility rules.")
    if not domain.all_rules_met(results):
        raise ApiError(
            "INVALID_TRANSITION",
            "The application is eligible, and with this change it would not meet the "
            "eligibility rules, so the change is not saved. Only the registrar's query returns "
            "an eligible application to review; make the change after that.",
        )


def _duplicate(application_no: str) -> ApiError:
    return ApiError(
        "POSSIBLE_DUPLICATE",
        "An application with the same programme, intake, mobile and date of birth exists"
        + (f": {application_no}." if application_no else "."),
    )


def _application_form(application: Application) -> domain.ApplicationForm:
    return domain.ApplicationForm(
        full_name=application.full_name,
        date_of_birth=application.date_of_birth,
        mobile=application.mobile,
        mobile_verified=application.mobile_verified_at is not None,
        email=application.email,
        address=application.address,
        pin_code=application.pin_code,
        class_12_percent=application.class_12_percent,
        guardian_name=application.guardian_name,
        guardian_relation=application.guardian_relation,
        guardian_email=application.guardian_email,
        guardian_mobile=application.guardian_mobile,
    )


def _programme_rules(programme_code: str) -> domain.EligibilityRules:
    """The programme's approved rules, for the age limits that submission checks (docs/02
    §4.1). With no approved rules yet there is no age limit to check."""
    try:
        return eligibility_rules(get_setting(eligibility_setting_key(programme_code)).value)
    except SettingMissing:
        return domain.EligibilityRules(Decimal(0), None, None)


def submit(
    user_id: uuid.UUID, *, application_no: str, seen_version: int | None = None
) -> selectors.ApplicationDetail:
    """REQ-ADM-04: the officer submits a draft once the docs/02 §4.1 checks pass: the form
    (400 naming each field, the verified mobile included, L52(f)), an open intake (422
    INTAKE_CLOSED) and a file for every checklist document (422 DOCUMENT_MISSING, L52(b))."""
    application = get_or_404(
        Application.objects.select_related("programme", "intake"), application_no=application_no
    )
    _check_seen_version(application, seen_version)
    if application.status != S.DRAFT:
        raise ApiError(
            "INVALID_TRANSITION", f"An application that is {application.status} is not submitted."
        )
    problems = domain.validate_application(
        _application_form(application),
        _programme_rules(application.programme.code),
        today=clock.today(selectors.organization_time_zone()),
        intake_open=application.intake.is_open,
    )
    form_problems = [problem for problem in problems if problem.name != "intake"]
    if form_problems:
        raise ApiError(
            "MALFORMED_REQUEST",
            "The application is not complete.",
            fields=[{"name": p.name, "problem": p.problem} for p in form_problems],
        )
    if problems:
        raise ApiError("INTAKE_CLOSED", "The intake is closed to new applications.")
    statuses = selectors.document_statuses(application.pk)
    missing = domain.documents_not_uploaded(application.programme.document_checklist, statuses)
    if missing:
        raise ApiError(
            "DOCUMENT_MISSING",
            "Upload first: " + ", ".join(domain.document_label(kind) for kind in missing) + ".",
            fields=[
                {
                    "name": f"documents.{kind}",
                    "problem": f"status is {statuses.get(kind, DocumentStatus.MISSING)}, "
                    "must be uploaded",
                }
                for kind in missing
            ],
        )
    with transaction.atomic():
        _change_application_status(user_id, application, S.SUBMITTED, domain.SUBMIT_MOVE)
    return selectors.application_detail(application_no)


# --- Documents (REQ-ADM-05, REQ-ADM-06, REQ-ADM-08) --------------------------------------


def upload_document(
    user_id: uuid.UUID, *, application_no: str, kind: str, upload: UploadedFile
) -> selectors.DocumentView:
    """A new file for one checklist kind; an earlier file of that kind stays in the history
    (REQ-ADM-05). A withdrawn or rejected application takes none (K-21). The caller has
    checked that the user may upload to this application."""
    application = get_or_404(
        Application.objects.select_related("programme"), application_no=application_no
    )
    if kind not in application.programme.document_checklist:
        raise ApiError(
            "MALFORMED_REQUEST",
            f"{kind!r} is not on the programme's checklist.",
            fields=[{"name": "kind", "problem": "not on the checklist"}],
        )
    with transaction.atomic():
        current = (
            ApplicationDocument.objects.select_for_update()
            .filter(application=application, kind=kind, is_current=True)
            .first()
        )
        # K-21: then the application row, the order of withdraw and reject (documents, then
        # application), so a close still committing is waited for and seen here.
        application.refresh_from_db(from_queryset=Application.objects.select_for_update())
        if domain.closed_to_documents(ApplicationStatus(application.status)):
            raise ApiError(
                "INVALID_TRANSITION", f"The application is {application.status}; it takes no file."
            )
        status = DocumentStatus(current.status) if current else DocumentStatus.MISSING
        if not domain.can_change_document_status(status, DocumentStatus.UPLOADED):
            raise ApiError(
                "INVALID_TRANSITION", f"The {domain.document_label(kind)} is already {status}."
            )
        stored = store_upload(upload, organization_id=_org_id(), user_id=user_id)
        if current is not None:
            _update(ApplicationDocument, current.pk, user_id, is_current=False)
        document = ApplicationDocument.objects.create(
            organization_id=_org_id(),
            application=application,
            kind=kind,
            status=DocumentStatus.UPLOADED,
            stored_file_id=stored.id,
            created_by=user_id,
            updated_by=user_id,
        )
        _audit(
            user_id,
            "document_uploaded",
            document,
            changes={"status": [status.value, DocumentStatus.UPLOADED.value]},
        )
    return selectors.document_view(document)


@dataclass(frozen=True)
class FileLink:
    """TR-SEC-06, L-12: a download link for one user, valid for 5 minutes."""

    document_id: uuid.UUID
    kind: str
    url: str
    expires_at: datetime


def document_file_link(user_id: uuid.UUID, *, document_id: uuid.UUID) -> FileLink:
    """L52(d): the link to a document's file. The caller has checked DOCUMENTS_VIEW for this
    document (TR-SEC-04). A seeded document has no stored file (L54(d)): 404."""
    document = get_or_404(ApplicationDocument.objects, id=document_id)
    if document.stored_file_id is None:
        raise ApiError("NOT_FOUND", "This document has no stored file.")
    url = issue_file_link(document.stored_file_id, user_id=user_id)
    expires_at = timezone.now() + timedelta(seconds=LINK_VALID_SECONDS)  # real time (TR-ARC-06)
    return FileLink(document.pk, document.kind, url, expires_at)


def record_document_refusal(
    *, organization_id: uuid.UUID, user_id: uuid.UUID, document_id: uuid.UUID | None
) -> None:
    """T-13, TR-SEC-09: a refused look at a document, written with the document's ID (L52(d)).
    Accounts has already written its own refusal row, which names no record."""
    record_audit(
        organization_id=organization_id,
        actor_type=ActorType.PERSON,
        actor_id=user_id,
        action=AuditAction.ACCESS_DENIED,
        object_type=ApplicationDocument._meta.db_table,
        object_id=document_id,
        reason="needs documents.view",
    )


def decide_document(
    user_id: uuid.UUID,
    *,
    document_id: uuid.UUID,
    verify: bool,
    reason: str,
    seen_version: int | None = None,
    suggestion_id: uuid.UUID | None = None,
    typed: Mapping[str, Any] | None = None,
    issue_date: date | None = None,
) -> selectors.DocumentView:
    """The officer verifies a document or returns it with a reason (REQ-ADM-05, REQ-ADM-06).

    D-30: the documents are decided after submission; the first decision moves the
    application from submitted to in_review, and verifying the last required document
    evaluates eligibility in the same transaction (REQ-ADM-08). A withdrawn or rejected
    application's documents are not decided (K-21).

    Lock L52(e): verifying may accept the reader's suggestion `suggestion_id` (REQ-GEN-12),
    corrected by any `typed` values sent, or keep values typed by hand (L-11). The other
    pending readings of this document and of the files it replaced are rejected (TR-AI-06).
    The document stores the
    accepted values; a name that differs from the application's is flagged for a person
    (REQ-ADM-18) and changes no status.

    D-48: verifying may record the `issue_date` the officer typed, not later than the
    business date; no rule reads it.
    """
    typed = dict(typed or {})
    document = get_or_404(ApplicationDocument.objects.select_related("application"), id=document_id)
    _check_seen_version(document, seen_version)  # If-Match names the document's version
    if document.application.status == S.DRAFT:
        raise ApiError("INVALID_TRANSITION", "The application is not submitted yet.")
    if not verify and not domain.reason_given(reason):
        raise ApiError(
            "REASON_REQUIRED",
            "Returning a document needs a reason in plain words.",
            fields=[{"name": "reason", "problem": "required"}],
        )
    if not verify and (suggestion_id is not None or typed):
        name = "suggestion_id" if suggestion_id is not None else sorted(typed)[0]
        raise ApiError(
            "MALFORMED_REQUEST",
            "A suggestion and typed values are accepted only when verifying.",
            fields=[{"name": name, "problem": "only with verify"}],
        )
    _check_issue_date(issue_date, verify)
    if not document.is_current:
        raise ApiError("INVALID_TRANSITION", "A newer file of this kind has replaced this one.")
    if not verify and Offer.objects.filter(application_id=document.application_id).exists():
        # D-31, L52(l): a verified document may be returned only until the offer is made.
        raise ApiError("INVALID_TRANSITION", "An offer was made; the document stays as it is.")
    suggestion = None
    if suggestion_id is not None:
        suggestion = (
            suggestions_for(ApplicationDocument._meta.db_table, document.pk)
            .filter(id=suggestion_id, task=READ_DOCUMENT_TASK.name)
            .first()
        )
        if suggestion is None:  # missing, another document's or another organisation's
            raise ApiError("NOT_FOUND", "This document has no reader suggestion with that id.")
    target = DocumentStatus.VERIFIED if verify else DocumentStatus.RETURNED
    with transaction.atomic():
        # Taken before the pending readings are listed below: a reading that is ending
        # holds this lock in read_document, so its suggestion is listed here, or it sees
        # this decision there (TR-AI-06).
        ApplicationDocument.objects.select_for_update().get(pk=document.pk)
        # K-21: read after the document lock, which withdraw and reject take before they
        # change the status, so a close that committed first is seen here.
        document.application.refresh_from_db()
        if domain.closed_to_documents(ApplicationStatus(document.application.status)):
            raise ApiError(
                "INVALID_TRANSITION",
                f"The application is {document.application.status}; its documents stay as"
                " they are.",
            )
        values = typed
        if suggestion is not None:
            # REQ-GEN-12: the person accepts; typed values correct the suggestion's.
            corrected = ReaderFields.model_validate(suggestion.payload | typed) if typed else None
            accepted = accept_suggestion(
                suggestion_id=suggestion.pk,
                version=suggestion.version,
                reviewer_id=user_id,
                corrected=corrected,
            )
            assert accepted.accepted_payload is not None  # always set on acceptance
            values = accepted.accepted_payload
        # REQ-GEN-12, TR-AI-06: every other reading of this document, and of the files of
        # this kind it replaced, is left unused (values typed by hand, a returned document,
        # a second reading, a replaced file): the officer rejects it here, so each AI call
        # carries the reviewer's decision.
        same_kind = ApplicationDocument.objects.filter(
            application_id=document.application_id, kind=document.kind
        )
        _reject_pending_readings(
            user_id,
            same_kind,
            "Not used: the officer decided the document without this reading.",
        )
        stored = _document_values(values)
        if issue_date is not None:
            stored["issue_date"] = issue_date
        change = change_status(
            ApplicationDocument,
            pk=document.pk,
            to_status=target,
            allowed=_table(domain.DOCUMENT_TRANSITIONS),
            user_id=user_id,
            changes={
                "decided_by": user_id,
                "decided_at": timezone.now(),
                "return_reason": "" if verify else reason.strip(),
                **stored,
            },
        )
        _audit(
            user_id,
            AuditAction.STATUS_CHANGE,
            document,
            changes={
                "status": [change.from_status, change.to_status],
                **{name: [getattr(document, name), value] for name, value in stored.items()},
            },
            reason="" if verify else reason.strip(),
        )
        name_on_document = stored.get("name_on_document", "")
        if name_on_document and domain.names_to_check(
            document.application.full_name, {document.kind: name_on_document}
        ):
            # REQ-ADM-18: flagged for a person to check; never a reason to reject.
            _audit(
                user_id,
                "name_to_check",
                document,
                reason=f"The name on the {domain.document_label(document.kind)} differs from"
                " the name on the application.",
            )
        if document.application.status == S.SUBMITTED:  # D-30: the first decision
            _change_application_status(
                user_id, document.application, S.IN_REVIEW, domain.REVIEW_MOVE
            )
        if verify:
            _evaluate_eligibility_if_complete(user_id, document.application_id)
    document.refresh_from_db()
    return selectors.document_view(document)


def _check_issue_date(issue_date: date | None, verify: bool) -> None:
    """REQ-ADM-05, D-48: an issue date comes only with verify and is not later than the
    business date (the story clock while the demo runs, TR-ARC-06)."""
    if issue_date is None:
        return
    if not verify:
        problem = "only with verify"
    elif domain.issue_date_is_future(issue_date, clock.today(selectors.organization_time_zone())):
        problem = "later than today"
    else:
        return
    raise ApiError(
        "MALFORMED_REQUEST",
        "The issue date is typed only when verifying and is not later than today.",
        fields=[{"name": "issue_date", "problem": problem}],
    )


def _reject_pending_readings(
    user_id: uuid.UUID, documents: QuerySet[ApplicationDocument], note: str
) -> None:
    """TR-AI-06, REQ-GEN-12: the person rejects every pending reader suggestion of these
    files, so each AI call carries the reviewer's decision; `note` says why."""
    for file_id in documents.values_list("pk", flat=True):
        for unused in suggestions_for(ApplicationDocument._meta.db_table, file_id).filter(
            task=READ_DOCUMENT_TASK.name, status=AiSuggestionStatus.PENDING
        ):
            reject_suggestion(
                suggestion_id=unused.pk, version=unused.version, reviewer_id=user_id, note=note
            )


def _close_readings(user_id: uuid.UUID, application_id: uuid.UUID, why: str) -> None:
    """A5 (gates addendum 15), TR-AI-06: a closed application's pending readings, of its
    current and replaced files, are rejected in the transaction that closes it."""
    _reject_pending_readings(
        user_id,
        ApplicationDocument.objects.filter(application_id=application_id),
        f"Not used: the application was {why}.",
    )


def _lock_documents(application_id: uuid.UUID) -> None:
    """Lock the application's document rows, in id order, before its status changes: the
    same order as decide_document and the reader's end check (document, then application),
    so a decision or a reading that holds a lock finishes first (A5, TR-AI-06)."""
    list(
        ApplicationDocument.objects.select_for_update()
        .filter(application_id=application_id)
        .order_by("id")
    )


def _document_values(values: Mapping[str, Any]) -> dict[str, Any]:
    """Lock L52(e): typed values as document columns; the text columns hold "" for none."""
    columns = dict(values)
    for name in ("name_on_document", "identity_last_four"):
        if name in columns and columns[name] is None:
            columns[name] = ""
    if columns.get("class_12_percent") is not None:
        columns["class_12_percent"] = Decimal(str(columns["class_12_percent"]))
    return columns


# --- Minimal document reader (call 5; D-04, L-11, REQ-ADM-07, TR-AI-08) -----------------

READ_DOCUMENT_JOB = "admissions.read_document"  # TR-ARC-05: the reader runs as a job
READER_LIMIT_S = 60  # D-04: the reader takes at most 60 seconds
# The gateway call gets its interactive budget of 20 seconds (TR-AI-05), so reading the
# text layer may take the rest of the reader's 60.
TEXT_LAYER_LIMIT_S = READER_LIMIT_S - INTERACTIVE_TIMEOUT_S
# The gateway's fixed patterns run in this process and its 20 seconds are checked only after
# they end, so the text they get is bounded. A mark sheet's text layer is a few thousand
# characters; a small file can hold megabytes of text (D-04).
TEXT_LAYER_MAX_CHARS = 100_000
READ = "read"
COULD_NOT_READ = "could not read"  # L-11: the officer types the fields


class ReaderFields(pydantic.BaseModel):
    """TR-AI-02: the only reply the reader accepts: typed fields, each null when the
    document does not show it (REQ-ADM-07). No other key is allowed."""

    model_config = pydantic.ConfigDict(extra="forbid")
    name_on_document: str | None = pydantic.Field(max_length=120)
    class_12_percent: Decimal | None = pydantic.Field(max_digits=5, decimal_places=2)
    identity_last_four: str | None = pydantic.Field(pattern=r"^[0-9]{4}$")  # REQ-ADM-19


def _reader_check(output: ReaderFields) -> list[str]:
    """TR-AI-03: a percentage lies between 0 and 100."""
    percent = output.class_12_percent
    if percent is not None and not 0 <= percent <= 100:
        return ["class_12_percent: not between 0 and 100"]
    return []


def _fixed_pattern_answer(inputs: Mapping[str, str]) -> dict[str, Any]:
    """TR-ARC-08, L-11: the default provider answers with the fixed-pattern reader (D-04)."""
    found = domain.read_typed_fields(inputs["text"])
    percent = found.class_12_percent
    return {
        "name_on_document": found.name_on_document,
        "class_12_percent": None if percent is None else str(percent),
        "identity_last_four": found.identity_last_four,
    }


READ_DOCUMENT_TASK = AiTask(
    name="read_document",
    prompt=load_prompt(Path(__file__).parent / "prompt_files" / "read_document.v1.txt"),
    output_schema=ReaderFields,
    business_check=_reader_check,
    stub_answer=_fixed_pattern_answer,
)


@dataclass(frozen=True)
class ReaderResult:
    """The reader's job result, read through GET /jobs/{id} by the officer who asked (L31)."""

    document_id: uuid.UUID
    outcome: str  # READ or COULD_NOT_READ
    reason: str  # why it could not read, e.g. not_a_pdf, no_text_layer, timeout; "" if read
    suggestion_id: uuid.UUID | None  # the pending suggestion (REQ-GEN-12)
    fields: dict[str, Any] | None  # its typed fields


def _could_not_read(document_id: uuid.UUID, reason: str) -> ReaderResult:
    return ReaderResult(document_id, COULD_NOT_READ, reason, None, None)


TEXT_LAYER_SCRIPT = Path(__file__).parent / "text_layer.py"


def _text_layer(path: Path) -> str | None:
    """The text layer of a PDF (D-04), or None when the file cannot be parsed.

    pypdf reads the file in a process of its own, which is stopped after
    TEXT_LAYER_LIMIT_S seconds (D-04): then subprocess.TimeoutExpired is raised. -I keeps
    this folder off the child's import path (its selectors.py would hide the standard
    library's module of that name).
    """
    done = subprocess.run(
        [sys.executable, "-I", str(TEXT_LAYER_SCRIPT), str(path)],
        capture_output=True,
        timeout=TEXT_LAYER_LIMIT_S,
    )
    if done.returncode != 0:  # an uploaded file that fails to parse in any way
        return None
    return done.stdout.decode("utf-8")


def read_document(user_id: uuid.UUID, *, document_id: uuid.UUID) -> ReaderResult:
    """Call 5: the typed fields of one document as a pending suggestion (REQ-ADM-07).

    It writes no admissions record and changes no status: text in the document is only
    data (TR-AI-08, T-16). The officer accepts or corrects the suggestion at the document
    decision (L52(e)). The gateway chooses the provider: by default the fixed-pattern
    reader (TR-ARC-08).
    """
    document = get_or_404(ApplicationDocument.objects, id=document_id)
    if reason := _not_waiting_for_a_decision(document):
        return _could_not_read(document.pk, reason)
    if document.stored_file_id is None:  # a seeded document has no file (L54(d))
        return _could_not_read(document.pk, "no_file")
    stored = StoredFile.objects.get(id=document.stored_file_id)
    if stored.content_type != "application/pdf":
        return _could_not_read(document.pk, "not_a_pdf")  # D-04: an image has no text layer
    try:
        text = _text_layer(upload_path(stored))
    except subprocess.TimeoutExpired:  # D-04: stopped at its limit
        return _could_not_read(document.pk, "timeout")
    if text is None:
        return _could_not_read(document.pk, "unreadable_pdf")
    if not text.strip():
        return _could_not_read(document.pk, "no_text_layer")
    if len(text) > TEXT_LAYER_MAX_CHARS:
        return _could_not_read(document.pk, "too_long")
    outcome = run_task(
        organization_id=_org_id(),
        actor_id=user_id,
        task=READ_DOCUMENT_TASK,
        inputs={"text": text},  # TR-AI-04: the one field the task needs
        interactive=True,  # its 20 seconds are part of the reader's 60 (D-04, TR-AI-05)
        subject_type=ApplicationDocument._meta.db_table,
        subject_id=document.pk,
    )
    if outcome.suggestion is None:  # timeout, daily limit or an output that failed a check
        return _could_not_read(document.pk, outcome.handover)
    suggestion = outcome.suggestion
    # The officer may have decided the file, the applicant replaced it, or the application
    # was withdrawn or rejected while it was read: then no decision will meet this
    # suggestion, so it is rejected here (TR-AI-06, A5). The lock waits for a decision or a
    # close still being made (decide_document, withdraw and reject take it too); a close
    # that comes after it waits for this commit and rejects the suggestion itself (A5).
    document = ApplicationDocument.objects.select_for_update().get(pk=document.pk)
    if reason := _not_waiting_for_a_decision(document):
        reject_suggestion(
            suggestion_id=suggestion.pk,
            version=suggestion.version,
            reviewer_id=user_id,
            note=f"Not used while it was read: {reason.replace('_', ' ')}.",
        )
        return _could_not_read(document.pk, reason)
    return ReaderResult(document.pk, READ, "", suggestion.id, suggestion.payload)


def _not_waiting_for_a_decision(document: ApplicationDocument) -> str:
    """Why the reader does not read this file, or "" when it is the current file of its
    kind, still undecided, of an application that is not closed. Only then can the
    officer's decision meet the suggestion (TR-AI-06): a decided or replaced file is never
    decided again, nor a file of a withdrawn or rejected application (K-21, A5)."""
    status = ApplicationStatus(document.application.status)  # loaded now, not cached
    if domain.closed_to_documents(status):
        return f"application_{status}"
    if not document.is_current:
        return "replaced"
    if document.status != DocumentStatus.UPLOADED:
        return "already_decided"
    return ""


def request_document_reading(user_id: uuid.UUID, *, document_id: uuid.UUID) -> Job:
    """POST /ai/read-document: queue the reader for one document (TR-ARC-05). At the daily
    cost limit AI is paused and the officer types the fields (TR-AI-07): 429."""
    get_or_404(ApplicationDocument.objects, id=document_id)
    organization = Organization.objects.get(id=_org_id())
    if daily_cost_status(organization).level == CostLevel.PAUSED:
        raise ApiError(
            "DAILY_AI_LIMIT",
            "The daily AI limit is reached. Type the document's fields by hand.",
            retry_after=seconds_until_next_day(organization.time_zone),
        )
    return enqueue_job(
        organization_id=organization.id,
        kind=READ_DOCUMENT_JOB,
        created_by=user_id,
        payload={"document_id": str(document_id)},
    )


def run_read_document_job(job: Job) -> dict[str, Any]:
    """Job READ_DOCUMENT_JOB. It writes as the organisation's system user (TR-DAT-01); the
    job names the officer who asked, and only they read its result (L31)."""
    document_id = uuid.UUID(job.payload["document_id"])
    actor_id = system_user_id(job.organization_id)
    return asdict(read_document(actor_id, document_id=document_id))


def eligibility_setting_key(programme_code: str) -> str:
    """REQ-ADM-09, TR-ARC-09: the settings row that holds a programme's eligibility rules."""
    return f"admissions.eligibility.{programme_code}"


def eligibility_rules(value: Mapping[str, Any]) -> domain.EligibilityRules:
    """The rules stored in the settings row (decimal as text, age limits may be null)."""
    return domain.EligibilityRules(
        min_class_12_percent=Decimal(str(value["min_class_12_percent"])),
        min_age_years=value.get("min_age_years"),
        max_age_years=value.get("max_age_years"),
    )


def _evaluate_eligibility_if_complete(user_id: uuid.UUID, application_id: uuid.UUID) -> None:
    """REQ-ADM-08: once every required document is verified, evaluate and store each rule.

    All rules met moves an application in review to eligible (AC-ADM-06). A rule not met
    changes no status: not_eligible needs a person to confirm it (REQ-ADM-10).
    """
    application = Application.objects.select_related("programme").get(pk=application_id)
    statuses = selectors.document_statuses(application.pk)
    if domain.unverified_documents(application.programme.document_checklist, statuses):
        return
    results = _evaluate(user_id, application)
    if results is not None and domain.all_rules_met(results) and application.status == S.IN_REVIEW:
        _change_application_status(user_id, application, S.ELIGIBLE, domain.ELIGIBLE_MOVE)


def _evaluate(user_id: uuid.UUID, application: Application) -> list[domain.RuleResult] | None:
    """REQ-ADM-08, REQ-ADM-09: evaluate the approved rules and store each result with the
    settings row it came from. None (and an audit row) when no rules are approved."""
    key = eligibility_setting_key(application.programme.code)
    try:
        setting = get_setting(key)
    except SettingMissing:
        _audit(user_id, "eligibility_not_evaluated", application, reason=f"no approved {key}")
        return None
    results = domain.evaluate_eligibility(
        eligibility_rules(setting.value),
        class_12_percent=application.class_12_percent,
        date_of_birth=application.date_of_birth,
        today=clock.today(selectors.organization_time_zone()),
    )
    for result in results:
        EligibilityResult.objects.create(
            organization_id=_org_id(),
            application=application,
            rule=result.rule,
            value=str(result.value),
            result=result.result,
            setting_key=key,
            setting_revision=setting.revision,
            created_by=user_id,
            updated_by=user_id,
        )
    _audit(
        user_id,
        "eligibility_evaluated",
        application,
        changes={result.rule: [None, result.result] for result in results},
        reason=f"{key} revision {setting.revision}",
    )
    return results


def decide_eligibility(
    user_id: uuid.UUID,
    *,
    application_no: str,
    confirm_not_eligible: bool,
    reason: str,
    seen_version: int | None = None,
) -> selectors.ApplicationDetail:
    """REQ-ADM-10, D-30, L52(k): the officer evaluates the rules again (after a query, or
    after a returned document is verified again), or confirms not_eligible with a reason
    the applicant sees while a rule is not met. Only for an application in review; until
    every required document is verified, 422 DOCUMENT_MISSING naming each one."""
    application = get_or_404(
        Application.objects.select_related("programme"), application_no=application_no
    )
    _check_seen_version(application, seen_version)
    if application.status != S.IN_REVIEW:
        raise ApiError(
            "INVALID_TRANSITION", f"An application that is {application.status} is not evaluated."
        )
    statuses = selectors.document_statuses(application.pk)
    missing = domain.unverified_documents(application.programme.document_checklist, statuses)
    if missing:
        raise _document_missing(missing, statuses)
    if confirm_not_eligible and not domain.reason_given(reason):
        raise ApiError(
            "REASON_REQUIRED",
            "Confirming not_eligible needs a reason in plain words.",
            fields=[{"name": "reason", "problem": "required"}],
        )
    with transaction.atomic():
        results = _evaluate(user_id, application)
        if results is None:
            raise ApiError("INVALID_TRANSITION", "The programme has no approved eligibility rules.")
        if domain.all_rules_met(results):
            if confirm_not_eligible:
                raise ApiError("INVALID_TRANSITION", "Every rule is met; it is not not_eligible.")
            _change_application_status(user_id, application, S.ELIGIBLE, domain.ELIGIBLE_MOVE)
        elif confirm_not_eligible:
            _change_application_status(
                user_id,
                application,
                S.NOT_ELIGIBLE,
                domain.NOT_ELIGIBLE_MOVE,
                changes={"not_eligible_reason": reason.strip()},
                reason=reason.strip(),
            )
    return selectors.application_detail(application_no)


def _change_application_status(
    actor_id: uuid.UUID,
    application: Application,
    target: ApplicationStatus,
    moves: Mapping[ApplicationStatus, frozenset[ApplicationStatus]],
    *,
    changes: Mapping[str, Any] | None = None,
    reason: str = "",
    actor_type: ActorType = ActorType.PERSON,
) -> None:
    change = change_status(
        Application,
        pk=application.pk,
        to_status=target,
        allowed=_table(moves),
        user_id=actor_id if actor_type == ActorType.PERSON else system_user_id(_org_id()),
        changes={**(changes or {}), "status_changed_at": timezone.now()},  # L52(i)
    )
    _audit(
        actor_id,
        AuditAction.STATUS_CHANGE,
        application,
        changes={"status": [change.from_status, change.to_status]},
        reason=reason,
        actor_type=actor_type,
    )


# --- Recommend and the registrar's decisions (REQ-ADM-12, REQ-ADM-14, D-07, D-09) --------


def recommend(
    user_id: uuid.UUID, *, application_no: str, seen_version: int | None = None
) -> selectors.ApplicationDetail:
    """REQ-ADM-12: only when every required document is verified; else 422 DOCUMENT_MISSING
    naming each one (AC-ADM-02, T-03)."""
    application = get_or_404(
        Application.objects.select_related("programme"), application_no=application_no
    )
    _check_seen_version(application, seen_version)
    if application.status not in domain.RECOMMENDABLE_STATUSES:
        raise ApiError(
            "INVALID_TRANSITION", f"An application that is {application.status} is not recommended."
        )
    missing = domain.unverified_documents(
        application.programme.document_checklist, selectors.document_statuses(application.pk)
    )
    if missing:
        raise _document_missing(missing, selectors.document_statuses(application.pk))
    with transaction.atomic():
        now = timezone.now()
        _update(Application, application.pk, user_id, recommended_by=user_id, recommended_at=now)
        _audit(
            user_id,
            "offer_recommended",
            application,
            changes={"recommended_by": [application.recommended_by, user_id]},
        )
    return selectors.application_detail(application_no)


def remind(
    user_id: uuid.UUID, *, application_no: str, note: str, seen_version: int | None = None
) -> selectors.ApplicationDetail:
    """REQ-ADM-22, D-47: the officer records a reminder. The application keeps the time
    (real time, R22); the note is kept in the audit row only. Nothing is sent (D-13)."""
    with transaction.atomic():
        application = get_or_404(
            Application.objects.select_for_update(), application_no=application_no
        )
        _check_seen_version(application, seen_version)
        if not domain.can_remind(ApplicationStatus(application.status)):
            raise ApiError(
                "INVALID_TRANSITION",
                f"An application that is {application.status} takes no reminder.",
            )
        now = timezone.now()
        _update(Application, application.pk, user_id, last_reminder_at=now)
        _audit(
            user_id,
            "reminder_recorded",
            application,
            changes={"last_reminder_at": [application.last_reminder_at, now]},
            reason=note.strip(),
        )
    return selectors.application_detail(application_no)


def _document_missing(kinds: list[str], statuses: Mapping[str, DocumentStatus]) -> ApiError:
    return ApiError(
        "DOCUMENT_MISSING",
        "Not verified: " + ", ".join(domain.document_label(kind) for kind in kinds) + ".",
        fields=[
            {
                "name": f"documents.{kind}",
                "problem": f"status is {statuses.get(kind, DocumentStatus.MISSING)}, "
                "must be verified",
            }
            for kind in kinds
        ],
    )


def approve_offer(
    user_id: uuid.UUID,
    *,
    application_no: str,
    section_id: uuid.UUID,
    reply_by: datetime,
    fee_structure_id: uuid.UUID,
    scholarship_code: str,
    seen_version: int | None = None,
) -> selectors.OfferView:
    """TR-CON-01, REQ-ADM-14, REQ-ADM-15: the offer, its seat hold and its fee plan, all or
    nothing.

    Checks (after the application and section locks, so they see the latest state), in the
    order of L52(c): the application is eligible (409 INVALID_TRANSITION), every required
    document is verified (422 DOCUMENT_MISSING), another person recommended it (409
    INVALID_TRANSITION without a recommendation; 403 when the recommender approves, D-07,
    REQ-GEN-04), the reply time is in the future (400 MALFORMED_REQUEST naming reply_by);
    then free seats in the locked section (409 NO_SEAT); then finance makes the fee plan
    (call 1), whose refusals are those of L45 (404 for a structure that is missing or of
    another organisation; 400 naming fee_structure_id or scholarship_code); then the
    `offer_approved` event is written (L74). A refusal undoes every write and keeps its
    audit row (decision note 005).
    """
    application = get_or_404(
        Application.objects.select_related("programme"), application_no=application_no
    )
    _check_seen_version(application, seen_version)
    section = get_or_404(Section.objects, id=section_id)
    if section.intake_id != application.intake_id:
        raise ApiError(
            "MALFORMED_REQUEST",
            "The section is not a section of the application's intake.",
            fields=[{"name": "section_id", "problem": "not a section of the intake"}],
        )
    try:
        with transaction.atomic():
            # Lock order: the application, then the section (REQ-GEN-06, TR-CON-01). Two offers
            # for one application wait here, so the second sees `offered` and gets 409.
            # Enrolment takes the same order (its student row key-locks the section), and no
            # path holds a section while it waits for an application, so this cannot deadlock.
            application.refresh_from_db(from_queryset=Application.objects.select_for_update())
            section = Section.objects.select_for_update().get(pk=section.pk)  # TR-CON-01
            now = clock.now()
            statuses = selectors.document_statuses(application.pk)
            refusal = domain.offer_refusal(
                ApplicationStatus(application.status),
                application.programme.document_checklist,
                statuses,
                reply_by=reply_by,
                now=now,
                deciders=domain.Deciders(application.recommended_by, user_id),
            )
            if refusal is not None:
                raise _offer_refusal_error(refusal, statuses)
            free = domain.free_seats(
                section.capacity,
                selectors.enrolled_count(section.pk),
                selectors.active_hold_count(section.pk, now),
            )
            if not domain.seat_is_free(free):
                raise ApiError(NO_SEAT, f"No seat is free in {section.name}.")
            offer = Offer.objects.create(
                organization_id=_org_id(),
                application=application,
                section=section,
                reply_by=reply_by,
                approved_by=user_id,
                created_by=user_id,
                updated_by=user_id,
            )
            SeatHold.objects.create(
                organization_id=_org_id(),
                application=application,
                section=section,
                offer=offer,
                expires_at=reply_by,
                created_by=user_id,
                updated_by=user_id,
            )
            _change_application_status(
                user_id, application, S.OFFERED, domain.OFFER_MOVE, reason=f"offer {offer.pk}"
            )
            fee_plan_id = _create_fee_plan(
                user_id, application, fee_structure_id, scholarship_code, reply_by
            )
            emit(  # TR-ARC-04, L38: in the offer's transaction; no P0 consumer
                OfferApproved(
                    offer_id=offer.pk,
                    application_id=application.pk,
                    section_id=section.pk,
                    fee_plan_id=fee_plan_id,
                    reply_by=reply_by.astimezone(UTC),  # TR-DAT-03
                )
            )
    except ApiError as refusal:
        # Outside the block above, so the row stays when the refusal is answered (note 005).
        if refusal.code == "FORBIDDEN":  # TR-SEC-09: a denied self-approval (D-07)
            _audit(user_id, AuditAction.ACCESS_DENIED, application, reason="recommended this offer")
        _audit(user_id, OFFER_REFUSED, application, reason=f"{refusal.code}: {refusal.message}")
        raise
    return selectors.offer_view(offer.pk)


def _create_fee_plan(
    user_id: uuid.UUID,
    application: Application,
    fee_structure_id: uuid.UUID,
    scholarship_code: str,
    reply_by: datetime,
) -> uuid.UUID:
    """Call 1 (note 001; REQ-FIN-02, D-05): finance makes the plan in the offer's
    transaction. The payers are the applicant, then the declared guardian (D-01, REQ-FIN-07);
    instalment 1 is due on the reply date in the organisation's zone (TR-DAT-03)."""
    if application.applicant_user_id is None:  # A4: only seeded background rows, L54(c)
        raise RuntimeError("An application without an account is never offered (L54(c)).")
    payer_names = [application.full_name]
    if application.guardian_name.strip():
        payer_names.append(application.guardian_name)
    return finance_services.create_fee_plan(
        application_id=application.pk,
        application_no=application.application_no,
        programme_id=application.programme_id,
        intake_id=application.intake_id,
        fee_structure_id=fee_structure_id,
        scholarship_code=scholarship_code,
        reply_date=domain.local_date(reply_by, selectors.organization_time_zone()),
        payer_names=payer_names,
        applicant_user_id=application.applicant_user_id,
        actor_id=user_id,
    )


def _offer_refusal_error(
    refusal: domain.OfferRefusal, statuses: Mapping[str, DocumentStatus]
) -> ApiError:
    if refusal.problem == domain.OfferProblem.STATUS_NOT_ELIGIBLE:
        return ApiError("INVALID_TRANSITION", "Only an eligible application can be offered a seat.")
    if refusal.problem == domain.OfferProblem.DOCUMENT_MISSING:
        return _document_missing(list(refusal.documents), statuses)
    if refusal.problem == domain.OfferProblem.NOT_RECOMMENDED:
        return ApiError("INVALID_TRANSITION", "The admissions officer has not recommended it.")
    if refusal.problem == domain.OfferProblem.RECOMMENDER_DECIDES:
        return ApiError("FORBIDDEN", "The person who recommended an offer cannot approve it.")
    return ApiError(
        "MALFORMED_REQUEST",
        "The reply time must be in the future.",
        fields=[{"name": "reply_by", "problem": "not in the future"}],
    )


def reject(
    user_id: uuid.UUID, *, application_no: str, reason: str, seen_version: int | None = None
) -> selectors.ApplicationDetail:
    """D-09: the registrar rejects an eligible or confirmed not_eligible application, with a
    reason the applicant sees; rejected is final. The pending readings of its files are
    rejected in the same transaction (A5, TR-AI-06)."""
    if not domain.reason_given(reason):
        raise ApiError(
            "REASON_REQUIRED",
            "A rejection needs a reason the applicant can read.",
            fields=[{"name": "reason", "problem": "required"}],
        )
    application = get_or_404(Application.objects, application_no=application_no)
    _check_seen_version(application, seen_version)
    with transaction.atomic():
        _lock_documents(application.pk)
        _change_application_status(
            user_id,
            application,
            S.REJECTED,
            domain.REJECT_MOVE,
            changes={"rejection_reason": reason.strip()},
            reason=reason.strip(),
        )
        _close_readings(user_id, application.pk, "rejected")
    return selectors.application_detail(application_no)


def query(
    user_id: uuid.UUID, *, application_no: str, note: str, seen_version: int | None = None
) -> selectors.ApplicationDetail:
    """D-09: the registrar sends an eligible application back to review with a note."""
    if not domain.reason_given(note):
        raise ApiError(
            "REASON_REQUIRED",
            "A query needs a note.",
            fields=[{"name": "note", "problem": "required"}],
        )
    application = get_or_404(Application.objects, application_no=application_no)
    _check_seen_version(application, seen_version)
    with transaction.atomic():
        _change_application_status(
            user_id,
            application,
            S.IN_REVIEW,
            domain.QUERY_MOVE,
            changes={"query_note": note.strip()},
            reason=note.strip(),
        )
    return selectors.application_detail(application_no)


def waitlist(
    user_id: uuid.UUID, *, application_no: str, seen_version: int | None = None
) -> selectors.ApplicationDetail:
    """D-09, REQ-ADM-14: after NO_SEAT the registrar puts the application on the waiting
    list, which records when (not a status). Again on the list: nothing changes."""
    application = get_or_404(Application.objects, application_no=application_no)
    _check_seen_version(application, seen_version)
    if application.status != S.ELIGIBLE:
        raise ApiError(
            "INVALID_TRANSITION", "Only an eligible application can go on the waiting list."
        )
    refused_for_no_seat = AuditEvent.objects.filter(
        object_type=Application._meta.db_table,
        object_id=application.pk,
        action=OFFER_REFUSED,
        reason__startswith=f"{NO_SEAT}:",
    ).exists()
    if not refused_for_no_seat:
        raise ApiError(
            "INVALID_TRANSITION", "An application goes on the waiting list only after NO_SEAT."
        )
    if application.waitlisted_at is None:
        now = timezone.now()
        _update(Application, application.pk, user_id, waitlisted_at=now)
        _audit(user_id, "waitlisted", application, changes={"waitlisted_at": [None, now]})
    return selectors.application_detail(application_no)


def withdraw(
    user_id: uuid.UUID, *, application_no: str, seen_version: int | None = None
) -> selectors.ApplicationDetail:
    """REQ-ADM-11: withdrawn from any open status; an offered seat is free again at once
    (REQ-ADM-13). The pending readings of its files are rejected in the same transaction
    (A5, TR-AI-06)."""
    application = get_or_404(Application.objects, application_no=application_no)
    _check_seen_version(application, seen_version)
    with transaction.atomic():
        _lock_documents(application.pk)
        _change_application_status(user_id, application, S.WITHDRAWN, domain.WITHDRAW_MOVE)
        _close_readings(user_id, application.pk, "withdrawn")
        for hold in _end_holds(application.pk, clock.now(), HoldEnd.WITHDRAWN, user_id):
            _suggest_from_waiting_list(user_id, hold.section, ActorType.PERSON)
    return selectors.application_detail(application_no)


def _end_holds(
    application_id: uuid.UUID, ended_at: datetime, why: str, user_id: uuid.UUID
) -> list[SeatHold]:
    """End the application's active holds; returns the holds that ended."""
    holds = SeatHold.objects.filter(application_id=application_id, ended_at__isnull=True)
    ended = list(holds.select_related("section"))
    holds.update(
        ended_at=ended_at,
        end_reason=why,
        version=F("version") + 1,
        updated_by=user_id,
        updated_at=timezone.now(),
    )
    return ended


def _suggest_from_waiting_list(
    actor_id: uuid.UUID, section: Section, actor_type: ActorType
) -> None:
    """REQ-ADM-16, D-09, lock L52(h): a seat is free again, so the oldest application on
    the intake's waiting list that no earlier free seat named is named in an audit row for
    the officer; two seats freed in one run name two applications. Nobody is invited and
    no status changes."""
    already_named = AuditEvent.objects.filter(
        object_type=Application._meta.db_table, action=WAITING_LIST_SUGGESTED
    ).values("object_id")
    first = (
        Application.objects.filter(
            intake_id=section.intake_id, status=S.ELIGIBLE, waitlisted_at__isnull=False
        )
        .exclude(pk__in=already_named)
        .order_by("waitlisted_at", "id")
        .first()
    )
    if first is not None:
        _audit(
            actor_id,
            WAITING_LIST_SUGGESTED,
            first,
            reason=f"a seat is free in {section.name}",
            actor_type=actor_type,
        )


# --- Seat-hold expiry (REQ-ADM-16, D-10, TR-ARC-06) --------------------------------------


def end_expired_holds(*, now: datetime, job_id: uuid.UUID | None) -> int:
    """REQ-ADM-16, AC-ADM-03, T-04: every offer still unpaid at its reply time expires and its
    seat is free again. Run by the system user (TR-DAT-01); `now` is business time.

    The one expiry path (no route sets expired). Returns how many offers expired.
    """
    due = SeatHold.objects.filter(ended_at__isnull=True, expires_at__lte=now).select_related(
        "application"
    )
    expired = 0
    for hold in due:
        if _expire_if_due(hold, now, job_id or system_user_id(_org_id())):
            expired += 1
    return expired


def _expire_if_due(hold: SeatHold, now: datetime, actor_id: uuid.UUID) -> bool:
    """REQ-ADM-16, D-10, D-19: an offer still unpaid at its reply time expires and its hold
    ends at that time. The expiry job and the first-instalment handler share this boundary."""
    if not domain.offer_expires(ApplicationStatus(hold.application.status), hold.expires_at, now):
        return False
    with transaction.atomic():
        _change_application_status(
            actor_id,
            hold.application,
            S.EXPIRED,
            domain.EXPIRE_MOVE,
            reason="reply time passed",
            actor_type=ActorType.JOB,
        )
        # The hold ended at its expiry time (D-10), whenever this is recorded.
        _end_holds(hold.application_id, hold.expires_at, HoldEnd.EXPIRED, system_user_id(_org_id()))
        _suggest_from_waiting_list(actor_id, hold.section, ActorType.JOB)
    return True


# --- Enrolment on the first instalment (REQ-ADM-17, D-10, D-11, D-19, D-20) ---------------


def on_first_instalment_paid(event: FirstInstalmentPaid, delivery: Delivery) -> None:
    """Handler `admissions.enrol` (decision note 002, L38): the payment is the acceptance.

    D-19: the expiry boundary is applied first, on business time. Then, by
    domain.first_instalment_outcome: an offered application moves offered -> accepted ->
    enrolled, gets its student record and number in the offer's section, its hold ends, the
    plan gets the student (call 4), the account becomes a student's (call 6d) and
    `student_enrolled` is emitted; an enrolled one is a repeated event (TR-ARC-04); any
    other status stays as it is with an audit row. Every row is written by the system user.
    """
    system_user = delivery.system_user_id
    application = Application.objects.select_for_update().get(pk=event.application_id)
    hold = SeatHold.objects.filter(application=application, ended_at__isnull=True).first()
    now = clock.now()
    if hold is not None and _expire_if_due(hold, now, system_user):
        application.refresh_from_db()
    status = ApplicationStatus(application.status)
    outcome = domain.first_instalment_outcome(status)
    if outcome == domain.FirstInstalmentOutcome.NO_CHANGE:
        return
    if outcome == domain.FirstInstalmentOutcome.KEEP_STATUS_AND_AUDIT:
        _audit(
            system_user,
            "first_instalment_not_enrolled",
            application,
            reason=f"first instalment paid while the application is {status}",
            actor_type=ActorType.JOB,
        )
        return
    offer = Offer.objects.select_related("section__intake").filter(application=application)
    section = offer.latest("created_at").section
    for target in domain.FIRST_INSTALMENT_STEPS:  # D-10: offered -> accepted -> enrolled
        moves = {ApplicationStatus(application.status): frozenset({target})}
        _change_application_status(
            system_user,
            application,
            target,
            moves,
            reason="first instalment paid",
            actor_type=ActorType.JOB,
        )
        application.status = target
    year = section.intake.year
    student = Student.objects.create(
        organization_id=_org_id(),
        application=application,
        student_no=domain.student_number(year, next_number("STU", year, system_user)),
        section=section,
        enrolled_at=now,
        created_by=system_user,
        updated_by=system_user,
    )
    _audit(
        system_user,
        "student_enrolled",
        student,
        changes={"student_no": [None, student.student_no], "section": [None, section.name]},
        actor_type=ActorType.JOB,
    )
    _end_holds(application.pk, now, HoldEnd.ENROLLED, system_user)  # L52(g)
    finance_services.attach_student(  # call 4
        application_id=application.pk,
        student_id=student.pk,
        student_no=student.student_no,
        actor_id=system_user,
    )
    if application.applicant_user_id is not None:  # call 6d, D-20
        account_services.switch_to_student(application.applicant_user_id, actor_id=system_user)
    emit(
        StudentEnrolled(
            student_id=student.pk,
            application_id=application.pk,
            section_id=section.pk,
            enrolled_at=now,
        )
    )


def run_expiry_schedule(job: Job) -> dict[str, int]:
    """TR-ARC-06: the 5-minute schedule's job handler."""
    return {"expired": end_expired_holds(now=clock.now(), job_id=job.id)}
