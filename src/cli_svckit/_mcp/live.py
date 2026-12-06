"""Live sources over the Events extension, plus the ``<tool>://live/{source}`` resources.

Event types:

* ``svckit.live.frame`` (args ``{source, frames?}``): every ``Source.emit`` becomes one occurrence whose ``data`` is a
  CloudEvents 1.0 object (type ``dev.svckit.live.<frame>``). One :class:`_Feed` (scheduler + pump) exists per
  distinct (source, frames) key while it has subscribers: the first subscriber attaches to the source (which runs
  the source's ``on_first``), the last one detaches (``on_last``).
* ``svckit.subject.sources`` (args ``{subject}`` or ``{pattern}``): the sources offered for a subject; an occurrence
  is published when that set (or a source's ``active`` flag) changes. A source that ended while it has a live
  subscriber is reported at once; providers that create a source late call ``notify_updated`` for the subject URI.
"""

from __future__ import annotations

import asyncio
import fnmatch
import json
import sys
import time
from collections.abc import Awaitable, Callable
from typing import TYPE_CHECKING, Any

from mcp.server.mcpserver.exceptions import ResourceNotFoundError
from mcp.server.mcpserver.resources.templates import ResourceSecurity

from cli_svckit._mcp.events import EventsError
from cli_svckit._mcp.events.server import canonical_key
from cli_svckit.api.types import Frame, FrameType
from cli_svckit.live import (
    CTRF_SPEC_VERSION,
    GENAI_SEMCONV_VERSION,
    FrameScheduler,
    Outgoing,
    Priority,
    Redactor,
    ctrf_report,
    enforce_size,
    gap,
    log_lines,
    redact,
    status,
    to_cloudevent,
)
from cli_svckit.subjects import match_subject, validate_subject

if TYPE_CHECKING:
    from cli_svckit._mcp.server import FeatureContext
    from cli_svckit.api.service import Source

FRAME_EVENT = "svckit.live.frame"
SOURCES_EVENT = "svckit.subject.sources"
DEFAULT_RATE = 20.0
KNOWN_FRAMES = [t.value for t in FrameType]

Sleep = Callable[[float], Awaitable[None]]


def _kind(frame: Frame) -> str:
    return frame.type.value if isinstance(frame.type, FrameType) else frame.type


def frame_key(args: dict[str, Any]) -> str:
    """Canonical key of ``svckit.live.frame`` arguments (validates their shape)."""
    source = args.get("source")
    frames = args.get("frames")
    if not isinstance(source, str) or not source:
        raise EventsError("svckit.live.frame needs a 'source' string")
    if frames is not None and (not isinstance(frames, list) or not all(isinstance(f, str) for f in frames)):
        raise EventsError("'frames' must be an array of strings")
    replay = args.get("replay")
    if replay not in (None, "none", "buffer"):
        raise EventsError("'replay' must be 'none' or 'buffer'")
    key: dict[str, Any] = {"source": source, "frames": sorted(set(frames or []))}
    if replay == "buffer":
        # a replaying subscriber must not share a feed (or its resume state) with another subscriber: the replay
        # is served when the feed is created, so each replaying stream carries its own 'replay_id' (client nonce)
        key["replay"] = "buffer"
        rid = args.get("replay_id")
        if rid is not None:
            if not isinstance(rid, str):
                raise EventsError("'replay_id' must be a string")
            key["replay_id"] = rid
    return canonical_key(key)


def sources_key(args: dict[str, Any]) -> str:
    """Canonical key of ``svckit.subject.sources`` arguments: exactly one of ``subject`` / ``pattern``."""
    subject, pattern = args.get("subject"), args.get("pattern")
    if (subject is None) == (pattern is None) or not isinstance(subject if pattern is None else pattern, str):
        raise EventsError("svckit.subject.sources needs exactly one of 'subject' or 'pattern' (a string)")
    return canonical_key({"subject": subject} if pattern is None else {"pattern": pattern})


