"""svckit.live.frame / svckit.subject.sources over the events backend, hooks, resources, resume."""

from __future__ import annotations

import asyncio
import json
from typing import Any

import pytest
from live_helpers import Calls, FakeTime, Tap, make_ctx, make_service, mcp_client, never_sleep, settle

from cli_svckit import live
from cli_svckit._mcp.events import EventsError, EventStream
from cli_svckit.api.types import Frame

FRAME = "svckit.live.frame"
SOURCES = "svckit.subject.sources"


def installed(calls: Calls | None = None, **kwargs: Any) -> Any:
    kwargs.setdefault("clock", FakeTime())
    kwargs.setdefault("sleep", never_sleep())
    service = make_service(calls)
    return service, make_ctx(service, **kwargs)


async def test_types_registered_and_settings_advertised() -> None:
    _, h = installed()
    assert {t.name for t in h.runtime.list_types()} >= {FRAME, SOURCES}
    cfg = h.ctx.settings["live"]
    assert cfg["events"] is True and cfg["frames"] == ["status", "progress", "event", "gap", "log", "test", "message"]
    assert cfg["cloudevents"] == "1.0"


async def test_emit_becomes_cloudevent_occurrence() -> None:
    service, h = installed()
    tap = Tap(h.runtime, FRAME, {"source": "build"})
    await settle()
    service.sources["build"].emit(live.status("running"))
    service.sources["build"].emit(live.log([live.log_record("hi")]))
    await settle()
    docs = tap.frames
    assert [d["type"] for d in docs] == ["dev.svckit.live.status", "dev.svckit.live.log"]
    assert all(d["specversion"] == "1.0" and d["source"] == "build" for d in docs)
    assert [e["name"] for e in tap.events] == [FRAME, FRAME]
    _, frame = live.from_cloudevent(docs[0])
    assert frame.data == {"state": "running"}
    await tap.stop()


async def test_frames_filter_and_unknown_source() -> None:
    service, h = installed()
    tap = Tap(h.runtime, FRAME, {"source": "build", "frames": ["status"]})
    await settle()
    src = service.sources["build"]
    src.emit(live.log([live.log_record("x")]))
    src.emit(live.status("up"))
    await settle()
    assert [d["type"] for d in tap.frames] == ["dev.svckit.live.status"]
    await tap.stop()
    bad = Tap(h.runtime, FRAME, {"source": "nope"})
    await settle()
    assert bad.task.done() and isinstance(bad.task.exception(), EventsError)
    with pytest.raises(EventsError):
        h.runtime.poll(FRAME, {}, cursor=None)


async def test_hooks_fire_once_for_many_subscribers() -> None:
    calls = Calls()
    service, h = installed(calls)
    taps = [Tap(h.runtime, FRAME, {"source": "build"}) for _ in range(5)]
    await settle()
    assert (calls.first, calls.last) == (1, 0)
    service.sources["build"].emit(live.status("up"))
    await settle()
    assert all(len(t.frames) == 1 for t in taps)  # five subscribers, one upstream feed
    for t in taps[:-1]:
        await t.stop()
    await settle()
    assert calls.last == 0
    await taps[-1].stop()
    await settle()
    assert (calls.first, calls.last) == (1, 1)
    again = Tap(h.runtime, FRAME, {"source": "build"})  # a later first subscriber starts it again
    await settle()
    assert (calls.first, calls.last) == (2, 1)
    await again.stop()


async def test_redactor_and_oversize_apply_on_the_wire() -> None:
    def scrub(f: Frame) -> Frame | None:
        return None if f.data == {"name": "drop"} else f

    service, h = installed(redactor=scrub)
    tap = Tap(h.runtime, FRAME, {"source": "build"})
    await settle()
    src = service.sources["build"]
    src.emit(live.event("drop"))
    src.emit(Frame("log", {"records": [live.log_record("y" * 2000)] * 100}))
    await settle()
    assert len(tap.frames) == 1
    assert tap.frames[0]["data"]["truncated"] is True
    assert len(json.dumps(tap.frames[0])) < 70_000
    await tap.stop()


async def test_overflow_reports_gap_and_truncated_on_the_wire() -> None:
    clock = FakeTime()
    service, h = installed(clock=clock, rate=1.0)
    tap = Tap(h.runtime, FRAME, {"source": "build"})
    await settle()
    src = service.sources["build"]
    for i in range(400):  # far beyond bucket + queue
        src.emit(live.event("e", i))
    await settle()
    first = len(tap.frames)
    assert 0 < first < 400  # the burst only; the producer was never blocked
    clock.advance(5.0)
    # the pump is parked on never_sleep: one more frame wakes it
    src.emit(live.event("last"))
    await settle()
    types = [d["type"] for d in tap.frames]
    assert "dev.svckit.live.gap" in types
    assert any(e["data"].get("truncated") for e in tap.events)
    await tap.stop()


async def test_resource_notifications_ride_the_scheduler() -> None:
    service, h = installed()
    seen: list[str] = []
    h.ctx.add_resource_listener(seen.append)
    tap = Tap(h.runtime, FRAME, {"source": "build"})
    await settle()
    src = service.sources["build"]
    src.emit(live.status("a"))
    src.emit(live.status("b"))
    await settle()
    assert seen == ["example-tool://live/build", "example-tool://live/build/log", "example-tool://live/build/results"]
    await tap.stop()


