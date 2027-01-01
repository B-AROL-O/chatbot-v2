# 0013. Expose sources to the LLM by kind, not one tool per source

- **Status:** Proposed
- **Date:** 2027-01-01

## Context

Each domain today has its own tool names (`search_documents`, `query_cdo_db`,
`search_manuals`). With sources declared in configuration (ADR 0010), one tool
per source would put every source's definition and schema in every request:
20 sources, 20 tools.

## Decision

- The LLM sees at most five tools, one per kind: `search` (indexed sources),
  `read_pages`, `query_sql`, `call_api` and `describe_source`. Each takes
  the source id as an argument, an enum of the assistant's sources that the
  caller may use. A kind with no such source is left out.
- The system prompt lists each available source as one line,
  `id — description`. Schemas, tables and operations come from
  `describe_source` when the model asks.
- At startup the core estimates each assistant's prompt and tool tokens and
  warns above `TOOL_BUDGET_TOKENS`.
- A router LLM call and embedding-based tool retrieval are rejected for now.

Design and alternatives: [the platform design](../specs/2027-01-01-configurable-permission-aware-platform-design.md), §5.3.

## Consequences

- The tool list stays the same size as sources are added; each source costs
  one prompt line.
- Tool names change, which SSE `tool_call` consumers and MCP clients see. The
  current names stay behind a flag for one release, and the golden sets
  compare the two before the old names go.
- The model needs one more round (`describe_source`) before querying an
  unfamiliar SQL source or API.
