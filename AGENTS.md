# AGENTS.md — SME Chatbot

## Project Overview

SME Chatbot is a Python-based chatbot that answers questions over a company's own data. It currently ships three data domains, built for a packaging machinery manufacturer:

1. **CDO records** — structured orders, machines, customers, and container/cap samples
2. **Machine Manuals** — PDF documentation for the manufacturer's machines
3. **Documents** — the manufacturer's DocumentService library (manuals, CDO reports, certifications), synced via a separate ingestion pipeline; optionally also the documents of an S3-compatible bucket (`sme-ingest-s3`)

A FastAPI backend (`src/sme_chatbot/`) owns all RAG/chat logic behind one streaming chat endpoint; a Gradio app (`frontends/gradio_app.py`) is a thin HTTP/SSE client of that backend — the same contract a future .NET portal proxy will consume. LLM-driven tool calling (SQL + semantic search) picks the domain's toolset server-side.

See `docs/specs/2026-07-02-backend-split-and-docsvc-ingestion-plan.md` for the implementation plan behind this split (implemented).

## Critical Context

### CDO = "Conferme d'Ordine"
**"CDO" stands for "Conferme d'Ordine"** — an Italian term meaning **"Order Confirmation"**. It refers to the manufacturer's internal order documents. This is the domain's vocabulary, not a generic tech acronym. When reading or writing code/docs:
- `cdo_esportata` = the exported order confirmation number (PK)
- `cdo_prodotto_principale` = the main product on an order
- The CDO data model links orders → machines → containers → caps

### Backend / Frontend Split

```text
src/sme_chatbot/
├── config.py               ← env-driven settings (single source of truth, see .env.example)
├── index_params.py         ← embedding model and chunk sizes, shared by ingestion and search
├── local_models.py         ← embedding model (one per process) and reranker, on ONNX Runtime
├── fetch_model.py          ← sme-fetch-model: downloads the embedding model
├── api/
│   ├── main.py             ← FastAPI app: GET /health, GET /config, POST /chat/message (SSE)
│   ├── auth.py             ← get_identity(): AUTH_MODE=dev|jwt → RequestIdentity
│   ├── access_map.py       ← ACCESS_MAP_FILE: token app roles → document grants (ADR 0009)
│   ├── mcp_server.py       ← MCP endpoint at /mcp (MCP_ENABLED, off by default; ADR 0008)
│   ├── schemas.py          ← request/response models
│   └── streaming.py        ← ChatEvent → SSE frames
├── core/
│   ├── chat.py             ← stream_chat() — framework-agnostic streaming chat loop (ChatEvent generator)
│   ├── domains.py          ← DomainConfig registry: "sample_cdo" | "sample_manuals" | "documents"
│   └── events.py           ← ChatEvent dataclasses (Token/ToolCall/ToolResult/Done/Error)
├── tools/                  ← query_cdo_db, search_docs, search_manuals, search_documents, read_pages
│                              (+ access_filter.py, lexical_index.py)
├── clients/docsvc.py       ← DocumentService REST client (MSAL, paging, download)
├── clients/s3.py           ← read-only S3-compatible object store client (boto3, lazy)
├── ingestion/ingest_docsvc.py  ← DocumentService → ChromaDB ingestion pipeline (CLI)
├── ingestion/ingest_s3.py  ← S3 bucket → the same collection (CLI sme-ingest-s3)
├── ingestion/pipeline.py   ← shared write step: embed, add, stale-version delete, lexical sync
└── eval/                   ← eval runner CLIs (sme-chatbot-eval, sme-chatbot-eval-retrieval)

frontends/gradio_app.py     ← thin HTTP/SSE client of the FastAPI backend (no RAG logic)
```

### Architecture at a Glance

The README's [Architecture](README.md#architecture) section has the same two
views as Mermaid diagrams; keep both in sync when the architecture changes.

