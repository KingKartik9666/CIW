from django.apps import AppConfig


class CoreConfig(AppConfig):
    name = "campus.core"
    label = "core"
    verbose_name = "Core"

    def ready(self) -> None:
        from datetime import time

        from campus.core.approvals import register_approval_handler
        from campus.core.idempotency import EXPIRY_SCHEDULE, delete_expired_keys_job
        from campus.core.imports import IMPORT_JOB, run_import_job
        from campus.core.jobs import register_job_handler
        from campus.core.schedules import register_schedule
        from campus.core.settings_rows import APPROVAL_KIND, decide_setting

        # REQ-GEN-04: core's own approval kind (TR-ARC-09 settings rows).
        register_approval_handler(APPROVAL_KIND, decide_setting)
        # REQ-GEN-11, TR-API-05: every CSV import runs as this job (campus/core/imports.py).
        register_job_handler(IMPORT_JOB, run_import_job)
        # TR-API-04: keys are kept 24 hours; each night the worker deletes older ones in
        # every organisation (TR-ARC-06). 03:00 is in the organisation's time zone.
        register_schedule(EXPIRY_SCHEDULE, delete_expired_keys_job, daily_at=time(3, 0))
