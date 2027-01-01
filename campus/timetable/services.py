"""TimeTable commands (TR-ARC-02 public `services`).

Each command runs in the caller's transaction (the request's, a job's or the seed's) and writes
its audit row there (REQ-GEN-05). Rooms and slots are master data (REQ-GEN-11): the system
admin enters them in the admin site or imports them from CSV through core's
`POST /admin/imports/{kind}` (kinds `rooms` and `slots`, registered in apps.py).
"""

import uuid
from collections.abc import Mapping, Sequence
from dataclasses import replace
from datetime import time
from time import monotonic
from typing import Any

from django.db import IntegrityError, transaction
from django.db.models import F, Max
from django.utils import timezone

from campus.admissions import selectors as admissions_selectors
from campus.admissions.events import StudentEnrolled
from campus.core.approvals import request_approval
from campus.core.audit import record_audit
from campus.core.errors import ApiError, get_or_404
from campus.core.imports import RowProblem
from campus.core.jobs import enqueue_job, report_progress
from campus.core.locking import save_with_version
from campus.core.models import ActorType, Approval, AuditEvent, Job
from campus.core.outbox import Delivery, emit
from campus.core.transitions import StatusChange, change_status, check_transition
from campus.faculty import selectors as faculty_selectors
from campus.faculty.events import AllocationApproved
from campus.timetable import domain
from campus.timetable.events import TimetablePublished
from campus.timetable.models import (
    DAY_NAMES,
    Conflict,
    LabGroup,
    LabGroupMember,
    Meeting,
    RepairProposal,
    Room,
    Slot,
    TeacherPreference,
    TeacherUnavailableTime,
    TimetableVersion,
    VersionStatus,
)
from campus.timetable.selectors import (
    ConflictView,
    MeetingView,
    PlanningInputs,
    RoomView,
    SlotView,
    TeacherTimeView,
    TimetableView,
    baseline_version_id,
    check_version,
    compare,
    conflict_views,
    current_conflicts,
    domain_meeting,
    group_key,
    meeting_view,
    meetings,
    named_by_id,
    planning_inputs,
    preference_view,
    room_view,
    section_capacity,
    slot_view,
    term_facts,
    term_inputs,
    timetable_view,
    unavailable_time_view,
    version_groups,
)


def _audit(
    organization_id: uuid.UUID,
    user_id: uuid.UUID,
    action: str,
    object_type: str,
    object_id: uuid.UUID,
    changes: dict[str, Any],
) -> None:
    record_audit(
        organization_id=organization_id,
        actor_type=ActorType.PERSON,
        actor_id=user_id,
        action=action,
        object_type=object_type,
        object_id=object_id,
        changes=changes,
    )


def _refuse(fields: list[dict[str, str]]) -> None:
    if fields:
        raise ApiError("MALFORMED_REQUEST", "Some fields are not valid.", fields=fields)


# --- Rooms (REQ-GEN-11) ----------------------------------------------------------------------


def room_problems(
    *, name: str, room_type: str, capacity: int, room_id: uuid.UUID | None = None
) -> list[dict[str, str]]:
    """REQ-GEN-11: a name no other room has, a type, and a capacity above 0 (domain
    `room_problems`). `room_id` is the room being changed, if any."""
    fields = [{"name": f, "problem": "must be above 0"} for f in domain.room_problems(capacity)]
    same_name = Room.objects.filter(name=name)
    if room_id is not None:
        same_name = same_name.exclude(id=room_id)
    if not name.strip():
        fields.append({"name": "name", "problem": "required"})
    elif same_name.exists():
        fields.append({"name": "name", "problem": "another room has this name"})
    if not room_type.strip():
        fields.append({"name": "room_type", "problem": "required"})
    return fields


def create_room(
    *,
    organization_id: uuid.UUID,
    user_id: uuid.UUID,
    name: str,
    room_type: str,
    capacity: int,
    equipment: str = "",
    room_id: uuid.UUID | None = None,
) -> RoomView:
    """REQ-GEN-11: add a room. `room_id` lets the admin site keep the id of its form."""
    _refuse(room_problems(name=name, room_type=room_type, capacity=capacity))
    room = Room.objects.create(
        id=room_id or uuid.uuid4(),
        organization_id=organization_id,
        name=name,
        room_type=room_type,
        capacity=capacity,
        equipment=equipment,
        created_by=user_id,
        updated_by=user_id,
    )
    changes = {"name": [None, name], "room_type": [None, room_type], "capacity": [None, capacity]}
    _audit(organization_id, user_id, "room_created", "room", room.id, changes)
    return room_view(room)


def change_room(
    room_id: uuid.UUID, *, seen_version: int, changes: Mapping[str, Any], user_id: uuid.UUID
) -> RoomView:
    """REQ-GEN-11, REQ-GEN-08: change a room if nobody saved it since it was loaded."""
    room = Room.objects.get(id=room_id)
    after = {"name": room.name, "room_type": room.room_type, "capacity": room.capacity, **changes}
    _refuse(
        room_problems(
            name=after["name"],
            room_type=after["room_type"],
            capacity=after["capacity"],
            room_id=room_id,
        )
    )
    saved = save_with_version(
        Room, pk=room_id, seen_version=seen_version, changes=changes, user_id=user_id
    )
    _audit(room.organization_id, user_id, "room_changed", "room", room_id, saved.changes)
    room.refresh_from_db()
    return room_view(room)


def import_rooms(
    rows: Sequence[Mapping[str, str]], *, organization_id: uuid.UUID, user_id: uuid.UUID
) -> list[RowProblem]:
    """REQ-GEN-11: the importer of kind `rooms` (columns name, room_type,
    capacity, equipment). Core undoes the whole
    file when any row has a problem."""
    problems = []
    for number, row in enumerate(rows, start=1):
        capacity = row.get("capacity", "").strip()
        if not (capacity.isascii() and capacity.isdigit()):
            problems.append(RowProblem(number, "capacity", "must be a whole number above 0"))
            continue
        try:
            create_room(
                organization_id=organization_id,
                user_id=user_id,
                name=row.get("name", "").strip(),
                room_type=row.get("room_type", "").strip(),
                capacity=int(capacity),
                equipment=row.get("equipment", "").strip(),
            )
        except ApiError as refusal:
            problems += [RowProblem(number, f["name"], f["problem"]) for f in refusal.fields]
    return problems


# --- Slots (REQ-GEN-11) ----------------------------------------------------------------------


def slot_problems(*, day: int, period: int, starts_at: time, ends_at: time) -> list[dict[str, str]]:
    """REQ-GEN-11: a day of the week, a free place in that day, an end after the start, and no
    overlap with the organisation's other slots (domain `slot_problems`)."""
    if not 0 <= day < len(DAY_NAMES):
        return [{"name": "day", "problem": "must be a day of the week"}]
    fields = []
    if Slot.objects.filter(day=day, period=period).exists():
        fields.append({"name": "period", "problem": "that day already has a slot with this number"})
    existing = [
        domain.Slot(str(s.id), s.day, s.period, s.starts_at, s.ends_at)
        for s in Slot.objects.filter(day=day)
    ]
    new = domain.Slot("new", day, period, starts_at, ends_at)
    for problem in domain.slot_problems([*existing, new]):
        if problem.code == domain.SLOT_TIMES and problem.details["slot"] == "new":
            fields.append({"name": "ends_at", "problem": "must be after starts_at"})
        if problem.code == domain.SLOT_OVERLAP and "new" in problem.details.values():
            fields.append({"name": "starts_at", "problem": "overlaps another slot of that day"})
    return fields


