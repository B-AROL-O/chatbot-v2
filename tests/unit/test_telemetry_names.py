"""``telemetry/names.py``: the one place metric names live (issue #22).

Pins the invariants later work relies on: fixed namespaces, unique names,
semconv units and bucket layouts, a closed attribute allowlist with nothing
identifying in it, and no OpenTelemetry import.
"""

from __future__ import annotations

import subprocess
import sys

from sme_chatbot.telemetry import names

_DURATION_METRICS = [m for m in names.ALL_METRICS if m.name.endswith(".duration")]


def test_every_metric_is_in_a_fixed_namespace():
    for metric in names.ALL_METRICS:
        assert metric.name.startswith(("gen_ai.", "sme_chatbot.")), metric.name


def test_metric_names_are_unique():
    all_names = [m.name for m in names.ALL_METRICS]
    assert len(all_names) == len(set(all_names))


def test_every_spec_is_listed_in_all_metrics():
    module_specs = {v.name for v in vars(names).values() if isinstance(v, names.MetricSpec)}
    assert module_specs == {m.name for m in names.ALL_METRICS}


def test_durations_are_histograms_in_seconds():
    assert _DURATION_METRICS
    for metric in _DURATION_METRICS:
        assert metric.instrument == "histogram", metric.name
        assert metric.unit == "s", metric.name


def test_histograms_have_increasing_buckets_and_counters_none():
    for metric in names.ALL_METRICS:
        if metric.instrument == "histogram":
            assert metric.buckets, metric.name
            assert list(metric.buckets) == sorted(set(metric.buckets)), metric.name
        else:
            assert metric.buckets is None, metric.name


def test_gen_ai_metrics_match_the_pinned_semconv():
    # Copied from semantic-conventions-genai v0.1.0; a version bump must revisit this table.
    assert names.SEMCONV_GENAI_VERSION == "0.1.0"
    expected = {
        "gen_ai.client.inference.duration": ("histogram", "s"),
        "gen_ai.client.inference.time_to_first_chunk": ("histogram", "s"),
        "gen_ai.client.inference.usage.input_tokens": ("counter", "{token}"),
        "gen_ai.client.inference.usage.output_tokens": ("counter", "{token}"),
        "gen_ai.client.inference.operation.input_tokens": ("histogram", "{token}"),
        "gen_ai.client.inference.operation.output_tokens": ("histogram", "{token}"),
        "gen_ai.execute_tool.duration": ("histogram", "s"),
        "gen_ai.invoke_agent.duration": ("histogram", "s"),
    }
    actual = {m.name: (m.instrument, m.unit) for m in names.ALL_METRICS if m.name.startswith("gen_ai.")}
    assert actual == expected


def test_allowlist_has_no_identifying_attribute():
    forbidden = ("user", "matricola", "message", "document", "sql", "query", "conversation", "prompt")
    for key in names.ALLOWED_ATTRIBUTES:
        assert not any(word in key for word in forbidden), key


def test_importing_names_loads_no_opentelemetry():
    code = (
        "import sys; import sme_chatbot.telemetry.names; "
        "print(sorted(m for m in sys.modules if m.startswith('opentelemetry')))"
    )
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True).stdout
    assert out.strip() == "[]"
