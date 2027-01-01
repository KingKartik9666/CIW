"""One error body for the whole API (TR-API-06) and the error codes of docs/03 §5.1.

Every refusal is raised as `ApiError("CODE", "message")`. The handlers below turn it, and
Ninja's own errors, into the same JSON body:

    {"error": {"code": ..., "message": ..., "fields": [{"name", "problem"}], "request_id": ...}}

campus/config/api.py registers the handlers with `add_error_handlers(api)`. Endpoints list
their refusals for the OpenAPI document with `ErrorOut`, e.g. `response={200: X, 409: ErrorOut}`.

TR-API-10: every 429 response carries a Retry-After header (whole seconds). An ApiError with
a 429 code must say how long to wait: `ApiError("DAILY_AI_LIMIT", "...", retry_after=120)`.
"""

import logging
import math
from collections.abc import Sequence
from typing import Any

from django.core.exceptions import RequestDataTooBig, SuspiciousOperation
from django.db import models
from django.http import Http404, HttpRequest, JsonResponse
from ninja import Field, NinjaAPI, Schema
from ninja.errors import HttpError, Throttled, ValidationError

from campus.core.renderers import ApiJSONEncoder
from campus.core.request_id import get_request_id

logger = logging.getLogger(__name__)

# docs/03 §5.1: every code and its HTTP status. §5.1 names three cases without a code
# ("malformed request", which includes a body or file above its size limit; "session
# expired"; a dependency that is unavailable); they get MALFORMED_REQUEST, SESSION_EXPIRED
# and SERVICE_UNAVAILABLE here. INTERNAL_ERROR is for a crash (500), which §5.1 does not list.
ERROR_STATUS: dict[str, int] = {
    "UNKNOWN_FILTER": 400,
    "MALFORMED_REQUEST": 400,
    "INVALID_LOGIN": 401,
    "SESSION_EXPIRED": 401,
    "FORBIDDEN": 403,
    "NOT_FOUND": 404,
    "METHOD_NOT_ALLOWED": 405,  # given by campus.core.middleware.ApiMethodNotAllowedMiddleware
    "NO_SEAT": 409,
    "VERSION_CHANGED": 409,
    "POSSIBLE_DUPLICATE": 409,
    "ALREADY_MATCHED": 409,
    "INSTALMENT_PAID": 409,
    "INVALID_TRANSITION": 409,
    "LINK_NOT_VERIFIED": 409,
    "ALREADY_ASSIGNED": 409,  # REQ-FAC-07 (lock L70)
    "DOCUMENT_MISSING": 422,
    "INTAKE_CLOSED": 422,
    "TOTAL_MISMATCH": 422,
    "BAD_ROW": 422,
    "OVER_ALLOCATED": 422,
    "NOT_SOLVABLE": 422,
    "LOAD_LIMIT": 422,
    "NOT_QUALIFIED": 422,
    "REASON_REQUIRED": 422,
    "IDEMPOTENCY_MISMATCH": 422,
    "EXPORT_TOO_LARGE": 422,  # W-19, D-55
    "LOGIN_LOCKED": 423,
    "RATE_LIMITED": 429,
    "DAILY_AI_LIMIT": 429,
    "INTERNAL_ERROR": 500,
    "SERVICE_UNAVAILABLE": 503,
}


class ApiError(Exception):
    """A refusal the client should see, e.g. `ApiError("NO_SEAT", "No seat is free")`.

    `fields` lists problems with single inputs: [{"name": "pin_code", "problem": "..."}].
    `current_version` is set only for VERSION_CHANGED (TR-API-03).
    `retry_after` (seconds) is required for a 429 code and becomes the Retry-After header
    (TR-API-10).
    The code must be in ERROR_STATUS, so a typo fails at once instead of reaching a client.
    """

    def __init__(
        self,
        code: str,
        message: str,
        *,
        fields: Sequence[dict[str, str]] = (),
        current_version: int | None = None,
        retry_after: int | None = None,
    ) -> None:
        super().__init__(f"{code}: {message}")
        self.status = ERROR_STATUS[code]
        if self.status == 429 and retry_after is None:
            raise ValueError(f"{code} needs retry_after in seconds (TR-API-10).")
        self.code = code
        self.message = message
        self.fields = list(fields)
        self.current_version = current_version
        self.retry_after = retry_after


