"""FastAPI app factory: ``GET /health``, ``GET /config``, ``POST /chat/message``
(plan §5 WP3; ``/config`` added later).

The OpenAI client is a lazily-initialized module-level singleton — it is
never constructed at import time (the legacy ``chatbot_core.py`` raised at
import without ``LLM_BASE_URL``; this module must import cleanly regardless).
"""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import AsyncIterator
from contextlib import AsyncExitStack, asynccontextmanager
from dataclasses import replace

from fastapi import Depends, FastAPI, HTTPException
from openai import OpenAI
from sse_starlette.sse import EventSourceResponse

from sme_chatbot import config
from sme_chatbot.api import auth
from sme_chatbot.api.auth import get_identity
from sme_chatbot.api.schemas import MAX_BODY_BYTES, ChatRequest, ChatResponse, ChatScope
from sme_chatbot.api.schemas import Citation as CitationSchema
from sme_chatbot.api.streaming import error_sse, event_to_sse
from sme_chatbot.core.chat import stream_chat
from sme_chatbot.core.domains import (
    DOMAINS,
    RESTRICTED_DOMAIN_MESSAGE,
    apply_enabled_domains,
    documents_domain_for,
    honours_identity,
)
from sme_chatbot.core.events import (
    DoneEvent,
    ErrorEvent,
    RequestIdentity,
    internal_error_message,
    new_error_ref,
)
from sme_chatbot.telemetry import names as metric_names
from sme_chatbot.telemetry.recorder import ERROR_CANCELLED, NULL_RECORDER, NullRecorder, error_type_of
from sme_chatbot.tools import docsvc_rag
from sme_chatbot.tools.warmup import warm_up

logger = logging.getLogger(__name__)

_client: OpenAI | None = None
_recorder: NullRecorder | None = None
_recorder_lock = threading.Lock()

# Process start time, for /health's uptime_seconds. Module-level so it
# reflects when the worker process came up, not when create_app() last ran
# (tests call create_app() repeatedly and must not each reset the clock).
_START_TIME = time.monotonic()


def _get_client() -> OpenAI:
    """Lazily build (and cache) the module-level OpenAI client singleton.

    When ``LANGFUSE_ENABLED``, swaps in Langfuse's drop-in OpenAI wrapper so
    every ``chat.completions.create`` and ``responses.create`` call is auto-traced (prompt, completion,
    tokens, latency, cost) with no changes to ``core/chat.py``. The import is
    deferred inside the branch so the module still imports cleanly with
    ``LANGFUSE_ENABLED`` unset and zero Langfuse config set.
    """
    global _client
    if _client is None:
        if config.LANGFUSE_ENABLED:
            from langfuse.openai import OpenAI as LangfuseOpenAI

            _client = LangfuseOpenAI(
                base_url=config.LLM_BASE_URL, api_key=config.LLM_API_TOKEN or "not-set"
            )
        else:
            _client = OpenAI(base_url=config.LLM_BASE_URL, api_key=config.LLM_API_TOKEN or "not-set")
    return _client


def _get_recorder() -> NullRecorder:
    """Lazily build (and cache) the metrics recorder: a no-op unless ``OTEL_METRICS_ENABLED``.

    Built on first use, after ``create_app`` has installed the meter provider, so its
    instruments land on that provider. Once per process, under a lock: chats run on
    the threadpool. If it cannot be built, chats go on without metrics.
    """
    global _recorder
    if not config.OTEL_METRICS_ENABLED:
        return NULL_RECORDER
    if _recorder is None:
        with _recorder_lock:
            if _recorder is None:
                try:
                    from sme_chatbot.telemetry.recorder import OtelRecorder

                    _recorder = OtelRecorder(model=config.LLM_MODEL, base_url=config.LLM_BASE_URL)
                except Exception:  # broad on purpose: metrics never fail a chat
                    logger.exception("metrics: could not build the recorder; chats go on without metrics")
                    _recorder = NULL_RECORDER
    return _recorder


