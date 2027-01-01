"""Roles and permissions (REQ-GEN-03, docs/02 §3; TR-SEC-03; TR-SEC-04).

How every module uses this file:

- Endpoint (TR-SEC-03): declare the permission on the route,
      @router.post("/refunds", auth=Permission(Capability.REFUNDS_REQUEST))
  The project API's default is Permission(Capability.UNDECLARED), which refuses everyone, so
  an endpoint that declares nothing is refused. tests/integration/accounts/test_routes.py
  fails if any route of the API has no declaration.
- Endpoint body: `signed_in_user(request)` gives the User that the check let through.
- Service: `require_permission(user, Capability.X)` where a service needs its own check.
- One record (TR-SEC-04): `check_object_access(user, Capability.X, {Scope.OWN: ...}, ...)`.
  Each module writes the checks for its own records; this file only combines them.
"""

import uuid
from collections.abc import Callable, Mapping
from enum import StrEnum
from typing import Any

from django.http import Http404, HttpRequest
from ninja.errors import AuthenticationError, AuthorizationError
from ninja.security import SessionAuth

from campus.accounts.models import Role, User
from campus.core.audit import record_audit
from campus.core.models import ActorType
from campus.core.tenancy import system_user_id

FORBIDDEN_MESSAGE = "Your role does not allow this action."


class Capability(StrEnum):
    """What a user may do: one or more per row of the docs/02 §3 table (row numbers below),
    plus three special values that are not rows of the table."""

    PUBLIC = "public"  # no sign-in needed (only POST /auth/login)
    SIGNED_IN = "signed_in"  # any signed-in user, whatever the role (GET /me, sign-out)
    UNDECLARED = "undeclared"  # the API default: refuses everyone (TR-SEC-03)

    APPLICATIONS_EDIT = "applications.edit"  # row 1
    APPLICATIONS_VIEW = "applications.view"  # row 1
    DOCUMENTS_VIEW = "documents.view"  # row 2
    DOCUMENTS_VERIFY = "documents.verify"  # row 2 (verify, return)
    DOCUMENTS_UPLOAD = "documents.upload"  # row 2
    OFFERS_RECOMMEND = "offers.recommend"  # row 3
    OFFERS_DECIDE = "offers.decide"  # row 4 (approve, reject or query; waiting list)
    FINANCE_EDIT = "finance.edit"  # row 5
    FINANCE_VIEW = "finance.view"  # row 5
    BANK_STATEMENTS_IMPORT = "bank_statements.import"  # row 6
    REFUNDS_REQUEST = "refunds.request"  # row 7
    FINANCE_APPROVE = "finance.approve"  # row 8 (refunds, waivers, reversals)
    TIMETABLE_DRAFTS_EDIT = "timetable_drafts.edit"  # row 9
    TIMETABLE_DRAFTS_VIEW = "timetable_drafts.view"  # row 9
    TIMETABLE_PUBLISH = "timetable.publish"  # row 10
    TIMETABLE_READ = "timetable.read"  # row 11
    TEACHING_LOAD_EDIT = "teaching_load.edit"  # row 12
    TEACHING_LOAD_VIEW = "teaching_load.view"  # row 12
    TEACHING_LOAD_REPORT_ERROR = "teaching_load.report_error"  # row 12
    GUARDIAN_CONTACTS = "guardian_contacts"  # row 13
    NOTICES_SEND = "notices.send"  # row 14
    NOTICES_APPROVE_LARGE = "notices.approve_large"  # row 15
    CONSENTS_GIVE = "consents.give"  # row 16
    EXPORT = "export"  # row 17
    USERS_MANAGE = "users.manage"  # row 18 (users, roles)
    MASTER_DATA_IMPORT = "master_data.import"  # row 18
    AUDIT_READ = "audit.read"  # row 19
    FEE_STRUCTURES_VIEW = "fee_structures.view"  # row 20 (W-07, D-49)
    SETTINGS_VIEW = "settings.view"  # row 21 (W-20, D-56)


SPECIAL_CAPABILITIES = {Capability.PUBLIC, Capability.SIGNED_IN, Capability.UNDECLARED}


