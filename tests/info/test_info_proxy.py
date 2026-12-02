"""stdio -> HTTP proxy: pump between in-memory endpoints; startup fallback with fakes (no sockets, no processes)."""

from __future__ import annotations

import contextlib
import os
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import anyio
import pytest
from mcp import Client
from mcp.client._memory import InMemoryTransport
from mcp.shared.memory import create_client_server_memory_streams

from cli_svckit._mcp import info as mi
from cli_svckit._mcp import proxy
from cli_svckit._mcp.server import build_server
from cli_svckit.api.service import Service
from cli_svckit.api.types import Endpoint, McpInfo, ServiceState

EXT = "io.github.ejlevin1.svckit/profile"


def make(tool: str, state_dir: Path | None = None) -> Service:
    return Service(tool, version="1.0.0", state_dir=state_dir, state=lambda: ServiceState(True, os.getpid()))


@contextlib.asynccontextmanager
async def proxied(service: Service) -> AsyncIterator[Any]:
    """Transport whose far end is ``service`` reached through ``pump`` (stands in for stdio -> HTTP)."""

    async def run(client_side: Any, pump_local: Any) -> None:
        async with InMemoryTransport(build_server(service)) as remote:
            await proxy.pump(pump_local, remote)

    async with create_client_server_memory_streams() as (client_streams, server_streams):
        async with anyio.create_task_group() as tg:
            tg.start_soon(run, None, server_streams)
            try:
                yield client_streams
            finally:
                await client_streams[1].aclose()
                tg.cancel_scope.cancel()


class Via:
    def __init__(self, service: Service) -> None:
        self._cm = proxied(service)

    async def __aenter__(self) -> Any:
        return await self._cm.__aenter__()

    async def __aexit__(self, *exc: Any) -> Any:
        return await self._cm.__aexit__(*exc)


@pytest.mark.parametrize("tool", ["alice-tool", "bob-tool"])
async def test_two_endpoints_each_reached_through_pump(tool: str) -> None:
    async with Client(Via(make(tool))) as client:
        assert client.server_info.name == tool  # type: ignore[union-attr]
        assert (client.server_capabilities.extensions or {})[EXT]["tool"] == tool


async def test_pump_drops_undecodable_input(capsys: pytest.CaptureFixture[str]) -> None:
    sent: list[object] = []

    class Sink:
        async def send(self, item: object) -> None:
            sent.append(item)

    local_w, local_r = anyio.create_memory_object_stream[Any](4)
    remote_w, remote_r = anyio.create_memory_object_stream[Any](4)
    out_w, _out_r = anyio.create_memory_object_stream[Any](4)
    await local_w.send(ValueError("bad json"))
    await local_w.send("good")
    await local_w.aclose()
    await proxy.pump((local_r, Sink()), (remote_r, Sink()))
    await remote_w.aclose()
    await out_w.aclose()
    assert sent == ["good"]
    assert "undecodable" in capsys.readouterr().err


def up_info(tmp_path: Path) -> tuple[Service, McpInfo]:
    svc = make("example-tool", tmp_path / "state")
    tok = mi.ensure_token(tmp_path / "state")
    endpoint = Endpoint("http://127.0.0.1:9/mcp", None, str(tok))
    info = McpInfo("2026-07-28", "svc/1", ServiceState(True, 1), endpoint, ("x",))
    return svc, info


async def test_run_proxy_falls_back_to_local_and_rereads_info_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    svc, info = up_info(tmp_path)
    probes: list[str] = []
    rereads: list[int] = []
    served: list[str] = []

    async def reachable(endpoint: Endpoint) -> bool:
        probes.append(str(endpoint.url))
        return False

    async def serve_local(service: Service) -> int:
        served.append(service.tool)
        return 0

    def target(service: Service) -> McpInfo:
        rereads.append(1)
        return info

    monkeypatch.setattr(proxy, "_reachable", reachable)
    monkeypatch.setattr(proxy, "_serve_local", serve_local)
    monkeypatch.setattr(proxy, "endpoint_target", target)
    assert await proxy.run_proxy(svc, info) == 0
    assert len(probes) == 2 and len(rereads) == 1 and served == ["example-tool"]
    assert "serving locally" in capsys.readouterr().err


async def test_run_proxy_uses_new_endpoint_after_restart(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    svc, info = up_info(tmp_path)
    assert info.endpoint is not None
    new_endpoint = Endpoint("http://127.0.0.1:10/mcp", None, info.endpoint.token_file)
    moved = McpInfo(info.protocol, info.profile, info.service, new_endpoint, info.stdio)
    seen: list[str] = []

    async def reachable(endpoint: Endpoint) -> bool:
        seen.append(str(endpoint.url))
        return endpoint.url == moved.endpoint.url  # type: ignore[union-attr]

    class Boom(Exception):
        pass

    def stop(*a: Any, **k: Any) -> Any:
        raise Boom

    monkeypatch.setattr(proxy, "_reachable", reachable)
    monkeypatch.setattr(proxy, "endpoint_target", lambda service: moved)
    monkeypatch.setattr(proxy, "_http_client", stop)
    with pytest.raises(Boom):
        await proxy.run_proxy(svc, info)
    assert seen == ["http://127.0.0.1:9/mcp", "http://127.0.0.1:10/mcp"]


async def test_run_proxy_unreadable_token_serves_locally(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    svc, info = up_info(tmp_path)
    assert info.endpoint is not None
    os.chmod(info.endpoint.token_file, 0o644)

    async def reachable(endpoint: Endpoint) -> bool:
        return True

    served: list[str] = []

    async def serve_local(service: Service) -> int:
        served.append(service.tool)
        return 0

    monkeypatch.setattr(proxy, "_reachable", reachable)
    monkeypatch.setattr(proxy, "_serve_local", serve_local)
    assert await proxy.run_proxy(svc, info) == 0
    assert served == ["example-tool"]


async def test_reachable_false_for_closed_unix_socket(tmp_path: Path) -> None:
    assert not await proxy._reachable(Endpoint(None, str(tmp_path / "nope.sock"), "t"))