class FieldProblem(Schema):
    name: str
    problem: str


class ErrorDetail(Schema):
    # The OpenAPI document lists the codes of docs/03 §5.1 (TR-API-06, TR-API-08).
    code: str = Field(json_schema_extra={"enum": list(ERROR_STATUS)})
    message: str
    fields: list[FieldProblem]
    request_id: str | None
    current_version: int | None = None  # only with VERSION_CHANGED (TR-API-03)


class ErrorOut(Schema):
    """The TR-API-06 body, for the OpenAPI document."""

    error: ErrorDetail


def error_body(
    code: str,
    message: str,
    fields: Sequence[dict[str, str]] = (),
    current_version: int | None = None,
) -> dict[str, Any]:
    """The TR-API-06 body, with the request id of TR-NFR-05."""
    error: dict[str, Any] = {
        "code": code,
        "message": message,
        "fields": list(fields),
        "request_id": get_request_id(),
    }
    if current_version is not None:
        error["current_version"] = current_version  # TR-API-03: the newer version number
    return {"error": error}


def error_response(
    code: str,
    message: str,
    fields: Sequence[dict[str, str]] = (),
    current_version: int | None = None,
    retry_after: int | None = None,
) -> JsonResponse:
    """The TR-API-06 body as a response. A 429 needs `retry_after` (TR-API-10)."""
    status = ERROR_STATUS[code]
    if status == 429 and retry_after is None:
        raise ValueError(f"{code} needs retry_after in seconds (TR-API-10).")
    response = JsonResponse(
        error_body(code, message, fields, current_version),
        status=status,
        encoder=ApiJSONEncoder,
    )
    if retry_after is not None:
        response["Retry-After"] = str(retry_after)
    return response


def get_or_404[M: models.Model](
    queryset: models.QuerySet[M] | models.Manager[M], **lookup: Any
) -> M:
    """TR-API-07: a missing record and another organisation's record give the same 404.

    Row-level security already hides other organisations' rows, so both cases are simply
    "no row found" here.
    """
    found = queryset.filter(**lookup).first()
    if found is None:
        raise ApiError("NOT_FOUND", "Not found.")
    return found


# --- Handlers (registered in campus/config/api.py) -------------------------------------


def add_error_handlers(api: NinjaAPI) -> None:
    """Give every error of `api` the TR-API-06 body. Ninja picks the most specific handler.

    `api.exception_handler(X)(handler)` is the decorator `@api.exception_handler(X)` written
    as a call (Ninja's type hints for add_exception_handler reject plain handlers).
    """
    api.exception_handler(ApiError)(handle_api_error)
    api.exception_handler(ValidationError)(handle_validation_error)
    api.exception_handler(HttpError)(handle_http_error)
    api.exception_handler(Http404)(handle_not_found)
    api.exception_handler(RequestDataTooBig)(handle_request_too_big)
    api.exception_handler(SuspiciousOperation)(handle_suspicious_request)
    api.exception_handler(Exception)(handle_unexpected_error)


def handle_api_error(request: HttpRequest, exc: ApiError) -> JsonResponse:
    return error_response(
        exc.code, exc.message, exc.fields, exc.current_version, retry_after=exc.retry_after
    )


# Ninja raises HttpError for a body it cannot parse (400), a missing sign-in (401), a failed
# CSRF check (403) and throttling (429, as Throttled).
_HTTP_ERROR_CODES = {
    400: ("MALFORMED_REQUEST", None),
    401: ("SESSION_EXPIRED", "Sign in first. Your session may have expired."),
    403: ("FORBIDDEN", None),
    404: ("NOT_FOUND", "Not found."),
    429: ("RATE_LIMITED", "Too many requests. Wait a moment and try again."),
}


