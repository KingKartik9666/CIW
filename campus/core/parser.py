"""The API's input parser: refuses text holding the NUL character (TR-SEC-05, docs/03 §5.1).

PostgreSQL text and jsonb columns cannot store U+0000 (NUL). A JSON string may hold it, and
a value that reached the database would make the driver raise and the request answer 500.
So `ApiParser`, set on the NinjaAPI in campus/config/api.py, checks every JSON body (at any
depth), query string and form of every /api/v1/ route before a schema or an endpoint sees
it, and refuses NUL with 400 MALFORMED_REQUEST naming the field. Other places where text
can come in check it themselves: the path and cookies (campus.core.middleware), the
Idempotency-Key header (campus.core.idempotency) and an imported CSV file
(campus.core.imports).
"""

from typing import Any

from django.http import HttpRequest
from django.utils.datastructures import MultiValueDict
from ninja.parser import Parser

from campus.core.errors import ApiError

NUL = "\x00"
NUL_PROBLEM = "must not contain the NUL character (U+0000)"


def field_with_nul(value: Any, name: str = "") -> str | None:
    """The name of the first field whose text (or key) holds NUL, or None.

    Nested fields are named like validation errors: {"items": [{"note": ...}]} -> "items.0.note".
    """
    if isinstance(value, str):
        return name if NUL in value else None
    if isinstance(value, dict):
        children = [(str(key), item) for key, item in value.items()]
    elif isinstance(value, list):
        children = [(str(index), item) for index, item in enumerate(value)]
    else:
        return None  # numbers, true/false, null and uploaded files hold no text to store
    for key, item in children:
        child_name = f"{name}.{key}" if name else key
        if NUL in key:
            return child_name
        found = field_with_nul(item, child_name)
        if found is not None:
            return found
    return None


def refuse_nul(data: Any) -> None:
    """400 MALFORMED_REQUEST naming the first field that holds NUL."""
    name = field_with_nul(data)
    if name is not None:
        raise ApiError(
            "MALFORMED_REQUEST",
            "Some inputs are not valid.",
            fields=[{"name": name or "body", "problem": NUL_PROBLEM}],
        )


class ApiParser(Parser):
    """Ninja's JSON and form parser, plus the NUL check above.

    Ninja turns any error of `parse_body` into a plain 400 (HttpError) and keeps the
    original error as its cause; campus.core.errors.handle_http_error shows that ApiError,
    so the client still learns which field was wrong.
    """

    def parse_body(self, request: HttpRequest) -> dict[str, Any]:
        data = super().parse_body(request)
        refuse_nul(data)
        return data

    def parse_querydict(
        self, data: MultiValueDict[str, Any], list_fields: list[str], request: HttpRequest
    ) -> dict[str, Any]:
        result = super().parse_querydict(data, list_fields, request)
        refuse_nul(result)
        return result
