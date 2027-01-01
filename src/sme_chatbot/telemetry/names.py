"""Every metric name, unit, bucket layout and attribute key the backend exports.

Pure data: no OpenTelemetry import, so this module is safe to import with
telemetry off.

Names are fixed, not configurable (issue #22). A deployment identifies itself
with ``OTEL_SERVICE_NAME`` / ``OTEL_RESOURCE_ATTRIBUTES``; renaming, if anyone
needs it, belongs in their collector. That keeps one set of dashboards working
for every deployment.

``gen_ai.*`` follows the GenAI semantic conventions at
:data:`SEMCONV_GENAI_VERSION`, copied by hand from that tag's
``docs/gen-ai/client-inference.md``, ``gen-ai-token-metrics.md``,
``execute-tool.md`` and ``gen-ai-metrics.md``. Every one of them is at status
*Development*, so expect renames: bump the version here and re-check each
entry against the new tag's docs, not the other way round. The
``opentelemetry-semantic-conventions`` package is deliberately not used: its
``gen_ai`` constants predate the move to the separate repository and already
disagree with it (``gen_ai.client.token.usage`` was replaced in v0.1.0).

``sme_chatbot.*`` are this project's own metrics.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

#: Release of https://github.com/open-telemetry/semantic-conventions-genai the
#: ``gen_ai.*`` names below were copied from.
SEMCONV_GENAI_VERSION = "0.1.0"

# --- Bucket boundaries -------------------------------------------------------

#: GenAI client durations (inference, time to first chunk, tool execution).
GEN_AI_DURATION_BUCKETS: tuple[float, ...] = (
    0.01, 0.02, 0.04, 0.08, 0.16, 0.32, 0.64, 1.28, 2.56, 5.12, 10.24, 20.48, 40.96, 81.92,
)  # fmt: skip
#: In-process agent invocation (``gen_ai.invoke_agent.duration``).
GEN_AI_INVOKE_AGENT_BUCKETS: tuple[float, ...] = (
    0.1, 0.2, 0.4, 0.8, 1.6, 3.2, 6.4, 12.8, 25.6, 51.2, 102.4, 204.8, 409.6,
    900, 1800, 3600, 7200, 14400, 43200, 86400,
)  # fmt: skip
#: Per-operation token histograms.
GEN_AI_TOKEN_BUCKETS: tuple[float, ...] = (
    1, 4, 16, 64, 256, 1024, 4096, 16384, 65536, 262144, 1048576, 4194304, 16777216, 67108864,
)  # fmt: skip
#: Project stage durations: the GenAI layout, extended for whole turns, which
#: can run several LLM rounds plus tools and pass 82 s.
CHAT_DURATION_BUCKETS: tuple[float, ...] = (*GEN_AI_DURATION_BUCKETS, 163.84, 327.68)

# --- Attribute keys -------------------------------------------------------------

GEN_AI_OPERATION_NAME = "gen_ai.operation.name"
GEN_AI_PROVIDER_NAME = "gen_ai.provider.name"
GEN_AI_REQUEST_MODEL = "gen_ai.request.model"
GEN_AI_RESPONSE_MODEL = "gen_ai.response.model"
GEN_AI_TOKEN_MODALITY = "gen_ai.token.modality"
GEN_AI_TOOL_NAME = "gen_ai.tool.name"
GEN_AI_TOOL_TYPE = "gen_ai.tool.type"
GEN_AI_AGENT_NAME = "gen_ai.agent.name"
ERROR_TYPE = "error.type"
SERVER_ADDRESS = "server.address"
SERVER_PORT = "server.port"

#: Chat domain key (``sample_cdo`` | ``sample_manuals`` | ``documents``).
SME_DOMAIN = "sme_chatbot.domain"
#: How a chat request ended: one of the ``OUTCOME_*`` values below.
SME_OUTCOME = "sme_chatbot.outcome"
#: MCP method of a request to ``/mcp`` (``tools/call``, ``resources/read``, ...): one of
#: ``MCP_METHODS``, else ``MCP_METHOD_OTHER``.
SME_MCP_METHOD = "sme_chatbot.mcp.method"

# --- Well-known attribute values ---------------------------------------------

OPERATION_CHAT = "chat"
OPERATION_INVOKE_AGENT = "invoke_agent"

#: ``gen_ai.provider.name`` values the backend may report. The semconv value
#: names the API flavour the client speaks, and may differ from whoever serves
#: it behind a proxy.
PROVIDER_OPENAI = "openai"
PROVIDER_AZURE_OPENAI = "azure.ai.openai"

#: The backend sends and receives text only. The semconv requires ``unknown``
#: when the modality can't be reliably determined; here it can.
TOKEN_MODALITY_TEXT = "text"

#: Our tools run in-process and call our own stores.
TOOL_TYPE_FUNCTION = "function"

#: Fallback ``error.type`` when nothing lower-cardinality applies.
ERROR_TYPE_OTHER = "_OTHER"

OUTCOME_OK = "ok"
OUTCOME_ROUND_LIMIT = "round_limit"
OUTCOME_ERROR = "error"
OUTCOME_DISCONNECTED = "disconnected"

#: The MCP methods the backend handles; anything else is reported as ``MCP_METHOD_OTHER``.
MCP_METHODS = frozenset(
    {
        "tools/list",
        "tools/call",
        "resources/list",
        "resources/templates/list",
        "resources/read",
        "prompts/list",
        "prompts/get",
    }
)
MCP_METHOD_OTHER = "_OTHER"

# --- Metrics -----------------------------------------------------------------------


@dataclass(frozen=True)
class MetricSpec:
    name: str
    instrument: Literal["counter", "histogram"]
    unit: str
    description: str
    #: Attribute keys a measurement may carry. Nothing else is ever attached:
    #: never a user id, matricola, message text, document id or SQL text.
    attributes: frozenset[str]
    #: Explicit bucket boundaries (histograms only).
    buckets: tuple[float, ...] | None = None


_INFERENCE_ATTRS = frozenset(
    {
        GEN_AI_OPERATION_NAME,
        GEN_AI_PROVIDER_NAME,
        GEN_AI_REQUEST_MODEL,
        GEN_AI_RESPONSE_MODEL,
        SERVER_ADDRESS,
        SERVER_PORT,
    }
)
_INFERENCE_ATTRS_WITH_ERROR = _INFERENCE_ATTRS | {ERROR_TYPE}
_TOKEN_USAGE_ATTRS = _INFERENCE_ATTRS | {GEN_AI_TOKEN_MODALITY}
_CHAT_STAGE_ATTRS = frozenset({SME_DOMAIN})

# GenAI semantic conventions -------------------------------------------------------

GEN_AI_CLIENT_INFERENCE_DURATION = MetricSpec(
    "gen_ai.client.inference.duration",
    "histogram",
    "s",
    "GenAI client inference operation duration.",
    _INFERENCE_ATTRS_WITH_ERROR,
    GEN_AI_DURATION_BUCKETS,
)
#: Streaming calls only; not recorded when no chunk arrived.
GEN_AI_CLIENT_INFERENCE_TIME_TO_FIRST_CHUNK = MetricSpec(
    "gen_ai.client.inference.time_to_first_chunk",
    "histogram",
    "s",
    "Time from the start of a logical inference operation to the first chunk in its streaming response.",
    _INFERENCE_ATTRS,
    GEN_AI_DURATION_BUCKETS,
)
#: Strictly positive contributions only: a call that reports no usage records nothing.
GEN_AI_CLIENT_INFERENCE_USAGE_INPUT_TOKENS = MetricSpec(
    "gen_ai.client.inference.usage.input_tokens",
    "counter",
    "{token}",
    "The number of input (prompt) tokens used, including cached tokens.",
    _TOKEN_USAGE_ATTRS,
)
GEN_AI_CLIENT_INFERENCE_USAGE_OUTPUT_TOKENS = MetricSpec(
    "gen_ai.client.inference.usage.output_tokens",
    "counter",
    "{token}",
    "The number of output (completion) tokens used, including reasoning tokens.",
    _TOKEN_USAGE_ATTRS,
)
#: One measurement per inference call, ``0`` when the response carried no usage.
GEN_AI_CLIENT_INFERENCE_OPERATION_INPUT_TOKENS = MetricSpec(
    "gen_ai.client.inference.operation.input_tokens",
    "histogram",
    "{token}",
    "The number of input (prompt) tokens used per inference operation.",
    _INFERENCE_ATTRS_WITH_ERROR,
    GEN_AI_TOKEN_BUCKETS,
)
GEN_AI_CLIENT_INFERENCE_OPERATION_OUTPUT_TOKENS = MetricSpec(
    "gen_ai.client.inference.operation.output_tokens",
    "histogram",
    "{token}",
    "The number of output (completion) tokens used per inference operation.",
    _INFERENCE_ATTRS_WITH_ERROR,
    GEN_AI_TOKEN_BUCKETS,
)
GEN_AI_EXECUTE_TOOL_DURATION = MetricSpec(
    "gen_ai.execute_tool.duration",
    "histogram",
    "s",
    "The duration of a single tool execution.",
    frozenset({GEN_AI_TOOL_NAME, GEN_AI_TOOL_TYPE, ERROR_TYPE}),
    GEN_AI_DURATION_BUCKETS,
)
#: One chat turn: ``gen_ai.agent.name`` is the domain key, which is low-cardinality
#: and names what the turn could do.
GEN_AI_INVOKE_AGENT_DURATION = MetricSpec(
    "gen_ai.invoke_agent.duration",
    "histogram",
    "s",
    (
        "The end-to-end duration of a single in-process agent, workflow, or framework entrypoint "
        "invocation, from the moment the invocation starts until it emits the last chunk of its "
        "final response or terminates with an error."
    ),
    frozenset({GEN_AI_OPERATION_NAME, GEN_AI_AGENT_NAME, GEN_AI_REQUEST_MODEL, ERROR_TYPE}),
    GEN_AI_INVOKE_AGENT_BUCKETS,
)

# Project metrics ---------------------------------------------------------------------

SME_CHAT_REQUESTS = MetricSpec(
    "sme_chatbot.chat.requests",
    "counter",
    "{request}",
    "Chat requests handled, by domain and outcome.",
    frozenset({SME_DOMAIN, SME_OUTCOME}),
)


SME_MCP_REQUESTS = MetricSpec(
    "sme_chatbot.mcp.requests",
    "counter",
    "{request}",
    "MCP requests handled at /mcp, by method and outcome (ok, error).",
    frozenset({SME_MCP_METHOD, SME_OUTCOME}),
)
SME_MCP_REQUEST_DURATION = MetricSpec(
    "sme_chatbot.mcp.request.duration",
    "histogram",
    "s",
    "Time to handle one MCP request at /mcp, by method; a tools/call includes the tool run.",
    frozenset({SME_MCP_METHOD, ERROR_TYPE}),
    GEN_AI_DURATION_BUCKETS,
)


def _stage(stage: str, description: str) -> MetricSpec:
    return MetricSpec(
        f"sme_chatbot.chat.{stage}.duration", "histogram", "s", description, _CHAT_STAGE_ATTRS, CHAT_DURATION_BUCKETS
    )


# One histogram per stage rather than one with a stage label: the stages overlap
# (tool_wall is inside total), so summing across them would mean nothing.
SME_CHAT_SETUP_DURATION = _stage("setup", "Setup before the first LLM call (identity binding, serial resolution).")
SME_CHAT_TOTAL_DURATION = _stage("total", "Whole chat turn, from the first LLM call to the final event.")
SME_CHAT_TTFT_DURATION = _stage("ttft", "Time to the first visible (think-stripped) token of the turn.")
SME_CHAT_LLM_DURATION = _stage("llm", "Sum of the turn's LLM call durations.")
SME_CHAT_TOOL_DURATION = _stage("tool", "Sum of the turn's tool call durations, overlapping calls counted in full.")
SME_CHAT_TOOL_WALL_DURATION = _stage("tool_wall", "Wall time the turn spent waiting for tools.")

#: Every metric the backend exports, in one place for setup and tests.
ALL_METRICS: tuple[MetricSpec, ...] = (
    GEN_AI_CLIENT_INFERENCE_DURATION,
    GEN_AI_CLIENT_INFERENCE_TIME_TO_FIRST_CHUNK,
    GEN_AI_CLIENT_INFERENCE_USAGE_INPUT_TOKENS,
    GEN_AI_CLIENT_INFERENCE_USAGE_OUTPUT_TOKENS,
    GEN_AI_CLIENT_INFERENCE_OPERATION_INPUT_TOKENS,
    GEN_AI_CLIENT_INFERENCE_OPERATION_OUTPUT_TOKENS,
    GEN_AI_EXECUTE_TOOL_DURATION,
    GEN_AI_INVOKE_AGENT_DURATION,
    SME_CHAT_REQUESTS,
    SME_CHAT_SETUP_DURATION,
    SME_CHAT_TOTAL_DURATION,
    SME_CHAT_TTFT_DURATION,
    SME_CHAT_LLM_DURATION,
    SME_CHAT_TOOL_DURATION,
    SME_CHAT_TOOL_WALL_DURATION,
    SME_MCP_REQUESTS,
    SME_MCP_REQUEST_DURATION,
)

#: Union of every attribute key any metric may carry: the label allowlist.
ALLOWED_ATTRIBUTES: frozenset[str] = frozenset().union(*(m.attributes for m in ALL_METRICS))