class Scope(StrEnum):
    """How far a role's permission reaches: the qualifier written in a docs/02 §3 cell.

    ALL allows every record of the organisation. Every other scope allows only the records
    that the owning module's check accepts (check_object_access, TR-SEC-04).
    """

    ALL = "all"
    SUMMARY = "summary"
    OWN = "own"
    LINKED_IF_CONSENTED = "linked_if_consented"
    OWN_DEPARTMENT = "own_department"
    ROOMS = "rooms"
    HEAD_ONLY = "head_only"
    NEVER_OWN = "never_own"
    NOT_OWN_ROLE = "not_own_role"
    OWN_18_PLUS = "own_18_plus"
    NO_PAYMENT_OR_DOCUMENT_CONTENT = "no_payment_or_document_content"


# docs/02 §3: for each capability, the roles that have it and how far it reaches.
# A role that is not listed has no access. "own" for an applicant is their own application
# (docs/02 §3, TR-SEC-04); the module that owns the record writes that check.
# tests/unit/accounts/test_permission_matrix.py compares this dict with the table in the
# document.
MATRIX: dict[Capability, dict[Role, Scope]] = {
    Capability.APPLICATIONS_EDIT: {
        Role.ADMISSIONS_OFFICER: Scope.ALL,
    },
    Capability.APPLICATIONS_VIEW: {
        Role.ADMISSIONS_OFFICER: Scope.ALL,
        Role.REGISTRAR: Scope.ALL,
        Role.APPLICANT: Scope.OWN,
        Role.STUDENT: Scope.OWN,
    },
    Capability.DOCUMENTS_VIEW: {
        Role.ADMISSIONS_OFFICER: Scope.ALL,
        Role.REGISTRAR: Scope.ALL,
        Role.APPLICANT: Scope.OWN,
        Role.STUDENT: Scope.OWN,
    },
    Capability.DOCUMENTS_VERIFY: {
        Role.ADMISSIONS_OFFICER: Scope.ALL,
    },
    Capability.DOCUMENTS_UPLOAD: {
        Role.APPLICANT: Scope.OWN,
        Role.STUDENT: Scope.OWN,
    },
    Capability.OFFERS_RECOMMEND: {
        Role.ADMISSIONS_OFFICER: Scope.ALL,
    },
    Capability.OFFERS_DECIDE: {
        Role.REGISTRAR: Scope.ALL,
    },
    Capability.FINANCE_EDIT: {
        Role.ACCOUNTS_OFFICER: Scope.ALL,
    },
    Capability.FINANCE_VIEW: {
        Role.REGISTRAR: Scope.SUMMARY,
        Role.ACCOUNTS_OFFICER: Scope.ALL,
        Role.FINANCE_HEAD: Scope.ALL,
        Role.APPLICANT: Scope.OWN,  # the fee plan of their own offer only (W-06, D-45)
        Role.STUDENT: Scope.OWN,
        Role.GUARDIAN: Scope.LINKED_IF_CONSENTED,
    },
    Capability.BANK_STATEMENTS_IMPORT: {
        Role.ACCOUNTS_OFFICER: Scope.ALL,
    },
    Capability.REFUNDS_REQUEST: {
        Role.ACCOUNTS_OFFICER: Scope.ALL,
    },
    Capability.FINANCE_APPROVE: {
        Role.FINANCE_HEAD: Scope.NEVER_OWN,
    },
    Capability.TIMETABLE_DRAFTS_EDIT: {
        Role.TIMETABLE_COORDINATOR: Scope.ALL,
    },
    Capability.TIMETABLE_DRAFTS_VIEW: {
        Role.REGISTRAR: Scope.ALL,
        Role.TIMETABLE_COORDINATOR: Scope.ALL,
        Role.HEAD_OF_DEPARTMENT: Scope.OWN_DEPARTMENT,
    },
    Capability.TIMETABLE_PUBLISH: {
        Role.REGISTRAR: Scope.ALL,
    },
    Capability.TIMETABLE_READ: {
        Role.ADMISSIONS_OFFICER: Scope.ALL,
        Role.REGISTRAR: Scope.ALL,
        Role.TIMETABLE_COORDINATOR: Scope.ALL,
        Role.HEAD_OF_DEPARTMENT: Scope.ALL,
        Role.TEACHER: Scope.OWN,
        Role.CAMPUS_ADMIN: Scope.ROOMS,
        Role.STUDENT: Scope.OWN,
        Role.GUARDIAN: Scope.LINKED_IF_CONSENTED,
    },
    Capability.TEACHING_LOAD_EDIT: {
        Role.HEAD_OF_DEPARTMENT: Scope.OWN_DEPARTMENT,
    },
    Capability.TEACHING_LOAD_VIEW: {
        Role.REGISTRAR: Scope.SUMMARY,
        Role.TIMETABLE_COORDINATOR: Scope.ALL,
        Role.HEAD_OF_DEPARTMENT: Scope.OWN_DEPARTMENT,
        Role.TEACHER: Scope.OWN,
    },
    Capability.TEACHING_LOAD_REPORT_ERROR: {
        Role.TEACHER: Scope.OWN,
    },
    Capability.GUARDIAN_CONTACTS: {
        Role.ADMISSIONS_OFFICER: Scope.ALL,
        Role.REGISTRAR: Scope.ALL,
        Role.ACCOUNTS_OFFICER: Scope.ALL,
        Role.APPLICANT: Scope.OWN,
        Role.STUDENT: Scope.OWN,
        Role.GUARDIAN: Scope.OWN,
    },
    Capability.NOTICES_SEND: {
        Role.ADMISSIONS_OFFICER: Scope.ALL,
        Role.REGISTRAR: Scope.ALL,
        Role.ACCOUNTS_OFFICER: Scope.ALL,
        Role.TIMETABLE_COORDINATOR: Scope.ALL,
        Role.CAMPUS_ADMIN: Scope.ALL,
        Role.PLACEMENT_OFFICER: Scope.ALL,
    },
    Capability.NOTICES_APPROVE_LARGE: {
        Role.REGISTRAR: Scope.ALL,
    },
    Capability.CONSENTS_GIVE: {
        Role.APPLICANT: Scope.OWN_18_PLUS,
        Role.STUDENT: Scope.OWN_18_PLUS,
        Role.GUARDIAN: Scope.OWN,
    },
    Capability.EXPORT: {
        Role.ADMISSIONS_OFFICER: Scope.HEAD_ONLY,
        Role.REGISTRAR: Scope.ALL,
        Role.ACCOUNTS_OFFICER: Scope.HEAD_ONLY,
        Role.FINANCE_HEAD: Scope.ALL,
        Role.TIMETABLE_COORDINATOR: Scope.HEAD_ONLY,
        Role.HEAD_OF_DEPARTMENT: Scope.ALL,
        Role.CAMPUS_ADMIN: Scope.HEAD_ONLY,
        Role.PLACEMENT_OFFICER: Scope.HEAD_ONLY,
    },
    Capability.USERS_MANAGE: {
        Role.SYSTEM_ADMIN: Scope.NOT_OWN_ROLE,
    },
    Capability.MASTER_DATA_IMPORT: {
        Role.SYSTEM_ADMIN: Scope.ALL,
    },
    Capability.AUDIT_READ: {
        Role.REGISTRAR: Scope.ALL,
        Role.SYSTEM_ADMIN: Scope.NO_PAYMENT_OR_DOCUMENT_CONTENT,
    },
    Capability.FEE_STRUCTURES_VIEW: {
        Role.REGISTRAR: Scope.ALL,
        Role.ACCOUNTS_OFFICER: Scope.ALL,
        Role.FINANCE_HEAD: Scope.ALL,
        Role.SYSTEM_ADMIN: Scope.ALL,
    },
    Capability.SETTINGS_VIEW: {
        Role.REGISTRAR: Scope.ALL,
        Role.SYSTEM_ADMIN: Scope.ALL,
    },
}


