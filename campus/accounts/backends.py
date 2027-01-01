"""Authentication backend (REQ-GEN-03, TR-SEC-01)."""

from django.contrib.auth.backends import ModelBackend


class OrganizationEmailBackend(ModelBackend):
    """Django's standard email-and-password check, run inside one organisation.

    Email is unique per organisation, not globally (docs/03 §3.2 `app_user`). The user
    table is under row-level security, so the lookup by email only sees users of the
    organisation set for the current transaction (campus.core.tenancy.set_current_org).
    The sign-in service must therefore set the organisation before calling
    `django.contrib.auth.authenticate()`. Loading the signed-in user on later requests
    works the same way, because OrganizationMiddleware sets the organisation first.
    """
