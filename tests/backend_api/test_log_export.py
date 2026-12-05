"""Logs on (issue #22 WP4): a chat's log records reach the OTLP exporter, with the same
content as stdout, and the conversation itself is logged only at DEBUG.
"""

from __future__ import annotations

import logging

import pytest
from conftest import FakeLLM, llm_chunk, tool_call

import sme_chatbot.api.main as main_mod

SECRET_MESSAGE = "where is the manual for matricola 987654?"
ANSWER = "It is in binder 7."


@pytest.fixture()
def exported(monkeypatch, exported_logs):
    """The OTLP log exporter, with an LLM that answers at once."""
    monkeypatch.setattr(main_mod, "_client", FakeLLM([[llm_chunk(ANSWER), llm_chunk(finish_reason="stop")]]))
    return exported_logs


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


def test_tool_call_arguments_are_not_logged_below_debug(
    app_client, exported, caplog, monkeypatch, stub_manuals_dispatch
):
    tool_round = [
        llm_chunk(tool_calls=tool_call("search_manuals", '{"query": "matricola 987654"}')),
        llm_chunk(finish_reason="tool_calls"),
    ]
    monkeypatch.setattr(main_mod, "_client", FakeLLM([tool_round, [llm_chunk(ANSWER), llm_chunk(finish_reason="stop")]]))
    caplog.set_level(logging.INFO)

    _chat(app_client)

    assert "987654" not in caplog.text
    assert "987654" not in " ".join(str(r.log_record.body) for r in exported.get_finished_logs())
