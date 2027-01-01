"""app_user in the Django admin site (docs/03 §5.2 note "Users"; TR-SEC-01, TR-SEC-09).

Users are added through POST /admin/users (password rules, audit) and never deleted (they
are disabled; the application role has no DELETE right on app_user). Here a system admin
changes the name, roles, status and access end date (REQ-GEN-15) of a user of their own
organisation: row-level security shows no other organisation's users (TR-DAT-07). Each
change is saved with the optimistic lock (TR-DAT-05, REQ-GEN-08) and audited.
Who may open the admin site at all: campus/accounts/admin_site.py.
"""

from typing import Any

from django import forms
from django.contrib import admin
from django.contrib.auth.models import Group
from django.core.exceptions import ValidationError
from django.http import HttpRequest

from campus.accounts.models import Role, User
from campus.core.admin import NoLogModelAdmin
from campus.core.audit import record_audit
from campus.core.locking import save_with_version
from campus.core.models import ActorType

# Groups are not used: a user's roles are the `roles` array of app_user (docs/02 §3).
admin.site.unregister(Group)

EDITABLE_FIELDS = ["full_name", "roles", "status", "valid_until"]
STALE_MESSAGE = (
    "Someone else changed this user after you opened the page. Reload it to see their change."
)


class UserAdminForm(forms.ModelForm):
    # REQ-GEN-03: one or more roles of docs/02 §3, as tick boxes.
    roles = forms.MultipleChoiceField(choices=Role.choices, widget=forms.CheckboxSelectMultiple)
    # REQ-GEN-08, TR-DAT-05: the version of the user when the page was opened.
    version = forms.IntegerField(widget=forms.HiddenInput)

    class Meta:
        model = User
        fields = [*EDITABLE_FIELDS, "version"]

    def clean(self) -> dict[str, Any]:
        super().clean()
        if self.cleaned_data.get("version") != self.instance.version:
            raise ValidationError(STALE_MESSAGE)
        return self.cleaned_data


@admin.register(User)
class UserAdmin(NoLogModelAdmin):
    """NoLogModelAdmin: Django's own change log is not written (EC-09); save_model writes the
    project's audit row instead."""

    form = UserAdminForm
    fields = ["email", *EDITABLE_FIELDS, "version"]
    list_display = ["email", "full_name", "roles", "status", "valid_until"]
    list_filter = ["status"]
    search_fields = ["email", "full_name"]
    ordering = ["email"]

    def lookup_allowed(self, lookup: str, value: str, request: HttpRequest) -> bool:
        # Security re-scan F5 (TR-SEC-01): a filter on the password column would let the list
        # answer questions about the stored hash. Refused like Django's own auth UserAdmin
        # (the change list answers 400). Django's change list always passes `request`.
        if lookup.startswith("password"):
            return False
        return super().lookup_allowed(lookup, value, request)

    def has_add_permission(self, request: HttpRequest) -> bool:
        return False  # POST /admin/users adds users

    def has_delete_permission(self, request: HttpRequest, obj: Any = None) -> bool:
        return False  # users are disabled, never deleted

    def get_readonly_fields(self, request: HttpRequest, obj: Any = None) -> list[str]:
        # docs/02 §3: the system admin manages users and roles "(not own role)".
        if obj is not None and obj.pk == request.user.pk:
            return ["email", "roles"]
        return ["email"]

    def save_model(self, request: HttpRequest, obj: User, form: Any, change: bool) -> None:
        """Save only the changed fields, if nobody saved since the page was opened (TR-DAT-05),
        and write the audit row with the old and new values (TR-SEC-01, TR-SEC-09)."""
        actor = request.user
        if not isinstance(actor, User):  # the admin site lets only signed-in users this far
            raise PermissionError("Not signed in.")
        changes = {
            name: form.cleaned_data[name] for name in form.changed_data if name in EDITABLE_FIELDS
        }
        if not changes:
            return
        saved = save_with_version(
            User,
            pk=obj.pk,
            seen_version=form.cleaned_data["version"],
            changes=changes,
            user_id=actor.id,
        )
        record_audit(
            actor_type=ActorType.PERSON,
            organization_id=obj.organization_id,
            actor_id=actor.id,
            action="user_changed",
            object_type="app_user",
            object_id=obj.pk,
            changes=saved.changes,
        )
