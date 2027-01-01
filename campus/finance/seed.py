"""Finance's part of the docs/02 §13 reference scenario (decision note 003, rule R8).

Imported only by config's `seed_demo` (contract 10). Runs inside the demo organisation's
transaction with the story clock on. The approved DCA fee structure is not created here: the
admissions seed creates it through call 1b after it creates the programme and intake (L44).
"""

import uuid

from campus.core import clock
from campus.core.models import Organization
from campus.core.tenancy import current_org_id
from campus.finance import services
from campus.finance.models import ReceiptCounter

# Project-defined name: docs/02 §13 gives the bank line but not the account's name.
BANK_ACCOUNT_NAME = "Fee collection account"

# docs/02 §13, note 003 point 4: the next receipt of the story year is RCT-2026-1129.
LAST_RECEIPT_NUMBER = 1128


def seed(ids: dict[str, uuid.UUID]) -> dict[str, uuid.UUID]:
    """Needs `ids["accounts_officer"]`; returns `bank_account` and `receipt_counter`."""
    actor_id = ids["accounts_officer"]
    organization_id = current_org_id()
    if organization_id is None:
        raise RuntimeError("The finance seed runs inside the demo organisation's transaction.")
    bank_account_id = services.create_bank_account(name=BANK_ACCOUNT_NAME, actor_id=actor_id)
    time_zone = Organization.objects.values_list("time_zone", flat=True).get(pk=organization_id)
    # Background reference row written directly (note 003): no service sets a counter.
    counter = ReceiptCounter.objects.create(
        organization_id=organization_id,
        year=clock.today(time_zone).year,
        last_number=LAST_RECEIPT_NUMBER,
        created_by=actor_id,
        updated_by=actor_id,
    )
    return {"bank_account": bank_account_id, "receipt_counter": counter.id}
