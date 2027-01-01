"""TimeTable endpoints (docs/03 §5.2, row "Timetable").

Mounted once in campus/config/api.py (decision note 001). Each endpoint declares its permission
with auth=Permission(...) (TR-SEC-03) and lists its refusals with the TR-API-06 body, so Swagger
at /api/v1/docs shows them under the tag "timetable" (TR-API-08).

Every route of the row is built: create a draft, read a version (also as `published`, lock
L55(h)), compare two versions, check a version, submit a draft, move a meeting of a draft,
generate a draft's missing meetings and repair a draft's conflicts. Check, submit, move,
generate and repairs read their planning inputs from the snapshot assembly
(`selectors.planning_inputs`); generate and repairs answer 202 with a job (TR-API-05). The
registrar decides on a submitted version through core's approvals route (kind
`timetable_version`, D-07).

For the website (decision note 013, K-44, K-46): the version list, the stored conflicts, the
grid frame, the possible cells of a hand move, locking and unlocking a meeting (D-52), the
names on every meeting (D-45) and the comparison with the baseline (W-13).
"""

import uuid
from collections.abc import Sequence
from dataclasses import replace
from datetime import datetime, time
from typing import Literal

from django.http import HttpRequest, JsonResponse
from ninja import Field, Query, Router, Schema, Status
from pydantic import ConfigDict

from campus.accounts.permissions import (
    Capability,
    Permission,
    Scope,
    check_object_access,
    has_permission,
    scopes_for,
    signed_in_user,
)
from campus.admissions import selectors as admissions_selectors
from campus.core.errors import ApiError, ErrorOut
from campus.core.idempotency import run_once
from campus.core.jobs import JobAcceptedOut, accepted
from campus.core.locking import IF_MATCH_HEADER, read_if_match
from campus.core.pagination import PageParams, check_filters
from campus.faculty import selectors as faculty_selectors
from campus.timetable import selectors, services
from campus.timetable.models import VersionStatus

router = Router(tags=["timetable"])

ERRORS = {400: ErrorOut, 401: ErrorOut, 403: ErrorOut, 404: ErrorOut}


class TimetableIn(Schema):
    model_config = ConfigDict(extra="forbid")

    term: str = Field(min_length=1, max_length=40, description="The term, for example 2027-JAN.")


class TimetableOut(Schema):
    id: uuid.UUID
    term: str
    number: int = Field(description="The version number people use, such as 3 or 4.")
    status: str = Field(description="draft, submitted, approved or published (REQ-TT-08).")
    version: int = Field(description="Optimistic-lock counter (TR-API-03).")
    published_at: datetime | None
    registrar_note: str = Field(
        description="The registrar's note of a rejection (D-29); empty for readers who do not "
        "view drafts (013 S4-12, K-44 R16)."
    )


class MeetingOut(Schema):
    id: uuid.UUID
    day: int = Field(description="0 is Monday.")
    period: int = Field(description="0 is the first slot of the day.")
    starts_at: time
    ends_at: time = Field(description="End of the first slot; the meeting lasts `hours` slots.")
    hours: int
    room_id: uuid.UUID
    room_name: str
    section_id: uuid.UUID
    lab_group: str = Field(description='A laboratory group, or "*" for the whole section.')
    course_id: uuid.UUID
    teacher_id: uuid.UUID
    locked: bool
    # D-45, decision note 013 S4-7: "" for an ID admissions or faculty does not know.
    section_name: str
    course_name: str
    teacher_name: str


class MeetingMoveIn(Schema):
    model_config = ConfigDict(extra="forbid")

    slot_id: uuid.UUID = Field(description="The meeting's new first slot.")
    room_id: uuid.UUID = Field(description="The meeting's new room.")


class MeetingMovedOut(Schema):
    meeting: MeetingOut
    timetable: TimetableOut = Field(description="The draft, with its new `version` (L55(f)).")


class ConflictOut(Schema):
    code: str = Field(description="A hard rule of docs/02 §6.1, for example TEACHER_CLASH.")
    meeting_ids: list[uuid.UUID]
    details: dict[str, int | str] = Field(
        description="The numbers to show; a teacher or course is named by its faculty ID."
    )


class CheckOut(Schema):
    timetable: TimetableOut
    conflicts: list[ConflictOut]


