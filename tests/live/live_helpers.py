"""Helpers for the live tests: a service with sources, an in-memory server and a raw stream collector."""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from types import SimpleNamespace
from typing import Any

from mcp.server.mcpserver import MCPServer

from cli_svckit._mcp import events as events_mod
from cli_svckit._mcp import live
from cli_svckit._mcp.events import EventsRuntime
from cli_svckit._mcp.server import FeatureContext
from cli_svckit.api.service import Service
from cli_svckit.api.types import SubjectPattern


async def settle(n: int = 60) -> None:
    for _ in range(n):
        await asyncio.sleep(0)


class Calls:
    def __init__(self) -> None:
        self.first = 0
        self.last = 0

    def on_first(self) -> None:
        self.first += 1

    def on_last(self) -> None:
        self.last += 1


def make_service(calls: Calls | None = None) -> Service:
    svc = Service("example-tool", version="1.0.0", subjects=[SubjectPattern("repo://alice/*")])
    calls = calls or Calls()
    svc.source("build", title="Build", frames=["status", "log", "test"], on_first=calls.on_first, on_last=calls.on_last)
    return svc


def make_ctx(service: Service, runtime: EventsRuntime | None = None, **live_kwargs: Any) -> SimpleNamespace:
    """A FeatureContext with the events and live features installed (no protocol client)."""
    ctx = FeatureContext(mcp=MCPServer("live-test"), service=service)
    rt = events_mod.install(ctx, runtime or EventsRuntime(ring_size=64, epoch="t1"))
    live.install(ctx, **live_kwargs)
    return SimpleNamespace(ctx=ctx, runtime=rt)


class Tap:
    """Runs ``runtime.stream`` as a task and records ``(method, params)`` notifications."""

    def __init__(self, runtime: EventsRuntime, name: str, args: dict[str, Any], cursor: str | None = None) -> None:
        self.messages: list[tuple[str, dict[str, Any]]] = []

        async def notify(method: str, params: dict[str, Any]) -> None:
            self.messages.append((method.rsplit("/", 1)[1], params))

        self.task = asyncio.ensure_future(runtime.stream(name, args, cursor=cursor, notify=notify))

    @property
    def events(self) -> list[dict[str, Any]]:
        return [p for m, p in self.messages if m == "event"]

    @property
    def frames(self) -> list[dict[str, Any]]:
        return [e["data"] for e in self.events]

    async def stop(self) -> None:
        self.task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await self.task


@asynccontextmanager
async def mcp_client(service: Service) -> AsyncIterator[SimpleNamespace]:
    """Real SDK server (``build_server``) + client over the in-memory transport with the events extension."""
    from mcp import Client

    from cli_svckit._mcp.events import EventsClientExtension, McpEventsClient
    from cli_svckit._mcp.server import build_server

    ext = EventsClientExtension()
    async with Client(build_server(service), extensions=[ext.as_sdk_extension()]) as client:
        yield SimpleNamespace(client=client, events=McpEventsClient(client.session, ext))


class FakeTime:
    """Manual clock for monotonic/wall time."""

    def __init__(self, start: float = 1000.0) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now

    def advance(self, dt: float) -> None:
        self.now += dt


def never_sleep() -> Callable[[float], Any]:
    async def sleep(delay: float) -> None:
        await asyncio.Event().wait()

    return sleep
