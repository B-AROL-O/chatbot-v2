#!/usr/bin/env bash
# Adds a "Container image" section to a chatbotv2 GitHub release's notes: the
# image tag (linked to the GHCR package), the `docker pull` command and the
# digest. The section starts with a marker, so a re-run replaces it instead of
# adding a second one. Everything from the marker on is replaced: keep the
# section last when editing the notes by hand.
#
# Run by release-chatbot.yml's `publish` job, after it creates the release.
# By hand, to add or fix the section of an existing release, see
# docs/procedures/release-chatbot.md "Adding the image to the release notes by hand".
#
# Usage: GH_REPO=OWNER/REPO scripts/release_notes_image.sh TAG IMAGE DIGEST PLATFORMS
#   TAG        the release tag, e.g. chatbotv2/v2.2.0
#   IMAGE      the image without a tag, e.g. ghcr.io/b-arol-o/chatbotv2
#   DIGEST     the multi-platform index's digest, sha256:<64 hex>
#   PLATFORMS  comma-separated, e.g. linux/amd64,linux/arm64
# Needs `gh` signed in with write access to the repository's releases. GH_HOST
# selects a GitHub Enterprise host (default github.com).
set -euo pipefail

# release-chatbot.yml's env sets it too
: "${TAG_PREFIX:=chatbotv2/v}"
MARKER='<!-- release-chatbot.yml: container image -->'

if [ "$#" -ne 4 ]; then
  echo "usage: GH_REPO=OWNER/REPO $0 TAG IMAGE DIGEST PLATFORMS" >&2
  exit 2
fi
tag=$1 image=$2 digest=$3 platforms=$4
: "${GH_REPO:?set GH_REPO=OWNER/REPO, the repository whose release to edit}"

version=${tag#"$TAG_PREFIX"}
if [ "$version" = "$tag" ]; then
  echo "error: tag '$tag' does not start with '$TAG_PREFIX'" >&2
  exit 2
fi
# an empty or "null" digest (a failed inspect upstream) must not reach the notes
if [[ ! "$digest" =~ ^sha256:[0-9a-f]{64}$ ]]; then
  echo "error: digest '$digest' is not sha256:<64 hex>" >&2
  exit 2
fi

# "a,b,c" -> "a, b and c"
platforms=${platforms//,/, }
case "$platforms" in
  *", "*) platforms="${platforms%, *} and ${platforms##*, }" ;;
esac

package_url="https://${GH_HOST:-github.com}/${GH_REPO}/pkgs/container/${image##*/}"

if ! notes=$(gh release view "$tag" --json body --jq '.body // ""'); then
  echo "error: could not read the release '$tag' in $GH_REPO (see above)" >&2
  exit 1
fi

# Everything before an earlier run's section, without trailing whitespace
# (notes edited on github.com end lines with \r\n), so repeated runs give the
# same notes byte for byte. One character at a time: bash's longest-suffix
# match on +([[:space:]]) is quadratic, ~10 s on 10 KB of notes.
notes=${notes%%"$MARKER"*}
while [[ $notes == *[[:space:]] ]]; do notes=${notes%[[:space:]]}; done

{
  [ -z "$notes" ] || printf '%s\n\n' "$notes"
  cat <<EOT
${MARKER}
## Container image

[\`${image}:${version}\`](${package_url}) for ${platforms}.

\`\`\`bash
docker pull ${image}:${version}
\`\`\`

Digest: \`${digest}\`
EOT
} | gh release edit "$tag" --notes-file -
echo "Added the container image section to the release notes: ${image}:${version}@${digest}"