async def test_sources_event_reports_changes() -> None:
    service, h = installed()
    tap = Tap(h.runtime, SOURCES, {"subject": "repo://alice/project"})
    await settle()
    first = tap.frames[0]
    assert first["subject"] == "repo://alice/project"
    assert [s["id"] for s in first["sources"]] == ["build"] and first["sources"][0]["active"] is True
    service.source("deploy", title="Deploy", frames=["status"])
    h.ctx.notify_updated("example-tool://subject/repo://alice/project")
    await settle()
    assert [s["id"] for s in tap.frames[-1]["sources"]] == ["build", "deploy"]
    count = len(tap.frames)
    h.ctx.notify_updated("example-tool://subject/repo://alice/project")  # unchanged: nothing published
    await settle()
    assert len(tap.frames) == count
    await tap.stop()


async def test_sources_event_pattern_unserved_and_bad_args() -> None:
    _, h = installed()
    served = Tap(h.runtime, SOURCES, {"pattern": "repo://alice/*"})
    other = Tap(h.runtime, SOURCES, {"subject": "repo://bob/x"})
    await settle()
    assert len(served.frames[0]["sources"]) == 1 and other.frames[0]["sources"] == []
    await served.stop()
    await other.stop()
    for args in ({}, {"subject": "a", "pattern": "b"}):
        t = Tap(h.runtime, SOURCES, args)
        await settle()
        assert isinstance(t.task.exception(), EventsError)


async def test_ended_source_announces_end_and_updates_sources() -> None:
    service, h = installed()
    live_tap = Tap(h.runtime, FRAME, {"source": "build"})
    src_tap = Tap(h.runtime, SOURCES, {"subject": "repo://alice/x"})
    await settle()
    service.sources["build"].end()
    await settle()
    assert live_tap.frames[-1]["type"] == "dev.svckit.live.status" and live_tap.frames[-1]["data"]["state"] == "ended"
    assert src_tap.frames[-1]["sources"][0]["active"] is False
    await live_tap.stop()
    await src_tap.stop()


async def test_resources_snapshot_log_results_also_after_end() -> None:
    service, _ = installed()
    src = service.sources["build"]
    src.emit(live.status("running"))
    src.emit(live.log([live.log_record("hello"), live.log_record("bad", severity="error")]))
    src.emit(live.tests([live.ctrf_test("a", "passed", 5), live.ctrf_test("b", "failed", 7)]))
    src.end()
    async with mcp_client(service) as c:
        templates = {t.uri_template for t in (await c.client.list_resource_templates()).resource_templates}
        assert {
            "example-tool://live/{source}",
            "example-tool://live/{source}/log",
            "example-tool://live/{source}/results",
        } <= templates
        snap = json.loads((await c.client.read_resource("example-tool://live/build")).contents[0].text)
        assert snap["source"]["active"] is False and [f["type"] for f in snap["frames"]] == ["status", "log", "test"]
        text = (await c.client.read_resource("example-tool://live/build/log")).contents[0].text
        assert text.splitlines() == ["INFO hello", "ERROR bad"]
        rep = json.loads((await c.client.read_resource("example-tool://live/build/results")).contents[0].text)
        assert rep["results"]["summary"]["tests"] == 2 and rep["results"]["summary"]["failed"] == 1
        with pytest.raises(Exception, match="(?i)not found|no live source|unknown"):
            await c.client.read_resource("example-tool://live/missing")
        ext = c.client.server_capabilities.extensions["io.github.ejlevin1.svckit/profile"]  # type: ignore[index]
        assert "status" in ext["live"]["frames"]


async def test_resume_through_events_client_has_no_dup_or_skip() -> None:
    service = make_service()
    src = service.sources["build"]
    async with mcp_client(service) as c:
        stream = EventStream(c.events, FRAME, {"source": "build"})
        got: list[str] = []

        async def reader(limit: int) -> None:
            async for occ in stream:
                got.append(occ.data["id"])
                if len(got) == limit:
                    return

        task = asyncio.ensure_future(reader(3))
        await settle(200)
        for _ in range(3):
            src.emit(live.event("e"))
        await asyncio.wait_for(task, 5)
        cursor = stream.cursor
        assert cursor is not None
        for _ in range(4):  # emitted while nobody listens
            src.emit(live.event("missed"))
        resumed = EventStream(c.events, FRAME, {"source": "build"}, cursor=cursor)
        got2: list[str] = []

        async def reader2() -> None:
            async for occ in resumed:
                got2.append(occ.data["id"])
                if len(got2) == 2:
                    return

        task2 = asyncio.ensure_future(reader2())
        await settle(200)
        for _ in range(2):
            src.emit(live.event("after"))
        await asyncio.wait_for(task2, 5)
    assert got == ["1", "2", "3"]
    assert len(got2) == len(set(got2)) == 2 and not set(got) & set(got2)


async def test_resume_after_last_subscriber_left_replays_missed_frames() -> None:
    service = make_service()
    src = service.sources["build"]
    async with mcp_client(service) as c:
        stream = EventStream(c.events, FRAME, {"source": "build"})
        got: list[str] = []

        it = stream.__aiter__()

        async def reader(s: Any, out: list[str], limit: int) -> None:
            async for occ in s:
                out.append(occ.data["id"])
                if len(out) == limit:
                    return

        task = asyncio.ensure_future(reader(it, got, 3))
        await settle(200)
        for _ in range(3):
            src.emit(live.event("e"))
        await asyncio.wait_for(task, 5)
        cursor = stream.cursor
        assert cursor is not None
        await it.aclose()  # type: ignore[attr-defined]  # last subscriber leaves: on_last fires, the feed stops
        await settle(200)
        for _ in range(4):
            src.emit(live.event("missed"))
        resumed = EventStream(c.events, FRAME, {"source": "build"}, cursor=cursor)
        got2: list[str] = []
        task2 = asyncio.ensure_future(reader(resumed.__aiter__(), got2, 5))
        await settle(200)
        src.emit(live.event("after"))
        await asyncio.wait_for(task2, 5)
    assert got == ["1", "2", "3"]
    assert got2 == ["4", "5", "6", "7", "8"]
