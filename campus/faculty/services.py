"""Faculty commands (TR-ARC-02). Each writes its audit row in the same transaction as the
change (REQ-GEN-05). Results are IDs or frozen dataclasses, never model instances.

A department's head user ID is trusted: departments are seeded only (lock L80). A teacher's
account is checked through accounts (call 6a, lock L71), because the system admin types it
in the admin site or the teachers CSV (decision note 004). The section of a course
requirement or of an assignment is checked through admissions (call 7, gates addendum 15 F1).
"""

import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime

from django.db import IntegrityError, transaction
from django.db.models import F, Sum
from django.utils import timezone

from campus.accounts import selectors as accounts
from campus.admissions import selectors as admissions
from campus.core import clock
from campus.core.audit import AuditAction, record_audit
from campus.core.errors import ApiError, get_or_404
from campus.core.imports import RowProblem
from campus.core.locking import save_with_version
from campus.core.models import ActorType, Job
from campus.core.outbox import emit
from campus.core.settings_rows import propose_setting
from campus.core.tenancy import system_user_id
from campus.core.transitions import change_status, check_transition
from campus.faculty import domain, selectors
from campus.faculty.events import AllocationApproved
from campus.faculty.models import (
    AssignmentStatus,
    Course,
    CourseRequirement,
    Department,
    LoadErrorReport,
    LoadException,
    LoadExceptionStatus,
    Teacher,
    TeacherQualification,
    TeacherStatus,
    TeachingAssignment,
)
from campus.faculty.selectors import WEEKLY_LIMIT_SETTING


def _audit_created(
    organization_id: uuid.UUID,
    actor_id: uuid.UUID,
    object_type: str,
    object_id: uuid.UUID,
    values: dict[str, object],
) -> None:
    """REQ-GEN-05: one audit row for a new record, with each value as [None, new]."""
    record_audit(
        organization_id=organization_id,
        actor_type=ActorType.PERSON,
        actor_id=actor_id,
        action=f"{object_type}_created",
        object_type=object_type,
        object_id=object_id,
        changes={name: [None, value] for name, value in values.items()},
    )


def create_department(
    *, organization_id: uuid.UUID, name: str, head_user_id: uuid.UUID, actor_id: uuid.UUID
) -> uuid.UUID:
    """REQ-GEN-11: a department and its head (docs/03 §3.2, note 004)."""
    with transaction.atomic():
        department = Department.objects.create(
            organization_id=organization_id,
            name=name,
            head_user_id=head_user_id,
            created_by=actor_id,
            updated_by=actor_id,
        )
        _audit_created(
            organization_id,
            actor_id,
            "department",
            department.id,
            {"name": name, "head_user_id": str(head_user_id)},
        )
    return department.id


def course_problems(
    hours_per_week: int, consecutive_hours: int, name: str, course_id: uuid.UUID | None = None
) -> list[dict[str, str]]:
    """REQ-GEN-11 and lock L55(j): weekly hours above 0 and a whole number of meetings; lock
    L76: a name no other course of the organisation has. Fields for a 400 or a form error."""
    if domain.course_hours_problems(hours_per_week):
        return [{"name": "hours_per_week", "problem": "must_be_above_0"}]
    problems = []
    if domain.consecutive_hours_problems(hours_per_week, consecutive_hours):
        problems.append(
            {"name": "consecutive_hours", "problem": "weekly hours must be a whole multiple"}
        )
    others = Course.objects.filter(name=name)
    if course_id is not None:
        others = others.exclude(id=course_id)
    if others.exists():
        problems.append({"name": "name", "problem": "another course has this name"})
    return problems


