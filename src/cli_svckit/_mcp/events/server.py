"""Events extension runtime (server side).

Two layers: :class:`EventsRuntime` is protocol-neutral (types, replay rings, cursors, subscriptions, heartbeats; it
implements :class:`~cli_svckit._mcp.events.adapter.EventsBackend`), and :class:`EventsExtension` binds it to an MCP
server as ``io.modelcontextprotocol/events`` (``events/list|stream|poll``).

Design notes (SEP-3415 simplest reading):

* One ring per (type, key); ``key`` comes from the stream arguments (``key_for``, default canonical JSON).
  A cursor is ``<epoch>.<seq>`` and means "everything up to and including ``seq``". Subscriptions read the ring by
  position, so there is no per-subscriber queue: a slow reader that falls behind the ring skips to the oldest
  retained occurrence and the next event carries ``truncated: true``. No duplicate, no silent skip.
* ``events/stream`` is one long request per subscription; occurrences, ``active``, ``heartbeat``, ``error`` and
  ``terminated`` are notifications tagged with ``_meta["io.modelcontextprotocol/subscriptionId"]``.
  The SDK runner has no concurrent-request cap, so the stream is exempt by construction.
* Failures surface as a JSON-RPC error on the long ``events/stream`` request; the server never emits the
  ``error`` notification (the client still understands it). ``on_last`` receives ``args={}``.
* ``events/poll`` never counts as a subscriber (no first/last hooks) and never blocks.
* First/last hooks fire once on the 0->1 / 1->0 subscriber transition of a (type, key).
"""

from __future__ import annotations

import asyncio
import inspect
import json
import time
import uuid
from collections import deque
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, Protocol

from .adapter import EXTENSION_ID, SUBSCRIPTION_META_KEY, Hook, Occurrence, PollResult, TypeInfo

if TYPE_CHECKING:
    from mcp.server.context import ServerRequestContext

Notify = Callable[[str, dict[str, Any]], Awaitable[None]]


class EventsError(Exception):
    """Request-level failure (unknown type, bad arguments); mapped to a JSON-RPC error by the binding."""

    def __init__(self, message: str, code: int = -32602) -> None:
        super().__init__(message)
        self.code = code


class Clock(Protocol):
    """Injectable time source so heartbeats are testable without sleeping."""

    def time(self) -> float: ...

    async def sleep(self, delay: float) -> None: ...


class SystemClock:
    def time(self) -> float:
        return time.time()

    async def sleep(self, delay: float) -> None:
        await asyncio.sleep(delay)


def canonical_key(args: dict[str, Any]) -> str:
    return json.dumps(args, sort_keys=True, separators=(",", ":"))


@dataclass
class _Type:
    name: str
    input_schema: dict[str, Any]
    payload_schema: dict[str, Any]
    on_first: Hook | None
    on_last: Hook | None
    key_for: Callable[[dict[str, Any]], str]
    closing: str | None = None


@dataclass
class _Ring:
    ident: int
    capacity: int
    items: deque[tuple[int, Occurrence]] = field(default_factory=deque)
    next_seq: int = 1
    changed: asyncio.Event = field(default_factory=asyncio.Event)

    @property
    def oldest(self) -> int:
        return self.items[0][0] if self.items else self.next_seq

    def wake(self) -> None:
        old, self.changed = self.changed, asyncio.Event()
        old.set()


