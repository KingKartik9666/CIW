"""Rules as data: approved, versioned settings rows (TR-ARC-09, REQ-ADM-09).

A module reads a policy value with `get_setting("comms.quiet_hours").value` and passes it
to its domain function. A change is proposed as a new revision and becomes the value in
use only after the registrar approves it (REQ-GEN-04: policies) through
POST /approvals/{id}/decision. The handler `decide_setting` is registered in
campus/core/apps.py.
"""

import uuid
from collections.abc import Collection, Iterable
from typing import Any

from django.db.models import Max, QuerySet
from django.utils import timezone

from campus.core.approvals import decide_approval, request_approval
from campus.core.errors import ApiError
from campus.core.models import Approval, Setting, SettingStatus
from campus.core.tenancy import system_user_id
from campus.core.transitions import change_status

APPROVAL_KIND = "setting"
APPROVER_ROLE = "registrar"  # REQ-GEN-04 (role name from docs/02 §3)

SETTING_TRANSITIONS: dict[str, set[str]] = {
    SettingStatus.PROPOSED: {SettingStatus.APPROVED, SettingStatus.REJECTED},
}


class SettingMissing(LookupError):
    """No approved revision exists for the key in this organisation."""


def get_setting(key: str) -> Setting:
    """The newest approved revision of `key` in the current organisation.

    The row also carries `revision`, `source` and `approved_at`, so a module can record
    which rule it applied.
    """
    row = (
        Setting.objects.filter(key=key, status=SettingStatus.APPROVED).order_by("-revision").first()
    )
    if row is None:
        raise SettingMissing(f"No approved setting {key!r} in this organisation.")
    return row


def list_settings() -> QuerySet[Setting]:
    """W-20, D-56: per key, the newest approved revision (the value in use), plus the newest
    revision when it is proposed or rejected. A key may therefore appear twice."""
    newest_first = Setting.objects.order_by("key", "-revision").distinct("key")
    in_use = newest_first.filter(status=SettingStatus.APPROVED).values_list("id", flat=True)
    newest = newest_first.values_list("id", flat=True)
    return Setting.objects.filter(id__in=[*in_use, *newest])


def approval_ids(setting_ids: Iterable[uuid.UUID]) -> dict[uuid.UUID, uuid.UUID]:
    """W-20: setting revision ID -> the ID of its approval row (a Setting has no approval
    column). A revision without an approval row is left out (ruling R39)."""
    rows = Approval.objects.filter(kind=APPROVAL_KIND, object_id__in=list(setting_ids))
    return dict(rows.values_list("object_id", "id"))


def propose_setting(
    *,
    organization_id: uuid.UUID,
    key: str,
    value: Any,
    source: str,
    user_id: uuid.UUID,
) -> tuple[Setting, Approval]:
    """Create the next revision of `key` as proposed, and its approval request."""
    if not source.strip():
        raise ApiError(
            "MALFORMED_REQUEST",
            "A setting needs its source.",
            fields=[{"name": "source", "problem": "required"}],
        )
    last = Setting.objects.filter(key=key).aggregate(last=Max("revision"))["last"] or 0
    setting = Setting.objects.create(
        organization_id=organization_id,
        key=key,
        revision=last + 1,
        value=value,
        source=source.strip(),
        created_by=user_id,
        updated_by=user_id,
    )
    approval = request_approval(
        organization_id=organization_id,
        kind=APPROVAL_KIND,
        object_type="setting",
        object_id=setting.id,
        approver_role=APPROVER_ROLE,
        requested_by=user_id,
    )
    return setting, approval


def propose_and_approve_setting(
    *,
    organization_id: uuid.UUID,
    key: str,
    value: Any,
    source: str,
    registrar_id: uuid.UUID,
    registrar_roles: Collection[str],
) -> Setting:
    """For seeds and tests (L54(a)): the organisation's system user proposes the revision
    and the registrar approves it, through the approval's own checks (the decider is not
    the requester and holds the approver role, campus/core/approvals.py).

    Core cannot read accounts (decision note 001), so the caller passes the registrar's
    roles (for example `accounts.selectors.user_roles(registrar_id)`). Run it in a
    transaction set to the organisation. Returns the approved row.
    """
    setting, approval = propose_setting(
        organization_id=organization_id,
        key=key,
        value=value,
        source=source,
        user_id=system_user_id(organization_id),
    )
    decide_approval(
        approval.id, approve=True, note="", user_id=registrar_id, user_roles=registrar_roles
    )
    setting.refresh_from_db()
    return setting


def decide_setting(approval: Approval, approved: bool, decided_by: uuid.UUID) -> None:
    """Approval handler for kind "setting"."""
    if approved:
        change_status(
            Setting,
            pk=approval.object_id,
            to_status=SettingStatus.APPROVED,
            allowed=SETTING_TRANSITIONS,
            user_id=decided_by,
            changes={"approved_by": decided_by, "approved_at": timezone.now()},
        )
    else:
        change_status(
            Setting,
            pk=approval.object_id,
            to_status=SettingStatus.REJECTED,
            allowed=SETTING_TRANSITIONS,
            user_id=decided_by,
        )
