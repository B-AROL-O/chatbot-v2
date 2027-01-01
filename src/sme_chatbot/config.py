"""Env-driven settings — single source of truth for the new backend stack.

Loads every variable listed in the plan's shared-contracts table
(``docs/specs/2026-07-02-backend-split-and-docsvc-ingestion-plan.md`` §4.5)
via plain ``os.environ`` (mirroring existing scripts) plus ``python-dotenv``
so a local ``.env`` is picked up the same way it is for the root scripts.

Kept deliberately dependency-light: module-level constants, no pydantic.
Values are read once at import time; call sites should import the module
(``from sme_chatbot import config``) rather than the individual constants
so monkeypatching ``os.environ`` in tests before import still works via
``importlib.reload`` if ever needed.
"""

from __future__ import annotations

import os
import re

from dotenv import load_dotenv

from sme_chatbot.index_params import EMBEDDING_MODEL

# Load .env (if present) before reading any variable below. Safe to call
# repeatedly / when no .env file exists (no-op).
load_dotenv()


def _get_bool(name: str, default: str) -> bool:
    return os.environ.get(name, default).strip().lower() in ("1", "true", "yes", "on")


def _get_optional(name: str, cast):
    """An optional numeric env var: unset or blank -> ``None``, junk -> a startup error.

    ``0`` is a real value (temperature 0), so callers must test ``is not None``,
    never truthiness.
    """
    raw = os.environ.get(name, "").strip()
    if not raw:
        return None
    try:
        return cast(raw)
    except ValueError as exc:
        raise ValueError(f"{name}={raw!r} is not a valid {cast.__name__}") from exc


def _get_positive_int(name: str, default: int) -> int:
    """An integer >= 1; unset or blank -> ``default``, junk or < 1 -> a startup error."""
    value = _get_optional(name, int)
    if value is None:
        return default
    if value < 1:
        raise ValueError(f"{name}={value!r} must be at least 1")
    return value


def _get_choice(name: str, choices: tuple[str, ...]) -> str:
    """One of ``choices`` (case-insensitive); unset or blank -> the first, junk -> a startup error."""
    raw = os.environ.get(name, "").strip().lower() or choices[0]
    if raw not in choices:
        raise ValueError(f"{name}={raw!r} must be one of {', '.join(choices)}")
    return raw


# --- LLM / backend -----------------------------------------------------

