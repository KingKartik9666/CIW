"""Audit writer (REQ-GEN-05, TR-SEC-09), masking (TR-SEC-15) and audit export (REQ-GEN-10).

Every module writes its audit rows with `record_audit(...)`, in the same transaction as
the change it records. The app role can only add and read audit rows (migration 0001).
"""

import csv
import io
import json
import uuid
from collections.abc import Iterable, Iterator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime
from enum import StrEnum
from typing import Any
from zoneinfo import ZoneInfo

from django.db import models
from django.db.models import QuerySet

from campus.core.errors import ApiError
from campus.core.masking import mask_changes, mask_text
from campus.core.models import ActorType, AuditEvent, Organization
from campus.core.request_id import get_request_id


class AuditAction(models.TextChoices):
    """Action names core owns (TR-SEC-09, REQ-GEN-05). Modules may add their own names,
    for example a money action such as "refund_approved"."""

    SIGN_IN = "sign_in", "Sign-in"
    SIGN_IN_FAILED = "sign_in_failed", "Failed sign-in"
    PERMISSION_CHANGE = "permission_change", "Permission change"
    APPROVAL = "approval", "Approval"
    EXPORT = "export", "Export"
    DELETION = "deletion", "Deletion"
    STATUS_CHANGE = "status_change", "Status change"
    ACCESS_DENIED = "access_denied", "Denied access to a sensitive record"


def record_audit(
    *,
    organization_id: uuid.UUID,
    actor_type: ActorType,
    actor_id: uuid.UUID | None,
    action: str,
    object_type: str = "",
    object_id: uuid.UUID | None = None,
    changes: Mapping[str, Any] | None = None,
    reason: str = "",
) -> AuditEvent:
    """Add one audit row (REQ-GEN-05).

    `actor_type` / `actor_id`: a person (user id), a job (job id) or the AI (AI call id).
    `changes` is {"field": [old, new]}; values are masked before they are stored, and so
    is `reason` (TR-SEC-15). The request id of the current request is stored too (TR-NFR-05).
    """
    event = AuditEvent.objects.create(
        organization_id=organization_id,
        actor_type=actor_type,
        actor_id=actor_id,
        action=action,
        object_type=object_type,
        object_id=object_id,
        changes=mask_changes(dict(changes or {})),
        reason=mask_text(reason),
        request_id=get_request_id() or "",
    )
    # The database sets the time of the row (migration 0012, K-21); read back the stored one.
    event.refresh_from_db(fields=["occurred_at"])
    collected = _collected_rows.get()
    if collected is not None:
        collected.append(event)
    return event


# The list that collect_audit_rows() is filling at the moment, or None.
_collected_rows: ContextVar[list[AuditEvent] | None] = ContextVar("audit_rows", default=None)


@contextmanager
def collect_audit_rows() -> Iterator[list[AuditEvent]]:
    """Inside the `with` block, every row that record_audit writes is also added to the list.

    For campus.core.idempotency.run_once: it must know which audit rows a refused create
    wrote, so it can keep them after undoing the create (TR-CON-01, TR-CON-02, TR-CON-05).
    """
    rows: list[AuditEvent] = []
    token = _collected_rows.set(rows)
    try:
        yield rows
    finally:
        _collected_rows.reset(token)


def changed_fields(before: Mapping[str, Any], after: Mapping[str, Any]) -> dict[str, list[Any]]:
    """{"field": [old, new]} for every field whose value differs; for `changes` above."""
    names = sorted(set(before) | set(after))
    return {
        name: [before.get(name), after.get(name)]
        for name in names
        if before.get(name) != after.get(name)
    }


class AuditReading(StrEnum):
    """How much of the audit history a reader sees (docs/02 §3 "Read the audit history").

    Every reader sees who did what and when. The changed values (`changes`) and the
    `reason` are shown as follows.
    """

    FULL = "full"  # the plain ✔ (registrar): for every row
    LIMITED = "limited"  # the system admin's ✔ (no payment or document content)
    NONE = "none"  # nobody else; the deny-by-default answer (TR-SEC-03)


# What the LIMITED reader sees the content of (L13, widened by owner answer D24/Q41(a)). The
# names are the docs/03 §3.2 table names, which modules use as `object_type`. It is an
# allow-list, so it fails closed: a row of any other type shows no content. Hidden: every
# finance, document, application and guardian type, approvals, AI suggestions, files and
# jobs, and any type a module adds later until it is listed here.
LIMITED_CONTENT_OBJECT_TYPES = frozenset(
    {
        # core and accounts
        "app_user",
        "organization",
        "setting",
        # master data (REQ-GEN-11): admissions' programmes, intakes and sections
        "programme",
        "intake",
        "section",
        # faculty (docs/03 §3.2 faculty row)
        "department",
        "teacher",
        "teacher_qualification",
        "course",
        "course_requirement",
        "teaching_assignment",
        "load_exception",
        "load_error_report",  # lock L70
        # timetable (docs/03 §3.2 timetable row)
        "room",
        "slot",
        "timetable_version",
        "meeting",
        "conflict",
        "repair_proposal",
        "lab_group",
        "lab_group_member",
        "teacher_unavailable_time",  # lock L70
        "teacher_preference",  # lock L70
    }
)


