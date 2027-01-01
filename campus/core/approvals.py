"""Approvals (REQ-GEN-04, core part): POST /approvals/{id}/decision (docs/03 §5.2).

How a module uses it:

1. Once, in its AppConfig.ready(): `register_approval_handler("refund", on_refund_decision)`.
2. When a record needs approval:
   `request_approval(kind="refund", ..., approver_role="finance_head")`.
   The module names the role that decides (REQ-GEN-04, docs/02 §3).
3. When someone decides, core checks: the record is still pending, the decider is not the
   requester, and the decider has `approver_role`. Then it calls the module's handler in
   the same transaction: `on_refund_decision(approval, approved, decided_by)`. The handler
   applies the decision to the module's record, and may refuse with an ApiError (for
   example FORBIDDEN for a department check, or NO_SEAT). Then the decision and every
   write of the handler are undone, and core records the refused attempt in the audit
   history (`approval_refused`), so the handler does not write its own refusal row
   (decision note 005).
"""

import uuid
from collections.abc import Callable, Collection
from typing import Any

from django.db import models, transaction
from django.utils import timezone

from campus.core.audit import record_audit
from campus.core.errors import ApiError, get_or_404
from campus.core.models import ActorType, Approval, ApprovalStatus
from campus.core.transitions import change_status

APPROVAL_TRANSITIONS: dict[str, set[str]] = {
    ApprovalStatus.PENDING: {ApprovalStatus.APPROVED, ApprovalStatus.REJECTED},
}

# handler(approval, approved, decided_by)
ApprovalHandler = Callable[[Approval, bool, uuid.UUID], None]

# kind -> the module function that applies a decision. Filled by register_approval_handler.
_handlers: dict[str, ApprovalHandler] = {}


def register_approval_handler(kind: str, handler: ApprovalHandler) -> None:
    """Called once per kind from the owning module's AppConfig.ready()."""
    if _handlers.get(kind, handler) is not handler:
        raise RuntimeError(f"Approval kind {kind!r} already has a handler.")
    _handlers[kind] = handler


def request_approval(
    *,
    organization_id: uuid.UUID,
    kind: str,
    object_type: str,
    object_id: uuid.UUID,
    approver_role: str,
    requested_by: uuid.UUID,
) -> Approval:
    """Create a pending approval for one record. Run it in the module's own transaction."""
    if kind not in _handlers:
        raise RuntimeError(f"No handler registered for approval kind {kind!r}.")
    return Approval.objects.create(
        organization_id=organization_id,
        kind=kind,
        object_type=object_type,
        object_id=object_id,
        approver_role=approver_role,
        requested_by=requested_by,
        created_by=requested_by,
        updated_by=requested_by,
    )


def pending_approvals_for(
    user_id: uuid.UUID, user_roles: Collection[str]
) -> models.QuerySet[Approval]:
    """W-08: the pending approvals this user may decide, i.e. the ones that pass the two
    checks of decide_approval below (approver role held, not the requester; REQ-GEN-04)."""
    return Approval.objects.filter(
        status=ApprovalStatus.PENDING, approver_role__in=list(user_roles)
    ).exclude(requested_by=user_id)


def decide_approval(
    approval_id: uuid.UUID,
    *,
    approve: bool,
    note: str,
    user_id: uuid.UUID,
    user_roles: Collection[str],
) -> Approval:
    """Approve or reject. Raises ApiError NOT_FOUND, FORBIDDEN or INVALID_TRANSITION, or
    whatever the module's handler raises."""
    approval = get_or_404(Approval.objects, id=approval_id)  # other organisation: 404 too
    if approval.requested_by == user_id:
        _refuse(approval, user_id, "You cannot decide your own request.")
    if approval.approver_role not in user_roles:
        _refuse(approval, user_id, "Your role cannot decide this request.")
    handler = _handlers[approval.kind]
    to_status = ApprovalStatus.APPROVED if approve else ApprovalStatus.REJECTED
    try:
        with transaction.atomic():  # savepoint: a refusal undoes the decision and its writes
            change = change_status(
                Approval,
                pk=approval.id,
                to_status=to_status,
                allowed=APPROVAL_TRANSITIONS,
                user_id=user_id,
                changes={"decided_by": user_id, "decided_at": timezone.now(), "note": note},
            )
            approval.refresh_from_db()
            handler(approval, approve, user_id)
            _audit(
                approval,
                user_id,
                action=f"approval_{to_status}",
                changes={"status": [change.from_status, change.to_status]},
                reason=note,
            )
    except ApiError as refusal:
        # Decision note 005 (TR-CON-01, TR-CON-02, TR-CON-05): the savepoint above has undone
        # the decision and everything the handler wrote; this row of the refused attempt is
        # written after it and stays, because a 4xx response commits the request.
        _audit(
            approval,
            user_id,
            action="approval_refused",
            changes={},
            reason=f"{refusal.code}: {refusal.message}",
        )
        raise
    return approval


def _refuse(approval: Approval, user_id: uuid.UUID, message: str) -> None:
    # The audit row stays: a 403 response commits the request transaction (T-07).
    _audit(approval, user_id, action="access_denied", changes={}, reason=message)
    raise ApiError("FORBIDDEN", message)


def _audit(
    approval: Approval,
    user_id: uuid.UUID,
    *,
    action: str,
    changes: dict[str, Any],
    reason: str,
) -> None:
    """REQ-GEN-05: approvals and refused attempts are recorded (masked, TR-SEC-15)."""
    record_audit(
        organization_id=approval.organization_id,
        actor_type=ActorType.PERSON,
        actor_id=user_id,
        action=action,
        object_type="approval",
        object_id=approval.id,
        changes=changes,
        reason=reason,
    )
