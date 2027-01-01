from django.apps import AppConfig


class FinanceConfig(AppConfig):
    name = "campus.finance"
    label = "finance"
    verbose_name = "Finance"
    # Only Django's fallback: every finance table will inherit campus.core.models.BaseModel,
    # which declares its own UUID primary key. Same value as DEFAULT_AUTO_FIELD in settings.
    default_auto_field = "django.db.models.BigAutoField"

    def ready(self) -> None:
        # REQ-GEN-04, D-07, D-22, L50(b): decisions made at POST /approvals/{id}/decision.
        from campus.core.approvals import register_approval_handler
        from campus.core.jobs import register_job_handler
        from campus.finance import services

        register_approval_handler(
            services.FEE_STRUCTURE_APPROVAL, services.on_fee_structure_decision
        )
        register_approval_handler(services.REFUND_APPROVAL, services.on_refund_decision)
        register_approval_handler(services.REVERSAL_APPROVAL, services.on_reversal_decision)
        # L47, TR-ARC-05: the statement import job.
        register_job_handler(services.IMPORT_STATEMENT_JOB, services.run_statement_import)