class _Feed:
    """One (source, frame filter): listens to the source, schedules frames, publishes occurrences."""

    def __init__(
        self,
        live: _Live,
        key: str,
        source: Source,
        frames: frozenset[str],
        traceparent: str | None,
        replay: bool = False,
    ) -> None:
        self.live = live
        self.key = key
        self.source = source
        self.frames = frames
        self.traceparent = traceparent
        self.loop = asyncio.get_running_loop()
        self.scheduler = FrameScheduler(rate=live.rate, clock=live.clock)
        self.gaps = 0
        self._dirty = False
        self._mark_truncated = False
        self._pending: list[Frame | None] | None = None
        self._seen: dict[int, Frame] = {}  # snapshot frames by identity (the listener gets the same objects)
        resumed = key in live.last_ids
        self._replay(live.last_ids.get(key), resumed)
        self.task = self.loop.create_task(self.scheduler.run(self._write, sleep=live.sleep))
        if replay and not resumed:
            self._attach_with_buffer()
        else:
            self.detach = source.add_listener(self._on_frame)

    def _attach_with_buffer(self) -> None:
        """Replay the source buffer, then follow: attach first, then snapshot, and drop doubles by object identity.

        Frames emitted from other threads reach ``_accept`` through the loop (after this method returns), so every
        frame is either in the snapshot, or delivered once by the listener, or both (the double is skipped).
        """
        self._pending = []
        self.detach = self.source.add_listener(self._on_frame)
        frames, lost = self.source.frames_after(None)
        if lost:
            self._mark_truncated = True
            self.scheduler.put(gap(0, "frames dropped before the replay", time=self.live.wall()))
        for frame in frames:
            self._seen[id(frame)] = frame
            self._deliver(frame)
        pending, self._pending = self._pending, None
        for frame in pending:
            self._accept(frame)

    def _replay(self, last_id: str | None, resumed: bool) -> None:
        """After a gap with no subscriber: replay what the source buffered since the last published frame."""
        if not resumed or last_id is None:
            return
        frames, lost = self.source.frames_after(last_id)
        if lost:
            self._mark_truncated = True
            self.scheduler.put(gap(0, "frames missed while no subscriber", time=self.live.wall()))
        for frame in frames:
            self._accept(frame)

    def stop(self) -> None:
        self.detach()
        self.scheduler.close()
        self.task.cancel()

    # source listener: may run in any thread
    def _on_frame(self, frame: Frame | None) -> None:
        try:
            running = asyncio.get_running_loop()
        except RuntimeError:
            running = None
        if running is self.loop:
            self._accept(frame)
        else:
            self.loop.call_soon_threadsafe(self._accept, frame)

    def _accept(self, frame: Frame | None) -> None:
        if self._pending is not None:
            self._pending.append(frame)
            return
        if frame is not None and self._seen.pop(id(frame), None) is not None:
            return  # a double: already delivered from the snapshot (identity, so reused frame ids are not confused)
        self._deliver(frame)

    def _deliver(self, frame: Frame | None) -> None:
        if frame is None:
            frame = status("ended", id="end", time=self.live.wall())
            self.loop.call_soon(self.live.refresh)  # the sources event of subscribed subjects reports active=false
        else:
            kept = redact(frame, self.live.redactor)
            if kept is None or (self.frames and _kind(kept) not in self.frames):
                return
            frame = enforce_size(kept)
        self.scheduler.put(frame)
        if not self._dirty:
            self._dirty = True
            self.scheduler.put_resource(self.live.resource_uris(self.source.id))

    async def _write(self, out: Outgoing) -> None:
        if out.priority is Priority.RESOURCE:
            self._dirty = False
            for uri in out.payload:
                self.live.ctx.notify_updated(uri)
            return
        frame = out.frame
        if frame is None:
            return
        if frame.id is None:
            self.gaps += 1
            frame = Frame(frame.type, frame.data, time=frame.time or self.live.wall(), id=f"gap-{self.gaps}")
        doc = to_cloudevent(frame, self.source.id, self.traceparent)
        if out.truncated or (self._mark_truncated and frame.type != FrameType.GAP):
            doc["truncated"] = True
            self._mark_truncated = False
        if frame.id is not None and not str(frame.id).startswith("gap-") and frame.id != "end":
            self.live.last_ids[self.key] = frame.id
            while len(self.live.last_ids) > 1024:  # per-subscriber replay keys must not accumulate forever
                del self.live.last_ids[next(iter(self.live.last_ids))]
        self.live.events.publish(FRAME_EVENT, doc, key=self.key)


