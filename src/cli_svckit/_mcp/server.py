"""Build the MCP server of a :class:`~cli_svckit.api.service.Service` (profile ``svc/1``) and run it over stdio."""

from __future__ import annotations

import asyncio
import contextvars
import importlib
import sys
from collections.abc import Callable
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any
from urllib.parse import quote

import anyio
from mcp.server.context import CallNext, HandlerResult, ServerRequestContext
from mcp.server.extension import Extension
from mcp.server.mcpserver import MCPServer
from mcp.server.subscriptions import ResourceUpdated, ServerEvent

if TYPE_CHECKING:
    from collections.abc import Iterator

    from cli_svckit.api.service import Service

PROFILE_EXTENSION = "io.github.ejlevin1.svckit/profile"

#: The domain tools feature (left out by ``build_server(..., domain_tools=False)``, i.e. by the stdio shim).
TOOLS_MODULE = "cli_svckit._mcp.tools"

#: Feature modules, loaded in this order; each exposes ``install(ctx: FeatureContext) -> None``.
FEATURE_MODULES: tuple[str, ...] = (
    "cli_svckit._mcp.lifecycle",
    TOOLS_MODULE,
    "cli_svckit._mcp.ops",
    "cli_svckit._mcp.resources",
    "cli_svckit._mcp.events",
    "cli_svckit._mcp.live",
)

ResourceListener = Callable[[str], None]


# --- trace propagation ----------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class Trace:
    """W3C trace context carried in the request ``_meta`` (all fields optional, no OpenTelemetry needed)."""

    traceparent: str | None = None
    tracestate: str | None = None
    baggage: str | None = None


_TRACE: contextvars.ContextVar[Trace | None] = contextvars.ContextVar("svckit_trace", default=None)


def current_trace() -> Trace | None:
    """Trace context of the request being handled (``None`` outside a request or without trace keys)."""
    return _TRACE.get()


def _trace_from_meta(meta: Any) -> Trace | None:
    if not meta:
        return None
    try:
        get = meta.get
    except AttributeError:
        return None
    values = [get(k) for k in ("traceparent", "tracestate", "baggage")]
    vals = [v if isinstance(v, str) else None for v in values]
    return Trace(*vals) if any(vals) else None


async def _trace_middleware(ctx: ServerRequestContext[Any, Any], call_next: CallNext) -> HandlerResult:
    token = _TRACE.set(_trace_from_meta(ctx.meta))
    try:
        return await call_next(ctx)
    finally:
        _TRACE.reset(token)


# --- subscriptions ------------------------------------------------------------


class _SyncBus:
    """Subscription bus with a synchronous ``emit`` (``notify_updated`` is callable from sync code)."""

    def __init__(self) -> None:
        self._listeners: dict[object, Callable[[ServerEvent], None]] = {}
        self.loop: asyncio.AbstractEventLoop | None = None

    def emit(self, event: ServerEvent) -> None:
        for listener in list(self._listeners.values()):
            try:
                listener(event)
            except Exception as exc:  # one broken listener must not starve the others
                print(f"svckit: subscription listener failed: {exc!r}", file=sys.stderr)

    async def publish(self, event: ServerEvent) -> None:
        self.emit(event)
        await anyio.lowlevel.checkpoint()

    def subscribe(self, listener: Callable[[ServerEvent], None]) -> Callable[[], None]:
        self.loop = asyncio.get_running_loop()  # the loop the server runs on (notify_updated may come from a thread)
        token = object()
        self._listeners[token] = listener
        return lambda: self._listeners.pop(token, None) and None


# --- feature context ------------------------------------------------------------


