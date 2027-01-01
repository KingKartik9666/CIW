"""The demo clock (TR-ARC-06, decision note 003). Demo only; off by default.

    manage.py demo_clock start --at 2026-12-10T11:00+05:30   story time starts there
    manage.py demo_clock show                                 story or real time now
    manage.py demo_clock stop                                 back to real time

Each acts on every organisation, or on one with --organization <id>. The anchor is stored
on the organisation row (campus.core.clock), so the web process, the worker and any
script see the same story time without a restart.
"""

import datetime as dt
import uuid
from typing import Any
from zoneinfo import ZoneInfo

from django.core.management.base import BaseCommand, CommandError

from campus.core import clock
from campus.core.models import Organization
from campus.core.tenancy import org_transaction
from campus.core.worker import organization_ids


class Command(BaseCommand):
    help = "Start, show or stop the demo clock (story time for business dates; demo only)."

    def add_arguments(self, parser: Any) -> None:
        parser.add_argument("action", choices=["start", "show", "stop"])
        parser.add_argument(
            "--at", help="Story time to start at, with its offset, e.g. 2026-12-10T11:00+05:30."
        )
        parser.add_argument(
            "--organization", type=uuid.UUID, help="Only this organisation (default: all)."
        )

    def handle(self, *args: Any, **options: Any) -> None:
        action = options["action"]
        start = _story_start(options["at"]) if action == "start" else None
        organizations = [options["organization"]] if options["organization"] else organization_ids()
        for organization_id in organizations:
            if not _exists(organization_id):
                raise CommandError(f"No organisation has the id {organization_id}.")
            if action == "start":
                assert start is not None
                clock.start_demo_clock(organization_id, start)
            elif action == "stop":
                clock.stop_demo_clock(organization_id)
            self.stdout.write(_describe(organization_id))


def _story_start(text: str | None) -> dt.datetime:
    if not text:
        raise CommandError("Give the story start with --at, e.g. --at 2026-12-10T11:00+05:30.")
    try:
        start = dt.datetime.fromisoformat(text)
    except ValueError:
        raise CommandError(f"--at is not a date and time: {text!r}") from None
    if start.tzinfo is None:
        raise CommandError("--at needs an offset, e.g. 2026-12-10T11:00+05:30.")
    return start


def _exists(organization_id: uuid.UUID) -> bool:
    with org_transaction(organization_id):
        return Organization.objects.filter(pk=organization_id).exists()


def _describe(organization_id: uuid.UUID) -> str:
    """One line: the organisation's business time now, in its own time zone."""
    with org_transaction(organization_id):
        organization = Organization.objects.get(pk=organization_id)
        business_now = clock.now().astimezone(ZoneInfo(organization.time_zone)).isoformat()
    if organization.demo_clock_start is None:
        return f"{organization_id}: demo clock off, business time is real time {business_now}"
    return f"{organization_id}: demo clock on, story time {business_now}"
