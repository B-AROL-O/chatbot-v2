"""Metrics on (issue #22 WP3): a fake-LLM chat through the real endpoint and the real
``stream_chat``, read back from an in-memory metric reader.

Checks the exported names, units, labels and values, and that no label carries
anything identifying.
"""

from __future__ import annotations

from dataclasses import replace
from types import SimpleNamespace

import pytest
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.metrics.export import InMemoryMetricReader

import sme_chatbot.api.main as main_mod
from sme_chatbot import config
from sme_chatbot.telemetry import names
from sme_chatbot.telemetry.recorder import OtelRecorder

SECRET_MESSAGE = "where is the manual for matricola 987654?"
USER_ID = "alice@example.com"


def _chunk(content=None, tool_calls=None, finish_reason=None):
    delta = SimpleNamespace(content=content, tool_calls=tool_calls)
    return SimpleNamespace(choices=[SimpleNamespace(delta=delta, finish_reason=finish_reason)], usage=None, model=None)


def _usage(prompt_tokens, completion_tokens):
    usage = SimpleNamespace(prompt_tokens=prompt_tokens, completion_tokens=completion_tokens)
    return SimpleNamespace(choices=[], usage=usage, model="served-model-0613")


def _tool_call(name, arguments='{"query": "x"}'):
    function = SimpleNamespace(name=name, arguments=arguments)
    return [SimpleNamespace(index=0, id="call_1", function=function)]


class FakeLLM:
    def __init__(self, rounds):
        self._rounds = list(rounds)
        self.chat = SimpleNamespace(completions=SimpleNamespace(create=self._create))

    def _create(self, **_kwargs):
        rounds = self._rounds.pop(0)
        if isinstance(rounds, Exception):
            raise rounds
        return iter(rounds)


class LLMUnreachable(Exception):
    pass


def _tool_then_answer(tool_name="search_manuals"):
    return [
        [_chunk(tool_calls=_tool_call(tool_name)), _chunk(finish_reason="tool_calls"), _usage(100, 10)],
        [_chunk(content="The answer."), _chunk(finish_reason="stop"), _usage(200, 20)],
    ]


@pytest.fixture()
def reader(monkeypatch):
    reader = InMemoryMetricReader()
    provider = MeterProvider(metric_readers=[reader])
    monkeypatch.setattr(config, "OTEL_METRICS_ENABLED", True)
    monkeypatch.setattr(
        main_mod, "_recorder", OtelRecorder(model="test-model", base_url=config.LLM_BASE_URL, meter_provider=provider)
    )
    # The manuals tools without Chroma: every call answers at once.
    domain = main_mod.DOMAINS["sample_manuals"]
    monkeypatch.setitem(main_mod.DOMAINS, "sample_manuals", replace(domain, dispatch=lambda name, args: "{}"))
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
    specs = {spec.name: spec for spec in names.ALL_METRICS}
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
    assert agent.attributes["error.type"] == "_OTHER"
    # A turn that failed has no timings: only setup is recorded among the stages.
    assert "sme_chatbot.chat.setup.duration" in exported
    assert "sme_chatbot.chat.total.duration" not in exported


def test_a_turn_that_hit_the_round_limit_is_counted_as_such(app_client, monkeypatch, reader):
    tool_round = [_chunk(tool_calls=_tool_call("search_manuals")), _chunk(finish_reason="tool_calls")]
    rounds = [tool_round] * 6 + [[_chunk(content="Forced."), _chunk(finish_reason="stop")]]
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


def test_a_client_disconnect_mid_answer_is_reported_as_cancelled(monkeypatch, reader):
    from sme_chatbot.core.chat import stream_chat
    from sme_chatbot.core.events import RequestIdentity

    llm = FakeLLM([[_chunk(content="The "), _chunk(content="answer."), _chunk(finish_reason="stop")]])
    events = stream_chat(
        llm,
        model="test-model",
        domain=main_mod.DOMAINS["sample_manuals"],
        message=SECRET_MESSAGE,
        history=[],
        identity=RequestIdentity(user_id=USER_ID),
        recorder=main_mod._recorder,
    )
    sse = main_mod._stream_events(events, "sample_manuals", RequestIdentity(user_id=USER_ID), SECRET_MESSAGE, 3)

    next(sse)  # the first token reached the client...
    sse.close()  # ...which then went away

    exported = _metrics(reader)
    [duration] = _points(exported["gen_ai.client.inference.duration"])
    assert duration.attributes["error.type"] == "cancelled"
    [requests] = _points(exported["sme_chatbot.chat.requests"])
    assert requests.attributes["sme_chatbot.outcome"] == "disconnected"
    [agent] = _points(exported["gen_ai.invoke_agent.duration"])
    assert agent.attributes["error.type"] == "cancelled"
