"""``telemetry/setup.py`` and its config (issue #22 WP1).

Most checks run in a subprocess: the global meter and logger providers can be set
only once per process, and the "no SDK import" rule is about a fresh process.
Every subprocess gets an explicit value for each variable that matters, because
``config`` loads the developer's ``.env`` and ``load_dotenv`` never overrides a
variable that is already set.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys

import pytest

from sme_chatbot.telemetry import setup as telemetry_setup

_BASE_ENV = {
    "OTEL_METRICS_ENABLED": "false",
    "OTEL_LOGS_ENABLED": "false",
    "OTEL_EXPORTER_OTLP_PROTOCOL": "",
    "OTEL_EXPORTER_OTLP_METRICS_PROTOCOL": "",
    "OTEL_EXPORTER_OTLP_LOGS_PROTOCOL": "",
    "OTEL_EXPORTER_OTLP_ENDPOINT": "",
    "OTEL_SERVICE_NAME": "",
    "OTEL_RESOURCE_ATTRIBUTES": "",
    "LANGFUSE_ENABLED": "false",
    "RETRIEVAL_WARMUP": "off",
    "APP_VERSION": "9.9.9-test",
    "LLM_BASE_URL": "http://fake-llm.invalid/v1",
}


def _python(code: str, **env: str) -> subprocess.CompletedProcess:
    """Run ``code`` in a fresh interpreter with ``_BASE_ENV`` plus ``env``."""
    return subprocess.run(
        [sys.executable, "-c", code],
        capture_output=True,
        text=True,
        env={**os.environ, **_BASE_ENV, **env},
        timeout=60,
        check=False,
    )


def _run(code: str, **env: str) -> dict:
    """Run ``code`` in a fresh interpreter; it must succeed and print one JSON object last."""
    proc = _python(code, **env)
    assert proc.returncode == 0, proc.stderr
    return json.loads(proc.stdout.strip().splitlines()[-1])


# --- Flags off ----------------------------------------------------------------------


def test_flags_off_a_chat_loads_no_sdk_module():
    out = _run(
        """
import json, sys
from types import SimpleNamespace
from fastapi.testclient import TestClient
import sme_chatbot.api.main as main

def chunk(content=None, finish_reason=None):
    delta = SimpleNamespace(content=content, tool_calls=None)
    return SimpleNamespace(choices=[SimpleNamespace(delta=delta, finish_reason=finish_reason)])

# A fake LLM through the real stream_chat: no network, no Chroma (no tool call).
main._client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(
    create=lambda **kw: iter([chunk("Hi."), chunk(finish_reason="stop")]))))
with TestClient(main.create_app()) as client:
    health = client.get("/health").status_code
    cfg = client.get("/config").json()
    chat = client.post("/chat/message", json={"domain": "sample_manuals", "message": "hi", "stream": False})
