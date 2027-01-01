"""Base classes for the Django admin site, and outbox events and jobs shown read only there
(L-01 demo surface).

NoLogModelAdmin (EC-09, REQ-GEN-02, REQ-GEN-05): every ModelAdmin of the project subclasses
it; tests/integration/core/test_admin_no_log.py fails if one does not. Django's own change
log, the table django_admin_log, has no organisation column, so row-level security cannot
hide one organisation's rows from another. This base therefore writes nothing there; the
project's audit table records admin saves instead (for example accounts' UserAdmin writes
"user_changed"). Migration 0008 deleted the rows written before and took INSERT on the
table away from the application role.

ReadOnlyModelAdmin: nobody adds, changes or deletes a row through the admin site.

Read-only pages for a system admin (docs/02 §3; only a system admin opens the admin site):
- the organisation, with the ID to sign in with and the demo clock (TR-ARC-06);
- settings rows, the institution's rules as data (TR-ARC-09);
- the audit history (REQ-GEN-05, docs/02 §3 row 19): changed values and reasons only for the
  object types a system admin may read (campus.core.audit.shows_content, AuditReading.LIMITED);
  never payment or document content;
- outbox events (TR-ARC-04, decision note 002) and jobs (TR-ARC-05): a failed one is shown to
  staff with its error.
Approvals, stored files, AI calls and suggestions and idempotency keys have no page: they hold
or point at payment and document content. Only a system admin opens the admin site
(campus/accounts/admin_site.py), and row-level security shows only their own organisation's
rows (TR-DAT-07). Events are written by `campus.core.outbox` only, jobs by `campus.core.jobs`.
"""

from typing import Any

from django.contrib import admin
from django.db.models import Model, QuerySet
from django.http import HttpRequest

from campus.core.audit import AuditReading, shows_content
from campus.core.models import AuditEvent, Job, Organization, OutboxEvent, Setting


class NoLogModelAdmin(admin.ModelAdmin):
    """A ModelAdmin that never writes Django's change log (see the module docstring).

    Django calls these four methods after an add, a change or a deletion in the admin site;
    its own versions insert rows into django_admin_log. Django ignores what they return, so
    returning nothing is enough (the return type is Any only to match Django's signatures).
    """

    def log_addition(self, request: HttpRequest, obj: Model, message: Any) -> Any:
        return None

    def log_change(self, request: HttpRequest, obj: Model, message: Any) -> Any:
        return None

    def log_deletion(self, request: HttpRequest, obj: Model, object_repr: str) -> Any:
        return None

    def log_deletions(self, request: HttpRequest, queryset: QuerySet[Any] | list[Any]) -> Any:
        return None


class ReadOnlyModelAdmin(NoLogModelAdmin):
    """Rows can be listed and opened, never added, changed or deleted here."""

    def has_add_permission(self, request: HttpRequest) -> bool:
        return False

    def has_change_permission(self, request: HttpRequest, obj: object = None) -> bool:
        return False

    def has_delete_permission(self, request: HttpRequest, obj: object = None) -> bool:
        return False


@admin.register(OutboxEvent)
class OutboxEventAdmin(ReadOnlyModelAdmin):
    """TR-ARC-04, decision note 002: a failed event is shown to staff with its error.

    The payload is not shown, on the list or on the detail page: it holds the producing
    module's data (for example payment facts), and the system admin sees no payment or
    document content (docs/02 §3). Like JobAdmin, `fields` names what the detail page shows.
    """

    list_display = (
        "event_type",
        "event_version",
        "organization",
        "status",
        "attempts",
        "occurred_at",
        "dispatched_at",
        "last_error",
    )
    list_filter = ("status", "event_type")
    ordering = ("-occurred_at",)
    fields = (
        "event_type",
        "event_version",
        "organization",
        "status",
        "attempts",
        "last_error",
        "occurred_at",
        "next_attempt_at",
        "dispatched_at",
        "created_at",
        "updated_at",
        "request_id",
    )


@admin.register(Job)
class JobAdmin(ReadOnlyModelAdmin):
    """TR-ARC-05: a job retried twice and then failed is shown to staff with its error.

    The payload and the result are not shown: they hold the module's own data (for example
    the rows of an imported file); the starter reads the result with GET /jobs/{id}.
    """

    list_display = ("kind", "status", "attempts", "created_at", "finished_at", "error")
    list_filter = ("status", "kind")
    ordering = ("-created_at",)
    fields = (
        "kind",
        "status",
        "scheduled",
        "attempts",
        "run_after",
        "finished_at",
        "error",
        "created_by",
        "created_at",
        "request_id",
    )


@admin.register(Organization)
class OrganizationAdmin(ReadOnlyModelAdmin):
    """The system admin's own organisation (row-level security shows no other): its ID is
    the one to sign in with (decision note 005), and the demo clock's anchor (TR-ARC-06)."""

    list_display = ("name", "id", "time_zone", "demo_clock_start")
    fields = ("id", "name", "time_zone", "demo_clock_start", "demo_clock_started_at")


@admin.register(Setting)
class SettingAdmin(ReadOnlyModelAdmin):
    """Rules as data (TR-ARC-09): every revision of every key, with its source and approval.
    A revision is proposed and approved through core's approvals, not here."""

    list_display = ("key", "revision", "status", "value", "approved_at")
    list_filter = ("status", "key")
    ordering = ("key", "-revision")
    fields = ("key", "revision", "status", "value", "source", "approved_by", "approved_at")


# Shown instead of content a system admin may not read (docs/02 §3).
HIDDEN = "(not shown to the system administrator)"


@admin.register(AuditEvent)
class AuditEventAdmin(ReadOnlyModelAdmin):
    """The audit history as a system admin reads it (docs/02 §3 row 19, "no payment or
    document content"): who, when, what and on which record for every row; the changed
    values and the reason only where shows_content allows the LIMITED reading. The raw
    `changes` and `reason` columns are never on the page."""

    list_display = ("occurred_at", "action", "actor_type", "actor_id", "object_type", "object_id")
    list_filter = ("action", "object_type", "actor_type")
    ordering = ("-occurred_at",)
    fields = (
        "occurred_at",
        "action",
        "actor_type",
        "actor_id",
        "object_type",
        "object_id",
        "request_id",
        "changes_shown",
        "reason_shown",
    )
    readonly_fields = fields

    @admin.display(description="changes")
    def changes_shown(self, event: AuditEvent) -> object:
        return event.changes if shows_content(event, AuditReading.LIMITED) else HIDDEN

    @admin.display(description="reason")
    def reason_shown(self, event: AuditEvent) -> str:
        return event.reason if shows_content(event, AuditReading.LIMITED) else HIDDEN