class _Live:
    def __init__(
        self,
        ctx: FeatureContext,
        events: Any,
        *,
        rate: float,
        clock: Callable[[], float],
        wall: Callable[[], float],
        sleep: Sleep,
        redactor: Redactor | None,
    ) -> None:
        self.ctx = ctx
        self.events = events
        self.rate = rate
        self.clock = clock
        self.wall = wall
        self.sleep = sleep
        self.redactor = redactor
        self.feeds: dict[str, _Feed] = {}
        self.last_ids: dict[str, str] = {}  # last source frame id published per key (survives on_last)
        self.source_keys: dict[str, dict[str, Any]] = {}
        self.fingerprints: dict[str, str] = {}
        self.prefix = f"{ctx.service.tool}://live/"
        self._tasks: set[asyncio.Task[None]] = set()
        self._running = False
        self._dirty = False

    def resource_uris(self, source: str) -> list[str]:
        base = f"{self.prefix}{source}"
        return [base, f"{base}/log", f"{base}/results"]

    # -- svckit.live.frame ------------------------------------------------------------------------------------
    def frame_on_first(self, key: str, args: dict[str, Any]) -> None:
        source = self.ctx.service.sources.get(args["source"])
        if source is None:
            raise EventsError(f"unknown live source: {args['source']}")
        from cli_svckit._mcp.server import current_trace

        trace = current_trace()
        feed = _Feed(
            self,
            key,
            source,
            frozenset(args.get("frames") or ()),
            trace.traceparent if trace else None,
            replay=args.get("replay") == "buffer",
        )
        self.feeds[key] = feed

    def frame_on_last(self, key: str, args: dict[str, Any]) -> None:
        feed = self.feeds.pop(key, None)
        if feed is not None:
            feed.stop()

    # -- svckit.subject.sources -------------------------------------------------------------------------------
    def served(self, args: dict[str, Any]) -> bool:
        service = self.ctx.service
        if "subject" in args:
            try:
                validate_subject(args["subject"])
            except ValueError:
                return False
            # no attrs: glob-only; pattern attrs are consumer-routing filters (see fanout/router.py)
            return bool(match_subject(args["subject"], service.subjects))
        return any(fnmatch.fnmatchcase(p.glob, args["pattern"]) or p.glob == args["pattern"] for p in service.subjects)

    async def sources_doc(self, args: dict[str, Any]) -> dict[str, Any]:
        service = self.ctx.service
        if not self.served(args):
            return {**args, "sources": []}
        handler = service.subject_index_handler
        if handler is not None and "subject" in args:
            found = await handler(args["subject"])
            infos = [i.to_json() for i in found.sources if i.id in service.sources]
            # the handler lists the source; its live state (e.g. active) comes from the source itself
            infos = [service.sources[i["id"]].info().to_json() for i in infos]
        else:
            infos = [s.info().to_json() for s in service.sources.values()]
        return {**args, "sources": infos}

    def refresh(self) -> None:
        """Publish the sources of every watched subject whose set changed since the last publish."""
        if self._running:
            self._dirty = True  # coalesce: the in-flight run goes again when it finishes
            return
        self._running = True
        task = asyncio.get_running_loop().create_task(self._refresh())
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def _refresh(self) -> None:
        try:
            while True:
                self._dirty = False
                await self._refresh_once()
                if not self._dirty:
                    return
        finally:
            self._running = False

    async def _refresh_once(self) -> None:
        for key, args in list(self.source_keys.items()):
            try:
                doc = await self.sources_doc(args)
            except Exception as exc:  # a failing handler must not stop the other subjects
                print(f"svckit: subject index handler failed: {exc!r}", file=sys.stderr)
                continue
            if key not in self.source_keys:
                continue
            fp = json.dumps(doc, sort_keys=True)
            if self.fingerprints.get(key) != fp:
                self.fingerprints[key] = fp
                self.events.publish(SOURCES_EVENT, doc, key=key)

    def sources_on_first(self, key: str, args: dict[str, Any]) -> None:
        self.source_keys[key] = dict(args)
        self.fingerprints.pop(key, None)
        asyncio.get_running_loop().call_soon(self.refresh)  # after the stream computed its start position

    def sources_on_last(self, key: str, args: dict[str, Any]) -> None:
        self.source_keys.pop(key, None)
        self.fingerprints.pop(key, None)

    def on_updated(self, uri: str) -> None:
        if self.source_keys and uri.startswith(f"{self.ctx.service.tool}://subject/"):
            self.refresh()


