"""Core endpoints of docs/03 §5.2 "Shared": approval decisions (REQ-GEN-04), jobs
(TR-API-05), the audit history and its export (REQ-GEN-05, REQ-GEN-10), master data imports
(REQ-GEN-11), and file links (TR-SEC-06).

Core may not import accounts (decision note 001), so campus/config/api.py mounts each router
below with its permission (TR-SEC-03; session with CSRF check, TR-SEC-05) and applies the
rate limits (TR-SEC-08):

- `router`: any signed-in user; each endpoint checks the rest itself (the approver's role,
  the owner of a file link, the starter of a job).
- `audit_router`: "Read the audit history" (docs/02 §3).
- `audit_export_router`: "Export" (docs/02 §3, REQ-GEN-10).
- `imports_router`: "Users, roles, master data import" (docs/02 §3).
- `settings_router`: "Policy settings (read)" (docs/02 §3, W-20).
"""

import uuid
from collections.abc import Callable
from datetime import datetime
from typing import Any, Literal

from django.db.models import F, QuerySet
from django.http import FileResponse, HttpRequest, HttpResponse
from ninja import Field, File, Query, Router, Schema, UploadedFile
from pydantic import AwareDatetime, ConfigDict

from campus.core import approvals, audit, files, imports, settings_rows
from campus.core.audit import AuditReading
from campus.core.errors import ApiError, ErrorOut
from campus.core.jobs import JobAcceptedOut, JobOut, accepted, get_job
from campus.core.models import ActorType, AuditEvent
from campus.core.pagination import PageParams, check_filters, paginate

router = Router(tags=["core"])
audit_router = Router(tags=["core"])
audit_export_router = Router(tags=["core"])
imports_router = Router(tags=["core"])
settings_router = Router(tags=["core"])


def _signed_in(request: HttpRequest) -> tuple[uuid.UUID, uuid.UUID, list[str]]:
    """(user id, organisation id, roles) of the signed-in user."""
    user = request.user
    # The router's permission has already refused requests without a signed-in user.
    assert user.pk is not None
    # request.user is the settings.AUTH_USER_MODEL (accounts.User); core reads it without
    # importing accounts (decision note 001).
    return user.pk, user.organization_id, list(user.roles)


# --- Approvals (REQ-GEN-04) ------------------------------------------------------------


class DecisionIn(Schema):
    model_config = ConfigDict(extra="forbid")  # TR-SEC-05: unknown fields are refused

    decision: Literal["approve", "reject"]
    note: str = Field("", max_length=2000)


class ApprovalOut(Schema):
    id: uuid.UUID
    kind: str
    object_type: str
    object_id: uuid.UUID
    approver_role: str
    requested_by: uuid.UUID
    status: str
    decided_by: uuid.UUID | None
    decided_at: datetime | None
    note: str
    version: int
    created_at: datetime  # W-08


class ApprovalPage(Schema):
    items: list[ApprovalOut]
    next_cursor: str | None


@router.get(
    "/approvals",
    summary="List the pending approvals you may decide (REQ-GEN-04, W-08)",
    response={200: ApprovalPage, 400: ErrorOut, 401: ErrorOut},
)
def list_pending_approvals(
    request: HttpRequest, page: Query[PageParams], status: Literal["pending"] = "pending"
):
    """The pending approvals the caller may decide, oldest first (W-08). Only `pending` is
    accepted; leaving `status` out means `pending` (rulings R24, R28)."""
    check_filters(request, allowed=["status"])  # TR-API-02
    user_id, _, roles = _signed_in(request)
    rows = approvals.pending_approvals_for(user_id, roles)
    result = paginate(rows, page_size=page.page_size, cursor=page.cursor)
    return {"items": result.items, "next_cursor": result.next_cursor}


@router.post(
    "/approvals/{approval_id}/decision",
    summary="Approve or refuse a pending approval (REQ-GEN-04, D-07)",
    response={
        200: ApprovalOut,
        400: ErrorOut,
        401: ErrorOut,
        403: ErrorOut,
        404: ErrorOut,
        409: ErrorOut,
        422: ErrorOut,  # a module's own refusal, e.g. W-09 (ruling R3)
    },
)
def decide_approval(request: HttpRequest, approval_id: uuid.UUID, payload: DecisionIn):
    """Approve or reject a pending request. The decider must hold the role the request
    names and must not be the person who made it (REQ-GEN-04). The module that owns the
    record may refuse with its own code (for example 409 NO_SEAT)."""
    user_id, _, roles = _signed_in(request)
    return approvals.decide_approval(
        approval_id,
        approve=payload.decision == "approve",
        note=payload.note,
        user_id=user_id,
        user_roles=roles,
    )