class CompareQuery(Schema):
    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    compared_with: uuid.UUID | None = Field(
        default=None,
        alias="with",
        description="The version to compare with; missing: the baseline of REQ-TT-08 and D-12 "
        "(013 W-13).",
    )


class TimetableDetailOut(Schema):
    timetable: TimetableOut
    meetings: list[MeetingOut]


class TimetablePage(Schema):
    items: list[TimetableOut]
    next_cursor: str | None


class RoomOut(Schema):
    id: uuid.UUID
    name: str
    room_type: str
    capacity: int


class SlotOut(Schema):
    id: uuid.UUID
    day: int = Field(description="0 is Monday.")
    period: int = Field(description="0 is the first slot of the day.")
    starts_at: time
    ends_at: time


class FrameSectionOut(Schema):
    id: uuid.UUID
    name: str
    size: int = Field(description="Enrolled students (call 7).")


class FrameOut(Schema):
    rooms: list[RoomOut]
    slots: list[SlotOut]
    sections: list[FrameSectionOut]


class ComparisonOut(Schema):
    timetable: TimetableOut
    compared_with: TimetableOut | None = Field(description="Null when there is no baseline.")
    removed: list[MeetingOut] = Field(description="Meetings only in `compared_with`.")
    added: list[MeetingOut] = Field(description="Meetings only in `timetable`.")
    changed_count: int = Field(
        description="Meetings of `timetable` with no identical meeting in `compared_with` "
        "(domain count_changed_meetings); for a head of department, of the rows shown (013 "
        "W-13, K-44 R12)."
    )


def _found(timetable_id: uuid.UUID) -> selectors.TimetableView:
    found = selectors.timetable(timetable_id)
    if found is None:  # missing, or another organisation's (TR-API-07)
        raise ApiError("NOT_FOUND", "Not found.")
    return found


def _named(value: str) -> selectors.TimetableView:
    """Lock L55(h): `{v}` is a version's ID, or `published` for the version people see
    (AC-TT-05)."""
    if value == "published":
        visible = selectors.visible_timetable()
        if visible is None:
            raise ApiError("NOT_FOUND", "No version is published yet.")
        return visible
    try:
        timetable_id = uuid.UUID(value)
    except ValueError:
        problem = {"name": "timetable_id", "problem": "must be a version ID or published"}
        raise ApiError("MALFORMED_REQUEST", "Name a version.", fields=[problem]) from None
    return _found(timetable_id)


def _is_live(found: selectors.TimetableView) -> bool:
    """REQ-TT-08, gates addendum 25 K-28: `found` is the version teachers, students and
    guardians see, the one `GET /timetables/published` returns."""
    live = selectors.visible_timetable()
    return live is not None and live.id == found.id


def _check_draft_view(
    request: HttpRequest, found: selectors.TimetableView
) -> frozenset[uuid.UUID] | None:
    """docs/02 §3 "Timetable drafts", TR-SEC-04: the roles that view drafts. A head of
    department passes when they head a department (S4, the one faculty selector), and then sees
    only meetings of their departments' courses: those departments are returned. None means
    every meeting (Scope.ALL). Any other reader of the organisation gets 403, as for a
    published version, so the answer does not tell a draft apart (gates addendum 25 K-20)."""
    user = signed_in_user(request)
    departments = faculty_selectors.departments_headed_by(user.id)
    check_object_access(
        user,
        Capability.TIMETABLE_DRAFTS_VIEW,
        {Scope.OWN_DEPARTMENT: lambda: bool(departments)},
        object_type="timetable_version",
        object_id=found.id,
    )
    if Scope.ALL in scopes_for(user, Capability.TIMETABLE_DRAFTS_VIEW):
        return None
    return departments


def _check_draft_reader(request: HttpRequest) -> None:
    """013 S4-3 and S4-8, K-46 R42: the roles that view drafts, for a read that names no
    version; a head of department passes when they head a department, as in
    `_check_draft_view`, and is refused with 403 otherwise (audited)."""
    user = signed_in_user(request)
    check_object_access(
        user,
        Capability.TIMETABLE_DRAFTS_VIEW,
        {Scope.OWN_DEPARTMENT: lambda: bool(faculty_selectors.departments_headed_by(user.id))},
        object_type="timetable_version",
        object_id=None,
    )


