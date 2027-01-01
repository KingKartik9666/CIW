"""Faculty tables (docs/03 §3.2, row faculty).

Every table inherits BaseModel (TR-DAT-01) and gets row-level security in its migration
(TR-DAT-07). Foreign keys stay inside faculty, with PROTECT; a user of accounts is a plain
UUID column (decision note 004). Nothing is deleted: the admin pages turn deletion off.
"""

from django.db import models

from campus.core.models import BaseModel
from campus.faculty.domain import OTHER_DUTIES_MAX, OTHER_DUTIES_MIN


class Department(BaseModel):
    """docs/03 §3.2: the head is a plain user ID (decision note 004). REQ-FAC-08 scopes a head
    of department to the departments whose `head_user_id` is theirs."""

    name = models.CharField(max_length=200)
    head_user_id = models.UUIDField(db_index=True)

    class Meta:
        db_table = "faculty_department"
        constraints = [
            # Lock L77: the teachers CSV names a department by its name.
            models.UniqueConstraint(
                fields=["organization", "name"], name="faculty_department_name_unique"
            ),
        ]

    def __str__(self) -> str:
        return self.name


class Course(BaseModel):
    """REQ-GEN-11: a course with its weekly hours (above 0) and room type. docs/03 §3.2: a
    faculty table that timetable reads through faculty's selectors (decision note 001)."""

    department = models.ForeignKey(Department, on_delete=models.PROTECT, related_name="+")
    name = models.CharField(max_length=200)
    hours_per_week = models.PositiveSmallIntegerField()
    # REQ-TT-01, lock L55(j): the length of one meeting; weekly hours are a whole number of
    # meetings (domain.consecutive_hours_problems).
    consecutive_hours = models.PositiveSmallIntegerField(default=1)
    # The room type a meeting of this course needs; timetable's rooms carry the same names.
    room_type = models.CharField(max_length=50)

    class Meta:
        db_table = "faculty_course"
        constraints = [
            # REQ-GEN-11: weekly hours are above 0 (domain.course_hours_problems).
            models.CheckConstraint(
                condition=models.Q(hours_per_week__gt=0), name="faculty_course_hours_above_0"
            ),
            models.CheckConstraint(
                condition=models.Q(consecutive_hours__gt=0),
                name="faculty_course_consecutive_hours_above_0",
            ),
            # Lock L76: the name is call 8's CourseInput.key, unique in the organisation.
            models.UniqueConstraint(
                fields=["organization", "name"], name="faculty_course_name_unique"
            ),
        ]

    def __str__(self) -> str:
        return self.name


class TeacherStatus(models.TextChoices):
    """REQ-FAC-01: only an active teacher can be given an assignment."""

    ACTIVE = "active", "Active"
    INACTIVE = "inactive", "Inactive"


class Teacher(BaseModel):
    """REQ-FAC-01. `user_id` is the teacher's own account (plain UUID, note 004), used for the
    teacher's own view (REQ-FAC-10, TR-SEC-04). The weekly limit is institution policy, read
    from the settings row (TR-ARC-09, campus.faculty.selectors.weekly_limit)."""

    department = models.ForeignKey(Department, on_delete=models.PROTECT, related_name="+")
    user_id = models.UUIDField()
    name = models.CharField(max_length=200)
    other_duties = models.PositiveSmallIntegerField(default=0)
    status = models.CharField(
        max_length=16, choices=TeacherStatus.choices, default=TeacherStatus.ACTIVE
    )

    class Meta:
        db_table = "faculty_teacher"
        constraints = [
            # One teacher record per user account (selectors.teacher_for_user).
            models.UniqueConstraint(
                fields=["organization", "user_id"], name="faculty_teacher_one_per_user"
            ),
            # REQ-FAC-01: other duties 0 to 20 hours.
            models.CheckConstraint(
                condition=models.Q(
                    other_duties__gte=OTHER_DUTIES_MIN, other_duties__lte=OTHER_DUTIES_MAX
                ),
                name="faculty_teacher_other_duties_0_to_20",
            ),
            models.CheckConstraint(
                condition=models.Q(status__in=TeacherStatus.values),
                name="faculty_teacher_status_valid",
            ),
        ]

    def __str__(self) -> str:
        return self.name


class TeacherQualification(BaseModel):
    """REQ-FAC-01: a course a teacher may teach. Only a row with `approved_by` (the user ID of
    the head of department who approved it) counts (domain.qualified_courses)."""

    teacher = models.ForeignKey(Teacher, on_delete=models.PROTECT, related_name="+")
    course = models.ForeignKey(Course, on_delete=models.PROTECT, related_name="+")
    approved_by = models.UUIDField(null=True, blank=True)

    class Meta:
        db_table = "faculty_teacher_qualification"
        constraints = [
            models.UniqueConstraint(
                fields=["teacher", "course"], name="faculty_qualification_once_per_course"
            ),
        ]


