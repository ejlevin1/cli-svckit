"""Fakes for consumers' own CI: a fake provider (in-memory client and a real ``Service``) with call counters and
fault injection (slow, error, dropped stream), plus helpers that state what a relay must deliver."""

from __future__ import annotations

import asyncio
from collections import Counter
from collections.abc import AsyncIterator, Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from cli_svckit.api.client import ClientError, NotFound, ProgressCallback, Unavailable
from cli_svckit.api.service import ActionContext, Service
from cli_svckit.api.types import (
    JSON,
    Action,
    ActionError,
    ActionResult,
    Check,
    Content,
    Frame,
    Health,
    HealthStatus,
    LiveEvent,
    McpInfo,
    OpHandle,
    OpState,
    OpStatus,
    ResumeToken,
    ServiceState,
    SubjectIndex,
)


@dataclass
class Faults:
    """What to break. ``delay_s`` slows every call; ``error`` is raised by every call (an
    :class:`~cli_svckit.api.types.ActionError` for actions, any exception for other calls);
    ``drop_stream_after`` ends a live stream with :class:`Unavailable` after that many frames (once per stream)."""

    delay_s: float = 0.0
    error: Exception | None = None
    drop_stream_after: int | None = None


class FakeClient:
    """In-memory :class:`~cli_svckit.api.client.ServiceClient`: scripted answers, ``calls`` counters, ``faults``."""

    def __init__(self, *, subject: str = "repo://alice/x", faults: Faults | None = None, up: bool = True) -> None:
        self.subject = subject
        self.faults = faults or Faults()
        self.up = up
        self.calls: Counter[str] = Counter()
        self.frames: list[Frame] = []
        self.ops: dict[str, OpStatus] = {}
        self.contents: dict[str, Content] = {"summary": Content("application/json", text="{}", ttl_ms=1000)}
        self.closed = False
        self._health_changed = asyncio.Event()
        self._version = 0

    async def _enter(self, name: str, *, action: bool = False) -> None:
        self.calls[name] += 1
        if self.closed:
            raise Unavailable("client is closed")
        if self.faults.delay_s:
            await asyncio.sleep(self.faults.delay_s)
        if self.faults.error is not None:
            raise self.faults.error

    def set_up(self, up: bool) -> None:
        """Change the reported process state and wake ``watch_health``."""
        self.up = up
        self._version += 1
        self._health_changed.set()

    def _health(self) -> Health:
        status = HealthStatus.OK if self.up else HealthStatus.FAIL
        checks = () if self.up else (Check("service", HealthStatus.FAIL, "service is not running"),)
        return Health(status, ServiceState(self.up, 1 if self.up else None), checks)

    async def info(self) -> McpInfo:
        await self._enter("info")
        return McpInfo(
            "2026-07-28", "svc/1", ServiceState(self.up, 1 if self.up else None), None, ("example-tool", "svc", "mcp")
        )

    async def health(self) -> Health:
        await self._enter("health")
        return self._health()

    async def watch_health(self) -> AsyncIterator[Health]:
        seen = -1
        while not self.closed:
            if self._version != seen:
                seen = self._version
                yield await self.health()
                continue
            self._health_changed.clear()
            await self._health_changed.wait()

    async def call(
        self, action: Action, args: Mapping[str, JSON] | None = None, *, on_progress: ProgressCallback | None = None
    ) -> ActionResult | OpHandle:
        await self._enter(f"call:{Action(action).value}", action=True)
        if on_progress is not None:
            out = on_progress(1, 1, "done")
            if asyncio.iscoroutine(out):
                await out
        if Action(action) in (Action.STOP, Action.RESTART):
            handle = OpHandle(f"op{len(self.ops) + 1}", Action(action))
            self.ops[handle.id] = OpStatus(handle, OpState.COMPLETED, 1.0, result=ActionResult(True))
            return handle
        return ActionResult(ok=True, message=f"{Action(action).value} done")

    async def op(self, handle: OpHandle) -> OpStatus:
        await self._enter("op")
        try:
            return self.ops[handle.id]
        except KeyError:
            raise NotFound(f"no operation {handle.id}") from None

    async def watch_op(self, handle: OpHandle) -> AsyncIterator[OpStatus]:
        yield await self.op(handle)

    async def index(self, subject: str) -> SubjectIndex:
        await self._enter("index")
        if subject != self.subject:
            return SubjectIndex(subject)
        from cli_svckit.api.types import ResourceSpec

        specs = tuple(ResourceSpec(n, n.title(), c.mime) for n, c in self.contents.items())
        return SubjectIndex(subject, specs)

    async def read(self, subject: str, name: str) -> Content:
        await self._enter("read")
        if subject != self.subject or name not in self.contents:
            raise NotFound(f"{subject}/{name}")
        return self.contents[name]

    async def live(self, source: str, *, resume: ResumeToken | None = None) -> AsyncIterator[LiveEvent]:
        await self._enter("live")
        start = 0 if resume is None else int(str(resume).split(":")[-1])
        sent = 0
        for i, frame in enumerate(self.frames[start:], start=start + 1):
            if self.faults.drop_stream_after is not None and sent >= self.faults.drop_stream_after:
                raise Unavailable("stream dropped (fault injected)")
            sent += 1
            yield LiveEvent(source, frame, ResumeToken(f"fake:{i}"))

    async def aclose(self) -> None:
        self.closed = True
        self._health_changed.set()


