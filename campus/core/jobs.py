"""Jobs: long work done by the worker (TR-ARC-05, TR-API-05).

How a module uses it:
1. In its AppConfig.ready(): `register_job_handler("finance.import_statement", handler)`.
   The handler gets the Job row and returns a JSON-able dict (stored as `result`) or None;
   any other result counts as a failed try.
2. In its endpoint: `job = enqueue_job(...)`, then `return accepted(job)`, declared as
   `response={202: JobAcceptedOut}`. The client polls `GET /api/v1/jobs/{id}`.

How the worker runs a job (`run_next_job`): in one transaction set to the job's
organisation, it locks one due job with SELECT ... FOR UPDATE SKIP LOCKED (so two workers
never take the same job), runs the handler inside a savepoint and records the outcome.
If the worker process stops half-way, the transaction rolls back and the job is still
queued, so it runs again after the restart (TR-NFR-03).
A handler that raises is retried twice, after RETRY_DELAYS; then the job is `failed` and
keeps its (masked) error for staff to see (TR-ARC-05). The worker's update of the job row
is written by the organisation's system user (TR-DAT-01).

Who may read a job: GET /jobs/{id} shows it only to the user who started it (`created_by`)
and to the system administrator (docs/03 §5.2 note "Jobs"; campus/core/api.py).

Progress while a job runs (owner answer D24/Q34(a)): the handler calls
`report_progress(job, done=..., total=...)` every few hundred steps; GET /jobs/{id} shows
the latest numbers in `progress`.
"""

import json
import logging
import uuid
from collections.abc import Callable
from datetime import datetime, timedelta
from typing import Any

from django.core.serializers.json import DjangoJSONEncoder
from django.db import DEFAULT_DB_ALIAS, connections, transaction
from django.utils import timezone
from ninja import Schema, Status

from campus.core.masking import mask_text
from campus.core.models import Job, JobProgress, JobStatus
from campus.core.request_id import get_request_id, set_request_id
from campus.core.tenancy import org_transaction, system_user_id

logger = logging.getLogger("campus.jobs")

JobHandler = Callable[[Job], dict[str, Any] | None]

# kind -> handler, filled by the modules' AppConfig.ready() in both processes.
JOB_HANDLERS: dict[str, JobHandler] = {}

# TR-ARC-05: a failed job is retried twice. The first retry waits 30 seconds, the second 2 minutes.
RETRY_DELAYS = (timedelta(seconds=30), timedelta(minutes=2))
MAX_ATTEMPTS = 1 + len(RETRY_DELAYS)


def register_job_handler(kind: str, handler: JobHandler) -> None:
    if kind in JOB_HANDLERS:
        raise ValueError(f"A handler for job kind {kind!r} is already registered.")
    JOB_HANDLERS[kind] = handler


def retry_delay(attempts: int) -> timedelta:
    """Wait before the next try after `attempts` failed tries (the last delay repeats)."""
    return RETRY_DELAYS[min(attempts, len(RETRY_DELAYS)) - 1]


def enqueue_job(
    *,
    organization_id: uuid.UUID,
    kind: str,
    created_by: uuid.UUID,
    payload: dict[str, Any] | None = None,
    run_after: datetime | None = None,
) -> Job:
    """Queue a job for the worker. Call it inside the request's transaction, so the job
    exists only if the request's other changes are saved too."""
    if kind not in JOB_HANDLERS:
        raise ValueError(f"No handler is registered for job kind {kind!r}.")
    return Job.objects.create(
        organization_id=organization_id,
        kind=kind,
        payload=payload or {},
        run_after=run_after or timezone.now(),
        created_by=created_by,
        updated_by=created_by,
        request_id=get_request_id() or "",
    )


def get_job(job_id: uuid.UUID) -> Job | None:
    """The job with this id in the current organisation, or None (TR-API-07: a job of
    another organisation looks exactly like a missing one)."""
    return Job.objects.filter(pk=job_id).first()


class JobAcceptedOut(Schema):
    """Body of a 202 response (TR-API-05)."""

    job_id: uuid.UUID


class JobProgressOut(Schema):
    done: int
    total: int
    updated_at: datetime


