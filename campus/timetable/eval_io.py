"""The pure part of `manage.py timetable_eval` (K18, gates addendum 18).

It takes a department in the format of `evals/generators/README.md` (K18; already parsed from
JSON), maps it to this app's domain objects (E9), runs the pre-check and the solver (task
`generate`) or the repair (task `repair`), checks the result with the checker (TR-ALG-05), and
returns the solution in the README's format. No Django and no file I/O: the command reads and
writes the files and passes the clock (E5, E7).

The mapping (E9): README ids are the domain keys of teachers, courses, rooms and groups; a day
is its position in `days` and a period its position in `slots`. Meetings are keyed by their
position in the generator's meeting order, so ties never depend on the order of the file
(TR-NFR-08). `campus/timetable/CLAUDE.md` records every reading of the format.
"""

import re
from collections import Counter
from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import time
from typing import Any

from campus.timetable.domain import (
    LOAD_LIMIT,
    MAX_CHANGES,
    NO_FREE_CELL,
    NO_QUALIFIED_TEACHER,
    NO_ROOM_LARGE_ENOUGH,
    NOT_QUALIFIED,
    ROOM_CAPACITY,
    ROOM_HOURS,
    SEARCH_LIMIT,
    Course,
    Group,
    GroupCourse,
    Meeting,
    Preference,
    Problem,
    Room,
    Slot,
    Snapshot,
    SolveOptions,
    Teacher,
    ToPlace,
    check,
    count_changed_meetings,
    placement,
    plan_repair,
    precheck,
    preference_problems,
    repair,
    room_problems,
    slot_problems,
    solve,
    start_cells,
)

DEPARTMENT_FORMAT = "campus-eval-timetable-department"
SOLUTION_FORMAT = "campus-eval-timetable-solution"
FORMAT_VERSION = 1
ACTIONS = ("generate", "repair")
BUILT_SOLVERS = ("backtracking",)  # CP-SAT is optional and not built (decision note 008)
MEETING_FIELDS = ("section", "group", "course", "teacher", "room", "day", "slot", "hours")


class DepartmentError(Exception):
    """The input is not a valid department (K18). The solution gets status `error` with this
    message, which names the offending id or field (gates addendum 18, E3)."""


@dataclass
class Department:
    """A K18 department as domain objects (E9). `section_of` maps a README group id to its
    section. `requirements` holds the (course, group) pairs to teach. `teacher_rows` keeps the
    README teachers for the teacher rule (E2). `baseline` is None when the list is empty."""

    name: str
    action: str
    allow_split: bool
    max_changes: int | None
    days: list[str]
    starts: list[str]  # the slots' start times, by period
    slots: list[Slot]
    groups: list[Group]
    section_of: dict[str, str]
    courses: list[Course]
    block_hours: dict[str, int]
    requirements: list[tuple[str, str]]
    rooms: list[Room]
    teachers: list[Teacher]
    teacher_rows: list[dict[str, Any]]
    meetings: list[Meeting] = field(default_factory=list)
    locked: list[Meeting] = field(default_factory=list)
    baseline: list[Meeting] | None = None
    preferences: list[Preference] = field(default_factory=list)


def value(record: Any, name: str, kind: type, where: str) -> Any:
    """`record[name]`, which must be of type `kind` (a bool does not count as an int)."""
    if not isinstance(record, dict) or name not in record:
        raise DepartmentError(f"{where}: field {name!r} is missing.")
    found = record[name]
    if not isinstance(found, kind) or (kind is int and isinstance(found, bool)):
        raise DepartmentError(f"{where}: field {name!r} must be a {kind.__name__}.")
    return found


def optional(record: dict[str, Any], name: str, kind: type, default: Any, where: str) -> Any:
    """`record[name]` when it is there and not null, otherwise `default`."""
    if record.get(name) is None:
        return default
    return value(record, name, kind, where)


def ref(record: Any, name: str, ids: Collection[str], where: str) -> str:
    """`record[name]`, which must be one of the department's `ids`."""
    found: str = value(record, name, str, where)
    if found not in ids:
        raise DepartmentError(f"{where}: unknown {name} {found!r}.")
    return found


def new_id(record: Any, taken: Collection[str], where: str) -> str:
    """The record's `id`, which must not be taken already."""
    found: str = value(record, "id", str, where)
    if found in taken:
        raise DepartmentError(f"{where}: id {found!r} appears twice.")
    return found


