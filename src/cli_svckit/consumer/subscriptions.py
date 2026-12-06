"""One shared ``listen`` per connection, fanned out to per-URI async iterators."""

from __future__ import annotations

import asyncio
from collections import deque
from collections.abc import AsyncGenerator, AsyncIterator, Awaitable, Callable, Sequence
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass
from typing import Literal

Listen = Callable[[Sequence[str]], AbstractAsyncContextManager[AsyncIterator[str]]]
"""Opens one update stream for the given concrete URIs; yields the URI of every update."""

Sleep = Callable[[float], Awaitable[None]]


@dataclass(frozen=True)
class SubjectUpdate:
    """A signal that something about a subject changed: refetch via ``read``/``index``. Carries no payload.

    ``kind`` is ``"index"`` (the subject index; also sent once when the watch starts and after a reconnect),
    ``"resource"`` (resource ``name`` changed) or ``"sources"`` (a live source was added, ended or pruned).
    ``rev`` counts the updates of one watch, starting at 1.
    """

    kind: Literal["index", "resource", "sources"]
    name: str | None
    rev: int


class _Mailbox:
    """Bounded queue of 'something changed' signals: when full the oldest is dropped (updates coalesce)."""

    def __init__(self, size: int) -> None:
        self._items: deque[str] = deque(maxlen=size)
        self._ready = asyncio.Event()

    def put(self, item: str) -> None:
        self._items.append(item)
        self._ready.set()

    async def get(self) -> str:
        while not self._items:
            self._ready.clear()
            await self._ready.wait()
        return self._items.popleft()


class SubscriptionManager:
    """Keeps a single update stream open for every watched URI and fans updates out to watchers.

    ``watch(uri)`` yields ``uri`` once the stream covers it (read the resource then), again on every update, and
    again after a lost stream was re-opened (updates are not replayed, so re-read). The stream is re-opened when
    the set of watched URIs changes and, with exponential backoff (``sleep`` is injectable), after a failure.
    """

    def __init__(
        self,
        listen: Listen,
        *,
        sleep: Sleep = asyncio.sleep,
        queue_size: int = 64,
        base_delay: float = 0.5,
        max_delay: float = 30.0,
    ) -> None:
        self._listen, self._sleep, self._size = listen, sleep, queue_size
        self._base, self._max = base_delay, max_delay
        self._boxes: dict[str, list[_Mailbox]] = {}
        self._listening: frozenset[str] = frozenset()
        self._acked = asyncio.Event()
        self._changed = asyncio.Event()
        self._task: asyncio.Task[None] | None = None
        self.relistens = 0

    @property
    def uris(self) -> tuple[str, ...]:
        """URIs currently watched."""
        return tuple(sorted(self._boxes))

    async def watch(self, uri: str) -> AsyncGenerator[str, None]:
        """Yield ``uri`` now (once covered by the stream) and after every change."""
        box = _Mailbox(self._size)
        self._boxes.setdefault(uri, []).append(box)
        self._changed.set()
        if self._task is None or self._task.done():
            self._task = asyncio.create_task(self._run())
        try:
            while uri not in self._listening:
                self._acked.clear()
                await self._acked.wait()
            yield uri
            while True:
                yield await box.get()
        finally:
            boxes = self._boxes.get(uri, [])
            if box in boxes:
                boxes.remove(box)
            if not boxes:
                self._boxes.pop(uri, None)
                self._changed.set()

    def _dispatch(self, uri: str) -> None:
        for box in list(self._boxes.get(uri, ())):
            box.put(uri)

    def _resync(self) -> None:
        for uri in list(self._boxes):
            self._dispatch(uri)

    async def _pump(self, events: AsyncIterator[str]) -> bool:
        """Dispatch updates until the URI set changes (True) or the stream ends (False)."""
        while True:
            nxt = asyncio.ensure_future(events.__anext__())
            chg = asyncio.ensure_future(self._changed.wait())
            try:
                await asyncio.wait({nxt, chg}, return_when=asyncio.FIRST_COMPLETED)
            except BaseException:  # cancelled: retrieve both so no "exception was never retrieved" is logged
                nxt.cancel()
                chg.cancel()
                await asyncio.gather(nxt, chg, return_exceptions=True)
                raise
            if nxt.done():
                chg.cancel()
                try:
                    self._dispatch(nxt.result())
                except StopAsyncIteration:
                    return False
                continue
            nxt.cancel()
            await asyncio.gather(nxt, return_exceptions=True)
            return True

    async def _run(self) -> None:
        attempt = 0
        resync = False
        while self._boxes:
            uris = sorted(self._boxes)
            self._changed.clear()
            try:
                async with self._listen(uris) as events:
                    self._listening = frozenset(uris)
                    self._acked.set()
                    if resync:
                        self.relistens += 1
                        self._resync()
                        resync = False
                    attempt = 0
                    if await self._pump(events):
                        continue
            except asyncio.CancelledError:
                raise
            except Exception:
                pass
            finally:
                self._listening = frozenset()
            resync = True
            if not self._boxes:
                return
            await self._sleep(min(self._max, self._base * 2**attempt))
            attempt += 1

    async def aclose(self) -> None:
        """Stop the stream; watchers are left to be closed by their consumers."""
        task, self._task = self._task, None
        if task is not None:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        self._listening = frozenset()


__all__ = ["SubjectUpdate", "SubscriptionManager"]
