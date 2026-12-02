"""Private MCP client plumbing for :class:`cli_svckit.consumer.SvcClient`.

:class:`Session` owns two connection pools made by an ``Opener`` (the *control* pool: tools, reads, the single
``subscriptions/listen``; the *live* pool: one ``events/stream`` request per live reader). Each connection lives in
its own owner task so the SDK's task groups are entered and left by the same task. Failures are mapped to
:class:`~cli_svckit.api.client.ClientError` subclasses; a dead connection is dropped and the next use reconnects.
"""

from __future__ import annotations

import asyncio
import contextvars
import inspect
import sys
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator, Sequence
from contextlib import AsyncExitStack, asynccontextmanager, contextmanager
from dataclasses import dataclass
from typing import Any

import anyio

from cli_svckit._mcp.events import EventsClientExtension, McpEventsClient
from cli_svckit._mcp.server import Trace
from cli_svckit.api.client import ClientError, NotFound, ProgressCallback, Unavailable
from cli_svckit.api.types import Endpoint

INVALID_PARAMS = -32602
CONNECTION_CLOSED = -32000

#: Opens one connection: enters an SDK ``Client`` into ``stack`` (``extensions`` are passed to it) and returns it.
Opener = Callable[[AsyncExitStack, Sequence[Any]], Awaitable[Any]]

# --- trace propagation (client side) ------------------------------------------------------------------------------

_TRACE: contextvars.ContextVar[Trace | None] = contextvars.ContextVar("svckit_client_trace", default=None)


@contextmanager
def use_trace(trace: Trace | None) -> Iterator[None]:
    """Send ``trace`` as ``_meta.traceparent/tracestate/baggage`` on every request made inside the block."""
    token = _TRACE.set(trace)
    try:
        yield
    finally:
        _TRACE.reset(token)


def trace_meta() -> dict[str, str] | None:
    """The ``_meta`` entries for the current trace context (``None`` when there is none)."""
    trace = _TRACE.get()
    if trace is None:
        return None
    pairs = (("traceparent", trace.traceparent), ("tracestate", trace.tracestate), ("baggage", trace.baggage))
    meta = {k: v for k, v in pairs if v}
    return meta or None


# --- connectors ---------------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class Connectors:
    """Factories for the two real transports; replaced by fakes in tests. Each enters its client into ``stack``."""

    http: Callable[[AsyncExitStack, Endpoint, str, Sequence[Any]], Awaitable[Any]]
    stdio: Callable[[AsyncExitStack, Sequence[str], Sequence[Any]], Awaitable[Any]]


async def _http_connect(stack: AsyncExitStack, endpoint: Endpoint, token: str, extensions: Sequence[Any]) -> Any:
    import httpx2
    from mcp.client.client import Client
    from mcp.client.streamable_http import streamable_http_client
    from mcp.shared._httpx_utils import create_mcp_http_client

    headers = {"Authorization": f"Bearer {token}"}
    if endpoint.unix_socket is not None:
        http = httpx2.AsyncClient(
            headers=headers,
            transport=httpx2.AsyncHTTPTransport(uds=endpoint.unix_socket),
            timeout=httpx2.Timeout(30.0, read=300.0),
        )
        url = "http://localhost/mcp"
    else:
        http = create_mcp_http_client(headers=headers)
        assert endpoint.url is not None
        url = endpoint.url
    stack.push_async_callback(http.aclose)
    client = Client(streamable_http_client(url, http_client=http), extensions=list(extensions), cache=None)
    return await stack.enter_async_context(client)


async def _stdio_connect(stack: AsyncExitStack, argv: Sequence[str], extensions: Sequence[Any]) -> Any:
    from mcp.client.client import Client
    from mcp.client.stdio import StdioServerParameters

    params = StdioServerParameters(command=argv[0], args=list(argv[1:]))
    client = Client(params, extensions=list(extensions), cache=None)
    return await stack.enter_async_context(client)


DEFAULT_CONNECTORS = Connectors(http=_http_connect, stdio=_stdio_connect)


async def memory_open(stack: AsyncExitStack, extensions: Sequence[Any], *, server: Any) -> Any:
    """Connect an SDK ``Client`` straight to an in-process ``MCPServer`` (tests, conformance kit)."""
    from mcp.client.client import Client

    return await stack.enter_async_context(Client(server, extensions=list(extensions), cache=None))


# --- error mapping ------------------------------------------------------------------------------------------------


def _transport_errors() -> tuple[type[BaseException], ...]:
    errors: list[type[BaseException]] = [
        OSError,
        anyio.ClosedResourceError,
        anyio.BrokenResourceError,
        anyio.EndOfStream,
        asyncio.IncompleteReadError,
    ]
    try:
        import httpx2

        errors.append(httpx2.HTTPError)
    except ImportError:  # pragma: no cover
        pass
    try:
        from mcp.client.subscriptions import SubscriptionLost

        errors.append(SubscriptionLost)
    except ImportError:  # pragma: no cover
        pass
    return tuple(errors)


def translate(exc: BaseException) -> ClientError | None:
    """Map an SDK/transport failure to a :class:`ClientError`; ``None`` when ``exc`` is not one we know."""
    from mcp.shared.exceptions import MCPError

    if isinstance(exc, ClientError):
        return exc
    if isinstance(exc, MCPError):
        if exc.code == INVALID_PARAMS:
            return NotFound(exc.message)
        if exc.code == CONNECTION_CLOSED or "closed" in exc.message.lower():
            return Unavailable(exc.message)
        return ClientError(f"{exc.message} (code {exc.code})")
    if isinstance(exc, _transport_errors()):
        return Unavailable(str(exc) or type(exc).__name__)
    if isinstance(exc, ExceptionGroup):
        for sub in exc.exceptions:
            mapped = translate(sub)
            if mapped is not None:
                return mapped
    return None


