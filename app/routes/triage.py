"""The HTTP door: POST /v1/triage.

This file only handles HTTP. The thinking happens in app/triage.py.
"""
import asyncio
import logging

from fastapi import APIRouter, Depends, Request

from app.llm import LLMClient
from app.schemas import TriageRequest, TriageResponse, fallback_response
from app.security import enforce_limits
from app.triage import PROMPT_VERSION, TriageOutcome, triage

router = APIRouter(tags=["triage"])
logger = logging.getLogger("app.triage")


def get_llm_client(request: Request) -> LLMClient:
    """The client created once at startup (see create_app in main.py).

    Tests replace this with a fake via app.dependency_overrides.
    """
    return request.app.state.llm_client


@router.post(
    "/triage",
    response_model=TriageResponse,
    summary="Classify, prioritise and summarise one support message",
    description=(
        "Returns category, priority, summary and confidence. "
        "If the AI fails or answers badly twice, the reply is a safe fallback "
        "with `fallback: true` (still HTTP 200), meaning a human should review it."
    ),
)
async def triage_endpoint(
    body: TriageRequest,
    request: Request,
    caller: str = Depends(enforce_limits),     # 401 / 429 happen here, before any AI call
    client: LLMClient = Depends(get_llm_client),
) -> TriageResponse:
    sec = request.app.state.security
    try:
        # One overall time limit, however many retries happen inside.
        outcome = await asyncio.wait_for(triage(body.message, client),
                                         timeout=sec.deadline_seconds)
    except asyncio.TimeoutError:
        outcome = TriageOutcome(
            response=fallback_response(), prompt_version=PROMPT_VERSION, attempts=0,
            input_tokens=0, output_tokens=0, latency_ms=sec.deadline_seconds * 1000,
            failure="deadline_exceeded",
        )
    # Charge the tokens used against this client's daily budget.
    sec.budget.charge(caller, outcome.input_tokens + outcome.output_tokens)
    r = outcome.response
    # Facts only. Never the message, the summary, or the AI's raw answer.
    logger.info(
        "triage",
        extra={"fields": {
            "client": caller,
            "prompt_version": outcome.prompt_version,
            "attempts": outcome.attempts,
            "category": r.category,
            "priority": r.priority,
            "confidence": r.confidence,
            "fallback": r.fallback,
            "failure": outcome.failure,
            "input_tokens": outcome.input_tokens,
            "output_tokens": outcome.output_tokens,
            "llm_latency_ms": round(outcome.latency_ms),
            "message_chars": len(body.message),
            "summary_chars": len(r.summary),
        }},
    )
    return r