```text
Offline — building the data stores
  data/input/CDO/*.xlsx (3 spreadsheets)
      → db/init_db.py + db/etl.py               → data/cdo.db (SQLite, 15+ tables)
  data/input/CDO/ documents
      → ingest_sample_cdo.py      (legacy)      → data/chroma_cdo_db      (collection cdo_docs)
  data/input/manuals/
      → ingest_sample_manuals.py  (legacy)      → data/chroma_manuals_db  (collection manuals)
  DocumentService REST API  (Entra ID token via MSAL, presigned downloads)
      → sme-ingest-docsvc (ingestion/ + clients/docsvc.py)   [image chatbotv2-ingest]
                                                → data/chroma_docsvc_db   (collection docsvc)
      → sme-ingest-docsvc --build-lexical-index → data/chroma_docsvc_db/lexical_fts.sqlite3 (FTS5)
  S3-compatible bucket (Cubbit DS3, MinIO, AWS S3; read-only key)
      → sme-ingest-s3 (ingestion/ingest_s3.py + clients/s3.py)   [image chatbotv2-ingest]
                                                → data/chroma_docsvc_db   (same collection, source=S3)

Runtime — answering a chat message
  frontends/gradio_app.py / sme-chatbot-eval   (HTTP/SSE clients only; same contract
                                                the future .NET portal proxy will consume)
                                               [Gradio: image chatbotv2-gradio]
      → api/main.py  [backend: image chatbotv2]
                     GET /health (open) · GET /config · POST /chat/message (SSE)
          → api/auth.py  AUTH_MODE=dev | jwt (Entra ID JWKS; fails closed;
                         JWT_REQUIRED_ROLE) → RequestIdentity
              grants from the token's app roles (ACCESS_MAP_FILE, api/access_map.py)
              narrowed by the request's scope.machines (REQUIRE_SCOPE)
          → core/domains.py  ENABLED_DOMAINS; DOCUMENTS_DOMAIN_* (key, title, prompt)
          → core/chat.py: stream_chat()  ⇄  LLM endpoint (OpenAI-compatible, LLM_BASE_URL)
                                            [traced to Langfuse when LANGFUSE_ENABLED]
          → telemetry/ (OTEL_METRICS_ENABLED / OTEL_LOGS_ENABLED, off by default)
              recorder.py ← per request (api/main.py), per LLM / tool call (core/chat.py)
              setup.py    → OTLP metrics + log records → any collector (OTEL_EXPORTER_OTLP_*)
                            e.g. the stack's Alloy: metrics → METRICS_OTLP_URL, logs → Loki
              dispatches the tools of the request's domain:
              sample_cdo     ├── tools/cdo_sql.py     query_cdo_db (read-only SQL) → data/cdo.db
                             ├── tools/cdo_rag.py     search_docs                 → cdo_docs
              sample_manuals ├── tools/manuals_rag.py search_manuals              → manuals
              documents      └── tools/docsvc_rag.py  search_documents, read_pages → docsvc
                                   │                     (read_pages by document_id;
                                   │                      docsvc holds DocumentService + S3)
                                   ├── access_filter.py  grants + scope + matricola → Chroma `where`
                                   └── lexical_index.py  BM25 candidates, re-fetched from
                                                         Chroma under the same `where`

Runtime — an MCP client calling a tool   [only with MCP_ENABLED; ADR 0008]
  Claude Code / Claude Desktop / VS Code / other agents
      → api/mcp_server.py  POST /mcp (streamable HTTP, stateless, JSON responses)
                           jwt: GET /.well-known/oauth-protected-resource/mcp (RFC 9728)
          → api/auth.py  same AUTH_MODE checks → RequestIdentity
          → the exposed domains' dispatchers directly — no LLM, no stream_chat
              tools: the same tools as above · resources: document pages, CDO schema
              prompts: each domain's system prompt
          → telemetry/recorder.py  sme_chatbot.mcp.* + gen_ai.execute_tool.duration
```

## Key Files

