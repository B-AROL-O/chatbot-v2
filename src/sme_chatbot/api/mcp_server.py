"""MCP endpoint: the exposed domains' tools over streamable HTTP at ``/mcp`` (ADR 0006).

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
"""

from __future__ import annotations

import json
import logging
from collections.abc import Callable
from dataclasses import dataclass, replace
from typing import Any

import anyio
from fastapi import HTTPException
from mcp import types
from mcp.server import Server, ServerRequestContext
from mcp.server.auth.middleware.bearer_auth import AuthenticatedUser
from mcp.server.auth.provider import AccessToken
from mcp.server.auth.settings import AuthSettings
from mcp.server.streamable_http_manager import StreamableHTTPSessionManager
from mcp.server.transport_security import TransportSecuritySettings
from starlette.applications import Starlette

from sme_chatbot import config
from sme_chatbot.api import auth
from sme_chatbot.core.domains import DomainConfig, enabled_keys, make_documents_dispatch
from sme_chatbot.core.events import RequestIdentity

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


def build_server(domains: dict[str, DomainConfig]) -> Server:
    """The low-level MCP server listing and running the tools of ``domains``."""
    tools = build_tools(domains)
    listed = types.ListToolsResult(tools=[entry.tool for entry in tools.values()])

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
        dispatch = dispatcher_for(domains[entry.domain_key], identity)
        arguments = dict(params.arguments or {})
        # The tools block (embedding, Chroma, SQLite): run them off the event loop, as the
        # chat endpoint runs on the threadpool, so /health keeps answering meanwhile.
        raw = await anyio.to_thread.run_sync(dispatch, params.name, arguments)
        logger.info(
            "mcp/tools/call tool=%s domain=%s user_id=%s", params.name, entry.domain_key, identity.user_id
        )
        return tool_result(raw)

    return Server(
        SERVER_NAME,
        version=config.APP_VERSION,
        title="SME Chatbot",
        instructions=INSTRUCTIONS,
        get_tool_input_schema=lambda name: tools[name].tool.input_schema if name in tools else None,
        on_list_tools=list_tools,
        on_call_tool=call_tool,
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


def build_mcp_app(domains: dict[str, DomainConfig]) -> tuple[Starlette, StreamableHTTPSessionManager]:
    """The MCP ASGI app (``/mcp``, and the RFC 9728 metadata in jwt mode) and its session manager.

    The caller mounts the app and runs ``session_manager.run()`` in its own lifespan: a
    mounted app's lifespan is not run by its parent.
    """
    server = build_server(exposed_domains(domains, config.MCP_ENABLED_DOMAINS))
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
