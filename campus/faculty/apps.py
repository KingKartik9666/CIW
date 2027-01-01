from django.apps import AppConfig


class FacultyConfig(AppConfig):
    name = "campus.faculty"
    label = "faculty"
    verbose_name = "Faculty Intelligence"
    # Models inherit campus.core.models.BaseModel, which brings its own UUID key; this line only
    # repeats settings.DEFAULT_AUTO_FIELD for any model that does not.
    default_auto_field = "django.db.models.BigAutoField"

    def ready(self) -> None:
        from datetime import timedelta

        from campus.core.imports import register_importer
        from campus.core.schedules import register_schedule
        from campus.faculty.services import (
            EXCEPTION_EXPIRY_SCHEDULE,
            import_courses,
            import_teachers,
            run_exception_expiry_schedule,
        )

        # REQ-FAC-04, TR-ARC-06, lock L40: every hour on business time (never daily_at).
        register_schedule(
            EXCEPTION_EXPIRY_SCHEDULE, run_exception_expiry_schedule, every=timedelta(hours=1)
        )
        # REQ-GEN-11, lock L64: master data by CSV through POST /admin/imports/{kind}.
        # columns: the CSV header in order (S8-12, R2, R37).
        register_importer(
            "teachers",
            import_teachers,
            columns=["user_id", "department", "name", "other_duties", "status"],
        )
        register_importer(
            "courses",
            import_courses,
            columns=["department", "name", "hours_per_week", "consecutive_hours", "room_type"],
        )