LLM_BASE_URL = os.environ.get("LLM_BASE_URL", "")
LLM_API_TOKEN = os.environ.get("LLM_API_TOKEN", "")
# Default: gpt-6-luna, the v0.10.0 default (was gpt-6-sol).
LLM_MODEL = os.environ.get("LLM_MODEL", "gpt-6-luna")
# Sampling. Unset (the default) sends nothing, so the server's own defaults apply
# (for qwen3.6 on Ollama: temperature 1, no seed, i.e. different answers on every
# run). Set both for reproducible eval runs.
LLM_TEMPERATURE = _get_optional("LLM_TEMPERATURE", float)
LLM_SEED = _get_optional("LLM_SEED", int)
# Upper bound on the tokens of ONE LLM call (reasoning included for thinking models).
# Unset sends nothing. A thinking model with no bound can generate for many minutes
# without ever answering (observed at temperature 0); a call cut off by this limit
# ends with finish "length" in usage.timings instead.
LLM_MAX_TOKENS = _get_optional("LLM_MAX_TOKENS", int)
# Reasoning control, passed through as the OpenAI `reasoning_effort` parameter. Unset sends
# nothing (the model reasons as usual). On Ollama (qwen3.8:27b, 0.40.4) only "none" has an
# effect: it turns reasoning off ("low"/"high" behave like the default, and `think: false`
# in the /v1 body is ignored). Azure gpt-5 takes "minimal", "low", "medium" or "high".
LLM_REASONING_EFFORT = _get_optional("LLM_REASONING_EFFORT", str)
# Reasoning control for the ONE retry made when a call ends on max_tokens before producing
# any visible text (reasoning can use the whole budget). Unset retries with the settings
# above, which for a thinking model will probably reason at length again; "none" on Ollama
# makes the retry answer directly.
LLM_RETRY_REASONING_EFFORT = _get_optional("LLM_RETRY_REASONING_EFFORT", str)
# Which OpenAI API the chat loop calls: "chat_completions" (the default,
# /v1/chat/completions, what Ollama and other OpenAI-compatible servers implement) or
# "responses" (/v1/responses). Azure has refused function tools together with
# reasoning_effort on /v1/chat/completions for gpt-6 models; "responses" keeps both.
# On "responses" LLM_SEED is not sent: that API has no seed.
LLM_API = _get_choice("LLM_API", ("chat_completions", "responses"))
# Search on the user's question before the first LLM call (documents domain, only when a
# matricola is in scope), so the model can answer in its first call instead of spending one
# to ask for the search: each LLM call costs about 3 s of TTFT. Off by default.
CHAT_PRE_SEARCH = _get_bool("CHAT_PRE_SEARCH", "false")
# Results the pre-search returns. Unset = the search tool's own default (8). Fewer results make
# the first LLM call's prompt shorter (it spends seconds reading them) at some cost in recall.
CHAT_PRE_SEARCH_RESULTS = _get_optional("CHAT_PRE_SEARCH_RESULTS", int)
# Tool calls of one LLM round that run at the same time (issue #4). A round then takes as long
# as its slowest call instead of the sum of all of them. 1 runs them one after another, exactly
# as before this setting existed: the rollback switch.
# DEFAULT_TOOL_CONCURRENCY is also stream_chat's own default.
DEFAULT_TOOL_CONCURRENCY = 4
CHAT_TOOL_CONCURRENCY = _get_positive_int("CHAT_TOOL_CONCURRENCY", DEFAULT_TOOL_CONCURRENCY)

# Address `sme-chatbot-api` listens on. Loopback by default, because AUTH_MODE defaults to dev,
# which answers anyone. In a container it must be 0.0.0.0 to be reachable from outside it: the
# Dockerfile sets that, and what is published is decided there (compose ports, Service).
API_HOST = os.environ.get("API_HOST", "").strip() or "127.0.0.1"

# --- Auth ----------------------------------------------------------------

# "dev" or "jwt", any case (normalised here, validated by ``check_auth_settings``). The check
# runs when the API starts, not at import, so the ingestion and eval CLIs sharing a ``.env``
# are not stopped by a setting only the API uses. Anything but "dev" is treated as jwt by
# ``get_identity``, so a typo can never fall back to dev mode, which trusts the caller's X-User-Id.
AUTH_MODE = os.environ.get("AUTH_MODE", "dev").strip().lower() or "dev"
JWT_TENANT_ID = os.environ.get("JWT_TENANT_ID", "").strip()
# One or more accepted audiences, comma-separated: a v1.0 token's ``aud`` is the resource the
# caller asked for, either the API's client-id GUID or its App ID URI.
JWT_AUDIENCE = os.environ.get("JWT_AUDIENCE", "").strip()
# A chat request without a `scope` sees no documents (documents domain) when true. Off by
# default, so clients that send no scope (the Gradio frontend, the eval runner) keep
# searching the whole library; turn it on where a trusted client always sends one. When true,
# the sample domains, which ignore the scope, are served only if ENABLED_DOMAINS names them.
REQUIRE_SCOPE = _get_bool("REQUIRE_SCOPE", "false")
# An app role the token's ``roles`` claim must contain (jwt mode); empty = no role check. Without
# it, any app or user of the tenant that obtains a token for the audience is accepted, unless the
# enterprise app has "Assignment required" in Entra. Set it to the role granted to the one client
# that may call the API.
JWT_REQUIRED_ROLE = os.environ.get("JWT_REQUIRED_ROLE", "").strip()
# YAML file mapping the token's app roles to the documents each may read (jwt mode; ADR-0009).
# Empty = every valid token sees the whole library, with a warning at startup. A role the file
# does not name grants nothing; a file that doesn't parse stops the backend.
ACCESS_MAP_FILE = os.environ.get("ACCESS_MAP_FILE", "").strip()

