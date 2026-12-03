"""Build and install the global OpenTelemetry meter and logger providers.

Called from ``api/main.py::create_app``, and importable only when
``OTEL_METRICS_ENABLED`` or ``OTEL_LOGS_ENABLED`` is set: this module imports the
SDK at the top, so ``create_app`` imports it inside that branch.

Only the meter and logger providers are touched. The tracer provider belongs to
Langfuse (>= 5 runs on the OTel SDK for traces) and is left alone (see #23).

Endpoint, headers, TLS, timeout and export interval come from the standard
``OTEL_*`` variables, read by the exporters and readers themselves; only the
protocol is read here, to choose between the gRPC and HTTP exporter classes.

Export never runs on a request's thread: the metric reader and the log
processor each have their own background thread, the log queue is bounded and
drops when full, and each export gives up after ``OTEL_EXPORTER_OTLP_TIMEOUT``.
"""

from __future__ import annotations

import atexit
import logging
import threading
import time
import uuid
from dataclasses import dataclass

from opentelemetry import _logs as otel_logs
from opentelemetry import metrics as otel_metrics
from opentelemetry.instrumentation.logging.handler import LoggingHandler
from opentelemetry.sdk._logs import LoggerProvider
from opentelemetry.sdk._logs.export import BatchLogRecordProcessor
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.metrics.export import PeriodicExportingMetricReader
from opentelemetry.sdk.resources import OTELResourceDetector, Resource

from sme_chatbot import config

logger = logging.getLogger(__name__)

#: Upper bound on the final flush at shutdown, for both signals together. The SDK's
#: own defaults (30 s per provider, at exit) would hold up a restart whenever the
#: collector is down.
SHUTDOWN_TIMEOUT_S = 5.0

GRPC = "grpc"
HTTP_PROTOBUF = "http/protobuf"


@dataclass
class Telemetry:
    """The installed providers; ``None`` for a signal that is off."""

    meter_provider: MeterProvider | None
    logger_provider: LoggerProvider | None
    _shut_down: bool = False

    def shutdown(self, timeout_s: float = SHUTDOWN_TIMEOUT_S) -> bool:
        """Flush and stop both providers, waiting at most ``timeout_s``.

        Runs in a daemon thread so an export stuck on an unreachable collector can't
        hold up process exit. Returns ``False`` if it was still running at the deadline.
        Only the first call does anything: it runs at lifespan exit and again at exit.
        """
        if self._shut_down:
            return True
        self._shut_down = True
        if self.logger_provider is not None:
            # Records logged from here on (shutdown's own included) go to stdout only.
            detach_log_handler(self.logger_provider)
        providers = [p for p in (self.meter_provider, self.logger_provider) if p is not None]

        def _shutdown() -> None:
            for provider in providers:
                try:
                    provider.shutdown()
                except Exception:  # broad on purpose: shutdown must never raise
                    logger.warning("OpenTelemetry provider shutdown failed", exc_info=True)

        worker = threading.Thread(target=_shutdown, name="otel-shutdown", daemon=True)
        worker.start()
        worker.join(timeout_s)
        if worker.is_alive():
            logger.warning("OpenTelemetry shutdown still exporting after %.0f s; giving up", timeout_s)
            return False
        return True


_lock = threading.Lock()
_telemetry: Telemetry | None = None
# The OTLP logging handler of each logger provider (one in production).
_log_handlers: dict[LoggerProvider, LoggingHandler] = {}

# --- Logs ---------------------------------------------------------------------------

#: Loggers that may get the OTLP handler. Root always does. uvicorn's own config stops
#: ``uvicorn`` and ``uvicorn.access`` from propagating to root (``uvicorn.error`` goes to
#: ``uvicorn``), so each of those gets the handler too, but only while it doesn't
#: propagate: otherwise root already receives its records, and they'd be exported twice.
LOG_HANDLER_LOGGERS = ("", "uvicorn", "uvicorn.access")

#: A failing exporter warns on every retry; after the first warning from a logger, the
#: next one is let through only this many seconds later.
OTEL_ERROR_LOG_INTERVAL_S = 600.0


class _DropOtelRecords(logging.Filter):
    """Keeps OpenTelemetry's own records out of the OTLP handler.

    An exporter that fails logs a warning, on its own thread; exported, that warning
    would fail to export in turn, and so on. (The handler's own recursion guard only
    covers records logged while it is emitting, on the same thread.)
    """

    def filter(self, record: logging.LogRecord) -> bool:
        return not record.name.startswith("opentelemetry")


class _RateLimitOtelErrors(logging.Filter):
    """Lets one OpenTelemetry warning or error per logger through, then one per interval.

    On the stdout handlers: a collector that is down for an hour would otherwise print a
    warning for every retry of every export.
    """

    def __init__(self, interval_s: float = OTEL_ERROR_LOG_INTERVAL_S) -> None:
        super().__init__()
        self._interval_s = interval_s
        self._last: dict[str, float] = {}
        self._lock = threading.Lock()

    def filter(self, record: logging.LogRecord) -> bool:
        if record.levelno < logging.WARNING or not record.name.startswith("opentelemetry"):
            return True
        now = time.monotonic()
        with self._lock:
            last = self._last.get(record.name)
            if last is not None and now - last < self._interval_s:
                return False
            self._last[record.name] = now
        return True


_otel_error_filter = _RateLimitOtelErrors()


def limit_otel_error_logs() -> None:
    """Put the rate limit on every handler of the root logger (stdout), once."""
    for handler in logging.getLogger().handlers:
        if _otel_error_filter not in handler.filters and not isinstance(handler, LoggingHandler):
            handler.addFilter(_otel_error_filter)


