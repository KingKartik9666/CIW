"""What the OpenAPI document at /api/v1/openapi.json says beyond each route's own decorator
(TR-API-08; Swagger UI at /api/v1/docs is the demo's interface with the admin site, L-01).

- DESCRIPTION and TAGS: the API's scope, how to sign in, and one tag per app, in the order
  core, accounts, then the modules.
- document_shared_parts(api, document): every endpoint shares some refusals because of the
  machinery around it, not its own code. They are added to each operation unless the route
  already lists them itself:
  - 400 MALFORMED_REQUEST: any input, a NUL character in the path or a cookie, a body that
    is too large (TR-SEC-05);
  - 401 SESSION_EXPIRED: not signed in (every endpoint but the public sign-in);
  - 403 FORBIDDEN: the role is not allowed (TR-SEC-03), or the CSRF check failed on POST,
    PUT, PATCH and DELETE (TR-SEC-05);
  - 429 RATE_LIMITED with Retry-After (TR-SEC-08, TR-API-10).
  Every error response points at the one error body (TR-API-06) and names the docs/03 §5.1
  codes of its status. The security of each operation is the session cookie and, on POST,
  PUT, PATCH and DELETE, the CSRF header: what Permission really checks (TR-SEC-03, TR-SEC-05).
"""

from collections.abc import Iterator
from http import HTTPStatus
from typing import Any

from ninja import NinjaAPI
from ninja.operation import Operation

from campus.accounts.permissions import Capability, Permission
from campus.core.errors import ERROR_STATUS, ErrorOut

DESCRIPTION = """\
The API of Campus Intelligence: the P0 scope of the AI Mill Campus Intelligence PRD
(docs/02 §1) for one institution per organisation: Admissions Desk (CI-M1), Campus Finance
(CI-M4), TimeTable (CI-M2), Faculty Intelligence (CI-M7, P0 subset) and ParentConnect (CI-M3,
P0 subset), on a shared foundation of accounts, roles, organisation isolation and audit.
This page and the Django admin site at /admin/ are the user interface of this build (L-01).

**Sign in** with `POST /api/v1/auth/login` (organisation ID, email and password). The
session cookie then goes with every request. POST, PUT, PATCH and DELETE also need the
`X-CSRFToken` header; this page adds it to every request it sends (TR-SEC-05). Signing in
changes the token, so reload this page once after signing in.

**Errors** all use one body, `{"error": {"code", "message", "fields", "request_id"}}`, with
the codes of docs/03 §5.1 (TR-API-06). A 429 says how long to wait in `Retry-After`
(TR-API-10). Times carry their offset, for example `2026-12-12T18:00:00+05:30` (TR-API-09).
Lists take `page_size` (up to 100) and `cursor` (TR-API-02).
"""

# One tag per app, in this order on the Swagger page. Each router sets its app's tag.
TAGS = [
    {"name": "core", "description": "Approvals, jobs, audit history, master data import, files"},
    {"name": "accounts", "description": "Sign-in, the signed-in user, user accounts"},
    {"name": "admissions", "description": "Admissions Desk (CI-M1)"},
    {"name": "finance", "description": "Campus Finance (CI-M4)"},
    {"name": "faculty", "description": "Faculty Intelligence (CI-M7)"},
    {"name": "timetable", "description": "TimeTable (CI-M2)"},
    {"name": "comms", "description": "ParentConnect (CI-M3)"},
]

UNSAFE_METHODS = {"post", "put", "patch", "delete"}
ERROR_SCHEMA_REF = "#/components/schemas/ErrorOut"
SECURITY_SCHEMES = {
    "session": {
        "type": "apiKey",
        "in": "cookie",
        "name": "sessionid",
        "description": "Django's session cookie, set by POST /api/v1/auth/login (TR-SEC-01).",
    },
    "csrf": {
        "type": "apiKey",
        "in": "header",
        "name": "X-CSRFToken",
        "description": "Django's CSRF token, on POST, PUT, PATCH and DELETE (TR-SEC-05). "
        "This page sends it for you; reload the page after signing in.",
    },
}


def operations(api: NinjaAPI) -> Iterator[Operation]:
    """Every operation of the API (the walk Ninja itself uses to build the document)."""
    for bound_router in api._get_bound_routers():
        for path_view in bound_router.path_operations.values():
            yield from path_view.operations


def operation_id(api: NinjaAPI, operation: Operation) -> str:
    return operation.operation_id or api.get_openapi_operation_id(operation)


def capability(operation: Operation) -> Capability:
    """The capability the operation declares; UNDECLARED when it declares none (TR-SEC-03)."""
    callbacks = list(operation.auth_callbacks)
    if len(callbacks) == 1 and isinstance(callbacks[0], Permission):
        return callbacks[0].capability
    return Capability.UNDECLARED


def shared_error_statuses(declared: Capability, method: str) -> list[int]:
    """The refusals every endpoint with this capability and method can give (module docstring)."""
    statuses = [400]
    if declared != Capability.PUBLIC:
        statuses.append(401)
    if declared not in (Capability.PUBLIC, Capability.SIGNED_IN) or method in UNSAFE_METHODS:
        statuses.append(403)
    statuses.append(429)
    return statuses


def error_codes(status: int) -> list[str]:
    return [code for code, code_status in ERROR_STATUS.items() if code_status == status]


def error_response(status: int) -> dict[str, Any]:
    response: dict[str, Any] = {
        "description": HTTPStatus(status).phrase,
        "content": {"application/json": {"schema": {"$ref": ERROR_SCHEMA_REF}}},
    }
    if status == 429:
        response["headers"] = {
            "Retry-After": {
                "description": "Seconds to wait before trying again (TR-API-10).",
                "schema": {"type": "integer"},
            }
        }
    return response


def security(declared: Capability, method: str) -> list[dict[str, list[str]]]:
    """The security requirement of one operation, as Permission checks it."""
    schemes: dict[str, list[str]] = {} if declared == Capability.PUBLIC else {"session": []}
    if method in UNSAFE_METHODS:
        schemes["csrf"] = []
    return [schemes] if schemes else []


def document_shared_parts(api: NinjaAPI, document: dict[str, Any]) -> None:
    """Add the shared refusals and the real security requirement to every operation."""
    by_id = {operation_id(api, operation): operation for operation in operations(api)}
    for path_item in document["paths"].values():
        for method, details in path_item.items():
            declared = capability(by_id[details["operationId"]])
            responses = details["responses"]
            for status in shared_error_statuses(declared, method):
                responses.setdefault(status, error_response(status))
            for status, response in responses.items():
                if int(status) >= 400 and response["description"] == HTTPStatus(status).phrase:
                    codes = ", ".join(error_codes(int(status)))
                    response["description"] += f". Error body (TR-API-06); code: {codes}."
            details["security"] = security(declared, method)
    components = document["components"]
    components["securitySchemes"] = SECURITY_SCHEMES
    error_schema = ErrorOut.model_json_schema(ref_template="#/components/schemas/{model}")
    components["schemas"].update(error_schema.pop("$defs"))
    components["schemas"]["ErrorOut"] = error_schema
