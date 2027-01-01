from django.apps import AppConfig


class TimetableConfig(AppConfig):
    name = "campus.timetable"
    label = "timetable"
    verbose_name = "TimeTable"
    # Models inherit campus.core.models.BaseModel, which brings its own UUID key; this line only
    # repeats settings.DEFAULT_AUTO_FIELD for any model that does not.
    default_auto_field = "django.db.models.BigAutoField"

    def ready(self) -> None:
        from campus.admissions.events import StudentEnrolled
        from campus.core.approvals import register_approval_handler
        from campus.core.imports import register_importer
        from campus.core.jobs import JOB_HANDLERS, register_job_handler
        from campus.core.outbox import register
        from campus.faculty.events import AllocationApproved
        from campus.timetable import services

        # REQ-GEN-11: rooms and slots from CSV through core's POST /admin/imports/{kind}.
        # columns: the CSV header in order (S8-12, R2, R37).
        register_importer(
            "rooms", services.import_rooms, columns=["name", "room_type", "capacity", "equipment"]
        )
        register_importer(
            "slots", services.import_slots, columns=["day", "period", "starts_at", "ends_at"]
        )
        # REQ-TT-08, REQ-GEN-04, D-07: the registrar decides on core's approvals route.
        register_approval_handler(services.APPROVAL_KIND, services.on_version_decision)
        # REQ-TT-09, REQ-FAC-11, L38: the two events timetable consumes (Revision 1 §4).
        register(StudentEnrolled, "timetable.enrolment_check", services.on_student_enrolled)
        register(AllocationApproved, "timetable.allocation", services.on_allocation_approved)
        # REQ-TT-03, TR-ARC-05, lock L55(g): generation runs as a job. ready() can run twice.
        if services.GENERATE_JOB not in JOB_HANDLERS:
            register_job_handler(services.GENERATE_JOB, services.run_generation)
        # REQ-TT-07, TR-ARC-05: the repair runs as a job too.
        if services.REPAIR_JOB not in JOB_HANDLERS:
            register_job_handler(services.REPAIR_JOB, services.run_repair)
