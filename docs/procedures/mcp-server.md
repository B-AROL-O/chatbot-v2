# MCP server

How to let MCP clients (Claude Code, Claude Desktop, VS Code, other agents)
search and read the chatbot's data directly. The backend serves the retrieval
tools over the [Model Context Protocol](https://modelcontextprotocol.io) at
`/mcp`; the client's own model does the reasoning and no LLM of ours runs. Why
it is built this way: [ADR 0008](../adr/0008-mcp-server-inside-the-backend-raw-tools-only.md).

> **Before you enable it.** In jwt mode, set `ACCESS_MAP_FILE`: each caller then
> reads only what their Entra app roles grant
> ([ADR 0009](../adr/0009-document-access-from-entra-app-roles-and-a-mapping-file.md)),
> and a caller with no mapped role reads nothing. Without it a valid token reads
> the whole library, and the backend warns at startup. `AUTH_MODE=dev` needs no
> token at all: keep it on `localhost`.

---

## What it exposes

Only the domains the backend serves (`ENABLED_DOMAINS`), narrowed by
`MCP_ENABLED_DOMAINS`.

| Kind | Name | Domain | What it is |
| --- | --- | --- | --- |
| Tool | `search_documents` | documents | Hybrid search over the DocumentService library; `serial` (matricola), `category`, `customer`, `language` narrow it |
| Tool | `read_pages` | documents | Whole pages of one document, by PDF or printed page number |
| Tool | `query_cdo_db` | sample_cdo | One read-only `SELECT` over the CDO database (at most 200 rows) |
| Tool | `search_docs` | sample_cdo | Semantic search over the CDO documents |
| Tool | `search_manuals` | sample_manuals | Semantic search over the sample manuals |
| Resource template | `docsvc://documents/{document_id}/page/{page}` | documents | One page as Markdown, by the `document_id` a search result reports (URL-encoded) |
| Resource | `cdo://schema` | sample_cdo | Tables, columns and join keys `query_cdo_db` reads |
| Prompt | one per domain, named by its key | all | The domain's system prompt: how to use its tools and cite |

Every tool is read-only. Tool schemas are the ones the chat endpoint gives its
own LLM, so the two never disagree. The documents tools and page resources
apply the same access filter as a chat: no argument can return a document the
caller may not see, and such a page reads as not found.

---

## Settings

All in `.env` (Docker Compose) or `config` (Helm). See `.env.example`.

| Variable | Default | Meaning |
| --- | --- | --- |
| `MCP_ENABLED` | `false` | Serve `/mcp`. Off: the path is 404 and no `mcp` module is loaded |
| `MCP_ENABLED_DOMAINS` | empty (= all enabled) | Comma-separated domain keys to expose. A key not in `ENABLED_DOMAINS` stops startup |
| `MCP_RESOURCE_URL` | empty | Public URL of the endpoint, e.g. `https://chatbot.example.com/mcp`. **Required in jwt mode** |
| `MCP_OAUTH_SCOPES` | empty | Scopes advertised to clients in jwt mode, e.g. `api://<api-app-id>/access_as_user` |
| `MCP_ALLOWED_HOSTS` | empty | Host header values accepted besides `localhost` (DNS-rebinding protection). `host:*` matches any port. **Set it to the public host behind an ingress**, else every request gets `421` |

`REQUIRE_SCOPE=true` applies too: an MCP caller cannot send the chat's
`scope`, so it then sees no documents.

---

## Local use (dev mode)

1. In `.env`: `MCP_ENABLED=true` (and `AUTH_MODE=dev`, the default).
2. Start the backend: `uv run sme-chatbot-api` or `docker compose up chatbot-api`.
3. Connect a client to `http://localhost:8000/mcp`. Optionally send
   `X-User-Id` so the backend log names the caller.

Claude Code:

```bash
claude mcp add --transport http sme-chatbot http://localhost:8000/mcp \
  --header "X-User-Id: $USER"
```

VS Code (`.vscode/mcp.json`):

```json
{
  "servers": {
    "sme-chatbot": { "type": "http", "url": "http://localhost:8000/mcp" }
  }
}
```

Check it without a client:

```bash
curl -s http://localhost:8000/mcp \
  -H 'Content-Type: application/json' \
  -H 'Accept: application/json, text/event-stream' \
  -H 'mcp-protocol-version: 2025-06-18' \
  -d '{"jsonrpc":"2.0","id":1,"method":"tools/list"}'
```

---

## Deployed use (jwt mode)

The endpoint is an OAuth 2.0 protected resource. A request without a valid
Entra token gets `401` with a `WWW-Authenticate` header that points at
`/.well-known/oauth-protected-resource/mcp` (RFC 9728). That document names
the tenant (`https://login.microsoftonline.com/<JWT_TENANT_ID>/v2.0`) as the
authorization server, and `MCP_OAUTH_SCOPES` as the scopes to request. Tokens
get the same checks as on `/chat/message`: signature, issuer, `JWT_AUDIENCE`,
tenant, and `JWT_REQUIRED_ROLE`. One difference: a token without the required
role gets `401` here, where the chat endpoint answers `403`.

Settings, besides the existing `AUTH_MODE=jwt`, `JWT_AUDIENCE` and
`JWT_TENANT_ID`:

```dotenv
MCP_ENABLED=true
MCP_RESOURCE_URL=https://chatbot.example.com/mcp
MCP_OAUTH_SCOPES=api://<api-app-id>/access_as_user
MCP_ALLOWED_HOSTS=chatbot.example.com
ACCESS_MAP_FILE=/app/data/access-map.yaml
```

`ACCESS_MAP_FILE` maps the token's app roles to the documents each may read,
as on `/chat/message` ([format](api-reference.md#document-access-by-app-role)).
MCP has no `scope.machines`, so the roles are all that limits a caller. A
caller whose roles restrict them gets an error from the `query_cdo_db`,
`search_docs` and `search_manuals` tools, whose domains ignore the roles.

Entra ID side:

1. On the API's app registration (the one `JWT_AUDIENCE` names), expose a
   delegated scope, e.g. `access_as_user`, and set `MCP_OAUTH_SCOPES` to its
   full name.
2. Register a public client app for the MCP client, with the localhost
   redirect URI the client signs in through, and grant it that scope. Entra
   has no dynamic client registration, so the MCP client must be given this
   app's client id. With Claude Code, pass it with `--client-id`, and fix the
   callback port with `--callback-port` so the redirect URI stays the one you
   registered:

   ```bash
   claude mcp add --transport http sme-chatbot https://chatbot.example.com/mcp \
     --client-id <client-app-id> --callback-port 33418
   ```

   Other clients: see their documentation.
3. If you set `JWT_REQUIRED_ROLE`, assign that app role to the users who may
   connect.
4. Define the app roles the access map names on the API's app registration,
   and assign them to the users or groups who should read those documents.

> Not yet verified end to end: an interactive sign-in from an MCP client
> against Entra. The token checks and the metadata are covered by
> `tests/backend_api/test_mcp_endpoint.py`; a client that already holds a token
> can send it as `Authorization: Bearer <token>`.

### Behind an ingress (Helm)

Route `/mcp` and `/.well-known/oauth-protected-resource` to the `api`
backend (or `/` for an api-only host), and list the host in
`MCP_ALLOWED_HOSTS`:

```yaml
config:
  AUTH_MODE: jwt
  JWT_AUDIENCE: api://my-app
  JWT_TENANT_ID: 00000000-0000-0000-0000-000000000000
  MCP_ENABLED: "true"
  MCP_RESOURCE_URL: https://chatbot.example.com/mcp
  MCP_OAUTH_SCOPES: api://my-app/access_as_user
  MCP_ALLOWED_HOSTS: chatbot.example.com
accessMap:         # mounted as ACCESS_MAP_FILE
  roles:
    Chatbot.Staff:
      unrestricted: true
    Chatbot.Acme:
      customers: [acme]
gradio:
  enabled: false   # the Gradio frontend cannot send a token: jwt mode needs it off
ingress:
  enabled: true
  hosts:
    - host: chatbot.example.com
      paths:
        - path: /mcp
          pathType: Exact
          backend: api
        - path: /.well-known/oauth-protected-resource
          pathType: Prefix
          backend: api
```

The chart refuses to render MCP in jwt mode without `MCP_RESOURCE_URL`, and an
ingress host that routes to the api but is missing from `MCP_ALLOWED_HOSTS`.
The endpoint is stateless (JSON responses, no session), so it needs no session
affinity across replicas.

---

## Observability

- **Log**: one line per tool call, `mcp/tools/call tool=… domain=… user_id=… ok=…`
  (never the arguments).
- **Metrics** (`OTEL_METRICS_ENABLED`): `sme_chatbot.mcp.requests` (by method
  and outcome) and `sme_chatbot.mcp.request.duration`; each tool call also in
  `gen_ai.execute_tool.duration`, as for chats.
- **Langfuse** (`LANGFUSE_ENABLED`): one `tool` observation per call, named
  `mcp.<tool>`, with the arguments, the result (first 20,000 characters) and
  the user id in its metadata. There is no generation: no LLM runs.

---

## Troubleshooting

| Symptom | Cause |
| --- | --- |
| `404` on `/mcp` | `MCP_ENABLED` is not `true`, or the ingress does not route `/mcp` to the api |
| `421 Misdirected Request` | The Host header is not `localhost` nor in `MCP_ALLOWED_HOSTS` |
| `401` with `WWW-Authenticate: Bearer … resource_metadata=…` | jwt mode, no or invalid token: the client should sign in at the URL given there |
| Backend does not start: `needs MCP_RESOURCE_URL` | jwt mode with MCP on and no public URL set |
| Backend does not start: `MCP_ENABLED_DOMAINS` | It names a domain that `ENABLED_DOMAINS` leaves out, or a typo |
| `search_documents` returns nothing | Same causes as in a chat: an empty store, filters that match nothing, `REQUIRE_SCOPE=true`, or a token with no role in `ACCESS_MAP_FILE` |
| A tool answers "not filtered by them" | The caller's app roles restrict them, and that tool's domain ignores the roles |
