"""Step 7: API key, size limit, rate limit, daily budget, time limit, open/closed switch.

Each test builds its OWN app from explicit Settings, so nothing here depends on
your .env file or on other tests.
"""
import asyncio
import json
import logging

import pytest
from fastapi.testclient import TestClient

from app.config import Settings
from app.llm import FakeLLMClient, LLMResponse
from app.main import create_app
from app.routes.triage import get_llm_client
from app.security import parse_api_keys

KEY = "demo-key-0123456789abcdef"
OTHER_KEY = "other-key-0123456789abcdef"
KEYS = f"demo:{KEY},other:{OTHER_KEY}"
URL = "/v1/triage"
GOOD = {"category": "billing_or_fees", "priority": "high",
        "summary": "Customer was charged twice.", "confidence": 0.85}


def good(input_tokens=0, output_tokens=0):
    return LLMResponse(text=json.dumps(GOOD), model="fake",
                       input_tokens=input_tokens, output_tokens=output_tokens)


def make(script=None, **overrides):
    """Build an app with explicit settings and a fake AI. Returns (client, fake)."""
    settings = Settings(_env_file=None, **overrides)
    app = create_app(settings)
    fake = FakeLLMClient(script if script is not None else [good() for _ in range(50)])
    app.dependency_overrides[get_llm_client] = lambda: fake
    return TestClient(app), fake


def post(client, key=None, message="I was charged twice", **kw):
    headers = {"X-API-Key": key} if key else {}
    return client.post(URL, json={"message": message}, headers=headers, **kw)


# ---- parsing the key list ---------------------------------------------------
def test_parse_api_keys_reads_name_key_pairs():
    assert parse_api_keys(f" demo:{KEY} , other:{OTHER_KEY} ") == {"demo": KEY, "other": OTHER_KEY}


def test_parse_api_keys_empty_means_no_keys():
    assert parse_api_keys("") == {}
    assert parse_api_keys(" , ") == {}


@pytest.mark.parametrize("raw", [
    "nocolon",                       # no name:key shape
    "demo:short",                    # key under 16 characters
    f"bad name:{KEY}",               # space in the name
    f":{KEY}",                       # empty name
    f"demo:{KEY},demo:{OTHER_KEY}",  # repeated name
])
def test_parse_api_keys_rejects_bad_entries_without_echoing_secrets(raw):
    with pytest.raises(ValueError) as e:
        parse_api_keys(raw)
    assert KEY not in str(e.value)
    assert "short" not in str(e.value)


# ---- the API key ------------------------------------------------------------
def test_missing_key_is_401_and_the_ai_is_never_called():
    client, fake = make(api_keys=KEYS)
    r = post(client)
    assert r.status_code == 401
    assert r.headers["www-authenticate"] == "ApiKey"
    assert fake.calls == []


def test_wrong_key_is_401():
    client, fake = make(api_keys=KEYS)
    assert post(client, "x" * 30).status_code == 401
    assert fake.calls == []


def test_a_key_that_is_a_prefix_of_a_real_one_is_rejected():
    client, _ = make(api_keys=KEYS)
    assert post(client, KEY[:-1]).status_code == 401
    assert post(client, KEY + "x").status_code == 401


def test_right_key_is_200():
    client, fake = make(api_keys=KEYS)
    r = post(client, KEY)
    assert r.status_code == 200
    assert r.json()["category"] == "billing_or_fees"
    assert len(fake.calls) == 1


def test_auth_is_checked_before_the_body_is_validated():
    client, _ = make(api_keys=KEYS)
    r = client.post(URL, json={"wrong": "shape"})     # valid JSON, wrong fields, no key
    assert r.status_code == 401


def test_health_stays_public_when_keys_are_set():
    client, _ = make(api_keys=KEYS)
    assert client.get("/health").status_code == 200


def test_docs_page_offers_the_authorize_button():
    client, _ = make(api_keys=KEYS)
    schemes = client.get("/openapi.json").json()["components"]["securitySchemes"]
    assert any(s.get("name") == "X-API-Key" and s.get("in") == "header" for s in schemes.values())


def test_keys_never_reach_the_logs(caplog):
    client, _ = make(api_keys=KEYS)
    with caplog.at_level(logging.DEBUG):
        post(client, KEY)
        post(client, "wrong-key-0123456789abcdef")
        post(client)
    text = json.dumps([(r.getMessage(), getattr(r, "fields", {})) for r in caplog.records])
    assert KEY not in text and OTHER_KEY not in text and "wrong-key" not in text
    assert "auth_failed" in text


def test_the_client_name_is_logged_on_the_triage_line(caplog):
    client, _ = make(api_keys=KEYS)
    with caplog.at_level(logging.INFO):
        post(client, OTHER_KEY)
    lines = [r.fields for r in caplog.records if r.getMessage() == "triage"]
    assert lines and lines[0]["client"] == "other"


# ---- open (development) and closed (production) ----------------------------
def test_without_keys_in_dev_the_endpoint_is_open_as_anonymous(caplog):
    with caplog.at_level(logging.WARNING):
        client, _ = make(api_keys="")
    assert any(r.getMessage() == "auth_disabled" for r in caplog.records)
    with caplog.at_level(logging.INFO):
        assert post(client).status_code == 200
    lines = [r.fields for r in caplog.records if r.getMessage() == "triage"]
    assert lines[0]["client"] == "anonymous"