def create_slot(
    *,
    organization_id: uuid.UUID,
    user_id: uuid.UUID,
    day: int,
    period: int,
    starts_at: time,
    ends_at: time,
    slot_id: uuid.UUID | None = None,
) -> SlotView:
    """REQ-GEN-11: add a weekly time slot. `slot_id` lets the admin site keep its form's id."""
    _refuse(slot_problems(day=day, period=period, starts_at=starts_at, ends_at=ends_at))
    slot = Slot.objects.create(
        id=slot_id or uuid.uuid4(),
        organization_id=organization_id,
        day=day,
        period=period,
        starts_at=starts_at,
        ends_at=ends_at,
        created_by=user_id,
        updated_by=user_id,
    )
    changes = {
        "day": [None, day],
        "period": [None, period],
        "starts_at": [None, starts_at.isoformat()],
        "ends_at": [None, ends_at.isoformat()],
    }
    _audit(organization_id, user_id, "slot_created", "slot", slot.id, changes)
    return slot_view(slot)


def _clock_time(text: str) -> time | None:
    try:
        return time.fromisoformat(text.strip())
    except ValueError:
        return None


def import_slots(
    rows: Sequence[Mapping[str, str]], *, organization_id: uuid.UUID, user_id: uuid.UUID
) -> list[RowProblem]:
    """REQ-GEN-11: the importer of kind `slots` (columns day as Mon to Sun,
    period from 0, starts_at and ends_at as HH:MM)."""
    problems = []
    for number, row in enumerate(rows, start=1):
        day_name = row.get("day", "").strip()
        period = row.get("period", "").strip()
        starts_at = _clock_time(row.get("starts_at", ""))
        ends_at = _clock_time(row.get("ends_at", ""))
        bad = []
        if day_name not in DAY_NAMES:
            bad.append(RowProblem(number, "day", "must be one of " + ", ".join(DAY_NAMES)))
        if not (period.isascii() and period.isdigit()):
            bad.append(RowProblem(number, "period", "must be a whole number from 0"))
        if starts_at is None:
            bad.append(RowProblem(number, "starts_at", "must be a time such as 09:00"))
        if ends_at is None:
            bad.append(RowProblem(number, "ends_at", "must be a time such as 10:00"))
        if bad or starts_at is None or ends_at is None:
            problems += bad
            continue
        try:
            create_slot(
                organization_id=organization_id,
                user_id=user_id,
                day=DAY_NAMES.index(day_name),
                period=int(period),
                starts_at=starts_at,
                ends_at=ends_at,
            )
        except ApiError as refusal:
            problems += [RowProblem(number, f["name"], f["problem"]) for f in refusal.fields]
    return problems


# --- Timetable versions (REQ-TT-01, REQ-TT-08) ------------------------------------------------


def create_draft(*, organization_id: uuid.UUID, term: str, user_id: uuid.UUID) -> TimetableView:
    """REQ-TT-01: a new draft version of a term, numbered after the term's last version."""
    try:
        with transaction.atomic():  # savepoint: a number taken at the same moment saves nothing
            last = TimetableVersion.objects.filter(term=term).aggregate(Max("number"))
            row = TimetableVersion.objects.create(
                organization_id=organization_id,
                term=term,
                number=(last["number__max"] or 0) + 1,
                status=VersionStatus.DRAFT,
                created_by=user_id,
                updated_by=user_id,
            )
    except IntegrityError as clash:
        raise ApiError(
            "VERSION_CHANGED", "Another version of this term was created at the same moment."
        ) from clash
    changes = {"term": [None, term], "number": [None, row.number], "status": [None, row.status]}
    _audit(
        organization_id, user_id, "timetable_version_created", "timetable_version", row.id, changes
    )
    return timetable_view(row)


# --- Checks, submission and the registrar's decision (REQ-TT-05, REQ-TT-08) -------------------

APPROVAL_KIND = "timetable_version"  # core approvals (D-07, lock L55(c))
REGISTRAR = "registrar"  # docs/02 §3: the registrar approves and publishes (REQ-GEN-04)


def _status_audit(
    organization_id: uuid.UUID, user_id: uuid.UUID, version_id: uuid.UUID, change: StatusChange
) -> None:
    changes = {"status": [change.from_status, change.to_status]}
    _audit(organization_id, user_id, "status_change", "timetable_version", version_id, changes)


def _conflict_fields(conflicts: Sequence[ConflictView]) -> list[dict[str, str]]:
    """D-21, lock L55(d): each conflict in the error body, named by its code, with its numbers
    and its meetings (REQ-TT-05)."""
    fields = []
    for conflict in conflicts:
        numbers = ", ".join(f"{name} {value}" for name, value in sorted(conflict.details.items()))
        meetings = ", ".join(str(key) for key in conflict.meeting_ids)
        fields.append({"name": conflict.code, "problem": f"{numbers}; meetings {meetings}"})
    return fields


def _with_saved_groups(timetable_id: uuid.UUID, inputs: PlanningInputs) -> PlanningInputs:
    """K-47 (G3 A-U6 V-adversarial-01): `store_check` calls it with the version row locked. Its
    caller (the check or submit route, the allocation recheck) reads the inputs before the lock,
    so a generation job that saved meetings in between can leave them without a group those
    meetings name; then the version's groups are read again. A draft's
    meetings are only added or moved, never removed, so inputs that name every group the saved
    meetings name are still right."""
    named = Meeting.objects.filter(timetable_id=timetable_id).values_list("section_id", "lab_group")
    if {group_key(section, label) for section, label in named} <= {g.key for g in inputs.groups}:
        return inputs
    return replace(inputs, groups=version_groups(timetable_id))


def store_check(
    timetable_id: uuid.UUID, *, inputs: PlanningInputs, user_id: uuid.UUID
) -> list[ConflictView]:
    """REQ-TT-05, TR-ALG-05, lock L55(o): run the checker on a stored version and keep the
    result: one `conflict` row per conflict under a new check ID, which becomes the version's
    `last_check_id`. Rows are only added; the meetings, the status and the lock column stay.
    K-47 (V-adversarial-02, K-22 order): the version row is locked before the meetings are read,
    so a check that waits for a writer of the version checks what that writer saved."""
    version = get_or_404(TimetableVersion.objects.select_for_update(), id=timetable_id)
    found = check_version(timetable_id, _with_saved_groups(timetable_id, inputs))
    _keep_check(version, found, user_id)
    return found


def _keep_check(
    version: TimetableVersion, found: Sequence[ConflictView], user_id: uuid.UUID
) -> None:
    """Lock L55(o): write one check's conflict rows under a new check ID and make it the
    version's current check."""
    check_id = uuid.uuid4()
    Conflict.objects.bulk_create(
        Conflict(
            organization_id=version.organization_id,
            timetable=version,
            check_id=check_id,
            code=conflict.code,
            meeting_ids=[str(key) for key in conflict.meeting_ids],
            details=conflict.details,
            created_by=user_id,
            updated_by=user_id,
        )
        for conflict in found
    )
    TimetableVersion.objects.filter(id=version.id).update(last_check_id=check_id)
    changes = {"conflicts": [None, len(found)]}
    _audit(
        version.organization_id,
        user_id,
        "timetable_version_checked",
        "timetable_version",
        version.id,
        changes,
    )


