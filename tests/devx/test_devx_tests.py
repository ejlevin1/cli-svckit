"""Tests for scripts/devx_tests.py (case key mapping, skip ids) and the managed-test deny patterns."""

from __future__ import annotations

import importlib.util
import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
CONFIG = ROOT / ".devx" / "config.yaml"
_spec = importlib.util.spec_from_file_location("devx_tests_script", ROOT / "scripts" / "devx_tests.py")
assert _spec and _spec.loader
devx_tests = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(devx_tests)


@pytest.fixture
def tree(tmp_path: Path) -> Path:
    (tmp_path / "tests" / "api").mkdir(parents=True)
    (tmp_path / "tests" / "api" / "test_api_cli.py").write_text("")
    (tmp_path / "tests" / "test_lease.py").write_text("")
    return tmp_path


def test_key_with_path_suite(tree: Path) -> None:
    key = "tests/api/test_api_cli.py > TestX::test_y"
    assert devx_tests.key_to_node_id(key, tree) == "tests/api/test_api_cli.py::TestX::test_y"
    assert devx_tests.key_to_node_id("a.py > t", tree) == "a.py::t"


def test_key_with_junit_module_classname(tree: Path) -> None:
    got = devx_tests.key_to_node_id("tests.api.test_api_cli > test_y[param]", tree)
    assert got == "tests/api/test_api_cli.py::test_y[param]"
    assert devx_tests.key_to_node_id("tests.test_lease > test_a", tree) == "tests/test_lease.py::test_a"


def test_key_with_junit_class_classname(tree: Path) -> None:
    got = devx_tests.key_to_node_id("tests.api.test_api_cli.TestX.Inner > test_y", tree)
    assert got == "tests/api/test_api_cli.py::TestX::Inner::test_y"


def test_key_splits_on_first_separator_only(tree: Path) -> None:
    got = devx_tests.key_to_node_id("tests.test_lease > test_a[x > y]", tree)
    assert got == "tests/test_lease.py::test_a[x > y]"


@pytest.mark.parametrize("key", ["test_bare", "tests.missing.test_nope > test_a", " > test_a", "tests.api > test_a"])
def test_unmappable_keys(tree: Path, key: str) -> None:
    assert devx_tests.key_to_node_id(key, tree) is None


def test_parse_skip_ids_ignores_blank_and_more_lines() -> None:
    text = "a > one\n\n  b > two  \n+3 more\n"
    assert devx_tests.parse_skip_ids(text) == ["a > one", "b > two"]
    assert devx_tests.parse_skip_ids(None) == []
    assert devx_tests.parse_skip_ids("") == []


def test_deselect_args_name_unmappable_keys(tree: Path, capsys: pytest.CaptureFixture[str]) -> None:
    keys = ["tests.test_lease > test_a", "bare_name"]
    assert devx_tests.deselect_args(keys, tree) == ["--deselect", "tests/test_lease.py::test_a"]
    assert "bare_name" in capsys.readouterr().err


def test_filter_match_uses_regex_search() -> None:
    ids = ["tests/a.py::test_x", "tests/b.py::test_y[1]"]
    assert devx_tests.filter_match(ids, r"test_y\[") == ["tests/b.py::test_y[1]"]
    assert devx_tests.filter_match(ids, "nothing") == []


def test_collected_ids_keeps_only_node_ids() -> None:
    out = "tests/a.py::test_x\n\n3 tests collected in 0.01s\ntests/b.py::T::test_y\n"
    assert devx_tests.collected_ids(out) == ["tests/a.py::test_x", "tests/b.py::T::test_y"]


def test_exit_code_only_errors_on_empty_selection() -> None:
    assert devx_tests.final_code(5, selected=True) == 0
    assert devx_tests.final_code(5, selected=False) == 5
    assert devx_tests.final_code(1, selected=True) == 1
    assert devx_tests.final_code(0, selected=False) == 0


def _deny_patterns() -> list[re.Pattern[str]]:
    lines = (ROOT / ".devx" / "config.yaml").read_text().splitlines()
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
