"""Accounts commands: sign-in, sign-out, creating and changing users (REQ-GEN-03, TR-SEC-01,
TR-SEC-02, D-58)."""

import hashlib
import uuid
from datetime import datetime
from typing import Any, NoReturn

from django.contrib.auth import authenticate, login, logout
from django.contrib.auth.password_validation import validate_password
from django.core.exceptions import ValidationError
from django.core.validators import validate_email
from django.db import IntegrityError, connection, transaction
from django.http import HttpRequest
from django.utils import timezone
from ninja.errors import AuthorizationError

from campus.accounts.domain import (
    FAILURE_LOOKBACK,
    changes_own_roles,
    clean_department,
    locked_until,
    normalise_email,
)
from campus.accounts.models import LoginFailure, Role, User, UserStatus
from campus.accounts.permissions import FORBIDDEN_MESSAGE, Capability, require_permission
from campus.core.audit import record_audit
from campus.core.errors import ApiError
from campus.core.locking import save_with_version
from campus.core.models import ActorType, Organization
from campus.core.tenancy import SESSION_ORG_KEY, current_org_id, set_current_org, system_user_id

# docs/03 §5.1
INVALID_LOGIN = "INVALID_LOGIN"
LOGIN_LOCKED = "LOGIN_LOCKED"

# TR-SEC-02: one message for every wrong-credentials case. The API (campus/accounts/api.py)
# and the admin site's sign-in form (campus/accounts/admin_site.py) show the same text.
REFUSAL_MESSAGES = {
    INVALID_LOGIN: "The organisation, email or password is not correct.",
    LOGIN_LOCKED: "Too many failed sign-ins for this email. Try again later.",
}

# docs/03 §5.2 note "Accounts made by admissions" (item 8; REQ-GEN-03): the roles of the
# accounts an admissions officer may create. Every other account is made by the system
# administrator (USERS_MANAGE).
ROLES_ADMISSIONS_CREATES = frozenset({Role.APPLICANT.value, Role.GUARDIAN.value})

# W-24, D-58: the 403 for a change of one's own roles says why (PRD CI-S8 validation words;
# browser run 1 F14, K-82). The code stays FORBIDDEN.
OWN_ROLE_MESSAGE = "A person cannot change their own role."


