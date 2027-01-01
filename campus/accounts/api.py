"""Accounts endpoints: docs/03 §5.2 rows "Auth" and the user routes of row "Shared"
(POST, GET and PATCH /admin/users; D-40, D-53, D-58, read-only addition S8-1).

Each endpoint declares its permission with `auth=Permission(...)` (TR-SEC-03).
"""

import uuid
from datetime import datetime
from typing import Annotated, Any, Literal

from django.core.exceptions import ValidationError as DjangoValidationError
from django.http import HttpRequest
from django.utils import timezone
from ninja import Field, Query, Router, Schema, Status
from ninja.errors import ValidationError
from pydantic import AfterValidator, AwareDatetime, ConfigDict, field_validator

from campus.accounts import selectors, services
from campus.accounts.domain import clean_department
from campus.accounts.models import Role, User, UserStatus
from campus.accounts.permissions import (
    MATRIX,
    Capability,
    Permission,
    scopes_for,
    signed_in_user,
)
from campus.core.errors import ApiError, ErrorOut
from campus.core.locking import read_if_match
from campus.core.pagination import PageParams, check_filters, paginate

router = Router(tags=["accounts"])


class SignInIn(Schema):
    model_config = ConfigDict(extra="forbid")

    organization_id: uuid.UUID
    email: str = Field(max_length=254)
    password: str


class MeOut(Schema):
    id: uuid.UUID
    organization_id: uuid.UUID
    email: str
    full_name: str
    roles: list[str]
    status: str
    # What the user may do: {capability: [scopes]}, from docs/02 §3. A client may use it to
    # hide what is not allowed, but every endpoint checks again (REQ-GEN-03).
    permissions: dict[str, list[str]]


# D-53, ruling R32: a label, stripped; blank becomes null; at most 100 characters.
Department = Annotated[str | None, AfterValidator(clean_department)]


class NewUserIn(Schema):
    model_config = ConfigDict(extra="forbid")

    email: str = Field(max_length=254)
    full_name: str = Field(default="", max_length=200)
    roles: list[Role] = Field(min_length=1)
    password: str
    # REQ-GEN-15: optional access end date, with its offset (TR-API-09). A later change is
    # made with PATCH /admin/users/{id} or in the Django admin site (docs/03 §5.2, "Users").
    valid_until: AwareDatetime | None = None
    department: Department = None  # D-53


class UserOut(Schema):
    id: uuid.UUID
    organization_id: uuid.UUID
    email: str
    full_name: str
    roles: list[str]
    status: str
    valid_until: datetime | None
    department: str | None  # D-53
    version: int


def me(user: User) -> dict[str, Any]:
    permissions = {}
    for capability in MATRIX:
        scopes = scopes_for(user, capability)
        if scopes:
            permissions[str(capability)] = sorted(scopes)
    return {
        "id": user.id,
        "organization_id": user.organization_id,
        "email": user.email,
        "full_name": user.full_name,
        "roles": user.roles,
        "status": user.status,
        "permissions": permissions,
    }


@router.post(
    "/auth/login",
    auth=Permission(Capability.PUBLIC),
    summary="Sign in with organisation ID, email and password (TR-SEC-01, TR-SEC-02)",
    response={200: MeOut, 401: ErrorOut, 423: ErrorOut},
)
def sign_in(request: HttpRequest, payload: SignInIn) -> Status[Any]:
    """Sign in with organisation, email and password (TR-SEC-01, TR-SEC-02)."""
    try:
        user = services.sign_in(
            request,
            organization_id=payload.organization_id,
            email=payload.email,
            password=payload.password,
            now=timezone.now(),
        )
    except services.SignInRefused as refusal:
        # docs/03 §5.1: 401 INVALID_LOGIN or 423 LOGIN_LOCKED (campus.core.errors.ERROR_STATUS).
        # TR-API-06: the shared error body. The response is a 4xx, so the failed attempt
        # recorded by the service is kept (OrganizationMiddleware rolls back only on 5xx).
        raise ApiError(refusal.code, services.REFUSAL_MESSAGES[refusal.code]) from refusal
    return Status(200, me(user))


@router.post(
    "/auth/logout",
    auth=Permission(Capability.SIGNED_IN),
    summary="Sign out (TR-SEC-01, REQ-GEN-05)",
    response={204: None},
)
def sign_out(request: HttpRequest) -> Status[None]:
    services.sign_out(request, signed_in_user(request))
    return Status(204, None)


