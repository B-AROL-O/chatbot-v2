# 0009. Document access comes from the token's app roles, through a mapping file

- **Status:** Accepted
- **Date:** 2027-01-01
- **Issue:** #107. Completes [ADR-0003](0003-access-filtering-via-business-key-metadata-at-query-time.md),
  whose claim → scope mapping was a stub.

## Context

In `AUTH_MODE=jwt` a valid Entra ID token always mapped to an unrestricted
`RequestIdentity`: every authenticated caller saw the whole document library.
The chat endpoint could narrow that only through the `scope.machines` a
trusted client sends; the MCP endpoint ([ADR-0008](0008-mcp-server-inside-the-backend-raw-tools-only.md))
has no such scope, which is why `MCP_ENABLED` defaults off.

ADR-0003 already filters every document read through `build_where(identity)`
on business keys stamped on the chunks: `customer`, `serial`, `category`,
`document_id`. What was missing is where a caller's permitted values come from.

Options considered:

| Option | Token carries | Why not chosen |
| --- | --- | --- |
| **App roles + mapping file** (chosen) | `roles` | — |
| Group membership + mapping file | `groups` (object IDs) | Entra drops the claim for a user in more than 200 groups; handling that needs a Microsoft Graph call per user |
| Per-user lookup in an external store | `oid` | Needs an ACL API that does not exist yet, plus a cache to invalidate |

## Decision

- **Source.** The token's `roles` claim: Entra app roles, the claim
  `JWT_REQUIRED_ROLE` already reads. Roles are compared exactly, as Entra
  issues them.
- **Mapping.** A YAML file named by `ACCESS_MAP_FILE`, read once at startup.
  Each role grants one of:
  - `unrestricted: true`: the whole library, as before;
  - any of `customers`, `serials`, `categories`: lists of values of the
    chunk keys with the same name.

  ```yaml
  roles:
    Chatbot.Staff:
      unrestricted: true
    Chatbot.Acme:
      customers: [acme]
    Chatbot.Service.90001:
      serials: ["90001"]
      categories: [manual]
  ```

- **Combining.** Within one role the keys combine with AND (`serials` and
  `categories` above: the manuals of machine 90001). Across a caller's roles
  the grants combine with OR. An unrestricted role wins over every other.
- **Fails closed.** A token with no role in the file gets no documents. A file
  that does not parse, names an unknown key, or has an empty grant stops the
  backend at startup.
- **Narrowing only.** A chat request's `scope.machines` and a tool's own
  filters are ANDed with the grants: they narrow what the roles give, never
  widen it.
- **Domains that ignore the identity.** `sample_cdo` (SQL) and
  `sample_manuals` read no access keys. A caller whose roles restrict them
  gets 403 on those domains in chat, and an error from their tools over MCP,
  rather than all of their data. Unrestricted callers use them as before.
- **Without `ACCESS_MAP_FILE`** jwt mode keeps today's behaviour, every
  caller unrestricted, and logs a warning at startup, so existing deployments
  do not lose access on upgrade. `AUTH_MODE=dev` ignores the file.
- **MCP.** `MCP_ENABLED` stays off by default: an endpoint is opt-in. With an
  access map in jwt mode it is safe to turn on; the startup warning names MCP
  when it is on without one.

## Consequences

- Granting access is an Entra change (assign the app role) plus, for a new
  permission set, one entry in the file and a restart. Nothing is re-ingested
  (ADR-0003).
- Access is exactly as good as the chunk keys: a document without a
  `customer`, `serial` or `category` value is visible only to unrestricted
  callers and to grants that do not use that key.
- Each role must be defined in the app registration and assigned to users or
  groups in Entra; the file only interprets the role values.
- The lexical index translates the grants' `$or` so restricted callers keep
  their keyword recall; Chroma's re-fetch under the same `where` stays the
  access gate.
