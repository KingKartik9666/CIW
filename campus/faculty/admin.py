"""Faculty master data in the Django admin site (L-01, REQ-GEN-11).

Only a system admin opens the admin site (campus/accounts/admin_site.py), and row-level
security shows only their own organisation's rows (TR-DAT-07). Courses and teachers can be
added and changed (lock L42); a teacher's account is checked through accounts (call 6a, lock
L71) and the status is shown read only (lock L67). Qualifications can only be added: they
wait for the head of department, who approves them through the API (D-27). Departments are
read only (lock L80). Every save goes through faculty's services, with its audit row.
Nothing is deleted (note 004).

Load exceptions are not registered: docs/02 §3 gives the system admin no access to "Teacher
assignments and load exceptions".
"""

import uuid
from typing import Any

from django import forms
from django.contrib import admin
from django.core.exceptions import ValidationError
from django.http import HttpRequest

from campus.core.admin import NoLogModelAdmin, ReadOnlyModelAdmin
from campus.core.tenancy import current_org_id
from campus.faculty import services
from campus.faculty.models import Course, Department, Teacher, TeacherQualification


def add_problems(form: forms.ModelForm, problems: list[dict[str, str]]) -> None:
    """Show each problem a faculty service would refuse as an error on its field."""
    for problem in problems:
        form.add_error(problem["name"], problem["problem"])


def signed_in(request: HttpRequest) -> tuple[uuid.UUID, uuid.UUID]:
    """The organisation and the system admin who saves."""
    organization_id = current_org_id()
    actor_id = request.user.pk
    if organization_id is None or not isinstance(actor_id, uuid.UUID):
        raise PermissionError("Not signed in.")
    return organization_id, actor_id


@admin.register(Department)
class DepartmentAdmin(ReadOnlyModelAdmin):
    list_display = ("name", "head_user_id")
    ordering = ("name",)
    fields = ("name", "head_user_id", "version", "created_at", "updated_at")


STALE_MESSAGE = (
    "Someone else changed this course after you opened the page. Reload it to see their change."
)
TEACHER_STALE_MESSAGE = (
    "Someone else changed this teacher after you opened the page. Reload it to see their change."
)


class CourseAdminForm(forms.ModelForm):
    # REQ-GEN-08, TR-DAT-05: the version of the course when the page was opened.
    seen_version = forms.IntegerField(widget=forms.HiddenInput, required=False)

    class Meta:
        model = Course
        fields = ["department", "name", "hours_per_week", "consecutive_hours", "room_type"]

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.fields["seen_version"].initial = self.instance.version

    def clean(self) -> dict[str, Any]:
        super().clean()
        adding = self.instance._state.adding
        if not adding and self.cleaned_data.get("seen_version") != self.instance.version:
            raise ValidationError(STALE_MESSAGE)
        data = self.cleaned_data
        if {"name", "hours_per_week", "consecutive_hours"} <= data.keys():
            course_id = None if adding else self.instance.pk
            add_problems(
                self,
                services.course_problems(
                    data["hours_per_week"], data["consecutive_hours"], data["name"], course_id
                ),
            )
        return self.cleaned_data


@admin.register(Course)
class CourseAdmin(NoLogModelAdmin):
    """REQ-GEN-11: the system admin enters and changes courses by form (L-01). Saves go
    through faculty's services, so the weekly-hours check, the optimistic lock and the audit
    row all apply; Django's own change log is not written (EC-09). Never deleted (note 004)."""

    form = CourseAdminForm
    list_display = ("name", "department", "hours_per_week", "consecutive_hours", "room_type")
    list_select_related = ("department",)
    ordering = ("name",)
    fields = (
        "department",
        "name",
        "hours_per_week",
        "consecutive_hours",
        "room_type",
        "seen_version",
    )

    def has_delete_permission(self, request: HttpRequest, obj: object = None) -> bool:
        return False

    def save_model(self, request: HttpRequest, obj: Course, form: Any, change: bool) -> None:
        organization_id, actor_id = signed_in(request)
        data = form.cleaned_data
        if not change:
            obj.pk = services.create_course(
                organization_id=organization_id,
                department_id=data["department"].id,
                name=data["name"],
                hours_per_week=data["hours_per_week"],
                consecutive_hours=data["consecutive_hours"],
                room_type=data["room_type"],
                actor_id=actor_id,
            )
            return
        changes = changed_values(form)
        if changes:
            services.update_course(
                course_id=obj.pk,
                seen_version=data["seen_version"],
                changes=changes,
                actor_id=actor_id,
            )


