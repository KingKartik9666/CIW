"""Events TimeTable emits (TR-ARC-04; payloads as in decision note 002).

IDs and the few facts a handler needs; no names (decision note 002, TR-SEC-15).
"""

import uuid
from typing import ClassVar

from campus.core.outbox import Event


class TimetablePublished(Event):
    """REQ-TT-11: a version was published; comms prepares the "timetable change" notice for the
    affected sections and teachers (D-13). Emitted by `services.on_version_decision` when the
    registrar approves a version and it is published (lock L55(c))."""

    EVENT_TYPE: ClassVar[str] = "timetable_published"

    timetable_version_id: uuid.UUID
    term: str
    section_ids: list[uuid.UUID]
    teacher_ids: list[uuid.UUID]
