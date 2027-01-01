# Changelog

Release notes for `chatbotv2/v*` releases. Each release is also listed on the
[GitHub Releases page](https://github.com/B-AROL-O/chatbot-v2/releases).

## Unreleased

- `ACCESS_MAP_FILE` (jwt mode): the token's Entra app roles decide which
  documents a caller reads, in chat and over MCP. A YAML file maps each role to
  the whole library (`unrestricted: true`) or to lists of `customers`, `serials`
  and `categories`; a caller's roles add up, and a token with no mapped role
  reads nothing. A caller whose roles restrict them gets `403` on the
  `sample_cdo` and `sample_manuals` domains, which ignore the roles. A file that
  does not parse stops the API. Without the file nothing changes, and the API
  warns at startup. See `docs/procedures/api-reference.md` and ADR 0009 (#107)
- Helm chart 0.8.0: `accessMap` holds the map and mounts it as
  `ACCESS_MAP_FILE`; the install notes warn in jwt mode without one

## 2.8.0 — 2027-01-01

The first release of 2027: SME Chatbot now serves MCP clients, so assistants and
agents that speak MCP can search the same documents as the chat, under the same
access rules.

New settings are off by default: with `MCP_ENABLED=false` the backend behaves as
in 2.7.0. Nothing needs reindexing, and there is no step to take when upgrading.

- `MCP_ENABLED`: the backend serves its retrieval tools to MCP clients at `/mcp`.
  Clients can call each domain's tools, read a page of a library document
  (`docsvc://documents/{filename}/page/{page}`) and the CDO schema
  (`cdo://schema`) as resources, and get each domain's system prompt as a
  prompt. The endpoint uses the chat endpoint's authentication: in `jwt` mode
  it needs a bearer token and `MCP_RESOURCE_URL`, and `JWT_REQUIRED_ROLE` and
  `REQUIRE_SCOPE` apply. Documents are filtered by the caller's identity, as in
  chat. `MCP_ENABLED_DOMAINS` serves fewer domains than `ENABLED_DOMAINS`, and
  requests for a host not in `MCP_ALLOWED_HOSTS` (localhost is always allowed)
  get `421`. See `docs/procedures/mcp-server.md` and ADR 0008
- MCP requests and tool calls are counted in the OTLP metrics
  (`sme_chatbot.mcp.requests`, `sme_chatbot.mcp.request.duration`,
  `gen_ai.execute_tool.duration`) and, with `LANGFUSE_ENABLED`, traced in
  Langfuse
- Helm chart 0.7.0: with `config.MCP_ENABLED`, the chart refuses to render in `jwt`
  mode without `config.MCP_RESOURCE_URL`, or when an ingress host routed to the
  backend is missing from `config.MCP_ALLOWED_HOSTS`. `values.yaml` shows the
  MCP settings and the ingress paths for `/mcp` and its OAuth metadata
- For maintainers: the release workflow's version check sorts a pre-release
  before its release, so `2.8.0` is accepted after `2.8.0-rc.1` (#97)
- New dependency: `mcp`, imported only with `MCP_ENABLED`. Dependency updates:
  openai 3.76.1, fastapi 0.168.5, boto3 1.45.8

## 2.7.0 — 2026-12-26

There is now one image per role instead of one for everything. The data stays as
it is: nothing needs reindexing. The entries marked "Changed" can affect an
existing deployment: read them before upgrading.

When you upgrade with Docker Compose:

1. Copy the new `docker-compose.yml` to every host.
2. If `.env` sets `CHATBOT_IMAGE=ghcr.io/b-arol-o/chatbotv2:<version>`, replace that
   line with `CHATBOT_VERSION=2.7.0`. `CHATBOT_IMAGE` now sets the backend's image
   only.
3. Run `docker compose pull`, then `docker compose up -d`.
4. In your cron jobs and scripts, run ingestion with `chatbot-ingest` instead of
   `chatbot-api`: `docker compose run --rm chatbot-ingest sme-ingest-docsvc`. On the
   backend's image it stops with `No module named 'pymupdf4llm'`.

With the Helm chart: set `image.tag` to `2.7.0`. Chart 0.6.0 deploys the pre-release
2.7.0-rc.1 by default, and refuses 2.6.0 and older. If you set `image.repository`, set
`gradio.image.repository` and `ingestion.image.repository` too.

If you run the images yourself, with `docker run` or another tool: use
`chatbotv2-gradio` for the Gradio frontend and `chatbotv2-ingest` for ingestion.
`chatbotv2` has only the backend.

In every case:

- If you set `RERANKER_MODEL`, point it at a model in ONNX format. For
  `BAAI/bge-reranker-v2-m3`, use `onnx-community/bge-reranker-v2-m3-ONNX` and
  download it again. Until you do, search works without reranking and logs a
  warning
- If you run without Docker, run `uv run sme-fetch-model` once. The backend and
  the ingestors no longer download the embedding model on first use

Changes:

- Changed: the embedding model and the reranker run on ONNX Runtime, and PyTorch
  is gone. The vectors are the same, so nothing needs reindexing. The backend loads
  the embedding model once instead of once per domain. On a small test store, it uses
  about 570 MB of memory after a search instead of 1,330 MB, and the first search takes
  1.3 s instead of 7 s. Embedding during ingestion is slower: 1.9 s instead of 1.4 s
  for 100 chunks (#81)
- The images no longer contain the test packages (`pytest`, `respx`, ...) nor the
  Kubernetes client that `chromadb` asks for, which local stores don't use (#80)
- Changed: the `Dockerfile` builds one image per role: `backend` (the default),
  `gradio` and `ingest`. None has pip or setuid programs, the application can't change
  its own code, and all run with a read-only file system (#82)
- Changed: a release publishes three images with the same version.
  `ghcr.io/b-arol-o/chatbotv2` is now the backend only; the Gradio frontend is
  `chatbotv2-gradio` and the ingestion commands are in `chatbotv2-ingest`. A host that
  runs all three needs 2.8 GB of disk for them instead of 3.9 GB (#84)
- Changed: Docker Compose runs each role from its own image, with a read-only file
  system and no capabilities. `CHATBOT_VERSION` sets the version of all three. The new
  `chatbot-ingest` service runs ingestion on request. The backend no longer gets the
  DocumentService and S3 credentials, nor the ingestor the LLM token (#83)
- Helm chart 0.6.0: the same split. `gradio.image` and `ingestion.image` replace
  the frontend's and the ingestor's image, and `image.tag` still sets the version of all.
  It refuses the versions up to 2.6.0, which have one image (#83)
- Fixed in the Docker guide: stop the backend before you ingest. One that is running
  keeps searching the vectors it has loaded: until it restarts, it finds the new
  documents at best by keyword (#85)
- For developers: `pyproject.toml` has one dependency group per role (`backend`,
  `ingest`, `frontend`). `uv sync` still installs everything (#80)
- For maintainers: the release notes start with the version's section of this file, and
  a stable release stops without one (#88)

## 2.6.0 — 2026-12-25

New settings are off by default. The entries marked "Changed" can affect an
existing deployment: read them before upgrading.

When you upgrade:

1. To use the Gradio login, deploy the 2.6.0 image first. An older image
   ignores the login settings and serves the page to anyone, also with the new
   `docker-compose.yml`. Helm chart 0.5.0 still deploys 2.5.0 by default: set
   `image.tag` to `2.6.0`. It refuses `gradio.auth` with an image tagged 2.5.0
   or older, but can't check a tag that is not a version, such as `latest`.
2. With Docker Compose, copy the new `docker-compose.yml` to every host that
   keeps its own copy. The old one does not pass the login to the frontend.
3. If you set `CHATBOT_SHARE=true`, set the login too, or the frontend does not
   start.

- `GRADIO_AUTH_USERNAME` and `GRADIO_AUTH_PASSWORD`: a login page in front of
  the Gradio frontend. One username and password shared by everyone, with no
  lockout after failed tries: a basic gate, not a login per user. Use a long
  random password, and TLS in front of it
- Changed: with `CHATBOT_SHARE=true` the frontend refuses to start without that
  login. The public `gradio.live` link was open to anyone who had it
- Helm chart 0.5.0: `gradio.auth` sets the login. The password sits in a Secret
  of its own, which the backend never reads. The Gradio probes check `/`
  instead of `/config`, which answers `401` once a login is set. With a login,
  `gradio.replicaCount` must stay 1
- `RERANKER_MODEL`: a cross-encoder that reorders the results of
  `search_documents`. It never adds a result, so what the user may see does not
  change. It takes seconds per search on a CPU, and the model is not in the
  Docker image. `GET /config` reports `reranker` and `reranker_status`. See
  `docs/procedures/docker-deployment.md`
- Fixed: a search for a serial number that the model sends as a number instead
  of text no longer fails
- Fixed: when the user leaves in the middle of an answer, the backend stops the
  LLM call. It used to run to the end
- Changed: `scripts/eval_chatbot.sh` has no default question set. Pass
  `--dataset` or set `EVAL_DATASET`
- `sme-chatbot-eval-retrieval` adds a `reranked` column when `RERANKER_MODEL` is
  set. Its `hybrid` column now always uses as many candidates as the backend
  does, so with a `--depth` other than 20 it can differ from earlier runs
- `sme-chatbot-eval-trend` shows the reranker of each run, with its status when
  it was not ready
- Dependency updates: torch 2.16.0, fastapi 0.168.3, uvicorn 0.58.0,
  sse-starlette 4.0.1

## 2.5.0 — 2026-12-24

Mostly security fixes. The entries marked "Changed" can affect an existing
deployment: read them before upgrading.

When you upgrade:

1. With Docker Compose, copy the new `docker-compose.yml` to every host that
   keeps its own copy.
2. Without Docker, if you reach `sme-chatbot-api` from another machine, set
   `API_HOST=0.0.0.0`, with `AUTH_MODE=jwt` or an authenticating proxy.
3. Run `sme-ingest-docsvc` once without filters or `--limit` (and
   `sme-ingest-s3` if you use it), so that documents already indexed get their
   current access data. `--dry-run` lists what would change.

- Changed: `REQUIRE_SCOPE=true` with an empty `ENABLED_DOMAINS` serves only the
  documents domain. The sample domains ignore the request's scope, so they
  answered callers who may see nothing. Name them in `ENABLED_DOMAINS` to
  serve them anyway; the API then logs a warning
- Fixed: each ingestion run updates the metadata of documents already indexed,
  so one moved to another machine is no longer visible to the old one. This
  covers DocumentService tags and metadata, and S3 user metadata changed on an
  unversioned bucket. Nothing is downloaded or embedded again
- Fixed: a document that DocumentService marks deleted is removed from the
  collection and the keyword index. It used to stay searchable
- `sme-ingest-docsvc --prune` also removes the documents that DocumentService
  no longer lists, after checking each one by its id. It is refused without a
  complete listing, or when the listing has none of the indexed documents
  (`--allow-empty-prune` overrides that). See
  `docs/procedures/docsvc-ingestion.md`
- Changed: a DocumentService document's `metadata` can no longer set `serial`,
  which comes from its tags only, nor a key the pipeline sets (`document_id`,
  `source`, `filename`, ...)
- Fixed: a SQL query of the `sample_cdo` domain stops after 3 seconds, and its
  values and result are limited in size. An endless one used to hold a worker
  thread for good
- Changed: a `POST /chat/message` is limited in size: `message` to 20,000
  characters, `history` to 500 turns and 400,000 characters (`422`), the whole
  body to 4 MiB (`413`). The Gradio frontend tells the user to shorten the
  question or start a new conversation. See `docs/procedures/api-reference.md`
- Changed: `sme-chatbot-api` listens on `127.0.0.1` by default instead of every
  interface, because `AUTH_MODE` defaults to `dev`. `API_HOST` sets the address.
  The Docker image and `docker-compose.yml` set it to `0.0.0.0`, so containers
  work as before
- Fixed: the Gradio page no longer loads images, audio or video from other
  servers, which an answer built from a malicious document could use to send
  the conversation out. Other clients that render answers need the same
- Fixed: `sme-ingest-docsvc` no longer writes the signed download URLs to its
  log, nor to the message of a failed download
- Changed: in `jwt` mode, a token without an expiry (`exp`), which was accepted
  for good, is refused, and so is one issued in the future. A malformed time or
  audience claim gets `401` instead of `500`. Tokens are now checked with PyJWT
  instead of python-jose, which has a known forgery flaw without a fix
  (CVE-2026-85394; this API refused such tokens already)
- Changed: `/docs`, `/redoc` and `/openapi.json`, which take no token, are
  served only with `AUTH_MODE=dev`. In `jwt` mode they answer `404`
- Changed: Docker Compose passes `chatbot-gradio` only the settings it uses,
  instead of every variable in `.env`, secrets included. If your frontend
  relies on another variable, add it to the list in `docker-compose.yml`
- Fixed: `search_documents` writes the customer's name to the log at `DEBUG`
  only. A search that found nothing for a customer used to log it at `INFO`
- Changed (Helm chart 0.4.0): `api.service.type` other than `ClusterIP` is
  refused unless `AUTH_MODE` is `jwt`, like an ingress to the api. The install
  notes warn when the Gradio Service is reachable from outside the cluster
- `search_documents` finds a customer under every stored spelling: its
  `customer` filter ignores case, punctuation and legal forms (LLC, S.p.A.,
  ...) and accepts a short form of the name. It used to need the exact stored
  name. When nothing matches, the search runs again without that filter and
  tells the model so. What the user may see does not change (#75)
- The guide to viewing the SQLite files no longer opens the viewers, which have
  no login, to the network. See `docs/procedures/viewing-sqlite-files.md`
- The release workflow gives write access only to the jobs that publish, and
  every GitHub action is pinned to a commit
- Dependency updates: openai 3.74.1, gradio 6.34.0, boto3 1.45.5, pymupdf 2.3,
  opentelemetry-exporter-otlp-proto-http 1.46.2. Security updates: pillow
  13.0.0 and filelock 4.7.0

## 2.4.0 — 2026-12-21

New settings are off by default. One default changed: Docker Compose now
publishes its ports on loopback only (see below).

- `sme-ingest-s3`: indexes the PDF/DOCX/DOC files of an S3-compatible bucket
  (Cubbit DS3, MinIO, AWS S3) into the documents domain, next to
  DocumentService, under the same access rules. Machine and category keys
  come from the objects' metadata or their folder layout; an object whose
  metadata contradicts its folder is skipped. `--prune` removes deleted
  files. Configured with `S3_*`; use a read-only key and a verified
  `https://` endpoint (an `http://` endpoint or `S3_VERIFY_SSL=false` logs a
  warning). See `docs/procedures/s3-ingestion.md`
- Helm chart 0.3.0: `ingestion.command: ["sme-ingest-s3"]` runs the S3
  ingestor instead of `sme-ingest-docsvc`; `S3_ACCESS_KEY_ID` and
  `S3_SECRET_ACCESS_KEY` are accepted only from the Secret
- Changed: Docker Compose publishes the API and Gradio ports on
  `127.0.0.1` only. With `AUTH_MODE=dev` (the `.env.example` default) the API
  serves every document to anyone who can reach it, and Gradio has no login.
  Set `CHATBOT_BIND_ADDRESS=0.0.0.0` to expose them again, together with
  `AUTH_MODE=jwt` or an authenticating proxy
- Fixed: unexpected errors no longer send raw exception text (file paths,
  internal hostnames, the LLM endpoint's error body) to the client. The
  client gets a fixed message with a short reference, and the full error is
  logged under it
- Fixed: `read_pages` selects a document by its `document_id`, so two
  documents with the same filename (an S3 object and a DocumentService file,
  or one manual per machine) are no longer read as one. A call with only a
  `filename` still works when one visible document has it; when several do,
  it reads nothing and lists them (#63)
- Dependency updates: openai 3.68.0, fastapi 0.168.0, uvicorn 0.56.0,
  msal 1.40.0

## 2.3.0 — 2026-12-13

New settings default to the 2.2.1 behaviour.

- Changed: `AUTH_MODE` fails closed. An unknown value stops the API at
  startup instead of running in `dev` mode, and `jwt` mode needs
  `JWT_AUDIENCE` and a GUID `JWT_TENANT_ID`
- `JWT_REQUIRED_ROLE`: in `jwt` mode, only a token whose `roles` claim
  contains this app role is served; a valid token without it gets `403`.
  Without it, any app or user of the tenant holding a token for the audience
  is accepted, and the API now warns about that at startup
- `ENABLED_DOMAINS`: comma-separated domain keys to serve; empty (the
  default) serves all of them. A domain left out is not listed by
  `GET /health` and gets `422` on `POST /chat/message`; a key that names no
  domain stops the API at startup

## 2.2.1 — 2026-12-09

- The GitHub Release now ends with a **Container image** section: the image
  tag, the `docker pull` command and the multi-platform digest
- Dependency updates: openai 3.65.0, uvicorn 0.55.0

## 2.2.0 — 2026-12-05

All new settings are off by default.

- Helm chart for Kubernetes in `charts/chatbotv2/`: the backend, the optional
  Gradio frontend, settings and secrets, the data volume, on-demand ingestion
  and an optional Ingress. See `docs/procedures/kubernetes-deployment.md`
- OpenTelemetry export, opt-in: `OTEL_METRICS_ENABLED` pushes metrics over OTLP
  (the `gen_ai.*` semantic conventions and `sme_chatbot.*`), and
  `OTEL_LOGS_ENABLED` sends the log records too. Any collector works through
  the standard `OTEL_*` settings. In Docker Compose the Alloy service
  (profile `observability`) receives OTLP and forwards metrics to
  `METRICS_OTLP_URL`
- Token usage: the `done` event's `usage` reports `input_tokens` and
  `output_tokens` for the turn and for each LLM call, when the LLM server
  reports them, and eval reports record them
- Changed: conversation content (user messages, answers, and the tools'
  arguments such as search queries and SQL) is logged at DEBUG only, no longer
  at INFO
- Fix: `GET /health` answers at once when the backend is busy. It used to wait
  for a worker thread behind the running chats, long enough under load for a
  Kubernetes liveness probe to restart the pod

## 2.1.0 — 2026-12-05

All new settings default to the 2.0.0 behaviour.

- Configurable documents domain: `DOCUMENTS_DOMAIN_KEY`,
  `DOCUMENTS_DOMAIN_TITLE` and `DOCUMENTS_SYSTEM_PROMPT_FILE` rename the domain
  and replace its system prompt without a fork
- Per-request machine scope: `POST /chat/message` accepts an optional
  `scope: {"machines": [...]}` that restricts document retrieval to those
  serials (case-insensitive, at most 10,000). Serials outside the scope are
  never looked up, so a reply cannot reveal that another machine exists.
  `REQUIRE_SCOPE=true` makes a request without a scope see no documents
- `GRADIO_TITLE` sets the Gradio page title (default: "SME Chatbot")
- Eval: rubric rows can set `judge_required`, and the CLI warns about items no
  check can decide
- Fix: streamed chat completions request token usage, so tracing records tokens
  and cost
- Fix: a stray number in a follow-up question (a quantity, a part code) no
  longer unbinds the machine named earlier in the conversation
- Fix (eval): a dashed range in an answer (`15–40 °C`, `1-2 mm`) is read as two
  numbers
- Dependency updates: openai 3.60.0, httpx 0.29.0, pymupdf 2.2,
  sse-starlette 3.7.1

## 2.0.0 — 2026-11-29

First public release. Earlier versions were developed in a private repository,
and their history is not carried over.

- FastAPI backend with one streaming chat endpoint (`POST /chat/message`, SSE),
  and a thin Gradio client over HTTP
- Three data domains: CDO records (read-only SQL + semantic search), machine
  manuals, and a DocumentService library with hybrid dense + BM25 retrieval and
  query-time access filtering
- The tool calls of one round run concurrently (`CHAT_TOOL_CONCURRENCY`)
- Automated eval runner (`sme-chatbot-eval`) and retrieval benchmark
  (`sme-chatbot-eval-retrieval`) for golden question sets
- Docker images for `linux/amd64` and `linux/arm64`, with optional log shipping
  to Loki through Grafana Alloy
