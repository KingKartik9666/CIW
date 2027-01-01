"""Pages of the website (REQ-GEN-14; owner decision of 29 Dec 2026, campus/web/CLAUDE.md).

A page is a shell. Its template holds no personal or business data; the browser reads every
fact from /api/v1 with the session cookie (static/web/app.js). No view here reads a table,
and campus.web imports no other campus app. Each page sets the CSRF cookie that app.js
copies into the X-CSRFToken header (TR-SEC-05), and answers only GET and HEAD.
"""

from pathlib import Path

from django.apps import apps
from django.conf import settings
from django.core.exceptions import SuspiciousFileOperation
from django.http import Http404, HttpRequest, HttpResponse
from django.http.response import HttpResponseBase
from django.shortcuts import render
from django.views.decorators.csrf import ensure_csrf_cookie
from django.views.decorators.http import require_safe
from django.views.static import serve

STATIC_FOLDER = Path(__file__).resolve().parent / "static"

# Installed apps whose own static folder is served too, at /static/<app>/...: the admin
# site's files and Swagger UI's (L-01 keeps both; L-24).
APPS_WITH_FILES = ("admin", "ninja")

# Screens of PRD section 9 whose modules are not part of this build (L-07), and CI-S10's
# public form, which this build does not have (L-10): the page says so and nothing more.
NOT_IN_BUILD = {
    "policy-answer": "Policy answer",  # CI-S7
    "room-calendar": "Room calendar and requests",  # CI-S11
    "opening-shortlist": "Opening and shortlist",  # CI-S12
    "application-form": "Public application form",  # CI-S10 (L-10)
}


@require_safe
@ensure_csrf_cookie
def page(request: HttpRequest, template: str) -> HttpResponse:
    """A page whose template needs nothing from the server (urls.py names the template)."""
    return render(request, template)


@require_safe
@ensure_csrf_cookie
def login(request: HttpRequest) -> HttpResponse:
    """The sign-in page. The organisation field is filled from CAMPUS_WEB_ORG_ID when set."""
    return render(request, "web/login.html", {"organization_id": settings.CAMPUS_WEB_ORG_ID})


@require_safe
@ensure_csrf_cookie
def not_in_build(request: HttpRequest, screen: str) -> HttpResponse:
    if screen not in NOT_IN_BUILD:
        raise Http404
    return render(request, "web/not_in_build.html", {"title": NOT_IN_BUILD[screen]})


@require_safe
def static_file(request: HttpRequest, path: str) -> HttpResponseBase:
    """The files of campus/web/static, at STATIC_URL, and under admin/ and ninja/ the files of
    that app's own static folder. Demo scale: a production setup would let a web server or
    WhiteNoise serve them (L-24).

    A path that leads outside the folder (`../`, a backslash, a drive) makes Django's
    `serve` refuse with SuspiciousFileOperation; it is answered like any missing file.
    """
    folder = STATIC_FOLDER
    app = path.split("/")[0]
    if app in APPS_WITH_FILES:
        folder = Path(apps.get_app_config(app).path) / "static"
    try:
        return serve(request, path, document_root=str(folder))
    except SuspiciousFileOperation:
        raise Http404 from None
