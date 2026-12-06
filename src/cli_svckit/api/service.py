"""Provider side: describe a service with :class:`Service` and its decorators; nothing here talks to a transport.

``Service`` only stores registrations. The private server reads them; :func:`serve_http` and
:func:`cli_svckit.api.cli.make_cli` load the server lazily.

Example::

    service = Service("example-tool", version="1.2.0", state_dir=Path("~/.example-tool").expanduser())

    @service.action(Action.START)
    async def start(ctx: ActionContext, args: Mapping[str, JSON]) -> ActionResult:
        await ctx.progress(1, 2, "starting")
        return ActionResult(ok=True, message="started")
"""

from __future__ import annotations

import asyncio
import copy
import importlib
import inspect
import re
import threading
import time
import weakref
from collections import deque
from collections.abc import AsyncIterator, Awaitable, Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, TypeVar, cast

from cli_svckit.api.types import (
    AUDIENCES,
    DEFAULT_HINTS,
    HEALTH_SCHEMA,
    JSON,
    LONG_MODES,
    PROFILE,
    PROFILE_REVISION,
    PROTOCOL_VERSION,
    Action,
    ActionError,
    ActionHints,
    ActionResult,
    Audience,
    Content,
    Frame,
    FrameType,
    Health,
    OpHandle,
    OpState,
    OpStatus,
    PeerCreds,
    ResourceSpec,
    Scope,
    ServiceState,
    SourceInfo,
    SourceStatus,
    SubjectIndex,
    SubjectPattern,
    ToolInfo,
)
from cli_svckit.contract.envelope import new_op_id
from cli_svckit.live.frames import redact

ProgressReporter = Callable[[float, "float | None", str], Awaitable[None]]
"""``async (done, total, message)``: how the server forwards :meth:`ActionContext.progress`."""

ActionHandler = Callable[["ActionContext", Mapping[str, JSON]], Awaitable["ActionResult | OpHandle"]]
"""``async (ctx, args) -> ActionResult | OpHandle``."""
ToolHandler = Callable[["ToolContext", Mapping[str, JSON]], Awaitable["ActionResult | OpHandle"]]
"""``async (ctx, args) -> ActionResult | OpHandle`` of a domain tool (raise :class:`ActionError` to fail)."""
OpLookup = Callable[[str], "OpStatus | None"]
"""``(op_id) -> OpStatus | None``: read-through for operations the store does not hold (a provider-owned journal)."""
HealthHandler = Callable[[], Awaitable[Health]]
"""``async () -> Health``: cheap, called often."""
DoctorHandler = Callable[["ActionContext", bool], Awaitable[Health]]
"""``async (ctx, deep) -> Health``: thorough checks; may report progress."""
SubjectIndexHandler = Callable[[str], Awaitable[SubjectIndex]]
"""``async (subject) -> SubjectIndex``."""
SubjectResourceHandler = Callable[[str], Awaitable[Content]]
"""``async (subject) -> Content``."""
FrameListener = Callable[["Frame | None"], None]
"""Called with each emitted frame, and with ``None`` once when the source ends. Must not block."""

_F = TypeVar("_F", bound=Callable[..., Any])


class MissingFeature(RuntimeError):
    """A part of the library this call needs is not available in this build (exit code 2 in the CLI)."""


def load_join(module: str, attr: str) -> Any:
    """Import ``module`` lazily and return ``attr``; raise :class:`MissingFeature` when the module is absent.

    Only a missing ``module`` itself (or a parent package) maps to MissingFeature; an ImportError raised inside an
    existing module propagates unchanged.
    """
    try:
        mod = importlib.import_module(module)
    except ModuleNotFoundError as exc:
        parts = module.split(".")
        prefixes = {".".join(parts[:i]) for i in range(1, len(parts) + 1)}
        if exc.name in prefixes:
            raise MissingFeature(f"{module} is not available in this build of cli-svckit") from exc
        raise
    try:
        return getattr(mod, attr)
    except AttributeError:
        raise MissingFeature(f"{module}.{attr} is not available in this build of cli-svckit") from None


