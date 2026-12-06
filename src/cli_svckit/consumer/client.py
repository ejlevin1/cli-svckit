"""``SvcClient``: the :class:`~cli_svckit.api.client.ServiceClient` implementation (typed API, protocol hidden)."""

from __future__ import annotations

import asyncio
import json
import os
import stat
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping, Sequence
from contextlib import AbstractContextManager, AsyncExitStack, nullcontext
from typing import TYPE_CHECKING, Any, Literal, TypeVar
from urllib.parse import quote

from cli_svckit.api.client import ClientError, NotFound, ProgressCallback, Unavailable
from cli_svckit.api.types import (
    JSON,
    Action,
    ActionError,
    ActionResult,
    Content,
    Endpoint,
    Frame,
    Health,
    LiveEvent,
    McpInfo,
    OpHandle,
    OpStatus,
    ResumeToken,
    Scope,
    SubjectIndex,
    ToolInfo,
)
from cli_svckit.consumer.subscriptions import SubjectUpdate, SubscriptionManager
from cli_svckit.live.cloudevents import from_cloudevent

if TYPE_CHECKING:
    from cli_svckit.api.service import Service

_T = TypeVar("_T")

Runner = Callable[[Sequence[str]], Awaitable[str]]
"""Runs a command and returns its stdout (raises on a failing exit); injectable for tests."""

HEALTH_URI = "svc://health"
LIFECYCLE_PREFIX = "svc."
UNKNOWN_TOOL = "Unknown tool:"  # the server's answer for an unknown (or hidden) tool
LIVE_EVENT = "svckit.live.frame"
SOURCES_EVENT = "svckit.subject.sources"


async def _default_runner(argv: Sequence[str]) -> str:
    proc = await asyncio.create_subprocess_exec(
        *argv, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL, stdin=asyncio.subprocess.DEVNULL
    )
    out, _ = await proc.communicate()
    if proc.returncode != 0:
        raise Unavailable(f"{argv[0]} mcp info failed with exit code {proc.returncode}")
    return out.decode("utf-8", "replace")


def private_file_problem(path: str, *, what: str) -> str | None:
    """Return why ``path`` is not private (owned by this user, no group/other access), or ``None`` when it is."""
    try:
        st = os.stat(path)
    except OSError as exc:
        return f"{what} {path!r} unreadable: {exc.strerror or exc}"
    if hasattr(os, "getuid") and st.st_uid != os.getuid():
        return f"{what} {path!r} is not owned by the current user"
    if stat.S_IMODE(st.st_mode) & 0o077:
        return f"{what} {path!r} has mode {stat.S_IMODE(st.st_mode):04o}; refusing anything looser than 0600"
    return None


def _frame_from_cloudevent(ce: Any) -> Frame:
    if not isinstance(ce, Mapping):
        raise ClientError("live event: expected an object")
    if "specversion" in ce:
        try:
            return from_cloudevent(dict(ce))[1]
        except ValueError as exc:
            raise ClientError(f"live event: {exc}") from exc
    doc = dict(ce)
    doc.setdefault("type", "event")
    return Frame.from_json(doc)