def changed_values(form: forms.ModelForm) -> dict[str, object]:
    """The changed fields of a change page, as a service takes them (a department by ID)."""
    data = form.cleaned_data
    return {
        ("department_id" if name == "department" else name): (
            data[name].id if name == "department" else data[name]
        )
        for name in form.changed_data
        if name != "seen_version"
    }


class TeacherAdminForm(forms.ModelForm):
    # REQ-GEN-08, TR-DAT-05: the version of the teacher when the page was opened.
    seen_version = forms.IntegerField(widget=forms.HiddenInput, required=False)

    class Meta:
        model = Teacher
        fields = ["department", "user_id", "name", "other_duties"]

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.fields["seen_version"].initial = self.instance.version

    def clean(self) -> dict[str, Any]:
        super().clean()
        adding = self.instance._state.adding
        if not adding and self.cleaned_data.get("seen_version") != self.instance.version:
            raise ValidationError(TEACHER_STALE_MESSAGE)
        data = self.cleaned_data
        if {"user_id", "other_duties"} <= data.keys():
            teacher_id = None if adding else self.instance.pk
            add_problems(
                self, services.teacher_problems(data["user_id"], data["other_duties"], teacher_id)
            )
        return self.cleaned_data


@admin.register(Teacher)
class TeacherAdmin(NoLogModelAdmin):
    """REQ-GEN-11, REQ-FAC-01: the system admin enters and changes teachers by form. The
    account is checked through accounts (lock L71); the status is set only by the seed and the
    import (lock L67), so it is read only here. REQ-FAC-09: no performance, ranking or
    feedback field exists. Never deleted (note 004)."""

    form = TeacherAdminForm
    list_display = ("name", "department", "status", "other_duties")
    list_filter = ("status",)
    list_select_related = ("department",)
    ordering = ("name",)
    fields = ("department", "user_id", "name", "other_duties", "status", "seen_version")
    readonly_fields = ("status",)

    def has_delete_permission(self, request: HttpRequest, obj: object = None) -> bool:
        return False

    def save_model(self, request: HttpRequest, obj: Teacher, form: Any, change: bool) -> None:
        organization_id, actor_id = signed_in(request)
        data = form.cleaned_data
        if not change:
            obj.pk = services.create_teacher(
                organization_id=organization_id,
                department_id=data["department"].id,
                user_id=data["user_id"],
                name=data["name"],
                other_duties=data["other_duties"],
                actor_id=actor_id,
            )
            return
        changes = changed_values(form)
        if changes:
            services.update_teacher(
                teacher_id=obj.pk,
                seen_version=data["seen_version"],
                changes=changes,
                actor_id=actor_id,
            )


class QualificationAdminForm(forms.ModelForm):
    class Meta:
        model = TeacherQualification
        fields = ["teacher", "course"]

    def clean(self) -> dict[str, Any]:
        super().clean()
        data = self.cleaned_data
        if {"teacher", "course"} <= data.keys():
            add_problems(
                self, services.qualification_problems(data["teacher"].id, data["course"].id)
            )
        return self.cleaned_data


@admin.register(TeacherQualification)
class TeacherQualificationAdmin(NoLogModelAdmin):
    """D-27, lock L42: the system admin adds a qualification, which waits for the head of
    department's approval (POST /teacher-qualifications/{id}/approve). Add only: a saved one
    cannot be changed or deleted here."""

    form = QualificationAdminForm
    list_display = ("teacher", "course", "approved_by")
    list_select_related = ("teacher", "course")
    ordering = ("teacher__name", "course__name")

    def get_fields(self, request: HttpRequest, obj: object = None) -> tuple[str, ...]:
        # The add page has no `approved_by`: a new qualification waits (D-27).
        return ("teacher", "course") if obj is None else ("teacher", "course", "approved_by")

    def has_change_permission(self, request: HttpRequest, obj: object = None) -> bool:
        return False

    def has_delete_permission(self, request: HttpRequest, obj: object = None) -> bool:
        return False

    def save_model(
        self, request: HttpRequest, obj: TeacherQualification, form: Any, change: bool
    ) -> None:
        organization_id, actor_id = signed_in(request)
        obj.pk = services.add_qualification(
            organization_id=organization_id,
            teacher_id=form.cleaned_data["teacher"].id,
            course_id=form.cleaned_data["course"].id,
            actor_id=actor_id,
        )
