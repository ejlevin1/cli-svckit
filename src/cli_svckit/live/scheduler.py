"""Writer-side overload control for one live subscription.

Priorities (normative): control responses > resource notifications > events. Events pass a token bucket
(default 20/s; consecutive ``log`` frames are batched into one), wait in a bounded queue, and on overflow are
coalesced (``progress``/``status``: the newest replaces the queued one) or the oldest is dropped; the next
delivered event then carries ``truncated`` and is preceded by a ``gap`` frame. :meth:`FrameScheduler.put` never
blocks the producer. The clock is injectable, so tests run in fake time.
"""

from __future__ import annotations

import asyncio
import contextlib
import time
from collections import deque
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, replace
from enum import IntEnum
from typing import Any

from cli_svckit.api.types import Frame, FrameType

from .frames import MAX_FRAME_BYTES, encoded_size, gap

COALESCE_TYPES = frozenset({FrameType.PROGRESS.value, FrameType.STATUS.value})


class Priority(IntEnum):
    """Lower value is served first."""

    CONTROL = 0
    RESOURCE = 1
    EVENT = 2


@dataclass(frozen=True)
class Outgoing:
    """One item ready to be written: an event ``frame``, or an opaque control/resource ``payload``."""

    priority: Priority
    frame: Frame | None = None
    payload: Any = None
    truncated: bool = False


def _kind(frame: Frame) -> str:
    return frame.type.value if isinstance(frame.type, FrameType) else frame.type


class FrameScheduler:
    """Priority queue + token bucket + overflow policy for one subscription."""

    def __init__(
        self,
        *,
        rate: float = 20.0,
        burst: float | None = None,
        max_queue: int = 256,
        clock: Callable[[], float] = time.monotonic,
        max_log_batch: int = 100,
        max_bytes: int = MAX_FRAME_BYTES,
    ) -> None:
        if rate <= 0 or max_queue < 1 or max_log_batch < 1:
            raise ValueError("rate, max_queue and max_log_batch must be positive")
        self.rate = rate
        self.burst = max(1.0, burst if burst is not None else rate)
        self.max_queue = max_queue
        self.max_log_batch = max_log_batch
        self.max_bytes = max_bytes
        self._clock = clock
        self._tokens = self.burst
        self._stamp = clock()
        self._events: deque[Frame] = deque()
        self._other: deque[Outgoing] = deque()  # control then resource, kept sorted by priority
        self._dropped = 0
        self._truncated = False
        self.coalesced = 0
        self.total_dropped = 0
        self.write_timeouts = 0
        self._wake = asyncio.Event()
        self._closed = False

    # -- producer side (never blocks) --------------------------------------------------------------------------
    def put(self, frame: Frame) -> None:
        """Queue an event frame."""
        if len(self._events) >= self.max_queue and not self._coalesce(frame):
            self._events.popleft()
            self._dropped += 1
            self.total_dropped += 1
            self._truncated = True
            self._events.append(frame)
        elif len(self._events) < self.max_queue:
            self._events.append(frame)
        self._wake.set()

    def _coalesce(self, frame: Frame) -> bool:
        kind = _kind(frame)
        if kind not in COALESCE_TYPES:
            return False
        for i in range(len(self._events) - 1, -1, -1):
            if _kind(self._events[i]) == kind:
                self._events[i] = frame
                self.coalesced += 1
                return True
        return False

    def put_control(self, payload: Any) -> None:
        """Queue a control response: served before everything, exempt from the bucket."""
        self._put_other(Outgoing(Priority.CONTROL, payload=payload))

    def put_resource(self, payload: Any) -> None:
        """Queue a resource notification: served after control, before events, exempt from the bucket."""
        self._put_other(Outgoing(Priority.RESOURCE, payload=payload))

    def _put_other(self, item: Outgoing) -> None:
        if item.priority is Priority.CONTROL:
            idx = sum(1 for o in self._other if o.priority is Priority.CONTROL)
            self._other.insert(idx, item)
        else:
            self._other.append(item)
        self._wake.set()

    def __len__(self) -> int:
        return len(self._events) + len(self._other)

    @property
    def pending_dropped(self) -> int:
        """Events dropped since the last ``gap`` frame was issued."""
        return self._dropped

    # -- consumer side -----------------------------------------------------------------------------------------
    def _refill(self) -> None:
        now = self._clock()
        self._tokens = min(self.burst, self._tokens + max(0.0, now - self._stamp) * self.rate)
        self._stamp = now

    def ready(self) -> list[Outgoing]:
        """Pop everything that may be written now, in priority order."""
        out: list[Outgoing] = list(self._other)
        self._other.clear()
        self._refill()
        while self._events and self._tokens >= 1.0:
            self._tokens -= 1.0
            frame = self._events.popleft()
            if _kind(frame) == FrameType.LOG.value:
                frame = self._batch_logs(frame)
            truncated = self._truncated
            if self._dropped:
                out.append(Outgoing(Priority.EVENT, gap(self._dropped, "queue overflow", time=frame.time)))
                self._dropped = 0
            self._truncated = False
            out.append(Outgoing(Priority.EVENT, frame, truncated=truncated))
        return out

    def _batch_logs(self, first: Frame) -> Frame:
        def records(f: Frame) -> list[Any]:
            data = f.data
            recs = data.get("records") if isinstance(data, dict) else None
            return list(recs) if isinstance(recs, list) else []

        merged = records(first)
        merged_frame = first
        while (
            self._events
            and _kind(self._events[0]) == FrameType.LOG.value
            and len(merged) + len(records(self._events[0])) <= self.max_log_batch
        ):
            nxt = self._events[0]
            cand = replace(merged_frame, data={"records": merged + records(nxt)})
            if encoded_size(cand) > self.max_bytes:
                break
            self._events.popleft()
            merged = merged + records(nxt)
            merged_frame = cand
        return merged_frame

    def next_delay(self) -> float | None:
        """Seconds until :meth:`ready` yields something; ``None`` when nothing is queued."""
        if self._other:
            return 0.0
        if not self._events:
            return None
        self._refill()
        return 0.0 if self._tokens >= 1.0 else (1.0 - self._tokens) / self.rate

    # -- async driver ------------------------------------------------------------------------------------------
    def close(self) -> None:
        """Stop :meth:`run`."""
        self._closed = True
        self._wake.set()

    async def run(
        self,
        write: Callable[[Outgoing], Awaitable[None]],
        *,
        write_timeout: float = 5.0,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        """Write queued items until :meth:`close`. A write slower than ``write_timeout`` is abandoned (the item is
        counted in ``write_timeouts`` and, for an event, reported later as a ``gap``); the loop never blocks the
        producer, which only calls :meth:`put`."""
        while not self._closed:
            delay = self.next_delay()
            if delay is None:
                self._wake.clear()
                if self._closed:
                    break
                await self._wake.wait()
                continue
            if delay > 0:
                self._wake.clear()
                waiter = asyncio.ensure_future(self._wake.wait())
                napper = asyncio.ensure_future(sleep(delay))
                try:
                    await asyncio.wait({waiter, napper}, return_when=asyncio.FIRST_COMPLETED)
                finally:
                    for t in (waiter, napper):
                        t.cancel()
                    for t in (waiter, napper):
                        with contextlib.suppress(asyncio.CancelledError):
                            await t
                continue
            for item in self.ready():
                try:
                    await asyncio.wait_for(write(item), write_timeout)
                except TimeoutError:
                    self.write_timeouts += 1
                    if item.priority is Priority.EVENT and item.frame is not None and item.frame.type != "gap":
                        self._dropped += 1
                        self.total_dropped += 1
                        self._truncated = True
