"""Who may call us, how big a request may be, and how much they may use.

Pieces in this file:
  parse_api_keys     turns  "demo:abc,test:xyz"  into {"demo": "abc", ...}
  Security           everything the checks need, created once in create_app()
  build_security     reads the settings, decides open or closed, refuses unsafe prod
  require_client     FastAPI dependency: checks the X-API-Key header -> client name
  enforce_limits     FastAPI dependency: rate limit, then daily budget -> client name
  BodySizeLimitMiddleware   rejects oversized requests before they are read

Logs get the client NAME and the reason for a rejection. They never get a key.
"""
import hmac
import json
import logging
import re
from dataclasses import dataclass

from fastapi import HTTPException, Request, Security as FastAPISecurity
from fastapi.security import APIKeyHeader
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from app.config import Settings
from app.limits import RateLimiter, TokenBudget

logger = logging.getLogger("app.security")

ANONYMOUS = "anonymous"
_NAME = re.compile(r"^[A-Za-z0-9_-]{1,32}$")

# Makes the Authorize button appear on /docs. auto_error=False so WE decide the reply.
api_key_header = APIKeyHeader(name="X-API-Key", auto_error=False)


def parse_api_keys(raw: str) -> dict[str, str]:
    """'demo:abc,test:xyz' -> {'demo': 'abc', 'test': 'xyz'}. Bad format stops startup.

    Error messages say which entry number is wrong, never the value (it is a secret).
    """
    keys: dict[str, str] = {}
    for number, entry in enumerate(filter(None, (e.strip() for e in raw.split(","))), 1):
        name, sep, key = entry.partition(":")
        if not sep or not _NAME.match(name) or len(key) < 16:
            raise ValueError(
                f"API_KEYS entry {number} is wrong: use name:key, name = letters, digits, "
                "_ or - (max 32), key at least 16 characters"
            )
        if name in keys:
            raise ValueError(f"API_KEYS entry {number} repeats a client name")
        keys[name] = key
    return keys


@dataclass
class Security:
    keys: dict[str, str]
    open_mode: bool
    limiter: RateLimiter
    budget: TokenBudget
    deadline_seconds: float
    max_body_bytes: int

    def client_for_key(self, provided: str) -> str | None:
        """Constant-time lookup. Compares against EVERY key so timing reveals nothing."""
        found = None
        for name, key in self.keys.items():
            if hmac.compare_digest(provided.encode(), key.encode()):
                found = name
        return found


def build_security(settings: Settings) -> Security:
    keys = parse_api_keys(settings.api_keys.get_secret_value())
    open_mode = not keys
    if open_mode and settings.environment.lower() == "prod":
        raise RuntimeError(
            "Refusing to start: ENVIRONMENT=prod but API_KEYS is empty. "
            "A deployed service must not be open."
        )
    if open_mode:
        logger.warning("auth_disabled", extra={"fields": {
            "note": "API_KEYS is empty: endpoint is OPEN (development only)",
            "environment": settings.environment,
        }})
    return Security(
        keys=keys,
        open_mode=open_mode,
        limiter=RateLimiter(settings.rate_limit_per_minute),
        budget=TokenBudget(settings.daily_token_budget),
        deadline_seconds=settings.request_deadline_seconds,
        max_body_bytes=settings.max_body_bytes,
    )


def _security(request: Request) -> Security:
    return request.app.state.security


async def require_client(
    request: Request,
    provided: str | None = FastAPISecurity(api_key_header),
) -> str:
    """Step 1 of the checks: who is calling? Returns the client name or raises 401."""
    sec = _security(request)
    if sec.open_mode:
        return ANONYMOUS
    if not provided:
        logger.warning("auth_failed", extra={"fields": {"reason": "missing_key"}})
        raise HTTPException(401, "Missing API key. Send it in the X-API-Key header.",
                            headers={"WWW-Authenticate": "ApiKey"})
    client = sec.client_for_key(provided)
    if client is None:
        logger.warning("auth_failed", extra={"fields": {"reason": "invalid_key"}})
        raise HTTPException(401, "Invalid API key.", headers={"WWW-Authenticate": "ApiKey"})
    return client


async def enforce_limits(request: Request, client: str = FastAPISecurity(require_client)) -> str:
    """Step 2 of the checks: is this client within its limits? Returns the name or raises 429."""
    sec = _security(request)

    wait = sec.limiter.check(client)
    if wait is not None:
        logger.warning("rate_limited", extra={"fields": {"client": client, "retry_after": wait}})
        raise HTTPException(429, "Too many requests. Slow down.",
                            headers={"Retry-After": str(wait)})

    wait = sec.budget.exhausted(client)
    if wait is not None:
        logger.warning("budget_exhausted", extra={"fields": {"client": client,
                                                              "retry_after": wait}})
        raise HTTPException(429, "Daily usage budget used up. Try again after it resets (UTC).",
                            headers={"Retry-After": str(wait)})
    return client


class BodySizeLimitMiddleware:
    """Rejects a request body bigger than `max_bytes` with 413, before it is parsed.

    Two checks: the declared Content-Length (instant), and a running count of the
    bytes actually received (for clients that send no length or lie about it).
    """

    def __init__(self, app: ASGIApp, max_bytes: int):
        self.app = app
        self.max_bytes = max_bytes

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        declared = dict(scope["headers"]).get(b"content-length", b"")
        if declared.isdigit() and int(declared) > self.max_bytes:
            await self._reject(send)
            return

        state = {"seen": 0, "rejected": False}

        async def limited_receive() -> Message:
            message = await receive()
            if message["type"] == "http.request" and not state["rejected"]:
                state["seen"] += len(message.get("body", b""))
                if state["seen"] > self.max_bytes:
                    state["rejected"] = True
                    await self._reject(send)
                    # Tell the app the client is gone so it stops reading.
                    return {"type": "http.disconnect"}
            return message

        async def guarded_send(message: Message) -> None:
            if state["rejected"]:
                return          # we already answered 413; drop whatever the app tries to say
            await send(message)

        await self.app(scope, limited_receive, guarded_send)

    async def _reject(self, send: Send) -> None:
        logger.warning("body_too_large", extra={"fields": {"limit_bytes": self.max_bytes}})
        body = json.dumps({"detail": "Request body too large.",
                           "limit_bytes": self.max_bytes}).encode()
        await send({"type": "http.response.start", "status": 413,
                    "headers": [(b"content-type", b"application/json"),
                                (b"content-length", str(len(body)).encode())]})
        await send({"type": "http.response.body", "body": body})