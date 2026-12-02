"""SubjectRouter: matching, parallel timeouts, provenance, cache."""

from __future__ import annotations

import asyncio
from typing import Any

from cli_svckit.api.client import NotFound
from cli_svckit.api.types import ResourceSpec, SourceInfo, SubjectIndex, SubjectPattern
from cli_svckit.fanout import Provider, SubjectRouter


class FakeClock:
    def __init__(self) -> None:
        self.t = 0.0
        self.waiters: list[tuple[float, asyncio.Future[None]]] = []

    def now(self) -> float:
        return self.t

    async def sleep(self, seconds: float) -> None:
        fut: asyncio.Future[None] = asyncio.get_running_loop().create_future()
        self.waiters.append((self.t + seconds, fut))
        await fut

    async def advance(self, seconds: float) -> None:
        self.t += seconds
        for item in list(self.waiters):
            if item[0] <= self.t:
                self.waiters.remove(item)
                if not item[1].done():
                    item[1].set_result(None)
        await settle()


async def settle() -> None:
    for _ in range(10):
        await asyncio.sleep(0)


class FakeIndexClient:
    def __init__(self, index: SubjectIndex | None = None, *, error: Exception | None = None, hang: bool = False):
        self.calls: list[str] = []
        self._index, self._error, self._hang = index, error, hang

    async def index(self, subject: str) -> SubjectIndex:
        self.calls.append(subject)
        if self._hang:
            await asyncio.Event().wait()
        if self._error:
            raise self._error
        return self._index or SubjectIndex(subject)


def idx(subject: str, res: str, src: str | None = None) -> SubjectIndex:
    return SubjectIndex(
        subject,
        (ResourceSpec(res, res, "text/plain"),),
        (SourceInfo(src, src, ("event",), True),) if src else (),
    )


S = "example:host/alice"


def provider(client: FakeIndexClient, glob: str = "example:*", **kw: Any) -> Provider:
    return Provider(client, [SubjectPattern(glob)], **kw)  # type: ignore[arg-type]


def router(providers: dict[str, Provider], **kw: Any) -> SubjectRouter:
    kw.setdefault("clock", FakeClock())
    return SubjectRouter(providers, **kw)


async def test_non_matching_provider_gets_zero_calls_and_provenance() -> None:
    a, b = FakeIndexClient(idx(S, "log", "live")), FakeIndexClient(idx(S, "x"))
    out = await router({"a": provider(a), "b": provider(b, "other:*")}).index(S)
    assert b.calls == [] and a.calls == [S]
    assert out.queried == ("a",)
    assert [(r.provider, r.spec.name) for r in out.resources] == [("a", "log")]
    assert [(s.provider, s.info.id) for s in out.sources] == [("a", "live")]


async def test_unknown_subject_is_empty() -> None:
    out = await router({"a": provider(FakeIndexClient(), "nomatch:*")}).index(S)
    assert out.resources == () and out.errors == {}


async def test_merge_and_error_isolation() -> None:
    ok = FakeIndexClient(idx(S, "r1"))
    bad = FakeIndexClient(error=RuntimeError("boom"))
    gone = FakeIndexClient(error=NotFound("nope"))
    out = await router({"ok": provider(ok), "bad": provider(bad), "gone": provider(gone)}).index(S)
    assert [r.provider for r in out.resources] == ["ok"]
    assert list(out.errors) == ["bad"] and "boom" in out.errors["bad"]


async def test_parallel_timeout_isolation() -> None:
    clock = FakeClock()
    slow, fast = FakeIndexClient(hang=True), FakeIndexClient(idx(S, "r"))
    r = router({"slow": provider(slow), "fast": provider(fast)}, timeout=2, clock=clock)
    task = asyncio.ensure_future(r.index(S))
    await settle()
    assert slow.calls == [S] and fast.calls == [S]  # both started before either finished
    assert not task.done()
    await clock.advance(3)
    out = await asyncio.wait_for(task, 1)
    assert [x.provider for x in out.resources] == ["fast"]
    assert "timeout" in out.errors["slow"]


async def test_cache_hit_expiry_and_errors_not_cached() -> None:
    clock = FakeClock()
    a = FakeIndexClient(idx(S, "r"))
    bad = FakeIndexClient(error=RuntimeError("x"))
    r = router({"a": provider(a), "bad": provider(bad)}, ttl_ms=1000, clock=clock)
    await r.index(S)
    await r.index(S)
    assert len(a.calls) == 1 and len(bad.calls) == 2
    await clock.advance(1.5)
    await r.index(S)
    assert len(a.calls) == 2
    r.invalidate(S)
    await r.index(S)
    assert len(a.calls) == 3


async def test_per_provider_ttl_zero_disables_cache() -> None:
    a = FakeIndexClient(idx(S, "r"))
    r = router({"a": provider(a, ttl_ms=0)})
    await r.index(S)
    await r.index(S)
    assert len(a.calls) == 2
