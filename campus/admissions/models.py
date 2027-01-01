"""Admissions tables (docs/03 §3.2, row admissions; TR-DAT-01).

Every table inherits core's BaseModel (id, organisation, version, who and when) and gets
row-level security in its migration (TR-DAT-07). Foreign keys stay inside this app and
point with PROTECT (decision note 004); a user, a stored file or any other app's record is
a plain UUID column that the owning app checks.

Nothing is deleted: lifecycles end by status (REQ-GEN-06), so the application role has no
DELETE right on these tables (migration 0001).
"""

from django.contrib.postgres.fields import ArrayField
from django.db import models
from django.db.models import Q
from django.utils import timezone

from campus.admissions.domain import MET, NOT_APPLICABLE, NOT_MET, ApplicationStatus, DocumentStatus
from campus.core.models import BaseModel

APPLICATION_STATUS_CHOICES = [(status.value, status.value) for status in ApplicationStatus]
DOCUMENT_STATUS_CHOICES = [(status.value, status.value) for status in DocumentStatus]


class Programme(BaseModel):
    """A programme with its document checklist (REQ-ADM-05, REQ-GEN-11)."""

    code = models.CharField(max_length=20)  # e.g. DCA
    name = models.CharField(max_length=200)
    # REQ-ADM-05: the document kinds every application of this programme needs, in order.
    document_checklist = ArrayField(models.CharField(max_length=40), default=list)
    # D-53: an optional label; not a foreign key and grants no access. R59 stores a blank
    # label as NULL (the same as R32 for users), hence null on a text column.
    department = models.CharField(max_length=100, null=True, blank=True)  # noqa: DJ001

    class Meta:
        db_table = "programme"
        constraints = [
            models.UniqueConstraint(fields=["organization", "code"], name="programme_code_unique"),
        ]

    def __str__(self) -> str:
        return self.code


class Intake(BaseModel):
    """One intake of a programme (REQ-GEN-11); docs/02 §4.1: applications need an open one."""

    programme = models.ForeignKey(Programme, on_delete=models.PROTECT, related_name="intakes")
    label = models.CharField(max_length=40)  # e.g. January 2027
    year = models.PositiveSmallIntegerField()  # TR-DAT-04: STU-27-... for the 2027 intake
    is_open = models.BooleanField(default=True)

    class Meta:
        db_table = "intake"
        constraints = [
            models.UniqueConstraint(
                fields=["organization", "programme", "label"], name="intake_label_unique"
            ),
        ]

    def __str__(self) -> str:
        return f"{self.programme} {self.label}"


class Section(BaseModel):
    """A section of an intake with its capacity (REQ-GEN-11, REQ-ADM-13).

    The offer locks this row (TR-CON-01). Its size comes from enrolment (Student rows).
    """

    intake = models.ForeignKey(Intake, on_delete=models.PROTECT, related_name="sections")
    name = models.CharField(max_length=40)  # e.g. Section B
    capacity = models.PositiveIntegerField()

    class Meta:
        db_table = "section"
        constraints = [
            models.UniqueConstraint(
                fields=["organization", "intake", "name"], name="section_name_unique"
            ),
            models.CheckConstraint(condition=Q(capacity__gt=0), name="section_capacity_positive"),
        ]

    def __str__(self) -> str:
        return self.name


class EnquirySource(models.TextChoices):
    """REQ-ADM-01: an enquiry comes from a form, a phone call or a walk-in."""

    FORM = "form", "Form"
    PHONE = "phone", "Phone call"
    WALK_IN = "walk_in", "Walk-in"


class Enquiry(BaseModel):
    """REQ-ADM-01, REQ-ADM-02."""

    source = models.CharField(max_length=16, choices=EnquirySource.choices)
    full_name = models.CharField(max_length=120)
    mobile = models.CharField(max_length=20)
    date_of_birth = models.DateField(null=True, blank=True)
    owner_id = models.UUIDField(db_index=True)  # REQ-ADM-02: an admissions officer
    next_contact_date = models.DateField(null=True, blank=True)  # REQ-ADM-02

    class Meta:
        db_table = "enquiry"
        constraints = [
            models.CheckConstraint(
                condition=Q(source__in=EnquirySource.values), name="enquiry_source_valid"
            ),
        ]


