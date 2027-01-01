"""Events finance emits (TR-ARC-04, decision note 002). Payloads hold IDs and times only:
no names, narration or amounts (TR-SEC-15)."""

import uuid
from datetime import datetime
from typing import ClassVar

from campus.core.outbox import Event


class FirstInstalmentPaid(Event):
    """REQ-FIN-13, REQ-ADM-17, D-11: instalment 1 of a fee plan has nothing left to pay."""

    EVENT_TYPE: ClassVar[str] = "first_instalment_paid"

    application_id: uuid.UUID
    fee_plan_id: uuid.UUID
    instalment_id: uuid.UUID
    paid_at: datetime  # business time (campus.core.clock, decision note 003)
