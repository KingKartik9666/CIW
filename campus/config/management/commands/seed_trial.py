"""manage.py seed_trial: trial data for a presentation, in a separate organisation.

Not part of the reference scenario (docs/02 §13) and not requirement text: it fills a second
organisation, so `seed_demo` and its fixed story are never touched. One transaction as the
application role (row-level security applies, TR-DAT-07); refuses if the trial organisation
already exists.

What it creates, all fake (reserved `.example` domain, L-06):
- 2 accounts for each of the 10 staff roles of docs/02 §3 (through accounts' services);
- the DCA programme, the January 2027 intake and two sections (admissions' services);
- 10 students: each an applicant account (call 6b) with an enrolled application and a student
  record, switched to the student role as enrolment does (call 6d, D-20);
- 20 guardians, 2 per student: a guardian account (call 6b), a guardian record and a link,
  most verified, most with a granted "timetable" consent (written directly, as the comms seed
  writes its background links, L54(c));
- the approved notice templates and comms settings, so notices can be previewed.

Logins go to the project's `.tmp/trial-logins.csv` (git-ignored), wherever the command is run
from. Passwords are random per account and never printed. Sign in with the trial organisation
ID, the email and the password.
"""

import csv
import datetime as dt
import os
import secrets
import uuid
from decimal import Decimal
from typing import Any

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

from campus.accounts import seed as accounts_seed
from campus.accounts import selectors as account_selectors
from campus.accounts import services as account_services
from campus.admissions import seed as admissions_seed
from campus.admissions import services as admissions_services
from campus.comms import seed as comms_seed
from campus.core.models import Organization
from campus.core.settings_rows import propose_and_approve_setting
from campus.core.tenancy import org_transaction

TRIAL_ORG_ID = uuid.UUID("7b1e2c64-3a90-4d58-8f21-5c0a9d4e6b13")
ORGANIZATION_NAME = "Malwa Institute of Technology and Skills, Indore (trial data)"
TIME_ZONE = "Asia/Kolkata"
EMAIL_DOMAIN = accounts_seed.EMAIL_DOMAIN
LOGINS_FILE = settings.BASE_DIR / ".tmp" / "trial-logins.csv"

# (role, login prefix, office or department, the two names): docs/02 §3 column order, minus
# applicant, student and guardian. The first system administrator is made by the system user
# and gets accounts' fixed name, so it is not listed twice.
STAFF: list[tuple[str, str, str, tuple[str, str]]] = [
    ("admissions_officer", "ADM", "Admissions Desk", ("Meera Choudhary", "Harish Vyas")),
    ("registrar", "REG", "Registrar's Office", ("Dr. Anand Bhatnagar", "Dr. Shalini Mathur")),
    ("accounts_officer", "ACC", "Accounts", ("Pooja Jaiswal", "Rakesh Dubey")),
    ("finance_head", "FIN", "Finance", ("Dr. Kiran Deshpande", "Suresh Menon")),
    ("timetable_coordinator", "TTC", "Academic Scheduling", ("Nitin Agrawal", "Swati Pandey")),
    (
        "head_of_department",
        "HOD",
        "Computer Applications",
        ("Dr. Rajeev Kelkar", "Dr. Anita Banerjee"),
    ),
    ("teacher", "TCH", "Computer Applications", ("Dr. Ishaan Malhotra", "Divya Nair")),
    ("campus_admin", "CAD", "Campus Administration", ("Gaurav Solanki", "Rekha Tiwari")),
    ("placement_officer", "PLC", "Training and Placement", ("Aman Sethi", "Lata Kothari")),
    ("system_admin", "SYS", "IT Services", ("", "Tanvi Joshi")),
]

# (first name, surname, date of birth). The first five are in Section A, the rest in Section B.
STUDENTS = [
    ("Aarav", "Sharma", dt.date(2008, 2, 11)),
    ("Ananya", "Gupta", dt.date(2007, 11, 23)),
    ("Vihaan", "Patil", dt.date(2008, 6, 5)),
    ("Diya", "Mehta", dt.date(2008, 9, 17)),
    ("Kabir", "Yadav", dt.date(2007, 8, 30)),
    ("Ishita", "Verma", dt.date(2008, 1, 14)),
    ("Rohan", "Chauhan", dt.date(2008, 4, 27)),
    ("Saanvi", "Bhargava", dt.date(2007, 12, 2)),
    ("Arnav", "Khandelwal", dt.date(2008, 7, 19)),
    ("Myra", "Rathore", dt.date(2008, 10, 8)),
]
FATHERS = [
    "Rajesh",
    "Sunil",
    "Prakash",
    "Manish",
    "Dinesh",
    "Anil",
    "Vinod",
    "Sanjay",
    "Ashok",
    "Mukesh",
]
MOTHERS = [
    "Sunita",
    "Anjali",
    "Rekha",
    "Neelam",
    "Kavita",
    "Pushpa",
    "Savita",
    "Meena",
    "Radha",
    "Seema",
]

