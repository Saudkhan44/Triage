"""The interface every LLM client must follow.

Business logic depends on THIS shape, never on a specific provider, so swapping
Groq for another provider means writing one new class, nothing else.
"""
from dataclasses import dataclass
from typing import Protocol


@dataclass(frozen=True)
class LLMRequest:
    system: str                      # our rules (the system prompt)
    user: str                        # the ticket text
    temperature: float = 0.0
    max_output_tokens: int = 300
    json_schema: dict | None = None  # if given, ask the provider to follow it


@dataclass(frozen=True)
class LLMResponse:
    text: str                        # the AI's raw answer, NOT yet validated
    model: str = ""
    input_tokens: int | None = None  # we log token COUNTS, never text
    output_tokens: int | None = None
    latency_ms: float = 0.0
    finish_reason: str | None = None  # "stop" = finished normally, "length" = cut off


class LLMClient(Protocol):
    async def complete(self, request: LLMRequest) -> LLMResponse:
        """Send one request. Return raw text, or raise an LLMError subclass."""
        ...