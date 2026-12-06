"""SubjectRouter: ask only the providers whose patterns match a subject, in parallel, and merge the answers."""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import AsyncIterator, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Literal

from cli_svckit.api.client import NotFound, ServiceClient
from cli_svckit.api.types import JSON, ResourceSpec, SourceInfo, SubjectIndex, SubjectPattern
from cli_svckit.consumer.subscriptions import SubjectUpdate
from cli_svckit.subjects.match import match_subject

from ._clock import Clock, SystemClock


@dataclass(frozen=True)
class Provider:
    """A service that serves subjects matching ``patterns`` (and, when given, the attributes ``attrs``)."""

    client: ServiceClient
    patterns: Sequence[SubjectPattern]
    attrs: Mapping[str, JSON] = field(default_factory=dict)
    ttl_ms: int | None = None
    """Cache lifetime of this provider's index; ``None`` uses the router default, 0 disables caching."""


@dataclass(frozen=True)
class RoutedResource:
    """A resource and the provider that serves it."""

    provider: str
    spec: ResourceSpec


@dataclass(frozen=True)
class RoutedSource:
    """A live source and the provider that serves it."""

    provider: str
    info: SourceInfo


@dataclass(frozen=True)
class RoutedIndex:
    """Merged index of one subject. ``errors`` maps a provider name to why it was left out (timeout, failure)."""

    subject: str
    resources: tuple[RoutedResource, ...] = ()
    sources: tuple[RoutedSource, ...] = ()
    queried: tuple[str, ...] = ()
    errors: Mapping[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class RoutedUpdate:
    """A :class:`~cli_svckit.consumer.SubjectUpdate` tagged with the provider it came from."""

    provider: str
    update: SubjectUpdate


class SubjectRouter:
    """Route ``index(subject)`` to the matching providers; one provider failing never affects the others."""

    def __init__(
        self,
        providers: Mapping[str, Provider],
        *,
        timeout: float = 2.0,
        ttl_ms: int = 2000,
        clock: Clock | None = None,
    ) -> None:
        self._providers = dict(providers)
        self._timeout = timeout
        self._ttl_ms = ttl_ms
        self._clock: Clock = clock or SystemClock()
        self._cache: dict[tuple[str, str], tuple[float, SubjectIndex]] = {}

    def matching(self, subject: str) -> tuple[str, ...]:
        """Names of the providers whose patterns match ``subject``."""
        return tuple(n for n, p in self._providers.items() if match_subject(subject, p.patterns, p.attrs))

    async def index(self, subject: str) -> RoutedIndex:
        """Merge the indexes of every matching provider (empty when none matches)."""
        names = self.matching(subject)
        results = await asyncio.gather(*(self._one(n, subject) for n in names), return_exceptions=True)
        resources: list[RoutedResource] = []
        sources: list[RoutedSource] = []
        errors: dict[str, str] = {}
        for name, res in zip(names, results, strict=True):
            if isinstance(res, BaseException):
                if not isinstance(res, Exception):
                    raise res
                errors[name] = f"{type(res).__name__}: {res}"
                continue
            idx, err = res
            if err is not None:
                errors[name] = err
            if idx is not None:
                resources += [RoutedResource(name, r) for r in idx.resources]
                sources += [RoutedSource(name, s) for s in idx.sources]
        return RoutedIndex(subject, tuple(resources), tuple(sources), names, errors)

    async def watch(
        self, subject: str, kind: Literal["index", "resource", "sources"] | None = None
    ) -> AsyncIterator[RoutedUpdate]:
        """Merge ``watch_subject`` of every matching provider (only updates of ``kind`` when given).

        A provider whose watch fails ends only its own stream; providers whose client cannot watch are skipped.
        """
        queue: asyncio.Queue[RoutedUpdate] = asyncio.Queue()

        async def pump(name: str) -> None:
            watch = getattr(self._providers[name].client, "watch_subject", None)
            if watch is None:
                return
            gen = watch(subject)
            try:
                async for update in gen:
                    if kind is None or update.kind == kind:
                        queue.put_nowait(RoutedUpdate(name, update))
            except Exception:  # noqa: BLE001 - isolate per provider
                return
            finally:
                await gen.aclose()

        tasks = [asyncio.ensure_future(pump(n)) for n in self.matching(subject)]
        try:
            while True:
                yield await queue.get()
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

    async def _one(self, name: str, subject: str) -> tuple[SubjectIndex | None, str | None]:
        provider = self._providers[name]
        key = (name, subject)
        hit = self._cache.get(key)
        now = self._clock.now()
        if hit is not None and hit[0] > now:
            return hit[1], None
        self._cache.pop(key, None)
        call = asyncio.ensure_future(provider.client.index(subject))
        timer = asyncio.ensure_future(self._clock.sleep(self._timeout))
        try:
            await asyncio.wait({call, timer}, return_when=asyncio.FIRST_COMPLETED)
        except BaseException:
            call.cancel()
            await asyncio.gather(call, return_exceptions=True)
            raise
        finally:
            timer.cancel()
            await asyncio.gather(timer, return_exceptions=True)
        if not call.done():
            call.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await call
            return None, f"timeout after {self._timeout:g}s"
        try:
            idx = call.result()
        except NotFound:
            return SubjectIndex(subject), None
        except Exception as exc:  # noqa: BLE001 - isolate per provider
            return None, f"{type(exc).__name__}: {exc}"
        ttl = provider.ttl_ms if provider.ttl_ms is not None else self._ttl_ms
        if ttl > 0:
            self._cache[key] = (now + ttl / 1000.0, idx)
        return idx, None

    def invalidate(self, subject: str | None = None) -> None:
        """Drop cached indexes (of one subject, or all)."""
        for key in [k for k in self._cache if subject is None or k[1] == subject]:
            del self._cache[key]
