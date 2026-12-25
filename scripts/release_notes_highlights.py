#!/usr/bin/env python3
"""Put a version's CHANGELOG.md section at the top of its GitHub release notes.

Adds a "Highlights" section, followed by a link to the changelog, before the
notes the release already has. Each paragraph and list item goes on one line,
because GitHub keeps line breaks in release notes. A release that already has a
Highlights heading is left alone, so notes written by hand stay and a re-run
changes nothing.

Run by release-chatbot.yml: with --print before anything is built, so a version
without a changelog section stops the release early, and without it once the
release exists. By hand, see docs/procedures/release-chatbot.md "The highlights
in the release notes".

Usage: GH_REPO=OWNER/REPO scripts/release_notes_highlights.py [--print] TAG
  TAG      the release tag, e.g. chatbotv2/v2.6.0
  --print  write the section to stdout and leave the release alone

A pre-release without a changelog section is skipped. Without --print, needs
`gh` signed in with write access to the repository's releases. GH_HOST selects a
GitHub Enterprise host (default github.com). Standard library only: the workflow
runs it with the runner's own Python.
"""

import argparse
import os
import re
import subprocess
import sys
from pathlib import Path

CHANGELOG = Path(__file__).resolve().parents[1] / "CHANGELOG.md"
# release-chatbot.yml's env sets it too
TAG_PREFIX = os.environ.get("TAG_PREFIX") or "chatbotv2/v"

_FENCE = re.compile(r"\s*(```|~~~)")
# A line that starts a block of its own: list item, heading, table row, quote.
_BLOCK_START = re.compile(r"\s*([-*+] |\d+[.)] |#{1,6} |\||>)")
_HIGHLIGHTS = re.compile(r"^#{1,6}[ \t]+highlights\b", re.IGNORECASE | re.MULTILINE)


def changelog_section(changelog: str, version: str) -> str | None:
    """The text under the version's `## ` heading, or None without that heading."""
    section: list[str] | None = None
    fenced = False
    for line in changelog.splitlines():
        if _FENCE.match(line):
            fenced = not fenced
        elif not fenced and line.startswith("## "):
            if section is not None:
                break
            if line.split()[1:2] == [version]:
                section = []
            continue
        if section is not None:
            section.append(line)
    return None if section is None else "\n".join(section).strip()


def unwrap(text: str) -> str:
    """Join the lines of each paragraph and list item; leave code blocks as they are."""
    out: list[str] = []
    fenced = joinable = False
    for line in text.splitlines():
        if _FENCE.match(line):
            fenced = not fenced
            joinable = False
        elif fenced or not line.strip():
            joinable = False
        elif joinable and not _BLOCK_START.match(line):
            out[-1] += " " + line.strip()
            continue
        else:
            joinable = True
        out.append(line.rstrip() if not fenced else line)
    return "\n".join(out)


def highlights(section: str, tag: str, repo: str, host: str) -> str:
    url = f"https://{host}/{repo}/blob/{tag}/CHANGELOG.md"
    return f"## Highlights\n\n{unwrap(section)}\n\nThe same notes are in [`CHANGELOG.md`]({url}).\n"


def main() -> int:
    parser = argparse.ArgumentParser(description="Put a version's changelog section at the top of its release notes.")
    parser.add_argument("tag", help=f"the release tag, e.g. {TAG_PREFIX}2.6.0")
    parser.add_argument("--print", action="store_true", dest="print_only", help="write the section to stdout only")
    parser.add_argument("--changelog", type=Path, default=CHANGELOG, help="default: the repository's CHANGELOG.md")
    args = parser.parse_args()

    version = args.tag.removeprefix(TAG_PREFIX)
    if version == args.tag or not version:
        parser.error(f"tag {args.tag!r} does not start with {TAG_PREFIX!r}")
    repo = os.environ.get("GH_REPO")
    if not repo:
        parser.error("set GH_REPO=OWNER/REPO, the repository of the release")

    section = changelog_section(args.changelog.read_text(encoding="utf-8"), version)
    if not section:
        problem = "is empty" if section == "" else "is missing"
        if "-" in version:
            print(f"The {version} section of {args.changelog.name} {problem}: no highlights for this pre-release")
            return 0
        print(
            f"error: the '## {version}' section of {args.changelog.name} {problem}; "
            "the release notes take their highlights from it",
            file=sys.stderr,
        )
        return 1

    text = highlights(section, args.tag, repo, os.environ.get("GH_HOST") or "github.com")
    if args.print_only:
        print(text, end="")
        return 0

    view = subprocess.run(
        ["gh", "release", "view", args.tag, "--json", "body", "--jq", '.body // ""'],
        stdout=subprocess.PIPE,
        check=False,
    )
    if view.returncode != 0:
        print(f"error: could not read the release {args.tag!r} in {repo} (see above)", file=sys.stderr)
        return 1
    # Bytes, not text: notes edited on github.com keep their \r\n.
    notes = view.stdout.decode().removesuffix("\n")
    if _HIGHLIGHTS.search(notes):
        print(f"The release notes of {args.tag} already have highlights: left as they are")
        return 0
    body = f"{text}\n{notes}" if notes else text
    subprocess.run(["gh", "release", "edit", args.tag, "--notes-file", "-"], input=body.encode(), check=True)
    print(f"Added the {version} highlights to the release notes")
    return 0


if __name__ == "__main__":
    sys.exit(main())
