"""Relay: one upstream, replay, slow-subscriber isolation, grace close, SSE."""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from typing import Any

import pytest

from cli_svckit.api.types import Frame, FrameType, LiveEvent, ResumeToken
from cli_svckit.fanout import Relay, RelayFull, encode_sse


class FakeClock:
    def __init__(self) -> None:
        self.t = 0.0
        self.waiters: list[tuple[float, asyncio.Future[None]]] = []

    def now(self) -> float:
        return self.t

    async def sleep(self, seconds: float) -> None:
        fut: asyncio.Future[None] = asyncio.get_running_loop().create_future()
        self.waiters.append((self.t + seconds, fut))
        await fut

    async def advance(self, seconds: float) -> None:
        self.t += seconds
        for item in list(self.waiters):
            if item[0] <= self.t:
                self.waiters.remove(item)
                if not item[1].done():
                    item[1].set_result(None)
        await settle()


async def settle() -> None:
    for _ in range(10):
        await asyncio.sleep(0)


def ev(n: int, source: str = "s") -> LiveEvent:
    return LiveEvent(source, Frame(FrameType.EVENT, {"n": n}), ResumeToken(f"t{n}"))


class FakeClient:
    """Only ``live`` matters; each call opens a queue-fed stream."""

    def __init__(self) -> None:
        self.opened: list[tuple[str, ResumeToken | None]] = []
        self.closed = 0
        self.queues: list[asyncio.Queue[LiveEvent | None]] = []

    def live(self, source: str, *, resume: ResumeToken | None = None) -> AsyncIterator[LiveEvent]:
        self.opened.append((source, resume))
        q: asyncio.Queue[LiveEvent | None] = asyncio.Queue()
        self.queues.append(q)

        async def gen() -> AsyncIterator[LiveEvent]:
            try:
                while (item := await q.get()) is not None:
                    yield item
            finally:
                self.closed += 1

        return gen()

    def emit(self, *events: LiveEvent) -> None:
        for e in events:
            self.queues[-1].put_nowait(e)


def make(client: FakeClient, **kw: Any) -> Relay:
    kw.setdefault("clock", FakeClock())
    return Relay(client, **kw)  # type: ignore[arg-type]


async def take(sub: Any, n: int) -> list[LiveEvent]:
    return [await asyncio.wait_for(sub.__anext__(), 1) for _ in range(n)]


async def test_fifty_subscribers_one_upstream() -> None:
    client = FakeClient()
    relay = make(client)
    subs = [relay.subscribe("s") for _ in range(50)]
    await settle()
    client.emit(ev(1), ev(2))
    assert len(client.opened) == 1
    assert relay.upstream_count == 1 and relay.subscriber_count("s") == 50
    for sub in subs:
        assert [e.resume for e in await take(sub, 2)] == ["t1", "t2"]
    await relay.aclose()


async def test_late_joiner_replay_is_bounded_then_live() -> None:
    client = FakeClient()
    relay = make(client, replay=3)
    first = relay.subscribe("s")
    await settle()
    client.emit(*(ev(i) for i in range(1, 6)))
    await take(first, 5)
    late = relay.subscribe("s")
    assert [e.resume for e in await take(late, 3)] == ["t3", "t4", "t5"]
    client.emit(ev(6))
    assert (await take(late, 1))[0].resume == "t6"
    assert len(client.opened) == 1
    await relay.aclose()


async def test_slow_subscriber_gets_gap_and_others_unaffected() -> None:
    client = FakeClient()
    relay = make(client, queue_size=3)
    fast, slow = relay.subscribe("s"), relay.subscribe("s")
    await settle()
    got = []
    for i in range(1, 9):
        client.emit(ev(i))
        await settle()
        got += await take(fast, 1)
    assert [e.resume for e in got] == [f"t{i}" for i in range(1, 9)]
    assert not any(e.truncated for e in got)
    first = (await take(slow, 1))[0]
    assert first.truncated and first.frame.type == FrameType.GAP
    assert first.frame.data == {"reason": "slow-subscriber", "dropped": 5}
    assert first.resume == "t5"
    assert [e.resume for e in await take(slow, 3)] == ["t6", "t7", "t8"]
    await relay.aclose()


async def test_upstream_closes_after_grace_when_last_leaves() -> None:
    client, clock = FakeClient(), FakeClock()
    relay = make(client, grace=10, clock=clock)
    a, b = relay.subscribe("s"), relay.subscribe("s")
    await settle()
    await a.aclose()
    await clock.advance(20)
    assert client.closed == 0
    await b.aclose()
    await settle()  # let the grace timer start before time moves
    await clock.advance(9)
    assert client.closed == 0
    await clock.advance(2)
    assert client.closed == 1 and relay.upstream_count == 0