APPLICATION_YEAR = 2026
INTAKE_YEAR = 2027
FIRST_APPLICATION = 201
CHECKLIST = admissions_seed.CHECKLIST
# Guardian number (1 to 20): 1-14 verified with a "timetable" consent, 15-17 verified without
# consent, 18-20 not verified: a fixed choice that shows each branch of REQ-COM-01/-02.
CONSENTED = range(1, 15)
VERIFIED = range(1, 18)

LOGIN_COLUMNS = [
    "login_id",
    "role",
    "full_name",
    "email",
    "password",
    "organisation_id",
    "user_id",
    "class",
    "office_or_department",
    "linked_student",
    "relation",
    "link_state",
]


def _password() -> str:
    # 16 characters, no look-alikes; passes Django's default validators.
    alphabet = "abcdefghijkmnpqrstuvwxyzABCDEFGHJKLMNPQRSTUVWXYZ23456789"
    return "Tr#" + "".join(secrets.choice(alphabet) for _ in range(13))


def _email(name: str, taken: set[str]) -> str:
    parts = [p for p in name.replace(".", "").lower().split() if p != "dr"]
    base, number = f"{parts[0]}.{parts[-1]}", 1
    email = f"{base}@{EMAIL_DOMAIN}"
    while email in taken:
        number += 1
        email = f"{base}{number}@{EMAIL_DOMAIN}"
    taken.add(email)
    return email


