"""Corrections after approval (REQ-GEN-07, helper part).

Before approval the owning office saves changes normally. After approval the module calls
`require_correction_reason` first, then saves with campus.core.locking.save_with_version
and writes the returned old and new values with the reason into the audit history, so the
original stays visible.
"""

from campus.core.errors import ApiError


def require_correction_reason(*, approved: bool, reason: str | None) -> str:
    """Return the reason (trimmed). After approval an empty reason is refused (422)."""
    text = (reason or "").strip()
    if approved and not text:
        raise ApiError(
            "REASON_REQUIRED",
            "This record is approved. A change needs a reason.",
            fields=[{"name": "reason", "problem": "required after approval"}],
        )
    return text