# --- one connection -----------------------------------------------------------------------------------------------


class _Conn:
    """A connection whose SDK client is entered and left by one owner task."""

    def __init__(self, opener: Opener, extensions: Sequence[Any]) -> None:
        self._opener, self._extensions = opener, extensions
        self.client: Any = None
        self._stop = asyncio.Event()
        self._task: asyncio.Task[None] | None = None

    async def start(self) -> None:
        ready: asyncio.Future[Any] = asyncio.get_running_loop().create_future()
        self._task = asyncio.create_task(self._own(ready))
        try:
            self.client = await ready
        except BaseException:
            await self.stop()
            raise

    async def _own(self, ready: asyncio.Future[Any]) -> None:
        try:
            async with AsyncExitStack() as stack:
                client = await self._opener(stack, self._extensions)
                if not ready.done():
                    ready.set_result(client)
                await self._stop.wait()
        except BaseException as exc:
            if not ready.done():
                ready.set_exception(exc if isinstance(exc, Exception) else ClientError("connection cancelled"))
            elif not isinstance(exc, asyncio.CancelledError):
                print(f"svckit: connection closed with {exc!r}", file=sys.stderr)

    async def stop(self) -> None:
        self._stop.set()
        task, self._task = self._task, None
        if task is not None:
            try:
                await asyncio.wait_for(asyncio.shield(task), 5)
            except (TimeoutError, Exception):
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
        self.client = None


# --- the session --------------------------------------------------------------------------------------------------


class Session:
    """Control + live connection pools of one service, with error mapping and trace propagation."""

    def __init__(self, opener: Opener) -> None:
        self._opener = opener
        self._control: _Conn | None = None
        self._live: _Conn | None = None
        self._live_ext = EventsClientExtension()
        self._lock = asyncio.Lock()
        self._closed = False

    async def _get(self, pool: str) -> _Conn:
        async with self._lock:
            if self._closed:
                raise Unavailable("client is closed")
            conn: _Conn | None = self._control if pool == "control" else self._live
            if conn is not None and conn.client is not None:
                return conn
            exts: list[Any] = [self._live_ext.as_sdk_extension()] if pool == "live" else []
            conn = _Conn(self._opener, exts)
            try:
                await conn.start()
            except Exception as exc:
                raise (translate(exc) or Unavailable(f"cannot connect: {exc!r}")) from exc
            if pool == "control":
                self._control = conn
            else:
                self._live = conn
            return conn

    async def _drop(self, conn: _Conn) -> None:
        if self._control is conn:
            self._control = None
        if self._live is conn:
            self._live = None
        await conn.stop()

    @asynccontextmanager
    async def _guard(self, conn: _Conn) -> AsyncIterator[None]:
        try:
            yield
        except Exception as exc:
            mapped = translate(exc)
            if mapped is None:
                raise
            if isinstance(mapped, Unavailable):
                await self._drop(conn)
            raise mapped from exc

    async def control(self) -> Any:
        """The control pool's SDK client (connecting on first use / after a drop)."""
        return (await self._get("control")).client

    async def server_name(self) -> str:
        """Name the server announced (the tool name, used in ``<tool>://`` URIs)."""
        client = await self.control()
        info = client.server_info
        if info is None or not info.name:
            raise Unavailable("server did not announce its name")
        return str(info.name)

    async def call_tool(
        self, name: str, arguments: dict[str, Any] | None, on_progress: ProgressCallback | None = None
    ) -> Any:
        """Call a tool; returns the SDK ``CallToolResult`` (errors in the result are the caller's to read)."""
        conn = await self._get("control")

        async def progress(done: float, total: float | None, message: str | None) -> None:
            if on_progress is not None:
                out = on_progress(done, total, message or "")
                if inspect.isawaitable(out):
                    await out

        async with self._guard(conn):
            return await conn.client.call_tool(
                name, arguments or {}, progress_callback=progress if on_progress else None, meta=trace_meta()
            )

    async def read_resource(self, uri: str) -> Any:
        """Read a resource; returns the SDK ``ReadResourceResult``."""
        conn = await self._get("control")
        async with self._guard(conn):
            return await conn.client.read_resource(uri, meta=trace_meta())

    @asynccontextmanager
    async def listen_updates(self, uris: Sequence[str]) -> AsyncIterator[AsyncIterator[str]]:
        """One ``subscriptions/listen`` for ``uris``; yields an iterator of updated URIs."""
        from mcp.shared.subscriptions import ResourceUpdated

        conn = await self._get("control")
        async with self._guard(conn), conn.client.listen(resource_subscriptions=list(uris)) as sub:

            async def updates() -> AsyncIterator[str]:
                async with self._guard(conn):
                    async for event in sub:
                        if isinstance(event, ResourceUpdated):
                            yield str(event.uri)

            yield updates()

    async def live_events(self) -> McpEventsClient:
        """Events client on the live pool (a connection of its own, never shared with control requests)."""
        conn = await self._get("live")
        return McpEventsClient(conn.client.session, self._live_ext)

    async def drop_live(self) -> None:
        """Forget a broken live connection (the next :meth:`live_events` reconnects)."""
        conn = self._live
        if conn is not None:
            await self._drop(conn)

    async def aclose(self) -> None:
        """Close both pools."""
        self._closed = True
        for conn in (self._control, self._live):
            if conn is not None:
                await conn.stop()
        self._control = self._live = None
