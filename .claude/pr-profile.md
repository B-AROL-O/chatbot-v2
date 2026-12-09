# b-arol-o/chatbot-v2

| Key | Value |
| --- | --- |
| base | main |
| language | English |
| copilot | ask |
| never_review | gmacario |
| never_commit | `.env`, `data/` |
| conventions | `AGENTS.md`, `.ruff.toml`, `docs/operating-manual.md` |
| screenshots | off |

## Reviewers

| Handle | Reviews best |
| --- | --- |
| `aleche28` | telemetry / OTLP export (`src/sme_chatbot/telemetry/`, `alloy/`) |

## Notes

- No repo PR template: use the skill's default template.
- No `dev` branch; PRs go to `main`, the default branch, so `Closes #N` auto-closes.
- `gmacario` is the usual PR author, so GitHub refuses them as reviewer.
- Release PRs (changelog, Helm `appVersion`) usually go unassigned; ask anyway.
- In claude.ai cloud sessions GitHub GraphQL is refused, so Copilot review
  cannot be requested there; use REST (`gh api`) for everything else.
- `charts/chatbotv2/` changes must bump the chart `version` in `Chart.yaml`.
