"""TimeTable queries (TR-ARC-02 public `selectors`; R1: frozen dataclasses, never models).

Every query runs under row-level security, so another organisation's rows read as missing
(TR-DAT-07, TR-API-07).

The checker gets the version's meetings in domain form here (`check_version`). Its other
inputs come from faculty (teachers, courses: call 8), admissions (group sizes and section
names: calls 10a and 7) and TimeTable's own tables (unavailable times and preferences, D18);
they arrive as `PlanningInputs`, built in one place by the snapshot assembly
(`planning_inputs`, `term_inputs`, `version_groups`; campus/timetable/CLAUDE.md).
"""

import uuid
from collections import Counter
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import datetime, time

from campus.admissions import selectors as admissions_selectors
from campus.core import clock
from campus.core.errors import ApiError, get_or_404
from campus.core.models import DEFAULT_ORG_TIME_ZONE, Organization
from campus.core.pagination import paginate
from campus.core.settings_rows import SettingMissing
from campus.core.tenancy import current_org_id
from campus.faculty import selectors as faculty_selectors
from campus.timetable import domain
from campus.timetable.models import (
    Conflict,
    LabGroup,
    Meeting,
    RepairProposal,
    Room,
    Slot,
    TeacherPreference,
    TeacherUnavailableTime,
    TimetableVersion,
    VersionStatus,
)


@dataclass(frozen=True)
class RoomView:
    id: uuid.UUID
    name: str
    room_type: str
    capacity: int
    equipment: str
    version: int


@dataclass(frozen=True)
class SlotView:
    id: uuid.UUID
    day: int
    period: int
    starts_at: time
    ends_at: time


@dataclass(frozen=True)
class TimetableView:
    """One version. `registrar_note` is the registrar's note of a rejection (D-29)."""

    id: uuid.UUID
    term: str
    number: int
    status: str
    version: int
    published_at: datetime | None
    registrar_note: str


@dataclass(frozen=True)
class MeetingView:
    """One stored meeting. The three names are "" until `name_meetings` fills them for an
    answer (D-45); the checker never reads them."""

    id: uuid.UUID
    day: int
    period: int
    starts_at: time
    ends_at: time
    hours: int
    room_id: uuid.UUID
    room_name: str
    section_id: uuid.UUID
    lab_group: str
    course_id: uuid.UUID
    teacher_id: uuid.UUID
    locked: bool
    section_name: str = ""
    course_name: str = ""
    teacher_name: str = ""


@dataclass(frozen=True)
class PublishedMeeting:
    """Note 001, call 15: one meeting of the published version. `group_label` is a laboratory
    group's name, or "*" for the whole section. Course and teacher are faculty's IDs, with their
    names (D-45, K-44 R5; "" for an ID faculty does not know); the room is this app's, so its
    name is given too."""

    day: int
    period: int
    starts_at: time
    ends_at: time
    hours: int
    course_id: uuid.UUID
    room_id: uuid.UUID
    room_name: str
    teacher_id: uuid.UUID
    group_label: str
    course_name: str
    teacher_name: str


@dataclass(frozen=True)
class PublishedTimetable:
    """Note 001, call 15 (Revision 1 §4 shape): the published version people see, for one
    section."""

    timetable_version_id: uuid.UUID
    number: int
    term: str
    section_id: uuid.UUID
    meetings: tuple[PublishedMeeting, ...]


@dataclass(frozen=True)
class VersionComparison:
    """REQ-TT-08: meetings only in the older version (removed) and only in the newer (added).
    `changed_count` is domain `count_changed_meetings` (013 W-13)."""

    removed: tuple[MeetingView, ...]
    added: tuple[MeetingView, ...]
    changed_count: int


