"""Relay: many downstream subscribers share ONE upstream live stream per source."""

from __future__ import annotations

import asyncio
import contextlib
import json
from collections import deque
from collections.abc import AsyncIterator
from types import TracebackType
from typing import Any, Literal, cast

from cli_svckit.api.client import ServiceClient, Unavailable
from cli_svckit.api.types import Frame, FrameType, LiveEvent, ResumeToken

from ._clock import Clock, SystemClock


class RelayFull(Unavailable):
    """The relay refused a subscription: too many sources or subscribers."""


class Subscription:
    """One downstream reader of a source: an async iterator of :class:`LiveEvent` with its own bounded queue.

    When the reader is slower than the source the oldest queued events are dropped and a synthetic ``gap`` frame
    (``truncated=True``) is delivered in their place; other subscribers and the upstream are never affected.
    """

    def __init__(self, relay: Relay, source: str, queue_size: int) -> None:
        self._relay = relay
        self.source = source
        self._limit = queue_size
        self._queue: deque[LiveEvent] = deque()
        self._wake = asyncio.Event()
        self._dropped = 0
        self._last_dropped: ResumeToken | None = None
        self._closed = False
        self._ended = False

    # -- producer side (called by the relay, never blocks) --
    def _push(self, event: LiveEvent) -> None:
        if self._closed:
            return
        if len(self._queue) >= self._limit:
            old = self._queue.popleft()
            self._dropped += 1
            self._last_dropped = old.resume
        self._queue.append(event)
        self._wake.set()

    def _mark_gap(self) -> None:
        self._dropped += 1
        self._wake.set()

    def _end(self) -> None:
        self._ended = True
        self._wake.set()

    # -- consumer side --
    def __aiter__(self) -> Subscription:
        return self

    async def __anext__(self) -> LiveEvent:
        while True:
            if self._dropped:
                count, self._dropped = self._dropped, 0
                token = self._last_dropped or (self._queue[0].resume if self._queue else ResumeToken(""))
                frame = Frame(FrameType.GAP, {"reason": "slow-subscriber", "dropped": count})
                return LiveEvent(self.source, frame, token, truncated=True)
            if self._queue:
                return self._queue.popleft()
            if self._closed or self._ended:
                raise StopAsyncIteration
            self._wake.clear()
            await self._wake.wait()

    async def aclose(self) -> None:
        """Leave the relay; the upstream closes after the grace period when this was the last subscriber."""
        if self._closed:
            return
        self._closed = True
        self._wake.set()
        self._relay._leave(self)

    async def __aenter__(self) -> Subscription:
        return self

    async def __aexit__(
        self, exc_type: type[BaseException] | None, exc: BaseException | None, tb: TracebackType | None
    ) -> None:
        await self.aclose()


class _Source:
    def __init__(self, replay: int) -> None:
        self.buffer: deque[LiveEvent] = deque(maxlen=replay)
        self.last: ResumeToken | None = None
        self.subs: set[Subscription] = set()
        self.task: asyncio.Task[None] | None = None
        self.closer: asyncio.Task[None] | None = None
        self.error: BaseException | None = None


