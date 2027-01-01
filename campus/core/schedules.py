"""Scheduled tasks (TR-ARC-06). Core gives the mechanism; the tasks belong to the modules.

How a module uses it, in its AppConfig.ready():

    register_schedule("admissions.end_expired_holds", handler, every=timedelta(minutes=5))
    register_schedule("comms.release_quiet_hour_notices", handler, every=timedelta(minutes=5))

Schedules run on real time. A task about business time (L40: the quiet-hour release, the
daily business tasks) therefore runs often (`every=`) and its handler compares
`campus.core.clock.now()` / `clock.today()` with its records, so it also works while the
demo clock runs; such a handler must be safe to repeat. Never use `daily_at` for business
time. `daily_at` is a real-time moment in the organisation's time zone (TR-DAT-03), for
real-time tasks such as the nightly expiry of idempotency keys. The handler is a job
handler (campus/core/jobs.py): it gets the Job row and runs once per organisation.

How it works: each scheduled task is a job. Every worker round, for each organisation,
`queue_next_scheduled_runs` makes sure each task has one queued job, due at the task's
next time. The worker runs it like any other job (same retries and error record); once it
has finished, the next round queues the following run. Because the next run is a row in
the `job` table, it survives a restart of both processes (TR-NFR-03): a run that fell due
while the worker was stopped happens as soon as it starts again (once, not once per missed
time). A partial unique index allows only one queued run per task and organisation, so
two workers never queue it twice.
"""

import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, time, timedelta
from zoneinfo import ZoneInfo

from campus.core.jobs import JobHandler, register_job_handler
from campus.core.models import Job, JobStatus, Organization
from campus.core.tenancy import org_transaction


@dataclass(frozen=True)
class Schedule:
    name: str
    every: timedelta | None = None  # e.g. every 5 minutes, on the clock (:00, :05, ...)
    daily_at: time | None = None  # e.g. 08:00 in the organisation's time zone


# task name -> schedule, filled by the modules' AppConfig.ready().
SCHEDULES: dict[str, Schedule] = {}


def register_schedule(
    name: str,
    handler: JobHandler,
    *,
    every: timedelta | None = None,
    daily_at: time | None = None,
) -> None:
    if (every is None) == (daily_at is None):
        raise ValueError("Give exactly one of every= or daily_at=.")
    if every is not None and every < timedelta(seconds=1):
        raise ValueError("every= must be at least one second.")
    if name in SCHEDULES:
        raise ValueError(f"A schedule named {name!r} is already registered.")
    register_job_handler(name, handler)
    SCHEDULES[name] = Schedule(name=name, every=every, daily_at=daily_at)


def next_run_time(schedule: Schedule, after: datetime, time_zone: str) -> datetime:
    """The first time strictly after `after` at which the task is due, in UTC."""
    if schedule.every is not None:
        # Count whole steps since 1 January 1970 UTC, so 5 minutes means :00, :05, :10 ...
        step = int(schedule.every.total_seconds())
        seconds = int(after.timestamp())
        return datetime.fromtimestamp((seconds // step + 1) * step, tz=UTC)
    assert schedule.daily_at is not None
    zone = ZoneInfo(time_zone)
    local_now = after.astimezone(zone)
    run = datetime.combine(local_now.date(), schedule.daily_at, tzinfo=zone)
    if run <= local_now:
        run = datetime.combine(local_now.date() + timedelta(days=1), schedule.daily_at, tzinfo=zone)
    return run.astimezone(UTC)


def queue_next_scheduled_runs(organization_id: uuid.UUID, now: datetime) -> None:
    """Queue the next run of every registered task that has no queued run in this organisation."""
    if not SCHEDULES:
        return
    with org_transaction(organization_id):
        waiting = set(
            Job.objects.filter(scheduled=True, status=JobStatus.QUEUED).values_list(
                "kind", flat=True
            )
        )
        missing = [schedule for schedule in SCHEDULES.values() if schedule.name not in waiting]
        if not missing:
            return
        organization = Organization.objects.get(pk=organization_id)
        runs = [
            Job(
                organization_id=organization_id,
                kind=schedule.name,
                scheduled=True,
                run_after=next_run_time(schedule, now, organization.time_zone),
                # TR-DAT-01: a scheduled run is started by the organisation's system user.
                created_by=organization.system_user_id,
                updated_by=organization.system_user_id,
            )
            for schedule in missing
        ]
        # ON CONFLICT DO NOTHING: if another worker queued the same run a moment ago, the
        # unique index job_one_waiting_run_per_schedule keeps only one.
        Job.objects.bulk_create(runs, ignore_conflicts=True)