class _Flow:
    """Resolves how to connect (``mcp info`` -> HTTP or stdio) and opens connections for the session."""

    def __init__(
        self,
        argv: Sequence[str],
        runner: Runner,
        connectors: Any,
        *,
        info: McpInfo | None = None,
        token_file: str | None = None,
        http_only: bool = False,
    ) -> None:
        self.argv, self.runner, self.connectors = list(argv), runner, connectors
        self.info: McpInfo | None = info
        self.token_file = token_file
        self.http_only = http_only
        self.transport = "unresolved"
        self.fallback_reason: str | None = None

    async def read_info(self) -> McpInfo:
        out = await self.runner([*self.argv, "mcp", "info", "--json"])
        try:
            info = McpInfo.from_json(json.loads(out))
        except ValueError as exc:
            raise ClientError(f"mcp info: {exc}") from exc
        self.info = info
        return info

    def _http_ready(self, info: McpInfo) -> tuple[Endpoint, str] | str:
        """Endpoint plus token when HTTP may be used, else the reason it may not."""
        ep = info.endpoint
        if ep is None or not info.service.up:
            return "service is not running"
        token_file = self.token_file or ep.token_file
        if (problem := private_file_problem(token_file, what="token file")) is not None:
            return problem
        if ep.unix_socket is not None and (problem := private_file_problem(ep.unix_socket, what="socket")) is not None:
            return problem
        try:
            with open(token_file, encoding="utf-8") as fh:
                token = fh.read().strip()
        except OSError as exc:
            return f"token file unreadable: {exc.strerror or exc}"
        return (ep, token) if token else "token file is empty"

    async def _open_http_only(self, stack: AsyncExitStack, extensions: Sequence[Any], info: McpInfo) -> Any:
        """HTTP to ``info.endpoint`` or :class:`Unavailable`: never runs ``mcp info``, never spawns stdio."""
        ready = self._http_ready(info)
        if isinstance(ready, str):
            self.fallback_reason = ready
            raise Unavailable(ready)
        try:
            client = await self.connectors.http(stack, ready[0], ready[1], extensions)
        except Exception as exc:
            self.fallback_reason = f"endpoint unreachable: {exc!r}"
            raise Unavailable(self.fallback_reason) from exc
        self.transport, self.fallback_reason = "http", None
        return client

    async def open(self, stack: AsyncExitStack, extensions: Sequence[Any]) -> Any:
        info = self.info
        if self.http_only:
            assert info is not None
            return await self._open_http_only(stack, extensions, info)
        if info is None:
            try:
                info = await self.read_info()
            except (OSError, Unavailable) as exc:
                raise Unavailable(f"cannot run mcp info: {exc}") from exc
        for attempt in (0, 1):
            ready = self._http_ready(info)
            if isinstance(ready, str):
                self.fallback_reason = ready
                break
            try:
                client = await self.connectors.http(stack, ready[0], ready[1], extensions)
            except Exception as exc:
                self.fallback_reason = f"endpoint unreachable: {exc!r}"
                if attempt == 0:  # the service may have restarted on a new port: look once more
                    try:
                        info = await self.read_info()
                    except (OSError, ClientError):
                        break
                    continue
                break
            self.transport, self.fallback_reason = "http", None
            return client
        self.transport = "stdio"
        return await self.connectors.stdio(stack, info.stdio, extensions)


