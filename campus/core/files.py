"""Uploaded files (TR-SEC-06) and the malware-scan stub (TR-SEC-07, L-03).

A module's upload endpoint calls `store_upload(upload, ...)`, which
1. refuses files over 10 MB, and any type other than PDF, JPG or PNG, detected from the
   first bytes of the content (the file name and the client's Content-Type are ignored);
2. runs the malware scan (a stub that always answers "clean");
3. saves the file under a random name in settings.UPLOAD_ROOT, which is outside the web
   root and never served directly;
4. records it as a StoredFile row, which the module points at by id.

To let a user open a file, the module first checks that this user may see it (TR-SEC-04),
then gives them `issue_file_link(file_id, user_id=...)`. The link works for 5 minutes and
only for that user (GET /api/v1/files/{token}, campus/core/api.py).
"""

import hashlib
import secrets
import uuid
from pathlib import Path

import filetype
from django.conf import settings
from django.core import signing
from django.core.files.uploadedfile import UploadedFile
from django.urls import reverse

from campus.core import audit
from campus.core.errors import ApiError, get_or_404
from campus.core.models import ActorType, StoredFile

MAX_UPLOAD_BYTES = 10 * 1024 * 1024  # TR-SEC-06: at most 10 MB
ALLOWED_TYPES = {"application/pdf": "pdf", "image/jpeg": "jpg", "image/png": "png"}
LINK_VALID_SECONDS = 5 * 60  # TR-SEC-06: link valid for 5 minutes
_LINK_SALT = "campus.core.files.link"
CLEAN = "clean"


def detect_type(head: bytes) -> str | None:
    """The MIME type from the file's first bytes, if it is one we accept; otherwise None."""
    kind = filetype.guess(head)
    if kind is None or kind.mime not in ALLOWED_TYPES:
        return None
    return str(kind.mime)


def check_upload(upload: UploadedFile) -> str:
    """Refuse a file that breaks TR-SEC-06; return its detected type."""
    size = upload.size or 0
    if size == 0:
        _refuse_file("The file is empty.")
    if size > MAX_UPLOAD_BYTES:
        _refuse_file("The file is larger than 10 MB.")
    upload.seek(0)
    head = upload.read(8192)  # filetype looks at most at the first 8192 bytes
    upload.seek(0)
    content_type = detect_type(head)
    if content_type is None:
        _refuse_file("Only PDF, JPG or PNG files are accepted (checked from the content).")
    return str(content_type)


def _refuse_file(problem: str) -> None:
    raise ApiError("MALFORMED_REQUEST", problem, fields=[{"name": "file", "problem": problem}])


def scan_for_malware(content: Path | bytes) -> str:
    """TR-SEC-07 stub (L-03): the interface a real scanner would fill; always "clean".

    `content` is a saved file (store_upload) or the bytes of an upload that is not kept as a
    file (a CSV import, campus/core/imports.py). Callers refuse anything but CLEAN.
    """
    return CLEAN


def upload_path(stored: StoredFile) -> Path:
    return Path(settings.UPLOAD_ROOT) / stored.storage_name


def store_upload(
    upload: UploadedFile, *, organization_id: uuid.UUID, user_id: uuid.UUID
) -> StoredFile:
    """Check, scan and save one uploaded file (see the module docstring)."""
    content_type = check_upload(upload)
    folder = Path(settings.UPLOAD_ROOT)
    folder.mkdir(parents=True, exist_ok=True)
    storage_name = secrets.token_hex(16)  # random; the client's file name is not used
    path = folder / storage_name
    digest = hashlib.sha256()
    with path.open("xb") as out:  # "x": never overwrite an existing file
        for chunk in upload.chunks():
            digest.update(chunk)
            out.write(chunk)
    scan_result = scan_for_malware(path)
    if scan_result != CLEAN:
        path.unlink()
        _refuse_file("The file failed the malware scan.")
    return StoredFile.objects.create(
        organization_id=organization_id,
        storage_name=storage_name,
        content_type=content_type,
        size_bytes=upload.size or 0,
        sha256=digest.hexdigest(),
        scan_result=scan_result,
        created_by=user_id,
        updated_by=user_id,
    )


def issue_file_link(file_id: uuid.UUID, *, user_id: uuid.UUID) -> str:
    """A download URL for one user, valid for 5 minutes. Check permission before calling."""
    token = signing.TimestampSigner(salt=_LINK_SALT).sign_object(
        {"file": str(file_id), "user": str(user_id)}
    )
    return reverse("api-v1:file_download", kwargs={"token": token})


def open_file_link(token: str, *, user_id: uuid.UUID) -> StoredFile:
    """The file behind a link, or 404 if the link is changed, expired or someone else's
    (T-12), or the file belongs to another organisation (TR-API-07).

    A genuine, unexpired link used by another user also writes an `access_denied` audit row
    naming that user and the file (TR-SEC-09). The request commits on 4xx (decision note
    005), so the row stays although the answer is 404.
    """
    try:
        data = signing.TimestampSigner(salt=_LINK_SALT).unsign_object(
            token, max_age=LINK_VALID_SECONDS
        )
    except signing.BadSignature:  # also covers an expired link (SignatureExpired)
        raise ApiError("NOT_FOUND", "Not found.") from None
    stored = get_or_404(StoredFile.objects, id=data["file"])
    if data.get("user") != str(user_id):
        audit.record_audit(  # TR-SEC-09: denied access, recorded although answered as 404
            organization_id=stored.organization_id,
            actor_type=ActorType.PERSON,
            actor_id=user_id,
            action=audit.AuditAction.ACCESS_DENIED,
            object_type="stored_file",
            object_id=stored.id,
            reason="file link issued to another user",
        )
        raise ApiError("NOT_FOUND", "Not found.")
    return stored
