import asyncio

import pytest

from app.llm import (
    FakeLLMClient,
    LLMAuthError,
    LLMBadRequestError,
    LLMRateLimitError,
    LLMRequest,
    LLMServerError,
    LLMTimeoutError,
    RetryingClient,
)

REQ = LLMRequest(system="rules", user="ticket")


def run_with(script, **kwargs):
    """Run a RetryingClient over a fake script. Returns (result_or_error, fake, sleeps)."""
    fake = FakeLLMClient(script)
    sleeps: list[float] = []

    async def fake_sleep(seconds: float):
        sleeps.append(seconds)

    kwargs.setdefault("rng", lambda: 0.0)     # no noise unless a test asks for it
    client = RetryingClient(fake, sleep=fake_sleep, **kwargs)
    try:
        outcome = asyncio.run(client.complete(REQ))
    except Exception as e:  # noqa: BLE001 - tests inspect the error
        outcome = e
    return outcome, fake, sleeps


# ---- the happy path --------------------------------------------------------
def test_success_on_first_try_means_no_waiting():
    outcome, fake, sleeps = run_with(["ok"])
    assert outcome.text == "ok"
    assert len(fake.calls) == 1
    assert sleeps == []


def test_timeout_then_success():
    outcome, fake, sleeps = run_with([LLMTimeoutError(), "ok"])
    assert outcome.text == "ok"
    assert len(fake.calls) == 2
    assert sleeps == [1.0]


def test_same_request_is_sent_on_every_attempt():
    _, fake, _ = run_with([LLMServerError(), LLMServerError(), "ok"])
    assert fake.calls == [REQ, REQ, REQ]


# ---- backoff ---------------------------------------------------------------
def test_wait_doubles_each_time():
    errors = [LLMServerError(), LLMServerError(), LLMServerError(), "ok"]
    outcome, _, sleeps = run_with(errors, max_retries=3, max_delay=100)
    assert outcome.text == "ok"
    assert sleeps == [1.0, 2.0, 4.0]


def test_wait_is_capped_by_max_delay():
    errors = [LLMServerError()] * 3 + ["ok"]
    _, _, sleeps = run_with(errors, max_retries=3, base_delay=10, max_delay=15)
    assert sleeps == [10.0, 15.0, 15.0]


def test_random_noise_adds_up_to_25_percent():
    _, _, sleeps = run_with([LLMServerError(), "ok"], rng=lambda: 1.0)
    assert sleeps == [1.25]


# ---- giving up -------------------------------------------------------------
def test_gives_up_after_max_retries_and_raises_the_last_error():
    errors = [LLMTimeoutError("t1"), LLMTimeoutError("t2"), LLMTimeoutError("t3")]
    outcome, fake, sleeps = run_with(errors, max_retries=2)
    assert isinstance(outcome, LLMTimeoutError)
    assert str(outcome) == "t3"
    assert len(fake.calls) == 3          # first call + 2 retries
    assert len(sleeps) == 2


def test_zero_retries_means_one_attempt():
    outcome, fake, sleeps = run_with([LLMTimeoutError()], max_retries=0)
    assert isinstance(outcome, LLMTimeoutError)
    assert len(fake.calls) == 1
    assert sleeps == []


@pytest.mark.parametrize("error", [LLMAuthError("bad key"), LLMBadRequestError("bad request")])
def test_never_retries_errors_that_cannot_be_fixed_by_retrying(error):
    outcome, fake, sleeps = run_with([error, "ok"])
    assert outcome is error
    assert len(fake.calls) == 1
    assert sleeps == []


def test_unknown_exceptions_are_not_swallowed():
    outcome, fake, sleeps = run_with([ValueError("bug in our code"), "ok"])
    assert isinstance(outcome, ValueError)
    assert len(fake.calls) == 1
    assert sleeps == []


# ---- 429 and Retry-After ---------------------------------------------------
def test_rate_limit_waits_at_least_as_long_as_retry_after():
    outcome, _, sleeps = run_with([LLMRateLimitError(retry_after=5.0), "ok"])
    assert outcome.text == "ok"
    assert sleeps == [5.0]


def test_small_retry_after_does_not_shorten_the_backoff():
    _, _, sleeps = run_with([LLMRateLimitError(retry_after=0.1), "ok"])
    assert sleeps == [1.0]


def test_rate_limit_without_retry_after_uses_normal_backoff():
    _, _, sleeps = run_with([LLMRateLimitError(retry_after=None), "ok"])
    assert sleeps == [1.0]


def test_gives_up_immediately_when_retry_after_is_too_long():
    outcome, fake, sleeps = run_with(
        [LLMRateLimitError(retry_after=60.0), "ok"], max_retry_after=10.0
    )
    assert isinstance(outcome, LLMRateLimitError)
    assert len(fake.calls) == 1
    assert sleeps == []