def attach_log_handler(logger_provider: LoggerProvider) -> LoggingHandler:
    """Send the records of :data:`LOG_HANDLER_LOGGERS` to ``logger_provider`` too.

    The handlers already there (stdout) stay: OTLP is in addition. Idempotent, and meant to
    be called again once uvicorn has configured its loggers, which drops their handlers and
    sets whether they propagate.
    """
    handler = _log_handlers.get(logger_provider)
    if handler is None:
        handler = LoggingHandler(logger_provider=logger_provider)
        handler.addFilter(_DropOtelRecords())
        _log_handlers[logger_provider] = handler
    for name in LOG_HANDLER_LOGGERS:
        target = logging.getLogger(name)
        wanted = target is logging.getLogger() or not target.propagate
        if wanted and handler not in target.handlers:
            target.addHandler(handler)
        elif not wanted:
            target.removeHandler(handler)
    return handler


def detach_log_handler(logger_provider: LoggerProvider) -> None:
    handler = _log_handlers.pop(logger_provider, None)
    if handler is not None:
        for name in LOG_HANDLER_LOGGERS:
            logging.getLogger(name).removeHandler(handler)


def reattach_log_handler() -> None:
    """At application startup: uvicorn's logging config ran after ``create_app``."""
    if _telemetry is not None and _telemetry.logger_provider is not None:
        attach_log_handler(_telemetry.logger_provider)


def metric_exporter_class(protocol: str):
    """The OTLP metric exporter class for ``protocol`` (``grpc`` or ``http/protobuf``)."""
    if protocol == GRPC:
        from opentelemetry.exporter.otlp.proto.grpc.metric_exporter import OTLPMetricExporter
    elif protocol == HTTP_PROTOBUF:
        from opentelemetry.exporter.otlp.proto.http.metric_exporter import OTLPMetricExporter
    else:
        raise ValueError(f"unsupported OTLP protocol {protocol!r}")
    return OTLPMetricExporter


def log_exporter_class(protocol: str):
    """The OTLP log exporter class for ``protocol`` (``grpc`` or ``http/protobuf``)."""
    if protocol == GRPC:
        from opentelemetry.exporter.otlp.proto.grpc._log_exporter import OTLPLogExporter
    elif protocol == HTTP_PROTOBUF:
        from opentelemetry.exporter.otlp.proto.http._log_exporter import OTLPLogExporter
    else:
        raise ValueError(f"unsupported OTLP protocol {protocol!r}")
    return OTLPLogExporter


def build_resource() -> Resource:
    """``service.*`` defaults, overridden by ``OTEL_SERVICE_NAME`` / ``OTEL_RESOURCE_ATTRIBUTES``.

    ``Resource.create`` lets code-supplied attributes win over the environment; merging the
    environment detector's result on top restores the usual precedence, so a deployment can
    rename itself without code changes.
    """
    defaults = {
        "service.name": config.OTEL_DEFAULT_SERVICE_NAME,
        "service.version": config.APP_VERSION,
        # One per process: tells replicas of the same service apart.
        "service.instance.id": str(uuid.uuid4()),
    }
    return Resource.create(defaults).merge(OTELResourceDetector().detect())


def setup_telemetry() -> Telemetry | None:
    """Install the providers for the enabled signals, once per process.

    Safe to call again (``create_app`` runs once per test): later calls return the
    first result. Returns ``None`` when both signals are off.
    """
    global _telemetry
    if not (config.OTEL_METRICS_ENABLED or config.OTEL_LOGS_ENABLED):
        return None
    with _lock:
        if _telemetry is not None:
            return _telemetry
        resource = build_resource()

        meter_provider = None
        if config.OTEL_METRICS_ENABLED:
            exporter = metric_exporter_class(config.OTEL_EXPORTER_OTLP_METRICS_PROTOCOL)()
            reader = PeriodicExportingMetricReader(exporter)
            # shutdown_on_exit=False: Telemetry.shutdown (bounded) is registered below instead.
            meter_provider = MeterProvider(resource=resource, metric_readers=[reader], shutdown_on_exit=False)
            otel_metrics.set_meter_provider(meter_provider)

        logger_provider = None
        if config.OTEL_LOGS_ENABLED:
            exporter = log_exporter_class(config.OTEL_EXPORTER_OTLP_LOGS_PROTOCOL)()
            logger_provider = LoggerProvider(resource=resource, shutdown_on_exit=False)
            logger_provider.add_log_record_processor(BatchLogRecordProcessor(exporter))
            otel_logs.set_logger_provider(logger_provider)
            attach_log_handler(logger_provider)

        limit_otel_error_logs()

        _telemetry = Telemetry(meter_provider, logger_provider)
        atexit.register(_telemetry.shutdown)
        logger.info(
            "OpenTelemetry export on: metrics=%s (%s) logs=%s (%s) service.name=%s",
            config.OTEL_METRICS_ENABLED,
            config.OTEL_EXPORTER_OTLP_METRICS_PROTOCOL,
            config.OTEL_LOGS_ENABLED,
            config.OTEL_EXPORTER_OTLP_LOGS_PROTOCOL,
            resource.attributes.get("service.name"),
        )
        return _telemetry


def shutdown_telemetry() -> None:
    """Bounded shutdown of whatever ``setup_telemetry`` installed (FastAPI lifespan exit)."""
    if _telemetry is not None:
        _telemetry.shutdown()
