"""manage.py seed_demo: the reference scenario of docs/02 §13 in one command (TR-NFR-07, EC-22,
decision note 003).

What it does, as the application role (row-level security applies, TR-DAT-07). In one
transaction:
1. Refuses if the demo organisation already exists. It never resets or deletes anything, so
   a second run changes nothing.
2. Creates the demo organisation with its fixed id (sign in with this id) in Asia/Kolkata.
3. Starts the story clock at the §13 start (TR-ARC-06).
4. Calls each module's seed(ids) in the module order of decision note 001, lowest first.
   Each takes the ids it needs from lower modules and returns the ids higher modules need.
A failure in these steps undoes everything, so the database is left as it was. Then, after
the commit:
5. Delivers the seed's outbox events and runs any job they start until none is left (note 003
   point 5, L39, D-11). If that fails the seed stays committed; the command says so, names
   `tasks.py demo-reset` and exits non-zero (gates addendum 17 R-11).
6. Prints a summary: the organisation id, the clock start and every seed key with its id,
   never a password.
"""

import datetime as dt
import uuid
from collections.abc import Callable
from typing import Any
from zoneinfo import ZoneInfo

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError

from campus.accounts import seed as accounts_seed
from campus.admissions import seed as admissions_seed
from campus.comms import seed as comms_seed
from campus.core.clock import start_demo_clock
from campus.core.models import Organization
from campus.core.tenancy import org_transaction
from campus.core.worker import DrainError, drain
from campus.faculty import seed as faculty_seed
from campus.finance import seed as finance_seed
from campus.timetable import seed as timetable_seed

# Decision note 003: a fixed id, because row-level security on `organization` hides every
# organisation whose id is not already known.
DEMO_ORG_ID = uuid.UUID("ced05742-fdf9-456e-bc4a-cd47cf59f757")
# docs/02 §13 "Organisation".
ORGANIZATION_NAME = "Malwa Institute of Technology and Skills, Indore"
TIME_ZONE = "Asia/Kolkata"
# docs/02 §13 "Story clock", decision note 003: 10 December 2026, 11:00 IST.
STORY_START = dt.datetime(2026, 12, 10, 11, 0, tzinfo=ZoneInfo(TIME_ZONE))

# Each module's seed, lowest module first (decision note 001; the test
# test_TR_ARC_02_module_seeds_run_in_the_module_order_of_decision_note_001 checks the order).
SEEDS: list[Callable[[dict[str, uuid.UUID]], dict[str, uuid.UUID]]] = [
    accounts_seed.seed,
    finance_seed.seed,
    admissions_seed.seed,
    faculty_seed.seed,
    timetable_seed.seed,
    comms_seed.seed,
]


class Command(BaseCommand):
    help = "Load the reference scenario of docs/02 §13 into the demo organisation (once)."

    def handle(self, *args: Any, **options: Any) -> None:
        try:
            ids = seed_demo()
        except DrainError as error:
            raise CommandError(
                f"The demo organisation {DEMO_ORG_ID} is seeded and committed, but delivering "
                f"its events did not finish: {error}. Reset it with "
                "`uv run python tasks.py demo-reset --yes`, which drops the database, "
                "migrates it and seeds it again."
            ) from error
        self.stdout.write(f"Seeded {ORGANIZATION_NAME}.")
        self.stdout.write(f"Organisation ID (for sign-in): {DEMO_ORG_ID}")
        self.stdout.write(f"Story clock started at {STORY_START.isoformat()}.")
        for key, value in ids.items():
            self.stdout.write(f"  {key}: {value}")
        if settings.DEMO_PASSWORD is None:
            self.stdout.write(
                "The people have unusable passwords: set CAMPUS_DEMO_PASSWORD before seeding "
                "to let them sign in."
            )


def seed_demo() -> dict[str, uuid.UUID]:
    """Run steps 1 to 4 in one transaction, then step 5 after the commit; return every seed
    key with its id. Raises DrainError when step 5 fails (the seed stays committed)."""
    with org_transaction(DEMO_ORG_ID):
        if Organization.objects.filter(pk=DEMO_ORG_ID).exists():
            raise CommandError(
                f"The demo organisation {DEMO_ORG_ID} already exists; nothing was changed."
            )
        organization = Organization.objects.create(
            id=DEMO_ORG_ID, name=ORGANIZATION_NAME, time_zone=TIME_ZONE
        )
        start_demo_clock(DEMO_ORG_ID, STORY_START)
        ids = {"organization": organization.id, "system_user": organization.system_user_id}
        for seed in SEEDS:
            new_ids = seed(dict(ids))
            repeated = ids.keys() & new_ids.keys()
            if repeated:
                raise ValueError(f"{seed.__module__} returned keys already used: {repeated}")
            ids.update(new_ids)
    drain(DEMO_ORG_ID)
    return ids
