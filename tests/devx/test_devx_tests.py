"""Tests for the managed-test config in .devx/config.yaml: the unit suite, its prepare step and the deny patterns."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
CONFIG = ROOT / ".devx" / "config.yaml"


def _deny_patterns() -> list[re.Pattern[str]]:
    lines = CONFIG.read_text().splitlines()
    start = next(i for i, ln in enumerate(lines) if ln.strip() == "deny:")
    out = []
    for ln in lines[start + 1 :]:
        m = re.match(r"\s+- '(.*)'\s*$", ln)
        if not m:
            break
        out.append(re.compile(m.group(1)))
    assert out
    return out


def _denied(cmd: str) -> bool:
    return any(p.search(cmd) for p in _deny_patterns())


@pytest.mark.parametrize(
    "cmd",
    [
        "python3 scripts/devx_tests.py --all",
        "python scripts/devx_tests.py --ids a",
        "./scripts/devx_tests.py --all",
        "uv run --locked python scripts/devx_tests.py --all",
        "bash scripts/devx_tests.py",
        "pytest",
        "pytest -q",
        "uv run pytest",
        "uv run --locked --all-extras pytest -q --junitxml=x.xml",
        "python -m pytest -q",
        "python3 -m pytest",
        "uv run python -m pytest -x",
    ],
)
def test_deny_blocks(cmd: str) -> None:
    assert _denied(cmd)


@pytest.mark.parametrize(
    "cmd",
    [
        "pytest tests/api/test_api_cli.py",
        "pytest -q tests/api/test_api_cli.py::TestX::test_y",
        "uv run --locked --all-extras pytest -q tests/devx",
        "uv run pytest -k test_lease",
        "python -m pytest tests/test_lease.py -q",
        "uv run pytest tests/devx/test_devx_tests.py",
        "cat scripts/devx_tests.py",
        "ruff check",
    ],
)
def test_deny_allows(cmd: str) -> None:
    assert not _denied(cmd)


def test_unit_suite_runs_everything_at_every_gate_after_lint() -> None:
    config = CONFIG.read_text()
    assert re.search(r"^      lane_check: all$", config, re.MULTILINE)
    suite = config[config.index("        unit:\n") : config.index("      configs:\n")]
    for line in ("default: true", "mode: all", "prechecks: [lint]"):
        assert f"          {line}\n" in suite


def test_unit_prepare_syncs_all_extras_with_a_version_fallback() -> None:
    config = CONFIG.read_text()
    prepare = config[config.index("          prepare:\n") : config.index("      deny:\n")]
    # The runner splits a prepare command on spaces (no shell), so it names a script.
    assert "            - bash .devx/scripts/prepare.sh\n" in prepare
    script = (ROOT / ".devx" / "scripts" / "prepare.sh").read_text()
    assert "SETUPTOOLS_SCM_PRETEND_VERSION_FOR_CLI_SVCKIT=0.0.0" in script
    assert "git rev-parse --git-dir" in script
    assert "uv sync --locked --all-extras" in script
