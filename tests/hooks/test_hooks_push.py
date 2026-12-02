"""Run check-push.sh against a stub check-public.sh in a temp git repo."""

import shutil
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
Z = "0" * 40
A = "a" * 40
B = "b" * 40


def _run(tmp_path: Path, stdin: str) -> list[str]:
    scripts = tmp_path / "scripts"
    scripts.mkdir()
    shutil.copy(ROOT / "scripts/check-push.sh", scripts / "check-push.sh")
    stub = scripts / "check-public.sh"
    stub.write_text('#!/usr/bin/env bash\necho "$*" >> "$(dirname "$0")/calls"\n')
    stub.chmod(0o755)
    (scripts / "check-push.sh").chmod(0o755)
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    subprocess.run([str(scripts / "check-push.sh")], input=stdin, text=True, cwd=tmp_path, check=True)
    calls = scripts / "calls"
    return calls.read_text().splitlines() if calls.exists() else []


def test_delete_skipped(tmp_path: Path) -> None:
    assert _run(tmp_path, f"refs/heads/x {Z} refs/heads/x {A}\n") == []


def test_new_ref(tmp_path: Path) -> None:
    assert _run(tmp_path, f"refs/heads/x {A} refs/heads/x {Z}\n") == [f"--range {A} --not --remotes"]


def test_update(tmp_path: Path) -> None:
    assert _run(tmp_path, f"refs/heads/x {A} refs/heads/x {B}\n") == [f"--range {B}..{A}"]
