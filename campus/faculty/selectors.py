"""Faculty queries for other apps and for faculty's own endpoints (note 001, calls 10 and 16;
TR-SEC-04; TR-ARC-09).

Every query runs under row-level security, so it sees only the current organisation
(TR-DAT-07). Results are frozen dataclasses or plain values, never model instances.
Timetable and comms call these (note 001; plan Revision 1 §4).
"""

import uuid
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import date, datetime

from django.db.models import Max

from campus.accounts import selectors as accounts
from campus.admissions import selectors as admissions
from campus.core import clock
from campus.core.errors import ApiError, get_or_404
from campus.core.models import Organization
from campus.core.pagination import decode_cursor, encode_cursor, paginate
from campus.core.settings_rows import SettingMissing, get_setting
from campus.faculty import domain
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

# TR-ARC-09: the teaching limit is an approved settings row (docs/02 §13: 18 hours a week).
WEEKLY_LIMIT_SETTING = "faculty.weekly_limit_hours"


def departments_headed_by(user_id: uuid.UUID) -> frozenset[uuid.UUID]:
    """TR-SEC-04, REQ-FAC-08: the departments this user heads. The one own-department check,
    used by faculty and by timetable."""
    ids = Department.objects.filter(head_user_id=user_id).values_list("id", flat=True)
    return frozenset(ids)


def department_of_teacher(teacher_id: uuid.UUID) -> uuid.UUID:
    """The teacher's department, for the own-department check (REQ-FAC-08). 404 NOT_FOUND for
    a teacher that does not exist or belongs to another organisation (TR-API-07)."""
    return get_or_404(Teacher.objects, id=teacher_id).department_id


def department_of_course(course_id: uuid.UUID) -> uuid.UUID:
    """The course's department, for the own-department check of an assignment (D-28). 404
    NOT_FOUND for a course that does not exist or belongs to another organisation."""
    return get_or_404(Course.objects, id=course_id).department_id


def department_of_course_or_none(course_id: uuid.UUID) -> uuid.UUID | None:
    """K-46 R43: the course's department, or None for a course that does not exist or belongs
    to another organisation (a list filter answers both alike, TR-API-07)."""
    return Course.objects.filter(id=course_id).values_list("department_id", flat=True).first()


def department_of_qualification(qualification_id: uuid.UUID) -> uuid.UUID:
    """The department of the qualification's teacher, for the head's approval (D-27, lock
    L56(j)). 404 NOT_FOUND for a qualification not in this organisation (TR-API-07)."""
    row = get_or_404(TeacherQualification.objects.select_related("teacher"), id=qualification_id)
    return row.teacher.department_id


def organization_time_zone(organization_id: uuid.UUID) -> str:
    """The organisation's time zone, for business dates (TR-DAT-03)."""
    return Organization.objects.values_list("time_zone", flat=True).get(pk=organization_id)


def teacher_for_user(user_id: uuid.UUID) -> uuid.UUID | None:
    """Note 001, call 10: the teacher record of a signed-in teacher, or None (TR-SEC-04)."""
    return Teacher.objects.filter(user_id=user_id).values_list("id", flat=True).first()


@dataclass(frozen=True)
class TeacherContact:
    """Note 001, call 16: who to tell about a timetable change; comms reads the email from
    accounts with `user_id`."""

    teacher_id: uuid.UUID
    user_id: uuid.UUID
    name: str


def teacher_contacts(teacher_ids: Iterable[uuid.UUID]) -> list[TeacherContact]:
    """Note 001, call 16: the teachers among `teacher_ids`, ordered by name. Unknown IDs and
    teachers of another organisation are left out."""
    rows = Teacher.objects.filter(id__in=list(teacher_ids)).order_by("name", "id")
    return [TeacherContact(teacher_id=t.id, user_id=t.user_id, name=t.name) for t in rows]


