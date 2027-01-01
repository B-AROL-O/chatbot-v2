"""MCP endpoint: the exposed domains' tools over streamable HTTP at ``/mcp`` (ADR 0008).

Imported only by ``create_app`` when ``MCP_ENABLED`` is on, so with it off no ``mcp``
module is loaded. The tools are the ones the chat endpoint gives its LLM: each domain's
``tool_definitions`` are advertised as they are and run through the domain's dispatcher,
so the two surfaces can never disagree about a tool's arguments. No LLM runs here.

Auth is the chat endpoint's. ``AUTH_MODE=jwt``: the SDK's bearer middleware calls
:class:`EntraTokenVerifier`, which runs ``auth.validate_token``; a request without a valid
token gets a 401 pointing at the Protected Resource Metadata. ``AUTH_MODE=dev``: no token,
``X-User-Id`` is trusted as sent. Either way a tool sees only the ``RequestIdentity``, and
the documents domain's dispatcher is bound to it per call, as ``documents_domain_for`` does
for a chat: ``access_filter`` stays the gate, so no argument can widen access.

Besides tools: document pages as resources (``docsvc://documents/{document_id}/page/{page}``,
read through ``read_pages`` under the same identity), the CDO schema as a resource, and each
exposed domain's system prompt as a prompt. Every request is counted in the metrics recorder
(``sme_chatbot.mcp.*``, each tool call also in ``gen_ai.execute_tool.duration``), and with
``LANGFUSE_ENABLED`` each tool call is one Langfuse ``tool`` observation.
"""

from __future__ import annotations

import json
import logging
import re
import time
from collections.abc import Awaitable, Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, replace
from typing import Any
from urllib.parse import quote, unquote

import anyio
from fastapi import HTTPException
from mcp import types
from mcp.server import Server, ServerRequestContext
from mcp.server.auth.middleware.bearer_auth import AuthenticatedUser
from mcp.server.auth.provider import AccessToken
from mcp.server.auth.settings import AuthSettings
from mcp.server.streamable_http_manager import StreamableHTTPSessionManager
from mcp.server.transport_security import TransportSecuritySettings
from mcp.shared.exceptions import MCPError
from starlette.applications import Starlette

from sme_chatbot import config
from sme_chatbot.api import auth
from sme_chatbot.core.domains import (
    RESTRICTED_DOMAIN_MESSAGE,
    DomainConfig,
    enabled_keys,
    honours_identity,
    make_documents_dispatch,
)
from sme_chatbot.core.events import RequestIdentity
from sme_chatbot.telemetry import names as metric_names
from sme_chatbot.telemetry.recorder import NULL_RECORDER, NullRecorder, error_type_of

logger = logging.getLogger(__name__)

MCP_PATH = "/mcp"
SERVER_NAME = "sme-chatbot"

INSTRUCTIONS = (
    "Read-only tools over the company's own data. Results are already restricted to what the "
    "signed-in user may see. When you use a document, cite its `filename` and `page` from the "
    "result, never its `repository`. Machine-specific values (specifications, torque, "
    "maintenance intervals) differ between machines: pass the machine's serial number "
    "(matricola) as `serial` to `search_documents` when you know it."
)

# Every exposed tool only reads: the SQL tool is read-only by two guards (ADR 0002).
_READ_ONLY = types.ToolAnnotations(read_only_hint=True, destructive_hint=False, idempotent_hint=True)

# "host:*" matches only a Host header with a port; a client on the scheme's default port
# sends the bare name, so each local name is listed both ways.
_LOCAL_HOSTS = ["127.0.0.1", "localhost", "[::1]", "127.0.0.1:*", "localhost:*", "[::1]:*"]
_LOCAL_ORIGINS = [f"http://{host}" for host in _LOCAL_HOSTS]


@dataclass(frozen=True)
class ExposedTool:
    """One MCP tool: its advertised schema and the domain whose dispatcher runs it."""

    tool: types.Tool
    domain_key: str


