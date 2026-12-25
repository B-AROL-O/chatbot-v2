# S3 Ingestion (`sme-ingest-s3`)

How to make the PDF, DOCX and DOC files of a bucket on an S3-compatible object
store searchable in the `documents` domain
(`src/sme_chatbot/ingestion/ingest_s3.py`, CLI entry point `sme-ingest-s3`).
Any store that speaks the S3 API works: Cubbit DS3, MinIO, AWS S3, and others.
The decision behind it is [ADR-0006](../adr/0006-s3-compatible-object-store-as-a-second-documents-source.md).

The bucket's documents go into the same collection as DocumentService's
(`CHROMA_DOCSVC_COLLECTION` in `CHROMA_DOCSVC_DIR`). Chat users find them with
the same `search_documents` and `read_pages` tools, under the same access
rules. Their citations show the repository `S3` (`S3_SOURCE_LABEL`). The two
sources can feed one deployment, or either can be used alone.

## Prerequisites

A bucket, and an access key that can **read** it. Ingestion only lists, reads
object metadata and downloads (`ListObjectsV2`, `HeadObject`, `GetObject`). It
never writes to the bucket, so do not give it a key that can.

| Var | Default | Meaning |
| --- | --- | --- |
| `S3_ENDPOINT_URL` | none | the store's endpoint, e.g. `https://s3.cubbit.eu` |
| `S3_REGION` | `us-east-1` | the region the endpoint expects |
| `S3_BUCKET` | none | the bucket to index |
| `S3_PREFIX` | _(empty)_ | only keys starting with this are listed; `--prefix` overrides it |
| `S3_ACCESS_KEY_ID` / `S3_SECRET_ACCESS_KEY` | none | the read-only key (secrets) |
| `S3_ADDRESSING_STYLE` | `auto` | `path` for most self-hosted stores (MinIO), `virtual`, or `auto` |
| `S3_VERIFY_SSL` | `true` | verify the endpoint's TLS certificate; `false` (like an `http://` endpoint) logs a warning |
| `S3_CA_BUNDLE` | _(empty)_ | CA bundle file for a private endpoint; wins over `S3_VERIFY_SSL` |
| `S3_KEY_PATTERN` | `{category}/{serial}/{filename}` | where business keys come from when an object has no metadata for them; metadata must agree with it (below) |
| `S3_SOURCE_LABEL` | `S3` | stored as the chunks' `source`; `--prune` deletes only chunks with it |
| `S3_MAX_OBJECT_MB` | `200` | larger objects are skipped, and a download stops once it passes this |

If the endpoint, bucket or key is missing, the command exits with code 2 and
names the missing settings, before it opens the vector store.

### Cubbit DS3

In the Cubbit console, create the bucket and an access key limited to reading
it. Then set:

```bash
S3_ENDPOINT_URL=https://s3.cubbit.eu
S3_REGION=eu-west-1
S3_BUCKET=<your bucket>
S3_ACCESS_KEY_ID=<key id>
S3_SECRET_ACCESS_KEY=<secret>
```

_Check the endpoint and region against Cubbit's documentation for your tenant:
these are the public DS3 values at the time of writing._

### MinIO, for local testing

`minio/minio` is no longer on Docker Hub (the pull was refused on
2026-12-11), and the binaries at `dl.min.io` answer 410. Chainguard's build
works:

```bash
docker run -d --name minio -p 9000:9000 -v minio-data:/data \
  -e MINIO_ROOT_USER=minioadmin -e MINIO_ROOT_PASSWORD=minioadmin-secret \
  cgr.dev/chainguard/minio:latest server /data
```

Create a bucket and a read-only user with the MinIO client
(`cgr.dev/chainguard/minio-client`, command `mc`):

```bash
mc alias set local http://localhost:9000 minioadmin minioadmin-secret
mc mb local/docs
mc admin policy create local chatbot-ro ro-policy.json   # s3:ListBucket, s3:GetObject, s3:GetObjectVersion on docs and docs/*
mc admin user add local chatbot-reader <secret>
mc admin policy attach local chatbot-ro --user chatbot-reader
```

Then set `S3_ENDPOINT_URL=http://localhost:9000`, `S3_ADDRESSING_STYLE=path`,
`S3_BUCKET=docs` and the reader's key.

`sme-ingest-s3` logs a warning on an `http://` endpoint or with
`S3_VERIFY_SSL=false`. The access key stays safe either way, because requests
are signed rather than sending the secret. But someone on the network path
could rewrite the `x-amz-meta-*` headers, which decide who may see each
document. Use a verified `https://` endpoint outside local development.

## Business keys: user metadata, or the folder layout

The access filter ([ADR-0003](../adr/0003-access-filtering-via-business-key-metadata-at-query-time.md))
and the machine scope of a conversation work on four chunk keys: `serial`,
`category`, `customer` and `language`. An S3 object gets each one from:

1. **Its user metadata**, set when it is uploaded: `x-amz-meta-serial`,
   `x-amz-meta-category`, `x-amz-meta-customer`, `x-amz-meta-language`. For
   example:

   ```bash
   aws s3 cp Manuale.pdf s3://docs/Manuale.pdf --endpoint-url https://s3.cubbit.eu \
     --metadata serial=91123,category=manual,language=it
   ```

