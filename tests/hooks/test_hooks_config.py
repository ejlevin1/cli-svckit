"""Text-level checks of the lefthook setup."""

import os
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def _section(name: str) -> str:
    text = (ROOT / "lefthook.yml").read_text()
    m = re.search(rf"^{name}:\n((?:[ \t].*\n|\n)*)", text, re.M)
    assert m, name
    return m.group(1)


def test_three_hooks_with_commands() -> None:
    assert "public-check:" in _section("pre-commit")
    assert "run: scripts/check-public.sh --staged" in _section("pre-commit")
    assert "public-check:" in _section("pre-push")
    assert "run: scripts/check-push.sh" in _section("pre-push")
    assert "conventional:" in _section("commit-msg")
    assert "run: python3 scripts/check_commit_msg.py {1}" in _section("commit-msg")


def test_pre_push_uses_stdin_and_no_skip() -> None:
    assert "use_stdin: true" in _section("pre-push")
    text = (ROOT / "lefthook.yml").read_text()
    assert "skip" not in text
    assert "lefthook-local" not in text


def test_githooks_removed() -> None:
    assert not (ROOT / ".githooks").exists()


def test_install_script() -> None:
    s = (ROOT / "scripts/install-hooks.sh").read_text()
    assert s.count("--unset core.hooksPath") == 1
    assert '== ".githooks"' in s
    assert "lefthook install" in s


def test_check_push_script() -> None:
    p = ROOT / "scripts/check-push.sh"
    assert os.access(p, os.X_OK)
    s = p.read_text()
    assert "set -euo pipefail" in s
    assert "branch delete" in s and "continue" in s
    assert "--not --remotes" in s