def recheck_open_drafts(term: str, *, user_id: uuid.UUID) -> dict[uuid.UUID, list[ConflictView]]:
    """REQ-FAC-11, lock L55(l): after an approved allocation, every draft of the term is checked
    again and its conflicts stored, with the term's inputs (call 8 once) and each draft's own
    groups. Version 3 keeps the conflicts of AC-TT-02, because load counts approved
    assignments, never meetings (D-12)."""
    drafts = TimetableVersion.objects.filter(term=term, status=VersionStatus.DRAFT)
    facts = term_inputs(term)
    return {
        draft.id: store_check(
            draft.id, inputs=replace(facts, groups=version_groups(draft.id)), user_id=user_id
        )
        for draft in drafts.order_by("number")
    }


def on_allocation_approved(event: AllocationApproved, delivery: Delivery) -> None:
    """REQ-FAC-11, lock L55(l): faculty's `allocation_approved` (handler
    `timetable.allocation`) re-checks the open drafts of its term. A term with no draft asks
    faculty nothing."""
    if not TimetableVersion.objects.filter(term=event.term, status=VersionStatus.DRAFT).exists():
        return
    recheck_open_drafts(event.term, user_id=delivery.system_user_id)


def _copy_as_draft(live: TimetableVersion, user_id: uuid.UUID) -> TimetableVersion:
    """REQ-TT-09: a new draft of the term with the live version's meetings; the live version
    itself never changes."""
    created = create_draft(organization_id=live.organization_id, term=live.term, user_id=user_id)
    Meeting.objects.bulk_create(
        Meeting(
            organization_id=live.organization_id,
            timetable_id=created.id,
            slot_id=row.slot_id,
            hours=row.hours,
            room_id=row.room_id,
            section_id=row.section_id,
            lab_group=row.lab_group,
            course_id=row.course_id,
            teacher_id=row.teacher_id,
            locked=row.locked,
            created_by=user_id,
            updated_by=user_id,
        )
        for row in Meeting.objects.filter(timetable=live)
    )
    return TimetableVersion.objects.get(id=created.id)


def _raise_section_conflicts(
    version: TimetableVersion,
    section_id: uuid.UUID,
    found: Sequence[ConflictView],
    user_id: uuid.UUID,
) -> None:
    """REQ-TT-09, lock L55(o): store a new check that keeps the version's other current
    conflicts and replaces the capacity conflicts of this section's meetings with `found`."""
    section_meetings = set(
        Meeting.objects.filter(timetable=version, section_id=section_id).values_list(
            "id", flat=True
        )
    )
    kept = [
        conflict
        for conflict in current_conflicts(version.id)
        if conflict.code != domain.ROOM_CAPACITY
        or not set(conflict.meeting_ids) <= section_meetings
    ]
    _keep_check(version, [*kept, *found], user_id)


def enrolment_check(
    section_id: uuid.UUID, *, user_id: uuid.UUID
) -> dict[uuid.UUID, list[ConflictView]]:
    """REQ-TT-09, D-12, lock L55(i): after an enrolment, the capacity check for that section
    only, per term: on the newest draft (domain `enrolment_check_targets`), and on the live
    version. Each version is checked with its own groups (`version_groups`: a published
    version's lab groups keep their written sizes, a draft's share the section), and with no
    call 8, so no weekly limit is needed. A conflict found is raised there as a stored check
    that keeps the version's other current conflicts (lock L55(o)); a check that finds nothing
    stores nothing, so the version's earlier conflicts stay current. A conflict on the live
    version also creates a new draft from it unless a newer draft exists (`new_draft_needed`);
    the live version's meetings never change. Returns the conflicts found per version
    checked."""
    raised: dict[uuid.UUID, list[ConflictView]] = {}
    terms = TimetableVersion.objects.values_list("term", flat=True).distinct().order_by("term")
    for term in terms:
        # A-U5 F-1, lock L55(o): lock the term's versions in number order, so a second
        # enrolment check of the term waits here instead of overwriting this one's stored
        # check. Then read them again: a draft that the other check created while this one
        # waited is seen only by a new query.
        list(TimetableVersion.objects.select_for_update().filter(term=term).order_by("number"))
        rows = {row.number: row for row in TimetableVersion.objects.filter(term=term)}
        infos = [domain.VersionInfo(r.number, r.status, r.published_at) for r in rows.values()]
        draft, live = domain.enrolment_check_targets(infos)
        checked = [rows[number] for number in (draft, live) if number is not None]
        live_conflicts: list[domain.Conflict] = []
        for row in checked:
            found = section_capacity(row.id, section_id, version_groups(row.id))
            if row.number == live:
                live_conflicts = found
            raised[row.id] = conflict_views(found)
            if found:
                _raise_section_conflicts(row, section_id, raised[row.id], user_id)
        if live is not None and domain.new_draft_needed(draft, live_conflicts):
            new_draft = _copy_as_draft(rows[live], user_id)
            found = section_capacity(new_draft.id, section_id, version_groups(new_draft.id))
            raised[new_draft.id] = conflict_views(found)
            _keep_check(new_draft, raised[new_draft.id], user_id)
    return raised


def on_student_enrolled(event: StudentEnrolled, delivery: Delivery) -> None:
    """REQ-TT-09, lock L55(i): admissions' `student_enrolled` (handler
    `timetable.enrolment_check`) runs the capacity check for that student's section. An
    organisation with no timetable version asks admissions nothing."""
    if not TimetableVersion.objects.exists():
        return
    enrolment_check(event.section_id, user_id=delivery.system_user_id)


def submit(
    timetable_id: uuid.UUID,
    *,
    inputs: PlanningInputs,
    user_id: uuid.UUID,
    seen_version: int | None = None,
) -> TimetableView:
    """REQ-TT-08, D-21, lock L55(d): the coordinator submits a draft for the registrar's
    approval (REQ-GEN-04, D-07). Only a draft moves (409 INVALID_TRANSITION), and a version
    with any hard conflict is refused with 409 INVALID_TRANSITION, the conflicts in `fields`.
    The check is stored (lock L55(o)), so no older check's conflicts stay current. K-47: the
    version row is locked before the status is read, so a submit that waits for another submit
    of the draft finds it submitted and is refused before it checks, as in a serial order. (A
    submit that waits for a hand move checks the moved draft through `store_check`'s lock.)"""
    version = get_or_404(TimetableVersion.objects.select_for_update(), id=timetable_id)
    current = {"status": version.status, "version": version.version}
    check_transition(domain.VERSION_TRANSITIONS, current, domain.SUBMITTED, seen_version)
    conflicts = store_check(timetable_id, inputs=inputs, user_id=user_id)
    if conflicts:
        raise ApiError(
            "INVALID_TRANSITION",
            "A version with a hard conflict cannot be submitted.",
            fields=_conflict_fields(conflicts),
        )
    change = change_status(
        TimetableVersion,
        pk=timetable_id,
        to_status=domain.SUBMITTED,
        allowed=domain.VERSION_TRANSITIONS,
        user_id=user_id,
        seen_version=seen_version,
    )
    request_approval(
        organization_id=version.organization_id,
        kind=APPROVAL_KIND,
        object_type="timetable_version",
        object_id=timetable_id,
        approver_role=REGISTRAR,
        requested_by=user_id,
    )
    _status_audit(version.organization_id, user_id, timetable_id, change)
    version.refresh_from_db()
    return timetable_view(version)


