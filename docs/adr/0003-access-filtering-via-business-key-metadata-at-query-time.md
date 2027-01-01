# 0003. Document access is filtered at query time via business-key chunk metadata

- **Status:** Accepted (implemented; the JWT claim mapping is [ADR-0009](0009-document-access-from-entra-app-roles-and-a-mapping-file.md))
- **Date:** 2026-07-02 — backfilled 2026-07-07 from
  [`docs/specs/2026-07-02-backend-split-and-docsvc-ingestion-plan.md`](../specs/2026-07-02-backend-split-and-docsvc-ingestion-plan.md)
  §1 ("Decisions already made") and §4.2–4.3

## Context

The `documents` domain (DocumentService corpus in ChromaDB collection `docsvc`)
must not return chunks a caller is not entitled to see. Two options: bake caller
entitlements into chunks at ingestion time (`user_id`/`tenant_id` tags), or tag chunks
with **business keys** and resolve entitlements per request.

## Decision

Chunks are stamped at ingestion with business-key metadata only: `document_id`,
`version_id`, `source`, `category`, plus flattened scalar keys from the document's
`metadata` object and `tags` array (`serial`, `customer`, …) — see
[the spec's §4.3](../specs/2026-07-02-backend-split-and-docsvc-ingestion-plan.md#43-docsvc-chunk-metadata-schema-chromadb-collection-docsvc)
for exactly which fields come from which source; `serial` is a `tags` key, not a
`metadata` key. **No user or tenant identifiers are written at
ingestion time.** At query time, the request's `RequestIdentity`
(`permitted_document_ids` + `scopes`) is translated by
`tools/access_filter.py::build_where()` into a ChromaDB `where` filter, so
out-of-scope chunks are **eliminated before retrieval**, not ranked lower. Callers can
narrow but never widen what identity permits; an empty permitted set matches nothing.

## Consequences

- Entitlement changes (user moves group, permission revoked) need no re-ingestion —
  only the identity resolution changes.
- The filter is exactly as trustworthy as the identity resolution feeding it. In
  `AUTH_MODE=jwt` the token's app roles map to `customer`, `serial` and
  `category` grants through `ACCESS_MAP_FILE` ([ADR-0009](0009-document-access-from-entra-app-roles-and-a-mapping-file.md));
  without that file a validated token is unrestricted.
- The chunks hold a copy of the business keys, so a change at the source counts only once
  ingestion has run. Every run therefore compares the keys of each document it lists and
  updates those that differ, even when the content is already indexed.
- Whoever can set a key that the filter reads decides who sees the document. Such a key has
  one source: `serial` comes from a DocumentService document's `tags`, never from its
  `metadata`, and neither can set a key the pipeline writes itself.
- ChromaDB metadata values are scalars only, so scoping dimensions must be expressible
  as flat key/value pairs.
