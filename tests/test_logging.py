import io
import json
import logging

import pytest
from fastapi.testclient import TestClient

from app.config import Settings
from app.llm import FakeLLMClient, LLMTimeoutError
from app.logging_config import JsonFormatter, request_id_var
from app.main import app
from app.routes.triage import get_llm_client

GOOD = {
    "category": "billing_or_fees",
    "priority": "high",
    "summary": "Zoltan Quimby was charged twice and cannot log in.",
    "confidence": 0.85,
}
GOOD_TEXT = json.dumps(GOOD)
URL = "/v1/triage"
SECRET_TICKET = "My name is Zoltan Quimby and my card number is 4111 1111 1111 1111. I was charged twice."


@pytest.fixture
def logs():
    """Capture every log line the app writes, parsed from JSON."""
    stream = io.StringIO()
    handler = logging.StreamHandler(stream)
    handler.setFormatter(JsonFormatter())
    root = logging.getLogger()
    old_level = root.level
    root.addHandler(handler)
    root.setLevel(logging.INFO)

    def lines():
        return [json.loads(line) for line in stream.getvalue().splitlines() if line.strip()]

    lines.raw = stream.getvalue
    yield lines
    root.removeHandler(handler)
    root.setLevel(old_level)


@pytest.fixture
def use_fake():
    def install(script):
        fake = FakeLLMClient(script)
        app.dependency_overrides[get_llm_client] = lambda: fake
        return fake

    yield install
    app.dependency_overrides.clear()


client = TestClient(app)


# ---- the formatter ---------------------------------------------------------
def test_formatter_writes_valid_json_with_the_standard_keys():
    record = logging.LogRecord("app.x", logging.INFO, __file__, 1, "hello %s", ("world",), None)
    record.fields = {"count": 3}
    data = json.loads(JsonFormatter().format(record))
    assert data["message"] == "hello world"
    assert data["level"] == "INFO"
    assert data["logger"] == "app.x"
    assert data["count"] == 3
    assert data["ts"].endswith("+00:00")
    assert "request_id" not in data


def test_formatter_adds_the_request_id_when_one_is_set():
    token = request_id_var.set("abc-123")
    try:
        record = logging.LogRecord("app.x", logging.INFO, __file__, 1, "m", (), None)
        assert json.loads(JsonFormatter().format(record))["request_id"] == "abc-123"
    finally:
        request_id_var.reset(token)


def test_formatter_logs_exception_type_and_place_but_never_the_message():
    try:
        raise ValueError("secret ticket text")
    except ValueError:
        import sys
        record = logging.LogRecord("app.x", logging.ERROR, __file__, 1, "boom", (), sys.exc_info())
    line = JsonFormatter().format(record)
    data = json.loads(line)
    assert data["exc_type"] == "ValueError"
    assert "test_logging.py" in data["exc_where"]
    assert "secret ticket text" not in line


# ---- the request id --------------------------------------------------------
def test_every_response_carries_a_request_id(use_fake):
    use_fake([GOOD_TEXT, GOOD_TEXT])
    a = client.post(URL, json={"message": "hello"}).headers["x-request-id"]
    b = client.post(URL, json={"message": "hello"}).headers["x-request-id"]
    assert len(a) == 32 and len(b) == 32
    assert a != b


def test_a_safe_client_supplied_id_is_kept(use_fake):
    use_fake([GOOD_TEXT])
    r = client.post(URL, json={"message": "hello"}, headers={"X-Request-ID": "order-77.a_b"})
    assert r.headers["x-request-id"] == "order-77.a_b"


@pytest.mark.parametrize("bad", ["has spaces", "x" * 65, "<script>", "a;b"])
def test_an_unsafe_client_supplied_id_is_replaced(use_fake, bad):
    use_fake([GOOD_TEXT])
    r = client.post(URL, json={"message": "hello"}, headers={"X-Request-ID": bad})
    assert r.headers["x-request-id"] != bad
    assert len(r.headers["x-request-id"]) == 32


def test_errors_also_carry_a_request_id():
    r = client.post(URL, json={})
    assert r.status_code == 422
    assert len(r.headers["x-request-id"]) == 32