def teachers() -> list[TeacherContact]:
    """Note 001 call 8c (lock L69): the organisation's teachers by name, for timetable's
    unavailable times and preferences (D-18)."""
    rows = Teacher.objects.order_by("name", "id")
    return [TeacherContact(teacher_id=t.id, user_id=t.user_id, name=t.name) for t in rows]


def course_names(course_ids: Iterable[uuid.UUID]) -> dict[uuid.UUID, str]:
    """D-45, decision note 013 W-22 (K-44 R5): the names of the courses among `course_ids`, for
    timetable's meetings. Unknown IDs and courses of another organisation are left out."""
    return dict(Course.objects.filter(id__in=list(course_ids)).values_list("id", "name"))


def section_names(section_ids: Iterable[uuid.UUID]) -> dict[uuid.UUID, str]:
    """Decision note 013 S5-2: the names of the sections among `section_ids`, asked of
    admissions once per section (call 7); unknown sections are left out."""
    names = {}
    for section_id in set(section_ids):
        found = admissions.section(section_id)
        if found is not None:
            names[section_id] = found.name
    return names


def weekly_limit() -> int:
    """TR-ARC-09, REQ-FAC-01: the weekly teaching limit from the newest approved settings row.
    The range was checked when it was proposed (services.propose_weekly_limit). Raises
    campus.core.settings_rows.SettingMissing when none is approved."""
    return int(get_setting(WEEKLY_LIMIT_SETTING).value)


def weekly_limit_or_none() -> int | None:
    """Gates addendum 25 K-21: the weekly limit, or None while none is approved, so that the
    load page, the proposal page and record_assignment apply no limit. Calls 8 and 8b keep
    weekly_limit()."""
    try:
        return weekly_limit()
    except SettingMissing:
        return None


# --- The load page (REQ-FAC-02, -04, -08, -09, -10; D-28, D-32) ------------------------------


@dataclass(frozen=True)
class LoadViewer:
    """Who reads the load page, from the reader's scopes (TR-SEC-04). `every_teacher`: every
    teacher's totals (Scope.ALL or SUMMARY); `every_detail`: every course detail (Scope.ALL);
    `departments`: the departments the reader heads (OWN_DEPARTMENT); `teacher_id`: the
    reader's own teacher record (OWN)."""

    every_teacher: bool
    every_detail: bool
    departments: frozenset[uuid.UUID]
    teacher_id: uuid.UUID | None


@dataclass(frozen=True)
class AssignmentLine:
    assignment_id: uuid.UUID
    course_id: uuid.UUID
    course_name: str
    section_id: uuid.UUID
    section_name: str  # 013 S5-2; "" for a section admissions does not know
    group_label: str
    hours: int


@dataclass(frozen=True)
class TeacherLoadRow:
    """REQ-FAC-02 for one teacher. `assignments`, `above_limit` and `exception_until` are None
    when the reader sees totals only (D-32, L43); otherwise `assignments` holds the assignments
    of courses the reader may see. `shared` marks a teacher of a department the reading head
    does not head (013 S5-3, D-28, D-32). No rank, rating or feedback (REQ-FAC-09)."""

    teacher_id: uuid.UUID
    name: str
    department_id: uuid.UUID
    shared: bool
    teaching_hours: int
    other_duties: int
    total: int
    weekly_limit: int | None
    free_hours: int | None
    above_limit: bool | None
    exception_until: date | None
    assignments: tuple[AssignmentLine, ...] | None


@dataclass(frozen=True)
class LoadErrorLine:
    id: uuid.UUID
    teacher_id: uuid.UUID
    note: str
    created_at: datetime


@dataclass(frozen=True)
class LoadPage:
    term: str
    weekly_limit: int | None
    teachers: tuple[TeacherLoadRow, ...]
    load_error_reports: tuple[LoadErrorLine, ...]