def create_course(
    *,
    organization_id: uuid.UUID,
    department_id: uuid.UUID,
    name: str,
    hours_per_week: int,
    room_type: str,
    actor_id: uuid.UUID,
    consecutive_hours: int = 1,
) -> uuid.UUID:
    """REQ-GEN-11: a course with weekly hours above 0, made of meetings of
    `consecutive_hours` (lock L55(j)), a room type and a name unique in the organisation
    (lock L76). 400 MALFORMED_REQUEST naming the field otherwise."""
    problems = course_problems(hours_per_week, consecutive_hours, name)
    if problems:
        raise ApiError("MALFORMED_REQUEST", "The course is not valid.", fields=problems)
    with transaction.atomic():
        department = get_or_404(Department.objects, id=department_id)
        course = Course.objects.create(
            organization_id=organization_id,
            department=department,
            name=name,
            hours_per_week=hours_per_week,
            consecutive_hours=consecutive_hours,
            room_type=room_type,
            created_by=actor_id,
            updated_by=actor_id,
        )
        _audit_created(
            organization_id,
            actor_id,
            "course",
            course.id,
            {
                "department_id": str(department.id),
                "name": name,
                "hours_per_week": hours_per_week,
                "consecutive_hours": consecutive_hours,
                "room_type": room_type,
            },
        )
    return course.id


COURSE_FIELDS = ("department_id", "name", "hours_per_week", "consecutive_hours", "room_type")


def _plain(value: object) -> object:
    """A value the audit row can store as JSON: IDs as text."""
    return str(value) if isinstance(value, uuid.UUID) else value


def update_course(
    *,
    course_id: uuid.UUID,
    seen_version: int,
    changes: dict[str, object],
    actor_id: uuid.UUID,
) -> int:
    """REQ-GEN-11: change a course's fields (COURSE_FIELDS) if nobody saved it since it was
    loaded (REQ-GEN-08, TR-DAT-05; 409 VERSION_CHANGED otherwise), with an audit row of the
    old and new values (REQ-GEN-05). Returns the new version."""
    with transaction.atomic():
        course = get_or_404(Course.objects, id=course_id)
        after = {name: changes.get(name, getattr(course, name)) for name in COURSE_FIELDS}
        problems = course_problems(
            int(str(after["hours_per_week"])),
            int(str(after["consecutive_hours"])),
            str(after["name"]),
            course.id,
        )
        if problems:
            raise ApiError("MALFORMED_REQUEST", "The course is not valid.", fields=problems)
        if "department_id" in changes:
            get_or_404(Department.objects, id=changes["department_id"])
        saved = save_with_version(
            Course, pk=course.id, seen_version=seen_version, changes=changes, user_id=actor_id
        )
        record_audit(
            organization_id=course.organization_id,
            actor_type=ActorType.PERSON,
            actor_id=actor_id,
            action="course_changed",
            object_type="course",
            object_id=course.id,
            changes={
                name: [_plain(old), _plain(new)] for name, (old, new) in saved.changes.items()
            },
        )
    return saved.version


def create_teacher(
    *,
    organization_id: uuid.UUID,
    department_id: uuid.UUID,
    user_id: uuid.UUID,
    name: str,
    actor_id: uuid.UUID,
    other_duties: int = 0,
    status: str = TeacherStatus.ACTIVE,
) -> uuid.UUID:
    """REQ-FAC-01: a teacher with other duties from 0 to 20 hours and an account with the
    teacher role (teacher_problems; 400 MALFORMED_REQUEST naming the field otherwise). The
    status is active unless the import says otherwise (lock L67)."""
    problems = teacher_problems(user_id, other_duties)
    if problems:
        raise ApiError("MALFORMED_REQUEST", "The teacher is not valid.", fields=problems)
    with transaction.atomic():
        department = get_or_404(Department.objects, id=department_id)
        teacher = Teacher.objects.create(
            organization_id=organization_id,
            department=department,
            user_id=user_id,
            name=name,
            other_duties=other_duties,
            status=status,
            created_by=actor_id,
            updated_by=actor_id,
        )
        _audit_created(
            organization_id,
            actor_id,
            "teacher",
            teacher.id,
            {
                "department_id": str(department.id),
                "user_id": str(user_id),
                "name": name,
                "other_duties": other_duties,
                "status": teacher.status,
            },
        )
    return teacher.id


