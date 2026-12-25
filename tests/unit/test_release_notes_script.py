"""scripts/release_notes_image.sh: the "Container images" section of a release's notes.

The script runs against a stub `gh` on PATH that keeps the release body in a
file, so these tests need bash but no network and no GitHub credentials.
"""

import os
import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "release_notes_image.sh"
MARKER = "<!-- release-chatbot.yml: container image -->"
TAG = "chatbotv2/v2.2.0"
IMAGE = "ghcr.io/b-arol-o/chatbotv2"
DIGEST_A = "sha256:" + "a" * 64
DIGEST_B = "sha256:" + "b" * 64
DIGEST_C = "sha256:" + "c" * 64
PLATFORMS = "linux/amd64,linux/arm64"

# `gh release view TAG --json body --jq ...` prints $STUB_DIR/body, or fails like
# gh does when the release does not exist; `gh release edit TAG --notes-file -`
# stores stdin as the new body. Each call is logged to $STUB_DIR/calls.
_STUB_GH = """#!/usr/bin/env bash
set -eu
echo "$*" >> "$STUB_DIR/calls"
case "$1 $2" in
  "release view")
    [ -f "$STUB_DIR/body" ] || { echo "release not found" >&2; exit 1; }
    cat "$STUB_DIR/body"
    echo  # gh --jq ends its output with a newline
    ;;
  "release edit")
    [ "$4 $5" = "--notes-file -" ] || { echo "stub gh: unexpected args: $*" >&2; exit 3; }
    cat > "$STUB_DIR/body"
    ;;
  *) echo "stub gh: unexpected args: $*" >&2; exit 3 ;;
esac
"""


@pytest.fixture
def stub(tmp_path):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    gh = bin_dir / "gh"
    gh.write_text(_STUB_GH)
    gh.chmod(0o755)
    return tmp_path


def _run(stub: Path, *args: str, timeout: float | None = None, **env: str) -> subprocess.CompletedProcess:
    argv = args or (TAG, PLATFORMS, f"{IMAGE}@{DIGEST_A}")
    environ = {
        "PATH": f"{stub / 'bin'}{os.pathsep}{os.environ['PATH']}",
        "STUB_DIR": str(stub),
        "GH_REPO": "B-AROL-O/chatbot-v2",
        **env,
    }
    return subprocess.run(
        ["bash", str(SCRIPT), *argv], env=environ, capture_output=True, text=True, check=False, timeout=timeout
    )


def _body(stub: Path) -> str:
    # newline="": keep \r\n as written, so the CRLF test sees the real bytes
    with (stub / "body").open(newline="") as f:
        return f.read()


def test_lists_every_image_after_the_generated_notes(stub):
    (stub / "body").write_text("## What's Changed\n* a change\n\n\n**Full Changelog**: x...y")

    result = _run(
        stub, TAG, PLATFORMS, f"{IMAGE}@{DIGEST_A}", f"{IMAGE}-gradio@{DIGEST_B}", f"{IMAGE}-ingest@{DIGEST_C}"
    )

    assert result.returncode == 0, result.stderr
    body = _body(stub)
    head, section = body.split(MARKER)
    assert head == "## What's Changed\n* a change\n\n\n**Full Changelog**: x...y\n\n"
    package = "https://github.com/B-AROL-O/chatbot-v2/pkgs/container/chatbotv2"
    assert section == (
        "\n## Container images\n"
        "\n"
        "For linux/amd64 and linux/arm64:\n"
        "\n"
        f"- [`ghcr.io/b-arol-o/chatbotv2:2.2.0`]({package}), digest `{DIGEST_A}`\n"
        f"- [`ghcr.io/b-arol-o/chatbotv2-gradio:2.2.0`]({package}-gradio), digest `{DIGEST_B}`\n"
        f"- [`ghcr.io/b-arol-o/chatbotv2-ingest:2.2.0`]({package}-ingest), digest `{DIGEST_C}`\n"
        "\n"
        "```bash\n"
        "docker pull ghcr.io/b-arol-o/chatbotv2:2.2.0\n"
        "docker pull ghcr.io/b-arol-o/chatbotv2-gradio:2.2.0\n"
        "docker pull ghcr.io/b-arol-o/chatbotv2-ingest:2.2.0\n"
        "```\n"
    )