class Application(BaseModel):
    """A request to join (REQ-GEN-01); fields of docs/02 §4.1; status path REQ-ADM-11."""

    application_no = models.CharField(max_length=20)  # TR-DAT-04, e.g. APP-2026-0187
    enquiry = models.ForeignKey(
        Enquiry, on_delete=models.PROTECT, null=True, blank=True, related_name="applications"
    )
    programme = models.ForeignKey(Programme, on_delete=models.PROTECT, related_name="+")
    intake = models.ForeignKey(Intake, on_delete=models.PROTECT, related_name="+")
    full_name = models.CharField(max_length=120)
    date_of_birth = models.DateField()
    mobile = models.CharField(max_length=20)
    email = models.CharField(max_length=320)  # docs/02 §4.1: the applicant's sign-in name
    address = models.TextField()
    pin_code = models.CharField(max_length=6)
    class_12_percent = models.DecimalField(max_digits=5, decimal_places=2)
    # docs/02 §4.1 guardian row (D-01): blank when no guardian is declared.
    guardian_name = models.CharField(max_length=120, blank=True)
    guardian_relation = models.CharField(max_length=40, blank=True)
    guardian_email = models.CharField(max_length=320, blank=True)
    guardian_mobile = models.CharField(max_length=20, blank=True)
    status = models.CharField(
        max_length=16, choices=APPLICATION_STATUS_CHOICES, default=ApplicationStatus.DRAFT.value
    )
    # Lock L52(i): when the current status was set (real time), for waiting_days.
    status_changed_at = models.DateTimeField(default=timezone.now)
    owner_id = models.UUIDField()  # the responsible admissions officer
    # REQ-GEN-03: the applicant's account, made by the officer with the application. Empty
    # only for the seeded background rows, which have no account (decision note 003).
    applicant_user_id = models.UUIDField(null=True, blank=True, db_index=True)
    # REQ-ADM-12, D-07: who recommended the offer (the registrar who approves must differ).
    recommended_by = models.UUIDField(null=True, blank=True)
    recommended_at = models.DateTimeField(null=True, blank=True)
    rejection_reason = models.TextField(blank=True)  # D-09: shown to the applicant
    query_note = models.TextField(blank=True)  # D-09: the registrar's query
    # D-09, REQ-ADM-14: set by the registrar after NO_SEAT; the waiting list, not a status.
    waitlisted_at = models.DateTimeField(null=True, blank=True)
    # docs/02 §4.1 mobile row, L52(f): when the officer entered the one-time code (L-02).
    mobile_verified_at = models.DateTimeField(null=True, blank=True)
    # REQ-ADM-10: the officer's reason for confirming not_eligible; the applicant sees it.
    not_eligible_reason = models.TextField(blank=True)
    # REQ-ADM-22, D-47: when an officer last recorded a reminder (real time, R22); the note
    # is in the audit row only.
    last_reminder_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        db_table = "application"
        constraints = [
            # docs/03 §3.2, REQ-ADM-01: an exact repeat is refused with POSSIBLE_DUPLICATE.
            models.UniqueConstraint(
                fields=["organization", "programme", "intake", "mobile", "date_of_birth"],
                name="application_unique_key",
            ),
            models.UniqueConstraint(
                fields=["organization", "application_no"], name="application_no_unique"
            ),
            models.CheckConstraint(
                condition=Q(status__in=[status.value for status in ApplicationStatus]),
                name="application_status_valid",
            ),
        ]
        indexes = [
            models.Index(
                fields=["organization", "status", "owner_id"], name="application_status_owner"
            ),
        ]

    def __str__(self) -> str:
        return self.application_no


class ApplicationDocument(BaseModel):
    """One uploaded file for one checklist kind (REQ-ADM-05, REQ-ADM-06).

    A new upload of the same kind adds a row and marks the earlier one as no longer current,
    so a replaced file keeps its history (REQ-ADM-05).
    """

    application = models.ForeignKey(Application, on_delete=models.PROTECT, related_name="documents")
    kind = models.CharField(max_length=40)
    status = models.CharField(max_length=16, choices=DOCUMENT_STATUS_CHOICES)
    # core stored_file (TR-SEC-06); empty only for seeded documents (L54(d)).
    stored_file_id = models.UUIDField(null=True, blank=True)
    is_current = models.BooleanField(default=True)
    return_reason = models.TextField(blank=True)  # REQ-ADM-06: shown to the applicant
    decided_by = models.UUIDField(null=True, blank=True)
    decided_at = models.DateTimeField(null=True, blank=True)
    # Lock L52(e), REQ-ADM-07: the typed values the officer confirmed when verifying, from
    # the reader's suggestion or typed by hand; blank until then.
    name_on_document = models.CharField(max_length=120, blank=True, default="")  # REQ-ADM-18
    class_12_percent = models.DecimalField(max_digits=5, decimal_places=2, null=True, blank=True)
    identity_last_four = models.CharField(max_length=4, blank=True, default="")  # REQ-ADM-19
    # REQ-ADM-05, D-48: typed by the officer when verifying; no rule reads it.
    issue_date = models.DateField(null=True, blank=True)

    class Meta:
        db_table = "application_document"
        constraints = [
            # docs/03 §3.2: one current row per (application, kind).
            models.UniqueConstraint(
                fields=["application", "kind"],
                condition=Q(is_current=True),
                name="application_document_one_current_per_kind",
            ),
            # docs/03 §3.2: a return needs a reason.
            models.CheckConstraint(
                condition=~Q(status=DocumentStatus.RETURNED.value) | ~Q(return_reason=""),
                name="application_document_return_has_reason",
            ),
            models.CheckConstraint(
                condition=Q(status__in=[status.value for status in DocumentStatus]),
                name="application_document_status_valid",
            ),
            # REQ-ADM-19: never more than the last four digits of an identity number.
            models.CheckConstraint(
                condition=Q(identity_last_four="") | Q(identity_last_four__regex=r"^[0-9]{4}$"),
                name="application_document_identity_last_four_only",
            ),
        ]


