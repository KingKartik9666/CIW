"""The request id (TR-NFR-05): one id per request, in every log line, error body and audit event.

The id lives in a ContextVar, which keeps a separate value for each thread and each
asyncio task, so two requests served at the same time never see each other's id.
"""

import logging
import re
import uuid
from contextvars import ContextVar

REQUEST_ID_HEADER = "X-Request-ID"

# None outside a request (worker start-up, management commands).
_request_id: ContextVar[str | None] = ContextVar("request_id", default=None)

# An id sent by the client is reused only if it is short and plain, so it is safe to log.
_SAFE_ID = re.compile(r"^[A-Za-z0-9._-]{1,64}$")


def get_request_id() -> str | None:
    """The id of the request being served, or None outside a request."""
    return _request_id.get()


def choose_request_id(incoming: str | None) -> str:
    """Keep the client's id if it is safe to log, otherwise make a new one."""
    if incoming and _SAFE_ID.match(incoming):
        return incoming
    return uuid.uuid4().hex


def set_request_id(value: str | None) -> None:
    """Set the id for the request being served on this thread."""
    _request_id.set(value)


class RequestIdFilter(logging.Filter):
    """Adds `request_id` to every log record (attached to the handler in settings.LOGGING)."""

    def filter(self, record: logging.LogRecord) -> bool:
        record.request_id = get_request_id()
        return True
