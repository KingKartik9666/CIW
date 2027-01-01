"""TimeTable in the Django admin site (L-01 demo surface; only the system admin opens it).

- Rooms and slots are master data (REQ-GEN-11, docs/02 §3 row "Users, roles, master data
  import"): the system admin adds them here, through the services, so the REQ-GEN-11 checks and
  the audit row run (REQ-GEN-05). A room can be changed, with the optimistic lock (REQ-GEN-08).
- Teachers' unavailable times and preferences (D18, lock L42, L55(n)) are added and changed
  here, through the services: the teacher is chosen from faculty's teachers (call 8c, lock
  L69); teacher and slot are read only once saved, because the change services take neither.
- Timetable versions and meetings are shown read only: drafts change only through the API
  services and their status path (REQ-GEN-06, REQ-TT-08).
- Nothing is deleted here (decision note 004). Every class subclasses NoLogModelAdmin, so
  Django's own change log is never written (EC-09). Row-level security shows only the admin's
  own organisation (TR-DAT-07). Timetable rows hold no payment or document content (docs/02 §3).
"""

import uuid
from typing import Any

from django import forms
from django.contrib import admin
from django.core.exceptions import ValidationError
from django.http import HttpRequest

from campus.accounts.permissions import signed_in_user
from campus.core.admin import NoLogModelAdmin, ReadOnlyModelAdmin
from campus.faculty import selectors as faculty_selectors
from campus.timetable import services
from campus.timetable.models import (
    Meeting,
    Room,
    Slot,
    TeacherPreference,
    TeacherUnavailableTime,
    TimetableVersion,
)

STALE_MESSAGE = "Someone else changed this room after you opened the page. Reload it."
STALE_ROW_MESSAGE = "Someone else changed this row after you opened the page. Reload it."
ROOM_FIELDS = ["name", "room_type", "capacity", "equipment"]


def _form_errors(fields: list[dict[str, str]]) -> ValidationError:
    return ValidationError({field["name"]: field["problem"] for field in fields})


class RoomAdminForm(forms.ModelForm):
    # REQ-GEN-08, TR-DAT-05: the version of the room when the page was opened.
    version = forms.IntegerField(widget=forms.HiddenInput, required=False)

    class Meta:
        model = Room
        fields = [*ROOM_FIELDS, "version"]

    def clean(self) -> dict[str, Any]:
        data = super().clean() or {}
        if self.instance._state.adding is False and data.get("version") != self.instance.version:
            raise ValidationError(STALE_MESSAGE)
        if self.errors:
            return data
        problems = services.room_problems(
            name=data["name"],
            room_type=data["room_type"],
            capacity=data["capacity"],
            room_id=None if self.instance._state.adding else self.instance.pk,
        )
        if problems:
            raise _form_errors(problems)
        return data


@admin.register(Room)
class RoomAdmin(NoLogModelAdmin):
    form = RoomAdminForm
    fields = [*ROOM_FIELDS, "version"]
    list_display = ("name", "room_type", "capacity", "equipment")
    search_fields = ["name"]
    ordering = ["name"]

    def has_delete_permission(self, request: HttpRequest, obj: Any = None) -> bool:
        return False

    def save_model(self, request: HttpRequest, obj: Room, form: Any, change: bool) -> None:
        """Through the services: the REQ-GEN-11 checks, the optimistic lock and the audit row."""
        actor = signed_in_user(request)
        data = form.cleaned_data
        if change:
            changes = {name: data[name] for name in form.changed_data if name in ROOM_FIELDS}
            if changes:
                services.change_room(
                    obj.pk, seen_version=data["version"], changes=changes, user_id=actor.id
                )
        else:
            services.create_room(
                organization_id=actor.organization_id,
                user_id=actor.id,
                room_id=obj.pk,
                **{name: data[name] for name in ROOM_FIELDS},
            )


class SlotAdminForm(forms.ModelForm):
    class Meta:
        model = Slot
        fields = ["day", "period", "starts_at", "ends_at"]
        help_texts = {"day": "0 is Monday.", "period": "0 is the first slot of the day."}

    def clean(self) -> dict[str, Any]:
        data = super().clean() or {}
        if self.errors:
            return data
        problems = services.slot_problems(
            day=data["day"],
            period=data["period"],
            starts_at=data["starts_at"],
            ends_at=data["ends_at"],
        )
        if problems:
            raise _form_errors(problems)
        return data


@admin.register(Slot)
class SlotAdmin(NoLogModelAdmin):
    """Slots are added, never changed or deleted here: meetings point at them."""

    form = SlotAdminForm
    list_display = ["__str__", "day", "period", "starts_at", "ends_at"]
    ordering = ["day", "period"]

    def has_change_permission(self, request: HttpRequest, obj: Any = None) -> bool:
        return False

    def has_delete_permission(self, request: HttpRequest, obj: Any = None) -> bool:
        return False

    def save_model(self, request: HttpRequest, obj: Slot, form: Any, change: bool) -> None:
        actor = signed_in_user(request)
        data = form.cleaned_data
        services.create_slot(
            organization_id=actor.organization_id,
            user_id=actor.id,
            slot_id=obj.pk,
            day=data["day"],
            period=data["period"],
            starts_at=data["starts_at"],
            ends_at=data["ends_at"],
        )


