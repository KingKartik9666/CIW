"""Master data import from CSV (REQ-GEN-11): `POST /api/v1/admin/imports/{kind}`.

Core gives the mechanism; each module owns its own master data and its importers.

How a module uses it:

1. Once, in its AppConfig.ready():
   `register_importer("rooms", import_rooms, columns=["code", "name", "capacity"])`;
   `columns` are the CSV header names in order, which
   GET /api/v1/admin/imports/{kind}/columns shows (read-only addition S8-12).
2. `import_rooms(rows, *, organization_id, user_id)` gets every data row of the file as a
   dict {column name: text}, checks and saves them through the module's own services, and
   returns a list of RowProblem, empty when every row is right. The importer counts data
   rows from 1: row 1 is the first row after the header.

What core does:

- The endpoint refuses an unknown kind with 404, checks the file (not empty, at most 10 MB,
  passed by the malware-scan interface of TR-SEC-07, UTF-8 text that the csv module can read)
  and answers 202 with a job id (TR-API-05). The worker runs the import.
- The job runs the importer in one savepoint. If it reports any problem, everything it
  wrote is undone: a file with errors imports nothing (REQ-GEN-11).
- The job's result lists the problems per row. The client reads it with GET /jobs/{id}.
  There each problem names the file line on which its row starts: the header is line 1, and
  blank lines and cells holding a line break count too (owner answer K-97 (2)).
"""

import csv
import io
import uuid
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Any, NoReturn

from django.core.files.uploadedfile import UploadedFile
from django.db import transaction

from campus.core import files
from campus.core.errors import ApiError
from campus.core.jobs import enqueue_job
from campus.core.models import Job

# The job kind of every import (registered in campus/core/apps.py).
IMPORT_JOB = "core.import"


@dataclass(frozen=True)
class RowProblem:
    """One problem in one row. `row` 1 is the first row after the header line; the job
    result shows the file line on which the row starts (run_import_job)."""

    row: int
    column: str
    problem: str


# importer(rows, *, organization_id, user_id) -> problems
Importer = Callable[..., list[RowProblem]]

# kind -> the module function that imports it, and its CSV column names (S8-12). Filled by
# register_importer.
_importers: dict[str, Importer] = {}
_import_columns: dict[str, tuple[str, ...]] = {}


def register_importer(kind: str, importer: Importer, *, columns: Sequence[str] = ()) -> None:
    """Called once per kind from the owning module's AppConfig.ready(). `columns`: the CSV
    header names in order; without them the column list is empty (ruling R37)."""
    if _importers.get(kind, importer) is not importer:
        raise RuntimeError(f"Import kind {kind!r} already has an importer.")
    _importers[kind] = importer
    _import_columns[kind] = tuple(columns)


def import_columns(kind: str) -> list[str]:
    """S8-12: the CSV column names of `kind`, in header order; 404 NOT_FOUND when no module
    imports this kind (as queue_import)."""
    if kind not in _importers:
        raise ApiError("NOT_FOUND", "Not found.")
    return list(_import_columns[kind])


def read_csv_upload(upload: UploadedFile) -> str:
    """The text of an uploaded CSV file, or 400 MALFORMED_REQUEST naming "file"."""
    size = upload.size or 0
    if size == 0:
        _refuse_file("The file is empty.")
    if size > files.MAX_UPLOAD_BYTES:
        _refuse_file("The file is larger than 10 MB.")
    content = upload.read()
    # TR-SEC-07 (stub, L-03): the scan interface sees the file before it is decoded or parsed.
    if files.scan_for_malware(content) != files.CLEAN:
        _refuse_file("The file failed the malware scan.")
    try:
        # utf-8-sig also accepts the byte-order mark that spreadsheet programs often add.
        text = content.decode("utf-8-sig")
    except UnicodeDecodeError:
        _refuse_file("The file is not UTF-8 text.")
    if "\x00" in text:  # TR-SEC-05: the job's payload (jsonb) cannot store NUL
        _refuse_file("The file contains the NUL character (U+0000).")
    try:
        # TR-SEC-05: read it once as the job will (run_import_job), so a file the csv module
        # cannot read, such as a cell above csv.field_size_limit(), is refused now instead of
        # failing in the job.
        for _record in csv.reader(io.StringIO(text)):
            pass
    except csv.Error:
        _refuse_file("The file is not a readable CSV.")
    return text


def _refuse_file(message: str) -> NoReturn:
    raise ApiError("MALFORMED_REQUEST", message, fields=[{"name": "file", "problem": message}])


def queue_import(
    *, organization_id: uuid.UUID, kind: str, csv_text: str, user_id: uuid.UUID
) -> Job:
    """Queue the import job, or 404 NOT_FOUND when no module imports this kind."""
    if kind not in _importers:
        raise ApiError("NOT_FOUND", "Not found.")
    return enqueue_job(
        organization_id=organization_id,
        kind=IMPORT_JOB,
        created_by=user_id,
        payload={"kind": kind, "csv": csv_text},
    )


def _record_lines(csv_text: str) -> dict[int, int]:
    """K-97 (2): {row as the importers count it: the file line on which that row starts}.

    It reads the text as csv.DictReader does (the first record is the header, a blank line is
    no row), but the blank lines still count, and a quoted cell holding a line break makes its
    row take more than one line. `line_num` is the number of lines the reader has read so far.
    """
    reader = csv.reader(io.StringIO(csv_text))
    next(reader, None)  # the header
    lines: dict[int, int] = {}
    first_line = reader.line_num + 1  # where the next record starts
    for record in reader:
        if record:  # csv.reader gives a blank line as [], which DictReader skips
            lines[len(lines) + 1] = first_line
        first_line = reader.line_num + 1
    return lines


def run_import_job(job: Job) -> dict[str, Any]:
    """Job handler of IMPORT_JOB; runs in the job's organisation (campus/core/jobs.py)."""
    kind = job.payload["kind"]
    rows = list(csv.DictReader(io.StringIO(job.payload["csv"])))
    lines = _record_lines(job.payload["csv"])
    importer = _importers[kind]
    with transaction.atomic():  # savepoint: a file with errors imports nothing
        problems = importer(rows, organization_id=job.organization_id, user_id=job.created_by)
        if problems:
            transaction.set_rollback(True)
    return {
        "kind": kind,
        "rows": len(rows),
        "imported": 0 if problems else len(rows),
        # K-97 (2): the file line, the header being line 1 (see _record_lines).
        "problems": [
            {"row": lines[problem.row], "column": problem.column, "problem": problem.problem}
            for problem in problems
        ],
    }