_GUID_RE = re.compile(r"^[0-9a-fA-F]{8}-(?:[0-9a-fA-F]{4}-){3}[0-9a-fA-F]{12}$")
_PLACEHOLDERS = {"", "changeme"}


def parse_audiences(raw: str) -> tuple[str, ...]:
    """The audiences in a comma-separated ``JWT_AUDIENCE`` value, blanks dropped."""
    return tuple(a.strip() for a in raw.split(",") if a.strip())


def check_auth_settings(auth_mode: str, tenant_id: str, audience: str, required_role: str = "") -> None:
    """Refuse to start the API on an unknown ``AUTH_MODE``, or in jwt mode without
    a real tenant id and audience, or with a placeholder ``JWT_REQUIRED_ROLE``.

    The tenant must be the directory's GUID: tokens name their issuer by it, so a
    domain name would make every token fail the issuer check.
    """
    if auth_mode not in ("dev", "jwt"):
        raise ValueError(f"AUTH_MODE={auth_mode!r} is not one of 'dev', 'jwt'")
    if auth_mode != "jwt":
        return
    audiences = parse_audiences(audience)
    if not audiences or any(a.lower() in _PLACEHOLDERS for a in audiences):
        raise ValueError(
            "AUTH_MODE=jwt needs JWT_AUDIENCE (the API's application id and/or id URI, comma-separated)"
        )
    if tenant_id.lower() in _PLACEHOLDERS or not _GUID_RE.match(tenant_id):
        raise ValueError(f"AUTH_MODE=jwt needs JWT_TENANT_ID as the Entra tenant's GUID, got {tenant_id!r}")
    if required_role and required_role.lower() in _PLACEHOLDERS:
        raise ValueError(f"JWT_REQUIRED_ROLE={required_role!r} is a placeholder: set the app role's value, or leave it empty")


# --- Embedding model -------------------------------------------------------

# Directory of the embedding model's files, written by sme-fetch-model.
EMBEDDING_MODEL_DIR = os.environ.get("EMBEDDING_MODEL_DIR", "").strip() or f"data/models/{EMBEDDING_MODEL}"

# --- ChromaDB collections --------------------------------------------------

CHROMA_CDO_DIR = os.environ.get("CHROMA_CDO_DIR", "data/chroma_cdo_db")
CHROMA_MANUALS_DIR = os.environ.get("CHROMA_MANUALS_DIR", "data/chroma_manuals_db")
CHROMA_DOCSVC_DIR = os.environ.get("CHROMA_DOCSVC_DIR", "data/chroma_docsvc_db")

# Collection names inside those stores. Ingestion writes and the tools read the
# same name; scripts/rename_chroma_collection.py moves an existing store over.
CHROMA_CDO_COLLECTION = os.environ.get("CHROMA_CDO_COLLECTION", "cdo_docs")
CHROMA_MANUALS_COLLECTION = os.environ.get("CHROMA_MANUALS_COLLECTION", "manuals")
CHROMA_DOCSVC_COLLECTION = os.environ.get("CHROMA_DOCSVC_COLLECTION", "docsvc")

# --- Documents domain identity ----------------------------------------------

# The documents domain is served under this key (the `domain` of POST /chat/message and
# the eval runner's default), so a deployment over another kind of document can name it
# for its content, e.g. "tsr". The built-in domain is the one registered as "documents".
DOCUMENTS_DOMAIN_KEY = os.environ.get("DOCUMENTS_DOMAIN_KEY", "").strip() or "documents"
# Title shown for it. Empty = "Document Library Assistant".
DOCUMENTS_DOMAIN_TITLE = os.environ.get("DOCUMENTS_DOMAIN_TITLE", "").strip()
# UTF-8 text file whose content replaces the built-in system prompt of the documents
# domain. The backend still appends the machine-in-scope paragraph to it on every
# request. Empty = the built-in prompt. A missing file stops the backend at startup.
DOCUMENTS_SYSTEM_PROMPT_FILE = os.environ.get("DOCUMENTS_SYSTEM_PROMPT_FILE", "").strip()

