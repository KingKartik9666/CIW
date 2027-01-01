"""TimeTable rules as pure functions (TR-ARC-03).

Covers the checker for the hard rules of docs/02 §6.1 (REQ-TT-05), the input pre-check
(REQ-TT-02, TR-ALG-02), the room and slot input checks (REQ-GEN-11), the penalty formula of
docs/02 §6.1 and its counts, the backtracking solver (REQ-TT-03, REQ-TT-04, TR-ARC-07,
TR-ALG-03), the repair (REQ-TT-07, TR-ALG-04, D-12), version comparison (REQ-TT-08, REQ-TT-10,
REQ-TT-11), hand moves (REQ-TT-06), the capacity check after an enrolment (REQ-TT-09, D-12) and
the version status path (REQ-TT-08).

TR-ALG-05: the checker functions (`check` and the helpers it calls) stay independent of the
solvers. The solver and the repair use the data classes here and keep their own record of busy
cells (`Busy`); they never call the checker. The service runs `check` on every result before
saving it.

No Django, no database, no clock: the solver gets a clock function from its caller. The week is
a grid: day 0 is Monday, period 0 is the first slot of the day, and one period is one slot. A
meeting covers `hours` periods in a row from `start`.
"""

import math
from collections import Counter
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import datetime, time

# Conflict codes returned by the checker (REQ-TT-05).
TEACHER_CLASH = "TEACHER_CLASH"
ROOM_CLASH = "ROOM_CLASH"
GROUP_CLASH = "GROUP_CLASH"  # the same students twice in one slot, including AC-TT-06
ROOM_CAPACITY = "ROOM_CAPACITY"
ROOM_TYPE = "ROOM_TYPE"
NOT_QUALIFIED = "NOT_QUALIFIED"
TEACHER_UNAVAILABLE = "TEACHER_UNAVAILABLE"
LOAD_LIMIT = "LOAD_LIMIT"

# Problem codes returned by the pre-check (REQ-TT-02).
ROOM_HOURS = "ROOM_HOURS"
NO_QUALIFIED_TEACHER = "NO_QUALIFIED_TEACHER"
NO_ROOM_LARGE_ENOUGH = "NO_ROOM_LARGE_ENOUGH"

# Penalty weights and the long-run length of the docs/02 §6.1 formula.
CHANGE_WEIGHT = 5
LONG_RUN_WEIGHT = 3
GAP_WEIGHT = 2
PREFERENCE_WEIGHT = 1
LONG_RUN_HOURS = 3

# The weights a teacher's preference may have (REQ-TT-01, D-23).
MIN_PREFERENCE_WEIGHT = 1
MAX_PREFERENCE_WEIGHT = 5

# The reasons an unavailable time may give, or none (REQ-FAC-01, D-35; kept by TimeTable, D-26).
ABSENCE_CATEGORIES = ("leave", "medical", "official duty", "training", "other")

# Version statuses and the allowed changes (REQ-TT-08, REQ-GEN-06): forward one step, or back
# to draft when the registrar rejects a submitted version (D-29, lock L55(c)). Core's
# `change_status` reads this table.
DRAFT = "draft"
SUBMITTED = "submitted"
APPROVED = "approved"
PUBLISHED = "published"
VERSION_TRANSITIONS = {
    DRAFT: {SUBMITTED},
    SUBMITTED: {APPROVED, DRAFT},
    APPROVED: {PUBLISHED},
}

# Stands for "the whole section" where a laboratory group name is expected.
WHOLE_SECTION = "*"


@dataclass(frozen=True)
class Group:
    """A whole section (lab_group is None) or one of its laboratory groups. `name` is the short
    name people use, such as "B" or "B1"; a split names its groups from it (REQ-TT-07)."""

    key: str
    section: str
    size: int
    lab_group: str | None = None
    name: str = ""


@dataclass(frozen=True)
class Course:
    key: str
    room_type: str
    hours_per_week: int


@dataclass(frozen=True)
class Room:
    key: str
    room_type: str
    capacity: int


@dataclass(frozen=True)
class Teacher:
    """A teacher in the planning inputs. Faculty gives the key, the qualified courses, the
    weekly limit, the approved assignments and the load exception (decision note 001, call 8);
    TimeTable stores the teachers' unavailable times and preferences itself (D18, D-26, lock
    L55(n)): the unavailable times are `unavailable` here, the preferences go to
    `Snapshot.preferences`.

    `load` is the load of docs/02 §7.1: approved assignments plus other duties, never meetings
    (D-12, lock L75). `assigned` holds the (course, group) pairs of those approved assignments.
    `unavailable` holds (day, period) cells. `load_exception` is True while an approved load
    exception is active (REQ-FAC-03).
    """

    key: str
    qualified_courses: frozenset[str]
    weekly_limit: int
    load: int = 0
    assigned: frozenset[tuple[str, str]] = frozenset()
    unavailable: frozenset[tuple[int, int]] = frozenset()
    load_exception: bool = False


@dataclass(frozen=True)
class Slot:
    """One weekly time slot (REQ-GEN-11). `period` is its place in the day, from 0."""

    key: str
    day: int
    period: int
    starts_at: time
    ends_at: time


@dataclass(frozen=True)
class Preference:
    """REQ-TT-01, D-23: a teacher's wish not to teach in the slot at (day, period), with a weight
    of 1 to 5 (`preference_problems` checks it)."""

    teacher: str
    day: int
    period: int
    weight: int


@dataclass(frozen=True)
class Meeting:
    key: str
    group: str
    course: str
    teacher: str
    room: str
    day: int
    start: int
    hours: int

    def cells(self) -> list[tuple[int, int]]:
        """The (day, period) cells this meeting occupies."""
        return [(self.day, period) for period in range(self.start, self.start + self.hours)]


@dataclass
class Conflict:
    """REQ-TT-05: a code, the meetings involved (sorted keys) and the numbers to show."""

    code: str
    meetings: tuple[str, ...]
    details: dict[str, int | str]


@dataclass
class Problem:
    """REQ-TT-02: one failed input check, with the numbers to show."""

    code: str
    details: dict[str, int | str]


@dataclass(frozen=True)
class GroupCourse:
    """REQ-TT-01: a course that a group must be taught this term."""

    group: str
    course: str


@dataclass
class VersionChanges:
    """Meetings only in the old version (removed) and only in the new one (added)."""

    removed: list[Meeting]
    added: list[Meeting]


@dataclass(frozen=True)
class VersionInfo:
    number: int
    status: str
    published_at: datetime | None = None


# --- Checker (REQ-TT-05, TR-ALG-05) ---------------------------------------------------------


