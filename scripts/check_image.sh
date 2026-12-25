#!/usr/bin/env bash
# Checks an image built from the Dockerfile: what must not be in it, its size, and
# that it works with the restrictions it is deployed with (read-only file system, no
# capabilities) and without a network.
#
# Run by ci-chatbot.yml on the linux/amd64 images. By hand, for example:
#   docker build --target gradio -t chatbot-gradio:local .
#   scripts/check_image.sh gradio chatbot-gradio:local
#
# Usage: scripts/check_image.sh TARGET IMAGE
#   TARGET  the Dockerfile target it was built from: backend, gradio or ingest
set -euo pipefail

if [ "$#" -ne 2 ]; then
  echo "usage: $0 backend|gradio|ingest IMAGE" >&2
  exit 2
fi
target=$1 image=$2

# In no image: test and build tools, and what replaced PyTorch made unnecessary.
forbidden="pip torch transformers sentence-transformers kubernetes openpyxl pytest respx"
# The limits (unpacked MB) leave about 10% of room: raise them on purpose, not to pass.
case "$target" in
  backend) max_mb=1150 forbidden+=" gradio pandas pymupdf python-docx boto3 msal" ;;
  gradio) max_mb=550 forbidden+=" sme-chatbot chromadb onnxruntime openai langfuse pymupdf boto3 msal" ;;
  ingest) max_mb=1300 forbidden+=" gradio pandas fastapi openai langfuse" ;;
  *) echo "error: unknown target '$target'" >&2; exit 2 ;;
esac

here=$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)
restricted=(--network none --read-only --tmpfs /tmp --cap-drop ALL --security-opt no-new-privileges)
failed=0
fail() { echo "FAIL $target: $*" >&2; failed=1; }

# The sum of the layers: `docker image inspect` counts the compressed ones too on
# some Docker versions.
size_mb=$(docker history --human=false --format '{{.Size}}' "$image" | awk '{s += $1} END {print int(s / 1e6)}')
echo "$target: $size_mb MB unpacked (limit $max_mb)"
[ "$size_mb" -le "$max_mb" ] || fail "$size_mb MB unpacked is over the limit of $max_mb MB"

setuid=$(docker run --rm --network none --user 0 --entrypoint find "$image" / -xdev -type f -perm /6000)
[ -z "$setuid" ] || fail "setuid or setgid files: $(paste -sd' ' <<<"$setuid")"

# shellcheck disable=SC2086 # one argument per package
docker run --rm -i --network none "$image" python - $forbidden <<'PY' || fail "see above"
import importlib.metadata
import importlib.util
import os
import sys

# The virtual environment, and the interpreter it was made from.
base = f"{sys.base_prefix}/lib/python{sys.version_info.major}.{sys.version_info.minor}/site-packages"
installed = {d.name.lower().replace("_", "-") for d in importlib.metadata.distributions(path=[*sys.path, base])}
problems = [f"package {name} is installed" for name in sys.argv[1:] if name in installed]
if importlib.util.find_spec("ensurepip"):
    problems.append("ensurepip can install pip")
if os.getuid() != 1000:
    problems.append(f"runs as uid {os.getuid()}, not 1000")
problems += [f"the application can write to {d}" for d in ("/app", sys.prefix, "/app/src", "/app/frontends") if os.access(d, os.W_OK)]
print("\n".join(problems), end="\n" if problems else "")
sys.exit(bool(problems))
PY

# The model must be in the image, and give the vectors the existing stores were built with.
if [ "$target" != gradio ]; then
  docker run --rm "${restricted[@]}" -v "$here/tests/fixtures/embedding:/reference:ro" "$image" \
    python /reference/check_reference.py || fail "the embedding model does not give the reference vectors"
fi

if [ "$target" = ingest ]; then
  docker run --rm "${restricted[@]}" "$image" \
    sh -ec 'command -v antiword; sme-ingest-docsvc --help; sme-ingest-s3 --help' >/dev/null \
    || fail "the ingestion commands or antiword do not run"
else
  # The default command, until the image's own HEALTHCHECK passes. The backend needs an
  # LLM endpoint to start, but doesn't call it.
  container=$(docker run -d "${restricted[@]}" -e LLM_BASE_URL=http://localhost:1/v1 -e LLM_API_TOKEN=none "$image")
  trap 'docker rm -f "$container" >/dev/null' EXIT
  health=starting
  for _ in $(seq 60); do
    health=$(docker inspect --format '{{if .State.Running}}{{.State.Health.Status}}{{else}}exited{{end}}' "$container")
    [ "$health" = starting ] || break
    sleep 1
  done
  if [ "$health" != healthy ]; then
    docker logs "$container" 2>&1 | tail -n 20 >&2
    fail "the container is $health"
  fi
fi

[ "$failed" -eq 0 ] || exit 1
echo "$target: ok"
