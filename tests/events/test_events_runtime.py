"""Protocol-neutral runtime: cursors, ring, poll, heartbeats, hooks, termination."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest
from events_helpers import FakeClock, settle

from cli_svckit._mcp.events import EventsError, EventsRuntime


class Sink:
    def __init__(self) -> None:
        self.items: list[tuple[str, dict[str, Any]]] = []

    async def __call__(self, method: str, params: dict[str, Any]) -> None:
        self.items.append((method.rsplit("/", 1)[1], params))

    def kinds(self) -> list[str]:
        return [k for k, _ in self.items]

    def events(self) -> list[dict[str, Any]]:
        return [p for k, p in self.items if k == "event"]


def start(rt: EventsRuntime, sink: Sink, cursor: str | None = None, **kw: Any) -> asyncio.Task[dict[str, Any]]:
    return asyncio.ensure_future(rt.stream("t.a", {}, cursor=cursor, notify=sink, **kw))


async def test_ordering_and_subscription_id(runtime: EventsRuntime) -> None:
    runtime.register_type("t.a")
    sink = Sink()
    task = start(runtime, sink, subscription_id="sub-1")
    await settle()
    for i in range(5):
        runtime.publish("t.a", i, key="{}")
    await settle()
    assert sink.kinds() == ["active"] + ["event"] * 5
    assert [e["data"] for e in sink.events()] == [0, 1, 2, 3, 4]
    cursors = [int(e["cursor"].split(".")[1]) for e in sink.events()]
    assert cursors == sorted(cursors) and len(set(cursors)) == 5
    assert all(p["_meta"]["io.modelcontextprotocol/subscriptionId"] == "sub-1" for _, p in sink.items)
    task.cancel()


async def test_stream_without_cursor_starts_now(runtime: EventsRuntime) -> None:
    runtime.register_type("t.a")
    runtime.publish("t.a", "old", key="{}")
    sink = Sink()
    task = start(runtime, sink)
    await settle()
    runtime.publish("t.a", "new", key="{}")
    await settle()
    assert [e["data"] for e in sink.events()] == ["new"]
    task.cancel()


async def test_resume_from_cursor_replays_tail(runtime: EventsRuntime) -> None:
    runtime.register_type("t.a")
    occs = [runtime.publish("t.a", i, key="{}") for i in range(4)]
    sink = Sink()
    task = start(runtime, sink, cursor=occs[1].cursor)
    await settle()
    assert [e["data"] for e in sink.events()] == [2, 3]
    assert "truncated" not in sink.items[0][1]
    task.cancel()


async def test_ring_overflow_marks_truncated(runtime: EventsRuntime) -> None:
    runtime.register_type("t.a")
    first = runtime.publish("t.a", 0, key="{}")
    for i in range(1, 20):  # ring is 8
        runtime.publish("t.a", i, key="{}")
    sink = Sink()
    task = start(runtime, sink, cursor=first.cursor)
    await settle()
    assert sink.items[0][1]["truncated"] is True
    assert sink.events()[0]["truncated"] is True
    assert [e["data"] for e in sink.events()] == list(range(12, 20))
    task.cancel()


async def test_foreign_epoch_cursor_is_truncated(runtime: EventsRuntime) -> None:
    runtime.register_type("t.a")
    runtime.publish("t.a", 1, key="{}")
    r = runtime.poll("t.a", {}, cursor="other.1")
    assert r.truncated and [e.data for e in r.events] == [1]
    assert runtime.poll("t.a", {}, cursor="garbage").truncated


async def test_slow_reader_falling_behind_ring_gets_gap_flag(runtime: EventsRuntime) -> None:
    runtime.register_type("t.a")
    sink = Sink()
    task = start(runtime, sink)
    await settle()
    for i in range(30):  # published without yielding: reader is behind the 8-slot ring
        runtime.publish("t.a", i, key="{}")
    await settle()
    got = [e["data"] for e in sink.events()]
    assert got == list(range(22, 30)) and sink.events()[0]["truncated"] is True
    task.cancel()


async def test_poll_pages_with_has_more(runtime: EventsRuntime) -> None:
    runtime.register_type("t.a")
    head = runtime.poll("t.a", {}, cursor=None)
    assert head.events == [] and head.cursor == "t1.0"
    for i in range(5):
        runtime.publish("t.a", i, key="{}")
    p1 = runtime.poll("t.a", {}, cursor=head.cursor, limit=3)
    assert [e.data for e in p1.events] == [0, 1, 2] and p1.has_more
    p2 = runtime.poll("t.a", {}, cursor=p1.cursor, limit=3)
    assert [e.data for e in p2.events] == [3, 4] and not p2.has_more
    p3 = runtime.poll("t.a", {}, cursor=p2.cursor)
    assert p3.events == [] and p3.cursor == p2.cursor


async def test_heartbeat_cadence(runtime: EventsRuntime, clock: FakeClock) -> None:
    runtime.register_type("t.a")
    sink = Sink()
    task = start(runtime, sink)
    await settle()
    assert sink.kinds() == ["active"]
    await clock.advance(9)
    assert sink.kinds() == ["active"]
    await clock.advance(1)
    assert sink.kinds() == ["active", "heartbeat"]
    await clock.advance(10)
    await clock.advance(10)
    assert sink.kinds().count("heartbeat") == 3
    assert sink.items[-1][1]["cursor"] == "t1.0"
    task.cancel()


async def test_terminated_returns_and_notifies(runtime: EventsRuntime) -> None:
    runtime.register_type("t.a")
    sink = Sink()
    task = start(runtime, sink)
    await settle()
    await runtime.close_type("t.a", reason="shutdown")
    assert (await asyncio.wait_for(task, 1)) == {"terminated": True, "reason": "shutdown"}
    assert sink.items[-1] == ("terminated", {"reason": "shutdown", "_meta": sink.items[-1][1]["_meta"]})
    assert runtime.list_types() == []
    with pytest.raises(EventsError):
        runtime.publish("t.a", 1)


async def test_first_and_last_hooks_fire_once_per_key(runtime: EventsRuntime) -> None:
    calls: list[tuple[str, str]] = []

    async def first(key: str, args: dict[str, Any]) -> None:
        calls.append(("first", key))

    def last(key: str, args: dict[str, Any]) -> None:  # sync hooks are fine too
        calls.append(("last", key))

    runtime.register_type("t.a", on_first=first, on_last=last)
    s1, s2, s3 = Sink(), Sink(), Sink()
    t1 = start(runtime, s1)
    t2 = start(runtime, s2)
    t3 = asyncio.ensure_future(runtime.stream("t.a", {"x": 1}, cursor=None, notify=s3))
    await settle()
    assert calls == [("first", "{}"), ("first", '{"x":1}')]
    assert runtime.subscriber_count("t.a", "{}") == 2
    t1.cancel()
    await settle()
    assert ("last", "{}") not in calls
    t2.cancel()
    t3.cancel()
    await settle()
    assert sorted(calls[2:]) == sorted([("last", "{}"), ("last", '{"x":1}')])
    assert runtime.subscriber_count("t.a", "{}") == 0
    # resubscribing fires first again
    t4 = start(runtime, Sink())
    await settle()
    assert calls[-1] == ("first", "{}")
    t4.cancel()


async def test_poll_does_not_fire_hooks(runtime: EventsRuntime) -> None:
    calls: list[str] = []
    runtime.register_type("t.a", on_first=lambda k, a: calls.append("first"), on_last=lambda k, a: calls.append("last"))
    runtime.poll("t.a", {}, cursor=None)
    assert calls == []


async def test_failing_first_hook_does_not_leak_a_subscriber(runtime: EventsRuntime) -> None:
    def boom(key: str, args: dict[str, Any]) -> None:
        raise RuntimeError("no")

    runtime.register_type("t.a", on_first=boom)
    with pytest.raises(RuntimeError):
        await runtime.stream("t.a", {}, cursor=None, notify=Sink())
    assert runtime.subscriber_count("t.a", "{}") == 0


async def test_input_schema_is_enforced(runtime: EventsRuntime) -> None:
    runtime.register_type(
        "t.a",
        input_schema={"type": "object", "required": ["source"], "properties": {"source": {"type": "string"}}},
    )
    with pytest.raises(EventsError):
        runtime.poll("t.a", {}, cursor=None)
    runtime.poll("t.a", {"source": "s"}, cursor=None)


async def test_publish_default_key_reaches_argless_stream(runtime: EventsRuntime) -> None:
    runtime.register_type("t.a")
    sink = Sink()
    task = start(runtime, sink)
    await settle()
    runtime.publish("t.a", "x")
    await settle()
    assert [e["data"] for e in sink.events()] == ["x"]
    task.cancel()
