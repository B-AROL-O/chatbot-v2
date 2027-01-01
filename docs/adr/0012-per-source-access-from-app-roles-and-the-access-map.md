# 0012. Grant access per source from app roles and the access map

- **Status:** Proposed
- **Date:** 2027-01-01

## Context

ADR 0009 maps Entra app roles to the documents a caller may read, and refuses
a restricted caller on the domains that ignore the identity. With several
sources of several types (issue #55), each needs its own grant and a named
enforcement point. Roles could come from the identity provider, a user model
kept by the chatbot, or both.

## Decision

- Roles come from the **identity provider**, as in ADR 0009. No user store in
  the chatbot. A deployment that needs extra narrowing from another system uses
  an access refiner (ADR 0011), which can only narrow.
- The access map gains a per-source level: a role lists the sources it may use,
  each with its grant (access keys, and for SQL the visible columns). ADR 0009's
  rules hold: AND within a grant, OR across roles, an unrestricted role wins,
  no mapped role means nothing, the request's scope only narrows.
- A source a caller's roles do not name is left out of the assistant for that
  caller; the LLM never sees it.
- Enforcement per source type, always outside the LLM:
  - indexed documents: the Chroma `where`, with `source_id` (ADR 0003);
  - SQLite: an in-memory database holding only the granted rows and columns;
  - PostgreSQL: a login per grant profile, limited by the database itself;
  - REST: the user's token by on-behalf-of exchange, or a service account
    plus the result gate on declared record keys.
- Filtered views guarded by the SQLite authorizer, SQL rewriting and
  PostgreSQL session variables are rejected: each can be bypassed by a plain
  `SELECT` (see the design, §6.3).

Design and alternatives: [the platform design](../specs/2027-01-01-configurable-permission-aware-platform-design.md), §6.

## Consequences

- One reviewed file decides who sees what, for chat and MCP alike.
- Revocation takes effect at token expiry, not immediately.
- The SQLite filtered database costs memory per distinct grant set; large
  databases belong in PostgreSQL with database-enforced access.
- The on-behalf-of exchange needs an app registration and a secret or
  certificate for the backend.
