"""LOG_FORMAT=text|json for the API process's stdout (#25)."""

from __future__ import annotations

import json
import logging
import os
import signal
import socket
import subprocess
import sys
import time
import types
import urllib.error
import urllib.request

import pytest

from sme_chatbot import log_format
from sme_chatbot.log_format import JsonFormatter, UvicornAccessJsonFormatter, check_log_format, uvicorn_log_config


def _record(msg="hello %s", args=("world",), level=logging.INFO, name="sme_chatbot.test", **extra):
    record = logging.LogRecord(name, level, __file__, 1, msg, args, None)
    record.__dict__.update(extra)
    return record


def test_log_format_values():
    assert check_log_format("") == "text"
    assert check_log_format(" JSON ") == "json"
    with pytest.raises(ValueError, match="LOG_FORMAT='xml'"):
        check_log_format("xml")


def test_a_json_line_has_the_base_fields_and_extra_as_typed_values():
    line = JsonFormatter().format(_record(setup_ms=12, round_limit_hit=False, user_id=None, path=object()))
    entry = json.loads(line)
    assert entry["message"] == "hello world"
    assert entry["level"] == "INFO"
    assert entry["logger"] == "sme_chatbot.test"
    assert entry["timestamp"].endswith("+00:00")
    assert entry["setup_ms"] == 12
    assert entry["round_limit_hit"] is False
    assert entry["user_id"] is None
    assert isinstance(entry["path"], str)  # not JSON-native: written as text, never an error
    assert "\n" not in line
    assert not {"args", "msg", "levelno", "pathname", "exc_info"} & entry.keys()


def test_an_exception_is_one_field_on_the_same_line():
    try:
        raise RuntimeError("boom")
    except RuntimeError:
        record = logging.LogRecord("x", logging.ERROR, __file__, 1, "failed", None, sys.exc_info())
    line = JsonFormatter().format(record)
    assert "\n" not in line
    assert "RuntimeError: boom" in json.loads(line)["exception"]


def test_trace_ids_only_when_a_span_is_active(monkeypatch):
    monkeypatch.delitem(sys.modules, "opentelemetry.trace", raising=False)
    assert "trace_id" not in json.loads(JsonFormatter().format(_record()))

    def fake_trace(valid: bool):
        context = types.SimpleNamespace(is_valid=valid, trace_id=0xABC, span_id=0x12)
        span = types.SimpleNamespace(get_span_context=lambda: context)
        return types.SimpleNamespace(get_current_span=lambda: span)

    monkeypatch.setitem(sys.modules, "opentelemetry.trace", fake_trace(valid=False))
    assert "trace_id" not in json.loads(JsonFormatter().format(_record()))
    monkeypatch.setitem(sys.modules, "opentelemetry.trace", fake_trace(valid=True))
    entry = json.loads(JsonFormatter().format(_record(otelTraceID="ignored")))
    assert entry["trace_id"] == f"{0xABC:032x}"
    assert entry["span_id"] == f"{0x12:016x}"
    assert "otelTraceID" not in entry


def test_an_access_line_has_its_parts_as_fields():
    record = _record('%s - "%s %s HTTP/%s" %d', ("127.0.0.1:5000", "GET", "/health", "1.1", 200), name="uvicorn.access")
    entry = json.loads(UvicornAccessJsonFormatter().format(record))
    assert entry["message"] == '127.0.0.1:5000 - "GET /health HTTP/1.1" 200'
    assert (entry["method"], entry["path"], entry["status_code"]) == ("GET", "/health", 200)


def test_uvicorn_keeps_its_own_config_in_text_mode():
    from uvicorn.config import LOGGING_CONFIG

    assert uvicorn_log_config("text") is None
    json_config = uvicorn_log_config("json")
    assert json_config["formatters"]["access"]["()"].endswith("UvicornAccessJsonFormatter")
    assert LOGGING_CONFIG["formatters"]["default"]["()"] == "uvicorn.logging.DefaultFormatter"  # not mutated


def test_the_request_line_carries_its_timings_as_fields(caplog):
    from sme_chatbot.api import main
    from sme_chatbot.core.events import RequestIdentity

    usage = {"rounds": 2, "timings": {"setup_ms": 3, "total_ms": 900, "llm_ms": 700}}
    with caplog.at_level(logging.INFO, logger="sme_chatbot.api.main"):
        main._log_request("documents", RequestIdentity(user_id="u1"), "a secret question", usage)
    record = caplog.records[-1]
    assert record.getMessage().startswith("chat/message domain=documents user_id=u1 message_len=17 rounds=2")
    entry = json.loads(JsonFormatter().format(record))
    assert (entry["event"], entry["total_ms"], entry["ttft_ms"], entry["message_len"]) == ("chat_request", 900, None, 17)
    assert "secret" not in json.dumps(entry)


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def test_every_line_from_the_api_process_is_json(tmp_path):
    port = _free_port()
    # The real cli(), on a free port instead of 8000.
    script = (
        "import uvicorn\n"
        "from sme_chatbot.api import main\n"
        "run = uvicorn.run\n"
        f"uvicorn.run = lambda app, **kw: run(app, **{{**kw, 'port': {port}}})\n"
        "main.cli()\n"
    )
    env = {
        **os.environ,
        "LOG_FORMAT": "json",
        "LOG_LEVEL": "INFO",
        "AUTH_MODE": "dev",
        "API_HOST": "127.0.0.1",
        "LLM_BASE_URL": "http://127.0.0.1:9/v1",
        "LLM_API_TOKEN": "x",
        "LLM_MODEL": "m",
        "MCP_ENABLED": "false",
        "OTEL_METRICS_ENABLED": "false",
        "OTEL_LOGS_ENABLED": "false",
    }
    out, err = tmp_path / "out", tmp_path / "err"
    with out.open("w") as stdout, err.open("w") as stderr:
        proc = subprocess.Popen([sys.executable, "-c", script], env=env, stdout=stdout, stderr=stderr)
        try:
            deadline = time.monotonic() + 30
            while True:
                try:
                    urllib.request.urlopen(f"http://127.0.0.1:{port}/health", timeout=1)
                    break
                except OSError:
                    if time.monotonic() > deadline or proc.poll() is not None:
                        pytest.fail(f"API did not start:\n{err.read_text()}")
                    time.sleep(0.2)
            with pytest.raises(urllib.error.HTTPError):
                urllib.request.urlopen(f"http://127.0.0.1:{port}/missing", timeout=2)
        finally:
            proc.send_signal(signal.SIGINT)
            proc.wait(timeout=15)

    lines = [line for line in (out.read_text() + err.read_text()).splitlines() if line.strip()]
    entries = [json.loads(line) for line in lines]  # raises on any line that is not JSON
    loggers = {entry["logger"] for entry in entries}
    assert {"uvicorn.error", "uvicorn.access", "sme_chatbot.api.main"} <= loggers
    assert any(entry.get("status_code") == 404 for entry in entries)


def test_the_module_imports_no_opentelemetry():
    code = "import sys, sme_chatbot.log_format; sys.exit(any(m.startswith('opentelemetry') for m in sys.modules))"
    assert subprocess.run([sys.executable, "-c", code], check=False).returncode == 0
    assert log_format.LOG_FORMATS == ("text", "json")
