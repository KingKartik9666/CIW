"""Admissions master data in the Django admin site (L-01 demo surface, owner decision D14).

The system admin enters programmes, intakes and sections by form (REQ-GEN-11; docs/02 §3,
"master data"). Only a system admin opens the admin site (campus/accounts/admin_site.py),
and row-level security shows only their own organisation's rows (TR-DAT-07).

Not registered, on purpose: applications, documents, eligibility results, offers, seat
holds, students and counters. The system admin has no right to applications or documents
(docs/02 §3), so their pages do not exist here; the admissions routes of the API serve them.

Every page here: NoLogModelAdmin (EC-09), delete off (decision note 004), an add goes
through the module's create service and a change through the optimistic lock (TR-DAT-05,
REQ-GEN-08); both write an audit row (REQ-GEN-05). The fields other records depend on (a
programme's code, an intake's programme, a section's intake) are fixed once saved.
"""

import uuid
from typing import Any

from django import forms
from django.contrib import admin
from django.core.exceptions import ValidationError
from django.db.models import Model
from django.http import HttpRequest

from campus.admissions import services
from campus.admissions.models import Intake, Programme, Section
from campus.core.admin import NoLogModelAdmin

STALE_MESSAGE = (
    "Someone else changed this record after you opened the page. Reload it to see their change."
)
DUPLICATE_MESSAGE = "A record with these values exists already."


class VersionForm(forms.ModelForm):
    """Carries the version of the record when the page was opened (REQ-GEN-08, TR-DAT-05),
    and refuses a repeat of the table's unique key with a message instead of a server error.

    `unique_fields` is the table's unique key without the organisation; row-level security
    already limits the query to this organisation's rows (TR-DAT-07).
    """

    version = forms.IntegerField(widget=forms.HiddenInput, required=False)
    unique_fields: tuple[str, ...] = ()

    def clean(self) -> dict[str, Any]:
        super().clean()
        adding = self.instance._state.adding
        if not adding and self.cleaned_data.get("version") != self.instance.version:
            raise ValidationError(STALE_MESSAGE)
        values = {}
        for name in self.unique_fields:
            if name in self.cleaned_data:
                values[name] = self.cleaned_data[name]
            elif name in self.fields:
                return self.cleaned_data  # that field shows its own error
            else:
                values[name] = getattr(self.instance, name)  # fixed once saved
        records = type(self.instance).objects.filter(**values)
        if not adding:
            records = records.exclude(pk=self.instance.pk)
        if records.exists():
            raise ValidationError(DUPLICATE_MESSAGE)
        return self.cleaned_data


class ProgrammeForm(VersionForm):
    unique_fields = ("code",)


class IntakeForm(VersionForm):
    unique_fields = ("programme", "label")


class SectionForm(VersionForm):
    unique_fields = ("intake", "name")


class MasterDataAdmin(NoLogModelAdmin):
    """Shared rules of the three pages. `editable` names the fields a change may write."""

    editable: tuple[str, ...] = ()
    fixed_once_saved: tuple[str, ...] = ()

    def has_delete_permission(self, request: HttpRequest, obj: Any = None) -> bool:
        return False  # decision note 004: nothing is deleted

    def get_readonly_fields(self, request: HttpRequest, obj: Any = None) -> tuple[str, ...]:
        return self.fixed_once_saved if obj is not None else ()

    def save_model(self, request: HttpRequest, obj: Any, form: Any, change: bool) -> None:
        user_id = request.user.pk
        if user_id is None:  # the admin site lets only signed-in system admins this far
            raise PermissionError("Not signed in.")
        if change:
            changes = {
                name: form.cleaned_data[name] for name in form.changed_data if name in self.editable
            }
            if changes:
                services.change_master_record(
                    user_id,
                    record=obj,
                    seen_version=form.cleaned_data["version"],
                    changes=changes,
                )
            return
        created = self.create(user_id, form.cleaned_data)
        obj.pk = created.pk  # the admin site redirects to the saved record

    def create(self, user_id: uuid.UUID, data: dict[str, Any]) -> Model:
        raise NotImplementedError


@admin.register(Programme)
class ProgrammeAdmin(MasterDataAdmin):
    form = ProgrammeForm
    fields = ("code", "name", "document_checklist", "department", "version")
    editable = ("name", "document_checklist", "department")  # department: a label (D-53)
    fixed_once_saved = ("code",)  # the eligibility setting's key carries the code
    list_display = ("code", "name", "document_checklist", "department")
    ordering = ("code",)

    def create(self, user_id: uuid.UUID, data: dict[str, Any]) -> Model:
        return services.create_programme(
            user_id,
            code=data["code"],
            name=data["name"],
            document_checklist=data["document_checklist"],
            department=data["department"],
        )


@admin.register(Intake)
class IntakeAdmin(MasterDataAdmin):
    form = IntakeForm
    fields = ("programme", "label", "year", "is_open", "version")
    editable = ("label", "year", "is_open")
    fixed_once_saved = ("programme",)
    list_display = ("programme", "label", "year", "is_open")
    list_filter = ("is_open",)
    ordering = ("programme__code", "label")

    def create(self, user_id: uuid.UUID, data: dict[str, Any]) -> Model:
        return services.create_intake(
            user_id,
            programme=data["programme"],
            label=data["label"],
            year=data["year"],
            is_open=data["is_open"],
        )


@admin.register(Section)
class SectionAdmin(MasterDataAdmin):
    """A section's size comes from enrolment (REQ-GEN-11); only its capacity is entered."""

    form = SectionForm
    fields = ("intake", "name", "capacity", "version")
    editable = ("name", "capacity")
    fixed_once_saved = ("intake",)
    list_display = ("intake", "name", "capacity")
    ordering = ("intake__programme__code", "intake__label", "name")

    def create(self, user_id: uuid.UUID, data: dict[str, Any]) -> Model:
        return services.create_section(
            user_id, intake=data["intake"], name=data["name"], capacity=data["capacity"]
        )