def _baseline_id(version: TimetableVersion) -> uuid.UUID | None:
    """REQ-TT-08, D-12: the version the changes are counted against: the latest published
    version of the term, or, while nothing is published, the draft this version repaired."""
    return baseline_version_id(version.id)


def _affected(
    version_id: uuid.UUID, baseline_id: uuid.UUID | None
) -> tuple[list[uuid.UUID], list[uuid.UUID]]:
    """REQ-TT-11: the sections and teachers of the meetings that changed (every meeting when
    there is nothing to compare with)."""
    if baseline_id is None:
        changed = meetings(version_id)
    else:
        comparison = compare(baseline_id, version_id)
        changed = [*comparison.removed, *comparison.added]
    sections = sorted({meeting.section_id for meeting in changed})
    teachers = sorted({meeting.teacher_id for meeting in changed})
    return sections, teachers


def _write_lab_groups(version: TimetableVersion, user_id: uuid.UUID) -> None:
    """REQ-GEN-01, locks L55(b), (c): one `lab_group` per section and label (other than the
    whole section) that the version's meetings name, filled with the section's students in
    student-number order (call 10b, domain `fill_lab_groups`); its size is the number of
    members written. Each row has its audit row (REQ-GEN-05)."""
    labels: dict[uuid.UUID, set[str]] = {}
    named = Meeting.objects.filter(timetable=version).exclude(lab_group=domain.WHOLE_SECTION)
    for section_id, lab_group in named.values_list("section_id", "lab_group"):
        labels.setdefault(section_id, set()).add(lab_group)
    if not labels:
        return
    students: dict[uuid.UUID, list[str]] = {}
    for student in admissions_selectors.students_in_sections(labels):  # call 10b, in order
        students.setdefault(student.section_id, []).append(str(student.student_id))
    org_id = version.organization_id
    for section_id in sorted(labels, key=str):
        filled = domain.fill_lab_groups(students.get(section_id, []), sorted(labels[section_id]))
        for name, members in filled.items():
            group = LabGroup.objects.create(
                organization_id=org_id,
                timetable=version,
                section_id=section_id,
                name=name,
                size=len(members),
                created_by=user_id,
                updated_by=user_id,
            )
            changes = {
                "section_id": [None, str(section_id)],
                "name": [None, name],
                "size": [None, len(members)],
            }
            _audit(org_id, user_id, "lab_group_created", "lab_group", group.id, changes)
            for student_id in members:
                member = LabGroupMember.objects.create(
                    organization_id=org_id,
                    lab_group=group,
                    student_id=student_id,
                    created_by=user_id,
                    updated_by=user_id,
                )
                changes = {"lab_group": [None, name], "student_id": [None, student_id]}
                action = "lab_group_member_added"
                _audit(org_id, user_id, action, "lab_group_member", member.id, changes)


def on_version_decision(approval: Approval, approved: bool, decided_by: uuid.UUID) -> None:
    """REQ-TT-08, REQ-GEN-04, D-07, lock L55(c): the registrar's decision on a submitted
    version, called by core's approvals route in the decision's transaction.

    Approved: submitted -> approved -> published in one step, and `timetable_published` names
    the affected sections and teachers (REQ-TT-11, decision note 002). Rejected: back to draft
    with the registrar's note (D-29). On approval the version's laboratory groups and their
    members are written (REQ-GEN-01, `_write_lab_groups`)."""
    version = TimetableVersion.objects.get(id=approval.object_id)
    if not approved:
        change = change_status(
            TimetableVersion,
            pk=version.id,
            to_status=domain.DRAFT,
            allowed=domain.VERSION_TRANSITIONS,
            user_id=decided_by,
            changes={"registrar_note": approval.note},
        )
        _status_audit(version.organization_id, decided_by, version.id, change)
        return
    baseline_id = _baseline_id(version)  # read before this version is published
    # A row timestamp on real time, not a story-clock date (TR-ARC-06, gates addendum 25 K-28):
    # the live version is the latest `published_at` (domain `visible_version`).
    steps: list[tuple[str, dict[str, Any]]] = [
        (domain.APPROVED, {}),
        (domain.PUBLISHED, {"published_at": timezone.now()}),
    ]
    for to_status, changes in steps:
        change = change_status(
            TimetableVersion,
            pk=version.id,
            to_status=to_status,
            allowed=domain.VERSION_TRANSITIONS,
            user_id=decided_by,
            changes=changes,
        )
        _status_audit(version.organization_id, decided_by, version.id, change)
    _write_lab_groups(version, decided_by)
    sections, teachers = _affected(version.id, baseline_id)
    emit(
        TimetablePublished(
            timetable_version_id=version.id,
            term=version.term,
            section_ids=sections,
            teacher_ids=teachers,
        )
    )


# --- Teachers' unavailable times and preferences (D18, D-26, lock L55(n)) ---------------------
# The system admin enters both on the admin site (lock L42). The teacher ID is checked through
# faculty's call 8c (`faculty.selectors.teachers()`, lock L69).


def new_teacher_time_fields(
    model: type[TeacherUnavailableTime] | type[TeacherPreference],
    *,
    teacher_id: uuid.UUID,
    slot_id: uuid.UUID,
) -> list[dict[str, str]]:
    """A teacher of this organisation in faculty (call 8c), a slot of this organisation, and
    one row per teacher and slot (docs/03 §3.2). Fields for a 400 or a form error."""
    if not any(teacher.teacher_id == teacher_id for teacher in faculty_selectors.teachers()):
        return [{"name": "teacher_id", "problem": "no such teacher"}]
    if not Slot.objects.filter(id=slot_id).exists():
        return [{"name": "slot", "problem": "no such slot"}]
    if model.objects.filter(teacher_id=teacher_id, slot_id=slot_id).exists():
        return [{"name": "slot", "problem": "this teacher already has one for this slot"}]
    return []


def category_fields(reason_category: str) -> list[dict[str, str]]:
    allowed = ", ".join(domain.ABSENCE_CATEGORIES)
    problem = f"must be one of {allowed}, or empty"
    return [
        {"name": n, "problem": problem} for n in domain.unavailable_time_problems(reason_category)
    ]


def weight_fields(weight: int) -> list[dict[str, str]]:
    return [{"name": n, "problem": "must be 1 to 5"} for n in domain.preference_problems(weight)]


