"""Core tables: organisation, the shared business-table columns, the audit history, the
job, outbox and processed-event tables of the worker, the tables behind the shared
helpers (idempotency, settings rows, approvals, stored files), and the AI gateway's call
log and suggestions."""

import uuid

from django.contrib.postgres.functions import RandomUUID
from django.core.serializers.json import DjangoJSONEncoder
from django.db import models
from django.utils import timezone

# TR-DAT-03: display time zone of the reference organisation (docs/02 §13).
DEFAULT_ORG_TIME_ZONE = "Asia/Kolkata"


class Organization(models.Model):
    """One institution. Every business row belongs to exactly one (REQ-GEN-02).

    Its row-level security policy compares `id` (not `organization_id`) with app.org_id,
    so a user can read only their own organisation (migration 0001).
    """

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    name = models.CharField(max_length=200)
    time_zone = models.CharField(max_length=64, default=DEFAULT_ORG_TIME_ZONE)
    # The daily AI cost limit is a settings row, not a column (TR-AI-07, TR-ARC-09;
    # campus.core.ai.cost; migration 0009).
    # TR-DAT-01, docs/03 §3.2 core row: the user ID that jobs, schedules, event handlers and
    # other system actions write in created_by / updated_by (campus.core.tenancy.system_user_id).
    # A plain UUID, not a foreign key (decision note 004): accounts may create the app_user
    # row with this id (seed_demo will); core never imports accounts. Python gives each new
    # organisation its own id; the database default gave one to every organisation that
    # existed before migration 0007.
    system_user_id = models.UUIDField(default=uuid.uuid4, db_default=RandomUUID())
    # TR-ARC-06, decision note 003: the demo clock's anchor, stored once and read by every
    # process (campus.core.clock). Both empty: the clock is off (the default). Both set:
    # story time = demo_clock_start + (real time now - demo_clock_started_at).
    demo_clock_start = models.DateTimeField(null=True, blank=True)
    demo_clock_started_at = models.DateTimeField(null=True, blank=True)
    version = models.PositiveIntegerField(default=1)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "organization"
        constraints = [
            # The demo clock is either off (both empty) or on (both set).
            models.CheckConstraint(
                condition=models.Q(
                    demo_clock_start__isnull=True, demo_clock_started_at__isnull=True
                )
                | models.Q(demo_clock_start__isnull=False, demo_clock_started_at__isnull=False),
                name="organization_demo_clock_complete",
            ),
        ]

    def __str__(self) -> str:
        return self.name


class BaseModel(models.Model):
    """The columns every business table has (TR-DAT-01).

    - `id` is a UUID made by the server; readable numbers such as APP-2026-0187 are
      separate display fields with their own per-organisation unique constraint, never
      keys (TR-DAT-04).
    - `version` starts at 1; the optimistic-lock update adds 1 on every change (TR-DAT-05).
    - `created_by` / `updated_by` hold the acting user's id; jobs, schedules and event
      handlers write the organisation's system user (`Organization.system_user_id`).
      They are plain UUID columns, not foreign keys, so core does not depend on accounts.

    A table that inherits this must also get row-level security in its migration:
    `campus.core.rls.enable_rls("<table>")` (TR-DAT-07).
    """

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    organization = models.ForeignKey(Organization, on_delete=models.PROTECT, related_name="+")
    version = models.PositiveIntegerField(default=1)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    created_by = models.UUIDField()
    updated_by = models.UUIDField()

    class Meta:
        abstract = True


class ActorType(models.TextChoices):
    """Who acted (REQ-GEN-05)."""

    PERSON = "person", "Person"
    JOB = "job", "System job"
    AI = "ai", "AI agent"


class AuditEvent(models.Model):
    """Append-only audit history (REQ-GEN-05, TR-SEC-09).

    The application role may only INSERT and SELECT rows (migration 0001), so nobody using
    the application can change or delete history. Rows are never updated, which is why this
    table has no `version` or `updated_*` columns. Values in `changes` are masked by the
    writer before they are stored (TR-SEC-15).
    """

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    organization = models.ForeignKey(Organization, on_delete=models.PROTECT, related_name="+")
    occurred_at = models.DateTimeField(default=timezone.now)
    actor_type = models.CharField(max_length=16, choices=ActorType.choices)
    actor_id = models.UUIDField(null=True, blank=True)  # user id, job id, or AI call id
    action = models.CharField(max_length=64)  # e.g. sign_in, status_change, export, access_denied
    object_type = models.CharField(max_length=64, blank=True)
    object_id = models.UUIDField(null=True, blank=True)
    changes = models.JSONField(default=dict, blank=True)  # {"field": [old, new]}, masked
    reason = models.TextField(blank=True)  # e.g. purpose of an export (REQ-GEN-10)
    request_id = models.CharField(max_length=64, blank=True)  # TR-NFR-05

    class Meta:
        db_table = "audit_event"
        indexes = [
            # docs/03 §3.2 index list
            models.Index(fields=["organization", "occurred_at"], name="audit_event_org_time"),
            models.Index(fields=["object_type", "object_id"], name="audit_event_object"),
        ]
        constraints = [
            models.CheckConstraint(
                condition=models.Q(actor_type__in=ActorType.values),
                name="audit_event_actor_type_valid",
            ),
        ]

    def __str__(self) -> str:
        return f"{self.action} {self.object_type} {self.object_id}"