@dataclass
class FeatureContext:
    """What a feature module gets in ``install``: the server, the service and the shared hooks."""

    mcp: MCPServer
    service: Service
    settings: dict[str, Any] = field(default_factory=dict)
    _bus: _SyncBus = field(default_factory=_SyncBus, repr=False)
    _listeners: list[ResourceListener] = field(default_factory=list, repr=False)

    def notify_updated(self, uri: str) -> None:
        """Tell ``subscriptions/listen`` subscribers (and resource listeners) that resource ``uri`` changed."""
        self._bus.emit(ResourceUpdated(uri=str(uri)))
        for cb in list(self._listeners):
            try:
                cb(uri)
            except Exception as exc:
                print(f"svckit: resource listener failed: {exc!r}", file=sys.stderr)

    def notify_subject(self, subject: str, name: str | None) -> None:
        """Thread-safe, non-blocking :meth:`notify_updated` for a subject resource (no-op before a client listens)."""
        uri = f"{self.service.tool}://subject/{quote(subject, safe='')}"
        if name is not None:
            uri = f"{uri}/{name}"
        loop = self._bus.loop
        if loop is None or loop.is_closed():
            return
        try:
            running = asyncio.get_running_loop()
        except RuntimeError:
            running = None
        if running is loop:
            self.notify_updated(uri)
        else:
            try:
                loop.call_soon_threadsafe(self.notify_updated, uri)
            except RuntimeError:  # loop closed meanwhile
                pass

    def add_resource_listener(self, cb: ResourceListener) -> Callable[[], None]:
        """Call ``cb(uri)`` on every :meth:`notify_updated`; returns the remover."""
        self._listeners.append(cb)

        def remove() -> None:
            if cb in self._listeners:
                self._listeners.remove(cb)

        return remove


class _ProfileExtension(Extension):  # type: ignore[misc]
    """Advertises the profile settings; ``settings`` is one shared dict that features extend after construction."""

    identifier = PROFILE_EXTENSION

    def __init__(self, settings: dict[str, Any]) -> None:
        self._settings = settings

    def settings(self) -> dict[str, Any]:
        return self._settings


def _load_install(module: str) -> Callable[[FeatureContext], None] | None:
    """Return ``module.install``, ``None`` when the module itself does not exist; any other failure raises."""
    try:
        mod = importlib.import_module(module)
    except ModuleNotFoundError as exc:
        if exc.name == module:
            return None
        raise
    install: Callable[[FeatureContext], None] = mod.install
    return install


def build_server(service: Service, *, domain_tools: bool = True) -> MCPServer:
    """Create the :class:`MCPServer` for ``service`` with every available feature installed.

    ``domain_tools=False`` leaves out the provider's domain tools (the stdio shim serves lifecycle, resources and
    health only).
    """
    settings: dict[str, Any] = dict(service.profile_settings())
    bus = _SyncBus()
    mcp = MCPServer(
        name=service.tool,
        title=service.title,
        version=service.version,
        extensions=[_ProfileExtension(settings)],
        subscriptions=bus,
        middleware=[_trace_middleware],
    )
    ctx = FeatureContext(mcp=mcp, service=service, _bus=bus)
    service._add_update_sink(ctx.notify_subject)
    for module in FEATURE_MODULES:
        if module == TOOLS_MODULE and not domain_tools:
            continue
        install = _load_install(module)
        if install is not None:
            install(ctx)
    for key, value in ctx.settings.items():
        current = settings.get(key)
        if isinstance(current, dict) and isinstance(value, dict):
            settings[key] = {**current, **value}
        else:
            settings[key] = value
    return mcp


def _proxy_target(service: Service) -> tuple[Any, Any] | None:
    try:
        proxy = importlib.import_module("cli_svckit._mcp.proxy")
    except ModuleNotFoundError as exc:
        if exc.name == "cli_svckit._mcp.proxy":
            return None
        raise
    info = proxy.endpoint_target(service)
    if info is None:
        return None
    run_proxy = getattr(proxy, "run_proxy", None)
    if run_proxy is None:
        print("svckit: proxy module has no run_proxy; serving locally", file=sys.stderr)
        return None
    return run_proxy, info


@contextmanager
def _stderr_logs() -> Iterator[None]:
    import logging

    root = logging.getLogger()
    handler = logging.StreamHandler(sys.stderr)
    root.addHandler(handler)
    try:
        yield
    finally:
        root.removeHandler(handler)


def run_stdio(service: Service) -> int:
    """Serve ``service`` over stdio (through the running service's endpoint when it is up); return an exit code."""
    target = _proxy_target(service)
    if target is not None:
        run_proxy, info = target
        return int(anyio.run(run_proxy, service, info))
    mcp = build_server(service, domain_tools=False)
    with _stderr_logs():
        try:
            anyio.run(mcp.run_stdio_async)
        except KeyboardInterrupt:
            return 130
    return 0
