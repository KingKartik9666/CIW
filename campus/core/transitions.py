"""Status changes by compare-and-set (REQ-GEN-06, TR-CON-04).

Each module keeps its own table of allowed transitions, for example

    APPLICATION_TRANSITIONS = {"draft": {"submitted", "withdrawn"}, "submitted": {...}, ...}

and changes a status only through `change_status`. The row is updated only if its status
and version are still the ones just checked, in the same transaction, so two people acting
at the same moment can never both succeed.

`change_status` writes no audit row; the caller records the returned change (REQ-GEN-05).
"""

import uuid
from collections.abc import Collection, Mapping
from dataclasses import dataclass
from typing import Any

from django.db import models
from django.db.models import F
from django.utils import timezone

from campus.core.errors import ApiError

Transitions = Mapping[str, Collection[str]]


@dataclass(frozen=True)
class StatusChange:
    from_status: str
    to_status: str
    version: int  # the record's version after the change


def check_transition(
    allowed: Transitions,
    current: dict[str, Any],
    to_status: str,
    seen_version: int | None,
) -> None:
    """Refuse a transition that the table does not allow, or a stale version (TR-API-03).

    `current` holds the row's "status" and "version".
    """
    if to_status not in allowed.get(current["status"], ()):
        raise ApiError(
            "INVALID_TRANSITION",
            f"The status cannot change from {current['status']} to {to_status}.",
        )
    if seen_version is not None and seen_version != current["version"]:
        raise ApiError(
            "VERSION_CHANGED",
            "Someone else changed this record after you loaded it.",
            current_version=current["version"],
        )


def change_status(
    model: type[models.Model],
    *,
    pk: uuid.UUID,
    to_status: str,
    allowed: Transitions,
    user_id: uuid.UUID,
    seen_version: int | None = None,
    changes: Mapping[str, Any] | None = None,
) -> StatusChange:
    """Move one row of `model` (which has `status` and the TR-DAT-01 columns) to `to_status`.

    `changes` are other columns written in the same UPDATE (for example decided_by).
    Pass `seen_version` when the client sent If-Match. Must run inside a transaction.
    Raises ApiError NOT_FOUND, INVALID_TRANSITION or VERSION_CHANGED.
    """
    current = _read(model, pk)
    check_transition(allowed, current, to_status, seen_version)
    updated = model._default_manager.filter(
        pk=pk, status=current["status"], version=current["version"]
    ).update(
        status=to_status,
        version=F("version") + 1,
        updated_by=user_id,
        updated_at=timezone.now(),
        **(changes or {}),
    )
    if updated == 0:
        # Another transaction changed the row between our read and our update. Check again
        # against what it saved; if the transition is still allowed, it still saved first.
        current = _read(model, pk)
        check_transition(allowed, current, to_status, seen_version)
        raise ApiError(
            "VERSION_CHANGED",
            "Someone else changed this record at the same moment.",
            current_version=current["version"],
        )
    return StatusChange(current["status"], to_status, current["version"] + 1)


def _read(model: type[models.Model], pk: uuid.UUID) -> dict[str, Any]:
    current = model._default_manager.filter(pk=pk).values("status", "version").first()
    if current is None:
        raise ApiError("NOT_FOUND", "Not found.")
    return current