class JobStatus(models.TextChoices):
    """TR-ARC-05. A job waiting for a retry is `queued` again, with a later `run_after`."""

    QUEUED = "queued", "Queued"
    DONE = "done", "Done"
    FAILED = "failed", "Failed"


class Job(BaseModel):
    """Long work run by the worker (TR-ARC-05); code in campus/core/jobs.py.

    `kind` names the handler a module registered. `scheduled` marks the jobs the
    scheduler queues (TR-ARC-06, campus/core/schedules.py). The app role may read, add and
    update jobs, never delete them (migration 0003).
    """

    kind = models.CharField(max_length=64)
    payload = models.JSONField(default=dict, blank=True, encoder=DjangoJSONEncoder)
    status = models.CharField(max_length=16, choices=JobStatus.choices, default=JobStatus.QUEUED)
    scheduled = models.BooleanField(default=False)
    run_after = models.DateTimeField(default=timezone.now)
    attempts = models.PositiveSmallIntegerField(default=0)
    result = models.JSONField(null=True, blank=True, encoder=DjangoJSONEncoder)
    error = models.TextField(blank=True)  # masked (TR-SEC-15); shown to staff (TR-ARC-05)
    finished_at = models.DateTimeField(null=True, blank=True)
    request_id = models.CharField(max_length=64, blank=True)  # request that queued it (TR-NFR-05)

    class Meta:
        db_table = "job"
        indexes = [
            # docs/03 §3.2 index list
            models.Index(fields=["status", "run_after"], name="job_status_run_after"),
        ]
        constraints = [
            models.CheckConstraint(
                condition=models.Q(status__in=JobStatus.values), name="job_status_valid"
            ),
            # TR-ARC-06: at most one waiting run of each scheduled task per organisation.
            models.UniqueConstraint(
                fields=["organization", "kind"],
                condition=models.Q(scheduled=True, status=JobStatus.QUEUED),
                name="job_one_waiting_run_per_schedule",
            ),
        ]

    def __str__(self) -> str:
        return f"{self.kind} ({self.status})"


class JobProgress(models.Model):
    """How far a running job has got (owner answer D24/Q34(a); REQ-TT-03), for GET /jobs/{id}.

    A running job keeps its own row locked in a transaction that ends with the job
    (campus/core/jobs.py), so nothing it writes is visible before the end. A job therefore
    writes its progress here over a second database connection that commits at once
    (`campus.core.jobs.report_progress`). Plain UUID columns, no foreign keys: that second
    connection cannot see rows the job's own transaction has not committed. One row per job.
    The app role may read, add and update rows (migration 0010).
    """

    job_id = models.UUIDField(primary_key=True)
    organization_id = models.UUIDField()
    done = models.PositiveIntegerField()
    total = models.PositiveIntegerField()
    updated_at = models.DateTimeField()

    class Meta:
        db_table = "job_progress"

    def __str__(self) -> str:
        return f"{self.done}/{self.total}"


class EventStatus(models.TextChoices):
    """TR-ARC-04, decision note 002. An event waiting for a retry is `pending` again, with a
    later `next_attempt_at`."""

    PENDING = "pending", "Pending"
    DISPATCHED = "dispatched", "Dispatched"
    FAILED = "failed", "Failed"