# --- Jobs (TR-API-05, TR-ARC-05) -------------------------------------------------------


# docs/02 §3 role name. Core does not import accounts (decision note 001), so it compares
# the role by name, as campus.core.approvals does with an approver role.
SYSTEM_ADMIN_ROLE = "system_admin"


@router.get(
    "/jobs/{job_id}",
    summary="Read the state and result of a job you started (TR-API-05)",
    response={200: JobOut, 400: ErrorOut, 401: ErrorOut, 404: ErrorOut},
)
def read_job(request: HttpRequest, job_id: uuid.UUID):
    """The state and result of a job, shown only to the user who started it and to the
    system administrator (docs/03 §5.2 note "Jobs", TR-SEC-04). Anyone else, a job of
    another organisation and a missing job all get the same 404 (TR-API-07).

    A system administrator who did not start the job sees its status, kind, attempts,
    error and times, but `result` is null: a result can hold payment or document content,
    which the system admin does not see (docs/02 §3)."""
    user_id, org_id, roles = _signed_in(request)
    job = get_job(job_id)
    if job is None:
        raise ApiError("NOT_FOUND", "Not found.")
    if job.created_by == user_id:
        return job
    if SYSTEM_ADMIN_ROLE in roles:
        return JobOut.model_validate(job).model_copy(update={"result": None})
    audit.record_audit(  # TR-SEC-09: denied access, recorded although answered as 404
        organization_id=org_id,
        actor_type=ActorType.PERSON,
        actor_id=user_id,
        action=audit.AuditAction.ACCESS_DENIED,
        object_type="job",
        object_id=job.id,
        reason="not the job's starter",
    )
    raise ApiError("NOT_FOUND", "Not found.")


# --- Audit history (REQ-GEN-05, REQ-GEN-10) --------------------------------------------


def _reads_no_audit_content(request: HttpRequest) -> AuditReading:
    return AuditReading.NONE


# How much of the audit history this user reads (campus.core.audit.AuditReading, docs/02 §3
# "Read the audit history"). The role matrix stays in accounts (decision note 001), so
# campus/config/api.py sets this at start-up. Until it does, nobody sees content (TR-SEC-03).
audit_reading: Callable[[HttpRequest], AuditReading] = _reads_no_audit_content


def _knows_no_office(office: str) -> list[uuid.UUID] | None:
    return None


# W-17 (L-25): the IDs of the users who hold the role `office` today, or None when `office` is
# not a role name. Roles are accounts' (decision note 001), so campus/config/api.py sets this
# at start-up. Until it does, every office is unknown (400).
audit_office_actor_ids: Callable[[str], list[uuid.UUID] | None] = _knows_no_office


def _knows_no_names(user_ids: list[uuid.UUID]) -> dict[uuid.UUID, str]:
    return {}


# S8-6: user ID -> full name, for the person actors of a page; a blank name is left out
# (ruling R34). Set by campus/config/api.py, like the two hooks above.
audit_actor_names: Callable[[list[uuid.UUID]], dict[uuid.UUID, str]] = _knows_no_names


class AuditEventOut(Schema):
    id: uuid.UUID
    occurred_at: datetime
    actor_type: str
    actor_id: uuid.UUID | None
    action: str
    object_type: str
    object_id: uuid.UUID | None
    # None: not shown to this reader (campus.core.audit.shows_content). Values are masked
    # (TR-SEC-15).
    changes: dict[str, Any] | None
    reason: str | None
    request_id: str
    actor_name: str | None  # S8-6: a person actor's full name; null otherwise (R34)


class AuditPage(Schema):
    items: list[AuditEventOut]
    next_cursor: str | None


class AuditFilters(Schema):
    """The filters of the history list, which its export takes too (W-17, S8-4, R24)."""

    actor: uuid.UUID | None = None  # the acting user's ID
    occurred_from: AwareDatetime | None = None  # inclusive
    occurred_to: AwareDatetime | None = None  # exclusive
    office: str | None = None  # a role name: the actor's role today (L-25)