def share_students(a: Group, b: Group) -> bool:
    """Do two groups have students in common? A whole section shares with each of its own
    laboratory groups (AC-TT-06); two different laboratory groups of a section do not."""
    if a.section != b.section:
        return False
    return a.lab_group is None or b.lab_group is None or a.lab_group == b.lab_group


def first_shared_cell(a: Meeting, b: Meeting) -> tuple[int, int] | None:
    shared = set(a.cells()) & set(b.cells())
    return min(shared) if shared else None


def room_capacity_conflict(meeting: Meeting, group: Group, room: Room) -> Conflict | None:
    """Hard rule: room capacity >= group size."""
    if group.size <= room.capacity:
        return None
    return Conflict(
        ROOM_CAPACITY,
        (meeting.key,),
        {"room": room.key, "needed": group.size, "available": room.capacity},
    )


def teacher_totals(meetings: Sequence[Meeting], teachers: Sequence[Teacher]) -> dict[str, int]:
    """Weekly hours per teacher for the limit rule: faculty's load (D-12) plus the hours of this
    version's meetings that no approved assignment of that teacher covers yet, which the head
    would still have to record (docs/02 §10, step 7)."""
    teacher_by_key = {teacher.key: teacher for teacher in teachers}
    totals = {teacher.key: teacher.load for teacher in teachers}
    for meeting in meetings:
        if (meeting.course, meeting.group) not in teacher_by_key[meeting.teacher].assigned:
            totals[meeting.teacher] += meeting.hours
    return totals


def check(
    meetings: Sequence[Meeting],
    groups: Sequence[Group],
    courses: Sequence[Course],
    teachers: Sequence[Teacher],
    rooms: Sequence[Room],
) -> list[Conflict]:
    """Every hard rule of docs/02 §6.1 on one version, sorted by code and meetings."""
    group_by_key = {group.key: group for group in groups}
    course_by_key = {course.key: course for course in courses}
    teacher_by_key = {teacher.key: teacher for teacher in teachers}
    room_by_key = {room.key: room for room in rooms}
    ordered = sorted(meetings, key=lambda meeting: meeting.key)
    conflicts: list[Conflict] = []

    # One teacher, one room and one student group in one place at a time.
    for index, a in enumerate(ordered):
        for b in ordered[index + 1 :]:
            cell = first_shared_cell(a, b)
            if cell is None:
                continue
            day, period = cell
            pair = (a.key, b.key)
            if a.teacher == b.teacher:
                details: dict[str, int | str] = {"teacher": a.teacher, "day": day, "period": period}
                conflicts.append(Conflict(TEACHER_CLASH, pair, details))
            if a.room == b.room:
                details = {"room": a.room, "day": day, "period": period}
                conflicts.append(Conflict(ROOM_CLASH, pair, details))
            group_a, group_b = group_by_key[a.group], group_by_key[b.group]
            if share_students(group_a, group_b):
                details = {"section": group_a.section, "day": day, "period": period}
                conflicts.append(Conflict(GROUP_CLASH, pair, details))

    # Rules for each meeting on its own.
    for meeting in ordered:
        course = course_by_key[meeting.course]
        teacher = teacher_by_key[meeting.teacher]
        room = room_by_key[meeting.room]
        capacity = room_capacity_conflict(meeting, group_by_key[meeting.group], room)
        if capacity is not None:
            conflicts.append(capacity)
        if room.room_type != course.room_type:
            details = {"room": room.key, "needed": course.room_type, "available": room.room_type}
            conflicts.append(Conflict(ROOM_TYPE, (meeting.key,), details))
        if course.key not in teacher.qualified_courses:
            details = {"teacher": teacher.key, "course": course.key}
            conflicts.append(Conflict(NOT_QUALIFIED, (meeting.key,), details))
        busy = [cell for cell in meeting.cells() if cell in teacher.unavailable]
        if busy:
            details = {"teacher": teacher.key, "day": busy[0][0], "period": busy[0][1]}
            conflicts.append(Conflict(TEACHER_UNAVAILABLE, (meeting.key,), details))

    # The teacher stays within the weekly hour limit, unless a load exception is active.
    totals = teacher_totals(ordered, teachers)
    for teacher_key in sorted({meeting.teacher for meeting in ordered}):
        limit = teacher_by_key[teacher_key].weekly_limit
        if totals[teacher_key] > limit and not teacher_by_key[teacher_key].load_exception:
            own = tuple(meeting.key for meeting in ordered if meeting.teacher == teacher_key)
            details = {"teacher": teacher_key, "total": totals[teacher_key], "limit": limit}
            conflicts.append(Conflict(LOAD_LIMIT, own, details))

    return sorted(conflicts, key=lambda conflict: (conflict.code, conflict.meetings))


def section_capacity_conflicts(
    section: str, meetings: Sequence[Meeting], groups: Sequence[Group], rooms: Sequence[Room]
) -> list[Conflict]:
    """REQ-TT-09: the capacity rule for the meetings of one section and its laboratory groups."""
    group_by_key = {group.key: group for group in groups}
    room_by_key = {room.key: room for room in rooms}
    conflicts = []
    for meeting in sorted(meetings, key=lambda meeting: meeting.key):
        group = group_by_key[meeting.group]
        if group.section != section:
            continue
        conflict = room_capacity_conflict(meeting, group, room_by_key[meeting.room])
        if conflict is not None:
            conflicts.append(conflict)
    return conflicts


def check_move(
    meetings: Sequence[Meeting],
    moved: Meeting,
    groups: Sequence[Group],
    courses: Sequence[Course],
    teachers: Sequence[Teacher],
    rooms: Sequence[Room],
) -> list[Conflict]:
    """REQ-TT-06: the conflicts a hand move causes for the moved meeting that it did not have
    before. An empty list means the move is allowed; otherwise these are the reasons."""
    before = [
        c for c in check(meetings, groups, courses, teachers, rooms) if moved.key in c.meetings
    ]
    after_move = [moved if meeting.key == moved.key else meeting for meeting in meetings]
    after = check(after_move, groups, courses, teachers, rooms)
    return [c for c in after if moved.key in c.meetings and c not in before]


# --- Pre-check (REQ-TT-02, TR-ALG-02) -------------------------------------------------------


