"""Outbox events (TR-ARC-04, decision note 002): how one module reacts to a change in another.

The producer owns the schema. Its events.py defines one class per event it emits:

    class FirstInstalmentPaid(Event):
        EVENT_TYPE: ClassVar[str] = "first_instalment_paid"

        application_id: uuid.UUID
        paid_at: datetime

`Event` (below) gives every class `extra="forbid"`, `frozen=True` and VERSION 1. A payload
holds IDs and the few facts a handler needs, never names, phone numbers, narration or
amounts (TR-SEC-15).

Writing: `emit(FirstInstalmentPaid(...))` inside the transaction of the change. The row
gets the event type and version, the payload as JSON, the transaction's organisation, the
request id (TR-NFR-05) and the time. A change that rolls back leaves no event.

Reacting: the consumer writes `on_first_instalment_paid(event, delivery)` in its own
services.py and registers it once, in its AppConfig.ready():

    register(FirstInstalmentPaid, "admissions.enrol", on_first_instalment_paid)

The import of the producer's class is a visible import that import-linter checks
(contract 1). The name is stored in processed_event, so it must not change. The part of the
name before the first dot is the consuming app ("admissions").

A new version (decision note 002, "Versioning"). One name reads one version. While old
events are still in the outbox, the consumer keeps its version-1 handler and registers the
version-2 class under a new name:

    register(FirstInstalmentPaid, "admissions.enrol", on_first_instalment_paid)
    register(FirstInstalmentPaidV2, "admissions.enrol_v2", on_first_instalment_paid_v2)

An event goes only to the handlers whose class has the event's own version. A consumer app
that has such a handler skips its handlers of other versions for this event (so an app with
two handlers of one event type gives each a version-2 handler). A consumer app with no
handler of the event's version can never handle it: that is a permanent error of that app's
handlers only.

Delivering (the worker calls `dispatch_events`). Each (event, handler) pair runs in its own
transaction, which:
1. locks the event row (SKIP LOCKED, so another worker leaves it alone meanwhile);
2. skips the pair if processed_event already has its row;
3. in one savepoint, inserts the processed_event row, reads the payload into the handler's
   class and runs the handler.
The handler's writes and its processed_event row are saved together or not at all, so a
repeated delivery has no second effect. A handler that raises leaves nothing behind and
does not stop the other handlers; the event is tried again after the delays of TR-ARC-05
and is `failed` after its third failed round. A payload that does not fit its class, or a
version no handler of a consumer app reads, can never succeed: it is a permanent error of
that handler, which does not stop or undo the other handlers. The event is then `failed` at
the end of the round, without a retry. If another handler of the same event is waiting for
a retry, the event waits with it and is `failed` once that handler has succeeded or used
its last try.
A failed event keeps its masked error, which the system admin sees in the admin site
(campus/core/admin.py, which does not show the payload). A validation error is stored as
the place and kind of each problem, never the values. Handlers only write to the database;
email and other outside effects are jobs (TR-ARC-05).
"""

import logging
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from typing import Any, ClassVar

from django.db import connection, transaction
from django.utils import timezone
from pydantic import BaseModel, ConfigDict, ValidationError

from campus.core.jobs import MAX_ATTEMPTS, retry_delay
from campus.core.masking import mask_text
from campus.core.models import EventStatus, OutboxEvent, ProcessedEvent
from campus.core.request_id import get_request_id, set_request_id
from campus.core.tenancy import current_org_id, org_transaction, system_user_id

logger = logging.getLogger("campus.outbox")

# Events of one organisation looked at in one worker round.
DISPATCH_BATCH = 20


class Event(BaseModel):
    """Base class of every event payload class (decision note 002)."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    EVENT_TYPE: ClassVar[str]
    VERSION: ClassVar[int] = 1


@dataclass(frozen=True)
class Delivery:
    """What a handler gets besides the payload: which event this is and for whom it acts."""

    event_id: uuid.UUID
    organization_id: uuid.UUID
    occurred_at: datetime
    # TR-DAT-01: write this id in created_by / updated_by of the rows the handler changes.
    system_user_id: uuid.UUID


@dataclass(frozen=True)
class Subscription:
    event_class: type[Event]
    handler: Callable[[Any, Delivery], None]


# (event type, handler name) -> subscription, filled by the consumers' AppConfig.ready().
EVENT_HANDLERS: dict[tuple[str, str], Subscription] = {}


class PayloadError(Exception):
    """The stored event does not fit the handler's class; trying again cannot help."""


