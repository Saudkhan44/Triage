import asyncio

import pytest

from app.config import Settings
from app.llm import (
    FakeLLMClient,
    LLMAuthError,
    LLMBadRequestError,
    LLMRateLimitError,
    LLMRequest,
    LLMServerError,
    LLMTimeoutError,
)

REQ = LLMRequest(system="rules", user="ticket text")


def run(coro):
    return asyncio.run(coro)


# ---- Error types: which ones are worth retrying -------------------------
@pytest.mark.parametrize(
    "error, retryable",
    [
        (LLMTimeoutError(), True),
        (LLMRateLimitError(retry_after=2.0), True),
        (LLMServerError(status_code=503), True),
        (LLMBadRequestError(), False),
        (LLMAuthError(), False),
    ],
)
def test_error_retryable_flags(error, retryable):
    assert error.retryable is retryable


def test_rate_limit_keeps_retry_after():
    e = LLMRateLimitError("slow down", retry_after=7.0)
    assert e.retry_after == 7.0
    assert e.status_code == 429


# ---- Fake client ---------------------------------------------------------
def test_fake_returns_script_in_order():
    fake = FakeLLMClient(["first", "second"])
    assert run(fake.complete(REQ)).text == "first"
    assert run(fake.complete(REQ)).text == "second"


def test_fake_raises_scripted_errors():
    fake = FakeLLMClient([LLMTimeoutError("t"), "ok"])
    with pytest.raises(LLMTimeoutError):
        run(fake.complete(REQ))
    assert run(fake.complete(REQ)).text == "ok"


def test_fake_records_calls():
    fake = FakeLLMClient(["a"])
    run(fake.complete(REQ))
    assert fake.calls == [REQ]


def test_fake_fails_loudly_when_script_runs_out():
    fake = FakeLLMClient([])
    with pytest.raises(AssertionError):
        run(fake.complete(REQ))


# ---- Settings ------------------------------------------------------------
def test_settings_read_groq_values_from_environment(monkeypatch):
    monkeypatch.setenv("GROQ_API_KEY", "gsk_test_secret_123")
    monkeypatch.setenv("GROQ_MODEL", "openai/gpt-oss-120b")
    s = Settings(_env_file=None)
    assert s.groq_model == "openai/gpt-oss-120b"
    assert s.groq_api_key.get_secret_value() == "gsk_test_secret_123"


def test_api_key_is_hidden_in_repr_and_str(monkeypatch):
    monkeypatch.setenv("GROQ_API_KEY", "gsk_test_secret_123")
    s = Settings(_env_file=None)
    assert "gsk_test_secret_123" not in repr(s)
    assert "gsk_test_secret_123" not in str(s)


def test_llm_defaults(monkeypatch):
    for name in ("GROQ_API_KEY", "GROQ_MODEL", "LLM_MAX_RETRIES", "LLM_TEMPERATURE"):
        monkeypatch.delenv(name, raising=False)
    s = Settings(_env_file=None)
    assert s.groq_model == "openai/gpt-oss-120b"
    assert s.llm_max_retries == 2
    assert s.llm_temperature == 0.0