def teacher_problems(
    user_id: uuid.UUID, other_duties: int, teacher_id: uuid.UUID | None = None
) -> list[dict[str, str]]:
    """REQ-FAC-01: other duties from 0 to 20 hours. Locks L71 (call 6a) and L77: the account
    exists in this organisation, holds the teacher role and has no other teacher record.
    Fields for a 400, a form error or an import row error; empty when all is right."""
    if not domain.OTHER_DUTIES_MIN <= other_duties <= domain.OTHER_DUTIES_MAX:
        return [{"name": "other_duties", "problem": "out_of_range"}]
    roles = accounts.user_roles(user_id)
    if roles is None or "teacher" not in roles:
        return [{"name": "user_id", "problem": "must be an account with the teacher role"}]
    others = Teacher.objects.filter(user_id=user_id)
    if teacher_id is not None:
        others = others.exclude(id=teacher_id)
    if others.exists():
        return [{"name": "user_id", "problem": "this account already has a teacher record"}]
    return []


TEACHER_FIELDS = ("department_id", "user_id", "name", "other_duties")


def update_teacher(
    *,
    teacher_id: uuid.UUID,
    seen_version: int,
    changes: dict[str, object],
    actor_id: uuid.UUID,
) -> int:
    """REQ-GEN-11: change a teacher's fields (TEACHER_FIELDS; the status is set only by the
    seed and the import, lock L67) if nobody saved it since it was loaded (REQ-GEN-08; 409
    VERSION_CHANGED otherwise), with an audit row of the old and new values (REQ-GEN-07).
    400 naming the field as in teacher_problems. Returns the new version."""
    with transaction.atomic():
        teacher = get_or_404(Teacher.objects, id=teacher_id)
        after = {name: changes.get(name, getattr(teacher, name)) for name in TEACHER_FIELDS}
        problems = teacher_problems(
            uuid.UUID(str(after["user_id"])), int(str(after["other_duties"])), teacher.id
        )
        if problems:
            raise ApiError("MALFORMED_REQUEST", "The teacher is not valid.", fields=problems)
        if "department_id" in changes:
            get_or_404(Department.objects, id=changes["department_id"])
        saved = save_with_version(
            Teacher, pk=teacher.id, seen_version=seen_version, changes=changes, user_id=actor_id
        )
        record_audit(
            organization_id=teacher.organization_id,
            actor_type=ActorType.PERSON,
            actor_id=actor_id,
            action="teacher_changed",
            object_type="teacher",
            object_id=teacher.id,
            changes={
                name: [_plain(old), _plain(new)] for name, (old, new) in saved.changes.items()
            },
        )
    return saved.version


def propose_weekly_limit(
    *, organization_id: uuid.UUID, hours: int, source: str, user_id: uuid.UUID
) -> uuid.UUID:
    """TR-ARC-09, REQ-FAC-01: propose the weekly teaching limit (1 to 40 hours, 400 naming
    `weekly_limit` otherwise) as a settings row. It is used once the registrar approves it
    through POST /approvals/{id}/decision (REQ-GEN-04: policies). Returns the approval ID."""
    if domain.hour_problems(hours, domain.OTHER_DUTIES_MIN):
        raise ApiError(
            "MALFORMED_REQUEST",
            "The weekly limit must be from 1 to 40 hours.",
            fields=[{"name": "weekly_limit", "problem": "out_of_range"}],
        )
    _setting, approval = propose_setting(
        organization_id=organization_id,
        key=WEEKLY_LIMIT_SETTING,
        value=hours,
        source=source,
        user_id=user_id,
    )
    return approval.id


@dataclass(frozen=True)
class LoadExceptionRecord:
    """A recorded load exception (REQ-FAC-03)."""

    id: uuid.UUID
    teacher_id: uuid.UUID
    reason: str
    end_date: date
    approved_by: uuid.UUID
    version: int
    created_at: datetime