def exception_end_dates() -> dict[uuid.UUID, date]:
    """The last end date of each teacher's approved load exceptions (REQ-FAC-03, -04)."""
    rows = (
        LoadException.objects.filter(status=LoadExceptionStatus.APPROVED)
        .values("teacher_id")
        .annotate(end=Max("end_date"))
    )
    return {row["teacher_id"]: row["end"] for row in rows}


def load_page(term: str, viewer: LoadViewer, organization_id: uuid.UUID) -> LoadPage:
    """REQ-FAC-02: each visible teacher's teaching hours (approved assignments of the term),
    other duties and free hours against the limit, by name. A head sees the teachers of their
    department and the teachers of their courses, with the whole total but course details only
    for their own department (REQ-FAC-08, D-28, D-32). `above_limit` follows REQ-FAC-04: above
    the limit with no exception active now (AC-FAC-03). Without an approved limit, the limit
    and free hours are None and nobody is above it (gates addendum 25 K-21)."""
    limit = weekly_limit_or_none()
    now, time_zone = clock.now(), organization_time_zone(organization_id)
    recorded = (
        TeachingAssignment.objects.filter(term=term, status=AssignmentStatus.RECORDED)
        .select_related("course")
        .order_by("course__name", "section_id", "group_label", "id")
    )
    by_teacher: dict[uuid.UUID, list[TeachingAssignment]] = {}
    for row in recorded:
        by_teacher.setdefault(row.teacher_id, []).append(row)
    teaching_here = {
        row.teacher_id for row in recorded if row.course.department_id in viewer.departments
    }
    end_dates = exception_end_dates()
    sections = section_names(row.section_id for row in recorded)

    rows = []
    for teacher in Teacher.objects.order_by("name", "id"):
        own = teacher.id == viewer.teacher_id
        if not (
            viewer.every_teacher
            or own
            or teacher.department_id in viewer.departments
            or teacher.id in teaching_here
        ):
            continue
        assignments = by_teacher.get(teacher.id, [])
        summary = domain.load_summary([a.hours for a in assignments], teacher.other_duties, limit)
        load = domain.TeacherLoad(str(teacher.id), summary.total, limit, end_dates.get(teacher.id))
        # D-32, L43: a reader with totals only (the registrar) gets no course lines and
        # nothing of the head's load exceptions (`above_limit` depends on them).
        details = bool(viewer.every_detail or viewer.departments or own)
        lines = None
        if details:
            lines = tuple(
                AssignmentLine(
                    assignment_id=a.id,
                    course_id=a.course_id,
                    course_name=a.course.name,
                    section_id=a.section_id,
                    section_name=sections.get(a.section_id, ""),
                    group_label=a.group_label,
                    hours=a.hours,
                )
                for a in assignments
                if viewer.every_detail or own or a.course.department_id in viewer.departments
            )
        rows.append(
            TeacherLoadRow(
                teacher_id=teacher.id,
                name=teacher.name,
                department_id=teacher.department_id,
                shared=domain.is_shared_teacher(teacher.department_id, viewer.departments),
                teaching_hours=summary.teaching_hours,
                other_duties=summary.other_duties,
                total=summary.total,
                weekly_limit=limit,
                free_hours=summary.free_hours,
                above_limit=(
                    bool(domain.teachers_above_limit([load], now, time_zone)) if details else None
                ),
                exception_until=end_dates.get(teacher.id) if details else None,
                assignments=lines,
            )
        )

    reports = (
        LoadErrorReport.objects.filter(term=term)
        .select_related("teacher")
        .order_by("created_at", "id")
    )
    visible_reports = tuple(
        LoadErrorLine(r.id, r.teacher_id, r.note, r.created_at)
        for r in reports
        if viewer.every_detail
        or r.teacher_id == viewer.teacher_id
        or r.teacher.department_id in viewer.departments
    )
    return LoadPage(term, limit, tuple(rows), visible_reports)


# --- Proposals: call 8b and the proposal page (docs/02 §7.1, REQ-FAC-06, D-08, D-12) ----------