def _filtered_events(record: uuid.UUID | None, filters: AuditFilters) -> QuerySet[AuditEvent]:
    person_ids = None
    if filters.office is not None:
        person_ids = audit_office_actor_ids(filters.office)
        if person_ids is None:
            raise ApiError(
                "MALFORMED_REQUEST",
                "Unknown office.",
                fields=[{"name": "office", "problem": "not a role name"}],
            )
    return audit.list_audit_events(
        object_id=record,
        actor_id=filters.actor,
        person_ids=person_ids,
        occurred_from=filters.occurred_from,
        occurred_to=filters.occurred_to,
    )


def _audit_out(
    event: AuditEvent, reading: AuditReading, names: dict[uuid.UUID, str]
) -> dict[str, Any]:
    with_content = audit.shows_content(event, reading)
    is_person = event.actor_type == ActorType.PERSON
    return {
        "id": event.id,
        "occurred_at": event.occurred_at,
        "actor_type": event.actor_type,
        "actor_id": event.actor_id,
        "action": event.action,
        "object_type": event.object_type,
        "object_id": event.object_id,
        "changes": event.changes if with_content else None,
        "reason": event.reason if with_content else None,
        "request_id": event.request_id,
        "actor_name": names.get(event.actor_id) if is_person and event.actor_id else None,
    }


@audit_router.get(
    "/audit-events",
    summary="Read the audit history of one record (REQ-GEN-05; filters W-17, S8-4)",
    response={200: AuditPage, 400: ErrorOut, 401: ErrorOut, 403: ErrorOut},
)
def list_audit_events(
    request: HttpRequest,
    record: uuid.UUID,
    page: Query[PageParams],
    filters: Query[AuditFilters],
):
    """The audit history of one record, oldest first (`record` is the record's id),
    optionally narrowed by actor, office and period (W-17, S8-4, L-25)."""
    check_filters(request, allowed=["record", *AuditFilters.model_fields])  # TR-API-02
    # Audit rows have `occurred_at` where other tables have `created_at`; paginate() orders
    # by `created_at`, so the same value is given that name here.
    events = _filtered_events(record, filters).annotate(created_at=F("occurred_at"))
    result = paginate(events, page_size=page.page_size, cursor=page.cursor)
    reading = audit_reading(request)
    persons = [e.actor_id for e in result.items if e.actor_type == ActorType.PERSON and e.actor_id]
    names = audit_actor_names(persons)
    return {
        "items": [_audit_out(event, reading, names) for event in result.items],
        "next_cursor": result.next_cursor,
    }


class AuditExportIn(AuditFilters):
    """The filters of the history list (ruling R24), the record and the purpose."""

    model_config = ConfigDict(extra="forbid")

    record: uuid.UUID | None = None  # may be left out when both dates are given (W-19)
    purpose: str = Field(max_length=500)  # REQ-GEN-10: every export records its purpose


@audit_export_router.post(
    "/audit-events/export",
    summary="Export audit history as CSV, by record or period, with a purpose (REQ-GEN-10, W-19)",
    openapi_extra={"responses": {200: {"description": "The CSV file (attachment)"}}},
    response={400: ErrorOut, 401: ErrorOut, 403: ErrorOut, 422: ErrorOut},
)
def export_audit_events(request: HttpRequest, payload: AuditExportIn) -> HttpResponse:
    """The audit history of one record, or of a period, as a CSV file (REQ-GEN-10, W-19),
    with the filters of the list. The caller needs the export permission (declared where
    config mounts this router) and must also read the audit history; the file shows the same
    content as the list does for this reader. The export itself is recorded with its
    purpose. Checks in the order of ruling R36; above the row cap, 422 EXPORT_TOO_LARGE."""
    user_id, org_id, _ = _signed_in(request)
    reading = audit_reading(request)
    if reading == AuditReading.NONE:
        audit.record_audit(
            organization_id=org_id,
            actor_type=ActorType.PERSON,
            actor_id=user_id,
            action=audit.AuditAction.ACCESS_DENIED,
            object_type="audit_event",
            object_id=payload.record,
            reason="needs audit.read",
        )
        raise ApiError("FORBIDDEN", "Your role does not allow this action.")
    if not payload.purpose.strip():
        raise ApiError(
            "REASON_REQUIRED",
            "Give the purpose of the export.",
            fields=[{"name": "purpose", "problem": "required"}],
        )
    if payload.record is None:
        missing = [
            name for name in ("occurred_from", "occurred_to") if getattr(payload, name) is None
        ]
        if missing:
            raise ApiError(
                "MALFORMED_REQUEST",
                "Give the record, or both occurred_from and occurred_to.",
                fields=[{"name": name, "problem": "required without record"} for name in missing],
            )
    text = audit.export_audit_events_csv(
        organization_id=org_id,
        actor_id=user_id,
        purpose=payload.purpose,
        reading=reading,
        object_id=payload.record,
        events=_filtered_events(payload.record, payload),
    )
    name = "audit-history" if payload.record is None else f"audit-{payload.record}"  # R35
    response = HttpResponse(text, content_type="text/csv; charset=utf-8")
    response["Content-Disposition"] = f'attachment; filename="{name}.csv"'
    response["Cache-Control"] = "private, no-store"
    return response


