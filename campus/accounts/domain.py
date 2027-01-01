"""Sign-in rules: lockout (TR-SEC-02) and access end dates (REQ-GEN-15); the user form's
department label (D-53) and own-roles rule (D-58).

Pure functions: no Django, no database, no clock (the caller passes the current time).
"""

import uuid
from collections.abc import Collection, Iterable
from datetime import datetime, timedelta

# TR-SEC-02
FAILURES_BEFORE_LOCK = 5
FAILURE_WINDOW = timedelta(minutes=15)
LOCK_DURATION = timedelta(minutes=15)

# Failures older than this can no longer lock: five failures span less than FAILURE_WINDOW,
# and the lock they start ends LOCK_DURATION after the fifth.
FAILURE_LOOKBACK = FAILURE_WINDOW + LOCK_DURATION


def normalise_email(email: str) -> str:
    """Emails are stored and compared in lower case, without surrounding spaces."""
    return email.strip().lower()


def locked_until(failure_times: Iterable[datetime], now: datetime) -> datetime | None:
    """TR-SEC-02: when the lock on one email ends, or None if the email is not locked at `now`.

    `failure_times` are the failed sign-ins recorded for that email. A failure that is the
    fifth within FAILURE_WINDOW starts a lock of LOCK_DURATION. Attempts refused because of a
    lock are not recorded as failures, so they never extend it.
    """
    times = sorted(failure_times)
    lock_ends = [
        times[i] + LOCK_DURATION
        for i in range(FAILURES_BEFORE_LOCK - 1, len(times))
        # times[i] and the four failures before it are five failures within the window
        if times[i] - times[i - (FAILURES_BEFORE_LOCK - 1)] < FAILURE_WINDOW
    ]
    latest = max(lock_ends, default=None)
    if latest is not None and now < latest:
        return latest
    return None


def access_has_ended(valid_until: datetime | None, now: datetime) -> bool:
    """REQ-GEN-15: True once the access end date `valid_until` has passed at `now`.

    None means the user has no end date. The caller passes real time, never the demo clock
    (decision note 003).
    """
    return valid_until is not None and now > valid_until


DEPARTMENT_MAX_LENGTH = 100  # docs/03 §3.2 app_user, D-53


def clean_department(department: str | None) -> str | None:
    """W-14, D-53, ruling R32: the label without surrounding spaces; blank means none.

    Raises ValueError when more than DEPARTMENT_MAX_LENGTH characters are left.
    """
    if department is None or not department.strip():
        return None
    department = department.strip()
    if len(department) > DEPARTMENT_MAX_LENGTH:
        raise ValueError(f"at most {DEPARTMENT_MAX_LENGTH} characters")
    return department


def changes_own_roles(
    actor_id: uuid.UUID,
    user_id: uuid.UUID,
    current_roles: Collection[str],
    requested_roles: Collection[str],
) -> bool:
    """W-24, D-58, rulings R25 and R30: True when the actor would change their own role set
    (docs/02 §3 "not own role"). Sending the same roles back, in any order, is no change."""
    return actor_id == user_id and set(requested_roles) != set(current_roles)
