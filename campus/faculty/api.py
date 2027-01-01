"""Faculty endpoints (docs/03 §5.2, row "Faculty"), shown in Swagger under the tag "faculty"
(TR-API-08).

Mounted once in campus/config/api.py (decision note 001). Each endpoint declares its
permission with auth=Permission(...) from campus.accounts.permissions (TR-SEC-03).
"""

import uuid
from datetime import date, datetime
from typing import Literal

from django.http import HttpRequest
from ninja import Query, Router, Schema, Status
from pydantic import ConfigDict, Field

from campus.accounts.permissions import (
    Capability,
    Permission,
    Scope,
    check_object_access,
    scopes_for,
    signed_in_user,
)
from campus.core.errors import ApiError, ErrorOut
from campus.core.locking import IF_MATCH_HEADER, parse_if_match
from campus.core.pagination import PageParams, check_filters
from campus.faculty import selectors, services

router = Router(tags=["faculty"])


class LoadExceptionIn(Schema):
    model_config = ConfigDict(extra="forbid")

    teacher_id: uuid.UUID
    # REQ-FAC-03: required; missing or blank is 422 REASON_REQUIRED (docs/03 §5.1).
    reason: str = ""
    # The last day the exception counts, in the organisation's time zone (REQ-FAC-04).
    end_date: date


class LoadExceptionOut(Schema):
    id: uuid.UUID
    teacher_id: uuid.UUID
    reason: str
    end_date: date
    approved_by: uuid.UUID
    version: int
    created_at: datetime


@router.post(
    "/load-exceptions",
    auth=Permission(Capability.TEACHING_LOAD_EDIT),
    response={
        201: LoadExceptionOut,
        400: ErrorOut,
        401: ErrorOut,
        403: ErrorOut,
        404: ErrorOut,
        422: ErrorOut,
    },
    summary="Record an approved load exception for a teacher (REQ-FAC-03, REQ-GEN-04)",
)
def record_load_exception(
    request: HttpRequest, payload: LoadExceptionIn
) -> Status[services.LoadExceptionRecord]:
    """The head of department records an approved load exception in one step, with a reason
    and an end date, for a teacher of their own department (REQ-FAC-03, REQ-GEN-04,
    REQ-FAC-08). It is audited and does not go through `/approvals`.

    Errors: 400 MALFORMED_REQUEST (body not valid); 401 not signed in; 403 FORBIDDEN (not a
    head of department, or the teacher's department is not theirs; audited); 404 NOT_FOUND
    (no such teacher in this organisation, TR-API-07); 422 REASON_REQUIRED (no reason).
    """
    user = signed_in_user(request)
    department_id = selectors.department_of_teacher(payload.teacher_id)
    check_object_access(
        user,
        Capability.TEACHING_LOAD_EDIT,
        {Scope.OWN_DEPARTMENT: lambda: department_id in selectors.departments_headed_by(user.id)},
        object_type="teacher",
        object_id=payload.teacher_id,
    )
    record = services.record_load_exception(
        organization_id=user.organization_id,
        actor_id=user.id,
        teacher_id=payload.teacher_id,
        reason=payload.reason,
        end_date=payload.end_date,
    )
    return Status(201, record)


class AssignmentIn(Schema):
    model_config = ConfigDict(extra="forbid")

    term: str = Field(min_length=1, max_length=20)  # lock L37, e.g. "2027-JAN"
    course_id: uuid.UUID
    section_id: uuid.UUID
    # Lock L36: "*" is the whole section, otherwise a laboratory group such as "B1".
    group_label: str = Field(min_length=1, max_length=20)
    teacher_id: uuid.UUID


class AssignmentOut(Schema):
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