def record_load_exception(
    *,
    organization_id: uuid.UUID,
    actor_id: uuid.UUID,
    teacher_id: uuid.UUID,
    reason: str,
    end_date: date,
) -> LoadExceptionRecord:
    """REQ-FAC-03, REQ-GEN-04: the head of department records an approved load exception in
    one step, with a reason, an end date and an audit row; core's approvals route is not
    used (note 001). The caller has checked that the teacher is in the head's own
    department (REQ-FAC-08, TR-SEC-04).

    Refusals: 404 for a teacher that does not exist or belongs to another organisation
    (TR-API-07); 422 REASON_REQUIRED for a blank reason. Neither writes anything.
    """
    teacher = get_or_404(Teacher.objects, id=teacher_id)
    reason = reason.strip()
    if not reason:
        raise ApiError(
            "REASON_REQUIRED",
            "A load exception needs a reason.",
            fields=[{"name": "reason", "problem": "required"}],
        )
    with transaction.atomic():
        row = LoadException.objects.create(
            organization_id=organization_id,
            teacher=teacher,
            reason=reason,
            end_date=end_date,
            approved_by=actor_id,
            created_by=actor_id,
            updated_by=actor_id,
        )
        record_audit(
            organization_id=organization_id,
            actor_type=ActorType.PERSON,
            actor_id=actor_id,
            action="load_exception_approved",
            object_type="load_exception",
            object_id=row.id,
            changes={
                "teacher_id": [None, str(teacher.id)],
                "reason": [None, reason],
                "end_date": [None, end_date.isoformat()],
            },
        )
    return LoadExceptionRecord(
        id=row.id,
        teacher_id=teacher.id,
        reason=row.reason,
        end_date=row.end_date,
        approved_by=row.approved_by,
        version=row.version,
        created_at=row.created_at,
    )


# --- Qualifications (REQ-FAC-01, D-27, lock L56(j)) ------------------------------------------


@dataclass(frozen=True)
class QualificationRecord:
    """A teacher qualification; `approved_by` is empty while it waits (D-27)."""

    id: uuid.UUID
    teacher_id: uuid.UUID
    course_id: uuid.UUID
    approved_by: uuid.UUID | None
    version: int

    @property
    def status(self) -> str:
        return domain.qualification_status(self.approved_by)


def qualification_problems(teacher_id: uuid.UUID, course_id: uuid.UUID) -> list[dict[str, str]]:
    """A teacher has each qualification once (docs/03 §3.2). Fields for a 400 or a form error."""
    if TeacherQualification.objects.filter(teacher_id=teacher_id, course_id=course_id).exists():
        return [{"name": "course", "problem": "already added for this teacher"}]
    return []


def add_qualification(
    *,
    organization_id: uuid.UUID,
    teacher_id: uuid.UUID,
    course_id: uuid.UUID,
    actor_id: uuid.UUID,
) -> uuid.UUID:
    """D-27: the system admin adds a qualification, which waits for the head of department.
    400 naming `course` when the teacher already has it; 404 for a teacher or course that is
    missing or of another organisation (TR-API-07)."""
    with transaction.atomic():
        teacher = get_or_404(Teacher.objects, id=teacher_id)
        course = get_or_404(Course.objects, id=course_id)
        problems = qualification_problems(teacher.id, course.id)
        if problems:
            raise ApiError(
                "MALFORMED_REQUEST", "The teacher already has this qualification.", fields=problems
            )
        row = TeacherQualification.objects.create(
            organization_id=organization_id,
            teacher=teacher,
            course=course,
            created_by=actor_id,
            updated_by=actor_id,
        )
        record_audit(
            organization_id=organization_id,
            actor_type=ActorType.PERSON,
            actor_id=actor_id,
            action="teacher_qualification_added",
            object_type="teacher_qualification",
            object_id=row.id,
            changes={
                "teacher_id": [None, str(teacher.id)],
                "course_id": [None, str(course.id)],
                "status": [None, domain.qualification_status(None)],
            },
        )
    return row.id


def approve_qualification(
    *, qualification_id: uuid.UUID, actor_id: uuid.UUID, seen_version: int | None = None
) -> QualificationRecord:
    """D-27: `waiting` → `approved`, faculty's transition function for qualifications
    (REQ-GEN-06). The status is read from `approved_by` (lock L56(j)), and the update is a
    compare-and-set on it and the version (TR-CON-04). 409 INVALID_TRANSITION when already
    approved; 409 VERSION_CHANGED for a stale If-Match (TR-API-03). The caller has checked
    the head's own department (REQ-FAC-08)."""
    with transaction.atomic():
        row = get_or_404(TeacherQualification.objects, id=qualification_id)
        current = {"status": domain.qualification_status(row.approved_by), "version": row.version}
        check_transition(domain.QUALIFICATION_TRANSITIONS, current, "approved", seen_version)
        updated = TeacherQualification.objects.filter(
            id=row.id, approved_by__isnull=True, version=row.version
        ).update(
            approved_by=actor_id,
            version=F("version") + 1,
            updated_by=actor_id,
            updated_at=timezone.now(),
        )
        if updated == 0:  # another approval saved first (TR-CON-04)
            raise ApiError("INVALID_TRANSITION", "The qualification is already approved.")
        record_audit(
            organization_id=row.organization_id,
            actor_type=ActorType.PERSON,
            actor_id=actor_id,
            action="teacher_qualification_approved",
            object_type="teacher_qualification",
            object_id=row.id,
            changes={"status": ["waiting", "approved"], "approved_by": [None, str(actor_id)]},
        )
    return QualificationRecord(
        id=row.id,
        teacher_id=row.teacher_id,
        course_id=row.course_id,
        approved_by=actor_id,
        version=row.version + 1,
    )


