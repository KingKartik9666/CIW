"""Events admissions emits (TR-ARC-04; payloads of decision note 002).

Payloads hold IDs and the few facts a handler needs, never names or contact details
(TR-SEC-15). Consumers import these classes (decision note 001, call 19).

StudentEnrolled is emitted by the enrolment handler (REQ-ADM-17, D-11). OfferApproved is
emitted in the offer's transaction, after the offer, the seat hold and the fee plan (call 1)
are written (TR-CON-01, L74).
"""

import uuid
from datetime import datetime
from typing import ClassVar

from campus.core.outbox import Event


class OfferApproved(Event):
    """REQ-ADM-14: no P0 consumer (decision note 001)."""

    EVENT_TYPE: ClassVar[str] = "offer_approved"

    offer_id: uuid.UUID
    application_id: uuid.UUID
    section_id: uuid.UUID
    fee_plan_id: uuid.UUID
    reply_by: datetime


class StudentEnrolled(Event):
    """REQ-ADM-17: consumed by timetable (REQ-TT-09) and comms (REQ-COM-01, D-13)."""

    EVENT_TYPE: ClassVar[str] = "student_enrolled"

    student_id: uuid.UUID
    application_id: uuid.UUID
    section_id: uuid.UUID
    enrolled_at: datetime
