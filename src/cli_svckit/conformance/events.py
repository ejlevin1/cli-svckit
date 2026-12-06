"""Events checks: list, stream, ordering, cursor resume, truncation + gap, heartbeats, termination, poll,
multiplexing, rate caps and control-plane latency under a flood. Checks that must emit frames need an in-process
provider and are skipped for a real process."""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import Awaitable, Callable
from typing import Any

from cli_svckit import live
from cli_svckit.api.types import LiveEvent, ResumeToken
from cli_svckit.conformance._core import EVENTS_EXT, CheckList, Fail, Skip, Target, expect

FRAME_EVENT = "svckit.live.frame"


class Reader:
    """Collects the :class:`LiveEvent`s of one ``client.live`` stream in a task."""

    def __init__(
        self, t: Target, source: str, resume: ResumeToken | None = None, extra: dict[str, Any] | None = None
    ) -> None:
        self.events: list[LiveEvent] = []
        self.done = False
        self._task = asyncio.ensure_future(self._run(t, source, resume, extra or {}))

    async def _run(self, t: Target, source: str, resume: ResumeToken | None, extra: dict[str, Any]) -> None:
        try:
            from cli_svckit._mcp.events import EventStream

            # the kit decodes frames itself (cloudevents -> Frame) so that it measures the provider, not a client
            events = await t.client._session.live_events()
            stream = EventStream(events, FRAME_EVENT, {"source": source, **extra}, cursor=resume)
            async for occ in stream:
                _, frame = live.from_cloudevent(occ.data)
                self.events.append(LiveEvent(source, frame, ResumeToken(occ.cursor), occ.truncated))
        finally:
            self.done = True

    def named(self, name: str) -> list[LiveEvent]:
        return [e for e in self.events if isinstance(e.frame.data, dict) and e.frame.data.get("name") == name]

    async def until(self, cond: Callable[[], bool], timeout: float, what: str) -> None:
        deadline = asyncio.get_running_loop().time() + timeout
        while not cond():
            if self._task.done() and not cond():
                self._task.result()
                raise Fail(f"{what}: the stream ended")
            if asyncio.get_running_loop().time() > deadline:
                raise Fail(f"{what}: timed out after {timeout:.1f}s with {len(self.events)} frames")
            await asyncio.sleep(0.005)

    async def close(self) -> None:
        self._task.cancel()
        await asyncio.gather(self._task, return_exceptions=True)


