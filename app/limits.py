"""Counters that protect your wallet: a rate limit and a daily token budget.

Both are per client (the name that goes with each API key) and kept in memory.
That means they reset when the server restarts and are not shared between two
copies of the server. For one small service that is fine; a bigger system
would keep these numbers in Redis or in an API gateway. Say so in the README.

The clocks are passed in so tests can move time without waiting.
"""
import math
import time
from collections import defaultdict, deque
from datetime import date, datetime, timedelta, timezone
from typing import Callable


class RateLimiter:
    """At most `limit` requests per client in any rolling 60 seconds."""

    def __init__(self, limit: int, window_seconds: float = 60.0,
                 clock: Callable[[], float] = time.monotonic):
        self.limit = limit
        self.window = window_seconds
        self._clock = clock
        self._hits: dict[str, deque[float]] = defaultdict(deque)

    def check(self, client: str) -> int | None:
        """Count this request. Returns None if allowed, else seconds to wait."""
        now = self._clock()
        hits = self._hits[client]
        while hits and now - hits[0] >= self.window:
            hits.popleft()
        if len(hits) >= self.limit:
            return max(1, math.ceil(self.window - (now - hits[0])))
        hits.append(now)
        return None


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


class TokenBudget:
    """Each client may use `daily_limit` AI tokens per UTC day.

    It is a soft cap: the check happens before the call and the cost is added
    after it, so a few requests running at the same moment can overshoot a bit.
    """

    def __init__(self, daily_limit: int, now: Callable[[], datetime] = _utc_now):
        self.daily_limit = daily_limit
        self._now = now
        self._day: date = now().date()
        self._used: dict[str, int] = defaultdict(int)

    def _roll_over_if_new_day(self) -> None:
        today = self._now().date()
        if today != self._day:
            self._day = today
            self._used.clear()

    def seconds_until_reset(self) -> int:
        now = self._now()
        midnight = datetime.combine(now.date() + timedelta(days=1), datetime.min.time(),
                                    tzinfo=timezone.utc)
        return max(1, math.ceil((midnight - now).total_seconds()))

    def exhausted(self, client: str) -> int | None:
        """None if the client may continue, else seconds until the budget resets."""
        self._roll_over_if_new_day()
        if self._used[client] >= self.daily_limit:
            return self.seconds_until_reset()
        return None

    def charge(self, client: str, tokens: int) -> None:
        self._roll_over_if_new_day()
        self._used[client] += max(0, tokens)

    def used(self, client: str) -> int:
        self._roll_over_if_new_day()
        return self._used[client]