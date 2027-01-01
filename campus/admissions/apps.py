from django.apps import AppConfig


class AdmissionsConfig(AppConfig):
    name = "campus.admissions"
    label = "admissions"
    verbose_name = "Admissions"
    # Same as settings.DEFAULT_AUTO_FIELD. Business tables inherit BaseModel's UUID id
    # (TR-DAT-01); this covers only tables Django creates itself.
    default_auto_field = "django.db.models.BigAutoField"

    def ready(self) -> None:
        from datetime import timedelta

        from campus.admissions.services import (
            EXPIRY_SCHEDULE,
            READ_DOCUMENT_JOB,
            import_intakes,
            import_programmes,
            import_sections,
            on_first_instalment_paid,
            run_expiry_schedule,
            run_read_document_job,
        )
        from campus.core.imports import register_importer
        from campus.core.jobs import register_job_handler
        from campus.core.outbox import register
        from campus.core.schedules import register_schedule
        from campus.finance.events import FirstInstalmentPaid

        # REQ-ADM-17, D-11, L38: enrol when finance's first_instalment_paid is delivered.
        register(FirstInstalmentPaid, "admissions.enrol", on_first_instalment_paid)
        # REQ-ADM-16, TR-ARC-06: end expired seat holds every 5 minutes.
        register_schedule(EXPIRY_SCHEDULE, run_expiry_schedule, every=timedelta(minutes=5))
        # REQ-GEN-11: master data from CSV through core's POST /admin/imports/{kind}.
        # columns: the CSV header in order (S8-12, R1, R37); `department` last (R62).
        register_importer(
            "programmes",
            import_programmes,
            columns=["code", "name", "document_checklist", "department"],
        )
        register_importer(
            "intakes", import_intakes, columns=["programme_code", "label", "year", "is_open"]
        )
        register_importer(
            "sections",
            import_sections,
            columns=["programme_code", "intake_label", "name", "capacity"],
        )
        # Call 5, D-04: the document reader runs as a job (POST /ai/read-document).
        register_job_handler(READ_DOCUMENT_JOB, run_read_document_job)
