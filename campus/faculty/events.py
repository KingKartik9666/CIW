"""Events faculty emits (TR-ARC-04; payloads as in decision note 002).

Payloads hold IDs and the term only: no names and no hours (note 002).
"""

import uuid
from typing import ClassVar

from campus.core.outbox import Event


class AllocationApproved(Event):
    """REQ-FAC-11: the approved allocation is passed to TimeTable, which consumes this event
    (note 001, call 19)."""

    EVENT_TYPE: ClassVar[str] = "allocation_approved"

    term: str
    assignment_ids: list[uuid.UUID]
