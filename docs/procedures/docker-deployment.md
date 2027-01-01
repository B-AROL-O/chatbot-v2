# Docker Deployment

How to run the sme-chatbot stack as Docker containers using the
`docker-compose.yml` at the project root.

Each role runs from its own image, built by the root `Dockerfile` (multi-stage,
`uv`-based, CPU-only) and published with every release after 2.6.0. Up to 2.6.0
one image ran every role: see [Upgrading or rolling back](#upgrading-or-rolling-back).

---

## Services

| Service | Image | Entry point | Host port |
| --- | --- | --- | --- |
| `chatbot-api` | `chatbotv2` | `sme-chatbot-api` (FastAPI backend: `/health`, `/config`, `/chat/message`) | 8000 |
| `chatbot-gradio` | `chatbotv2-gradio` | `frontends/gradio_app.py` (HTTP/SSE client of `chatbot-api`) | 7860 |
| `chatbot-ingest` | `chatbotv2-ingest` | `sme-ingest-docsvc`, `sme-ingest-s3`; only on request, see [Running ingestion](#running-ingestion-no-source-checkout-needed) | none |

The images are under `ghcr.io/b-arol-o/`. `CHATBOT_VERSION` in `.env` sets the
version of all three (default `latest`). `CHATBOT_IMAGE`, `CHATBOT_GRADIO_IMAGE` and
`CHATBOT_INGEST_IMAGE` each replace one image, tag included.

The three services run with a read-only file system, no Linux capabilities and
`no-new-privileges`. They can write only to `/tmp` and, for the backend and the
ingestor, to `./data`.

`chatbot-gradio` talks to `chatbot-api` over the compose network at
`http://chatbot-api:8000` (set via `CHATBOT_API_URL` in `docker-compose.yml`).

A future portal-side proxy (a .NET web portal calling `chatbot-api`
directly) is not implemented in this compose file — see
`docs/adr/0001-backend-owns-chat-logic-frontends-are-thin-clients.md`.

---

## Prerequisites

| Tool | Check |
| --- | --- |
| Docker Engine ≥ 24 | `docker --version` |
| Docker Compose plugin | `docker compose version` |

---

## Step 1 — Populate `data/`

Both containers mount `./data` at runtime; the directory must exist and be
populated **before** you start the containers.

Run the ETL and ingest scripts once from the project root (inside the dev
container or any Python ≥ 3.13 environment with `uv` — `requires-python` is
`>=3.13` and `.python-version`/CI use 3.13, while the image itself runs on
`python:3.14-slim`):

```bash
# Download the embedding model (about 480 MB) for the ingest scripts below;
# the image has its own copy
uv run sme-fetch-model

# Build the SQLite database
uv run python db/init_db.py
uv run python db/etl.py

# Build the Documents vector store from the DocumentService API (the happy path)
uv run sme-ingest-docsvc --limit 5
```

`ingest_sample_cdo.py` and `ingest_sample_manuals.py` are optional, legacy
local-directory pipelines for developers who don't have valid DocumentService
credentials:

```bash
# Optional: build the CDO vector store from local files (needs data/input/CDO/)
uv run python ingest_sample_cdo.py

# Optional: build the Manuals vector store from local files (needs data/input/manuals/)
uv run python ingest_sample_manuals.py
```

After this, `data/` should contain:

```text
data/
├── cdo.db
├── chroma_docsvc_db/          # from sme-ingest-docsvc
├── chroma_cdo_db/             # only if ingest_sample_cdo.py was run
└── chroma_manuals_db/         # only if ingest_sample_manuals.py was run
```

The containers run as the unprivileged user `app`, **uid/gid 1000**, not
root. The backend writes to `./data` (Chroma persists its collections there),
so the host directory must be writable by uid 1000:

```bash
sudo chown -R 1000:1000 data/
```

On most single-user Linux hosts and in the dev container the first user is
already uid 1000 (`id -u` to check), so there is nothing to do.

---

## Step 2 — Create `.env`

Copy the example file and fill in your credentials:

```bash
cp .env.example .env
# edit .env — set LLM_BASE_URL, LLM_API_TOKEN, LLM_MODEL at minimum
```

See `.env.example` for the full variable reference (LLM, backend auth, Chroma
paths, Gradio frontend, DocumentService ingestion, logging).

---

## Step 3 — Build the images

Skip this step to run the released images: `docker compose pull`.

The `Dockerfile` has one target per role:

| Target | Runs | Size | Memory |
| --- | --- | --- | --- |
| `backend` (the default) | `sme-chatbot-api` | 1.6 GB | 0.6 GB after a search |
| `gradio` | `frontends/gradio_app.py` | 0.6 GB | 0.2 GB |
| `ingest` | `sme-ingest-docsvc`, `sme-ingest-s3` | 1.9 GB | 0.9 GB at its peak, on a 20-page PDF |

Size is what `docker images` shows. Memory was measured with a store of 10,000
chunks and without a reranker: a larger store needs more, and so do larger PDFs.

`backend` and `ingest` share the layers with the embedding model. Each image
runs as uid 1000 and has no pip and no setuid programs.

Name your own images in `.env`, so that they don't take the names of the released
ones:

```bash
CHATBOT_IMAGE=chatbot-backend:local
CHATBOT_GRADIO_IMAGE=chatbot-gradio:local
CHATBOT_INGEST_IMAGE=chatbot-ingest:local
```

```bash
docker compose build                    # the backend and the frontend
docker compose build chatbot-ingest     # only to run ingestion
```

The build downloads the embedding model (`paraphrase-multilingual-MiniLM-L12-v2`,
about 480 MB) from Hugging Face into `/app/models/embedding`
(`EMBEDDING_MODEL_DIR`), at a pinned version and checked by SHA-256. It needs
`huggingface.co` and the host that redirects large files to, such as
`us.aws.cdn.hf.co`.

Hugging Face limits downloads without a login. If the build hits that limit,
pass a token as a build argument:

```bash
docker compose build --build-arg HF_TOKEN=hf_xxx
```

---

## Step 4 — Run

**One service only:**

```bash
docker compose up chatbot-api       # http://localhost:8000
docker compose up chatbot-gradio    # http://localhost:7860 (needs chatbot-api running)
```

**Both:**

```bash
docker compose up
```

Add `-d` to run in the background.

The backend's image declares a `HEALTHCHECK` that polls `GET /health` on port 8000, so
`docker compose ps` shows `chatbot-api` as `(healthy)` once it is serving.
`chatbot-gradio` declares `depends_on: condition: service_healthy`, so
`docker compose up` starts it only after the backend is healthy. Its own
healthcheck polls Gradio's `GET /` on :7860.
That endpoint answers even while the backend is down, so `(healthy)` there
means the frontend is up, not the backend.

---

## Stopping

```bash
docker compose down
```

---

## Port conflict

If something already occupies host port 8000 or 7860, find the owner:

```bash
ss -tlnp sport = :8000
```

Either stop that process or change the host-side port in `docker-compose.yml`:

```yaml
ports:
  - "${CHATBOT_BIND_ADDRESS:-127.0.0.1}:8001:8000"   # use 8001 on the host instead
```

Both ports are published on `127.0.0.1` only, so they are reachable from the
Docker host and not from the network. To reach them from another machine, set
`CHATBOT_BIND_ADDRESS=0.0.0.0` in `.env` — but only with `AUTH_MODE=jwt` or an
authenticating proxy in front: in dev mode the API answers anyone with every
document and the whole CDO database, and the Gradio UI has no login.

Inside its container the API listens on every interface (`API_HOST=0.0.0.0`,
set by the image and by `docker-compose.yml`), or the published port would not
reach it. Run without Docker, `sme-chatbot-api` listens on `127.0.0.1` unless
`API_HOST` says otherwise.

---

## Environment variables

`chatbot-api` and `chatbot-ingest` get every variable in `.env`, but
`docker-compose.yml` blanks the secrets that each does not use: the backend has no
DocumentService or S3 credentials, and the ingestor no LLM token. `chatbot-gradio`
gets only the variables listed for it there; its one secret is its own login
password. Add a line there if the frontend needs another. Key ones (full reference:
`.env.example`):

| Variable | Purpose |
| --- | --- |
| `LLM_BASE_URL` | OpenAI-compatible endpoint (e.g. Ollama, Azure OpenAI) |
| `LLM_API_TOKEN` | Bearer token for the LLM endpoint |
| `LLM_MODEL` | Model name (default `gpt-6-luna`; e.g. `qwen3.6:35b`) |
| `LLM_API` | `chat_completions` (default; `/v1/chat/completions`, needed for Ollama) or `responses` (`/v1/responses`, Azure OpenAI only). Set `responses` if Azure rejects tool calls with "Function tools with reasoning_effort are not supported ... in /v1/chat/completions". `LLM_SEED` is not sent on `responses` |
| `AUTH_MODE` | `dev` (default, no token, a warning at startup) or `jwt` (Entra ID bearer) — backend auth. Any other value stops the API at startup. With `jwt`, `JWT_AUDIENCE` (one or more comma-separated values) and `JWT_TENANT_ID` (the tenant's GUID) must be set, or the API does not start |
| `JWT_REQUIRED_ROLE` | jwt mode only. An app role the token's `roles` claim must contain; a valid token without it gets `403`. Empty (default) checks no role and logs a warning at startup: any app or user of the tenant that obtains a token for `JWT_AUDIENCE` is accepted. Set it to the role granted to the API's one client. A placeholder (`changeme`) stops the API at startup |
| `REQUIRE_SCOPE` | `false` (default) or `true`. When `true`, a `POST /chat/message` without a `scope` sees no documents in the documents domain, instead of the whole library. Turn it on where a trusted client always sends the user's machines; leave it off for the Gradio frontend and the eval runner, which send no scope. `true` also stops serving the sample domains, which ignore the scope, unless `ENABLED_DOMAINS` names them. See `docs/procedures/api-reference.md` |
| `ENABLED_DOMAINS` | Comma-separated domain keys to serve. Empty (default) serves all of them, the sample domains included, or only the documents domain when `REQUIRE_SCOPE=true`. A left-out domain is missing from `GET /health` and gets `422` on `POST /chat/message`; its store is not warmed. A key that names no domain stops the API at startup. **Set it wherever real users are**, to the documents domain's key alone: the `DOCUMENTS_DOMAIN_KEY` value, `documents` by default. The sample domains expose order data. `chatbot-gradio` reads it too, from the same `.env`, so its fallback list (used when `/health` can't be reached at startup) offers only served domains |
| `CHATBOT_API_URL` | Set automatically for `chatbot-gradio` in `docker-compose.yml` |
| `GRADIO_TITLE` | Page heading of the Gradio frontend, also used as the backend's name in its description line. Default `SME Chatbot`; blank means the default. Read at startup |
| `GRADIO_AUTH_USERNAME`, `GRADIO_AUTH_PASSWORD` | Login every visitor of the Gradio frontend must enter. Set both or neither; unset means no login. A basic gate, not a login per user: one password shared by everyone, with no lockout after failed tries, sent in clear over plain HTTP on :7860. Use a long random password and TLS in front of :7860, or keep `CHATBOT_SHARE` off wherever real data is served |
| `CHATBOT_SHARE` | `true` also publishes the frontend on a public `gradio.live` link. The frontend refuses to start with it unless the login above is set. Default `false` |
| `RETRIEVAL_WARMUP` | `off` (default), `on` or `full` — load the retrieval stores at startup instead of on the first request; see below |
| `RERANKER_MODEL` | Empty (default) = off. A cross-encoder that reranks search candidates in the documents domain; see below |
| `HF_TOKEN` | Hugging Face token. Not needed in a running container, which downloads nothing |
| `LOG_LEVEL` | Python log level — `INFO` (default) or `DEBUG`. `DEBUG` also logs each user message, answer and tool call (search queries, SQL); `INFO` never does |
| `OTEL_METRICS_ENABLED` / `OTEL_LOGS_ENABLED` | `false` (default). Export metrics / log records over OTLP; see [Exporting metrics and logs over OTLP](#exporting-metrics-and-logs-over-otlp) |
| `OTEL_EXPORTER_OTLP_*`, `OTEL_SERVICE_NAME`, `OTEL_RESOURCE_ATTRIBUTES`, `OTEL_METRIC_EXPORT_INTERVAL` | The standard OpenTelemetry SDK settings (endpoint, protocol, headers, TLS, timeout); `.env.example` lists them |

### Serving MCP clients (`MCP_ENABLED`)

Set `MCP_ENABLED=true` in `.env` and restart `chatbot-api`: MCP clients then
connect to `http://localhost:8000/mcp` (the published port). From another host,
add that host name to `MCP_ALLOWED_HOSTS`, or requests get `421`, and use
`AUTH_MODE=jwt`: dev mode lets anyone who reaches the port read the whole
library. See [`mcp-server.md`](mcp-server.md).

### Reranking search results (`RERANKER_MODEL`)

With a cross-encoder set, for example `onnx-community/bge-reranker-v2-m3-ONNX`, every
`search_documents` call scores its candidates (up to 40) against the query and
blends that order with the retrievers' order (reciprocal rank fusion, equal
weights). It only reorders candidates: the number of results and the access
rules do not change.

- **Format.** The model must have an ONNX file, `onnx/model.onnx` or
  `model.onnx`. `BAAI/bge-reranker-v2-m3` has none:
  `onnx-community/bge-reranker-v2-m3-ONNX` is the same model in that format.
- **Speed.** `bge-reranker-v2-m3` took about 40 s per search on 4 CPU threads, and 5
  to 6 s on 16 (measured on PyTorch, which was as fast as ONNX Runtime on 4).
  Searches are reranked one at a time, so concurrent requests queue. Measure it
  on your hardware before turning it on.
- **The model is not in the image**, and the image runs with
  `HF_HUB_OFFLINE=1`, so a model id does not load there. Download the model
  (about 2.3 GB) under the mounted `data/` and set its path:

  ```bash
  uvx --from huggingface_hub hf download onnx-community/bge-reranker-v2-m3-ONNX \
    config.json tokenizer.json onnx/model.onnx onnx/model.onnx_data \
    --local-dir data/models/bge-reranker-v2-m3
  # .env: RERANKER_MODEL=/app/data/models/bge-reranker-v2-m3
  ```

- **A smaller, faster version.** The repository also has an 8-bit file,
  `onnx/model_int8.onnx` (571 MB). It took 13 to 16 s per search instead of 39 to
  46 s on the same 4 threads, and 0.9 GB of memory instead of 1.6 GB, but it put some
  results in another order. To use it, download it in place of the two model files
  and rename it to `onnx/model.onnx`. Compare the two on your own questions with
  `sme-chatbot-eval-retrieval` first.

- **Loading runs in the background.** Until it ends, results keep the usual
  order. `RETRIEVAL_WARMUP=on` or `full` starts it at startup instead of on the
  first search.
- **If the model can't load or fails**, the backend logs a warning and returns
  results in the usual order. The same goes for a model that is not a reranker
  (a sequence-classification model with one label), such as an embedding model.
  After a failed load, restart to try again.
- `GET /config` reports `reranker` and `reranker_status`. Wait for `ready`
  before measuring with it.

`sme-chatbot-eval-retrieval` adds a `reranked` column when it is set.

### Warming up retrieval at startup (`RETRIEVAL_WARMUP`)

By default the embedding model and the Chroma stores load on the first
request, so the first question after every restart or release waits
minutes for them. `RETRIEVAL_WARMUP` does that work at startup instead, in a
background thread: `/health` answers at once, and a request that arrives
during the warm-up waits for the same load instead of starting a second one.

| Value | What it does |
| --- | --- |
| `off` (default) | Nothing; stores load on first use |
| `on` | Loads the model, opens the collections, runs one query of each kind |
| `full` | Reads the documents store's files (about 9.6 GB) into the OS page cache, then does `on` |

Measured on the full documents store (857k chunks) in a devcontainer after
dropping the page cache:

| | warm-up | 1st request setup | searches on the first questions |
| --- | --- | --- | --- |
| `off` | — | 233 s | 0.5–17.5 s |
| `on` | 237 s | 0.5 s | 0.5–15.7 s |
| `full` | 166 s | 0.1 s | 0.3–0.5 s |

Use `full` when the host has the RAM to keep the store cached next to the
LLM; otherwise use `on`. Follow progress with
`docker compose logs chatbot-api | grep warm-up`; the last line is
`warm-up (full) finished in … s`.

The image contains the embedding model and sets `HF_HUB_OFFLINE=1`: a running
container never calls huggingface.co.

---

## Useful commands

```bash
# Rebuild after source changes (data volume is preserved)
docker compose build --no-cache && docker compose up

# Tail logs from one service
docker compose logs -f chatbot-api

# Open a shell in a running container
docker compose exec chatbot-api bash

# Remove containers, networks, and local image
docker compose down --rmi local
```

---

## Running ingestion (no source checkout needed)

The `chatbotv2-ingest` image has `sme-ingest-docsvc`
(`src/sme_chatbot/ingestion/ingest_docsvc.py`) and `sme-ingest-s3` on its `PATH`.
This is the way to (re)populate `data/chroma_docsvc_db/` on a host that only has
`docker-compose.yml` + `.env`, such as the remote hosts in
[Deploying a release to a remote host](#deploying-a-release-to-a-remote-host-eg-deploy-host)
below. The backend's image can't ingest.

`chatbot-ingest` uses the same `./data` and `.env` as the backend. It is in the
`ingest` profile, so `docker compose up` does not start it and `docker compose pull`
does not download it; `docker compose run` does both when needed.

**Stop the backend first** if it is running: Chroma's on-disk store must not be
written by one process while another has it open. A backend left running keeps
searching the vectors it has loaded: until it restarts, it finds the new documents
at best by keyword. The chatbot can't answer while the backend is stopped, so plan
a long run for a quiet time.

```bash
docker compose stop chatbot-api

# one-off container: runs ingestion, then exits
docker compose run --rm chatbot-ingest sme-ingest-docsvc --limit 5

# rebuild the lexical (FTS5) index afterwards, same way
docker compose run --rm chatbot-ingest sme-ingest-docsvc --build-lexical-index

docker compose up -d
```

`run` uses the image already on the host. With `CHATBOT_VERSION` unset (`latest`),
get the current one first: `docker compose --profile ingest pull`.

Documents are downloaded to the container's `/tmp`, which is on disk and is removed
with the container (`--rm`).

With only the image itself (no compose file), wire the same volume/env-file
by hand:

```bash
docker run --rm \
  --read-only -v /tmp --cap-drop ALL --security-opt no-new-privileges \
  --env-file .env \
  -v "$(pwd)/data:/app/data" \
  ghcr.io/b-arol-o/chatbotv2-ingest:latest \
  sme-ingest-docsvc --limit 5
```

Only the `DOCSVC_*` vars (`DOCSVC_TENANT_ID`, `DOCSVC_READ_CLIENT_ID`,
`DOCSVC_READ_CLIENT_SECRET`, `DOCSVC_BASE_URL`, `DOCSVC_AUDIENCE`) are needed —
`config.py` defaults `LLM_*` to empty strings and ingestion never touches the
LLM client. Drop `--limit 5` for a full sync; add `--category`/`--source`/
`--tag` to filter, or `--dry-run` to preview without downloading/embedding.
The resulting `docsvc` Chroma collection lands under
`data/chroma_docsvc_db/` on the host, where `chatbot-api` opens it on its first
search.

---

## Deploying a release to a remote host (e.g. `deploy-host`)

Everything above builds the images locally from source. On a deployment/test
host you instead **pull the published images of a release** — see
`docs/procedures/release-chatbot.md` for how images are built and tagged and for
what to do if the registry refuses the pull.

This section walks through a real run on `deploy-host`; adjust host, paths,
and the data archive filename to your case.

### Step 1 — Create a working directory on the host

```bash
ssh user@deploy-host
mkdir -p $HOME/chatbotv2-test/data/archive
cd $HOME/chatbotv2-test
```

Docker Compose names the project, and so the containers and network, after
this directory. To rename an existing deployment directory, stop the stack
first, or the running containers are left outside the new project:

```bash
cd ~/<old-dir> && docker compose down
mv ~/<old-dir> ~/chatbotv2-test
cd ~/chatbotv2-test && docker compose up -d
```

### Step 2 — Copy over `docker-compose.yml`, `.env.example`, and a data backup

Copy these from your workstation to the host — via `scp`, or by opening the
host as a VS Code Remote-SSH target and drag-dropping the files into the
Explorer:

- `docker-compose.yml` and `.env.example` from the repo root → `~/chatbotv2-test/`
- The `alloy/` directory from the repo root → `~/chatbotv2-test/alloy/`
  (only needed for [Shipping logs to Loki](#shipping-logs-to-loki))
- A pre-populated `data/` backup archive (zip/tar of `cdo.db` +
  `chroma_*_db/`, produced elsewhere per [Step 1 — Populate `data/`](#step-1--populate-data)
  above) → `~/chatbotv2-test/data/archive/`

Extract the archive into `data/`:

```bash
cd $HOME/chatbotv2-test
unzip data/archive/<your-backup>.zip
# should populate data/cdo.db, data/chroma_cdo_db/, data/chroma_docsvc_db/, etc.
```

### Step 3 — Create `.env`

```bash
cp .env.example .env
```

Edit `.env` for the target environment. For example, to point at an
internally hosted Ollama endpoint instead of a cloud LLM:

```diff
--- .env.example
+++ .env
@@ -5,14 +5,14 @@
 # === LLM (FastAPI backend, src/sme_chatbot/api) — required ===
-LLM_BASE_URL=https://your-llm-endpoint/api/v1
-LLM_API_TOKEN=changeme
-LLM_MODEL=gpt-6-luna
+# LLM_BASE_URL=https://your-llm-endpoint/api/v1
+# LLM_API_TOKEN=changeme
+# LLM_MODEL=gpt-6-luna

 # === Example: Ollama instead of a hosted LLM ===
-# LLM_BASE_URL=http://deploy-host:11434/v1
-# LLM_API_TOKEN=your-token
-# LLM_MODEL=qwen3.6:35b
+LLM_BASE_URL=http://deploy-host:11434/v1
+LLM_API_TOKEN=your-token
+LLM_MODEL=qwen3.6:35b
```

### Step 4 — Set the release to run

The root `docker-compose.yml` names the released images, so the file you copied
over in Step 2 works as it is. Pin the version in `.env`, so that every later
command, ingestion included, uses the same release:

```bash
CHATBOT_VERSION=<version>
```

Without it, the images are the `latest` ones, i.e. the last stable release.

`build:` stays in the file even though `deploy-host` has no Dockerfile or
source checked out — that's harmless. `docker compose pull` only looks at
`image:`, and the `docker compose up -d` right after it finds the image
already present locally, so it skips building. Just don't run
`docker compose build` (or `up --build`) on this host — with no Dockerfile in
`.`, that would fail. If you'd rather remove the possibility entirely, comment
out `build:` on the services after copying the file over.

### Step 5 — Pull and start

The images are public, so no registry login is needed. If a pull fails with
`unauthorized`, see `docs/procedures/release-chatbot.md` "Pulling the image".

```bash
docker compose pull
docker compose up -d
```

Expected output:

```text
[+] up 3/3
 ✔ Network chatbotv2-test_default            Created
 ✔ Container chatbotv2-test-chatbot-api-1    Started
 ✔ Container chatbotv2-test-chatbot-gradio-1 Started
```

### Step 6 — Verify

```bash
docker compose logs -f
```

Look for `Application startup complete.` on `chatbot-api`, and a `GET
http://chatbot-api:8000/health "HTTP/1.1 200 OK"` line from `chatbot-gradio`
confirming it can reach the backend. Then browse to
`http://deploy-host:7860` (Gradio) or `curl http://deploy-host:8000/health`.

### Upgrading or rolling back

Change `CHATBOT_VERSION` in `.env` and re-pull — no rebuild needed:

```bash
docker compose pull
docker compose up -d
```

**From 2.6.0 or older to a newer release**, and back: up to 2.6.0 one image ran
every role, so `docker-compose.yml` changes with the release.

1. Copy the new `docker-compose.yml` to the host.
2. In `.env`, replace `CHATBOT_IMAGE=ghcr.io/b-arol-o/chatbotv2:<version>` with
   `CHATBOT_VERSION=<version>`. `CHATBOT_IMAGE` now sets the backend's image only:
   left in place, it would keep the old backend next to a new frontend.
3. Get the new images and start them, with the two commands above.
4. Run ingestion with `chatbot-ingest` instead of `chatbot-api`, also in cron jobs
   and scripts. The backend's image stops with `No module named 'pymupdf4llm'`.

The data stays as it is: nothing needs reindexing.

To go back, restore the old `docker-compose.yml` (from the tag
`chatbotv2/v<version>`) and `CHATBOT_IMAGE`.

`scripts/deploy_chatbot_remotely.sh <version>` wraps the pull/up/verify sequence
above — it polls `/health` until it reports the requested version instead of
reading `docker compose logs -f`, refuses a `docker-compose.yml` that does not
fit the release, and prints `docker compose ps` plus
recent logs if the rollout doesn't come up in time. Run it directly on the
host (from the deployment directory, alongside `docker-compose.yml`), or from
your workstation with `REMOTE_USER`/`REMOTE_HOST` set — it then pipes itself
over `ssh` and runs there, no manual copy needed:

```bash
REMOTE_USER=user REMOTE_HOST=deploy-host scripts/deploy_chatbot_remotely.sh <version>
```

---

## Shipping logs to Loki

The `alloy` service in `docker-compose.yml` ships the logs of this stack's
containers to a shared Loki at `LOKI_URL`, where they can be read in the
Grafana that fronts it. It follows Option A of
`external/observability/docs/guides/connect-an-application.md` (the
observability stack's own repo), which explains the endpoint, the tenancy and
the troubleshooting in full.

It is **off by default**. The service sits in the `observability` compose
profile, so `docker compose up` on a dev box does not start it.

### What gets shipped, under which labels

| Label | Value | Source |
| --- | --- | --- |
| `job` | `chatbot` | fixed in `alloy/client.alloy`. Unique across the estate; follows the shared Loki's naming convention (product name, brand as its own label) |
| `service_name` | `chatbot` | fixed. Must equal `job`, or trace↔log correlation never resolves |
| `brand` | `LOKI_BRAND` | default `acme`. Lets streams be split by brand |
| `env` | `ALLOY_ENV` | exactly `dev`, `staging` or `prod`. Any other value drops out of retention and dashboards |
| `hostname` | `HOSTNAME_LABEL` | e.g. `deploy-host` |
| `compose_service` | `chatbot-api`, `chatbot-gradio`, `chatbot-ingest`, `alloy` | the compose service name |
| `container` | the container name | Docker |

Only containers labelled `com.sme-chatbot.telemetry.job=chatbot` are shipped, so
other workloads on the same host never land under this `job`. All the
services in `docker-compose.yml` carry the label.

The same Alloy also receives the backend's OTLP metrics and logs when those
are turned on; see [Exporting metrics and logs over OTLP](#exporting-metrics-and-logs-over-otlp).
Traces are not shipped yet (#23).

### One-time setup

1. **Credential.** Ask the observability stack owner for an *ingest*
   credential of your own (`chatbot-agent`). It is write-only. They add
   it on the Loki host as described in §2 of the guide.
2. **Network.** The deployment host needs outbound `443` to the Loki
   endpoint's host, resolved through the corporate DNS. Prove the
   path from the host before starting the agent:

   ```bash
   curl -sS -o /dev/null -w 'healthz %{http_code}\n' https://loki.example.com/healthz   # 200
   curl -sS -o /dev/null -w 'push %{http_code}\n' -u chatbot-agent \
     -H 'Content-Type: application/json' https://loki.example.com/loki/api/v1/push \
     --data-binary '{"streams":[{"stream":{"job":"smoke","env":"dev"},
       "values":[["'"$(date +%s)"'000000000","hello"]]}]}'                                 # 204
   ```

   `(6) Could not resolve host` means DNS. A hang means a missing firewall
   rule. **401** means a wrong password. **403** means the credential is not
   in the proxy's `map` block yet.
3. **Config.** Copy `alloy/` next to `docker-compose.yml` on the host
   (Step 2 above), then uncomment and fill the *Log shipping to Loki* block
   in `.env`:

   ```bash
   COMPOSE_PROFILES=observability
   ALLOY_ENV=prod
   HOSTNAME_LABEL=deploy-host
   LOKI_URL=https://loki.example.com/loki/api/v1/push   # no default; required
   INGEST_USERNAME=chatbot-agent
   INGEST_PASSWORD=<the password you were given>
   ```

   `.env` is also the `env_file` of the `chatbot-api` container, so the ingest
   password is visible in its environment too. It can only write logs,
   never read them.

### Start and verify

```bash
docker compose up -d                 # COMPOSE_PROFILES in .env adds alloy
docker compose logs -f alloy         # no "level=error" lines; a 401/403 shows here
```

Then, in Grafana's Loki datasource, query `{job="chatbot"}`. Lines from
`chatbot-api` and `chatbot-gradio` should show up within a few seconds.

After editing `alloy/client.alloy`, validate it before restarting the agent:

```bash
docker run --rm -v "$PWD/alloy:/etc/alloy:ro" grafana/alloy:v1.20.1 validate /etc/alloy
docker compose restart alloy
```

### JSON log lines: `LOG_FORMAT=json`

With `LOG_FORMAT=json` in `.env`, `chatbot-api` writes one JSON object per
line, uvicorn's own lines included: `timestamp`, `level`, `logger`,
`message`, and each record's fields as keys of their own, numbers as numbers.
The request line carries `event="chat_request"` with `domain`, `rounds` and
the timings (`setup_ms`, `total_ms`, `ttft_ms`, `llm_ms`, `tool_ms`,
`tool_wall_ms`); access lines carry `method`, `path` and `status_code`.
`trace_id` and `span_id` appear when a span is active.

Alloy needs no change: it ships the lines as they are. Loki parses them at
query time, so a filter needs no regex:

```logql
{job="chatbot", compose_service="chatbot-api"} | json | event="chat_request" | total_ms > 10000
```

A `stage.json` in `alloy/client.alloy` is only worth adding to turn fields
into labels or structured metadata, which this stack does not need. The
default, `LOG_FORMAT=text`, prints exactly what earlier versions did. Only the
API process follows the setting; the Gradio frontend stays text.

## Exporting metrics and logs over OTLP

The backend (`chatbot-api` only) can push metrics and its log records over
OTLP to any OpenTelemetry collector. Both are **off by default**:

| Variable | Effect |
| --- | --- |
| `OTEL_METRICS_ENABLED=true` | Metrics: the `gen_ai.*` GenAI semantic conventions (pinned version in `src/sme_chatbot/telemetry/names.py`) plus `sme_chatbot.*` |
| `OTEL_LOGS_ENABLED=true` | The Python log records the backend already writes, also sent over OTLP. stdout is unchanged |

The rest is the standard OpenTelemetry SDK configuration, so any collector
works: `OTEL_EXPORTER_OTLP_ENDPOINT`, `OTEL_EXPORTER_OTLP_PROTOCOL` (`http/protobuf`,
the default, or `grpc`), `OTEL_EXPORTER_OTLP_HEADERS`, the TLS settings,
per-signal overrides, `OTEL_SERVICE_NAME` (default `sme-chatbot-api`),
`OTEL_RESOURCE_ATTRIBUTES` and `OTEL_METRIC_EXPORT_INTERVAL`. `.env.example`
documents each of them.

> **With Langfuse on, set TLS per signal.** Langfuse's trace exporter
> (`LANGFUSE_ENABLED=true`) reads the same SDK: it sets its own endpoint,
> headers and timeout, but takes the generic `OTEL_EXPORTER_OTLP_CERTIFICATE`,
> `_CLIENT_CERTIFICATE`, `_CLIENT_KEY` and `_COMPRESSION` from the environment.
> A collector CA set there would make it fail TLS to the Langfuse host. Use the
> `OTEL_EXPORTER_OTLP_METRICS_*` / `_LOGS_*` forms instead.
> `OTEL_SERVICE_NAME` and `OTEL_RESOURCE_ATTRIBUTES` also label its traces, which
> is usually what you want.

What is exported:

- **Metrics.** Per LLM call: `gen_ai.client.inference.duration`,
  `.time_to_first_chunk`, the `gen_ai.client.inference.usage.*_tokens` counters
  and the per-call `gen_ai.client.inference.operation.*_tokens` histograms. Per
  tool call: `gen_ai.execute_tool.duration`. Per request:
  `gen_ai.invoke_agent.duration`, `sme_chatbot.chat.requests` (by domain and
  outcome: `ok`, `round_limit`, `error`, `disconnected`) and
  `sme_chatbot.chat.{setup,total,ttft,llm,tool,tool_wall}.duration`. Names are
  fixed. A deployment tells itself apart with `OTEL_SERVICE_NAME` /
  `OTEL_RESOURCE_ATTRIBUTES` (e.g. `deployment.environment.name=prod`).
  Labels never carry a user id, matricola, message text, document id or SQL.
  Token counts need the LLM server to report usage, which the backend asks
  for on every call; a server that ignores the request yields none.
- **Logs.** The same records as stdout, from the backend and from uvicorn.
  User messages, answers and tool arguments are logged at `DEBUG` only, so
  they leave the process only if `LOG_LEVEL=DEBUG`.

A collector that is down or slow never slows or fails a chat: export runs on
background threads with bounded queues, and each exporter's failures are
printed at most once per 10 minutes. Shutdown waits at most 5 s for a final
flush.

### With the stack's Alloy

The `alloy` service (see [Shipping logs to Loki](#shipping-logs-to-loki))
receives OTLP on `alloy:4317` (gRPC) and `alloy:4318` (HTTP), on the compose
network only. It forwards metrics, unchanged, as OTLP/HTTP to
`METRICS_OTLP_URL`, and logs to the same Loki as the container logs. In `.env`,
on top of the Loki block:

```bash
OTEL_METRICS_ENABLED=true
OTEL_LOGS_ENABLED=true
OTEL_EXPORTER_OTLP_ENDPOINT=http://alloy:4318
OTEL_RESOURCE_ATTRIBUTES=deployment.environment.name=prod
METRICS_OTLP_URL=https://otlp.example.com/otlp       # base URL; /v1/metrics is appended
METRICS_OTLP_USERNAME=chatbot-agent
METRICS_OTLP_PASSWORD=<the metrics write credential>
```

Then `docker compose up -d` (the profile is already on).

OTLP log lines reach Loki as JSON (`body`, `severity`, `resources`,
`instrumentation_scope`) under the usual labels (`job="chatbot"`,
`service_name`, `brand`, `env`, `hostname`, `compose_service="chatbot-api"`)
plus `level` and `exporter="OTLP"`.

> **Warning: logs twice.** Alloy also scrapes every container's stdout. With
> `OTEL_LOGS_ENABLED=true` each `chatbot-api` line therefore reaches Loki twice:
> once as plain text from stdout, once as JSON over OTLP with
> `exporter="OTLP"`. Either leave `OTEL_LOGS_ENABLED` off (stdout scraping
> already ships the same records), or filter one copy out in your queries
> (`{job="chatbot", compose_service="chatbot-api", exporter="OTLP"}` for the
> OTLP copy only).

Verify: `docker compose logs alloy` shows no `level=error` from
`otelcol.exporter.otlphttp.metrics`. Metrics show up at the backend behind
`METRICS_OTLP_URL` within one export interval (60 s by default). Their names
there depend on that backend, e.g. Prometheus turns
`sme_chatbot.chat.requests` into `sme_chatbot_chat_requests_total`.

### Connecting your own collector

Nothing in the backend depends on this stack's Alloy, Loki or Langfuse. Point
it at your collector and turn on what you want:

```bash
OTEL_METRICS_ENABLED=true
OTEL_LOGS_ENABLED=true
OTEL_EXPORTER_OTLP_ENDPOINT=https://otel-collector.example.com:4318
OTEL_EXPORTER_OTLP_HEADERS=Authorization=Bearer%20<token>
OTEL_SERVICE_NAME=acme-chatbot
OTEL_RESOURCE_ATTRIBUTES=deployment.environment.name=staging
```

For gRPC, set `OTEL_EXPORTER_OTLP_PROTOCOL=grpc` and the `:4317` endpoint.
Leave the `alloy` service off (no `observability` profile) unless you also
want its container log shipping. Renaming metrics, if you need it, belongs in
your collector: the backend's names are fixed so shared dashboards work for
every deployment.