def register[E: Event](
    event_class: type[E], name: str, handler: Callable[[E, Delivery], None]
) -> None:
    """Run `handler` for every event of `event_class`'s type and version. Registering the
    same handler again changes nothing (AppConfig.ready() can run twice); a different
    handler or class under a name already taken for this event type is refused, so a new
    version needs a new name (see "A new version" above)."""
    key = (event_class.EVENT_TYPE, name)
    subscription = Subscription(event_class, handler)
    if EVENT_HANDLERS.setdefault(key, subscription) != subscription:
        raise ValueError(f"A handler named {name!r} is already registered for {key[0]!r}.")


def emit(event: Event) -> OutboxEvent:
    """Write `event` to the outbox in the transaction of the change (TR-ARC-04).

    The organisation is the transaction's (`app.org_id`). The row is written by the
    organisation's system user (TR-DAT-01); the person who made the change is in the
    change's own audit row.
    """
    if not connection.in_atomic_block:
        raise RuntimeError("emit() must run inside the transaction of the change.")
    organization_id = current_org_id()
    if organization_id is None:
        raise RuntimeError("emit() needs the transaction's organisation (app.org_id).")
    actor_id = system_user_id(organization_id)
    return OutboxEvent.objects.create(
        organization_id=organization_id,
        event_type=event.EVENT_TYPE,
        event_version=event.VERSION,
        payload=event.model_dump(mode="json"),
        request_id=get_request_id() or "",
        created_by=actor_id,
        updated_by=actor_id,
    )


def dispatch_events(organization_id: uuid.UUID, now: datetime) -> bool:
    """Deliver the due events of one organisation. Returns False if none was delivered.

    `now` is the time of this worker round: it decides which events are due, and a retry
    waits RETRY_DELAYS from it. `dispatched_at` records the real time.
    """
    with org_transaction(organization_id):
        due = list(
            OutboxEvent.objects.filter(status=EventStatus.PENDING, next_attempt_at__lte=now)
            .order_by("created_at", "id")
            .values_list("id", "event_type", "event_version")[:DISPATCH_BATCH]
        )
    delivered = False
    for event_id, event_type, event_version in due:
        if _deliver(organization_id, event_id, event_type, event_version, now):
            delivered = True
    return delivered


def _deliver(
    organization_id: uuid.UUID,
    event_id: uuid.UUID,
    event_type: str,
    event_version: int,
    now: datetime,
) -> bool:
    """One round for one event: each handler in its own transaction, then the outcome.
    Returns False if another worker is delivering the event or has just finished it."""
    readers, unread = _handlers_for(event_type, event_version)
    # Permanent errors (decision note 002): trying again cannot help.
    permanent = [
        f"{name}: {event_type} version {event_version}; the handler reads version {version}"
        for name, version in unread
    ]
    # Other errors: tried again after the delays of TR-ARC-05.
    retryable: list[str] = []
    for name in readers:
        with org_transaction(organization_id):
            event = _lock_if_due(event_id, now)
            if event is None:
                return False
            try:
                _run_handler(event, name)
            except PayloadError as exc:
                permanent.append(f"{name}: {exc}")
                logger.error("event cannot be read", extra=_log_fields(event, name))
            except ValidationError as exc:
                # A handler's own Pydantic check of payload values: no values either.
                retryable.append(f"{name}: ValidationError: {_validation_problems(exc)}")
                logger.error("event handler failed", extra=_log_fields(event, name))
            except Exception as exc:
                retryable.append(f"{name}: {type(exc).__name__}: {exc}")
                logger.error("event handler failed", extra=_log_fields(event, name))
    with org_transaction(organization_id):
        event = _lock_if_due(event_id, now)
        if event is None:
            return False
        for name, _ in unread:
            logger.error("event version not read", extra=_log_fields(event, name))
        if permanent or retryable:
            event.last_error = mask_text("; ".join(permanent + retryable))
        if retryable:
            event.attempts += 1
            if event.attempts < MAX_ATTEMPTS:
                event.next_attempt_at = now + retry_delay(event.attempts)
            else:
                event.status = EventStatus.FAILED
        elif permanent:
            event.status = EventStatus.FAILED
        else:
            event.status = EventStatus.DISPATCHED
            event.dispatched_at = timezone.now()
        _save(event)
    return True