# --- Course requirements and teaching assignments (REQ-FAC-03, -05, -07, -11; TR-CON-05) ---


def create_course_requirement(
    *,
    organization_id: uuid.UUID,
    term: str,
    course_id: uuid.UUID,
    section_id: uuid.UUID,
    actor_id: uuid.UUID,
) -> uuid.UUID:
    """Note 001, docs/03 §3.2: a course a section must be taught in a term (the seed calls
    this). 404 for a course that is missing or of another organisation, and for a section
    admissions does not know in this organisation (call 7, gates addendum 15 F1; TR-API-07,
    REQ-GEN-02). Faculty stores the section's plain UUID (note 004)."""
    with transaction.atomic():
        course = get_or_404(Course.objects, id=course_id)
        if admissions.section(section_id) is None:
            raise ApiError("NOT_FOUND", "Not found.")
        row = CourseRequirement.objects.create(
            organization_id=organization_id,
            term=term,
            course=course,
            section_id=section_id,
            created_by=actor_id,
            updated_by=actor_id,
        )
        _audit_created(
            organization_id,
            actor_id,
            "course_requirement",
            row.id,
            {"term": term, "course_id": str(course.id), "section_id": str(section_id)},
        )
    return row.id


@dataclass(frozen=True)
class AssignmentRecord:
    """A recorded teaching assignment (lock L36 key; docs/02 §7.1 status)."""

    id: uuid.UUID
    term: str
    course_id: uuid.UUID
    section_id: uuid.UUID
    group_label: str
    teacher_id: uuid.UUID
    hours: int
    status: str
    approved_by: uuid.UUID
    version: int
    created_at: datetime


def exception_active_now(teacher: Teacher) -> bool:
    """REQ-FAC-03, REQ-FAC-04: an approved load exception of the teacher counts today, read
    on the business clock in the organisation's time zone (TR-ARC-06, TR-DAT-03)."""
    end_dates = LoadException.objects.filter(
        teacher=teacher, status=LoadExceptionStatus.APPROVED
    ).values_list("end_date", flat=True)
    now, time_zone = clock.now(), selectors.organization_time_zone(teacher.organization_id)
    return any(domain.exception_active(end, now, time_zone) for end in end_dates)


def teaching_hours(teacher_id: uuid.UUID, term: str) -> int:
    """docs/02 §7.1, D-12: hours of the teacher's recorded assignments in the term."""
    rows = TeachingAssignment.objects.filter(
        teacher_id=teacher_id, term=term, status=AssignmentStatus.RECORDED
    )
    return rows.aggregate(total=Sum("hours"))["total"] or 0


def _assignment_refusal(teacher: Teacher, course: Course, term: str) -> ApiError | None:
    """REQ-FAC-05 then REQ-FAC-03 through domain.check_assignment, on the locked teacher. No
    LOAD_LIMIT refusal while no weekly limit is approved (gates addendum 25 K-21)."""
    qualified = TeacherQualification.objects.filter(teacher=teacher, approved_by__isnull=False)
    refusal = domain.check_assignment(
        course=str(course.id),
        hours=course.hours_per_week,
        qualified_courses={str(q.course_id) for q in qualified},
        current_total=domain.total_load([teaching_hours(teacher.id, term)], teacher.other_duties),
        weekly_limit=selectors.weekly_limit_or_none(),  # none approved: no limit (K-21)
        exception_active=exception_active_now(teacher),
    )
    if refusal is None:
        return None
    if refusal.code == domain.NOT_QUALIFIED:
        return ApiError(
            domain.NOT_QUALIFIED,
            f"{teacher.name} is not qualified for {course.name}.",
            fields=[{"name": "teacher_id", "problem": "not qualified for this course"}],
        )
    total, limit = refusal.details["total"], refusal.details["limit"]
    return ApiError(
        domain.LOAD_LIMIT,
        f"The assignment would take {teacher.name} to {total} hours, above the limit of {limit}.",
        fields=[
            {"name": "teacher_id", "problem": f"new total {total} hours is above the limit {limit}"}
        ],
    )


