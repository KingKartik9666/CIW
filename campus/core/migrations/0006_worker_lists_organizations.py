"""The worker lists organisations through a read-only policy (TR-DAT-07, decision note 002).

Migration 0003 gave the worker a SECURITY DEFINER function, worker_organization_ids(), and a
policy that let the owner role read every organisation row. Decision note 002 replaced that
with a second policy on `organization`: SELECT only, for the application role, true only
while the transaction has set app.list_orgs = 'on'. Only campus.core.worker sets it.

Every other table keeps its single org_isolation policy, so the flag opens no other table
(tests/integration/core/test_worker.py proves it).
"""

from django.db import migrations

from campus.core.rls import app_role, owner_role

APP = app_role()
OWNER = owner_role()


class Migration(migrations.Migration):
    dependencies = [
        ("core", "0005_ai_gateway"),
    ]

    operations = [
        migrations.RunSQL(
            sql=[
                "DROP FUNCTION worker_organization_ids();",
                "DROP POLICY owner_lists_organizations ON organization;",
                f"CREATE POLICY worker_lists_organizations ON organization FOR SELECT TO {APP}"
                " USING (current_setting('app.list_orgs', true) = 'on');",
            ],
            reverse_sql=[
                "DROP POLICY worker_lists_organizations ON organization;",
                f"CREATE POLICY owner_lists_organizations ON organization FOR SELECT TO {OWNER} USING (true);",
                "CREATE FUNCTION worker_organization_ids() RETURNS SETOF uuid"
                " LANGUAGE sql STABLE SECURITY DEFINER SET search_path = pg_catalog, pg_temp"
                " AS $$ SELECT id FROM public.organization ORDER BY id $$;",
                "REVOKE ALL ON FUNCTION worker_organization_ids() FROM PUBLIC;",
                f"GRANT EXECUTE ON FUNCTION worker_organization_ids() TO {APP};",
            ],
        ),
    ]
