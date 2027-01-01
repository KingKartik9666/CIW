"""ParentConnect part of the reference scenario (docs/02 §13, decision note 003).

Imported only by campus.config's seed_demo (import contract 10), inside the demo
organisation's transaction, after the story clock has started. It writes the approved notice
templates (lock L57(d), D-36), the comms settings rows (TR-ARC-09, lock L57(e), (h)),
proposed by the system user and approved by the registrar (lock L54(a)), and Section B's 33
background guardian links with their consents (docs/02 §13 "Background students").

The background rows are written directly, with no service, audit row or event (lock L54(c),
gates addendum 9 D24 Q37), naming admissions' application and student keys and the guardian
account keys of accounts' seed (L66, gates addendum 15 C1). The seed creates no account.
"""

import uuid
from datetime import date

from django.utils import timezone

from campus.accounts import selectors as accounts_selectors
from campus.comms import domain, selectors, services
from campus.comms.models import Guardian, GuardianConsent, GuardianLink, NoticeTemplate
from campus.core import clock
from campus.core.settings_rows import propose_and_approve_setting
from campus.core.tenancy import current_org_id

# D-13: the two P0 notice types, and D-36's notice to a student at 18; (subject, body).
# REQ-COM-08: least information and no amount (the text sends the reader to the portal); no
# placeholders, so nothing filled in later can add an amount. Demo text (L-09).
TEMPLATES: dict[str, tuple[str, str]] = {
    "enrolment_confirmed": (
        "Enrolment confirmed",
        "The enrolment is confirmed. Please sign in to the portal to see the details.",
    ),
    "timetable_change": (
        "Timetable change",
        "A new timetable has been published. Please sign in to the portal to see it.",
    ),
    # D-36: the in-app notice to a student who turns 18 (REQ-COM-03).
    "consent_again": (
        "Your guardian's access is paused",
        "You are now 18, so you decide what your guardian may see. "
        "Please sign in to the portal to give your consent again.",
    ),
}

# TR-ARC-09: REQ-COM-06 quiet hours, REQ-COM-07 weekly cap; lock L57(e): the consent text,
# whose approved revision is the `notice_version` of a consent entry (demo text, L-09).
SETTINGS: dict[str, object] = {
    "comms.quiet_hours": {"start": "20:00", "end": "08:00"},
    "comms.weekly_cap": 3,
    "comms.consent_notice": (
        "You may choose, per topic, what the institution tells the guardian about the student. "
        "You can change this at any time."
    ),
}


def create_templates(*, approved_by: uuid.UUID) -> None:
    """The approved templates, revision 1 (REQ-COM-10, decision note 003)."""
    organization_id = current_org_id()
    if organization_id is None:
        raise RuntimeError("Templates are created inside the organisation's transaction.")
    for notice_type, (subject, body) in TEMPLATES.items():
        NoticeTemplate.objects.create(
            organization_id=organization_id,
            notice_type=notice_type,
            revision=1,
            subject=subject,
            body=body,
            approved_at=timezone.now(),
            approved_by=approved_by,
            created_by=approved_by,
            updated_by=approved_by,
        )


# docs/02 §13 "Background students": Section B's students 0001-0033 by student number. Which
# students fall in which group is a fixed choice (decision note 003 point 6; inference).
BACKGROUND_STUDENTS = range(1, 34)
CONSENTED = range(1, 29)  # 28 verified links with a granted "timetable" consent
VERIFIED = range(1, 32)  # those 28 and 3 verified links without consent; 0032-0033 unverified
APPLICATION_OF_STUDENT = 100  # student <ssss> was application <ssss + 100> (admissions' seed)


def seed(ids: dict[str, uuid.UUID]) -> dict[str, uuid.UUID]:
    """Needs ids["organization"], ids["registrar"], ids["admissions_officer"] (accounts'
    seed), "background_application_<nnnn>" and "background_student_<ssss>" (admissions'
    seed; nnnn = ssss + 100) and "background_guardian_user_<nnnn>" (accounts' seed, L66) for
    the 33 background students. Returns no new keys."""
    registrar_id = ids["registrar"]
    registrar_roles = accounts_selectors.user_roles(registrar_id) or frozenset()
    create_templates(approved_by=registrar_id)
    for key, value in SETTINGS.items():
        propose_and_approve_setting(
            organization_id=ids["organization"],
            key=key,
            value=value,
            source="docs/02 §13, REQ-COM-02, REQ-COM-06, REQ-COM-07 (demo text, L-09)",
            registrar_id=registrar_id,
            registrar_roles=registrar_roles,
        )
    create_background_links(ids)
    return {}


