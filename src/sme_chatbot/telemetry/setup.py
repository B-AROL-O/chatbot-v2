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
import uuid
from dataclasses import dataclass

from opentelemetry import _logs as otel_logs
from opentelemetry import metrics as otel_metrics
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