class JobOut(Schema):
    """Body of GET /jobs/{id} (TR-ARC-05). `progress` is null until the job reports some."""

    id: uuid.UUID
    kind: str
    status: str
    attempts: int
    run_after: datetime
    finished_at: datetime | None
    result: dict[str, Any] | None
    error: str
    created_at: datetime
    progress: JobProgressOut | None

    @staticmethod
    def resolve_progress(job: Job) -> JobProgress | None:
        return JobProgress.objects.filter(job_id=job.id).first()


def accepted(job: Job) -> Status[dict[str, uuid.UUID]]:
    """`return accepted(job)` from an endpoint declared with response={202: JobAcceptedOut}."""
    return Status(202, {"job_id": job.id})


def report_progress(job: Job, *, done: int, total: int) -> None:
    """Record how far `job` has got, for example 300 of 900 meetings placed (owner answer
    D24/Q34(a)). GET /jobs/{id} shows it at once, while the job is still running.

    Call it from a job handler every few hundred steps, not on every step: each call opens
    a second database connection, writes one job_progress row and commits it there, then
    closes the connection. The job's own transaction, which holds the job row locked, is
    not touched. Progress therefore stays when the job fails and is undone; a retry
    overwrites it.
    """
    if not 0 <= done <= total:
        raise ValueError(f"Progress needs 0 <= done <= total, not {done} of {total}.")
    second = connections.create_connection(DEFAULT_DB_ALIAS)
    try:
        second.set_autocommit(False)
        with second.cursor() as cursor:
            # Row-level security (TR-DAT-07): this connection works for the job's organisation.
            cursor.execute("SELECT set_config('app.org_id', %s, true)", [str(job.organization_id)])
            cursor.execute(
                "INSERT INTO job_progress (job_id, organization_id, done, total, updated_at)"
                " VALUES (%s, %s, %s, %s, %s) ON CONFLICT (job_id) DO UPDATE"
                " SET done = EXCLUDED.done, total = EXCLUDED.total,"
                " updated_at = EXCLUDED.updated_at",
                [job.id, job.organization_id, done, total, timezone.now()],
            )
        second.commit()
    finally:
        second.close()


def run_next_job(organization_id: uuid.UUID, now: datetime) -> bool:
    """Run one due job of this organisation. Returns False if none was waiting.

    `now` is the time of this worker round: it decides which jobs are due, and a retry
    waits RETRY_DELAYS from it. `finished_at` records the real time.
    """
    with org_transaction(organization_id):
        job = (
            Job.objects.select_for_update(skip_locked=True)
            .filter(status=JobStatus.QUEUED, run_after__lte=now)
            .order_by("run_after", "created_at")
            .first()
        )
        if job is None:
            return False
        _run_locked_job(job, now)
    return True


def _storable_result(result: object) -> dict[str, Any] | None:
    """The handler's result if `job.result` can hold it: None or a JSON object.

    Otherwise TypeError, raised inside the handler's try, so a bad result is a failed try
    like any other error (retried, then `failed`). Saving it later would fail outside that
    path and leave the job queued for ever.
    """
    if result is not None and not isinstance(result, dict):
        raise TypeError(f"A job handler must return a dict or None, not {type(result).__name__}.")
    json.dumps(result, cls=DjangoJSONEncoder)  # TypeError if a value is not JSON
    return result


def _run_locked_job(job: Job, now: datetime) -> None:
    job.attempts += 1
    # Logs and audit rows written by the handler carry the id of the request that queued it.
    set_request_id(job.request_id or None)
    try:
        with transaction.atomic():  # savepoint: a failing handler leaves no half-done changes
            job.result = _storable_result(JOB_HANDLERS[job.kind](job))
    except Exception as exc:
        job.error = mask_text(f"{type(exc).__name__}: {exc}")
        if job.attempts < MAX_ATTEMPTS:
            job.run_after = now + retry_delay(job.attempts)
            logger.warning(
                "job failed, will retry",
                extra={"job_id": str(job.id), "kind": job.kind, "attempts": job.attempts},
            )
        else:
            job.status = JobStatus.FAILED
            job.finished_at = timezone.now()
            logger.error(
                "job failed",
                extra={"job_id": str(job.id), "kind": job.kind, "attempts": job.attempts},
            )
    else:
        job.status = JobStatus.DONE
        job.error = ""
        job.finished_at = timezone.now()
    finally:
        set_request_id(None)
    job.version += 1
    job.updated_by = system_user_id(job.organization_id)  # TR-DAT-01
    job.save()
