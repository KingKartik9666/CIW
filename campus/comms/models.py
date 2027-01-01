"""ParentConnect tables (docs/03 §3.2, row `comms`): guardians, guardian links, consents,
notice templates, notices and deliveries.

Every table inherits BaseModel (TR-DAT-01) and has forced row-level security in its migration
(TR-DAT-07). The application role may SELECT, INSERT and UPDATE, never DELETE (lock L61);
consents are INSERT and SELECT only. IDs of other apps' records (the application, the
student, users) are plain UUID columns that the owning app's selector checks when they are
written (decision note 004).
"""

from django.db import models
from django.db.models.functions import Lower

from campus.comms.domain import TOPICS, link_is_verified
from campus.core.models import BaseModel

# REQ-COM-02: who gave a consent entry (domain.Giver).
GIVERS = ("guardian", "student")


class Guardian(BaseModel):
    """The guardian named on an application (docs/02 §4.1). One row per email address in the
    organisation, so a guardian of two students has one account (REQ-COM-11)."""

    full_name = models.CharField(max_length=200)
    # The current address. A link is verified only while this equals the address staff
    # verified with it (REQ-COM-01, D-14; domain.link_is_verified).
    email = models.CharField(max_length=254)
    mobile = models.CharField(max_length=20, blank=True)  # optional (docs/02 §4.1)
    # The guardian's account (REQ-GEN-03), a plain ID (decision note 004). A link names an
    # existing account (D-24, lock L57(n)), so it is never empty.
    user_id = models.UUIDField()

    class Meta:
        db_table = "guardian"
        constraints = [
            models.UniqueConstraint(
                "organization", Lower("email"), name="guardian_org_email_ignoring_case"
            ),
            models.UniqueConstraint(fields=["organization", "user_id"], name="guardian_org_user"),
            models.CheckConstraint(
                condition=~models.Q(email__regex=r"^\s*$"), name="guardian_email_not_blank"
            ),
        ]

    def __str__(self) -> str:
        # Never the name or the address: the system admin sees no guardian contacts (docs/02 §3).
        return f"Guardian {self.pk}"


class GuardianLink(BaseModel):
    """REQ-COM-01: one guardian and one applicant, and from enrolment the student the
    application becomes. It holds the application ID from the start (D-01, docs/03 §3.2).

    "Verified" is not stored as a status: the link is verified while verified_email is the
    guardian's current address (domain.link_is_verified), so changing the address makes the
    link unverified again (D-14).
    """

    guardian = models.ForeignKey(Guardian, on_delete=models.PROTECT, related_name="links")
    application_id = models.UUIDField()  # admissions' application (decision note 004)
    student_id = models.UUIDField(null=True, blank=True)  # filled in at enrolment (REQ-GEN-01)
    relation = models.CharField(max_length=50)  # docs/02 §4.1, for example "father"
    # REQ-COM-01, D-14: the address staff verified with the link ("" until then), when and by
    # whom.
    verified_email = models.CharField(max_length=254, blank=True)
    verified_at = models.DateTimeField(null=True, blank=True)  # real time (decision note 003)
    verified_by = models.UUIDField(null=True, blank=True)
    # REQ-COM-03, lock L41: when guardian access was paused because the student turned 18
    # (real time, like verified_at). The link's status is derived (REQ-COM-01, D-41).
    paused_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        db_table = "guardian_link"
        constraints = [
            # docs/03 §3.2: unique (application, guardian), inside the organisation.
            models.UniqueConstraint(
                fields=["organization", "application_id", "guardian"],
                name="guardian_link_one_per_application_and_guardian",
            ),
            # A verification records all three facts (a real address, when, by whom), or none.
            models.CheckConstraint(
                condition=models.Q(
                    verified_email="", verified_at__isnull=True, verified_by__isnull=True
                )
                | (
                    ~models.Q(verified_email__regex=r"^\s*$")
                    & models.Q(verified_at__isnull=False, verified_by__isnull=False)
                ),
                name="guardian_link_verification_complete",
            ),
        ]
        indexes = [
            models.Index(fields=["organization", "application_id"], name="guardian_link_app"),
            models.Index(fields=["organization", "student_id"], name="guardian_link_student"),
        ]

    def __str__(self) -> str:
        return f"Guardian link {self.pk}"

    @property
    def is_verified(self) -> bool:
        email = self.guardian.email
        return link_is_verified(verified_email=self.verified_email, current_email=email)