# ---- what gets logged ------------------------------------------------------
def test_one_request_line_and_one_triage_line_share_the_request_id(use_fake, logs):
    use_fake([GOOD_TEXT])
    r = client.post(URL, json={"message": "hello there"})
    rid = r.headers["x-request-id"]
    lines = [l for l in logs() if l.get("request_id") == rid]
    request_line = next(l for l in lines if l["message"] == "request")
    triage_line = next(l for l in lines if l["message"] == "triage")

    assert request_line["method"] == "POST"
    assert request_line["path"] == URL
    assert request_line["status"] == 200
    assert request_line["duration_ms"] >= 0

    assert triage_line["category"] == "billing_or_fees"
    assert triage_line["priority"] == "high"
    assert triage_line["fallback"] is False
    assert triage_line["failure"] is None
    assert triage_line["prompt_version"] == "triage_v3"
    assert triage_line["attempts"] == 1
    assert triage_line["message_chars"] == len("hello there")
    assert triage_line["summary_chars"] == len(GOOD["summary"])
    for key in ("input_tokens", "output_tokens", "llm_latency_ms", "confidence"):
        assert key in triage_line


def test_fallback_is_visible_in_the_log(use_fake, logs):
    use_fake([LLMTimeoutError("slow")])
    client.post(URL, json={"message": "hello"})
    triage_line = next(l for l in logs() if l["message"] == "triage")
    assert triage_line["fallback"] is True
    assert triage_line["failure"] == "LLMTimeoutError"


def test_health_checks_do_not_fill_the_log(logs):
    assert client.get("/health").status_code == 200
    assert [l for l in logs() if l["message"] == "request"] == []


# ---- the privacy rules -----------------------------------------------------
def test_no_ticket_text_or_summary_ever_reaches_the_logs(use_fake, logs):
    use_fake([GOOD_TEXT])
    client.post(URL, json={"message": SECRET_TICKET})
    raw = logs.raw()
    assert raw.strip() != ""
    for secret in ("Zoltan", "Quimby", "4111", "charged twice", GOOD["summary"]):
        assert secret not in raw


def test_no_ticket_text_in_logs_on_the_fallback_path(use_fake, logs):
    use_fake(["garbage one", "garbage two"])
    client.post(URL, json={"message": SECRET_TICKET})
    raw = logs.raw()
    assert "Zoltan" not in raw and "4111" not in raw
    assert "garbage" not in raw          # the AI's raw answer is not logged either


def test_no_ticket_text_in_logs_when_the_request_is_rejected(logs):
    long_text = "Zoltan Quimby " * 1000
    r = client.post(URL, json={"message": long_text})
    assert r.status_code == 422
    assert "Zoltan" not in logs.raw()


def test_query_strings_are_not_logged(use_fake, logs):
    use_fake([GOOD_TEXT])
    client.post(URL + "?token=supersecret123", json={"message": "hello"})
    assert "supersecret123" not in logs.raw()


# ---- crashes ---------------------------------------------------------------
def test_unexpected_crash_returns_a_generic_500_and_leaks_nothing(use_fake, logs):
    class Boom:
        async def complete(self, request):
            raise RuntimeError("secret ticket text: Zoltan Quimby 4111")

    app.dependency_overrides[get_llm_client] = lambda: Boom()
    try:
        quiet_client = TestClient(app, raise_server_exceptions=False)
        r = quiet_client.post(URL, json={"message": SECRET_TICKET})
    finally:
        app.dependency_overrides.clear()

    assert r.status_code == 500
    assert r.json()["detail"] == "Internal server error"
    assert r.json()["request_id"] == r.headers["x-request-id"]
    raw = logs.raw()
    assert "Zoltan" not in raw and "4111" not in raw and "secret ticket text" not in raw
    error_line = next(l for l in logs() if l["message"] == "unhandled_error")
    assert error_line["level"] == "ERROR"
    assert error_line["exc_type"] == "RuntimeError"
    request_line = next(l for l in logs() if l["message"] == "request")
    assert request_line["status"] == 500 and request_line["level"] == "ERROR"


# ---- settings --------------------------------------------------------------
def test_log_level_default_and_validation(monkeypatch):
    monkeypatch.delenv("LOG_LEVEL", raising=False)
    assert Settings(_env_file=None).log_level == "INFO"
    monkeypatch.setenv("LOG_LEVEL", "LOUD")
    with pytest.raises(Exception):
        Settings(_env_file=None)