def exposed_domains(domains: dict[str, DomainConfig], setting: str) -> dict[str, DomainConfig]:
    """The domains ``MCP_ENABLED_DOMAINS`` keeps among the enabled ones (empty = all).

    Same rule as ``ENABLED_DOMAINS``: a key that names no enabled domain stops startup.
    """
    try:
        keys = enabled_keys(list(domains), setting)
    except ValueError as exc:
        raise ValueError(str(exc).replace("ENABLED_DOMAINS", "MCP_ENABLED_DOMAINS", 1)) from exc
    return {key: domains[key] for key in keys}


def build_tools(domains: dict[str, DomainConfig]) -> dict[str, ExposedTool]:
    """Every exposed domain's tools by name, from its OpenAI-style ``tool_definitions``.

    MCP has one flat tool namespace: two exposed domains sharing a tool name stop startup
    rather than one silently shadowing the other.
    """
    tools: dict[str, ExposedTool] = {}
    for domain in domains.values():
        for definition in domain.tool_definitions:
            fn = definition["function"]
            name = fn["name"]
            if name in tools:
                raise ValueError(
                    f"MCP: tool {name!r} is defined by both {tools[name].domain_key!r} and "
                    f"{domain.key!r}; expose only one of them with MCP_ENABLED_DOMAINS"
                )
            tools[name] = ExposedTool(
                tool=types.Tool(
                    name=name,
                    title=f"{fn['name']} ({domain.title})",
                    description=fn.get("description", ""),
                    input_schema=fn.get("parameters") or {"type": "object", "properties": {}},
                    annotations=_READ_ONLY,
                ),
                domain_key=domain.key,
            )
    return tools


def identity_of(request: Any) -> RequestIdentity:
    """The caller's ``RequestIdentity`` from the HTTP request the MCP message came in on.

    jwt mode: the bearer middleware has already validated the token and left the claims on
    ``scope["user"]``; a request that reaches a handler without them is refused, never served
    as anonymous. dev mode: ``X-User-Id``. An MCP caller cannot send the chat's ``scope``, so
    ``REQUIRE_SCOPE`` fails closed here exactly as for a chat without one.
    """
    if config.AUTH_MODE != "dev":
        user = request.scope.get("user") if request is not None else None
        token = getattr(user, "access_token", None) if isinstance(user, AuthenticatedUser) else None
        if token is None or token.claims is None:
            raise PermissionError("MCP request without a validated token")
        identity = auth.identity_from_claims(token.claims)
    else:
        identity = auth.dev_identity(request.headers.get("x-user-id") if request is not None else None)
    if config.REQUIRE_SCOPE:
        identity = replace(identity, permitted_serials=[])
    return identity


def dispatcher_for(domain: DomainConfig, identity: RequestIdentity) -> Callable[[str, dict], str]:
    """The domain's dispatcher, bound to ``identity`` where its tools filter by it."""
    if domain.key == config.DOCUMENTS_DOMAIN_KEY:
        return make_documents_dispatch(identity)
    return domain.dispatch


def tool_result(raw: str) -> types.CallToolResult:
    """A dispatcher's JSON string as an MCP result: text for every client, structured when it is an object.

    The dispatchers report a failure as ``{"error": ...}`` rather than raising; that becomes
    ``is_error`` so the client's model sees the call failed.
    """
    try:
        parsed = json.loads(raw)
    except ValueError:
        parsed = None
    structured = parsed if isinstance(parsed, dict) else None
    return types.CallToolResult(
        content=[types.TextContent(type="text", text=raw)],
        structured_content=structured,
        is_error=bool(structured and "error" in structured),
    )


# --- Resources and prompts -----------------------------------------------------

# Keyed by document_id, as search_documents reports it: a filename can name several
# documents (an S3 object and a DocumentService file, one manual per machine).
PAGE_URI_TEMPLATE = "docsvc://documents/{document_id}/page/{page}"
_PAGE_URI_RE = re.compile(r"^docsvc://documents/(?P<document_id>[^/]+)/page/(?P<page>\d+)$")
CDO_SCHEMA_URI = "cdo://schema"
CDO_DOMAIN_KEY = "sample_cdo"


def page_uri(document_id: str, page: int) -> str:
    """The resource URI of one page of a document, as ``PAGE_URI_TEMPLATE`` expands it."""
    return PAGE_URI_TEMPLATE.format(document_id=quote(document_id, safe=""), page=page)


