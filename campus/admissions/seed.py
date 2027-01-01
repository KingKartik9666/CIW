"""Admissions' part of the reference scenario (docs/02 §13, D-02, decision note 003, lock L54).

Only `campus.config`'s seed_demo imports this module (contract 10). It runs inside
`org_transaction(<demo organisation>)` after the story clock has started.

What it creates:

- through the module's services (audited): the DCA programme with its four-document
  checklist (L52(a), D-27), the January 2027 intake, Section A (60) and Section B (40);
- the eligibility rule (Class 12 at least 50%, no age limit), proposed by the system user
  and approved by the registrar through core's `propose_and_approve_setting` (L54(a),
  TR-ARC-09, REQ-ADM-09);
- the DCA fee structure of docs/02 §5.1 with the "merit" scholarship, proposed by the
  accounts officer through finance (call 1b, L44) and approved by the registrar (D-22,
  REQ-GEN-04);
- directly, as note 003 allows for background rows: Section B's 33 enrolled students
  (STU-27-0001 to STU-27-0033) and 2 offered applications with active seat holds, all with
  legal statuses (REQ-GEN-06), a date of birth and a declared guardian, and no account;
- Rahul Verma (APP-2026-0171) and Kavita Jain (APP-2026-0166), written directly as eligible
  with verified documents and no stored files (L54(d)); their applicant accounts come from
  accounts (call 6b); the officer recommends and the registrar approves each offer in
  Section B through `approve_offer` with the fee structure and the "merit" scholarship,
  reply by 12 December 2026, 18:00 IST, so each offer also makes its fee plan (call 1,
  TR-CON-01, L74) and leaves one pending `offer_approved` event (the seed does not drain,
  note 003). Section B then has 4 active holds and 3 free seats (AC-ADM-05, EC-02); the two
  background holds have no plan and emit nothing (L54(c));
- the counters, so that the story produces APP-2026-0187 and STU-27-0034 (TR-DAT-04).

Riya is not seeded (note 003). Every value is fixed (TR-NFR-08); only the UUID keys are
generated. Emails use the reserved `.example` domain (L62(f)).
"""

import uuid
from datetime import date, datetime
from decimal import Decimal
from zoneinfo import ZoneInfo

from django.conf import settings
from django.utils import timezone

from campus.accounts import selectors as account_selectors
from campus.accounts import services as account_services
from campus.admissions import domain, services
from campus.admissions.models import (
    Application,
    ApplicationDocument,
    Intake,
    Offer,
    Programme,
    SeatHold,
    Section,
    Student,
)
from campus.core.approvals import decide_approval
from campus.core.settings_rows import propose_and_approve_setting
from campus.core.tenancy import current_org_id
from campus.finance import services as finance_services

IST = ZoneInfo("Asia/Kolkata")
# L52(a), D-27: docs/02 REQ-ADM-05's four documents.
CHECKLIST = ["class_12_marksheet", "photo", "identity_document", "transfer_certificate"]
ELIGIBILITY = {"min_class_12_percent": "50", "min_age_years": None, "max_age_years": None}
ELIGIBILITY_SOURCE = "PDF p9: Class 12 passed with at least 50%; no age limit configured"
EMAIL_DOMAIN = "mail.example"  # L62(f): the reserved .example domain

# L44, docs/02 §5.1: the DCA fee structure, in paise, with the "merit" scholarship (10% of
# tuition) and instalments of 50, 25 and 25% (the first is due on the reply date).
FEE_STRUCTURE_NAME = "DCA January 2027"
FEE_STRUCTURE_SOURCE = "docs/02 §5.1"
FEE_HEADS = (
    finance_services.FeeHeadInput("tuition", 4_800_000),
    finance_services.FeeHeadInput("laboratory", 900_000),
    finance_services.FeeHeadInput("examination", 300_000),
    finance_services.FeeHeadInput("library_deposit", 200_000, refundable=True),
)
SCHOLARSHIP = "merit"
SCHOLARSHIP_HEAD = "tuition"
SCHOLARSHIP_PERCENT = 10
INSTALMENT_SHARES = (50, 25, 25)
LATER_DUE_DATES = (date(2027, 4, 1), date(2027, 7, 1))

ENROLLED_IN_SECTION_B = 33  # D-02
FIRST_BACKGROUND_STUDENT_APP = 101  # APP-2026-0101 to APP-2026-0133
BACKGROUND_HOLD_APPS = (140, 141)  # APP-2026-0140 and APP-2026-0141
BACKGROUND_REPLY_BY = datetime(2026, 12, 12, 18, 0, tzinfo=IST)
APPLICATION_YEAR = 2026
APP_COUNTER = 186  # the story's application becomes APP-2026-0187
INTAKE_YEAR = 2027
STU_COUNTER = ENROLLED_IN_SECTION_B  # the story's student becomes STU-27-0034

