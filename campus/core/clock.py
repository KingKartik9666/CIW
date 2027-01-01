"""One clock for business dates (TR-ARC-06, decision note 003).

Business code calls `clock.now()` and `clock.today()` when it sets or checks one of the
business dates that TR-ARC-06 lists. The real-time items that TR-ARC-06 lists, and everything
else, keep using `django.utils.timezone.now()`.

Off by default: `now()` is the real time.

Demo only: `start_demo_clock(organization_id, at)` turns on story time for one organisation.
`manage.py demo_clock start --at 2026-12-10T11:00+05:30` calls it, and seed_demo will call
it too. It stores the anchor once, on the organisation row: the story time to start at and
the real time it was started. Story time is that start plus the real time passed since,
so it moves at normal speed and expiries a few minutes ahead still happen. Every process
(web, worker, a script) reads the same two columns, so they all see the same story time.
`now()` reads the organisation of the current transaction (`app.org_id`); outside an
organisation it is the real time.
"""

import datetime as dt
import uuid
from zoneinfo import ZoneInfo

from django.db.models import F
from django.utils import timezone

from campus.core.audit import record_audit
from campus.core.models import DEFAULT_ORG_TIME_ZONE, ActorType, Organization
from campus.core.tenancy import current_org_id, org_transaction


def story_time(start: dt.datetime, started_at: dt.datetime, real_now: dt.datetime) -> dt.datetime:
    """Story time in UTC: the story start plus the real time passed since the clock started."""
    return (start + (real_now - started_at)).astimezone(dt.UTC)


def now() -> dt.datetime:
    """The current business time, in UTC: real time, or story time when the demo clock of
    the transaction's organisation is on."""
    real_now = timezone.now()
    organization_id = current_org_id()
    if organization_id is None:
        return real_now
    anchor = (
        Organization.objects.filter(pk=organization_id)
        .values_list("demo_clock_start", "demo_clock_started_at")
        .first()
    )
    if anchor is None or anchor[0] is None or anchor[1] is None:
        return real_now
    return story_time(anchor[0], anchor[1], real_now)


def today(time_zone: str = DEFAULT_ORG_TIME_ZONE) -> dt.date:
    """The current business date in the organisation's time zone (TR-DAT-03)."""
    return now().astimezone(ZoneInfo(time_zone)).date()


def start_demo_clock(organization_id: uuid.UUID, at: dt.datetime) -> None:
    """Demo only: from now on, the organisation's business time is story time starting at
    `at` (which needs an offset). Starting it again moves the story to the new start."""
    if at.tzinfo is None:
        raise ValueError("The story start needs an offset, for example 2026-12-10T11:00+05:30.")
    _set_anchor(organization_id, start=at, started_at=timezone.now())


def stop_demo_clock(organization_id: uuid.UUID) -> None:
    """Back to real time for the organisation's business dates."""
    _set_anchor(organization_id, start=None, started_at=None)


def _text(moment: dt.datetime | None) -> str | None:
    return moment.isoformat() if moment else None


def _set_anchor(
    organization_id: uuid.UUID, *, start: dt.datetime | None, started_at: dt.datetime | None
) -> None:
    with org_transaction(organization_id):
        organization = Organization.objects.get(pk=organization_id)
        before = organization.demo_clock_start
        Organization.objects.filter(pk=organization_id).update(
            demo_clock_start=start,
            demo_clock_started_at=started_at,
            version=F("version") + 1,  # TR-DAT-01
            updated_at=timezone.now(),
        )
        # REQ-GEN-05: the change is in the organisation's history, written on real time.
        record_audit(
            organization_id=organization_id,
            actor_type=ActorType.JOB,
            actor_id=organization.system_user_id,
            action="demo_clock_started" if start else "demo_clock_stopped",
            object_type="organization",
            object_id=organization_id,
            changes={"demo_clock_start": [_text(before), _text(start)]},
        )
