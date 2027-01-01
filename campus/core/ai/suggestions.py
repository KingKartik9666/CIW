"""A person decides on an AI suggestion (REQ-GEN-12, TR-AI-06, TR-CON-04).

The module that owns the subject record (for example admissions for a document) shows
the suggestion, checks that the person may decide (TR-SEC-03, TR-SEC-04), and calls
accept_suggestion() or reject_suggestion(). Only after acceptance does that module create
or change its own record, from `accepted_payload`, in the same transaction.
"""

import uuid

from django.db import transaction
from django.db.models import F, QuerySet
from django.utils import timezone
from pydantic import BaseModel

from campus.core.audit import record_audit
from campus.core.errors import ApiError
from campus.core.models import ActorType, AiCall, AiSuggestion, AiSuggestionStatus


class SuggestionAlreadyDecided(ApiError):
    """The suggestion was accepted or rejected before (docs/03 §5.1: 409)."""

    def __init__(self, message: str) -> None:
        super().__init__("INVALID_TRANSITION", message)


class SuggestionVersionChanged(ApiError):
    """Someone changed the suggestion since the person saw it (TR-API-03: 409)."""

    def __init__(self, current_version: int) -> None:
        super().__init__(
            "VERSION_CHANGED",
            f"The suggestion is now at version {current_version}.",
            current_version=current_version,
        )


def get_suggestion(suggestion_id: uuid.UUID) -> AiSuggestion:
    """One suggestion of the current organisation. Raises AiSuggestion.DoesNotExist (404)."""
    return AiSuggestion.objects.get(id=suggestion_id)


def suggestions_for(subject_type: str, subject_id: uuid.UUID) -> QuerySet[AiSuggestion]:
    """The suggestions about one record, oldest first."""
    return AiSuggestion.objects.filter(subject_type=subject_type, subject_id=subject_id).order_by(
        "created_at", "id"
    )


def accept_suggestion(
    *,
    suggestion_id: uuid.UUID,
    version: int,
    reviewer_id: uuid.UUID,
    corrected: BaseModel | None = None,
    note: str = "",
) -> AiSuggestion:
    """The person accepts the suggestion as it is, or with corrected values.

    `corrected` is the task's output schema filled in by the person (validated by the
    caller's API schema). Without it, the model's values are accepted unchanged.
    """
    accepted = F("payload") if corrected is None else corrected.model_dump(mode="json")
    return _decide(suggestion_id, version, reviewer_id, AiSuggestionStatus.ACCEPTED, accepted, note)


def reject_suggestion(
    *, suggestion_id: uuid.UUID, version: int, reviewer_id: uuid.UUID, note: str = ""
) -> AiSuggestion:
    """The person rejects the suggestion and types the values by hand."""
    return _decide(suggestion_id, version, reviewer_id, AiSuggestionStatus.REJECTED, None, note)


def _decide(
    suggestion_id: uuid.UUID,
    version: int,
    reviewer_id: uuid.UUID,
    status: AiSuggestionStatus,
    accepted_payload: object,
    note: str,
) -> AiSuggestion:
    now = timezone.now()
    with transaction.atomic():
        # TR-CON-04: compare-and-set on status and version in one UPDATE.
        updated = AiSuggestion.objects.filter(
            id=suggestion_id, status=AiSuggestionStatus.PENDING, version=version
        ).update(
            status=status,
            accepted_payload=accepted_payload,
            reviewed_by=reviewer_id,
            reviewed_at=now,
            version=F("version") + 1,
            updated_by=reviewer_id,
            updated_at=now,
        )
        # Missing, or of another organisation (row-level security): DoesNotExist, a 404.
        suggestion = AiSuggestion.objects.get(id=suggestion_id)
        if not updated:
            if suggestion.status != AiSuggestionStatus.PENDING:
                raise SuggestionAlreadyDecided(f"The suggestion is already {suggestion.status}.")
            raise SuggestionVersionChanged(suggestion.version)

        # TR-AI-06: the reviewer's decision on the call that produced the suggestion
        # (ReviewerDecision uses the same words as the suggestion status).
        AiCall.objects.filter(id=suggestion.ai_call_id).update(
            reviewer_decision=status.value,
            version=F("version") + 1,
            updated_by=reviewer_id,
            updated_at=now,
        )
        # REQ-GEN-05: a status change, made by a person (masked, TR-SEC-15).
        record_audit(
            organization_id=suggestion.organization_id,
            actor_type=ActorType.PERSON,
            actor_id=reviewer_id,
            action="status_change",
            object_type="ai_suggestion",
            object_id=suggestion.id,
            changes={"status": [AiSuggestionStatus.PENDING.value, status.value]},
            reason=note,
        )
    return suggestion