def clock_time(text: str, where: str) -> time:
    """A README time, HH:MM."""
    match = re.fullmatch(r"(\d\d):(\d\d)", text)
    if match is None or int(match[1]) > 23 or int(match[2]) > 59:
        raise DepartmentError(f"{where}: {text!r} is not an HH:MM time.")
    return time(int(match[1]), int(match[2]))


def cell(record: Any, days: list[str], starts: list[str], where: str) -> tuple[int, int]:
    """(day, period) of a README `{day, slot}`, where `slot` is a slot's start time."""
    day = ref(record, "day", days, where)
    slot = ref(record, "slot", starts, where)
    return days.index(day), starts.index(slot)


def read_department(data: Any) -> Department:
    """E9: check a K18 department and map it to domain objects. Raises DepartmentError naming
    the first problem found; any other exception is a bug and is left loud."""
    if not isinstance(data, dict):
        raise DepartmentError("The department must be a JSON object.")
    if value(data, "format", str, "department") != DEPARTMENT_FORMAT:
        raise DepartmentError(f"department: format must be {DEPARTMENT_FORMAT!r}.")
    if value(data, "format_version", int, "department") != FORMAT_VERSION:
        raise DepartmentError(f"department: format_version must be {FORMAT_VERSION}.")
    name = value(data, "name", str, "department")
    task = value(data, "task", dict, "department")
    action = value(task, "action", str, "task")
    if action not in ACTIONS:
        raise DepartmentError(f"task: unknown action {action!r}; expected generate or repair.")
    allow_split = optional(task, "allow_group_split", bool, False, "task")
    max_changes = optional(task, "max_changed_meetings", int, None, "task")

    days = value(data, "days", list, "department")
    for day in days:
        if not isinstance(day, str) or days.count(day) > 1:
            raise DepartmentError(f"days: {day!r} must be a name that appears once.")
    rows = value(data, "slots", list, "department")
    starts = [value(row, "start", str, f"slots[{n}]") for n, row in enumerate(rows)]
    ends = [value(row, "end", str, f"slots[{n}]") for n, row in enumerate(rows)]
    for start in starts:
        if starts.count(start) > 1:
            raise DepartmentError(f"slots: the start time {start} appears twice.")
    slots = [
        Slot(f"{day}-{period}", day, period, clock_time(start, "slots"), clock_time(end, "slots"))
        for day in range(len(days))
        for period, (start, end) in enumerate(zip(starts, ends, strict=True))
    ]
    problems = slot_problems(slots)
    if problems:  # slot keys are "<day index>-<period index>"
        raise DepartmentError(f"slots: {problems[0].code} {problems[0].details}.")

    sections: list[str] = []
    for index, row in enumerate(value(data, "sections", list, "department")):
        sections.append(new_id(row, sections, f"sections[{index}]"))
        value(row, "size", int, f"sections[{index}]")
    groups: list[Group] = []
    section_of: dict[str, str] = {}
    for index, row in enumerate(value(data, "groups", list, "department")):
        where = f"groups[{index}]"
        group_id = new_id(row, section_of, where)
        section = ref(row, "section", sections, where)
        size = value(row, "size", int, where)
        if size < 0:
            raise DepartmentError(f"{where}: group {group_id} has a size below 0.")
        lab_group = None if value(row, "whole_section", bool, where) else group_id
        section_of[group_id] = section
        groups.append(Group(group_id, section, size, lab_group=lab_group, name=group_id))

    courses: list[Course] = []
    block_hours: dict[str, int] = {}
    for index, row in enumerate(value(data, "courses", list, "department")):
        where = f"courses[{index}]"
        course_id = new_id(row, block_hours, where)
        weekly = value(row, "weekly_hours", int, where)
        block = value(row, "block_hours", int, where)
        if block < 1 or weekly < 0 or weekly % block:
            raise DepartmentError(
                f"{where}: course {course_id}: weekly_hours {weekly} is not a whole number "
                f"of blocks of {block} (L55(j))."
            )
        block_hours[course_id] = block
        courses.append(Course(course_id, value(row, "room_type", str, where), weekly))

    requirements: list[tuple[str, str]] = []
    for index, row in enumerate(value(data, "requirements", list, "department")):
        where = f"requirements[{index}]"
        ref(row, "section", sections, where)
        course = ref(row, "course", block_hours, where)
        listed = value(row, "groups", list, where)
        for group in [*listed, *value(row, "split_into", list, where)]:
            if not isinstance(group, str) or group not in section_of:
                raise DepartmentError(f"{where}: unknown group {group!r}.")
        requirements += [(course, group) for group in listed]

    rooms: list[Room] = []
    for index, row in enumerate(value(data, "rooms", list, "department")):
        where = f"rooms[{index}]"
        room_id = new_id(row, [room.key for room in rooms], where)
        capacity = value(row, "capacity", int, where)
        if room_problems(capacity):
            raise DepartmentError(f"{where}: room {room_id} needs a capacity above 0.")
        rooms.append(Room(room_id, value(row, "type", str, where), capacity))

    teachers: list[Teacher] = []
    teacher_rows = value(data, "teachers", list, "department")
    assigned_to: dict[tuple[str, str], str] = {}  # (course, group) -> the teacher assigned
    for index, row in enumerate(teacher_rows):
        where = f"teachers[{index}]"
        teacher_id = new_id(row, [teacher.key for teacher in teachers], where)
        value(row, "name", str, where)
        qualified = value(row, "qualified_courses", list, where)
        for course in qualified:
            if not isinstance(course, str) or course not in block_hours:
                raise DepartmentError(f"{where}: unknown course {course!r}.")
        assigned = set()
        for number, assignment in enumerate(value(row, "assignments", list, where)):
            at = f"{where}.assignments[{number}]"
            pair = (
                ref(assignment, "course", block_hours, at),
                ref(assignment, "group", section_of, at),
            )
            value(assignment, "hours", int, at)
            if pair in assigned_to:
                raise DepartmentError(
                    f"{at}: course {pair[0]} for group {pair[1]} is assigned twice "
                    f"({assigned_to[pair]} and {teacher_id})."
                )
            assigned_to[pair] = teacher_id
            assigned.add(pair)
        unavailable = [
            cell(entry, days, starts, f"{where}.unavailable[{number}]")
            for number, entry in enumerate(value(row, "unavailable", list, where))
        ]
        teachers.append(
            Teacher(
                teacher_id,
                frozenset(qualified),
                value(row, "weekly_limit", int, where),
                load=value(row, "load_hours", int, where),
                assigned=frozenset(assigned),
                unavailable=frozenset(unavailable),
            )
        )

    dept = Department(
        name=name,
        action=action,
        allow_split=allow_split,
        max_changes=max_changes,
        days=days,
        starts=starts,
        slots=slots,
        groups=groups,
        section_of=section_of,
        courses=courses,
        block_hours=block_hours,
        requirements=requirements,
        rooms=rooms,
        teachers=teachers,
        teacher_rows=teacher_rows,
    )
    dept.meetings = read_meetings(dept, data, "meetings")
    dept.locked = read_meetings(dept, data, "locked_meetings")
    if action == "repair":
        dept.locked = same_meetings(dept, dept.locked)
    dept.baseline = read_meetings(dept, data, "baseline_meetings") or None
    for index, row in enumerate(value(data, "preferences", list, "department")):
        where = f"preferences[{index}]"
        teacher = ref(row, "teacher", [t.key for t in teachers], where)
        kind = value(row, "kind", str, where)
        if kind != "avoid":
            raise DepartmentError(f"{where}: unknown kind {kind!r}; only avoid is known.")
        weight = value(row, "weight", int, where)
        if preference_problems(weight):
            raise DepartmentError(f"{where}: weight {weight} must be 1 to 5 (D-23).")
        day, period = cell(row, days, starts, where)
        dept.preferences.append(Preference(teacher, day, period, weight))
    return dept