@asynccontextmanager
async def _lifespan(app: FastAPI) -> AsyncIterator[None]:
    """Start the optional retrieval warm-up without blocking
    startup: ``/health`` must answer while the stores load. Runs the MCP
    session manager when ``MCP_ENABLED`` mounted it (a mounted app's own
    lifespan is not run by its parent)."""
    if config.OTEL_LOGS_ENABLED:
        # uvicorn configured its own loggers after create_app, dropping the OTLP handler.
        from sme_chatbot.telemetry.setup import reattach_log_handler

        reattach_log_handler()
    if config.AUTH_MODE == "dev":
        logger.warning(
            "AUTH_MODE=dev: requests are not authenticated and X-User-Id is trusted as sent. "
            "Set AUTH_MODE=jwt wherever the backend is reachable by anyone but its own client."
        )
    elif not config.JWT_REQUIRED_ROLE:
        logger.warning(
            "AUTH_MODE=jwt without JWT_REQUIRED_ROLE: any app or user of the tenant holding a token "
            "for JWT_AUDIENCE is accepted. Set JWT_REQUIRED_ROLE to the app role of the API's client."
        )
    if config.RETRIEVAL_WARMUP != "off":
        threading.Thread(
            target=warm_up, args=(config.RETRIEVAL_WARMUP,), name="retrieval-warmup", daemon=True
        ).start()
    async with AsyncExitStack() as stack:
        mcp_session_manager = getattr(app.state, "mcp_session_manager", None)
        if mcp_session_manager is not None:
            await stack.enter_async_context(mcp_session_manager.run())
        yield
    if _telemetry_enabled():
        from sme_chatbot.telemetry.setup import shutdown_telemetry

        shutdown_telemetry()


def _telemetry_enabled() -> bool:
    return config.OTEL_METRICS_ENABLED or config.OTEL_LOGS_ENABLED