def record_assignment(
    *,
    organization_id: uuid.UUID,
    actor_id: uuid.UUID,
    term: str,
    course_id: uuid.UUID,
    section_id: uuid.UUID,
    group_label: str,
    teacher_id: uuid.UUID,
) -> AssignmentRecord:
    """The head of department records one teaching assignment (lock L56(c)); recording is its
    approval (docs/02 §7.1, lock L56(a)). The caller has checked the head's own department of
    the course (REQ-FAC-08, D-28).

    404 for a teacher or course that is missing or of another organisation, a section
    admissions does not know in this organisation (call 7, gates addendum 15 F1), or a section
    with no course requirement for the course in the term (TR-API-07); 400 naming `teacher_id`
    for an inactive teacher (REQ-FAC-01). Then, in one transaction that locks the teacher's row
    (TR-CON-05): 409 ALREADY_ASSIGNED (REQ-FAC-07), 422 NOT_QUALIFIED (REQ-FAC-05), 422
    LOAD_LIMIT with the new total and the limit (REQ-FAC-03). A refusal keeps only its audit
    row (decision note 005). The audit row and `allocation_approved` are written with the
    assignment (REQ-FAC-11, TR-ARC-04).
    """
    teacher = get_or_404(Teacher.objects, id=teacher_id)
    course = get_or_404(Course.objects, id=course_id)
    if admissions.section(section_id) is None:
        raise ApiError("NOT_FOUND", "Not found.")
    get_or_404(CourseRequirement.objects, term=term, course=course, section_id=section_id)
    if teacher.status != TeacherStatus.ACTIVE:
        raise ApiError(
            "MALFORMED_REQUEST",
            "Only an active teacher can be given an assignment.",
            fields=[{"name": "teacher_id", "problem": "teacher is not active"}],
        )
    key = {"term": term, "course": course, "section_id": section_id, "group_label": group_label}
    try:
        with transaction.atomic():
            teacher = Teacher.objects.select_for_update().get(id=teacher.id)
            taken = TeachingAssignment.objects.filter(**key, status=AssignmentStatus.RECORDED)
            refusal = _already_assigned() if taken.exists() else None
            refusal = refusal or _assignment_refusal(teacher, course, term)
            if refusal is not None:
                raise refusal
            try:
                with transaction.atomic():
                    row = TeachingAssignment.objects.create(
                        organization_id=organization_id,
                        **key,
                        teacher=teacher,
                        hours=course.hours_per_week,
                        approved_by=actor_id,
                        created_by=actor_id,
                        updated_by=actor_id,
                    )
            except IntegrityError:  # another head recorded this group first (REQ-FAC-07)
                raise _already_assigned() from None
            values = {
                "term": term,
                "course_id": str(course.id),
                "section_id": str(section_id),
                "group_label": group_label,
                "teacher_id": str(teacher.id),
                "hours": row.hours,
                "status": row.status,
            }
            record_audit(
                organization_id=organization_id,
                actor_type=ActorType.PERSON,
                actor_id=actor_id,
                action="teaching_assignment_recorded",
                object_type="teaching_assignment",
                object_id=row.id,
                changes={name: [None, value] for name, value in values.items()},
            )
            emit(AllocationApproved(term=term, assignment_ids=[row.id]))
    except ApiError as refused:
        # Outside the block above, so the row stays when the refusal is answered (note 005).
        record_audit(
            organization_id=organization_id,
            actor_type=ActorType.PERSON,
            actor_id=actor_id,
            action="teaching_assignment_refused",
            object_type="teacher",
            object_id=teacher.id,
            reason=f"{refused.code}: {refused.message}",
        )
        raise
    return AssignmentRecord(
        id=row.id,
        term=row.term,
        course_id=course.id,
        section_id=row.section_id,
        group_label=row.group_label,
        teacher_id=teacher.id,
        hours=row.hours,
        status=row.status,
        approved_by=row.approved_by,
        version=row.version,
        created_at=row.created_at,
    )