def check_meeting(dept: Department, record: Any, where: str) -> None:
    """A README meeting object: all eight fields, known ids, the group in its section, and a
    block of at least one slot on the grid that does not cross a break (README :256)."""
    for name in MEETING_FIELDS:
        value(record, name, int if name == "hours" else str, where)
    group = ref(record, "group", dept.section_of, where)
    if record["section"] != dept.section_of[group]:
        raise DepartmentError(f"{where}: group {group} is not in section {record['section']!r}.")
    ref(record, "course", dept.block_hours, where)
    ref(record, "teacher", [teacher.key for teacher in dept.teachers], where)
    ref(record, "room", [room.key for room in dept.rooms], where)
    day, start = cell(record, dept.days, dept.starts, where)
    hours = record["hours"]
    if hours < 1:
        raise DepartmentError(f"{where}: hours must be at least 1.")
    if (day, start) not in start_cells(dept.slots, hours):
        raise DepartmentError(
            f"{where}: {hours} hours from {record['day']} {record['slot']} leave the grid "
            "or cross a break."
        )


def meeting_order(record: Mapping[str, Any], days: list[str]) -> tuple[Any, ...]:
    """The generator's meeting order (`evals/generators/timetable.py`, `meeting_key`), then
    the hours, so the order never depends on the file (TR-NFR-08)."""
    return (
        record["section"],
        record["course"],
        record["group"],
        days.index(record["day"]),
        record["slot"],
        record["teacher"],
        record["room"],
        record["hours"],
    )


