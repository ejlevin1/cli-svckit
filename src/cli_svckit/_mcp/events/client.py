"""Events extension client side.

:class:`EventStream` is protocol-neutral: it wraps any ``EventsClient`` and keeps a stream alive across
disconnects (exponential backoff with jitter, injectable ``sleep``/``rng``), resuming from the last seen cursor so
nothing is duplicated or skipped. :class:`McpEventsClient` is the MCP binding (used with
:class:`EventsClientExtension`, passed to the SDK ``Client(extensions=[...])``).
"""

from __future__ import annotations

import asyncio
import random
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from typing import Any

from .adapter import SUBSCRIPTION_META_KEY, Disconnected, EventsClient, Occurrence, PollResult, TypeInfo

Sleep = Callable[[float], Awaitable[None]]


class EventStream:
    """Async iterator of occurrences that survives disconnects.

    Ends when the server terminates the stream (``terminated`` is then True) or after ``max_attempts``
    consecutive failed reconnects (the last :class:`Disconnected` is raised).
    """

    def __init__(
        self,
        client: EventsClient,
        name: str,
        args: dict[str, Any] | None = None,
        *,
        cursor: str | None = None,
        base_delay: float = 0.5,
        max_delay: float = 30.0,
        max_attempts: int | None = None,
        sleep: Sleep = asyncio.sleep,
        rng: Callable[[], float] = random.random,
    ) -> None:
        self._client = client
        self.name = name
        self.args = args or {}
        self.cursor = cursor
        self.truncated = False
        self.terminated = False
        self.reconnects = 0
        self._base, self._max, self._max_attempts = base_delay, max_delay, max_attempts
        self._sleep, self._rng = sleep, rng
        self._last_id: str | None = None

    def __aiter__(self) -> AsyncIterator[Occurrence]:
        return self._run()

    def _on_cursor(self, cursor: str) -> None:
        self.cursor = cursor

    def _delay(self, attempt: int) -> float:
        # Full jitter in [0.5, 1.0] of the exponential step.
        return float(min(self._max, self._base * 2**attempt) * (0.5 + 0.5 * self._rng()))

    async def _run(self) -> AsyncIterator[Occurrence]:
        attempt = 0
        while True:
            try:
                async for occ in self._client.stream(
                    self.name, self.args, cursor=self.cursor, on_cursor=self._on_cursor
                ):
                    attempt = 0
                    if occ.event_id == self._last_id:
                        continue  # defensive: server replayed the last delivered occurrence
                    self._last_id, self.cursor = occ.event_id, occ.cursor
                    if occ.truncated:
                        self.truncated = True
                    yield occ
                self.terminated = True
                return
            except Disconnected:
                if self._max_attempts is not None and attempt >= self._max_attempts:
                    raise
                await self._sleep(self._delay(attempt))
                attempt += 1
                self.reconnects += 1


class _Sub:
    def __init__(self) -> None:
        self.queue: asyncio.Queue[tuple[str, dict[str, Any]]] = asyncio.Queue()


class EventsClientExtension:
    """Collects ``notifications/events/*`` per subscription id. Build lazily via :meth:`as_sdk_extension`."""

    def __init__(self) -> None:
        self.subs: dict[str, _Sub] = {}

    def as_sdk_extension(self) -> Any:
        from mcp.client.extension import ClientExtension, NotificationBinding
        from pydantic import BaseModel, ConfigDict, Field

        from .adapter import EXTENSION_ID

        class P(BaseModel):
            model_config = ConfigDict(extra="allow", populate_by_name=True)
            meta: dict[str, Any] | None = Field(default=None, alias="_meta")

        owner = self

        def binding(kind: str) -> Any:
            async def handler(p: P) -> None:
                sub_id = (p.meta or {}).get(SUBSCRIPTION_META_KEY)
                sub = owner.subs.get(sub_id) if isinstance(sub_id, str) else None
                if sub is not None:
                    sub.queue.put_nowait((kind, p.model_dump(by_alias=False, exclude={"meta"})))

            return NotificationBinding(method=f"notifications/events/{kind}", params_type=P, handler=handler)

        class Ext(ClientExtension):  # type: ignore[misc]
            identifier = EXTENSION_ID

            def notifications(self) -> list[Any]:
                return [binding(k) for k in ("active", "event", "heartbeat", "error", "terminated")]

        return Ext()


