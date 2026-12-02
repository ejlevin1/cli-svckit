"""SubjectRouter: ask only the providers whose patterns match a subject, in parallel, and merge the answers."""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field

from cli_svckit.api.client import NotFound, ServiceClient
from cli_svckit.api.types import JSON, ResourceSpec, SourceInfo, SubjectIndex, SubjectPattern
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
        results = await asyncio.gather(*(self._one(n, subject) for n in names))
        resources: list[RoutedResource] = []
        sources: list[RoutedSource] = []
        errors: dict[str, str] = {}
        for name, (idx, err) in zip(names, results, strict=True):
            if err is not None:
                errors[name] = err
            if idx is not None:
                resources += [RoutedResource(name, r) for r in idx.resources]
                sources += [RoutedSource(name, s) for s in idx.sources]
        return RoutedIndex(subject, tuple(resources), tuple(sources), names, errors)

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
        finally:
            timer.cancel()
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
