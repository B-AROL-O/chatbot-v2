"""An unreachable or hanging collector never slows or fails a chat (issue #22 WP5).

Each case runs in a fresh process with the real ``setup_telemetry`` (global
providers, real OTLP exporters), both signals on, and a 50 ms metric export
interval, so exports keep failing while the chats run. Latency is compared with
the same chats in a process with telemetry off.

The bounds are loose on purpose, to hold on a busy CI runner: what they catch is
an export on the request path, which would cost seconds (the exporter waits up
to ``OTEL_EXPORTER_OTLP_TIMEOUT``, 10 s, per attempt), not milliseconds.
"""

from __future__ import annotations

import json
import os
import socket
import subprocess
import sys

import pytest

_CHATS = """
import json, statistics, time
from types import SimpleNamespace
from fastapi.testclient import TestClient
import sme_chatbot.api.main as main

def chunk(content=None, finish_reason=None):
    delta = SimpleNamespace(content=content, tool_calls=None)
    return SimpleNamespace(choices=[SimpleNamespace(delta=delta, finish_reason=finish_reason)])

main._client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(
    create=lambda **kw: iter([chunk("Hi."), chunk(finish_reason="stop")]))))
# No `with`: the lifespan's shutdown would wait out the dead collector at the end.
client = TestClient(main.create_app())
body = {"domain": "sample_manuals", "message": "hi", "stream": False}
for _ in range(5):
    client.post("/chat/message", json=body)
times, answers = [], []
for _ in range(40):
    started = time.perf_counter()
    resp = client.post("/chat/message", json=body)
    times.append((time.perf_counter() - started) * 1000)
    answers.append([resp.status_code, resp.json().get("content")])
    time.sleep(0.01)  # let the export thread run between requests
if main.config.OTEL_METRICS_ENABLED:
    from sme_chatbot.telemetry.setup import setup_telemetry
    setup_telemetry().shutdown(timeout_s=0.5)
print(json.dumps({"median_ms": statistics.median(times), "max_ms": max(times), "answers": answers}))
"""

_ENV = {
    "LANGFUSE_ENABLED": "false",
    "RETRIEVAL_WARMUP": "off",
    "LLM_BASE_URL": "http://fake-llm.invalid/v1",
    # INFO: every chat logs a few records, so log export runs against the dead collector too.
    "LOG_LEVEL": "INFO",
    "OTEL_METRICS_ENABLED": "false",
    "OTEL_LOGS_ENABLED": "false",
    "OTEL_EXPORTER_OTLP_PROTOCOL": "",
    "OTEL_EXPORTER_OTLP_METRICS_PROTOCOL": "",
    "OTEL_EXPORTER_OTLP_LOGS_PROTOCOL": "",
    "OTEL_EXPORTER_OTLP_TIMEOUT": "10",
}


def _run_chats(**env: str) -> dict:
    try:
        proc = subprocess.run(
            [sys.executable, "-c", _CHATS],
            capture_output=True,
            text=True,
            env={**os.environ, **_ENV, **env},
            # About 3 s normally; a request blocked on an export would take 10 s each.
            timeout=30,
            check=False,
        )
    except subprocess.TimeoutExpired:
        pytest.fail("45 fake-LLM chats took over 30 s: requests are waiting on the collector")
    assert proc.returncode == 0, proc.stderr
    return json.loads(proc.stdout.strip().splitlines()[-1])


@pytest.fixture(scope="module")
def baseline() -> dict:
    return _run_chats()


@pytest.fixture()
def closed_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    return port  # closed again: connections are refused


@pytest.fixture()
def hanging_port():
    # Listening but never accepting: connections sit in the backlog and no reply
    # ever comes, so each export blocks for its whole timeout.
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        sock.listen(64)
        yield sock.getsockname()[1]


@pytest.mark.parametrize("protocol", ["http/protobuf", "grpc"])
@pytest.mark.parametrize("collector", ["closed_port", "hanging_port"])
def test_chats_succeed_at_baseline_latency_with_a_dead_collector(request, baseline, protocol, collector):
    port = request.getfixturevalue(collector)

    out = _run_chats(
        OTEL_METRICS_ENABLED="true",
        OTEL_LOGS_ENABLED="true",
        OTEL_EXPORTER_OTLP_PROTOCOL=protocol,
        OTEL_EXPORTER_OTLP_ENDPOINT=f"http://127.0.0.1:{port}",
        OTEL_METRIC_EXPORT_INTERVAL="50",
    )

    assert out["answers"] == [[200, "Hi."]] * 40
    # An export on the request path would cost seconds.
    assert out["max_ms"] < 1000
    # Recording itself costs about 1 ms here; allow plenty for a noisy runner.
    assert out["median_ms"] <= baseline["median_ms"] * 1.5 + 10
