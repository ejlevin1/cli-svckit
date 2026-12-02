"""Adapter seam for the MCP Events extension (SEP-3415, ``io.modelcontextprotocol/events``).

Everything outside this package talks to events only through :class:`EventsBackend` (server side) and
:class:`EventsClient` (client side), so the SDK's own implementation can replace ours later.

Reading choices where SEP-3415 is silent (simplest reading):

* A cursor is an opaque string, monotonic per (type, key); a stream with no cursor starts at "now".
* A cursor older than the replay ring (or from another server epoch) resumes at the oldest retained
  occurrence and the stream's ``active`` notification carries ``truncated: true``; the client marks the
  first occurrence it yields afterwards with ``truncated=True``.
* ``EventsClient.stream`` ends normally when the server terminates the stream and raises
  :class:`Disconnected` when the connection is lost.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any, Protocol, runtime_checkable

EXTENSION_ID = "io.modelcontextprotocol/events"
SUBSCRIPTION_META_KEY = "io.modelcontextprotocol/subscriptionId"

Hook = Callable[[str, dict[str, Any]], "Awaitable[None] | None"]
"""``hook(key, args)``; fired once on the first / last subscriber of a (type, key)."""


class Disconnected(Exception):
    """The event connection dropped (as opposed to the server terminating the stream)."""


@dataclass(frozen=True, slots=True)
class Occurrence:
    """One event occurrence: ``{eventId, name, timestamp, data, cursor}``."""

    event_id: str
    name: str
    timestamp: str
    data: Any
    cursor: str
    truncated: bool = False

    def to_wire(self) -> dict[str, Any]:
        return {
            "eventId": self.event_id,
            "name": self.name,
            "timestamp": self.timestamp,
            "data": self.data,
            "cursor": self.cursor,
        }

    @classmethod
    def from_wire(cls, raw: dict[str, Any], *, truncated: bool = False) -> Occurrence:
        return cls(
            event_id=str(raw["eventId"]),
            name=str(raw["name"]),
            timestamp=str(raw["timestamp"]),
            data=raw.get("data"),
            cursor=str(raw["cursor"]),
            truncated=truncated,
        )


@dataclass(frozen=True, slots=True)
class PollResult:
    events: list[Occurrence]
    cursor: str
    has_more: bool = False
    truncated: bool = False


@dataclass(frozen=True, slots=True)
class TypeInfo:
    name: str
    input_schema: dict[str, Any] = field(default_factory=dict)
    payload_schema: dict[str, Any] = field(default_factory=dict)


@runtime_checkable
class EventsBackend(Protocol):
    """Server side: declare event types and publish occurrences."""

    def register_type(
        self,
        name: str,
        *,
        input_schema: dict[str, Any] | None = None,
        payload_schema: dict[str, Any] | None = None,
        on_first: Hook | None = None,
        on_last: Hook | None = None,
        key_for: Callable[[dict[str, Any]], str] | None = None,
    ) -> None: ...

    def publish(self, name: str, data: Any, *, key: str | None = None) -> Occurrence:
        """Publish to the ring of ``key``; ``None`` means the key of a stream opened with no arguments."""
        ...

    async def close_type(self, name: str, *, reason: str = "closed") -> None: ...


@runtime_checkable
class EventsClient(Protocol):
    """Client side: consume event occurrences."""

    def stream(
        self,
        name: str,
        args: dict[str, Any] | None = None,
        *,
        cursor: str | None = None,
        on_cursor: Callable[[str], None] | None = None,
    ) -> AsyncIterator[Occurrence]:
        """Stream occurrences; ``on_cursor`` receives the resume cursor of ``active``/``heartbeat`` frames."""
        ...

    async def poll(
        self, name: str, args: dict[str, Any] | None = None, *, cursor: str | None = None, limit: int = 100
    ) -> PollResult: ...

    async def list_types(self) -> list[TypeInfo]: ...