@dataclass(frozen=True)
class PlanningInputs:
    """What the checker needs beyond the stored meetings, in domain form (REQ-TT-01).

    Faculty gives the teachers (qualified courses, weekly limit, approved (course, group) pairs,
    active load exception) and the courses (room type, weekly hours) through call 8; the load
    is approved assignments plus other duties (D-12, lock L75); admissions gives each group's
    size (call 10a) and each section's name (call 7); the unavailable cells and preferences
    come from TimeTable's own tables (`teacher_times`, D18, lock L55(n)). `planning_inputs`
    builds all of it in one place.

    Keys: a group is `group_key(section_id, lab_group)`. Courses and teachers are keyed by call
    8's `CourseInput.key` (the course name, lock L76) and `TeacherInput.key` (the lowercased
    email, lock L72). `course_keys` and `teacher_keys` map the IDs a stored meeting names to
    those keys, and conflicts are mapped back to the IDs before they are stored or returned
    (gates addendum 15 T3, addendum 16 T7). `teaching` holds the term's recorded assignments
    in the same keys, for generation (lock L55(j), gates addendum 15 T2).
    """

    groups: tuple[domain.Group, ...]
    courses: tuple[domain.Course, ...]
    teachers: tuple[domain.Teacher, ...]
    course_keys: Mapping[uuid.UUID, str]
    teacher_keys: Mapping[uuid.UUID, str]
    preferences: tuple[domain.Preference, ...] = ()
    teaching: tuple[domain.Teaching, ...] = ()


@dataclass(frozen=True)
class ConflictView:
    """REQ-TT-05: one hard conflict, with the meetings involved and the numbers to show."""

    code: str
    meeting_ids: tuple[uuid.UUID, ...]
    details: dict[str, int | str]


def room_view(room: Room) -> RoomView:
    return RoomView(room.id, room.name, room.room_type, room.capacity, room.equipment, room.version)


def slot_view(slot: Slot) -> SlotView:
    return SlotView(slot.id, slot.day, slot.period, slot.starts_at, slot.ends_at)


def timetable_view(row: TimetableVersion) -> TimetableView:
    return TimetableView(
        row.id, row.term, row.number, row.status, row.version, row.published_at, row.registrar_note
    )


def meeting_view(row: Meeting) -> MeetingView:
    return MeetingView(
        id=row.id,
        day=row.slot.day,
        period=row.slot.period,
        starts_at=row.slot.starts_at,
        ends_at=row.slot.ends_at,
        hours=row.hours,
        room_id=row.room_id,
        room_name=row.room.name,
        section_id=row.section_id,
        lab_group=row.lab_group,
        course_id=row.course_id,
        teacher_id=row.teacher_id,
        locked=row.locked,
    )


def group_key(section_id: uuid.UUID, lab_group: str) -> str:
    """The domain key of a whole section (lab_group "*") or of one of its laboratory groups."""
    return f"{section_id}/{lab_group}"


def timetable(timetable_id: uuid.UUID) -> TimetableView | None:
    row = TimetableVersion.objects.filter(id=timetable_id).first()
    return None if row is None else timetable_view(row)


def timetables_page(
    term: str | None, *, page_size: int, cursor: str | None
) -> tuple[list[TimetableView], str | None]:
    """013 S4-3 (docs/03 §5.2): the versions, oldest first (core's order), of one term or of
    every term."""
    rows = TimetableVersion.objects.all()
    if term is not None:
        rows = rows.filter(term=term)
    page = paginate(rows, page_size=page_size, cursor=cursor)
    return [timetable_view(row) for row in page.items], page.next_cursor


@dataclass(frozen=True)
class FrameSection:
    """A section of the grid, with its enrolled students (call 7)."""

    id: uuid.UUID
    name: str
    size: int


@dataclass(frozen=True)
class Frame:
    """013 S4-8: what the timetable grid is drawn on."""

    rooms: tuple[RoomView, ...]
    slots: tuple[SlotView, ...]
    sections: tuple[FrameSection, ...]


def frame() -> Frame:
    """013 S4-8: the rooms by name, the slots in week order and admissions' sections by name
    (call 7) with their enrolled size."""
    rooms = tuple(room_view(row) for row in Room.objects.order_by("name", "id"))
    slots = tuple(slot_view(row) for row in Slot.objects.order_by("day", "period"))
    sections = tuple(
        FrameSection(found.section_id, found.name, found.enrolled)
        for found in admissions_selectors.sections()
    )
    return Frame(rooms, slots, sections)


