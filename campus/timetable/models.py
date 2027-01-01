"""TimeTable tables (docs/03 §3.2, row `timetable`; TR-DAT-01, TR-DAT-07).

Every table inherits core's BaseModel (organisation, version, created and updated columns)
and gets row-level security in its migration. Links to other apps are plain UUID columns
(decision note 004): `section_id` (admissions), `course_id` and `teacher_id` (faculty),
`student_id` (admissions). Foreign keys stay inside this app.
"""

from django.db import models

from campus.core.models import BaseModel
from campus.timetable import domain


class Room(BaseModel):
    """A room (REQ-GEN-11): type, capacity above 0, equipment."""

    name = models.CharField(max_length=100)
    room_type = models.CharField(max_length=40)
    capacity = models.PositiveIntegerField()
    equipment = models.CharField(max_length=200, blank=True)

    class Meta:
        db_table = "timetable_room"
        ordering = ["name"]
        constraints = [
            models.CheckConstraint(
                condition=models.Q(capacity__gt=0), name="timetable_room_capacity_above_0"
            ),
            models.UniqueConstraint(fields=["organization", "name"], name="timetable_room_name"),
        ]

    def __str__(self) -> str:
        return self.name


class Slot(BaseModel):
    """A weekly time slot (REQ-GEN-11). `day` 0 is Monday; `period` 0 is the first slot of the
    day (as in campus/timetable/domain.py). The times are clock times in the organisation's
    time zone (TR-DAT-03), not moments, so they are stored as times of day."""

    day = models.PositiveSmallIntegerField()
    period = models.PositiveSmallIntegerField()
    starts_at = models.TimeField()
    ends_at = models.TimeField()

    class Meta:
        db_table = "timetable_slot"
        ordering = ["day", "period"]
        constraints = [
            models.UniqueConstraint(
                fields=["organization", "day", "period"], name="timetable_slot_day_period"
            ),
            models.CheckConstraint(condition=models.Q(day__lte=6), name="timetable_slot_day_valid"),
            models.CheckConstraint(
                condition=models.Q(ends_at__gt=models.F("starts_at")),
                name="timetable_slot_ends_after_start",
            ),
        ]

    def __str__(self) -> str:
        return f"{DAY_NAMES[self.day]} {self.starts_at:%H:%M}"


DAY_NAMES = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]


class VersionStatus(models.TextChoices):
    """REQ-TT-08: the four statuses, with the values of the domain."""

    DRAFT = domain.DRAFT, "Draft"
    SUBMITTED = domain.SUBMITTED, "Submitted"
    APPROVED = domain.APPROVED, "Approved"
    PUBLISHED = domain.PUBLISHED, "Published"


class TimetableVersion(BaseModel):
    """One timetable version of a term (REQ-TT-01, REQ-TT-08).

    `number` is the version people talk about ("version 3", AC-TT-02); `version` (BaseModel) is
    the optimistic-lock counter of TR-DAT-01. `term` is text such as `2027-JAN` (lock L37).
    `last_check_id` names the newest stored check: its `conflict` rows are the version's current
    conflicts (lock L55(o)). `registrar_note` is the registrar's note on a rejection (D-29).
    """

    term = models.CharField(max_length=40)
    number = models.PositiveIntegerField()
    status = models.CharField(
        max_length=16, choices=VersionStatus.choices, default=VersionStatus.DRAFT
    )
    published_at = models.DateTimeField(null=True, blank=True)
    last_check_id = models.UUIDField(null=True, blank=True)
    registrar_note = models.TextField(blank=True, default="")

    class Meta:
        db_table = "timetable_version"
        ordering = ["term", "number"]
        constraints = [
            models.UniqueConstraint(
                fields=["organization", "term", "number"], name="timetable_version_number"
            ),
            models.CheckConstraint(
                condition=models.Q(status__in=VersionStatus.values),
                name="timetable_version_status_valid",
            ),
            # A published version says when it was published; no other version does.
            models.CheckConstraint(
                condition=models.Q(status=VersionStatus.PUBLISHED, published_at__isnull=False)
                | (~models.Q(status=VersionStatus.PUBLISHED) & models.Q(published_at__isnull=True)),
                name="timetable_version_published_at",
            ),
        ]

    def __str__(self) -> str:
        return f"{self.term} version {self.number} ({self.status})"


class Meeting(BaseModel):
    """One meeting of a version: a group, a course and a teacher in a room, from its first slot
    for `hours` slots in a row (domain `Meeting`).

    `lab_group` is a laboratory group's name, or "*" for the whole section (domain
    WHOLE_SECTION); it is never empty, so the unique constraint below also stops two
    whole-section meetings of one section in one slot (docs/03 §3.2). Teacher and room clashes
    may stay in a draft; the checker finds them (D-21, REQ-TT-05).
    """

    timetable = models.ForeignKey(
        TimetableVersion, on_delete=models.PROTECT, related_name="meetings"
    )
    slot = models.ForeignKey(Slot, on_delete=models.PROTECT, related_name="+")
    hours = models.PositiveSmallIntegerField()
    room = models.ForeignKey(Room, on_delete=models.PROTECT, related_name="+")
    section_id = models.UUIDField()
    lab_group = models.CharField(max_length=20, default=domain.WHOLE_SECTION)
    course_id = models.UUIDField()
    teacher_id = models.UUIDField()
    locked = models.BooleanField(default=False)  # REQ-TT-01: locked meetings never move

    class Meta:
        db_table = "timetable_meeting"
        constraints = [
            # D-21, docs/03 §3.2: one meeting per section or laboratory group per slot.
            models.UniqueConstraint(
                fields=["timetable", "slot", "section_id", "lab_group"],
                name="timetable_meeting_one_per_group_and_slot",
            ),
            models.CheckConstraint(
                condition=~models.Q(lab_group=""), name="timetable_meeting_lab_group_not_empty"
            ),
            models.CheckConstraint(
                condition=models.Q(hours__gt=0), name="timetable_meeting_hours_above_0"
            ),
        ]
        indexes = [
            models.Index(fields=["organization", "section_id"], name="timetable_meeting_section"),
            models.Index(fields=["organization", "teacher_id"], name="timetable_meeting_teacher"),
        ]

    def __str__(self) -> str:
        return f"{self.timetable} {self.slot} {self.lab_group}"


