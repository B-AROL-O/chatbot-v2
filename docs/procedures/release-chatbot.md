# Releasing the Chatbot

How to cut a release of `sme-chatbot` and pull the resulting images. Driven by
[`.github/workflows/release-chatbot.yml`](../../.github/workflows/release-chatbot.yml),
triggered by pushing a tag.

---

## How it works

Pushing a tag matching `chatbotv2/vMAJOR.MINOR.PATCH[-prerelease]` (e.g.
`chatbotv2/v0.3.0`, `chatbotv2/v0.3.0-alpha.1`) runs the **Release Chatbot**
workflow, which:

1. Validates the tag, parses the version, and checks that `CHANGELOG.md` has a
   section for it. Without one, a stable release stops here.
2. Runs the test gate (`tests/unit`, `tests/backend_api`).
3. Builds the three images below for `linux/amd64` and `linux/arm64`, one runner
   per platform (arm64 under QEMU, up to 10 min), and pushes them untagged to GHCR
   (GitHub Container Registry).
4. Once every image is in for both platforms, tags each as one multi-platform
   image with the version. If any build fails, nothing is tagged and no Release
   is created. For a stable version, `latest` then moves on all three images, only
   after all of them have their version tag.
5. Creates a GitHub Release on the tag with auto-generated notes, unless one
   already exists (created in the Releases UI along with the tag).
6. Puts the version's `CHANGELOG.md` section at the top of the Release's notes,
   as **Highlights**. See
   [The highlights in the release notes](#the-highlights-in-the-release-notes).
7. Appends a **Container images** section to the Release's notes: for each image,
   the tag linked to its GHCR package, the digest of the multi-platform image, and
   the `docker pull` command. See
   [The images in the release notes](#the-images-in-the-release-notes).

| Image | Dockerfile target | Runs |
| --- | --- | --- |
| `ghcr.io/b-arol-o/chatbotv2` | `backend` | the FastAPI backend |
| `ghcr.io/b-arol-o/chatbotv2-gradio` | `gradio` | the Gradio frontend |
| `ghcr.io/b-arol-o/chatbotv2-ingest` | `ingest` | the ingestion commands |

Up to 2.6.0 there was only `chatbotv2`, which ran all three roles.

The pipeline authenticates its own push with the ephemeral `GITHUB_TOKEN`
(scoped via `permissions: packages: write` in the workflow) — no repo secret
is involved in publishing.

---

## Where the version lives

There is **no version file to bump**. The tag is the version, and the release
build stamps it into the images in three places:

| Where | How to read it | Set by |
| --- | --- | --- |
| `GET /health` → `version`, and OpenAPI `info.version` (backend only) | `curl -s http://<host>:8000/health` | `APP_VERSION` build arg → env var → `config.APP_VERSION` |
| OCI image labels | `docker inspect --format '{{index .Config.Labels "org.opencontainers.image.version"}}' <image>` | `docker build --label` in the release workflow's "Build & push" step |
| Image tag itself | `ghcr.io/b-arol-o/chatbotv2:0.3.0`, the same on all three images | the pushed git tag |

A build with no `APP_VERSION` build arg — any local `docker build`, or running
the app from a checkout — reports `dev`. That is the intended signal for "not
a release build", not a bug.

The one place that does **not** carry the release version is the Python
distribution metadata: `pyproject.toml` pins `version = "0.0.0"` as a fixed
placeholder, so `pip show sme-chatbot` and
`importlib.metadata.version("sme-chatbot")` say `0.0.0` in every image. That
is deliberate — nothing reads it at runtime, and `0.0.0` is
recognisably a placeholder rather than a stale real version. **Do not bump it
at release time**; use `/health` or the OCI labels to identify a deployment.

---

## Pre-flight checks

Before tagging:

- **For a stable version, issue #83 is merged.** Until then, release only
  pre-releases from `main`. A stable release moves `latest` of `chatbotv2` to an
  image with the backend alone, while Compose and the Helm chart still run Gradio
  and ingestion from it.
- The default branch (the branch releases are tagged from) is green —
  **CI Chatbot** passing on the exact commit you're releasing (it runs on
  `push` to that branch, not just on PRs; the workflow triggers on `main` and
  `dev-v2`, so the default branch must be one of those two):

  ```bash
  BRANCH=$(gh repo view --json defaultBranchRef --jq .defaultBranchRef.name)
  gh run list --workflow ci-chatbot.yml --branch "$BRANCH" --limit 1 \
    --json headSha,conclusion,status
  ```

  Check the reported `headSha` matches `git rev-parse "origin/$BRANCH"`. If there
  is **no run** for that commit, it is because the merge touched none of the
  workflow's path filter (`src/sme_chatbot/**`, `frontends/**`,
  `tests/unit/**`, `tests/backend_api/**`, `pyproject.toml`, `uv.lock`,
  `Dockerfile`, `.dockerignore`, `scripts/check_image.sh`,
  `scripts/release_notes_highlights.py`, `scripts/release_notes_image.sh`, the
  workflow itself) — a
  docs-only commit, or one that changes only other scripts, cannot move the
  test gate, so an absent run there is expected, not a
  missing signal. For anything else, an absent run means the release gate
  has not been exercised: don't tag until one appears.
