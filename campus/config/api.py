"""The one API of the project, mounted at /api/v1 (TR-API-01).

Swagger UI is at /api/v1/docs and the OpenAPI document at /api/v1/openapi.json (TR-API-08).
Every app's router is mounted here once (decision note 001, call 18); an app adds its
endpoints to the router in its own api.py.

- auth: TR-SEC-03, deny by default. An endpoint that does not declare
  `auth=Permission(...)` gets the default below, which refuses every request.
  tests/integration/accounts/test_routes.py fails if any route has no declaration.
  Permission is a session-cookie check, so it also runs Django's CSRF check on POST, PUT,
  PATCH and DELETE (TR-SEC-05); it stays on the NinjaAPI itself so that Swagger sends the
  CSRF token.
- throttle: 120 requests a minute per user (TR-SEC-08, campus/core/throttles.py).
- renderer: times in JSON carry their offset (TR-API-09, campus/core/renderers.py).
- parser: text holding the NUL character is refused with 400 (TR-SEC-05,
  campus/core/parser.py).
- add_error_handlers: every error gets the one body of TR-API-06 (campus/core/errors.py).
"""

import uuid
from typing import Any

from django.http import HttpRequest
from ninja import NinjaAPI
from ninja.openapi.schema import OpenAPISchema

from campus.accounts import selectors as accounts_selectors
from campus.accounts.api import router as accounts_router
from campus.accounts.permissions import Capability, Permission, Scope, scopes_for, signed_in_user
from campus.admissions.api import router as admissions_router
from campus.comms.api import router as comms_router
from campus.config import openapi
from campus.core import api as core_api
from campus.core.audit import AuditReading
from campus.core.errors import add_error_handlers
from campus.core.parser import ApiParser
from campus.core.renderers import ApiJSONRenderer
from campus.core.throttles import API_THROTTLES
from campus.faculty.api import router as faculty_router
from campus.finance.api import router as finance_router
from campus.timetable.api import router as timetable_router


class CampusApi(NinjaAPI):
    """The project's NinjaAPI: its OpenAPI document also lists the refusals every endpoint
    shares and the security Permission really checks (campus/config/openapi.py)."""

    def get_openapi_schema(
        self, *, path_prefix: str | None = None, path_params: dict[str, Any] | None = None
    ) -> OpenAPISchema:
        document = super().get_openapi_schema(path_prefix=path_prefix, path_params=path_params)
        openapi.document_shared_parts(self, document)
        return document


api = CampusApi(
    title="Campus Intelligence API",
    version="1",
    description=openapi.DESCRIPTION,
    openapi_extra={"tags": openapi.TAGS},
    urls_namespace="api-v1",
    docs_url="/docs",
    auth=Permission(Capability.UNDECLARED),
    throttle=API_THROTTLES,
    renderer=ApiJSONRenderer(),
    parser=ApiParser(),
)
add_error_handlers(api)

api.add_router("", accounts_router)

# TR-SEC-03: core may not import accounts (decision note 001), so the permission of the core
# endpoints is declared here, router by router (campus/core/api.py).
# Any signed-in user; each endpoint then checks the rest itself (the approver's role, the
# owner of a file link, the starter of a job).
api.add_router("/", core_api.router, auth=Permission(Capability.SIGNED_IN))
api.add_router("/", core_api.audit_router, auth=Permission(Capability.AUDIT_READ))
api.add_router("/", core_api.audit_export_router, auth=Permission(Capability.EXPORT))
api.add_router("/", core_api.imports_router, auth=Permission(Capability.MASTER_DATA_IMPORT))
api.add_router("/", core_api.settings_router, auth=Permission(Capability.SETTINGS_VIEW))

# Module routers, in the module order of decision note 001 (lowest first). They are mounted
# without a permission, so an endpoint that does not declare its own is refused (TR-SEC-03).
api.add_router("", finance_router)
api.add_router("", admissions_router)
api.add_router("", faculty_router)
api.add_router("", timetable_router)
api.add_router("", comms_router)


def audit_reading(request: HttpRequest) -> AuditReading:
    """docs/02 §3 "Read the audit history": the plain ✔ (Scope.ALL) reads changed values and
    reasons of every row; the system admin's ✔ excludes payment and document content, so it
    reads them only for the allow-listed object types (campus.core.audit.shows_content)."""
    scopes = scopes_for(signed_in_user(request), Capability.AUDIT_READ)
    if Scope.ALL in scopes:
        return AuditReading.FULL
    if Scope.NO_PAYMENT_OR_DOCUMENT_CONTENT in scopes:
        return AuditReading.LIMITED
    return AuditReading.NONE


core_api.audit_reading = audit_reading


def audit_actor_names(user_ids: list[uuid.UUID]) -> dict[uuid.UUID, str]:
    """S8-6: the full name of each user of the organisation; a blank name is left out, so
    the history shows null for it (ruling R34)."""
    contacts = accounts_selectors.user_contacts(user_ids)
    return {user_id: c.full_name for user_id, c in contacts.items() if c.full_name.strip()}


# W-17 (L-25): the office filter of the audit history is the role a user holds today.
core_api.audit_office_actor_ids = accounts_selectors.user_ids_with_role
core_api.audit_actor_names = audit_actor_names