def create_app() -> FastAPI:
    logging.basicConfig(level=getattr(logging, config.LOG_LEVEL.upper(), logging.INFO))
    # Fail closed: a mistyped AUTH_MODE or missing jwt settings stop the API, not the other CLIs.
    config.check_auth_settings(
        config.AUTH_MODE, config.JWT_TENANT_ID, config.JWT_AUDIENCE, config.JWT_REQUIRED_ROLE
    )
    # Same for ENABLED_DOMAINS: checked and applied here, not when core.domains is imported.
    apply_enabled_domains(config.ENABLED_DOMAINS, require_scope=config.REQUIRE_SCOPE)
    config.check_mcp_settings(config.MCP_ENABLED, config.AUTH_MODE, config.MCP_RESOURCE_URL)
    _check_access_map()
    if _telemetry_enabled():
        # Imported only here: with both flags off no OpenTelemetry SDK module is loaded.
        from sme_chatbot.telemetry.setup import setup_telemetry

        setup_telemetry()

    app = FastAPI(
        title="SME Chatbot API",
        version=config.APP_VERSION,
        lifespan=_lifespan,
        # The schema and the pages built on it (/docs, /redoc) take no token, so they are
        # served in dev mode only. create_app().openapi() works in every mode.
        openapi_url="/openapi.json" if config.AUTH_MODE == "dev" else None,
        # A larger body gets a 413 without being read to the end.
        max_body_size=MAX_BODY_BYTES,
        # FastAPI's own OpenTelemetry instrumentation turns on by itself once a global meter
        # or logger provider is installed (OTEL_*_ENABLED). Its HTTP metrics label
        # server.address from the client's Host header (unbounded), and its logs export
        # exception messages, which for a 422 can echo the request body. The exported
        # metrics are the ones in telemetry/names.py, and logs are the records we already
        # write. Its tracing is left as it is: the tracer provider is Langfuse's (#23).
        telemetry={"metrics": False, "logs": False},
    )

    @app.get("/health")
    async def health() -> dict:
        # Unauthenticated regardless of AUTH_MODE (plan §4.1) — an
        # orchestrator restarting a stuck pod must never need credentials.
        # `async def` runs it on the event loop: a sync endpoint would wait for
        # a free worker thread, and streamed chats hold those while they wait
        # on the LLM, so under load a liveness probe would time out and get
        # the pod restarted. Keep it non-blocking.
        # Keep this payload cheap: liveness + the minimum an orchestrator or
        # a fresh Gradio client needs to route requests. Anything about how
        # the backend is *configured* (model, LLM URL, auth mode, ...)
        # belongs in GET /config instead.
        return {
            "status": "ok",
            "domains": sorted(DOMAINS.keys()),
            "version": config.APP_VERSION,
            "uptime_seconds": round(time.monotonic() - _START_TIME, 3),
        }

    @app.get("/config")
    def get_config(_: RequestIdentity = Depends(get_identity)) -> dict:
        # Static backend configuration — separated from /health
        # so this can require auth (same identity dependency as /chat/message)
        # while /health stays open for orchestrators. Secrets (API tokens,
        # client secrets, signing config) are deliberately never included.
        return {
            "version": config.APP_VERSION,
            "model": config.LLM_MODEL,
            "llm_api": config.LLM_API,
            "llm_base_url": config.LLM_BASE_URL,
            "temperature": config.LLM_TEMPERATURE,
            "seed": config.LLM_SEED,
            "max_tokens": config.LLM_MAX_TOKENS,
            "reasoning_effort": config.LLM_REASONING_EFFORT,
            "retry_reasoning_effort": config.LLM_RETRY_REASONING_EFFORT,
            "pre_search": config.CHAT_PRE_SEARCH,
            "pre_search_results": config.CHAT_PRE_SEARCH_RESULTS,
            "tool_concurrency": config.CHAT_TOOL_CONCURRENCY,
            "reranker": config.RERANKER_MODEL or None,
            "reranker_status": docsvc_rag.reranker_status(),
            "auth_mode": config.AUTH_MODE,
            "require_scope": config.REQUIRE_SCOPE,
            "domains": sorted(DOMAINS.keys()),
            # Flags only: the OTLP endpoint and headers can carry credentials.
            "otel_metrics": config.OTEL_METRICS_ENABLED,
            "otel_logs": config.OTEL_LOGS_ENABLED,
            "mcp": config.MCP_ENABLED,
        }

    @app.post("/chat/message", response_model=None)
    def chat_message(
        req: ChatRequest, identity: RequestIdentity = Depends(get_identity)
    ):
        domain = DOMAINS.get(req.domain)
        if domain is None:
            raise HTTPException(
                status_code=422, detail=f"Unknown domain: {req.domain!r}"
            )

        if not honours_identity(domain.key, identity):
            raise HTTPException(status_code=403, detail=RESTRICTED_DOMAIN_MESSAGE.format(domain=domain.key))
        identity = _apply_scope(identity, req.scope)
        history = [m.model_dump() for m in req.history]
        setup_started = time.perf_counter()
        if domain.key == config.DOCUMENTS_DOMAIN_KEY:
            # Per-request: binds the caller's identity into the tools (the
            # access gate) and the matricola named in the conversation.
            domain = documents_domain_for(identity, req.message, history)
        if domain.pre_search is not None and config.CHAT_PRE_SEARCH_RESULTS is not None:
            name, args = domain.pre_search
            domain = replace(domain, pre_search=(name, {**args, "n_results": config.CHAT_PRE_SEARCH_RESULTS}))
        client = _get_client()
        # Everything before the first LLM call (identity binding, resolve_serial);
        # reported next to stream_chat's own timings, which start after it.
        setup_ms = int((time.perf_counter() - setup_started) * 1000)

        # Only what is configured, so an unset backend passes exactly what it did before.
        sampling = {
            key: value
            for key, value in (
                ("temperature", config.LLM_TEMPERATURE),
                ("seed", config.LLM_SEED),
                ("max_tokens", config.LLM_MAX_TOKENS),
                ("reasoning_effort", config.LLM_REASONING_EFFORT),
                ("retry_reasoning_effort", config.LLM_RETRY_REASONING_EFFORT),
                ("pre_search", config.CHAT_PRE_SEARCH or None),
                ("llm_api", None if config.LLM_API == "chat_completions" else config.LLM_API),
                (
                    "tool_concurrency",
                    None if config.CHAT_TOOL_CONCURRENCY == config.DEFAULT_TOOL_CONCURRENCY else config.CHAT_TOOL_CONCURRENCY,
                ),
                ("recorder", _get_recorder() if config.OTEL_METRICS_ENABLED else None),
            )
            if value is not None
        }

        def run_chat():
            return stream_chat(
                client=client,
                model=config.LLM_MODEL,
                domain=domain,
                message=req.message,
                history=history,
                identity=identity,
                **sampling,
            )

        if req.stream:
            return EventSourceResponse(
                _stream_events(run_chat(), domain.key, identity, req.message, setup_ms)
            )

        return _collect_response(run_chat(), domain.key, identity, req.message, setup_ms)

    if config.MCP_ENABLED:
        _mount_mcp(app)
    return app