def scopes_for(user: User, capability: Capability) -> set[Scope]:
    """The scopes that the user's roles give for `capability`. An empty set means no access."""
    row = MATRIX.get(capability, {})
    return {row[Role(role)] for role in user.roles if role in row}


def has_permission(user: User, capability: Capability) -> bool:
    """REQ-GEN-03: True if one of the user's roles allows `capability`."""
    if capability in (Capability.PUBLIC, Capability.SIGNED_IN):
        return True
    return bool(scopes_for(user, capability))


def require_permission(user: User, capability: Capability) -> set[Scope]:
    """Refuse with 403 unless one of the user's roles allows `capability`; return the scopes.

    The organisation's system user is refused first, for every capability (L35, owner answer
    D24/Q39(a)): its row has the system_admin role (L54(i)), but it may only switch roles
    (D-20), and `switch_to_student` does not call this. Finding it costs one query on the
    organisation's primary key per call, so one more on every route check; call this inside
    a transaction set to the user's organisation (row-level security).

    The refusal is written to the audit history (TR-SEC-09, T-13); the system user's with
    actor type job (R-15).
    """
    if user.id == system_user_id(user.organization_id):
        _record_denied_access(user, capability, actor_type=ActorType.JOB)
        raise AuthorizationError(message=FORBIDDEN_MESSAGE)
    if not has_permission(user, capability):
        _record_denied_access(user, capability)
        raise AuthorizationError(message=FORBIDDEN_MESSAGE)
    return scopes_for(user, capability)


