"""Local Streamable HTTP host of a service: loopback port or unix socket, bearer token, Origin/Host checks."""

from __future__ import annotations

import asyncio
import contextlib
import hmac
import os
import secrets
import socket
import struct
import sys
import tempfile
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast
from urllib.parse import urlsplit

from cli_svckit._mcp import info as _info
from cli_svckit._mcp.tools import PEER_KEY, SCOPE_KEY, using_scope
from cli_svckit.api.types import PeerCreds, Scope

if TYPE_CHECKING:
    from cli_svckit.api.service import Service

PATH = "/mcp"
_ALLOWED_HOSTS = ["127.0.0.1", "127.0.0.1:*", "localhost", "localhost:*"]
_ALLOWED_ORIGIN_HOSTS = ("127.0.0.1", "localhost")
OPERATOR_TOKEN_FILE = "mcp.operator.token"
"""Operator bearer token next to the reader token; never advertised (``mcp info``/``endpoint.json``)."""
_MAX_UNIX_PATH = 100  # sun_path is 104 (macOS) / 108 (Linux) bytes


def _origin_ok(origin: str) -> bool:
    parts = urlsplit(origin)
    return parts.scheme == "http" and parts.hostname in _ALLOWED_ORIGIN_HOSTS and not parts.path.strip("/")


def _host_ok(host: str) -> bool:
    name = host.rsplit(":", 1)[0] if not host.startswith("[") and ":" in host else host
    return name in _ALLOWED_ORIGIN_HOSTS


class GuardMiddleware:
    """Pure ASGI guard: bearer token (401), ``Origin`` allow-list (403), ``Host`` (421); adds no CORS headers.

    The reader ``token`` admits a request as scope ``reader``, ``operator_token`` (when given) as ``operator``. The
    scope goes into the ASGI scope (``"svckit.scope"``) and the inner app runs inside ``using_scope(...)`` with the
    peer from ``"svckit.peer"`` (set by the unix-socket protocol, see :func:`peer_creds`).
    """

    def __init__(self, app: Any, token: str, operator_token: str | None = None) -> None:
        self.app = app
        self._token = token.encode("utf-8")
        self._operator_token = None if operator_token is None else operator_token.encode("utf-8")

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        kind = scope["type"]
        if kind == "lifespan":
            await self.app(scope, receive, send)
            return
        if kind != "http":  # no WebSocket
            if kind == "websocket":
                await send({"type": "websocket.close", "code": 1008})
            return
        headers = {k.decode("latin-1").lower(): v.decode("latin-1") for k, v in scope["headers"]}
        outcome = self._admit(headers)
        if isinstance(outcome, str):
            peer = scope.get(PEER_KEY)
            peer = peer if isinstance(peer, PeerCreds) else None
            with using_scope(cast("Scope", outcome), peer):
                await self.app({**scope, SCOPE_KEY: outcome}, receive, send)
            return
        status, text = outcome
        hdrs = [(b"content-type", b"text/plain; charset=utf-8")]
        if status == 401:
            hdrs.append((b"www-authenticate", b"Bearer"))
        body = text.encode("utf-8")
        hdrs.append((b"content-length", str(len(body)).encode()))
        await send({"type": "http.response.start", "status": status, "headers": hdrs})
        await send({"type": "http.response.body", "body": body})

    def _scope_of(self, value: bytes) -> str | None:
        """``reader``/``operator`` for a known token (both compared in constant time), else ``None``."""
        reader = hmac.compare_digest(value, self._token)
        operator = self._operator_token is not None and hmac.compare_digest(value, self._operator_token)
        if reader:  # never more than reader when the two tokens were made equal
            return "reader"
        return "operator" if operator else None

    def _admit(self, headers: dict[str, str]) -> str | tuple[int, str]:
        """The request's scope, or the ``(status, text)`` denial."""
        auth = headers.get("authorization", "")
        scheme, _, value = auth.partition(" ")
        granted = self._scope_of(value.strip().encode("utf-8")) if scheme.lower() == "bearer" else None
        if granted is None:
            return 401, "unauthorized"
        origin = headers.get("origin")
        if origin is not None and not _origin_ok(origin):
            return 403, "forbidden origin"
        if not _host_ok(headers.get("host", "")):
            return 421, "invalid host"
        return granted