def add_unavailable_time(
    *,
    organization_id: uuid.UUID,
    user_id: uuid.UUID,
    teacher_id: uuid.UUID,
    slot_id: uuid.UUID,
    reason_category: str = "",
    row_id: uuid.UUID | None = None,
) -> TeacherTimeView:
    """REQ-FAC-01, D-26, D-35: a slot the teacher cannot teach, with an absence category or
    none. Refusals are 400 MALFORMED_REQUEST naming the field (`teacher_id` for a teacher
    faculty does not know, call 8c). `row_id` lets the admin site keep its form's id."""
    problems = category_fields(reason_category)
    _refuse(
        problems
        + new_teacher_time_fields(TeacherUnavailableTime, teacher_id=teacher_id, slot_id=slot_id)
    )
    row = TeacherUnavailableTime.objects.create(
        id=row_id or uuid.uuid4(),
        organization_id=organization_id,
        teacher_id=teacher_id,
        slot_id=slot_id,
        reason_category=reason_category,
        created_by=user_id,
        updated_by=user_id,
    )
    changes = {
        "teacher_id": [None, str(teacher_id)],
        "slot_id": [None, str(slot_id)],
        "reason_category": [None, reason_category],
    }
    action = "teacher_unavailable_time_created"
    _audit(organization_id, user_id, action, "teacher_unavailable_time", row.id, changes)
    return unavailable_time_view(row)


def change_unavailable_time(
    row_id: uuid.UUID, *, seen_version: int, reason_category: str, user_id: uuid.UUID
) -> TeacherTimeView:
    """REQ-FAC-01, REQ-GEN-08: change the category if nobody saved the row since it was
    loaded (never deleted, lock L42)."""
    _refuse(category_fields(reason_category))
    row = get_or_404(TeacherUnavailableTime.objects, id=row_id)
    saved = save_with_version(
        TeacherUnavailableTime,
        pk=row_id,
        seen_version=seen_version,
        changes={"reason_category": reason_category},
        user_id=user_id,
    )
    action = "teacher_unavailable_time_changed"
    _audit(row.organization_id, user_id, action, "teacher_unavailable_time", row_id, saved.changes)
    row.refresh_from_db()
    return unavailable_time_view(row)


def add_preference(
    *,
    organization_id: uuid.UUID,
    user_id: uuid.UUID,
    teacher_id: uuid.UUID,
    slot_id: uuid.UUID,
    weight: int,
    row_id: uuid.UUID | None = None,
) -> TeacherTimeView:
    """REQ-TT-01, D-23, D-26: a teacher's wish not to teach in a slot, with a weight of 1 to 5.
    Refusals are 400 MALFORMED_REQUEST naming the field (`teacher_id` for a teacher faculty
    does not know, call 8c). `row_id` lets the admin site keep its form's id."""
    problems = weight_fields(weight)
    _refuse(
        problems
        + new_teacher_time_fields(TeacherPreference, teacher_id=teacher_id, slot_id=slot_id)
    )
    row = TeacherPreference.objects.create(
        id=row_id or uuid.uuid4(),
        organization_id=organization_id,
        teacher_id=teacher_id,
        slot_id=slot_id,
        weight=weight,
        created_by=user_id,
        updated_by=user_id,
    )
    changes = {
        "teacher_id": [None, str(teacher_id)],
        "slot_id": [None, str(slot_id)],
        "weight": [None, weight],
    }
    _audit(
        organization_id,
        user_id,
        "teacher_preference_created",
        "teacher_preference",
        row.id,
        changes,
    )
    return preference_view(row)


def change_preference(
    row_id: uuid.UUID, *, seen_version: int, weight: int, user_id: uuid.UUID
) -> TeacherTimeView:
    """D-23, REQ-GEN-08: change the weight if nobody saved the row since it was loaded."""
    _refuse(weight_fields(weight))
    row = get_or_404(TeacherPreference.objects, id=row_id)
    saved = save_with_version(
        TeacherPreference,
        pk=row_id,
        seen_version=seen_version,
        changes={"weight": weight},
        user_id=user_id,
    )
    action = "teacher_preference_changed"
    _audit(row.organization_id, user_id, action, "teacher_preference", row_id, saved.changes)
    row.refresh_from_db()
    return preference_view(row)


# --- Hand moves (REQ-TT-06, REQ-TT-10) ---------------------------------------------------------


def _changed_cells_since(draft: TimetableVersion, seen_version: int) -> list[tuple[int, int]]:
    """REQ-TT-10: the (day, period) cells changed in the draft since the coordinator loaded it
    at `seen_version`: the old and new cells of every meeting moved or generated since, as each
    move's or insert's audit row records them (gates addendum 15 T2)."""
    meeting_ids = list(Meeting.objects.filter(timetable=draft).values_list("id", flat=True))
    moves = AuditEvent.objects.filter(
        action__in=["meeting_moved", MEETING_GENERATED],
        object_type="meeting",
        object_id__in=meeting_ids,
    )
    cells: set[tuple[int, int]] = set()
    for changes in moves.values_list("changes", flat=True):
        if changes["draft_version"][1] > seen_version:
            for moved_cells in changes["cells"]:
                cells.update((day, period) for day, period in moved_cells)
    return sorted(cells)


def _version_changed(draft: TimetableVersion, seen_version: int) -> ApiError:
    """REQ-TT-10, lock L55(f): 409 VERSION_CHANGED with the changed cells."""
    cells = _changed_cells_since(draft, seen_version)
    fields = [
        {"name": "cell", "problem": f"{DAY_NAMES[day]} period {period}"} for day, period in cells
    ]
    message = "Someone else saved this draft after you loaded it."
    return ApiError("VERSION_CHANGED", message, fields=fields, current_version=draft.version)


def move_meeting(
    meeting_id: uuid.UUID,
    *,
    slot_id: uuid.UUID,
    room_id: uuid.UUID,
    seen_version: int,
    inputs: PlanningInputs,
    user_id: uuid.UUID,
) -> MeetingView:
    """REQ-TT-06, locks L55(e), (f), (g): the coordinator moves a meeting of a draft to another
    first slot and room. Only a draft changes (409 INVALID_TRANSITION). `seen_version` is the
    draft's version when it was loaded (If-Match is per draft); a stale one gives 409
    VERSION_CHANGED with the changed cells (REQ-TT-10). A move that breaks a hard rule is
    refused with 422 NOT_SOLVABLE and each checker code in `fields` (domain `check_move`). A
    saved move stores a check of the moved draft (lock L55(o)), so its current conflicts are
    never those of the meetings before the move. K-47 (V-adversarial-01, K-22 order): the draft
    row is locked before the meetings are read. The route's inputs are used as given: a client's
    If-Match is a version it read before the route read the inputs, and a generation job that
    saved meetings since raised the version, so that move is 409 VERSION_CHANGED."""
    row = get_or_404(Meeting.objects, id=meeting_id)
    draft = TimetableVersion.objects.select_for_update().get(id=row.timetable_id)
    if draft.status != VersionStatus.DRAFT:
        raise ApiError("INVALID_TRANSITION", "Only a draft version changes.")
    if not domain.can_move_by_hand(row.locked):  # D-52, 013 W-12
        raise ApiError("INVALID_TRANSITION", "Unlock the meeting first.")
    if seen_version != draft.version:
        raise _version_changed(draft, seen_version)
    slot = Slot.objects.filter(id=slot_id).first()
    room = Room.objects.filter(id=room_id).first()
    if slot is None or room is None:
        missing = [name for name, found in (("slot", slot), ("room", room)) if found is None]
        fields = [{"name": name, "problem": f"no such {name}"} for name in missing]
        raise ApiError("MALFORMED_REQUEST", "Some fields are not valid.", fields=fields)
    week = [
        domain.Slot(str(s.id), s.day, s.period, s.starts_at, s.ends_at) for s in Slot.objects.all()
    ]
    if (slot.day, slot.period) not in domain.start_cells(week, row.hours):
        problem = "the meeting's hours do not fit in a row from this slot"
        _refuse([{"name": "slot", "problem": problem}])

    stored = [domain_meeting(view, inputs) for view in meetings(draft.id)]
    before = next(meeting for meeting in stored if meeting.key == str(row.id))
    moved = replace(before, day=slot.day, start=slot.period, room=room.name)
    rooms = [domain.Room(r.name, r.room_type, r.capacity) for r in Room.objects.all()]
    groups, courses, teachers = list(inputs.groups), list(inputs.courses), list(inputs.teachers)
    broken = domain.check_move(stored, moved, groups, courses, teachers, rooms)
    if broken:
        fields = _conflict_fields(conflict_views(broken, inputs))
        raise ApiError("NOT_SOLVABLE", "This move breaks a hard rule.", fields=fields)

    # TR-CON-04: compare-and-set on the draft, so of two saves from one version only one wins.
    saved = TimetableVersion.objects.filter(id=draft.id, version=seen_version).update(
        version=F("version") + 1, updated_by=user_id, updated_at=timezone.now()
    )
    if saved == 0:
        draft.refresh_from_db()
        raise _version_changed(draft, seen_version)
    Meeting.objects.filter(id=row.id).update(
        slot=slot,
        room=room,
        version=F("version") + 1,
        updated_by=user_id,
        updated_at=timezone.now(),
    )
    changes = {
        "slot": [str(row.slot_id), str(slot.id)],
        "room": [str(row.room_id), str(room.id)],
        "cells": [before.cells(), moved.cells()],
        "draft_version": [seen_version, seen_version + 1],
    }
    _audit(draft.organization_id, user_id, "meeting_moved", "meeting", row.id, changes)
    store_check(draft.id, inputs=inputs, user_id=user_id)  # lock L55(o): the moved draft
    return meeting_view(Meeting.objects.select_related("slot", "room").get(id=row.id))