# --- operations -----------------------------------------------------------------------------------------------------


class _Watch:
    """Latest-value mailbox of one ``listen`` call: progress updates coalesce, the terminal status is never lost."""

    def __init__(self) -> None:
        self.latest: OpStatus | None = None
        self.changed = asyncio.Event()

    def push(self, status: OpStatus) -> None:
        self.latest = status
        self.changed.set()


class OpStore:
    """In-memory registry of long-running operations (one event loop; no method blocks).

    ``start`` returns a handle, ``update``/``finish`` change it, ``get`` reads it and ``listen`` follows it until it
    reaches a terminal state. Finished operations are kept up to ``keep_finished`` (oldest dropped first).

    ``lookup`` (sync ``(op_id) -> OpStatus | None``) is consulted by ``get`` for ids the store does not hold, e.g. a
    provider's own journal of older operations. Looked-up operations are read-only here.
    """

    def __init__(
        self,
        *,
        clock: Callable[[], float] = time.time,
        keep_finished: int = 256,
        lookup: OpLookup | None = None,
    ) -> None:
        self._clock = clock
        self._keep = keep_finished
        self._lookup = lookup
        self._ops: dict[str, OpStatus] = {}
        self._finished: deque[str] = deque()
        self._watches: dict[str, set[_Watch]] = {}

    def start(self, action: Action | str | None = None, message: str = "", *, tool: str | None = None) -> OpHandle:
        """Register a new working operation for a lifecycle ``action`` or a domain ``tool`` (exactly one)."""
        if (action is None) == (tool is None):
            raise ValueError("start needs exactly one of action or tool")
        op_id = new_op_id(self._clock)
        while op_id in self._ops:
            op_id = new_op_id(self._clock)
        handle = OpHandle(id=op_id, action=None, tool=tool) if action is None else OpHandle(op_id, Action(action))
        self._ops[op_id] = OpStatus(handle=handle, state=OpState.WORKING, message=message)
        return handle

    @property
    def lookup(self) -> OpLookup | None:
        """The read-through for unknown ids (None when not set)."""
        return self._lookup

    def set_lookup(self, lookup: OpLookup | None) -> None:
        """Set (or clear) the read-through for unknown ids."""
        self._lookup = lookup

    def get(self, handle: OpHandle | str) -> OpStatus | None:
        """Return the current status (by handle or id), or None when unknown or evicted.

        Ids the store does not hold are read through ``lookup`` when one is set.
        """
        op_id = handle if isinstance(handle, str) else handle.id
        status = self._ops.get(op_id)
        if status is None and self._lookup is not None:
            status = self._lookup(op_id)
        return status

    def _require(self, handle: OpHandle | str) -> OpStatus:
        """Return a status this store holds (looked-up operations cannot be changed here)."""
        status = self._ops.get(handle if isinstance(handle, str) else handle.id)
        if status is None:
            raise KeyError(f"unknown operation {handle if isinstance(handle, str) else handle.id!r}")
        return status

    def _set(self, status: OpStatus) -> None:
        self._ops[status.handle.id] = status
        for watch in self._watches.get(status.handle.id, ()):
            watch.push(status)

    def update(self, handle: OpHandle | str, *, progress: float | None = None, message: str | None = None) -> OpStatus:
        """Record progress (0..1, clamped) and/or a message on a working operation. Finished ones are left as is."""
        status = self._require(handle)
        if status.state.terminal:
            return status
        if progress is not None:
            progress = min(1.0, max(0.0, float(progress)))
        new = replace(
            status,
            progress=status.progress if progress is None else progress,
            message=status.message if message is None else message,
        )
        self._set(new)
        return new

    def finish(
        self,
        handle: OpHandle | str,
        *,
        result: ActionResult | None = None,
        error: ActionError | None = None,
        cancelled: bool = False,
        message: str | None = None,
    ) -> OpStatus:
        """Finish an operation: ``completed`` with ``result``, ``failed`` with ``error`` or ``cancelled``.

        A ``result`` with ``ok=False`` also counts as failed. Finishing twice keeps the first outcome.
        """
        status = self._require(handle)
        if status.state.terminal:
            return status
        if sum((result is not None, error is not None, cancelled)) != 1:
            raise ValueError("finish needs exactly one of result, error or cancelled")
        if cancelled:
            state = OpState.CANCELLED
        elif error is not None:
            state = OpState.FAILED
        else:
            assert result is not None
            state = OpState.COMPLETED if result.ok else OpState.FAILED
        if message is None:
            message = error.message if error is not None else (result.message if result is not None else "cancelled")
        new = replace(
            status,
            state=state,
            progress=1.0 if state is OpState.COMPLETED else status.progress,
            message=message,
            result=result,
            error=None if error is None else error.to_json(),
        )
        self._set(new)
        self._finished.append(new.handle.id)
        while len(self._finished) > self._keep:
            old = self._finished.popleft()
            self._ops.pop(old, None)
        return new

    async def listen(self, handle: OpHandle | str) -> AsyncIterator[OpStatus]:
        """Yield the current status, then each change (intermediate progress may coalesce) until terminal.

        An operation found only through ``lookup`` yields its status once (nothing here can change it).
        """
        op_id = handle if isinstance(handle, str) else handle.id
        if op_id not in self._ops:
            looked = self.get(op_id)
            if looked is None:
                raise KeyError(f"unknown operation {op_id!r}")
            yield looked
            return
        status = self._require(handle)
        watch = _Watch()
        self._watches.setdefault(op_id, set()).add(watch)
        try:
            yield status
            last = status
            while not last.state.terminal:
                await watch.changed.wait()
                watch.changed.clear()
                current = watch.latest
                if current is None or current == last:
                    continue
                last = current
                yield current
        finally:
            watches = self._watches.get(op_id)
            if watches is not None:
                watches.discard(watch)
                if not watches:
                    del self._watches[op_id]


