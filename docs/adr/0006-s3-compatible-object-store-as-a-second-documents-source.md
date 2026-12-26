# 0006. Index an S3-compatible object store as a second source of the documents domain

- **Status:** Accepted
- **Date:** 2026-12-11

## Context

The `documents` domain had one source: DocumentService, ingested by
`sme-ingest-docsvc`. Documents that are not in DocumentService could not be
searched, and a deployment without DocumentService had an empty domain. Object
storage (Cubbit DS3, MinIO, AWS S3) is a cheap, standard place to keep files,
and every such store speaks the same API (issue #49).

Three things had to be decided: where the bucket's documents go, where their
access keys come from, and what happens when an object is deleted.

## Considered options

- **A separate domain with its own collection.** Keeps sources apart, but
  duplicates the tools and the system prompt, and a user would have to pick
  the right domain for each question.
- **The same collection, a second ingestor** (chosen). `search_documents`,
  `read_pages` and the access filter work unchanged.
- **Client library:** `boto3` (chosen), `minio`, or `httpx` with our own
  SigV4 signing. `boto3` is the most used, and it handles endpoint URLs,
  addressing styles, paging and retries. It adds about 15 MB to the image.

## Decision

- `sme-ingest-s3` writes into `CHROMA_DOCSVC_COLLECTION`, with
  `source = S3_SOURCE_LABEL` (default `S3`). It shares the write step
  (`ingestion/pipeline.py`) and the parsing and chunking with
  `sme-ingest-docsvc`.
- Document ids are `s3-` plus a hash of `<bucket>/<key>`. Versions are the S3
  `VersionId`, or the ETag on a bucket without versioning. Chunk ids carry a hash
  of the version, because S3 has no ordered version numbers.
- The business keys (`serial`, `category`, `customer`, `language`) come from
  the object's user metadata and from `S3_KEY_PATTERN` matched against the
  key. When both give a key and disagree, the object is skipped with a
  warning, so metadata cannot move a file out of the folder it was written
  to. The access filter of ADR-0003 applies to them unchanged.
- Deleted objects are removed only by `--prune`. Prune runs only after a
  complete, successful listing. It is refused with `--limit`, and refused when
  the listing is empty unless `--allow-empty-prune` is given. It deletes only
  chunks with the S3 source label in the listed bucket and prefix.
- The client uses `boto3`, imported lazily, and only read operations.

## Consequences

- An operator can make a document searchable by uploading it to a bucket,
  and a deployment can run without DocumentService.
- Access control still depends on the business keys being right. For S3, the
  person who uploads a file sets them, through metadata or its folder, so
  write access to the bucket decides who can see each document. A file
  with no `serial` is visible to every user who is not restricted to
  particular machines.
- `read_pages` used to select by `filename`, so a DocumentService document
  and an S3 document with the same name could be read as one. Since #63 it
  selects by `document_id`; a call that gives only a `filename` reads
  nothing when several visible documents have it.
- One more dependency (`boto3`/`botocore`) in the image.
