"""Lists: ?page_size=25&cursor=... and filters as query parameters (TR-API-02).

In a list endpoint:

    @router.get("/payments", response=PaymentPage)
    def list_payments(request, page: Query[PageParams], status: str | None = None):
        check_filters(request, allowed=["status"])
        rows = Payment.objects.all() if status is None else Payment.objects.filter(status=status)
        result = paginate(rows, page_size=page.page_size, cursor=page.cursor)
        return {"items": result.items, "next_cursor": result.next_cursor}

Rows come oldest first, ordered by (created_at, id). The cursor is the position of the last
row of the page, so rows added meanwhile never shift a page.
"""

import base64
import binascii
import uuid
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from django.db import models
from django.db.models import Q
from django.http import HttpRequest
from ninja import Field, Schema

from campus.core.errors import ApiError

DEFAULT_PAGE_SIZE = 25
MAX_PAGE_SIZE = 100
PAGE_PARAMS = ("page_size", "cursor")


class PageParams(Schema):
    """Query parameters of every list. A page_size above 100 is refused with 400."""

    page_size: int = Field(DEFAULT_PAGE_SIZE, ge=1, le=MAX_PAGE_SIZE)
    cursor: str | None = None


@dataclass
class Page:
    items: list[Any]
    next_cursor: str | None  # None on the last page


def check_filters(request: HttpRequest, allowed: Iterable[str]) -> None:
    """400 UNKNOWN_FILTER if the query string has a parameter the list does not accept."""
    known = set(allowed) | set(PAGE_PARAMS)
    unknown = sorted(name for name in request.GET if name not in known)
    if unknown:
        raise ApiError(
            "UNKNOWN_FILTER",
            "Unknown filter: " + ", ".join(unknown),
            fields=[{"name": name, "problem": "unknown filter"} for name in unknown],
        )


def encode_cursor(created_at: datetime, row_id: uuid.UUID) -> str:
    raw = f"{created_at.isoformat()}|{row_id}".encode()
    return base64.urlsafe_b64encode(raw).decode()


def decode_cursor(cursor: str) -> tuple[datetime, uuid.UUID]:
    try:
        created_at, row_id = base64.urlsafe_b64decode(cursor.encode()).decode().split("|")
        return datetime.fromisoformat(created_at), uuid.UUID(row_id)
    except (ValueError, binascii.Error, UnicodeDecodeError):
        raise ApiError(
            "MALFORMED_REQUEST",
            "The cursor is not valid. Start again without one.",
            fields=[{"name": "cursor", "problem": "not a cursor from this API"}],
        ) from None


def paginate(queryset: models.QuerySet[Any], *, page_size: int, cursor: str | None) -> Page:
    """One page of `queryset` (rows need `created_at` and `id`, as TR-DAT-01 gives)."""
    rows = queryset.order_by("created_at", "id")
    if cursor:
        created_at, row_id = decode_cursor(cursor)
        rows = rows.filter(Q(created_at__gt=created_at) | Q(created_at=created_at, id__gt=row_id))
    items = list(rows[: page_size + 1])  # one extra row tells whether a next page exists
    if len(items) <= page_size:
        return Page(items, None)
    items = items[:page_size]
    last = items[-1]
    return Page(items, encode_cursor(last.created_at, last.id))