def create_background_links(ids: dict[str, uuid.UUID]) -> None:
    """docs/02 §13: one link per background student, with both the application and the
    student ID (L54(c)) and the guardian named on the application (call 11). The verified
    ones are verified by the admissions officer with the guardian's email (REQ-COM-01, D-14).
    A consent is given by the guardian if the student is under 18 on the business date, else
    by the student (REQ-COM-03); its `seq` comes from the database (decision note 003). No
    link is paused: the hourly job pauses the adult ones on its first run (gates addendum 15
    C7, L41)."""
    organization_id = ids["organization"]
    officer = ids["admissions_officer"]
    today = clock.today(selectors.organization_time_zone(organization_id))
    notice_version = services.consent_notice_version()  # the settings are written above
    for number in BACKGROUND_STUDENTS:
        application_key = f"{number + APPLICATION_OF_STUDENT:04d}"
        application_id = ids[f"background_application_{application_key}"]
        facts = selectors.application_facts(application_id)  # call 11
        if facts is None or facts.guardian is None:
            raise ValueError(f"Background application {application_key} names no guardian.")
        declared = facts.guardian
        now = timezone.now()  # row timestamps are real time (decision note 003)
        verified = number in VERIFIED
        guardian = Guardian.objects.create(
            organization_id=organization_id,
            full_name=declared.full_name,
            email=declared.email,
            mobile=declared.mobile,
            user_id=ids[f"background_guardian_user_{application_key}"],
            created_by=officer,
            updated_by=officer,
        )
        link = GuardianLink.objects.create(
            organization_id=organization_id,
            guardian=guardian,
            application_id=application_id,
            student_id=ids[f"background_student_{number:04d}"],
            relation=declared.relation,
            verified_email=declared.email if verified else "",
            verified_at=now if verified else None,
            verified_by=officer if verified else None,
            created_by=officer,
            updated_by=officer,
        )
        if number in CONSENTED:
            adult = domain.age_on(facts.date_of_birth, today) >= domain.ADULT_AGE
            GuardianConsent.objects.create(
                organization_id=organization_id,
                link=link,
                topic="timetable",
                granted=True,
                given_by="student" if adult else "guardian",
                notice_version=notice_version,
                recorded_at=now,
                created_by=officer,
                updated_by=officer,
            )


def create_trial_link(
    *,
    officer: uuid.UUID,
    application_id: uuid.UUID,
    student_id: uuid.UUID,
    date_of_birth: date,
    guardian_user_id: uuid.UUID,
    full_name: str,
    email: str,
    mobile: str,
    relation: str,
    verified: bool,
    consented: bool,
) -> None:
    """Trial data (`manage.py seed_trial`, not the §13 story): one guardian, one link and, if
    `consented`, a granted "timetable" consent, written directly as the background links are
    (L54(c)). A consent is given by the guardian if the student is under 18 on the business
    date, else by the student (REQ-COM-03). The comms settings must already be approved."""
    organization_id = current_org_id()
    if organization_id is None:
        raise RuntimeError("The seed runs inside the organisation's transaction.")
    now = timezone.now()
    guardian = Guardian.objects.create(
        organization_id=organization_id,
        full_name=full_name,
        email=email,
        mobile=mobile,
        user_id=guardian_user_id,
        created_by=officer,
        updated_by=officer,
    )
    link = GuardianLink.objects.create(
        organization_id=organization_id,
        guardian=guardian,
        application_id=application_id,
        student_id=student_id,
        relation=relation,
        verified_email=email if verified else "",
        verified_at=now if verified else None,
        verified_by=officer if verified else None,
        created_by=officer,
        updated_by=officer,
    )
    if consented:
        today = clock.today(selectors.organization_time_zone(organization_id))
        adult = domain.age_on(date_of_birth, today) >= domain.ADULT_AGE
        GuardianConsent.objects.create(
            organization_id=organization_id,
            link=link,
            topic="timetable",
            granted=True,
            given_by="student" if adult else "guardian",
            notice_version=services.consent_notice_version(),
            recorded_at=now,
            created_by=officer,
            updated_by=officer,
        )