def build_app(service: Service, token: str, *, operator_token: str | None = None) -> Any:
    """Return the guarded ASGI app (stateless Streamable HTTP at ``/mcp``); run its lifespan before serving.

    ``token`` grants scope ``reader``; ``operator_token`` (optional) grants ``operator``.
    """
    from mcp.server.transport_security import TransportSecuritySettings

    from cli_svckit._mcp.server import build_server

    security = TransportSecuritySettings(
        enable_dns_rebinding_protection=True,
        allowed_hosts=list(_ALLOWED_HOSTS),
        allowed_origins=[f"http://{h}" for h in _ALLOWED_HOSTS],
    )
    inner = build_server(service).streamable_http_app(
        streamable_http_path=PATH, stateless_http=True, transport_security=security
    )
    return GuardMiddleware(inner, token, operator_token)


# --- operator token ------------------------------------------------------------------------------------------------


def ensure_operator_token(state_dir: Path) -> Path:
    """Return ``<state_dir>/mcp.operator.token``, creating it (0600, random) when missing; an existing one must be
    private (:func:`~cli_svckit._mcp.info.check_private`)."""
    _info.ensure_private_dir(state_dir)
    path = state_dir / OPERATOR_TOKEN_FILE
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        _info.check_private(path)
        return path
    with os.fdopen(fd, "w", encoding="ascii") as fh:
        fh.write(secrets.token_urlsafe(32) + "\n")
    return path


def operator_token_for(service: Service, state_dir: Path) -> str | None:
    """The operator token when ``service`` has at least one operator tool (file created on demand), else ``None``."""
    if not any(reg.audience == "operator" for reg in service.tools.values()):
        return None
    return _info.read_token(ensure_operator_token(state_dir))


# --- unix socket peer credentials ----------------------------------------------------------------------------------

_LOCAL_PEERCRED = getattr(socket, "LOCAL_PEERCRED", 0x001)  # macOS <sys/un.h>
_LOCAL_PEERPID = getattr(socket, "LOCAL_PEERPID", 0x002)
_SOL_LOCAL = getattr(socket, "SOL_LOCAL", 0)
_XUCRED = struct.Struct("=IIh2x16I")  # struct xucred: cr_version, cr_uid, cr_ngroups, cr_groups[16]
_UCRED = struct.Struct("=iII")  # struct ucred: pid, uid, gid


def peer_creds(sock: Any) -> PeerCreds | None:
    """Credentials of the process at the other end of a connected unix socket; ``None`` when the OS cannot tell."""
    try:
        if getattr(sock, "family", None) != socket.AF_UNIX:
            return None
        if sys.platform.startswith("linux") and hasattr(socket, "SO_PEERCRED"):
            pid, uid, gid = _UCRED.unpack(sock.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, _UCRED.size))
            return PeerCreds(uid=uid, pid=pid or None, gid=gid)
        if sys.platform == "darwin":
            raw = sock.getsockopt(_SOL_LOCAL, _LOCAL_PEERCRED, _XUCRED.size)
            _version, uid, ngroups, *groups = _XUCRED.unpack(raw[: _XUCRED.size].ljust(_XUCRED.size, b"\0"))
            pid: int | None
            try:
                pid = struct.unpack("=i", sock.getsockopt(_SOL_LOCAL, _LOCAL_PEERPID, 4))[0] or None
            except OSError:
                pid = None
            return PeerCreds(uid=uid, pid=pid, gid=groups[0] if ngroups > 0 else None)
    except (OSError, ValueError, struct.error):
        return None
    return None


