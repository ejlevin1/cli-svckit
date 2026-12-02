"""stdio -> HTTP forwarding: ``svc mcp`` with the service up talks to its local endpoint instead of serving itself."""

from __future__ import annotations

import sys
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit

import anyio

from cli_svckit._mcp import info as _info
from cli_svckit.api.types import McpInfo

if TYPE_CHECKING:
    from cli_svckit.api.service import Service


def _warn(msg: str) -> None:
    print(f"svckit: {msg}", file=sys.stderr)


def endpoint_target(service: Service) -> McpInfo | None:
    """Return the ``mcp info`` document when the service is up and its endpoint is safe to use, else ``None``.

    Safe = a live endpoint record, a token file owned by this user with mode 0600 and, for a unix socket, a socket
    owned by this user with mode 0600. A looser file is refused (a warning goes to stderr).
    """
    info = _info.info_document(service)
    endpoint = info.endpoint
    if endpoint is None or not info.service.up:
        return None
    try:
        _info.check_private(endpoint.token_file)
        if endpoint.unix_socket is not None:
            _info.check_private(endpoint.unix_socket)
    except OSError as exc:
        _warn(f"not using the running service's endpoint: {exc}")
        return None
    return info


async def pump(local: Any, remote: Any) -> None:
    """Forward every message both ways between two ``(read, write)`` stream pairs until either side ends.

    ``local`` is the stdio side (read = client requests, write = replies); ``remote`` is the HTTP client side
    (read = server messages, write = requests). Undecodable input is dropped with a warning.
    """

    async def forward(src: Any, dst: Any) -> None:
        async for item in src:
            if isinstance(item, Exception):
                _warn(f"dropped an undecodable message: {item!r}")
                continue
            await dst.send(item)

    local_read, local_write = local
    remote_read, remote_write = remote
    async with anyio.create_task_group() as tg:

        async def up() -> None:
            await forward(local_read, remote_write)
            tg.cancel_scope.cancel()  # stdin closed: the client is done

        async def down() -> None:
            await forward(remote_read, local_write)
            tg.cancel_scope.cancel()

        tg.start_soon(up)
        tg.start_soon(down)


async def _reachable(endpoint: Any) -> bool:
    """Open and close one connection to the endpoint (no HTTP)."""
    try:
        with anyio.fail_after(2):
            if endpoint.unix_socket is not None:
                stream = await anyio.connect_unix(endpoint.unix_socket)
            else:
                parts = urlsplit(endpoint.url)
                stream = await anyio.connect_tcp(parts.hostname or "127.0.0.1", parts.port or 80)
            await stream.aclose()
    except (OSError, TimeoutError):
        return False
    return True


def _http_client(endpoint: Any, token: str) -> tuple[Any, str]:
    import httpx2

    headers = {"Authorization": f"Bearer {token}"}
    timeout = httpx2.Timeout(30.0, read=300.0)
    if endpoint.unix_socket is not None:
        transport = httpx2.AsyncHTTPTransport(uds=endpoint.unix_socket)
        return httpx2.AsyncClient(transport=transport, headers=headers, timeout=timeout), "http://localhost/mcp"
    return httpx2.AsyncClient(headers=headers, timeout=timeout), str(endpoint.url)


async def _serve_local(service: Service) -> int:
    from cli_svckit._mcp.server import build_server

    await build_server(service, domain_tools=False).run_stdio_async()  # the shim never serves domain tools
    return 0


async def run_proxy(service: Service, info: McpInfo) -> int:
    """Proxy stdio to ``info.endpoint``; when it is gone at startup, re-read ``mcp info`` once, then serve locally."""
    from mcp.client.streamable_http import streamable_http_client
    from mcp.server.stdio import stdio_server

    target: McpInfo | None = info
    for attempt in range(2):
        if target is not None and target.endpoint is not None and await _reachable(target.endpoint):
            break
        target = endpoint_target(service) if attempt == 0 else None
    else:
        target = None
    if target is None or target.endpoint is None:
        _warn("service endpoint unavailable; serving locally")
        return await _serve_local(service)
    endpoint = target.endpoint
    try:
        token = _info.read_token(endpoint.token_file)
    except OSError as exc:
        _warn(f"cannot read the endpoint token ({exc}); serving locally")
        return await _serve_local(service)
    client, url = _http_client(endpoint, token)
    try:
        async with client, streamable_http_client(url, http_client=client) as remote, stdio_server() as local:
            await pump(local, remote)
    except* OSError as group:
        lost = group.exceptions[0]
    else:
        return 0
    _warn(f"proxy connection lost: {lost!r}")
    return 1
