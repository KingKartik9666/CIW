"""Row-level security for one business table, used inside migrations (TR-DAT-07, TR-DEP-03).

Usage in an app's migration, right after the CreateModel of the table:

    from campus.core.rls import enable_rls

    operations = [
        migrations.CreateModel(name="Application", ...),
        enable_rls("admissions_application"),
    ]

What it does to the table:
1. ENABLE and FORCE row level security (FORCE: even the owner role is filtered).
2. One policy `org_isolation`: a row is visible and writable only when its organisation
   equals the setting app.org_id of the current transaction (campus.core.tenancy).
   NULLIF turns an unset setting ('' on a reused connection) into NULL, so the
   comparison is never true: a query that forgets the organisation sees nothing.
3. Grants the application role the listed privileges, and nothing else. TRUNCATE is
   never granted because row-level security does not apply to it.
"""

import re

from django.conf import settings
from django.db import migrations

ALLOWED_PRIVILEGES = ("SELECT", "INSERT", "UPDATE", "DELETE")

_SQL_NAME = re.compile(r"^[a-z_][a-z0-9_]*$")


def app_role() -> str:
    """Name of the application role: the login used by the "default" database alias."""
    role = settings.DATABASES["default"]["USER"]
    return _checked_name(role)


def owner_role() -> str:
    """Name of the owner role: the login used by the "owner" database alias (migrations)."""
    role = settings.DATABASES["owner"]["USER"]
    return _checked_name(role)


def _checked_name(name: str) -> str:
    # Table and role names cannot be passed as query parameters, so only plain
    # lower-case names are accepted before they are written into SQL.
    if not _SQL_NAME.match(name):
        raise ValueError(f"Not a plain SQL name: {name!r}")
    return name


def enable_rls(
    table: str,
    *,
    org_column: str = "organization_id",
    privileges: tuple[str, ...] = ALLOWED_PRIVILEGES,
) -> migrations.RunSQL:
    """Return the migration operation that protects `table` (see the module docstring)."""
    table = _checked_name(table)
    org_column = _checked_name(org_column)
    for privilege in privileges:
        if privilege not in ALLOWED_PRIVILEGES:
            raise ValueError(f"Privilege not allowed for the application role: {privilege}")
    role = app_role()
    current_org = "NULLIF(current_setting('app.org_id', true), '')::uuid"
    return migrations.RunSQL(
        sql=[
            f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY;",
            f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY;",
            f"CREATE POLICY org_isolation ON {table}"
            f" USING ({org_column} = {current_org})"
            f" WITH CHECK ({org_column} = {current_org});",
            f"REVOKE ALL ON {table} FROM {role};",
            f"GRANT {', '.join(privileges)} ON {table} TO {role};",
        ],
        reverse_sql=[
            f"REVOKE ALL ON {table} FROM {role};",
            f"DROP POLICY org_isolation ON {table};",
            f"ALTER TABLE {table} NO FORCE ROW LEVEL SECURITY;",
            f"ALTER TABLE {table} DISABLE ROW LEVEL SECURITY;",
        ],
    )