def build_fake_service(
    faults: Faults | None = None, *, up: bool = True, counters: Counter[str] | None = None
) -> Service:
    """A real :class:`Service` (for ``SvcClient.in_process`` or a stdio test process) with the same faults.

    ``counters`` counts handler calls (``health``, ``action:<name>``, ``index``, ``resource:<name>``).
    """
    from cli_svckit.conformance.reference import build_reference

    faults = faults or Faults()
    counts = counters if counters is not None else Counter()
    service = build_reference(up=up)

    async def slow_error() -> None:
        if faults.delay_s:
            await asyncio.sleep(faults.delay_s)

    def wrap_action(act: Action, fn: Callable[..., Any]) -> Callable[..., Any]:
        async def handler(ctx: ActionContext, args: Mapping[str, JSON]) -> ActionResult | OpHandle:
            counts[f"action:{act.value}"] += 1
            await slow_error()
            if isinstance(faults.error, ActionError):
                raise faults.error
            return await fn(ctx, args)  # type: ignore[no-any-return]

        return handler

    for act, reg in list(service.actions.items()):
        service.actions[act] = type(reg)(act, wrap_action(act, reg.handler), reg.hints)
    inner_health = service.health_handler
    assert inner_health is not None

    async def health() -> Health:
        counts["health"] += 1
        await slow_error()
        return await inner_health()

    service.health_handler = health
    inner_index = service.subject_index_handler
    assert inner_index is not None

    async def index(subject: str) -> SubjectIndex:
        counts["index"] += 1
        await slow_error()
        return await inner_index(subject)

    service.subject_index_handler = index
    return service


def assert_relayed(sent: Sequence[Frame], got: Sequence[LiveEvent], *, allow_gap: bool = False) -> None:
    """What a relay must deliver to a reader that stayed connected: every frame once, in order.

    With ``allow_gap`` a gap frame (or a ``truncated`` mark) may replace lost frames, but order and uniqueness
    still hold. Raises ``AssertionError`` naming the first violation.
    """
    ids = [e.frame.id for e in got if e.frame.type != "gap"]
    assert len(ids) == len(set(ids)), f"duplicate frames delivered: {ids}"
    marked = any(e.frame.type == "gap" or e.truncated for e in got)
    expected = [f.id for f in sent]
    if allow_gap and marked:
        it = iter(expected)
        assert all(i in it for i in ids), f"frames out of order: {ids} vs sent {expected}"
        return
    assert ids == expected, f"relay delivered {ids}, expected {expected}"


__all__ = ["ClientError", "FakeClient", "Faults", "assert_relayed", "build_fake_service"]
