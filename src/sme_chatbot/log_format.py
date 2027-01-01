"""Stdout log format for the API process: plain text (default) or one JSON object per line.

``LOG_FORMAT=json`` (issue #25) turns every record into a JSON line with ``timestamp``,
``level``, ``logger``, ``message``, the record's ``extra`` fields as their own keys
(numbers stay numbers), ``exception`` when there is one, and ``trace_id`` / ``span_id``
when a span is active. uvicorn's error and access logs go through the same formatter.

The records are the same in both formats, so the rule stays as it is: durations and ids
at INFO, never message content. The OTLP log handler (``telemetry/setup.py``) is a
separate handler and does not use this formatter.

Standard library only, and OpenTelemetry is never imported from here: the trace ids
come from ``opentelemetry.trace`` only when something else has already loaded it.
"""

from __future__ import annotations

import copy
import json
import logging
import sys
from datetime import UTC, datetime
from typing import Any

LOG_FORMATS = ("text", "json")

# Attributes every LogRecord has; anything else on a record came from ``extra``.
_RECORD_ATTRS = frozenset(vars(logging.LogRecord("", 0, "", 0, "", None, None))) | {"message", "asctime", "taskName"}
# OpenTelemetry's logging instrumentation adds these; the span ids are written as trace_id/span_id.
_OTEL_ATTRS = frozenset({"otelTraceID", "otelSpanID", "otelTraceSampled", "otelServiceName"})


def check_log_format(value: str) -> str:
    """The ``LOG_FORMAT`` value, lowercased; a value it does not know stops startup."""
    fmt = (value or "text").strip().lower()
    if fmt not in LOG_FORMATS:
        raise ValueError(f"LOG_FORMAT={value!r}: expected one of {', '.join(LOG_FORMATS)}")
    return fmt


def _json_value(value: Any) -> Any:
    if value is None or isinstance(value, bool | int | float | str):
        return value
    return str(value)


def _trace_context() -> dict[str, str]:
    trace = sys.modules.get("opentelemetry.trace")
    if trace is None:
        return {}
    context = trace.get_current_span().get_span_context()
    if not context.is_valid:
        return {}
    return {"trace_id": f"{context.trace_id:032x}", "span_id": f"{context.span_id:016x}"}


class JsonFormatter(logging.Formatter):
    """One JSON object per record, on one line."""

    def format(self, record: logging.LogRecord) -> str:
        entry: dict[str, Any] = {
            "timestamp": datetime.fromtimestamp(record.created, tz=UTC).isoformat(timespec="milliseconds"),
            "level": record.levelname,
            "logger": record.name,
            "message": record.getMessage(),
        }
        for key, value in vars(record).items():
            if key not in _RECORD_ATTRS and key not in _OTEL_ATTRS and key not in entry:
                entry[key] = _json_value(value)
        entry.update(_trace_context())
        if record.exc_info:
            entry["exception"] = self.formatException(record.exc_info)
        elif record.exc_text:
            entry["exception"] = record.exc_text
        if record.stack_info:
            entry["stack"] = self.formatStack(record.stack_info)
        return json.dumps(entry, ensure_ascii=False, default=str)


class UvicornAccessJsonFormatter(JsonFormatter):
    """uvicorn's access line, with its parts as fields too.

    The text access line carries the same values; here they are also separate keys, so a
    log backend can filter on ``status_code`` without a regex.
    """

    def format(self, record: logging.LogRecord) -> str:
        args = record.args
        if isinstance(args, tuple) and len(args) == 5 and not hasattr(record, "status_code"):
            record = copy.copy(record)
            client_addr, method, path, http_version, status_code = args
            record.__dict__.update(
                client_addr=client_addr, method=method, path=path, http_version=http_version, status_code=status_code
            )
        return super().format(record)


def configure_logging(level: str, fmt: str) -> None:
    """Set up the root logger: ``basicConfig`` as before, and the JSON formatter when asked."""
    logging.basicConfig(level=getattr(logging, level.upper(), logging.INFO))
    if fmt == "json":
        formatter = JsonFormatter()
        for handler in logging.getLogger().handlers:
            handler.setFormatter(formatter)


def uvicorn_log_config(fmt: str) -> dict | None:
    """The ``log_config`` to hand ``uvicorn.run``: ``None`` keeps uvicorn's own (text)."""
    if fmt != "json":
        return None
    from uvicorn.config import LOGGING_CONFIG

    log_config = copy.deepcopy(LOGGING_CONFIG)
    log_config["formatters"] = {
        "default": {"()": f"{__name__}.JsonFormatter"},
        "access": {"()": f"{__name__}.UvicornAccessJsonFormatter"},
    }
    return log_config