print(json.dumps({
    "health": health,
    "chat": [chat.status_code, chat.json()["content"]],
    "otel": [cfg["otel_metrics"], cfg["otel_logs"]],
    "sdk": sorted(m for m in sys.modules if m.startswith("opentelemetry.sdk")),
}))
"""
    )
    assert out == {"health": 200, "chat": [200, "Hi."], "otel": [False, False], "sdk": []}


# --- Config: protocol --------------------------------------------------------------

_PROTOCOLS = """
import json
from sme_chatbot import config
print(json.dumps([config.OTEL_EXPORTER_OTLP_METRICS_PROTOCOL, config.OTEL_EXPORTER_OTLP_LOGS_PROTOCOL]))
"""


def test_protocol_defaults_to_http_protobuf():
    assert _run(_PROTOCOLS) == ["http/protobuf", "http/protobuf"]


def test_per_signal_protocol_falls_back_to_the_general_one():
    assert _run(_PROTOCOLS, OTEL_EXPORTER_OTLP_PROTOCOL="grpc") == ["grpc", "grpc"]


def test_per_signal_protocol_overrides_the_general_one():
    out = _run(_PROTOCOLS, OTEL_EXPORTER_OTLP_PROTOCOL="grpc", OTEL_EXPORTER_OTLP_LOGS_PROTOCOL="http/protobuf")
    assert out == ["grpc", "http/protobuf"]


@pytest.mark.parametrize(
    ("enabled", "variable"),
    [
        ("OTEL_METRICS_ENABLED", "OTEL_EXPORTER_OTLP_PROTOCOL"),
        ("OTEL_LOGS_ENABLED", "OTEL_EXPORTER_OTLP_PROTOCOL"),
        ("OTEL_LOGS_ENABLED", "OTEL_EXPORTER_OTLP_LOGS_PROTOCOL"),
    ],
)
def test_unsupported_protocol_fails_at_startup_for_an_enabled_signal(enabled, variable):
    proc = _python("import sme_chatbot.config", **{enabled: "true", variable: "http/json"})
    assert proc.returncode != 0
    assert "OTEL_EXPORTER_OTLP_PROTOCOL" in proc.stderr


def test_unsupported_protocol_is_ignored_for_signals_that_are_off():
    # Another OTel-instrumented tool on the host may set it; it must not stop this one.
    out = _run(
        _PROTOCOLS,
        OTEL_EXPORTER_OTLP_PROTOCOL="http/json",
        OTEL_METRICS_ENABLED="true",
        OTEL_EXPORTER_OTLP_METRICS_PROTOCOL="grpc",
    )
    assert out == ["grpc", "http/json"]


# --- Exporter choice ------------------------------------------------------------------


@pytest.mark.parametrize(
    ("factory", "protocol", "module_part"),
    [
        (telemetry_setup.metric_exporter_class, "grpc", ".proto.grpc."),
        (telemetry_setup.metric_exporter_class, "http/protobuf", ".proto.http."),
        (telemetry_setup.log_exporter_class, "grpc", ".proto.grpc."),
        (telemetry_setup.log_exporter_class, "http/protobuf", ".proto.http."),
    ],
)
def test_exporter_class_follows_the_protocol(factory, protocol, module_part):
    assert module_part in factory(protocol).__module__


@pytest.mark.parametrize("factory", [telemetry_setup.metric_exporter_class, telemetry_setup.log_exporter_class])
def test_exporter_class_rejects_an_unknown_protocol(factory):
    with pytest.raises(ValueError):
        factory("http/json")


# --- Flags on -------------------------------------------------------------------------

_SETUP = """
import json, time
from opentelemetry import logs, metrics
from sme_chatbot.telemetry.setup import setup_telemetry
first = setup_telemetry()
second = setup_telemetry()
mp = first.meter_provider
lp = first.logger_provider
# Something to export, so shutdown's final flush has work to do.
if mp:
    metrics.get_meter("test").create_counter("test.counter").add(1)
if lp:
    import logging
    from opentelemetry.instrumentation.logging.handler import LoggingHandler
    log = logging.getLogger("test.otlp")
    log.addHandler(LoggingHandler(logger_provider=lp))
    log.warning("one record")