class OutboxEvent(BaseModel):
    """An event other modules react to, written in the same transaction as the change
    (TR-ARC-04); code in campus/core/outbox.py.

    `event_type` and `event_version` name the producer's payload class and its version
    (decision note 002); `payload` is that class dumped to JSON. The event becomes
    `dispatched` once every registered handler has processed it, and `failed` (kept for
    staff with `last_error`) after the retries of TR-ARC-05, or at once when the payload
    does not fit the class. `created_by` / `updated_by` are the organisation's system
    user. The app role may read, add and update events, never delete them.
    """

    event_type = models.CharField(max_length=64)
    # Named event_version because `version` is the row's lock counter (TR-DAT-01).
    event_version = models.PositiveSmallIntegerField(default=1)
    payload = models.JSONField(default=dict, blank=True, encoder=DjangoJSONEncoder)
    occurred_at = models.DateTimeField(default=timezone.now)  # real time (TR-ARC-06)
    request_id = models.CharField(max_length=64, blank=True)  # TR-NFR-05
    status = models.CharField(
        max_length=16, choices=EventStatus.choices, default=EventStatus.PENDING
    )
    dispatched_at = models.DateTimeField(null=True, blank=True)
    attempts = models.PositiveSmallIntegerField(default=0)
    next_attempt_at = models.DateTimeField(default=timezone.now)
    last_error = models.TextField(blank=True)  # masked (TR-SEC-15)

    class Meta:
        db_table = "outbox_event"
        indexes = [
            models.Index(fields=["status", "next_attempt_at"], name="outbox_event_status_due"),
        ]
        constraints = [
            models.CheckConstraint(
                condition=models.Q(status__in=EventStatus.values), name="outbox_event_status_valid"
            ),
        ]

    def __str__(self) -> str:
        return f"{self.event_type} v{self.event_version} {self.id}"


class ProcessedEvent(models.Model):
    """One row per (event, handler) that has run (TR-ARC-04).

    Written in the same transaction as the handler's own changes, so a repeated delivery
    finds the row and skips the handler. Rows are never changed, so like `audit_event`
    this table has no `version` or `updated_*` columns; the app role may only read and
    add rows.
    """

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    organization = models.ForeignKey(Organization, on_delete=models.PROTECT, related_name="+")
    event = models.ForeignKey(OutboxEvent, on_delete=models.PROTECT, related_name="+")
    handler = models.CharField(max_length=100)
    processed_at = models.DateTimeField(default=timezone.now)

    class Meta:
        db_table = "processed_event"
        constraints = [
            models.UniqueConstraint(fields=["event", "handler"], name="processed_event_once"),
        ]

    def __str__(self) -> str:
        return f"{self.handler} {self.event_id}"


class IdempotencyKey(BaseModel):
    """The first answer to a create request sent with an Idempotency-Key header.

    REQ-GEN-09, TR-API-04; docs/03 §3.2: unique (organization_id, key), stored with a
    request hash and the response, kept 24 hours. Used by campus.core.idempotency.
    """

    key = models.CharField(max_length=255)
    request_hash = models.CharField(max_length=64)  # sha256 of method, path, user and body
    response_status = models.PositiveSmallIntegerField(null=True)
    response_body = models.JSONField(null=True, encoder=DjangoJSONEncoder)

    class Meta:
        db_table = "idempotency_key"
        constraints = [
            models.UniqueConstraint(fields=["organization", "key"], name="idempotency_key_org_key"),
        ]

    def __str__(self) -> str:
        return f"{self.key} ({self.response_status})"


class SettingStatus(models.TextChoices):
    PROPOSED = "proposed", "Proposed"
    APPROVED = "approved", "Approved"
    REJECTED = "rejected", "Rejected"


class Setting(BaseModel):
    """One revision of an institution policy value (TR-ARC-09, REQ-ADM-09).

    Each change is a new row with the next `revision` for its key; rows are never edited
    after approval. Modules read the newest approved revision with
    campus.core.settings_rows.get_setting(). Used by campus.core.settings_rows.
    """

    key = models.CharField(max_length=100)  # e.g. "comms.quiet_hours"
    revision = models.PositiveIntegerField()
    value = models.JSONField(encoder=DjangoJSONEncoder)
    source = models.TextField()  # where the rule comes from (REQ-ADM-09)
    status = models.CharField(
        max_length=16, choices=SettingStatus.choices, default=SettingStatus.PROPOSED
    )
    approved_by = models.UUIDField(null=True, blank=True)
    approved_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        db_table = "setting"
        constraints = [
            models.UniqueConstraint(
                fields=["organization", "key", "revision"], name="setting_org_key_revision"
            ),
            models.CheckConstraint(
                condition=models.Q(status__in=SettingStatus.values), name="setting_status_valid"
            ),
            # An approved revision always says who approved it and when (REQ-ADM-09).
            models.CheckConstraint(
                condition=~models.Q(status=SettingStatus.APPROVED)
                | models.Q(approved_by__isnull=False, approved_at__isnull=False),
                name="setting_approved_has_approver",
            ),
            # REQ-GEN-04: the approver is never the person who proposed the value.
            models.CheckConstraint(
                condition=models.Q(approved_by__isnull=True)
                | ~models.Q(approved_by=models.F("created_by")),
                name="setting_approver_not_proposer",
            ),
        ]

    def __str__(self) -> str:
        return f"{self.key} r{self.revision} ({self.status})"