def meetings(
    timetable_id: uuid.UUID,
    *,
    section_id: uuid.UUID | None = None,
    teacher_id: uuid.UUID | None = None,
    room_id: uuid.UUID | None = None,
) -> list[MeetingView]:
    """The version's meetings in week order, optionally for one section (with its laboratory
    groups), one teacher or one room (docs/03 §5.2 `view=section|teacher|room`)."""
    rows = Meeting.objects.filter(timetable_id=timetable_id).select_related("slot", "room")
    if section_id is not None:
        rows = rows.filter(section_id=section_id)
    if teacher_id is not None:
        rows = rows.filter(teacher_id=teacher_id)
    if room_id is not None:
        rows = rows.filter(room_id=room_id)
    rows = rows.order_by("slot__day", "slot__period", "lab_group", "id")
    return [meeting_view(row) for row in rows]


def name_meetings(rows: Sequence[MeetingView]) -> list[MeetingView]:
    """D-45, decision note 013 W-22 and S4-7: `rows` with their section's name (call 7, once per
    section), course's name (faculty's `course_names`) and teacher's name (call 16), asked
    once for all the rows. A name admissions or faculty does not know is ""."""
    sections = {}
    for section_id in {row.section_id for row in rows}:
        found = admissions_selectors.section(section_id)
        if found is not None:
            sections[section_id] = found.name
    courses = faculty_selectors.course_names({row.course_id for row in rows})
    contacts = faculty_selectors.teacher_contacts({row.teacher_id for row in rows})
    teachers = {contact.teacher_id: contact.name for contact in contacts}
    return [
        replace(
            row,
            section_name=sections.get(row.section_id, ""),
            course_name=courses.get(row.course_id, ""),
            teacher_name=teachers.get(row.teacher_id, ""),
        )
        for row in rows
    ]


def timetable_of_meeting(meeting_id: uuid.UUID) -> uuid.UUID | None:
    """The version a meeting belongs to; None for a meeting of another organisation or none."""
    return Meeting.objects.filter(id=meeting_id).values_list("timetable_id", flat=True).first()


def domain_meeting(view: MeetingView, inputs: PlanningInputs | None = None) -> domain.Meeting:
    """The domain form of a stored meeting; the room's name is its key (unique per
    organisation, and readable in a conflict's numbers). With `inputs`, the course and teacher
    are keyed as call 8 keys them (T3); an ID the map lacks keeps its ID, which the checker's
    inputs then lack. Without `inputs` (comparing versions), both are keyed by ID."""
    course, teacher = str(view.course_id), str(view.teacher_id)
    if inputs is not None:
        course = inputs.course_keys.get(view.course_id, course)
        teacher = inputs.teacher_keys.get(view.teacher_id, teacher)
    return domain.Meeting(
        key=str(view.id),
        group=group_key(view.section_id, view.lab_group),
        course=course,
        teacher=teacher,
        room=view.room_name,
        day=view.day,
        start=view.period,
        hours=view.hours,
    )


def compare(old_id: uuid.UUID | None, new_id: uuid.UUID) -> VersionComparison:
    """REQ-TT-08: what changed from version `old_id` to version `new_id` (domain
    `compare_versions`, which ignores meeting IDs because a copied version has new ones). With
    no `old_id` (no baseline, K-44 R12) every meeting of `new_id` is added."""
    old = [] if old_id is None else meetings(old_id)
    new = meetings(new_id)
    by_key = {str(view.id): view for view in [*old, *new]}
    old_meetings = [domain_meeting(view) for view in old]
    new_meetings = [domain_meeting(view) for view in new]
    changes = domain.compare_versions(old=old_meetings, new=new_meetings)
    return VersionComparison(
        removed=tuple(by_key[m.key] for m in changes.removed),
        added=tuple(by_key[m.key] for m in changes.added),
        changed_count=domain.count_changed_meetings(new_meetings, old_meetings),
    )


