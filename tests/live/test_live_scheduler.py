"""FrameScheduler: priorities, bucket, coalescing, overflow, log batching, write timeouts (fake clock)."""

from __future__ import annotations

import asyncio

from live_helpers import FakeTime, settle

from cli_svckit import live
from cli_svckit.api.types import Frame, FrameType
from cli_svckit.live import FrameScheduler, Outgoing, Priority


def ev(n: int) -> Frame:
    return live.event("e", n, id=str(n), time=float(n))


def test_priority_control_then_resource_then_events() -> None:
    s = FrameScheduler(clock=FakeTime())
    s.put(ev(1))
    s.put_resource("r1")
    s.put_control("c1")
    s.put_control("c2")
    s.put_resource("r2")
    out = s.ready()
    assert [(o.priority, o.payload) for o in out[:4]] == [
        (Priority.CONTROL, "c1"),
        (Priority.CONTROL, "c2"),
        (Priority.RESOURCE, "r1"),
        (Priority.RESOURCE, "r2"),
    ]
    assert out[4].frame is not None and out[4].priority is Priority.EVENT


def test_token_bucket_rate() -> None:
    clock = FakeTime()
    s = FrameScheduler(rate=10.0, burst=2, clock=clock)
    for i in range(30):
        s.put(ev(i))
    assert len(s.ready()) == 2  # the burst
    assert abs((s.next_delay() or 0) - 0.1) < 1e-9
    sent = 0
    for _ in range(10):  # one second in 100 ms steps
        clock.advance(0.1)
        sent += len(s.ready())
    assert sent == 10
    assert s.next_delay() is not None


def test_default_rate_is_20_per_second() -> None:
    clock = FakeTime()
    s = FrameScheduler(clock=clock, max_queue=10_000)
    assert s.rate == 20.0
    for i in range(1000):
        s.put(ev(i))
    total = len(s.ready())
    for _ in range(100):
        clock.advance(0.01)
        total += len(s.ready())
    assert abs(total - (20 + 20)) <= 1  # burst of one second + one second of refill (float rounding)


def test_next_delay_none_when_idle_and_zero_for_control() -> None:
    s = FrameScheduler(clock=FakeTime())
    assert s.next_delay() is None
    s.put_control("x")
    assert s.next_delay() == 0.0


def test_overflow_drops_oldest_marks_truncated_and_emits_gap() -> None:
    clock = FakeTime()
    s = FrameScheduler(rate=10.0, burst=1, max_queue=4, clock=clock)
    s.ready()
    s.put(ev(0))
    assert len(s.ready()) == 1  # consumes the only token
    for i in range(1, 11):  # 10 events into a queue of 4 -> 6 dropped
        s.put(ev(i))
    assert s.pending_dropped == 6 and len(s) == 4
    clock.advance(0.1)
    out = s.ready()
    gap_frame, first = out[0].frame, out[1]
    assert gap_frame is not None and gap_frame.data == {"dropped": 6, "reason": "queue overflow"}
    assert live.validate(gap_frame) == []
    assert first.truncated is True and first.frame is not None and first.frame.id == "7"  # 1..6 were dropped
    clock.advance(0.1)
    nxt = s.ready()
    assert len(nxt) == 1 and nxt[0].truncated is False  # the flag is one-shot


def test_progress_and_status_coalesce_instead_of_dropping() -> None:
    s = FrameScheduler(rate=1.0, burst=1, max_queue=3, clock=FakeTime())
    s.ready()
    s.put(live.event("a", id="a"))  # uses the token below
    s.ready()
    s.put(live.progress(1, 10, id="p1"))
    s.put(live.event("b", id="b"))
    s.put(live.event("c", id="c"))
    s.put(live.progress(9, 10, id="p9"))  # queue full -> replaces p1
    assert s.coalesced == 1 and s.pending_dropped == 0 and len(s) == 3
    assert [f.id for f in s._events] == ["p9", "b", "c"]
    s.put(live.status("up", id="s"))  # no status queued to coalesce with: oldest is dropped
    assert s.pending_dropped == 1


def test_log_frames_are_batched_into_one_token() -> None:
    s = FrameScheduler(rate=1.0, burst=1, max_log_batch=5, clock=FakeTime())
    for i in range(7):
        s.put(live.log([live.log_record(f"l{i}")], id=str(i)))
    out = s.ready()
    assert len(out) == 1 and out[0].frame is not None
    assert len(out[0].frame.data["records"]) == 5  # capped by max_log_batch
    assert live.validate(out[0].frame) == []
    assert len(s) == 2


def test_producer_never_blocks() -> None:
    s = FrameScheduler(max_queue=8, clock=FakeTime())
    for i in range(10_000):
        s.put(ev(i))
    assert len(s) == 8 and s.total_dropped == 9_992


def test_control_latency_under_200_events_per_second_flood() -> None:
    """Fake time: 200 events/s for 10 s, a control response every 50 ms, writer ticks every 5 ms."""
    clock = FakeTime()
    s = FrameScheduler(rate=20.0, max_queue=64, clock=clock)
    queued_at: dict[str, float] = {}
    latencies: list[float] = []
    tick = 0.005
    for n in range(2000):
        s.put(ev(n))
        if n % 10 == 0:
            name = f"c{n}"
            queued_at[name] = clock()
            s.put_control(name)
        for out in s.ready():
            if out.priority is Priority.CONTROL:
                latencies.append(clock() - queued_at[out.payload])
        clock.advance(tick)
    latencies.sort()
    assert len(latencies) == 200
    assert latencies[int(len(latencies) * 0.95)] < 0.2
    assert s.total_dropped > 0  # the flood really overflowed the events


async def test_run_writes_in_order_and_stops_on_close() -> None:
    clock = FakeTime()
    s = FrameScheduler(rate=10.0, burst=1, clock=clock)
    written: list[Outgoing] = []

    async def write(out: Outgoing) -> None:
        written.append(out)

    async def sleep(delay: float) -> None:  # fake time: sleeping just advances the clock
        clock.advance(delay)

    task = asyncio.ensure_future(s.run(write, sleep=sleep))
    for i in range(3):
        s.put(ev(i))
    s.put_control("c")
    await settle()
    assert [o.priority for o in written][0] is Priority.CONTROL
    assert [o.frame.id for o in written if o.frame] == ["0", "1", "2"]
    s.close()
    await asyncio.wait_for(task, 1)


async def test_write_timeout_abandons_item_and_reports_gap() -> None:
    clock = FakeTime()
    s = FrameScheduler(rate=100.0, burst=10, clock=clock)
    written: list[Outgoing] = []
    stuck: dict[str, bool] = {"first": True}

    async def write(out: Outgoing) -> None:
        if stuck.pop("first", False):
            raise TimeoutError  # what wait_for raises when the pipe is full for write_timeout
        written.append(out)

    async def sleep(delay: float) -> None:
        clock.advance(delay)

    task = asyncio.ensure_future(s.run(write, sleep=sleep))
    s.put(ev(1))
    await settle()
    s.put(ev(2))
    await settle()
    assert s.write_timeouts == 1
    gaps = [o.frame for o in written if o.frame and o.frame.type == FrameType.GAP]
    assert gaps and gaps[0].data["dropped"] == 1
    assert any(o.truncated for o in written)
    s.close()
    await asyncio.wait_for(task, 1)
