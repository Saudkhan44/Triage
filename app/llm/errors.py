"""Our own error types for LLM calls.

The rest of the code reacts to THESE, never to raw provider messages.
`retryable` says whether trying the same call again can help.
"""


class LLMError(Exception):
    retryable: bool = False

    def __init__(self, message: str = "", status_code: int | None = None):
        super().__init__(message)
        self.status_code = status_code


class LLMTimeoutError(LLMError):
    """The provider did not answer in time. Temporary."""
    retryable = True


class LLMRateLimitError(LLMError):
    """HTTP 429. Temporary, but we must wait (Retry-After) before retrying."""
    retryable = True

    def __init__(self, message: str = "", retry_after: float | None = None):
        super().__init__(message, status_code=429)
        self.retry_after = retry_after


class LLMServerError(LLMError):
    """HTTP 5xx. The provider had a problem. Usually temporary."""
    retryable = True


class LLMBadRequestError(LLMError):
    """HTTP 400. Our request is wrong. Retrying the same thing never helps."""
    retryable = False


class LLMAuthError(LLMError):
    """HTTP 401/403. Bad or missing API key. Needs a human to fix."""
    retryable = False