def _own_department_courses(
    rows: Sequence[selectors.MeetingView], departments: frozenset[uuid.UUID] | None
) -> frozenset[uuid.UUID] | None:
    """TR-SEC-04, gates addendum 15 T4: the courses of `rows` that belong to a department the
    head heads, asking faculty once per distinct course (`department_of_course`); None (every
    course) when `departments` is None."""
    if departments is None:
        return None
    return frozenset(
        course_id
        for course_id in {row.course_id for row in rows}
        if faculty_selectors.department_of_course(course_id) in departments
    )


def _shown(
    rows: Sequence[selectors.MeetingView], courses: frozenset[uuid.UUID] | None
) -> list[selectors.MeetingView]:
    return [row for row in rows if courses is None or row.course_id in courses]


def _shown_conflicts(
    conflicts: Sequence[selectors.ConflictView],
    rows: Sequence[selectors.MeetingView],
    courses: frozenset[uuid.UUID] | None,
) -> list[selectors.ConflictView]:
    """013 S4-6, K-44 R13, K-46 R46 (TR-SEC-04): for a head of department (`courses` not
    None), the conflicts that involve a shown meeting, with the shown meetings' IDs only and
    without a detail that names an ID of a hidden meeting, course, teacher or section."""
    if courses is None:
        return list(conflicts)
    shown = _shown(rows, courses)
    shown_ids = {row.id for row in shown}
    visible = {str(v) for row in shown for v in (row.course_id, row.teacher_id, row.section_id)}
    hidden = {
        str(v)
        for row in rows
        if row.id not in shown_ids
        for v in (row.id, row.course_id, row.teacher_id, row.section_id)
    } - visible
    return [
        replace(
            conflict,
            meeting_ids=tuple(i for i in conflict.meeting_ids if i in shown_ids),
            details={k: v for k, v in conflict.details.items() if str(v) not in hidden},
        )
        for conflict in conflicts
        if shown_ids & set(conflict.meeting_ids)
    ]


@router.post(
    "/timetables",
    auth=Permission(Capability.TIMETABLE_DRAFTS_EDIT),
    response={201: TimetableOut, **ERRORS, 409: ErrorOut},
    summary="Create a draft timetable version for a term (REQ-TT-01)",
)
def create_timetable(request: HttpRequest, payload: TimetableIn) -> Status[selectors.TimetableView]:
    """REQ-TT-01: the coordinator starts a new draft; it is numbered after the term's last
    version. 409 VERSION_CHANGED if another draft of the term was created at the same moment."""
    user = signed_in_user(request)
    term = payload.term.strip()
    if not term:
        raise ApiError(
            "MALFORMED_REQUEST", "Name the term.", fields=[{"name": "term", "problem": "required"}]
        )
    created = services.create_draft(
        organization_id=user.organization_id, term=term, user_id=user.id
    )
    return Status(201, created)


@router.get(
    "/timetables",
    auth=Permission(Capability.TIMETABLE_DRAFTS_VIEW),
    response={200: TimetablePage, 400: ErrorOut, 401: ErrorOut, 403: ErrorOut},
    summary="List the timetable versions, oldest first, optionally of one term (REQ-TT-08)",
)
def list_timetables(
    request: HttpRequest, page: Query[PageParams], term: str | None = None
) -> dict[str, object]:
    """013 S4-3 (docs/03 §5.2): the versions for the roles that view drafts; a head of
    department who heads no department is refused with 403 (K-46 R42)."""
    check_filters(request, allowed=["term"])
    _check_draft_reader(request)
    items, next_cursor = selectors.timetables_page(
        term, page_size=page.page_size, cursor=page.cursor
    )
    return {"items": items, "next_cursor": next_cursor}


@router.get(
    "/timetable-frame",
    auth=Permission(Capability.TIMETABLE_DRAFTS_VIEW),
    response={200: FrameOut, 400: ErrorOut, 401: ErrorOut, 403: ErrorOut},
    summary="The rooms, slots and sections the timetable grid is drawn on (REQ-TT-01)",
)
def timetable_frame(request: HttpRequest) -> selectors.Frame:
    """013 S4-8 (K-44 R16): the organisation's rooms, slots and sections, for the roles that
    view drafts (K-46 R42 for a head who heads no department)."""
    check_filters(request, allowed=[])
    _check_draft_reader(request)
    return selectors.frame()


