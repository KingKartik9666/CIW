"""Faculty load rules as pure functions (TR-ARC-03).

Covers the load formulas of docs/02 §7.1 (REQ-FAC-02, D-12), the teacher record checks
(REQ-FAC-01), the course hours check (REQ-GEN-11), the assignment checks (REQ-FAC-05,
REQ-FAC-03), the end of load exceptions (REQ-FAC-04), the proposal with its alternative
(REQ-FAC-06, D-08) and the teacher choice of a timetable repair (D-12).
Load only: nothing here measures performance or ranks teachers (REQ-FAC-09). The proposal
sorts teachers by free hours for one open group, which is the §7.1 rule, not a ranking.

No Django, no database, no clock. The weekly limit is institution policy, so it is always an
argument (TR-ARC-09); None means no limit is approved, and then no limit applies (gates
addendum 25 K-21). The current time is an argument in UTC, and dates are read in the
organisation's time zone (TR-DAT-03). All hours are whole hours a week.
"""

import uuid
from collections.abc import Collection, Iterable, Sequence
from dataclasses import dataclass
from datetime import date, datetime
from zoneinfo import ZoneInfo

# Refusal codes (docs/03 §5.1).
LOAD_LIMIT = "LOAD_LIMIT"
NOT_QUALIFIED = "NOT_QUALIFIED"

# REQ-FAC-01: allowed ranges, in hours a week.
WEEKLY_LIMIT_MIN = 1
WEEKLY_LIMIT_MAX = 40
OTHER_DUTIES_MIN = 0
OTHER_DUTIES_MAX = 20


def total_load(teaching_hours: Iterable[int], other_duties: int) -> int:
    """docs/02 §7.1: total load."""
    return sum(teaching_hours) + other_duties


def remaining_hours(weekly_limit: int, total: int) -> int:
    """docs/02 §7.1: remaining hours. Below 0 means the teacher is above the limit."""
    return weekly_limit - total


@dataclass(frozen=True)
class LoadSummary:
    """REQ-FAC-02: what the load page shows for one teacher."""

    teaching_hours: int
    other_duties: int
    total: int
    weekly_limit: int | None
    free_hours: int | None


def load_summary(
    teaching_hours: Iterable[int], other_duties: int, weekly_limit: int | None
) -> LoadSummary:
    """REQ-FAC-02: teaching hours, other duties and free hours against the limit. No free
    hours without a limit (K-21)."""
    teaching = list(teaching_hours)
    total = total_load(teaching, other_duties)
    return LoadSummary(
        teaching_hours=sum(teaching),
        other_duties=other_duties,
        total=total,
        weekly_limit=weekly_limit,
        free_hours=None if weekly_limit is None else remaining_hours(weekly_limit, total),
    )


def hour_problems(weekly_limit: int, other_duties: int) -> list[str]:
    """REQ-FAC-01: names of the fields that are outside their allowed range."""
    problems = []
    if not WEEKLY_LIMIT_MIN <= weekly_limit <= WEEKLY_LIMIT_MAX:
        problems.append("weekly_limit")
    if not OTHER_DUTIES_MIN <= other_duties <= OTHER_DUTIES_MAX:
        problems.append("other_duties")
    return problems


# --- Teacher records and courses (REQ-FAC-01 and REQ-GEN-11 input checks) --------------------


@dataclass(frozen=True)
class Qualification:
    """A course a teacher may teach. `approved_by` is the user ID of the head of department who
    approved it, or None while it waits."""

    course: str
    approved_by: str | None = None


def qualified_courses(qualifications: Iterable[Qualification]) -> frozenset[str]:
    """REQ-FAC-01 (PDF p27 E): only qualifications approved by the head of department count."""
    return frozenset(q.course for q in qualifications if q.approved_by is not None)


def assignment_problems(teacher_active: bool) -> list[str]:
    """REQ-FAC-01 (PDF p27 E): only an active teacher can be given an assignment."""
    return [] if teacher_active else ["teacher_id"]


def course_hours_problems(hours_per_week: int) -> list[str]:
    """REQ-GEN-11 (PDF p16 E): a course's weekly hours are above 0."""
    return [] if hours_per_week > 0 else ["hours_per_week"]


def consecutive_hours_problems(hours_per_week: int, consecutive_hours: int) -> list[str]:
    """Lock L55(j): a course is taught in meetings of `consecutive_hours` (REQ-TT-01), so its
    weekly hours must be a whole number of meetings."""
    if consecutive_hours < 1 or hours_per_week % consecutive_hours != 0:
        return ["consecutive_hours"]
    return []


# --- Status paths (docs/02 §7.1, D-29; REQ-GEN-06) -------------------------------------------

# A teaching assignment is recorded by the head, which is its approval; no P0 step ends one.
ASSIGNMENT_TRANSITIONS = {"recorded": ("ended",)}
# REQ-FAC-04: an approved load exception expires after its end date.
EXCEPTION_TRANSITIONS = {"approved": ("expired",)}
# D-27: a qualification waits until the head of department approves it.
QUALIFICATION_TRANSITIONS = {"waiting": ("approved",)}


