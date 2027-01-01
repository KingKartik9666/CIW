"""The worker process (TR-ARC-01): `manage.py run_worker`. Stop it with Ctrl+C."""

import logging
import time
from typing import Any

from django.core.management.base import BaseCommand
from django.db import close_old_connections

from campus.core.worker import run_cycle

logger = logging.getLogger("campus.worker")


class Command(BaseCommand):
    help = "Run jobs, outbox dispatch and scheduled tasks until stopped with Ctrl+C."

    def add_arguments(self, parser: Any) -> None:
        parser.add_argument("--once", action="store_true", help="Do one round of work, then exit.")
        parser.add_argument(
            "--sleep", type=float, default=2.0, help="Seconds to wait when there is no work."
        )

    def handle(self, *args: Any, **options: Any) -> None:
        logger.info("worker started")
        try:
            while True:
                try:
                    did_work = run_cycle()
                except Exception:
                    if options["once"]:
                        raise
                    # TR-NFR-03: a failed round (for example while the database restarts)
                    # is logged; its transaction was rolled back, so the next round retries.
                    logger.exception("worker round failed")
                    did_work = False
                # Drop connections that are broken or too old, as Django does after each request.
                close_old_connections()
                if options["once"]:
                    break
                if not did_work:
                    time.sleep(options["sleep"])
        except KeyboardInterrupt:
            logger.info("worker stopping (Ctrl+C)")
        logger.info("worker stopped")