@router.get(
    "/timetables/{timetable_id}",
    auth=Permission(Capability.TIMETABLE_READ),
    response={200: TimetableDetailOut, **ERRORS},
    summary="Read a timetable version, whole or for one section, teacher or room (REQ-TT-08)",
)
def read_timetable(
    request: HttpRequest,
    timetable_id: str,
    view: Literal["section", "teacher", "room"] | None = None,
    id: uuid.UUID | None = None,
) -> dict[str, object]:
    """REQ-TT-08, docs/02 §3: a published version for the roles that read published
    timetables: the campus admin by room, a teacher their own teacher record (call 10d), a
    student their own section (call 10c), those two in the live version only (K-28); a version
    not yet published only for the roles that view drafts (a head of department for their own
    department's courses, T4). The guardian reads through comms' portal (call 15). Any other
    reader of the organisation gets 403 for every version (K-20); an unknown ID or another
    organisation's version is 404 (TR-API-07). `view` and `id` go together. `timetable_id` may
    be `published` (lock L55(h))."""
    check_filters(request, allowed=["view", "id"])
    if (view is None) != (id is None):
        raise ApiError(
            "MALFORMED_REQUEST",
            "Send view and id together.",
            fields=[{"name": "view" if view is None else "id", "problem": "required"}],
        )
    user = signed_in_user(request)
    found = _named(timetable_id)
    departments = None
    if found.status == VersionStatus.PUBLISHED:
        check_object_access(
            user,
            Capability.TIMETABLE_READ,
            {
                Scope.ROOMS: lambda: view == "room",
                # A teacher their own teacher record (call 10d); a student their own section
                # (call 10c, RM U-3), which is None for anyone who is not a student. Both only
                # in the live version (REQ-TT-08, gates addendum 25 K-28).
                Scope.OWN: lambda: (
                    _is_live(found)
                    and (
                        (view == "teacher" and id == faculty_selectors.teacher_for_user(user.id))
                        or (
                            view == "section"
                            and id == admissions_selectors.section_of_student_user(user.id)
                        )
                    )
                ),
            },
            object_type="timetable_version",
            object_id=found.id,
        )
    else:
        departments = _check_draft_view(request, found)
    rows = selectors.meetings(
        found.id,
        section_id=id if view == "section" else None,
        teacher_id=id if view == "teacher" else None,
        room_id=id if view == "room" else None,
    )
    if not has_permission(user, Capability.TIMETABLE_DRAFTS_VIEW):  # 013 S4-12, K-44 R16
        found = replace(found, registrar_note="")
    return {
        "timetable": found,
        "meetings": selectors.name_meetings(
            _shown(rows, _own_department_courses(rows, departments))
        ),
    }


@router.get(
    "/timetables/{timetable_id}/compare",
    auth=Permission(Capability.TIMETABLE_DRAFTS_VIEW),
    response={200: ComparisonOut, **ERRORS},
    summary="Compare two timetable versions: meetings removed and added (REQ-TT-08)",
)
def compare_timetables(
    request: HttpRequest,
    timetable_id: uuid.UUID,
    query: Query[CompareQuery],
) -> dict[str, object]:
    """REQ-TT-08: what changed from version `with` to this version, for the roles that view
    drafts (a head of department sees the meetings of their own department's courses, and
    `changed_count` counts only those, K-44 R12). Without `with`, the other version is the
    baseline (REQ-TT-08, D-12; 013 W-13); with no baseline, `compared_with` is null and every
    meeting is added (K-44 R12)."""
    check_filters(request, allowed=["with"])
    found = _found(timetable_id)
    if query.compared_with is not None:
        other: selectors.TimetableView | None = _found(query.compared_with)
    else:
        baseline_id = selectors.baseline_version_id(found.id)
        other = None if baseline_id is None else _found(baseline_id)
    departments = _check_draft_view(request, found)
    changes = selectors.compare(None if other is None else other.id, found.id)
    courses = _own_department_courses([*changes.removed, *changes.added], departments)
    added = _shown(changes.added, courses)
    return {
        "timetable": found,
        "compared_with": other,
        "removed": selectors.name_meetings(_shown(changes.removed, courses)),
        "added": selectors.name_meetings(added),
        "changed_count": changes.changed_count if courses is None else len(added),
    }


