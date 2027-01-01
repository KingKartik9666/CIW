from django.contrib import admin
from django.http import HttpRequest, HttpResponse
from django.urls import include, path

from campus.config.api import api
from campus.web.views import static_file


def no_icon(request: HttpRequest) -> HttpResponse:
    """Browser run 3, C12: the admin site's pages name no icon, so the browser asks for
    /favicon.ico; it gets 204 and no body instead of a 404 (REQ-GEN-14)."""
    return HttpResponse(status=204)


urlpatterns = [
    path("api/v1/", api.urls),  # TR-API-01, TR-API-08
    path("admin/", admin.site.urls),
    # REQ-GEN-14: the website's pages, which call the API from the browser (campus/web).
    path("app/", include("campus.web.urls")),
    # STATIC_URL: campus/web/static, and under admin/ and ninja/ the admin site's and Swagger
    # UI's own files (campus.web.views.static_file; L-24).
    path("static/<path:path>", static_file),
    path("favicon.ico", no_icon),  # C12
]

# TR-API-06: unknown URLs and crashes outside the API's own handlers get the same JSON body.
handler404 = "campus.core.errors.not_found_view"
handler500 = "campus.core.errors.server_error_view"
