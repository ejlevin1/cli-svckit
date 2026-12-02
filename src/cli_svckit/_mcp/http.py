"""Local Streamable HTTP host of a service: loopback port or unix socket, bearer token, Origin/Host checks."""

from __future__ import annotations

import asyncio
import contextlib
import hmac
import os
import socket
import tempfile
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit

from cli_svckit._mcp import info as _info

if TYPE_CHECKING:
    from cli_svckit.api.service import Service

PATH = "/mcp"
_ALLOWED_HOSTS = ["127.0.0.1", "127.0.0.1:*", "localhost", "localhost:*"]
_ALLOWED_ORIGIN_HOSTS = ("127.0.0.1", "localhost")
_MAX_UNIX_PATH = 100  # sun_path is 104 (macOS) / 108 (Linux) bytes


def _origin_ok(origin: str) -> bool:
    parts = urlsplit(origin)
    return parts.scheme == "http" and parts.hostname in _ALLOWED_ORIGIN_HOSTS and not parts.path.strip("/")


def _host_ok(host: str) -> bool:
    name = host.rsplit(":", 1)[0] if not host.startswith("[") and ":" in host else host
    return name in _ALLOWED_ORIGIN_HOSTS


class GuardMiddleware:
    """Pure ASGI guard: bearer token (401), ``Origin`` allow-list (403), ``Host`` (421); adds no CORS headers."""

    def __init__(self, app: Any, token: str) -> None:
        self.app = app
        self._token = token.encode("utf-8")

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
        denial = self._deny(headers)
        if denial is None:
            await self.app(scope, receive, send)
            return
        status, text = denial
        hdrs = [(b"content-type", b"text/plain; charset=utf-8")]
        if status == 401:
            hdrs.append((b"www-authenticate", b"Bearer"))
        body = text.encode("utf-8")
        hdrs.append((b"content-length", str(len(body)).encode()))
        await send({"type": "http.response.start", "status": status, "headers": hdrs})
        await send({"type": "http.response.body", "body": body})

    def _deny(self, headers: dict[str, str]) -> tuple[int, str] | None:
        auth = headers.get("authorization", "")
        scheme, _, value = auth.partition(" ")
        if scheme.lower() != "bearer" or not hmac.compare_digest(value.strip().encode("utf-8"), self._token):
            return 401, "unauthorized"
        origin = headers.get("origin")
        if origin is not None and not _origin_ok(origin):
            return 403, "forbidden origin"
        if not _host_ok(headers.get("host", "")):
            return 421, "invalid host"
        return None


def build_app(service: Service, token: str) -> Any:
    """Return the guarded ASGI app (stateless Streamable HTTP at ``/mcp``); run its lifespan before serving."""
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
    return GuardMiddleware(inner, token)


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
    config = uvicorn.Config(build_app(service, token), log_level="warning", lifespan="on", access_log=False)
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