class EventsRuntime:
    """Protocol-neutral events server (implements ``EventsBackend``)."""

    def __init__(
        self,
        *,
        ring_size: int = 256,
        heartbeat_interval: float = 15.0,
        clock: Clock | None = None,
        epoch: str | None = None,
    ) -> None:
        self.ring_size = ring_size
        self.heartbeat_interval = heartbeat_interval
        self._clock: Clock = clock or SystemClock()
        self._epoch = epoch or uuid.uuid4().hex[:8]
        self._types: dict[str, _Type] = {}
        self._rings: dict[tuple[str, str], _Ring] = {}
        self._subs: dict[tuple[str, str], int] = {}
        self._ring_ids = 0

    # -- EventsBackend -------------------------------------------------------------------------------------------
    def register_type(
        self,
        name: str,
        *,
        input_schema: dict[str, Any] | None = None,
        payload_schema: dict[str, Any] | None = None,
        on_first: Hook | None = None,
        on_last: Hook | None = None,
        key_for: Callable[[dict[str, Any]], str] | None = None,
    ) -> None:
        self._types[name] = _Type(
            name, input_schema or {}, payload_schema or {}, on_first, on_last, key_for or canonical_key
        )

    def publish(self, name: str, data: Any, *, key: str | None = None) -> Occurrence:
        typ = self._types.get(name)
        if typ is None:
            raise EventsError(f"unknown event type: {name}")
        if key is None:
            key = typ.key_for({})  # same key a stream opened with no arguments computes
        ring = self._ring(name, key)
        seq = ring.next_seq
        ring.next_seq += 1
        stamp = datetime.fromtimestamp(self._clock.time(), tz=UTC).isoformat().replace("+00:00", "Z")
        occ = Occurrence(f"{self._epoch}-{ring.ident}-{seq}", name, stamp, data, self._cursor(seq))
        ring.items.append((seq, occ))
        while len(ring.items) > ring.capacity:
            ring.items.popleft()
        ring.wake()
        return occ

    async def close_type(self, name: str, *, reason: str = "closed") -> None:
        typ = self._types.get(name)
        if typ is None:
            return
        typ.closing = reason
        for (n, _), ring in self._rings.items():
            if n == name:
                ring.wake()
        # Let streams observe the closure before the type disappears for new subscribers.
        await asyncio.sleep(0)
        self._types.pop(name, None)

    # -- queries -------------------------------------------------------------------------------------------------
    def list_types(self) -> list[TypeInfo]:
        return [TypeInfo(t.name, t.input_schema, t.payload_schema) for t in self._types.values()]

    def subscriber_count(self, name: str, key: str) -> int:
        return self._subs.get((name, key), 0)

    def poll(
        self, name: str, args: dict[str, Any] | None, *, cursor: str | None, limit: int = 100
    ) -> PollResult:
        typ, key, _ = self._resolve(name, args)
        ring = self._ring(name, key)
        if cursor is None:
            return PollResult([], self._cursor(ring.next_seq - 1))
        start, truncated = self._resume(ring, cursor)
        pending = [o for s, o in ring.items if s >= start]
        taken = pending[: max(limit, 0)]
        last = self._seq_of(taken[-1].cursor) if taken else start - 1
        return PollResult(taken, self._cursor(last), has_more=len(pending) > len(taken), truncated=truncated)

    # -- streaming -----------------------------------------------------------------------------------------------
    async def stream(
        self,
        name: str,
        args: dict[str, Any] | None,
        *,
        cursor: str | None,
        notify: Notify,
        subscription_id: str | None = None,
    ) -> dict[str, Any]:
        """Serve one subscription until the type is closed (returns) or the task is cancelled (raises)."""
        typ, key, args = self._resolve(name, args)
        sub_id = subscription_id or uuid.uuid4().hex
        meta = {SUBSCRIPTION_META_KEY: sub_id}

        async def send(method: str, params: dict[str, Any]) -> None:
            await notify(f"notifications/events/{method}", {**params, "_meta": meta})

        ring = self._ring(name, key)
        await self._enter(typ, key, args)
        try:
            if cursor is None:
                nxt, truncated = ring.next_seq, False
            else:
                nxt, truncated = self._resume(ring, cursor)
            active: dict[str, Any] = {"cursor": self._cursor(nxt - 1)}
            if truncated:
                active["truncated"] = True
            await send("active", active)
            pending_truncated = truncated
            while True:
                if typ.closing is not None:
                    await send("terminated", {"reason": typ.closing})
                    return {"terminated": True, "reason": typ.closing}
                changed = ring.changed
                if nxt < ring.oldest:
                    nxt, pending_truncated = ring.oldest, True
                batch = [(s, o) for s, o in ring.items if s >= nxt]
                for seq, occ in batch:
                    params = occ.to_wire()
                    if pending_truncated:
                        params["truncated"] = True
                        pending_truncated = False
                    await send("event", params)
                    nxt = seq + 1
                if batch:
                    continue
                if not await self._wait(changed):
                    await send("heartbeat", {"cursor": self._cursor(nxt - 1)})
        finally:
            await self._leave(typ, key)

    # -- internals -----------------------------------------------------------------------------------------------
    async def _wait(self, changed: asyncio.Event) -> bool:
        """True when ``changed`` fired, False on heartbeat timeout."""
        waiter = asyncio.ensure_future(changed.wait())
        timer = asyncio.ensure_future(self._clock.sleep(self.heartbeat_interval))
        try:
            await asyncio.wait({waiter, timer}, return_when=asyncio.FIRST_COMPLETED)
            return waiter.done()
        finally:
            for t in (waiter, timer):
                t.cancel()

    async def _enter(self, typ: _Type, key: str, args: dict[str, Any]) -> None:
        k = (typ.name, key)
        first = self._subs.get(k, 0) == 0
        self._subs[k] = self._subs.get(k, 0) + 1
        if first and typ.on_first is not None:
            try:
                await _call(typ.on_first, key, args)
            except BaseException:
                await self._leave(typ, key, hooks=False)
                raise

    async def _leave(self, typ: _Type, key: str, *, hooks: bool = True) -> None:
        k = (typ.name, key)
        self._subs[k] -= 1
        if self._subs[k] <= 0:
            del self._subs[k]
            if hooks and typ.on_last is not None:
                await _call(typ.on_last, key, {})

    def _resolve(self, name: str, args: dict[str, Any] | None) -> tuple[_Type, str, dict[str, Any]]:
        typ = self._types.get(name)
        if typ is None:
            raise EventsError(f"unknown event type: {name}")
        args = dict(args or {})
        if typ.input_schema:
            try:
                import jsonschema  # type: ignore[import-untyped]

                jsonschema.validate(args, typ.input_schema)
            except jsonschema.ValidationError as exc:
                raise EventsError(f"invalid arguments for {name}: {exc.message}") from None
        return typ, typ.key_for(args), args

    def _ring(self, name: str, key: str) -> _Ring:
        ring = self._rings.get((name, key))
        if ring is None:
            self._ring_ids += 1
            ring = self._rings[(name, key)] = _Ring(self._ring_ids, self.ring_size)
        return ring

    def _cursor(self, seq: int) -> str:
        return f"{self._epoch}.{seq}"

    def _seq_of(self, cursor: str) -> int:
        return int(cursor.rsplit(".", 1)[1])

    def _resume(self, ring: _Ring, cursor: str) -> tuple[int, bool]:
        """Return (first seq to deliver, truncated)."""
        try:
            epoch, _, raw = cursor.rpartition(".")
            seq = int(raw)
            valid = epoch == self._epoch and -1 <= seq < ring.next_seq
        except ValueError:
            valid = False
        if not valid:
            return ring.oldest, True
        nxt = seq + 1
        if nxt < ring.oldest:
            return ring.oldest, True
        return nxt, False


