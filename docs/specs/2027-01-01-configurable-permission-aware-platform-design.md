# Configurable, permission-aware chatbot platform — design

- **Status:** Proposed (issue #55). Nothing here is implemented yet
- **Date:** 2027-01-01
- **Decisions:** [ADR 0010](../adr/0010-declare-data-sources-in-one-configuration-file.md)
  (sources in one file), [ADR 0011](../adr/0011-plugins-from-python-entry-points-access-enforced-by-the-core.md)
  (plugins), [ADR 0012](../adr/0012-per-source-access-from-app-roles-and-the-access-map.md)
  (per-source access), [ADR 0013](../adr/0013-expose-sources-to-the-llm-by-kind-not-one-tool-per-source.md)
  (tool selection). All four are *Proposed* until this document is approved
- **Builds on:** [ADR 0009](../adr/0009-document-access-from-entra-app-roles-and-a-mapping-file.md)
  (document access from Entra app roles and a mapping file)

A deployment declares its data sources (document libraries, SQL databases,
internal REST APIs) in one configuration file, and every user sees only what
their app roles grant. Source types the core does not ship come from plugins.
This document answers the six requirements of issue #55 (BR-1 to BR-6). Each
ends in a **Decision** or an **Open question**.

## Contents

1. [Where we are](#1-where-we-are)
2. [To-be architecture](#2-to-be-architecture)
3. [BR-1 Configuration-driven sources](#3-br-1-configuration-driven-sources)
4. [BR-2 Plugins](#4-br-2-plugins)
5. [BR-3 Live and ingested sources, and tool selection](#5-br-3-live-and-ingested-sources-and-tool-selection)
6. [BR-4 Identity and permissions](#6-br-4-identity-and-permissions)
7. [BR-5 Deployment model](#7-br-5-deployment-model)
8. [BR-6 What stays](#8-br-6-what-stays)
9. [Edge cases](#9-edge-cases)
10. [Example configuration](#10-example-configuration)
11. [Gap analysis](#11-gap-analysis)
12. [Implementation issues to open](#12-implementation-issues-to-open)
13. [Open questions and risks](#13-open-questions-and-risks)

## 1. Where we are

| Concern | Today | What this design changes |
| --- | --- | --- |
| Domains and tools | `core/domains.py`: three hard-coded `DomainConfig` entries; `ENABLED_DOMAINS` hides some, `DOCUMENTS_DOMAIN_*` renames one | Domains become **assistants** declared in the file, each over a list of **sources** |
| Ingestion | One CLI per source (`sme-ingest-docsvc`, `sme-ingest-s3`, `ingest_sample_*.py`, `db/etl.py`); only the write step is shared (`ingestion/pipeline.py`) | One `sme-ingest --source <id>`: a per-type connector feeds the shared pipeline |
| Access | Documents only: grants from app roles (ADR 0009) → Chroma `where` (ADR 0003). A restricted caller is refused on the other domains (`honours_identity`) | Every source type has a named enforcement point; the access map grants per source |
| SQL | `tools/cdo_sql.py`: read-only, two layers (ADR 0002), ignores the identity | Row and column limits per grant, by a filtered database (SQLite) or the database's own roles |
| Extension | Built-in registries (chunkers and embeddings, ADR 0004); no plugin loading | Python entry points, allowlisted in the file |

## 2. To-be architecture

Same conventions as the README's [Architecture](../../README.md#architecture)
section: dashed edges are optional. New parts are in bold.

```mermaid
flowchart TD
    subgraph Clients
        Gradio["frontends/gradio_app.py"]
        Portal[".NET portal proxy"]
        McpClient["MCP clients"]
    end

    subgraph Backend["FastAPI backend — core image chatbotv2"]
        API["api/main.py<br/>GET /config · POST /chat/message (SSE)"]
        Mcp["api/mcp_server.py · POST /mcp"]
        Auth["api/auth.py<br/>AUTH_MODE dev | jwt<br/>app roles → grants per source<br/>(access map)"]
        Platform["<b>platform/config.py</b><br/>PLATFORM_CONFIG_FILE<br/>validated at startup"]
        Registry["<b>platform/registry.py</b><br/>source types: built-in + plugins<br/>(entry points, allowlisted)"]
        Assistants["<b>assistants</b><br/>prompt + sources per assistant"]
        Loop["core/chat.py: stream_chat()"]
        Kinds["<b>tools by kind</b><br/>search · read_pages · query_sql<br/>call_api · describe_source"]
        Gate["<b>platform/access.py</b><br/>AccessScope per source<br/>where · filtered DB · result gate"]
    end

    subgraph Sources["Sources declared in the file"]
        Indexed[("indexed: documents<br/>Chroma + FTS5, one index per group")]
        SqlDb[("SQL: SQLite, PostgreSQL")]
        Api["REST APIs<br/>(on behalf of the user,<br/>or service account)"]
        PluginSrc["plugin source types"]
    end

    Ingest["<b>sme-ingest --source id</b><br/>connector → ingestion/pipeline.py<br/>image chatbotv2-ingest"]
    Upstream["DocumentService · S3 · plugin connectors"]
    LLM["LLM endpoint (OpenAI-compatible)"]
    Entra["Entra ID (JWKS, OBO)"]

    Gradio --> API
    Portal --> API
    McpClient -.-> Mcp
    API --> Auth
    Mcp --> Auth
    Auth -.-> Entra
    Platform --> Registry
    Registry --> Assistants
    API -->|"assistant"| Assistants
    Assistants -->|"prompt + tool kinds"| Loop
    Loop <--> LLM
    Loop --> Kinds
    Mcp -.->|"same tools, no LLM"| Kinds
    Kinds --> Gate
    Auth -->|"AccessScope per source<br/>(never through the LLM)"| Gate
    Gate --> Indexed
    Gate --> SqlDb
    Gate -.->|"OBO token"| Api
    Gate --> PluginSrc
    Upstream --> Ingest
    Ingest --> Indexed
```

The identity only ever flows **API → auth → gate**. The LLM's path
(**loop → tools by kind**) carries names and arguments only, as it does today:
`DomainConfig.dispatch` is already identity-agnostic, with the identity bound
in a closure (`documents_domain_for`).

## 3. BR-1 Configuration-driven sources

### 3.1 The file

One YAML file, `PLATFORM_CONFIG_FILE` (the chart mounts it from `platformConfig`,
as it does `accessMap` today). Top-level keys, all others refused:

| Key | Holds |
| --- | --- |
| `version` | Format version, `1`. The core refuses a version it does not know |
| `plugins` | The plugin distributions this deployment allows (§4.3) |
| `indexes` | Named indexes: chunker, embedding model, store path (ADR 0004's record) |
| `sources` | One entry per source: `id`, `type`, connection, `description`, tools, ingestion, `access` |
| `assistants` | What a user picks today as a *domain*: key, title, system prompt, sources |
| `access` | The access map (ADR 0009's `roles`), now granting per source (§6) |

A source entry:

| Field | Required | Meaning |
| --- | --- | --- |
| `id` | yes | Stable, lowercase, `[a-z0-9_]+`. Stored on every chunk as `source_id` and named in the access map |
| `type` | yes | A registered source type: built-in (`docsvc`, `s3`, `sqlite`, `postgres`, `rest`) or from a plugin (`acme.telemetry`) |
| `description` | yes | One line the LLM reads to pick the source (§5.3). Longer schema text goes in `schema` |
| `schema` | no | Text or a file reference returned by `describe_source`: tables and columns, API operations |
| `connection` | per type | Type-specific. Secrets only as `${env:NAME}` |
| `index` | indexed types | The `indexes` entry its chunks go to |
| `ingestion` | indexed types | Type-specific: prefixes, key pattern, schedule hint |
| `tools` | no | Narrows the tools the type offers (`[search]` hides `read_pages`) |
| `access` | yes | How the source maps onto access keys (§6.3). `access: public` must be written out |

### 3.2 Secrets

A value `${env:NAME}` is read from the environment at startup. Any other
value in a field the type marks as secret (`password`, `client_secret`, `token`,
`api_key`) fails validation, so a secret pasted inline is refused, not merely
discouraged. An unset variable fails validation too, naming the source and the
field.

### 3.3 Validation

Each source type provides a Pydantic model for its `connection`, `ingestion`
and `access` blocks (§4.2); the core validates the rest of the file. Models are
strict: an unknown key is an error, not ignored, so a typo never silently
disables a setting. Cross-checks: ids unique; every `assistants[].sources` and
every source named in `access.roles` exists; every `index` exists; every
access key a role grants is one the source declares.

`sme-chatbot-config check FILE` runs the same validation offline (no network,
no stores opened) and prints each problem as `sources[3] (erp): connection.dsn:
${env:ERP_DSN} is not set`. The Helm chart runs it at render time only as far
as Helm can (the schema, §7); the real check is the backend's startup.

### 3.4 Applying changes

**Decision:** changes apply on **restart**, not hot reload. A source list
that changes under a running process raises questions with no safe answer: a
conversation halfway through a tool round, a cached grant, an MCP client that
listed tools a minute ago. A restart is routine: the chart already rolls the
Deployment when a ConfigMap checksum changes, and with two replicas users do
not notice it.

Rejected: hot reload on file change (watching a mounted ConfigMap). It saves a
rolling restart and costs a second code path for every startup check, each of
which would have to be safe to run against live traffic.

### 3.5 Adding or removing a source

Adding a source of a supported type is a new `sources` entry, a line in an
assistant's `sources`, and (for an indexed type) `sme-ingest --source <id>`.
Removing one is deleting those lines; its chunks stay until pruned (§9). No
code changes, no image rebuild: [§10.2](#102-adding-and-removing-a-source)
shows both as diffs.

### 3.6 What happens to today's domains

`sample_cdo`, `sample_manuals` and `documents` become three assistants in an
example file shipped with the image (`config/platform.example.yaml`). Without
`PLATFORM_CONFIG_FILE`, the backend builds the same three from today's
variables (`ENABLED_DOMAINS`, `DOCUMENTS_DOMAIN_*`, `CHROMA_*`), so an upgrade
changes nothing until a deployment opts in. Setting both the file and one of
those variables stops startup, naming the variable, rather than guessing which
wins.

The API contract keeps the word `domain`: `POST /chat/message` takes
`domain`, `GET /config` lists them. An assistant's `key` is that value.

## 4. BR-2 Plugins

### 4.1 What a plugin can add

| Extension point | Entry-point group | Provides |
| --- | --- | --- |
| Source type | `sme_chatbot.source_types` | A new `type:` value: config models, tools, and either a connector (indexed) or a live client |
| Ingestion step | `sme_chatbot.ingest_steps` | A transform between fetching a document and chunking it: OCR, redaction, metadata enrichment |
| Access refiner | `sme_chatbot.access_refiners` | Extra narrowing of a caller's scope from an outside system (a licence server, an HR directory) |

A plugin **cannot** add a way to widen access. There is no extension point for
resolving roles to grants, building the Chroma `where`, or choosing which rows
a SQL query sees: those stay in the core (§4.4).

### 4.2 The interfaces

Versioned as `PLUGIN_API = 1` in `sme_chatbot.platform.api`, the only module a
plugin imports from the core. A plugin declares the version it was built for;
the core refuses one with a major version it does not implement.

```python
class SourceType(Protocol):
    name: str                                   # "acme.telemetry"
    kind: Literal["indexed", "live"]
    connection_model: type[BaseModel]           # validates sources[].connection
    ingestion_model: type[BaseModel] | None     # indexed only
    access_keys: frozenset[str]                 # keys its records carry: {"customer", "serial"}

    def build(self, source: SourceConfig, ctx: BuildContext) -> Source: ...

class LiveSource(Protocol):
    def tools(self) -> list[ToolSpec]: ...      # operations offered to call_api / query_sql
    def call(self, op: str, args: dict, scope: AccessScope) -> SourceResult: ...
    def health(self) -> HealthStatus: ...       # for /health details, never on a request's path

class IndexedSource(Protocol):
    def connector(self) -> Connector: ...       # list and fetch documents for sme-ingest

class Connector(Protocol):
    def list(self) -> Iterator[DocumentRef]: ...             # id, version, access keys
    def fetch(self, ref: DocumentRef) -> FetchedDocument: ...  # pages + metadata

class IngestStep(Protocol):
    def apply(self, doc: FetchedDocument) -> FetchedDocument: ...  # may not change access keys

class AccessRefiner(Protocol):
    def refine(self, identity: RequestIdentity, source_id: str,
               scope: AccessScope) -> AccessScope: ...
```

`SourceResult` is a list of **records**, each with its content, its citation
fields (`source`, `page`, `document_id`) and its **access keys**, so the core's
result gate (§4.4) can check every record. `AccessScope` is read-only: the
allowed values per access key, or *everything*, or *nothing*.

An indexed source type only lists and fetches. Chunking, embedding, writing,
stale-version deletes, pruning and the lexical index stay in
`ingestion/pipeline.py`, so every indexed source, built-in or plugin, is
searched by the same core retrieval under the same `where`.

### 4.3 Packaging, discovery, loading

- A plugin is an ordinary Python distribution declaring entry points in its
  `pyproject.toml`.
- It is installed into a **derived image**: `FROM ghcr.io/b-arol-o/chatbotv2:X.Y.Z`
  plus `pip install` of pinned wheels. The chart's `image.repository` points at
  it. One image per deployment keeps what runs reproducible and scannable.
  Rejected: a plugins volume loaded at startup, which puts unscanned code
  outside the image and breaks `scripts/check_image.sh`'s guarantees.
- The file's `plugins` list names the distributions allowed to load, with a
  version range. An installed plugin not in the list is not loaded, and a
  listed plugin that is not installed stops startup. Rejected: loading every
  installed entry point, which makes a transitive dependency able to register a
  source type.
- Loading happens once, at startup, before the first request.

### 4.4 Why a plugin cannot bypass access control

In-process Python cannot be sandboxed: a plugin can import anything. The
guarantee is therefore structural, with the trust boundary stated plainly.

1. **The LLM never reaches identity.** Tools are dispatched by the core with
   the caller's `AccessScope` bound in a closure; tool schemas carry no
   identity or scope parameter. Unchanged from today.
2. **Indexed plugins never run at query time.** Their records are searched by
   the core's retrieval under the core's `where`. The worst a connector can do
   is write wrong access keys at ingestion, which `sme-ingest` logs per
   document and `--dry-run` shows before anything is written.
3. **Live plugin results pass the result gate.** The core drops every record
   whose access keys fall outside the scope, and every record with **no**
   access keys unless the source is declared `access: public`. A live source
   that ignores its scope still cannot return another customer's record to the
   user, provided its records carry the keys (§6.3).
4. **Refiners can only narrow.** The core intersects a refiner's result with
   the scope it passed in; a refiner that returns more is logged and ignored.
5. **Plugins run the conformance kit.** `sme_chatbot.platform.testing` ships
   tests a plugin's CI runs: with an empty scope the source returns nothing;
   every record carries the declared keys; `call` never reads
   `RequestIdentity` beyond the scope it is given.

What this does **not** cover: a malicious plugin (it runs with the backend's
permissions). Plugins are code review's job, like any dependency; the
allowlist, the derived image and the pinned versions make that review
possible.

## 5. BR-3 Live and ingested sources, and tool selection

### 5.1 Two kinds, one contract

| | Indexed | Live |
| --- | --- | --- |
| Data read | Ahead of time, by `sme-ingest --source <id>` | At chat time, per tool call |
| Stored | Chunks in a Chroma collection + FTS5 index | Nothing |
| Search | Core retrieval (dense + BM25, RRF, optional rerank) | The source's own operations |
| Access enforced | Chroma `where` (ADR 0003) | At the source (OBO, DB roles) and the result gate |
| Reference cases | `docsvc`, `s3` (`clients/docsvc.py`, `clients/s3.py`, `ingestion/pipeline.py`) | `sqlite`, `postgres`, `rest` |

Both return the same `SourceResult` records, so citations, the SSE
`tool_result` event and MCP results look the same whatever the source.

### 5.2 Indexes

An **index** is one collection built with one chunker and embedding model
(ADR 0004). Several sources may share one: DocumentService and S3 share
`docsvc` today, and `search` over both is then one query. Each chunk carries
`source_id`; the `where` always includes `source_id $in [the sources this
assistant and this caller may use]`, so sharing an index never shares access.

`sme-ingest --source <id>` replaces the per-source CLIs. `sme-ingest-docsvc`
and `sme-ingest-s3` stay as aliases for a deprecation period, with their flags.

### 5.3 Choosing among N sources

With one tool per source, 20 sources mean 20 tool definitions and their
schemas in every request. The design uses three layers instead.

1. **Assistants narrow first.** A user picks an assistant; only its sources
   are in play. Most assistants need two to five.
2. **Tools by kind, not by source** (ADR 0013). Whatever the number of sources,
   the LLM sees at most:

   | Tool | Over |
   | --- | --- |
   | `search(query, sources?)` | Every indexed source of the assistant; `sources` is an enum of their ids |
   | `read_pages(document_id, ...)` | Any document a search returned |
   | `query_sql(source, sql)` | SQL sources; `source` is an enum |
   | `call_api(source, operation, params)` | Live API sources; `operation` is checked against the source's `tools()` |
   | `describe_source(source)` | Returns the source's `schema`: tables, columns, operations, examples |

   A kind with no source in the assistant is left out.
3. **Progressive disclosure.** The system prompt lists each source as
   `id — description`, one line each. Schemas come from `describe_source` when
   the model needs them, not in every request.

The cost is then about one line per source plus five fixed tools. At startup
the core estimates each assistant's prompt and tool tokens and warns above
`TOOL_BUDGET_TOKENS` (default 4,000), naming the assistant.

Rejected:

- **One tool per source**, the current shape. Simple, but it grows with N, and
  tool choice tends to degrade as near-identical tools multiply. Not yet
  measured here: R3 compares the two on the golden sets.
- **A router LLM call** before the answer. Adds a round trip and a second
  prompt to keep in step.
- **Embedding-based tool retrieval.** Worth it only well past 20 sources per
  assistant; an open question for then (§13).

## 6. BR-4 Identity and permissions

### 6.1 Where roles come from

| | A. Identity-provider claims + access map | B. Chatbot-managed model | C. Mix: A plus per-user overrides in the chatbot |
| --- | --- | --- | --- |
| Who assigns roles | Entra admins (app roles, groups) | Chatbot admins, in the chatbot's DB | Both |
| Who maps roles to data | The access map, in the deployment's config repo | The chatbot's DB | Both |
| Revocation | At token expiry (about an hour) | Immediate | Immediate for overrides only |
| New moving parts | None: ADR 0009 ships it | A user store, an admin API or UI, its own audit log and backups | All of B's |
| Review and audit | Git history of the map; Entra's audit log | A new audit trail to build | Split across two places |
| Works for MCP and the portal alike | Yes: the same token | Yes | Yes |

**Decision: A**, extending ADR 0009 (chosen by `gmacario` on 2027-01-01). The
organisation's identity provider already owns who is who; a second user
database would drift from it and needs an admin surface we would have to
secure. The access map stays a reviewed file, now granting per source.
Revocation at token expiry is the known cost; a deployment that needs faster
revocation shortens token lifetime in Entra.

Option C stays open for later without a redesign: an `AccessRefiner` plugin
(§4.1) can narrow from an outside list, because refiners only narrow.

### 6.2 The access map, per source

ADR 0009's map grants document keys. It gains a per-source level; the
ADR 0009 form stays valid and means "these keys, on every source that has
them".

```yaml
access:
  roles:
    Support.Acme:
      sources:
        manuals: {customers: [acme]}
        orders: {customers: [acme], columns: {order: [cdo_esportata, matricola, anno, prodotto]}}
        service_desk: {}          # allowed; the API filters with the user's own token
    Engineering:
      sources:
        manuals: {unrestricted: true}
        telemetry: {serials: ["0090001", "0090002"]}
    Admin:
      unrestricted: true          # every source, every record
```

Rules, all inherited from ADR 0009:

- Within one grant the keys combine with AND; across a caller's roles the
  grants combine with OR; an unrestricted role wins.
- A source a caller's roles do not name is **not available** to that caller:
  it is left out of the assistant's source list, so the LLM never hears of it.
- No mapped role means no grants: nothing is available.
- The request's `scope.machines` and tool arguments only narrow.
- `AUTH_MODE=dev` ignores the map, as today.

### 6.3 Enforcement point per source type

| Source type | Enforced by | How | Why the LLM cannot bypass it |
| --- | --- | --- | --- |
| Indexed documents (`docsvc`, `s3`, plugin connectors) | Chroma `where`, built by the core | `source_id` + the grant's keys, as `access_filter.build_where` does today | The `where` is built from the bound scope; the model's arguments can only add conditions. BM25 hits are re-fetched under the same `where` |
| SQLite (`sqlite`) | A **filtered database** per grant set | The core copies the granted rows and columns of each table (a key column, or one join to a lookup table) into an in-memory database and runs the query there, read-only. Tables neither mapped nor `public` are left out. Cached per grant set, rebuilt when the file changes | Rows not granted are not in the database the query runs on. No SQL can reach them |
| PostgreSQL (`postgres`) | The database | One login per grant profile, with row-level security policies or per-profile views; the source picks the login from the caller's grant | The login has no privilege on anything else. The read-only guard (ADR 0002) still applies |
| REST on behalf of the user (`rest`, `auth: on_behalf_of`) | The API itself | Entra on-behalf-of exchange: the API sees the user, not the chatbot | The API's own checks apply; the chatbot adds none and removes none |
| REST with a service account (`rest`, `auth: service`) | The result gate | Each record's access keys are read from the response (`access.record_keys`: JSONPath per key); records outside the scope are dropped | The gate runs after the call, in the core. A response without the declared keys is refused, not passed through |
| Plugin live source | The source, then the result gate | The source receives the scope; the gate re-checks every record | §4.4 |

Two SQL alternatives were tested and rejected:

- **Filtered views plus the SQLite authorizer** (TEMP views shadowing the
  tables, an authorizer denying direct reads of `main`). A probe on SQLite
  3.53.1 showed that `WITH "order" AS (SELECT * FROM main."order") SELECT * FROM "order"`
  reports exactly the same authorizer events as a read through the view, and
  returned every row. No authorizer rule can tell the two apart.
- **Rewriting the model's SQL** with a parser to add `WHERE` clauses. Every
  construct the rewriter misses (a subquery, a `UNION`, a window) is a leak.

For PostgreSQL, session variables read by RLS policies (`SET app.customer`)
were rejected: `SELECT set_config('app.customer', 'beta', false)` is a plain
`SELECT`, which the read-only guard lets through. The boundary must be the
login's own privileges.

The filtered database trades memory for a guarantee. For a small database
such as `cdo.db` it is cheap; a database too large to copy per grant set
belongs in PostgreSQL with database-enforced access. The core refuses to build
one above `SQL_FILTERED_DB_MAX_MB` and says so at startup.

### 6.4 Fail closed

- No mapped role, or only unknown roles: no sources available; the assistant
  answers that the user has access to nothing, and `GET /config` lists no
  assistants for them.
- A source whose `access` block cannot be applied to a restricted caller (a
  service-account API without `record_keys`, a SQL table with no rule) is
  unavailable to that caller, as `honours_identity` refuses the sample domains
  today.
- A grant naming an access key the source does not declare fails validation
  at startup.

## 7. BR-5 Deployment model

| Shared: the core project | Owned: each deployment |
| --- | --- |
| Images `chatbotv2`, `chatbotv2-ingest`, `chatbotv2-gradio` | A derived image, if it uses plugins (§4.3) |
| The Helm chart `charts/chatbotv2/` | Its values file: `platformConfig`, secrets, image override |
| The API contract (`POST /chat/message` SSE, `GET /config`, `/mcp`) | The platform file: sources, assistants, access map |
| Built-in source types, the plugin API, the conformance kit | Its plugins, their repo and CI |
| The example file `config/platform.example.yaml` | Its system prompts (inline, or files next to the platform file) |
| Default prompts of the built-in assistants | Its data: stores on the `/app/data` claim, upstream systems |

Chart changes: `platformConfig` (rendered to a ConfigMap and mounted, like
`accessMap`), a `values.schema.json` entry for the file's top-level shape, and
an ingestion CronJob per indexed source instead of one. Secrets stay in the
chart's Secret, referenced by `${env:NAME}`.

A deployment keeps its platform file, prompts and values in its own config
repository. Upgrading the core is a tag bump in the derived image and the
chart version.

## 8. BR-6 What stays

| Decision | Verdict | Notes |
| --- | --- | --- |
| ADR 0001: thin clients, the `POST /chat/message` SSE contract | **Stays** | `domain` now names an assistant. `tool_call` events carry the kind tool and its `source` argument |
| ADR 0002: read-only SQL, two layers | **Stays, extended** | Both layers apply to every SQL source. The filtered database (SQLite) or login (PostgreSQL) adds row limits as a third |
| ADR 0003: business-key access filtering | **Stays, generalised** | `source_id` joins the keys; the same `where` serves every indexed source |
| ADR 0004: recorded chunking and embeddings | **Stays** | Its per-collection record becomes an `indexes` entry. Its built-in-only registry could later accept plugins (§13) |
| ADR 0005: LiteLLM as an optional backend | **Stays** | Untouched: the LLM side is out of scope |
| ADR 0006: S3 as a second documents source | **Stays, generalised** | The first case of two sources sharing an index; its `--prune` rule holds for every source |
| ADR 0007: local models on ONNX Runtime | **Stays** | Shared by every index using the default model |
| ADR 0008: MCP inside the backend, raw tools | **Stays** | MCP lists the kind tools of the exposed assistants, with the same scope |
| ADR 0009: app roles and an access map | **Extended** by ADR 0012 | The map gains per-source grants; its rules are unchanged |
| OpenAI-compatible LLM endpoint | **Stays** | |

## 9. Edge cases

| Case | Behaviour |
| --- | --- |
| The file is invalid, or names an unknown source type | Startup fails with every problem found, each naming the entry (`sources[3] (erp): unknown type "postgress"; known: docsvc, postgres, rest, s3, sqlite`), as `ENABLED_DOMAINS` does with an unknown key. `sme-chatbot-config check` shows the same offline |
| A plugin fails to load (import error, API version mismatch, listed but not installed) | Startup fails, naming the plugin. Rejected: dropping its sources and starting anyway, which makes a broken deploy look healthy and silently removes data users expect |
| A plugin raises at chat time | That tool call returns an error result to the LLM (today's `_run_tool` behaviour); the answer goes on with other sources. The traceback is logged with a reference; the user's answer says the source could not be read, never the exception text |
| A live source is unreachable | Same as a raising plugin: a tool error result (`"erp is unavailable right now"`), and the LLM answers from the other sources, saying which one it could not read. No `ErrorEvent`: the turn itself did not fail. `/health` stays `ok` (the process is fine); `GET /health?details=true` lists the source as down |
| Identity with no roles, or only unknown ones | No sources available; access denied, never everything (§6.4) |
| A source is removed while its index still has chunks | Its chunks are **left** and unreachable: the `where` includes only configured `source_id`s. `sme-ingest --prune-removed` deletes chunks whose `source_id` is no longer configured, after listing them; nothing is deleted implicitly, as with ADR 0006's `--prune`. Startup logs one line per orphaned `source_id` with its chunk count |
| Many sources (20) | Tool definitions stay fixed in number (§5.3); each source adds one prompt line. The startup budget warning names any assistant over `TOOL_BUDGET_TOKENS` |
| A source id is renamed | A removal plus an addition: the old chunks are orphaned and the new source is re-ingested. `sme-ingest --rename-source old new` rewrites `source_id` in place instead |

## 10. Example configuration

### 10.1 A company with a library, two databases and two APIs

```yaml
version: 1

plugins:
  - name: acme-telemetry          # a proprietary telemetry API
    version: ">=1.2,<2"

indexes:
  library:
    path: /app/data/chroma_library
    chunker: fixed                # ADR 0004 defaults
    embedding: default

sources:
  - id: manuals
    type: docsvc
    description: Machine manuals, CDO reports and certifications from DocumentService
    index: library
    connection:
      base_url: https://docsvc.internal.example
      tenant_id: ${env:DOCSVC_TENANT_ID}
      client_id: ${env:DOCSVC_CLIENT_ID}
      client_secret: ${env:DOCSVC_CLIENT_SECRET}
    access:
      keys: [customer, serial, category]

  - id: bucket
    type: s3
    description: Scanned service reports kept in the S3 archive
    index: library
    connection:
      endpoint: https://s3.cubbit.eu
      bucket: service-reports
      access_key: ${env:S3_ACCESS_KEY}
      secret_key: ${env:S3_SECRET_KEY}
    ingestion:
      prefix: reports/
      key_pattern: "reports/(?P<customer>[^/]+)/(?P<serial>\\d{5,7})/"
    access:
      keys: [customer, serial]

  - id: orders
    type: sqlite
    description: Order confirmations (CDO), machines, customers and samples
    connection:
      path: /app/data/cdo.db
    schema: prompts/orders-schema.md
    access:
      keys: [customer, serial]
      tables:                     # how each table's rows map onto access keys
        order:
          serial: matricola
          customer: {join: dim_customer, on: customer_id, column: customer_name}
        machine: {serial: matricola}
        dim_customer: {customer: customer_name}
      public: [dim_country, dim_machine_type, dim_model, dim_product_category, dim_sector]
      # any other table is hidden from a restricted caller

  - id: erp
    type: postgres
    description: ERP invoices and spare-part orders
    connection:
      host: erp-db.internal.example
      database: erp
      logins:                     # one per grant profile, chosen from the caller's grant
        default: {user: chatbot_ro, password: ${env:ERP_PASSWORD_DEFAULT}}
    access:
      enforcement: database       # row-level security on current_user
      keys: [customer]

  - id: service_desk
    type: rest
    description: Open and closed service tickets
    connection:
      base_url: https://servicedesk.internal.example/api/v2
      auth: on_behalf_of
      scope: api://service-desk/.default
    schema: prompts/service-desk-operations.md
    access: delegated             # the API applies the user's own permissions

  - id: telemetry
    type: acme.telemetry          # from the acme-telemetry plugin
    description: Live counters and alarms of connected machines
    connection:
      base_url: https://telemetry.internal.example
      api_key: ${env:TELEMETRY_API_KEY}
    access:
      keys: [serial]

assistants:
  - key: support
    title: Customer Support Assistant
    system_prompt: prompts/support.md
    sources: [manuals, bucket, orders, service_desk]
  - key: engineering
    title: Engineering Assistant
    system_prompt: prompts/engineering.md
    sources: [manuals, telemetry, erp]

access:
  roles:
    Support.Acme:
      sources:
        manuals: {customers: [acme]}
        bucket: {customers: [acme]}
        orders: {customers: [acme]}
        service_desk: {}
    Engineering:
      sources:
        manuals: {unrestricted: true}
        telemetry: {serials: ["0090001", "0090002"]}
        erp: {customers: [acme, beta]}
    Admin:
      unrestricted: true
```

A `Support.Acme` user choosing **support** gets `search` over `manuals` and
`bucket` (one query on the `library` index, filtered to `source_id in
[manuals, bucket]` and `customer = acme`), `query_sql` over `orders` (on a
filtered database holding Acme's rows), and `call_api` on `service_desk` with
their own token. They never hear of `erp` or `telemetry`.

### 10.2 Adding and removing a source

Adding the quality department's certificates, kept in another bucket of the
same object store:

```diff
 sources:
+  - id: quality
+    type: s3
+    description: Quality certificates and test reports
+    index: library
+    connection: {endpoint: https://s3.cubbit.eu, bucket: quality-docs,
+                 access_key: ${env:S3_ACCESS_KEY}, secret_key: ${env:S3_SECRET_KEY}}
+    access: {keys: [customer]}
 assistants:
   - key: support
-    sources: [manuals, bucket, orders, service_desk]
+    sources: [manuals, bucket, orders, service_desk, quality]
 access:
   roles:
     Support.Acme:
       sources:
+        quality: {customers: [acme]}
```

Then `sme-ingest --source quality`, and a rolling restart (the chart does it
when the ConfigMap changes). Removing `telemetry` is deleting its entry, its
name in `engineering.sources` and its line in `Engineering`; a live source
leaves nothing behind. Neither needs code or a new image.

## 11. Gap analysis

| Area | Today | Needed | Size |
| --- | --- | --- | --- |
| Config loading | Env vars in `config.py` | `platform/config.py`: file, `${env:}`, strict models, cross-checks; `sme-chatbot-config check` | M |
| Domain registry | Module-level `DOMAINS` dict built at import | Assistants built at startup from the file; the env-var path kept as the default file | M |
| Tools | One module per source, tool names per source | Kind tools dispatching by `source`; `describe_source`; per-assistant enums | L |
| Source types | `docsvc_rag.py`, `cdo_sql.py`, `manuals_rag.py`, `cdo_rag.py` | `SourceType` implementations: `docsvc`, `s3`, `sqlite`, `postgres`, `rest` | L |
| Ingestion | `ingest_docsvc.py`, `ingest_s3.py` with their own CLIs | Connectors behind `sme-ingest --source`; `source_id` on every chunk; `--prune-removed` | M |
| Access map | ADR 0009: document keys for every source | Per-source grants, `columns`, `sources` availability | S |
| Access filter | `build_where` over one collection | `source_id` in every `where`; the result gate; the SQLite filtered database; PostgreSQL login choice | L |
| Auth | Entra JWT validation | On-behalf-of token exchange for `rest` sources (MSAL, already a dependency of ingestion, not of the backend) | M |
| Plugins | None | Entry-point loading, the allowlist, `PLUGIN_API`, the conformance kit | M |
| MCP | Tools of the exposed domains | Kind tools of the exposed assistants | S |
| Chart | `accessMap`, one ingestion CronJob | `platformConfig`, schema, a CronJob per indexed source | M |
| Existing indexes | Chunks have no `source_id` | A one-off backfill (`docsvc` or `S3_SOURCE_LABEL` → `source_id`), like `--backfill-tags` | S |
| Telemetry | Tool name labels | `source_id` as a label, from the configured ids only (bounded cardinality) | S |
| Evals | Domain-based | Unchanged contract; `sme-chatbot-eval-retrieval` takes `--source` | S |

## 12. Implementation issues to open

In dependency order; each is reviewable on its own and leaves the system
working.

1. `source_id` on every chunk, with a backfill.
2. The platform file: loader, validation, `sme-chatbot-config check`; the
   env-var defaults expressed as the default file.
3. Built-in source types over today's code (`docsvc`, `s3`, `sqlite`), still
   with today's tool names.
4. Tools by kind, `describe_source`, and the token budget check (ADR 0013).
5. Per-source grants in the access map and `source_id` in the `where`
   (ADR 0012).
6. The SQLite filtered database.
7. `sme-ingest --source`, `--prune-removed`; the old CLIs as aliases.
8. Plugin loading and the conformance kit (ADR 0011).
9. `rest` with on-behalf-of and with the result gate.
10. `postgres` with database-enforced access.
11. Chart: `platformConfig`, schema, CronJob per source.

## 13. Open questions and risks

| # | Question or risk | Owner | Proposed handling |
| --- | --- | --- | --- |
| Q1 | Identity source: A, B or C | `gmacario` | **Decided: A** (2027-01-01), recorded in ADR 0012 |
| Q2 | Does the .NET portal need to list the caller's available sources, not only assistants? | Portal team | Additive field in `GET /config` if so |
| Q3 | Should ADR 0004's chunkers and embedding providers become an extension point too? | Maintainers | Not now: no deployment has asked. The entry-point mechanism would fit if one does |
| Q4 | Tool retrieval past ~20 sources per assistant | Maintainers | Revisit when an assistant reaches it; measure first with `sme-chatbot-eval` |
| Q5 | On-behalf-of needs the backend to hold a client secret or certificate for the exchange | Security | A dedicated app registration per deployment, secret from the chart's Secret |
| R1 | A live source's records may lack access keys for some operations | — | Fail closed: the gate drops them, and the conformance kit catches it in the plugin's CI |
| R2 | The filtered SQLite database costs memory per distinct grant set | — | Cache with a cap, `SQL_FILTERED_DB_MAX_MB`; PostgreSQL for large data |
| R3 | Kind tools may lower answer quality compared with named per-source tools | — | Compare on the golden sets before removing the old names; keep them behind a flag for one release |
| R4 | A malicious or careless plugin runs with the backend's permissions | — | The allowlist, the derived image, the conformance kit, and code review. Stated, not solved (§4.4) |
| R5 | Revocation only at token expiry (option A) | — | Shorter token lifetime where needed; option C through a refiner later |