# L54(d): docs/02 §13 "first instalment due 12 December"; 18:00 is a project value.
STORY_REPLY_BY = datetime(2026, 12, 12, 18, 0, tzinfo=IST)
# docs/02 §13 "Other applicants": (key, number, name, guardian). Date of birth, mobile,
# Class 12 result and relation are project values (note 003 point 6); neither has a birthday
# between 10 and 13 December (L54(f)).
STORY_APPLICANTS = (
    ("rahul", 171, "Rahul Verma", "Suresh Verma", date(2007, 8, 21), Decimal("68.20")),
    ("kavita", 166, "Kavita Jain", "Mahesh Jain", date(2008, 5, 9), Decimal("74.60")),
)


def background_date_of_birth(n: int) -> date:
    """Odd numbers are under 18 on the story date, even numbers 18 or over. Months 1 to 11
    and days 1 to 28, so no birthday falls on 10 December (docs/02 §13)."""
    return date(2009 if n % 2 else 2007, n % 11 + 1, n % 28 + 1)


def seed(ids: dict[str, uuid.UUID]) -> dict[str, uuid.UUID]:
    """`ids` needs "admissions_officer", "registrar" and "accounts_officer" (accounts'
    seed). Returns the keys "programme", "intake", "section_a", "section_b",
    "fee_structure" (A3, L44), "application_rahul",
    "application_kavita", "applicant_user_rahul", "applicant_user_kavita",
    "background_application_<nnnn>" (APP-2026-<nnnn>) and "background_student_<nnnn>"
    (STU-27-<nnnn>, whose application is APP-2026-<nnnn + 100>)."""
    officer, registrar = ids["admissions_officer"], ids["registrar"]
    organization_id = current_org_id()
    if organization_id is None:
        raise RuntimeError("The seed runs inside the demo organisation's transaction.")
    keys: dict[str, uuid.UUID] = {}

    programme = services.create_programme(
        officer,
        code="DCA",
        name="Diploma in Computer Applications",
        document_checklist=CHECKLIST,
    )
    intake = services.create_intake(
        officer, programme=programme, label="January 2027", year=INTAKE_YEAR
    )
    section_a = services.create_section(officer, intake=intake, name="Section A", capacity=60)
    section_b = services.create_section(officer, intake=intake, name="Section B", capacity=40)

    # L44, D-22: the accounts officer proposes the fee structure (call 1b) and the registrar
    # approves it (REQ-GEN-04); finance's approval handler runs inside decide_approval.
    proposed = finance_services.create_fee_structure(
        programme_id=programme.id,
        intake_id=intake.id,
        name=FEE_STRUCTURE_NAME,
        source=FEE_STRUCTURE_SOURCE,
        heads=FEE_HEADS,
        scholarship_code=SCHOLARSHIP,
        scholarship_head_code=SCHOLARSHIP_HEAD,
        scholarship_percent=SCHOLARSHIP_PERCENT,
        instalment_shares=INSTALMENT_SHARES,
        later_due_dates=LATER_DUE_DATES,
        actor_id=ids["accounts_officer"],
    )
    decide_approval(
        proposed.approval_id,
        approve=True,
        note="",
        user_id=registrar,
        user_roles=account_selectors.user_roles(registrar) or frozenset(),
    )

    propose_and_approve_setting(  # L54(a)
        organization_id=organization_id,
        key=services.eligibility_setting_key(programme.code),
        value=ELIGIBILITY,
        source=ELIGIBILITY_SOURCE,
        registrar_id=registrar,
        registrar_roles=account_selectors.user_roles(registrar) or frozenset(),
    )

    def background_application(n: int, status: str) -> Application:
        application = Application.objects.create(
            organization_id=organization_id,
            application_no=domain.application_number(APPLICATION_YEAR, n),
            programme=programme,
            intake=intake,
            full_name=f"Background Student {n:03d}",
            date_of_birth=background_date_of_birth(n),
            mobile=f"9700000{n:03d}",
            email=f"student{n:03d}@{EMAIL_DOMAIN}",
            address="Indore",
            pin_code="452001",
            class_12_percent=Decimal("65.00"),
            guardian_name=f"Guardian of Student {n:03d}",
            guardian_relation="father" if n % 2 else "mother",
            guardian_email=f"guardian{n:03d}@{EMAIL_DOMAIN}",
            status=status,
            owner_id=officer,
            recommended_by=officer,
            created_by=officer,
            updated_by=officer,
        )
        keys[f"background_application_{n:04d}"] = application.id
        return application

    for sequence in range(1, ENROLLED_IN_SECTION_B + 1):
        application = background_application(
            FIRST_BACKGROUND_STUDENT_APP + sequence - 1, domain.ApplicationStatus.ENROLLED.value
        )
        student = Student.objects.create(
            organization_id=organization_id,
            application=application,
            student_no=domain.student_number(INTAKE_YEAR, sequence),
            section=section_b,
            enrolled_at=timezone.now(),
            created_by=officer,
            updated_by=officer,
        )
        keys[f"background_student_{sequence:04d}"] = student.id

    for n in BACKGROUND_HOLD_APPS:
        application = background_application(n, domain.ApplicationStatus.OFFERED.value)
        offer = Offer.objects.create(
            organization_id=organization_id,
            application=application,
            section=section_b,
            reply_by=BACKGROUND_REPLY_BY,
            approved_by=registrar,
            created_by=registrar,
            updated_by=registrar,
        )
        SeatHold.objects.create(
            organization_id=organization_id,
            application=application,
            section=section_b,
            offer=offer,
            expires_at=BACKGROUND_REPLY_BY,
            created_by=registrar,
            updated_by=registrar,
        )

    for key, n, full_name, guardian, born, percent in STORY_APPLICANTS:
        application, user_id = _story_applicant(
            organization_id, officer, programme, intake, n, full_name, guardian, born, percent
        )
        keys[f"application_{key}"] = application.id
        keys[f"applicant_user_{key}"] = user_id
        services.recommend(officer, application_no=application.application_no)
        services.approve_offer(
            registrar,
            application_no=application.application_no,
            section_id=section_b.id,
            reply_by=STORY_REPLY_BY,
            fee_structure_id=proposed.fee_structure_id,
            scholarship_code=SCHOLARSHIP,
        )

    services.set_counter("APP", APPLICATION_YEAR, APP_COUNTER, officer)
    services.set_counter("STU", INTAKE_YEAR, STU_COUNTER, officer)
    return {
        "programme": programme.id,
        "intake": intake.id,
        "section_a": section_a.id,
        "section_b": section_b.id,
        "fee_structure": proposed.fee_structure_id,
        **keys,
    }