def _mount_mcp(app: FastAPI) -> None:
    """Serve the MCP endpoint (ADR 0008): ``/mcp`` and, in jwt mode, its RFC 9728 metadata.

    Imported only here, so with ``MCP_ENABLED`` off no ``mcp`` module is loaded. Mounted at
    the root after every route: FastAPI's own routes match first, and the MCP app answers
    the paths left (``/mcp``, ``/.well-known/oauth-protected-resource/...``) and 404s the rest.
    """
    from sme_chatbot.api.mcp_server import build_mcp_app

    mcp_app, session_manager = build_mcp_app(DOMAINS, recorder=_get_recorder)
    app.state.mcp_session_manager = session_manager
    app.mount("", mcp_app)
    logger.info("MCP endpoint enabled at /mcp (AUTH_MODE=%s)", config.AUTH_MODE)


def _check_access_map() -> None:
    """Read ``ACCESS_MAP_FILE`` now, so a bad file stops startup; warn when jwt mode has none."""
    if config.AUTH_MODE == "dev":
        if config.ACCESS_MAP_FILE:
            logger.warning("ACCESS_MAP_FILE is ignored with AUTH_MODE=dev: every caller is unrestricted.")
        return
    mapping = auth.access_map()  # ValueError on a bad file: startup fails, as for other auth settings
    if mapping is None:
        logger.warning(
            "AUTH_MODE=jwt without ACCESS_MAP_FILE: every valid token can read the whole document library%s. "
            "Map app roles to documents with ACCESS_MAP_FILE (docs/adr/0009).",
            ", over MCP too" if config.MCP_ENABLED else "",
        )
    else:
        logger.info("ACCESS_MAP_FILE: %d app role(s) mapped to documents", len(mapping.roles))


def _apply_scope(identity: RequestIdentity, scope: ChatScope | None) -> RequestIdentity:
    """Bind the request's ``scope`` into the identity the tools filter by.

    With no scope, ``REQUIRE_SCOPE`` decides: off leaves the identity as auth
    resolved it; on fails closed with an empty machine list, so a client that
    forgets the scope gets no documents rather than every document.
    """
    if scope is not None:
        return replace(identity, permitted_serials=list(scope.machines))
    if config.REQUIRE_SCOPE:
        return replace(identity, permitted_serials=[])
    return identity


def _add_setup_ms(usage: dict, setup_ms: int) -> None:
    """Merge the pre-LLM setup time into ``usage["timings"]``."""
    usage.setdefault("timings", {})["setup_ms"] = setup_ms


def _outcome(final: DoneEvent | None, error: ErrorEvent | None) -> str:
    if final is not None and error is None:
        return metric_names.OUTCOME_ROUND_LIMIT if final.usage.get("round_limit_hit") else metric_names.OUTCOME_OK
    return metric_names.OUTCOME_ERROR


def _finish_request(
    domain_key: str,
    identity: RequestIdentity,
    message: str,
    usage: dict,
    *,
    setup_ms: int,
    outcome: str,
    turn_started: float,
    error_type: str | None = None,
) -> None:
    """Log the request line and record its metrics: once per request, whatever its outcome."""
    _log_request(domain_key, identity, message, usage)
    if error_type is None and outcome == metric_names.OUTCOME_ERROR:
        error_type = metric_names.ERROR_TYPE_OTHER
    _get_recorder().chat_request(
        domain=domain_key,
        outcome=outcome,
        turn_s=time.perf_counter() - turn_started,
        setup_ms=setup_ms,
        timings=usage.get("timings"),
        error_type=error_type,
    )


def _log_request(domain_key: str, identity: RequestIdentity, message: str, usage: dict) -> None:
    # Durations only, never message content.
    timings = usage.get("timings") or {}
    logger.info(
        "chat/message domain=%s user_id=%s message_len=%d rounds=%s round_limit_hit=%s "
        "setup_ms=%s total_ms=%s ttft_ms=%s llm_ms=%s tool_ms=%s tool_wall_ms=%s",
        domain_key,
        identity.user_id,
        len(message),
        usage.get("rounds", 0),
        usage.get("round_limit_hit", False),
        timings.get("setup_ms"),
        timings.get("total_ms"),
        timings.get("ttft_ms"),
        timings.get("llm_ms"),
        timings.get("tool_ms"),
        timings.get("tool_wall_ms"),
    )


