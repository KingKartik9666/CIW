"""ai_call.validation_result gains the value provider_error (TR-AI-05, TR-AI-06).

The gateway logs a call whose provider raised an error other than a network error or a
timeout as provider_error, and hands the work over to a person. The CHECK constraint
ai_call_validation_result_valid is replaced so the database accepts the new value and
still refuses any other.

Reverse: the old constraint comes back; it fails if a provider_error row exists.
"""

from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("core", "0010_job_progress"),
    ]

    operations = [
        migrations.RemoveConstraint(
            model_name="aicall",
            name="ai_call_validation_result_valid",
        ),
        migrations.AlterField(
            model_name="aicall",
            name="validation_result",
            field=models.CharField(
                choices=[
                    ("valid", "Valid"),
                    ("invalid_output", "Not JSON or not matching the schema"),
                    ("failed_business_check", "Failed a business check"),
                    ("network_error", "Network error"),
                    ("timeout", "Timed out"),
                    ("provider_error", "Provider error"),
                ],
                max_length=32,
            ),
        ),
        migrations.AddConstraint(
            model_name="aicall",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    (
                        "validation_result__in",
                        [
                            "valid",
                            "invalid_output",
                            "failed_business_check",
                            "network_error",
                            "timeout",
                            "provider_error",
                        ],
                    )
                ),
                name="ai_call_validation_result_valid",
            ),
        ),
    ]
