"""Task runner (TR-ENV-02). Plain Python, so it works the same in PowerShell and Git Bash.

    uv run python tasks.py <task> [extra arguments]

Tasks:
    setup       create .env if missing, install packages, create the database roles and
                the database, run migrations
    migrate     run migrations (as the database owner role)
    seed        load the reference scenario (docs/02 §13) into the demo organisation, once;
                set CAMPUS_DEMO_PASSWORD first to let the seeded people sign in
    demo-reset  owner only, by hand: drop the development database (CAMPUS_DB_NAME), create,
                migrate and seed it again; prints its name and refuses without --yes
    demo        EC-03: run the end-to-end test of Riya's story alone, on the test database,
                with each step's line shown and saved to reports/demo/<UTC time>.txt; it
                sends the notice through Mailpit, so start Mailpit first
    test        run all tests (extra arguments go to pytest, e.g. -k T05)
    lint        ruff check, ruff format --check, mypy, lint-imports
    audit       pip-audit on the locked packages (TR-SEC-11) and the gitleaks secret scan of
                the git history (TR-SEC-10, EC-19), the same checks as CI; the scan needs
                .tools/gitleaks/gitleaks.exe (or gitleaks on PATH) and is skipped with a note
                without it
    run-web     start the web process (Swagger at http://localhost:8000/api/v1/docs)
    run-worker  start the worker process
    eval        not built; use uv run python -m evals.run (README section 12)
    coverage-report
                EC-04: each P0 REQ ID of docs/02 and the tests under tests/ whose names
                name it, by kind; exits non-zero below 100%

First load the project environment so uv finds the project-local Python and nothing is
written to C: (PowerShell: . .\\.tools\\env.ps1   Git Bash: source .tools/env.sh).
This script sets the same variables again for every command it starts.
"""

import os
import re
import secrets
import shutil
import socket
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent
TOOLS = ROOT / ".tools"
TMP = ROOT / ".tmp"


def project_env() -> dict[str, str]:
    """The variables of .tools/env.ps1 and .tools/env.sh (only if .tools exists, so not in CI)."""
    env = dict(os.environ)
    if TOOLS.is_dir():
        TMP.mkdir(exist_ok=True)
        env["UV_PYTHON_INSTALL_DIR"] = str(TOOLS / "python")
        env["UV_PYTHON_BIN_DIR"] = str(TOOLS / "python-bin")
        env["UV_PYTHON_INSTALL_BIN"] = "0"
        env["UV_PYTHON_NO_REGISTRY"] = "1"
        env["UV_CACHE_DIR"] = str(TOOLS / "uv-cache")
        env["TEMP"] = env["TMP"] = env["TMPDIR"] = str(TMP)
        env["PGPASSFILE"] = str(TOOLS / "secrets" / "pgpass.conf")
        env["PSQL_HISTORY"] = str(TOOLS / "secrets" / "psql_history")
        extra_path = [str(TOOLS / "pgsql" / "bin"), str(TOOLS / "mailpit")]
        env["PATH"] = os.pathsep.join([*extra_path, env.get("PATH", "")])
    return env


def run(*command: str) -> int:
    print("> " + " ".join(command), flush=True)
    return subprocess.run(command, cwd=ROOT, env=project_env(), check=False).returncode


def run_all(*commands: tuple[str, ...]) -> int:
    """Run commands in order and stop at the first failure."""
    for command in commands:
        code = run(*command)
        if code != 0:
            return code
    return 0


def make_env_file() -> None:
    """Create .env from .env.example with fresh random secrets (never printed)."""
    target = ROOT / ".env"
    if target.exists():
        return
    lines = []
    for line in (ROOT / ".env.example").read_text(encoding="utf-8").splitlines():
        name, _, value = line.partition("=")
        if value == "change-me":
            line = f"{name}={secrets.token_urlsafe(32)}"
        lines.append(line)
    target.write_text("\n".join(lines) + "\n", encoding="utf-8")
    print("Created .env with random passwords.")


def manage(*args: str) -> tuple[str, ...]:
    return ("uv", "run", "python", "manage.py", *args)


def database_name() -> str:
    """The development database, read as campus/config/settings.py reads CAMPUS_DB_NAME: the
    environment first, then .env, else "campus"."""
    from dotenv import dotenv_values  # python-dotenv, installed by `uv sync`

    from_file = dotenv_values(ROOT / ".env").get("CAMPUS_DB_NAME")
    return os.environ.get("CAMPUS_DB_NAME") or from_file or "campus"


