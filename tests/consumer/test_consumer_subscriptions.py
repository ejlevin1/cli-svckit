"""SubscriptionManager: one listen, fan-out, add/remove, re-listen after loss, bounded queues (all fakes)."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Sequence
from contextlib import asynccontextmanager
from typing import Any

import pytest

from cli_svckit.consumer import SubscriptionManager


async def settle(n: int = 30) -> None:
    for _ in range(n):
        await asyncio.sleep(0)


class FakeListen:
    """Scripted ``listen``: each open stream is a queue the test feeds; ``fail`` ends the stream with an error."""

    def __init__(self, fail_opens: int = 0) -> None:
        self.opened: list[list[str]] = []
        self.queues: list[asyncio.Queue[Any]] = []
        self.fail_opens = fail_opens

    @asynccontextmanager
    async def __call__(self, uris: Sequence[str]) -> AsyncIterator[AsyncIterator[str]]:
        if self.fail_opens:
            self.fail_opens -= 1
            raise ConnectionError("down")
        queue: asyncio.Queue[Any] = asyncio.Queue()
        self.opened.append(list(uris))
        self.queues.append(queue)

        async def events() -> AsyncIterator[str]:
            while True:
                item = await queue.get()
                if isinstance(item, Exception):
                    raise item
                if item is None:
                    return
                yield item

        yield events()

    def send(self, uri: str, index: int = -1) -> None:
        self.queues[index].put_nowait(uri)


class Clock:
    def __init__(self) -> None:
        self.sleeps: list[float] = []

    async def sleep(self, delay: float) -> None:
        self.sleeps.append(delay)
        await asyncio.sleep(0)


async def next_item(it: Any) -> str:
    return await asyncio.wait_for(it.__anext__(), 2)  # type: ignore[no-any-return]


async def test_initial_then_updates_fan_out() -> None:
    listen = FakeListen()
    mgr = SubscriptionManager(listen, sleep=Clock().sleep)
    a, b = mgr.watch("svc://health"), mgr.watch("svc://health")
    assert await next_item(a) == "svc://health" and await next_item(b) == "svc://health"
    listen.send("svc://health")
    assert await next_item(a) == "svc://health" and await next_item(b) == "svc://health"
    await a.aclose()  # type: ignore[attr-defined]
    await b.aclose()  # type: ignore[attr-defined]
    await mgr.aclose()


async def test_adding_and_removing_uris_reopens_listen() -> None:
    listen = FakeListen()
    mgr = SubscriptionManager(listen, sleep=Clock().sleep)
    a = mgr.watch("svc://health")
    await next_item(a)
    b = mgr.watch("svc://ops/o1")
    await next_item(b)
    assert listen.opened[0] == ["svc://health"] and listen.opened[-1] == ["svc://health", "svc://ops/o1"]
    listen.send("svc://ops/o1")
    assert await next_item(b) == "svc://ops/o1"
    await b.aclose()  # type: ignore[attr-defined]
    await settle()
    assert listen.opened[-1] == ["svc://health"]
    await a.aclose()  # type: ignore[attr-defined]
    await mgr.aclose()


async def test_relisten_after_loss_resyncs_watchers() -> None:
    clock = Clock()
    listen = FakeListen()
    mgr = SubscriptionManager(listen, sleep=clock.sleep, base_delay=1.0)
    a = mgr.watch("svc://health")
    await next_item(a)
    listen.queues[0].put_nowait(ConnectionError("lost"))
    assert await next_item(a) == "svc://health"  # resync signal after the new listen is up
    assert len(listen.opened) == 2 and listen.opened[1] == ["svc://health"]
    assert clock.sleeps == [1.0] and mgr.relistens == 1
    listen.send("svc://health")
    assert await next_item(a) == "svc://health"
    await a.aclose()  # type: ignore[attr-defined]
    await mgr.aclose()


async def test_graceful_server_close_relistens() -> None:
    listen = FakeListen()
    mgr = SubscriptionManager(listen, sleep=Clock().sleep)
    a = mgr.watch("svc://health")
    await next_item(a)
    listen.queues[0].put_nowait(None)
    assert await next_item(a) == "svc://health"
    assert len(listen.opened) == 2
    await a.aclose()  # type: ignore[attr-defined]
    await mgr.aclose()


async def test_failed_open_backs_off_exponentially() -> None:
    clock = Clock()
    listen = FakeListen(fail_opens=3)
    mgr = SubscriptionManager(listen, sleep=clock.sleep, base_delay=0.5, max_delay=1.5)
    a = mgr.watch("svc://health")
    assert await next_item(a) == "svc://health"
    assert clock.sleeps == [0.5, 1.0, 1.5]
    await a.aclose()  # type: ignore[attr-defined]
    await mgr.aclose()


async def test_queue_is_bounded_and_coalesces() -> None:
    listen = FakeListen()
    mgr = SubscriptionManager(listen, sleep=Clock().sleep, queue_size=2)
    a = mgr.watch("svc://health")
    await next_item(a)
    for _ in range(50):
        listen.send("svc://health")
    await settle()
    box = mgr._boxes["svc://health"][0]  # noqa: SLF001
    assert len(box._items) == 2  # noqa: SLF001
    await a.aclose()  # type: ignore[attr-defined]
    await mgr.aclose()


async def test_closing_last_watcher_stops_listening() -> None:
    listen = FakeListen()
    mgr = SubscriptionManager(listen, sleep=Clock().sleep)
    a = mgr.watch("svc://health")
    await next_item(a)
    await a.aclose()  # type: ignore[attr-defined]
    await settle()
    assert mgr.uris == () and mgr._task is not None and mgr._task.done()  # noqa: SLF001
    await mgr.aclose()


@pytest.mark.parametrize("uri", ["svc://health", "svc://ops/x"])
async def test_updates_for_other_uris_are_not_delivered(uri: str) -> None:
    listen = FakeListen()
    mgr = SubscriptionManager(listen, sleep=Clock().sleep)
    a = mgr.watch(uri)
    await next_item(a)
    listen.send("svc://other")
    await settle()
    assert not mgr._boxes[uri][0]._items  # noqa: SLF001
    await a.aclose()  # type: ignore[attr-defined]
    await mgr.aclose()