@router.post(
    "/teaching-assignments",
    auth=Permission(Capability.TEACHING_LOAD_EDIT),
    response={
        201: AssignmentOut,
        400: ErrorOut,
        401: ErrorOut,
        403: ErrorOut,
        404: ErrorOut,
        409: ErrorOut,
        422: ErrorOut,
    },
    summary="Record a teaching assignment (REQ-FAC-03, REQ-FAC-05, REQ-FAC-07, TR-CON-05)",
)
def record_teaching_assignment(
    request: HttpRequest, payload: AssignmentIn
) -> Status[services.AssignmentRecord]:
    """The head of the course's department records one teacher for one course group; any
    qualified teacher may be chosen (D-28). Recording is the approval, and the allocation is
    passed to TimeTable (REQ-FAC-11). No Idempotency-Key (lock L53).

    Errors: 400 MALFORMED_REQUEST (body not valid, or an inactive teacher naming `teacher_id`);
    401; 403 FORBIDDEN (not the head of the course's department; audited); 404 NOT_FOUND (a
    course or teacher not in this organisation, a section admissions does not know in this
    organisation (call 7), or a section with no course requirement for the course in the
    term, TR-API-07); 409 ALREADY_ASSIGNED (REQ-FAC-07); 422 NOT_QUALIFIED
    (REQ-FAC-05); 422 LOAD_LIMIT with the new total and the limit (REQ-FAC-03). A refusal keeps
    only its audit row (TR-CON-05).
    """
    user = signed_in_user(request)
    department_id = selectors.department_of_course(payload.course_id)
    check_object_access(
        user,
        Capability.TEACHING_LOAD_EDIT,
        {Scope.OWN_DEPARTMENT: lambda: department_id in selectors.departments_headed_by(user.id)},
        object_type="course",
        object_id=payload.course_id,
    )
    record = services.record_assignment(
        organization_id=user.organization_id,
        actor_id=user.id,
        term=payload.term,
        course_id=payload.course_id,
        section_id=payload.section_id,
        group_label=payload.group_label,
        teacher_id=payload.teacher_id,
    )
    return Status(201, record)


class AssignmentLineOut(Schema):
    assignment_id: uuid.UUID
    course_id: uuid.UUID
    course_name: str
    section_id: uuid.UUID
    section_name: str = Field(description="013 S5-2; empty for a section not known.")
    group_label: str
    hours: int


class TeacherLoadOut(Schema):
    teacher_id: uuid.UUID
    name: str
    department_id: uuid.UUID
    shared: bool = Field(
        description="A teacher of a department the reading head does not head (013 S5-3; "
        "D-28, D-32); false for every other reader."
    )
    teaching_hours: int
    other_duties: int
    total: int
    weekly_limit: int | None
    free_hours: int | None
    above_limit: bool | None
    exception_until: date | None
    assignments: list[AssignmentLineOut] | None


class LoadErrorOut(Schema):
    id: uuid.UUID
    teacher_id: uuid.UUID
    note: str
    created_at: datetime


class LoadPageOut(Schema):
    term: str
    weekly_limit: int | None
    teachers: list[TeacherLoadOut]
    load_error_reports: list[LoadErrorOut]


class TermFilter(Schema):
    term: str = Field(min_length=1, max_length=20)  # lock L37


@router.get(
    "/faculty/load",
    auth=Permission(Capability.TEACHING_LOAD_VIEW),
    response={200: LoadPageOut, 400: ErrorOut, 401: ErrorOut, 403: ErrorOut},
    summary="Teaching load per teacher for a term (REQ-FAC-02, REQ-FAC-08, REQ-FAC-10)",
)
def teaching_load(request: HttpRequest, filters: Query[TermFilter]) -> selectors.LoadPage:
    """Teaching hours, other duties and free hours against the limit for each teacher the
    reader may see, by name; load only, no ranking (REQ-FAC-09). The registrar sees totals
    only, with null `assignments`, `above_limit` and `exception_until` (D-32, L43), the
    timetable coordinator everything, a head of department the teachers of their
    department and of their courses with course details of their own department only (D-32),
    a teacher their own load and error reports (REQ-FAC-10). While no weekly limit is
    approved, `weekly_limit` and `free_hours` are null and nobody is above the limit (gates
    addendum 25 K-21).

    Errors: 400 MALFORMED_REQUEST (no term) or UNKNOWN_FILTER; 401; 403 FORBIDDEN.
    """
    check_filters(request, ["term"])
    user = signed_in_user(request)
    scopes = scopes_for(user, Capability.TEACHING_LOAD_VIEW)
    viewer = selectors.LoadViewer(
        every_teacher=bool(scopes & {Scope.ALL, Scope.SUMMARY}),
        every_detail=Scope.ALL in scopes,
        departments=(
            selectors.departments_headed_by(user.id)
            if Scope.OWN_DEPARTMENT in scopes
            else frozenset()
        ),
        teacher_id=selectors.teacher_for_user(user.id) if Scope.OWN in scopes else None,
    )
    return selectors.load_page(filters.term, viewer, user.organization_id)


class LoadErrorIn(Schema):
    model_config = ConfigDict(extra="forbid")

    term: str = Field(min_length=1, max_length=20)  # lock L37
    note: str = Field(max_length=2000)


