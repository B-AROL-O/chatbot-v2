"""scripts/release_notes_highlights.py: the "Highlights" section of a release's notes.

Like test_release_notes_script.py, these run the script against a stub `gh` that
keeps the release body in a file: no network, no GitHub credentials.
"""

import os
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "release_notes_highlights.py"
TAG = "chatbotv2/v2.6.0"
GENERATED = "## What's Changed\n* a change by @someone\n\n\n**Full Changelog**: x...y"

CHANGELOG = """# Changelog

Release notes.

## Unreleased

- Not released yet

## 2.6.0 — 2026-12-25

New settings are off by default. Read the entries
marked "Changed" before upgrading.

1. Copy the new `docker-compose.yml` to every host that
   keeps its own copy.
2. Restart.

- `GRADIO_AUTH_USERNAME`: a login page. One password
  shared by everyone (issue
  #22), with no lockout
  - a nested item that is
    wrapped too
- Fixed: a search

```bash
## 2.5.0 is a comment here
docker compose \\
  up
```

## 2.5.0 — 2026-12-24

- An older entry
"""

HIGHLIGHTS = """## Highlights

New settings are off by default. Read the entries marked "Changed" before upgrading.

1. Copy the new `docker-compose.yml` to every host that keeps its own copy.
2. Restart.

- `GRADIO_AUTH_USERNAME`: a login page. One password shared by everyone (issue #22), with no lockout
  - a nested item that is wrapped too
- Fixed: a search

```bash
## 2.5.0 is a comment here
docker compose \\
  up
```

The same notes are in [`CHANGELOG.md`](https://github.com/o/r/blob/chatbotv2/v2.6.0/CHANGELOG.md).
"""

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
    [ -z "${STUB_EDIT_FAILS:-}" ] || { echo "HTTP 403" >&2; exit 1; }
    cat > "$STUB_DIR/body"
    ;;
  *) echo "stub gh: unexpected args: $*" >&2; exit 3 ;;
esac
"""


@pytest.fixture
def stub(tmp_path):
    gh = tmp_path / "bin" / "gh"
    gh.parent.mkdir()
    gh.write_text(_STUB_GH)
    gh.chmod(0o755)
    (tmp_path / "CHANGELOG.md").write_text(CHANGELOG, encoding="utf-8")
    return tmp_path


def _run(stub: Path, *args: str, **env: str) -> subprocess.CompletedProcess:
    environ = {
        "PATH": f"{stub / 'bin'}{os.pathsep}{os.environ['PATH']}",
        "STUB_DIR": str(stub),
        "GH_REPO": "o/r",
        **env,
    }
    argv = [sys.executable, str(SCRIPT), "--changelog", str(stub / "CHANGELOG.md"), *(args or (TAG,))]
    return subprocess.run(argv, env=environ, capture_output=True, text=True, encoding="utf-8", check=False)


def _body(stub: Path) -> str:
    return (stub / "body").read_bytes().decode()


def test_puts_the_changelog_section_before_the_generated_notes(stub):
    (stub / "body").write_text(GENERATED)

    result = _run(stub)

    assert result.returncode == 0, result.stderr
    assert _body(stub) == f"{HIGHLIGHTS}\n{GENERATED}"


def test_rerun_changes_nothing(stub):
    (stub / "body").write_text(GENERATED)
    assert _run(stub).returncode == 0
    first = _body(stub)

    result = _run(stub)

    assert result.returncode == 0
    assert "already have highlights" in result.stdout
    assert _body(stub) == first
    assert (stub / "calls").read_text().count("release edit") == 1


def test_highlights_written_by_hand_are_kept(stub):
    # github.com stores notes edited in the browser with \r\n line endings
    by_hand = b"Intro\r\n\r\n## Highlights\r\n\r\n- mine\r\n"
    (stub / "body").write_bytes(by_hand)

    assert _run(stub).returncode == 0

    assert (stub / "body").read_bytes() == by_hand


def test_other_notes_written_by_hand_keep_their_line_endings(stub):
    (stub / "body").write_bytes(b"The highlights are below.\r\n- mine\r\n")

    assert _run(stub).returncode == 0

    assert _body(stub) == f"{HIGHLIGHTS}\nThe highlights are below.\r\n- mine\r\n"


def test_empty_notes_get_only_the_highlights(stub):
    (stub / "body").write_text("")

    assert _run(stub).returncode == 0

    assert _body(stub) == HIGHLIGHTS


def test_print_writes_the_section_without_calling_gh(stub):
    result = _run(stub, "--print", TAG)

    assert result.returncode == 0, result.stderr
    assert result.stdout == HIGHLIGHTS
    assert not (stub / "calls").exists()


def test_last_section_of_the_changelog_and_enterprise_host(stub):
    result = _run(stub, "--print", "chatbotv2/v2.5.0", GH_HOST="ghe.example.com")

    assert result.returncode == 0, result.stderr
    assert "\n- An older entry\n" in result.stdout
    assert "(https://ghe.example.com/o/r/blob/chatbotv2/v2.5.0/CHANGELOG.md)" in result.stdout


@pytest.mark.parametrize("args", [(), ("--print",)])
@pytest.mark.parametrize(
    ("heading", "problem"), [("## 2.6.0 — 2026-12-25\n\n## 2.5", "is empty"), ("## 2.6.01\n\n- x\n", "is missing")]
)
def test_a_release_without_its_changelog_section_fails(stub, args, heading, problem):
    (stub / "CHANGELOG.md").write_text(f"# Changelog\n\n## Unreleased\n\n- x\n\n{heading}", encoding="utf-8")
    (stub / "body").write_text(GENERATED)

    result = _run(stub, *args, TAG)

    assert result.returncode == 1
    assert f"'## 2.6.0' section of CHANGELOG.md {problem}" in result.stderr
    assert not (stub / "calls").exists()


def test_a_pre_release_without_a_section_is_skipped(stub):
    (stub / "body").write_text(GENERATED)

    result = _run(stub, "chatbotv2/v2.6.0-rc.1")

    assert result.returncode == 0
    assert "no highlights for this pre-release" in result.stdout
    assert _body(stub) == GENERATED


def test_missing_release_and_failed_edit_are_errors(stub):
    missing = _run(stub)
    assert missing.returncode == 1
    assert "could not read the release" in missing.stderr
    assert "release edit" not in (stub / "calls").read_text()

    (stub / "body").write_text(GENERATED)
    assert _run(stub, STUB_EDIT_FAILS="1").returncode != 0
    assert _body(stub) == GENERATED


@pytest.mark.parametrize(("tag", "repo"), [("v2.6.0", "o/r"), ("chatbotv2/v", "o/r"), (TAG, "")])
def test_bad_input_fails_before_calling_gh(stub, tag, repo):
    (stub / "body").write_text(GENERATED)

    assert _run(stub, tag, GH_REPO=repo).returncode == 2

    assert not (stub / "calls").exists()
