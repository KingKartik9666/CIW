"""TimeTable's part of the docs/02 §13 reference scenario (decision note 003; wave-1 plan R8).

Imported only by config's `seed_demo` (contract 10), inside `org_transaction` of the demo
organisation. Rooms and slots go through the services (REQ-GEN-11 checks and audit rows).
Version 3 is written directly as number 3, the draft under repair, with nothing published
(decision note 003 point 3, D-12): no service creates a version with a chosen number.

Fixed values that docs/02 §13 does not give (note 003 point 6, inference): R-204 holds 60 and
R-101 holds 40, the sizes of Sections A and B; the Seminar Hall and the Auditorium are
classrooms (lock L55(m)); the term is `2027-JAN` (lock L37); the Section A meeting is in R-204.
Actor: the organisation's system user (TR-DAT-01).

Version 3's other Lab 2 meetings (gates addendum 15 F3) are Leena D'Souza's four 1-hour
Section A practicals of faculty's Programming laboratory, covered by her recorded assignment, so
they add nothing to her load (D-12). The teachers' unavailable times are written through the
service (D18, lock L55(n)), with no category; no preference is written (§13 lists none). Which
cells the practicals and the unavailable times take is an inference, the cells of the unit
fixture `section13`, with which the repair places the two groups at Tuesday 14:00 (Dr.
Kulkarni) and Wednesday 10:00 (Arjun Rao) (AC-TT-03).

Keys it needs: admissions `section_a`, `section_b`; faculty `teacher_kulkarni`, `teacher_rao`,
`teacher_dsouza`, `course_database_laboratory` (the Database laboratory, lock L54(b)),
`kulkarni_section_a_course` (the course of Dr. Kulkarni's Section A meeting, covered by
`kulkarni_section_a_assignment`, decision note 010) and `course_programming_laboratory` (F3).
Key it returns: `timetable_v3`.
"""

import uuid
from datetime import time

from campus.core.audit import record_audit
from campus.core.models import ActorType
from campus.core.tenancy import current_org_id, system_user_id
from campus.timetable import domain, services
from campus.timetable.models import Meeting, Slot, TimetableVersion, VersionStatus

TERM = "2027-JAN"  # lock L37

# docs/02 §13 rooms: (name, type, capacity, equipment).
ROOMS = [
    ("Lab 2", "laboratory", 30, "computers"),
    ("R-204", "classroom", 60, ""),  # capacity: fixed value (inference)
    ("R-101", "classroom", 40, ""),  # capacity: fixed value (inference)
    ("Seminar Hall", "classroom", 120, ""),  # lock L55(m)
    ("Auditorium", "classroom", 200, ""),  # lock L55(m)
]

# docs/02 §13: Monday to Friday, six one-hour slots, a break from 12:00 to 14:00.
STARTS = [time(9), time(10), time(11), time(14), time(15), time(16)]
TUESDAY = 1
TEN_O_CLOCK = 1  # the period of the 10:00 slot
MONDAY, WEDNESDAY, THURSDAY, FRIDAY = 0, 2, 3, 4

# F3 (inference, the unit fixture `section13`): Leena D'Souza's practicals in Lab 2, as
# (day, period): Tuesday 16:00, Wednesday 09:00, 15:00 and 16:00.
PRACTICALS = [(TUESDAY, 5), (WEDNESDAY, 0), (WEDNESDAY, 4), (WEDNESDAY, 5)]
# D18 (inference, the unit fixture `section13`): both teachers teach elsewhere all of Monday,
# Thursday and Friday; Dr. Kulkarni is also away Wednesday 10:00-12:00, Arjun Rao Tuesday
# 10:00-12:00.
WHOLE_DAYS = [(day, period) for day in (MONDAY, THURSDAY, FRIDAY) for period in range(6)]
UNAVAILABLE = {
    "teacher_kulkarni": [*WHOLE_DAYS, (WEDNESDAY, 1), (WEDNESDAY, 2)],
    "teacher_rao": [*WHOLE_DAYS, (TUESDAY, 1), (TUESDAY, 2)],
}


def seed(ids: dict[str, uuid.UUID]) -> dict[str, uuid.UUID]:
    organization_id = current_org_id()
    if organization_id is None:
        raise RuntimeError("Run the seed inside org_transaction (decision note 003).")
    user_id = system_user_id(organization_id)

    rooms = {}
    for name, room_type, capacity, equipment in ROOMS:
        room = services.create_room(
            organization_id=organization_id,
            user_id=user_id,
            name=name,
            room_type=room_type,
            capacity=capacity,
            equipment=equipment,
        )
        rooms[name] = room.id
    for day in range(5):
        for period, start in enumerate(STARTS):
            services.create_slot(
                organization_id=organization_id,
                user_id=user_id,
                day=day,
                period=period,
                starts_at=start,
                ends_at=time(start.hour + 1),
            )

    version3 = TimetableVersion.objects.create(
        organization_id=organization_id,
        term=TERM,
        number=3,
        status=VersionStatus.DRAFT,
        created_by=user_id,
        updated_by=user_id,
    )
    record_audit(
        organization_id=organization_id,
        actor_type=ActorType.JOB,
        actor_id=user_id,
        action="timetable_version_created",
        object_type="timetable_version",
        object_id=version3.id,
        changes={"term": [None, TERM], "number": [None, 3], "status": [None, version3.status]},
    )
    tuesday_ten = Slot.objects.get(day=TUESDAY, period=TEN_O_CLOCK)
    common = {
        "organization_id": organization_id,
        "timetable": version3,
        "slot": tuesday_ten,
        "teacher_id": ids["teacher_kulkarni"],
        "created_by": user_id,
        "updated_by": user_id,
    }
    # AC-TT-02: Section B's Database laboratory, whole section, Tuesday 10:00-12:00, Lab 2.
    Meeting.objects.create(
        **common,
        hours=2,
        room_id=rooms["Lab 2"],
        section_id=ids["section_b"],
        lab_group=domain.WHOLE_SECTION,
        course_id=ids["course_database_laboratory"],
    )
    # AC-TT-02: Dr. Kulkarni also teaches Section A at Tuesday 10:00 (room: fixed value).
    Meeting.objects.create(
        **common,
        hours=1,
        room_id=rooms["R-204"],
        section_id=ids["section_a"],
        lab_group=domain.WHOLE_SECTION,
        course_id=ids["kulkarni_section_a_course"],
    )
    # F3: Leena D'Souza's Section A practicals, 1 hour each in Lab 2.
    for day, period in PRACTICALS:
        Meeting.objects.create(
            **{
                **common,
                "slot": Slot.objects.get(day=day, period=period),
                "teacher_id": ids["teacher_dsouza"],
            },
            hours=1,
            room_id=rooms["Lab 2"],
            section_id=ids["section_a"],
            lab_group=domain.WHOLE_SECTION,
            course_id=ids["course_programming_laboratory"],
        )
    # D18, lock L55(n): the teachers' unavailable times, without a category.
    for teacher_key, cells in UNAVAILABLE.items():
        for day, period in cells:
            services.add_unavailable_time(
                organization_id=organization_id,
                user_id=user_id,
                teacher_id=ids[teacher_key],
                slot_id=Slot.objects.get(day=day, period=period).id,
            )
    return {"timetable_v3": version3.id}
