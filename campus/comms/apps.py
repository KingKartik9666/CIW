from django.apps import AppConfig


class CommsConfig(AppConfig):
    name = "campus.comms"
    label = "comms"
    verbose_name = "ParentConnect"
    # Same value as settings.DEFAULT_AUTO_FIELD. Django only accepts an AutoField here; every
    # comms model will inherit campus.core.models.BaseModel, which declares its own UUID id
    # (TR-DAT-01), so this value is never used for a comms table.
    default_auto_field = "django.db.models.BigAutoField"

    def ready(self) -> None:
        from campus.admissions.events import StudentEnrolled
        from campus.comms import services
        from campus.core.approvals import register_approval_handler
        from campus.core.jobs import JOB_HANDLERS, register_job_handler
        from campus.core.outbox import register
        from campus.core.schedules import SCHEDULES, register_schedule
        from campus.timetable.events import TimetablePublished

        # REQ-COM-10, D-07: the registrar decides at POST /approvals/{id}/decision.
        register_approval_handler(services.APPROVAL_KIND, services.on_notice_decision)
        # TR-ARC-05: the send job and the email retry (TR-INT-03). ready() can run twice.
        for kind, handler in (
            (services.SEND_JOB, services.run_send_notice),
            (services.RETRY_EMAIL_JOB, services.run_retry_email),
        ):
            if kind not in JOB_HANDLERS:
                register_job_handler(kind, handler)
        # REQ-COM-06, TR-ARC-06 (lock L40): deliveries kept back by quiet hours.
        if services.RELEASE_SCHEDULE not in SCHEDULES:
            register_schedule(
                services.RELEASE_SCHEDULE, services.run_release, every=services.RELEASE_EVERY
            )
        # REQ-COM-03, TR-ARC-06 (locks L40, L41): the pause at 18, hourly on business today.
        if services.PAUSE_SCHEDULE not in SCHEDULES:
            register_schedule(
                services.PAUSE_SCHEDULE, services.run_pause, every=services.PAUSE_EVERY
            )
        # Decision note 002, L38: the two events comms reacts to.
        register(StudentEnrolled, "comms.enrolment", services.on_student_enrolled)
        register(TimetablePublished, "comms.timetable_notice", services.on_timetable_published)