def install(
    ctx: FeatureContext,
    *,
    rate: float = DEFAULT_RATE,
    clock: Callable[[], float] = time.monotonic,
    wall: Callable[[], float] = time.time,
    sleep: Sleep = asyncio.sleep,
    redactor: Redactor | None = None,
) -> None:
    """Register the live event types and resources; needs the events feature (a no-op without it)."""
    events = getattr(ctx, "events", None)
    if events is None:
        return
    service = ctx.service
    live = _Live(
        ctx,
        events,
        rate=rate,
        clock=clock,
        wall=wall,
        sleep=sleep,
        redactor=redactor or getattr(service, "redactor", None),
    )
    events.register_type(
        FRAME_EVENT,
        input_schema={
            "type": "object",
            "properties": {"source": {"type": "string"}, "frames": {"type": "array", "items": {"type": "string"}}},
            "required": ["source"],
        },
        on_first=live.frame_on_first,
        on_last=live.frame_on_last,
        key_for=frame_key,
    )
    events.register_type(
        SOURCES_EVENT,
        input_schema={"type": "object", "properties": {"subject": {"type": "string"}, "pattern": {"type": "string"}}},
        on_first=live.sources_on_first,
        on_last=live.sources_on_last,
        key_for=sources_key,
    )
    ctx.add_resource_listener(live.on_updated)
    ctx.settings["live"] = {
        **ctx.settings.get("live", {}),
        "frames": KNOWN_FRAMES,
        "cloudevents": "1.0",
        "ctrf": CTRF_SPEC_VERSION,
        "genai": GENAI_SEMCONV_VERSION,
    }
    _install_resources(ctx, live)


def _install_resources(ctx: FeatureContext, live: _Live) -> None:
    mcp = ctx.mcp
    service = ctx.service
    security = ResourceSecurity(exempt_params={"source"})

    def find(source: str) -> Source:
        found = service.sources.get(source)
        if found is None:
            raise ResourceNotFoundError(f"no live source {source!r}")
        return found

    def frames_of(source: Source) -> list[Frame]:
        kept = (redact(f, live.redactor) for f in source.snapshot())
        return [f for f in kept if f is not None]

    @mcp.resource(
        f"{live.prefix}{{source}}",
        name="live-snapshot",
        title="Live source snapshot",
        description="Source info and its buffered frames; readable after the source ended.",
        mime_type="application/json",
        security=security,
    )
    async def snapshot(source: str) -> str:
        src = find(source)
        return json.dumps(
            {
                "source": src.info().to_json(),
                "dropped": src.dropped,
                "last_id": src.last_id,
                "frames": [f.to_json() for f in frames_of(src)],
            }
        )

    @mcp.resource(
        f"{live.prefix}{{source}}/log",
        name="live-log",
        title="Live source log tail",
        description="The last log lines of the source (one `SEVERITY body` per line).",
        mime_type="text/plain",
        security=security,
    )
    async def log_tail(source: str) -> str:
        return "\n".join(log_lines(frames_of(find(source)))) + "\n"

    @mcp.resource(
        f"{live.prefix}{{source}}/results",
        name="live-results",
        title="Live source test results",
        description="CTRF 0.3.0 summary of the test frames of the source.",
        mime_type="application/json",
        security=security,
    )
    async def results(source: str) -> str:
        return json.dumps(ctrf_report(frames_of(find(source)), tool=service.tool))


__all__ = ["FRAME_EVENT", "SOURCES_EVENT", "frame_key", "install", "sources_key"]
