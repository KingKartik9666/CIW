"""`manage.py setup_db`: create the two database roles and the database (TR-DAT-07, TR-ENV-01).

Safe to run again: existing roles get their options and passwords refreshed from the
environment, and an existing database keeps its data. The one exception is `--drop-first`,
which drops the database before creating it again; only `tasks.py demo-reset` passes it (L62(b),
gates addendum 17 R-7).

Connects as the PostgreSQL superuser (CAMPUS_DB_SUPERUSER, default "postgres"). Its
password is never read by this code: libpq takes it from the file named by PGPASSFILE
(set by .tools/env.ps1) or from PGPASSWORD (CI). The superuser is used for nothing else.
"""

import os
from typing import Any

import psycopg
from django.conf import settings
from django.core.management.base import BaseCommand, CommandParser
from psycopg import sql


def ensure_role(conn: psycopg.Connection, name: str, password: str, *, createdb: bool) -> str:
    """Create or update a login role that is never a superuser and never bypasses RLS."""
    exists = conn.execute("SELECT 1 FROM pg_roles WHERE rolname = %s", [name]).fetchone()
    # CREATEDB only for the owner: the test suite creates its own test database as owner.
    options = "LOGIN NOSUPERUSER NOBYPASSRLS NOCREATEROLE " + (
        "CREATEDB" if createdb else "NOCREATEDB"
    )
    statement = "ALTER ROLE {} " if exists else "CREATE ROLE {} "
    conn.execute(
        sql.SQL(statement + options + " PASSWORD {}").format(
            sql.Identifier(name), sql.Literal(password)
        )
    )
    return "updated" if exists else "created"


def ensure_database(conn: psycopg.Connection, name: str, owner: str) -> str:
    """Create the database owned by the owner role, or give an existing one to that role."""
    row = conn.execute(
        "SELECT pg_get_userbyid(datdba) FROM pg_database WHERE datname = %s", [name]
    ).fetchone()
    if row is None:
        conn.execute(
            sql.SQL("CREATE DATABASE {} OWNER {}").format(
                sql.Identifier(name), sql.Identifier(owner)
            )
        )
        return "created"
    if row[0] != owner:
        conn.execute(
            sql.SQL("ALTER DATABASE {} OWNER TO {}").format(
                sql.Identifier(name), sql.Identifier(owner)
            )
        )
        return "given to the owner role"
    return "already present"


class Command(BaseCommand):
    help = "Create the owner and application database roles and the database (needs the superuser)."

    def add_arguments(self, parser: CommandParser) -> None:
        parser.add_argument(
            "--drop-first",
            action="store_true",
            help="Drop the database first, with every row in it (tasks.py demo-reset only).",
        )

    def handle(self, *args: Any, **options: Any) -> None:
        owner = settings.DATABASES["owner"]
        app = settings.DATABASES["default"]
        superuser = os.environ.get("CAMPUS_DB_SUPERUSER", "postgres")
        with psycopg.connect(
            host=owner["HOST"],
            port=owner["PORT"],
            user=superuser,
            dbname="postgres",
            autocommit=True,
        ) as conn:
            result = ensure_role(conn, owner["USER"], owner["PASSWORD"], createdb=True)
            self.stdout.write(f"Owner role {owner['USER']}: {result}")
            result = ensure_role(conn, app["USER"], app["PASSWORD"], createdb=False)
            self.stdout.write(f"Application role {app['USER']}: {result}")
            if options["drop_first"]:
                self.stdout.write(f"Dropping database {owner['NAME']} ...")
                # WITH (FORCE) ends open connections, such as a running web or worker process.
                conn.execute(
                    sql.SQL("DROP DATABASE IF EXISTS {} WITH (FORCE)").format(
                        sql.Identifier(owner["NAME"])
                    )
                )
            result = ensure_database(conn, owner["NAME"], owner["USER"])
            self.stdout.write(f"Database {owner['NAME']}: {result}")