@dataclass
class ActionContext:
    """What an action handler gets besides its arguments.

    ``progress`` forwards to the caller (when it asked for progress) and, when the action runs as an operation
    (``op`` set), records it in ``ops``.
    """

    service: Service
    action: Action
    ops: OpStore = field(default_factory=OpStore)
    op: OpHandle | None = None
    reporter: ProgressReporter | None = None

    async def progress(self, done: float, total: float | None = None, message: str = "") -> None:
        """Report progress: ``done`` of ``total`` units (total unknown when None)."""
        if self.op is not None:
            fraction = done / total if total else None
            self.ops.update(self.op, progress=fraction, message=message)
        if self.reporter is not None:
            await self.reporter(done, total, message)


@dataclass
class ToolContext:
    """What a domain tool handler gets besides its arguments.

    ``scope`` is what the caller may do (``reader`` or ``operator``); ``peer`` the credentials of the calling process
    when the transport can tell (None otherwise). ``progress`` behaves as :meth:`ActionContext.progress`.
    """

    service: Service
    tool: str
    scope: Scope = "reader"
    peer: PeerCreds | None = None
    ops: OpStore = field(default_factory=OpStore)
    op: OpHandle | None = None
    reporter: ProgressReporter | None = None

    async def progress(self, done: float, total: float | None = None, message: str = "") -> None:
        """Report progress: ``done`` of ``total`` units (total unknown when None)."""
        if self.op is not None:
            fraction = done / total if total else None
            self.ops.update(self.op, progress=fraction, message=message)
        if self.reporter is not None:
            await self.reporter(done, total, message)


# --- live sources ---------------------------------------------------------------------------------------------------