def _handlers_for(event_type: str, event_version: int) -> tuple[list[str], list[tuple[str, int]]]:
    """Decision note 002, "Versioning": which handlers an event of this version goes to.

    Returns the names whose class reads this version (in registration order), and the
    names, with the version they read, of each consumer app none of whose handlers reads
    it. A consumer's handlers of another version are skipped when one of its handlers
    reads this version.
    """
    names = [
        (name, subscription.event_class.VERSION)
        for (handler_type, name), subscription in EVENT_HANDLERS.items()
        if handler_type == event_type
    ]
    readers = [name for name, version in names if version == event_version]
    reading_apps = {_consumer_app(name) for name in readers}
    unread = [(name, version) for name, version in names if _consumer_app(name) not in reading_apps]
    return readers, unread


def _consumer_app(name: str) -> str:
    """The consuming app, which starts the handler's name: admissions.enrol -> admissions."""
    return name.split(".", 1)[0]


def _lock_if_due(event_id: uuid.UUID, now: datetime) -> OutboxEvent | None:
    """Lock the event until the end of this transaction, if it is still due. None if
    another worker holds its lock or it is no longer pending (SKIP LOCKED: no waiting)."""
    return (
        OutboxEvent.objects.select_for_update(skip_locked=True)
        .filter(pk=event_id, status=EventStatus.PENDING, next_attempt_at__lte=now)
        .first()
    )


def _run_handler(event: OutboxEvent, name: str) -> None:
    """Run one handler for one locked event, unless it has already run for it."""
    if ProcessedEvent.objects.filter(event=event, handler=name).exists():
        return  # a repeated delivery: this handler has already run for this event
    subscription = EVENT_HANDLERS[(event.event_type, name)]
    delivery = Delivery(
        event_id=event.id,
        organization_id=event.organization_id,
        occurred_at=event.occurred_at,
        system_user_id=system_user_id(event.organization_id),
    )
    # Logs and audit rows written by the handler carry the id of the request that caused it.
    set_request_id(event.request_id or None)
    try:
        with transaction.atomic():  # savepoint: the handler's writes and its "done" row
            ProcessedEvent.objects.create(
                organization_id=event.organization_id, event=event, handler=name
            )
            subscription.handler(_read_payload(event, subscription.event_class), delivery)
    finally:
        set_request_id(None)


def _read_payload(event: OutboxEvent, event_class: type[Event]) -> Event:
    """The stored payload as the handler's class (decision note 002). The class is of the
    event's version: `_handlers_for` chose the handler by it."""
    try:
        return event_class.model_validate(event.payload)
    except ValidationError as exc:
        problems = _validation_problems(exc)
        raise PayloadError(f"payload does not fit {event_class.__name__}: {problems}") from None


def _validation_problems(exc: ValidationError) -> str:
    """Where and what kind of problem, never the values (TR-SEC-15, docs/02 §3: the system
    admin who reads last_error sees no payment or document content).

    str(exc) is not used: Pydantic writes each input value into it ("input_value=...").
    """
    return "; ".join(
        f"{'.'.join(str(part) for part in error['loc'])}: {error['type']}" for error in exc.errors()
    )


def _save(event: OutboxEvent) -> None:
    event.version += 1
    event.updated_by = system_user_id(event.organization_id)  # TR-DAT-01
    event.save()


def _log_fields(event: OutboxEvent, handler: str) -> dict[str, str]:
    return {"event_id": str(event.id), "type": event.event_type, "handler": handler}