@dataclass(frozen=True)
class OpenGroupIn:
    """Note 001 call 8b, lock L36: a course group that needs a teacher. `current_teacher_id`
    is the teacher of the meeting a timetable repair is fixing (D-12), else None."""

    course_id: uuid.UUID
    section_id: uuid.UUID
    group_label: str
    hours: int
    current_teacher_id: uuid.UUID | None = None


@dataclass(frozen=True)
class ProposedTeacher:
    """Note 001 call 8b, lock L36: the teacher proposed for one open group, with their load
    before and after it. `teacher_id` is None when no active teacher is qualified; `kept` is
    True when the current teacher was kept (D-12)."""

    course_id: uuid.UUID
    section_id: uuid.UUID
    group_label: str
    teacher_id: uuid.UUID | None
    load_before: int
    load_after: int
    weekly_limit: int
    kept: bool


def _group_key(section_id: uuid.UUID, group_label: str) -> str:
    """The domain compares groups by (course, group), so the group key carries the section."""
    return f"{section_id}/{group_label}"


def _proposal_teachers(term: str, limit: int | None) -> list[domain.Teacher]:
    """Every teacher of the organisation, any department (D-28), as the domain's Teacher: the
    approved qualifications (D-27), the recorded assignments of the term (D-12) and `limit`
    (None: no limit, gates addendum 25 K-21)."""
    qualified: dict[uuid.UUID, set[str]] = {}
    approved = TeacherQualification.objects.filter(approved_by__isnull=False)
    for teacher_id, course_id in approved.values_list("teacher_id", "course_id"):
        qualified.setdefault(teacher_id, set()).add(str(course_id))
    assignments: dict[uuid.UUID, list[domain.Assignment]] = {}
    recorded = TeachingAssignment.objects.filter(term=term, status=AssignmentStatus.RECORDED)
    for row in recorded.order_by("id"):
        assignments.setdefault(row.teacher_id, []).append(
            domain.Assignment(
                course=str(row.course_id),
                group=_group_key(row.section_id, row.group_label),
                section=str(row.section_id),
                hours=row.hours,
            )
        )
    return [
        domain.Teacher(
            key=str(teacher.id),
            name=teacher.name,
            qualified_courses=frozenset(qualified.get(teacher.id, ())),
            weekly_limit=limit,
            other_duties=teacher.other_duties,
            assignments=tuple(assignments.get(teacher.id, ())),
            active=teacher.status == TeacherStatus.ACTIVE,
        )
        for teacher in Teacher.objects.order_by("name", "id")
    ]


def _domain_group(group: OpenGroupIn) -> domain.OpenGroup:
    current = group.current_teacher_id
    return domain.OpenGroup(
        course=str(group.course_id),
        group=_group_key(group.section_id, group.group_label),
        section=str(group.section_id),
        hours=group.hours,
        current_teacher=None if current is None else str(current),
    )


def _proposed_teachers(
    groups: Sequence[OpenGroupIn], rows: Sequence[domain.Proposed]
) -> tuple[ProposedTeacher, ...]:
    proposed = []
    for group, row in zip(groups, rows, strict=True):
        assert row.weekly_limit is not None  # weekly_limit() raised SettingMissing otherwise
        proposed.append(
            ProposedTeacher(
                course_id=group.course_id,
                section_id=group.section_id,
                group_label=group.group_label,
                teacher_id=None if row.teacher is None else uuid.UUID(row.teacher),
                load_before=row.load_before,
                load_after=row.load_after,
                weekly_limit=row.weekly_limit,
                kept=row.kept,
            )
        )
    return tuple(proposed)