class Source:
    """A live stream of frames. ``emit`` never blocks: frames go to listeners and a bounded snapshot buffer.

    Frames without ``id``/``time`` are stamped (``id`` is a per-source counter). When the buffer is full the oldest
    frame is dropped and counted in :attr:`dropped`. ``on_first``/``on_last`` run when the first listener attaches
    and the last one leaves (start/stop producing).
    """

    def __init__(
        self,
        id: str,
        *,
        title: str,
        frames: Iterable[FrameType | str],
        on_first: Callable[[], None] | None = None,
        on_last: Callable[[], None] | None = None,
        snapshot_size: int = 256,
        clock: Callable[[], float] = time.time,
        on_change: Callable[[], None] | None = None,
        redactor: Callable[[], Callable[[Frame], Frame | None] | None] | None = None,
    ) -> None:
        if snapshot_size < 1:
            raise ValueError("snapshot_size must be >= 1")
        self.id = id
        self.title = title
        self.frames: tuple[FrameType | str, ...] = tuple(frames)
        self._on_first = on_first
        self._on_last = on_last
        self._clock = clock
        self._buffer: deque[Frame] = deque(maxlen=snapshot_size)
        self._listeners: list[FrameListener] = []
        self._lock = threading.Lock()
        self._seq = 0
        self._dropped = 0
        self._ended = False
        self._on_change = on_change
        self._redactor = redactor
        self._status: Frame | None = None

    @property
    def active(self) -> bool:
        """False once :meth:`end` was called."""
        return not self._ended

    @property
    def dropped(self) -> int:
        """Frames evicted from the snapshot buffer so far."""
        return self._dropped

    @property
    def last_id(self) -> str | None:
        """Id of the newest frame, or None before the first one."""
        return None if self._seq == 0 else str(self._seq)

    def info(self) -> SourceInfo:
        """Return the :class:`SourceInfo` for an index."""
        return SourceInfo(
            id=self.id, title=self.title, frames=self.frames, active=self.active, status=self._source_status()
        )

    def _source_status(self) -> SourceStatus | None:
        """The newest ``status`` frame as :class:`SourceStatus` (redacted like frames), or None."""
        with self._lock:
            frame = self._status
        if frame is None:
            return None
        redacted = redact(frame, self._redactor() if self._redactor is not None else None)
        if redacted is None:
            return None
        frame = redacted
        data = frame.data
        if not isinstance(data, dict) or not isinstance(data.get("state"), str) or not data["state"]:
            return None
        text = data.get("text", data.get("message"))
        return SourceStatus(state=data["state"], text=text if isinstance(text, str) else None, time=frame.time)

    def emit(self, frame: Frame) -> Frame:
        """Append ``frame`` (stamped) and hand it to every listener. Returns the stamped frame.

        Listener errors are swallowed (a broken listener is removed). Emitting after :meth:`end` raises
        RuntimeError.
        """
        with self._lock:
            if self._ended:
                raise RuntimeError(f"source {self.id!r} has ended")
            self._seq += 1
            stamped = replace(
                frame,
                id=str(self._seq) if frame.id is None else frame.id,
                time=self._clock() if frame.time is None else frame.time,
            )
            if len(self._buffer) == self._buffer.maxlen:
                self._dropped += 1
            self._buffer.append(stamped)
            if stamped.type == FrameType.STATUS:
                self._status = stamped
            listeners = list(self._listeners)
        self._deliver(listeners, stamped)
        return stamped

    def end(self) -> None:
        """Mark the source finished and tell listeners (``None``). Idempotent."""
        with self._lock:
            if self._ended:
                return
            self._ended = True
            listeners = list(self._listeners)
        self._deliver(listeners, None)
        if self._on_change is not None:
            self._on_change()

    def _deliver(self, listeners: list[FrameListener], frame: Frame | None) -> None:
        for listener in listeners:
            try:
                listener(frame)
            except Exception:
                self._drop(listener)

    def _drop(self, listener: FrameListener) -> None:
        last = False
        with self._lock:
            if listener in self._listeners:
                self._listeners.remove(listener)
                last = not self._listeners
        if last and self._on_last is not None:
            self._on_last()

    def add_listener(self, listener: FrameListener) -> Callable[[], None]:
        """Attach ``listener``; returns a function that detaches it. An ended source calls it with None at once."""
        first = False
        with self._lock:
            ended = self._ended
            if not ended:
                self._listeners.append(listener)
                first = len(self._listeners) == 1
        if ended:
            listener(None)
            return lambda: None
        if first and self._on_first is not None:
            self._on_first()
        return lambda: self._drop(listener)

    def snapshot(self) -> tuple[Frame, ...]:
        """Return the buffered frames, oldest first."""
        with self._lock:
            return tuple(self._buffer)

    def frames_after(self, last_id: str | None) -> tuple[tuple[Frame, ...], bool]:
        """Return buffered frames newer than ``last_id`` and whether some were lost (evicted or unknown id).

        ``last_id=None`` returns the whole buffer; truncated is then True when frames were already dropped.
        """
        with self._lock:
            frames = tuple(self._buffer)
        if last_id is None:
            return frames, self._dropped > 0
        for i, f in enumerate(frames):
            if f.id == last_id:
                return frames[i + 1 :], False
        if last_id == self.last_id:
            return (), False
        return frames, True


