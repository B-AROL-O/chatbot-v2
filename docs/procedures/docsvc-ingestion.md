# DocumentService Ingestion (`sme-ingest-docsvc`)

How to run the `documents`-domain ingestion pipeline
(`src/sme_chatbot/ingestion/ingest_docsvc.py`, CLI entry point
`sme-ingest-docsvc`) — both its normal ingest mode and the `--backfill-tags`
mode added in WP3 to retrofit tag metadata onto chunks ingested before it
existed.

See [`specs/2026-07-02-backend-split-and-docsvc-ingestion-plan.md`
§4.3](../specs/2026-07-02-backend-split-and-docsvc-ingestion-plan.md#43-docsvc-chunk-metadata-schema-chromadb-collection-docsvc)
for the frozen chunk-metadata schema this pipeline implements.

## Prerequisites

DocumentService credentials configured in `.env`. Missing credentials fail
fast with guidance printed to stderr before any listing or download happens.

### Obtaining the credentials

DocumentService uses JWT Bearer auth with Entra ID **app roles** (`roles`
claim), obtained via the OAuth2 client-credentials flow. Ingestion only reads,
so it needs an app holding `Documents.Read`:

1. An Entra **app registration** for the ingestion.
2. The DocumentService app role `Documents.Read` assigned to that app's
   service principal, with **admin consent** granted.
3. A client secret for it.

| Var | Default | Meaning |
| --- | --- | --- |
| `DOCSVC_BASE_URL` | none | service base URL |
| `DOCSVC_VERIFY_SSL` | `true` | verify the service's TLS certificate |
| `DOCSVC_TENANT_ID` | _(unset)_ | Entra tenant id |
| `DOCSVC_AUTHORITY` | `https://login.microsoftonline.com/{tenant}` | MSAL authority (derived from tenant) |
| `DOCSVC_AUDIENCE` | _(unset)_ | resource / app-ID-URI, e.g. `api://<svc-app-id>` |
| `DOCSVC_SCOPE` | `<audience>/.default` | client-credentials scope override |
| `DOCSVC_READ_CLIENT_ID` / `DOCSVC_READ_CLIENT_SECRET` | _(unset)_ | the `Documents.Read` app |
| `DOCSVC_USER_ID` | _(unset)_ | optional `X-User-Id` audit header (GUID) |

Secrets go in `.env` only — never commit them.

---

## Normal ingestion

Outside Docker, run `uv run sme-fetch-model` once first: it downloads the embedding
model (about 480 MB).

```bash
uv run sme-ingest-docsvc --limit 5 --dry-run   # preview: list + parse decisions, no writes
uv run sme-ingest-docsvc --limit 5             # populate data/chroma_docsvc_db
uv run sme-ingest-docsvc                       # full run, no limit
```

In Docker Compose, use the `chatbot-ingest` service with the same arguments, here
and in the rest of this guide (see
[Docker deployment](docker-deployment.md#running-ingestion-no-source-checkout-needed)).
On Kubernetes, run [a Job](kubernetes-deployment.md#ingesting-documents).

```bash
docker compose run --rm chatbot-ingest sme-ingest-docsvc --limit 5
```

**Stop the backend first** when writing a store it has open, and start it again
afterwards. Until it restarts, one left running finds the new documents at best by
keyword.

For each document: remove its chunks if it is marked `deleted`, skip
unsupported extensions, bring its metadata up to date if it is already
indexed, and skip the rest if this version is (probed via the first chunk's
deterministic ID). Else download → parse → chunk → embed → write, then delete
any chunks left over from a prior version of the same document (`document_id`
match, `version_id` mismatch). Re-running is idempotent — already-ingested
documents add 0 chunks.

**Run it regularly, without filters.** The chunks carry a copy of the keys that
decide who may see a document, so a change in DocumentService counts only after
a run that lists the document:

- **Moved to another machine, renamed or re-tagged:** the metadata of its chunks
  is updated in the collection and the keyword index, without a download
  (`refreshed` in the summary). With `--tag serial:<old>`, a document that has
  left that machine is not listed, so its chunks keep the old serial.
- **Deleted:** removed when DocumentService lists it with `deleted: true`
  (`removed` in the summary). A document it no longer lists at all is removed
  only by [`--prune`](#removing-deleted-documents---prune).

A document's machine (`serial`) is taken from its tags only. The same key in its
`metadata` object is ignored, with a warning when the two differ.

**Logs hold no download links.** Files are downloaded from short-lived signed
URLs, which work for whoever has them. They are never logged, at any
`LOG_LEVEL`: a failed download shows the document and the HTTP status only.

Useful filters: `--category`, `--source`, `--tag key:value`, `--page-size`
(listing page size, default 50, capped at 100 server-side).

---

## Removing deleted documents: `--prune`

A normal run adds, updates, and removes what DocumentService marks deleted. To
also remove the documents it no longer lists:

```bash
uv run sme-ingest-docsvc --prune --dry-run   # list what would be removed
uv run sme-ingest-docsvc --prune
```

`--prune` does a normal run, then takes each indexed document that was not in
the listing and looks it up by its id. It is removed, from the collection and
from the keyword index, only if DocumentService does not have it (`404` or
`410`) or marks it deleted. Otherwise it is kept, with a warning that gives the
reason: the listing is read page by page, so a document can be missed when
others are deleted meanwhile. S3 documents are never touched: `sme-ingest-s3`
has [its own `--prune`](s3-ingestion.md#removing-deleted-objects---prune).

Some cases are refused, before anything is written:

- **With `--limit`, `--category`, `--source` or `--tag`:** exit 2, because a
  partial listing would make live documents look deleted. The same goes for
  `--backfill-tags`, `--backfill-offsets` and `--build-lexical-index`, which
  are not normal runs.
- **After a failed listing:** exit 1.
- **When the listing has none of the indexed documents:** exit 2, in case it is
  empty by mistake or `DOCSVC_BASE_URL` points at another DocumentService. If
  they were all deleted on purpose, pass `--allow-empty-prune`.

The index does not record which DocumentService a document came from. If one
collection holds documents of two of them, `--prune` against one removes the
documents of the other: do not use it there.

---

## `--backfill-tags` mode

Documents ingested before tag flattening existed (pre-WP1) have chunks
without `serial`/`doc_type`/etc. metadata. `--backfill-tags` patches those
keys onto **already-ingested** chunks without re-ingesting:

```bash
uv run sme-ingest-docsvc --backfill-tags --dry-run   # preview what would be patched
uv run sme-ingest-docsvc --backfill-tags --limit 20  # patch a batch
uv run sme-ingest-docsvc --backfill-tags             # patch everything
```

What it does and doesn't do, per document DTO:

- **Metadata-only.** Calls `collection.update()` (merges metadata onto
  existing chunk IDs) — never `collection.add()`. No download, no re-parsing,
  no re-embedding.
- **Skips documents not yet ingested.** If a document's `document_id` has no
  chunks in `docsvc` at all, backfill has nothing to patch (run normal
  ingestion for it instead).
- **Skips documents already fully tagged.** If every `tags`-derived key for
  a document already exists in its stored chunk metadata, there's nothing new
  to add. A key whose value has changed is left as it is: a normal run
  updates it.
- **Refuses to patch across a version mismatch.** If any stored chunk's
  `version_id` differs from the DTO's current `version_id` (e.g. an earlier
  run was interrupted mid stale-version-delete), the document is reported as
  `version_mismatch` and left alone — it needs normal re-ingestion, not a
  tag patch, so a backfill can't silently stamp new tags onto stale chunks.
- **Idempotent and resumable.** Safe to re-run, safe to `Ctrl-C` and resume
  later with the same filters — each document is patched independently and a
  document with nothing new to add is simply skipped on the next pass.
- **Same collision rule as normal ingestion** (§4.3): a `tags` key already
  present as a reserved key or as `metadata`-flattened data on that chunk is
  never overwritten.

Combine with `--category`/`--source`/`--tag`/`--limit` exactly as in normal
ingestion mode to scope a backfill run — for example, to backfill only
documents in one category first and check the run summary before continuing.

The run summary distinguishes `patched` / `skipped` / `version_mismatch` /
`failed` counts (normal-mode runs report `added` / `refreshed` / `removed` /
`skipped` / `failed` / `pruned` instead — there's no `patched` or
`version_mismatch` outcome in that mode).

---

## `--build-lexical-index` mode

Hybrid search (`RETRIEVAL_MODE=hybrid`, the default) fuses the dense
embeddings with a BM25 keyword index: a SQLite FTS5 file at
`LEXICAL_INDEX_PATH` (default `$CHROMA_DOCSVC_DIR/lexical_fts.sqlite3`).
Without that file the backend logs a warning and stays dense-only, so a
deployment keeps working before the index exists.

Build it from the chunks already in the collection:

```bash
uv run sme-ingest-docsvc --build-lexical-index
```

- **No DocumentService access, no re-embedding.** It reads every chunk from
  `docsvc` and writes the FTS5 file. It needs no credentials.
- **Builds aside, then swaps.** It writes `lexical_fts.sqlite3.building` and
  renames it into place, so a running API keeps its old index until restarted.
- **Kept current by normal ingestion.** Once the file exists, every document
  ingested afterwards is added to it (and its stale versions removed), and
  metadata updates and removals reach it too, so a
  rebuild is only needed after `--backfill-tags` (the index copies `serial`,
  `language`, … for pre-filtering) or if the file is lost.
- **Access control is unaffected.** The index is a recall aid only: every
  keyword hit is re-fetched from Chroma under the caller's `where` filter
  before it is returned.

## `--backfill-offsets` mode

Every chunk now records where it sits in its page (`char_start`, `char_end`),
and `read_pages` rebuilds a page from those offsets instead of from the
chunker's fixed overlap. Chunks ingested before that have no offsets;
`read_pages` still joins them the old way, so nothing needs reindexing and
their pages read exactly as before.

To store the offsets on those chunks anyway (DocumentService and S3 chunks
alike, since they share the collection):

```bash
uv run sme-ingest-docsvc --backfill-offsets --dry-run   # count what would be patched
uv run sme-ingest-docsvc --backfill-offsets
```

- **No DocumentService access, no re-embedding.** It reads the chunks'
  texts and metadata and writes the two keys; it needs no credentials.
- **Only pages it can be sure of.** It computes the offsets from each chunk's
  index and length, so it patches a page only when its chunks are exactly the
  fixed chunker's output. Any other page is logged, left without offsets, and
  keeps the old join.
- **Safe to re-run.** Chunks that already have offsets are counted and
  skipped.
