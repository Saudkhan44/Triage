"""JSON logging with a request id on every line, and no customer text.

Rules this file enforces:
  - One JSON object per line, easy for programs to read.
  - Every line written during a request carries that request's id.
  - Extra facts go in via  logger.info("event", extra={"fields": {...}})
    and only those facts are written. Callers must pass facts (ids, counts,
    categories), never message text.
  - Exceptions are written as type and location only: an exception MESSAGE can
    contain customer text (for example a validation error that repeats its
    input), so it is never logged.
"""
import json
import logging
import sys
import traceback
from contextvars import ContextVar
from datetime import datetime, timezone
from pathlib import Path

# Set by the request middleware; read by the formatter.
request_id_var: ContextVar[str | None] = ContextVar("request_id", default=None)

_HANDLER_MARK = "_ai_service_kit_json"


def where_from(exc: BaseException) -> str:
    """Last stack frame as 'file.py:12 in function' (no message, no values)."""
    frames = traceback.extract_tb(exc.__traceback__)
    if not frames:
        return "unknown"
    last = frames[-1]
    return f"{Path(last.filename).name}:{last.lineno} in {last.name}"


class JsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        data: dict = {
            "ts": datetime.fromtimestamp(record.created, tz=timezone.utc)
                          .isoformat(timespec="milliseconds"),
            "level": record.levelname,
            "logger": record.name,
            "message": record.getMessage(),
        }
        request_id = request_id_var.get()
        if request_id:
            data["request_id"] = request_id
        fields = getattr(record, "fields", None)
        if fields:
            data.update(fields)
        if record.exc_info and record.exc_info[1] is not None:
            data["exc_type"] = type(record.exc_info[1]).__name__
            data["exc_where"] = where_from(record.exc_info[1])
        return json.dumps(data, default=str, ensure_ascii=False)


def setup_logging(level: str = "INFO") -> None:
    """Send all logs to stderr as JSON. Safe to call more than once."""
    root = logging.getLogger()
    root.setLevel(level)
    if not any(getattr(h, _HANDLER_MARK, False) for h in root.handlers):
        handler = logging.StreamHandler(sys.stderr)
        handler.setFormatter(JsonFormatter())
        setattr(handler, _HANDLER_MARK, True)
        root.addHandler(handler)
    # HTTP libraries log every call's full URL at INFO. Our own request line is
    # enough, and URLs can carry data, so keep these quiet.
    for noisy in ("httpx", "httpx2", "httpcore"):
        logging.getLogger(noisy).setLevel(logging.WARNING)
    # Our middleware writes one line per request, so skip uvicorn's duplicate.
    logging.getLogger("uvicorn.access").disabled = True