def _stream_events(
    events, domain_key: str, identity: RequestIdentity, message: str, setup_ms: int = 0
):
    """Generator mapping ``ChatEvent``s to SSE, logging once at the end.

    ``stream_chat`` already converts internal failures into a terminal
    ``ErrorEvent`` rather than raising, but this still guards against an
    exception escaping the glue code itself (e.g. a bug in the SSE mapper).
    """
    usage: dict = {}
    final: DoneEvent | None = None
    error: ErrorEvent | None = None
    outcome: str | None = None
    error_type: str | None = None
    turn_started = time.perf_counter()
    try:
        for event in events:
            if isinstance(event, DoneEvent):
                _add_setup_ms(event.usage, setup_ms)
                usage = event.usage
                final = event
            elif isinstance(event, ErrorEvent):
                error = event
            yield event_to_sse(event)
    except GeneratorExit:
        # The client went away. Closing the turn below reports an LLM call in flight as
        # cancelled instead of leaving it open. A client that leaves on the terminal
        # event (Gradio does) is not a disconnect: that turn already ended.
        if final is None and error is None:
            outcome, error_type = metric_names.OUTCOME_DISCONNECTED, ERROR_CANCELLED
        raise
    except Exception as exc:  # broad on purpose: must not crash the SSE stream
        ref = new_error_ref()
        logger.exception("chat/message: uncaught error while streaming (ref %s)", ref)
        outcome, error_type = metric_names.OUTCOME_ERROR, error_type_of(exc)
        yield error_sse(internal_error_message(ref))
    finally:
        events.close()
        _finish_request(
            domain_key,
            identity,
            message,
            usage,
            setup_ms=setup_ms,
            outcome=outcome or _outcome(final, error),
            turn_started=turn_started,
            error_type=error_type or (error and error.error_type),
        )


def _collect_response(
    events, domain_key: str, identity: RequestIdentity, message: str, setup_ms: int = 0
) -> ChatResponse:
    """Drain the event generator and build a ``ChatResponse`` (stream=false)."""
    final: DoneEvent | None = None
    error: ErrorEvent | None = None
    usage: dict = {}
    turn_started = time.perf_counter()
    try:
        for event in events:
            if isinstance(event, DoneEvent):
                final = event
                _add_setup_ms(final.usage, setup_ms)
                usage = final.usage
            elif isinstance(event, ErrorEvent):
                error = event
    except Exception as exc:  # broad on purpose: uncaught generator exception -> 500
        ref = new_error_ref()
        logger.exception("chat/message: uncaught error (non-streaming) (ref %s)", ref)
        _finish_request(
            domain_key,
            identity,
            message,
            usage,
            setup_ms=setup_ms,
            outcome=metric_names.OUTCOME_ERROR,
            turn_started=turn_started,
            error_type=error_type_of(exc),
        )
        raise HTTPException(status_code=500, detail=internal_error_message(ref)) from exc

    _finish_request(
        domain_key,
        identity,
        message,
        usage,
        setup_ms=setup_ms,
        outcome=_outcome(final, error),
        turn_started=turn_started,
        error_type=error and error.error_type,
    )

    if error is not None:
        raise HTTPException(status_code=500, detail=error.message)
    if final is None:
        raise HTTPException(status_code=500, detail="No response generated")

    return ChatResponse(
        content=final.content,
        citations=[
            CitationSchema(
                source=c.source,
                page=c.page,
                document_id=c.document_id,
                distance=c.distance,
                filename=c.filename,
                repository=c.repository,
            )
            for c in final.citations
        ],
        usage=final.usage,
    )


def cli() -> None:
    """Entry point for the ``sme-chatbot-api`` script — runs uvicorn on ``API_HOST``:8000."""
    import uvicorn

    uvicorn.run(create_app(), host=config.API_HOST, port=8000, log_level=config.LOG_LEVEL.lower())


if __name__ == "__main__":
    cli()