class _PeerApp:
    """Puts one connection's :class:`PeerCreds` into every HTTP request scope (``"svckit.peer"``)."""

    def __init__(self, app: Any, peer: PeerCreds) -> None:
        self.app, self.peer = app, peer

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        if scope.get("type") == "http":
            scope = {**scope, PEER_KEY: self.peer}
        await self.app(scope, receive, send)


def peer_protocol(base: type[Any] | None = None) -> type[Any]:
    """A uvicorn HTTP protocol class (default: uvicorn's ``auto`` choice) that reads each unix-socket connection's
    peer credentials when it is made and hands them to the app."""
    if base is None:
        from uvicorn.protocols.http.auto import AutoHTTPProtocol

        base = AutoHTTPProtocol

    def connection_made(self: Any, transport: Any) -> None:
        base.connection_made(self, transport)
        peer = peer_creds(transport.get_extra_info("socket"))
        if peer is not None:
            self.app = _PeerApp(self.app, peer)

    return type(f"Peer{base.__name__}", (base,), {"connection_made": connection_made})


def _bind_tcp(port: int) -> tuple[socket.socket, str]:
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind(("127.0.0.1", port))
        sock.listen(128)
    except BaseException:
        sock.close()
        raise
    return sock, f"http://127.0.0.1:{sock.getsockname()[1]}{PATH}"


def _socket_path(state_dir: Path) -> tuple[Path, Path | None]:
    """Return ``(socket path, private temp dir to remove)``; a short path in a fresh 0700 dir when too long."""
    path = state_dir / _info.SOCKET_FILE
    if len(os.fsencode(path)) <= _MAX_UNIX_PATH:
        return path, None
    tmp = Path(tempfile.mkdtemp(prefix="svckit-"))
    return tmp / _info.SOCKET_FILE, tmp


def _bind_unix(path: Path) -> socket.socket:
    path.unlink(missing_ok=True)
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    old = os.umask(0o177)
    try:
        sock.bind(str(path))
        os.chmod(path, 0o600)
        sock.listen(128)
    except BaseException:
        sock.close()
        raise
    finally:
        os.umask(old)
    return sock


async def serve_endpoint(service: Service, *, unix_socket: bool = False, port: int = 0) -> None:
    """Serve ``service`` on loopback (``port`` 0 = ephemeral) or a unix socket until cancelled.

    Writes ``endpoint.json`` after binding and removes it on shutdown. Needs ``service.state_dir``.
    """
    import uvicorn

    state_dir = service.state_dir
    if state_dir is None:
        raise ValueError("serve_endpoint needs Service(state_dir=...) for the token file and endpoint record")
    token_file = _info.ensure_token(state_dir)
    token = _info.read_token(token_file)
    operator_token = operator_token_for(service, state_dir)
    sock_dir: Path | None = None
    sock_path: Path | None = None
    url: str | None = None
    if unix_socket:
        sock_path, sock_dir = _socket_path(state_dir)
        if sock_dir is not None:
            _info.check_private(sock_dir)
        sock = _bind_unix(sock_path)
    else:
        sock, url = _bind_tcp(port)
    app = build_app(service, token, operator_token=operator_token)
    extra: dict[str, Any] = {"http": peer_protocol()} if unix_socket else {}
    config = uvicorn.Config(app, log_level="warning", lifespan="on", access_log=False, **extra)
    server = uvicorn.Server(config)
    task = asyncio.ensure_future(server.serve(sockets=[sock]))
    try:
        while not server.started and not task.done():
            await asyncio.sleep(0.01)
        if task.done():
            await task
            return
        _info.write_endpoint_record(
            state_dir, url=url, unix_socket=None if sock_path is None else str(sock_path), token_file=token_file
        )
        await task
    finally:
        server.should_exit = True
        if not task.done():
            with contextlib.suppress(BaseException):
                await asyncio.wait_for(asyncio.shield(task), 5)
            if not task.done():
                task.cancel()
        _info.remove_endpoint_record(state_dir)
        sock.close()
        if sock_path is not None:
            sock_path.unlink(missing_ok=True)
        if sock_dir is not None:
            with contextlib.suppress(OSError):
                sock_dir.rmdir()
