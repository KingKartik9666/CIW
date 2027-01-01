"""Strict CORS allow-list (TR-SEC-05).

A browser page from another origin may call the API only if its origin is listed in
settings.CORS_ALLOWED_ORIGINS (empty by default: no other origin may). For a listed origin
this middleware answers the browser's preflight (OPTIONS) request and adds the
Access-Control-* headers; for any other origin it adds nothing, so the browser blocks it.
"""

from collections.abc import Callable

from django.conf import settings
from django.http import HttpRequest, HttpResponse
from django.utils.cache import patch_vary_headers

ALLOWED_METHODS = "GET, POST, PUT, PATCH, DELETE"
ALLOWED_HEADERS = "Content-Type, X-CSRFToken, If-Match, Idempotency-Key, X-Request-ID"


class CorsMiddleware:
    def __init__(self, get_response: Callable[[HttpRequest], HttpResponse]) -> None:
        self.get_response = get_response

    def __call__(self, request: HttpRequest) -> HttpResponse:
        origin = request.headers.get("Origin")
        allowed = origin is not None and origin in settings.CORS_ALLOWED_ORIGINS
        is_preflight = (
            request.method == "OPTIONS" and "Access-Control-Request-Method" in request.headers
        )
        if allowed and is_preflight:
            response = HttpResponse(status=204)
            response["Access-Control-Allow-Methods"] = ALLOWED_METHODS
            response["Access-Control-Allow-Headers"] = ALLOWED_HEADERS
            response["Access-Control-Max-Age"] = "600"
        else:
            response = self.get_response(request)
        if allowed:
            response["Access-Control-Allow-Origin"] = str(origin)
            response["Access-Control-Allow-Credentials"] = "true"  # the session cookie
        patch_vary_headers(response, ["Origin"])
        return response
