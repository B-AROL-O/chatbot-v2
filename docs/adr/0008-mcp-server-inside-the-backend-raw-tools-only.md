# 0008. Serve the retrieval tools over MCP from inside the backend

- **Status:** Accepted
- **Date:** 2026-12-26

## Context

MCP clients (Claude Desktop, Claude Code, VS Code Copilot, other agents) can
call tools on a remote server over the Model Context Protocol. The backend
already owns the retrieval tools (`query_cdo_db`, `search_docs`,
`search_manuals`, `search_documents`, `read_pages`) and the access gate that
scopes them to a caller (`RequestIdentity` → `access_filter.build_where`,
[ADR 0003](0003-access-filtering-via-business-key-metadata-at-query-time.md)).
Issue #98 asks for those tools to be reachable from MCP clients without
weakening that gate.

## Decision

- **Raw tools, no server-side LLM.** The MCP endpoint lists and runs the tools
  of the exposed domains. The MCP client's own model does the reasoning; no
  `ask`/chat tool runs `stream_chat`, so serving MCP needs no `LLM_BASE_URL`.
- **Inside the backend, streamable HTTP at `/mcp`.** The MCP app is mounted in
  the FastAPI app that `create_app` builds, behind `MCP_ENABLED` (default off).
  No stdio transport, no separate service or image. It runs stateless with JSON
  responses: the tools keep no session state, so any replica can answer any
  request without session affinity.
- **The official `mcp` Python SDK, low-level `Server`.** The tool schemas
  already exist as JSON (each domain's `tool_definitions`); the low-level
  server advertises them as they are, so MCP and the chat endpoint can never
  disagree about a tool's arguments. `MCPServer` (formerly FastMCP) would
  regenerate schemas from Python signatures instead.
- **Same auth as the chat endpoint.** `AUTH_MODE=dev` trusts an optional
  `X-User-Id`; `AUTH_MODE=jwt` validates the Entra ID bearer token with the
  same code as `get_identity` (`api/auth.py`), plugged into the SDK as its
  token verifier. In jwt mode the backend serves OAuth Protected Resource
  Metadata (RFC 9728) naming the Entra tenant, and a 401 points at it.
- **Machine scope by argument, still gated.** `search_documents` keeps its
  `serial` argument. `access_filter` intersects it with the identity, so an
  argument can only narrow what the caller sees. With `REQUIRE_SCOPE=true` an
  MCP caller, which cannot send a chat `scope`, sees no documents.
- **Which domains.** The domains in `ENABLED_DOMAINS`, narrowed by
  `MCP_ENABLED_DOMAINS` (empty = all of them). A tool name that two exposed
  domains share stops startup.

Alternatives discarded: a chat-as-a-tool `ask` (hides the sources from the
client's model and spends our LLM on its behalf); a separate MCP service
(duplicates auth, deployment and telemetry); a static API key (gives up the
per-identity gate); standalone `fastmcp` 2.x (an extra dependency outside the
protocol's reference SDK).

## Consequences

- Easier: any MCP client gets the library with citations (`filename`, `page`)
  and the same access rules as the chat; a new domain is exposed with no
  MCP-specific code.
- Harder: `/mcp` must be routed to the backend by the ingress and its public
  URL configured (`MCP_RESOURCE_URL`) for the jwt metadata; the backend's Host
  header allowlist (`MCP_ALLOWED_HOSTS`) must name that host.
- Known risk, at the time: a validated token mapped to an **unrestricted**
  identity, and dev mode needs no token at all, so enabling MCP gave every
  authenticated caller, or in dev every caller that reaches the port, the whole
  library. That is why `MCP_ENABLED` defaults off. Since
  [ADR-0009](0009-document-access-from-entra-app-roles-and-a-mapping-file.md),
  `ACCESS_MAP_FILE` limits each jwt caller to what their app roles grant; the
  default stays off, and dev mode is unchanged.
