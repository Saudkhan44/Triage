"""The three 'forms' of the triage service, in one file.
 
1. TriageRequest  - what the human client sends
2. ModelOutput    - what we require the AI to return (checked strictly)
3. TriageResponse - what we send back: the checked AI answer plus a `fallback` flag
 
Categories and priorities are defined ONCE here (they mirror docs/taxonomy.md).
"""
from typing import Literal, get_args
 
from pydantic import BaseModel, ConfigDict, Field
 
from app.config import get_settings
 
# ---- Shared value lists: one source of truth -----------------------------
Category = Literal[
    "fraud_or_unauthorized",
    "billing_or_fees",
    "account_access",
    "dispute_or_error",
    "other",
]
Priority = Literal["urgent", "high", "medium", "low"]
 
CATEGORIES: tuple[str, ...] = get_args(Category)
PRIORITIES: tuple[str, ...] = get_args(Priority)
 
SUMMARY_MAX_CHARS = 200
 
 
# ---- Form 1: the request from the client ---------------------------------
class TriageRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
 
    message: str = Field(
        min_length=1,
        max_length=get_settings().max_input_chars,
        description="The raw support message to triage.",
    )
 
 
# ---- Form 2: what the AI must return -------------------------------------
class ModelOutput(BaseModel):
    # NO `fallback` field on purpose: it is our service's own statement about
    # whether the AI failed, so the AI must never be able to set it.
    # extra="forbid" rejects any unknown field the AI might add.
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
 
    category: Category
    priority: Priority
    summary: str = Field(min_length=1, max_length=SUMMARY_MAX_CHARS)
    confidence: float = Field(ge=0.0, le=1.0)
 
 
# ---- Form 3: what we send back to the client -----------------------------
class TriageResponse(ModelOutput):
    # An empty summary is allowed here because the fallback value has none.
    summary: str = Field(max_length=SUMMARY_MAX_CHARS)
    fallback: bool = Field(
        description="True means the AI failed and a human should review this ticket."
    )
 
 
def to_response(output: ModelOutput) -> TriageResponse:
    """Stamp a validated AI answer as a normal (non-fallback) response."""
    return TriageResponse(**output.model_dump(), fallback=False)
 
 
def fallback_response() -> TriageResponse:
    """The safe value used when the AI fails. `medium`, not `low`, so a failed
    triage never buries a real problem."""
    return TriageResponse(
        category="other",
        priority="medium",
        summary="",
        confidence=0.0,
        fallback=True,
    )