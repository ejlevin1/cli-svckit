"""End-to-end through the real SDK (in-memory transport): list / stream / poll / multiplexing."""

from __future__ import annotations

import asyncio
from typing import Any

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


async def test_modern_protocol_requests_carry_the_envelope(runtime: EventsRuntime) -> None:
    """Every request passes the 2026-07-28 server's own inbound envelope check (#6).

    The provider rejects a request whose `params._meta` lacks the protocol-version and
    client-capabilities envelope keys (-32602). Run the SDK's real check over what the client
    actually sends, for every request the stream path makes.
    """
    from mcp.shared.inbound import InboundLadderRejection, classify_inbound_request

    runtime.register_type("t.a", input_schema={"type": "object"}, payload_schema={"type": "object"})
    async with mcp_pair(runtime, mode="2026-07-28") as p:
        assert p.client.protocol_version == "2026-07-28"
        dispatcher = p.client.session._dispatcher
        sent: list[tuple[str, dict[str, Any], dict[str, Any]]] = []
        send_raw_request = dispatcher.send_raw_request

        async def record(method: str, params: dict[str, Any] | None, opts: dict[str, Any] | None = None) -> Any:
            sent.append((method, dict(params or {}), dict(opts or {})))
            return await send_raw_request(method, params, opts)

        dispatcher.send_raw_request = record  # type: ignore[method-assign]

        assert [t.name for t in await p.events.list_types()] == ["t.a"]
        it = p.events.stream("t.a", {}).__aiter__()
        first = asyncio.ensure_future(_next(it))
        await settle()
        occ = runtime.publish("t.a", {"n": 1}, key="{}")
        got = await first
        assert got.data == {"n": 1} and got.cursor == occ.cursor
        await it.aclose()  # type: ignore[attr-defined]

        assert [method for method, _, _ in sent] == ["events/list", "events/stream"]
        for method, params, opts in sent:
            verdict = classify_inbound_request({"method": method, "params": params})
            assert not isinstance(verdict, InboundLadderRejection), verdict
            headers = opts.get("headers") or {}
            assert headers.get("mcp-method") == method
            assert headers.get("mcp-protocol-version") == "2026-07-28"