def set_meeting_lock(
    meeting_id: uuid.UUID, *, locked: bool, seen_version: int, user_id: uuid.UUID
) -> MeetingView:
    """D-52, decision note 013 W-12 (K-44 R11, K-46 R45): the coordinator locks or unlocks a
    meeting of a draft. Only a draft changes (409 INVALID_TRANSITION); a stale `seen_version`
    gives 409 VERSION_CHANGED; then a meeting already in that state is a no-op (no audit row,
    no version change). Otherwise the draft's version goes up by one by compare-and-set, as a
    move does (REQ-TT-10, TR-CON-04), and the change is audited as `meeting_locked` or
    `meeting_unlocked`."""
    row = get_or_404(Meeting.objects.select_related("timetable"), id=meeting_id)
    draft = row.timetable
    if not domain.can_set_lock(draft.status):
        raise ApiError("INVALID_TRANSITION", "Only a draft version changes.")
    if seen_version != draft.version:
        raise _version_changed(draft, seen_version)
    if row.locked != locked:
        saved = TimetableVersion.objects.filter(id=draft.id, version=seen_version).update(
            version=F("version") + 1, updated_by=user_id, updated_at=timezone.now()
        )
        if saved == 0:
            draft.refresh_from_db()
            raise _version_changed(draft, seen_version)
        Meeting.objects.filter(id=row.id).update(
            locked=locked, version=F("version") + 1, updated_by=user_id, updated_at=timezone.now()
        )
        action = "meeting_locked" if locked else "meeting_unlocked"
        changes = {
            "locked": [row.locked, locked],
            "draft_version": [seen_version, seen_version + 1],
        }
        _audit(draft.organization_id, user_id, action, "meeting", row.id, changes)
    return meeting_view(Meeting.objects.select_related("slot", "room").get(id=row.id))


# --- Generation (REQ-TT-01 to REQ-TT-04, TR-ALG-02, TR-ALG-03, TR-ALG-05; gates addendum 15 T2) -

GENERATE_JOB = "timetable.generate"  # TR-ARC-05: the worker places the meetings
MEETING_GENERATED = "meeting_generated"  # audit action of a meeting generation inserted


def _open_draft(timetable_id: uuid.UUID, seen_version: int | None) -> TimetableVersion:
    """Lock L55(g): only a draft changes (409 INVALID_TRANSITION). A sent If-Match that is not
    the draft's lock column gives 409 VERSION_CHANGED with the changed cells (L53, REQ-TT-10).
    404 for a version of another organisation or none (TR-API-07)."""
    version = get_or_404(TimetableVersion.objects, id=timetable_id)
    if version.status != VersionStatus.DRAFT:
        raise ApiError("INVALID_TRANSITION", "Only a draft version changes.")
    if seen_version is not None and seen_version != version.version:
        raise _version_changed(version, seen_version)
    return version


def _rooms() -> list[domain.Room]:
    """The organisation's rooms in domain form, keyed by name (unique per organisation)."""
    return [domain.Room(r.name, r.room_type, r.capacity) for r in Room.objects.all()]


def _week() -> list[domain.Slot]:
    return [
        domain.Slot(str(s.id), s.day, s.period, s.starts_at, s.ends_at) for s in Slot.objects.all()
    ]


def _published_baseline(term: str, inputs: PlanningInputs) -> list[domain.Meeting] | None:
    """docs/02 §6.1, D-12: the meetings changes are counted against in generation: those of
    the term's published version (domain `visible_version`), or None while none is."""
    rows = list(TimetableVersion.objects.filter(term=term, status=VersionStatus.PUBLISHED))
    infos = [domain.VersionInfo(row.number, row.status, row.published_at) for row in rows]
    number = domain.visible_version(infos)
    if number is None:
        return None
    live = next(row for row in rows if row.number == number)
    return [domain_meeting(view, inputs) for view in meetings(live.id)]


def _generation_snapshot(draft: TimetableVersion, inputs: PlanningInputs) -> domain.Snapshot:
    """Gates addendum 15 T2, lock L55(j): every meeting the draft has stays fixed; generation
    places the missing meetings of the term's recorded assignments (`meetings_to_place`). The
    preferences come from the snapshot assembly (D-23, L55(n))."""
    fixed = [domain_meeting(view, inputs) for view in meetings(draft.id)]
    return domain.Snapshot(
        groups=list(inputs.groups),
        courses=list(inputs.courses),
        teachers=list(inputs.teachers),
        rooms=_rooms(),
        slots=_week(),
        fixed=fixed,
        to_place=domain.meetings_to_place(inputs.teaching, fixed),
        baseline=_published_baseline(draft.term, inputs),
        preferences=list(inputs.preferences),
    )


def _precheck(snapshot: domain.Snapshot) -> list[domain.Problem]:
    """REQ-TT-02, TR-ALG-02: the pre-check of one (group, course) for each pair generation
    still places. The demand counts each such pair's full weekly hours, the hours the draft
    already holds included, so only the fixed meetings of other pairs are the locked hours
    taken off the supply; each hour is counted once. The grid is days x periods (REQ-TT-01:
    5 x 6 in P0)."""
    pairs = {(item.group, item.course) for item in snapshot.to_place}
    needs = [domain.GroupCourse(group, course) for group, course in sorted(pairs)]
    others = [m for m in snapshot.fixed if (m.group, m.course) not in pairs]
    days = len({slot.day for slot in snapshot.slots})
    periods = len({slot.period for slot in snapshot.slots})
    return domain.precheck(
        needs,
        snapshot.groups,
        snapshot.courses,
        snapshot.teachers,
        snapshot.rooms,
        others,
        days,
        periods,
    )


