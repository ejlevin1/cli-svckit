"""Tests for scripts/check_commit_msg.py."""

from __future__ import annotations

import importlib.util
import io
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "check_commit_msg.py"
_spec = importlib.util.spec_from_file_location("check_commit_msg_under_test", SCRIPT)
assert _spec and _spec.loader
ccm = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(ccm)

SCISSORS = "# ------------------------ >8 ------------------------"


@pytest.fixture(autouse=True)
def _no_reflog(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("GIT_REFLOG_ACTION", raising=False)


@pytest.mark.parametrize(
    "msg",
    [
        "feat: x",
        "fix(cli): y",
        "feat!: z",
        "chore(release): v0.2.0",
        "build(deps): bump a from 1 to 2",
        "feat(api)!: drop thing\n\nbody text\n\nBREAKING CHANGE: gone",
        "feat: x\n\nBREAKING-CHANGE: gone",
        "# a comment\nfix: x\n# another\n",
        f"fix: x\n\nbody\n{SCISSORS}\ndiff --git a b\nnot valid at all",
    ],
)
def test_valid(msg: str) -> None:
    assert ccm.check(msg) == []


@pytest.mark.parametrize(
    "msg",
    [
        "",
        "   \n",
        "# only comment",
        "update stuff",
        "feat:x",
        "feat: ",
        "Feat: x",
        "feature: x",
        "feat(): x",
        "feat: x\nbody without blank",
        "feat:  x",
        "feat(a b): x",
    ],
)
def test_invalid(msg: str) -> None:
    assert ccm.check(msg)


@pytest.mark.parametrize("msg", ["Merge branch 'a'", "fixup! feat: x", "squash! x", "amend! x", 'Revert "feat: x"'])
def test_allowed(msg: str) -> None:
    assert ccm.check(msg) == []


def test_merge_in_progress_allows_anything() -> None:
    assert ccm.check("anything goes", merge_in_progress=True) == []
    assert ccm.check("", merge_in_progress=True)


def _msg(tmp_path: Path, text: str) -> str:
    p = tmp_path / "MSG"
    p.write_text(text)
    return str(p)


def test_main_file(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    gd = tmp_path / "git"
    gd.mkdir()
    assert ccm.main([_msg(tmp_path, "feat: ok")], git_dir=gd) == 0
    assert ccm.main([_msg(tmp_path, "nope")], git_dir=gd) == 1
    err = capsys.readouterr().err
    assert "type(scope)!: description" in err and "feat" in err


def test_main_stdin(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr("sys.stdin", io.StringIO("fix: y\n"))
    assert ccm.main(["-"], git_dir=tmp_path) == 0
    monkeypatch.setattr("sys.stdin", io.StringIO("bad\n"))
    assert ccm.main(["-"], git_dir=tmp_path) == 1


def test_main_title() -> None:
    assert ccm.main(["--title", "feat(x): y"]) == 0
    assert ccm.main(["--title", "Merge branch 'a'"]) == 1
    assert ccm.main(["--title", "fixup! feat: x"]) == 1


def test_main_merge_head(tmp_path: Path) -> None:
    gd = tmp_path / "git"
    gd.mkdir()
    msg = _msg(tmp_path, "anything")
    assert ccm.main([msg], git_dir=gd) == 1
    (gd / "MERGE_HEAD").write_text("0" * 40)
    assert ccm.main([msg], git_dir=gd) == 0


def test_main_reflog_action(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    msg = _msg(tmp_path, "anything")
    monkeypatch.setenv("GIT_REFLOG_ACTION", "merge x")
    assert ccm.main([msg], git_dir=tmp_path) == 0
    monkeypatch.setenv("GIT_REFLOG_ACTION", "commit")
    assert ccm.main([msg], git_dir=tmp_path) == 1


def test_main_usage_errors(tmp_path: Path) -> None:
    assert ccm.main([]) == 2
    assert ccm.main(["--bogus"]) == 2
    assert ccm.main(["--title"]) == 2
    assert ccm.main([str(tmp_path / "missing")], git_dir=tmp_path) == 2