def demo_reset(extra: list[str]) -> int:
    """L62(b), gates addendum 17 R-7: destructive, so only the owner runs it, by hand; never a
    test, seed_demo (decision note 003 never resets) or another task. It names the database
    before anything else and does nothing without --yes."""
    name = database_name()
    print(f"demo-reset: target database {name} (CAMPUS_DB_NAME).")
    if extra != ["--yes"]:
        print("demo-reset: refused. It drops that database with every row in it; add --yes.")
        return 2
    return run_all(manage("setup_db", "--drop-first"), manage("migrate"), manage("seed_demo"))


# EC-03 (L62(a), L59, gates addendum 17 R-16, addendum 25 K-14) ---------------------------

STORY_TEST = (
    "tests/integration/core/test_TR_TST_06_end_to_end.py"
    "::test_EC_03_TR_TST_06_riyas_story_runs_end_to_end_from_an_empty_database"
)
MAILPIT_PORTS = (1025, 8025)  # SMTP and web (TR-INT-03)


def mailpit_is_running() -> bool:
    for port in MAILPIT_PORTS:
        try:
            with socket.create_connection(("localhost", port), timeout=2):
                pass
        except OSError:
            return False
    return True


def demo(extra: list[str]) -> int:
    """Run the end-to-end test alone with CAMPUS_MAILPIT_TEST=1, show its output and save it
    to reports/demo/<UTC time>.txt. pytest recreates its own test database (R-6). Returns
    pytest's exit code."""
    if not mailpit_is_running():
        print(
            "demo: Mailpit is not answering on localhost:1025 and 8025. Start it with"
            " .tools/start-services.ps1 (PowerShell), then run this again."
        )
        return 2
    saved = ROOT / "reports" / "demo" / f"{datetime.now(UTC):%Y%m%dT%H%M%SZ}.txt"
    saved.parent.mkdir(parents=True, exist_ok=True)
    command = ("uv", "run", "pytest", STORY_TEST, "-s", "--tb=short", *extra)
    env = {**project_env(), "CAMPUS_MAILPIT_TEST": "1", "PYTHONIOENCODING": "utf-8"}
    with (
        saved.open("w", encoding="utf-8") as out,
        subprocess.Popen(
            command,
            cwd=ROOT,
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
        ) as process,
    ):
        for line in process.stdout:
            print(line, end="", flush=True)
            out.write(line)
    print(f"demo: saved to {saved.relative_to(ROOT)}")
    return process.returncode


# EC-04 (gates addendum 17 R-8, R-8b) -------------------------------------------------------

REQUIREMENT_ROW = re.compile(r"^\| (REQ-[A-Z]+-\d+) \|")
LIMITATION_ROW = re.compile(r"^\| (L-\d+) \|")
# A whole ID in a test name: no letter or digit just before it, no digit just after it.
TEST_NAME_ID = re.compile(r"(?<![A-Za-z0-9])REQ_([A-Z]+)_(\d+)(?!\d)")


def p0_requirements(docs: str) -> list[str]:
    """The P0 REQ IDs of docs/02: requirement rows whose Priority cell starts with "P0". The
    cell is read from the end of the row (the one before Serves), because a requirement's text
    may hold an escaped pipe (REQ-COM-05). The P1 modules' rows have no Priority column."""
    found = []
    for line in docs.splitlines():
        match = REQUIREMENT_ROW.match(line)
        if match and line.split("|")[-3].strip().startswith("P0"):
            found.append(match.group(1))
    return found


def requirement_ids(test_name: str) -> set[str]:
    """The REQ IDs a test name names: test_REQ_FIN_11_... names REQ-FIN-11."""
    return {f"REQ-{area}-{number}" for area, number in TEST_NAME_ID.findall(test_name)}


def collected_tests(collected: str) -> list[tuple[str, str]]:
    """(kind, name) of each test in `pytest --collect-only -q` output. The kind is the folder
    under tests/ (unit, integration, verify); the name is the node ID after the file, without
    parameters, so a file name, a docstring or a parameter never counts."""
    tests = []
    for line in collected.splitlines():
        path, separator, name = line.strip().partition("::")
        if separator:
            folders = path.replace("\\", "/").split("/")
            kind = folders[1] if len(folders) > 2 and folders[0] == "tests" else "other"
            tests.append((kind, name.split("[", 1)[0]))
    return tests


def limitations_naming(requirement: str, limitations: str) -> list[str]:
    """R-8b: the L-nn rows of docs/KNOWN-LIMITATIONS.md whose text names the whole ID."""
    whole_id = re.compile(rf"(?<![A-Za-z0-9]){re.escape(requirement)}(?!\d)")
    found = []
    for line in limitations.splitlines():
        match = LIMITATION_ROW.match(line)
        if match and whole_id.search(line):
            found.append(match.group(1))
    return found