- `uv run pytest tests/unit tests/backend_api` passes locally — the same gate
  the release workflow re-runs, so a local failure will fail the release too.
- `CHANGELOG.md` on that commit has a `## X.Y.Z — YYYY-MM-DD` section for the
  version, not `## Unreleased`. The release notes start with it, and the
  workflow stops without it.
- Decide the version. Check the latest tag: `git tag -l 'chatbotv2/v*' --sort=-v:refname | head -5`.
  The workflow warns (but doesn't block) if the new
  version isn't higher than the last one.
- Pre-releases (`-alpha.N`, `-rc.N`) never get `:latest` — only a stable
  `MAJOR.MINOR.PATCH` tag does.

---

## Cutting a release

Tag and push (no version file to bump — the tag *is* the version; see
[Where the version lives](#where-the-version-lives)):

```bash
git tag chatbotv2/v0.3.0
git push origin chatbotv2/v0.3.0
```

Or create the tag via the GitHub Releases UI on `github.com`, which pushes it
and triggers the workflow the same way.

**The push is what releases, not the tag.** `git tag` alone is a purely local
ref: nothing runs, no image is built, no Release appears. A tag created and
left unpushed looks identical to a released one in `git tag -l`, so confirm it
reached the remote before assuming the release is under way:

```bash
git ls-remote --tags origin | grep chatbotv2/v0.3.0
```

Watch the run under **Actions → Release Chatbot**. On success:

- A GitHub Release exists at the tag. Its notes start with **Highlights**,
  then come the auto-generated notes, and a **Container images** section is at
  the end. Wait for that section before announcing the release: it is the last
  step of the run.
- The three images are on GHCR with the version as their tag
  (and `:latest` if it wasn't a pre-release).

Then confirm that all three pull **anonymously** — a green run proves the push,
not that anyone can pull them:

```bash
docker logout ghcr.io
for NAME in chatbotv2 chatbotv2-gradio chatbotv2-ingest; do
  docker pull "ghcr.io/b-arol-o/$NAME:0.3.0"
done
```

`logout` first matters: a pull with your own stored credential succeeds even
while the package is private, which hides the problem. If the pull says
`unauthorized`, the package is not public yet — see
[Making the package public](#making-the-package-public). Expect this on the
**first release** to a package (and in a fork): GHCR creates the package
private, whatever the repository's visibility. So it will happen to
`chatbotv2-gradio` and `chatbotv2-ingest` the first time they are published.
Visibility is set once per package; later releases keep it.

### The highlights in the release notes

[`scripts/release_notes_highlights.py`](../../scripts/release_notes_highlights.py)
puts the version's section of `CHANGELOG.md` at the top of the Release's notes,
under `## Highlights`, with a link to the changelog. It joins the wrapped lines
of each paragraph and list item, because GitHub keeps line breaks in release
notes.

- The text comes from the tagged commit. To correct it after the release, edit
  the notes on GitHub, and `CHANGELOG.md` too.
- Notes that already have a **Highlights** heading, for example written in the
  Releases UI, are left as they are.
- A pre-release needs no section of its own. Without one, it gets no
  highlights.

To add them by hand, run the script from a checkout of the tag, with a `gh`
signed in to an account that can edit the repository's releases. Running it
again is safe:

```bash
GH_REPO=B-AROL-O/chatbot-v2 scripts/release_notes_highlights.py chatbotv2/v0.3.0
```

With `--print` it only writes the section to the terminal, to paste into the
notes.

### The images in the release notes

The workflow's last step,
[`scripts/release_notes_image.sh`](../../scripts/release_notes_image.sh),
appends this to the Release's notes:

````markdown
<!-- release-chatbot.yml: container image -->
## Container images

For linux/amd64 and linux/arm64:

- [`ghcr.io/b-arol-o/chatbotv2:0.3.0`](https://github.com/B-AROL-O/chatbot-v2/pkgs/container/chatbotv2), digest `sha256:…`
- [`ghcr.io/b-arol-o/chatbotv2-gradio:0.3.0`](https://github.com/B-AROL-O/chatbot-v2/pkgs/container/chatbotv2-gradio), digest `sha256:…`
- [`ghcr.io/b-arol-o/chatbotv2-ingest:0.3.0`](https://github.com/B-AROL-O/chatbot-v2/pkgs/container/chatbotv2-ingest), digest `sha256:…`

```bash
docker pull ghcr.io/b-arol-o/chatbotv2:0.3.0
docker pull ghcr.io/b-arol-o/chatbotv2-gradio:0.3.0
docker pull ghcr.io/b-arol-o/chatbotv2-ingest:0.3.0
```
````

Each digest is the multi-platform index's: `docker pull
ghcr.io/b-arol-o/chatbotv2@<digest>` gets exactly this release on either
platform, even if the version tag is ever moved. `:latest` is deliberately
not mentioned, as it moves on to the next release.

The HTML comment is a marker. Everything from it on is replaced when the
section is written again, so:

- **When editing the notes by hand, keep the section last and keep its
  marker.** Text added below the marker is lost on the next run; without the
  marker, the next run adds a second section.
- Notes written in the Releases UI before the tag was pushed are kept: the
  section goes after them.

#### Adding the images to the release notes by hand

For a release published before this step existed, or to repair the section.
Re-running an old workflow run does not work: a re-run uses the workflow file
of the tagged commit, and the platform digests it needs are kept for one day
only. Run the script from a checkout instead, with a `gh` signed in to an
account that can edit the repository's releases:

```bash
VERSION=0.3.0
IMAGES=()
# up to 2.6.0: chatbotv2 only
for NAME in chatbotv2 chatbotv2-gradio chatbotv2-ingest; do
  IMG=ghcr.io/b-arol-o/$NAME
  IMAGES+=("$IMG@$(docker buildx imagetools inspect "$IMG:$VERSION" \
    --format '{{json .Manifest}}' | jq -r .digest)")
done
GH_REPO=B-AROL-O/chatbot-v2 scripts/release_notes_image.sh \
  "chatbotv2/v$VERSION" linux/amd64,linux/arm64 "${IMAGES[@]}"
```

The images must pull anonymously for `imagetools inspect` to work without a
`docker login`. Running it again is safe: it replaces the section.

### After the release: point the Helm chart at it

The Helm chart deploys its `appVersion` unless `image.tag` is set (see
[`kubernetes-deployment.md`](kubernetes-deployment.md)). Once the image
pulls, open a PR that sets `appVersion` in `charts/chatbotv2/Chart.yaml` to the
new version and bumps the chart's own `version`. The chart's CI installs it on
kind with that image, so the PR also checks the release runs on Kubernetes.

---

## Pulling the image

The registry is **GHCR** (`ghcr.io`, GitHub's own container registry). The
`chatbotv2` package is public, so it pulls anonymously, with no login and no token.
The other two work the same way once their packages are public:

```bash
docker pull ghcr.io/b-arol-o/chatbotv2:0.3.0
# or the floating stable tag:
docker pull ghcr.io/b-arol-o/chatbotv2:latest
```

### If the pull fails with `unauthorized`

An anonymous pull is refused in two cases:

- **The package is not public (yet).** A GHCR package has its own visibility,
  separate from the repository's: a newly published package starts private
  and stays so when the repository is made public. An owner of the
  organization makes it public once — see
  [Making the package public](#making-the-package-public). Until then — and
  in any fork that keeps its package private — pull with a credential, as
  below.
- **A stale credential is stored for `ghcr.io`.** An expired token in the
  Docker config is rejected even for a public image. Run
  `docker logout ghcr.io` and pull again.

To pull a private package, the Docker CLI needs its own credential (being
signed in to `github.com` in a browser does not help):

1. Create a personal access token (classic) on `github.com` with the
   `read:packages` scope: `https://github.com/settings/tokens`.
2. Log in once:

   ```bash
   echo "<your-PAT>" | docker login ghcr.io \
     -u <your-github-username> --password-stdin
   ```

3. Pull as above.

If the pull is still `unauthorized` after logging in, your GitHub account
lacks read access to the package itself (package permissions are managed
separately from repository permissions, under the package's **Manage access**
settings) — ask an owner of the package to grant it.

### Making the package public

Done once per package, by an owner of the organization, on `github.com`:

1. Open the package page:
   `https://github.com/orgs/B-AROL-O/packages/container/package/chatbotv2`
   (or `…/chatbotv2-gradio`, `…/chatbotv2-ingest`).
2. **Package settings → Danger Zone → Change visibility → Public**, then type
   the package name to confirm. The change is not saved until it is
   confirmed: the page header should now read **Public**.
3. If **Public** is not offered, or the package reverts to private, the
   organization does not allow public packages. An owner enables it under
   **Organization settings → Packages → Package creation** (tick **Public**),
   then repeats step 2. In an Enterprise with managed users, public packages
   may not be allowed at all.

Verify anonymously, as in [Cutting a release](#cutting-a-release)
(`docker logout ghcr.io`, then `docker pull`). Without Docker, ask GHCR for an
anonymous pull token — `200` with a `token` means public, `401
authentication required` means still private:

```bash
curl -s -w ' HTTP %{http_code}\n' \
  "https://ghcr.io/token?scope=repository:b-arol-o/chatbotv2:pull"
```

---

## Rolling back

There's no delete/unpublish step — roll back by pointing consumers at the
previous version's tag, the same one for all three images:

```bash
docker pull ghcr.io/b-arol-o/chatbotv2:<previous-version>
```

To move the floating `:latest` tag back to a previous stable release, re-run
the release workflow's tag/push logic manually against that version, or ask
whoever operates the deployment to pin the compose/deployment config to the
explicit previous version tag instead of `:latest`.

---

## Troubleshooting

| Symptom | Likely cause |
| --- | --- |
| `pip show sme-chatbot` in the image says `0.0.0` | Expected — the Python metadata version is a fixed placeholder; read the release from `GET /health` or the OCI labels, see [Where the version lives](#where-the-version-lives) |
| `GET /health` reports `"version": "dev"` | The image was built without the `APP_VERSION` build arg — i.e. it is not a release-workflow build |
| Tag push doesn't trigger the workflow | Tag doesn't match `chatbotv2/vMAJOR.MINOR.PATCH[-prerelease]` — check the regex in the workflow's "Validate tag & parse version" step |
| Tag exists locally but there's no Release and no workflow run | The tag was never pushed — `git tag -l` shows local tags too. Check with `git ls-remote --tags origin`, then `git push origin <tag>` |
| Anonymous `docker pull` → `unauthorized` right after the first release | The package was created private — see [Making the package public](#making-the-package-public) |
| `docker pull` → `unauthorized` | No `docker login` done yet, or your PAT lacks `read:packages` — see [Pulling the image](#pulling-the-image) |
| `docker pull` → `unauthorized` even after login | Your account lacks read access to the package — ask a repo admin to grant it via the package's "Manage Actions access" settings |
| Only some of the images have the new version tag, and there is no Release | GHCR failed while the images were being tagged. `latest` has not moved, unless the log shows that the version tags were all done. Re-run the failed job within a day, while the digests it needs are kept |
| The Release has no **Container images** section | The run failed or was cancelled before its last step, or the release predates it: add it by hand, see [Adding the images to the release notes by hand](#adding-the-images-to-the-release-notes-by-hand) |
| The Release has two **Container images** sections | The marker comment was deleted while editing the notes by hand: delete the older section, then run the script again |
| Push step fails in CI | GHCR (Packages) may not be enabled for the repo/org — see the archive fallback commented in the workflow (attach the image to the Release instead) |
