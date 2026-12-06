"""replay="buffer" on svckit.live.frame: buffered frames first, then live; no loss or duplicate."""

from __future__ import annotations

import asyncio
import threading

import pytest
from live_helpers import Tap, make_ctx, make_service, settle

from cli_svckit import live
from cli_svckit._mcp.events import EventsError, EventsRuntime

FRAME = "svckit.live.frame"


async def test_default_replay_none_starts_at_now() -> None:
    service = make_service()
    src = service.sources["build"]
    src.emit(live.status("waiting"))
    h = make_ctx(service)
    tap = Tap(h.runtime, FRAME, {"source": "build"})
    await settle()
    assert tap.frames == []
    src.emit(live.event("e"))
    await settle()
    assert len(tap.frames) == 1
    await tap.stop()


async def test_replay_buffer_sends_status_first_then_live() -> None:
    service = make_service()
    src = service.sources["build"]
    src.emit(live.status("waiting"))
    h = make_ctx(service)
    tap = Tap(h.runtime, FRAME, {"source": "build", "replay": "buffer"})
    await settle()
    assert len(tap.events) == 1
    first = tap.events[0]["data"]
    assert first["type"].endswith("status") and first["data"]["state"] == "waiting"
    src.emit(live.event("e"))
    await settle()
    assert len(tap.events) == 2
    await tap.stop()


async def test_replay_buffer_marks_gap_when_buffer_dropped() -> None:
    service = make_service()
    src = service.sources["build"]
    for _ in range(300):  # buffer is 256
        src.emit(live.event("e"))
    h = make_ctx(service)
    tap = Tap(h.runtime, FRAME, {"source": "build", "replay": "buffer"})
    await settle(300)
    assert tap.events[0]["data"]["type"].endswith("gap")
    await tap.stop()


async def test_replay_buffer_concurrent_emits_no_loss_no_duplicate() -> None:
    service = make_service()
    src = service.sources["build"]
    for _ in range(5):
        src.emit(live.event("pre"))
    h = make_ctx(service, EventsRuntime(ring_size=1024, epoch="t1"), rate=100000.0)
    stop = threading.Event()
    total = 200

    def emitter() -> None:
        for _ in range(total):
            src.emit(live.event("c"))
        stop.set()

    t = threading.Thread(target=emitter)
    t.start()
    tap = Tap(h.runtime, FRAME, {"source": "build", "replay": "buffer"})
    await asyncio.get_running_loop().run_in_executor(None, stop.wait)
    t.join()
    await settle(400)
    ids = [e["data"]["id"] for e in tap.events if not str(e["data"]["id"]).startswith("gap")]
    assert len(ids) == len(set(ids)) == total + 5
    assert ids == sorted(ids, key=int)
    await tap.stop()


async def test_replay_option_validated() -> None:
    h = make_ctx(make_service())
    tap = Tap(h.runtime, FRAME, {"source": "build", "replay": "bogus"})
    with pytest.raises(EventsError):
        await tap.task


async def test_second_concurrent_replay_subscriber_gets_buffer() -> None:
    service = make_service()
    service.sources["build"].emit(live.status("waiting"))
    h = make_ctx(service)
    a = Tap(h.runtime, FRAME, {"source": "build", "replay": "buffer", "replay_id": "a"})
    await settle()
    b = Tap(h.runtime, FRAME, {"source": "build", "replay": "buffer", "replay_id": "b"})
    await settle()
    assert len(a.events) == 1 and len(b.events) == 1
    await a.stop()
    await b.stop()


async def test_later_replay_subscriber_after_first_left_gets_buffer() -> None:
    service = make_service()
    service.sources["build"].emit(live.status("waiting"))
    h = make_ctx(service)
    a = Tap(h.runtime, FRAME, {"source": "build", "replay": "buffer", "replay_id": "a"})
    await settle()
    await a.stop()
    b = Tap(h.runtime, FRAME, {"source": "build", "replay": "buffer", "replay_id": "b"})
    await settle()
    assert len(b.events) == 1
    await b.stop()


async def test_custom_id_reused_after_replay_is_delivered() -> None:
    service = make_service()
    src = service.sources["build"]
    src.emit(live.status("waiting", id="st"))
    h = make_ctx(service)
    tap = Tap(h.runtime, FRAME, {"source": "build", "replay": "buffer"})
    await settle()
    src.emit(live.status("running", id="st"))
    await settle()
    assert len(tap.events) == 2
    await tap.stop()