@router.get(
    "/timetables/{timetable_id}/conflicts",
    auth=Permission(Capability.TIMETABLE_DRAFTS_VIEW),
    response={200: CheckOut, **ERRORS},
    summary="Read the conflicts of a version's last stored check; it runs no check (REQ-TT-05)",
)
def stored_conflicts(request: HttpRequest, timetable_id: uuid.UUID) -> dict[str, object]:
    """013 S4-6 (lock L55(o)): the conflicts the last check stored, none before the first
    check; no audit row. A head of department sees only the conflicts that involve a meeting of
    their own department's courses (K-44 R13, K-46 R46)."""
    check_filters(request, allowed=[])
    found = _found(timetable_id)
    departments = _check_draft_view(request, found)
    conflicts = selectors.current_conflicts(found.id)
    if departments is not None:
        rows = selectors.meetings(found.id)
        conflicts = _shown_conflicts(conflicts, rows, _own_department_courses(rows, departments))
    return {"timetable": found, "conflicts": conflicts}


PLANNING_ERRORS = {**ERRORS, 409: ErrorOut, 422: ErrorOut}


def _if_match_when_sent(request: HttpRequest) -> int | None:
    """Lock L53: If-Match is optional on an action route and checked when sent (TR-API-03)."""
    return read_if_match(request) if IF_MATCH_HEADER in request.headers else None


@router.post(
    "/timetables/{timetable_id}/check",
    auth=Permission(Capability.TIMETABLE_DRAFTS_EDIT),
    response={200: CheckOut, **PLANNING_ERRORS},
    summary="Check a timetable version for hard conflicts and store the result (REQ-TT-05)",
    description="If-Match is optional; when sent, a stale version gives 409 (L53, TR-API-03).",
)
def check_timetable(request: HttpRequest, timetable_id: uuid.UUID) -> dict[str, object]:
    """REQ-TT-05, TR-ALG-05, lock L55(o): the checker runs on the stored version and its
    conflicts are stored as the version's current check. 422 NOT_SOLVABLE naming
    `weekly_limit` while no weekly limit is approved (gates addendum 16 T7)."""
    user = signed_in_user(request)
    seen_version = _if_match_when_sent(request)
    found = _found(timetable_id)
    if seen_version is not None and seen_version != found.version:
        message = "Someone else saved this version after you loaded it."
        raise ApiError("VERSION_CHANGED", message, current_version=found.version)
    inputs = selectors.planning_inputs(found.id)
    conflicts = services.store_check(found.id, inputs=inputs, user_id=user.id)
    return {"timetable": found, "conflicts": conflicts}


@router.post(
    "/timetables/{timetable_id}/submit",
    auth=Permission(Capability.TIMETABLE_DRAFTS_EDIT),
    response={200: TimetableOut, **PLANNING_ERRORS},
    summary="Submit a draft timetable for the registrar's approval (REQ-TT-08)",
    description="If-Match is optional; when sent, a stale version gives 409 (L53, TR-API-03).",
)
def submit_timetable(request: HttpRequest, timetable_id: uuid.UUID) -> selectors.TimetableView:
    """REQ-TT-08, REQ-GEN-04, D-07, lock L55(d): only a draft without hard conflicts goes to
    the registrar; a conflict gives 409 INVALID_TRANSITION with the conflicts. The submit's
    check is stored either way: a 4xx answer commits (core's request middleware)."""
    user = signed_in_user(request)
    seen_version = _if_match_when_sent(request)
    inputs = selectors.planning_inputs(_found(timetable_id).id)
    return services.submit(timetable_id, inputs=inputs, user_id=user.id, seen_version=seen_version)


@router.post(
    "/timetables/{timetable_id}/generate",
    auth=Permission(Capability.TIMETABLE_DRAFTS_EDIT),
    response={202: JobAcceptedOut, **PLANNING_ERRORS},
    summary="Generate a draft's missing meetings: pre-check now, then a job (REQ-TT-02, REQ-TT-03)",
    description="The draft's meetings stay; the missing meetings of the term's recorded "
    "assignments are placed (T2). A failed pre-check is 422 NOT_SOLVABLE with the numbers and "
    "nothing is queued. GET /jobs/{id} shows progress and the result. If-Match is optional; "
    "when sent, a stale version gives 409 (L53, TR-API-03).",
)
def generate_timetable(
    request: HttpRequest, timetable_id: uuid.UUID
) -> Status[dict[str, uuid.UUID]]:
    """REQ-TT-02 to REQ-TT-04, AC-TT-04, lock L55(g): only a draft (409), then the synchronous
    pre-check (422 NOT_SOLVABLE with each problem's numbers, AC-TT-04), then 202 with the job
    `timetable.generate`. 422 naming `weekly_limit` when no weekly limit is approved (T7)."""
    user = signed_in_user(request)
    seen_version = _if_match_when_sent(request)
    job = services.queue_generation(timetable_id, seen_version=seen_version, user_id=user.id)
    return accepted(job)


