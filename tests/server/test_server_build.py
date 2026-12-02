"""In-memory tests of cli_svckit._mcp.server (no processes, no sockets)."""

from __future__ import annotations

import sys
import types
from typing import Any

import anyio
import pytest
from mcp import Client

from cli_svckit._mcp import server as srv
from cli_svckit.api.service import Service
from cli_svckit.api.types import ServiceState, SubjectPattern

EXT = "io.github.ejlevin1.svckit/profile"


def make_service() -> Service:
    return Service(
        "example-tool",
        version="1.2.3",
        title="Example Tool",
        subjects=[SubjectPattern(glob="alice/*", attrs={})],
        state=lambda: ServiceState(up=True, pid=42),
    )


def install_fake(monkeypatch: pytest.MonkeyPatch, name: str, install: Any) -> str:
    mod = types.ModuleType(name)
    mod.install = install  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, name, mod)
    return name


async def test_discover_shows_profile_extension(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(srv, "FEATURE_MODULES", ())
    async with Client(srv.build_server(make_service())) as client:
        caps = client.server_capabilities
        assert caps.extensions is not None
        ext = caps.extensions[EXT]
        assert ext["revision"] == "1"
        assert ext["profile"] == "svc/1"
        assert ext["tool"] == "example-tool"
        assert ext["service_state"] == {"up": True, "pid": 42}
        assert ext["subjects"] and ext["subjects"][0]["glob"] == "alice/*"
        assert ext["health_schema"] == "health.v1"
        assert set(caps.extensions) == {EXT}
        assert not getattr(caps, "experimental", None)
        info = client.server_info
        assert info is not None and info.name == "example-tool" and info.version == "1.2.3"


async def test_fake_feature_installs_tool_and_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    def install(ctx: srv.FeatureContext) -> None:
        @ctx.mcp.tool()
        def ping_it() -> str:
            return "ok"

        ctx.settings["live"] = {"sources": ["log"]}
        ctx.settings["extra"] = 1

    name = install_fake(monkeypatch, "cli_svckit._mcp._fake_feature", install)
    monkeypatch.setattr(srv, "FEATURE_MODULES", ("cli_svckit._mcp._does_not_exist", name))
    async with Client(srv.build_server(make_service())) as client:
        assert [t.name for t in (await client.list_tools()).tools] == ["ping_it"]
        ext = client.server_capabilities.extensions[EXT]  # type: ignore[index]
        assert ext["live"] == {"sources": ["log"]}
        assert ext["extra"] == 1
        assert ext["profile"] == "svc/1"


def test_missing_module_skipped_broken_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(srv, "FEATURE_MODULES", ("cli_svckit._mcp._nope",))
    srv.build_server(make_service())

    def boom(ctx: srv.FeatureContext) -> None:
        raise RuntimeError("broken feature")

    broken = install_fake(monkeypatch, "cli_svckit._mcp._fake_broken", boom)
    monkeypatch.setattr(srv, "FEATURE_MODULES", (broken,))
    with pytest.raises(RuntimeError, match="broken feature"):
        srv.build_server(make_service())

    monkeypatch.setitem(sys.modules, "cli_svckit._mcp._fake_noinstall", types.ModuleType("x"))
    monkeypatch.setattr(srv, "FEATURE_MODULES", ("cli_svckit._mcp._fake_noinstall",))
    with pytest.raises(AttributeError):  # present module without install(): not "module missing"
        srv.build_server(make_service())


def test_features_load_in_order(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[str] = []
    names = [
        install_fake(monkeypatch, f"cli_svckit._mcp._fake_{n}", lambda ctx, n=n: seen.append(n)) for n in "abc"
    ]
    monkeypatch.setattr(srv, "FEATURE_MODULES", tuple(names))
    srv.build_server(make_service())
    assert seen == ["a", "b", "c"]


async def test_notify_updated_reaches_listen_subscriber(monkeypatch: pytest.MonkeyPatch) -> None:
    holder: list[srv.FeatureContext] = []
    name = install_fake(monkeypatch, "cli_svckit._mcp._fake_notify", holder.append)
    monkeypatch.setattr(srv, "FEATURE_MODULES", (name,))
    heard: list[str] = []
    async with Client(srv.build_server(make_service())) as client:
        ctx = holder[0]
        remove = ctx.add_resource_listener(heard.append)
        async with client.listen(resource_subscriptions=["svc://health"]) as sub:
            ctx.notify_updated("svc://other")
            ctx.notify_updated("svc://health")
            with anyio.fail_after(5):
                event = await sub.__anext__()
        assert getattr(event, "uri", None) == "svc://health"
        assert heard == ["svc://other", "svc://health"]
        remove()
        ctx.notify_updated("svc://health")
        assert len(heard) == 2


async def test_trace_contextvar(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[srv.Trace | None] = []

    def install(ctx: srv.FeatureContext) -> None:
        @ctx.mcp.tool()
        def probe() -> str:
            seen.append(srv.current_trace())
            return "ok"

    name = install_fake(monkeypatch, "cli_svckit._mcp._fake_trace", install)
    monkeypatch.setattr(srv, "FEATURE_MODULES", (name,))
    tp = "00-4bf92f3577b34da6a3ce929d0e0e4736-00f067aa0ba902b7-01"
    async with Client(srv.build_server(make_service())) as client:
        await client.call_tool("probe", {}, meta={"traceparent": tp, "baggage": "k=v"})
        await client.call_tool("probe", {})
    assert seen[0] == srv.Trace(traceparent=tp, baggage="k=v")
    assert seen[1] is None
    assert srv.current_trace() is None


def test_run_stdio_prefers_proxy(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[Any] = []

    async def run_proxy(service: Service, info: object) -> int:
        calls.append(info)
        return 7

    proxy = types.ModuleType("cli_svckit._mcp.proxy")
    proxy.endpoint_target = lambda service: "INFO"  # type: ignore[attr-defined]
    proxy.run_proxy = run_proxy  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "cli_svckit._mcp.proxy", proxy)
    assert srv.run_stdio(make_service()) == 7
    assert calls == ["INFO"]
