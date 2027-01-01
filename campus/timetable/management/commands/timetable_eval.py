"""Run the timetable solver on one evaluation department (K18, gates addendum 18, E1).

    manage.py timetable_eval <department.json> --out <solution.json> [--solver backtracking]
        [--seed N]

Both files are in the formats of `evals/generators/README.md` (K18). The work is done by
`campus.timetable.eval_io`; this command only reads and writes the files and passes the clock
(E5). It needs no database (E7): it reads nothing through selectors or services.

Exit code (E1): a solution file is written for every department file that reads as JSON, with
exit code 0, also when its status is `error`. A file that cannot be read as JSON, or an output
that cannot be written, stops with a command error (exit code 1) and writes no solution.
"""

import json
import time
from pathlib import Path
from typing import Any

from django.core.management.base import BaseCommand, CommandError

from campus.timetable import eval_io


# File reading and writing as `evals/generators/common.py` does it (copied, because campus
# never imports evals, E6): sorted keys, two-space indent, UTF-8, LF only, no byte order mark.
def json_text(data: Any) -> str:
    return json.dumps(data, sort_keys=True, indent=2, ensure_ascii=False) + "\n"


def write_text(path: Path, text: str) -> None:
    """UTF-8, LF only, no byte order mark; written as bytes, so Windows keeps LF."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(text.replace("\r\n", "\n").encode("utf-8"))


def read_json(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


class Command(BaseCommand):
    help = (
        "Read an evaluation department (evals/generators/README.md, K18), run the solver for "
        "its task (generate or repair) and write the solution file. Exit code 0 whenever a "
        "solution file is written, also with status error; 1 when the department is not "
        "readable JSON or the solution cannot be written (gates addendum 18, E1)."
    )
    requires_system_checks: list[str] = []  # E7: no database and no system checks

    def add_arguments(self, parser: Any) -> None:
        parser.add_argument("department", help="Department JSON file to read.")
        parser.add_argument("--out", required=True, help="Solution JSON file to write.")
        parser.add_argument(
            "--solver",
            default="backtracking",
            help=(
                "Solver name (default: backtracking, the only one built). Any other name, "
                "such as cp-sat (decision note 008), writes a solution with status error."
            ),
        )
        parser.add_argument(
            "--seed",
            type=int,
            default=None,
            help=(
                "Solver seed (default: the department's seed). Written to the solution; the "
                "backtracking solver makes no random choices (TR-NFR-08)."
            ),
        )

    def handle(self, *args: Any, **options: Any) -> None:
        department = Path(options["department"])
        try:
            data = read_json(department)
        except (OSError, ValueError) as error:
            raise CommandError(f"Cannot read {department} as JSON: {error}") from error
        solution = eval_io.run(
            data, solver=options["solver"], seed=options["seed"], clock=time.monotonic
        )
        out = Path(options["out"])
        try:
            write_text(out, json_text(solution))
        except OSError as error:
            raise CommandError(f"Cannot write {out}: {error}") from error
        conflicts = solution["reported"].get("hard_conflicts", "not checked")
        self.stdout.write(f"timetable_eval: {solution['status']}, hard conflicts {conflicts}")