def _story_applicant(
    organization_id: uuid.UUID,
    officer: uuid.UUID,
    programme: Programme,
    intake: Intake,
    n: int,
    full_name: str,
    guardian: str,
    born: date,
    percent: Decimal,
) -> tuple[Application, uuid.UUID]:
    """L54(d): an eligible application with verified documents and no stored files, and the
    applicant's account (call 6b, with the demo password or an unusable one, L65)."""
    first, last = full_name.lower().split()
    email = f"{first}.{last}@{EMAIL_DOMAIN}"
    user_id = account_services.create_user_for(
        officer,
        email=email,
        full_name=full_name,
        roles=[services.APPLICANT_ROLE],
        password=settings.DEMO_PASSWORD,
    )
    now = timezone.now()
    application = Application.objects.create(
        organization_id=organization_id,
        application_no=domain.application_number(APPLICATION_YEAR, n),
        programme=programme,
        intake=intake,
        full_name=full_name,
        date_of_birth=born,
        mobile=f"9800000{n:03d}",
        mobile_verified_at=now,
        email=email,
        address="Indore",
        pin_code="452001",
        class_12_percent=percent,
        guardian_name=guardian,
        guardian_relation="father",
        guardian_email=f"{guardian.lower().replace(' ', '.')}@{EMAIL_DOMAIN}",
        status=domain.ApplicationStatus.ELIGIBLE.value,
        owner_id=officer,
        applicant_user_id=user_id,
        created_by=officer,
        updated_by=officer,
    )
    for kind in CHECKLIST:
        ApplicationDocument.objects.create(
            organization_id=organization_id,
            application=application,
            kind=kind,
            status=domain.DocumentStatus.VERIFIED.value,
            stored_file_id=None,
            decided_by=officer,
            decided_at=now,
            created_by=officer,
            updated_by=officer,
        )
    return application, user_id


def create_enrolled_student(
    *,
    officer: uuid.UUID,
    programme: Programme,
    intake: Intake,
    section: Section,
    applicant_user_id: uuid.UUID,
    application_year: int,
    application_sequence: int,
    student_sequence: int,
    full_name: str,
    date_of_birth: date,
    mobile: str,
    email: str,
    class_12_percent: Decimal,
    guardian_name: str,
    guardian_email: str,
    guardian_mobile: str,
) -> tuple[uuid.UUID, uuid.UUID]:
    """Trial data (`manage.py seed_trial`, not the §13 story): an enrolled application and its
    student record, written directly as the background students are (L54(c)); the caller
    makes the applicant account first and switches it to the student role after (call 6d).
    Returns (application id, student id)."""
    organization_id = current_org_id()
    if organization_id is None:
        raise RuntimeError("The seed runs inside the organisation's transaction.")
    now = timezone.now()
    application = Application.objects.create(
        organization_id=organization_id,
        application_no=domain.application_number(application_year, application_sequence),
        programme=programme,
        intake=intake,
        full_name=full_name,
        date_of_birth=date_of_birth,
        mobile=mobile,
        mobile_verified_at=now,
        email=email,
        address="Indore",
        pin_code="452001",
        class_12_percent=class_12_percent,
        guardian_name=guardian_name,
        guardian_relation="father",
        guardian_email=guardian_email,
        guardian_mobile=guardian_mobile,
        status=domain.ApplicationStatus.ENROLLED.value,
        owner_id=officer,
        recommended_by=officer,
        applicant_user_id=applicant_user_id,
        created_by=officer,
        updated_by=officer,
    )
    student = Student.objects.create(
        organization_id=organization_id,
        application=application,
        student_no=domain.student_number(intake.year, student_sequence),
        section=section,
        enrolled_at=now,
        created_by=officer,
        updated_by=officer,
    )
    return application.id, student.id