def qualification_status(approved_by: object) -> str:
    """D-27, lock L56(j): the status is read from `approved_by`; empty means waiting."""
    return "waiting" if approved_by is None else "approved"


def lists_every_department(
    course_department: uuid.UUID | None,
    head_departments: Collection[uuid.UUID],
    status: str | None,
) -> bool:
    """Decision note 013 S5-1, K-44 R14: the qualifications list holds every department's
    rows only for the approved qualifications of a course of the head's own department,
    because D-28 lets the head choose any qualified teacher for it. `course_department` is
    None when no course is named or the course is unknown."""
    return (
        status == "approved"
        and course_department is not None
        and course_department in head_departments
    )


@dataclass
class Refusal:
    """Why an assignment is refused: a code from docs/03 §5.1 and the numbers to show."""

    code: str
    details: dict[str, int | str]


def check_assignment(
    course: str,
    hours: int,
    qualified_courses: Collection[str],
    current_total: int,
    weekly_limit: int | None,
    exception_active: bool,
) -> Refusal | None:
    """Check one new assignment. None means it is allowed.

    REQ-FAC-05 first: a course outside the qualified list is refused whatever the hours.
    Then REQ-FAC-03: above the limit is refused with the new total and the limit, unless an
    approved load exception is active (the caller works that out with `exception_active`).
    Without a limit there is nothing to be above (K-21).
    """
    if course not in qualified_courses:
        return Refusal(NOT_QUALIFIED, {"course": course})
    if weekly_limit is None:
        return None
    new_total = current_total + hours
    if new_total > weekly_limit and not exception_active:
        return Refusal(LOAD_LIMIT, {"total": new_total, "limit": weekly_limit})
    return None


def exception_active(end_date: date, now: datetime, time_zone: str) -> bool:
    """REQ-FAC-04, AC-FAC-03: an approved load exception counts up to and including its end date.

    `now` is in UTC; the date is read in the organisation's time zone (TR-DAT-03).
    """
    if now.tzinfo is None:
        raise ValueError("now must carry a time zone")
    today = now.astimezone(ZoneInfo(time_zone)).date()
    return today <= end_date


def exception_expired(end_date: date, today: date) -> bool:
    """REQ-FAC-04, AC-FAC-03: the hourly task expires an exception once its end date has passed
    (`today` is the organisation's business date, lock L40)."""
    return today > end_date


@dataclass(frozen=True)
class TeacherLoad:
    """One teacher's total load against the limit, with the end date of an approved exception."""

    teacher: str
    total: int
    weekly_limit: int | None
    exception_end: date | None = None


def teachers_above_limit(
    loads: Sequence[TeacherLoad], now: datetime, time_zone: str
) -> list[TeacherLoad]:
    """REQ-FAC-04: teachers above their limit who have no active exception, by teacher key.
    Nobody is above a limit that is not approved (K-21)."""
    listed = []
    for load in loads:
        if load.weekly_limit is None or load.total <= load.weekly_limit:
            continue
        if load.exception_end is not None and exception_active(load.exception_end, now, time_zone):
            continue
        listed.append(load)
    return sorted(listed, key=lambda load: load.teacher)


def is_shared_teacher(
    teacher_department: uuid.UUID, reader_departments: Collection[uuid.UUID]
) -> bool:
    """Decision note 013 S5-3 (D-28, D-32): a head of department reads a teacher of a department
    they do not head (one who teaches their courses). A reader who heads no department (the
    registrar, the coordinator, a teacher) never does."""
    return bool(reader_departments) and teacher_department not in reader_departments


# --- Proposal (docs/02 §7.1, REQ-FAC-06, D-08) and the repair's teacher choice (D-12) --------


@dataclass(frozen=True)
class Assignment:
    """A teaching assignment: one course group, its section, and its hours a week."""

    course: str
    group: str
    section: str
    hours: int
    approved: bool = True


@dataclass(frozen=True)
class Teacher:
    """What the proposal needs about one teacher. `name` is used only for the last tie-break."""

    key: str
    name: str
    qualified_courses: frozenset[str]
    weekly_limit: int | None
    other_duties: int = 0
    assignments: tuple[Assignment, ...] = ()
    active: bool = True


def teacher_load(teacher: Teacher) -> int:
    """docs/02 §7.1, D-12: approved assignments plus other duties, never timetable meetings."""
    approved = [a.hours for a in teacher.assignments if a.approved]
    return total_load(approved, teacher.other_duties)


@dataclass(frozen=True)
class OpenGroup:
    """A course group that needs a teacher. In a timetable repair, `current_teacher` is the
    teacher of the meeting being repaired (D-12); on the proposal page it is None."""

    course: str
    group: str
    section: str
    hours: int
    current_teacher: str | None = None


@dataclass(frozen=True)
class Proposed:
    """One proposed assignment with the teacher's load before and after it. `teacher` is None
    when no active teacher is qualified; `kept` is True when a repair kept the current teacher."""

    course: str
    group: str
    teacher: str | None
    load_before: int
    load_after: int
    weekly_limit: int | None
    kept: bool = False


