"""``mcp info``: the connection document, the endpoint record and the token helpers (private; no protocol code)."""

from __future__ import annotations

import contextlib
import json
import os
import secrets
import stat
from pathlib import Path
from typing import TYPE_CHECKING, Any

from cli_svckit.api.types import PROFILE, PROTOCOL_VERSION, Endpoint, McpInfo
from cli_svckit.procs import pid_alive

if TYPE_CHECKING:
    from cli_svckit.api.service import Service

ENDPOINT_FILE = "endpoint.json"
TOKEN_FILE = "mcp.token"
SOCKET_FILE = "mcp.sock"


class InsecurePath(PermissionError):
    """A token file, socket or state directory is not private to the current user."""


def check_private(path: str | os.PathLike[str]) -> None:
    """Raise :class:`InsecurePath` unless ``path`` is owned by this user with mode exactly 0600 (0700 for a directory).

    Symlinks are refused (the check would otherwise look at the target only). A missing path raises
    ``FileNotFoundError``.
    """
    st = os.lstat(path)
    if stat.S_ISLNK(st.st_mode):
        raise InsecurePath(f"{path}: is a symbolic link")
    if st.st_uid != os.geteuid():
        raise InsecurePath(f"{path}: not owned by the current user")
    want = 0o700 if stat.S_ISDIR(st.st_mode) else 0o600
    mode = stat.S_IMODE(st.st_mode)
    if mode != want:
        raise InsecurePath(f"{path}: mode {mode:04o}, expected {want:04o}")


def ensure_private_dir(directory: Path) -> None:
    """Create ``directory`` (0700) or tighten an existing one that this user owns."""
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    st = directory.lstat()
    if st.st_uid != os.geteuid():
        raise InsecurePath(f"{directory}: not owned by the current user")
    if stat.S_IMODE(st.st_mode) != 0o700:
        directory.chmod(0o700)


def ensure_token(state_dir: Path) -> Path:
    """Return the bearer-token file in ``state_dir``, creating dir (0700) and file (0600, random) when missing."""
    ensure_private_dir(state_dir)
    path = state_dir / TOKEN_FILE
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        check_private(path)
        return path
    with os.fdopen(fd, "w", encoding="ascii") as fh:
        fh.write(secrets.token_urlsafe(32) + "\n")
    return path


def read_token(path: str | os.PathLike[str]) -> str:
    """Read the token after :func:`check_private`."""
    check_private(path)
    return Path(path).read_text(encoding="ascii").strip()


def write_endpoint_record(state_dir: Path, *, url: str | None, unix_socket: str | None, token_file: Path) -> Path:
    """Atomically write ``endpoint.json`` (pid of this process, url or socket, token file)."""
    from cli_svckit.rcfile import _write_atomic

    record = {"pid": os.getpid(), "url": url, "unixSocket": unix_socket, "tokenFile": str(token_file)}
    path = state_dir / ENDPOINT_FILE
    _write_atomic(path, (json.dumps(record, sort_keys=True) + "\n").encode("utf-8"))
    path.chmod(0o600)
    return path


def remove_endpoint_record(state_dir: Path) -> None:
    """Remove ``endpoint.json`` (no error when gone)."""
    with contextlib.suppress(OSError):
        (state_dir / ENDPOINT_FILE).unlink()


def read_endpoint_record(state_dir: Path | None) -> Endpoint | None:
    """Return the endpoint of a *running* service, ``None`` when the record is missing, broken or its pid is dead."""
    if state_dir is None:
        return None
    try:
        doc: Any = json.loads((state_dir / ENDPOINT_FILE).read_text(encoding="utf-8"))
        pid = doc["pid"]
        if isinstance(pid, bool) or not isinstance(pid, int) or not pid_alive(pid):
            return None
        return Endpoint(url=doc.get("url"), unix_socket=doc.get("unixSocket"), token_file=str(doc["tokenFile"]))
    except (OSError, ValueError, KeyError, TypeError):
        return None


def info_document(service: Service) -> McpInfo:
    """Build the ``svckit.mcp-info/1`` document of ``service`` (``endpoint`` only while the recorded pid lives)."""
    return McpInfo(
        protocol=PROTOCOL_VERSION,
        profile=PROFILE,
        service=service.service_state(),
        endpoint=read_endpoint_record(service.state_dir),
        stdio=(service.tool, "svc", "mcp"),
    )
