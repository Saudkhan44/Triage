"""The real client: talks to Groq over HTTP.

It follows the LLMClient interface from base.py and turns every failure into
one of our own error types from errors.py, so no other code ever sees raw
HTTP status codes. It does NOT retry (that is the retry wrapper's job) and it
does NOT check the answer (that is the validation step's job).
"""
import time

import httpx

from app.config import Settings, get_settings
from app.llm.base import LLMRequest, LLMResponse
from app.llm.errors import (
    LLMAuthError,
    LLMBadRequestError,
    LLMRateLimitError,
    LLMServerError,
    LLMTimeoutError,
)

# gpt-oss models "think" before answering and thinking tokens count toward the
# output cap. "low" keeps that cost small for a simple classification task.
REASONING_EFFORT = "low"


class GroqClient:
    def __init__(self, settings: Settings | None = None,
                 http_client: httpx.AsyncClient | None = None):
        self._settings = settings or get_settings()
        self._http = http_client or httpx.AsyncClient()

    async def aclose(self) -> None:
        await self._http.aclose()

    # ---- the one public method (the LLMClient interface) ----------------
    async def complete(self, request: LLMRequest) -> LLMResponse:
        key = self._settings.groq_api_key.get_secret_value()
        if not key:
            raise LLMAuthError("GROQ_API_KEY is not set")

        start = time.perf_counter()
        try:
            resp = await self._http.post(
                f"{self._settings.groq_base_url}/chat/completions",
                headers={"Authorization": f"Bearer {key}"},
                json=self._build_payload(request),
                timeout=self._settings.llm_timeout_seconds,
            )
        except httpx.TimeoutException as e:
            raise LLMTimeoutError("Groq call timed out") from e
        except httpx.HTTPError as e:
            # Connection dropped, DNS failure, etc. Temporary, so retryable.
            raise LLMServerError(f"Network error: {type(e).__name__}") from e
        latency_ms = (time.perf_counter() - start) * 1000

        self._raise_for_status(resp)
        return self._parse(resp, latency_ms)

    # ---- helpers ---------------------------------------------------------
    def _build_payload(self, request: LLMRequest) -> dict:
        payload = {
            "model": self._settings.groq_model,
            "messages": [
                {"role": "system", "content": request.system},
                {"role": "user", "content": request.user},
            ],
            "temperature": request.temperature,
            "max_completion_tokens": request.max_output_tokens,
            "reasoning_effort": REASONING_EFFORT,
        }
        if request.json_schema is not None:
            payload["response_format"] = {
                "type": "json_schema",
                "json_schema": {"name": "response", "strict": True,
                                "schema": request.json_schema},
            }
        return payload

    @staticmethod
    def _provider_message(resp: httpx.Response) -> str:
        """Groq's short error text, trimmed. Never includes our request body."""
        try:
            return str(resp.json()["error"]["message"])[:200]
        except Exception:
            return "no details"

    def _raise_for_status(self, resp: httpx.Response) -> None:
        code = resp.status_code
        if code == 200:
            return
        detail = self._provider_message(resp)
        if code == 429:
            try:
                retry_after = float(resp.headers.get("retry-after", ""))
            except ValueError:
                retry_after = None
            raise LLMRateLimitError(f"Rate limited: {detail}", retry_after=retry_after)
        if code in (401, 403):
            raise LLMAuthError(f"HTTP {code}: authentication failed", status_code=code)
        if code == 408:
            raise LLMTimeoutError(f"HTTP 408: {detail}", status_code=code)
        if code >= 500:
            raise LLMServerError(f"HTTP {code}: {detail}", status_code=code)
        raise LLMBadRequestError(f"HTTP {code}: {detail}", status_code=code)

    def _parse(self, resp: httpx.Response, latency_ms: float) -> LLMResponse:
        try:
            data = resp.json()
            choice = data["choices"][0]
            text = choice["message"].get("content") or ""
        except (ValueError, KeyError, IndexError, TypeError, AttributeError) as e:
            raise LLMServerError("Unexpected response shape from Groq") from e
        usage = data.get("usage") or {}
        return LLMResponse(
            text=text,
            model=data.get("model", self._settings.groq_model),
            input_tokens=usage.get("prompt_tokens"),
            output_tokens=usage.get("completion_tokens"),
            latency_ms=latency_ms,
            finish_reason=choice.get("finish_reason"),
        )