class ApprovalStatus(models.TextChoices):
    PENDING = "pending", "Pending"
    APPROVED = "approved", "Approved"
    REJECTED = "rejected", "Rejected"


class Approval(BaseModel):
    """A request for a person to approve or reject one record (REQ-GEN-04).

    The module that owns the record creates it with campus.core.approvals.request_approval
    and names the role that decides. POST /approvals/{id}/decision records the decision and
    calls the module's handler. Used by campus.core.approvals.
    """

    kind = models.CharField(max_length=64)  # chooses the module's handler, e.g. "setting"
    object_type = models.CharField(max_length=64)
    object_id = models.UUIDField()
    approver_role = models.CharField(max_length=32)  # a role name of docs/02 §3
    requested_by = models.UUIDField()
    status = models.CharField(
        max_length=16, choices=ApprovalStatus.choices, default=ApprovalStatus.PENDING
    )
    decided_by = models.UUIDField(null=True, blank=True)
    decided_at = models.DateTimeField(null=True, blank=True)
    note = models.TextField(blank=True)

    class Meta:
        db_table = "approval"
        constraints = [
            models.CheckConstraint(
                condition=models.Q(status__in=ApprovalStatus.values), name="approval_status_valid"
            ),
            # A decided approval says who decided and when; a pending one does not.
            models.CheckConstraint(
                condition=models.Q(
                    status=ApprovalStatus.PENDING, decided_by__isnull=True, decided_at__isnull=True
                )
                | models.Q(
                    status__in=[ApprovalStatus.APPROVED, ApprovalStatus.REJECTED],
                    decided_by__isnull=False,
                    decided_at__isnull=False,
                ),
                name="approval_decision_complete",
            ),
            # REQ-GEN-04: the approver is never the person who made the request.
            models.CheckConstraint(
                condition=models.Q(decided_by__isnull=True)
                | ~models.Q(decided_by=models.F("requested_by")),
                name="approval_decider_not_requester",
            ),
            # At most one open approval per record.
            models.UniqueConstraint(
                fields=["organization", "object_type", "object_id"],
                condition=models.Q(status=ApprovalStatus.PENDING),
                name="approval_one_pending_per_object",
            ),
        ]
        indexes = [models.Index(fields=["organization", "status"], name="approval_org_status")]

    def __str__(self) -> str:
        return f"{self.kind} {self.object_id} ({self.status})"


class StoredFile(BaseModel):
    """An uploaded file kept outside the web root under a random name (TR-SEC-06, TR-SEC-07).

    Modules point at it by id (for example an application document). It is served only
    through a short-lived link (campus.core.files). Used by campus.core.files.
    """

    storage_name = models.CharField(max_length=64, unique=True)  # random, no extension
    content_type = models.CharField(max_length=64)  # detected from the content
    size_bytes = models.PositiveIntegerField()
    sha256 = models.CharField(max_length=64)
    scan_result = models.CharField(max_length=16)  # TR-SEC-07 stub: always "clean" (L-03)

    class Meta:
        db_table = "stored_file"

    def __str__(self) -> str:
        return f"{self.id} ({self.content_type})"


class AiCallResult(models.TextChoices):
    """Outcome of one model call: the validation result of TR-AI-06."""

    VALID = "valid", "Valid"
    INVALID_OUTPUT = "invalid_output", "Not JSON or not matching the schema"  # TR-AI-02
    FAILED_BUSINESS_CHECK = "failed_business_check", "Failed a business check"  # TR-AI-03
    NETWORK_ERROR = "network_error", "Network error"  # TR-AI-05
    TIMEOUT = "timeout", "Timed out"  # TR-AI-05
    # TR-AI-05, TR-AI-06: the provider raised any other error; logged and handed over, no retry.
    PROVIDER_ERROR = "provider_error", "Provider error"


class ReviewerDecision(models.TextChoices):
    """The reviewer's decision on the suggestion a call produced (TR-AI-06)."""

    NONE = "", "No decision"
    ACCEPTED = "accepted", "Accepted"
    REJECTED = "rejected", "Rejected"


