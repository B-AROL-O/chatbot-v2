# 0010. Declare data sources and assistants in one configuration file

- **Status:** Proposed
- **Date:** 2027-01-01

## Context

Adding a data source takes new code in `core/domains.py` and `tools/`, and a new
ingestion CLI for an indexed one. Configuration can only hide domains
(`ENABLED_DOMAINS`) or rename the documents domain (`DOCUMENTS_DOMAIN_*`). A
company with a document library, several databases and several internal APIs
would have to fork the repository (issue #55).

## Decision

- A deployment declares its **sources** (instances of known source types) and
  its **assistants** (what the API calls a `domain`: a prompt over some sources)
  in one YAML file, `PLATFORM_CONFIG_FILE`, together with the access map.
- Each source type validates its own blocks with a strict model; the core
  validates the rest and the cross-references. An invalid file stops startup,
  listing every problem by entry. `sme-chatbot-config check` runs the same
  validation offline.
- Secrets appear only as `${env:NAME}`; a literal value in a secret field is
  refused.
- Changes apply on **restart**. No hot reload.
- Without the file, the backend builds today's three domains from today's
  variables. Setting the file and one of those variables stops startup.
- Every chunk carries `source_id`. Removing a source leaves its chunks
  unreachable until `sme-ingest --prune-removed` deletes them.

Design and alternatives: [the platform design](../specs/2027-01-01-configurable-permission-aware-platform-design.md), §3.

## Consequences

- Adding or removing a source of a supported type is a configuration change
  and, for an indexed source, an ingestion run: no code, no new image.
- One ingestion entry point, `sme-ingest --source <id>`; the current CLIs become
  aliases.
- Startup does more work and can fail in more ways; each failure names the entry.
- A change needs a rolling restart. Accepted: it avoids a second, live code
  path for every startup check.
