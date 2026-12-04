"""Shared helpers for the events tests (fake clock, in-memory MCP pair, scripted fake clients)."""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from types import SimpleNamespace
from typing import Any

from cli_svckit._mcp.events import (
    Disconnected,
    EventsClientExtension,
    EventsRuntime,
    McpEventsClient,
    Occurrence,
    PollResult,
    TypeInfo,
    build_extension,
)


class FakeClock:
    """Manual clock: ``sleep`` blocks until ``advance`` moves time past its deadline."""

    def __init__(self) -> None:
        self.now = 1_700_000_000.0
        self._waiters: list[tuple[float, asyncio.Future[None]]] = []

    def time(self) -> float:
        return self.now

    async def sleep(self, delay: float) -> None:
        fut: asyncio.Future[None] = asyncio.get_running_loop().create_future()
        self._waiters.append((self.now + delay, fut))
        await fut

    async def advance(self, dt: float) -> None:
        self.now += dt
        for item in list(self._waiters):
            if item[0] <= self.now:
                self._waiters.remove(item)
                if not item[1].done():
                    item[1].set_result(None)
        await settle()


async def settle(n: int = 40) -> None:
    for _ in range(n):
        await asyncio.sleep(0)


@asynccontextmanager
async def mcp_pair(runtime: EventsRuntime) -> AsyncIterator[SimpleNamespace]:
    """Real SDK server + client over the in-memory transport, with the events extension on both sides."""
    from mcp.client.client import Client
    from mcp.server.mcpserver import MCPServer

    server = MCPServer("events-test")
    server._apply_extension(build_extension(runtime))
    ext = EventsClientExtension()
    async with Client(server, extensions=[ext.as_sdk_extension()]) as client:
        yield SimpleNamespace(client=client, events=McpEventsClient(client.session, ext), ext=ext)


class RuntimeClient:
    """``EventsClient`` straight onto an ``EventsRuntime`` (no protocol); optionally drops the link.

    ``drops`` is a list of "deliver N occurrences, then disconnect" budgets, one per connection; once exhausted
    connections stay up.
    """

    def __init__(self, runtime: EventsRuntime, drops: list[int] | None = None) -> None:
        self.runtime = runtime
        self.drops = list(drops or [])
        self.connects: list[str | None] = []

    async def list_types(self) -> list[TypeInfo]:
        return self.runtime.list_types()

    async def poll(
        self, name: str, args: dict[str, Any] | None = None, *, cursor: str | None = None, limit: int = 100
    ) -> PollResult:
        return self.runtime.poll(name, args, cursor=cursor, limit=limit)

    async def stream(
        self,
        name: str,
        args: dict[str, Any] | None = None,
        *,
        cursor: str | None = None,
        on_cursor: Any = None,
    ) -> AsyncIterator[Occurrence]:
        self.connects.append(cursor)
        budget = self.drops.pop(0) if self.drops else None
        queue: asyncio.Queue[tuple[str, dict[str, Any]]] = asyncio.Queue()

        async def notify(method: str, params: dict[str, Any]) -> None:
            queue.put_nowait((method.rsplit("/", 1)[1], params))

        task = asyncio.ensure_future(self.runtime.stream(name, args, cursor=cursor, notify=notify))
        delivered, truncated, active = 0, False, False
        try:
            while True:
                if budget is not None and active and delivered >= budget:
                    raise Disconnected("scripted drop")
                getter = asyncio.ensure_future(queue.get())
                await asyncio.wait({getter, task}, return_when=asyncio.FIRST_COMPLETED)
                if not getter.done():
                    getter.cancel()
                    task.result()
                    return
                kind, body = getter.result()
                if kind in ("active", "heartbeat") and on_cursor is not None and "cursor" in body:
                    on_cursor(str(body["cursor"]))
                if kind == "active":
                    active = True
                    truncated = bool(body.get("truncated"))
                elif kind == "event":
                    yield Occurrence.from_wire(body, truncated=truncated or bool(body.get("truncated")))
                    truncated = False
                    delivered += 1
        finally:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task


ENVELOPE_KEYS = (
    "io.modelcontextprotocol/protocolVersion",
    "io.modelcontextprotocol/clientCapabilities",
)


def enforce_envelope(session: Any, seen: list[tuple[str, dict[str, Any] | None]]) -> None:
    """Make ``session`` behave like a 2026-07-28 server: events/* without the ``_meta`` envelope is -32602."""
    from mcp.shared.exceptions import MCPError

    dispatcher = session._dispatcher
    orig = dispatcher.send_raw_request

    async def checked(method: str, params: dict[str, Any] | None, opts: Any) -> Any:
        seen.append((method, params))
        if method.startswith("events/"):
            meta = (params or {}).get("_meta") or {}
            missing = [k for k in ENVELOPE_KEYS if k not in meta]
            if missing:
                raise MCPError(-32602, "params._meta is missing the required envelope key(s): " + ", ".join(missing))
        return await orig(method, params, opts)

    dispatcher.send_raw_request = checked
