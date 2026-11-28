from datetime import datetime, timezone

from app.limits import RateLimiter, TokenBudget


class Clock:
    def __init__(self, t=1000.0):
        self.t = t

    def __call__(self):
        return self.t


def test_rate_limiter_allows_up_to_the_limit_then_blocks():
    clock = Clock()
    rl = RateLimiter(3, clock=clock)
    assert [rl.check("a") for _ in range(3)] == [None, None, None]
    assert rl.check("a") == 60          # wait the full window


def test_rate_limiter_retry_after_shrinks_as_time_passes():
    clock = Clock()
    rl = RateLimiter(1, clock=clock)
    rl.check("a")
    clock.t += 45
    assert rl.check("a") == 15


def test_rate_limiter_frees_up_after_the_window():
    clock = Clock()
    rl = RateLimiter(1, clock=clock)
    rl.check("a")
    assert rl.check("a") is not None
    clock.t += 60
    assert rl.check("a") is None


def test_rate_limiter_counts_each_client_separately():
    rl = RateLimiter(1, clock=Clock())
    assert rl.check("a") is None
    assert rl.check("b") is None
    assert rl.check("a") is not None


def test_blocked_requests_do_not_extend_the_block():
    clock = Clock()
    rl = RateLimiter(1, clock=clock)
    rl.check("a")
    for _ in range(10):
        rl.check("a")                   # hammering while blocked
    clock.t += 60
    assert rl.check("a") is None


class Day:
    def __init__(self, dt):
        self.dt = dt

    def __call__(self):
        return self.dt


def utc(*args):
    return datetime(*args, tzinfo=timezone.utc)


def test_budget_allows_until_used_up():
    b = TokenBudget(100, now=Day(utc(2026, 11, 10, 12)))
    assert b.exhausted("a") is None
    b.charge("a", 60)
    assert b.exhausted("a") is None
    b.charge("a", 60)
    assert b.exhausted("a") is not None
    assert b.exhausted("b") is None     # other clients unaffected


def test_budget_reports_seconds_until_utc_midnight():
    b = TokenBudget(1, now=Day(utc(2026, 11, 10, 23, 0, 0)))
    b.charge("a", 5)
    assert b.exhausted("a") == 3600


def test_budget_resets_on_a_new_day():
    day = Day(utc(2026, 11, 10, 23, 59))
    b = TokenBudget(10, now=day)
    b.charge("a", 10)
    assert b.exhausted("a") is not None
    day.dt = utc(2026, 11, 11, 0, 1)
    assert b.exhausted("a") is None
    assert b.used("a") == 0


def test_budget_ignores_negative_charges():
    b = TokenBudget(10, now=Day(utc(2026, 11, 10)))
    b.charge("a", -50)
    assert b.used("a") == 0