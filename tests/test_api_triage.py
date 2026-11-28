import json

import pytest
from fastapi.testclient import TestClient

from app.config import get_settings
from app.llm import FakeLLMClient, LLMTimeoutError, RetryingClient
from app.main import app
from app.routes.triage import get_llm_client

GOOD = {
    "category": "billing_or_fees",
    "priority": "high",
    "summary": "Customer was charged twice and cannot log in.",
    "confidence": 0.85,
}
GOOD_TEXT = json.dumps(GOOD)
URL = "/v1/triage"


@pytest.fixture
def use_fake():
    """Swap the real AI client for a fake one. Returns a function to set its script."""
    def install(script):
        fake = FakeLLMClient(script)
        app.dependency_overrides[get_llm_client] = lambda: fake
        return fake

    yield install
    app.dependency_overrides.clear()


client = TestClient(app)


# ---- 200: normal and fallback ---------------------------------------------
def test_good_ticket_returns_the_checked_answer(use_fake):
    fake = use_fake([GOOD_TEXT])
    r = client.post(URL, json={"message": "I was charged twice and cannot log in"})
    assert r.status_code == 200
    assert r.json() == {**GOOD, "fallback": False}
    assert len(fake.calls) == 1
    assert "I was charged twice" in fake.calls[0].user


def test_response_has_exactly_the_documented_fields(use_fake):
    use_fake([GOOD_TEXT])
    body = client.post(URL, json={"message": "hello"}).json()
    assert set(body) == {"category", "priority", "summary", "confidence", "fallback"}


def test_ai_failure_is_still_http_200_with_the_fallback_flag(use_fake):
    use_fake([LLMTimeoutError("slow")])
    r = client.post(URL, json={"message": "hello"})
    assert r.status_code == 200
    assert r.json() == {"category": "other", "priority": "medium", "summary": "",
                        "confidence": 0.0, "fallback": True}


def test_bad_answer_twice_is_http_200_with_the_fallback_flag(use_fake):
    use_fake(["not json", "still not json"])
    r = client.post(URL, json={"message": "hello"})
    assert r.status_code == 200
    assert r.json()["fallback"] is True


# ---- 422 / 405: bad requests never reach the AI ----------------------------
@pytest.mark.parametrize(
    "payload",
    [
        {},                                         # missing message
        {"message": ""},                            # empty
        {"message": "   "},                         # only spaces
        {"message": "x", "priority": "urgent"},     # extra field
        {"message": 123},                           # wrong type
        {"message": "a" * (get_settings().max_input_chars + 1)},   # too long
    ],
)
def test_invalid_requests_get_422_and_the_ai_is_never_called(use_fake, payload):
    fake = use_fake([GOOD_TEXT])
    r = client.post(URL, json=payload)
    assert r.status_code == 422
    assert fake.calls == []


def test_non_json_body_gets_422(use_fake):
    fake = use_fake([GOOD_TEXT])
    r = client.post(URL, content="just text", headers={"content-type": "application/json"})
    assert r.status_code == 422
    assert fake.calls == []


def test_wrong_method_gets_405():
    assert client.get(URL).status_code == 405


# ---- docs and startup ------------------------------------------------------
def test_endpoint_is_listed_in_the_openapi_docs():
    paths = client.get("/openapi.json").json()["paths"]
    assert "post" in paths[URL]
    assert "/health" in paths


def test_startup_builds_one_shared_retrying_client():
    with TestClient(app) as started:        # "with" runs startup and shutdown
        assert isinstance(started.app.state.llm_client, RetryingClient)