# --- Settings rows (TR-ARC-09, W-20) ---------------------------------------------------


class SettingOut(Schema):
    key: str
    value: Any
    source: str
    status: str
    approved_at: datetime | None
    approval_id: uuid.UUID | None  # null when the revision has no approval row (R39)


class SettingPage(Schema):
    items: list[SettingOut]
    next_cursor: str | None


@settings_router.get(
    "/settings",
    summary="List the policy settings: the value in use and any newer revision (W-20, D-56)",
    response={200: SettingPage, 400: ErrorOut, 401: ErrorOut, 403: ErrorOut},
)
def list_settings(request: HttpRequest, page: Query[PageParams]):
    """Read only: values change only through the seeds and their approval rows (D-56).
    Oldest first in core page order (ruling R29)."""
    check_filters(request, allowed=[])  # TR-API-02
    result = paginate(settings_rows.list_settings(), page_size=page.page_size, cursor=page.cursor)
    approval_ids = settings_rows.approval_ids(row.id for row in result.items)
    return {
        "items": [
            {
                "key": row.key,
                "value": row.value,
                "source": row.source,
                "status": row.status,
                "approved_at": row.approved_at,
                "approval_id": approval_ids.get(row.id),
            }
            for row in result.items
        ],
        "next_cursor": result.next_cursor,
    }


# --- Master data imports (REQ-GEN-11, TR-API-05) ---------------------------------------


@imports_router.post(
    "/admin/imports/{kind}",
    summary="Import master data from a CSV file, as a job (REQ-GEN-11)",
    response={202: JobAcceptedOut, 400: ErrorOut, 401: ErrorOut, 403: ErrorOut, 404: ErrorOut},
)
def start_import(request: HttpRequest, kind: str, file: File[UploadedFile]):
    """Queue the import of one CSV file; poll GET /jobs/{id} for the rows' problems. A kind
    that no module imports is 404 (campus/core/imports.py)."""
    user_id, org_id, _ = _signed_in(request)
    csv_text = imports.read_csv_upload(file)
    job = imports.queue_import(
        organization_id=org_id, kind=kind, csv_text=csv_text, user_id=user_id
    )
    return accepted(job)


class ImportColumnsOut(Schema):
    kind: str
    columns: list[str]  # in CSV header order


@imports_router.get(
    "/admin/imports/{kind}/columns",
    summary="The CSV column names of one master data import (REQ-GEN-11, S8-12)",
    response={200: ImportColumnsOut, 400: ErrorOut, 401: ErrorOut, 403: ErrorOut, 404: ErrorOut},
)
def import_columns(request: HttpRequest, kind: str):
    """The column names the owning module registered for this kind (read-only addition
    S8-12); empty when it registered none (ruling R37). An unknown kind is 404."""
    return {"kind": kind, "columns": imports.import_columns(kind)}


# --- File links (TR-SEC-06) ------------------------------------------------------------


@router.get(
    "/files/{token}",
    url_name="file_download",
    summary="Download a file through a link issued to you in the last 5 minutes (TR-SEC-06)",
    openapi_extra={"responses": {200: {"description": "The file (attachment, TR-SEC-06)"}}},
    response={401: ErrorOut, 404: ErrorOut},
)
def download_file(request: HttpRequest, token: str):
    """Download a file through a link issued to the signed-in user in the last 5 minutes."""
    user_id, _, _ = _signed_in(request)
    stored = files.open_file_link(token, user_id=user_id)
    response = FileResponse(
        files.upload_path(stored).open("rb"),
        content_type=stored.content_type,
        as_attachment=True,
        filename=f"{stored.id}.{files.ALLOWED_TYPES[stored.content_type]}",
    )
    response["Cache-Control"] = "private, no-store"
    return response
