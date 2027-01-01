"""The daily AI cost limit moves from a column to a settings row (TR-AI-07, TR-ARC-09).

campus.core.ai.cost now reads the approved settings row "ai.daily_limit_paise" and uses
Rs 100 (10000 paise) while none exists, so the column organization.ai_daily_limit_paise
is dropped. A value in the column is not copied to a settings row: no project code ever
changed it (there was no endpoint or admin page for it), so it held the default of
10000 paise, which is also the limit without a row.

Reverse: the column comes back with 10000 paise for every organisation.
"""

from django.db import migrations


class Migration(migrations.Migration):
    dependencies = [
        ("core", "0008_stop_django_admin_log"),
    ]

    operations = [
        migrations.RemoveField(
            model_name="organization",
            name="ai_daily_limit_paise",
        ),
    ]