def shows_content(event: AuditEvent, reading: AuditReading) -> bool:
    """Whether this reader sees the row's `changes` and `reason` (REQ-GEN-05, docs/02 §3)."""
    if reading == AuditReading.FULL:
        return True
    if reading == AuditReading.LIMITED:
        return event.object_type in LIMITED_CONTENT_OBJECT_TYPES
    return False


def list_audit_events(
    *,
    object_type: str = "",
    object_id: uuid.UUID | None = None,
    actor_id: uuid.UUID | None = None,
    person_ids: Iterable[uuid.UUID] | None = None,
    occurred_from: datetime | None = None,
    occurred_to: datetime | None = None,
) -> QuerySet[AuditEvent]:
    """Audit rows of the current organisation, oldest first; optionally narrowed to one
    record, one actor, the person actors among `person_ids` (the W-17 office filter: a job
    or AI actor has no office, L-25), and a period from `occurred_from` (inclusive) to
    `occurred_to` (exclusive) (S8-4, ruling R24).

    Row-level security already limits the rows to the organisation set for the
    transaction (TR-DAT-07). Who may read them is checked by the endpoint (docs/02 §3).
    """
    events = AuditEvent.objects.order_by("occurred_at", "id")
    if object_type:
        events = events.filter(object_type=object_type)
    if object_id is not None:
        events = events.filter(object_id=object_id)
    if actor_id is not None:
        events = events.filter(actor_id=actor_id)
    if person_ids is not None:
        events = events.filter(actor_type=ActorType.PERSON, actor_id__in=list(person_ids))
    if occurred_from is not None:
        events = events.filter(occurred_at__gte=occurred_from)
    if occurred_to is not None:
        events = events.filter(occurred_at__lt=occurred_to)
    return events


# W-19, D-55: an export with more rows than this is refused (EXPORT_TOO_LARGE). Read at call
# time, so a test can lower it.
AUDIT_EXPORT_MAX_ROWS = 50_000

EXPORT_COLUMNS = (
    "occurred_at",
    "actor_type",
    "actor_id",
    "action",
    "object_type",
    "object_id",
    "changes",
    "reason",
    "request_id",
)


def _csv_cell(value: object) -> str:
    """Text for one CSV cell. A leading = + - @ would make a spreadsheet run a formula, so
    such text gets a leading apostrophe."""
    text = "" if value is None else str(value)
    if text.startswith(("=", "+", "-", "@", "\t", "\r")):
        return "'" + text
    return text


def export_audit_events_csv(
    *,
    organization_id: uuid.UUID,
    actor_id: uuid.UUID,
    purpose: str,
    reading: AuditReading,
    object_type: str = "",
    object_id: uuid.UUID | None = None,
    events: QuerySet[AuditEvent] | None = None,
) -> str:
    """Export audit rows as CSV and record the export with its purpose (REQ-GEN-10).

    Must run in a transaction set to `organization_id`. The caller checks that the user
    may export (docs/02 §3). `reading` is the user's AuditReading: the `changes` and
    `reason` cells are empty where shows_content() is False, as in the API's list.
    Times are shown in the organisation's time zone (TR-DAT-03).
    `events` are the rows to export, already filtered by the caller (W-19, ruling R24);
    by default every row of `object_type` / `object_id`.
    Raises ValueError when the purpose is empty, and ApiError EXPORT_TOO_LARGE when there
    are more rows than AUDIT_EXPORT_MAX_ROWS; then nothing is exported or recorded (W-19).
    """
    purpose = purpose.strip()
    if not purpose:
        raise ValueError("An export needs a purpose (REQ-GEN-10).")
    if events is None:
        events = list_audit_events(object_type=object_type, object_id=object_id)
    limit = AUDIT_EXPORT_MAX_ROWS
    if events[: limit + 1].count() > limit:  # counts at most limit + 1 rows
        raise ApiError(
            "EXPORT_TOO_LARGE",
            f"Export not possible: more than {limit:,} rows. Please shorten the period.",
        )
    time_zone = ZoneInfo(Organization.objects.get(pk=organization_id).time_zone)
    buffer = io.StringIO()
    writer = csv.writer(buffer)
    writer.writerow(EXPORT_COLUMNS)
    for event in events:
        with_content = shows_content(event, reading)
        writer.writerow(
            [
                _csv_cell(event.occurred_at.astimezone(time_zone).isoformat()),
                _csv_cell(event.actor_type),
                _csv_cell(event.actor_id),
                _csv_cell(event.action),
                _csv_cell(event.object_type),
                _csv_cell(event.object_id),
                _csv_cell(json.dumps(event.changes, ensure_ascii=False) if with_content else ""),
                _csv_cell(event.reason if with_content else ""),
                _csv_cell(event.request_id),
            ]
        )
    record_audit(
        organization_id=organization_id,
        actor_type=ActorType.PERSON,
        actor_id=actor_id,
        action=AuditAction.EXPORT,
        object_type=object_type or "audit_event",
        object_id=object_id,
        reason=purpose,
    )
    return buffer.getvalue()