def _numbers(details: Mapping[str, int | str]) -> str:
    return ", ".join(f"{name} {value}" for name, value in sorted(details.items()))


def queue_generation(
    timetable_id: uuid.UUID, *, seen_version: int | None, user_id: uuid.UUID
) -> Job:
    """REQ-TT-02, TR-ALG-02, AC-TT-04, lock L55(g): a draft only (409), checked now on the
    inputs the job will use; any problem gives 422 NOT_SOLVABLE with each problem's code and
    numbers (a teacher or course by ID, T3) and queues nothing. Otherwise the job
    `timetable.generate` is queued. No weekly limit: 422 naming `weekly_limit` (T7)."""
    draft = _open_draft(timetable_id, seen_version)
    inputs = planning_inputs(draft.id, for_generation=True)
    problems = _precheck(_generation_snapshot(draft, inputs))
    if problems:
        fields = [
            {"name": p.code, "problem": _numbers(named_by_id(p.details, inputs))} for p in problems
        ]
        message = (
            "Generation cannot start: the inputs fail the pre-check. Options: split days, add a "
            "room, reduce a group."
        )
        raise ApiError("NOT_SOLVABLE", message, fields=fields)
    return enqueue_job(
        organization_id=draft.organization_id,
        kind=GENERATE_JOB,
        created_by=user_id,
        payload={"timetable_id": str(draft.id)},
    )


def _rows_for(
    version: TimetableVersion,
    placed: Sequence[domain.Meeting],
    groups: Sequence[domain.Group],
    inputs: PlanningInputs,
    user_id: uuid.UUID,
    locked: frozenset[str] = frozenset(),
) -> list[Meeting]:
    """T3: domain meetings as unsaved rows of `version`, through the reverse of the snapshot's
    keys: the slot by (day, start), the room by name, the section and laboratory group from the
    meeting's `Group` (a key is never read apart), the course and teacher by the IDs call 8
    keys. A meeting whose key is in `locked` stays locked (REQ-TT-01)."""
    group_by_key = {group.key: group for group in groups}
    slot_at = {(slot.day, slot.period): slot for slot in Slot.objects.all()}
    room_named = {room.name: room for room in Room.objects.all()}
    course_ids = {key: course_id for course_id, key in inputs.course_keys.items()}
    teacher_ids = {key: teacher_id for teacher_id, key in inputs.teacher_keys.items()}
    rows = []
    for meeting in placed:
        group = group_by_key[meeting.group]
        rows.append(
            Meeting(
                organization_id=version.organization_id,
                timetable=version,
                slot=slot_at[(meeting.day, meeting.start)],
                hours=meeting.hours,
                room=room_named[meeting.room],
                section_id=uuid.UUID(group.section),
                lab_group=group.lab_group or domain.WHOLE_SECTION,
                course_id=course_ids[meeting.course],
                teacher_id=teacher_ids[meeting.teacher],
                locked=meeting.key in locked,
                created_by=user_id,
                updated_by=user_id,
            )
        )
    return rows


def _item_ids(
    item: domain.ToPlace, groups: Sequence[domain.Group], inputs: PlanningInputs
) -> dict[str, str | int]:
    """REQ-TT-04, T3: a meeting that was not placed, named by IDs."""
    group = next(g for g in groups if g.key == item.group)
    course_ids = {key: str(course_id) for course_id, key in inputs.course_keys.items()}
    teacher_ids = {key: str(teacher_id) for teacher_id, key in inputs.teacher_keys.items()}
    return {
        "course_id": course_ids[item.course],
        "section_id": group.section,
        "group_label": group.lab_group or domain.WHOLE_SECTION,
        "teacher_id": teacher_ids[item.teacher],
        "hours": item.hours,
    }


def run_generation(job: Job) -> dict[str, Any]:
    """Job `timetable.generate` (REQ-TT-03, REQ-TT-04, TR-ALG-03, TR-ALG-05, T2, L55(g), (o)).

    It locks the draft; a version that is no longer a draft saves nothing. The backtracking
    solver places the missing meetings within 60 seconds (TR-NFR-02), reporting progress to
    core's progress table (D24 Q34(a)). The placed meetings are inserted with one audit row
    each (their cells and the draft's lock column before and after, for REQ-TT-10), the lock
    column goes up once, and the checker's result on the saved draft is stored (TR-ALG-05,
    L55(o)), so a hard conflict is never stored as none. All in the job's one savepoint. The
    actor is the coordinator who asked."""
    user_id = job.created_by
    draft = TimetableVersion.objects.select_for_update().get(
        id=uuid.UUID(job.payload["timetable_id"])
    )
    if draft.status != VersionStatus.DRAFT:
        reason = "the version is no longer a draft"
        return {"timetable_id": str(draft.id), "placed": 0, "reason": reason}
    inputs = planning_inputs(draft.id, for_generation=True)
    snapshot = _generation_snapshot(draft, inputs)
    report_progress(job, done=0, total=len(snapshot.to_place))

    def progress(placed: int, total: int) -> None:
        report_progress(job, done=placed, total=total)

    result = domain.solve(snapshot, domain.SolveOptions(clock=monotonic, progress=progress))
    if result.placed:
        old = draft.version
        rows = _rows_for(draft, result.placed, snapshot.groups, inputs, user_id)
        for row, meeting in zip(rows, result.placed, strict=True):
            row.save()
            changes = {
                "slot": [None, str(row.slot_id)],
                "room": [None, str(row.room_id)],
                "cells": [[], meeting.cells()],
                "draft_version": [old, old + 1],
            }
            _audit(draft.organization_id, user_id, MEETING_GENERATED, "meeting", row.id, changes)
        TimetableVersion.objects.filter(id=draft.id).update(
            version=F("version") + 1, updated_by=user_id, updated_at=timezone.now()
        )
    saved_inputs = replace(inputs, groups=version_groups(draft.id))
    found = store_check(draft.id, inputs=saved_inputs, user_id=user_id)
    return {
        "timetable_id": str(draft.id),
        "placed": len(result.placed),
        "stopped_by": result.stopped_by,
        "penalty": result.penalty,
        "unplaced": [_item_ids(item, snapshot.groups, inputs) for item in result.unplaced],
        "conflicts": len(found),
    }


# --- Repairs (REQ-TT-07, TR-ALG-04, TR-ALG-05, D-12; gates addendum 15 T1, T3) ---------------

REPAIR_JOB = "timetable.repair"  # TR-ARC-05: the worker searches for the repair