class LoadErrorReportOut(Schema):
    id: uuid.UUID
    teacher_id: uuid.UUID
    term: str
    note: str
    created_at: datetime


@router.post(
    "/faculty/load-errors",
    auth=Permission(Capability.TEACHING_LOAD_REPORT_ERROR),
    response={201: LoadErrorReportOut, 400: ErrorOut, 401: ErrorOut, 403: ErrorOut},
    summary="Report an error in one's own load (REQ-FAC-10)",
)
def report_load_error(
    request: HttpRequest, payload: LoadErrorIn
) -> Status[services.LoadErrorRecord]:
    """A teacher reports an error in their own teaching load for a term (lock L56(h)). Their
    head of department sees it in `GET /faculty/load`.

    Errors: 400 MALFORMED_REQUEST (body not valid, or a blank note naming `note`); 401; 403
    FORBIDDEN (not a teacher, or no teacher record for this account; audited).
    """
    user = signed_in_user(request)
    teacher_id = selectors.teacher_for_user(user.id)
    check_object_access(
        user,
        Capability.TEACHING_LOAD_REPORT_ERROR,
        {Scope.OWN: lambda: teacher_id is not None},
        object_type="load_error_report",
        object_id=None,
    )
    assert teacher_id is not None  # the OWN check above refused otherwise
    record = services.report_load_error(
        organization_id=user.organization_id,
        actor_id=user.id,
        teacher_id=teacher_id,
        term=payload.term,
        note=payload.note,
    )
    return Status(201, record)


class QualificationOut(Schema):
    id: uuid.UUID
    teacher_id: uuid.UUID
    course_id: uuid.UUID
    status: str
    approved_by: uuid.UUID | None
    version: int


class QualificationRowOut(Schema):
    id: uuid.UUID
    teacher_id: uuid.UUID
    teacher_name: str
    course_id: uuid.UUID
    course_name: str
    status: str = Field(description="waiting or approved (D-27).")
    approved_by: uuid.UUID | None
    version: int


class QualificationPage(Schema):
    items: list[QualificationRowOut]
    next_cursor: str | None


@router.get(
    "/teacher-qualifications",
    auth=Permission(Capability.TEACHING_LOAD_EDIT),
    response={200: QualificationPage, 400: ErrorOut, 401: ErrorOut, 403: ErrorOut},
    summary="List teacher qualifications of the head's own department (REQ-FAC-01, D-27)",
)
def list_qualifications(
    request: HttpRequest,
    page: Query[PageParams],
    course_id: uuid.UUID | None = None,
    teacher_id: uuid.UUID | None = None,
    status: Literal["waiting", "approved"] | None = None,
) -> dict[str, object]:
    """013 S5-1: the qualifications of the teachers of the head's own department (REQ-FAC-08),
    to approve the waiting ones (D-27); with `course_id` of the head's own course and
    `status=approved`, every department's (D-28, K-44 R14). Core's order; a head who heads no
    department gets an empty list, as on `GET /faculty/proposals`; an unknown or another
    organisation's `course_id` or `teacher_id` gives an empty page (K-46 R43).

    Errors: 400 UNKNOWN_FILTER, or MALFORMED_REQUEST (a bad ID, status, cursor or page size);
    401; 403 FORBIDDEN (not a head of department).
    """
    check_filters(request, ["course_id", "teacher_id", "status"])
    user = signed_in_user(request)
    items, next_cursor = selectors.qualifications_page(
        selectors.departments_headed_by(user.id),
        course_id=course_id,
        teacher_id=teacher_id,
        status=status,
        page_size=page.page_size,
        cursor=page.cursor,
    )
    return {"items": items, "next_cursor": next_cursor}