class LoadExceptionStatus(models.TextChoices):
    """docs/02 §7.1 (D-29): `approved` → `expired` (REQ-FAC-04)."""

    APPROVED = "approved", "Approved"
    EXPIRED = "expired", "Expired"


class LoadException(BaseModel):
    """REQ-FAC-03, REQ-GEN-04: the head of department records an approved exception in one
    step, with a reason and an end date. It counts up to and including its end date, a
    business date in the organisation's time zone (REQ-FAC-04, domain.exception_active);
    the hourly task then sets `expired` (lock L40, L56(l))."""

    teacher = models.ForeignKey(Teacher, on_delete=models.PROTECT, related_name="+")
    reason = models.TextField()
    end_date = models.DateField()
    approved_by = models.UUIDField()
    status = models.CharField(
        max_length=16, choices=LoadExceptionStatus.choices, default=LoadExceptionStatus.APPROVED
    )

    class Meta:
        db_table = "faculty_load_exception"
        constraints = [
            # REQ-FAC-03: an exception needs a reason.
            models.CheckConstraint(
                condition=~models.Q(reason=""), name="faculty_load_exception_reason_required"
            ),
            models.CheckConstraint(
                condition=models.Q(status__in=LoadExceptionStatus.values),
                name="faculty_load_exception_status_valid",
            ),
        ]


class CourseRequirement(BaseModel):
    """docs/03 §3.2, note 001: what must be taught in a term, a course for a section. The head
    names its groups when asking for a proposal (lock L56(g)); a teaching assignment must
    match a requirement. `section_id` is admissions' section (plain UUID, note 004)."""

    term = models.CharField(max_length=20)  # lock L37, e.g. "2027-JAN"
    course = models.ForeignKey(Course, on_delete=models.PROTECT, related_name="+")
    section_id = models.UUIDField()

    class Meta:
        db_table = "faculty_course_requirement"
        constraints = [
            models.UniqueConstraint(
                fields=["organization", "term", "course", "section_id"],
                name="faculty_course_requirement_once",
            ),
        ]


class AssignmentStatus(models.TextChoices):
    """docs/02 §7.1 (D-29): `recorded` → `ended`; recording is the approval."""

    RECORDED = "recorded", "Recorded"
    ENDED = "ended", "Ended"


class TeachingAssignment(BaseModel):
    """REQ-FAC-03, REQ-FAC-05, REQ-FAC-07, TR-CON-05: a teacher for one course group in a
    term. The key (term, course, section_id, group_label) is shared with timetable's
    meetings, and "*" is the whole section (lock L36). `hours` are the course's weekly hours
    when it was recorded; only recorded assignments count in the load (docs/02 §7.1, D-12)."""

    term = models.CharField(max_length=20)
    course = models.ForeignKey(Course, on_delete=models.PROTECT, related_name="+")
    section_id = models.UUIDField()
    group_label = models.CharField(max_length=20)
    teacher = models.ForeignKey(Teacher, on_delete=models.PROTECT, related_name="+")
    hours = models.PositiveSmallIntegerField()
    status = models.CharField(
        max_length=16, choices=AssignmentStatus.choices, default=AssignmentStatus.RECORDED
    )
    approved_by = models.UUIDField()  # the head of department who recorded it

    class Meta:
        db_table = "faculty_teaching_assignment"
        constraints = [
            # REQ-FAC-07: at most one main teacher per course group and term.
            models.UniqueConstraint(
                fields=["organization", "term", "course", "section_id", "group_label"],
                condition=models.Q(status="recorded"),
                name="faculty_assignment_one_main_teacher",
            ),
            models.CheckConstraint(
                condition=~models.Q(group_label=""), name="faculty_assignment_label_not_empty"
            ),
            models.CheckConstraint(
                condition=models.Q(hours__gt=0), name="faculty_assignment_hours_above_0"
            ),
            models.CheckConstraint(
                condition=models.Q(status__in=AssignmentStatus.values),
                name="faculty_assignment_status_valid",
            ),
        ]


class LoadErrorReport(BaseModel):
    """REQ-FAC-10, lock L56(h): a teacher's report of an error in their own load. Its audit
    `object_type` is `load_error_report` (lock L70)."""

    teacher = models.ForeignKey(Teacher, on_delete=models.PROTECT, related_name="+")
    term = models.CharField(max_length=20)
    note = models.TextField()

    class Meta:
        db_table = "faculty_load_error_report"
        constraints = [
            models.CheckConstraint(
                condition=~models.Q(note=""), name="faculty_load_error_report_note_required"
            ),
        ]