class Conflict(BaseModel):
    """One hard conflict found by one run of the checker (REQ-TT-05, TR-ALG-05). Rows are only
    added (lock L55(o)): every run writes its rows under one `check_id`, at the real time of the
    run (`created_at`), and the version's `last_check_id` says which run is current."""

    timetable = models.ForeignKey(
        TimetableVersion, on_delete=models.PROTECT, related_name="conflicts"
    )
    check_id = models.UUIDField()
    code = models.CharField(max_length=40)
    meeting_ids = models.JSONField(default=list)  # the meetings involved, as text UUIDs
    details = models.JSONField(default=dict)  # the numbers to show

    class Meta:
        db_table = "timetable_conflict"
        indexes = [models.Index(fields=["timetable", "check_id"], name="timetable_conflict_check")]


class RepairProposal(BaseModel):
    """REQ-TT-07, lock L55(g): one requested repair of a draft. `result` is the new draft it
    saved (version 4 in docs/02 §13), or empty when no repair exists; `problems` then says why,
    with numbers."""

    source = models.ForeignKey(TimetableVersion, on_delete=models.PROTECT, related_name="+")
    result = models.ForeignKey(
        TimetableVersion, on_delete=models.PROTECT, null=True, blank=True, related_name="+"
    )
    allow_split = models.BooleanField(default=False)
    max_changes = models.PositiveSmallIntegerField(null=True, blank=True)
    changed = models.PositiveSmallIntegerField(default=0)
    penalty = models.PositiveIntegerField(default=0)
    problems = models.JSONField(default=list)

    class Meta:
        db_table = "timetable_repair_proposal"


class LabGroup(BaseModel):
    """A laboratory group of a section (REQ-GEN-01, REQ-TT-07), written when the registrar
    approves the version that splits the section (lock L55(b), (c))."""

    timetable = models.ForeignKey(
        TimetableVersion, on_delete=models.PROTECT, related_name="lab_groups"
    )
    section_id = models.UUIDField()
    name = models.CharField(max_length=20)
    size = models.PositiveSmallIntegerField()

    class Meta:
        db_table = "timetable_lab_group"
        constraints = [
            models.UniqueConstraint(
                fields=["timetable", "section_id", "name"], name="timetable_lab_group_name"
            ),
        ]


class LabGroupMember(BaseModel):
    """One student in one laboratory group, filled in student-number order (docs/03 §3.2)."""

    lab_group = models.ForeignKey(LabGroup, on_delete=models.PROTECT, related_name="members")
    student_id = models.UUIDField()

    class Meta:
        db_table = "timetable_lab_group_member"
        constraints = [
            models.UniqueConstraint(
                fields=["lab_group", "student_id"], name="timetable_lab_group_member_once"
            ),
        ]


class TeacherUnavailableTime(BaseModel):
    """A slot a teacher cannot teach (REQ-FAC-01, kept by TimeTable: D-26). The reason is one of
    the absence categories or none (D-35). `teacher_id` is faculty's (TR-DAT-01)."""

    teacher_id = models.UUIDField()
    slot = models.ForeignKey(Slot, on_delete=models.PROTECT, related_name="+")
    reason_category = models.CharField(max_length=20, blank=True, default="")

    class Meta:
        db_table = "timetable_teacher_unavailable_time"
        constraints = [
            models.UniqueConstraint(
                fields=["organization", "teacher_id", "slot"],
                name="timetable_unavailable_once_per_slot",
            ),
            models.CheckConstraint(
                condition=models.Q(reason_category__in=["", *domain.ABSENCE_CATEGORIES]),
                name="timetable_unavailable_reason_category",
            ),
        ]


class TeacherPreference(BaseModel):
    """A teacher's wish not to teach in a slot, with a weight of 1 to 5 (REQ-TT-01, D-23; kept
    by TimeTable: D-26)."""

    teacher_id = models.UUIDField()
    slot = models.ForeignKey(Slot, on_delete=models.PROTECT, related_name="+")
    weight = models.PositiveSmallIntegerField()

    class Meta:
        db_table = "timetable_teacher_preference"
        constraints = [
            models.UniqueConstraint(
                fields=["organization", "teacher_id", "slot"],
                name="timetable_preference_once_per_slot",
            ),
            models.CheckConstraint(
                condition=models.Q(
                    weight__gte=domain.MIN_PREFERENCE_WEIGHT,
                    weight__lte=domain.MAX_PREFERENCE_WEIGHT,
                ),
                name="timetable_preference_weight_1_to_5",
            ),
        ]