# --- the service ----------------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class ActionRegistration:
    """An action handler with its effective hints."""

    action: Action
    handler: ActionHandler
    hints: ActionHints


@dataclass(frozen=True)
class ToolRegistration:
    """A domain tool: its handler, input schema, hints and audience."""

    name: str
    handler: ToolHandler
    input_schema: Mapping[str, JSON]
    hints: ActionHints
    audience: Audience = "operator"
    title: str = ""
    description: str = ""

    def info(self) -> ToolInfo:
        """Return the :class:`ToolInfo` clients see for this tool."""
        return ToolInfo(
            name=self.name,
            title=self.title,
            description=self.description,
            input_schema=copy.deepcopy(self.input_schema),
            hints=self.hints,
            audience=self.audience,
        )


_SEGMENT = re.compile(r"[a-z][a-z0-9_-]*")
_MAX_TOOL_NAME = 128
RESERVED_NAMESPACE = "svc"
"""First name segment reserved for the lifecycle tools; no domain tool may use it."""


def _check_tool(
    service: Service,
    name: str,
    input_schema: Mapping[str, JSON],
    hints: ActionHints,
    audience: str,
) -> None:
    """Raise ValueError when a domain tool registration breaks a naming, schema or audience rule."""
    if not isinstance(name, str) or not name:
        raise ValueError("tool name must be a non-empty string")
    if name.split(".", 1)[0] == RESERVED_NAMESPACE:
        raise ValueError(f"tool name {name!r}: the {RESERVED_NAMESPACE!r} namespace is reserved for lifecycle tools")
    prefix = f"{service.tool}."
    if not name.startswith(prefix):
        raise ValueError(f"tool name {name!r} must start with {prefix!r}")
    if len(name) > _MAX_TOOL_NAME:
        raise ValueError(f"tool name {name!r} is longer than {_MAX_TOOL_NAME} characters")
    rest = name[len(prefix) :]
    if not rest or not all(_SEGMENT.fullmatch(seg) for seg in rest.split(".")):
        raise ValueError(f"tool name {name!r}: each segment after {prefix!r} must match [a-z][a-z0-9_-]*")
    if name in service.tools:
        raise ValueError(f"tool {name!r} is already registered")
    if not isinstance(input_schema, Mapping) or input_schema.get("type") != "object":
        raise ValueError(f'tool {name!r}: input_schema must be a JSON object schema (with "type": "object")')
    if not isinstance(hints, ActionHints):
        raise ValueError(f"tool {name!r}: hints must be an ActionHints")
    if hints.long not in LONG_MODES:
        raise ValueError(f"tool {name!r}: hints.long must be one of {', '.join(LONG_MODES)}")
    if audience not in AUDIENCES:
        raise ValueError(f"tool {name!r}: audience must be one of {', '.join(AUDIENCES)}")
    if audience == "reader" and (not hints.read_only or hints.destructive):
        raise ValueError(f"tool {name!r}: a reader tool must be read-only and not destructive")