def precheck(
    needs: Sequence[GroupCourse],
    groups: Sequence[Group],
    courses: Sequence[Course],
    teachers: Sequence[Teacher],
    rooms: Sequence[Room],
    locked: Sequence[Meeting],
    days: int,
    periods_per_day: int,
) -> list[Problem]:
    """Input checks before generation. Any problem means generation must not start."""
    group_by_key = {group.key: group for group in groups}
    course_by_key = {course.key: course for course in courses}
    room_by_key = {room.key: room for room in rooms}
    problems = []

    # TR-ALG-02: per room type, demand (course hours x groups) against supply
    # (rooms x slots x days, minus locked meetings).
    demand: Counter[str] = Counter()
    for need in needs:
        course = course_by_key[need.course]
        demand[course.room_type] += course.hours_per_week
    for room_type in sorted(demand):
        room_count = sum(1 for room in rooms if room.room_type == room_type)
        locked_hours = sum(m.hours for m in locked if room_by_key[m.room].room_type == room_type)
        supply = room_count * periods_per_day * days - locked_hours
        if demand[room_type] > supply:
            details: dict[str, int | str] = {
                "room_type": room_type,
                "needed": demand[room_type],
                "available": supply,
            }
            problems.append(Problem(ROOM_HOURS, details))

    # At least one qualified teacher per course.
    for course_key in sorted({need.course for need in needs}):
        if not any(course_key in teacher.qualified_courses for teacher in teachers):
            problems.append(Problem(NO_QUALIFIED_TEACHER, {"course": course_key}))

    # A room large enough for every group, among the rooms of the type its course needs.
    pairs = {(need.group, course_by_key[need.course].room_type) for need in needs}
    for group_key, room_type in sorted(pairs):
        size = group_by_key[group_key].size
        largest = max((room.capacity for room in rooms if room.room_type == room_type), default=0)
        if largest < size:
            details = {
                "group": group_key,
                "room_type": room_type,
                "needed": size,
                "available": largest,
            }
            problems.append(Problem(NO_ROOM_LARGE_ENOUGH, details))

    return problems


# --- Room and slot input checks (REQ-GEN-11, PDF p16 E) ---------------------------------------

SLOT_OVERLAP = "SLOT_OVERLAP"
SLOT_TIMES = "SLOT_TIMES"


def room_problems(capacity: int) -> list[str]:
    """REQ-GEN-11: a room's capacity is above 0. Returns the names of the fields in error."""
    return [] if capacity > 0 else ["capacity"]


def preference_problems(weight: int) -> list[str]:
    """REQ-TT-01, D-23: a preference's weight is 1 to 5. Returns the names of the fields in
    error."""
    return [] if MIN_PREFERENCE_WEIGHT <= weight <= MAX_PREFERENCE_WEIGHT else ["weight"]


def unavailable_time_problems(reason_category: str) -> list[str]:
    """REQ-FAC-01, D-35: the reason for an unavailable time is one of the absence categories,
    never free text; "" (no reason) is allowed. Moved here from faculty with the data (D-26)."""
    if reason_category == "" or reason_category in ABSENCE_CATEGORIES:
        return []
    return ["reason_category"]


def slot_problems(slots: Sequence[Slot]) -> list[Problem]:
    """REQ-GEN-11: every slot ends after it starts, and two slots of one day do not overlap.
    Slots that only touch (one ends at 11:00, the next starts at 11:00) do not overlap."""
    ordered = sorted(slots, key=lambda slot: (slot.day, slot.starts_at, slot.key))
    problems = []
    for slot in ordered:
        if slot.ends_at <= slot.starts_at:
            problems.append(Problem(SLOT_TIMES, {"slot": slot.key}))
    for index, a in enumerate(ordered):
        for b in ordered[index + 1 :]:
            if a.day == b.day and b.starts_at < a.ends_at and a.starts_at < b.ends_at:
                problems.append(Problem(SLOT_OVERLAP, {"first": a.key, "second": b.key}))
    return problems


# --- Penalty (docs/02 §6.1) and version comparison ------------------------------------------


def penalty(
    changed_meetings: int, long_teacher_runs: int, student_gaps: int, unmet_preferences: int
) -> int:
    """The soft-rule penalty of docs/02 §6.1; lower is better."""
    return (
        CHANGE_WEIGHT * changed_meetings
        + LONG_RUN_WEIGHT * long_teacher_runs
        + GAP_WEIGHT * student_gaps
        + PREFERENCE_WEIGHT * unmet_preferences
    )


def joined_periods(slots: Sequence[Slot]) -> set[tuple[int, int]]:
    """The (day, period) of every slot that the next slot of the same day follows with no
    break: the next slot starts at the clock time this one ends (docs/02 §13 slot grid)."""
    starts = {(slot.day, slot.period): slot.starts_at for slot in slots}
    return {
        (slot.day, slot.period)
        for slot in slots
        if starts.get((slot.day, slot.period + 1)) == slot.ends_at
    }


def count_long_teacher_runs(
    meetings: Sequence[Meeting], slots: Sequence[Slot] | None = None
) -> int:
    """Teacher runs longer than LONG_RUN_HOURS: periods taught in a row, per teacher and day.

    With `slots`, a period continues a run only when its slot starts at the clock time the
    slot before it ends, so a break ends a run (docs/02 §6.1 and §13). Without `slots`, every
    period follows the one before it with no break.
    """
    joined = None if slots is None else joined_periods(slots)
    busy: dict[tuple[str, int], set[int]] = {}
    for meeting in meetings:
        periods = busy.setdefault((meeting.teacher, meeting.day), set())
        periods.update(range(meeting.start, meeting.start + meeting.hours))
    long_runs = 0
    for (_, day), periods in busy.items():
        run = 0
        previous = -2  # before the first period, so the first period starts a new run
        for period in sorted(periods):
            follows = period == previous + 1 and (joined is None or (day, previous) in joined)
            run = run + 1 if follows else 1
            if run == LONG_RUN_HOURS + 1:  # count each run once, when it first gets too long
                long_runs += 1
            previous = period
    return long_runs


def count_student_gaps(meetings: Sequence[Meeting], groups: Sequence[Group]) -> int:
    """Free gaps in a student's day (docs/02 §6.1, third penalty term).

    Students are counted per laboratory group, or per whole section when it has none: their day
    holds the section's meetings and their own group's meetings. A gap is a run of free periods
    between two busy ones on one day.
    """
    group_by_key = {group.key: group for group in groups}
    labs: dict[str, list[str]] = {}
    for group in groups:
        if group.lab_group is not None:
            labs.setdefault(group.section, []).append(group.lab_group)
    busy: dict[tuple[str, str, int], set[int]] = {}
    for meeting in meetings:
        group = group_by_key[meeting.group]
        if group.lab_group is not None:
            students = [group.lab_group]
        else:
            students = labs.get(group.section, [WHOLE_SECTION])
        for student in students:
            periods = busy.setdefault((group.section, student, meeting.day), set())
            periods.update(range(meeting.start, meeting.start + meeting.hours))
    gaps = 0
    for periods in busy.values():
        ordered = sorted(periods)
        gaps += sum(1 for a, b in zip(ordered, ordered[1:], strict=False) if b > a + 1)
    return gaps


