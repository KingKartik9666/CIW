"""Request middleware: request id (TR-NFR-05), organisation (TR-DAT-06, TR-DAT-07), the
error body of a wrong method on an API route (TR-API-06) and the NUL check of the path and
cookies (TR-SEC-05)."""

from collections.abc import Callable
from zoneinfo import ZoneInfo

from django.db import transaction
from django.http import HttpRequest, HttpResponse
from django.utils import timezone

from campus.core.errors import error_response
from campus.core.models import Organization
from campus.core.parser import NUL, NUL_PROBLEM, field_with_nul
from campus.core.request_id import REQUEST_ID_HEADER, choose_request_id, set_request_id
from campus.core.tenancy import SESSION_ORG_KEY, set_current_org

# TR-API-01: every API route is under this path. The admin site (admin/) is not.
API_PATH_PREFIX = "/api/v1/"


class RequestIdMiddleware:
    """TR-NFR-05: one id per request, read from the X-Request-ID header or made here.

    The id is put on the request, into every log line (RequestIdFilter) and into the
    response header, so a client can quote it when reporting a problem. It is not cleared
    after the response, so the server's access-log line for this request carries it too;
    the next request served on the same thread sets its own id first.
    """

    def __init__(self, get_response: Callable[[HttpRequest], HttpResponse]) -> None:
        self.get_response = get_response

    def __call__(self, request: HttpRequest) -> HttpResponse:
        request_id = choose_request_id(request.headers.get(REQUEST_ID_HEADER))
        request.request_id = request_id  # type: ignore[attr-defined]
        set_request_id(request_id)
        response = self.get_response(request)
        response[REQUEST_ID_HEADER] = request_id
        return response


class ApiMethodNotAllowedMiddleware:
    """TR-API-06, docs/03 §5.1 (405 METHOD_NOT_ALLOWED): a route called with a method it does
    not take gets the one error body, like every other API error.

    Django Ninja answers a wrong method itself with a plain-text HttpResponseNotAllowed. It
    returns that response instead of raising an exception, so the API's exception handlers
    (campus/core/errors.py) never see it; this middleware replaces it afterwards. Only paths
    under /api/v1/ are changed: the admin site keeps Django's own pages. The Allow header,
    which lists the methods the route takes, is kept.
    """

    def __init__(self, get_response: Callable[[HttpRequest], HttpResponse]) -> None:
        self.get_response = get_response

    def __call__(self, request: HttpRequest) -> HttpResponse:
        response = self.get_response(request)
        if response.status_code != 405 or not request.path_info.startswith(API_PATH_PREFIX):
            return response
        allowed = response.get("Allow", "")
        error = error_response(
            "METHOD_NOT_ALLOWED",
            f"This route does not take {request.method}. It takes: {allowed}.",
        )
        error["Allow"] = allowed
        return error


class NulCharacterMiddleware:
    """TR-SEC-05, docs/03 §5.1: a request whose path (sent as %00) or cookies hold the NUL
    character is refused with 400 MALFORMED_REQUEST before anything reads the database.

    PostgreSQL text cannot store NUL: a session cookie holding it would crash the session
    lookup (500) on every page. Bodies, query strings and forms of the API are checked by
    its parser (campus/core/parser.py); Ninja hands path values such as {kind} to the
    endpoint without a parser, and cookies are read before any route, so both are checked
    here. Sits before SessionMiddleware.
    """

    def __init__(self, get_response: Callable[[HttpRequest], HttpResponse]) -> None:
        self.get_response = get_response

    def __call__(self, request: HttpRequest) -> HttpResponse:
        name = None
        if NUL in request.path_info:
            name = "path"
        elif field_with_nul(request.COOKIES) is not None:
            name = "cookie"
        if name is not None:
            return error_response(
                "MALFORMED_REQUEST",
                "Some inputs are not valid.",
                [{"name": name, "problem": NUL_PROBLEM}],
            )
        return self.get_response(request)


class OrganizationMiddleware:
    """TR-DAT-06, TR-DAT-07: each request runs in one transaction that knows its organisation.

    The organisation comes from the server-side session (written at sign-in), never from
    the request body. With no signed-in organisation, `app.org_id` is set to "none", so
    business tables show nothing.

    Why this middleware opens the transaction instead of ATOMIC_REQUESTS: ATOMIC_REQUESTS
    wraps only the view, but the signed-in user is read from `app_user` (a table under
    row-level security) before and around the view, and `SET LOCAL` only works inside a
    transaction. So the transaction starts here, before anything reads a business table.

    A response with status 500 or above rolls the transaction back, so a crash leaves no
    half-finished writes. 4xx responses commit: a refusal may have written an audit row
    that must stay (REQ-GEN-05, T-07, T-13).

    For the request, Django's current time zone is the organisation's (TR-DAT-03), so the
    API writes times with that offset (TR-API-09, campus/core/renderers.py).
    """

    def __init__(self, get_response: Callable[[HttpRequest], HttpResponse]) -> None:
        self.get_response = get_response

    def __call__(self, request: HttpRequest) -> HttpResponse:
        org_id = request.session.get(SESSION_ORG_KEY)
        request.org_id = org_id  # type: ignore[attr-defined]
        with transaction.atomic():
            set_current_org(org_id)
            timezone.activate(organization_time_zone(org_id))
            try:
                response = self.get_response(request)
            finally:
                timezone.deactivate()
            if response.status_code >= 500:
                transaction.set_rollback(True)
        return response


def organization_time_zone(org_id: str | None) -> ZoneInfo:
    """The time zone of the request's organisation; UTC when nobody is signed in."""
    name = None
    if org_id:
        # Row-level security lets the transaction read only its own organisation.
        rows = Organization.objects.filter(pk=org_id).values_list("time_zone", flat=True)
        name = rows.first()
    return ZoneInfo(name or "UTC")