def baseline_version_id(version_id: uuid.UUID) -> uuid.UUID | None:
    """REQ-TT-08, D-12: the version the changes of `version_id` are counted against: the
    latest published version of its term, or, while nothing is published, the draft it
    repaired (domain `change_baseline`); None when there is neither (013 W-13)."""
    term = TimetableVersion.objects.values_list("term", flat=True).get(id=version_id)
    rows = list(TimetableVersion.objects.filter(term=term))
    infos = [domain.VersionInfo(row.number, row.status, row.published_at) for row in rows]
    proposal = RepairProposal.objects.filter(result_id=version_id).select_related("source").first()
    repaired_from = None if proposal is None else proposal.source.number
    number = domain.change_baseline(infos, repaired_from)
    return next((row.id for row in rows if row.number == number), None)


def visible_timetable() -> TimetableView | None:
    """REQ-TT-08, AC-TT-05: the latest published version, which teachers, students and guardians
    see (domain `visible_version`; lock L55(c)); None while nothing is published."""
    rows = list(TimetableVersion.objects.filter(status=VersionStatus.PUBLISHED))
    infos = [domain.VersionInfo(row.number, row.status, row.published_at) for row in rows]
    number = domain.visible_version(infos)
    if number is None:
        return None
    published = TimetableVersion.objects.filter(status=VersionStatus.PUBLISHED, number=number)
    return timetable_view(published.latest("published_at"))


def published_for_section(section_id: uuid.UUID) -> PublishedTimetable | None:
    """Note 001, call 15: the published version that teachers, students and guardians see
    (REQ-TT-08, AC-TT-05), with the meetings of the section and its laboratory groups and their
    course and teacher names (D-45, K-44 R5). None while nothing is published."""
    found = visible_timetable()
    if found is None:
        return None
    shown = tuple(
        PublishedMeeting(
            day=m.day,
            period=m.period,
            starts_at=m.starts_at,
            ends_at=m.ends_at,
            hours=m.hours,
            course_id=m.course_id,
            room_id=m.room_id,
            room_name=m.room_name,
            teacher_id=m.teacher_id,
            group_label=m.lab_group,
            course_name=m.course_name,
            teacher_name=m.teacher_name,
        )
        for m in name_meetings(meetings(found.id, section_id=section_id))
    )
    return PublishedTimetable(found.id, found.number, found.term, section_id, shown)


@dataclass(frozen=True)
class TeacherTimeView:
    """One unavailable time (REQ-FAC-01, D-35) or preference (D-23) of a teacher, kept by
    TimeTable (D-26). `reason_category` is "" for a time without a reason and for a preference;
    `weight` is 0 for an unavailable time."""

    id: uuid.UUID
    teacher_id: uuid.UUID
    slot_id: uuid.UUID
    day: int
    period: int
    reason_category: str
    weight: int
    version: int


@dataclass(frozen=True)
class TeacherTimes:
    """Lock L55(n): what the planning inputs read from TimeTable's own tables, under the
    teachers' keys: unavailable (day, period) cells for `domain.Teacher.unavailable` and the
    preferences for `Snapshot.preferences`."""

    unavailable: dict[str, frozenset[tuple[int, int]]]
    preferences: tuple[domain.Preference, ...]


def unavailable_time_view(row: TeacherUnavailableTime) -> TeacherTimeView:
    slot = row.slot
    return TeacherTimeView(
        row.id, row.teacher_id, slot.id, slot.day, slot.period, row.reason_category, 0, row.version
    )


def preference_view(row: TeacherPreference) -> TeacherTimeView:
    slot = row.slot
    return TeacherTimeView(
        row.id, row.teacher_id, slot.id, slot.day, slot.period, "", row.weight, row.version
    )


def teacher_times(keys: Mapping[uuid.UUID, str]) -> TeacherTimes:
    """Lock L55(n): the stored unavailable times and preferences of the teachers in `keys`
    (teacher ID -> the teacher's key in the planning inputs, lock L72), in week order."""
    unavailable: dict[str, set[tuple[int, int]]] = {}
    times = TeacherUnavailableTime.objects.filter(teacher_id__in=list(keys)).select_related("slot")
    for row in times.order_by("slot__day", "slot__period"):
        unavailable.setdefault(keys[row.teacher_id], set()).add((row.slot.day, row.slot.period))
    wishes = TeacherPreference.objects.filter(teacher_id__in=list(keys)).select_related("slot")
    preferences = tuple(
        domain.Preference(keys[row.teacher_id], row.slot.day, row.slot.period, row.weight)
        for row in wishes.order_by("slot__day", "slot__period", "teacher_id")
    )
    return TeacherTimes({key: frozenset(cells) for key, cells in unavailable.items()}, preferences)


