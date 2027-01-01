# 0011. Load plugins from Python entry points; keep access enforcement in the core

- **Status:** Proposed
- **Date:** 2027-01-01

## Context

Some deployments need sources the core will never ship, such as a proprietary
telemetry API, or an ingestion step such as OCR. Forking to add them drifts
from upstream. ADR 0004 chose built-in registries with no plugin loading for
chunkers and embeddings. Issue #55 requires that a plugin cannot bypass access
control.

## Decision

- Three extension points, each an entry-point group: **source types**
  (`sme_chatbot.source_types`), **ingestion steps**
  (`sme_chatbot.ingest_steps`) and **access refiners**
  (`sme_chatbot.access_refiners`). Plugins import only
  `sme_chatbot.platform.api`, versioned as `PLUGIN_API`.
- A plugin is installed into a derived image. It loads only if the platform
  file's `plugins` list names it with a matching version; a listed plugin that
  fails to load stops startup.
- The core keeps every step that decides access: resolving roles to grants,
  building the `where`, choosing the rows a SQL query sees, and the **result
  gate** that drops every live record whose access keys fall outside the
  caller's scope. Indexed plugins only list and fetch; the core searches their
  chunks. Refiners can only narrow: the core intersects what they return with
  what they were given.
- Plugins run a conformance kit (`sme_chatbot.platform.testing`) in their CI.

Design and alternatives: [the platform design](../specs/2027-01-01-configurable-permission-aware-platform-design.md), §4.

## Consequences

- A new source type needs no change to the core, and its records are filtered
  like any other.
- A plugin runs in-process with the backend's permissions. It cannot be
  sandboxed: the guarantee is structural plus code review, and a malicious
  plugin is out of reach of both. The allowlist, the derived image and pinned
  versions make the review possible.
- ADR 0004's "no plugin mechanism" stands for chunkers and embeddings; this
  mechanism could later cover them.
