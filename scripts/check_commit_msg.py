#!/usr/bin/env python3
"""Check a commit message (or PR title) against Conventional Commits 1.0. Stdlib only.

Usage:
    check_commit_msg.py <file>          commit-msg hook (``-`` reads stdin)
    check_commit_msg.py --title "<text>"  PR title: header rules only, no merge allowance

Exit codes: 0 valid, 1 invalid, 2 usage error.
"""

from __future__ import annotations

import os
import re
import subprocess
import sys
from pathlib import Path

TYPES = ("feat", "fix", "docs", "style", "refactor", "perf", "test", "build", "ci", "chore", "revert")
EXAMPLE = "type(scope)!: description   e.g. fix(cli): handle empty input"
SCISSORS = "# ------------------------ >8 ------------------------"
_HEADER = re.compile(r"^(?P<type>[A-Za-z]+)(?:\((?P<scope>[^\s()]*)\))?(?P<bang>!)?: (?P<desc>\S.*)$")
_AUTOSQUASH = ("fixup! ", "squash! ", "amend! ")


def clean(message: str) -> str:
    """Drop git's scissors line and everything after it, then ``#`` comment lines."""
    kept: list[str] = []
    for line in message.splitlines():
        if line.startswith(SCISSORS):
            break
        if not line.startswith("#"):
            kept.append(line)
    return "\n".join(kept).strip("\n")


def check_header(header: str) -> list[str]:
    """Return the problems of a single header line (empty = valid)."""
    match = _HEADER.match(header)
    if match is None:
        problems = [f"header does not match '<type>[(<scope>)][!]: <description>': {header!r}"]
        if re.match(r"^[A-Za-z]+(\([^)]*\))?!?:\S", header):
            problems.append("exactly one space is required after the colon")
        elif re.match(r"^[A-Za-z]+(\([^)]*\))?!?:\s*$", header):
            problems.append("the description is empty")
        elif re.match(r"^[A-Za-z]+\(\)", header):
            problems.append("the scope must not be empty")
        return problems
    problems = []
    if match["type"] not in TYPES:
        problems.append(f"unknown type {match['type']!r} (types are lowercase: {', '.join(TYPES)})")
    if match["scope"] == "":
        problems.append("the scope must not be empty")
    return problems


def check(message: str, *, merge_in_progress: bool = False) -> list[str]:
    """Return the problems of a full commit message (empty list = valid)."""
    text = clean(message)
    if not text.strip():
        return ["the commit message is empty"]
    if merge_in_progress or text.startswith("Merge") or text.startswith(_AUTOSQUASH) or text.startswith('Revert "'):
        return []
    lines = text.split("\n")
    problems = check_header(lines[0])
    if len(lines) > 1 and lines[1].strip():
        problems.append("a blank line is required between the header and the body")
    return problems


def _git_dir() -> Path | None:
    env = os.environ.get("GIT_DIR")
    if env:
        return Path(env)
    try:
        out = subprocess.run(
            ["git", "rev-parse", "--git-dir"], capture_output=True, text=True, check=True
        ).stdout.strip()
    except (OSError, subprocess.CalledProcessError):
        return None
    return Path(out) if out else None


def _fail(problems: list[str]) -> int:
    for problem in problems:
        print(f"commit message invalid: {problem}", file=sys.stderr)
    print(f"expected: {EXAMPLE}", file=sys.stderr)
    print(f"types: {', '.join(TYPES)}", file=sys.stderr)
    return 1


def main(argv: list[str] | None = None, *, git_dir: Path | None = None) -> int:
    """CLI entry point; returns the exit code."""
    args = list(sys.argv[1:] if argv is None else argv)
    if len(args) == 2 and args[0] == "--title":
        text = args[1].strip()
        problems = check_header(text) if text and "\n" not in text else ["the title must be one non-empty line"]
        return _fail(problems) if problems else 0
    if len(args) != 1 or (args[0].startswith("-") and args[0] != "-"):
        print("usage: check_commit_msg.py <file|-> | --title <text>", file=sys.stderr)
        return 2
    try:
        message = sys.stdin.read() if args[0] == "-" else Path(args[0]).read_text(encoding="utf-8")
    except OSError as exc:
        print(f"cannot read message: {exc}", file=sys.stderr)
        return 2
    gd = git_dir if git_dir is not None else _git_dir()
    merging = (gd is not None and (gd / "MERGE_HEAD").exists()) or os.environ.get(
        "GIT_REFLOG_ACTION", ""
    ).startswith("merge")
    problems = check(message, merge_in_progress=merging)
    return _fail(problems) if problems else 0


if __name__ == "__main__":
    sys.exit(main())
