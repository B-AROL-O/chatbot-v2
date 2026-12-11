---
name: upstream-pr
description: Port this repo's new commits to the public upstream repository as a draft PR, with every trace of the private deployment scrubbed from content, commit messages and metadata. Use when asked to send, upstream, contribute or open a PR with chatbot-core's changes to the public upstream.
argument-hint: "[optional: commits or range to port; default: everything on origin/main not yet upstream]"
---

# Port commits to the public upstream as a draft PR

This repo and its public upstream diverged after an initial shared snapshot. Each port re-applies this repo's commits on top of the upstream base branch, with everything private removed. Never push `origin/main` itself. Its merge commits name private branches, its authors use private emails, and its history is not upstream's history.

The one acceptable outcome: **the diff, the commit messages, the commit metadata and the PR body contain nothing from the private deployment.** Stop and ask before publishing anything you are not sure about.

## Configuration (lives outside this repo)

Everything deployment-specific comes from the superproject that pins this repo as a submodule, never from this repo. That includes the upstream URL, the deny-list, the author identity to publish under, and the identifier replacement map:

```bash
CORE=$(git rev-parse --show-toplevel)
SUPER=$(git -C "$CORE" rev-parse --show-superproject-working-tree)
CONF=${UPSTREAM_PR_CONFIG:-$SUPER/upstream-pr.conf}
```

`$CONF` is a shell file defining:

