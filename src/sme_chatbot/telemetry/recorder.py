"""Where the chat loop and the API report what to measure (issue #22).

``NullRecorder`` is the default everywhere and imports nothing: with metrics off,
``core/chat.py`` and ``api/main.py`` call its no-op methods. ``OtelRecorder`` turns
the same calls into the instruments named in ``names.py``; it imports the
OpenTelemetry API only when constructed.

Labels are built here from fixed values and from what the callers pass, and
each is checked against its metric's allowlist in ``names.py``: never a user id,
matricola, message text, document id or SQL text. The one value the model
chooses, a tool name, is bounded by the chat loop before it arrives
(:data:`UNKNOWN_TOOL`).
"""

from __future__ import annotations

import functools
import logging
from urllib.parse import urlsplit

from sme_chatbot.telemetry import names

logger = logging.getLogger(__name__)

#: ``gen_ai.tool.name`` for a name the model made up (not one of the domain's tools):
#: the label stays bounded whatever the model asks for.
UNKNOWN_TOOL = "unknown"
#: ``error.type`` of an LLM call or turn cut short by the client going away.
ERROR_CANCELLED = "cancelled"
#: ``error.type`` of an LLM call stopped by the provider's content filter.
ERROR_CONTENT_FILTER = "content_filter"


def error_type_of(exc: BaseException) -> str:
    """Low-cardinality ``error.type`` for an exception: its class name (``APITimeoutError``...)."""
    return type(exc).__name__


class NullRecorder:
    """Measures nothing. The default when ``OTEL_METRICS_ENABLED`` is off."""

    def llm_call(
        self,
        *,
        duration_s: float,
        first_chunk_s: float | None,
        input_tokens: int | None = None,
        output_tokens: int | None = None,
        response_model: str | None = None,
        error_type: str | None = None,
    ) -> None:
        pass

    def tool_call(self, *, name: str, duration_s: float, error_type: str | None = None) -> None:
        pass

    def chat_request(
        self,
        *,
        domain: str,
        outcome: str,
        turn_s: float,
        setup_ms: int,
        timings: dict | None,
        error_type: str | None = None,
    ) -> None:
        pass

    def mcp_request(self, *, method: str, duration_s: float, error_type: str | None = None) -> None:
        pass


NULL_RECORDER = NullRecorder()


def provider_name(base_url: str) -> str:
    """``gen_ai.provider.name`` for ``LLM_BASE_URL``: the API flavour the backend speaks.

    Azure OpenAI hosts are recognised by name; anything else speaks the OpenAI API
    (Ollama and vLLM included), which is what the semconv value describes.
    """
    host = (urlsplit(base_url).hostname or "").lower()
    if host.endswith((".openai.azure.com", ".cognitiveservices.azure.com", ".services.ai.azure.com")):
        return names.PROVIDER_AZURE_OPENAI
    return names.PROVIDER_OPENAI


def _server_attributes(base_url: str) -> dict:
    parts = urlsplit(base_url)
    if not parts.hostname:
        return {}
    try:
        port = parts.port or (443 if parts.scheme == "https" else 80)
    except ValueError:  # a malformed port in LLM_BASE_URL must not break the chat
        return {names.SERVER_ADDRESS: parts.hostname}
    return {names.SERVER_ADDRESS: parts.hostname, names.SERVER_PORT: port}


def _never_raise(method):
    """A failure to record is logged (once per method) and swallowed: metrics never fail a chat."""
    failed = False

    @functools.wraps(method)
    def wrapper(*args, **kwargs):
        nonlocal failed
        try:
            method(*args, **kwargs)
        except Exception:  # broad on purpose: see docstring
            if not failed:
                failed = True
                logger.exception("Recording %s metrics failed; further failures are not logged", method.__name__)

    return wrapper