def queue_repair(
    timetable_id: uuid.UUID,
    *,
    conflicts: Sequence[tuple[str, Sequence[uuid.UUID]]] | None,
    allow_split: bool,
    max_changes: int | None,
    seen_version: int | None,
    user_id: uuid.UUID,
) -> Job:
    """REQ-TT-07, lock L55(g): a draft only (409; a stale If-Match gives 409 VERSION_CHANGED,
    L53). No weekly limit: 422 naming `weekly_limit` (T7), before anything is queued.
    `conflicts` picks current conflicts of the draft by code and meetings, as the check
    returned them; None picks every current one (inference). A pick that is not a current
    conflict is 400 naming `conflicts`; no current conflict at all is 422 NOT_SOLVABLE. The job
    `timetable.repair` gets the IDs as text."""
    draft = _open_draft(timetable_id, seen_version)
    term_facts(draft.term)  # T7: call 8 refuses without a weekly limit
    current = [
        [c.code, sorted(str(key) for key in c.meeting_ids)] for c in current_conflicts(draft.id)
    ]
    selected = current
    if conflicts is not None:
        selected = [[code, sorted(str(key) for key in keys)] for code, keys in conflicts]
        if any(pick not in current for pick in selected):
            problem = {"name": "conflicts", "problem": "not a current conflict of this draft"}
            raise ApiError(
                "MALFORMED_REQUEST", "Pick conflicts from the draft's last check.", fields=[problem]
            )
    if not selected:
        problem = {"name": "conflicts", "problem": "the draft has no current conflict"}
        message = "The draft has no current conflict to repair. Run the check first."
        raise ApiError("NOT_SOLVABLE", message, fields=[problem])
    payload = {
        "timetable_id": str(draft.id),
        "conflicts": selected,
        "allow_split": allow_split,
        "max_changes": max_changes,
    }
    return enqueue_job(
        organization_id=draft.organization_id,
        kind=REPAIR_JOB,
        created_by=user_id,
        payload=payload,
    )


def _d12_teachers(
    term: str, plan: domain.RepairPlan, groups: Sequence[domain.Group], inputs: PlanningInputs
) -> dict[str, str]:
    """D-12, call 8b (lock L36): the teacher of each new or moving meeting, from faculty's
    docs/02 §7.1 rule keeping the current teacher within the limit. Faculty is asked for the new
    meetings first, then the moving ones, in one call, so B1 keeps Dr. Kulkarni (16 to 18)
    before B2 goes to Arjun Rao (14 to 16) (AC-TT-03). Returned as meeting key -> call 8 key;
    a meeting with no proposed teacher is left out, so the repair keeps its teacher and its own
    checks report the problem (domain `repair`)."""
    group_by_key = {group.key: group for group in groups}
    course_ids = {key: course_id for course_id, key in inputs.course_keys.items()}
    teacher_ids = {key: teacher_id for teacher_id, key in inputs.teacher_keys.items()}
    asked = [(item.key, item.group, item.course, item.hours, item.teacher) for item in plan.new]
    asked += [(m.key, m.group, m.course, m.hours, m.teacher) for m in plan.moving]
    open_groups = []
    for _, group_of, course, hours, teacher in asked:
        group = group_by_key[group_of]
        open_groups.append(
            faculty_selectors.OpenGroupIn(
                course_id=course_ids[course],
                section_id=uuid.UUID(group.section),
                group_label=group.lab_group or domain.WHOLE_SECTION,
                hours=hours,
                current_teacher_id=teacher_ids[teacher],
            )
        )
    proposed = faculty_selectors.propose_teachers(term, open_groups)  # call 8b
    teacher_for = {}
    for item, row in zip(asked, proposed, strict=True):
        if row.teacher_id is not None:
            teacher_for[item[0]] = inputs.teacher_keys[row.teacher_id]
    return teacher_for


def run_repair(job: Job) -> dict[str, Any]:
    """Job `timetable.repair` (REQ-TT-07, TR-ALG-04, TR-ALG-05, D-12, T1, T3).

    It locks the draft under repair, which never changes; a version that is no longer a draft
    saves nothing. The selected conflicts are read again from the draft's current check; a
    locked meeting stays out of them, because locked meetings never move (REQ-TT-03,
    inference); when none is left with a meeting that may move, nothing is saved. The
    repair (`plan_repair`, faculty's teachers, `repair`) is exact (L32) and counts changes
    against the draft under repair (D-12). When a repair exists it is saved as a new draft
    with a `repair_proposal` naming both, and the checker's result on the new draft is stored
    (TR-ALG-05, L55(o)); a kept meeting keeps its `locked`. When none exists, only the
    proposal is saved, with the reasons and their numbers. The repair never records teaching
    assignments: the head does (D-12). Teachers and courses are named by ID (T3). All in the
    job's one savepoint; the actor is the coordinator who asked."""
    user_id = job.created_by
    source = TimetableVersion.objects.select_for_update().get(
        id=uuid.UUID(job.payload["timetable_id"])
    )
    if source.status != VersionStatus.DRAFT:
        reason = "the version is no longer a draft"
        return {"timetable_id": str(source.id), "proposal_id": None, "reason": reason}
    inputs = planning_inputs(source.id)
    views = meetings(source.id)
    draft = [domain_meeting(view, inputs) for view in views]
    locked = frozenset(str(view.id) for view in views if view.locked)
    wanted = job.payload["conflicts"]  # [code, sorted meeting IDs] pairs
    selected = []
    for conflict in current_conflicts(source.id):
        keys = sorted(str(key) for key in conflict.meeting_ids)
        free = tuple(key for key in keys if key not in locked)
        if [conflict.code, keys] in wanted and free:
            selected.append(domain.Conflict(conflict.code, free, {}))
    if not selected:  # changed since the request, or only locked meetings
        reason = "no selected current conflict has a meeting that may move"
        return {"timetable_id": str(source.id), "proposal_id": None, "reason": reason}

    rooms = _rooms()
    allow_split, max_changes = job.payload["allow_split"], job.payload["max_changes"]
    plan = domain.plan_repair(draft, selected, allow_split, inputs.groups, inputs.courses, rooms)
    groups = [*inputs.groups, *plan.new_groups]
    result = domain.repair(
        draft,
        plan,
        _d12_teachers(source.term, plan, groups, inputs),
        inputs.groups,
        inputs.courses,
        inputs.teachers,
        rooms,
        _week(),
        max_changes,
        domain.SolveOptions(clock=monotonic),
        preferences=inputs.preferences,
    )
    new_draft = None
    if not result.problems:
        created = create_draft(
            organization_id=source.organization_id, term=source.term, user_id=user_id
        )
        new_draft = TimetableVersion.objects.get(id=created.id)
        rows = _rows_for(new_draft, result.meetings, groups, inputs, user_id, locked)
        Meeting.objects.bulk_create(rows)
    problems = [{"code": p.code, **named_by_id(p.details, inputs)} for p in result.problems]
    proposal = RepairProposal.objects.create(
        organization_id=source.organization_id,
        source=source,
        result=new_draft,
        allow_split=allow_split,
        max_changes=max_changes,
        changed=result.changed,
        penalty=result.penalty,
        problems=problems,
        created_by=user_id,
        updated_by=user_id,
    )
    result_id = None if new_draft is None else str(new_draft.id)
    changes = {
        "source": [None, str(source.id)],
        "result": [None, result_id],
        "changed": [None, result.changed],
        "problems": [None, problems],
    }
    _audit(
        source.organization_id, user_id, "repair_proposed", "repair_proposal", proposal.id, changes
    )
    if new_draft is not None:
        saved_inputs = replace(inputs, groups=version_groups(new_draft.id))
        store_check(new_draft.id, inputs=saved_inputs, user_id=user_id)  # TR-ALG-05
    return {
        "timetable_id": str(source.id),
        "proposal_id": str(proposal.id),
        "result_id": result_id,
        "changed": result.changed,
        "penalty": result.penalty,
        "problems": problems,
    }