def _not_found(uri: str) -> MCPError:
    return MCPError(types.INVALID_PARAMS, "Resource not found", {"uri": uri})


def _read_page(uri: str, document_id: str, page: int, identity: RequestIdentity) -> types.ReadResourceResult:
    """One page through ``read_pages``: a page the caller may not see reads as not found."""
    from sme_chatbot.tools.docsvc_rag import read_pages

    result = read_pages(document_id=document_id, pages=[page], identity=identity)
    hits = result.get("results") or []
    if not hits:
        raise _not_found(uri)
    text = "\n\n".join(hit.get("text", "") for hit in hits)
    return types.ReadResourceResult(contents=[types.TextResourceContents(uri=uri, mime_type="text/markdown", text=text)])


def _prompt_name(domain: DomainConfig) -> str:
    return domain.key


# --- Telemetry --------------------------------------------------------------------


@contextmanager
def _tool_observation(name: str, domain_key: str, user_id: str | None, arguments: dict) -> Iterator[Callable[[str], None]]:
    """One Langfuse ``tool`` observation around a tool call, when ``LANGFUSE_ENABLED``.

    Yields a setter for the result. No LLM runs, so there is no generation. Langfuse is
    imported only when enabled, and a Langfuse failure never fails the call.
    """
    if not config.LANGFUSE_ENABLED:
        yield lambda _raw: None
        return
    try:
        from langfuse import get_client

        manager = get_client().start_as_current_observation(
            name=f"mcp.{name}",
            as_type="tool",
            input=arguments,
            metadata={"domain": domain_key, "user_id": user_id, "surface": "mcp"},
        )
        observation = manager.__enter__()
    except Exception:  # broad on purpose: tracing is never worth failing a tool call
        logger.warning("mcp: Langfuse observation unavailable; the call goes on untraced", exc_info=True)
        yield lambda _raw: None
        return

    def _set(raw: str) -> None:
        try:
            observation.update(output=raw[:_TRACE_OUTPUT_CHARS])
        except Exception:  # broad on purpose, as above
            logger.warning("mcp: could not record the Langfuse output", exc_info=True)

    try:
        yield _set
    finally:
        try:
            manager.__exit__(None, None, None)
        except Exception:  # broad on purpose, as above
            logger.warning("mcp: could not close the Langfuse observation", exc_info=True)


# Langfuse keeps whole tool outputs; a read_pages of four dense pages is enough to see.
_TRACE_OUTPUT_CHARS = 20_000

Handler = Callable[[ServerRequestContext, Any], Awaitable[Any]]


def _measured(method: str, handler: Handler, recorder: Callable[[], NullRecorder]) -> Handler:
    """``handler``, reporting each request's duration and outcome as ``sme_chatbot.mcp.*``."""

    async def _wrapped(ctx: ServerRequestContext, params: Any) -> Any:
        started = time.perf_counter()
        error_type: str | None = None
        try:
            result = await handler(ctx, params)
        except BaseException as exc:
            error_type = error_type_of(exc)
            raise
        else:
            if getattr(result, "is_error", False):
                error_type = metric_names.ERROR_TYPE_OTHER
            return result
        finally:
            recorder().mcp_request(method=method, duration_s=time.perf_counter() - started, error_type=error_type)

    return _wrapped


# --- The server ---------------------------------------------------------------------


