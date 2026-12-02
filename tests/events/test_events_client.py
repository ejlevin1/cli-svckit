"""EventStream: resume without duplicates/skips, backoff, truncation; adapter swap."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from typing import Any

import pytest
from events_helpers import RuntimeClient
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from cli_svckit._mcp.events import (
    Disconnected,
    EventsBackend,
    EventsClient,
    EventsRuntime,
    EventStream,
    Occurrence,
    PollResult,
    TypeInfo,
)


class Sleeps:
    def __init__(self) -> None:
        self.delays: list[float] = []

    async def __call__(self, delay: float) -> None:
        self.delays.append(delay)


def make_runtime(n: int, ring: int = 256) -> EventsRuntime:
    rt = EventsRuntime(ring_size=ring, epoch="t1")
    rt.register_type("t.a")
    for i in range(n):
        rt.publish("t.a", i, key="{}")
    return rt


async def collect(stream: EventStream, n: int) -> list[Occurrence]:
    out: list[Occurrence] = []

    async def run() -> None:
        async for occ in stream:
            out.append(occ)
            if len(out) == n:
                return

    await asyncio.wait_for(run(), 5)
    return out


@settings(max_examples=60, deadline=None, suppress_health_check=[HealthCheck.function_scoped_fixture])
@given(total=st.integers(1, 25), drops=st.lists(st.integers(0, 12), max_size=8))
async def test_resume_no_duplicate_no_skip(total: int, drops: list[int]) -> None:
    rt = make_runtime(total)
    client = RuntimeClient(rt, drops)
    stream = EventStream(client, "t.a", {}, cursor="t1.0", sleep=Sleeps(), rng=lambda: 0.5)
    got = await collect(stream, total)
    assert [o.data for o in got] == list(range(total))
    assert len({o.event_id for o in got}) == total
    assert not any(o.truncated for o in got)


async def test_backoff_grows_exponentially_with_jitter_and_resets() -> None:
    rt = make_runtime(3)
    sleeps = Sleeps()
    client = RuntimeClient(rt, [0, 0, 0, 1, 0])
    stream = EventStream(client, "t.a", {}, cursor="t1.0", base_delay=1.0, max_delay=3.0, sleep=sleeps, rng=lambda: 1.0)
    await collect(stream, 3)
    # three failures in a row: 1, 2, 3(capped); one event resets; next failure restarts at 1
    assert sleeps.delays[:4] == [1.0, 2.0, 3.0, 1.0]
    assert stream.reconnects == len(sleeps.delays)
    # resumed from the last cursor each time
    assert client.connects[0] == "t1.0" and client.connects[-1] == "t1.1"


async def test_jitter_range() -> None:
    sleeps = Sleeps()
    client = RuntimeClient(make_runtime(1), [0])
    lo = EventStream(client, "t.a", cursor="t1.0", base_delay=4.0, sleep=sleeps, rng=lambda: 0)
    await collect(lo, 1)
    assert sleeps.delays == [2.0]


async def test_gives_up_after_max_attempts() -> None:
    client = RuntimeClient(make_runtime(1), [0] * 10)
    stream = EventStream(client, "t.a", cursor="t1.0", max_attempts=2, sleep=Sleeps())
    with pytest.raises(Disconnected):
        await collect(stream, 1)
    assert len(client.connects) == 3


async def test_surfaces_truncated_and_continues() -> None:
    rt = make_runtime(20, ring=8)
    stream = EventStream(RuntimeClient(rt), "t.a", cursor="t1.2", sleep=Sleeps())
    got = await collect(stream, 8)
    assert stream.truncated
    assert got[0].truncated and not any(o.truncated for o in got[1:])
    assert [o.data for o in got] == list(range(12, 20))


async def test_truncation_after_reconnect_when_ring_rolled_over() -> None:
    rt = make_runtime(4, ring=4)
    client = RuntimeClient(rt, [2])
    stream = EventStream(client, "t.a", cursor="t1.0", sleep=Sleeps())
    first = await collect(stream, 2)
    assert [o.data for o in first] == [0, 1]
    for i in range(4, 12):  # while "disconnected" the ring rolls past the cursor
        rt.publish("t.a", i, key="{}")
    rest: list[Occurrence] = []

    async def run() -> None:
        async for occ in stream:
            rest.append(occ)
            if len(rest) == 4:
                return

    await asyncio.wait_for(run(), 5)
    assert rest[0].truncated and [o.data for o in rest] == [8, 9, 10, 11]


async def test_ends_when_server_terminates() -> None:
    rt = make_runtime(2)
    stream = EventStream(RuntimeClient(rt), "t.a", cursor="t1.0", sleep=Sleeps())
    seen: list[Any] = []

    async def run() -> None:
        async for occ in stream:
            seen.append(occ.data)
            if len(seen) == 2:
                await rt.close_type("t.a")

    await asyncio.wait_for(run(), 5)
    assert seen == [0, 1] and stream.terminated


async def test_cursorless_stream_does_not_skip_events_published_during_gap() -> None:
    rt = EventsRuntime(epoch="t1")
    rt.register_type("t.a")
    published: list[int] = []

    class PublishOnSleep(Sleeps):
        async def __call__(self, delay: float) -> None:
            await super().__call__(delay)
            for i in range(len(published), len(published) + 3):
                rt.publish("t.a", i)  # default key, during the disconnect
                published.append(i)

    sleeps = PublishOnSleep()
    # first connection drops right after `active`, before any event arrives
    stream = EventStream(RuntimeClient(rt, [0]), "t.a", sleep=sleeps, rng=lambda: 0.5)
    got = await collect(stream, 3)
    assert [o.data for o in got] == [0, 1, 2] and stream.reconnects == 1


@settings(max_examples=40, deadline=None, suppress_health_check=[HealthCheck.function_scoped_fixture])
@given(k=st.integers(1, 5))
async def test_cursorless_resume_property(k: int) -> None:
    drops = [0] * k
    rt = EventsRuntime(epoch="t1")
    rt.register_type("t.a")
    n = 0

    class PublishOnSleep(Sleeps):
        async def __call__(self, delay: float) -> None:
            nonlocal n
            rt.publish("t.a", n)
            n += 1

    stream = EventStream(RuntimeClient(rt, drops), "t.a", sleep=PublishOnSleep(), rng=lambda: 0.5)
    got = await collect(stream, len(drops))
    assert [o.data for o in got] == list(range(len(drops)))


# -- adapter swap: a foreign backend/client satisfying only the Protocols ------------------------------------------
class FakeBackend:
    def __init__(self) -> None:
        self.types: dict[str, dict[str, Any]] = {}
        self.published: list[tuple[str, Any, str]] = []

    def register_type(self, name: str, *, input_schema: Any = None, payload_schema: Any = None, on_first: Any = None,
                      on_last: Any = None, key_for: Any = None) -> None:  # fmt: skip
        self.types[name] = {"in": input_schema, "on_first": on_first}

    def publish(self, name: str, data: Any, *, key: str | None = None) -> Occurrence:
        self.published.append((name, data, key))
        return Occurrence(f"e{len(self.published)}", name, "2026-01-01T00:00:00Z", data, f"c{len(self.published)}")

    async def close_type(self, name: str, *, reason: str = "closed") -> None:
        self.types.pop(name, None)


class ScriptedClient:
    """Plain-Python EventsClient: first connection drops mid-way, second resumes by cursor."""

    def __init__(self) -> None:
        self.calls: list[str | None] = []

    async def list_types(self) -> list[TypeInfo]:
        return []

    async def poll(self, name: str, args: Any = None, *, cursor: str | None = None, limit: int = 100) -> PollResult:
        return PollResult([], "c0")

    async def stream(
        self, name: str, args: Any = None, *, cursor: str | None = None, on_cursor: Any = None
    ) -> AsyncIterator[Occurrence]:
        self.calls.append(cursor)
        start = 0 if cursor is None else int(cursor[1:])
        for i in range(start + 1, start + 3):
            yield Occurrence(f"e{i}", name, "t", i, f"c{i}")
        if len(self.calls) == 1:
            raise Disconnected("drop")
        # second connection: server ends the stream


def test_protocols_are_satisfied_by_foreign_implementations() -> None:
    assert isinstance(FakeBackend(), EventsBackend)
    assert isinstance(ScriptedClient(), EventsClient)
    assert isinstance(EventsRuntime(), EventsBackend)


async def test_event_stream_works_against_a_foreign_client() -> None:
    client = ScriptedClient()
    stream = EventStream(client, "x", sleep=Sleeps())
    got = [o.data async for o in stream]
    assert got == [1, 2, 3, 4] and client.calls == [None, "c2"] and stream.terminated