def unmet_preference_weight(meetings: Sequence[Meeting], preferences: Sequence[Preference]) -> int:
    """docs/02 §6.1 fourth term (D-23): the weights of the preferences not met, added up. A
    preference is not met when its teacher has a meeting in its slot."""
    taught = {(m.teacher, day, period) for m in meetings for day, period in m.cells()}
    return sum(p.weight for p in preferences if (p.teacher, p.day, p.period) in taught)


def placement(meeting: Meeting) -> tuple[str, str, str, str, int, int, int]:
    """What a meeting is, without its key (keys change when a version is copied)."""
    return (
        meeting.group,
        meeting.course,
        meeting.teacher,
        meeting.room,
        meeting.day,
        meeting.start,
        meeting.hours,
    )


def only_in_first(first: Sequence[Meeting], second: Sequence[Meeting]) -> list[Meeting]:
    """Meetings of `first` with no identical meeting in `second`, by key."""
    unmatched = Counter(placement(meeting) for meeting in second)
    result = []
    for meeting in sorted(first, key=lambda meeting: meeting.key):
        if unmatched[placement(meeting)] > 0:
            unmatched[placement(meeting)] -= 1
        else:
            result.append(meeting)
    return result


def compare_versions(old: Sequence[Meeting], new: Sequence[Meeting]) -> VersionChanges:
    """REQ-TT-08: what changed between two versions."""
    return VersionChanges(removed=only_in_first(old, new), added=only_in_first(new, old))


def count_changed_meetings(draft: Sequence[Meeting], published: Sequence[Meeting]) -> int:
    """Meetings of the draft that differ from the published version (first penalty term,
    and the change count of AC-TT-03)."""
    return len(compare_versions(old=published, new=draft).added)


def changed_cells(loaded: Sequence[Meeting], saved: Sequence[Meeting]) -> list[tuple[int, int]]:
    """REQ-TT-10: the (day, period) cells that differ between what a coordinator loaded and
    what was saved since."""
    changes = compare_versions(old=loaded, new=saved)
    cells = {cell for meeting in changes.removed + changes.added for cell in meeting.cells()}
    return sorted(cells)


def affected_by_changes(changes: VersionChanges) -> tuple[list[str], list[str]]:
    """REQ-TT-11: the groups and teachers of the changed meetings, as (groups, teachers)."""
    meetings = changes.removed + changes.added
    groups = sorted({meeting.group for meeting in meetings})
    teachers = sorted({meeting.teacher for meeting in meetings})
    return groups, teachers


# --- Solver (REQ-TT-03, REQ-TT-04, TR-ARC-07, TR-ALG-03) ---------------------------------------
# TR-ALG-05: nothing in this part or in the repair calls the checker.

# Why `solve` stopped (statistics of TR-ARC-07).
PLACED_ALL = "placed_all"
NO_MORE_CHOICES = "no_more_choices"
STEP_LIMIT = "step_limit"
TIME_LIMIT = "time_limit"


@dataclass(frozen=True)
class ToPlace:
    """A meeting the solver must place; it chooses the day, the start and the room."""

    key: str
    group: str
    course: str
    teacher: str
    hours: int


@dataclass
class Snapshot:
    """TR-ARC-07 input. `fixed` meetings never move: locked meetings, and in a repair the
    meetings it keeps. `baseline` is the version that changed meetings are counted against: the
    published version, or in a repair the draft under repair (D-12); None counts no changes.
    `preferences` are the teachers' slots to avoid (REQ-TT-01, D-23), for the fourth penalty
    term."""

    groups: list[Group]
    courses: list[Course]
    teachers: list[Teacher]
    rooms: list[Room]
    slots: list[Slot]
    fixed: list[Meeting]
    to_place: list[ToPlace]
    baseline: list[Meeting] | None = None
    preferences: list[Preference] = field(default_factory=list)


@dataclass(frozen=True)
class SolveOptions:
    """`clock` returns seconds; the service passes `time.monotonic`. `seed` is part of the
    shared interface (TR-NFR-08); the backtracking solver makes no random choices, so every
    seed gives the same result."""

    clock: Callable[[], float]
    time_limit_seconds: float = 60  # REQ-TT-04, TR-NFR-02
    max_steps: int = 20_000  # REQ-TT-03: a fixed number of steps
    seed: int = 0
    # L55(g): called with (placed, total) meetings every `progress_every` placements and at
    # the end; the generation job writes these numbers to core's progress table.
    progress: Callable[[int, int], None] | None = None
    progress_every: int = 200


@dataclass
class SolveResult:
    """TR-ARC-07 output: placed and unplaced meetings, the penalty of the whole version (fixed
    and placed meetings) and the statistics: placements tried and why the search stopped."""

    placed: list[Meeting]
    unplaced: list[ToPlace]
    penalty: int
    steps: int
    stopped_by: str


def start_cells(slots: Sequence[Slot], hours: int) -> list[tuple[int, int]]:
    """(day, period) where a meeting of `hours` slots can start: every next slot begins when the
    one before it ends, so a two-hour meeting never spans a break."""
    slot_at = {(slot.day, slot.period): slot for slot in slots}
    starts = []
    for day, period in sorted(slot_at):
        # The slot itself and the next `hours - 1` slots of the day (None where there is none).
        run = [slot_at.get((day, period + offset)) for offset in range(hours)]
        together = True
        for first, second in zip(run, run[1:], strict=False):
            if first is None or second is None or first.ends_at != second.starts_at:
                together = False
        if together:
            starts.append((day, period))
    return starts


def suitable_rooms(item: ToPlace, snapshot: Snapshot) -> list[Room]:
    """Rooms of the course's type that hold the group, by key."""
    room_type = next(c.room_type for c in snapshot.courses if c.key == item.course)
    size = next(g.size for g in snapshot.groups if g.key == item.group)
    rooms = [r for r in snapshot.rooms if r.room_type == room_type and r.capacity >= size]
    return sorted(rooms, key=lambda room: room.key)


def student_units(group: Group, groups: Sequence[Group]) -> set[tuple[str, str]]:
    """The solver's own view of who sits in a meeting (TR-ALG-05): a laboratory group is one
    unit; a whole section is the section itself plus every one of its laboratory groups."""
    if group.lab_group is not None:
        return {(group.section, group.lab_group)}
    units = {(group.section, WHOLE_SECTION)}
    for other in groups:
        if other.section == group.section and other.lab_group is not None:
            units.add((group.section, other.lab_group))
    return units


