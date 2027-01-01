"""Users and roles (REQ-GEN-03, docs/02 §3, docs/03 §3.2 `app_user`)."""

import uuid
from collections.abc import Iterable
from typing import Any

from django.contrib.auth.base_user import AbstractBaseUser, BaseUserManager
from django.contrib.postgres.fields import ArrayField
from django.db import models
from django.db.models.functions import Lower
from django.utils import timezone

from campus.accounts.domain import access_has_ended
from campus.core.models import BaseModel


class Role(models.TextChoices):
    """The roles of docs/02 §3, one per column of the permission matrix."""

    ADMISSIONS_OFFICER = "admissions_officer", "Admissions officer"
    REGISTRAR = "registrar", "Registrar"
    ACCOUNTS_OFFICER = "accounts_officer", "Accounts officer"
    FINANCE_HEAD = "finance_head", "Finance head"
    TIMETABLE_COORDINATOR = "timetable_coordinator", "Timetable coordinator"
    HEAD_OF_DEPARTMENT = "head_of_department", "Head of department"
    TEACHER = "teacher", "Teacher"
    CAMPUS_ADMIN = "campus_admin", "Campus admin"
    PLACEMENT_OFFICER = "placement_officer", "Placement officer"
    APPLICANT = "applicant", "Applicant"  # TR-SEC-04, L-10
    STUDENT = "student", "Student"
    GUARDIAN = "guardian", "Guardian"
    SYSTEM_ADMIN = "system_admin", "System admin"


class UserStatus(models.TextChoices):
    INVITED = "invited", "Invited"
    ACTIVE = "active", "Active"
    DISABLED = "disabled", "Disabled"


class UserManager(BaseUserManager["User"]):
    def create_user(
        self,
        *,
        organization_id: uuid.UUID,
        email: str,
        roles: Iterable[str],
        created_by: uuid.UUID,
        password: str | None = None,
        **fields: Any,
    ) -> "User":
        """Create a user in one organisation. Emails are stored in lower case.

        With no password the account cannot sign in until a password is set.
        The first user of a new organisation passes its own pre-made id as `created_by`.
        """
        user = self.model(
            organization_id=organization_id,
            email=email.strip().lower(),
            roles=list(roles),
            created_by=created_by,
            updated_by=created_by,
            **fields,
        )
        user.set_password(password)
        user.save(using=self._db)
        return user

    def get_by_natural_key(self, username: str | None) -> "User":
        """The sign-in lookup (Django's ModelBackend calls it): the email, ignoring letter
        case (docs/03 §3.2 app_user). It only sees users of the organisation set for the
        transaction (row-level security), and the unique index allows one match there."""
        return self.get(email__iexact=username)


class User(BaseModel, AbstractBaseUser):
    """A person who signs in. Belongs to one organisation and has one or more roles.

    The table is under row-level security like every business table (migration 0001), so
    a user row can be read only inside a transaction set to the user's organisation.
    """

    email = models.EmailField(max_length=254)
    full_name = models.CharField(max_length=200, blank=True)
    roles = ArrayField(models.CharField(max_length=32, choices=Role.choices))
    status = models.CharField(max_length=16, choices=UserStatus.choices, default=UserStatus.ACTIVE)
    # REQ-GEN-15: optional access end date; see is_active.
    valid_until = models.DateTimeField(null=True, blank=True)
    # D-53: a label only; no permission, scope or query reads it (W-14). No department is
    # NULL, never an empty string (ruling R32), hence null=True on a text column.
    department = models.CharField(max_length=100, null=True, blank=True)  # noqa: DJ001

    objects = UserManager()

    USERNAME_FIELD = "email"
    EMAIL_FIELD = "email"
    REQUIRED_FIELDS = []

    class Meta:
        db_table = "app_user"
        constraints = [
            # docs/03 §3.2 app_user: one email per organisation, ignoring letter case. A unique
            # index on (organization_id, lower(email)), so a write that skips create_user
            # (a seed, the shell, a raw save) cannot add "Name@x" beside "name@x".
            models.UniqueConstraint(
                "organization", Lower("email"), name="app_user_org_email_ignoring_case"
            ),
            models.CheckConstraint(
                condition=models.Q(roles__len__gte=1), name="app_user_roles_not_empty"
            ),
            models.CheckConstraint(
                condition=models.Q(roles__contained_by=Role.values), name="app_user_roles_known"
            ),
            models.CheckConstraint(
                condition=models.Q(status__in=UserStatus.values), name="app_user_status_valid"
            ),
        ]

    def __str__(self) -> str:
        return self.email

    @property
    def is_active(self) -> bool:  # type: ignore[override]  # a plain attribute in Django
        """Only an active user whose access end date has not passed may sign in, and only
        such a user's session keeps working (TR-SEC-01, REQ-GEN-15).

        Django's backends read this at sign-in and when they load the user of a session on
        every request. The end date is compared with real time, never the demo clock
        (decision note 003).
        """
        if self.status != UserStatus.ACTIVE:
            return False
        return not access_has_ended(self.valid_until, timezone.now())

    # Django admin site (L-01, TR-SEC-01). Django lets a user in only if `is_active` and
    # `is_staff` are both True, and asks `has_perm` / `has_module_perms` what they may do.

    @property
    def is_staff(self) -> bool:
        """Only a system admin may open the admin site (docs/02 §3, row "Users, roles,
        master data import"); every other role is refused there (TR-SEC-03)."""
        return Role.SYSTEM_ADMIN in self.roles

    def has_perm(self, perm: str, obj: object = None) -> bool:
        """Admin site: a signed-in system admin may use what is registered there. Each
        ModelAdmin narrows this further (campus/accounts/admin.py)."""
        return self.is_active and self.is_staff

    def has_module_perms(self, app_label: str) -> bool:
        """Admin site: which apps a user sees on its index page (same rule as has_perm)."""
        return self.is_active and self.is_staff


class LoginFailure(models.Model):
    """One failed sign-in for an email in an organisation; the lockout counts these (TR-SEC-02).

    Rows are only added, never changed (app role: SELECT and INSERT, migration 0002).
    `organization_id` is a plain UUID column, not a foreign key, because a failure is recorded
    for whatever organisation the sign-in request named, even one that does not exist: known
    and unknown emails and organisations must behave the same way. Row-level security applies
    as on every table with an organisation column (TR-DAT-07).

    The other TR-DAT-01 base columns (owner answer K-97 (3)): nobody is signed in, so the
    named organisation's system user writes the row, and `created_by` / `updated_by` may be
    null here only because an organisation that does not exist has no system user.
    """

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    organization_id = models.UUIDField()
    email = models.CharField(max_length=254)  # normalised: lower case, no spaces around
    failed_at = models.DateTimeField()  # the time the lockout counts (TR-SEC-02)
    # Never updated, so `version` stays 1 and `updated_at` equals `created_at`.
    version = models.PositiveIntegerField(default=1)
    created_at = models.DateTimeField(default=timezone.now)
    updated_at = models.DateTimeField(default=timezone.now)
    created_by = models.UUIDField(null=True)
    updated_by = models.UUIDField(null=True)

    class Meta:
        db_table = "login_failure"
        indexes = [
            models.Index(
                fields=["organization_id", "email", "failed_at"], name="login_failure_lookup"
            ),
        ]

    def __str__(self) -> str:
        return f"{self.email} {self.failed_at:%Y-%m-%d %H:%M}"