# --- The snapshot assembly: planning inputs in one place (REQ-TT-01, lock L55(n)) -------------


def version_groups(
    timetable_id: uuid.UUID, also: Iterable[tuple[uuid.UUID, str]] = ()
) -> tuple[domain.Group, ...]:
    """REQ-TT-01, REQ-TT-09: the groups the version's meetings name, from admissions alone (no
    call 8, so an enrolment needs no weekly limit). Per section: the whole section, its size
    from call 10a and its short name from call 7 (T1); then each laboratory group its meetings
    name, with the size written at approval (`LabGroup`), or else the section's size shared
    over those groups (`shared_sizes`, addendum 16 T7). A section admissions does not know has
    size 0 and name "" (T7). `also` names more (section ID, label) pairs, the groups of the
    assignments generation places (gates addendum 15 T2), counted as if a meeting named them."""
    labels: dict[uuid.UUID, set[str]] = {}
    named = Meeting.objects.filter(timetable_id=timetable_id).values_list("section_id", "lab_group")
    for section_id, lab_group in [*named, *also]:
        labels.setdefault(section_id, set()).add(lab_group)
    sizes = admissions_selectors.section_sizes(labels)  # call 10a; unknown sections left out
    written = {
        (row.section_id, row.name): row.size
        for row in LabGroup.objects.filter(timetable_id=timetable_id)
    }
    groups = []
    for section_id in sorted(labels, key=str):
        found = admissions_selectors.section(section_id)  # call 7; None when unknown
        size = sizes.get(section_id, 0)
        name = "" if found is None else domain.short_section_name(found.name)
        whole = group_key(section_id, domain.WHOLE_SECTION)
        groups.append(domain.Group(whole, str(section_id), size, name=name))
        lab_labels = sorted(labels[section_id] - {domain.WHOLE_SECTION})
        shares = domain.shared_sizes(size, len(lab_labels))
        for label, share in zip(lab_labels, shares, strict=True):
            lab_size = written.get((section_id, label), share)
            groups.append(
                domain.Group(
                    group_key(section_id, label), str(section_id), lab_size, label, name=label
                )
            )
    return tuple(groups)


def organization_time_zone() -> str:
    """TR-DAT-03: the time zone of the transaction's organisation, for business dates (read
    from the organisation row, as faculty does)."""
    org_id = current_org_id()
    if org_id is None:
        return DEFAULT_ORG_TIME_ZONE
    return Organization.objects.values_list("time_zone", flat=True).get(pk=org_id)


def term_facts(term: str) -> faculty_selectors.SnapshotInputs:
    """Call 8 for a term. Without an approved weekly limit, 422 NOT_SOLVABLE naming
    `weekly_limit` (T7)."""
    try:
        return faculty_selectors.snapshot_inputs(term)
    except SettingMissing:
        problem = {"name": "weekly_limit", "problem": "no weekly teaching limit is approved"}
        raise ApiError(
            "NOT_SOLVABLE", "No weekly teaching limit is approved yet.", fields=[problem]
        ) from None