def read_meetings(dept: Department, data: dict[str, Any], name: str) -> list[Meeting]:
    """The list `data[name]` as domain meetings, keyed `m<position>` in the generator's order,
    zero-padded so the keys sort in that order."""
    rows = value(data, name, list, "department")
    for index, row in enumerate(rows):
        check_meeting(dept, row, f"{name}[{index}]")
    ordered = sorted(rows, key=lambda row: meeting_order(row, dept.days))
    width = len(str(len(ordered)))
    meetings = []
    for index, row in enumerate(ordered):
        day, start = cell(row, dept.days, dept.starts, name)
        key = f"m{index:0{width}d}"
        meetings.append(
            Meeting(
                key,
                row["group"],
                row["course"],
                row["teacher"],
                row["room"],
                day,
                start,
                row["hours"],
            )
        )
    return meetings


def same_meetings(dept: Department, locked: Sequence[Meeting]) -> list[Meeting]:
    """Repair: each locked meeting is also in `meetings` (README :267); this returns those
    meetings of the draft, each used once. A locked meeting not in the draft is malformed."""
    free = list(dept.meetings)
    found = []
    for meeting in locked:
        same = [m for m in free if placement(m) == placement(meeting)]
        if not same:
            raise DepartmentError(
                f"locked_meetings: {meeting.group} {meeting.course} {dept.days[meeting.day]} "
                f"{dept.starts[meeting.start]} is locked but not in meetings."
            )
        free.remove(same[0])
        found.append(same[0])
    return found


def readme_group_ids(dept: Department, new_groups: Sequence[Group]) -> dict[str, str]:
    """E9: domain group key -> README group id. A group that a repair split creates (key
    `<group>/<label>`) is written as the department's laboratory group of that label in the
    same section; if the department lists none, that is an error. Keys are never parsed."""
    ids = {group.key: group.key for group in dept.groups}
    listed = {(group.section, group.key) for group in dept.groups if group.lab_group is not None}
    for group in new_groups:
        label = group.lab_group
        if label is None or (group.section, label) not in listed:
            raise DepartmentError(
                f"The repair splits section {group.section} into group {label}, which the "
                "department does not list as a laboratory group of that section."
            )
        ids[group.key] = label
    return ids


def meeting_record(
    meeting: Meeting, dept: Department, group_ids: Mapping[str, str]
) -> dict[str, Any]:
    """E9: a domain meeting as a README meeting object."""
    group = group_ids[meeting.group]
    return {
        "section": dept.section_of[group],
        "group": group,
        "course": meeting.course,
        "teacher": meeting.teacher,
        "room": meeting.room,
        "day": dept.days[meeting.day],
        "slot": dept.starts[meeting.start],
        "hours": meeting.hours,
    }


# --- Teacher rule (gates addendum 18, E2) -----------------------------------------------------
# A private copy of docs/02 §7.1 with D-08 and D-12, as faculty's `propose` applies them
# (AC-FAC-04). Timetable may not import faculty's domain (import contract 7), and faculty's
# selectors read the database, which this command does not use.


@dataclass(frozen=True)
class Need:
    """A (course, group) that needs a teacher: `group` is a README id, `hours` what it adds to a
    teacher's load, `current` the teacher of the meeting under repair (D-12), else None."""

    course: str
    group: str
    section: str
    hours: int
    current: str | None = None