def build_server(
    domains: dict[str, DomainConfig], recorder: Callable[[], NullRecorder] = lambda: NULL_RECORDER
) -> Server:
    """The low-level MCP server for ``domains``: tools, resources and prompts.

    ``recorder`` returns the metrics recorder (the API's lazily built one); a no-op by default.
    """
    tools = build_tools(domains)
    listed = types.ListToolsResult(tools=[entry.tool for entry in tools.values()])
    documents_exposed = config.DOCUMENTS_DOMAIN_KEY in domains
    cdo_exposed = CDO_DOMAIN_KEY in domains
    prompts = {_prompt_name(domain): domain for domain in domains.values()}

    async def list_tools(_ctx: ServerRequestContext, _params: types.PaginatedRequestParams | None) -> types.ListToolsResult:
        return listed

    async def call_tool(ctx: ServerRequestContext, params: types.CallToolRequestParams) -> types.CallToolResult:
        entry = tools.get(params.name)
        if entry is None:
            return tool_result(json.dumps({"error": f"Unknown tool: {params.name}"}))
        try:
            identity = identity_of(ctx.request)
        except PermissionError:
            logger.warning("mcp: refused tools/call %s without a validated token", params.name)
            return tool_result(json.dumps({"error": "Not authenticated"}))
        if not honours_identity(entry.domain_key, identity):
            logger.info("mcp: refused tools/call %s for a caller restricted by app roles", params.name)
            return tool_result(json.dumps({"error": RESTRICTED_DOMAIN_MESSAGE.format(domain=entry.domain_key)}))
        dispatch = dispatcher_for(domains[entry.domain_key], identity)
        arguments = dict(params.arguments or {})
        started = time.perf_counter()
        with _tool_observation(params.name, entry.domain_key, identity.user_id, arguments) as set_output:
            # The tools block (embedding, Chroma, SQLite): run them off the event loop, as the
            # chat endpoint runs on the threadpool, so /health keeps answering meanwhile.
            raw = await anyio.to_thread.run_sync(dispatch, params.name, arguments)
            set_output(raw)
        result = tool_result(raw)
        recorder().tool_call(
            name=params.name,
            duration_s=time.perf_counter() - started,
            error_type=metric_names.ERROR_TYPE_OTHER if result.is_error else None,
        )
        logger.info(
            "mcp/tools/call tool=%s domain=%s user_id=%s ok=%s",
            params.name,
            entry.domain_key,
            identity.user_id,
            not result.is_error,
        )
        return result

    async def list_resources(
        _ctx: ServerRequestContext, _params: types.PaginatedRequestParams | None
    ) -> types.ListResourcesResult:
        resources = []
        if cdo_exposed:
            resources.append(
                types.Resource(
                    name="cdo-schema",
                    title="CDO database schema",
                    uri=CDO_SCHEMA_URI,
                    description="Tables, columns and join keys of the CDO database that query_cdo_db reads.",
                    mime_type="text/plain",
                )
            )
        return types.ListResourcesResult(resources=resources)

    async def list_resource_templates(
        _ctx: ServerRequestContext, _params: types.PaginatedRequestParams | None
    ) -> types.ListResourceTemplatesResult:
        templates = []
        if documents_exposed:
            templates.append(
                types.ResourceTemplate(
                    name="document-page",
                    title="Document page",
                    uri_template=PAGE_URI_TEMPLATE,
                    description=(
                        "One whole PDF page of a document in the library, by the `document_id` and `page` "
                        "a search_documents result reports. Only documents you may see are found."
                    ),
                    mime_type="text/markdown",
                )
            )
        return types.ListResourceTemplatesResult(resource_templates=templates)

    async def read_resource(ctx: ServerRequestContext, params: types.ReadResourceRequestParams) -> types.ReadResourceResult:
        uri = str(params.uri)
        if cdo_exposed and uri == CDO_SCHEMA_URI:
            from sme_chatbot.tools.cdo_sql import SCHEMA_DESCRIPTION

            return types.ReadResourceResult(
                contents=[types.TextResourceContents(uri=uri, mime_type="text/plain", text=SCHEMA_DESCRIPTION)]
            )
        match = _PAGE_URI_RE.match(uri)
        if documents_exposed and match:
            try:
                identity = identity_of(ctx.request)
            except PermissionError as exc:
                raise _not_found(uri) from exc
            document_id, page = unquote(match["document_id"]), int(match["page"])
            return await anyio.to_thread.run_sync(_read_page, uri, document_id, page, identity)
        raise _not_found(uri)

    async def list_prompts(_ctx: ServerRequestContext, _params: types.PaginatedRequestParams | None) -> types.ListPromptsResult:
        return types.ListPromptsResult(
            prompts=[
                types.Prompt(
                    name=name,
                    title=domain.title,
                    description=f"The {domain.title}'s instructions: how to use its tools and cite sources.",
                )
                for name, domain in prompts.items()
            ]
        )

    async def get_prompt(_ctx: ServerRequestContext, params: types.GetPromptRequestParams) -> types.GetPromptResult:
        domain = prompts.get(params.name)
        if domain is None:
            raise MCPError(types.INVALID_PARAMS, f"Unknown prompt: {params.name}")
        return types.GetPromptResult(
            description=f"The {domain.title}'s instructions",
            # MCP prompts carry user and assistant messages only: the system prompt is sent as
            # the user's opening instructions.
            messages=[
                types.PromptMessage(role="user", content=types.TextContent(type="text", text=domain.system_prompt))
            ],
        )

    def measured(method: str, handler: Handler) -> Handler:
        return _measured(method, handler, recorder)

    return Server(
        SERVER_NAME,
        version=config.APP_VERSION,
        title="SME Chatbot",
        instructions=INSTRUCTIONS,
        get_tool_input_schema=lambda name: tools[name].tool.input_schema if name in tools else None,
        on_list_tools=measured("tools/list", list_tools),
        on_call_tool=measured("tools/call", call_tool),
        on_list_resources=measured("resources/list", list_resources),
        on_list_resource_templates=measured("resources/templates/list", list_resource_templates),
        on_read_resource=measured("resources/read", read_resource),
        on_list_prompts=measured("prompts/list", list_prompts),
        on_get_prompt=measured("prompts/get", get_prompt),
    )