@router.get(
    "/me",
    auth=Permission(Capability.SIGNED_IN),
    summary="The signed-in user, their roles and what they may do (REQ-GEN-03)",
    response=MeOut,
)
def get_me(request: HttpRequest) -> dict[str, Any]:
    """The signed-in user, their roles and what those roles allow (REQ-GEN-03)."""
    return me(signed_in_user(request))


class AddUserPermission(Permission):
    """The permission of POST /admin/users: USERS_MANAGE, and also the admissions officer
    (owner answer D28). `services.create_user` then limits the officer to applicant and
    guardian accounts and refuses any other role with 403 and an `access_denied` row."""

    def __init__(self) -> None:
        super().__init__(Capability.USERS_MANAGE)

    def authenticate(self, request: HttpRequest, key: str | None) -> Any:
        if isinstance(request.user, User) and Role.ADMISSIONS_OFFICER in request.user.roles:
            return request.user
        return super().authenticate(request, key)


@router.post(
    "/admin/users",
    auth=AddUserPermission(),
    summary="Add a user with roles and an optional access end date (REQ-GEN-03, REQ-GEN-15)",
    response={201: UserOut},
)
def create_user(request: HttpRequest, payload: NewUserIn) -> Status[User]:
    """Add a user with one or more roles, and optionally an access end date (REQ-GEN-15),
    to the signed-in organisation (docs/02 §3 row 18)."""
    try:
        user = services.create_user(
            signed_in_user(request),
            email=payload.email,
            full_name=payload.full_name,
            roles=[role.value for role in payload.roles],
            password=payload.password,
            valid_until=payload.valid_until,
            department=payload.department,
        )
    except DjangoValidationError as error:
        # Reported like any other input problem (field by field).
        raise ValidationError(
            [
                {"loc": ["body", "payload", field], "msg": message, "type": "value_error"}
                for field, messages in error.message_dict.items()
                for message in messages
            ]
        ) from error
    return Status(201, user)


class UserPage(Schema):
    items: list[UserOut]
    next_cursor: str | None


@router.get(
    "/admin/users",
    auth=Permission(Capability.USERS_MANAGE),
    summary="List the organisation's users (REQ-GEN-03, read-only addition S8-1)",
    response={200: UserPage, 400: ErrorOut, 401: ErrorOut, 403: ErrorOut},
)
def list_users(
    request: HttpRequest,
    page: Query[PageParams],
    status: UserStatus | None = None,
    role: Role | None = None,
    q: str | None = None,
) -> dict[str, Any]:
    """The users of the signed-in organisation, oldest first, filtered by status, by a role
    they hold and by text in the email or full name (ruling R38)."""
    check_filters(request, allowed=["status", "role", "q"])  # TR-API-02
    users = selectors.find_users(status=status, role=role, q=q)
    result = paginate(users, page_size=page.page_size, cursor=page.cursor)
    return {"items": result.items, "next_cursor": result.next_cursor}


class UserChangeIn(Schema):
    """W-24: only the keys sent are changed. `valid_until` and `department` take null to clear
    them; `roles` and `status` cannot be null."""

    model_config = ConfigDict(extra="forbid")  # TR-SEC-05: unknown fields are refused

    roles: list[Role] | None = Field(None, min_length=1)
    status: Literal["active", "disabled"] | None = None
    valid_until: AwareDatetime | None = None  # REQ-GEN-15: any moment, a past one too
    department: Department = None

    @field_validator("roles", "status")
    @classmethod
    def not_null(cls, value: object) -> object:
        """Runs only on a value that was sent: an absent key keeps its default."""
        if value is None:
            raise ValueError("cannot be null")
        return value


@router.patch(
    "/admin/users/{user_id}",
    auth=Permission(Capability.USERS_MANAGE),
    summary="Change a user's roles, status, access end date or department (REQ-GEN-15, D-58)",
    response={
        200: UserOut,
        400: ErrorOut,
        401: ErrorOut,
        403: ErrorOut,
        404: ErrorOut,
        409: ErrorOut,
    },
)
def change_user(request: HttpRequest, user_id: uuid.UUID, payload: UserChangeIn) -> User:
    """Change another user of the organisation (W-24, D-58); `If-Match` is the user's version
    (TR-API-03). A change of one's own roles is refused (docs/02 §3 "not own role")."""
    seen_version = read_if_match(request)
    changes = payload.model_dump(exclude_unset=True)
    if payload.roles is not None:
        changes["roles"] = [role.value for role in payload.roles]
    return services.change_user(
        signed_in_user(request), user_id, seen_version=seen_version, changes=changes
    )
