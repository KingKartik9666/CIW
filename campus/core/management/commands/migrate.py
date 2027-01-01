"""`manage.py migrate` runs as the database owner role (TR-DAT-07, TR-DEP-03).

Same as Django's migrate command; only the default of --database changes from
"default" (the application role) to "owner", so the owner creates and owns every table.
"""

from typing import Any

from django.core.management.commands.migrate import Command as DjangoMigrateCommand


class Command(DjangoMigrateCommand):
    def add_arguments(self, parser: Any) -> None:
        super().add_arguments(parser)
        parser.set_defaults(database="owner")
