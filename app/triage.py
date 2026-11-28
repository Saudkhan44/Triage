"""Triage logic: one ticket in, one checked TriageResponse out.

This is where the earlier pieces connect:

  prompt + ticket -> LLM client (retries network problems) -> check the answer
  with ModelOutput -> ONE more try if the answer is bad -> safe fallback.

It never raises because of the AI or the provider. The worst case is the
fallback value with fallback=True.

Try it:  python -m app.triage "I was charged twice and cannot log in"
"""
import asyncio
import logging
import re
import sys
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

from pydantic import ValidationError

from app.config import Settings, get_settings
from app.llm import (
    GroqClient,
    LLMAuthError,
    LLMBadRequestError,
    LLMClient,
    LLMError,
    LLMRequest,
    LLMResponse,
    RetryingClient,
)
from app.schemas import ModelOutput, TriageResponse, fallback_response, to_response

logger = logging.getLogger(__name__)

PROMPT_VERSION = "triage_v3"    # logged with every request, so we know which prompt answered
MAX_ANSWER_ATTEMPTS = 2          # the first try + ONE more when the answer is bad

# Any <ticket> or </ticket> tag a customer types is neutralised, so a message
# cannot close our delimiter and pretend the rest is instructions.
_TICKET_TAG = re.compile(r"<\s*/?\s*ticket\s*>", re.IGNORECASE)


@dataclass(frozen=True)
class TriageOutcome:
    """The reply plus the facts we need for logs and the eval report."""
    response: TriageResponse
    prompt_version: str
    attempts: int                  # how many times we asked the AI (1 or 2)
    input_tokens: int
    output_tokens: int
    latency_ms: float
    failure: str | None = None     # None = normal; else why we used the fallback


@lru_cache
def load_prompt(version: str = PROMPT_VERSION) -> str:
    path = Path(__file__).parent / "prompts" / f"{version}.md"
    return path.read_text(encoding="utf-8").strip()


def build_user_message(ticket: str) -> str:
    safe = _TICKET_TAG.sub("[tag removed]", ticket)
    return f"<ticket>\n{safe}\n</ticket>"


def _check(resp: LLMResponse) -> tuple[ModelOutput | None, str | None]:
    """Return (valid answer, None) or (None, what was wrong).

    The problem text names fields and error types only. It never repeats the
    AI's answer or the customer's text.
    """
    try:
        return ModelOutput.model_validate_json(resp.text), None
    except ValidationError as e:
        if resp.finish_reason == "length":
            return None, "it was cut off before it finished, so keep the summary short"
        problems = "; ".join(
            f"{'.'.join(str(p) for p in err['loc']) or 'answer'}: {err['type']}"
            for err in e.errors()[:5]
        )
        return None, f"it did not match the required format ({problems})"


def _log_provider_failure(error: LLMError) -> None:
    # Class name and status only: never the message, never the ticket.
    # Auth and bad-request errors are OUR configuration problems, so log loudly.
    level = logging.ERROR if isinstance(error, (LLMAuthError, LLMBadRequestError)) else logging.WARNING
    logger.log(level, "LLM call failed: %s (status=%s)", type(error).__name__, error.status_code)


async def triage(ticket: str, client: LLMClient, settings: Settings | None = None) -> TriageOutcome:
    settings = settings or get_settings()
    system = load_prompt()
    schema = ModelOutput.model_json_schema()
    base_user = build_user_message(ticket)

    feedback = ""
    attempts = 0
    tokens_in = tokens_out = 0
    latency_ms = 0.0

    def outcome(response: TriageResponse, failure: str | None = None) -> TriageOutcome:
        return TriageOutcome(response, PROMPT_VERSION, attempts, tokens_in, tokens_out,
                             latency_ms, failure)

    for attempt in range(1, MAX_ANSWER_ATTEMPTS + 1):
        attempts = attempt
        request = LLMRequest(
            system=system,
            user=base_user + feedback,
            temperature=settings.llm_temperature,
            max_output_tokens=settings.llm_max_output_tokens,
            json_schema=schema,
        )
        try:
            resp = await client.complete(request)
        except LLMError as e:
            # The client already retried temporary problems. Asking again would
            # just fail again, so go straight to the safe fallback.
            _log_provider_failure(e)
            return outcome(fallback_response(), failure=type(e).__name__)

        tokens_in += resp.input_tokens or 0
        tokens_out += resp.output_tokens or 0
        latency_ms += resp.latency_ms

        answer, problem = _check(resp)
        if answer is not None:
            return outcome(to_response(answer))

        feedback = (
            f"\n\nYour previous answer was rejected: {problem}. "
            "Reply again with ONLY one JSON object that follows the schema."
        )

    return outcome(fallback_response(), failure="invalid_output")


def build_default_client(settings: Settings | None = None) -> LLMClient:
    """The real stack: Groq for the call, wrapped so temporary failures are retried."""
    settings = settings or get_settings()
    return RetryingClient(GroqClient(settings), max_retries=settings.llm_max_retries)


def main(argv: list[str]) -> None:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    ticket = " ".join(argv) or "I was charged twice this month and now I cannot log in. Rent is due today."
    result = asyncio.run(triage(ticket, build_default_client()))
    print(result.response.model_dump_json(indent=2))
    print(f"prompt={result.prompt_version} attempts={result.attempts} "
          f"tokens_in={result.input_tokens} tokens_out={result.output_tokens} "
          f"latency_ms={result.latency_ms:.0f} failure={result.failure}")


if __name__ == "__main__":
    main(sys.argv[1:])