class Busy:
    """The cells the solver has already given away: per (day, period), which teachers, rooms
    and student units are taken."""

    def __init__(self, snapshot: Snapshot) -> None:
        self.unavailable = {t.key: t.unavailable for t in snapshot.teachers}
        self.units = {g.key: student_units(g, snapshot.groups) for g in snapshot.groups}
        self.teachers: set[tuple[str, int, int]] = set()
        self.rooms: set[tuple[str, int, int]] = set()
        self.students: set[tuple[str, str, int, int]] = set()

    def fits(self, meeting: Meeting) -> bool:
        """Is every cell of the meeting free for its teacher, its room and its students, and is
        the teacher available there?"""
        for day, period in meeting.cells():
            if (day, period) in self.unavailable[meeting.teacher]:
                return False
            if (meeting.teacher, day, period) in self.teachers:
                return False
            if (meeting.room, day, period) in self.rooms:
                return False
            for section, unit in self.units[meeting.group]:
                if (section, unit, day, period) in self.students:
                    return False
        return True

    def add(self, meeting: Meeting) -> None:
        for day, period in meeting.cells():
            self.teachers.add((meeting.teacher, day, period))
            self.rooms.add((meeting.room, day, period))
            for section, unit in self.units[meeting.group]:
                self.students.add((section, unit, day, period))

    def remove(self, meeting: Meeting) -> None:
        for day, period in meeting.cells():
            self.teachers.discard((meeting.teacher, day, period))
            self.rooms.discard((meeting.room, day, period))
            for section, unit in self.units[meeting.group]:
                self.students.discard((section, unit, day, period))


def version_penalty(
    meetings: Sequence[Meeting],
    groups: Sequence[Group],
    baseline: Sequence[Meeting] | None,
    slots: Sequence[Slot],
    preferences: Sequence[Preference] = (),
) -> int:
    """The docs/02 §6.1 penalty of a whole version, with all four terms. The slots tell where
    the breaks are, which end a teacher's run."""
    changed = 0 if baseline is None else count_changed_meetings(draft=meetings, published=baseline)
    long_runs = count_long_teacher_runs(meetings, slots)
    gaps = count_student_gaps(meetings, groups)
    unmet = unmet_preference_weight(meetings, preferences)
    return penalty(changed, long_runs, gaps, unmet_preferences=unmet)


def placement_order(snapshot: Snapshot) -> list[ToPlace]:
    """REQ-TT-03: the most constrained meetings first: fewest possible rooms, then fewest
    qualified teachers, then the largest group. The key keeps ties in a fixed order."""
    size = {group.key: group.size for group in snapshot.groups}

    def difficulty(item: ToPlace) -> tuple[int, int, int, str]:
        rooms = len(suitable_rooms(item, snapshot))
        teachers = sum(1 for t in snapshot.teachers if item.course in t.qualified_courses)
        return (rooms, teachers, -size[item.group], item.key)

    return sorted(snapshot.to_place, key=difficulty)


def cells_for(item: ToPlace, snapshot: Snapshot) -> list[Meeting]:
    """The item placed at every start cell in every suitable room, by day, start and room key,
    whether the cell is free or not."""
    return [
        Meeting(item.key, item.group, item.course, item.teacher, room.key, day, start, item.hours)
        for day, start in start_cells(snapshot.slots, item.hours)
        for room in suitable_rooms(item, snapshot)
    ]


def choices(
    item: ToPlace, snapshot: Snapshot, busy: Busy, placed: Sequence[Meeting]
) -> list[Meeting]:
    """Every allowed cell and room for the item, lowest penalty first. Ties go in a fixed order:
    day, then start, then room key (docs/02 §13, AC-TT-03)."""
    scored = []
    for option in cells_for(item, snapshot):
        if busy.fits(option):
            version = [*snapshot.fixed, *placed, option]
            score = version_penalty(
                version, snapshot.groups, snapshot.baseline, snapshot.slots, snapshot.preferences
            )
            scored.append((score, option.day, option.start, option.room, option))
    scored.sort(key=lambda entry: (entry[0], entry[1], entry[2], entry[3]))
    return [entry[4] for entry in scored]


def solve(snapshot: Snapshot, options: SolveOptions) -> SolveResult:
    """TR-ARC-07, TR-ALG-03: backtracking.

    Meetings are taken in `placement_order`, and each goes into its lowest-penalty allowed
    cell. When a meeting has no allowed cell left, the last placed meeting is undone and its
    next cell is tried. The search stops when every meeting is placed, when no choice is left,
    after `max_steps` placements, or at the time limit (REQ-TT-04). The best draft found (the
    most meetings placed) is kept, the meetings that still fit after it are added, and the rest
    are listed as unplaced.
    """
    started = options.clock()
    busy = Busy(snapshot)
    for meeting in snapshot.fixed:
        busy.add(meeting)
    order = placement_order(snapshot)
    # A meeting with no allowed cell next to the fixed meetings alone can never be placed.
    todo = [item for item in order if choices(item, snapshot, busy, [])]

    placed: list[Meeting] = []
    untried: list[list[Meeting]] = []  # for each placed meeting, the cells not tried yet
    best: list[Meeting] = []
    steps = 0
    stopped_by = PLACED_ALL
    while len(placed) < len(todo):
        if steps >= options.max_steps:
            stopped_by = STEP_LIMIT
            break
        if options.clock() - started >= options.time_limit_seconds:
            stopped_by = TIME_LIMIT
            break
        depth = len(placed)
        if len(untried) == depth:  # first visit at this depth
            untried.append(choices(todo[depth], snapshot, busy, placed))
        if untried[depth]:
            meeting = untried[depth].pop(0)
            busy.add(meeting)
            placed.append(meeting)
            steps += 1
            if len(placed) > len(best):
                best = list(placed)
            if options.progress and steps % options.progress_every == 0:
                options.progress(len(best), len(order))
        else:  # nothing left here: undo the last placed meeting and try its next cell
            untried.pop()
            if not placed:
                stopped_by = NO_MORE_CHOICES
                break
            busy.remove(placed.pop())

    # REQ-TT-04: start again from the best draft, add what still fits, list the rest.
    busy = Busy(snapshot)
    for meeting in [*snapshot.fixed, *best]:
        busy.add(meeting)
    result = list(best)
    unplaced = []
    done = {meeting.key for meeting in best}
    for item in order:
        if item.key in done:
            continue
        found = choices(item, snapshot, busy, result)
        if found:
            busy.add(found[0])
            result.append(found[0])
        else:
            unplaced.append(item)
    if options.progress:
        options.progress(len(result), len(order))
    whole_version = [*snapshot.fixed, *result]
    return SolveResult(
        placed=sorted(result, key=lambda meeting: meeting.key),
        unplaced=sorted(unplaced, key=lambda item: item.key),
        penalty=version_penalty(
            whole_version, snapshot.groups, snapshot.baseline, snapshot.slots, snapshot.preferences
        ),
        steps=steps,
        stopped_by=stopped_by,
    )


