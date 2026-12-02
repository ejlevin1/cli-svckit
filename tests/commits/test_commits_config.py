"""Text-level checks of commits.yml and dependabot.yml (no YAML library)."""

from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
WF = (ROOT / ".github" / "workflows" / "commits.yml").read_text()
DEPENDABOT = (ROOT / ".github" / "dependabot.yml").read_text()


def test_triggers_on_pull_request() -> None:
    assert re.search(r"^on:\n  pull_request:", WF, re.M)
    assert "permissions:\n  contents: read" in WF


def test_title_passed_through_env() -> None:
    assert "TITLE: ${{ github.event.pull_request.title }}" in WF
    assert '--title "$TITLE"' in WF
    for line in WF.splitlines():
        if line.strip().startswith(("run:", "python3")):
            assert "github.event" not in line


def test_uses_no_merges_and_checkout_options() -> None:
    assert "git rev-list --no-merges" in WF
    assert "fetch-depth: 0" in WF
    assert "persist-credentials: false" in WF


def test_uses_pinned_to_sha() -> None:
    uses = re.findall(r"uses:\s*(\S+)", WF)
    assert uses
    for u in uses:
        assert re.fullmatch(r"[\w./-]+@[0-9a-f]{40}", u), u


def test_dependabot_prefix_on_every_update() -> None:
    entries = DEPENDABOT.split("  - package-ecosystem:")[1:]
    assert len(entries) >= 2
    for entry in entries:
        assert re.search(r'commit-message:\n\s+prefix: "build\(deps\)"', entry), entry