class EntraTokenVerifier:
    """The SDK's ``TokenVerifier``, backed by the chat endpoint's own token checks.

    Audience, tenant, issuer, signature and ``JWT_REQUIRED_ROLE`` are checked by
    ``auth.validate_token``; any refusal reads as an invalid token (401).
    """

    async def verify_token(self, token: str) -> AccessToken | None:
        try:
            claims = await anyio.to_thread.run_sync(auth.validate_token, token)
        except HTTPException as exc:
            logger.info("mcp: rejected a bearer token: %s", exc.detail)
            return None
        scp = claims.get("scp")
        return AccessToken(
            token=token,
            client_id=str(claims.get("azp") or claims.get("appid") or ""),
            scopes=scp.split() if isinstance(scp, str) else [],
            expires_at=claims.get("exp"),
            subject=claims.get("oid") or claims.get("sub"),
            claims=claims,
        )


def _split(setting: str) -> list[str]:
    return [item.strip() for item in setting.split(",") if item.strip()]


def transport_security(allowed_hosts: str) -> TransportSecuritySettings:
    """DNS-rebinding protection: localhost always, plus the configured public hosts."""
    hosts = _split(allowed_hosts)
    return TransportSecuritySettings(
        enable_dns_rebinding_protection=True,
        allowed_hosts=[*_LOCAL_HOSTS, *hosts],
        allowed_origins=[*_LOCAL_ORIGINS, *(f"https://{host}" for host in hosts)],
    )


def build_mcp_app(
    domains: dict[str, DomainConfig], recorder: Callable[[], NullRecorder] = lambda: NULL_RECORDER
) -> tuple[Starlette, StreamableHTTPSessionManager]:
    """The MCP ASGI app (``/mcp``, and the RFC 9728 metadata in jwt mode) and its session manager.

    The caller mounts the app and runs ``session_manager.run()`` in its own lifespan: a
    mounted app's lifespan is not run by its parent.
    """
    server = build_server(exposed_domains(domains, config.MCP_ENABLED_DOMAINS), recorder)
    jwt_mode = config.AUTH_MODE != "dev"
    auth_settings = (
        AuthSettings(
            issuer_url=auth.issuer_url(),
            resource_server_url=config.MCP_RESOURCE_URL,
            scopes_supported=_split(config.MCP_OAUTH_SCOPES) or None,
            # EntraTokenVerifier checks the audience itself (JWT_AUDIENCE).
            validate_token_resource=False,
        )
        if jwt_mode
        else None
    )
    app = server.streamable_http_app(
        streamable_http_path=MCP_PATH,
        # Stateless with JSON responses: the tools keep no session state, so any replica
        # answers any request without session affinity.
        stateless_http=True,
        json_response=True,
        transport_security=transport_security(config.MCP_ALLOWED_HOSTS),
        auth=auth_settings,
        token_verifier=EntraTokenVerifier() if jwt_mode else None,
    )
    return app, server.session_manager
