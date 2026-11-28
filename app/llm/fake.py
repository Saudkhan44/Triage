"""A pretend AI for tests: free, instant, and we control what it does."""
from app.llm.base import LLMRequest, LLMResponse


class FakeLLMClient:
    """Plays back a script. Each item is either:
      - a str         -> returned as the AI's text
      - an LLMResponse -> returned as is (to control tokens or finish_reason)
      - an Exception  -> raised (e.g. LLMTimeoutError())
    """

    def __init__(self, script: list[str | Exception | LLMResponse]):
        self._script = list(script)
        self.calls: list[LLMRequest] = []

    async def complete(self, request: LLMRequest) -> LLMResponse:
        self.calls.append(request)
        if not self._script:
            raise AssertionError("FakeLLMClient script is empty: more calls than expected")
        item = self._script.pop(0)
        if isinstance(item, Exception):
            raise item
        if isinstance(item, LLMResponse):
            return item
        return LLMResponse(text=item, model="fake", input_tokens=0, output_tokens=0)