class AiCall(BaseModel):
    """One call to a language model (TR-AI-06). Written only by campus.core.ai.gateway.

    `created_by` is the person (or system user, for a job) the call was made for.
    The application role may insert rows but may update only the reviewer's decision
    (migration 0005), so the logged cost, tokens and result cannot be changed afterwards.
    """

    task = models.CharField(max_length=64)  # e.g. read_document
    model = models.CharField(max_length=100)
    prompt_version = models.CharField(max_length=100)  # TR-AI-01, e.g. read_document.v1
    input_tokens = models.PositiveIntegerField(default=0)
    output_tokens = models.PositiveIntegerField(default=0)
    cost_paise = models.PositiveBigIntegerField(default=0)  # TR-DAT-02, TR-AI-07
    latency_ms = models.PositiveIntegerField(default=0)
    validation_result = models.CharField(max_length=32, choices=AiCallResult.choices)
    # Where and what kind of problem (e.g. "percent: int_type"), never the values themselves.
    problems = models.JSONField(default=list, blank=True)
    reviewer_decision = models.CharField(
        max_length=16, choices=ReviewerDecision.choices, default=ReviewerDecision.NONE, blank=True
    )

    class Meta:
        db_table = "ai_call"
        indexes = [
            # TR-AI-07: today's spend of one organisation
            models.Index(fields=["organization", "created_at"], name="ai_call_org_time"),
        ]
        constraints = [
            models.CheckConstraint(
                condition=models.Q(validation_result__in=AiCallResult.values),
                name="ai_call_validation_result_valid",
            ),
            models.CheckConstraint(
                condition=models.Q(reviewer_decision__in=ReviewerDecision.values),
                name="ai_call_reviewer_decision_valid",
            ),
        ]

    def __str__(self) -> str:
        return f"{self.task} {self.prompt_version} {self.validation_result}"


class AiSuggestionStatus(models.TextChoices):
    """docs/03 §3.2 `ai_suggestion` status."""

    PENDING = "pending", "Pending"
    ACCEPTED = "accepted", "Accepted"
    REJECTED = "rejected", "Rejected"


class AiSuggestion(BaseModel):
    """Model output that passed every check, waiting for a person (REQ-GEN-12).

    Nothing here changes a business record. The module that owns the subject record reads
    `accepted_payload` only after a permitted person accepted it
    (campus.core.ai.suggestions.accept_suggestion). `payload` keeps what the model said and
    cannot be changed by the application role (migration 0005); a person's corrections go
    to `accepted_payload`.
    """

    ai_call = models.OneToOneField(AiCall, on_delete=models.PROTECT, related_name="+")
    task = models.CharField(max_length=64)
    prompt_version = models.CharField(max_length=100)  # TR-AI-01
    subject_type = models.CharField(max_length=64)  # e.g. application_document
    subject_id = models.UUIDField()
    payload = models.JSONField()  # TR-AI-02: the validated output, nothing else
    status = models.CharField(
        max_length=16, choices=AiSuggestionStatus.choices, default=AiSuggestionStatus.PENDING
    )
    accepted_payload = models.JSONField(null=True, blank=True)
    reviewed_by = models.UUIDField(null=True, blank=True)
    reviewed_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        db_table = "ai_suggestion"
        indexes = [
            models.Index(
                fields=["organization", "subject_type", "subject_id"], name="ai_suggestion_subject"
            ),
        ]
        constraints = [
            models.CheckConstraint(
                condition=models.Q(status__in=AiSuggestionStatus.values),
                name="ai_suggestion_status_valid",
            ),
            # REQ-GEN-12: accepted or rejected only by a named person; values only when accepted.
            models.CheckConstraint(
                condition=(
                    models.Q(
                        status=AiSuggestionStatus.PENDING,
                        reviewed_by__isnull=True,
                        reviewed_at__isnull=True,
                        accepted_payload__isnull=True,
                    )
                    | models.Q(
                        status=AiSuggestionStatus.ACCEPTED,
                        reviewed_by__isnull=False,
                        reviewed_at__isnull=False,
                        accepted_payload__isnull=False,
                    )
                    | models.Q(
                        status=AiSuggestionStatus.REJECTED,
                        reviewed_by__isnull=False,
                        reviewed_at__isnull=False,
                        accepted_payload__isnull=True,
                    )
                ),
                name="ai_suggestion_review_complete",
            ),
        ]

    def __str__(self) -> str:
        return f"{self.task} for {self.subject_type} {self.subject_id}: {self.status}"