class ConflictPickIn(Schema):
    model_config = ConfigDict(extra="forbid")

    code: str = Field(min_length=1, max_length=40, description="As the check returned it.")
    meeting_ids: list[uuid.UUID] = Field(
        min_length=1, max_length=50, description="As the check returned them."
    )


class RepairIn(Schema):
    model_config = ConfigDict(extra="forbid")

    conflicts: list[ConflictPickIn] | None = Field(
        default=None,
        min_length=1,
        max_length=100,
        description="Current conflicts of the draft to repair; null or missing: all of them.",
    )
    allow_split: bool = Field(
        default=False, description="May a section be split into laboratory groups (REQ-TT-07)?"
    )
    max_changes: int | None = Field(
        default=None,
        ge=0,
        le=32767,  # the column's limit
        description="The most meetings the repair may change; null or missing: no maximum.",
    )


@router.post(
    "/timetables/{timetable_id}/repairs",
    auth=Permission(Capability.TIMETABLE_DRAFTS_EDIT),
    response={202: JobAcceptedOut, **PLANNING_ERRORS},
    summary="Repair a draft's selected conflicts into a new draft, as a job (REQ-TT-07)",
    description="The draft under repair never changes. GET /jobs/{id} gives the repair "
    "proposal, the new draft (null when no repair exists), the changed meetings, the penalty "
    "and the reasons with numbers. Idempotency-Key is optional (REQ-GEN-09, L53). If-Match is "
    "optional; when sent, a stale version gives 409 (L53, TR-API-03).",
)
def request_repair(
    request: HttpRequest, timetable_id: uuid.UUID, payload: RepairIn
) -> JsonResponse:
    """REQ-TT-07, lock L55(g): only a draft (409), a weekly limit (422 naming it, T7) and
    current conflicts (400 or 422 naming `conflicts`), then 202 with the job
    `timetable.repair`. With an Idempotency-Key, the same request returns the same job."""
    user = signed_in_user(request)
    seen_version = _if_match_when_sent(request)
    picks = None
    if payload.conflicts is not None:
        picks = [(pick.code, pick.meeting_ids) for pick in payload.conflicts]

    def create() -> tuple[int, dict[str, uuid.UUID]]:
        job = services.queue_repair(
            timetable_id,
            conflicts=picks,
            allow_split=payload.allow_split,
            max_changes=payload.max_changes,
            seen_version=seen_version,
            user_id=user.id,
        )
        return 202, {"job_id": job.id}  # run_once takes (status, body), not accepted(job)

    return run_once(request, create)  # REQ-GEN-09, lock L53


def _set_lock(request: HttpRequest, meeting_id: uuid.UUID, *, locked: bool) -> dict[str, object]:
    """D-52, 013 W-12: the shared body of the lock and unlock routes."""
    user = signed_in_user(request)
    seen_version = read_if_match(request)
    timetable_id = selectors.timetable_of_meeting(meeting_id)
    if timetable_id is None:  # missing, or another organisation's (TR-API-07)
        raise ApiError("NOT_FOUND", "Not found.")
    changed = services.set_meeting_lock(
        meeting_id, locked=locked, seen_version=seen_version, user_id=user.id
    )
    return {"meeting": selectors.name_meetings([changed])[0], "timetable": _found(timetable_id)}


class CellOut(Schema):
    slot_id: uuid.UUID = Field(description="The meeting's first slot if moved here.")
    room_id: uuid.UUID
    day: int = Field(description="0 is Monday.")
    period: int = Field(description="0 is the first slot of the day.")
    allowed: bool = Field(description="Would a hand move here be saved (REQ-TT-06)?")
    reasons: list[str] = Field(description="The checker's codes when it would be refused.")