async def _call(hook: Hook, key: str, args: dict[str, Any]) -> None:
    res = hook(key, args)
    if inspect.isawaitable(res):
        await res


# -- MCP binding -------------------------------------------------------------------------------------------------
def build_extension(runtime: EventsRuntime) -> Any:
    """Build the SDK ``Extension`` serving ``runtime`` (imports the SDK lazily)."""
    from mcp.server.extension import Extension, MethodBinding
    from mcp.shared.exceptions import MCPError
    from pydantic import BaseModel, ConfigDict, Field

    class Params(BaseModel):
        model_config = ConfigDict(extra="allow", populate_by_name=True)
        name: str | None = None
        arguments: dict[str, Any] | None = None
        cursor: str | None = None
        limit: int = 100
        meta: dict[str, Any] | None = Field(default=None, alias="_meta")

    def fail(exc: EventsError) -> MCPError:
        return MCPError(exc.code, str(exc))

    def need_name(p: Params) -> str:
        if not p.name:
            raise MCPError(-32602, "name is required")
        return p.name

    async def h_list(ctx: ServerRequestContext[Any, Any], p: Any) -> dict[str, Any]:
        return {
            "events": [
                {"name": t.name, "inputSchema": t.input_schema, "payloadSchema": t.payload_schema}
                for t in runtime.list_types()
            ]
        }

    async def h_poll(ctx: ServerRequestContext[Any, Any], p: Params) -> dict[str, Any]:
        try:
            r = runtime.poll(need_name(p), p.arguments, cursor=p.cursor, limit=p.limit)
        except EventsError as exc:
            raise fail(exc) from None
        out: dict[str, Any] = {
            "events": [o.to_wire() for o in r.events],
            "cursor": r.cursor,
            "hasMore": r.has_more,
        }
        if r.truncated:
            out["truncated"] = True
        return out

    async def h_stream(ctx: ServerRequestContext[Any, Any], p: Params) -> dict[str, Any]:
        notify = _notifier(ctx)
        sub = (p.meta or {}).get(SUBSCRIPTION_META_KEY)
        try:
            return await runtime.stream(
                need_name(p),
                p.arguments,
                cursor=p.cursor,
                notify=notify,
                subscription_id=sub if isinstance(sub, str) else None,
            )
        except EventsError as exc:
            raise fail(exc) from None

    class EventsExtension(Extension):  # type: ignore[misc]
        identifier = EXTENSION_ID

        def settings(self) -> dict[str, Any]:
            return {"push": True, "poll": True, "heartbeatSeconds": runtime.heartbeat_interval}

        def methods(self) -> list[Any]:
            return [
                MethodBinding("events/list", Params, h_list),
                MethodBinding("events/stream", Params, h_stream),
                MethodBinding("events/poll", Params, h_poll),
            ]

    return EventsExtension()


def _notifier(ctx: Any) -> Notify:
    """Notification sink bound to the request's channel (one SDK-private hop, isolated here)."""
    session = ctx.session
    channel = getattr(session, "_request_outbound", None) or session._connection.outbound

    async def notify(method: str, params: dict[str, Any]) -> None:
        await channel.notify(method, params)

    return notify


def install(ctx: Any, runtime: EventsRuntime | None = None) -> EventsRuntime:
    """``FeatureContext`` entry point: register the extension and flag it in the profile settings."""
    rt = runtime or EventsRuntime()
    ctx.mcp._apply_extension(build_extension(rt))
    ctx.settings["live"] = {**ctx.settings.get("live", {}), "events": True}
    try:
        ctx.events = rt
    except AttributeError:
        pass
    return rt