@dataclass(frozen=True)
class Teaching:
    """REQ-TT-01, lock L55(j): an approved teaching assignment of the term, in planning keys:
    `teacher` teaches `course` to `group` for `hours` a week, in meetings of `meeting_hours`
    slots (the course's consecutive hours; faculty refuses hours that are not a multiple)."""

    course: str
    group: str
    teacher: str
    hours: int
    meeting_hours: int


def meetings_to_place(teaching: Sequence[Teaching], draft: Sequence[Meeting]) -> list[ToPlace]:
    """REQ-TT-01, lock L55(j), gates addendum 15 T2: what generation adds to a draft, whose own
    meetings stay fixed. Each approved assignment needs hours / meeting_hours meetings of
    `meeting_hours` slots with its teacher, less the draft's meetings of that course and group
    (whoever teaches them), never below 0. Keys `<group>|<course>|<n>` keep a fixed order
    (TR-NFR-08)."""
    have = Counter((meeting.course, meeting.group) for meeting in draft)
    items = []
    for t in sorted(teaching, key=lambda t: (t.group, t.course)):
        missing = t.hours // t.meeting_hours - have[(t.course, t.group)]
        items += [
            ToPlace(f"{t.group}|{t.course}|{n}", t.group, t.course, t.teacher, t.meeting_hours)
            for n in range(1, missing + 1)
        ]
    return items


# --- Repair (REQ-TT-07, TR-ALG-04, D-12) ---------------------------------------------------------

# Reasons why no repair exists (REQ-TT-07), next to ROOM_CAPACITY, NOT_QUALIFIED and LOAD_LIMIT.
NO_FREE_CELL = "NO_FREE_CELL"
MAX_CHANGES = "MAX_CHANGES"
SEARCH_LIMIT = "SEARCH_LIMIT"  # the step or time limit stopped the search before any version


@dataclass
class RepairPlan:
    """What a repair takes out of the draft (TR-ALG-04).

    `moving`: meetings of the selected conflicts that keep their group. `removed`: meetings
    split into laboratory groups; `new` replaces them, one meeting per new group in `new_groups`,
    with the old meeting's teacher until faculty's D-12 rule has chosen. `problems`: why no
    repair exists, with numbers.
    """

    moving: list[Meeting]
    removed: list[Meeting]
    new_groups: list[Group]
    new: list[ToPlace]
    problems: list[Problem]


@dataclass
class RepairResult:
    """REQ-TT-07: the repaired version (empty when no repair exists), before and after against
    the draft under repair (D-12), the number of changed meetings, the penalty, and the reasons
    when no repair exists."""

    meetings: list[Meeting]
    changes: VersionChanges
    changed: int
    penalty: int
    problems: list[Problem]


def split_sizes(size: int, capacity: int) -> list[int]:
    """REQ-TT-07: the fewest laboratory groups that each fit `capacity`, as equal as possible;
    the first groups take one student more. 34 in rooms of 30 gives 17 and 17."""
    count = math.ceil(size / capacity)
    base, extra = divmod(size, count)
    return [base + 1 if number < extra else base for number in range(count)]


def shared_sizes(size: int, count: int) -> list[int]:
    """Lock L55(b), gates addendum 16 T7: `size` students shared over `count` laboratory
    groups, as equal as possible with the first groups taking one more (the sharing of
    `split_sizes`). No groups give no sizes."""
    if count == 0:
        return []
    base, extra = divmod(size, count)
    return [base + 1 if number < extra else base for number in range(count)]


def short_section_name(name: str) -> str:
    """Gates addendum 15 T1: the last word of a section's name ("Section B" gives "B"), from
    which a split names its laboratory groups ("B1", "B2")."""
    words = name.split()
    return words[-1] if words else ""


def fill_lab_groups(student_ids: Sequence[str], labels: Sequence[str]) -> dict[str, list[str]]:
    """REQ-GEN-01, docs/03 §3.2 `lab_group_member`: a split section's students, given in
    student-number order, go to its laboratory groups (`labels` in name order) in that order,
    as equal as possible with the first groups taking one more (`shared_sizes`, as
    `split_sizes` sizes them). No labels give no groups."""
    groups: dict[str, list[str]] = {}
    start = 0
    for label, size in zip(labels, shared_sizes(len(student_ids), len(labels)), strict=True):
        groups[label] = list(student_ids[start : start + size])
        start += size
    return groups


def plan_repair(
    draft: Sequence[Meeting],
    selected: Sequence[Conflict],
    allow_split: bool,
    groups: Sequence[Group],
    courses: Sequence[Course],
    rooms: Sequence[Room],
) -> RepairPlan:
    """TR-ALG-04: take out only the meetings of the selected conflicts. With `allow_split`, a
    whole section larger than every room of its course's type is split into laboratory groups;
    without it, that meeting cannot be repaired (ROOM_CAPACITY, with both numbers)."""
    keys = {key for conflict in selected for key in conflict.meetings}
    group_by_key = {group.key: group for group in groups}
    course_by_key = {course.key: course for course in courses}
    plan = RepairPlan(moving=[], removed=[], new_groups=[], new=[], problems=[])
    for meeting in sorted(draft, key=lambda meeting: meeting.key):
        if meeting.key not in keys:
            continue
        group = group_by_key[meeting.group]
        room_type = course_by_key[meeting.course].room_type
        largest = max((room.capacity for room in rooms if room.room_type == room_type), default=0)
        if group.size <= largest:
            plan.moving.append(meeting)
        elif allow_split and group.lab_group is None and largest > 0:
            plan.removed.append(meeting)
            for number, size in enumerate(split_sizes(group.size, largest), start=1):
                label = f"{group.name or group.key}{number}"
                lab = Group(
                    f"{group.key}/{label}", group.section, size, lab_group=label, name=label
                )
                if lab not in plan.new_groups:
                    plan.new_groups.append(lab)
                plan.new.append(
                    ToPlace(
                        f"{meeting.key}/{label}",
                        lab.key,
                        meeting.course,
                        meeting.teacher,
                        meeting.hours,
                    )
                )
        else:
            details: dict[str, int | str] = {
                "group": group.key,
                "needed": group.size,
                "available": largest,
            }
            plan.problems.append(Problem(ROOM_CAPACITY, details))
    return plan


