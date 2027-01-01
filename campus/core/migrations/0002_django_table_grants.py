"""Grants on Django's own tables for the application role (TR-DAT-07, TR-DEP-03).

These tables have no organisation column, so they get plain grants instead of
row-level security, and only what the web and worker processes need.
"""

from django.db import migrations

from campus.core.rls import app_role

ROLE = app_role()


class Migration(migrations.Migration):
    dependencies = [
        ("core", "0001_initial"),
        ("admin", "0003_logentry_add_action_flag_choices"),
        ("auth", "0012_alter_user_first_name_max_length"),
        ("contenttypes", "0002_remove_content_type_name"),
        ("sessions", "0001_initial"),
    ]

    operations = [
        migrations.RunSQL(
            sql=[
                # Sign-in and sign-out write sessions; expired ones are deleted.
                f"GRANT SELECT, INSERT, UPDATE, DELETE ON django_session TO {ROLE};",
                # Read-only reference data, filled by migrate (as the owner).
                f"GRANT SELECT ON django_content_type, auth_permission, django_migrations TO {ROLE};",
                # The admin site's own change log.
                f"GRANT SELECT, INSERT ON django_admin_log TO {ROLE};",
            ],
            reverse_sql=[
                f"REVOKE ALL ON django_session, django_content_type, auth_permission,"
                f" django_migrations, django_admin_log FROM {ROLE};",
            ],
        ),
    ]