# TR-SEC-08 counts requests per minute, so waiting a full minute is always enough.
FULL_RATE_WINDOW_SECONDS = 60


def handle_http_error(request: HttpRequest, exc: HttpError) -> JsonResponse:
    if isinstance(exc.__cause__, ApiError):
        # Ninja wraps an error of the body parser in HttpError(400); our parser's own
        # refusal (campus/core/parser.py) names the field, so it is shown as it is.
        return handle_api_error(request, exc.__cause__)
    code, message = _HTTP_ERROR_CODES.get(exc.status_code, ("MALFORMED_REQUEST", None))
    retry_after = None
    if exc.status_code == 429:
        # TR-API-10: Throttled.wait is the throttle's own answer (campus/core/throttles.py).
        wait = exc.wait if isinstance(exc, Throttled) else None
        retry_after = math.ceil(wait) if wait else FULL_RATE_WINDOW_SECONDS
    return error_response(code, message or str(exc.message), retry_after=retry_after)


def field_name(loc: Sequence[Any]) -> str:
    """Name of the input a validation error is about.

    Ninja's `loc` starts with the source, then for a body the argument name:
    ("body", "payload", "note") -> "note"; ("query", "page_size") -> "page_size";
    ("header", "If-Match") -> "If-Match"; nested: ("body", "payload", "items", 0) -> "items.0".
    """
    parts = list(loc[2:]) if loc and loc[0] == "body" and len(loc) > 2 else list(loc[1:])
    return ".".join(str(part) for part in parts) or str(loc[0])


def handle_validation_error(request: HttpRequest, exc: ValidationError) -> JsonResponse:
    """Schema validation failed (TR-SEC-05): 400, one entry per wrong input."""
    fields = [{"name": field_name(item["loc"]), "problem": item["msg"]} for item in exc.errors]
    return error_response("MALFORMED_REQUEST", "Some inputs are not valid.", fields)


def handle_not_found(request: HttpRequest, exc: Http404) -> JsonResponse:
    return error_response("NOT_FOUND", "Not found.")


def handle_request_too_big(request: HttpRequest, exc: RequestDataTooBig) -> JsonResponse:
    """docs/03 §5.1: a body above its size limit is a malformed request (400), not a crash.

    Django raises RequestDataTooBig when a body is larger than
    settings.DATA_UPLOAD_MAX_MEMORY_SIZE (2.5 MB by default). Uploaded files do not count
    towards it; they have their own 10 MB check (campus/core/files.py).
    """
    return error_response("MALFORMED_REQUEST", "The request body is larger than the limit.")


def handle_suspicious_request(request: HttpRequest, exc: SuspiciousOperation) -> JsonResponse:
    """docs/03 §5.1: a request Django refuses to read is malformed (400), not a crash.

    Django raises a SuspiciousOperation while reading such a request, for example
    TooManyFieldsSent for a form with more than settings.DATA_UPLOAD_MAX_NUMBER_FIELDS
    fields. RequestDataTooBig is one of them too; Ninja picks its own handler above
    because it is more specific. Only the class name is logged, never the request's
    content (TR-SEC-15).
    """
    logger.warning("Malformed request refused: %s", type(exc).__name__)
    return error_response("MALFORMED_REQUEST", "The request could not be read.")


def handle_unexpected_error(request: HttpRequest, exc: Exception) -> JsonResponse:
    """A crash: log it with the request id and give no details to the client.

    The 500 status makes OrganizationMiddleware roll the request transaction back.
    """
    logger.exception("Unhandled error", exc_info=exc)
    return error_response("INTERNAL_ERROR", "Something went wrong. Quote the request id.")


# --- Django-level views for URLs outside the Ninja API (settings in campus/config/urls.py)


def not_found_view(request: HttpRequest, exception: Exception) -> JsonResponse:
    return error_response("NOT_FOUND", "Not found.")


def server_error_view(request: HttpRequest) -> JsonResponse:
    return error_response("INTERNAL_ERROR", "Something went wrong. Quote the request id.")
