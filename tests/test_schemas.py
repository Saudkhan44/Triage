import json
 
import pytest
from pydantic import ValidationError
 
from app.config import get_settings
from app.schemas import (
    CATEGORIES,
    PRIORITIES,
    ModelOutput,
    TriageRequest,
    TriageResponse,
    fallback_response,
    to_response,
)
 
GOOD = {
    "category": "billing_or_fees",
    "priority": "high",
    "summary": "Customer was charged twice and cannot log in.",
    "confidence": 0.85,
}
 
 
# ---- Form 1: request -----------------------------------------------------
def test_request_ok_and_trimmed():
    assert TriageRequest(message="  hello  ").message == "hello"
 
 
@pytest.mark.parametrize("bad", ["", "   ", "\n\t"])
def test_request_rejects_empty_or_blank(bad):
    with pytest.raises(ValidationError):
        TriageRequest(message=bad)
 
 
def test_request_rejects_missing_and_extra_fields():
    with pytest.raises(ValidationError):
        TriageRequest()
    with pytest.raises(ValidationError):
        TriageRequest(message="hi", priority="urgent")
 
 
def test_request_rejects_too_long():
    limit = get_settings().max_input_chars
    TriageRequest(message="a" * limit)  # exactly at the limit is fine
    with pytest.raises(ValidationError):
        TriageRequest(message="a" * (limit + 1))
 
 
# ---- Form 2: model output ------------------------------------------------
def test_model_output_valid_from_json_text():
    out = ModelOutput.model_validate_json(json.dumps(GOOD))
    assert out.category == "billing_or_fees"
    assert out.confidence == 0.85
 
 
@pytest.mark.parametrize(
    "change",
    [
        {"category": "Billing!!"},          # wrong spelling
        {"category": "billing"},            # not in our list
        {"priority": "critical"},           # not in our list
        {"confidence": 1.7},                # above 1
        {"confidence": -0.1},               # below 0
        {"summary": ""},                    # empty summary
        {"summary": "x" * 201},             # too long
        {"fallback": False},                # the AI must NOT set fallback
        {"note": "extra field"},            # unknown field
    ],
)
def test_model_output_rejects_bad_values(change):
    with pytest.raises(ValidationError):
        ModelOutput.model_validate({**GOOD, **change})
 
 
def test_model_output_rejects_missing_field():
    data = {k: v for k, v in GOOD.items() if k != "priority"}
    with pytest.raises(ValidationError):
        ModelOutput.model_validate(data)
 
 
@pytest.mark.parametrize(
    "text",
    [
        "Sure! Here is the JSON: " + json.dumps(GOOD),   # prose around JSON
        "```json\n" + json.dumps(GOOD) + "\n```",         # markdown fences
        json.dumps(GOOD)[:-10],                           # truncated JSON
        "",                                               # nothing
    ],
)
def test_model_output_rejects_non_json_text(text):
    with pytest.raises(ValidationError):
        ModelOutput.model_validate_json(text)
 
 
# ---- Form 3: response + fallback ----------------------------------------
def test_to_response_sets_fallback_false():
    resp = to_response(ModelOutput.model_validate(GOOD))
    assert isinstance(resp, TriageResponse)
    assert resp.fallback is False
    assert resp.category == "billing_or_fees"
 
 
def test_fallback_value_is_the_safe_one():
    fb = fallback_response()
    assert fb.model_dump() == {
        "category": "other",
        "priority": "medium",
        "summary": "",
        "confidence": 0.0,
        "fallback": True,
    }
 
 
# ---- Single source of truth ---------------------------------------------
def test_value_lists_match_taxonomy():
    assert set(CATEGORIES) == {
        "fraud_or_unauthorized", "billing_or_fees", "account_access",
        "dispute_or_error", "other",
    }
    assert set(PRIORITIES) == {"urgent", "high", "medium", "low"}
 
 
def test_json_schema_lists_allowed_values_and_hides_fallback():
    schema = ModelOutput.model_json_schema()
    assert set(schema["properties"]["category"]["enum"]) == set(CATEGORIES)
    assert set(schema["properties"]["priority"]["enum"]) == set(PRIORITIES)
    assert "fallback" not in schema["properties"]
    assert schema["additionalProperties"] is False
 