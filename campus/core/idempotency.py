"""Safe retries of important creates (REQ-GEN-09, TR-API-04).

In the endpoint, wrap the create:

    @router.post("/applications", response={201: ApplicationOut})
    def create_application(request, payload: ApplicationIn):
        def create():
            application = services.create_application(...)
            return 201, ApplicationOut.from_orm(application).model_dump()
        return run_once(request, create)

The body may hold UUIDs and times; run_once writes them as the rest of the API does, times
with the organisation's offset (TR-API-09, campus/core/renderers.py).

With an Idempotency-Key header:
- first request: `create()` runs and its answer is stored with a hash of the request;
- same key, same request: the stored answer comes back and nothing is created again;
- same key, different request (or another user): 422 IDEMPOTENCY_MISMATCH.
Without the header, `create()` simply runs.

Only a successful answer is stored. Keys are kept 24 hours (docs/03 §3.2).

When `create()` refuses with an ApiError (TR-CON-01 NO_SEAT, TR-CON-02 OVER_ALLOCATED,
TR-CON-05 LOAD_LIMIT, ...):
- its business writes and the key are undone together, so the client may retry with the
  same key and the create runs again;
- the audit rows that `create()` wrote with `record_audit` and that were still in place
  when it raised are written back with the same id and content, in the order they were
  written. The database gives each the time of the write-back (migration 0012, K-21). So
  the refusal keeps its audit row, as it would without a key ("only the audit row of the
  refusal is kept"; the request transaction commits on 4xx, decision note 005).
Any other exception undoes everything, audit rows included (a crash is a 500).

Rule for a module's keyed create: find the refusal (after the row lock and recheck), write
its audit row with `record_audit`, then raise the ApiError. Write that row outside any
`transaction.atomic()` block of your own that the refusal rolls back, or it is gone before
`run_once` can keep it.
"""

import hashlib
import uuid
from collections.abc import Callable
from datetime import datetime, timedelta
from typing import Any

from django.db import IntegrityError, transaction
from django.http import HttpRequest, JsonResponse
from django.utils import timezone

from campus.core.audit import collect_audit_rows
from campus.core.errors import ApiError
from campus.core.models import AuditEvent, IdempotencyKey, Job
from campus.core.parser import refuse_nul
from campus.core.renderers import ApiJSONEncoder, json_ready

# TR-ARC-06: the daily schedule that deletes expired keys (registered in campus/core/apps.py).
EXPIRY_SCHEDULE = "core.delete_expired_idempotency_keys"
IDEMPOTENCY_HEADER = "Idempotency-Key"
REPLAYED_HEADER = "Idempotent-Replayed"
KEEP_FOR = timedelta(hours=24)
MAX_KEY_LENGTH = 255

# create() returns (HTTP status, JSON-ready body).
Create = Callable[[], tuple[int, Any]]


def request_hash(method: str, path: str, user_id: uuid.UUID | None, body: bytes) -> str:
    """Fingerprint of a request. The user is part of it, so one user's key never returns
    another user's answer."""
    digest = hashlib.sha256()
    digest.update(f"{method}\n{path}\n{user_id}\n".encode())
    digest.update(body)
    return digest.hexdigest()


def run_once(request: HttpRequest, create: Create) -> JsonResponse:
    """Run `create()` once per Idempotency-Key (see the module docstring)."""
    key = request.headers.get(IDEMPOTENCY_HEADER)
    if key is None:
        status, body = create()
        return _json(status, body)
    if not key.strip() or len(key) > MAX_KEY_LENGTH:
        raise ApiError(
            "MALFORMED_REQUEST",
            "The Idempotency-Key header must be 1 to 255 characters.",
            fields=[{"name": IDEMPOTENCY_HEADER, "problem": "1 to 255 characters"}],
        )
    refuse_nul({IDEMPOTENCY_HEADER: key})  # TR-SEC-05: PostgreSQL text cannot store NUL
    user_id = request.user.pk
    if user_id is None:
        raise RuntimeError("run_once() needs a signed-in user (the key records who sent it).")
    fingerprint = request_hash(request.method or "", request.get_full_path(), user_id, request.body)
    # A key older than 24 hours is free again.
    IdempotencyKey.objects.filter(key=key, created_at__lt=timezone.now() - KEEP_FOR).delete()

    refusal_audit_rows: list[AuditEvent] = []
    try:
        with transaction.atomic():  # savepoint: an ApiError from create() undoes the key too
            try:
                with transaction.atomic():  # savepoint for the claim alone
                    claim = IdempotencyKey.objects.create(
                        organization_id=request.org_id,  # type: ignore[attr-defined]
                        key=key,
                        request_hash=fingerprint,
                        created_by=user_id,
                        updated_by=user_id,
                    )
            except IntegrityError:
                # The key is taken. If another request with this key is still running, the
                # insert above waited for it to finish, so its answer is stored by now.
                return _replay(key, fingerprint)
            with collect_audit_rows() as written:
                try:
                    status, body = create()
                except ApiError:
                    # Read back the rows still in place: create() may have undone some of
                    # its own rows already, and those must not come back.
                    # Keep the write order: the database stamps each written-back row with
                    # its own time (migration 0012, K-21), in the order they are written.
                    written_ids = [row.pk for row in written]
                    still_there = AuditEvent.objects.in_bulk(written_ids)
                    refusal_audit_rows = [
                        still_there[pk] for pk in written_ids if pk in still_there
                    ]
                    raise
            body = json_ready(body)  # stored exactly as first sent, so a replay is identical
            claim.response_status = status
            claim.response_body = body
            claim.save(update_fields=["response_status", "response_body"])
    except ApiError:
        # The savepoint is rolled back by now: the business writes and the key are gone.
        # TR-CON-01/02/05: the refusal keeps its audit rows (same id and content, in write
        # order); each gets the time of this write-back (migration 0012, K-21).
        AuditEvent.objects.bulk_create(refusal_audit_rows)
        raise
    return _json(status, body)


def _replay(key: str, fingerprint: str) -> JsonResponse:
    stored = IdempotencyKey.objects.get(key=key)
    if stored.request_hash != fingerprint:
        raise ApiError(
            "IDEMPOTENCY_MISMATCH",
            "This Idempotency-Key was already used for a different request.",
            fields=[{"name": IDEMPOTENCY_HEADER, "problem": "already used for another request"}],
        )
    if stored.response_status is None:  # cannot happen: the claim and answer commit together
        raise RuntimeError(f"Idempotency key {stored.id} has no stored answer.")
    response = _json(stored.response_status, stored.response_body)
    response[REPLAYED_HEADER] = "true"
    return response


def _json(status: int, body: Any) -> JsonResponse:
    return JsonResponse(body, status=status, safe=False, encoder=ApiJSONEncoder)


def delete_expired_keys(now: datetime) -> int:
    """Delete the current organisation's keys older than 24 hours; returns how many.

    For the worker's daily schedule (TR-ARC-06), run once per organisation.
    """
    deleted, _ = IdempotencyKey.objects.filter(created_at__lt=now - KEEP_FOR).delete()
    return deleted


def delete_expired_keys_job(job: Job) -> dict[str, int]:
    """Job handler of the daily schedule EXPIRY_SCHEDULE; runs in the job's organisation."""
    return {"deleted": delete_expired_keys(timezone.now())}