async def test_rejoin_within_grace_keeps_upstream() -> None:
    client, clock = FakeClient(), FakeClock()
    relay = make(client, grace=10, clock=clock)
    a = relay.subscribe("s")
    await settle()
    await a.aclose()
    await clock.advance(5)
    relay.subscribe("s")
    await clock.advance(30)
    assert client.closed == 0 and len(client.opened) == 1
    await relay.aclose()


async def test_caps() -> None:
    relay = make(FakeClient(), max_sources=1, max_subscribers=2)
    relay.subscribe("a")
    with pytest.raises(RelayFull):
        relay.subscribe("b")
    relay.subscribe("a")
    with pytest.raises(RelayFull):
        relay.subscribe("a")
    await relay.aclose()


async def test_upstream_end_finishes_subscribers() -> None:
    client = FakeClient()
    relay = make(client)
    sub = relay.subscribe("s")
    await settle()
    client.emit(ev(1))
    client.queues[-1].put_nowait(None)
    assert [e async for e in sub] == [ev(1)]


def parse(chunk: bytes) -> dict[str, str]:
    return dict(line.split(": ", 1) for line in chunk.decode().strip().split("\n"))


async def test_sse_format_resume_and_heartbeat() -> None:
    client, clock = FakeClient(), FakeClock()
    relay = make(client, clock=clock)
    first = relay.subscribe("s")
    await settle()
    client.emit(ev(1), ev(2), ev(3))
    await take(first, 3)

    stream = relay.sse("s", last_event_id="t1", heartbeat=15)
    msgs = [await asyncio.wait_for(stream.__anext__(), 1) for _ in range(2)]
    assert msgs[0].endswith(b"\n\n")
    fields = parse(msgs[0])
    assert fields["id"] == "t2" and fields["event"] == "event"
    body = json.loads(fields["data"])
    assert body["source"] == "s" and body["frame"]["data"] == {"n": 2} and body["truncated"] is False
    assert parse(msgs[1])["id"] == "t3"
    assert msgs[0] == encode_sse(ev(2))

    pending = asyncio.ensure_future(stream.__anext__())
    await settle()
    assert not pending.done()
    await clock.advance(16)
    assert await asyncio.wait_for(pending, 1) == b": heartbeat\n\n"
    await stream.aclose()  # type: ignore[attr-defined]
    await settle()
    assert relay.subscriber_count("s") == 1
    await relay.aclose()


async def test_resume_with_unknown_token_gaps() -> None:
    client = FakeClient()
    relay = make(client)
    first = relay.subscribe("s")
    await settle()
    client.emit(ev(5))
    await take(first, 1)
    sub = relay.subscribe("s", resume=ResumeToken("old"))
    got = await take(sub, 2)
    assert got[0].truncated and got[0].frame.type == FrameType.GAP
    assert got[1].resume == "t5"
    await relay.aclose()


async def test_first_subscriber_resume_passed_upstream() -> None:
    client = FakeClient()
    relay = make(client)
    relay.subscribe("s", resume=ResumeToken("t9"))
    await settle()
    assert client.opened == [("s", "t9")]
    await relay.aclose()


class ReplayClient(FakeClient):
    def __init__(self) -> None:
        super().__init__()
        self.replays: list[str | None] = []

    def live(  # type: ignore[override]
        self, source: str, *, resume: ResumeToken | None = None, replay: str | None = None
    ) -> AsyncIterator[LiveEvent]:
        self.replays.append(replay)
        return super().live(source, resume=resume)


async def test_upstream_replay_buffer_asked_for_fresh_upstream_only() -> None:
    client = ReplayClient()
    relay = make(client, upstream_replay="buffer")
    first = relay.subscribe("s")
    await settle()
    client.emit(ev(1), ev(2))
    assert [e.resume for e in await take(first, 2)] == ["t1", "t2"]
    late = relay.subscribe("s")
    assert [e.resume for e in await take(late, 2)] == ["t1", "t2"]  # relay replay
    assert client.replays == ["buffer"] and len(client.opened) == 1
    await relay.aclose()


async def test_upstream_replay_default_does_not_pass_option() -> None:
    client = ReplayClient()
    relay = make(client)
    relay.subscribe("s")
    await settle()
    assert client.replays == [None]
    await relay.aclose()


async def test_upstream_replay_falls_back_for_client_without_option() -> None:
    client = FakeClient()
    relay = make(client, upstream_replay="buffer")
    sub = relay.subscribe("s")
    await settle()
    client.emit(ev(1))
    assert [e.resume for e in await take(sub, 1)] == ["t1"]
    await relay.aclose()