async def _subscribed(t: Target, source: str, reader: Reader) -> None:
    """Emit one ``ready`` frame at a time until the reader sees one (a new stream starts at 'now')."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + t.options.timeout_s
    while not reader.named("ready"):
        if loop.time() > deadline:
            raise Fail(f"subscribe: no frame after {t.options.timeout_s:.1f}s")
        t.emit(live.event("ready"), source)
        for _ in range(10):
            if reader.named("ready"):
                return
            await asyncio.sleep(0.005)


async def _opened(t: Target, source: str, resume: ResumeToken | None = None) -> Reader:
    reader = Reader(t, source, resume)
    await _subscribed(t, source, reader)
    return reader


def _body(e: LiveEvent) -> dict[str, Any]:
    data = e.frame.data
    return dict(data) if isinstance(data, dict) else {}


def _numbers(reader: Reader, name: str) -> list[int]:
    return [int(_body(e)["data"]) for e in reader.named(name)]


async def _with_source(t: Target, body: Callable[[str], Awaitable[str | None]]) -> str | None:
    source = await t.source_id()
    if t.service is None:
        raise Skip("needs an in-process provider to emit frames")
    return await body(source)


async def events_list(t: Target) -> str:
    ext = (await t.extensions()).get(EVENTS_EXT)
    expect(isinstance(ext, dict), f"capabilities.extensions has no {EVENTS_EXT!r}")
    from cli_svckit.api.types import PROTOCOL_VERSION

    # The kit sends its own request envelope so that this check measures the provider (stateless HTTP needs it).
    meta = {
        "io.modelcontextprotocol/protocolVersion": PROTOCOL_VERSION,
        "io.modelcontextprotocol/clientCapabilities": {"extensions": {EVENTS_EXT: {}}},
    }
    raw = await t.raw()
    try:
        answer = await raw.session._dispatcher.send_raw_request("events/list", {"_meta": meta}, None)
    except Exception as exc:
        if t.transport == "http" and "mcp-method header" in str(exc):
            raise Skip("stateless HTTP needs per-request routing headers the kit's raw request cannot send") from exc
        raise
    names = [str(e["name"]) for e in answer["events"]]
    expect(FRAME_EVENT in names, f"events/list lacks {FRAME_EVENT!r}: {names}")
    return ", ".join(names)


async def events_stream(t: Target) -> str | None:
    async def body(src: str) -> str | None:
        r = await _opened(t, src)
        try:
            for i in range(3):
                t.emit(live.event("e", i), src)
            await r.until(lambda: len(r.named("e")) >= 3, t.options.timeout_s, "stream")
            return f"{len(r.named('e'))} frames"
        finally:
            await r.close()

    return await _with_source(t, body)


async def events_ordering(t: Target) -> str | None:
    async def body(src: str) -> str | None:
        r = await _opened(t, src)
        try:
            for i in range(20):
                t.emit(live.event("o", i), src)
            await r.until(lambda: len(r.named("o")) >= 20, t.options.timeout_s, "ordering")
            got = _numbers(r, "o")
            expect(got == sorted(got) and len(set(got)) == len(got), f"frames out of order or duplicated: {got}")
            return None
        finally:
            await r.close()

    return await _with_source(t, body)


async def events_resume(t: Target) -> str | None:
    async def body(src: str) -> str | None:
        r = await _opened(t, src)
        try:
            for i in range(3):
                t.emit(live.event("a", i), src)
            await r.until(lambda: len(r.named("a")) >= 3, t.options.timeout_s, "first stream")
            token = r.events[-1].resume
        finally:
            await r.close()
        for i in range(2):
            t.emit(live.event("missed", i), src)
        r2 = Reader(t, src, token)
        try:
            await r2.until(lambda: len(r2.named("missed")) >= 2, t.options.timeout_s, "resume")
            t.emit(live.event("after", 0), src)
            await r2.until(lambda: len(r2.named("after")) >= 1, t.options.timeout_s, "resume live")
            ids = [e.frame.id for e in r2.events if e.frame.type != "gap"]
            expect(len(ids) == len(set(ids)), f"frames duplicated on resume: {ids}")
            expect(not r2.named("a"), "frames seen before the cursor were delivered again")
            expect(_numbers(r2, "missed") == [0, 1], f"missed frames: {_numbers(r2, 'missed')}")
            return None
        finally:
            await r2.close()

    return await _with_source(t, body)


async def events_truncated_gap(t: Target) -> str | None:
    """Resuming past the replay window reports ``truncated`` or a ``gap`` frame (runs last: it leaves a backlog)."""

    async def body(src: str) -> str | None:
        events = await t.client._session.live_events()
        token = ResumeToken((await events.poll(FRAME_EVENT, {"source": src})).cursor)
        for i in range(t.options.ring_overflow):
            t.emit(live.event("flood", i), src)
        r = Reader(t, src, token)
        try:
            await r.until(lambda: bool(r.events), t.options.timeout_s, "resume after overflow")
            await asyncio.sleep(0.05)
            marked = any(e.truncated for e in r.events) or any(e.frame.type == "gap" for e in r.events)
            expect(marked, "resuming past the replay window gave neither truncated nor a gap frame")
            return None
        finally:
            await r.close()

    return await _with_source(t, body)


async def events_heartbeat(t: Target) -> str:
    ext = (await t.extensions()).get(EVENTS_EXT) or {}
    beat = ext.get("heartbeatSeconds")
    expect(isinstance(beat, (int, float)) and 0 < beat <= 60, f"heartbeatSeconds {beat!r}, expected 0 < s <= 60")
    return f"declared every {beat}s"


async def events_poll(t: Target) -> str | None:
    async def body(src: str) -> str | None:
        r = await _opened(t, src)  # polling is not a subscriber: a stream keeps the source's ring fed
        try:
            events = await t.client._session.live_events()
            first = await events.poll(FRAME_EVENT, {"source": src})
            expect(isinstance(first.cursor, str) and first.cursor, "poll returned no cursor")
            for i in range(2):
                t.emit(live.event("p", i), src)
            await r.until(lambda: len(r.named("p")) >= 2, t.options.timeout_s, "poll feed")
            second = await events.poll(FRAME_EVENT, {"source": src}, cursor=first.cursor)
            expect(
                len(second.events) >= 2, f"poll after the cursor returned {len(second.events)} events, expected >= 2"
            )
            return f"{len(second.events)} events"
        finally:
            await r.close()

    return await _with_source(t, body)


async def events_multiplex(t: Target) -> str | None:
    async def body(src: str) -> str | None:
        a, b = await _opened(t, src), await _opened(t, src)
        try:
            for i in range(3):
                t.emit(live.event("m", i), src)
            for r in (a, b):
                await r.until(lambda r=r: len(r.named("m")) >= 3, t.options.timeout_s, "multiplex")  # type: ignore[misc]
            expect(_numbers(a, "m") == _numbers(b, "m") == [0, 1, 2], "two readers of one source saw different frames")
            return None
        finally:
            await a.close()
            await b.close()

    return await _with_source(t, body)


async def _flood(t: Target) -> dict[str, Any]:
    if "flood" in t.cache:
        return dict(t.cache["flood"])
    source = await t.source_id()
    if t.service is None:
        raise Skip("needs an in-process provider to emit frames")
    r = await _opened(t, source)
    n = max(1, int(t.options.flood_rate * t.options.flood_s))
    gap = t.options.flood_s / n
    lat: list[float] = []

    async def producer() -> float:
        loop = asyncio.get_running_loop()
        start = loop.time()
        for i in range(n):
            t.emit(live.event("f", i), source)
            await asyncio.sleep(gap)
        return loop.time() - start

    async def prober() -> None:
        loop = asyncio.get_running_loop()
        while not prod.done():
            t0 = loop.time()
            await t.client.health()
            lat.append(loop.time() - t0)
            await asyncio.sleep(0.01)

    prod = asyncio.ensure_future(producer())
    try:
        await asyncio.gather(prod, prober())
        await asyncio.sleep(0.2)
        got = len(r.named("f"))
        gaps = sum(1 for e in r.events if e.frame.type == "gap" or e.truncated)
    finally:
        await r.close()
    lat.sort()
    p95 = lat[min(len(lat) - 1, int(len(lat) * 0.95))] if lat else 0.0
    out = {"sent": n, "got": got, "gaps": gaps, "p95": p95, "producer_s": prod.result(), "probes": len(lat)}
    t.cache["flood"] = out
    return out


async def events_rate_caps(t: Target) -> str:
    f = await _flood(t)
    expect(f["producer_s"] < t.options.flood_s * 3 + 1, f"the producer was throttled: {f['producer_s']:.2f}s")
    expect(f["got"] <= f["sent"], f"more frames delivered ({f['got']}) than sent ({f['sent']})")
    return f"sent {f['sent']} in {f['producer_s']:.2f}s, delivered {f['got']}, gap marks {f['gaps']}"


async def events_control_latency(t: Target) -> str:
    f = await _flood(t)
    expect(f["probes"] > 0, "no control request completed during the flood")
    expect(f["p95"] < t.options.control_p95_s, f"control p95 {f['p95'] * 1000:.0f} ms under flood, bound 200 ms")
    return f"p95 {f['p95'] * 1000:.1f} ms over {f['probes']} requests"


async def events_terminated(t: Target) -> str | None:
    """Ending a source is announced in-band: the last frame is ``status`` ``ended`` (needs a second live source)."""
    index = await t.index(await t.sample_subject())
    if len(index.sources) < 2:
        raise Skip("needs a second live source (ending the only one would stop the flood checks)")
    if t.service is None:
        raise Skip("needs an in-process provider to emit frames")
    src = index.sources[-1].id
    r = await _opened(t, src)
    try:
        t.emit(live.event("last"), src)
        t.service.sources[src].end()
        await r.until(
            lambda: any(e.frame.type == "status" and _body(e).get("state") == "ended" for e in r.events),
            t.options.timeout_s,
            "end of source",
        )
        return "status ended"
    finally:
        await r.close()


async def live_replay_buffer(t: Target) -> str | None:
    """``replay: "buffer"`` delivers the frames emitted before the subscription, in order, then follows live."""

    async def body(src: str) -> str | None:
        for i in range(3):
            t.emit(live.event("early", i), src)
        r = Reader(t, src, extra={"replay": "buffer", "replay_id": uuid.uuid4().hex})
        try:
            await r.until(lambda: len(r.named("early")) >= 3, t.options.timeout_s, "replayed frames")
            t.emit(live.event("late", 0), src)
            await r.until(lambda: len(r.named("late")) >= 1, t.options.timeout_s, "live frame after replay")
            seen = [(_body(e)["name"], _body(e).get("data")) for e in r.events if e.frame.type == "event"]
            tail = [x for x in seen if x[0] in ("early", "late")]
            expect(tail[-4:] == [("early", 0), ("early", 1), ("early", 2), ("late", 0)], f"replay order {tail[-4:]}")
            expect(len(r.named("early")) == 3, "a replayed frame was delivered twice")
            return "buffer replayed, then live"
        finally:
            await r.close()

    return await _with_source(t, body)


async def subjects_source_status(t: Target) -> str | None:
    """The subject index carries the source's newest ``status`` frame as ``SourceInfo.status``."""

    async def body(src: str) -> str | None:
        subject = await t.sample_subject()
        state = f"probe-{uuid.uuid4().hex[:6]}"
        t.emit(live.status(state, "conformance"), src)
        info = next((s for s in (await t.index(subject)).sources if s.id == src), None)
        expect(info is not None, f"source {src!r} missing from the index")
        assert info is not None
        expect(info.status is not None and info.status.state == state, f"index status {info.status!r}, want {state!r}")
        return f"status {state}"

    return await _with_source(t, body)


EVENTS_CHECKS: CheckList = [  # order matters: terminated ends a source; the flood checks leave a backlog
    ("events.list", events_list),
    ("events.stream", events_stream),
    ("live.replay-buffer", live_replay_buffer),  # early: later checks leave a backlog the replay would drain slowly
    ("events.ordering", events_ordering),
    ("events.resume", events_resume),
    ("events.heartbeat", events_heartbeat),
    ("events.poll", events_poll),
    ("events.multiplex", events_multiplex),
    ("events.terminated", events_terminated),
    ("events.rate-caps", events_rate_caps),
    ("events.control-latency", events_control_latency),
    ("events.truncated-gap", events_truncated_gap),
    ("subjects.source-status", subjects_source_status),
]
