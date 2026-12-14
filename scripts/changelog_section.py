#!/usr/bin/env python3
"""Prints the changelog section a release's notes carry.

Usage: changelog_section.py <changelog> <semver>

A final release (2.2.0) prints its `# 2.2.0 (YYYY-MM-DD)` section and fails when
the changelog has none or it is empty. A pre-release (2.2.0-rc.1) prints
`# Unreleased` when it has entries, else its final version's section when
the changelog has one, else nothing.
"""

import re
import sys
from pathlib import Path

HEADING = re.compile(r"^# (Unreleased|(\S+) \(\d{4}-\d{2}-\d{2}\))\s*$")


def sections(text: str) -> dict[str, str]:
    found: dict[str, list[str]] = {}
    current = None
    fenced = False
    for line in text.splitlines():
        if line.lstrip().startswith("```"):
            fenced = not fenced
        if not fenced and line.startswith("# "):
            match = HEADING.match(line)
            current = (
                found.setdefault(match.group(2) or match.group(1), [])
                if match
                else None
            )
        elif current is not None:
            current.append(line)
    return {name: "\n".join(lines).strip("\n") for name, lines in found.items()}


def section_for(text: str, version: str) -> str:
    found = sections(text)
    core, _, pre = version.partition("-")
    if not pre:
        body = found.get(version, "")
        if not body.strip():
            raise LookupError(f"has no entries under '# {version} (YYYY-MM-DD)'")
        return body
    for name in ("Unreleased", core):
        body = found.get(name, "")
        if body.strip():
            return body
    return ""


def main(argv: list[str]) -> int:
    if len(argv) != 3:
        print("usage: changelog_section.py <changelog> <semver>", file=sys.stderr)
        return 2
    path, version = argv[1], argv[2]
    try:
        body = section_for(Path(path).read_text(encoding="utf-8"), version)
    except LookupError as err:
        print(f"::error::{path} {err}", file=sys.stderr)
        return 1
    if body:
        print(body)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