# Comma-separated domain keys the backend serves, e.g. "documents". Empty = every registered
# domain (the sample ones included), or only the documents domain with REQUIRE_SCOPE. Any
# other domain is absent: /health does not list it and POST /chat/message answers 422. A key
# that names no domain stops startup.
ENABLED_DOMAINS = os.environ.get("ENABLED_DOMAINS", "").strip()

# --- MCP endpoint (api/mcp_server.py, ADR 0008) -----------------------------

# Serve the exposed domains' tools to MCP clients over streamable HTTP at /mcp, with
# the same AUTH_MODE as /chat/message. Off by default. Without ACCESS_MAP_FILE in jwt
# mode, every authenticated caller (every caller in dev mode) sees the whole library.
MCP_ENABLED = _get_bool("MCP_ENABLED", "false")
# Comma-separated domain keys MCP exposes, among those ENABLED_DOMAINS keeps. Empty = all
# of them. A key that names no enabled domain stops startup.
MCP_ENABLED_DOMAINS = os.environ.get("MCP_ENABLED_DOMAINS", "").strip()
# Public URL of the MCP endpoint as clients reach it, e.g. https://chatbot.example.com/mcp.
# Required with AUTH_MODE=jwt: it is the resource of the OAuth Protected Resource Metadata
# (RFC 9728) served at /.well-known/oauth-protected-resource/<path>.
MCP_RESOURCE_URL = os.environ.get("MCP_RESOURCE_URL", "").strip()
# Comma-separated OAuth scopes advertised to MCP clients (jwt mode), which request them when
# they sign in, e.g. api://<api-app-id>/access_as_user. Tokens are not checked against them:
# the audience, tenant and JWT_REQUIRED_ROLE checks of /chat/message apply.
MCP_OAUTH_SCOPES = os.environ.get("MCP_OAUTH_SCOPES", "").strip()
# Comma-separated Host header values the MCP endpoint accepts (DNS-rebinding protection);
# "host:*" matches any port. localhost, 127.0.0.1 and [::1] on any port are always allowed.
# Behind an ingress, add its public host name, e.g. chatbot.example.com.
MCP_ALLOWED_HOSTS = os.environ.get("MCP_ALLOWED_HOSTS", "").strip()


def check_mcp_settings(enabled: bool, auth_mode: str, resource_url: str) -> None:
    """Refuse to start with MCP on in jwt mode but no public resource URL to advertise."""
    if not enabled or auth_mode == "dev":
        return
    if not resource_url.startswith(("https://", "http://")):
        raise ValueError(
            "MCP_ENABLED with AUTH_MODE=jwt needs MCP_RESOURCE_URL, the public URL of the MCP "
            f"endpoint (e.g. https://chatbot.example.com/mcp), got {resource_url!r}"
        )


# --- Retrieval (documents domain) -------------------------------------------

# "hybrid" (dense + BM25 fused, the default) or "dense" (the pre-0.8 behaviour).
# Hybrid silently degrades to dense when the lexical index file is absent.
RETRIEVAL_MODE = os.environ.get("RETRIEVAL_MODE", "hybrid").strip().lower()
# SQLite FTS5 side index; build with `sme-ingest-docsvc --build-lexical-index`.
LEXICAL_INDEX_PATH = os.environ.get("LEXICAL_INDEX_PATH", "").strip() or os.path.join(
    CHROMA_DOCSVC_DIR, "lexical_fts.sqlite3"
)

# Cross-encoder that reranks the search candidates, in ONNX format: a Hugging Face model id
# or a local directory, e.g. "onnx-community/bge-reranker-v2-m3-ONNX". Empty (the default) =
# no reranking.
# Its order is blended with the retrievers' order, it does not replace it. It scores up to
# 40 candidates per search, which takes seconds on a CPU.
RERANKER_MODEL = os.environ.get("RERANKER_MODEL", "").strip()

