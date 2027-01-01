"""Django's admin change log is no longer written (EC-09, REQ-GEN-02, REQ-GEN-05).

The table django_admin_log has no organisation column, so row-level security cannot hide
one organisation's rows from another. Every ModelAdmin now subclasses
campus.core.admin.NoLogModelAdmin, which writes nothing there; the project's audit table
records admin saves instead. Like 0002, this runs as the owner role (migrate uses the
"owner" database alias). It:
- deletes the rows written before;
- takes INSERT away from the application role.
SELECT stays: the admin index page ("Recent actions") and each record's history page read
the table and would fail without it. They now find no rows.

Reverse: INSERT is granted again. The deleted rows do not come back.
"""

from django.db import migrations

from campus.core.rls import app_role

ROLE = app_role()


class Migration(migrations.Migration):
    dependencies = [
        ("core", "0007_system_user_demo_clock_typed_outbox"),
        ("admin", "0003_logentry_add_action_flag_choices"),
    ]

    operations = [
        migrations.RunSQL(
            sql=[
                "DELETE FROM django_admin_log;",
                f"REVOKE INSERT ON django_admin_log FROM {ROLE};",
            ],
            reverse_sql=[
                f"GRANT INSERT ON django_admin_log TO {ROLE};",
            ],
        ),
    ]