| Variable | Meaning |
| --- | --- |
| `UPSTREAM_URL` | HTTPS clone URL of the public repo |
| `UPSTREAM_REPO` | `owner/name`, for `gh --repo` |
| `UPSTREAM_BASE` | base branch, usually `main` |
| `AUTHOR_NAME`, `AUTHOR_EMAIL` | the identity every ported commit is authored and committed as |
| `DENY_REGEX` | case-insensitive ERE; any match in published text is a leak |
| `ALLOW_REGEX` | case-insensitive ERE for matches that are fine (e.g. the upstream org's own name) |
| `SKIP_SUBJECT_REGEX` | commit subjects never ported (private automation, sync chores) |
| `SCRUB_SED` | path to a sed script applied to every patch: the persistent map from private identifiers to synthetic ones |

If `$CONF` or `$SCRUB_SED` is missing, stop and ask the user for the values. Do not guess them, and never write them into this repo.

The sed map is persistent on purpose. Once an identifier has been replaced upstream, every later patch whose context includes it must be rewritten the same way, or it won't apply. Rules must not touch hex strings, because the patches' `index` lines are used for the 3-way fallback.

## Procedure

### 1. Scratch clone (not a worktree)

Work in a fresh clone under the session scratchpad, so this checkout (often a pinned, detached submodule) is never moved:

```bash
W=<scratchpad>/upstream-port
git clone -q --no-local "$CORE" "$W" && cd "$W"
git fetch -q "$(git -C "$CORE" remote get-url origin)" main:refs/remotes/src/main
git fetch -q "$UPSTREAM_URL" "$UPSTREAM_BASE:refs/remotes/up/$UPSTREAM_BASE"
git config user.name "$AUTHOR_NAME"; git config user.email "$AUTHOR_EMAIL"
git switch -q -c <branch> "up/$UPSTREAM_BASE"
```

Name `<branch>` after the content (`feat/...`, `fix/...`). Use a clone rather than `git worktree`: `git filter-branch` refuses to run in a linked worktree, and you may need it for a fix-up.

### 2. Pick the commits

The merge base stays at the original snapshot forever, because ported commits get new SHAs. So `up..src` lists every commit since then, including ones already ported. Classify each one in `git log --reverse --no-merges --format='%h %s' up/$UPSTREAM_BASE..src/main`:

- **Already upstream:** its subject, after the sed map, matches an upstream subject case-insensitively (`git log --format=%s up/$UPSTREAM_BASE`). Dependabot subjects differ in case (`bump` / `Bump`).
- **Dependency bump upstream already has:** `uv.lock` on `up/$UPSTREAM_BASE` pins that version or a newer one. Skip it.
- **Private automation:** the subject matches `SKIP_SUBJECT_REGEX`, or the commit only touches files that reference private infrastructure (issue templates and workflows managed by a private repo, for example). Skip it.
- **Port:** everything else, in original order.

If the user named commits, port only those. Show the classification table in your reply. Ask only about a commit you cannot classify.

### 3. Port each commit through the scrub map

```bash
for c in <commits to port>; do
  git format-patch -1 --stdout "$c" \
    | sed -e "1,/^\$/ s/^From: .*/From: $AUTHOR_NAME <$AUTHOR_EMAIL>/" \
          -e '/^\(Closes\|Fixes\|Resolves\|Refs\) #[0-9]\+$/d' \
          -f "$SCRUB_SED" \
    | git am -3 -q || break
done
```

- The `From:` rewrite fixes the author. The committer comes from the clone's config. Never keep a private email or a "(Company)" suffix in a name.
- Issue references (`Closes #11`) point at this repo's private tracker. Upstream would link them to unrelated issues or PRs, so they go.
- Never use `cherry-pick -x`: its "(cherry picked from commit …)" line publishes private SHAs.
- If `git am` stops on a conflict, resolve it when it is context drift against upstream's own changes. If upstream changed the same logic, stop and ask.
- Rewrite by hand (`git rebase -i` is unavailable; use `git commit --amend` on a re-applied series, or `filter-branch --msg-filter` in this clone) any message that names the private repo, its SHAs, its customers, its people or its infrastructure (e.g. "Ported from <private-repo> <sha>").

### 4. Audit (the gate; every check must come back empty)

```bash
B=up/$UPSTREAM_BASE
leak() { grep -iE "$DENY_REGEX" | grep -viE "${ALLOW_REGEX:-^\$}"; }
git diff $B HEAD | grep '^+' | grep -v '^+++' | leak               # added lines
git log --format='%an%n%ae%n%cn%n%ce%n%B' $B..HEAD | leak           # metadata and messages
git log --format=%B $B..HEAD | grep -nE '#[0-9]+|cherry picked'     # stray tracker refs, private SHAs
```

Then look for **real identifiers**, which a deny-list cannot catch: serial numbers, document names, customer names, hostnames, emails. List the tokens in added lines that upstream does not contain but the private superproject does:

```bash
git diff $B HEAD | grep '^+[^+]' \
  | grep -oE '[A-Za-z]{0,2}[0-9]{4,}[A-Za-z]?|[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+|[a-z0-9-]+(\.[a-z0-9-]+)+\.[a-z]{2,}' \
  | sort -u | while read -r t; do
      git grep -qiF "$t" $B && continue
      git -C "$SUPER" grep -qiF "$t" HEAD -- . ':!external' && echo "SUSPECT: $t"
    done
```

Every `SUSPECT` is presumed real. Add a rule mapping it to a synthetic value of the same shape to `$SCRUB_SED` (in the superproject), then redo steps 1–3 from a fresh clone. Also read the test fixtures and doc examples the diff adds: names, places and product details that look real get the same treatment.

Last check: pre-existing upstream hits must not grow. `git grep -ciE "$DENY_REGEX" $B` and `... HEAD` must give the same per-file counts.

### 5. Verify

```bash
uv run pytest tests/unit tests/backend_api -q
uvx ruff check .
```

Report the actual counts. A failure introduced by the port (a scrubbed value a test depends on) is fixed in the sed map, not by hand-editing one commit.

### 6. PR body

Write it to a scratch file. Describe the changes on their own terms, with no private ticket numbers, deployment names or "ported from". End it with the attribution line your instructions give, then run the `leak` filter over the file.

### 7. Publish (outward-facing)

Publishing to a public repo cannot be undone. Proceed only if the user asked for the PR. Otherwise show the branch and body, then ask.

```bash
git push "$UPSTREAM_URL" "HEAD:refs/heads/<branch>"
gh pr create --repo "$UPSTREAM_REPO" --draft --base "$UPSTREAM_BASE" \
  --head <branch> --title "<title>" --body-file <body file>
```

- `gh` must be logged in to github.com (`gh auth status`). If it is not, give the user the command. Never extract a token from git's credential helper.
- Add reviewers (`--reviewer`) only when asked.
- Check open upstream PRs for overlap (`gh pr list --repo "$UPSTREAM_REPO" --json number,title,author,files`) and report which files they share with this one, so the user can decide the merge order.

### 8. Clean up

`rm -rf "$W"`. The clone holds the unscrubbed `src/main` refs. Leave no branch with unscrubbed commits anywhere. If the audit forced a new `$SCRUB_SED` rule, tell the user, because that file belongs to the superproject and needs committing there.

## Report

Lead with the PR URL, or why there is none. Then give:
- the commits ported and the commits skipped, with the reason for each
- each scrub applied (identifier → replacement, messages rewritten, authors reset)
- the audit result
- the test and lint counts
- any overlapping upstream PRs
