"""Opt-in (``-m integration``): real loopback / unix-socket serving in this process."""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import stat
from collections.abc import AsyncIterator
from pathlib import Path

import httpx2
import pytest
from mcp import Client
from mcp.client.streamable_http import streamable_http_client
from typer.testing import CliRunner

from cli_svckit._mcp import http as mh
from cli_svckit._mcp import info as mi
from cli_svckit._mcp import proxy
from cli_svckit.api.cli import make_cli
from cli_svckit.api.service import Service
from cli_svckit.api.types import McpInfo, ServiceState

pytestmark = pytest.mark.integration


def make(state_dir: Path) -> Service:
    return Service("example-tool", version="1.0.0", state_dir=state_dir, state=lambda: ServiceState(True, os.getpid()))


@contextlib.asynccontextmanager
async def serving(svc: Service, **kw: object) -> AsyncIterator[McpInfo]:
    task = asyncio.ensure_future(mh.serve_endpoint(svc, **kw))  # type: ignore[arg-type]
    try:
        assert svc.state_dir is not None
        for _ in range(500):
            if task.done():
                await task
            if (svc.state_dir / mi.ENDPOINT_FILE).exists():
                break
            await asyncio.sleep(0.01)
        yield mi.info_document(svc)
    finally:
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task


async def test_loopback_info_and_client(tmp_path: Path) -> None:
    svc = make(tmp_path / "state")
    async with serving(svc) as info:
        assert info.endpoint is not None and info.endpoint.url is not None
        assert info.endpoint.url.startswith("http://127.0.0.1:") and info.endpoint.url.endswith("/mcp")
        out = CliRunner().invoke(make_cli(svc), ["mcp", "info", "--json"])
        assert json.loads(out.stdout)["endpoint"]["url"] == info.endpoint.url
        assert proxy.endpoint_target(svc) is not None
        token = mi.read_token(info.endpoint.token_file)
        async with httpx2.AsyncClient() as bad:
            r = await bad.post(info.endpoint.url, json={}, headers={"content-type": "application/json"})
            assert r.status_code == 401
        headers = {"Authorization": f"Bearer {token}"}
        async with httpx2.AsyncClient(headers=headers) as http:
            async with Client(streamable_http_client(info.endpoint.url, http_client=http)) as client:
                assert client.server_info.name == "example-tool"  # type: ignore[union-attr]
                await client.list_tools()
    assert not (svc.state_dir / mi.ENDPOINT_FILE).exists()  # type: ignore[operator]


async def test_unix_socket_permissions(tmp_path: Path) -> None:
    svc = make(tmp_path / "state")
    async with serving(svc, unix_socket=True) as info:
        assert info.endpoint is not None and info.endpoint.unix_socket is not None
        sock = Path(info.endpoint.unix_socket)
        assert stat.S_ISSOCK(sock.stat().st_mode)
        assert stat.S_IMODE(sock.stat().st_mode) == 0o600
        assert stat.S_IMODE(sock.parent.stat().st_mode) == 0o700
        mi.check_private(info.endpoint.token_file)
        mi.check_private(sock)
        assert await proxy._reachable(info.endpoint)
        transport = httpx2.AsyncHTTPTransport(uds=str(sock))
        token = mi.read_token(info.endpoint.token_file)
        async with httpx2.AsyncClient(transport=transport, headers={"Authorization": f"Bearer {token}"}) as http:
            async with Client(streamable_http_client("http://localhost/mcp", http_client=http)) as client:
                assert client.server_info.name == "example-tool"  # type: ignore[union-attr]
    assert not sock.exists()