@router.post(
    "/teacher-qualifications/{qualification_id}/approve",
    auth=Permission(Capability.TEACHING_LOAD_EDIT),
    response={200: QualificationOut, 401: ErrorOut, 403: ErrorOut, 404: ErrorOut, 409: ErrorOut},
    summary="Approve a waiting qualification of a teacher (REQ-FAC-01, D-27)",
)
def approve_qualification(
    request: HttpRequest, qualification_id: uuid.UUID
) -> services.QualificationRecord:
    """The head of the teacher's department approves a qualification the system administrator
    added: `waiting` → `approved`, with an audit row (lock L56(j)). If-Match is optional; a
    stale one is refused (TR-API-03).

    Errors: 401; 403 FORBIDDEN (not the head of the teacher's department; audited); 404
    NOT_FOUND (not in this organisation); 409 INVALID_TRANSITION (already approved) or
    VERSION_CHANGED (stale If-Match).
    """
    user = signed_in_user(request)
    department_id = selectors.department_of_qualification(qualification_id)
    check_object_access(
        user,
        Capability.TEACHING_LOAD_EDIT,
        {Scope.OWN_DEPARTMENT: lambda: department_id in selectors.departments_headed_by(user.id)},
        object_type="teacher_qualification",
        object_id=qualification_id,
    )
    return services.approve_qualification(
        qualification_id=qualification_id,
        actor_id=user.id,
        seen_version=parse_if_match(request.headers.get(IF_MATCH_HEADER)),
    )


class ProposalRowOut(Schema):
    course_id: uuid.UUID
    course_name: str
    course_hours: int = Field(description="The course's hours a week (013 S5-2).")
    section_id: uuid.UUID
    section_name: str = Field(description="013 S5-2; empty for a section not known.")
    group_label: str
    teacher_id: uuid.UUID | None
    teacher_name: str | None
    load_before: int
    load_after: int
    weekly_limit: int | None
    above_limit: bool


class ProposalPageOut(Schema):
    term: str
    weekly_limit: int | None
    proposal: list[ProposalRowOut]
    alternatives: list[list[ProposalRowOut]]


class ProposalFilter(Schema):
    term: str = Field(min_length=1, max_length=20)  # lock L37
    section_id: uuid.UUID | None = None
    # Lock L56(g): laboratory group labels, for example "B1,B2"; none means the whole section.
    groups: str = Field(default="", max_length=200)


@router.get(
    "/faculty/proposals",
    auth=Permission(Capability.TEACHING_LOAD_EDIT),
    response={200: ProposalPageOut, 400: ErrorOut, 401: ErrorOut, 403: ErrorOut},
    summary="Proposed teachers for open course groups (REQ-FAC-06, D-08)",
)
def teacher_proposals(
    request: HttpRequest, filters: Query[ProposalFilter]
) -> selectors.ProposalPage:
    """For the head's own-department course requirements of the term (REQ-FAC-08), each open
    group's proposed teacher by docs/02 §7.1, with load before and after, and the alternatives
    that share work (decision note 011). Nothing is recorded: the head records each assignment
    with `POST /teaching-assignments`. While no weekly limit is approved, `weekly_limit` is null
    and no row is above it (gates addendum 25 K-21).

    Errors: 400 MALFORMED_REQUEST (no term, a bad `section_id`, a label above 20 characters)
    or UNKNOWN_FILTER; 401; 403 FORBIDDEN (not a head of department).
    """
    check_filters(request, ["term", "section_id", "groups"])
    labels = [label.strip() for label in filters.groups.split(",") if label.strip()]
    if any(len(label) > 20 for label in labels):
        raise ApiError(
            "MALFORMED_REQUEST",
            "A group label has at most 20 characters.",
            fields=[{"name": "groups", "problem": "a label is above 20 characters"}],
        )
    user = signed_in_user(request)
    return selectors.proposal_page(
        filters.term,
        selectors.departments_headed_by(user.id),
        section_id=filters.section_id,
        group_labels=labels,
    )


class TermOut(Schema):
    term: str


class TermsPageOut(Schema):
    items: list[TermOut]
    next_cursor: str | None


@router.get(
    "/faculty/terms",
    auth=Permission(Capability.TEACHING_LOAD_VIEW),
    response={200: TermsPageOut, 400: ErrorOut, 401: ErrorOut, 403: ErrorOut},
    summary="The terms that have course requirements, newest first (REQ-FAC-02; 013 S5-4)",
)
def course_terms(request: HttpRequest, page: Query[PageParams]) -> dict[str, object]:
    """The terms to choose on the load and proposal pages, newest first by the latest course
    requirement, then by term; paged (TR-API-02; K-44 R15, K-46 R41).

    Errors: 400 UNKNOWN_FILTER, or MALFORMED_REQUEST (a bad cursor or page size); 401; 403
    FORBIDDEN (a role that does not view teaching load).
    """
    check_filters(request, [])
    found = selectors.terms_page(page_size=page.page_size, cursor=page.cursor)
    return {"items": [{"term": term} for term in found.terms], "next_cursor": found.next_cursor}
