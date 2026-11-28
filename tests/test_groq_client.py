import asyncio
import json

import httpx
import pytest

from app.config import Settings
from app.llm import (
    GroqClient,
    LLMAuthError,
    LLMBadRequestError,
    LLMRateLimitError,
    LLMRequest,
    LLMServerError,
    LLMTimeoutError,
)

REQ = LLMRequest(system="rules", user="ticket text", temperature=0.0, max_output_tokens=300)
OK_BODY = {
    "model": "openai/gpt-oss-20b",
    "choices": [{"message": {"content": '{"a": 1}'}, "finish_reason": "stop"}],
    "usage": {"prompt_tokens": 600, "completion_tokens": 60},
}


def make_client(handler, key="gsk_test_key"):
    settings = Settings(groq_api_key=key, _env_file=None)
    http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    return GroqClient(settings=settings, http_client=http)


def call(handler, request=REQ, key="gsk_test_key"):
    client = make_client(handler, key)
    return asyncio.run(client.complete(request))


# ---- success -------------------------------------------------------------
def test_success_returns_text_tokens_and_finish_reason():
    resp = call(lambda r: httpx.Response(200, json=OK_BODY))
    assert resp.text == '{"a": 1}'
    assert resp.input_tokens == 600
    assert resp.output_tokens == 60
    assert resp.finish_reason == "stop"
    assert resp.model == "openai/gpt-oss-20b"
    assert resp.latency_ms >= 0


def test_request_sent_to_groq_has_the_right_shape():
    seen = {}

    def handler(r: httpx.Request):
        seen["body"] = json.loads(r.content)
        seen["auth"] = r.headers["authorization"]
        seen["url"] = str(r.url)
        return httpx.Response(200, json=OK_BODY)

    call(handler)
    body = seen["body"]
    assert seen["auth"] == "Bearer gsk_test_key"
    assert seen["url"].endswith("/chat/completions")
    assert body["model"] == "openai/gpt-oss-120b"
    assert body["messages"] == [
        {"role": "system", "content": "rules"},
        {"role": "user", "content": "ticket text"},
    ]
    assert body["temperature"] == 0.0
    assert body["max_completion_tokens"] == 300
    assert "response_format" not in body


def test_schema_is_sent_as_strict_json_schema():
    seen = {}

    def handler(r):
        seen["body"] = json.loads(r.content)
        return httpx.Response(200, json=OK_BODY)

    schema = {"type": "object", "properties": {"a": {"type": "integer"}}}
    call(handler, LLMRequest(system="s", user="u", json_schema=schema))
    rf = seen["body"]["response_format"]
    assert rf["type"] == "json_schema"
    assert rf["json_schema"]["strict"] is True
    assert rf["json_schema"]["schema"] == schema


def test_cut_off_answer_is_reported_via_finish_reason():
    body = {**OK_BODY, "choices": [{"message": {"content": ""}, "finish_reason": "length"}]}
    resp = call(lambda r: httpx.Response(200, json=body))
    assert resp.finish_reason == "length"
    assert resp.text == ""


# ---- HTTP status -> our error types --------------------------------------
@pytest.mark.parametrize(
    "status, error, retryable",
    [
        (400, LLMBadRequestError, False),
        (404, LLMBadRequestError, False),
        (422, LLMBadRequestError, False),
        (401, LLMAuthError, False),
        (403, LLMAuthError, False),
        (408, LLMTimeoutError, True),
        (500, LLMServerError, True),
        (502, LLMServerError, True),
        (503, LLMServerError, True),
    ],
)
def test_status_codes_map_to_our_errors(status, error, retryable):
    with pytest.raises(error) as exc:
        call(lambda r: httpx.Response(status, json={"error": {"message": "boom"}}))
    assert exc.value.retryable is retryable


def test_429_keeps_retry_after_seconds():
    with pytest.raises(LLMRateLimitError) as exc:
        call(lambda r: httpx.Response(429, headers={"retry-after": "7"},
                                      json={"error": {"message": "slow down"}}))
    assert exc.value.retry_after == 7.0
    assert exc.value.retryable is True


def test_429_without_retry_after_header():
    with pytest.raises(LLMRateLimitError) as exc:
        call(lambda r: httpx.Response(429, json={}))
    assert exc.value.retry_after is None


# ---- network failures ----------------------------------------------------
def test_timeout_becomes_llm_timeout_error():
    def handler(r):
        raise httpx.ReadTimeout("too slow")

    with pytest.raises(LLMTimeoutError) as exc:
        call(handler)
    assert exc.value.retryable is True


def test_connection_failure_becomes_retryable_server_error():
    def handler(r):
        raise httpx.ConnectError("no route")

    with pytest.raises(LLMServerError) as exc:
        call(handler)
    assert exc.value.retryable is True


@pytest.mark.parametrize(
    "response",
    [
        httpx.Response(200, text="not json at all"),
        httpx.Response(200, json={}),
        httpx.Response(200, json={"choices": []}),
    ],
)
def test_unexpected_200_body_becomes_server_error(response):
    with pytest.raises(LLMServerError):
        call(lambda r: response)


# ---- key handling --------------------------------------------------------
def test_missing_key_fails_before_any_network_call():
    called = []

    def handler(r):
        called.append(1)
        return httpx.Response(200, json=OK_BODY)

    with pytest.raises(LLMAuthError):
        call(handler, key="")
    assert called == []


def test_errors_never_contain_the_api_key_or_ticket_text():
    body = {"error": {"message": "invalid api key"}}
    for status in (400, 401, 429, 500):
        with pytest.raises(Exception) as exc:
            call(lambda r, s=status: httpx.Response(s, json=body),
                 LLMRequest(system="rules", user="my secret ticket text"))
        assert "gsk_test_key" not in str(exc.value)
        assert "my secret ticket text" not in str(exc.value)