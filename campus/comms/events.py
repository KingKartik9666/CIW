"""Events comms emits (TR-ARC-04; payloads as in decision note 002).

`consent_changed` has no consumer in P0 (decision note 002).
"""

import uuid
from datetime import datetime
from typing import ClassVar

from campus.core.outbox import Event


class ConsentChanged(Event):
    """A consent entry was stored on a guardian link (REQ-COM-02). `recorded_at` is real time
    (decision note 003). No names or contact details (decision note 002, TR-SEC-15)."""

    EVENT_TYPE: ClassVar[str] = "consent_changed"

    guardian_link_id: uuid.UUID
    topic: str
    granted: bool
    recorded_at: datetime