def added_hours(teacher: Teacher, group: OpenGroup) -> int:
    """Hours the group adds to the teacher's load: 0 if an approved assignment already covers it."""
    for a in teacher.assignments:
        if a.approved and (a.course, a.group) == (group.course, group.group):
            return 0
    return group.hours


def proposal_rank(
    teacher: Teacher, group: OpenGroup, loads: dict[str, int], sections: dict[str, set[str]]
) -> tuple[int, bool, str, str]:
    """docs/02 §7.1 order for one open group; the smallest rank is proposed. Largest remaining
    hours first (so minus remaining), then a teacher who already teaches the section (False
    sorts before True), then the name, then the key so that equal names stay in a fixed order.
    Every teacher has the same limit (D-37), so the largest remaining hours is the smallest
    load whatever the limit; without one (K-21) the smallest load is used directly."""
    load = loads[teacher.key]
    remaining = -load if teacher.weekly_limit is None else teacher.weekly_limit - load
    teaches_section = group.section in sections[teacher.key]
    return (-remaining, not teaches_section, teacher.name.casefold(), teacher.key)


def propose(
    open_groups: Sequence[OpenGroup],
    teachers: Sequence[Teacher],
    barred: Collection[tuple[str, str]] = (),
    *,
    limit_approved: bool = True,
) -> list[Proposed]:
    """docs/02 §7.1 for each open group, in the order given.

    D-08: a group proposed earlier in this run counts in that teacher's load and as teaching
    its section. D-12: when a group has a current teacher who is qualified and stays within
    the limit (or no limit is approved, K-21), that teacher is kept. `barred` holds (group,
    teacher) pairs left out, which `share_alternatives` uses. A row without a teacher shows a
    limit of 0, or None when `limit_approved` is False (K-21).
    """
    loads = {t.key: teacher_load(t) for t in teachers}
    sections = {t.key: {a.section for a in t.assignments if a.approved} for t in teachers}
    rows = []
    for group in open_groups:
        candidates = [
            t
            for t in teachers
            if t.active
            and group.course in t.qualified_courses
            and (group.group, t.key) not in barred
        ]
        if not candidates:
            no_teacher_limit = 0 if limit_approved else None
            rows.append(Proposed(group.course, group.group, None, 0, 0, no_teacher_limit))
            continue

        # D-12: keep the current teacher if qualified and still within the limit.
        current = [t for t in candidates if t.key == group.current_teacher]
        limit = current[0].weekly_limit if current else None
        kept = bool(current) and (
            limit is None or loads[current[0].key] + added_hours(current[0], group) <= limit
        )
        if kept:
            chosen = current[0]
        else:
            chosen = candidates[0]
            for t in candidates[1:]:
                if proposal_rank(t, group, loads, sections) < proposal_rank(
                    chosen, group, loads, sections
                ):
                    chosen = t

        before = loads[chosen.key]
        loads[chosen.key] += added_hours(chosen, group)
        sections[chosen.key].add(group.section)
        after = loads[chosen.key]
        rows.append(
            Proposed(
                group.course, group.group, chosen.key, before, after, chosen.weekly_limit, kept
            )
        )
    return rows


def share_alternatives(
    open_groups: Sequence[OpenGroup], teachers: Sequence[Teacher]
) -> list[list[Proposed]]:
    """REQ-FAC-06, D-08: alternatives that share work. Where the proposal gives one teacher two
    or more groups of a course, the first of those groups is barred from that teacher and the
    rule runs again. Alternatives that leave a group without a teacher are not shown."""
    proposal = propose(open_groups, teachers)
    alternatives: list[list[Proposed]] = []
    for row in proposal:
        same = [r for r in proposal if (r.teacher, r.course) == (row.teacher, row.course)]
        if row.teacher is None or len(same) < 2 or same[0] != row:
            continue
        alternative = propose(open_groups, teachers, barred={(row.group, row.teacher)})
        if any(r.teacher is None for r in alternative) or alternative in alternatives:
            continue
        alternatives.append(alternative)
    return alternatives


def loads_after(teachers: Sequence[Teacher], rows: Sequence[Proposed]) -> dict[str, int]:
    """Each teacher's total load once every row is recorded as an assignment (AC-FAC-04)."""
    loads = {t.key: teacher_load(t) for t in teachers}
    for row in rows:
        if row.teacher is not None:
            loads[row.teacher] += row.load_after - row.load_before
    return loads


def proposal_problems(rows: Sequence[Proposed]) -> list[Refusal]:
    """Rows the head could not record as they stand: no qualified teacher (REQ-FAC-05), or a
    total above the limit (REQ-FAC-03; none without a limit, K-21), with the numbers to show."""
    problems = []
    for row in rows:
        if row.teacher is None:
            problems.append(Refusal(NOT_QUALIFIED, {"course": row.course, "group": row.group}))
        elif row.weekly_limit is not None and row.load_after > row.weekly_limit:
            details: dict[str, int | str] = {
                "group": row.group,
                "teacher": row.teacher,
                "total": row.load_after,
                "limit": row.weekly_limit,
            }
            problems.append(Refusal(LOAD_LIMIT, details))
    return problems