def propose_teachers(term: str, open_groups: Sequence[OpenGroupIn]) -> tuple[ProposedTeacher, ...]:
    """Note 001 call 8b: docs/02 §7.1 for each open group in the order given, keeping a current
    teacher who stays within the limit (D-12). Load counts recorded assignments of the term
    and other duties, never meetings (D-12). Deterministic for the same rows (TR-NFR-08).
    Raises SettingMissing without an approved limit."""
    teachers = _proposal_teachers(term, weekly_limit())
    rows = domain.propose([_domain_group(g) for g in open_groups], teachers)
    return _proposed_teachers(open_groups, rows)


@dataclass(frozen=True)
class ProposalRow:
    """One row of the proposal page: `above_limit` marks a total the head could not record
    without a load exception (REQ-FAC-03). `weekly_limit` is None while no limit is approved
    (gates addendum 25 K-21)."""

    course_id: uuid.UUID
    course_name: str
    course_hours: int  # 013 S5-2: the course's hours a week
    section_id: uuid.UUID
    section_name: str  # 013 S5-2; "" for a section admissions does not know
    group_label: str
    teacher_id: uuid.UUID | None
    teacher_name: str | None
    load_before: int
    load_after: int
    weekly_limit: int | None
    above_limit: bool


@dataclass(frozen=True)
class ProposalPage:
    term: str
    weekly_limit: int | None
    proposal: tuple[ProposalRow, ...]
    alternatives: tuple[tuple[ProposalRow, ...], ...]


def open_groups(
    term: str,
    departments: frozenset[uuid.UUID],
    section_id: uuid.UUID | None,
    group_labels: Sequence[str],
) -> list[OpenGroupIn]:
    """Lock L56(g): the course requirements of the term for courses of `departments`
    (optionally one section), one group per label ("*", the whole section, by default), less
    the groups that already have a recorded teacher (REQ-FAC-07). In course-name order."""
    requirements = CourseRequirement.objects.filter(
        term=term, course__department_id__in=departments
    ).select_related("course")
    if section_id is not None:
        requirements = requirements.filter(section_id=section_id)
    taken = set(
        TeachingAssignment.objects.filter(term=term, status=AssignmentStatus.RECORDED).values_list(
            "course_id", "section_id", "group_label"
        )
    )
    groups = []
    for requirement in requirements.order_by("course__name", "created_at", "id"):
        for label in group_labels or ["*"]:
            if (requirement.course_id, requirement.section_id, label) in taken:
                continue
            groups.append(
                OpenGroupIn(
                    course_id=requirement.course_id,
                    section_id=requirement.section_id,
                    group_label=label,
                    hours=requirement.course.hours_per_week,
                )
            )
    return groups


def proposal_page(
    term: str,
    departments: frozenset[uuid.UUID],
    section_id: uuid.UUID | None = None,
    group_labels: Sequence[str] = (),
) -> ProposalPage:
    """REQ-FAC-06: the §7.1 proposal for the head's open groups and the alternatives that share
    work (decision note 011). Without an approved limit no limit applies (K-21)."""
    groups = open_groups(term, departments, section_id, group_labels)
    limit = weekly_limit_or_none()
    teachers = _proposal_teachers(term, limit)
    names = {t.key: t.name for t in teachers}
    course_names = dict(
        Course.objects.filter(id__in={g.course_id for g in groups}).values_list("id", "name")
    )
    sections = section_names(g.section_id for g in groups)
    domain_groups = [_domain_group(g) for g in groups]

    def page_rows(rows: Sequence[domain.Proposed]) -> tuple[ProposalRow, ...]:
        return tuple(
            ProposalRow(
                course_id=g.course_id,
                course_name=course_names[g.course_id],
                course_hours=g.hours,
                section_id=g.section_id,
                section_name=sections.get(g.section_id, ""),
                group_label=g.group_label,
                teacher_id=None if p.teacher is None else uuid.UUID(p.teacher),
                teacher_name=None if p.teacher is None else names[p.teacher],
                load_before=p.load_before,
                load_after=p.load_after,
                weekly_limit=p.weekly_limit,
                above_limit=p.weekly_limit is not None and p.load_after > p.weekly_limit,
            )
            for g, p in zip(groups, rows, strict=True)
        )

    return ProposalPage(
        term=term,
        weekly_limit=limit,
        proposal=page_rows(
            domain.propose(domain_groups, teachers, limit_approved=limit is not None)
        ),
        alternatives=tuple(
            page_rows(option) for option in domain.share_alternatives(domain_groups, teachers)
        ),
    )