def _already_assigned() -> ApiError:
    return ApiError(
        "ALREADY_ASSIGNED",
        "This course group already has a main teacher for the term.",
        fields=[{"name": "group_label", "problem": "already has a main teacher"}],
    )


# --- Load error reports (REQ-FAC-10, lock L56(h)) --------------------------------------------


@dataclass(frozen=True)
class LoadErrorRecord:
    id: uuid.UUID
    teacher_id: uuid.UUID
    term: str
    note: str
    created_at: datetime


def report_load_error(
    *,
    organization_id: uuid.UUID,
    actor_id: uuid.UUID,
    teacher_id: uuid.UUID,
    term: str,
    note: str,
) -> LoadErrorRecord:
    """REQ-FAC-10: a teacher reports an error in their own load, with an audit row. The caller
    has checked that `teacher_id` is the signed-in teacher's record (TR-SEC-04). 400 naming
    `note` when it is blank."""
    note = note.strip()
    if not note:
        raise ApiError(
            "MALFORMED_REQUEST",
            "Say what is wrong in the load.",
            fields=[{"name": "note", "problem": "must not be blank"}],
        )
    with transaction.atomic():
        teacher = get_or_404(Teacher.objects, id=teacher_id)
        row = LoadErrorReport.objects.create(
            organization_id=organization_id,
            teacher=teacher,
            term=term,
            note=note,
            created_by=actor_id,
            updated_by=actor_id,
        )
        _audit_created(
            organization_id,
            actor_id,
            "load_error_report",
            row.id,
            {"teacher_id": str(teacher.id), "term": term, "note": note},
        )
    return LoadErrorRecord(row.id, teacher.id, row.term, row.note, row.created_at)


# --- Load exception expiry (REQ-FAC-04, D-29, locks L40, L56(l); TR-ARC-06) -----------------

EXCEPTION_EXPIRY_SCHEDULE = "faculty.end_expired_load_exceptions"


def end_expired_exceptions(*, today: date, job_id: uuid.UUID | None) -> int:
    """REQ-FAC-04, AC-FAC-03: each approved load exception whose end date is before `today`
    (the organisation's business date, L40) goes `approved` → `expired` through faculty's
    transition table, with an audit row by the job. The only expiry path; safe to repeat.
    Returns how many expired."""
    due = LoadException.objects.filter(
        status=LoadExceptionStatus.APPROVED, end_date__lt=today
    ).order_by("end_date", "id")
    expired = 0
    for row in due:
        if not domain.exception_expired(row.end_date, today):
            continue
        system_user = system_user_id(row.organization_id)
        with transaction.atomic():
            change = change_status(
                LoadException,
                pk=row.id,
                to_status=LoadExceptionStatus.EXPIRED,
                allowed=domain.EXCEPTION_TRANSITIONS,
                user_id=system_user,
            )
            record_audit(
                organization_id=row.organization_id,
                actor_type=ActorType.JOB,
                actor_id=job_id or system_user,
                action=AuditAction.STATUS_CHANGE,
                object_type="load_exception",
                object_id=row.id,
                changes={"status": [change.from_status, change.to_status]},
                reason="end date passed",
            )
        expired += 1
    return expired


def end_expired_exceptions_now(organization_id: uuid.UUID, job_id: uuid.UUID | None) -> int:
    """The business date from the clock (demo or real) in the organisation's time zone."""
    today = clock.today(selectors.organization_time_zone(organization_id))
    return end_expired_exceptions(today=today, job_id=job_id)


def run_exception_expiry_schedule(job: Job) -> dict[str, int]:
    """TR-ARC-06: the hourly schedule's job handler, once per organisation."""
    return {"expired": end_expired_exceptions_now(job.organization_id, job.id)}


