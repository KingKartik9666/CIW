"""What the worker process does in one round (TR-ARC-01).

`manage.py run_worker` calls `run_cycle()` again and again. For each organisation, each
part of the work runs in its own transaction set to that organisation
(campus.core.tenancy.org_transaction), so row-level security applies to the worker too:

- schedules: queue the next run of each scheduled task (TR-ARC-06, campus/core/schedules.py)
- outbox: hand waiting outbox events to their handlers (TR-ARC-04, campus/core/outbox.py)
- jobs: run one due job (TR-ARC-05, campus/core/jobs.py)

All state is in PostgreSQL, so stopping and starting the worker (or the web process)
loses nothing (TR-NFR-03).

`drain(organization_id)` does the event and job parts for one organisation until nothing
is due, for seed_demo and tests (L39).
"""

import uuid

from django.db import connection, transaction
from django.utils import timezone

from campus.core.jobs import run_next_job
from campus.core.models import EventStatus, Job, JobStatus, Organization, OutboxEvent
from campus.core.outbox import dispatch_events
from campus.core.schedules import queue_next_scheduled_runs
from campus.core.tenancy import org_transaction


def organization_ids() -> list[uuid.UUID]:
    """Ids of all organisations (TR-DAT-07, decision note 002).

    The organization table is under row-level security, so without app.org_id the app role
    sees no organisation. A second policy (migration 0006) lets it read organisation rows,
    and no other table, while the transaction has set app.list_orgs = 'on'. Only this
    function sets it, in a short transaction that reads the ids and nothing else.
    """
    with transaction.atomic():
        with connection.cursor() as cursor:
            # set_config(..., true) lasts until the end of this transaction, like SET LOCAL.
            cursor.execute("SELECT set_config('app.list_orgs', 'on', true)")
        ids = list(Organization.objects.order_by("id").values_list("id", flat=True))
        # The transaction only read, so roll it back. That also switches the flag off at
        # once, even when this runs inside a longer transaction (as in tests).
        transaction.set_rollback(True)
    return ids


def run_cycle() -> bool:
    """Do one round of work. Returns True if anything was done (then the worker does not wait)."""
    did_work = False
    now = timezone.now()
    for org_id in organization_ids():
        queue_next_scheduled_runs(org_id, now)
        if dispatch_events(org_id, now):
            did_work = True
        if run_next_job(org_id, now):
            did_work = True
    return did_work


class DrainError(RuntimeError):
    """drain() found work that did not finish: an event pending or failed, or a job failed."""


def drain(organization_id: uuid.UUID) -> None:
    """Deliver the organisation's due events and run its due jobs until none is due (L39).

    For seed_demo, the end-to-end test and module tests, in place of the worker (D-11).
    Each round takes a fresh real time, because an event or job is due on real time; it
    never waits for a retry delay. Scheduled runs are not queued here. Afterwards it raises
    DrainError if an event is still pending (a handler failed and waits for its retry) or
    has failed, or if a job has failed or waits for a retry.
    """
    while True:
        delivered = dispatch_events(organization_id, timezone.now())
        ran = run_next_job(organization_id, timezone.now())
        if not (delivered or ran):
            break
    with org_transaction(organization_id):
        events = OutboxEvent.objects.exclude(status=EventStatus.DISPATCHED)
        # A queued job with attempts is waiting for the retry of a failed try.
        jobs = Job.objects.filter(status=JobStatus.FAILED) | Job.objects.filter(
            status=JobStatus.QUEUED, attempts__gt=0
        )
        left = [f"event {event.event_type} {event.status}: {event.last_error}" for event in events]
        left += [f"job {job.kind} {job.status}: {job.error}" for job in jobs]
    if left:
        raise DrainError("; ".join(left))