class CellsOut(Schema):
    meeting_id: uuid.UUID
    cells: list[CellOut]


@router.get(
    "/meetings/{meeting_id}/cells",
    auth=Permission(Capability.TIMETABLE_DRAFTS_EDIT),
    response={200: CellsOut, **PLANNING_ERRORS},
    summary="Where a meeting of a draft may be moved by hand: each first slot and room (REQ-TT-06)",
)
def meeting_cells(request: HttpRequest, meeting_id: uuid.UUID) -> dict[str, object]:
    """013 S4-9: the answer the hand move would give for each first slot and room, so the page
    offers only allowed cells. A locked meeting or a version that is not a draft is 409
    INVALID_TRANSITION (K-44 R16); without an approved weekly limit, 422 NOT_SOLVABLE naming
    `weekly_limit`, as the move (K-46 R44)."""
    check_filters(request, allowed=[])
    timetable_id = selectors.timetable_of_meeting(meeting_id)
    if timetable_id is None:  # missing, or another organisation's (TR-API-07)
        raise ApiError("NOT_FOUND", "Not found.")
    inputs = selectors.planning_inputs(timetable_id)
    return {"meeting_id": meeting_id, "cells": selectors.possible_cells(meeting_id, inputs)}


LOCK_DESCRIPTION = (
    "If-Match (required) is the draft's version; a change raises it by one, and a repeat "
    "changes nothing (K-44 R11). Only a draft: otherwise 409 INVALID_TRANSITION."
)


@router.post(
    "/meetings/{meeting_id}/lock",
    auth=Permission(Capability.TIMETABLE_DRAFTS_EDIT),
    response={200: MeetingMovedOut, **ERRORS, 409: ErrorOut},
    summary="Lock a meeting of a draft, so that it is not moved (D-52)",
    description=LOCK_DESCRIPTION,
)
def lock_meeting(request: HttpRequest, meeting_id: uuid.UUID) -> dict[str, object]:
    """D-52, 013 W-12: a locked meeting is kept by generation and repair (REQ-TT-03) and is
    not moved by hand. Audited as `meeting_locked`."""
    return _set_lock(request, meeting_id, locked=True)


@router.post(
    "/meetings/{meeting_id}/unlock",
    auth=Permission(Capability.TIMETABLE_DRAFTS_EDIT),
    response={200: MeetingMovedOut, **ERRORS, 409: ErrorOut},
    summary="Unlock a meeting of a draft (D-52)",
    description=LOCK_DESCRIPTION,
)
def unlock_meeting(request: HttpRequest, meeting_id: uuid.UUID) -> dict[str, object]:
    """D-52, 013 W-12: audited as `meeting_unlocked`."""
    return _set_lock(request, meeting_id, locked=False)


@router.patch(
    "/meetings/{meeting_id}",
    auth=Permission(Capability.TIMETABLE_DRAFTS_EDIT),
    response={200: MeetingMovedOut, **PLANNING_ERRORS},
    summary="Move a meeting of a draft to another slot and room by hand (REQ-TT-06)",
    description="If-Match (required) is the draft's version: a stale one gives 409 with the "
    "changed cells (REQ-TT-10, L55(f)).",
)
def move_meeting(
    request: HttpRequest, meeting_id: uuid.UUID, payload: MeetingMoveIn
) -> dict[str, object]:
    """REQ-TT-06, REQ-TT-10, locks L55(e), (f): a move that breaks a hard rule gives 422
    NOT_SOLVABLE with the checker's codes; a stale If-Match gives 409 VERSION_CHANGED naming the
    changed cells; an unknown slot or room gives 400 naming it."""
    user = signed_in_user(request)
    seen_version = read_if_match(request)
    timetable_id = selectors.timetable_of_meeting(meeting_id)
    if timetable_id is None:  # missing, or another organisation's (TR-API-07)
        raise ApiError("NOT_FOUND", "Not found.")
    moved = services.move_meeting(
        meeting_id,
        slot_id=payload.slot_id,
        room_id=payload.room_id,
        seen_version=seen_version,
        inputs=selectors.planning_inputs(timetable_id),
        user_id=user.id,
    )
    return {"meeting": selectors.name_meetings([moved])[0], "timetable": _found(timetable_id)}