class EligibilityResult(BaseModel):
    """REQ-ADM-08: one rule with its value and result, and the settings row it came from
    (REQ-ADM-09)."""

    application = models.ForeignKey(
        Application, on_delete=models.PROTECT, related_name="eligibility_results"
    )
    rule = models.CharField(max_length=40)
    value = models.CharField(max_length=40)
    result = models.CharField(max_length=16)
    setting_key = models.CharField(max_length=100)
    setting_revision = models.PositiveIntegerField()

    class Meta:
        db_table = "eligibility_result"
        constraints = [
            models.CheckConstraint(
                condition=Q(result__in=[MET, NOT_MET, NOT_APPLICABLE]),
                name="eligibility_result_valid",
            ),
        ]


class Offer(BaseModel):
    """REQ-ADM-14, TR-CON-01: the registrar's offer with its reply time."""

    application = models.ForeignKey(Application, on_delete=models.PROTECT, related_name="offers")
    section = models.ForeignKey(Section, on_delete=models.PROTECT, related_name="+")
    reply_by = models.DateTimeField()
    approved_by = models.UUIDField()

    class Meta:
        db_table = "offer"


class HoldEnd(models.TextChoices):
    """Why a seat hold ended (REQ-ADM-16, REQ-ADM-13)."""

    EXPIRED = "expired", "Reply time passed"
    WITHDRAWN = "withdrawn", "Application withdrawn"
    ENROLLED = "enrolled", "Student enrolled"  # L52(g): the hold ends at enrolment


class SeatHold(BaseModel):
    """REQ-ADM-13, REQ-ADM-14, REQ-ADM-16: a seat kept for an offer until its reply time.

    Active while `ended_at` is empty and the business time is before `expires_at` (D-19:
    free seats count the hold as ended at the reply time, even before the job records it).
    """

    application = models.ForeignKey(
        Application, on_delete=models.PROTECT, related_name="seat_holds"
    )
    section = models.ForeignKey(Section, on_delete=models.PROTECT, related_name="seat_holds")
    offer = models.OneToOneField(Offer, on_delete=models.PROTECT, related_name="seat_hold")
    expires_at = models.DateTimeField()  # the reply time (D-10)
    ended_at = models.DateTimeField(null=True, blank=True)
    end_reason = models.CharField(max_length=16, choices=HoldEnd.choices, blank=True)

    class Meta:
        db_table = "seat_hold"
        constraints = [
            # docs/03 §3.2: one active hold per application.
            models.UniqueConstraint(
                fields=["application"],
                condition=Q(ended_at__isnull=True),
                name="seat_hold_one_active_per_application",
            ),
        ]
        indexes = [models.Index(fields=["section", "expires_at"], name="seat_hold_section_expiry")]


class Student(BaseModel):
    """A person who has joined (REQ-GEN-01), made only from an enrolled application."""

    application = models.OneToOneField(
        Application, on_delete=models.PROTECT, related_name="student"
    )
    student_no = models.CharField(max_length=20)  # TR-DAT-04, e.g. STU-27-0034
    section = models.ForeignKey(Section, on_delete=models.PROTECT, related_name="students")
    enrolled_at = models.DateTimeField()

    class Meta:
        db_table = "student"
        constraints = [
            models.UniqueConstraint(
                fields=["organization", "student_no"], name="student_no_unique"
            ),
        ]


class NumberCounter(BaseModel):
    """The last readable number given, per kind and year (TR-DAT-04).

    Locked while the next number is taken, so two requests never get the same number. The
    seed sets it so that the story produces APP-2026-0187 and STU-27-0034 (decision note 003).
    """

    kind = models.CharField(max_length=8)  # APP or STU
    year = models.PositiveSmallIntegerField()
    last_value = models.PositiveIntegerField(default=0)

    class Meta:
        db_table = "admissions_number_counter"
        constraints = [
            models.UniqueConstraint(
                fields=["organization", "kind", "year"], name="admissions_counter_unique"
            ),
        ]
