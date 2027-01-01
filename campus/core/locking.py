"""Optimistic locking: save only if nobody saved since the client loaded the record.

TR-DAT-05: UPDATE ... SET version = version + 1 WHERE id = :id AND version = :seen.
TR-API-03: the client sends the version it loaded in the If-Match header; a stale version
gets 409 VERSION_CHANGED with the current version number (REQ-GEN-08).
"""

import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from django.db import models
from django.db.models import F
from django.http import HttpRequest
from django.utils import timezone

from campus.core.errors import ApiError

IF_MATCH_HEADER = "If-Match"


def parse_if_match(value: str | None) -> int | None:
    """The version number in an If-Match header: 3, "3" and W/"3" all give 3.

    None when the header is missing or is not a positive whole number written in the ASCII
    digits 0-9 (ruling K-26): isdigit() alone also accepts '²', which int() refuses, and '٣'.
    """
    if value is None:
        return None
    text = value.strip().removeprefix("W/").strip('"')
    if not (text.isascii() and text.isdigit()) or int(text) < 1:
        return None
    return int(text)


def read_if_match(request: HttpRequest) -> int:
    """The version the client loaded. Updates of editable records require it (TR-API-03)."""
    version = parse_if_match(request.headers.get(IF_MATCH_HEADER))
    if version is None:
        raise ApiError(
            "MALFORMED_REQUEST",
            "Send the version you loaded in the If-Match header.",
            fields=[{"name": IF_MATCH_HEADER, "problem": "required: a positive whole number"}],
        )
    return version


@dataclass(frozen=True)
class SavedChange:
    version: int  # the record's version after the save
    changes: dict[str, list[Any]]  # {"field": [old, new]} for the audit row (REQ-GEN-05)


def save_with_version(
    model: type[models.Model],
    *,
    pk: uuid.UUID,
    seen_version: int,
    changes: Mapping[str, Any],
    user_id: uuid.UUID,
) -> SavedChange:
    """Write `changes` to one row only if its version is still `seen_version`.

    Returns the new version and the old and new value of every field that changed, so the
    caller's audit row keeps the original visible (REQ-GEN-07). Must run inside a
    transaction. Raises ApiError NOT_FOUND or VERSION_CHANGED.
    """
    fields = list(changes)
    old = model._default_manager.filter(pk=pk).values("version", *fields).first()
    if old is None:
        raise ApiError("NOT_FOUND", "Not found.")
    if old["version"] == seen_version:
        updated = model._default_manager.filter(pk=pk, version=seen_version).update(
            version=F("version") + 1,
            updated_by=user_id,
            updated_at=timezone.now(),
            **changes,
        )
        if updated == 1:
            diff = {
                name: [old[name], changes[name]] for name in fields if old[name] != changes[name]
            }
            return SavedChange(seen_version + 1, diff)
    # Zero rows updated: someone else saved first (TR-DAT-05).
    current = model._default_manager.filter(pk=pk).values_list("version", flat=True).first()
    if current is None:
        raise ApiError("NOT_FOUND", "Not found.")
    raise ApiError(
        "VERSION_CHANGED",
        "Someone else changed this record after you loaded it.",
        current_version=current,
    )
