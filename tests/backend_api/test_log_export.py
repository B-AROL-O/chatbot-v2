"""Logs on (issue #22 WP4): a chat's log records reach the OTLP exporter, with the same
content as stdout, and the conversation itself is logged only at DEBUG.
"""

from __future__ import annotations

import logging
from types import SimpleNamespace

import pytest
from opentelemetry.sdk._logs import LoggerProvider
from opentelemetry.sdk._logs.export import InMemoryLogRecordExporter, SimpleLogRecordProcessor

import sme_chatbot.api.main as main_mod
from sme_chatbot.telemetry import setup as telemetry_setup

SECRET_MESSAGE = "where is the manual for matricola 987654?"
ANSWER = "It is in binder 7."


def _chunk(content=None, finish_reason=None):
    delta = SimpleNamespace(content=content, tool_calls=None)
    return SimpleNamespace(choices=[SimpleNamespace(delta=delta, finish_reason=finish_reason)])


@pytest.fixture()
def exported(monkeypatch):
    provider = LoggerProvider()
    exporter = InMemoryLogRecordExporter()
    provider.add_log_record_processor(SimpleLogRecordProcessor(exporter))
    telemetry_setup.attach_log_handler(provider)
    llm = SimpleNamespace(
        chat=SimpleNamespace(
            completions=SimpleNamespace(create=lambda **_kw: iter([_chunk(ANSWER), _chunk(finish_reason="stop")]))
        )
    )
    monkeypatch.setattr(main_mod, "_client", llm)
    yield exporter
    telemetry_setup.detach_log_handler(provider)
    provider.shutdown()


def _chat(app_client):
    resp = app_client.post("/chat/message", json={"domain": "sample_manuals", "message": SECRET_MESSAGE, "stream": False})
    assert resp.status_code == 200


def test_a_chat_exports_the_request_line_as_stdout_shows_it(app_client, exported, caplog):
    caplog.set_level(logging.INFO)

    _chat(app_client)

    bodies = [str(r.log_record.body) for r in exported.get_finished_logs()]
    [line] = [b for b in bodies if b.startswith("chat/message domain=sample_manuals")]
    assert line in caplog.text


@pytest.mark.parametrize("stdout_level", [logging.INFO, logging.WARNING])
def test_the_conversation_is_not_logged_below_debug(app_client, exported, caplog, stdout_level):
    caplog.set_level(stdout_level)

    _chat(app_client)

    bodies = " ".join(str(r.log_record.body) for r in exported.get_finished_logs())
    for text in (bodies, caplog.text):
        assert "987654" not in text
        assert ANSWER not in text


def test_at_debug_the_conversation_is_logged(app_client, exported, caplog):
    caplog.set_level(logging.DEBUG, logger="sme_chatbot.core.chat")

    _chat(app_client)

    assert SECRET_MESSAGE in caplog.text
    assert ANSWER in caplog.text


def test_tool_call_arguments_are_not_logged_below_debug(app_client, exported, caplog, monkeypatch):
    from dataclasses import replace

    domain = main_mod.DOMAINS["sample_manuals"]
    monkeypatch.setitem(main_mod.DOMAINS, "sample_manuals", replace(domain, dispatch=lambda name, args: "{}"))
    call = SimpleNamespace(
        index=0, id="c1", function=SimpleNamespace(name="search_manuals", arguments='{"query": "matricola 987654"}')
    )
    tool_round = [
        SimpleNamespace(choices=[SimpleNamespace(delta=SimpleNamespace(content=None, tool_calls=[call]), finish_reason=None)]),
        _chunk(finish_reason="tool_calls"),
    ]
    rounds = [tool_round, [_chunk(ANSWER), _chunk(finish_reason="stop")]]
    llm = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=lambda **_kw: iter(rounds.pop(0)))))
    monkeypatch.setattr(main_mod, "_client", llm)
    caplog.set_level(logging.INFO)

    _chat(app_client)

    assert "987654" not in caplog.text
    assert "987654" not in " ".join(str(r.log_record.body) for r in exported.get_finished_logs())
