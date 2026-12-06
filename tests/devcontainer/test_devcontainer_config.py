"""Guard the pins of the devcontainer the test suite runs in (no Docker, no network)."""

from __future__ import annotations

import json
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
DIR = ROOT / ".devcontainer"


def _config() -> dict[str, object]:
    with (DIR / "devcontainer.json").open() as fh:
        data: dict[str, object] = json.load(fh)
    return data


def _dockerfile() -> str:
    return (DIR / "Dockerfile").read_text()


def test_config_build_and_workspace() -> None:
    cfg = _config()
    build = cfg["build"]
    assert isinstance(build, dict)
    assert build["dockerfile"] == "Dockerfile"
    assert build["target"] == "suite"
    assert cfg["workspaceFolder"] == "/workspaces/cli-svckit"
    assert "uv sync --locked" in str(cfg["postCreateCommand"])


def test_config_has_no_privileged_settings() -> None:
    cfg = _config()
    for key in ("runArgs", "mounts", "privileged"):
        assert key not in cfg


def test_dockerfile_from_is_pinned_python_314() -> None:
    froms = re.findall(r"^FROM\s+(\S+)", _dockerfile(), re.MULTILINE)
    assert froms
    assert re.fullmatch(r"python:3\.14\.\d+-slim-\S+", froms[0])


def test_dockerfile_uv_is_pinned() -> None:
    text = _dockerfile()
    assert re.search(r"^ARG UV_VERSION=\d+\.\d+\.\d+$", text, re.MULTILINE)
    assert "uv==${UV_VERSION}" in text


def test_dockerfile_never_downloads_python_and_is_not_root() -> None:
    text = _dockerfile()
    assert "UV_PYTHON_DOWNLOADS=never" in text
    users = re.findall(r"^USER\s+(\S+)", text, re.MULTILINE)
    assert users
    assert users[-1] not in {"root", "0"}


def test_dockerfile_installs_procps() -> None:
    line = next(ln for ln in _dockerfile().splitlines() if "apt-get install" in ln)
    assert "procps" in line.split()
    assert "--no-install-recommends" in line


def test_dockerfile_precreates_user_owned_venv_mount_point() -> None:
    text = _dockerfile()
    venv = f"{_config()['workspaceFolder']}/.venv"
    assert re.search(rf"mkdir -p\s+{re.escape(venv)}(\s|$)", text)
    user = re.findall(r"^USER\s+(\S+)", text, re.MULTILINE)[-1]
    assert re.search(rf"chown -R {re.escape(user)}:{re.escape(user)} /workspaces(\s|$)", text)
