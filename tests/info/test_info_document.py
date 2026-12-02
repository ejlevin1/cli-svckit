"""mcp info document, endpoint record and token helpers (tmp_path only; no sockets)."""

from __future__ import annotations

import json
import os
from pathlib import Path

import jsonschema
import pytest

from cli_svckit import schemas
from cli_svckit._mcp import info as mi
from cli_svckit._mcp import proxy
from cli_svckit.api.service import Service
from cli_svckit.api.types import McpInfo, ServiceState

VALIDATOR = jsonschema.Draft202012Validator(schemas.load("mcp-info.v1"))


def make(tmp_path: Path, up: bool = False, pid: int | None = None) -> Service:
    return Service("example-tool", version="1.0.0", state_dir=tmp_path / "state", state=lambda: ServiceState(up, pid))


def record(svc: Service, pid: int, *, url: str | None = "http://127.0.0.1:4321/mcp", sock: str | None = None) -> None:
    assert svc.state_dir is not None
    token = mi.ensure_token(svc.state_dir)
    (svc.state_dir / mi.ENDPOINT_FILE).write_text(
        json.dumps({"pid": pid, "url": url, "unixSocket": sock, "tokenFile": str(token)}), encoding="utf-8"
    )


def test_down_without_record(tmp_path: Path) -> None:
    doc = mi.info_document(make(tmp_path)).to_json()
    VALIDATOR.validate(doc)
    assert doc["endpoint"] is None and doc["service"] == {"up": False, "pid": None}
    assert doc["stdio"] == ["example-tool", "svc", "mcp"]


def test_up_with_live_record(tmp_path: Path) -> None:
    svc = make(tmp_path, up=True, pid=os.getpid())
    record(svc, os.getpid())
    doc = mi.info_document(svc).to_json()
    VALIDATOR.validate(doc)
    assert doc["endpoint"]["url"] == "http://127.0.0.1:4321/mcp"  # type: ignore[index]
    assert McpInfo.from_json(doc).service.up


def test_stale_record_is_ignored(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    svc = make(tmp_path, up=False)
    record(svc, 999_999)
    monkeypatch.setattr(mi, "pid_alive", lambda pid: False)
    doc = mi.info_document(svc).to_json()
    VALIDATOR.validate(doc)
    assert doc["endpoint"] is None and doc["service"]["up"] is False  # type: ignore[index]


def test_unix_socket_record_validates(tmp_path: Path) -> None:
    svc = make(tmp_path, up=True, pid=os.getpid())
    record(svc, os.getpid(), url=None, sock="/tmp/example.sock")
    VALIDATOR.validate(mi.info_document(svc).to_json())


@pytest.mark.parametrize("content", ["not json", "[]", '{"pid": "x"}', '{"pid": 1}'])
def test_broken_record_is_ignored(tmp_path: Path, content: str) -> None:
    svc = make(tmp_path)
    assert svc.state_dir is not None
    svc.state_dir.mkdir()
    (svc.state_dir / mi.ENDPOINT_FILE).write_text(content, encoding="utf-8")
    assert mi.info_document(svc).endpoint is None


def test_no_state_dir() -> None:
    svc = Service("example-tool", version="1")
    assert mi.info_document(svc).endpoint is None


def test_ensure_token_modes(tmp_path: Path) -> None:
    path = mi.ensure_token(tmp_path / "state")
    assert oct(path.parent.stat().st_mode & 0o777) == "0o700"
    assert oct(path.stat().st_mode & 0o777) == "0o600"
    first = mi.read_token(path)
    assert len(first) >= 32
    assert mi.ensure_token(tmp_path / "state") == path and mi.read_token(path) == first


def test_ensure_token_tightens_existing_dir(tmp_path: Path) -> None:
    d = tmp_path / "state"
    d.mkdir()
    d.chmod(0o755)
    mi.ensure_token(d)
    assert oct(d.stat().st_mode & 0o777) == "0o700"


@pytest.mark.parametrize("mode", [0o644, 0o640, 0o660, 0o666, 0o400, 0o700])
def test_check_private_refuses_other_modes(tmp_path: Path, mode: int) -> None:
    f = tmp_path / "t"
    f.write_text("x")
    f.chmod(mode)
    with pytest.raises(mi.InsecurePath):
        mi.check_private(f)


def test_check_private_dir_and_symlink(tmp_path: Path) -> None:
    d = tmp_path / "d"
    d.mkdir()
    d.chmod(0o700)
    mi.check_private(d)
    d.chmod(0o755)
    with pytest.raises(mi.InsecurePath):
        mi.check_private(d)
    f = tmp_path / "f"
    f.write_text("x")
    f.chmod(0o600)
    link = tmp_path / "link"
    link.symlink_to(f)
    with pytest.raises(mi.InsecurePath):
        mi.check_private(link)


def test_check_private_foreign_owner(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    f = tmp_path / "t"
    f.write_text("x")
    f.chmod(0o600)
    monkeypatch.setattr(os, "geteuid", lambda: os.stat(f).st_uid + 1)
    with pytest.raises(mi.InsecurePath, match="not owned"):
        mi.check_private(f)


def test_endpoint_target(tmp_path: Path) -> None:
    svc = make(tmp_path, up=True, pid=os.getpid())
    assert proxy.endpoint_target(svc) is None  # no record
    record(svc, os.getpid())
    assert proxy.endpoint_target(svc) is not None
    assert svc.state_dir is not None
    (svc.state_dir / mi.TOKEN_FILE).chmod(0o644)
    assert proxy.endpoint_target(svc) is None  # looser token file refused
    (svc.state_dir / mi.TOKEN_FILE).chmod(0o600)
    assert proxy.endpoint_target(make(tmp_path, up=False)) is None  # service not up


def test_write_and_remove_record(tmp_path: Path) -> None:
    tok = mi.ensure_token(tmp_path)
    p = mi.write_endpoint_record(tmp_path, url="http://127.0.0.1:1/mcp", unix_socket=None, token_file=tok)
    assert json.loads(p.read_text())["pid"] == os.getpid()
    assert oct(p.stat().st_mode & 0o777) == "0o600"
    mi.remove_endpoint_record(tmp_path)
    mi.remove_endpoint_record(tmp_path)
    assert not p.exists()