# --- Terms (decision note 013 S5-4; K-44 R15, K-46 R41) ---------------------------------------


@dataclass(frozen=True)
class TermsPage:
    terms: tuple[str, ...]
    next_cursor: str | None  # None on the last page


def terms_page(*, page_size: int, cursor: str | None) -> TermsPage:
    """013 S5-4 (K-44 R15, K-46 R41): the terms that have course requirements, newest first by
    their latest requirement's creation time, then by term. A keyset page: the cursor is core's,
    made of the last term's latest requirement (its time and ID), and the next page holds the
    terms after that position. A cursor naming no requirement of this organisation is 400."""
    newest = CourseRequirement.objects.order_by("term", "-created_at", "-id").distinct("term")
    rows = sorted(newest.values_list("created_at", "id", "term"), key=lambda row: row[2])
    rows.sort(key=lambda row: row[0], reverse=True)  # stable: equal times stay in term order
    if cursor:
        after_at, after_id = decode_cursor(cursor)
        requirement = CourseRequirement.objects.filter(id=after_id)
        after_term = requirement.values_list("term", flat=True).first()
        if after_term is None:
            problem = {"name": "cursor", "problem": "not a cursor from this API"}
            raise ApiError("MALFORMED_REQUEST", "The cursor is not valid.", fields=[problem])
        rows = [r for r in rows if r[0] < after_at or (r[0] == after_at and r[2] > after_term)]
    page = rows[:page_size]
    next_cursor = None
    if len(rows) > page_size:
        last_at, last_id, _ = page[-1]
        next_cursor = encode_cursor(last_at, last_id)
    return TermsPage(tuple(row[2] for row in page), next_cursor)


# --- Call 8: what timetable needs from faculty for a term (note 001, Revision 1 §4) -----------


@dataclass(frozen=True)
class TeacherInput:
    """A teacher for the timetable snapshot. `key` is the lowercased email, stable across seed
    runs (lock L72, TR-NFR-08). No load (lock L75: timetable sums the assignments' hours and
    the other duties, docs/02 §7.1), no unavailable times or preferences (D-18)."""

    teacher_id: uuid.UUID
    key: str
    name: str
    department_id: uuid.UUID
    qualified_course_ids: frozenset[uuid.UUID]
    other_duties: int
    exception_until: date | None


@dataclass(frozen=True)
class CourseInput:
    """A course for the timetable snapshot; `key` is the course name (lock L76)."""

    course_id: uuid.UUID
    key: str
    department_id: uuid.UUID
    name: str
    hours_per_week: int
    consecutive_hours: int
    room_type: str


@dataclass(frozen=True)
class AssignmentInput:
    """A recorded (approved) teaching assignment of the term (lock L36 key)."""

    assignment_id: uuid.UUID
    course_id: uuid.UUID
    section_id: uuid.UUID
    group_label: str
    teacher_id: uuid.UUID
    hours: int


@dataclass(frozen=True)
class SnapshotInputs:
    term: str
    weekly_limit: int
    teachers: tuple[TeacherInput, ...]
    courses: tuple[CourseInput, ...]
    assignments: tuple[AssignmentInput, ...]