class McpEventsClient:
    """``EventsClient`` over an SDK ``ClientSession`` (``client.session``)."""

    def __init__(self, session: Any, extension: EventsClientExtension) -> None:
        self._session = session
        self._ext = extension

    async def _request(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        from mcp.shared.dispatcher import CallOptions
        from mcp.shared.exceptions import MCPError

        # `send_raw_request` is the dispatcher's raw channel: unlike
        # `ClientSession.send_request` it stamps neither the per-request `_meta`
        # envelope nor the `Mcp-Protocol-Version` / `Mcp-Method` headers. A
        # 2026-07-28 provider rejects any request without the envelope (-32602),
        # so run the session's own stamp over this request first. The stamp merges
        # into `params["_meta"]`, which keeps the subscription id `stream()` set.
        opts: CallOptions = {}
        self._session._stamp({"method": method, "params": params}, opts)
        try:
            return await self._session._dispatcher.send_raw_request(method, params, opts)  # type: ignore[no-any-return]
        except MCPError as exc:
            if exc.code == -32000 or "closed" in str(exc).lower():
                raise Disconnected(str(exc)) from exc
            raise

    async def list_types(self) -> list[TypeInfo]:
        raw = await self._request("events/list", {})
        return [TypeInfo(e["name"], e.get("inputSchema", {}), e.get("payloadSchema", {})) for e in raw["events"]]

    async def poll(
        self, name: str, args: dict[str, Any] | None = None, *, cursor: str | None = None, limit: int = 100
    ) -> PollResult:
        params: dict[str, Any] = {"name": name, "arguments": args or {}, "limit": limit}
        if cursor is not None:
            params["cursor"] = cursor
        raw = await self._request("events/poll", params)
        return PollResult(
            [Occurrence.from_wire(e) for e in raw["events"]],
            raw["cursor"],
            bool(raw.get("hasMore")),
            bool(raw.get("truncated")),
        )

    async def stream(
        self,
        name: str,
        args: dict[str, Any] | None = None,
        *,
        cursor: str | None = None,
        on_cursor: Callable[[str], None] | None = None,
    ) -> AsyncIterator[Occurrence]:
        sub_id = uuid.uuid4().hex
        sub = self._ext.subs[sub_id] = _Sub()
        params: dict[str, Any] = {"name": name, "arguments": args or {}, "_meta": {SUBSCRIPTION_META_KEY: sub_id}}
        if cursor is not None:
            params["cursor"] = cursor
        request = asyncio.ensure_future(self._request("events/stream", params))
        truncated = False
        try:
            while True:
                getter = asyncio.ensure_future(sub.queue.get())
                await asyncio.wait({getter, request}, return_when=asyncio.FIRST_COMPLETED)
                if not getter.done():
                    getter.cancel()
                    # request ended; drain what is queued, then finish (or raise its failure)
                    while not sub.queue.empty():
                        kind, body = sub.queue.get_nowait()
                        if kind == "event":
                            yield Occurrence.from_wire(body, truncated=truncated or bool(body.get("truncated")))
                            truncated = False
                    request.result()
                    return
                kind, body = getter.result()
                if kind in ("active", "heartbeat") and on_cursor is not None and "cursor" in body:
                    on_cursor(str(body["cursor"]))
                if kind == "active":
                    truncated = bool(body.get("truncated"))
                elif kind == "event":
                    yield Occurrence.from_wire(body, truncated=truncated or bool(body.get("truncated")))
                    truncated = False
                elif kind == "error":
                    raise Disconnected(str(body.get("message", "stream error")))
                elif kind == "terminated":
                    return
        finally:
            self._ext.subs.pop(sub_id, None)
            if not request.done():
                request.cancel()