def check_object_access(
    user: User,
    capability: Capability,
    checks: Mapping[Scope, Callable[[], bool]],
    *,
    object_type: str,
    object_id: uuid.UUID | None,
    hide_as_not_found: bool = False,
) -> None:
    """TR-SEC-04: refuse unless one of the user's scopes for `capability` allows this record.

    Scope.ALL allows every record of the organisation. Any other scope allows the record only
    when the module passes a check for that scope and the check returns True. A scope with no
    check allows nothing (deny by default). Example, a student's ledger in finance:

        check_object_access(
            user, Capability.FINANCE_VIEW,
            {Scope.OWN: lambda: ledger.applicant_user_id == user.id},
            object_type="student", object_id=student_id, hide_as_not_found=True,
        )

    Finance passes no check for Scope.LINKED_IF_CONSENTED, so a guardian is refused there.
    Finance never checks consent: comms checks the guardian's link and consent first and then
    reads the ledger through finance's selector (decision note 001, call 14; L51).

    A refusal is written to the audit history (TR-SEC-09, T-13) and answered with 403, or with
    404 when `hide_as_not_found` is True (a record the user must not learn exists, T-12).
    """
    for scope in scopes_for(user, capability):
        if scope == Scope.ALL:
            return
        check = checks.get(scope)
        if check is not None and check():
            return
    _record_denied_access(user, capability, object_type=object_type, object_id=object_id)
    if hide_as_not_found:
        raise Http404
    raise AuthorizationError(message=FORBIDDEN_MESSAGE)


def _record_denied_access(
    user: User,
    capability: Capability,
    *,
    object_type: str = "",
    object_id: uuid.UUID | None = None,
    actor_type: ActorType = ActorType.PERSON,
) -> None:
    record_audit(
        actor_type=actor_type,
        organization_id=user.organization_id,
        actor_id=user.id,
        action="access_denied",
        object_type=object_type,
        object_id=object_id,
        reason=f"needs {capability}",
    )


class Permission(SessionAuth):
    """TR-SEC-03: the permission an endpoint declares; Ninja checks it before the endpoint runs.

    It reuses Django's session sign-in, including Ninja's CSRF check for cookie sessions on
    POST, PATCH and DELETE (TR-SEC-05). The answer is:
    - UNDECLARED: 403 for everyone;
    - PUBLIC: always let through;
    - not signed in, or the session has expired: 401;
    - signed in, but none of the user's roles allows the capability: audit row and 403.
    """

    def __init__(self, capability: Capability) -> None:
        super().__init__()  # csrf=True
        self.capability = capability

    def authenticate(self, request: HttpRequest, key: str | None) -> Any:
        if self.capability == Capability.UNDECLARED:
            raise AuthorizationError(message="This endpoint declares no permission.")
        if self.capability == Capability.PUBLIC:
            return True
        if not isinstance(request.user, User):
            return None  # not signed in: Ninja answers 401
        require_permission(request.user, self.capability)
        return request.user


def signed_in_user(request: HttpRequest) -> User:
    """The user that the endpoint's Permission let through (not for PUBLIC endpoints)."""
    if not isinstance(request.user, User):
        raise AuthenticationError()
    return request.user
