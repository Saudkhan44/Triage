"""Request-id middleware: gives every request an id, times it, and logs ONE line.

It also catches any unexpected crash, logs only the error type and place (never
the message, which could contain customer text) and answers with a generic 500.
"""
import logging
import re
import time
import uuid

from starlette.datastructures import Headers, MutableHeaders
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from app.logging_config import request_id_var, where_from

logger = logging.getLogger("app.request")

# A client may send its own id to follow a request across systems, but only a
# short, plain one: anything else could be used to forge log lines.
_SAFE_ID = re.compile(r"^[A-Za-z0-9._-]{1,64}$")

# Probes call these constantly. Successful calls are not worth a log line each.
QUIET_PATHS = {"/health"}


class RequestContextMiddleware:
    def __init__(self, app: ASGIApp):
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        incoming = Headers(scope=scope).get("x-request-id", "")
        request_id = incoming if _SAFE_ID.match(incoming) else uuid.uuid4().hex
        token = request_id_var.set(request_id)
        start = time.perf_counter()
        state = {"status": 500, "started": False}
        crash: BaseException | None = None

        async def send_with_id(message: Message) -> None:
            if message["type"] == "http.response.start":
                state["status"] = message["status"]
                state["started"] = True
                MutableHeaders(scope=message)["X-Request-ID"] = request_id
            await send(message)

        try:
            try:
                await self.app(scope, receive, send_with_id)
            except Exception as exc:  # noqa: BLE001 - last line of defence
                crash = exc
                logger.error(
                    "unhandled_error",
                    extra={"fields": {"exc_type": type(exc).__name__,
                                      "exc_where": where_from(exc)}},
                )
                state["status"] = 500
                if not state["started"]:
                    response = JSONResponse(
                        {"detail": "Internal server error", "request_id": request_id},
                        status_code=500,
                    )
                    await response(scope, receive, send_with_id)

            status = state["status"]
            quiet = scope["path"] in QUIET_PATHS and status < 400 and crash is None
            if not quiet:
                logger.log(
                    logging.ERROR if status >= 500 else logging.INFO,
                    "request",
                    extra={"fields": {
                        "method": scope["method"],
                        "path": scope["path"],          # no query string: it can hold data
                        "status": status,
                        "duration_ms": round((time.perf_counter() - start) * 1000, 1),
                    }},
                )
        finally:
            request_id_var.reset(token)