class OtelRecorder(NullRecorder):
    """Records to OpenTelemetry instruments, one per ``names.ALL_METRICS`` entry."""

    def __init__(self, *, model: str, base_url: str, meter_provider=None) -> None:
        from opentelemetry import metrics

        from sme_chatbot import config

        meter = (meter_provider or metrics.get_meter_provider()).get_meter("sme_chatbot", config.APP_VERSION)
        self._instruments = {}
        for spec in names.ALL_METRICS:
            if spec.instrument == "counter":
                instrument = meter.create_counter(spec.name, unit=spec.unit, description=spec.description)
            else:
                instrument = meter.create_histogram(
                    spec.name,
                    unit=spec.unit,
                    description=spec.description,
                    explicit_bucket_boundaries_advisory=list(spec.buckets or ()),
                )
            self._instruments[spec.name] = instrument

        self._model = model
        self._inference_attrs = {
            names.GEN_AI_OPERATION_NAME: names.OPERATION_CHAT,
            names.GEN_AI_PROVIDER_NAME: provider_name(base_url),
            names.GEN_AI_REQUEST_MODEL: model,
            **_server_attributes(base_url),
        }

    def _record(self, spec: names.MetricSpec, value: float, attributes: dict) -> None:
        unknown = set(attributes) - spec.attributes
        if unknown:  # a programming error: never ship a stray label (caught by _never_raise)
            raise ValueError(f"{spec.name}: attributes {sorted(unknown)} are not in its allowlist")
        instrument = self._instruments[spec.name]
        if spec.instrument == "counter":
            instrument.add(value, attributes)
        else:
            instrument.record(value, attributes)

    @_never_raise
    def llm_call(
        self,
        *,
        duration_s: float,
        first_chunk_s: float | None,
        input_tokens: int | None = None,
        output_tokens: int | None = None,
        response_model: str | None = None,
        error_type: str | None = None,
    ) -> None:
        attrs = dict(self._inference_attrs)
        if response_model:
            attrs[names.GEN_AI_RESPONSE_MODEL] = response_model
        with_error = {**attrs, names.ERROR_TYPE: error_type} if error_type else attrs

        self._record(names.GEN_AI_CLIENT_INFERENCE_DURATION, duration_s, with_error)
        # Streaming calls only, and only when a chunk arrived; never carries error.type.
        if first_chunk_s is not None:
            self._record(names.GEN_AI_CLIENT_INFERENCE_TIME_TO_FIRST_CHUNK, first_chunk_s, attrs)
        # One measurement per call, 0 when no usage came back (semconv v0.1.0).
        self._record(names.GEN_AI_CLIENT_INFERENCE_OPERATION_INPUT_TOKENS, input_tokens or 0, with_error)
        self._record(names.GEN_AI_CLIENT_INFERENCE_OPERATION_OUTPUT_TOKENS, output_tokens or 0, with_error)
        # Counters take strictly positive contributions only.
        usage_attrs = {**attrs, names.GEN_AI_TOKEN_MODALITY: names.TOKEN_MODALITY_TEXT}
        if input_tokens:
            self._record(names.GEN_AI_CLIENT_INFERENCE_USAGE_INPUT_TOKENS, input_tokens, usage_attrs)
        if output_tokens:
            self._record(names.GEN_AI_CLIENT_INFERENCE_USAGE_OUTPUT_TOKENS, output_tokens, usage_attrs)

    @_never_raise
    def tool_call(self, *, name: str, duration_s: float, error_type: str | None = None) -> None:
        attrs = {names.GEN_AI_TOOL_NAME: name, names.GEN_AI_TOOL_TYPE: names.TOOL_TYPE_FUNCTION}
        if error_type:
            attrs[names.ERROR_TYPE] = error_type
        self._record(names.GEN_AI_EXECUTE_TOOL_DURATION, duration_s, attrs)

    @_never_raise
    def chat_request(
        self,
        *,
        domain: str,
        outcome: str,
        turn_s: float,
        setup_ms: int,
        timings: dict | None,
        error_type: str | None = None,
    ) -> None:
        agent_attrs = {
            names.GEN_AI_OPERATION_NAME: names.OPERATION_INVOKE_AGENT,
            names.GEN_AI_AGENT_NAME: domain,
            names.GEN_AI_REQUEST_MODEL: self._model,
        }
        if error_type:
            agent_attrs[names.ERROR_TYPE] = error_type
        self._record(names.GEN_AI_INVOKE_AGENT_DURATION, turn_s, agent_attrs)

        self._record(names.SME_CHAT_REQUESTS, 1, {names.SME_DOMAIN: domain, names.SME_OUTCOME: outcome})
        stage = {names.SME_DOMAIN: domain}
        self._record(names.SME_CHAT_SETUP_DURATION, setup_ms / 1000, stage)
        # The rest exists only for a turn that finished (a DoneEvent carried its timings).
        timings = timings or {}
        for spec, key in (
            (names.SME_CHAT_TOTAL_DURATION, "total_ms"),
            (names.SME_CHAT_TTFT_DURATION, "ttft_ms"),
            (names.SME_CHAT_LLM_DURATION, "llm_ms"),
            (names.SME_CHAT_TOOL_DURATION, "tool_ms"),
            (names.SME_CHAT_TOOL_WALL_DURATION, "tool_wall_ms"),
        ):
            value = timings.get(key)
            if isinstance(value, int | float):
                self._record(spec, value / 1000, stage)

    @_never_raise
    def mcp_request(self, *, method: str, duration_s: float, error_type: str | None = None) -> None:
        method = method if method in names.MCP_METHODS else names.MCP_METHOD_OTHER
        outcome = names.OUTCOME_ERROR if error_type else names.OUTCOME_OK
        self._record(names.SME_MCP_REQUESTS, 1, {names.SME_MCP_METHOD: method, names.SME_OUTCOME: outcome})
        attrs = {names.SME_MCP_METHOD: method}
        if error_type:
            attrs[names.ERROR_TYPE] = error_type
        self._record(names.SME_MCP_REQUEST_DURATION, duration_s, attrs)