started = time.monotonic()
clean = first.shutdown(timeout_s=1.0)
print(json.dumps({
    "same": first is second,
    "global_meter": mp is not None and metrics.get_meter_provider() is mp,
    "global_logger": lp is not None and logs.get_logger_provider() is lp,
    "resource": dict(mp._sdk_config.resource.attributes) if mp else None,
    "shutdown_s": time.monotonic() - started,
    "clean": clean,
}))
"""


def test_metrics_only_installs_the_meter_provider_with_the_default_resource(closed_port):
    out = _run(_SETUP, OTEL_METRICS_ENABLED="true", OTEL_EXPORTER_OTLP_ENDPOINT=f"http://127.0.0.1:{closed_port}")
    assert out["global_meter"] is True
    assert out["global_logger"] is False
    resource = out["resource"]
    assert resource["service.name"] == "sme-chatbot-api"
    assert resource["service.version"] == "9.9.9-test"
    assert resource["service.instance.id"]


def test_setup_returns_none_when_both_flags_are_off(monkeypatch):
    monkeypatch.setattr(telemetry_setup.config, "OTEL_METRICS_ENABLED", False)
    monkeypatch.setattr(telemetry_setup.config, "OTEL_LOGS_ENABLED", False)
    assert telemetry_setup.setup_telemetry() is None


def test_environment_overrides_resource_defaults(closed_port):
    out = _run(
        _SETUP,
        OTEL_METRICS_ENABLED="true",
        OTEL_EXPORTER_OTLP_ENDPOINT=f"http://127.0.0.1:{closed_port}",
        OTEL_SERVICE_NAME="acme-chatbot",
        OTEL_RESOURCE_ATTRIBUTES="deployment.environment.name=staging,service.version=override",
    )
    resource = out["resource"]
    assert resource["service.name"] == "acme-chatbot"
    assert resource["deployment.environment.name"] == "staging"
    assert resource["service.version"] == "override"


@pytest.mark.parametrize("protocol", ["http/protobuf", "grpc"])
def test_both_signals_install_once_and_shut_down_in_bounded_time_when_unreachable(protocol, closed_port):
    out = _run(
        _SETUP,
        OTEL_METRICS_ENABLED="true",
        OTEL_LOGS_ENABLED="true",
        OTEL_EXPORTER_OTLP_PROTOCOL=protocol,
        OTEL_EXPORTER_OTLP_ENDPOINT=f"http://127.0.0.1:{closed_port}",
    )
    assert out["same"] is True
    assert out["global_meter"] is True
    assert out["global_logger"] is True
    assert out["shutdown_s"] < 2


@pytest.mark.parametrize("protocol", ["http/protobuf", "grpc"])
def test_shutdown_is_bounded_when_the_collector_hangs(protocol, hanging_port):
    # Each export waits for its own timeout (10 s) on a collector that never answers.
    out = _run(
        _SETUP,
        OTEL_METRICS_ENABLED="true",
        OTEL_LOGS_ENABLED="true",
        OTEL_EXPORTER_OTLP_PROTOCOL=protocol,
        OTEL_EXPORTER_OTLP_ENDPOINT=f"http://127.0.0.1:{hanging_port}",
    )
    assert out["shutdown_s"] < 2
    assert out["clean"] is False


def test_fastapi_exports_no_metrics_or_logs_of_its_own():
    # FastAPI instruments itself once global providers exist; with our flags on they do.
    out = _run(
        """
import json
from fastapi.testclient import TestClient
from opentelemetry import logs, metrics
from opentelemetry.sdk._logs import LoggerProvider
from opentelemetry.sdk._logs.export import InMemoryLogRecordExporter, SimpleLogRecordProcessor
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.metrics.export import InMemoryMetricReader

reader = InMemoryMetricReader()
metrics.set_meter_provider(MeterProvider(metric_readers=[reader]))
log_exporter = InMemoryLogRecordExporter()
logger_provider = LoggerProvider()
logger_provider.add_log_record_processor(SimpleLogRecordProcessor(log_exporter))
logs.set_logger_provider(logger_provider)

from sme_chatbot.api.main import create_app
client = TestClient(create_app(), raise_server_exceptions=False)
client.get("/health", headers={"Host": "attacker-1.example"})
invalid = client.post("/chat/message", json={"domain": "sample_manuals", "message": 42}).status_code
data = reader.get_metrics_data()
names = sorted({m.name for rm in (data.resource_metrics if data else []) for sm in rm.scope_metrics for m in sm.metrics})
scopes = sorted({r.instrumentation_scope.name for r in log_exporter.get_finished_logs()})
print(json.dumps({"invalid": invalid, "metrics": names, "log_scopes": scopes}))
"""
    )
    assert out["invalid"] == 422
    assert out["metrics"] == []
    assert "fastapi" not in out["log_scopes"]