# Decision note 003: the latest consent is the one stored last. Row IDs are random UUIDs and
# two clocks can agree or move, so PostgreSQL numbers each consent from this sequence as it is
# inserted (migration 0001 creates it). The value never comes from Python.
CONSENT_SEQUENCE = "guardian_consent_seq"


class GuardianConsent(BaseModel):
    """REQ-COM-02: one consent entry. Entries are only ever added: the application role may
    INSERT and SELECT rows, never UPDATE or DELETE them (migration 0001)."""

    link = models.ForeignKey(GuardianLink, on_delete=models.PROTECT, related_name="consents")
    seq = models.BigIntegerField(
        db_default=models.Func(
            template=f"nextval('{CONSENT_SEQUENCE}')", output_field=models.BigIntegerField()
        ),
        editable=False,
    )
    topic = models.CharField(max_length=20, choices=[(topic, topic) for topic in TOPICS])
    granted = models.BooleanField()
    given_by = models.CharField(max_length=10, choices=[(giver, giver) for giver in GIVERS])
    # REQ-COM-02: what the person was told when they gave or changed the consent.
    notice_version = models.CharField(max_length=50)
    recorded_at = models.DateTimeField()  # real time (TR-ARC-06, decision note 003)

    class Meta:
        db_table = "guardian_consent"
        constraints = [
            models.CheckConstraint(
                condition=models.Q(topic__in=TOPICS), name="guardian_consent_known_topic"
            ),
            models.CheckConstraint(
                condition=models.Q(given_by__in=GIVERS), name="guardian_consent_known_giver"
            ),
            models.CheckConstraint(
                condition=~models.Q(notice_version__regex=r"^\s*$"),
                name="guardian_consent_notice_version_not_blank",
            ),
        ]
        indexes = [models.Index(fields=["link", "seq"], name="guardian_consent_link_seq")]

    def __str__(self) -> str:
        return f"Consent {self.seq}"


# REQ-COM-09: who receives a delivery (D-25, D-42): a guardian through a link, or a student
# or a teacher through their account.
RECIPIENT_KINDS = ("guardian", "student", "teacher")


class NoticeStatus(models.TextChoices):
    """REQ-COM-10 (D-29): draft -> sending -> sent; draft -> pending_approval -> approved ->
    sending -> sent; pending_approval -> rejected."""

    DRAFT = "draft"
    PENDING_APPROVAL = "pending_approval"
    APPROVED = "approved"
    REJECTED = "rejected"
    SENDING = "sending"
    SENT = "sent"


class DeliveryStatus(models.TextChoices):
    """REQ-COM-05 (D-41, lock L57(o)): queued -> sent | skipped_link | skipped_consent;
    held (with its reason) only when the weekly cap or the amount rule keeps the email back;
    a failed email is `failed` (shown as "Email delayed") and a later success sets `sent`."""

    QUEUED = "queued"
    SENT = "sent"
    SKIPPED_LINK = "skipped_link"
    SKIPPED_CONSENT = "skipped_consent"
    HELD = "held"
    FAILED = "failed"


class NoticeTemplate(BaseModel):
    """REQ-COM-10: a versioned, approved notice text. Templates are seeded approved (decision
    note 003, lock L57(d)); there is no template route in P0. `body` uses $placeholders
    (Python string.Template) and is both the in-app text and the email text, so every
    template must pass domain.email_body_has_amount (REQ-COM-08)."""

    notice_type = models.CharField(max_length=40)  # a key of domain.NOTICE_TOPICS (D-13)
    # REQ-COM-10: the template's version number (`version` is the row version, TR-DAT-01).
    revision = models.PositiveIntegerField()
    subject = models.CharField(max_length=200)
    body = models.TextField()
    approved_at = models.DateTimeField()  # real time
    approved_by = models.UUIDField()

    class Meta:
        db_table = "notice_template"
        constraints = [
            models.UniqueConstraint(
                fields=["organization", "notice_type", "revision"],
                name="notice_template_one_per_type_and_revision",
            ),
        ]

    def __str__(self) -> str:
        return f"Template {self.notice_type} r{self.revision}"


