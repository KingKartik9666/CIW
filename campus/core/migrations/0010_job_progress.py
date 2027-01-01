"""Progress of a running job (owner answer D24/Q34(a)): table job_progress.

Written by campus.core.jobs.report_progress over a second connection, read by
GET /jobs/{id}. Row-level security like every table with organization_id (TR-DAT-07); the
app role may read, add and update rows, never delete them.
"""

from django.db import migrations, models

from campus.core.rls import enable_rls


class Migration(migrations.Migration):
    dependencies = [
        ("core", "0009_remove_organization_ai_daily_limit_paise"),
    ]

    operations = [
        migrations.CreateModel(
            name="JobProgress",
            fields=[
                ("job_id", models.UUIDField(primary_key=True, serialize=False)),
                ("organization_id", models.UUIDField()),
                ("done", models.PositiveIntegerField()),
                ("total", models.PositiveIntegerField()),
                ("updated_at", models.DateTimeField()),
            ],
            options={
                "db_table": "job_progress",
            },
        ),
        enable_rls("job_progress", privileges=("SELECT", "INSERT", "UPDATE")),
    ]