class _ToolName(str):
    """The service's command name that is also the :meth:`Service.tool` decorator (``service.tool("x.y", ...)``).

    It compares, hashes, formats and serialises exactly like the plain string.
    """

    _service: Service

    def __new__(cls, value: str, service: Service) -> _ToolName:
        obj = super().__new__(cls, value)
        obj._service = service
        return obj

    def __call__(
        self,
        name: str,
        *,
        input_schema: Mapping[str, JSON],
        hints: ActionHints,
        audience: Audience = "operator",
        title: str = "",
        description: str = "",
    ) -> Callable[[_F], _F]:
        """Register ``async (ctx: ToolContext, args) -> ActionResult | OpHandle`` as the domain tool ``name``.

        ``name`` is ``<tool>.<segment>[.<segment>...]`` (segments ``[a-z][a-z0-9_-]*``, at most 128 characters; the
        ``svc`` namespace is reserved); ``input_schema`` is a JSON object schema (copied); ``hints.long`` is the tool's
        long mode; a ``reader`` tool must be read-only and not destructive. Every refusal is a ValueError.
        """
        return self._service._tool_decorator(
            name, input_schema=input_schema, hints=hints, audience=audience, title=title, description=description
        )

    def __reduce__(self) -> tuple[type[str], tuple[str]]:
        return (str, (str(self),))


def _down() -> ServiceState:
    return ServiceState(up=False, pid=None)


