"""OTLP log export (issue #22 WP4): the existing records go to the collector as well
as to stdout, never OpenTelemetry's own, and exporter failures don't flood stdout.
"""

from __future__ import annotations

import logging

import pytest
from opentelemetry.sdk._logs import LoggerProvider
from opentelemetry.sdk._logs.export import InMemoryLogRecordExporter, SimpleLogRecordProcessor

from sme_chatbot.telemetry import setup as telemetry_setup


@pytest.fixture()
def exported():
    """An in-memory OTLP log pipeline attached as in production; detached afterwards."""
    provider = LoggerProvider()
    exporter = InMemoryLogRecordExporter()
    provider.add_log_record_processor(SimpleLogRecordProcessor(exporter))
    telemetry_setup.attach_log_handler(provider)
    yield exporter
    telemetry_setup.detach_log_handler(provider)
    provider.shutdown()


def _bodies(exporter) -> list[tuple[str, str]]:
    return [(r.instrumentation_scope.name, str(r.log_record.body)) for r in exporter.get_finished_logs()]


def test_records_reach_the_exporter_and_still_reach_stdout(exported, caplog):
    caplog.set_level(logging.INFO)

    logging.getLogger("sme_chatbot.api.main").info("chat/message domain=%s", "documents")

    assert _bodies(exported) == [("sme_chatbot.api.main", "chat/message domain=documents")]
    # The root logger's other handlers (pytest's capture here, stdout in production) still get it.
    assert "chat/message domain=documents" in caplog.text


@pytest.fixture()
def uvicorn_logging(monkeypatch):
    """uvicorn's default logging config: its two loggers don't propagate to root."""
    for name in ("uvicorn", "uvicorn.access"):
        monkeypatch.setattr(logging.getLogger(name), "propagate", False)
        monkeypatch.setattr(logging.getLogger(name), "handlers", [])


@pytest.mark.parametrize("configured_by_uvicorn", [True, False])
def test_uvicorn_records_are_exported_exactly_once(request, configured_by_uvicorn, caplog):
    if configured_by_uvicorn:
        request.getfixturevalue("uvicorn_logging")
    exporter = request.getfixturevalue("exported")
    caplog.set_level(logging.INFO)

    logging.getLogger("uvicorn.access").info('127.0.0.1 - "GET /health HTTP/1.1" 200')
    logging.getLogger("uvicorn.error").info("Application startup complete.")

    assert [scope for scope, _ in _bodies(exporter)] == ["uvicorn.access", "uvicorn.error"]


def test_exported_records_carry_no_attribute_of_ours(exported):
    logging.getLogger("sme_chatbot.api.main").warning("chat/message domain=%s", "documents")

    [record] = exported.get_finished_logs()
    assert not [key for key in (record.log_record.attributes or {}) if "sme" in key]


def test_opentelemetry_records_are_never_exported(exported, caplog):
    # An exporter's failure warning, exported, would fail to export in turn.
    caplog.set_level(logging.INFO)

    logging.getLogger("opentelemetry.exporter.otlp.proto.http.metric_exporter").warning("Transient error")

    assert _bodies(exported) == []


def test_attaching_twice_adds_one_handler(uvicorn_logging, exported):
    provider = next(iter(telemetry_setup._log_handlers))
    handler = telemetry_setup.attach_log_handler(provider)

    for name in telemetry_setup.LOG_HANDLER_LOGGERS:
        assert logging.getLogger(name).handlers.count(handler) == 1


def test_reattach_restores_the_handlers_uvicorn_dropped(exported, uvicorn_logging, monkeypatch):
    # create_app attached the handler; then uvicorn configured its loggers (uvicorn_logging).
    provider = next(iter(telemetry_setup._log_handlers))
    monkeypatch.setattr(telemetry_setup, "_telemetry", telemetry_setup.Telemetry(None, provider))

    telemetry_setup.reattach_log_handler()

    handler = telemetry_setup._log_handlers[provider]
    assert handler in logging.getLogger("uvicorn").handlers
    assert handler in logging.getLogger("uvicorn.access").handlers


def test_detach_removes_the_handler_everywhere():
    provider = LoggerProvider()
    handler = telemetry_setup.attach_log_handler(provider)

    telemetry_setup.detach_log_handler(provider)

    for name in telemetry_setup.LOG_HANDLER_LOGGERS:
        assert handler not in logging.getLogger(name).handlers
    provider.shutdown()


# --- Exporter failures on stdout -------------------------------------------------------


def _record(name: str, level: int = logging.WARNING) -> logging.LogRecord:
    return logging.LogRecord(name, level, __file__, 1, "Transient error", None, None)


def test_an_exporter_warning_passes_once_per_interval(monkeypatch):
    clock = [1000.0]
    monkeypatch.setattr(telemetry_setup.time, "monotonic", lambda: clock[0])
    limit = telemetry_setup._RateLimitOtelErrors(interval_s=600)
    name = "opentelemetry.exporter.otlp.proto.grpc.exporter"

    assert limit.filter(_record(name)) is True
    assert limit.filter(_record(name)) is False
    clock[0] += 599
    assert limit.filter(_record(name)) is False
    clock[0] += 2
    assert limit.filter(_record(name)) is True


def test_the_rate_limit_is_per_logger_and_spares_everything_else():
    limit = telemetry_setup._RateLimitOtelErrors(interval_s=600)

    assert limit.filter(_record("opentelemetry.exporter.otlp.proto.http.metric_exporter")) is True
    assert limit.filter(_record("opentelemetry.exporter.otlp.proto.http._log_exporter")) is True
    for _ in range(3):
        assert limit.filter(_record("sme_chatbot.core.chat")) is True
        assert limit.filter(_record("opentelemetry.sdk.metrics", logging.INFO)) is True


def test_the_rate_limit_goes_on_the_root_handlers_once(monkeypatch):
    stdout = logging.StreamHandler()
    root = logging.getLogger()
    monkeypatch.setattr(root, "handlers", [stdout])

    telemetry_setup.limit_otel_error_logs()
    telemetry_setup.limit_otel_error_logs()

    assert stdout.filters.count(telemetry_setup._otel_error_filter) == 1