def test_prod_without_keys_refuses_to_start():
    with pytest.raises(RuntimeError, match="prod"):
        make(api_keys="", environment="prod")


def test_prod_with_keys_starts_and_enforces_them():
    client, _ = make(api_keys=KEYS, environment="prod")
    assert post(client).status_code == 401
    assert post(client, KEY).status_code == 200


def test_bad_key_list_stops_startup():
    with pytest.raises(ValueError):
        make(api_keys="oops")


# ---- body size --------------------------------------------------------------
def test_declared_oversize_body_is_413_before_anything_runs():
    client, fake = make(max_body_bytes=500)
    r = post(client, message="x" * 2000)
    assert r.status_code == 413
    assert r.json()["limit_bytes"] == 500
    assert fake.calls == []
    assert len(r.headers["x-request-id"]) == 32        # still traceable


def test_oversize_body_without_a_length_header_is_also_413():
    client, fake = make(max_body_bytes=500)

    def chunks():                                      # sent as a stream: no Content-Length
        yield b'{"message": "'
        for _ in range(10):
            yield b"x" * 200
        yield b'"}'

    r = client.post(URL, content=chunks(), headers={"content-type": "application/json"})
    assert r.status_code == 413
    assert fake.calls == []


def test_a_body_under_the_limit_passes():
    client, _ = make(max_body_bytes=500)
    assert post(client, message="short message").status_code == 200


def test_413_comes_before_the_key_check():
    client, _ = make(api_keys=KEYS, max_body_bytes=500)
    assert post(client, message="x" * 2000).status_code == 413


def test_non_ascii_message_at_the_character_limit_fits_the_default_size_limit():
    # 4000 characters, each sent as a 6-byte JSON escape like ا (worst case).
    body = json.dumps({"message": "ا" * 4000})          # ensure_ascii -> \uXXXX
    assert len(body.encode()) > 16384                        # why 16 KB would be too small
    client, _ = make()
    r = client.post(URL, content=body, headers={"content-type": "application/json"})
    assert r.status_code == 200


# ---- rate limit -------------------------------------------------------------
def test_rate_limit_returns_429_with_retry_after():
    client, fake = make(api_keys=KEYS, rate_limit_per_minute=2)
    assert post(client, KEY).status_code == 200
    assert post(client, KEY).status_code == 200
    r = post(client, KEY)
    assert r.status_code == 429
    assert 1 <= int(r.headers["retry-after"]) <= 60
    assert len(fake.calls) == 2                          # the blocked request cost nothing


def test_rate_limit_is_per_client():
    client, _ = make(api_keys=KEYS, rate_limit_per_minute=1)
    assert post(client, KEY).status_code == 200
    assert post(client, KEY).status_code == 429
    assert post(client, OTHER_KEY).status_code == 200    # other client unaffected


def test_failed_logins_do_not_use_up_a_real_clients_allowance():
    client, _ = make(api_keys=KEYS, rate_limit_per_minute=1)
    for _ in range(5):
        assert post(client, "wrong-key-0123456789abcdef").status_code == 401
    assert post(client, KEY).status_code == 200


# ---- daily token budget -----------------------------------------------------
def test_budget_blocks_a_client_after_it_is_used_up():
    client, fake = make([good(60, 50)] * 5, api_keys=KEYS, daily_token_budget=100)
    assert post(client, KEY).status_code == 200          # uses 110 tokens, over the 100 budget
    r = post(client, KEY)
    assert r.status_code == 429
    assert "budget" in r.json()["detail"].lower()
    assert int(r.headers["retry-after"]) >= 1
    assert len(fake.calls) == 1


def test_budget_is_per_client():
    client, _ = make([good(60, 50)] * 5, api_keys=KEYS, daily_token_budget=100)
    assert post(client, KEY).status_code == 200
    assert post(client, KEY).status_code == 429
    assert post(client, OTHER_KEY).status_code == 200


def test_budget_not_used_up_keeps_allowing_requests():
    client, _ = make([good(10, 10)] * 5, api_keys=KEYS, daily_token_budget=100)
    for _ in range(4):                                   # 80 tokens total
        assert post(client, KEY).status_code == 200


# ---- overall time limit -----------------------------------------------------
class SlowClient:
    async def complete(self, request):
        await asyncio.sleep(5)


def test_deadline_returns_the_safe_fallback_with_200(caplog):
    settings = Settings(_env_file=None, request_deadline_seconds=0.05)
    app = create_app(settings)
    app.dependency_overrides[get_llm_client] = lambda: SlowClient()
    client = TestClient(app)
    with caplog.at_level(logging.INFO):
        r = post(client)
    assert r.status_code == 200
    body = r.json()
    assert body["fallback"] is True and body["category"] == "other" and body["summary"] == ""
    lines = [rec.fields for rec in caplog.records if rec.getMessage() == "triage"]
    assert lines[0]["failure"] == "deadline_exceeded"
    assert lines[0]["fallback"] is True