class SvcClient:
    """Typed client for a service speaking profile ``svc/1`` (build with :meth:`from_command`/:meth:`in_process`)."""

    def __init__(
        self,
        session: Any,
        *,
        flow: _Flow | None = None,
        in_process_info: McpInfo | None = None,
        reconnect_delay: float = 0.5,
    ) -> None:
        from cli_svckit._mcp.client import Session

        assert isinstance(session, Session)
        self._session = session
        self._flow = flow
        self._info = in_process_info
        self._scope: Scope | None = None  # in-process only: the in-memory server runs a request in the sender's context
        self._subs = SubscriptionManager(self._listen, base_delay=reconnect_delay)

    # --- constructors -------------------------------------------------------------------------------------------

    @classmethod
    def from_command(
        cls, argv: Sequence[str], *, runner: Runner | None = None, connectors: Any = None, reconnect_delay: float = 0.5
    ) -> SvcClient:
        """Connect to the tool ``argv`` (e.g. ``["example-tool"]``): run ``<argv> mcp info --json``, use HTTP when the
        service is up and its token file is private, else spawn the ``stdio`` command. ``connectors`` is for tests."""
        from cli_svckit._mcp.client import DEFAULT_CONNECTORS, Session

        flow = _Flow(argv, runner or _default_runner, connectors or DEFAULT_CONNECTORS)
        return cls(Session(flow.open), flow=flow, reconnect_delay=reconnect_delay)

    @classmethod
    def from_info(
        cls,
        info: McpInfo,
        *,
        token_file: str | os.PathLike[str] | None = None,
        connectors: Any = None,
        reconnect_delay: float = 0.5,
    ) -> SvcClient:
        """Connect over HTTP to ``info.endpoint`` only (e.g. with an operator token: pass its ``token_file``).

        The token comes from ``token_file`` or ``info.endpoint.token_file`` and must be private like the one
        :meth:`from_command` uses. No endpoint, a service that is down or a loose/unreadable token file raise
        :class:`Unavailable` on first use; this never runs ``mcp info`` and never spawns the stdio command.
        ``connectors`` is for tests.
        """
        from cli_svckit._mcp.client import DEFAULT_CONNECTORS, Session

        async def no_runner(argv: Sequence[str]) -> str:  # pragma: no cover - http_only never reads mcp info
            raise Unavailable("from_info never runs mcp info")

        flow = _Flow(
            info.stdio,
            no_runner,
            connectors or DEFAULT_CONNECTORS,
            info=info,
            token_file=None if token_file is None else os.fspath(token_file),
            http_only=True,
        )
        return cls(Session(flow.open), flow=flow, reconnect_delay=reconnect_delay)

    @classmethod
    def in_process(cls, service: Service, *, scope: Scope = "operator", reconnect_delay: float = 0.5) -> SvcClient:
        """Connect to ``service`` through an in-memory transport (tests and the conformance kit).

        ``scope`` is the scope every request runs as (default ``operator``: all domain tools visible).
        """
        from cli_svckit._mcp.client import Session, memory_open
        from cli_svckit._mcp.server import build_server
        from cli_svckit._mcp.tools import using_scope

        with using_scope(scope):  # validates the scope early
            pass
        server = build_server(service)

        async def opener(stack: AsyncExitStack, extensions: Sequence[Any]) -> Any:
            return await memory_open(stack, extensions, server=server)

        info = McpInfo("2026-07-28", "svc/1", service.service_state(), None, service.stdio)
        client = cls(Session(opener), in_process_info=info, reconnect_delay=reconnect_delay)
        client._scope = scope
        return client

    # --- plumbing -----------------------------------------------------------------------------------------------

    @property
    def transport(self) -> str:
        """``"http"``, ``"stdio"``, ``"memory"`` or ``"unresolved"`` (before the first request)."""
        return "memory" if self._flow is None else self._flow.transport

    @property
    def fallback_reason(self) -> str | None:
        """Why HTTP was not used (stdio fallback), or ``None``."""
        return None if self._flow is None else self._flow.fallback_reason

    def _scoped(self) -> AbstractContextManager[None]:
        """Mark the requests made inside with this client's scope (in-process only; HTTP scope comes from the token)."""
        if self._scope is None:
            return nullcontext()
        from cli_svckit._mcp.tools import using_scope

        return using_scope(self._scope)

    def _listen(self, uris: Sequence[str]) -> Any:
        return self._session.listen_updates(uris)

    async def _uri(self, kind: str, *parts: str) -> str:
        return f"{await self._session.server_name()}://{kind}/" + "/".join(parts)

    async def _read_text(self, uri: str) -> tuple[str, str, int | None]:
        result = await self._session.read_resource(uri)
        if not result.contents:
            raise NotFound(f"empty resource {uri}")
        item = result.contents[0]
        text = getattr(item, "text", None)
        if text is None:
            raise ClientError(f"resource {uri} is binary")
        return str(text), str(getattr(item, "mime_type", "") or ""), getattr(result, "ttl_ms", None)

    async def _read_json(self, uri: str) -> Any:
        text, _, _ = await self._read_text(uri)
        try:
            return json.loads(text)
        except ValueError as exc:
            raise ClientError(f"resource {uri}: invalid JSON") from exc

    # --- ServiceClient ------------------------------------------------------------------------------------------

    async def info(self) -> McpInfo:
        """The connection info in use (``mcp info``), or a synthetic one for an in-process client."""
        if self._flow is not None:
            await self._session.control()
            assert self._flow.info is not None
            return self._flow.info
        assert self._info is not None
        return self._info

    async def health(self) -> Health:
        """Current health; with the service down the status reports it."""
        return _parse(Health.from_json, await self._read_json(HEALTH_URI))

    async def watch_health(self) -> AsyncIterator[Health]:
        """Yield health now and on every change (also after a reconnect)."""
        gen = self._subs.watch(HEALTH_URI)
        try:
            async for _ in gen:
                yield await self.health()
        finally:
            await gen.aclose()

    async def call(
        self,
        action: Action,
        args: Mapping[str, JSON] | None = None,
        *,
        on_progress: ProgressCallback | None = None,
    ) -> ActionResult | OpHandle:
        """Run ``action``; returns an :class:`OpHandle` when the service continues it in the background."""
        action = Action(action)
        with self._scoped():
            result = await self._session.call_tool(f"svc.{action.value}", dict(args or {}), on_progress)
        body = result.structured_content
        if result.is_error:
            err = body.get("error") if isinstance(body, Mapping) else None
            if isinstance(err, Mapping):
                raise _parse(ActionError.from_json, err)
            text = next((getattr(c, "text", "") for c in result.content if getattr(c, "text", None)), "")
            raise ClientError(text or f"{action.value} failed")
        if not isinstance(body, Mapping):
            raise ClientError(f"{action.value}: result has no structured content")
        if "op" in body:
            return _parse(lambda d: OpHandle.from_json(d, action), body)
        return _parse(ActionResult.from_json, body)

    # --- ToolClient -------------------------------------------------------------------------------------------------

    async def _tools_page(self, cursor: str | None) -> Any:
        """One ``tools/list`` page on the control connection, with the session's error mapping."""
        from cli_svckit._mcp.client import trace_meta

        session = self._session
        conn = await session._get("control")
        with self._scoped():
            async with session._guard(conn):
                return await conn.client.list_tools(cursor=cursor, meta=trace_meta())

    async def list_tools(self) -> tuple[ToolInfo, ...]:
        """The domain tools this connection may see (``svc.*`` lifecycle tools left out)."""
        tools: list[ToolInfo] = []
        cursor: str | None = None
        while True:
            result = await self._tools_page(cursor)
            for tool in result.tools:
                if tool.name.startswith(LIFECYCLE_PREFIX):
                    continue
                tools.append(_parse(ToolInfo.from_json, tool.model_dump(mode="json", by_alias=True, exclude_none=True)))
            cursor = getattr(result, "next_cursor", None)
            if not cursor:
                return tuple(tools)

    async def call_tool(
        self,
        name: str,
        args: Mapping[str, JSON] | None = None,
        *,
        on_progress: ProgressCallback | None = None,
    ) -> ActionResult | OpHandle:
        """Run domain tool ``name``; returns an :class:`OpHandle` (follow it with :meth:`op`/:meth:`watch_op`) when
        the tool continues in the background. Raises ActionError when it fails, NotFound for an unknown or hidden
        tool and ValueError for a lifecycle ``svc.*`` tool (use :meth:`call`)."""
        if name.startswith(LIFECYCLE_PREFIX):
            raise ValueError(f"{name!r} is a lifecycle tool: use call()")
        with self._scoped():
            result = await self._session.call_tool(name, dict(args or {}), on_progress)
        body = result.structured_content
        if result.is_error:
            err = body.get("error") if isinstance(body, Mapping) else None
            if isinstance(err, Mapping):
                raise _parse(ActionError.from_json, err)
            text = next((getattr(c, "text", "") for c in result.content if getattr(c, "text", None)), "")
            if text.startswith(UNKNOWN_TOOL):
                raise NotFound(text)
            raise ClientError(text or f"{name} failed")
        if not isinstance(body, Mapping):
            raise ClientError(f"{name}: result has no structured content")
        if "op" in body:
            return _parse(lambda d: OpHandle.from_json(d, tool=name), body)
        return _parse(ActionResult.from_json, body)

    async def op(self, handle: OpHandle) -> OpStatus:
        """Status of an operation; raises NotFound for an unknown handle."""
        return _parse(OpStatus.from_json, await self._read_json(handle.uri))

    async def watch_op(self, handle: OpHandle) -> AsyncIterator[OpStatus]:
        """Yield the status on every change until it is terminal."""
        gen = self._subs.watch(handle.uri)
        try:
            async for _ in gen:
                status = await self.op(handle)
                yield status
                if status.state.terminal:
                    return
        finally:
            await gen.aclose()

    async def index(self, subject: str) -> SubjectIndex:
        """What the service offers for ``subject`` (resources and live sources)."""
        uri = await self._uri("subject", quote(subject, safe=""))
        return _parse(SubjectIndex.from_json, await self._read_json(uri))

    async def read(self, subject: str, name: str) -> Content:
        """Read resource ``name`` of ``subject``."""
        uri = await self._uri("subject", quote(subject, safe=""), quote(name, safe=""))
        result = await self._session.read_resource(uri)
        if not result.contents:
            raise NotFound(f"empty resource {uri}")
        return _content_of(result)

    async def watch_resource(self, subject: str, name: str | None = None) -> AsyncIterator[Content]:
        """Yield resource ``name`` of ``subject`` now and after every update (the index when ``name`` is None)."""
        uri = await self._uri("subject", quote(subject, safe=""), *(() if name is None else (quote(name, safe=""),)))
        gen = self._subs.watch(uri)
        try:
            async for _ in gen:
                result = await self._session.read_resource(uri)
                if not result.contents:
                    raise NotFound(f"empty resource {uri}")
                yield _content_of(result)
        finally:
            await gen.aclose()

    def _event_stream(self, event: str, args: dict[str, Any], cursor: str | None = None) -> Any:
        """An ``EventStream`` of ``event`` on the live connection (re-resolved on every (re)connect)."""
        from cli_svckit._mcp.events import Disconnected, EventStream

        session = self._session

        class Pooled:
            """``EventsClient`` that re-resolves the live connection on every (re)connect."""

            async def stream(
                self, name: str, args: Any = None, *, cursor: str | None = None, on_cursor: Any = None
            ) -> Any:
                try:
                    events = await session.live_events()
                except Unavailable as exc:
                    raise Disconnected(str(exc)) from exc
                try:
                    async for occ in events.stream(name, args, cursor=cursor, on_cursor=on_cursor):
                        yield occ
                except Disconnected:
                    await session.drop_live()
                    raise

        return EventStream(Pooled(), event, args, cursor=cursor)  # type: ignore[arg-type]

    async def watch_subject(self, subject: str) -> AsyncIterator[SubjectUpdate]:
        """Yield a :class:`SubjectUpdate` signal whenever ``subject`` changes (refetch with ``read``/``index``).

        Yields ``index`` once the watch is established and again after every reconnect (updates are not
        replayed), ``resource`` when a resource of the subject was updated and ``sources`` when a live source
        was added, ended or pruned. Updates carry no resource payload.
        """
        queue: asyncio.Queue[tuple[Literal["index", "resource", "sources"], str | None]] = asyncio.Queue()
        tasks: dict[str | None, asyncio.Task[None]] = {}
        sub = quote(subject, safe="")

        async def pump(name: str | None, kind: Literal["index", "resource"]) -> None:
            uri = await self._uri("subject", sub, *(() if name is None else (quote(name, safe=""),)))
            first = True
            async for _ in self._subs.watch(uri):
                if kind == "index":
                    queue.put_nowait(("index", None))
                    await sync_resources()
                elif first:
                    pass  # the initial read-now signal of a resource watch is not a change
                else:
                    queue.put_nowait(("resource", name))
                first = False

        async def sync_resources() -> None:
            try:
                names = {r.name for r in (await self.index(subject)).resources}
            except (ClientError, NotFound):
                return
            for name in names - set(tasks):
                tasks[name] = asyncio.create_task(pump(name, "resource"))
            for name in [n for n in tasks if n is not None and n not in names]:
                tasks.pop(name).cancel()

        async def sources() -> None:
            try:
                # the first event is the current list: a spare signal is cheaper than a missed change
                async for _ in self._event_stream(SOURCES_EVENT, {"subject": subject}):
                    queue.put_nowait(("sources", None))
            except Exception:  # noqa: BLE001 - an old server without the sources event: no source signals
                return

        tasks[None] = asyncio.create_task(pump(None, "index"))
        extra = asyncio.create_task(sources())
        rev = 0
        try:
            while True:
                kind, name = await queue.get()
                rev += 1
                yield SubjectUpdate(kind, name, rev)
        finally:
            running = [extra, *tasks.values()]
            for task in running:
                task.cancel()
            await asyncio.gather(*running, return_exceptions=True)

    async def live(
        self, source: str, *, resume: ResumeToken | None = None, replay: Literal["none", "buffer"] = "none"
    ) -> AsyncIterator[LiveEvent]:
        """Yield frames of live ``source`` (own connection; reconnects and resumes from the last cursor).

        ``replay="buffer"`` (without ``resume``) first delivers the frames the provider still buffers (a ``gap``
        first when older ones were dropped), then follows live, with no loss or duplicate. A server that does not
        know the option behaves as ``"none"``.
        """
        from cli_svckit._mcp.events import Occurrence

        args: dict[str, Any] = {"source": source}
        if replay == "buffer":
            args["replay"] = "buffer"
            args["replay_id"] = uuid.uuid4().hex  # own feed on the server; stable across this stream's reconnects
        stream = self._event_stream(LIVE_EVENT, args, resume)
        occ: Occurrence
        async for occ in stream:
            yield LiveEvent(source, _frame_from_cloudevent(occ.data), ResumeToken(occ.cursor), occ.truncated)

    async def aclose(self) -> None:
        """Release every connection and stop the subscription."""
        await self._subs.aclose()
        await self._session.aclose()

    async def __aenter__(self) -> SvcClient:
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self.aclose()


def _content_of(result: Any) -> Content:
    item = result.contents[0]
    mime = str(getattr(item, "mime_type", "") or "application/octet-stream")
    ttl = getattr(result, "ttl_ms", None)
    if getattr(item, "text", None) is not None:
        return Content(mime, text=str(item.text), ttl_ms=ttl)
    import base64

    return Content(mime, data=base64.b64decode(item.blob), ttl_ms=ttl)


def _parse(fn: Callable[[Any], _T], doc: Any) -> _T:
    try:
        return fn(doc)
    except ActionError:
        raise
    except (ValueError, TypeError, KeyError) as exc:
        raise ClientError(f"unexpected service response: {exc}") from exc


__all__ = ["SvcClient", "private_file_problem"]