def snapshot_inputs(term: str) -> SnapshotInputs:
    """Note 001 call 8: the weekly limit, every teacher (approved qualifications only, D-27;
    the last end date of an approved load exception), every course and the recorded
    assignments of the term, in a fixed order (TR-NFR-08). Raises SettingMissing without an
    approved limit."""
    limit = weekly_limit()
    qualified: dict[uuid.UUID, set[uuid.UUID]] = {}
    approved = TeacherQualification.objects.filter(approved_by__isnull=False)
    for teacher_id, course_id in approved.values_list("teacher_id", "course_id"):
        qualified.setdefault(teacher_id, set()).add(course_id)
    end_dates = exception_end_dates()
    rows = list(Teacher.objects.order_by("name", "id"))
    contacts = accounts.user_contacts(t.user_id for t in rows)  # call 6c
    teacher_inputs = sorted(
        (
            TeacherInput(
                teacher_id=t.id,
                # A teacher whose account is missing keeps its ID (lock L71 makes this rare).
                key=contacts[t.user_id].email.lower() if t.user_id in contacts else str(t.id),
                name=t.name,
                department_id=t.department_id,
                qualified_course_ids=frozenset(qualified.get(t.id, ())),
                other_duties=t.other_duties,
                exception_until=end_dates.get(t.id),
            )
            for t in rows
        ),
        key=lambda t: (t.name, t.key),
    )
    courses = tuple(
        CourseInput(
            course_id=c.id,
            key=c.name,
            department_id=c.department_id,
            name=c.name,
            hours_per_week=c.hours_per_week,
            consecutive_hours=c.consecutive_hours,
            room_type=c.room_type,
        )
        for c in Course.objects.order_by("name", "id")
    )
    recorded = TeachingAssignment.objects.filter(term=term, status=AssignmentStatus.RECORDED)
    assignments = tuple(
        AssignmentInput(
            assignment_id=a.id,
            course_id=a.course_id,
            section_id=a.section_id,
            group_label=a.group_label,
            teacher_id=a.teacher_id,
            hours=a.hours,
        )
        for a in recorded.order_by("course__name", "section_id", "group_label", "id")
    )
    return SnapshotInputs(term, limit, tuple(teacher_inputs), courses, assignments)


# --- Qualifications list (decision note 013 S5-1; D-27, D-28; K-44 R14, K-46 R43) ------------


@dataclass(frozen=True)
class QualificationRow:
    id: uuid.UUID
    teacher_id: uuid.UUID
    teacher_name: str
    course_id: uuid.UUID
    course_name: str
    status: str  # "waiting" or "approved" (D-27)
    approved_by: uuid.UUID | None
    version: int


def qualifications_page(
    departments: frozenset[uuid.UUID],
    *,
    course_id: uuid.UUID | None,
    teacher_id: uuid.UUID | None,
    status: str | None,
    page_size: int,
    cursor: str | None,
) -> tuple[list[QualificationRow], str | None]:
    """013 S5-1: the qualifications of the teachers of `departments` (the head's own,
    REQ-FAC-08), or of every department for the approved qualifications of the head's own
    course (`domain.lists_every_department`, K-44 R14), filtered by course, teacher and status,
    in core's order. An unknown or another organisation's ID gives an empty page (K-46 R43)."""
    course_department = None if course_id is None else department_of_course_or_none(course_id)
    rows = TeacherQualification.objects.select_related("teacher", "course")
    if not domain.lists_every_department(course_department, departments, status):
        rows = rows.filter(teacher__department_id__in=departments)
    if course_id is not None:
        rows = rows.filter(course_id=course_id)
    if teacher_id is not None:
        rows = rows.filter(teacher_id=teacher_id)
    if status is not None:
        rows = rows.filter(approved_by__isnull=status == "waiting")
    page = paginate(rows, page_size=page_size, cursor=cursor)
    return [
        QualificationRow(
            id=row.id,
            teacher_id=row.teacher_id,
            teacher_name=row.teacher.name,
            course_id=row.course_id,
            course_name=row.course.name,
            status=domain.qualification_status(row.approved_by),
            approved_by=row.approved_by,
            version=row.version,
        )
        for row in page.items
    ], page.next_cursor
