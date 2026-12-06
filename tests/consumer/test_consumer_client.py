"""SvcClient over the in-memory transport: calls, errors, progress, ops, watches, trace."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from typing import Any

import pytest
from consumer_helpers import OP_DONE, Fake, make_service

from cli_svckit._mcp.client import use_trace
from cli_svckit._mcp.server import Trace
from cli_svckit.api.client import ClientError, NotFound, ServiceClient
from cli_svckit.api.types import Action, ActionError, ActionResult, HealthStatus, OpHandle, OpState
from cli_svckit.consumer import SvcClient


@pytest.fixture
async def client(fake: Fake) -> AsyncIterator[SvcClient]:
    c = SvcClient.in_process(make_service(), reconnect_delay=0.0)
    yield c
    await c.aclose()


async def _next(it: Any) -> Any:
    return await asyncio.wait_for(it.__anext__(), 3)


async def test_implements_protocol(client: SvcClient) -> None:
    assert isinstance(client, ServiceClient)


async def test_info_and_health(client: SvcClient) -> None:
    info = await client.info()
    assert info.profile == "svc/1" and info.service.up and client.transport == "memory"
    health = await client.health()
    assert health.status is HealthStatus.OK and health.service.pid == 7


async def test_call_with_progress(client: SvcClient) -> None:
    seen: list[tuple[float, float | None, str]] = []

    def on_progress(done: float, total: float | None, message: str) -> None:
        seen.append((done, total, message))

    result = await client.call(Action.START, on_progress=on_progress)
    assert isinstance(result, ActionResult) and result.ok and result.message == "started"
    assert seen == [(1, 2, "half"), (2, 2, "all")]


async def test_async_progress_callback(client: SvcClient) -> None:
    seen: list[float] = []

    async def on_progress(done: float, total: float | None, message: str) -> None:
        seen.append(done)

    await client.call(Action.START, on_progress=on_progress)
    assert seen == [1, 2]


async def test_call_returns_op_handle(client: SvcClient) -> None:
    handle = await client.call(Action.RESTART)
    assert handle == OpHandle("o1", Action.RESTART)
    assert isinstance(handle, OpHandle)
    status = await client.op(handle)
    assert status.state is OpState.COMPLETED and status.result is not None


async def test_error_result_raises_action_error(client: SvcClient) -> None:
    with pytest.raises(ActionError) as exc:
        await client.call(Action.STOP)
    assert exc.value.code == "timeout" and exc.value.retry_after_s == 2.5


async def test_unknown_op_is_not_found(client: SvcClient) -> None:
    with pytest.raises(NotFound):
        await client.op(OpHandle("nope", Action.RESTART))


async def test_unknown_tool_is_client_error(client: SvcClient) -> None:
    with pytest.raises(ClientError):
        await client.call(Action.PREPARE)  # not installed by the fake feature


async def test_index(client: SvcClient) -> None:
    assert (await client.index("alice")).subject == "alice"


async def test_trace_meta_forwarded(client: SvcClient) -> None:
    tp = "00-0af7651916cd43dd8448eb211c80319c-b7ad6b7169203331-01"
    with use_trace(Trace(traceparent=tp, baggage="k=v")):
        result = await client.call(Action.START)
    assert isinstance(result, ActionResult)
    assert result.data["trace"] == {"traceparent": tp, "tracestate": None, "baggage": "k=v"}
    plain = await client.call(Action.START)
    assert isinstance(plain, ActionResult) and plain.data["trace"] == {}


async def test_watch_health_yields_on_update(client: SvcClient, fake: Fake) -> None:
    it = client.watch_health()
    assert (await _next(it)).status is HealthStatus.OK
    fake.set_health({**fake.health, "status": "fail", "summary": "down"})
    assert (await _next(it)).status is HealthStatus.FAIL
    await it.aclose()  # type: ignore[attr-defined]


async def test_watch_op_ends_when_terminal(client: SvcClient, fake: Fake) -> None:
    fake.ops["o1"] = {**OP_DONE, "state": "working", "progress": 0.5, "result": None}
    handle = OpHandle("o1", Action.RESTART)
    states: list[OpState] = []

    async def consume() -> None:
        async for status in client.watch_op(handle):
            states.append(status.state)

    task = asyncio.ensure_future(consume())
    for _ in range(200):
        await asyncio.sleep(0)
        if states:
            break
    fake.ops["o1"] = OP_DONE
    assert fake.ctx is not None
    fake.ctx.notify_updated("svc://ops/o1")
    await asyncio.wait_for(task, 3)
    assert states == [OpState.WORKING, OpState.COMPLETED]


async def test_watch_health_survives_reconnect(client: SvcClient, fake: Fake) -> None:
    it = client.watch_health()
    assert (await _next(it)).status is HealthStatus.OK
    session = client._session  # noqa: SLF001
    assert session._control is not None  # noqa: SLF001
    await session._drop(session._control)  # noqa: SLF001  (the connection dies under the running listen)
    got = await _next(it)  # the manager re-listens (zero backoff)
    assert got.status is HealthStatus.OK
    fake.set_health({**fake.health, "status": "fail"})
    assert (await _next(it)).status is HealthStatus.FAIL
    await it.aclose()  # type: ignore[attr-defined]


async def test_call_reconnects_after_dropped_connection(client: SvcClient) -> None:
    await client.health()
    session = client._session  # noqa: SLF001
    await session._drop(session._control)  # noqa: SLF001
    assert (await client.health()).status is HealthStatus.OK


def test_transport_errors_map_to_unavailable() -> None:
    import anyio
    from mcp.shared.exceptions import MCPError

    from cli_svckit._mcp.client import translate
    from cli_svckit.api.client import Unavailable

    assert isinstance(translate(ConnectionResetError("reset")), Unavailable)
    assert isinstance(translate(anyio.ClosedResourceError()), Unavailable)
    assert isinstance(translate(MCPError(-32000, "Connection closed")), Unavailable)
    assert isinstance(translate(MCPError(-32602, "no such resource")), NotFound)
    assert type(translate(MCPError(-32603, "boom"))) is ClientError
    assert translate(ValueError("x")) is None


async def test_live_replay_buffer_delivers_status_emitted_before_subscribe() -> None:
    from cli_svckit import live
    from cli_svckit.api.service import Service

    service = Service("example-tool", version="1.0.0")
    src = service.source("build", title="Build", frames=["status", "log"])
    src.emit(live.status("waiting"))
    c = SvcClient.in_process(service, reconnect_delay=0.0)
    try:
        stream = c.live("build", replay="buffer")
        first = await _next(stream.__aiter__())
        assert first.frame.data["state"] == "waiting"
        src.emit(live.status("running"))
        it = stream.__aiter__()
        assert (await _next(it)).frame.data["state"] == "running"
        await stream.aclose()  # type: ignore[attr-defined]
        # a second consumer asking for the buffer still gets it
        again = c.live("build", replay="buffer").__aiter__()
        assert (await _next(again)).frame.data["state"] == "waiting"
    finally:
        await c.aclose()
