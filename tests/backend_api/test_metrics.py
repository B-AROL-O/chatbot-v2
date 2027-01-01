"""Metrics on (issue #22 WP3): a fake-LLM chat through the real endpoint and the real
``stream_chat``, read back from an in-memory metric reader.

Checks the exported names, units, labels and values, and that no label carries
anything identifying.
"""

from __future__ import annotations

import pytest
from conftest import FakeLLM, llm_chunk, tool_call, usage_chunk
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.metrics.export import InMemoryMetricReader

import sme_chatbot.api.main as main_mod
from sme_chatbot import config
from sme_chatbot.telemetry import names
from sme_chatbot.telemetry.recorder import OtelRecorder

SECRET_MESSAGE = "where is the manual for matricola 987654?"
USER_ID = "alice@example.com"


class LLMUnreachable(Exception):
    pass


def _tool_then_answer(tool_name="search_manuals"):
    return [
        [llm_chunk(tool_calls=tool_call(tool_name)), llm_chunk(finish_reason="tool_calls"), usage_chunk(100, 10)],
        [llm_chunk(content="The answer."), llm_chunk(finish_reason="stop"), usage_chunk(200, 20)],
    ]


@pytest.fixture()
def reader(monkeypatch, stub_manuals_dispatch):
    reader = InMemoryMetricReader()
    provider = MeterProvider(metric_readers=[reader])
    monkeypatch.setattr(config, "OTEL_METRICS_ENABLED", True)
    monkeypatch.setattr(
        main_mod, "_recorder", OtelRecorder(model="test-model", base_url=config.LLM_BASE_URL, meter_provider=provider)
    )
    yield reader
    provider.shutdown()


def _post(app_client, monkeypatch, rounds, stream=False):
    monkeypatch.setattr(main_mod, "_client", FakeLLM(rounds))
    return app_client.post(
        "/chat/message",
        json={"domain": "sample_manuals", "message": SECRET_MESSAGE, "stream": stream},
        headers={"X-User-Id": USER_ID},
    )


def _metrics(reader) -> dict:
    """``{name: metric}`` from one collection."""
    data = reader.get_metrics_data()
    return {m.name: m for rm in data.resource_metrics for sm in rm.scope_metrics for m in sm.metrics}


def _points(metric) -> list:
    return list(metric.data.data_points)


@pytest.mark.parametrize("stream", [False, True])
def test_a_chat_exports_every_metric_with_its_unit_and_allowed_labels(app_client, monkeypatch, reader, stream):
    resp = _post(app_client, monkeypatch, _tool_then_answer(), stream=stream)
    assert resp.status_code == 200

    exported = _metrics(reader)
    # Every metric but the MCP endpoint's, which only MCP traffic exports (test_mcp_endpoint.py).
    specs = {spec.name: spec for spec in names.ALL_METRICS if not spec.name.startswith("sme_chatbot.mcp.")}
    assert set(exported) == set(specs)
    for name, metric in exported.items():
        assert metric.unit == specs[name].unit, name
        for point in _points(metric):
            assert set(point.attributes) <= specs[name].attributes, name
            for value in point.attributes.values():
                assert "987654" not in str(value)
                assert USER_ID not in str(value)
                assert SECRET_MESSAGE not in str(value)


def test_inference_metrics_carry_durations_tokens_and_the_provider(app_client, monkeypatch, reader):
    _post(app_client, monkeypatch, _tool_then_answer())
    exported = _metrics(reader)

    [duration] = _points(exported["gen_ai.client.inference.duration"])
    assert duration.count == 2
    assert dict(duration.attributes) == {
        "gen_ai.operation.name": "chat",
        "gen_ai.provider.name": "openai",
        "gen_ai.request.model": "test-model",
        "gen_ai.response.model": "served-model-0613",
        "server.address": "fake-llm.invalid",
        "server.port": 80,
    }
    assert list(duration.explicit_bounds) == list(names.GEN_AI_DURATION_BUCKETS)

    [input_tokens] = _points(exported["gen_ai.client.inference.usage.input_tokens"])
    assert input_tokens.value == 300
    assert input_tokens.attributes["gen_ai.token.modality"] == "text"
    [output_tokens] = _points(exported["gen_ai.client.inference.usage.output_tokens"])
    assert output_tokens.value == 30
    [per_call] = _points(exported["gen_ai.client.inference.operation.input_tokens"])
    assert (per_call.count, per_call.sum) == (2, 300)


def test_tool_and_request_metrics(app_client, monkeypatch, reader):
    _post(app_client, monkeypatch, _tool_then_answer())
    exported = _metrics(reader)

    [tool] = _points(exported["gen_ai.execute_tool.duration"])
    assert dict(tool.attributes) == {"gen_ai.tool.name": "search_manuals", "gen_ai.tool.type": "function"}

    [requests] = _points(exported["sme_chatbot.chat.requests"])
    assert dict(requests.attributes) == {"sme_chatbot.domain": "sample_manuals", "sme_chatbot.outcome": "ok"}
    assert requests.value == 1

    [agent] = _points(exported["gen_ai.invoke_agent.duration"])
    assert dict(agent.attributes) == {
        "gen_ai.operation.name": "invoke_agent",
        "gen_ai.agent.name": "sample_manuals",
        "gen_ai.request.model": "test-model",
    }
    for stage in ("setup", "total", "ttft", "llm", "tool", "tool_wall"):
        [point] = _points(exported[f"sme_chatbot.chat.{stage}.duration"])
        assert dict(point.attributes) == {"sme_chatbot.domain": "sample_manuals"}, stage
        assert point.count == 1, stage