# Load the retrieval stores at API startup instead of on the first request,
# in a background thread: "off" (the default), "on" (load the
# model, open the collections, run one query of each kind) or "full" ("on",
# then read the documents store's files once into the OS page cache, about
# 9 GB; only useful with the RAM to keep them there).
RETRIEVAL_WARMUP = _get_choice("RETRIEVAL_WARMUP", ("off", "on", "full"))

# --- Gradio frontend -------------------------------------------------------

CHATBOT_API_URL = os.environ.get("CHATBOT_API_URL", "http://localhost:8000")

# --- DocumentService (ingestion) -------------------------------------------

DOCSVC_BASE_URL = os.environ.get("DOCSVC_BASE_URL", "")
DOCSVC_TENANT_ID = os.environ.get("DOCSVC_TENANT_ID", "")
DOCSVC_AUTHORITY = os.environ.get("DOCSVC_AUTHORITY", "").strip() or (
    f"https://login.microsoftonline.com/{DOCSVC_TENANT_ID}" if DOCSVC_TENANT_ID else ""
)
DOCSVC_AUDIENCE = os.environ.get("DOCSVC_AUDIENCE", "")
DOCSVC_SCOPE = os.environ.get("DOCSVC_SCOPE", "").strip() or (
    f"{DOCSVC_AUDIENCE}/.default" if DOCSVC_AUDIENCE else ""
)
DOCSVC_READ_CLIENT_ID = os.environ.get("DOCSVC_READ_CLIENT_ID", "")
DOCSVC_READ_CLIENT_SECRET = os.environ.get("DOCSVC_READ_CLIENT_SECRET", "")
DOCSVC_VERIFY_SSL = _get_bool("DOCSVC_VERIFY_SSL", "true")
DOCSVC_USER_ID = os.environ.get("DOCSVC_USER_ID", "")

# --- S3-compatible object store (ingestion, issue #49) ----------------------

# Second source of the documents domain: `sme-ingest-s3` indexes the PDF/DOCX/DOC
# objects of one bucket (Cubbit DS3, MinIO, AWS S3, ...) into the same collection
# as DocumentService. See docs/procedures/s3-ingestion.md.
S3_ENDPOINT_URL = os.environ.get("S3_ENDPOINT_URL", "").strip()
S3_REGION = os.environ.get("S3_REGION", "").strip() or "us-east-1"
S3_BUCKET = os.environ.get("S3_BUCKET", "").strip()
# Only keys starting with this are listed; filenames are stored relative to it.
S3_PREFIX = os.environ.get("S3_PREFIX", "").strip()
S3_ACCESS_KEY_ID = os.environ.get("S3_ACCESS_KEY_ID", "").strip()
S3_SECRET_ACCESS_KEY = os.environ.get("S3_SECRET_ACCESS_KEY", "").strip()
# "auto" (the default), "path" (most self-hosted stores, e.g. MinIO) or "virtual".
S3_ADDRESSING_STYLE = _get_choice("S3_ADDRESSING_STYLE", ("auto", "path", "virtual"))
S3_VERIFY_SSL = _get_bool("S3_VERIFY_SSL", "true")
# CA bundle file for a private endpoint; takes precedence over S3_VERIFY_SSL.
S3_CA_BUNDLE = os.environ.get("S3_CA_BUNDLE", "").strip()
# Where an object's business keys come from when its user metadata
# (x-amz-meta-serial, ...) lacks them: placeholders matched against the key
# relative to S3_PREFIX; an object whose metadata disagrees with it is
# skipped. Empty = user metadata only.
S3_KEY_PATTERN = os.environ.get("S3_KEY_PATTERN", "{category}/{serial}/{filename}").strip()
# Stored as the chunks' `source` (shown as the citation's repository); --prune
# only ever deletes chunks carrying it.
S3_SOURCE_LABEL = os.environ.get("S3_SOURCE_LABEL", "").strip() or "S3"
# Larger objects are skipped.
S3_MAX_OBJECT_MB = _get_positive_int("S3_MAX_OBJECT_MB", 200)

