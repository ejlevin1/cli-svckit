"""Text-level checks of CONTRIBUTING.md: release and commit docs name real files."""

from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
TEXT = (ROOT / "CONTRIBUTING.md").read_text(encoding="utf-8")


def test_contributing_mentions_release_tooling() -> None:
    for needle in ("check_commit_msg.py", "lefthook", "cz bump --get-next", "vX.Y.Z", "environment `pypi`"):
        assert needle in TEXT, needle


def test_code_blocks_name_existing_files() -> None:
    blocks = re.findall(r"```(?:python|sh)\n(.*?)```", TEXT, re.S)
    assert blocks
    for block in blocks:
        for path in re.findall(r"(?<![\w/.])((?:scripts|\.github)/[\w./-]+)", block):
            assert (ROOT / path).exists(), path