class Relay:
    """Fan one upstream ``client.live(source)`` out to any number of subscribers.

    Late joiners get the last ``replay`` events, then live ones. The upstream starts with the first subscriber and
    is closed ``grace`` seconds (of ``clock``) after the last one leaves. With ``upstream_replay="buffer"`` a new
    upstream (no resume cursor) starts with the provider's buffered frames instead of "now".
    """

    def __init__(
        self,
        client: ServiceClient,
        *,
        replay: int = 50,
        queue_size: int = 256,
        grace: float = 5.0,
        max_sources: int = 64,
        max_subscribers: int = 1024,
        clock: Clock | None = None,
        upstream_replay: Literal["none", "buffer"] = "none",
    ) -> None:
        if replay < 0 or queue_size < 1:
            raise ValueError("replay must be >= 0 and queue_size >= 1")
        self._client = client
        self._replay = replay
        self._upstream_replay = upstream_replay
        self._queue_size = queue_size
        self._grace = grace
        self._max_sources = max_sources
        self._max_subscribers = max_subscribers
        self._clock: Clock = clock or SystemClock()
        self._sources: dict[str, _Source] = {}
        self._count = 0

    @property
    def upstream_count(self) -> int:
        """Number of sources with a running upstream stream."""
        return sum(1 for s in self._sources.values() if s.task is not None and not s.task.done())

    def subscriber_count(self, source: str | None = None) -> int:
        """Subscribers of ``source``, or of all sources."""
        if source is None:
            return self._count
        state = self._sources.get(source)
        return len(state.subs) if state else 0

    def subscribe(self, source: str, *, resume: ResumeToken | None = None) -> Subscription:
        """Join ``source``. With ``resume``, replay only events after that token (a gap when it is unknown).

        Raises :class:`RelayFull` when a cap is reached.
        """
        state = self._sources.get(source)
        if state is None:
            if len(self._sources) >= self._max_sources:
                raise RelayFull(f"relay already serves {self._max_sources} sources")
        if self._count >= self._max_subscribers:
            raise RelayFull(f"relay already has {self._max_subscribers} subscribers")
        if state is None:
            state = self._sources[source] = _Source(self._replay)
        if state.closer is not None:
            state.closer.cancel()
            state.closer = None
        sub = Subscription(self, source, self._queue_size)
        if resume is None:
            for ev in state.buffer:
                sub._push(ev)
        else:
            tokens = [e.resume for e in state.buffer]
            if resume in tokens:
                for ev in list(state.buffer)[tokens.index(resume) + 1 :]:
                    sub._push(ev)
            else:
                if state.buffer:
                    sub._mark_gap()
                    sub._last_dropped = resume
                for ev in state.buffer:
                    sub._push(ev)
        state.subs.add(sub)
        self._count += 1
        if state.task is None:
            start = resume if (resume is not None and not state.buffer) else state.last
            state.task = asyncio.get_running_loop().create_task(self._pump(source, state, start))
        return sub

    async def _pump(self, source: str, state: _Source, resume: ResumeToken | None) -> None:
        if self._upstream_replay == "buffer" and resume is None:
            # only a fresh upstream asks for the provider buffer; a resumed one continues from its cursor
            try:
                stream = cast(Any, self._client).live(source, resume=resume, replay="buffer")
            except TypeError:  # a client without the replay option: start at "now"
                stream = self._client.live(source, resume=resume)
        else:
            stream = self._client.live(source, resume=resume)
        try:
            async for ev in stream:
                state.buffer.append(ev)
                state.last = ev.resume
                for sub in tuple(state.subs):
                    sub._push(ev)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - isolate upstream failure from subscribers
            state.error = exc
        finally:
            closer = getattr(stream, "aclose", None)
            if closer is not None:
                with contextlib.suppress(Exception):
                    await closer()
        # upstream ended on its own: finish subscribers and forget the source so a new one restarts it
        if self._sources.get(source) is state:
            del self._sources[source]
        for sub in tuple(state.subs):
            sub._end()

    def _leave(self, sub: Subscription) -> None:
        state = self._sources.get(sub.source)
        if state is None or sub not in state.subs:
            return
        state.subs.discard(sub)
        self._count -= 1
        if not state.subs and state.closer is None:
            state.closer = asyncio.get_running_loop().create_task(self._close_later(sub.source, state))

    async def _close_later(self, source: str, state: _Source) -> None:
        await self._clock.sleep(self._grace)
        if state.subs:
            return
        state.closer = None
        if self._sources.get(source) is state:
            del self._sources[source]
        if state.task is not None:
            state.task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await state.task

    async def aclose(self) -> None:
        """Close every subscription and upstream stream."""
        for source, state in list(self._sources.items()):
            for sub in tuple(state.subs):
                sub._end()
                state.subs.discard(sub)
                self._count -= 1
            for task in (state.closer, state.task):
                if task is not None:
                    task.cancel()
                    with contextlib.suppress(asyncio.CancelledError, Exception):
                        await task
            self._sources.pop(source, None)

    def sse_bytes(self, subscription: Subscription, *, heartbeat: float = 15.0) -> AsyncIterator[bytes]:
        """SSE byte stream (``text/event-stream``) for ``subscription``; see :func:`sse_bytes`."""
        return sse_bytes(subscription, heartbeat=heartbeat, clock=self._clock)

    def sse(
        self, source: str, *, last_event_id: str | None = None, heartbeat: float = 15.0
    ) -> AsyncIterator[bytes]:
        """Subscribe to ``source`` and return its SSE byte stream (``last_event_id`` = the resume token)."""
        token = ResumeToken(last_event_id) if last_event_id else None
        return sse_bytes(self.subscribe(source, resume=token), heartbeat=heartbeat, clock=self._clock)


def encode_sse(event: LiveEvent) -> bytes:
    """One ``text/event-stream`` message: ``id`` = resume token, ``event`` = frame type, ``data`` = JSON."""
    kind = event.frame.type.value if isinstance(event.frame.type, FrameType) else str(event.frame.type)
    kind = kind.replace("\r", " ").replace("\n", " ")
    payload = json.dumps(
        {"source": event.source, "frame": event.frame.to_json(), "truncated": event.truncated},
        separators=(",", ":"),
    )
    return f"id: {event.resume}\nevent: {kind}\ndata: {payload}\n\n".encode()


async def sse_bytes(
    subscription: Subscription, *, heartbeat: float = 15.0, clock: Clock | None = None
) -> AsyncIterator[bytes]:
    """Yield SSE messages for ``subscription``, plus ``: heartbeat`` comments every ``heartbeat`` idle seconds.

    Closes the subscription when the consumer stops iterating (e.g. the web client disconnected).
    """
    clk = clock or SystemClock()
    nxt: asyncio.Task[LiveEvent] | None = None
    try:
        while True:
            if nxt is None:
                nxt = asyncio.ensure_future(subscription.__anext__())
            timer = asyncio.ensure_future(clk.sleep(heartbeat))
            try:
                await asyncio.wait({nxt, timer}, return_when=asyncio.FIRST_COMPLETED)
            finally:
                timer.cancel()
            if not nxt.done():
                yield b": heartbeat\n\n"
                continue
            task, nxt = nxt, None
            try:
                event = task.result()
            except StopAsyncIteration:
                return
            yield encode_sse(event)
    finally:
        if nxt is not None:
            nxt.cancel()
        await subscription.aclose()