class SignInRefused(Exception):
    """The sign-in was refused; `code` is INVALID_LOGIN or LOGIN_LOCKED."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


def sign_in(
    request: HttpRequest,
    *,
    organization_id: uuid.UUID,
    email: str,
    password: str,
    now: datetime,
    admin_site: bool = False,
) -> User:
    """Check the password of `email` in `organization_id` and start a session (TR-SEC-01).

    The organisation comes from the request because nobody is signed in yet, and a user row
    can only be read inside its organisation (TR-DAT-07). Afterwards it is kept in the session,
    where every later request reads it (TR-DAT-06).

    TR-SEC-02: an unknown organisation, an unknown email, a wrong password and an account that
    is not active all give the same refusal, and failures are counted for every email, known
    or not, so neither the answer nor the lockout reveals whether the email exists. The
    lockout counts failures per organisation plus email (decision note 005). A user whose
    access end date has passed is not active (REQ-GEN-15), so they get the same refusal.

    `admin_site=True` is the Django admin site's sign-in form: the same rules, and then only
    a user who may open the admin site (User.is_staff) gets a session. Anyone else, even
    with the right password, gets the same INVALID_LOGIN as a wrong password and it counts
    as a failure, so neither the answer nor the lockout reveals that the account exists
    (TR-SEC-02). No session starts; an `access_denied` audit row says what happened.
    """
    email = normalise_email(email)
    with transaction.atomic():
        set_current_org(organization_id)
        _wait_for_other_sign_ins(organization_id, email)
        failures = LoginFailure.objects.filter(
            organization_id=organization_id,
            email=email,
            failed_at__gt=now - FAILURE_LOOKBACK,
        ).values_list("failed_at", flat=True)
        if locked_until(failures, now) is not None:
            _audit_sign_in(organization_id, email, "sign_in_locked")
            refusal = LOGIN_LOCKED
        else:
            user = authenticate(request, email=email, password=password)
            if isinstance(user, User) and (user.is_staff or not admin_site):
                login(request, user)  # new session key (no session fixation)
                request.session[SESSION_ORG_KEY] = str(organization_id)
                _audit_sign_in(organization_id, email, "sign_in")
                return user
            # A wrong password, or a right one for a role the admin site refuses: the same
            # answer and the same failure count (TR-SEC-02).
            _record_failure(organization_id, email, now)
            if isinstance(user, User):
                _audit_sign_in(organization_id, email, "access_denied", reason="needs admin site")
            else:
                _audit_sign_in(organization_id, email, "sign_in_failed")
            refusal = INVALID_LOGIN
    # Raised after the block, so the failure and audit rows above are kept.
    raise SignInRefused(refusal)


def _record_failure(organization_id: uuid.UUID, email: str, now: datetime) -> None:
    """One failed sign-in (TR-SEC-02), with the TR-DAT-01 columns (owner answer K-97 (3)).

    Nobody is signed in, so the named organisation's system user writes the row; an
    organisation that does not exist has none (a filter, never .get()), so both are null.
    """
    system_user = (
        Organization.objects.filter(id=organization_id)
        .values_list("system_user_id", flat=True)
        .first()
    )
    written = timezone.now()
    LoginFailure.objects.create(
        organization_id=organization_id,
        email=email,
        failed_at=now,
        created_at=written,
        updated_at=written,
        created_by=system_user,
        updated_by=system_user,
    )


def _wait_for_other_sign_ins(organization_id: uuid.UUID, email: str) -> None:
    """Sign-ins for the same email run one after another until their transactions end.

    Without this, many attempts sent at the same moment would all read the failure count
    before any of them added to it, and get past the limit of TR-SEC-02.
    """
    digest = hashlib.sha256(f"{organization_id}:{email}".encode()).digest()
    key = int.from_bytes(digest[:8], "big", signed=True)  # PostgreSQL lock keys are bigint
    with connection.cursor() as cursor:
        cursor.execute("SELECT pg_advisory_xact_lock(%s)", [key])


def _audit_sign_in(organization_id: uuid.UUID, email: str, action: str, reason: str = "") -> None:
    """REQ-GEN-05, TR-SEC-09: sign-ins and refused sign-ins, on the user row if the email has one.

    An organisation that does not exist has no audit history to write to (audit_event has a
    foreign key to organization), so nothing is written for it.
    """
    if not Organization.objects.filter(id=organization_id).exists():
        return
    user_id = User.objects.filter(email__iexact=email).values_list("id", flat=True).first()
    record_audit(
        actor_type=ActorType.PERSON,
        organization_id=organization_id,
        actor_id=user_id,
        action=action,
        object_type="app_user" if user_id else "",
        object_id=user_id,
        reason=reason,
    )


def sign_out(request: HttpRequest, user: User) -> None:
    """End the session (REQ-GEN-05: recorded like sign-ins)."""
    record_audit(
        actor_type=ActorType.PERSON,
        organization_id=user.organization_id,
        actor_id=user.id,
        action="sign_out",
        object_type="app_user",
        object_id=user.id,
    )
    logout(request)  # deletes the session data, including the organisation


def create_user(
    actor: User,
    *,
    email: str,
    full_name: str,
    roles: list[str],
    password: str | None,
    valid_until: datetime | None = None,
    department: str | None = None,
) -> User:
    """Add an active user to the actor's organisation, with an initial password.

    `password=None` gives an account that cannot sign in until a password is set; only
    seed_demo passes it, when no demo password is configured (decision note 003). POST
    /admin/users always requires a password.

    Who may (docs/02 §3 row 18; docs/03 §5.2 notes "Applicants" and "Accounts made by
    admissions"): the system administrator creates every role (POST /admin/users); an
    admissions officer creates applicant and guardian accounts only, through admissions'
    own services or through POST /admin/users (owner answer D28). Anyone else, or an
    officer asking for any other role, is refused with 403 FORBIDDEN and an
    `access_denied` audit row.

    The organisation is the actor's, never one named in the request (TR-DAT-06). Giving roles
    is a permission change, and so is an access end date (`valid_until`, REQ-GEN-15), so both
    are audited (TR-SEC-01, TR-SEC-09). "(not own role)" in the matrix cannot apply here: a
    new user is never the actor.
    `department` is a label only (D-53): stripped, blank stored as none (ruling R32).
    Raises django.core.exceptions.ValidationError (by field) for no or unknown roles, a
    malformed email, an email already used in the organisation, a password that fails
    the password validators, or a department above 100 characters.
    """
    roles = list(dict.fromkeys(roles))  # drop repeats, keep the order
    officer_may = Role.ADMISSIONS_OFFICER in actor.roles and set(roles) <= ROLES_ADMISSIONS_CREATES
    if not officer_may:
        require_permission(actor, Capability.USERS_MANAGE)
    if not roles or not set(roles) <= set(Role.values):
        raise ValidationError({"roles": ["Give one or more known roles."]})
    try:
        department = clean_department(department)
    except ValueError as error:
        raise ValidationError({"department": [str(error)]}) from error
    email = normalise_email(email)
    try:
        validate_email(email)
    except ValidationError as error:
        raise ValidationError({"email": error.messages}) from error
    candidate = User(organization_id=actor.organization_id, email=email, full_name=full_name)
    try:
        if password is not None:
            validate_password(password, user=candidate)
    except ValidationError as error:
        raise ValidationError({"password": error.messages}) from error
    try:
        with transaction.atomic():
            user = User.objects.create_user(
                organization_id=actor.organization_id,
                email=email,
                roles=roles,
                created_by=actor.id,
                password=password,
                full_name=full_name,
                status=UserStatus.ACTIVE,
                valid_until=valid_until,
                department=department,
            )
    except IntegrityError as error:
        # The only unique rule on app_user is (organization_id, lower(email)), docs/03 §3.2;
        # roles and status are already valid here.
        raise ValidationError({"email": ["This email is already used."]}) from error
    record_audit(
        actor_type=ActorType.PERSON,
        organization_id=actor.organization_id,
        actor_id=actor.id,
        action="user_created",
        object_type="app_user",
        object_id=user.id,
        changes={
            "email": [None, email],
            "full_name": [None, full_name],
            "roles": [None, roles],
            "status": [None, UserStatus.ACTIVE.value],
            "valid_until": [None, valid_until],
            "department": [None, department],  # ruling R33
        },
    )
    return user


def change_user(
    actor: User, user_id: uuid.UUID, *, seen_version: int, changes: dict[str, Any]
) -> User:
    """W-24, D-58: the system administrator changes a user's `roles`, `status`,
    `valid_until` or `department` (only the keys in `changes`; values already checked by the
    route's schema). Saved with the optimistic lock and audited as `user_changed` with the
    old and new values (TR-DAT-05, TR-SEC-09).

    Refusals, in this order: no USERS_MANAGE 403; another organisation's or a missing user
    404 (TR-API-07); a different role set on the actor's own row 403 with an
    `access_denied` row (docs/02 §3 "not own role", rulings R25, R30); a stale
    `seen_version` 409 VERSION_CHANGED. A change that changes nothing is saved as nothing:
    no audit row and no new version (ruling R31).
    """
    require_permission(actor, Capability.USERS_MANAGE)
    user = User.objects.filter(pk=user_id).first()
    if user is None:
        raise ApiError("NOT_FOUND", "Not found.")
    if "roles" in changes:
        if changes_own_roles(actor.id, user.id, user.roles, changes["roles"]):
            _refuse(
                actor.organization_id,
                ActorType.PERSON,
                actor.id,
                user.id,
                "not own role",
                message=OWN_ROLE_MESSAGE,
            )
        if set(changes["roles"]) == set(user.roles):
            changes["roles"] = user.roles  # the same roles in another order are no change
        else:
            changes["roles"] = list(dict.fromkeys(changes["roles"]))  # drop repeats
    if user.version != seen_version:
        raise ApiError(
            "VERSION_CHANGED",
            "Someone else changed this record after you loaded it.",
            current_version=user.version,
        )
    differ = {name: value for name, value in changes.items() if getattr(user, name) != value}
    if not differ:
        return user
    saved = save_with_version(
        User, pk=user.id, seen_version=seen_version, changes=differ, user_id=actor.id
    )
    record_audit(
        actor_type=ActorType.PERSON,
        organization_id=actor.organization_id,
        actor_id=actor.id,
        action="user_changed",
        object_type="app_user",
        object_id=user.id,
        changes=saved.changes,
    )
    user.refresh_from_db()
    return user


# --- Calls from other apps (decision note 001 calls 6b and 6d; L35, L34) ----------------


def create_user_for(
    actor_id: uuid.UUID,
    *,
    email: str,
    full_name: str,
    roles: list[str],
    password: str | None,
    valid_until: datetime | None = None,
) -> uuid.UUID:
    """Call 6b: `create_user` for an app that holds only the actor's ID; returns the new ID.

    The actor is loaded inside the transaction's organisation (row-level security), then
    `create_user` makes exactly its own checks and refusals. The system user is refused as
    the actor, with 403 and an `access_denied` row (L35; D-20 gives it only the role switch).
    """
    organization_id = _transaction_org()
    if actor_id == system_user_id(organization_id):
        _refuse(organization_id, ActorType.JOB, actor_id, None, "the system user makes no account")
    actor = User.objects.get(pk=actor_id)  # a trusted ID (decision note 004)
    user = create_user(
        actor,
        email=email,
        full_name=full_name,
        roles=roles,
        password=password,
        valid_until=valid_until,
    )
    return user.id


def switch_to_student(user_id: uuid.UUID, *, actor_id: uuid.UUID) -> None:
    """Call 6d (D-20): enrolment replaces the account's `applicant` role with `student`.

    Only the organisation's system user may do it; any other actor gets 403 and an
    `access_denied` row. Safe to repeat: an account that already has `student` and no
    `applicant` is left as it is, and no audit row is added. The change is audited as
    `user_changed` by the system user (REQ-GEN-05: a permission change).
    """
    organization_id = _transaction_org()
    if actor_id != system_user_id(organization_id):
        _refuse(organization_id, ActorType.PERSON, actor_id, user_id, "only the system user (D-20)")
    user = User.objects.select_for_update().get(pk=user_id)  # a trusted ID (decision note 004)
    roles = [role for role in user.roles if role != Role.APPLICANT]
    if Role.STUDENT not in roles:
        roles.append(Role.STUDENT.value)
    if roles == user.roles:
        return
    User.objects.filter(pk=user_id).update(
        roles=roles, version=user.version + 1, updated_by=actor_id, updated_at=timezone.now()
    )
    record_audit(
        actor_type=ActorType.JOB,
        organization_id=organization_id,
        actor_id=actor_id,
        action="user_changed",
        object_type="app_user",
        object_id=user_id,
        changes={"roles": [user.roles, roles]},
        reason="enrolment (D-20)",
    )


def _transaction_org() -> uuid.UUID:
    """The organisation of the current transaction (the request's, or org_transaction's)."""
    organization_id = current_org_id()
    if organization_id is None:
        raise RuntimeError("Call this inside a transaction set to an organisation.")
    return organization_id


def _refuse(
    organization_id: uuid.UUID,
    actor_type: ActorType,
    actor_id: uuid.UUID,
    object_id: uuid.UUID | None,
    reason: str,
    message: str = FORBIDDEN_MESSAGE,
) -> NoReturn:
    """403 FORBIDDEN with `message`, after the `access_denied` audit row (TR-SEC-09)."""
    record_audit(
        actor_type=actor_type,
        organization_id=organization_id,
        actor_id=actor_id,
        action="access_denied",
        object_type="app_user",
        object_id=object_id,
        reason=reason,
    )
    raise AuthorizationError(message=message)