@admin.register(TimetableVersion)
class TimetableVersionAdmin(ReadOnlyModelAdmin):
    list_display = ["term", "number", "status", "published_at", "created_at"]
    list_filter = ["status", "term"]
    ordering = ["term", "number"]
    fields = [
        "term",
        "number",
        "status",
        "published_at",
        "registrar_note",
        "version",
        "created_at",
        "updated_at",
    ]


@admin.register(Meeting)
class MeetingAdmin(ReadOnlyModelAdmin):
    list_display = ["timetable", "slot", "hours", "room", "section_id", "lab_group", "teacher_id"]
    list_filter = ["timetable"]
    list_select_related = ["timetable", "slot", "room"]
    fields = [
        "timetable",
        "slot",
        "hours",
        "room",
        "section_id",
        "lab_group",
        "course_id",
        "teacher_id",
        "locked",
    ]


class TeacherTimeAdminForm(forms.ModelForm):
    """D18: the page's form for a teacher's unavailable time or preference. The teacher is one
    of faculty's teachers (call 8c, lock L69), and the hidden version is the row's when the page
    was opened (REQ-GEN-08)."""

    version = forms.IntegerField(widget=forms.HiddenInput, required=False)

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        if "teacher_id" in self.fields:  # the add page; the change page shows it read only
            choices = [(str(t.teacher_id), t.name) for t in faculty_selectors.teachers()]
            self.fields["teacher_id"] = forms.TypedChoiceField(
                label="Teacher", choices=choices, coerce=uuid.UUID
            )

    def problems(self, data: dict[str, Any]) -> list[dict[str, str]]:
        """The services' refusals for this page's own field."""
        raise NotImplementedError

    def clean(self) -> dict[str, Any]:
        data = super().clean() or {}
        adding = self.instance._state.adding
        if not adding and data.get("version") != self.instance.version:
            raise ValidationError(STALE_ROW_MESSAGE)
        if self.errors:
            return data
        problems = self.problems(data)
        if adding:
            problems += services.new_teacher_time_fields(
                self._meta.model, teacher_id=data["teacher_id"], slot_id=data["slot"].id
            )
        if problems:
            raise _form_errors(problems)
        return data


class UnavailableTimeAdminForm(TeacherTimeAdminForm):
    class Meta:
        model = TeacherUnavailableTime
        fields = ["teacher_id", "slot", "reason_category", "version"]

    def problems(self, data: dict[str, Any]) -> list[dict[str, str]]:
        return services.category_fields(data["reason_category"])


class PreferenceAdminForm(TeacherTimeAdminForm):
    class Meta:
        model = TeacherPreference
        fields = ["teacher_id", "slot", "weight", "version"]

    def problems(self, data: dict[str, Any]) -> list[dict[str, str]]:
        return services.weight_fields(data["weight"])


class TeacherTimeAdmin(NoLogModelAdmin):
    """D18, lock L42: added and changed, never deleted; saved through the services."""

    list_display = ["teacher_id", "slot"]
    list_select_related = ["slot"]
    ordering = ["slot__day", "slot__period", "teacher_id"]

    def get_readonly_fields(self, request: HttpRequest, obj: Any = None) -> list[str]:
        return [] if obj is None else ["teacher_id", "slot"]

    def has_delete_permission(self, request: HttpRequest, obj: Any = None) -> bool:
        return False


@admin.register(TeacherUnavailableTime)
class UnavailableTimeAdmin(TeacherTimeAdmin):
    form = UnavailableTimeAdminForm
    fields = ["teacher_id", "slot", "reason_category", "version"]
    list_display = [*TeacherTimeAdmin.list_display, "reason_category"]

    def save_model(
        self, request: HttpRequest, obj: TeacherUnavailableTime, form: Any, change: bool
    ) -> None:
        actor = signed_in_user(request)
        data = form.cleaned_data
        if not change:
            services.add_unavailable_time(
                organization_id=actor.organization_id,
                user_id=actor.id,
                teacher_id=data["teacher_id"],
                slot_id=data["slot"].id,
                reason_category=data["reason_category"],
                row_id=obj.pk,
            )
        elif "reason_category" in form.changed_data:
            services.change_unavailable_time(
                obj.pk,
                seen_version=data["version"],
                reason_category=data["reason_category"],
                user_id=actor.id,
            )


@admin.register(TeacherPreference)
class PreferenceAdmin(TeacherTimeAdmin):
    form = PreferenceAdminForm
    fields = ["teacher_id", "slot", "weight", "version"]
    list_display = [*TeacherTimeAdmin.list_display, "weight"]

    def save_model(
        self, request: HttpRequest, obj: TeacherPreference, form: Any, change: bool
    ) -> None:
        actor = signed_in_user(request)
        data = form.cleaned_data
        if not change:
            services.add_preference(
                organization_id=actor.organization_id,
                user_id=actor.id,
                teacher_id=data["teacher_id"],
                slot_id=data["slot"].id,
                weight=data["weight"],
                row_id=obj.pk,
            )
        elif "weight" in form.changed_data:
            services.change_preference(
                obj.pk, seen_version=data["version"], weight=data["weight"], user_id=actor.id
            )