| Path | Purpose |
| ------ | --------- |
| `src/sme_chatbot/api/main.py` | FastAPI app factory: `GET /health`, `GET /config`, `POST /chat/message` (SSE). Entry point `sme-chatbot-api` runs it on `API_HOST`:8000 (loopback by default; the Docker image sets `0.0.0.0`). Request size limits are in `api/schemas.py` |
| `src/sme_chatbot/api/mcp_server.py` | MCP endpoint (ADR 0008), mounted by `create_app` only with `MCP_ENABLED`, so with it off no `mcp` module loads. Low-level `mcp` SDK `Server`: advertises each exposed domain's `tool_definitions` as they are and runs them through the domain's dispatcher (documents bound per call to the caller's `RequestIdentity`); document pages and the CDO schema as resources, domain system prompts as prompts. jwt mode plugs `auth.validate_token` into the SDK's bearer middleware and serves RFC 9728 metadata; dev mode trusts `X-User-Id`. `MCP_ENABLED_DOMAINS` narrows `ENABLED_DOMAINS`; `MCP_ALLOWED_HOSTS` extends the Host allowlist. How-to: `docs/procedures/mcp-server.md` |
| `src/sme_chatbot/api/auth.py` | `get_identity` dependency: `AUTH_MODE=dev` (optional `X-User-Id` header) or `jwt` (Entra ID bearer token, JWKS fetched lazily). Tools only ever see the resulting `RequestIdentity` |
| `src/sme_chatbot/api/access_map.py` | `ACCESS_MAP_FILE` (ADR 0009): each Entra app role grants `unrestricted: true` or lists of `customers`, `serials`, `categories`; a role's keys AND, a caller's roles OR, no mapped role = nothing. Parsed at startup (a bad file stops it) into `RequestIdentity.grants`, which `access_filter.build_where` turns into an `$or` clause. A restricted caller gets 403 / a tool error on domains that ignore the identity (`core/domains.honours_identity`) |
| `src/sme_chatbot/core/chat.py` | Framework-agnostic streaming chat loop (`stream_chat`), ported from the old `make_chat_fn`. **Do not change the loop logic without understanding tool call accumulation.** |
| `src/sme_chatbot/core/llm_api.py` | `LLM_API` switch: `chat_completions` (default) or `responses`. Adapts the `/v1/responses` stream into chat-completions-shaped chunks so `stream_chat`'s loop is the same on both |
| `src/sme_chatbot/core/domains.py` | `DomainConfig` registry — system prompt + tool definitions per domain (`sample_cdo`, `sample_manuals`, `documents`) |
| `src/sme_chatbot/config.py` | Single source of truth for env vars — mirrors `.env.example` |
| `src/sme_chatbot/local_models.py` | `get_embedder()`: the process's one embedding model, for the search tools and the ingestors. `Reranker`: the optional cross-encoder. Both on ONNX Runtime; calls are serialized. The vectors must keep matching `tests/fixtures/embedding/reference.json`, or every store needs reindexing. See ADR-0007 |
| `src/sme_chatbot/fetch_model.py` | CLI `sme-fetch-model`: embedding model from a pinned Hugging Face commit, checked by SHA-256, weights split into their own file, into `EMBEDDING_MODEL_DIR`. The Docker build runs it |
| `src/sme_chatbot/index_params.py` | Embedding model name and version, chunk size and overlap: what ingestion and search must agree on. Imports nothing, so neither side pulls in the other |
| `frontends/gradio_app.py` | Thin Gradio HTTP/SSE client of the backend — no imports from `sme_chatbot`, HTTP only. Its `Content-Security-Policy` keeps an answer from loading images or media from other servers: launch it through `launch_options()` |
| `src/sme_chatbot/tools/cdo_sql.py` | Read-only SQL executor: sanitizes input (only `SELECT`/`WITH`, blocks writes), opens SQLite in read-only mode, caps at 200 rows; stops a query after `MAX_QUERY_SECONDS` and limits value and result size (ADR-0002) |
| `src/sme_chatbot/tools/cdo_rag.py` | Chroma semantic search: lazy-loaded embedding model + persistent collection |
| `src/sme_chatbot/tools/manuals_rag.py` | Manual-specific RAG tool (separate Chroma collection) |
| `src/sme_chatbot/tools/docsvc_rag.py` | `search_documents` (hybrid dense + BM25, RRF-fused, optionally reranked by the `RERANKER_MODEL` cross-encoder) and `read_pages` over the DocumentService collection, with `access_filter.py`-built identity/scope filters; `resolve_serial` scopes a conversation to the matricola it names |
| `src/sme_chatbot/tools/lexical_index.py` | SQLite FTS5 keyword index over the same chunk ids (`sme-ingest-docsvc --build-lexical-index`). A recall aid only: hits are re-fetched from Chroma under the caller's `where`, which stays the access gate |
| `src/sme_chatbot/clients/docsvc.py` | DocumentService REST client (MSAL client-credentials, paging, presigned download) |
| `src/sme_chatbot/ingestion/ingest_docsvc.py` | DocumentService → ChromaDB ingestion pipeline; CLI entry point `sme-ingest-docsvc`; `--prune` removes documents no longer in DocumentService, each confirmed by id |
| `src/sme_chatbot/ingestion/ingest_s3.py` | S3-compatible bucket → the same collection (`source = S3_SOURCE_LABEL`); CLI `sme-ingest-s3`. Business keys from `x-amz-meta-*`, else `S3_KEY_PATTERN`; `--prune` removes vanished objects only after a complete listing. See `docs/procedures/s3-ingestion.md` and ADR-0006 |
| `src/sme_chatbot/clients/s3.py` | Read-only S3 client (`ListObjectsV2`/`HeadObject`/`GetObject`); downloads pinned to the listed version with `IfMatch`/`VersionId`; boto3 imported on first use |
| `src/sme_chatbot/ingestion/pipeline.py` | Write step shared by both ingestors: embed, add, stale-version delete, lexical-index sync; `refresh_metadata` brings an indexed document's access keys in line with its source on every run |
| `src/sme_chatbot/eval/` | Automated eval runner over `$EVAL_DATASETS_DIR/*-domande.csv`; CLI entry point `sme-chatbot-eval`. Pure scorers in `scoring.py` (no HTTP/Langfuse coupling, so a Langfuse harness can import them); run records land in `$EVAL_RESULTS_DIR`. Both default to a checkout of the private eval-data repo at `data/eval/` — the golden sets and run records are deployment data and are not in this repo. See `docs/procedures/running-evals.md`. `sme-chatbot-eval-retrieval` (`eval/retrieval.py`) ranks the gold page per question with no LLM, for retrieval changes. `sme-chatbot-eval-trend` (`eval/trend.py`) charts verdict shares and latency across all committed runs as one HTML page |
| `src/sme_chatbot/telemetry/setup.py` | Installs the global OTel meter/logger providers when `OTEL_METRICS_ENABLED` / `OTEL_LOGS_ENABLED` is on (never the tracer provider: that is Langfuse's). Imported only inside that branch of `create_app`, so with both off no SDK module loads. Exporter class by `OTEL_EXPORTER_OTLP_*PROTOCOL`; everything else from the standard `OTEL_*` env. Shutdown is bounded (`SHUTDOWN_TIMEOUT_S`) so a dead collector can't hold up a restart. Logs: the OTLP handler (from `opentelemetry-instrumentation-logging`) goes on root and, while they don't propagate, on `uvicorn` / `uvicorn.access` (re-attached at lifespan startup, after uvicorn's logging config); OpenTelemetry's own records never go to OTLP, and on stdout each exporter's warnings are rate-limited to one per 10 min |
| `src/sme_chatbot/telemetry/recorder.py` | What `stream_chat` (per LLM call and tool call, through `_TurnTimer`) and `api/main.py` (per request, with its outcome) report for metrics. `NullRecorder` (default, imports nothing) or `OtelRecorder` (only with `OTEL_METRICS_ENABLED`). Builds every label, checked against `names.py`'s allowlist; a model-invented tool name becomes `unknown`; a recording failure is logged once and never fails a chat |
| `src/sme_chatbot/telemetry/names.py` | Every exported metric name, unit, bucket layout and attribute key (issue #22), with the pinned GenAI semconv version in `SEMCONV_GENAI_VERSION`. Pure data, no OTel import. Names are fixed (`gen_ai.*`, `sme_chatbot.*`); a semconv bump means re-checking each entry against the new tag |
| `Dockerfile` | One hardened image per role: targets `backend` (last, so the default), `gradio`, `ingest`. `backend` and `ingest` share the model layer, kept identical between builds by fixed file dates: check its digest after changing that stage. `scripts/check_image.sh TARGET IMAGE` checks what must not be in an image, its size, and that it runs with the deployment restrictions; CI runs it on the three amd64 images. A release publishes them as `chatbotv2`, `chatbotv2-gradio` and `chatbotv2-ingest`. Compose (`CHATBOT_VERSION`) and the chart run each role from its own image |
| `charts/chatbotv2/` | Helm chart for Kubernetes: backend and Gradio Deployments, ConfigMap/Secret, the `/app/data` claim, an on-demand ingestion CronJob, optional Ingress. Render-time rules live in `templates/_helpers.tpl` (`chatbotv2.validate`), checked by `ci/test-render.sh`; CI in `.github/workflows/ci-helm.yml`. See `docs/procedures/kubernetes-deployment.md` |
| `alloy/client.alloy` | Grafana Alloy config for the opt-in `alloy` compose service (profile `observability`): ships this stack's container logs to the shared Loki at `LOKI_URL` under `job="chatbot"`, and receives chatbot-api's OTLP on `alloy:4317`/`4318` (metrics forwarded to `METRICS_OTLP_URL`, logs to the same Loki). See `docs/procedures/docker-deployment.md` "Shipping logs to Loki" and "Exporting metrics and logs over OTLP". Validate after edits: `docker run --rm -v "$PWD/alloy:/etc/alloy:ro" grafana/alloy:v1.20.1 validate /etc/alloy` |
| `db/schema.sql` | Normalized schema: `dim_*` lookup tables → `machine`, `"order"`, `container_sample`, `cap_sample` |
| `db/etl.py` | ETL pipeline (5 phases): Excel headers → dim tables → core tables, with `_get_or_insert` for dedup |
| `db/init_db.py` | One-shot DB initialization from schema.sql |
| `ingest_sample_cdo.py` | PDF/doc ingestion: chunking → `paraphrase-multilingual-MiniLM-L12-v2` embeddings → Chroma (untouched local-dir pipeline) |
| `ingest_sample_manuals.py` | Same, for the machine-manuals collection (untouched local-dir pipeline) |

## Data Model Highlights

### Three join keys across all tables
- **`matricola`** — stable machine identity (PK on `machine`, FK on orders, containers, caps)
- **`cdo_prodotto_principale`** — main product per order line
- **`codice_campione`** — container/cap sample code (PK on sample tables)

### SQL reserved word
The table `order` is a reserved keyword in SQLite — it is always quoted as `"order"` in ETL and tool code. **Do not remove the quotes.**

### Key dimensions
- `dim_machine_type`: Tipo codes (AL, EL, M, MB, SC, TS, TSI) → Italian labels
- `dim_model`: machine models
- `dim_product_category`: Product types (with cancelled flag)
- `dim_sector`: Mercantile sectors (M:M via `order_sector`)
- `dim_customer`, `dim_end_user`, `dim_buyer_ref`: Customer entities
- `dim_country` + continent

### Sample tables
- `container_sample`: Bottle/closure geometry specs (diameters, heights, widths)
- `cap_sample`: Cap/closure specs (heights, diameters, teeth count, neck finish)

## Environment Setup

### Required env vars

Copy `.env.example` to `.env` and fill in real values — it documents every
variable, grouped by component (LLM, backend auth, Chroma paths, Gradio
frontend, DocumentService ingestion, eval, logging, log shipping). At minimum, set
`LLM_BASE_URL`, `LLM_API_TOKEN`, `LLM_MODEL` for the backend to start.

### Dependency groups

`pyproject.toml` has one group per role: `backend`, `ingest` and `frontend`
(`retrieval` is shared by the first two), plus `etl` for `db/etl.py` and `dev`
for the tests. `uv sync` installs them all; for one role only, use
`uv sync --no-default-groups --group backend`. Add a package to the group of the
role that imports it. The backend must not import `ingestion/` or `clients/`, not
even inside a function: `tests/unit/test_role_dependencies.py` checks both.

### Startup (Docker Compose)

```bash
# Backend API (FastAPI) — http://localhost:8000
docker compose up chatbot-api

# Gradio frontend (thin HTTP/SSE client of the backend) — http://localhost:7860
docker compose up chatbot-gradio

# Both
docker compose up

# Ingestion, on request (profile "ingest")
docker compose run --rm chatbot-ingest sme-ingest-docsvc --limit 5
```

### Startup (local, with uv)

```bash
uv sync
uv run sme-fetch-model               # embedding model -> data/models/ (once)
uv run python -m db.init_db          # create DB schema
uv run python -m db.etl              # load data (requires Excel files in data/input/CDO/)
uv run python ingest_sample_cdo.py       # populate the CDO vector store
uv run python ingest_sample_manuals.py   # populate the manuals vector store
uv run sme-chatbot-api              # FastAPI backend on :8000
uv run python frontends/gradio_app.py    # Gradio UI on :7860 (separate terminal)
uv run sme-ingest-docsvc --limit 5  # optional: populate the "documents" domain from DocumentService
uv run sme-ingest-s3 --dry-run      # optional: preview indexing an S3-compatible bucket (S3_* in .env)
```

### Pre-seed DB with sample data

```bash
# There are shell scripts to import pre-downloaded samples:
bash scripts/import_sample_cdo.sh
bash scripts/import_sample_manuals.sh
```

## Testing

```bash
uv run pytest tests/unit tests/backend_api -v   # new stack: no network/LLM/creds required
uv run pytest tests/ -v                         # everything, including the read-only API suites
```

`tests/unit/` and `tests/backend_api/` cover the `src/sme_chatbot` core loop, access filter, DocSvc client, ingestion, and the FastAPI endpoint (fake LLM, no network). They also cover the
eval runner (`test_eval_dataset.py`, `test_eval_scoring.py`, `test_eval_report.py`,
`test_eval_runner.py`) — the scoring suite is the load-bearing one: it pins the
chapter-reference/matricola filters that keep `anchor_recall` from scoring
answers against their own cross-references. The eval tests run on the synthetic set in
`tests/fixtures/eval/`. Oracles on a real golden set belong to the deployment that owns
it, not to this repo.

## Linting

The Super-Linter workflow lints the **whole codebase** on every PR and push to
the default branch (the workflow triggers on `main` and `dev-v2`, so either
name works), not just the files a PR touched — so a red Lint job is about the repo's real state, never an accident
of which files you happened to open. Keep it green.

Python lint is pinned by the repo-root `.ruff.toml`, which CI reads too
(`PYTHON_RUFF_CONFIG_FILE` in `.github/workflows/super-linter.yml`). Reproduce
the gate exactly, with no Docker:

```bash
uvx ruff check .          # same config CI uses; add --fix for the autofixable ones
```

That file also records *why* each rule group is on and why `BLE001` is
deliberately off. Change the rule set there, not per-file with `# noqa` —
`RUF100` is enabled, so a `noqa` that suppresses nothing is itself an error.

In the workflows, pin every action to a commit SHA with its version in a
comment (`uses: actions/checkout@<sha> # v7.0.1`); Dependabot updates both.

To reproduce the non-Python linters (markdown, shellcheck, JSON, hadolint,
actionlint, gitleaks), run the pinned image over a clean checkout:

```bash
git archive HEAD | tar -x -C /tmp/lintall && cd /tmp/lintall && git init -q -b main . \
  && git add -A && git commit -qm base
docker run --rm -e RUN_LOCAL=true -e VALIDATE_ALL_CODEBASE=true -e DEFAULT_BRANCH=main \
  -e PYTHON_RUFF_CONFIG_FILE=../../.ruff.toml \
  -e VALIDATE_GITLEAKS=true -e VALIDATE_PYTHON_RUFF=true -e VALIDATE_YAML=true \
  -e VALIDATE_JSON=true -e VALIDATE_MARKDOWN=true -e VALIDATE_BASH=true \
  -e VALIDATE_BASH_EXEC=true -e VALIDATE_DOCKERFILE_HADOLINT=true \
  -e VALIDATE_GITHUB_ACTIONS=true -e VALIDATE_ENV=true \
  -v /tmp/lintall:/tmp/lint ghcr.io/super-linter/super-linter:v8.7.0
```

## Current State & Todo

See `TODO.md`:
- [x] Backend/frontend split + DocumentService ingestion — see `docs/specs/2026-07-02-backend-split-and-docsvc-ingestion-plan.md` (implemented)

## Coding Patterns to Follow

1. **Lazy loading** — The embedding model (`local_models.get_embedder()`) and Chroma clients are loaded on first tool call, not at import time (`_ensure_loaded()` pattern in `cdo_rag.py`). The FastAPI app follows the same rule: the OpenAI client in `api/main.py` is a lazily-constructed module-level singleton, never built at import time. Keep this for fast imports.
   The opt-in startup warm-up (`RETRIEVAL_WARMUP`, `tools/warmup.py`) runs after import,
   in a background thread, and goes through the same locked `_ensure_loaded()`.

2. **Read-only SQL guard** — The SQL tool uses two layers of defense: regex sanitization (`_is_safe()`) and SQLite URI mode `file:db?mode=ro`. Never bypass or weaken either layer.

3. **Streaming tool dispatch** — `core/chat.py`'s `stream_chat()` accumulates streaming tool-call fragments across chunks (not just final tokens), yielding `ChatEvent`s (`TokenEvent`, `ToolCallEvent`, `ToolResultEvent`, `DoneEvent`, `ErrorEvent`) rather than cumulative strings. Tool arguments arrive in pieces. Do not revert to the old two-phase design.

4. **Thinking block stripping** — Qwen3 chain-of-thought is stripped before yielding tokens; because the loop now yields deltas (not the cumulative string), stripping buffers inside an open `<think>` block until it closes rather than regexing the whole string at once.

5. **Documents domain identity is configurable** — `DOCUMENTS_DOMAIN_KEY` (default `documents`), `DOCUMENTS_DOMAIN_TITLE` and `DOCUMENTS_SYSTEM_PROMPT_FILE` rename the domain and replace its system prompt without forking (`build_documents_domain` in `core/domains.py`). Never hard-code the key `"documents"`; use `config.DOCUMENTS_DOMAIN_KEY`.
6. **Italian terminology** — Column names, type codes, and domain vocabulary are Italian. `matricola`, `cdo_esportata`, `codice_campione` etc. are proper nouns in the domain. Do not translate them or rename columns without updating ALL ETL mappings.

6. **Data path convention** — All data lives under `data/`:
   - `data/cdo.db` — SQLite database
   - `data/chroma_cdo_db/` — Chroma vector store (CDO domain)
   - `data/chroma_manuals_db/` — Chroma vector store (manuals domain)
   - `data/chroma_docsvc_db/` — Chroma vector store (documents domain, from DocumentService)
   - `data/models/` — embedding model (`sme-fetch-model`), and a reranker if you download one
   - `data/input/CDO/` — Source Excel files for ETL
   - `data/eval/` — checkout of the private eval repo (golden sets in `datasets/`, run records in `results/`)

## Working Method

`docs/operating-manual.md` is the working method for this project: read the real request, decompose along verification lines, spend effort where the risk lives, re-derive instead of recognize, label guesses, attack the conclusion, verdict-first communication. Its most-used procedures are available as project slash commands in `.claude/commands/`:

| Command | When to run it | Manual section |
| --------- | ---------------- | ---------------- |
| `/risk-map` | At the start of a non-trivial task, before spreading effort | §3 |
| `/decompose` | When a problem is too big to verify in one piece | §2 |
| `/verify-claim` | Whenever a conclusion rests on one load-bearing claim | §4 |
| `/attack` | After reaching a conclusion, before delivering it | §6 |
| `/self-test` | Before sending any substantial answer | final section |

## Releasing

Follow `docs/procedures/release-chatbot.md`. A release is not done until its
notes on GitHub start with **Highlights**: the version's whole section of
`CHANGELOG.md`. The workflow writes them with
`scripts/release_notes_highlights.py`, and stops a stable release whose version
has no section, so turn `## Unreleased` into `## X.Y.Z — YYYY-MM-DD` before
tagging.

Compare the notes with the previous release before calling it complete. If the
highlights are missing, run that script by hand. Claude Code cloud sessions
can't edit releases (`403`): there, prepare the full notes with `--print` and
ask the user to save them.

## Relevant Documents

`docs/README.md` is the index of all documentation, organized as:
`docs/specs/` (specs and contracts referenced from code — paths are stable,
do not move), `docs/adr/` (Architecture Decision Records),
`docs/procedures/` (up-to-date how-tos). Proposals and analyses live in
GitHub issues.

- `docs/specs/2026-07-02-backend-split-and-docsvc-ingestion-plan.md` — Backend/frontend split + DocSvc ingestion implementation plan (implemented; see WP1–WP9)
- `docs/procedures/docker-deployment.md` — Deployment details
- `docs/procedures/s3-ingestion.md` — index an S3-compatible bucket with `sme-ingest-s3`
- `docs/procedures/release-chatbot.md` — Release runbook: cutting a release, pulling the published image, GHCR auth. A release is triggered by *pushing* the `chatbotv2/v*` tag — a tag left local produces no Release and no image; verify with `git ls-remote --tags origin`
- `docs/procedures/running-evals.md` — run the golden eval question sets with `sme-chatbot-eval` and read the report
- `docs/procedures/mcp-server.md` — enable the MCP endpoint, connect a client, and the jwt/Entra and ingress setup