def choose_teachers(
    needs: Sequence[Need], teachers: Sequence[Mapping[str, Any]], section_of: Mapping[str, str]
) -> list[str | None]:
    """The teacher of each need, in the order given; None when no teacher is qualified.

    A teacher whose approved assignment covers the (course, group) teaches it and adds no hours
    (decision note 010; E2: an assignment in the input wins). Otherwise, among the qualified
    teachers: the current teacher if their load plus the hours stays within the limit (D-12);
    else the smallest rank of docs/02 §7.1: most hours left, then a teacher who already teaches
    the section, then the name (case-folded), then the id. A choice made earlier in the run
    counts in that teacher's load and section (D-08). Load is `load_hours`, never meeting hours
    (D-12).
    """
    loads = {t["id"]: t["load_hours"] for t in teachers}
    sections = {t["id"]: {section_of[a["group"]] for a in t["assignments"]} for t in teachers}
    chosen: list[str | None] = []
    for need in needs:
        covering = [
            t["id"]
            for t in teachers
            if any((a["course"], a["group"]) == (need.course, need.group) for a in t["assignments"])
        ]
        if covering:
            chosen.append(covering[0])  # at most one: `read_department` refuses two
            continue
        candidates = [t for t in teachers if need.course in t["qualified_courses"]]
        if not candidates:
            chosen.append(None)
            continue
        current = [t for t in candidates if t["id"] == need.current]
        if current and loads[need.current] + need.hours <= current[0]["weekly_limit"]:
            teacher = current[0]
        else:
            teacher = candidates[0]
            for other in candidates[1:]:
                if rank(other, need, loads, sections) < rank(teacher, need, loads, sections):
                    teacher = other
        loads[teacher["id"]] += need.hours
        sections[teacher["id"]].add(need.section)
        chosen.append(teacher["id"])
    return chosen


def rank(
    teacher: Mapping[str, Any],
    need: Need,
    loads: Mapping[str, int],
    sections: Mapping[str, set[str]],
) -> tuple[int, bool, str, str]:
    """docs/02 §7.1 order; the smallest rank is chosen: most hours left (so minus the hours
    left), then teaching the section already (False sorts first), then name, then id."""
    left = teacher["weekly_limit"] - loads[teacher["id"]]
    return (
        -left,
        need.section not in sections[teacher["id"]],
        teacher["name"].casefold(),
        teacher["id"],
    )


# --- Messages (gates addendum 18, E9; REQ-TT-02, REQ-TT-07, TR-ALG-02) -------------------------
# One sentence per problem, with its numbers. The wording is this command's (recorded in
# campus/timetable/CLAUDE.md); "Room_type" is the room type capitalised.

SENTENCES = {
    ROOM_HOURS: "{Room_type} hours needed: {needed}. Available: {available}.",
    NO_QUALIFIED_TEACHER: "No teacher is qualified for course {course}.",
    NO_ROOM_LARGE_ENOUGH: (
        "No {room_type} room holds group {group}: {needed} seats needed, the largest has "
        "{available}."
    ),
    ROOM_CAPACITY: (
        "ROOM_CAPACITY: group {group} needs {needed} seats; the largest room of its type has "
        "{available}."
    ),
    LOAD_LIMIT: "LOAD_LIMIT: teacher {teacher} would teach {total} hours; the limit is {limit}.",
    NOT_QUALIFIED: (
        "NOT_QUALIFIED: teacher {teacher} is not qualified for course {course} (meeting {meeting})."
    ),
    MAX_CHANGES: (
        "MAX_CHANGES: the repair needs {needed} changed meetings; at most {allowed} are allowed."
    ),
    NO_FREE_CELL: (
        "NO_FREE_CELL: no free cell for meeting {meeting} of {hours} hours with teacher {teacher}."
    ),
    SEARCH_LIMIT: (
        "SEARCH_LIMIT: the search stopped ({stopped_by}) after {steps} steps before it found "
        "a repaired version."
    ),
}


def message(problems: Sequence[Problem]) -> str:
    """The problems as sentences joined by a space; an unknown code is a bug (KeyError)."""
    sentences = []
    for problem in problems:
        room_type = str(problem.details.get("room_type", ""))
        details = {**problem.details, "Room_type": room_type.capitalize()}
        sentences.append(SENTENCES[problem.code].format(**details))
    return " ".join(sentences)