def collect_tests() -> str:
    """Every test under tests/, collected and not run."""
    result = subprocess.run(
        ("uv", "run", "pytest", "--collect-only", "-q"),
        cwd=ROOT,
        env=project_env(),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    if result.returncode != 0:
        raise SystemExit(f"coverage-report: test collection failed:\n{result.stdout[-2000:]}")
    return result.stdout


def coverage_report() -> int:
    """EC-04: print each P0 REQ ID with the number of tests naming it, per kind; an uncovered
    ID with the L-nn entries that name it (R-8b). Non-zero below 100%."""
    docs = (ROOT / "docs" / "02-app-requirements.md").read_text(encoding="utf-8")
    limitations = (ROOT / "docs" / "KNOWN-LIMITATIONS.md").read_text(encoding="utf-8")
    p0 = p0_requirements(docs)
    tests = collected_tests(collect_tests())
    kinds = sorted({kind for kind, _ in tests})
    counts = {requirement: dict.fromkeys(kinds, 0) for requirement in p0}
    for kind, name in tests:
        for requirement in requirement_ids(name):
            if requirement in counts:
                counts[requirement][kind] += 1
    print("Requirement coverage (EC-04): tests under tests/ whose names name each P0 REQ ID")
    print(f"{'ID':<12}" + "".join(f"{kind:>13}" for kind in kinds))
    uncovered = []
    for requirement in p0:
        line = f"{requirement:<12}" + "".join(f"{n:>13}" for n in counts[requirement].values())
        if not any(counts[requirement].values()):
            uncovered.append(requirement)
            named_by = limitations_naming(requirement, limitations)
            line += "  uncovered: " + (", ".join(named_by) or "no L-nn found")
        print(line)
    covered = len(p0) - len(uncovered)
    print(f"EC-04: {covered} of {len(p0)} P0 REQ IDs covered ({100 * covered / len(p0):.1f}%).")
    return 1 if uncovered else 0


def gitleaks() -> str | None:
    """The gitleaks binary: .tools/gitleaks (owner answer D24/Q42(a)), else one on PATH."""
    local = TOOLS / "gitleaks" / ("gitleaks.exe" if os.name == "nt" else "gitleaks")
    return str(local) if local.is_file() else shutil.which("gitleaks")


def main(argv: list[str]) -> int:
    task, extra = (argv[0], argv[1:]) if argv else ("help", [])
    if task == "setup":
        make_env_file()
        return run_all(("uv", "sync"), manage("setup_db"), manage("migrate"))
    if task == "migrate":
        return run(*manage("migrate", *extra))
    if task == "seed":
        return run(*manage("seed_demo", *extra))
    if task == "demo-reset":
        return demo_reset(extra)
    if task == "demo":
        return demo(extra)
    if task == "test":
        return run("uv", "run", "pytest", *extra)
    if task == "lint":
        return run_all(
            ("uv", "run", "ruff", "check", "."),
            ("uv", "run", "ruff", "format", "--check", "."),
            ("uv", "run", "mypy", "campus"),
            ("uv", "run", "lint-imports"),
        )
    if task == "audit":
        # The two commands of the CI step "Dependency audit", with the requirements file
        # and pip-audit's download cache in .tmp (owner rule: nothing on C:).
        TMP.mkdir(exist_ok=True)
        export = "uv export --frozen --no-emit-project --format requirements.txt --output-file"
        audit = "uv run --locked pip-audit --require-hashes --disable-pip"
        requirements = ".tmp/requirements-audit.txt"
        audit_code = run_all(
            (*export.split(), requirements),
            (*audit.split(), "--cache-dir", ".tmp/pip-audit-cache", "-r", requirements),
        )
        # TR-SEC-10, EC-19: the secret scan of the CI step "Secret scan", over the git
        # history; a finding fails the task. Findings are printed redacted.
        scanner = gitleaks()
        if scanner is None:
            print("audit: gitleaks not found (.tools/gitleaks or PATH); secret scan NOT run.")
            return audit_code
        scan_code = run(scanner, "git", "--no-banner", "--redact", ".")
        return audit_code or scan_code
    if task == "run-web":
        return run(*manage("runserver", *extra))
    if task == "run-worker":
        return run(*manage("run_worker", *extra))
    if task == "coverage-report":
        return coverage_report()
    if task == "eval":
        print("eval: not built; use uv run python -m evals.run (README section 12).")
        return 1
    print(__doc__)
    return 0 if task == "help" else 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
