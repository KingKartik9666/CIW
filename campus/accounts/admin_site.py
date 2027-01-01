"""The Django admin site (L-01 demo surface; docs/03 §5.2 note "Users"; TR-SEC-01).

Who gets in: Django's AdminSite.has_permission lets a user in only when `user.is_active`
and `user.is_staff` are both True. In this project `is_staff` is True only for a system
admin, and `is_active` is False for a disabled user or one whose access end date has passed
(campus/accounts/models.py). Every other role is refused on every admin page (TR-SEC-03).

Signing in: the admin site's own sign-in form follows the rules of POST /auth/login
(TR-SEC-01, TR-SEC-02, decision note 005): organisation ID, email and password, the same
lockout, the same refusal messages and the same audit rows, because it calls the same
service, `services.sign_in`. Any other role with the right password gets the same message
as a wrong password and no session, so the form never reveals that an account exists.
Signing out is audited like POST /auth/logout.

Rate limit (TR-SEC-08, ruling K-110): at most 120 sign-in POSTs a minute from one address
(campus/core/throttles.py PerAddressThrottle). Over it the answer is 429 with Retry-After
(TR-API-10) and the form does not run, so nothing is tried and no failure is counted. Showing
the sign-in page (GET) is not counted.
"""

import math
from typing import Any

from django import forms
from django.contrib import admin
from django.contrib.auth.forms import AuthenticationForm
from django.core.exceptions import ValidationError
from django.http import HttpRequest, HttpResponse
from django.template.response import TemplateResponse
from django.utils import timezone

from campus.accounts import services
from campus.accounts.models import User
from campus.core.throttles import USER_RATE, PerAddressThrottle


class AdminSignInForm(AuthenticationForm):
    """The admin site's sign-in form: organisation ID, email ("username") and password."""

    organization_id = forms.UUIDField(label="Organisation ID")
    field_order = ["organization_id", "username", "password"]

    def clean(self) -> dict[str, Any]:
        organization_id = self.cleaned_data.get("organization_id")
        email = self.cleaned_data.get("username")
        password = self.cleaned_data.get("password")
        if organization_id is None or not email or not password:
            return self.cleaned_data  # the field at fault already shows its own error
        assert self.request is not None  # Django's LoginView always passes the request
        try:
            self.user_cache = services.sign_in(
                self.request,
                organization_id=organization_id,
                email=email,
                password=password,
                now=timezone.now(),
                admin_site=True,
            )
        except services.SignInRefused as refusal:
            raise ValidationError(services.REFUSAL_MESSAGES[refusal.code]) from refusal
        return self.cleaned_data


class CampusAdminSite(admin.AdminSite):
    site_header = "Campus Intelligence administration"
    site_title = "Campus Intelligence"
    login_form = AdminSignInForm
    # Django's own sign-in page shows only the email and password fields.
    login_template = "accounts/admin_login.html"

    def login(
        self, request: HttpRequest, extra_context: dict[str, Any] | None = None
    ) -> HttpResponse:
        """TR-SEC-08 (ruling K-110): a sign-in POST over the limit is refused before the form."""
        if request.method == "POST":
            # One object per request: it keeps this request's count between the two calls.
            throttle = PerAddressThrottle(USER_RATE)
            if not throttle.allow_request(request):
                seconds = math.ceil(throttle.wait())
                response = HttpResponse(
                    f"Too many sign-in attempts. Wait {seconds} seconds and try again.",
                    status=429,
                    content_type="text/plain; charset=utf-8",
                )
                response["Retry-After"] = str(seconds)  # TR-API-10
                return response
        return super().login(request, extra_context)

    def logout(
        self, request: HttpRequest, extra_context: dict[str, Any] | None = None
    ) -> TemplateResponse:
        """REQ-GEN-05: signing out here is recorded like POST /auth/logout."""
        if request.method == "POST" and isinstance(request.user, User):
            services.sign_out(request, request.user)
        return super().logout(request, extra_context)
