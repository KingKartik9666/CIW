"""Daily AI cost limit per organisation (TR-AI-07).

Today's spend is the sum of `ai_call.cost_paise` since midnight in the organisation's
time zone (TR-DAT-03). The limit is the newest approved settings row "ai.daily_limit_paise"
(TR-ARC-09), whose value is whole paise (TR-DAT-02). Without an approved row the limit is
Rs 100 (TR-AI-07); a proposed revision counts only after the registrar approves it.

Owner ruling K-21 (reserve first): a call may start only if the most one call may cost still
fits within the limit, so the spend never passes the limit. The gateway checks this while it
holds the organisation's turn (campus.core.ai.gateway), so callers at the same moment cannot
all count the same room.
"""

import datetime as dt
import math
from dataclasses import dataclass
from enum import StrEnum
from zoneinfo import ZoneInfo

from django.db.models import Sum
from django.utils import timezone

from campus.core.ai.providers import STUB_COST_PAISE
from campus.core.models import AiCall, Organization
from campus.core.settings_rows import SettingMissing, get_setting

WARNING_PERCENT = 80  # TR-AI-07
LIMIT_SETTING_KEY = "ai.daily_limit_paise"  # TR-AI-07, TR-ARC-09
DEFAULT_LIMIT_PAISE = 10_000  # TR-AI-07: Rs 100 while no approved row exists
# K-21: what each call reserves before it starts. A provider gives its cost only after the
# call, so this is the most one call may cost: the stub's price, as the stub is the only
# provider of this build (TR-ARC-08). A call that costs more is logged at its real cost.
RESERVE_PAISE_PER_CALL = STUB_COST_PAISE


class CostLevel(StrEnum):
    OK = "ok"
    WARNING = "warning"  # at or above 80% of the limit
    PAUSED = "paused"  # at or above 100%: AI features pause, manual entry continues


def cost_level(spent_paise: int, limit_paise: int) -> CostLevel:
    """TR-AI-07 thresholds. A limit of 0 pauses AI for the organisation."""
    if spent_paise >= limit_paise:
        return CostLevel.PAUSED
    if spent_paise * 100 >= limit_paise * WARNING_PERCENT:
        return CostLevel.WARNING
    return CostLevel.OK


def reserve_fits(spent_paise: int, limit_paise: int) -> bool:
    """K-21: True when one more call, at its reserve, keeps today's spend within the limit."""
    return spent_paise + RESERVE_PAISE_PER_CALL <= limit_paise


def local_day_start(now: dt.datetime, time_zone: str) -> dt.datetime:
    """Midnight at the start of `now`'s day in the given time zone (TR-DAT-03)."""
    local_now = now.astimezone(ZoneInfo(time_zone))
    return local_now.replace(hour=0, minute=0, second=0, microsecond=0)


def seconds_until_next_day(time_zone: str, now: dt.datetime | None = None) -> int:
    """Seconds until the daily spend starts again at the next midnight in the organisation's
    time zone: the Retry-After of 429 DAILY_AI_LIMIT (TR-API-10, TR-AI-07). Real time."""
    now = now or timezone.now()
    next_day = local_day_start(now, time_zone) + dt.timedelta(days=1)
    return max(1, math.ceil((next_day - now).total_seconds()))


@dataclass(frozen=True)
class CostStatus:
    spent_paise: int
    limit_paise: int
    level: CostLevel


def daily_limit_paise() -> int:
    """The daily limit of the transaction's organisation (TR-AI-07, TR-ARC-09).

    get_setting reads only approved rows, and row-level security shows only the
    organisation of the current transaction (TR-DAT-07).
    """
    try:
        return int(get_setting(LIMIT_SETTING_KEY).value)
    except SettingMissing:
        return DEFAULT_LIMIT_PAISE


def daily_cost_status(organization: Organization, now: dt.datetime | None = None) -> CostStatus:
    """Today's AI spend of one organisation against its limit.

    Call it inside that organisation's transaction (a request, or org_transaction in a job).
    """
    day_start = local_day_start(now or timezone.now(), organization.time_zone)
    total = AiCall.objects.filter(organization=organization, created_at__gte=day_start).aggregate(
        total=Sum("cost_paise")
    )["total"]
    spent = total or 0
    limit = daily_limit_paise()
    return CostStatus(spent_paise=spent, limit_paise=limit, level=cost_level(spent, limit))