class Notice(BaseModel):
    """REQ-COM-04, REQ-COM-10: one notice, prepared as a draft (lock L57(a)) and sent with
    `/notices/{id}/send`. A notice about sections names them in `section_ids`; a notice about
    one student names `student_id` (D-42)."""

    template = models.ForeignKey(NoticeTemplate, on_delete=models.PROTECT, related_name="+")
    notice_type = models.CharField(max_length=40)
    topic = models.CharField(max_length=20)  # the consent topic guardians need (D-13)
    urgent = models.BooleanField(default=False)  # REQ-COM-06, REQ-COM-10
    placeholders = models.JSONField(default=dict)  # {name: text}, REQ-COM-10
    status = models.CharField(
        max_length=20, choices=NoticeStatus.choices, default=NoticeStatus.DRAFT
    )
    student_id = models.UUIDField(null=True, blank=True)  # admissions' student (note 004)
    application_id = models.UUIDField(null=True, blank=True)  # its application (note 004)
    section_ids = models.JSONField(default=list)  # admissions' sections (note 004)
    sent_by = models.UUIDField(null=True, blank=True)  # who asked to send it
    approval_id = models.UUIDField(null=True, blank=True)  # core approval, when one was needed

    class Meta:
        db_table = "notice"
        constraints = [
            models.CheckConstraint(
                condition=models.Q(status__in=NoticeStatus.values), name="notice_known_status"
            ),
        ]

    def __str__(self) -> str:
        return f"Notice {self.pk}"


class Delivery(BaseModel):
    """REQ-COM-04, REQ-COM-05, REQ-COM-09: one recipient of one notice. The in-app copy is
    delivered when `delivered_at` is set (statuses sent, held and failed); the email copy
    goes to a guardian only at the link's verified address (REQ-COM-09), and to a student or
    teacher at their account address."""

    notice = models.ForeignKey(Notice, on_delete=models.PROTECT, related_name="deliveries")
    recipient_kind = models.CharField(
        max_length=10, choices=[(kind, kind) for kind in RECIPIENT_KINDS]
    )
    link = models.ForeignKey(
        GuardianLink, on_delete=models.PROTECT, null=True, blank=True, related_name="+"
    )
    user_id = models.UUIDField(null=True, blank=True)  # a student's or teacher's account
    status = models.CharField(
        max_length=20, choices=DeliveryStatus.choices, default=DeliveryStatus.QUEUED
    )
    reason = models.CharField(max_length=100, blank=True)  # why skipped or held
    # REQ-COM-06: business time (decision note 003) before which it may not leave.
    send_after = models.DateTimeField(null=True, blank=True)
    # The in-app copy's moment, on business time (decision note 003), because the weekly cap
    # and the summary compare it with the business-time week (lock L57(h), L63).
    delivered_at = models.DateTimeField(null=True, blank=True)
    email_attempts = models.PositiveSmallIntegerField(default=0)  # TR-INT-03
    # Lock L63: a guardian's held messages of a week go out once, in one summary email.
    summarised_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        db_table = "delivery"
        constraints = [
            models.CheckConstraint(
                condition=models.Q(status__in=DeliveryStatus.values),
                name="delivery_known_status",
            ),
            # A guardian is reached through a link; a student or teacher through an account.
            models.CheckConstraint(
                condition=models.Q(recipient_kind="guardian", link__isnull=False)
                | models.Q(recipient_kind__in=["student", "teacher"], user_id__isnull=False),
                name="delivery_recipient_named",
            ),
        ]
        indexes = [models.Index(fields=["notice", "status"], name="delivery_notice_status")]

    def __str__(self) -> str:
        return f"Delivery {self.pk}"
