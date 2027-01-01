"""ParentConnect rows in the Django admin site (L-01 demo surface), read only.

Only a system admin opens the admin site (campus/accounts/admin_site.py), and row-level
security shows only their own organisation's rows (TR-DAT-07). The system admin holds no
"Guardian contacts" right (docs/02 §3), so no page shows a guardian's name, email address or
mobile number, or the address verified with a link; the pages show IDs, whether a link is
verified, and the consent history. Rows are written only by campus.comms.services, so the
pages allow no add, change or delete (ReadOnlyModelAdmin; decision note 004: no deletes).
"""

from django.contrib import admin
from django.db.models import QuerySet
from django.http import HttpRequest

from campus.comms.models import Guardian, GuardianConsent, GuardianLink
from campus.core.admin import ReadOnlyModelAdmin


@admin.register(Guardian)
class GuardianAdmin(ReadOnlyModelAdmin):
    # The account ID only (D-24: every guardian row names one), never a name or an address.
    list_display = ("id", "user_id", "created_at")
    ordering = ("-created_at",)
    fields = ("id", "organization", "user_id", "version", "created_at", "updated_at")


@admin.register(GuardianLink)
class GuardianLinkAdmin(ReadOnlyModelAdmin):
    list_display = ("id", "application_id", "student_id", "verified", "verified_at", "created_at")
    ordering = ("-created_at",)
    fields = (
        "id",
        "organization",
        "guardian",
        "application_id",
        "student_id",
        "verified",
        "verified_at",
        "verified_by",
        "paused_at",
        "version",
        "created_at",
        "updated_at",
    )
    readonly_fields = ("verified",)

    def get_queryset(self, request: HttpRequest) -> QuerySet[GuardianLink]:
        return super().get_queryset(request).select_related("guardian")

    @admin.display(boolean=True, description="Verified (REQ-COM-01)")
    def verified(self, obj: GuardianLink) -> bool:
        return obj.is_verified


@admin.register(GuardianConsent)
class GuardianConsentAdmin(ReadOnlyModelAdmin):
    """REQ-COM-02: the consent history of each link, in the order it was stored."""

    list_display = ("seq", "link", "topic", "granted", "given_by", "notice_version", "recorded_at")
    list_filter = ("topic", "granted", "given_by")
    ordering = ("-seq",)
    fields = (
        "seq",
        "organization",
        "link",
        "topic",
        "granted",
        "given_by",
        "notice_version",
        "recorded_at",
        "created_by",
        "created_at",
    )
