# API Reference — sme-chatbot backend

How to call the FastAPI backend (`src/sme_chatbot/api/main.py`) as a client —
the Gradio frontend and the future .NET portal proxy both consume exactly
this. The frozen wire contract lives in
[`specs/2026-07-02-backend-split-and-docsvc-ingestion-plan.md`](../specs/2026-07-02-backend-split-and-docsvc-ingestion-plan.md)
§4.1/§4.2 — this page is the practical how-to; if the two ever disagree, the
spec wins and this page has drifted.

Base URL locally: `http://localhost:8000`. Interactive Swagger UI at
`/docs`, raw schema at `/openapi.json` (both come from FastAPI for free — not
hand-maintained). They take no token, so they exist only with `AUTH_MODE=dev`; in
`jwt` mode both answer `404`.

## Authentication

Controlled by `AUTH_MODE` (see `.env.example`):

| Mode | Behavior |
| ---- | -------- |
| `dev` (default) | No `Authorization` required. Optional `X-User-Id` header sets the caller's `user_id`; identity is otherwise unrestricted. |
| `jwt` | Requires `Authorization: Bearer <token>`, validated against Entra ID. With `ACCESS_MAP_FILE`, the token's app roles decide which documents the caller may read (see [Document access by app role](#document-access-by-app-role)); without it, a validated token is unrestricted. |

`AUTH_MODE` is read in any case. When the API starts, any value other than
`dev` or `jwt` stops it instead of falling back to `dev`; the other programs
that read the same `.env` (ingestion, eval) are not affected. In `dev` mode the
backend logs a warning at startup.

In `jwt` mode, the API does not start unless `JWT_AUDIENCE` is set and
`JWT_TENANT_ID` is the tenant's GUID. A token is accepted only when all of these hold:

- **Signature:** made by a key in the tenant's published signing keys (JWKS).
- **Issuer:** the configured tenant, in either format:
  `https://login.microsoftonline.com/<tenant>/v2.0` (v2.0 tokens) or
  `https://sts.windows.net/<tenant>/` (v1.0 tokens, which an app
  registration gets when it leaves `accessTokenAcceptedVersion` unset).
- **`tid` claim:** the configured tenant. Entra signing keys are shared
  across tenants, so the signature alone does not prove where a token came from.
- **`aud` claim:** one of the values in `JWT_AUDIENCE`, a comma-separated list.
  A v1.0 token's `aud` is the resource the caller requested, either the API's
  client-id GUID or its App ID URI (for example `api://chatbot`); list both
  when callers differ.
- **Times:** has an `exp` claim, and it has not passed; `nbf` and `iat`, when
  present, are not in the future.
- **`roles` claim**, only when `JWT_REQUIRED_ROLE` is set: contains that app
  role, compared exactly. A token that passes every check above but lacks the
  role gets `403`, not `401`: it is valid, but its holder is not the client the
  API serves.

Without `JWT_REQUIRED_ROLE`, any app or user of the tenant that can obtain a
token for the audience is accepted, which Entra allows unless the API's
enterprise app has "Assignment required" on. Where one client should be the
only caller, give it an app role and set `JWT_REQUIRED_ROLE` to the role's
value. The API logs a warning at startup in `jwt` mode without it.

The signing keys are fetched on first use and cached for an hour. A token
naming an unknown key (`kid`) triggers a fresh download at most once a
minute, and so does a failed download: while the key endpoint is down, requests
share one attempt and fail fast instead of queuing behind each other. Until the
minute has passed they reuse the keys already held, or fail with the last error
if there are none. The keys can rotate without letting junk tokens trigger a
download on every request.