# --- Running one department (gates addendum 18, E3 to E5) --------------------------------------


@dataclass
class Outcome:
    """What a task produced: the status and message of the solution, the version to write, the
    groups a repair split created, the meetings left unplaced and the figures the run produced
    for `reported` (E8; `hard_conflicts` is added from the final check)."""

    status: str
    message: str
    meetings: list[Meeting]
    new_groups: list[Group]
    unplaced: list[ToPlace]
    figures: dict[str, int]


def generate(dept: Department, options: SolveOptions) -> Outcome:
    """REQ-TT-02 to REQ-TT-04 for task `generate` (L55(j), E3, E4; readings in CLAUDE.md).

    Each (course, group) of the requirements needs weekly hours / block hours meetings of
    `block_hours`, less its locked meetings. The pre-check counts only pairs that still need a
    meeting, because it already takes the locked hours off the supply. The locked meetings are
    the fixed ones; the department's other `meetings` are not used.
    """
    weekly = {course.key: course.hours_per_week for course in dept.courses}
    locked = Counter((meeting.course, meeting.group) for meeting in dept.locked)
    pairs = sorted(dept.requirements, key=lambda pair: (dept.section_of[pair[1]], *pair))
    counts = [
        max(0, weekly[course] // dept.block_hours[course] - locked[(course, group)])
        for course, group in pairs
    ]
    todo = [(pair, count) for pair, count in zip(pairs, counts, strict=True) if count > 0]
    needs = [GroupCourse(group, course) for (course, group), _ in todo]
    problems = precheck(
        needs,
        dept.groups,
        dept.courses,
        dept.teachers,
        dept.rooms,
        dept.locked,
        days=len(dept.days),
        periods_per_day=len(dept.starts),
    )
    if problems:
        return Outcome("infeasible", message(problems), dept.meetings, [], [], {})

    rule_needs = [
        Need(course, group, dept.section_of[group], weekly[course]) for (course, group), _ in todo
    ]
    teachers = choose_teachers(rule_needs, dept.teacher_rows, dept.section_of)
    width = len(str(sum(counts)))
    to_place: list[ToPlace] = []
    for ((course, group), count), teacher in zip(todo, teachers, strict=True):
        assert teacher is not None  # the pre-check found a qualified teacher for every course
        for _ in range(count):
            key = f"p{len(to_place):0{width}d}"
            to_place.append(ToPlace(key, group, course, teacher, dept.block_hours[course]))

    snapshot = Snapshot(
        groups=dept.groups,
        courses=dept.courses,
        teachers=dept.teachers,
        rooms=dept.rooms,
        slots=dept.slots,
        fixed=dept.locked,
        to_place=to_place,
        baseline=dept.baseline,
        preferences=dept.preferences,
    )
    result = solve(snapshot, options)
    meetings = [*dept.locked, *result.placed]
    figures = {"penalty": result.penalty, "unplaced_meetings": len(result.unplaced)}
    if dept.baseline is not None:
        figures["changed_meetings"] = count_changed_meetings(meetings, dept.baseline)
    if not result.unplaced:
        return Outcome("solved", "", meetings, [], [], figures)
    count = len(result.unplaced)
    text = f"The search stopped ({result.stopped_by}) with {count} meeting(s) unplaced."
    return Outcome("partial", text, meetings, [], result.unplaced, figures)


def repair_department(dept: Department, options: SolveOptions) -> Outcome:
    """REQ-TT-07, TR-ALG-04, D-12 for task `repair` (E2 to E4; readings in CLAUDE.md).

    Every conflict of the draft is selected, without its locked meetings, so they never move
    (E4, REQ-TT-03); a conflict of locked meetings only cannot be repaired. Each new or moving
    meeting gets its teacher from the D-12 rule, new meetings first. Changes are counted
    against the draft (D-12), as `repair` does. With no repair, the draft is written.
    """
    locked = {meeting.key for meeting in dept.locked}
    selected = []
    for conflict in check(dept.meetings, dept.groups, dept.courses, dept.teachers, dept.rooms):
        movable = tuple(key for key in conflict.meetings if key not in locked)
        if not movable:
            involved = ", ".join(conflict.meetings)
            text = f"{conflict.code}: the conflict involves only locked meetings ({involved})."
            return Outcome("infeasible", text, dept.meetings, [], [], {})
        selected.append(replace(conflict, meetings=movable))
    plan = plan_repair(
        dept.meetings, selected, dept.allow_split, dept.groups, dept.courses, dept.rooms
    )
    if plan.problems:
        return Outcome("infeasible", message(plan.problems), dept.meetings, [], [], {})

    ids = readme_group_ids(dept, plan.new_groups)
    keys = [item.key for item in plan.new] + [meeting.key for meeting in plan.moving]
    needs = []
    for item in plan.new:
        group = ids[item.group]
        needs.append(Need(item.course, group, dept.section_of[group], item.hours, item.teacher))
    for m in plan.moving:
        needs.append(Need(m.course, m.group, dept.section_of[m.group], m.hours, m.teacher))
    chosen = choose_teachers(needs, dept.teacher_rows, dept.section_of)
    teacher_for = {
        key: teacher for key, teacher in zip(keys, chosen, strict=True) if teacher is not None
    }
    result = repair(
        dept.meetings,
        plan,
        teacher_for,
        dept.groups,
        dept.courses,
        dept.teachers,
        dept.rooms,
        dept.slots,
        dept.max_changes,
        options,
        dept.preferences,
    )
    if result.problems:
        status = "partial" if result.problems[0].code == SEARCH_LIMIT else "infeasible"
        return Outcome(status, message(result.problems), dept.meetings, [], [], {})
    figures = {
        "penalty": result.penalty,
        "unplaced_meetings": 0,
        "changed_meetings": result.changed,
    }
    return Outcome("solved", "", result.meetings, plan.new_groups, [], figures)


def run(
    data: Any,
    *,
    solver: str,
    seed: int | None,
    clock: Callable[[], float],
    max_steps: int | None = None,
) -> dict[str, Any]:
    """K18: the solution for one department, as a dict in the README's solution format.

    `seed` defaults to the department's seed (E5). `run_time_seconds` is the `clock` time of the
    pre-check, the solve or repair and the final check, rounded to 3 decimals (E5, TR-NFR-02).
    Invalid input, or a solver that is not built, gives status `error` (E1, E3). `max_steps`
    is for tests (`SolveOptions`).
    """
    department = data if isinstance(data, dict) else {}
    if seed is None and type(department.get("seed")) is int:
        seed = department["seed"]
    name = department.get("name")
    meetings = department.get("meetings")
    solution: dict[str, Any] = {
        "format": SOLUTION_FORMAT,
        "format_version": FORMAT_VERSION,
        "department": name if isinstance(name, str) else "",
        "solver": solver,
        "seed": seed,
        "status": "error",
        "message": "",
        "meetings": meetings if isinstance(meetings, list) else [],
        "unplaced": [],
        "reported": {},
        "run_time_seconds": None,
    }
    if solver not in BUILT_SOLVERS:
        built = ", ".join(BUILT_SOLVERS)
        solution["message"] = f"Solver {solver!r} is not built (decision note 008); built: {built}."
        return solution
    try:
        dept = read_department(data)
        options = SolveOptions(clock=clock, seed=seed or 0)
        if max_steps is not None:
            options = replace(options, max_steps=max_steps)
        started = clock()
        if dept.action == "generate":
            outcome = generate(dept, options)
        else:
            outcome = repair_department(dept, options)
        groups = [*dept.groups, *outcome.new_groups]
        conflicts = check(outcome.meetings, groups, dept.courses, dept.teachers, dept.rooms)
        finished = clock()
        ids = readme_group_ids(dept, outcome.new_groups)
    except DepartmentError as error:
        solution["message"] = str(error)
        return solution

    records = [meeting_record(meeting, dept, ids) for meeting in outcome.meetings]
    unplaced = [
        {
            "section": dept.section_of[ids[item.group]],
            "course": item.course,
            "group": ids[item.group],
            "hours": item.hours,
        }
        for item in outcome.unplaced
    ]
    solution.update(
        status=outcome.status,
        message=outcome.message,
        meetings=sorted(records, key=lambda record: meeting_order(record, dept.days)),
        unplaced=sorted(unplaced, key=lambda u: (u["section"], u["course"], u["group"])),
        reported={"hard_conflicts": len(conflicts), **outcome.figures},
        run_time_seconds=round(finished - started, 3),
    )
    return solution
