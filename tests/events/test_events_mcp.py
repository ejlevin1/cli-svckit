"""End-to-end through the real SDK (in-memory transport): list / stream / poll / multiplexing."""

from __future__ import annotations

import asyncio

import pytest
from events_helpers import mcp_pair, settle

from cli_svckit._mcp.events import EventsRuntime, Occurrence


async def _next(it: object) -> Occurrence:
    return await asyncio.wait_for(it.__anext__(), 2)  # type: ignore[attr-defined,no-any-return]


async def test_list_stream_poll(runtime: EventsRuntime) -> None:
    runtime.register_type("t.a", input_schema={"type": "object"}, payload_schema={"type": "object"})
    async with mcp_pair(runtime) as p:
        assert [t.name for t in await p.events.list_types()] == ["t.a"]
        it = p.events.stream("t.a", {}).__aiter__()
        first = asyncio.ensure_future(_next(it))
        await settle()
        occ = runtime.publish("t.a", {"n": 1}, key="{}")
        got = await first
        assert got.data == {"n": 1} and got.cursor == occ.cursor
        polled = await p.events.poll("t.a", {}, cursor="t1.0")
        assert [e.data for e in polled.events] == [{"n": 1}] and not polled.has_more
        await it.aclose()  # type: ignore[attr-defined]


async def test_two_multiplexed_streams_one_connection(runtime: EventsRuntime) -> None:
    runtime.register_type("t.a")
    async with mcp_pair(runtime) as p:
        a = p.events.stream("t.a", {"x": 1}).__aiter__()
        b = p.events.stream("t.a", {"x": 2}).__aiter__()
        ta, tb = asyncio.ensure_future(_next(a)), asyncio.ensure_future(_next(b))
        await settle()
        runtime.publish("t.a", "for-2", key='{"x":2}')
        runtime.publish("t.a", "for-1", key='{"x":1}')
        assert (await ta).data == "for-1"
        assert (await tb).data == "for-2"
        await a.aclose()  # type: ignore[attr-defined]
        await b.aclose()  # type: ignore[attr-defined]


async def test_unknown_type_is_an_error(runtime: EventsRuntime) -> None:
    from mcp.shared.exceptions import MCPError

    async with mcp_pair(runtime) as p:
        with pytest.raises(MCPError):
            await p.events.poll("nope", {})


async def test_terminated_ends_stream(runtime: EventsRuntime) -> None:
    runtime.register_type("t.a")
    async with mcp_pair(runtime) as p:
        got: list[Occurrence] = []

        async def consume() -> None:
            async for o in p.events.stream("t.a", {}):
                got.append(o)

        task = asyncio.ensure_future(consume())
        await settle()
        runtime.publish("t.a", 1, key="{}")
        await settle()
        await runtime.close_type("t.a")
        await asyncio.wait_for(task, 2)
        assert [o.data for o in got] == [1]


async def test_stream_stamps_the_request_envelope(runtime: EventsRuntime) -> None:
    """Regression (#6): a 2026-07-28 server rejects events/* without the _meta envelope."""
    from events_helpers import ENVELOPE_KEYS, enforce_envelope

    runtime.register_type("t.a")
    async with mcp_pair(runtime) as p:
        seen: list[tuple[str, dict[str, object] | None]] = []
        enforce_envelope(p.client.session, seen)
        assert [t.name for t in await p.events.list_types()] == ["t.a"]
        it = p.events.stream("t.a", {}).__aiter__()
        first = asyncio.ensure_future(_next(it))
        await settle()
        runtime.publish("t.a", {"n": 1}, key="{}")
        assert (await first).data == {"n": 1}
        await it.aclose()  # type: ignore[attr-defined]
        params = next(prm for m, prm in seen if m == "events/stream")
        meta = params["_meta"]  # type: ignore[index]
        assert all(k in meta for k in ENVELOPE_KEYS)
        assert "io.modelcontextprotocol/clientInfo" in meta
        assert isinstance(meta["io.modelcontextprotocol/subscriptionId"], str)
        assert params["name"] == "t.a"  # type: ignore[index]


async def test_older_protocol_leaves_params_meta_alone(runtime: EventsRuntime) -> None:
    """Pre-2026 sessions stamp headers only: the request keeps just the subscription key."""
    runtime.register_type("t.a")
    async with mcp_pair(runtime) as p:
        session = p.client.session
        session._stamp = lambda data, opts: opts.setdefault("headers", {})  # handshake-era stamp
        seen: list[tuple[str, dict[str, object] | None]] = []
        orig = session._dispatcher.send_raw_request

        async def spy(method: str, params: dict[str, object] | None, opts: object) -> object:
            seen.append((method, params))
            return await orig(method, params, opts)

        session._dispatcher.send_raw_request = spy
        await p.events.list_types()
        assert seen == [("events/list", {})]
