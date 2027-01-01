"""Accounts part of the reference scenario (docs/02 §13, decision note 003).

Imported only by campus.config's seed_demo (contract 10), inside the demo organisation's
transaction. It creates the §13 staff and one system administrator, each with one role, the
organisation's system user's own row (L54(i)) and the accounts of Section B's 33 background
guardians (L66). Applicant and student accounts come with their records in the business
modules' seeds and the story, not here.

Passwords: settings.DEMO_PASSWORD (environment variable CAMPUS_DEMO_PASSWORD) when set;
otherwise every account gets an unusable password and nobody can sign in until one is set.
"""

import uuid

from django.conf import settings
from django.contrib.auth.password_validation import validate_password

from campus.accounts import services
from campus.accounts.models import Role, User, UserStatus
from campus.core.audit import record_audit
from campus.core.models import ActorType

# L-06: no real recipients; .example is a reserved domain name.
EMAIL_DOMAIN = "malwa-institute.example"

# docs/02 §13 "Staff": (seed key, full name, email name, role). Decision note 003: the finance
# head and the head of department are unnamed in §13, so they get role-based names. The keys
# of the three teachers' accounts say "user", because faculty's seed returns its teacher
# records as teacher_kulkarni, teacher_rao and teacher_dsouza.
STAFF: list[tuple[str, str, str, Role]] = [
    ("admissions_officer", "Ritu Saxena", "ritu.saxena", Role.ADMISSIONS_OFFICER),
    ("registrar", "Dr. Alok Trivedi", "alok.trivedi", Role.REGISTRAR),
    ("accounts_officer", "Farida Sheikh", "farida.sheikh", Role.ACCOUNTS_OFFICER),
    ("finance_head", "Finance Head", "finance.head", Role.FINANCE_HEAD),
    ("timetable_coordinator", "Manoj Patel", "manoj.patel", Role.TIMETABLE_COORDINATOR),
    ("head_of_department", "Head of Department", "head.of.department", Role.HEAD_OF_DEPARTMENT),
    ("teacher_user_kulkarni", "Dr. Neha Kulkarni", "neha.kulkarni", Role.TEACHER),
    ("teacher_user_rao", "Arjun Rao", "arjun.rao", Role.TEACHER),
    ("teacher_user_dsouza", "Leena D'Souza", "leena.dsouza", Role.TEACHER),
    ("campus_admin", "Sunita Bhide", "sunita.bhide", Role.CAMPUS_ADMIN),
    ("placement_officer", "Vikram Chauhan", "vikram.chauhan", Role.PLACEMENT_OFFICER),
]
# Decision note 003 "one user per role": §13 names no system administrator.
SYSTEM_ADMIN = ("system_admin", "System Administrator", "system.admin", Role.SYSTEM_ADMIN)
# Gates addendum 17 R-14b: the system user's row (owner answer D24/Q39(a)).
SYSTEM_USER = ("System user", "system.user")

# L66, gates addendum 15 C1: one guardian account per background application APP-2026-0101 to
# APP-2026-0133 (Section B's 33 enrolled students, D-02), named and addressed as admissions'
# seed declares that application's guardian (R-3, L62(f)). The values are copied, because only
# config may import a seed (contract 10); test_seed_demo checks that the two agree. Comms' seed
# links each account to its student (L54(c)).
BACKGROUND_GUARDIAN_APPLICATIONS = range(101, 134)
GUARDIAN_EMAIL_DOMAIN = "mail.example"


def seed(ids: dict[str, uuid.UUID]) -> dict[str, uuid.UUID]:
    """Create the people; return {seed key: user id}. Needs ids["organization"] and
    ids["system_user"]."""
    password = settings.DEMO_PASSWORD
    _system_user_row(ids["organization"], ids["system_user"])
    admin = _first_system_admin(ids["organization"], ids["system_user"], password)
    created = {SYSTEM_ADMIN[0]: admin.id}
    for key, full_name, email_name, role in STAFF:
        # docs/02 §3 row 18: the system admin creates every other account (normal path).
        user = services.create_user(
            admin,
            email=f"{email_name}@{EMAIL_DOMAIN}",
            full_name=full_name,
            roles=[role.value],
            password=password,
        )
        created[key] = user.id
    for n in BACKGROUND_GUARDIAN_APPLICATIONS:
        # D16, D28: guardian accounts are made like any other, by the system admin.
        user = services.create_user(
            admin,
            email=f"guardian{n:03d}@{GUARDIAN_EMAIL_DOMAIN}",
            full_name=f"Guardian of Student {n:03d}",
            roles=[Role.GUARDIAN.value],
            password=password,
        )
        created[f"background_guardian_user_{n:04d}"] = user.id
    return created


def _first_system_admin(
    organization_id: uuid.UUID, system_user_id: uuid.UUID, password: str | None
) -> User:
    """The organisation's first user. No service creates it: nobody exists yet to act, so the
    system user (TR-DAT-01) is the creator, and the audit row says so (REQ-GEN-05)."""
    _key, full_name, email_name, role = SYSTEM_ADMIN
    email = f"{email_name}@{EMAIL_DOMAIN}"
    if password is not None:
        validate_password(password)
    admin = User.objects.create_user(
        organization_id=organization_id,
        email=email,
        roles=[role.value],
        created_by=system_user_id,
        password=password,
        full_name=full_name,
        status=UserStatus.ACTIVE,
    )
    record_audit(
        organization_id=organization_id,
        actor_type=ActorType.JOB,
        actor_id=system_user_id,
        action="user_created",
        object_type="app_user",
        object_id=admin.id,
        changes={
            "email": [None, email],
            "full_name": [None, full_name],
            "roles": [None, [role.value]],
            "status": [None, UserStatus.ACTIVE.value],
            "valid_until": [None, None],
        },
    )
    return admin


def _system_user_row(organization_id: uuid.UUID, system_user_id: uuid.UUID) -> None:
    """L54(i), owner answer D24/Q39(a): the system user (TR-DAT-01) as an app_user row with the
    system_admin role. Nobody signs in as it: DISABLED (R-1) and never a usable password,
    whatever DEMO_PASSWORD is. It acts only through the role switch (D-20);
    `require_permission` refuses it everything else (L35). Its own key is config's
    `system_user`, so no new key is returned. Audited like the first system admin (R-14b)."""
    full_name, email_name = SYSTEM_USER
    email = f"{email_name}@{EMAIL_DOMAIN}"
    User.objects.create_user(
        id=system_user_id,
        organization_id=organization_id,
        email=email,
        roles=[Role.SYSTEM_ADMIN.value],
        created_by=system_user_id,
        password=None,
        full_name=full_name,
        status=UserStatus.DISABLED,
    )
    record_audit(
        organization_id=organization_id,
        actor_type=ActorType.JOB,
        actor_id=system_user_id,
        action="user_created",
        object_type="app_user",
        object_id=system_user_id,
        changes={
            "email": [None, email],
            "full_name": [None, full_name],
            "roles": [None, [Role.SYSTEM_ADMIN.value]],
            "status": [None, UserStatus.DISABLED.value],
            "valid_until": [None, None],
        },
    )
