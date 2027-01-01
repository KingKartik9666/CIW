"""Which organisation the current database transaction works for (REQ-GEN-02, TR-DAT-06, TR-DAT-07).

Row-level security policies compare each row's organisation with the PostgreSQL setting
`app.org_id`. These functions set it for one transaction only, like `SET LOCAL`: when the
transaction ends the setting is gone, so a reused connection never carries an
organisation into the next request or job.

Web requests: OrganizationMiddleware calls `set_current_org` with the session's organisation.
Worker jobs, seeds and tests: `with org_transaction(org_id): ...`.
"""

import uuid
from collections.abc import Iterator
from contextlib import contextmanager

from django.db import connection, transaction

from campus.core.models import Organization

# Session key that holds the signed-in user's organisation id (written at sign-in).
SESSION_ORG_KEY = "org_id"


def current_org_id() -> uuid.UUID | None:
    """The organisation set for the current transaction (`app.org_id`), or None."""
    with connection.cursor() as cursor:
        cursor.execute("SELECT current_setting('app.org_id', true)")
        row = cursor.fetchone()
    # NULL when never set on this connection, '' when set to "none" or after a transaction
    # that set it has ended.
    value = row[0] if row else None
    return uuid.UUID(value) if value else None


def system_user_id(organization_id: uuid.UUID) -> uuid.UUID:
    """The organisation's system user (TR-DAT-01): the id that jobs, schedules, event
    handlers and other system actions write in created_by / updated_by. Call it inside a
    transaction set to that organisation (row-level security)."""
    return Organization.objects.values_list("system_user_id", flat=True).get(pk=organization_id)


def set_current_org(org_id: uuid.UUID | str | None) -> None:
    """Set `app.org_id` until the end of the current transaction.

    None means "no organisation": business tables then show no rows and accept no writes.
    Must run inside `transaction.atomic()`; outside a transaction the setting would end
    after this one statement, so that is refused.
    """
    if not connection.in_atomic_block:
        raise RuntimeError("set_current_org() must run inside transaction.atomic().")
    value = "" if org_id is None else str(uuid.UUID(str(org_id)))
    with connection.cursor() as cursor:
        # set_config(..., true) is SET LOCAL in function form; unlike SET it accepts a
        # query parameter, so the id is never pasted into the SQL text (TR-SEC-05).
        cursor.execute("SELECT set_config('app.org_id', %s, true)", [value])


@contextmanager
def org_transaction(org_id: uuid.UUID | str | None) -> Iterator[None]:
    """Open a transaction that works for one organisation (for jobs, seeds and tests)."""
    with transaction.atomic():
        set_current_org(org_id)
        yield
