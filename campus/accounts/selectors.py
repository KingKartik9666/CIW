"""Accounts queries for other apps (decision note 001 calls 6a and 6c; L35, L34; rulings
R3 and R40), and `find_users` for accounts' own user list (S8-1).

The calls for other apps take and return only UUIDs, plain values and the frozen dataclass
below, never a User row. Row-level security shows only the users of the transaction's
organisation, so a user of another organisation looks exactly like a missing one
(REQ-GEN-02, TR-API-07).
"""

import uuid
from collections.abc import Iterable
from dataclasses import dataclass

from django.db.models import Q, QuerySet

from campus.accounts.domain import normalise_email
from campus.accounts.models import Role, User, UserStatus


def user_roles(user_id: uuid.UUID) -> frozenset[str] | None:
    """Call 6a: the user's roles, or None for a missing or other-organisation user.

    When the ID came from a request, the caller answers None with 404 (L34).
    """
    roles = User.objects.filter(pk=user_id).values_list("roles", flat=True).first()
    return None if roles is None else frozenset(roles)


@dataclass(frozen=True)
class UserContact:
    user_id: uuid.UUID
    full_name: str
    email: str
    active: bool  # User.is_active: status active and the access end date not passed (REQ-GEN-15)


def user_contacts(user_ids: Iterable[uuid.UUID]) -> dict[uuid.UUID, UserContact]:
    """Call 6c: name, email and whether the account is active, by user ID.

    IDs that are missing or of another organisation are left out.
    """
    return {
        user.id: UserContact(
            user_id=user.id, full_name=user.full_name, email=user.email, active=user.is_active
        )
        for user in User.objects.filter(pk__in=list(user_ids))
    }


def user_id_by_email(email: str) -> uuid.UUID | None:
    """Ruling K-16: the ID of this organisation's user with that email, or None.

    Emails are stored normalised (create_user), so the lookup normalises too. The user's roles
    and status are not checked here; the caller's service checks them.
    """
    return User.objects.filter(email=normalise_email(email)).values_list("id", flat=True).first()


def users_with_role(role: str) -> list[UserContact]:
    """Ruling R3 (W-03): the active users holding `role`, ordered by full name, then ID.

    Active is `User.is_active` (status active and the access end date not passed, REQ-GEN-15).
    An unknown role holds nobody, so the list is empty.
    """
    users = User.objects.filter(roles__contains=[role], status=UserStatus.ACTIVE)
    return [
        UserContact(user_id=user.id, full_name=user.full_name, email=user.email, active=True)
        for user in users.order_by("full_name", "id")
        if user.is_active
    ]


def user_ids_with_role(role: str) -> list[uuid.UUID] | None:
    """Rulings R3 and R40 (W-17, L-25): the IDs of the users holding `role` today, whatever
    their status, or None when `role` is not a role name."""
    if role not in Role.values:
        return None
    return list(User.objects.filter(roles__contains=[role]).values_list("id", flat=True))


def find_users(*, status: str | None, role: str | None, q: str | None) -> QuerySet[User]:
    """S8-1 (ruling R38), for GET /admin/users only: the organisation's users, narrowed by
    status, by a role they hold, and by `q` found in the email or the full name, ignoring
    letter case."""
    users = User.objects.all()
    if status is not None:
        users = users.filter(status=status)
    if role is not None:
        users = users.filter(roles__contains=[role])
    if q:
        users = users.filter(Q(email__icontains=q) | Q(full_name__icontains=q))
    return users