class Service:
    """Registrations of one service: actions, health, doctor, leases, subjects and live sources.

    ``tool`` is the command name; ``state_dir`` holds the endpoint token file; ``state`` reports whether the service
    process runs (default: always down). ``stdio`` is the argv that serves the profile over stdio, advertised by
    ``mcp info``; it defaults to ``[tool, "svc", "mcp"]``. Pass an absolute argv (ending ``svc mcp``) when the tool
    is not on PATH.
    """

    def __init__(
        self,
        tool: str,
        *,
        version: str,
        title: str = "",
        state_dir: Path | None = None,
        subjects: Iterable[SubjectPattern] = (),
        state: Callable[[], ServiceState] = _down,
        stdio: Sequence[str] | None = None,
    ) -> None:
        if not tool:
            raise ValueError("tool must be a non-empty command name")
        if stdio is None:
            self.stdio: tuple[str, ...] = (tool, "svc", "mcp")
        else:
            if isinstance(stdio, str) or not stdio or not all(isinstance(a, str) and a for a in stdio):
                raise ValueError("stdio must be a non-empty sequence of non-empty strings (an argv)")
            self.stdio = tuple(stdio)
        self._tool_name = _ToolName(tool, self)
        self.version = version
        self.title = title or tool
        self.state_dir = state_dir
        self.subjects: tuple[SubjectPattern, ...] = tuple(subjects)
        self._state = state
        self.ops = OpStore()
        self.actions: dict[Action, ActionRegistration] = {}
        self.tools: dict[str, ToolRegistration] = {}
        self.health_handler: HealthHandler | None = None
        self.doctor_handler: DoctorHandler | None = None
        self.leases_handler: Callable[..., Any] | None = None
        self.subject_index_handler: SubjectIndexHandler | None = None
        self.subject_resources: dict[str, tuple[ResourceSpec, SubjectResourceHandler]] = {}
        self.sources: dict[str, Source] = {}
        self._source_subjects: dict[str, tuple[str, ...] | None] = {}
        self._update_sinks: list[weakref.WeakMethod[Callable[[str, str | None], None]]] = []

    @property
    def tool(self) -> _ToolName:
        """The command name (a plain ``str`` value); calling it registers a domain tool (``_ToolName.__call__``).

        ``service.tool == "example-tool"`` and ``@service.tool("example-tool.build.status", ...)`` both work.
        """
        return self._tool_name

    @tool.setter
    def tool(self, value: str) -> None:
        if not value:
            raise ValueError("tool must be a non-empty command name")
        self._tool_name = _ToolName(str(value), self)

    def _tool_decorator(
        self,
        name: str,
        *,
        input_schema: Mapping[str, JSON],
        hints: ActionHints,
        audience: Audience = "operator",
        title: str = "",
        description: str = "",
    ) -> Callable[[_F], _F]:
        _check_tool(self, name, input_schema, hints, audience)
        schema = cast("Mapping[str, JSON]", copy.deepcopy(dict(input_schema)))

        def register(fn: _F) -> _F:
            _need_async(fn, f"tool {name}")
            if name in self.tools:
                raise ValueError(f"tool {name!r} is already registered")
            doc = (fn.__doc__ or "").strip()
            self.tools[name] = ToolRegistration(
                name=name,
                handler=fn,
                input_schema=schema,
                hints=hints,
                audience=audience,
                title=title,
                description=description or (doc.splitlines()[0] if doc else ""),
            )
            return fn

        return register

    def op_lookup(self, fn: _F) -> _F:
        """Register a sync ``(op_id) -> OpStatus | None`` read-through for operations not held in memory.

        ``ops.get`` (and so ``svc://ops/{id}``) consults it for unknown ids, e.g. a provider-owned journal.
        """
        if inspect.iscoroutinefunction(fn):
            raise TypeError("op_lookup must be a plain (sync) function")
        if self.ops.lookup is not None:
            raise ValueError("op_lookup is already registered")
        self.ops.set_lookup(fn)
        return fn

    def tool_context(
        self,
        name: str,
        *,
        scope: Scope = "reader",
        peer: PeerCreds | None = None,
        reporter: ProgressReporter | None = None,
    ) -> ToolContext:
        """Return a :class:`ToolContext` for the domain tool ``name`` bound to this service's op store."""
        return ToolContext(service=self, tool=name, scope=scope, peer=peer, ops=self.ops, reporter=reporter)

    def _add_update_sink(self, sink: Callable[[str, str | None], None]) -> None:
        """Private seam: a running server registers its (bound-method) resource-updated hook."""
        self._update_sinks.append(weakref.WeakMethod(sink))

    def notify_updated(self, subject: str, name: str | None = None) -> None:
        """Tell subscribed clients that a subject resource (or its index when ``name`` is None) changed.

        Thread-safe and never blocks; a no-op when no server is running.
        """
        live = []
        for ref in list(self._update_sinks):
            sink = ref()
            if sink is None:
                try:
                    self._update_sinks.remove(ref)
                except ValueError:  # another thread removed it first
                    pass
                continue
            live.append(sink)
        for sink in live:
            sink(subject, name)

    def service_state(self) -> ServiceState:
        """Call the ``state`` callable."""
        return self._state()

    def action(self, action: Action | str, hints: ActionHints | None = None) -> Callable[[_F], _F]:
        """Register ``async (ctx, args) -> ActionResult | OpHandle`` for ``action`` (hints default to the table)."""
        act = Action(action)

        def register(fn: _F) -> _F:
            _need_async(fn, f"action {act.value}")
            if act in self.actions:
                raise ValueError(f"action {act.value!r} is already registered")
            self.actions[act] = ActionRegistration(act, fn, hints or DEFAULT_HINTS[act])
            return fn

        return register

    def health(self, fn: _F) -> _F:
        """Register ``async () -> Health``."""
        _need_async(fn, "health")
        self.health_handler = _once(self.health_handler, fn, "health")
        return fn

    def doctor(self, fn: _F) -> _F:
        """Register ``async (ctx, deep) -> Health``."""
        _need_async(fn, "doctor")
        self.doctor_handler = _once(self.doctor_handler, fn, "doctor")
        return fn

    def leases(self, fn: _F) -> _F:
        """Register the lease-coordination hook used by the contract-1.0 ``prepare``/``complete`` bridge.

        The callable's shape is defined by :mod:`cli_svckit.compat10`; ``Service`` only stores it.
        """
        self.leases_handler = _once(self.leases_handler, fn, "leases")
        return fn

    def subject_index(self, fn: _F) -> _F:
        """Register ``async (subject) -> SubjectIndex``."""
        _need_async(fn, "subject_index")
        self.subject_index_handler = _once(self.subject_index_handler, fn, "subject_index")
        return fn

    def subject_resource(self, spec: ResourceSpec) -> Callable[[_F], _F]:
        """Register ``async (subject) -> Content`` for the resource named ``spec.name``."""

        def register(fn: _F) -> _F:
            _need_async(fn, f"subject_resource {spec.name}")
            if spec.name in self.subject_resources:
                raise ValueError(f"subject resource {spec.name!r} is already registered")
            self.subject_resources[spec.name] = (spec, fn)
            return fn

        return register

    def source(
        self,
        id: str,
        *,
        title: str,
        frames: Iterable[FrameType | str],
        on_first: Callable[[], None] | None = None,
        on_last: Callable[[], None] | None = None,
        subjects: Iterable[str] | None = None,
    ) -> Source:
        """Create and register a live :class:`Source`.

        The library tells subscribers when the source list of its subjects changes (source added, ended or removed
        with :meth:`remove_source`): it calls :meth:`notify_updated` for each of ``subjects``; by default each
        glob of :attr:`subjects` (a wildcard glob is notified as the pattern itself, which refreshes the
        ``svckit.subject.sources`` event; pass ``subjects=`` to also notify concrete subjects).
        """
        if id in self.sources:
            raise ValueError(f"source {id!r} is already registered")
        names = None if subjects is None else tuple(subjects)
        src = Source(
            id,
            title=title,
            frames=frames,
            on_first=on_first,
            on_last=on_last,
            on_change=lambda: self._notify_source_change(names),
            redactor=lambda: getattr(self, "redactor", None),
        )
        self.sources[id] = src
        self._source_subjects[id] = names
        self._notify_source_change(names)
        return src

    def remove_source(self, id: str) -> Source | None:
        """Unregister (prune) the source ``id``, ending it first; returns it, or None when unknown."""
        src = self.sources.get(id)
        if src is None:
            return None
        src.end()  # notifies once
        self.sources.pop(id, None)
        self._notify_source_change(self._source_subjects.pop(id, None))
        return src

    def _notify_source_change(self, subjects: tuple[str, ...] | None) -> None:
        if not self._update_sinks:
            return
        if subjects is None:
            subjects = tuple(p.glob for p in self.subjects)
        for subject in subjects:
            self.notify_updated(subject)

    def context(self, action: Action | str, *, reporter: ProgressReporter | None = None) -> ActionContext:
        """Return an :class:`ActionContext` for ``action`` bound to this service's op store."""
        return ActionContext(service=self, action=Action(action), ops=self.ops, reporter=reporter)

    def profile_settings(self) -> dict[str, JSON]:
        """Return the ``profile.v1`` settings document (the live section stays empty here)."""
        return {
            "revision": PROFILE_REVISION,
            "profile": PROFILE,
            "mcp": PROTOCOL_VERSION,
            "tool": str(self.tool),
            "service_state": self.service_state().to_json(),
            "subjects": [s.to_json() for s in self.subjects],
            "health_schema": HEALTH_SCHEMA,
            "live": {},
        }


def _need_async(fn: Callable[..., Any], what: str) -> None:
    if not inspect.iscoroutinefunction(fn):
        raise TypeError(f"{what} handler must be an async function")


def _once(current: Any, fn: Any, what: str) -> Any:
    if current is not None:
        raise ValueError(f"{what} is already registered")
    return fn


async def serve_http(service: Service, *, unix_socket: bool = False, port: int = 0) -> None:
    """Serve ``service`` on its local HTTP endpoint until cancelled (loads the private server lazily).

    Raises :class:`MissingFeature` when the endpoint is not part of this build.
    """
    serve_endpoint = load_join("cli_svckit._mcp.http", "serve_endpoint")
    await serve_endpoint(service, unix_socket=unix_socket, port=port)