def test_a_tool_name_the_model_made_up_is_reported_as_unknown(app_client, monkeypatch, reader):
    _post(app_client, monkeypatch, _tool_then_answer(tool_name="DROP TABLE machine; --"))

    [tool] = _points(_metrics(reader)["gen_ai.execute_tool.duration"])
    assert tool.attributes["gen_ai.tool.name"] == "unknown"


def test_a_failed_llm_call_is_reported_with_its_error_type(app_client, monkeypatch, reader):
    resp = _post(app_client, monkeypatch, [LLMUnreachable("connection refused")])
    assert resp.status_code == 500
    exported = _metrics(reader)

    [duration] = _points(exported["gen_ai.client.inference.duration"])
    assert duration.attributes["error.type"] == "LLMUnreachable"
    assert "gen_ai.client.inference.time_to_first_chunk" not in exported
    # Failed calls report 0 tokens on the per-call histograms, and nothing on the counters.
    [per_call] = _points(exported["gen_ai.client.inference.operation.input_tokens"])
    assert (per_call.count, per_call.sum) == (1, 0)
    assert "gen_ai.client.inference.usage.input_tokens" not in exported

    [requests] = _points(exported["sme_chatbot.chat.requests"])
    assert requests.attributes["sme_chatbot.outcome"] == "error"
    [agent] = _points(exported["gen_ai.invoke_agent.duration"])
    # The turn's cause, as stream_chat saw it, not a generic _OTHER.
    assert agent.attributes["error.type"] == "LLMUnreachable"
    # A turn that failed has no timings: only setup is recorded among the stages.
    assert "sme_chatbot.chat.setup.duration" in exported
    assert "sme_chatbot.chat.total.duration" not in exported


def test_a_turn_that_hit_the_round_limit_is_counted_as_such(app_client, monkeypatch, reader):
    tool_round = [llm_chunk(tool_calls=tool_call("search_manuals")), llm_chunk(finish_reason="tool_calls")]
    rounds = [tool_round] * 6 + [[llm_chunk(content="Forced."), llm_chunk(finish_reason="stop")]]
    _post(app_client, monkeypatch, rounds)

    [requests] = _points(_metrics(reader)["sme_chatbot.chat.requests"])
    assert requests.attributes["sme_chatbot.outcome"] == "round_limit"


def test_a_recorder_failure_never_fails_the_chat(app_client, monkeypatch, reader):
    def boom(*_args, **_kwargs):
        raise RuntimeError("metrics backend exploded")

    monkeypatch.setattr(main_mod._recorder, "_record", boom)
    resp = _post(app_client, monkeypatch, _tool_then_answer())

    assert resp.status_code == 200
    assert resp.json()["content"] == "The answer."


def _sse_turn(llm):
    """``_stream_events`` over the real ``stream_chat``, as the endpoint streams it."""
    from sme_chatbot.core.chat import stream_chat
    from sme_chatbot.core.events import RequestIdentity

    events = stream_chat(
        llm,
        model="test-model",
        domain=main_mod.DOMAINS["sample_manuals"],
        message=SECRET_MESSAGE,
        history=[],
        identity=RequestIdentity(user_id=USER_ID),
        recorder=main_mod._recorder,
    )
    return main_mod._stream_events(events, "sample_manuals", RequestIdentity(user_id=USER_ID), SECRET_MESSAGE, 3)


def test_a_client_disconnect_mid_answer_is_reported_as_cancelled(monkeypatch, reader):
    llm = FakeLLM([[llm_chunk(content="The "), llm_chunk(content="answer."), llm_chunk(finish_reason="stop")]])
    sse = _sse_turn(llm)

    next(sse)  # the first token reached the client...
    sse.close()  # ...which then went away

    exported = _metrics(reader)
    [duration] = _points(exported["gen_ai.client.inference.duration"])
    assert duration.attributes["error.type"] == "cancelled"
    [requests] = _points(exported["sme_chatbot.chat.requests"])
    assert requests.attributes["sme_chatbot.outcome"] == "disconnected"
    [agent] = _points(exported["gen_ai.invoke_agent.duration"])
    assert agent.attributes["error.type"] == "cancelled"


def test_a_client_that_leaves_on_the_done_event_is_not_a_disconnect(monkeypatch, reader):
    # Gradio closes the stream as soon as it reads `done`, which can land before the
    # generator runs to its end.
    sse = _sse_turn(FakeLLM([[llm_chunk(content="The answer."), llm_chunk(finish_reason="stop")]]))

    for frame in sse:
        if frame.event == "done":
            break
    sse.close()

    exported = _metrics(reader)
    [requests] = _points(exported["sme_chatbot.chat.requests"])
    assert requests.attributes["sme_chatbot.outcome"] == "ok"
    [agent] = _points(exported["gen_ai.invoke_agent.duration"])
    assert "error.type" not in agent.attributes


def test_a_recorder_that_cannot_be_built_never_fails_the_chat(app_client, monkeypatch, caplog, stub_manuals_dispatch):
    from sme_chatbot.telemetry import recorder as recorder_mod

    def broken(**_kwargs):
        raise TypeError("instrument API mismatch")

    monkeypatch.setattr(config, "OTEL_METRICS_ENABLED", True)
    monkeypatch.setattr(recorder_mod, "OtelRecorder", broken)

    for _ in range(2):
        resp = _post(app_client, monkeypatch, _tool_then_answer())
        assert resp.status_code == 200
    # Logged once, then the chats go on without metrics.
    assert caplog.text.count("could not build the recorder") == 1
