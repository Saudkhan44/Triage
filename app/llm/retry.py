"""Retry wrapper: makes ANY LLMClient survive temporary failures.

It wraps another client (Groq, the fake, anything that follows LLMClient) and
exposes the same `complete` method, so the rest of the code can't tell the
difference.

Rules:
  - Retry only errors marked `retryable` (timeout, 429, 5xx). Never 400/401.
  - Wait between attempts: 1s, 2s, 4s... (doubling) plus a little random noise,
    so many clients don't all retry at the same instant.
  - On a 429, obey the provider's Retry-After (wait at least that long).
  - If Retry-After is longer than we are willing to wait, give up at once:
    a customer ticket is better served by the fallback than by a 60s wait.
  - Cap the number of retries: every retry costs time and money.
"""
import asyncio
import random
from collections.abc import Awaitable, Callable

from app.llm.base import LLMClient, LLMRequest, LLMResponse
from app.llm.errors import LLMError, LLMRateLimitError


class RetryingClient:
    def __init__(
        self,
        inner: LLMClient,
        max_retries: int = 2,           # extra attempts AFTER the first call
        base_delay: float = 1.0,        # first wait, in seconds
        max_delay: float = 8.0,         # longest backoff wait
        max_retry_after: float = 10.0,  # longest provider-requested wait we accept
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        rng: Callable[[], float] = random.random,   # injected so tests are exact
    ):
        self._inner = inner
        self._max_retries = max_retries
        self._base_delay = base_delay
        self._max_delay = max_delay
        self._max_retry_after = max_retry_after
        self._sleep = sleep
        self._rng = rng

    async def complete(self, request: LLMRequest) -> LLMResponse:
        attempt = 0   # number of retries done so far
        while True:
            try:
                return await self._inner.complete(request)
            except LLMError as error:
                if not error.retryable or attempt >= self._max_retries:
                    raise
                delay = self._delay_for(error, attempt)
                if delay is None:        # provider asked for too long a wait
                    raise
                await self._sleep(delay)
                attempt += 1

    def _delay_for(self, error: LLMError, attempt: int) -> float | None:
        backoff = min(self._max_delay, self._base_delay * (2 ** attempt))
        delay = backoff * (1 + 0.25 * self._rng())      # up to 25% random noise
        if isinstance(error, LLMRateLimitError) and error.retry_after is not None:
            if error.retry_after > self._max_retry_after:
                return None
            delay = max(delay, error.retry_after)
        return delay