def stays_allowed(snapshot: Snapshot, meeting: Meeting) -> bool:
    """May this meeting of a selected conflict keep its room: is the room of its course's type,
    and does it hold the group? Whether the cell is free is the search's own check (`Busy`)."""
    item = ToPlace(meeting.key, meeting.group, meeting.course, meeting.teacher, meeting.hours)
    return meeting.room in [room.key for room in suitable_rooms(item, snapshot)]


def repair_cells(item: ToPlace, snapshot: Snapshot, current: Meeting | None) -> list[Meeting]:
    """The cells the repair search tries for one meeting, in its fixed order: a meeting of the
    selected conflicts (`current`) first where it is, if it may keep its room; then every start
    cell and suitable room by day, start and room key (`cells_for`)."""
    cells = cells_for(item, snapshot)
    if current is None or not stays_allowed(snapshot, current):
        return cells
    return [current, *(cell for cell in cells if cell != current)]


def best_repair(
    snapshot: Snapshot, current: Sequence[Meeting], options: SolveOptions
) -> SolveResult:
    """TR-ALG-04, L32: the exact repair search, with the result of `solve` (TR-ARC-07).

    It tries every combination of allowed cells for the meetings in `snapshot.to_place`, next to
    the fixed meetings, and keeps the version with the fewest meetings changed against
    `snapshot.baseline` (the draft under repair, D-12), then the lowest penalty. `current` holds
    the meetings of the selected conflicts as they are now. Ties keep the first version found:
    meetings in key order, each meeting's cells in `repair_cells` order (TR-NFR-08).

    Placing one more meeting never lowers the number of changed meetings nor the weight of the
    preferences not met, and the other two penalty terms are never below 0. A meeting still to
    place whose unchanged placements (those in the baseline) no longer fit will add one change
    more, because cells only fill up as the search goes deeper. So every version grown from a
    partial one changes at least `least_changed` meetings and scores at least (least_changed,
    5 x least_changed + unmet preference weight); when that is not better than the best version,
    the search goes back.

    It walks like `solve`: when a meeting has no cell left, the last placed meeting is undone and
    its next cell is tried. It stops when every combination is tried (NO_MORE_CHOICES) or at the
    step or time limit, keeping the best version found so far. With no version, `unplaced` holds
    the first meeting, in key order, for which no combination of the meetings before it left a
    free cell. TR-ALG-05: it uses its own record of busy cells, never the checker.
    """
    started = options.clock()
    baseline = snapshot.baseline or []
    items = sorted(snapshot.to_place, key=lambda item: item.key)
    now = {meeting.key: meeting for meeting in current}
    tries = [repair_cells(item, snapshot, now.get(item.key)) for item in items]
    in_baseline = {placement(meeting) for meeting in baseline}
    unchanged = [[cell for cell in cells if placement(cell) in in_baseline] for cells in tries]
    busy = Busy(snapshot)
    for meeting in snapshot.fixed:
        busy.add(meeting)

    placed: list[Meeting] = []
    untried: list[list[Meeting]] = []  # for each placed meeting, the cells not tried yet
    best: list[Meeting] | None = None
    best_score = (0, 0)  # (changed meetings, penalty) of `best`
    deepest = 0  # the most meetings placed at once
    steps = 0
    stopped_by = NO_MORE_CHOICES
    while True:
        depth = len(placed)
        if len(untried) == depth:  # first visit at this depth
            version = [*snapshot.fixed, *placed]
            changed = count_changed_meetings(draft=version, published=baseline)
            # Meetings still to place that can no longer stay unchanged: one change each.
            lost = sum(1 for cells in unchanged[depth:] if not any(busy.fits(c) for c in cells))
            least_changed = changed + lost
            unmet = unmet_preference_weight(version, snapshot.preferences)
            least = (least_changed, penalty(least_changed, 0, 0, unmet))
            if best is not None and least >= best_score:
                untried.append([])  # cannot beat the best version: go back
            elif depth == len(items):  # every meeting placed: a complete version
                score = version_penalty(
                    version, snapshot.groups, baseline, snapshot.slots, snapshot.preferences
                )
                if best is None or (changed, score) < best_score:
                    best, best_score = list(placed), (changed, score)
                untried.append([])
            else:
                untried.append([cell for cell in tries[depth] if busy.fits(cell)])
        if untried[depth]:
            if steps >= options.max_steps:
                stopped_by = STEP_LIMIT
                break
            if options.clock() - started >= options.time_limit_seconds:
                stopped_by = TIME_LIMIT
                break
            meeting = untried[depth].pop(0)
            busy.add(meeting)
            placed.append(meeting)
            steps += 1
            deepest = max(deepest, len(placed))
        else:  # nothing left here: undo the last placed meeting and try its next cell
            untried.pop()
            if not placed:
                break
            busy.remove(placed.pop())

    if best is None:
        return SolveResult([], items[deepest : deepest + 1], 0, steps, stopped_by)
    placed_best = sorted(best, key=lambda meeting: meeting.key)
    return SolveResult(placed_best, [], best_score[1], steps, stopped_by)


def repair_qualification_problems(
    moving: Sequence[Meeting], new: Sequence[ToPlace], teachers: Sequence[Teacher]
) -> list[Problem]:
    """REQ-TT-07: every meeting the repair places has a teacher qualified for its course.

    The repair moves meetings to other cells and rooms; it never changes their teacher, which
    comes from faculty's D-12 rule (`teacher_for`) or stays. So it cannot cure an unqualified
    teacher, and no repair exists: the reason is NOT_QUALIFIED with the meeting, the teacher and
    the course. TR-ALG-05: this is the repair's own check; it never calls the checker.
    """
    qualified = {teacher.key: teacher.qualified_courses for teacher in teachers}
    placed = [(m.key, m.teacher, m.course) for m in moving]
    placed += [(item.key, item.teacher, item.course) for item in new]
    problems = []
    for key, teacher, course in sorted(placed):
        if course not in qualified[teacher]:
            details: dict[str, int | str] = {"meeting": key, "teacher": teacher, "course": course}
            problems.append(Problem(NOT_QUALIFIED, details))
    return problems


