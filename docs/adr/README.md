# Architecture Decision Records

Short, numbered records of architecture decisions that are **still in force**. One
decision per file, named `NNNN-short-slug.md`. A decision that is reversed is not
deleted — its status changes to *Superseded by NNNN* so the reasoning trail survives.

Format (keep it under a page):

```markdown
# NNNN. Title (imperative: "Split backend from frontends")

- **Status:** Proposed | Accepted | Superseded by NNNN
- **Date:** YYYY-MM-DD (when decided, not when written down)

## Context
What situation forced a decision.

## Decision
What was decided, stated as fact.

## Consequences
What this makes easier, what it makes harder, what it commits us to.
```

The first records here were **backfilled on 2026-07-07** from decisions already made
and implemented (their sources are cited inline). New decisions should get an ADR at
the time they are made — a table row in a spec marked "do not re-litigate" is a good
sign it deserves one.

A *Proposed* record is a decision under review, merged with the design that
argues for it; it becomes *Accepted* when that design is approved, and until
then the code does not follow it.

## Index

| ADR | Decision |
| ----- | ---------- |
| [0001](0001-backend-owns-chat-logic-frontends-are-thin-clients.md) | Backend owns all chat/RAG logic; frontends are thin HTTP/SSE clients |
| [0002](0002-read-only-sql-tool-with-two-defense-layers.md) | LLM SQL tool is read-only, enforced by two independent layers |
| [0003](0003-access-filtering-via-business-key-metadata-at-query-time.md) | Document access is filtered at query time via business-key chunk metadata |
| [0004](0004-pluggable-chunking-and-embeddings-recorded-in-the-index.md) | Chunking and embedding are pluggable; each index records the configuration it was built with |
| [0005](0005-litellm-as-optional-llm-backend.md) | LiteLLM is an optional in-process LLM backend behind `llm_api.py`; the OpenAI client stays the default |
| [0006](0006-s3-compatible-object-store-as-a-second-documents-source.md) | An S3-compatible bucket is a second source of the documents domain, in the same collection; deleted objects go only with `--prune` |
| [0007](0007-local-models-run-on-onnx-runtime.md) | The embedding model and the reranker run on ONNX Runtime, not PyTorch; same model, same vectors |
| [0008](0008-mcp-server-inside-the-backend-raw-tools-only.md) | The retrieval tools are served over MCP (streamable HTTP at `/mcp`) from inside the backend, with the chat endpoint's auth; no server-side LLM |
| [0009](0009-document-access-from-entra-app-roles-and-a-mapping-file.md) | In jwt mode the token's app roles decide which documents a caller reads, through the `ACCESS_MAP_FILE` mapping; no mapped role, no documents |
| [0010](0010-declare-data-sources-in-one-configuration-file.md) | *Proposed.* Sources and assistants are declared in one configuration file, validated at startup and applied on restart |
| [0011](0011-plugins-from-python-entry-points-access-enforced-by-the-core.md) | *Proposed.* Plugins load from allowlisted Python entry points; every access decision stays in the core |
| [0012](0012-per-source-access-from-app-roles-and-the-access-map.md) | *Proposed.* App roles and the access map grant per source; each source type has an enforcement point outside the LLM |
| [0013](0013-expose-sources-to-the-llm-by-kind-not-one-tool-per-source.md) | *Proposed.* The LLM sees one tool per kind of source, with schemas on demand, not one tool per source |