def test_rerun_replaces_the_section_and_is_idempotent(stub):
    (stub / "body").write_text("Notes.")
    assert _run(stub).returncode == 0

    assert _run(stub, TAG, PLATFORMS, f"{IMAGE}@{DIGEST_B}").returncode == 0
    once = _body(stub)
    assert _run(stub, TAG, PLATFORMS, f"{IMAGE}@{DIGEST_B}").returncode == 0

    assert _body(stub) == once
    assert once.count(MARKER) == 1
    assert DIGEST_B in once and DIGEST_A not in once
    assert once.startswith("Notes.\n\n" + MARKER)


def test_keeps_notes_written_on_github_with_crlf(stub):
    # github.com stores notes edited in the browser with \r\n line endings
    (stub / "body").write_text("Highlights:\r\n- one\r\n- two\r\n\r\n", newline="")

    assert _run(stub).returncode == 0
    first = _body(stub)
    assert _run(stub).returncode == 0

    assert _body(stub) == first
    assert first.startswith("Highlights:\r\n- one\r\n- two\n\n" + MARKER)


def test_long_notes_with_trailing_whitespace_are_quick(stub):
    # a quadratic trailing-whitespace trim took ~10 s on 10 KB, minutes on 60 KB
    notes = "* a merged PR\n" * 5000 + "\n" * 50
    (stub / "body").write_text(notes)

    assert _run(stub, timeout=10).returncode == 0

    assert _body(stub).startswith(notes.rstrip() + "\n\n" + MARKER)


def test_empty_notes_get_only_the_section(stub):
    (stub / "body").write_text("")

    assert _run(stub).returncode == 0

    assert _body(stub).startswith(MARKER + "\n## Container images\n")


def test_pre_release_version_and_enterprise_host(stub):
    (stub / "body").write_text("rc")

    result = _run(
        stub, "chatbotv2/v2.3.0-rc.1", "linux/amd64", f"{IMAGE}@{DIGEST_A}", GH_HOST="ghe.example.com", GH_REPO="o/r"
    )

    assert result.returncode == 0, result.stderr
    body = _body(stub)
    assert f"docker pull {IMAGE}:2.3.0-rc.1\n" in body
    assert "For linux/amd64:\n" in body
    assert "(https://ghe.example.com/o/r/pkgs/container/chatbotv2), digest" in body


def test_three_platforms_read_as_a_list(stub):
    (stub / "body").write_text("x")

    assert _run(stub, TAG, "linux/amd64,linux/arm64,linux/s390x", f"{IMAGE}@{DIGEST_A}").returncode == 0

    assert "For linux/amd64, linux/arm64 and linux/s390x:\n" in _body(stub)


def test_missing_release_fails_without_editing(stub):
    result = _run(stub)

    assert result.returncode == 1
    assert "could not read the release" in result.stderr
    assert "release edit" not in (stub / "calls").read_text()


@pytest.mark.parametrize(
    ("tag", "images"),
    [
        ("v2.2.0", [f"{IMAGE}@{DIGEST_A}"]),  # not a chatbotv2 tag
        (TAG, []),  # no image
        (TAG, [IMAGE]),  # no digest
        (TAG, [f"{IMAGE}@"]),  # inspect printed nothing
        (TAG, [f"{IMAGE}@null"]),  # jq on a missing field
        (TAG, [f"{IMAGE}@sha256:abc"]),  # truncated
        (TAG, [f"{IMAGE}:2.2.0@{DIGEST_A}"]),  # the script adds the version itself
        (TAG, [f"{IMAGE}@{DIGEST_A}", f"{IMAGE}-gradio@"]),  # one bad image among good ones
    ],
)
def test_bad_input_fails_before_calling_gh(stub, tag, images):
    (stub / "body").write_text("x")

    result = _run(stub, tag, PLATFORMS, *images)

    assert result.returncode == 2
    assert not (stub / "calls").exists()
    assert _body(stub) == "x"


def test_requires_gh_repo(stub):
    (stub / "body").write_text("x")

    result = _run(stub, GH_REPO="")

    assert result.returncode != 0
    assert "GH_REPO" in result.stderr
    assert not (stub / "calls").exists()