Handlers and tools never see the raw header/token — only the resolved
`RequestIdentity` (`user_id`, `permitted_document_ids`, `scopes`,
`permitted_serials`, `grants`). `grants` comes from the token's app roles (below);
`permitted_serials` from the request body's `scope`, not from a header; see
[Request scope](#request-scope).

### Document access by app role

In `jwt` mode, `ACCESS_MAP_FILE` names a YAML file that maps the token's `roles`
claim (Entra app roles) to the documents each role may read
([ADR 0009](../adr/0009-document-access-from-entra-app-roles-and-a-mapping-file.md)):

```yaml
roles:
  Chatbot.Staff:
    unrestricted: true        # the whole library
  Chatbot.Acme:
    customers: [acme]         # documents whose customer is acme
  Chatbot.Service.90001:
    serials: ["90001"]        # the manuals of machine 90001
    categories: [manual]
```

- **Values** are those the documents carry (`customer`, `serial`, `category`),
  compared ignoring case. Quote serials, so YAML keeps leading zeros.
- **One role's keys combine with AND; a caller's roles with OR.** An
  unrestricted role wins over every other.
- **No mapped role, no documents.** Roles are compared exactly, as Entra issues
  them.
- **Narrowing only.** `scope.machines` and the filters a tool is called with
  are combined with the roles: they narrow what the roles give, never widen it.
- **Other domains.** `sample_cdo` and `sample_manuals` ignore the roles, so a
  caller whose roles restrict them gets `403` there. Unrestricted callers use
  them as before.
- **Checked at startup.** A file that can't be read, isn't valid YAML, names an
  unknown key or has an empty grant stops the API. Without `ACCESS_MAP_FILE` a
  validated token is unrestricted, and the API logs a warning at startup.
  `AUTH_MODE=dev` ignores the file.

The file is read once: restart the API after changing it. Define each role in
the API's app registration and assign it to users or groups in Entra; the file
only interprets the role values.

## `GET /health`

No auth, regardless of `AUTH_MODE` — an orchestrator restarting a stuck pod
must never need credentials. Liveness only: the live domain registry, build
version, and process uptime.

```json
{"status": "ok", "domains": ["documents", "sample_cdo", "sample_manuals"], "version": "0.5.2", "uptime_seconds": 123.4}
```

`version` is the release tag baked in at image build time, `"dev"` for a
local/manual build. `uptime_seconds` is time since the worker process
started, not since the last request.

Anything about how the backend is *configured* (model, LLM URL, auth mode)
lives in `GET /config` instead — see below.

## `GET /config`

Static backend configuration, gated by the same auth as `/chat/message` (see
[Authentication](#authentication) above) — open in `AUTH_MODE=dev`, requires
a bearer token in `AUTH_MODE=jwt`. Secrets (API tokens, JWT signing config,
etc.) are never included.

```json
{
  "version": "0.5.2",
  "model": "gpt-6-luna",
  "llm_api": "chat_completions",
  "llm_base_url": "https://...",
  "temperature": null,
  "seed": null,
  "max_tokens": null,
  "reasoning_effort": null,
  "retry_reasoning_effort": null,
  "pre_search": false,
  "pre_search_results": null,
  "tool_concurrency": 4,
  "reranker": null,
  "reranker_status": "off",
  "auth_mode": "dev",
  "require_scope": false,
  "domains": ["documents", "sample_cdo", "sample_manuals"]
}
```

Each field reflects one backend setting from `.env.example` (`LLM_*`,
`CHAT_PRE_SEARCH*`, `CHAT_TOOL_CONCURRENCY`, `RERANKER_MODEL`, `AUTH_MODE`); `null` means unset,
so the LLM server's own default applies. `sme-chatbot-eval` records this
response with every run, so two runs can be told apart by their settings.

`reranker_status` is the one field that changes while the backend runs: `off`
(no `RERANKER_MODEL`), `not_loaded`, `loading`, `ready` or `failed`. Results are
reranked only when it is `ready`.

## `POST /chat/message`

Request body:

```json
{
  "domain": "sample_manuals",
  "message": "Come si sostituisce la testata?",
  "history": [
    {"role": "user", "content": "..."},
    {"role": "assistant", "content": "..."}
  ],
  "stream": true,
  "scope": {"machines": ["91123", "M04242"]}
}
```

| Field | Required | Notes |
| ----- | -------- | ----- |
| `domain` | yes | One of the `GET /health` domain keys (`sample_cdo`, `sample_manuals`, `documents` by default; `ENABLED_DOMAINS` and `REQUIRE_SCOPE` can leave some out). Unknown or disabled key → `422`. |
| `message` | yes | The user's latest turn. At most 20,000 characters, see [Size limits](#size-limits). |
| `history` | no (default `[]`) | Prior turns, `role` restricted to `user`/`assistant`. At most 500 turns and 400,000 characters in total. |
| `stream` | no (default `true`) | See below. |
| `scope` | no (default none) | What the end user may see: `{"machines": [serial, ...]}`. See [Request scope](#request-scope). A missing `machines`, one that is not a list of strings, or one longer than 10,000 serials → `422`. |

### Size limits

All the text of a request goes to the LLM, so its size is limited
(`api/schemas.py`):

| What | Limit | Over it |
| ---- | ----- | ------- |
| `message` | 20,000 characters (`MAX_MESSAGE_CHARS`) | `422` |
| `history` | 500 turns (`MAX_HISTORY_MESSAGES`), 400,000 characters in total (`MAX_HISTORY_CHARS`) | `422` |
| The whole body | 4 MiB (`MAX_BODY_BYTES`) | `413`, before the token is checked |

The `422` names the field in `detail[].loc`. Nothing is cut short: a client
that keeps long conversations should drop the oldest turns itself, or ask the
user to start a new conversation, as the Gradio frontend does.

There is no limit on how many requests a caller may send. Where that matters,
set one in the proxy in front of the API.

### Showing an answer

`content` is markdown the model wrote from the documents it retrieved. A
document with planted instructions could make it contain an image, or other
HTML, whose URL carries part of the conversation to another server as soon as
it is displayed. A client that renders it must stop that. The Gradio frontend
sends this header with its page, and removing image links from the text is not
enough (HTML, SVG and CSS can load a URL too):

```text
Content-Security-Policy: img-src 'self' data: blob:; media-src 'self' data: blob:
```

### Request scope

`scope.machines` lists the serial numbers of the machines the end user may
see. The client that calls the backend for that user sets it; the user must
not be able to.

In the documents domain, every search and every `read_pages` call keeps only
chunks whose `serial` tag equals one of these values:

- **Case-insensitive, nothing else.** No trimming, no prefixes, no leading
  zeros, so two different machines are never merged into one. A machine whose
  serial matches no tag gets no documents.
- **Narrowing only.** A `serial` the model passes to a tool, or one the
  conversation names, must be in the list; any other serial returns nothing.
  A serial named in the conversation that is outside the list is ignored, and
  the library is not asked about it. If a message names only such serials,
  no machine is bound for it: the reply does not fall back to a machine an
  earlier message named.
- **At most 10,000 serials** (`MAX_SCOPE_MACHINES` in `api/schemas.py`); a
  longer list → `422`, never a silently widened or truncated search.
- **Empty list.** `"machines": []` matches no document.

Without `scope`, `REQUIRE_SCOPE` decides:

| `REQUIRE_SCOPE` | No `scope` in the request |
| --------------- | ------------------------- |
| `false` (default) | No machine restriction: the whole library, as before `scope` existed. |
| `true` | Treated as `"machines": []`: no documents. |

The other domains (`sample_cdo`, `sample_manuals`) ignore `scope`: whoever may
call them sees all of their data. With `REQUIRE_SCOPE=true` they are therefore
served only if `ENABLED_DOMAINS` names them, with a warning at startup. The
scope can only be trusted when the backend is reachable by trusted clients alone,
so it belongs with `AUTH_MODE=jwt` in production.

### `stream: true` (default) — SSE

Response is `text/event-stream` (via `sse-starlette`). Client renders
`token` deltas cumulatively; the stream always ends in exactly one of
`done`/`error`.

| `event:` | `data:` shape | Notes |
| -------- | ------------- | ----- |
| `token` | `{"text": "<delta>"}` | Already `<think>`-stripped (Qwen3 chain-of-thought) |
| `tool_call` | `{"name": "search_manuals", "arguments": {...}}` | Emitted when the model requests a tool, before dispatch |
| `tool_result` | `{"name": "...", "ok": true, "citations": [Citation, ...]}` | Full tool payload is deliberately not streamed — only success + citations |
| `done` | `{"content": "<full answer>", "citations": [Citation, ...], "usage": Usage}` | Terminal on success |
| `error` | `{"message": "..."}` | Terminal, sent instead of `done` |

#### Order of `tool_call` and `tool_result` events

When the model asks for several tools in one round, the backend runs them
concurrently, up to `CHAT_TOOL_CONCURRENCY` (default `4`) at a time. The
calls of these concurrent rounds share one pool of 8 threads across all
requests, so they never use more than 8 threads however many requests are in
flight. The round then sends every `tool_call` event first, followed by the `tool_result` events
in the same order as the calls, whatever order the calls finish in:

```text
tool_call A, tool_call B, tool_result A, tool_result B
```

With `CHAT_TOOL_CONCURRENCY=1`, and for any round with a single call, each
`tool_call` is followed directly by its `tool_result`:

```text
tool_call A, tool_result A, tool_call B, tool_result B
```

So don't assume a `tool_result` comes right after its `tool_call`. In both
modes, each `tool_result` belongs to the oldest `tool_call` that has no result
yet (first in, first out), and their `name` fields agree. `done.citations`
lists citations in call order either way.

### `stream: false` — single JSON response

Same fields as the `done` event, returned as one `ChatResponse` body once
the loop finishes:

```json
{"content": "...", "citations": [...], "usage": {"rounds": 2, "timings": {...}}}
```

An error mid-loop becomes an HTTP `500` with `{"detail": "<message>"}`
instead of an `error` event.

### `usage` object

```json
{
  "rounds": 2,
  "round_limit_hit": false,
  "input_tokens": 2600,
  "output_tokens": 140,
  "timings": {
    "setup_ms": 40,
    "total_ms": 900,
    "ttft_ms": 800,
    "llm_ms": 650,
    "tool_ms": 250,
    "tool_wall_ms": 250,
    "llm_calls": [
      {"round": 0, "first_chunk_ms": 100, "total_ms": 150, "finish": "tool_calls",
       "input_tokens": 1000, "output_tokens": 20, "response_model": "gpt-6-luna"},
      {"round": 1, "first_chunk_ms": 400, "total_ms": 500, "finish": "stop",
       "input_tokens": 1600, "output_tokens": 120, "response_model": "gpt-6-luna"}
    ],
    "tools": [{"name": "search_documents", "ms": 250, "ok": true}]
  }
}
```

- `rounds` is the only field a client must rely on; `timings` is additive and
  informational, so consumers should ignore keys they don't know.
- `round_limit_hit` is `true` when the turn used up its tool rounds and the
  answer came from the forced tools-less call. `rounds` alone
  can't tell this apart from an answer given in the last allowed round. The
  backend logs it on each request's `chat/message` line, so the hit rate can
  be counted in Loki, and eval reports count these answers.
- `setup_ms` is the time spent before the first LLM call (identity binding,
  `resolve_serial`). `total_ms` is the loop itself, so end to end is roughly
  `setup_ms + total_ms`.
- `ttft_ms` is measured from the start of the loop to the first *visible*
  (`<think>`-stripped) token, and is `null` if none was emitted.
  `first_chunk_ms` of each LLM call is the first chunk of any kind, so a long
  silent thinking phase shows up there.
- `tool_ms` is the sum of the tool calls' own times (`tools[].ms`).
  `tool_wall_ms` is the time the turn actually spent waiting for tools: the
  pre-search plus each round's calls, from the first call's start to the last
  call's end. Time the backend spends waiting for the client to read the
  `tool_call`/`tool_result` events is not counted. When a round's calls run
  concurrently (`CHAT_TOOL_CONCURRENCY` > 1) it is usually below `tool_ms`, and
  includes any time the calls waited for a free thread in the shared pool. One
  call per round, or sequential calls, give the same value for both.
- `finish` is `tool_calls`, `stop`, or `forced_final` (the tools-less call made
  after hitting the round cap).
- `input_tokens` / `output_tokens` are the turn's totals over the LLM calls
  that reported usage, and each `llm_calls` entry has its own. They are absent
  when the LLM server reports no usage, which some chat-completions servers do.
- `response_model` is the model the server says answered the call, taken from
  the streamed chunks. It is absent when the chunks name none.
- Cost is not part of `usage`.

### `Citation` object

```json
{
  "source": "manuale_TSI200.pdf",
  "page": 3,
  "document_id": "1234-uuid-or-null",
  "distance": 0.42,
  "filename": "manuale_TSI200.pdf",
  "repository": "ACME-NETWORK-SHARE"
}
```

- `source` is always the document's display name (never the origin share).
- `document_id` is `null` for chunks from the two legacy local-dir Chroma
  collections (`sample_cdo`, `sample_manuals`); populated for `documents`
  (DocumentService-backed).
- `filename`/`repository` are additive — clients reading only
  `source` are unaffected.

### Validation errors

Malformed request body or unknown `domain` → `422` with FastAPI's standard
`HTTPValidationError` shape (`detail: [{loc, msg, type, ...}]`).

## Regenerating this doc's source of truth

The schema above was captured from a live app instance (no server run
needed — the OpenAI client is a lazy singleton):

```bash
uv run python -c "
import json
from sme_chatbot.api.main import create_app
print(json.dumps(create_app().openapi(), indent=2))
"
```

Or, with the backend actually running (`uv run sme-chatbot-api` or
`docker compose up chatbot-api`) in `dev` mode, fetch it directly:

```bash
curl -s http://localhost:8000/openapi.json | jq .
```

Note the generated schema only fully describes `GET /health` and the
request side of `POST /chat/message` — the response is `{}` in
`openapi.json` because the endpoint returns either an SSE stream or a plain
`ChatResponse` depending on `stream`, which FastAPI can't express as one
static response schema (`response_model=None` in `api/main.py`). The SSE
event table above is the actual contract; it isn't visible in `/docs`.
