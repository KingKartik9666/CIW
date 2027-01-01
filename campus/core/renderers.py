"""JSON output of the API: every time carries its offset (TR-API-09).

Times are stored in UTC (TR-DAT-03). OrganizationMiddleware switches Django's current time
zone to the signed-in user's organisation (Asia/Kolkata in the reference scenario), and the
encoder below writes each time in that zone with its offset, for example
"2026-12-12T18:00:00+05:30". Without an organisation the zone is UTC and the time ends in
"+00:00".

campus/config/api.py gives the project API `renderer=ApiJSONRenderer()`. Error bodies
(campus/core/errors.py) and stored idempotent answers (campus/core/idempotency.py) use the
same encoder.
"""

import datetime as dt
import json
from typing import Any

from django.utils import timezone
from ninja.renderers import JSONRenderer
from ninja.responses import NinjaJSONEncoder


class ApiJSONEncoder(NinjaJSONEncoder):
    """Ninja's encoder (UUID, Decimal, dates, schemas), with times in the current time zone.

    A time without a time zone raises ValueError: it is a bug, because USE_TZ is on.
    """

    def default(self, o: Any) -> Any:
        if isinstance(o, dt.datetime):
            return timezone.localtime(o).isoformat()
        return super().default(o)


class ApiJSONRenderer(JSONRenderer):
    encoder_class = ApiJSONEncoder


def json_ready(data: Any) -> Any:
    """`data` as plain JSON values (str, int, list, dict ...), times written as above."""
    return json.loads(json.dumps(data, cls=ApiJSONEncoder))
