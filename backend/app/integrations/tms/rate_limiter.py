"""Async sliding-window rate limiters, one per TMS API key, shared by all callers in this process."""

import asyncio
import hashlib
import time
from collections import deque
from collections.abc import Awaitable, Callable
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from functools import lru_cache

WINDOW_SECONDS = 60.0
DEFAULT_REQUESTS_PER_MINUTE = 28
MAX_REQUESTS_PER_MINUTE = 29  # the TMS allows 30 per key; stay below it
MAX_TRACKED_KEYS = 1024  # least recently used keys are forgotten first
MAX_PAUSE_SECONDS = 120.0  # the TMS limit is per minute, so longer pauses are not useful


def parse_retry_after(value: str | None) -> float | None:
    """Parse a Retry-After header given as seconds or as an HTTP date."""
    if not value:
        return None
    value = value.strip()
    if value.isascii() and value.isdigit():
        return float(value)
    try:
        when = parsedate_to_datetime(value)
    except (TypeError, ValueError):
        return None
    if when.tzinfo is None:
        when = when.replace(tzinfo=timezone.utc)
    return max(0.0, (when - datetime.now(timezone.utc)).total_seconds())


class RateLimiter:
    """Allow at most N requests in any 60 seconds.

    Slots are reserved without awaiting, so no asyncio lock is needed and one
    instance can be reused across event loops (e.g. successive Celery tasks).
    """

    def __init__(
        self,
        requests_per_minute: int = DEFAULT_REQUESTS_PER_MINUTE,
        *,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        self.requests_per_minute = max(1, min(requests_per_minute, MAX_REQUESTS_PER_MINUTE))
        self._clock = clock
        self._sleep = sleep
        self._sent: deque[float] = deque()
        self._paused_until = 0.0

    def _reserve(self) -> float:
        """Take a slot and return 0, or return the seconds to wait before trying again."""
        now = self._clock()
        if now < self._paused_until:
            return self._paused_until - now
        while self._sent and now >= self._sent[0] + WINDOW_SECONDS:
            self._sent.popleft()
        if len(self._sent) < self.requests_per_minute:
            self._sent.append(now)
            return 0.0
        return self._sent[0] + WINDOW_SECONDS - now

    async def acquire(self) -> None:
        """Wait until one request may be sent."""
        while (wait := self._reserve()) > 0:
            await self._sleep(wait)

    def notify_rate_limited(self, retry_after_seconds: float) -> None:
        """Pause every caller of this limiter after a 429. Never shortens a pause already in effect."""
        pause = min(max(0.0, retry_after_seconds), MAX_PAUSE_SECONDS)
        self._paused_until = max(self._paused_until, self._clock() + pause)


def api_key_id(api_key: str) -> str:
    """Return a short hash that identifies a key without revealing it."""
    return hashlib.sha256(api_key.strip().encode()).hexdigest()[:12]


@lru_cache(maxsize=MAX_TRACKED_KEYS)
def _limiter_for_id(key_id: str, requests_per_minute: int) -> RateLimiter:
    return RateLimiter(requests_per_minute)


def get_shared_rate_limiter(
    api_key: str = "", requests_per_minute: int = DEFAULT_REQUESTS_PER_MINUTE
) -> RateLimiter:
    """Return the process-wide limiter for this API key. Only a hash of the key is kept."""
    return _limiter_for_id(api_key_id(api_key), requests_per_minute)