2. **Its key**, matched by `S3_KEY_PATTERN` relative to `S3_PREFIX`.
   With the default `{category}/{serial}/{filename}`, the key
   `manual/91123/Manuale.pdf` gives `category=manual` and `serial=91123`. Each
   placeholder matches one folder, and the last one takes the rest of the key.
   Only the four names above are used; other names, such as `{filename}`, only
   mark a position. Set `S3_KEY_PATTERN=` (empty) to use user metadata only.

Each key comes from whichever of the two gives it. **When both give a key and
the values differ, the object is skipped with a warning** (case is ignored when
comparing). A bucket often limits who may write by folder, so metadata must not
relabel a file as another folder's: `x-amz-meta-serial=m222` on
`manual/m111/Manuale.pdf` would otherwise put the file in machine M222's
answers. Fix the metadata or move the file, and the next run indexes it.

Whoever can write to the bucket decides who can see each document, through
its folder or, for keys the folder does not set, its metadata. Grant write
access with that in mind.

`serial`, `category` and `customer` are stored lowercase; `language` as given.
A key that neither source provides is left out, so a document with no `serial`
is only seen by users who are not restricted to particular machines. The run
logs a warning for each object that gets no keys at all. Other `x-amz-meta-*`
entries are stored too, with their values lowercased, but they never replace a
key the pipeline sets.

Each chunk also records `filename` (the key relative to `S3_PREFIX`, which is
what citations show), `s3_bucket` and `s3_key`.

## Running it

Outside Docker, run `uv run sme-fetch-model` once first: it downloads the embedding
model (about 480 MB).

```bash
uv run sme-ingest-s3 --dry-run       # what would be ingested, with each object's keys; writes nothing
uv run sme-ingest-s3 --limit 5       # the first 5 objects only
uv run sme-ingest-s3                 # everything under S3_PREFIX
uv run sme-ingest-s3 --prefix manual/   # one folder
```

In Docker Compose, use the `chatbot-ingest` service (see
[Docker deployment](docker-deployment.md#running-ingestion-no-source-checkout-needed)):

```bash
docker compose run --rm chatbot-ingest sme-ingest-s3 --dry-run
```

**Stop the backend first** when writing a store it has open, as with
`sme-ingest-docsvc` (see [Docker](docker-deployment.md#running-ingestion-no-source-checkout-needed)
and [Kubernetes](kubernetes-deployment.md#ingesting-documents)).

For each object:

- Folder markers, other extensions (matched case-insensitively), empty objects
  and objects over `S3_MAX_OBJECT_MB` are skipped, and the reason is logged.
  The size is checked in the listing, again just before the download, and
  while downloading.
- An object whose metadata contradicts its key on a business key is skipped,
  and the reason is logged.
- The document id is `s3-` plus a hash of `<bucket>/<key>`, so it is stable and
  never a DocumentService id. Its version is the S3 `VersionId` on a versioned
  bucket, otherwise the ETag.
- An object whose version is already indexed is skipped without a download, so
  re-running is cheap. If its user metadata has changed, its chunks are updated
  first (`refreshed` in the summary): on an unversioned bucket new metadata alone
  leaves the ETag, and so the version, as it was. A run with `--prefix` other
  than `S3_PREFIX` does not update them, because filenames and folder keys are
  relative to the prefix.
- A changed object is downloaded, re-indexed, and the chunks of its earlier
  version are deleted from the collection and from the keyword index.
- The download is pinned to the version just read. If the object is replaced
  during the run, it is skipped and picked up on the next run.

The run ends with `Done. N added, N updated, N refreshed, N skipped, N failed,
N pruned, collection size: N`. A failure on one object does not stop the run, and the exit
code is still 0. If the bucket cannot be listed (wrong endpoint or key, no such
bucket), the exit code is 1.

If the keyword index (`LEXICAL_INDEX_PATH`) exists, it is updated as documents
are written. If it does not, build it later with
`sme-ingest-docsvc --build-lexical-index`, which covers both sources.

## Removing deleted objects: `--prune`

A normal run only adds and updates. To remove the chunks of objects that are
no longer in the bucket:

```bash
uv run sme-ingest-s3 --prune --dry-run   # list what would be removed
uv run sme-ingest-s3 --prune
```

`--prune` deletes, from the collection and from the keyword index, the
documents with `source = S3_SOURCE_LABEL` in this bucket, under this prefix,
whose object was not in this run's listing. An object that is still there but
failed to ingest is kept. Prune never touches DocumentService documents or
other prefixes. Some cases are refused:

- **With `--limit`:** exit 2, because a partial listing would remove live
  documents.
- **After a failed listing:** exit 1, and nothing is removed.
- **When the listing finds no object at all but the index holds documents
  from that bucket and prefix:** exit 2, so a bucket emptied by mistake does
  not empty the index. If it was emptied on purpose, pass
  `--allow-empty-prune`. A mistyped prefix is harmless: nothing is indexed
  under it, so there is nothing to prune.

## Things to know

- **Same filename in DocumentService and S3:** citations show the filename,
  so two documents with the same name, one from each source, look alike in an
  answer. `read_pages` still reads the right one: it selects by
  `document_id`, and a call that gives only an ambiguous filename reads
  nothing and lists the candidates. S3 filenames include their folders, which
  makes this rare.
- **Scheduling:** the Helm chart runs ingestion on demand only. See
  [Kubernetes](kubernetes-deployment.md#ingesting-documents) for running
  `sme-ingest-s3` there.