# --- Master data import (REQ-GEN-11, lock L64) ------------------------------------------------
# Core runs each importer in one savepoint and undoes the whole file when any row has a problem.


def _cell(
    row: Mapping[str, str], column: str, max_length: int, number: int, found: list[RowProblem]
) -> str:
    """The trimmed text of a required column, or "" with a problem added."""
    value = (row.get(column) or "").strip()
    if not value:
        found.append(RowProblem(number, column, "required"))
    elif len(value) > max_length:
        found.append(RowProblem(number, column, f"at most {max_length} characters"))
        return ""
    return value


def _whole_number(text: str) -> int | None:
    return int(text) if text.isascii() and text.isdigit() else None


def _department(row: Mapping[str, str], number: int, found: list[RowProblem]) -> uuid.UUID | None:
    """Lock L77: a department is named by its name, unique in the organisation."""
    name = (row.get("department") or "").strip()
    department_id = Department.objects.filter(name=name).values_list("id", flat=True).first()
    if department_id is None:
        found.append(RowProblem(number, "department", "no department has this name"))
    return department_id


def _refusals(refusal: ApiError, number: int) -> list[RowProblem]:
    return [RowProblem(number, field["name"], field["problem"]) for field in refusal.fields]


def import_teachers(
    rows: Sequence[Mapping[str, str]], *, organization_id: uuid.UUID, user_id: uuid.UUID
) -> list[RowProblem]:
    """Kind `teachers` (locks L64, L77): columns user_id (the account, checked through call 6a,
    lock L71), department (its name), name, other_duties (blank: 0) and status (blank:
    active; lock L67)."""
    problems: list[RowProblem] = []
    for number, row in enumerate(rows, start=1):
        found: list[RowProblem] = []
        try:
            account: uuid.UUID | None = uuid.UUID((row.get("user_id") or "").strip())
        except ValueError:
            account = None
            found.append(RowProblem(number, "user_id", "must be an account with the teacher role"))
        department_id = _department(row, number, found)
        name = _cell(row, "name", 200, number, found)
        duties = _whole_number((row.get("other_duties") or "").strip() or "0")
        if duties is None:
            found.append(RowProblem(number, "other_duties", "out_of_range"))
        status = (row.get("status") or "").strip() or TeacherStatus.ACTIVE
        if status not in TeacherStatus.values:
            found.append(RowProblem(number, "status", "active or inactive"))
        # With no problem found, every value below is set (the None checks are for mypy).
        if not found and account and department_id and duties is not None:
            try:
                create_teacher(
                    organization_id=organization_id,
                    department_id=department_id,
                    user_id=account,
                    name=name,
                    other_duties=duties,
                    status=status,
                    actor_id=user_id,
                )
            except ApiError as refusal:
                found += _refusals(refusal, number)
        problems += found
    return problems


def import_courses(
    rows: Sequence[Mapping[str, str]], *, organization_id: uuid.UUID, user_id: uuid.UUID
) -> list[RowProblem]:
    """Kind `courses` (lock L64): columns department (its name), name (unique in the
    organisation, lock L76), hours_per_week, consecutive_hours (blank: 1; lock L55(j)) and
    room_type."""
    problems: list[RowProblem] = []
    for number, row in enumerate(rows, start=1):
        found: list[RowProblem] = []
        department_id = _department(row, number, found)
        name = _cell(row, "name", 200, number, found)
        room_type = _cell(row, "room_type", 50, number, found)
        hours = _whole_number((row.get("hours_per_week") or "").strip())
        if hours is None:
            found.append(RowProblem(number, "hours_per_week", "a whole number above 0"))
        consecutive = _whole_number((row.get("consecutive_hours") or "").strip() or "1")
        if consecutive is None:
            found.append(RowProblem(number, "consecutive_hours", "a whole number above 0"))
        # With no problem found, every value below is set (the None checks are for mypy).
        if not found and department_id and hours is not None and consecutive is not None:
            try:
                create_course(
                    organization_id=organization_id,
                    department_id=department_id,
                    name=name,
                    hours_per_week=hours,
                    consecutive_hours=consecutive,
                    room_type=room_type,
                    actor_id=user_id,
                )
            except ApiError as refusal:
                found += _refusals(refusal, number)
        problems += found
    return problems