def term_inputs(term: str, facts: faculty_selectors.SnapshotInputs | None = None) -> PlanningInputs:
    """REQ-TT-01: the planning inputs of a term without its groups: call 8 once (`facts`, when
    the caller already has its answer), and the teachers' unavailable times and preferences
    (D18). Keys are call 8's (locks L72, L76). A teacher's load is the hours of their recorded
    assignments plus other duties (lock L75); `assigned` holds those assignments as (course
    key, group key), the keys of the meetings, and `teaching` holds them for generation with
    their course's consecutive hours (lock L55(j), T2). A load exception is active through its
    end date, today in the organisation's time zone (T5). Without an approved weekly limit,
    422 NOT_SOLVABLE naming `weekly_limit` (T7)."""
    if facts is None:
        facts = term_facts(term)
    course_keys = {course.course_id: course.key for course in facts.courses}
    teacher_keys = {teacher.teacher_id: teacher.key for teacher in facts.teachers}
    hours: Counter[uuid.UUID] = Counter()
    assigned: dict[uuid.UUID, set[tuple[str, str]]] = {}
    for row in facts.assignments:
        hours[row.teacher_id] += row.hours
        pair = (course_keys[row.course_id], group_key(row.section_id, row.group_label))
        assigned.setdefault(row.teacher_id, set()).add(pair)
    times = teacher_times(teacher_keys)
    today = clock.today(organization_time_zone())
    teachers = tuple(
        domain.Teacher(
            key=t.key,
            qualified_courses=frozenset(course_keys[c] for c in t.qualified_course_ids),
            weekly_limit=facts.weekly_limit,
            load=t.other_duties + hours[t.teacher_id],
            assigned=frozenset(assigned.get(t.teacher_id, ())),
            unavailable=times.unavailable.get(t.key, frozenset()),
            load_exception=t.exception_until is not None and t.exception_until >= today,
        )
        for t in facts.teachers
    )
    courses = tuple(domain.Course(c.key, c.room_type, c.hours_per_week) for c in facts.courses)
    meeting_hours = {c.course_id: c.consecutive_hours for c in facts.courses}
    teaching = tuple(
        domain.Teaching(
            course_keys[row.course_id],
            group_key(row.section_id, row.group_label),
            teacher_keys[row.teacher_id],
            row.hours,
            meeting_hours[row.course_id],
        )
        for row in facts.assignments
    )
    return PlanningInputs(
        (), courses, teachers, course_keys, teacher_keys, times.preferences, teaching
    )


def planning_inputs(timetable_id: uuid.UUID, *, for_generation: bool = False) -> PlanningInputs:
    """REQ-TT-01: everything the checker needs for one stored version: its term's inputs
    (`term_inputs`, call 8 once) and its groups (`version_groups`). For generation, the groups
    also name the sections and laboratory groups of the term's recorded assignments, whose
    meetings it places (gates addendum 15 T2). 404 for an unknown version."""
    version = get_or_404(TimetableVersion.objects, id=timetable_id)
    facts = term_facts(version.term)
    also = [(row.section_id, row.group_label) for row in facts.assignments if for_generation]
    inputs = term_inputs(version.term, facts)
    return replace(inputs, groups=version_groups(timetable_id, also))


def current_conflicts(timetable_id: uuid.UUID) -> list[ConflictView]:
    """Lock L55(o): the conflicts of the version's newest stored check, in the checker's order;
    none before the first check, and none after a clean one."""
    check_id = (
        TimetableVersion.objects.filter(id=timetable_id).values_list("last_check_id", flat=True)
    ).first()
    if check_id is None:
        return []
    rows = Conflict.objects.filter(timetable_id=timetable_id, check_id=check_id)
    found = [
        ConflictView(row.code, tuple(uuid.UUID(key) for key in row.meeting_ids), row.details)
        for row in rows
    ]
    return sorted(found, key=lambda c: (c.code, tuple(str(key) for key in c.meeting_ids)))


def check_version(timetable_id: uuid.UUID, inputs: PlanningInputs) -> list[ConflictView]:
    """REQ-TT-05, TR-ALG-05: every hard conflict of one stored version, found by the
    independent checker (domain `check`), sorted by code and meetings."""
    stored = [domain_meeting(view, inputs) for view in meetings(timetable_id)]
    rooms = [domain.Room(r.name, r.room_type, r.capacity) for r in Room.objects.all()]
    missing = sorted(
        {m.group for m in stored} - {g.key for g in inputs.groups}
        | {m.course for m in stored} - {c.key for c in inputs.courses}
        | {m.teacher for m in stored} - {t.key for t in inputs.teachers}
    )
    if missing:
        raise ValueError(f"Planning inputs lack these keys: {missing}")
    conflicts = domain.check(
        stored, list(inputs.groups), list(inputs.courses), list(inputs.teachers), rooms
    )
    return conflict_views(conflicts, inputs)


