"""Faculty's part of the docs/02 §13 reference scenario (decision note 003).

Imported only by config's seed_demo (contract 10), which calls `seed(ids)` inside the demo
organisation's transaction. It uses faculty's own services, so constraints, row-level
security and audit rows all apply. Master data is written by the organisation's system user;
the teaching-limit setting is proposed by the system user and approved by the seeded
registrar through core's approvals (REQ-GEN-04: policies; TR-ARC-09; lock L54(a)).

`ids` must hold the user IDs accounts' seed made (lock L54(b)): "registrar",
"head_of_department", "teacher_user_kulkarni", "teacher_user_rao" and "teacher_user_dsouza";
and admissions' sections "section_a" and "section_b", which faculty checks through admissions
(call 7, gates addendum 15 F1).
"""

import uuid

from campus.accounts import selectors as accounts
from campus.core.settings_rows import propose_and_approve_setting
from campus.core.tenancy import current_org_id, system_user_id
from campus.faculty import services
from campus.faculty.selectors import WEEKLY_LIMIT_SETTING

# Lock L37: the term of the January 2027 intake.
TERM = "2027-JAN"
# docs/02 §13 leaves the department unnamed; this name is a fixed constant of the seed.
DEPARTMENT_NAME = "Department of Computer Applications"
# docs/02 §13: the teaching limit is 18 hours a week.
WEEKLY_LIMIT_HOURS = 18
LIMIT_SOURCE = "docs/02 §13 reference scenario: teaching limit 18 hours a week"
# docs/02 §13 and AC-FAC-04: the Database laboratory is 2 hours a week in a laboratory, taught
# in one 2-hour meeting (version 3 holds it on Tuesday 10:00-12:00).
DATABASE_LABORATORY = "Database laboratory"
# Lock L55(l), decision note 010: Dr. Kulkarni's 1-hour Section A meeting. docs/02 §13 does not
# name its course; this name is a fixed constant of the seed (note 003 point 6).
SECTION_A_COURSE = "Computer fundamentals"
# Gates addendum 15 F3: the course of Leena D'Souza's four 1-hour practicals in Lab 2 (docs/02
# §13 version 3, "other meetings in Lab 2"). Its name, hours and room type are fixed constants
# of the seed (note 003 point 6).
PROGRAMMING_LABORATORY = "Programming laboratory"
# docs/02 §13 loads 16, 14 and 10 (section 7.1: assignments plus other duties). How each total
# splits is the seed's choice: Dr. Kulkarni's 1-hour Section A assignment plus 15, and Leena
# D'Souza's 4-hour Programming laboratory assignment plus 6 (F3).
TEACHERS = (
    ("teacher_kulkarni", "teacher_user_kulkarni", "Dr. Neha Kulkarni", 15),
    ("teacher_rao", "teacher_user_rao", "Arjun Rao", 14),
    ("teacher_dsouza", "teacher_user_dsouza", "Leena D'Souza", 6),
)


def seed(ids: dict[str, uuid.UUID]) -> dict[str, uuid.UUID]:
    """Create the department, the three courses, the three teachers, the qualifications, the
    approved teaching limit, the course requirements of TERM and the two teaching assignments;
    return the keys higher modules need."""
    organization_id = current_org_id()
    if organization_id is None:
        raise RuntimeError("seed() runs inside the demo organisation's transaction.")
    actor_id = system_user_id(organization_id)

    # (a) Master data.
    department_id = services.create_department(
        organization_id=organization_id,
        name=DEPARTMENT_NAME,
        head_user_id=ids["head_of_department"],
        actor_id=actor_id,
    )
    laboratory_id = services.create_course(
        organization_id=organization_id,
        department_id=department_id,
        name=DATABASE_LABORATORY,
        hours_per_week=2,
        consecutive_hours=2,
        room_type="laboratory",
        actor_id=actor_id,
    )
    section_a_course_id = services.create_course(
        organization_id=organization_id,
        department_id=department_id,
        name=SECTION_A_COURSE,
        hours_per_week=1,
        consecutive_hours=1,
        room_type="classroom",
        actor_id=actor_id,
    )
    programming_id = services.create_course(
        organization_id=organization_id,
        department_id=department_id,
        name=PROGRAMMING_LABORATORY,
        hours_per_week=4,
        consecutive_hours=1,
        room_type="laboratory",
        actor_id=actor_id,
    )
    teachers = {}
    for key, user_key, name, other_duties in TEACHERS:
        teachers[key] = services.create_teacher(
            organization_id=organization_id,
            department_id=department_id,
            user_id=ids[user_key],
            name=name,
            other_duties=other_duties,
            actor_id=actor_id,
        )

    # (a, b) Lock L56(j): each qualification is added waiting, then approved by the head.
    qualifications = (
        ("teacher_kulkarni", laboratory_id),  # docs/02 §13
        ("teacher_rao", laboratory_id),  # docs/02 §13
        # Inference (F2): her Section A assignment below needs it (REQ-FAC-05).
        ("teacher_kulkarni", section_a_course_id),
        ("teacher_dsouza", programming_id),  # F3
    )
    for key, course_id in qualifications:
        qualification_id = services.add_qualification(
            organization_id=organization_id,
            teacher_id=teachers[key],
            course_id=course_id,
            actor_id=actor_id,
        )
        services.approve_qualification(
            qualification_id=qualification_id, actor_id=ids["head_of_department"]
        )

    # (c) The approved limit, before any assignment: record_assignment reads it.
    propose_and_approve_setting(
        organization_id=organization_id,
        key=WEEKLY_LIMIT_SETTING,
        value=WEEKLY_LIMIT_HOURS,
        source=LIMIT_SOURCE,
        registrar_id=ids["registrar"],
        registrar_roles=accounts.user_roles(ids["registrar"]) or frozenset(),
    )

    # (d) What the term must teach (note 001), on admissions' sections.
    requirements = (
        (section_a_course_id, "section_a"),
        # Inference (F2): EC-03, D-12 and AC-FAC-04 need it on the seeded data.
        (laboratory_id, "section_b"),
        (programming_id, "section_a"),  # F3
    )
    for course_id, section_key in requirements:
        services.create_course_requirement(
            organization_id=organization_id,
            term=TERM,
            course_id=course_id,
            section_id=ids[section_key],
            actor_id=actor_id,
        )

    # (e) The head records the two whole-section assignments (lock L56(a), "*" lock L36); the
    # hours come from the course. Each emits allocation_approved in this transaction.
    def record(teacher_key: str, course_id: uuid.UUID) -> uuid.UUID:
        return services.record_assignment(
            organization_id=organization_id,
            actor_id=ids["head_of_department"],
            term=TERM,
            course_id=course_id,
            section_id=ids["section_a"],
            group_label="*",
            teacher_id=teachers[teacher_key],
        ).id

    kulkarni_assignment_id = record("teacher_kulkarni", section_a_course_id)  # L55(l)
    record("teacher_dsouza", programming_id)  # F3

    # (f) The keys higher modules need (L54(b)); none is already in `ids`.
    return {
        "department": department_id,
        "course_database_laboratory": laboratory_id,
        "kulkarni_section_a_course": section_a_course_id,
        "course_programming_laboratory": programming_id,
        **teachers,
        "kulkarni_section_a_assignment": kulkarni_assignment_id,
    }
