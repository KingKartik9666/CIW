"""Rate limits (TR-SEC-08) with Django Ninja's throttling.

- Every endpoint: 120 requests a minute per signed-in user (API_THROTTLES, set on the
  NinjaAPI in campus/config/api.py). A caller who is not signed in (POST /auth/login) is
  counted by the address of the connection, REMOTE_ADDR, never by X-Forwarded-For
  (`NINJA_NUM_PROXIES = 0` in campus/config/settings.py).
- AI task endpoints add 10 a minute: `@router.post(..., throttle=AI_TASK_THROTTLES)`.
  A throttle given to an endpoint replaces the API's, so this list repeats the 120 limit.
- The admin site's sign-in: 120 POSTs a minute per address (PerAddressThrottle; ruling
  K-110; campus/accounts/admin_site.py).

A refused request gets 429 RATE_LIMITED with a Retry-After header (TR-API-10): the seconds
until the oldest request in the last minute stops counting, so the next one is allowed.
Ninja passes `wait()` to the error handler (campus/core/errors.py) and sets the header.

Counters live in Django's cache. The default local-memory cache is per process, which is
right for one web process (the demo); several web processes would need a shared cache.
"""

from django.http import HttpRequest
from ninja.throttling import BaseThrottle, UserRateThrottle

USER_RATE = "120/m"
AI_TASK_RATE = "10/m"


class PerUserThrottle(UserRateThrottle):
    """Ninja's per-user throttle, with a wait that is always a number (TR-API-10)."""

    def wait(self) -> float:
        """Seconds until the oldest counted request leaves the window (called after a refusal,
        so the list of counted requests is not empty)."""
        assert self.duration is not None
        oldest = self.history[-1] if self.history else self.now
        return max(1.0, self.duration - (self.now - oldest))


class AiTaskThrottle(PerUserThrottle):
    """Per user, with its own counter ("ai"), so only AI task requests count towards it."""

    scope = "ai"


class PerAddressThrottle(PerUserThrottle):
    """Per address (REMOTE_ADDR, as above), signed in or not, with its own counter
    ("address"), so API requests do not count towards it."""

    scope = "address"

    def get_cache_key(self, request: HttpRequest) -> str:
        return self.cache_format % {"scope": self.scope, "ident": self.get_ident(request)}


_per_user = PerUserThrottle(USER_RATE)
API_THROTTLES: list[BaseThrottle] = [_per_user]
AI_TASK_THROTTLES: list[BaseThrottle] = [_per_user, AiTaskThrottle(AI_TASK_RATE)]