def conflict_views(
    conflicts: Sequence[domain.Conflict], inputs: PlanningInputs | None = None
) -> list[ConflictView]:
    """Domain conflicts of a stored version, with its meeting IDs. With the `inputs` they were
    found with, a teacher or course in their numbers is named by faculty's ID again, never by
    call 8's key (gates addendum 15 T3, addendum 16 T7)."""
    return [
        ConflictView(
            c.code,
            tuple(uuid.UUID(key) for key in c.meetings),
            c.details if inputs is None else named_by_id(c.details, inputs),
        )
        for c in conflicts
    ]


def named_by_id(details: Mapping[str, int | str], inputs: PlanningInputs) -> dict[str, int | str]:
    """Gates addendum 15 T3, addendum 16 T7: a conflict's or problem's numbers with its
    `teacher` and `course` named by faculty's ID, never by call 8's key (the email or name)."""
    ids = {
        "teacher": {key: str(teacher_id) for teacher_id, key in inputs.teacher_keys.items()},
        "course": {key: str(course_id) for course_id, key in inputs.course_keys.items()},
    }
    return {
        name: ids[name][str(value)] if name in ids else value for name, value in details.items()
    }


def section_capacity(
    timetable_id: uuid.UUID, section_id: uuid.UUID, groups: Sequence[domain.Group]
) -> list[domain.Conflict]:
    """REQ-TT-09: the capacity rule for one section's meetings of a stored version (domain
    `section_capacity_conflicts`), for the check after an enrolment. It needs the version's
    groups only (`version_groups`), never call 8."""
    stored = [domain_meeting(view) for view in meetings(timetable_id)]
    rooms = [domain.Room(r.name, r.room_type, r.capacity) for r in Room.objects.all()]
    return domain.section_capacity_conflicts(str(section_id), stored, list(groups), rooms)


@dataclass(frozen=True)
class CellView:
    """013 S4-9: one first slot and room for a meeting; `reasons` are the checker's codes when
    a hand move there is refused."""

    slot_id: uuid.UUID
    room_id: uuid.UUID
    day: int
    period: int
    allowed: bool
    reasons: tuple[str, ...]


def possible_cells(meeting_id: uuid.UUID, inputs: PlanningInputs) -> list[CellView]:
    """REQ-TT-06, 013 S4-9 (K-44 R16): for each first slot where the meeting's hours fit in a
    row (domain `start_cells`) and each room, whether a hand move there is allowed, with the
    codes of the conflicts it would cause (domain `check_move`, the test `move_meeting` runs).
    Only a draft's unlocked meeting has cells (409 INVALID_TRANSITION). Reads only."""
    row = get_or_404(Meeting.objects.select_related("timetable"), id=meeting_id)
    if row.timetable.status != VersionStatus.DRAFT:
        raise ApiError("INVALID_TRANSITION", "Only a draft version changes.")
    if not domain.can_move_by_hand(row.locked):
        raise ApiError("INVALID_TRANSITION", "Unlock the meeting first.")
    slots = list(Slot.objects.order_by("day", "period"))
    rooms = list(Room.objects.order_by("name", "id"))
    week = [domain.Slot(str(s.id), s.day, s.period, s.starts_at, s.ends_at) for s in slots]
    starts = set(domain.start_cells(week, row.hours))
    stored = [domain_meeting(view, inputs) for view in meetings(row.timetable_id)]
    before = next(meeting for meeting in stored if meeting.key == str(row.id))
    room_rules = [domain.Room(r.name, r.room_type, r.capacity) for r in rooms]
    groups, courses, teachers = list(inputs.groups), list(inputs.courses), list(inputs.teachers)
    found = []
    for slot in slots:
        if (slot.day, slot.period) not in starts:
            continue
        for room in rooms:
            moved = replace(before, day=slot.day, start=slot.period, room=room.name)
            broken = domain.check_move(stored, moved, groups, courses, teachers, room_rules)
            reasons = tuple(sorted({conflict.code for conflict in broken}))
            found.append(CellView(slot.id, room.id, slot.day, slot.period, not reasons, reasons))
    return found
