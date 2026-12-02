"""Consumer side: the :class:`ServiceClient` protocol every client implementation follows (and :class:`ToolClient`,
the domain tools).

:class:`cli_svckit.consumer.SvcClient` implements both; tests may use any fake that does. Errors: an action that
fails raises :class:`~cli_svckit.api.types.ActionError`; transport and lookup problems raise :class:`ClientError`
subclasses.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Awaitable, Callable, Mapping
from typing import Protocol, runtime_checkable

from cli_svckit.api.types import (
    JSON,
    Action,
    ActionResult,
    Content,
    Health,
    LiveEvent,
    McpInfo,
    OpHandle,
    OpStatus,
    ResumeToken,
    SubjectIndex,
    ToolInfo,
)

ProgressCallback = Callable[[float, "float | None", str], "Awaitable[None] | None"]
"""``(done, total, message)``; may be a plain function or a coroutine function."""


class ClientError(Exception):
    """A client could not complete a request (base class)."""


class NotFound(ClientError):
    """The subject, resource, source or operation does not exist."""


class Unavailable(ClientError):
    """The service cannot be reached, or the requested feature is not offered."""


@runtime_checkable
class ServiceClient(Protocol):
    """A connection to one service. Close it with :meth:`aclose`."""

    async def info(self) -> McpInfo:
        """Return the connection info the client used (``mcp info``)."""
        ...

    async def health(self) -> Health:
        """Return current health (``service.up`` False when the service is not running)."""
        ...

    def watch_health(self) -> AsyncIterator[Health]:
        """Yield health now and on every change."""
        ...

    async def call(
        self,
        action: Action,
        args: Mapping[str, JSON] | None = None,
        *,
        on_progress: ProgressCallback | None = None,
    ) -> ActionResult | OpHandle:
        """Run ``action``; long actions may return an :class:`OpHandle`. Raises ActionError when it fails."""
        ...

    async def op(self, handle: OpHandle) -> OpStatus:
        """Return the status of an operation. Raises NotFound for an unknown handle."""
        ...

    def watch_op(self, handle: OpHandle) -> AsyncIterator[OpStatus]:
        """Yield the status of an operation on every change until it is terminal."""
        ...

    async def index(self, subject: str) -> SubjectIndex:
        """Return what the service offers for ``subject``."""
        ...

    async def read(self, subject: str, name: str) -> Content:
        """Read resource ``name`` of ``subject``."""
        ...

    def live(self, source: str, *, resume: ResumeToken | None = None) -> AsyncIterator[LiveEvent]:
        """Yield frames of live ``source``, starting after ``resume`` when given."""
        ...

    async def aclose(self) -> None:
        """Release the connection."""
        ...


@runtime_checkable
class ToolClient(Protocol):
    """Domain tools of one service (``<tool>.<name>``), next to the lifecycle actions of :class:`ServiceClient`.

    Which tools a client sees depends on its scope: a ``reader`` connection neither lists nor reaches operator tools.
    """

    async def list_tools(self) -> tuple[ToolInfo, ...]:
        """Return the domain tools visible to this client (lifecycle ``svc.*`` tools are not included)."""
        ...

    async def call_tool(
        self,
        name: str,
        args: Mapping[str, JSON] | None = None,
        *,
        on_progress: ProgressCallback | None = None,
    ) -> ActionResult | OpHandle:
        """Run domain tool ``name``; long tools may return an :class:`OpHandle`. Raises ActionError when it fails and
        NotFound for an unknown (or hidden) tool."""
        ...