class Command(BaseCommand):
    help = "Load fake trial data (staff, students, guardians) into a separate trial organisation."

    def handle(self, *args: Any, **options: Any) -> None:
        # The file is written before the commit: if it cannot be, nothing is kept.
        with transaction.atomic():
            rows = seed_trial()
            LOGINS_FILE.parent.mkdir(exist_ok=True)
            # Owner-only from creation (no create-then-chmod gap); passwords are in it.
            descriptor = os.open(LOGINS_FILE, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(descriptor, "w", newline="", encoding="utf-8") as handle:
                writer = csv.DictWriter(handle, fieldnames=LOGIN_COLUMNS)
                writer.writeheader()
                writer.writerows(rows)
        self.stdout.write(f"Seeded {ORGANIZATION_NAME}.")
        self.stdout.write(f"Organisation ID (for sign-in): {TRIAL_ORG_ID}")
        counts: dict[str, int] = {}
        for row in rows:
            counts[row["role"]] = counts.get(row["role"], 0) + 1
        for role, number in counts.items():
            self.stdout.write(f"  {role}: {number}")
        self.stdout.write(f"{len(rows)} logins written to {LOGINS_FILE} (not committed).")


def seed_trial() -> list[dict[str, str]]:
    """Run every step in one transaction; return one login row per account."""
    rows: list[dict[str, str]] = []
    taken: set[str] = set()

    def record(
        user_id: uuid.UUID,
        login_id: str,
        role: str,
        name: str,
        email: str,
        password: str,
        **more: str,
    ) -> None:
        row = dict.fromkeys(LOGIN_COLUMNS, "")
        row.update(
            login_id=login_id,
            role=role,
            full_name=name,
            email=email,
            password=password,
            organisation_id=str(TRIAL_ORG_ID),
            user_id=str(user_id),
            **more,
        )
        rows.append(row)

    with org_transaction(TRIAL_ORG_ID):
        if Organization.objects.filter(pk=TRIAL_ORG_ID).exists():
            raise CommandError(
                f"The trial organisation {TRIAL_ORG_ID} already exists; nothing was changed."
            )
        organization = Organization.objects.create(
            id=TRIAL_ORG_ID, name=ORGANIZATION_NAME, time_zone=TIME_ZONE
        )
        system_user = organization.system_user_id

        # Staff. docs/02 §3 row 18: the system administrator creates every other account.
        password = _password()
        admin = accounts_seed._first_system_admin(TRIAL_ORG_ID, system_user, password)
        taken.add(admin.email)
        record(
            admin.id,
            "SYS-001",
            "system_admin",
            admin.full_name,
            admin.email,
            password,
            office_or_department="IT Services",
        )
        by_role: dict[str, list[uuid.UUID]] = {"system_admin": [admin.id]}
        for role, prefix, office, names in STAFF:
            for number, name in enumerate(names, start=1):
                if not name:  # the first system administrator, made above
                    continue
                password, email = _password(), _email(name, taken)
                user = account_services.create_user(
                    admin, email=email, full_name=name, roles=[role], password=password
                )
                by_role.setdefault(role, []).append(user.id)
                record(
                    user.id,
                    f"{prefix}-{number:03d}",
                    role,
                    name,
                    email,
                    password,
                    office_or_department=office,
                )
        officer = by_role["admissions_officer"][0]
        registrar = by_role["registrar"][0]
        registrar_roles = account_selectors.user_roles(registrar) or frozenset()

        # Programme, intake, sections: through admissions' services (audited).
        programme = admissions_services.create_programme(
            officer,
            code="DCA",
            name="Diploma in Computer Applications",
            document_checklist=CHECKLIST,
        )
        intake = admissions_services.create_intake(
            officer, programme=programme, label="January 2027", year=INTAKE_YEAR
        )
        sections = [
            admissions_services.create_section(officer, intake=intake, name=name, capacity=60)
            for name in ("Section A", "Section B")
        ]

        # Comms: approved templates and settings (as the comms seed does), then the links.
        comms_seed.create_templates(approved_by=registrar)
        for key, value in comms_seed.SETTINGS.items():
            propose_and_approve_setting(
                organization_id=TRIAL_ORG_ID,
                key=key,
                value=value,
                source="trial data (demo text, L-09)",
                registrar_id=registrar,
                registrar_roles=registrar_roles,
            )

        guardian_number = 0
        for index, (first, last, born) in enumerate(STUDENTS):
            section = sections[0 if index < 5 else 1]
            class_name = f"DCA {section.name}"
            student_email = _email(f"{first} {last}", taken)
            student_password = _password()
            father_email = _email(f"{FATHERS[index]} {last}", taken)

            # The applicant account, the enrolled application and student record (REQ-GEN-01),
            # then the role switch of enrolment (D-20), which only the system user may make.
            student_user = account_services.create_user_for(
                officer,
                email=student_email,
                full_name=f"{first} {last}",
                roles=[admissions_services.APPLICANT_ROLE],
                password=student_password,
            )
            application_id, student_id = admissions_seed.create_enrolled_student(
                officer=officer,
                programme=programme,
                intake=intake,
                section=section,
                applicant_user_id=student_user,
                application_year=APPLICATION_YEAR,
                application_sequence=FIRST_APPLICATION + index,
                student_sequence=index + 1,
                full_name=f"{first} {last}",
                date_of_birth=born,
                mobile=f"97000{index + 1:05d}",
                email=student_email,
                class_12_percent=Decimal("60.00") + index,
                guardian_name=f"{FATHERS[index]} {last}",
                guardian_email=father_email,
                guardian_mobile=f"98000{index * 2 + 1:05d}",
            )
            account_services.switch_to_student(student_user, actor_id=system_user)
            record(
                student_user,
                f"STU-{index + 1:03d}",
                "student",
                f"{first} {last}",
                student_email,
                student_password,
                **{"class": class_name},
            )

            for relation, parent_first, parent_email in (
                ("father", FATHERS[index], father_email),
                ("mother", MOTHERS[index], _email(f"{MOTHERS[index]} {last}", taken)),
            ):
                guardian_number += 1
                parent_password = _password()
                parent_name = f"{parent_first} {last}"
                guardian_user = account_services.create_user_for(
                    officer,
                    email=parent_email,
                    full_name=parent_name,
                    roles=["guardian"],
                    password=parent_password,
                )
                verified = guardian_number in VERIFIED
                consented = guardian_number in CONSENTED
                comms_seed.create_trial_link(
                    officer=officer,
                    application_id=application_id,
                    student_id=student_id,
                    date_of_birth=born,
                    guardian_user_id=guardian_user,
                    full_name=parent_name,
                    email=parent_email,
                    mobile=f"98000{guardian_number:05d}",
                    relation=relation,
                    verified=verified,
                    consented=consented,
                )
                state = (
                    "verified, timetable consent"
                    if consented
                    else "verified, no consent"
                    if verified
                    else "not verified"
                )
                record(
                    guardian_user,
                    f"GRD-{guardian_number:03d}",
                    "guardian",
                    parent_name,
                    parent_email,
                    parent_password,
                    linked_student=f"STU-{index + 1:03d} {first} {last}",
                    relation=relation,
                    link_state=state,
                    **{"class": class_name},
                )

        admissions_services.set_counter("APP", APPLICATION_YEAR, FIRST_APPLICATION + 9, officer)
        admissions_services.set_counter("STU", INTAKE_YEAR, len(STUDENTS), officer)
    return rows