def repair_limit_problems(
    untouched: Sequence[Meeting],
    moving: Sequence[Meeting],
    new: Sequence[ToPlace],
    teachers: Sequence[Teacher],
) -> list[Problem]:
    """REQ-TT-07, REQ-FAC-03: every teacher of a meeting the repair places stays within the
    weekly limit, unless a load exception is active.

    A teacher's hours are counted as decision note 010 says: faculty's load (D-12) plus the hours
    of the version's meetings that no approved assignment of that teacher covers. Placing a
    meeting changes its cell, never its hours, so this is known before the search. Teachers who
    get no meeting from the repair are left to the checker before save, like every conflict the
    coordinator did not select (TR-ALG-04). TR-ALG-05: this is the repair's own count; it never
    calls the checker.
    """
    teacher_by_key = {teacher.key: teacher for teacher in teachers}
    totals = {teacher.key: teacher.load for teacher in teachers}
    hours_of = [(m.teacher, m.course, m.group, m.hours) for m in [*untouched, *moving]]
    hours_of += [(item.teacher, item.course, item.group, item.hours) for item in new]
    for teacher_key, course, group, hours in hours_of:
        if (course, group) not in teacher_by_key[teacher_key].assigned:
            totals[teacher_key] += hours

    problems = []
    for teacher_key in sorted({m.teacher for m in moving} | {item.teacher for item in new}):
        teacher = teacher_by_key[teacher_key]
        if totals[teacher_key] > teacher.weekly_limit and not teacher.load_exception:
            details: dict[str, int | str] = {
                "teacher": teacher_key,
                "total": totals[teacher_key],
                "limit": teacher.weekly_limit,
            }
            problems.append(Problem(LOAD_LIMIT, details))
    return problems


def repair(
    draft: Sequence[Meeting],
    plan: RepairPlan,
    teacher_for: Mapping[str, str],
    groups: Sequence[Group],
    courses: Sequence[Course],
    teachers: Sequence[Teacher],
    rooms: Sequence[Room],
    slots: Sequence[Slot],
    max_changes: int | None,
    options: SolveOptions,
    preferences: Sequence[Preference] = (),
) -> RepairResult:
    """REQ-TT-07, TR-ALG-04: re-place the plan's meetings with the fewest changed meetings, then
    the lowest penalty, counted against the draft under repair (D-12), exactly (`best_repair`,
    L32).

    `teacher_for` maps a meeting key to the teacher that faculty's D-12 rule chose (the service
    asks faculty); a meeting not in it keeps its teacher. The repair never records assignments:
    the head does that afterwards (D-12). If a teacher of a meeting it places is not qualified
    for the course, or would pass the weekly limit, no repair exists and the reasons are
    NOT_QUALIFIED (meeting, teacher, course) and LOAD_LIMIT (total and limit) (REQ-TT-07).
    `preferences` feed the fourth penalty term (D-23).
    """
    nothing = VersionChanges(removed=[], added=[])
    if plan.problems:
        return RepairResult([], nothing, 0, 0, plan.problems)
    known = {group.key for group in groups}
    all_groups = [*groups, *(g for g in plan.new_groups if g.key not in known)]
    taken_out = {meeting.key for meeting in [*plan.moving, *plan.removed]}
    untouched = [meeting for meeting in draft if meeting.key not in taken_out]
    new = [replace(item, teacher=teacher_for.get(item.key, item.teacher)) for item in plan.new]
    moving = [replace(m, teacher=teacher_for.get(m.key, m.teacher)) for m in plan.moving]
    teacher_problems = repair_qualification_problems(moving, new, teachers)
    teacher_problems += repair_limit_problems(untouched, moving, new, teachers)
    if teacher_problems:
        return RepairResult([], nothing, 0, 0, teacher_problems)

    snapshot = Snapshot(
        groups=all_groups,
        courses=list(courses),
        teachers=list(teachers),
        rooms=list(rooms),
        slots=list(slots),
        fixed=untouched,
        to_place=[*new, *(ToPlace(m.key, m.group, m.course, m.teacher, m.hours) for m in moving)],
        baseline=list(draft),
        preferences=list(preferences),
    )
    result = best_repair(snapshot, moving, options)
    if result.unplaced and result.stopped_by != NO_MORE_CHOICES:
        details: dict[str, int | str] = {"stopped_by": result.stopped_by, "steps": result.steps}
        return RepairResult([], nothing, 0, 0, [Problem(SEARCH_LIMIT, details)])
    if result.unplaced:
        item = result.unplaced[0]
        details = {"meeting": item.key, "teacher": item.teacher, "hours": item.hours}
        return RepairResult([], nothing, 0, 0, [Problem(NO_FREE_CELL, details)])
    meetings = sorted([*untouched, *result.placed], key=lambda m: m.key)
    changed = count_changed_meetings(draft=meetings, published=draft)
    if max_changes is not None and changed > max_changes:
        details = {"needed": changed, "allowed": max_changes}
        return RepairResult([], nothing, 0, 0, [Problem(MAX_CHANGES, details)])
    changes = compare_versions(old=draft, new=meetings)
    return RepairResult(meetings, changes, changed, result.penalty, [])


# --- Version status (REQ-TT-08) --------------------------------------------------------------


def can_change_status(current: str, new: str) -> bool:
    """REQ-TT-08, REQ-GEN-06: draft -> submitted -> approved -> published, and submitted ->
    draft when the registrar rejects (D-29)."""
    return new in VERSION_TRANSITIONS.get(current, set())


def can_set_lock(version_status: str) -> bool:
    """D-52, decision note 013 W-12: a meeting is locked or unlocked only while its version is
    a draft."""
    return version_status == DRAFT


def can_move_by_hand(locked: bool) -> bool:
    """D-52, REQ-TT-03: a locked meeting is not moved by hand until it is unlocked."""
    return not locked


def visible_version(versions: Sequence[VersionInfo]) -> int | None:
    """REQ-TT-08, AC-TT-05: the number of the latest published version, which teachers,
    students and guardians see; None before the first publication."""
    published = [
        (version.published_at, version.number)
        for version in versions
        if version.status == PUBLISHED and version.published_at is not None
    ]
    if not published:
        return None
    return max(published)[1]


def change_baseline(versions: Sequence[VersionInfo], repaired_from: int | None) -> int | None:
    """REQ-TT-08, D-12: the version the registrar's change list is counted against: the latest
    published version, or, while nothing is published, the draft under repair."""
    published = visible_version(versions)
    return repaired_from if published is None else published


def enrolment_check_targets(versions: Sequence[VersionInfo]) -> tuple[int | None, int | None]:
    """REQ-TT-09, D-12: the versions the capacity check runs on after an enrolment, as
    (draft, live). The draft is the newest version not yet published and newer than the live
    one; the live version is the published one people see (None if there is none)."""
    live = visible_version(versions)
    newer = [
        version.number
        for version in versions
        if version.status != PUBLISHED and (live is None or version.number > live)
    ]
    return (max(newer) if newer else None), live


def new_draft_needed(draft: int | None, live_conflicts: Sequence[Conflict]) -> bool:
    """REQ-TT-09: a capacity conflict on the live version needs a new draft, unless a newer
    draft exists already (the check ran on it too). The live version itself never changes."""
    return bool(live_conflicts) and draft is None