# --- Langfuse (LLM observability) ------------------------------------------

LANGFUSE_ENABLED = _get_bool("LANGFUSE_ENABLED", "false")
LANGFUSE_BASE_URL = os.environ.get("LANGFUSE_BASE_URL", "")
LANGFUSE_PUBLIC_KEY = os.environ.get("LANGFUSE_PUBLIC_KEY", "")
LANGFUSE_SECRET_KEY = os.environ.get("LANGFUSE_SECRET_KEY", "")

# --- Eval (sme-chatbot-eval and friends) ------------------------------------

# The golden sets and run records are deployment data, kept in a separate
# private eval-data repo. The defaults expect it cloned at
# data/eval/ (gitignored, like the rest of data/); relative paths are
# taken from the current directory, as the CLIs' own path flags are.
EVAL_DATASETS_DIR = os.environ.get("EVAL_DATASETS_DIR", "").strip() or "data/eval/datasets"
EVAL_RESULTS_DIR = os.environ.get("EVAL_RESULTS_DIR", "").strip() or "data/eval/results"

# --- Logging ----------------------------------------------------------------

LOG_LEVEL = os.environ.get("LOG_LEVEL", "INFO")

# --- OpenTelemetry export (API only; issue #22) -----------------------------

# Both off by default. Off, no OpenTelemetry SDK module is imported by our code.
OTEL_METRICS_ENABLED = _get_bool("OTEL_METRICS_ENABLED", "false")
OTEL_LOGS_ENABLED = _get_bool("OTEL_LOGS_ENABLED", "false")
# Read here only to pick the exporter class: grpc or http/protobuf (the spec's
# default), overall or per signal. http/json is a valid OTel value but the Python
# SDK has no exporter for it, so for an enabled signal it fails at startup instead
# of silently. For a signal that is off it is ignored: another OTel-instrumented
# tool on the host may set it, and it must not stop this one.
# Everything else (endpoint, headers, TLS, timeout, export interval, service name,
# resource attributes) is read by the SDK itself from the standard OTEL_* variables,
# which load_dotenv() above has already put in os.environ.
OTLP_PROTOCOLS = ("http/protobuf", "grpc")


def _otlp_protocol(signal: str, enabled: bool) -> str:
    """``OTEL_EXPORTER_OTLP_<signal>_PROTOCOL``, else ``OTEL_EXPORTER_OTLP_PROTOCOL``, else
    http/protobuf; checked against ``OTLP_PROTOCOLS`` only when the signal is enabled."""
    name = f"OTEL_EXPORTER_OTLP_{signal}_PROTOCOL"
    raw = (
        os.environ.get(name, "").strip() or os.environ.get("OTEL_EXPORTER_OTLP_PROTOCOL", "").strip()
    ).lower() or OTLP_PROTOCOLS[0]
    if enabled and raw not in OTLP_PROTOCOLS:
        raise ValueError(f"{name} (or OTEL_EXPORTER_OTLP_PROTOCOL)={raw!r} must be one of {', '.join(OTLP_PROTOCOLS)}")
    return raw


OTEL_EXPORTER_OTLP_METRICS_PROTOCOL = _otlp_protocol("METRICS", OTEL_METRICS_ENABLED)
OTEL_EXPORTER_OTLP_LOGS_PROTOCOL = _otlp_protocol("LOGS", OTEL_LOGS_ENABLED)
# service.name when neither OTEL_SERVICE_NAME nor OTEL_RESOURCE_ATTRIBUTES sets one.
OTEL_DEFAULT_SERVICE_NAME = "sme-chatbot-api"

# --- Deployment --------------------------------------------------------------

# Baked in at image build time by the release workflow (--build-arg, from the
# release tag) — see Dockerfile and .github/workflows/release-chatbot.yml.
# Not meant to be set by hand; local/dev runs fall back to "dev".
APP_VERSION = os.environ.get("APP_VERSION", "dev")
