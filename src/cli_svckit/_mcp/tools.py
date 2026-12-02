"""Domain tools feature: the provider's namespaced tools (``<tool>.<name>``) next to the lifecycle ``svc.*`` tools.

Scope: every request runs as ``reader`` or ``operator``. The HTTP endpoint marks a request by setting the ASGI scope
keys ``"svckit.scope"`` (and ``"svckit.peer"``, a :class:`~cli_svckit.api.types.PeerCreds`); otherwise the
:data:`_SCOPE` context variable decides (default ``reader``: fail closed). Under ``reader``, operator tools are
missing from ``tools/list`` and calling one answers exactly like an unknown tool. ``svc.*`` tools are never filtered.
"""

from __future__ import annotations

import asyncio
import contextvars
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from typing import TYPE_CHECKING, Any, cast

from mcp.server.mcpserver.context import Context
from mcp.server.mcpserver.exceptions import ToolError
from mcp.server.mcpserver.tools.base import Tool
from mcp.types import CallToolResult, ToolAnnotations

from cli_svckit._mcp import lifecycle
from cli_svckit._mcp.lifecycle import _Progress, _SvcTool, error_result, handle_result, ok_result
from cli_svckit.api.types import (
    AUDIENCES,
    META_AUDIENCE,
    META_LONG,
    ActionError,
    ActionResult,
    OpHandle,
    PeerCreds,
    Scope,
)

if TYPE_CHECKING:
    from mcp.server.context import CallNext, HandlerResult, ServerRequestContext

    from cli_svckit._mcp.server import FeatureContext
    from cli_svckit.api.service import Service, ToolRegistration

SCOPE_KEY = "svckit.scope"
"""ASGI scope key the HTTP endpoint sets to the request's scope (``"reader"`` or ``"operator"``)."""
PEER_KEY = "svckit.peer"
"""ASGI scope key the HTTP endpoint sets to the caller's :class:`PeerCreds` (when the socket tells)."""

_SCOPE: contextvars.ContextVar[Scope] = contextvars.ContextVar("svckit_scope", default="reader")
_PEER: contextvars.ContextVar[PeerCreds | None] = contextvars.ContextVar("svckit_peer", default=None)


# --- scope ---------------------------------------------------------------------------------------------------------


def _asgi_scope(mcp_ctx: Any) -> Mapping[str, Any] | None:
    """The ASGI scope of the HTTP request behind ``mcp_ctx`` (an SDK ``Context`` or request context), if any."""
    if mcp_ctx is None:
        return None
    try:
        rc = mcp_ctx.request_context
    except Exception:  # no request context (a bare Context) or not a Context at all
        rc = mcp_ctx
    request = getattr(rc, "request", None)
    scope = getattr(request, "scope", None)
    return scope if isinstance(scope, Mapping) else None


def _scope_of(asgi: Mapping[str, Any] | None) -> Scope | None:
    if asgi is None or SCOPE_KEY not in asgi:
        return None
    value = asgi[SCOPE_KEY]
    return cast("Scope", value) if value in AUDIENCES else "reader"  # an unknown marking fails closed


def current_scope(mcp_ctx: Any = None) -> Scope:
    """The scope of the current request: the HTTP request's ``"svckit.scope"`` when set, else the context variable."""
    marked = _scope_of(_asgi_scope(mcp_ctx))
    return marked if marked is not None else _SCOPE.get()


def current_peer(mcp_ctx: Any = None) -> PeerCreds | None:
    """The caller's credentials: the HTTP request's ``"svckit.peer"`` when set, else the context variable."""
    asgi = _asgi_scope(mcp_ctx)
    if asgi is not None and PEER_KEY in asgi:
        peer = asgi[PEER_KEY]
        return peer if isinstance(peer, PeerCreds) else None
    return _PEER.get()


@contextmanager
def using_scope(scope: Scope, peer: PeerCreds | None = None) -> Iterator[None]:
    """Run the enclosed code (and the tasks it starts, e.g. an in-memory server) as ``scope``."""
    if scope not in AUDIENCES:
        raise ValueError(f"scope must be one of {', '.join(AUDIENCES)}")
    token = _SCOPE.set(scope)
    peer_token = _PEER.set(peer)
    try:
        yield
    finally:
        _PEER.reset(peer_token)
        _SCOPE.reset(token)


async def _scope_middleware(ctx: ServerRequestContext[Any, Any], call_next: CallNext) -> HandlerResult:
    """Carry the HTTP request's scope/peer marking into the context variables while the request is handled."""
    asgi = _asgi_scope(ctx)
    scope = _scope_of(asgi)
    if scope is None:
        return await call_next(ctx)
    assert asgi is not None
    peer = asgi.get(PEER_KEY)
    token = _SCOPE.set(scope)
    peer_token = _PEER.set(peer if isinstance(peer, PeerCreds) else None)
    try:
        return await call_next(ctx)
    finally:
        _PEER.reset(peer_token)
        _SCOPE.reset(token)


# --- calls ---------------------------------------------------------------------------------------------------------


def _validate(schema: Mapping[str, Any], args: Mapping[str, Any]) -> None:
    """Check ``required`` keys and, with ``additionalProperties: false``, unknown keys (no jsonschema at runtime)."""
    for key in schema.get("required", ()) or ():
        if key not in args:
            raise ActionError("invalid", f"missing required argument {key!r}")
    if schema.get("additionalProperties") is False:
        known = schema.get("properties") or {}
        extra = sorted(k for k in args if k not in known)
        if extra:
            raise ActionError("invalid", f"unknown argument(s) {', '.join(repr(k) for k in extra)}")


def _unknown(name: str) -> ToolError:
    """The SDK's own unknown-tool error, so a hidden tool answers exactly like a missing one."""
    return ToolError(f"Unknown tool: {name}")


def _swallow(task: asyncio.Task[Any]) -> None:
    if not task.cancelled():
        task.exception()  # mark retrieved: failures of a detached op live in the OpStore


class DomainTools:
    """Runs the service's domain tools and hides operator tools from reader requests."""

    def __init__(self, fctx: FeatureContext) -> None:
        self.fctx = fctx
        self.service: Service = fctx.service
        self._tasks: set[asyncio.Task[Any]] = set()

    def hidden(self, name: str) -> bool:
        """True when ``name`` is an operator tool and the current request is not an operator's."""
        reg = self.service.tools.get(name)
        return reg is not None and reg.audience == "operator" and current_scope() != "operator"

    async def call(self, reg: ToolRegistration, arguments: Mapping[str, Any], mcp_ctx: Context[Any, Any]) -> Any:
        scope = current_scope(mcp_ctx)
        if reg.audience == "operator" and scope != "operator":
            raise _unknown(reg.name)
        peer = current_peer(mcp_ctx)
        try:
            args = dict(arguments)
            _validate(reg.input_schema, args)
            if reg.hints.long == "handle":
                return handle_result(self._start_op(reg, args, scope, peer))
            reporter = _Progress(mcp_ctx, lifecycle.CONFIG)
            ctx = self.service.tool_context(reg.name, scope=scope, peer=peer, reporter=reporter)
            return _out(await reg.handler(ctx, args))
        except ActionError as exc:
            return error_result(exc)
        except Exception as exc:  # a crashing handler is an ``internal`` error, never a protocol error
            return error_result(ActionError("internal", f"{type(exc).__name__}: {exc}"))

    def _start_op(
        self, reg: ToolRegistration, args: Mapping[str, Any], scope: Scope, peer: PeerCreds | None
    ) -> OpHandle:
        """Start the tool as an operation and run it detached; the handle goes back to the caller at once."""
        service = self.service
        handle = service.ops.start(tool=reg.name)
        ctx = service.tool_context(reg.name, scope=scope, peer=peer)
        ctx.op = handle

        async def work() -> None:
            try:
                out = await reg.handler(ctx, args)
            except asyncio.CancelledError:
                service.ops.finish(handle, cancelled=True)
                raise
            except ActionError as exc:
                service.ops.finish(handle, error=exc)
                return
            except Exception as exc:
                service.ops.finish(handle, error=ActionError("internal", f"{type(exc).__name__}: {exc}"))
                return
            if isinstance(out, OpHandle):
                service.ops.finish(handle, result=ActionResult(ok=True, message=f"see {out.uri}"))
            elif isinstance(out, ActionResult):
                service.ops.finish(handle, result=out)
            else:
                err = ActionError("internal", f"tool returned {type(out).__name__}, not ActionResult or OpHandle")
                service.ops.finish(handle, error=err)

        task = asyncio.ensure_future(work())
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        task.add_done_callback(_swallow)
        return handle


def _out(result: Any) -> CallToolResult:
    if isinstance(result, OpHandle):
        return handle_result(result)
    if isinstance(result, ActionResult):
        return ok_result(result)
    raise ActionError("internal", f"tool returned {type(result).__name__}, not ActionResult or OpHandle")


def _tool_for(tools: DomainTools, reg: ToolRegistration) -> Tool:
    async def stub() -> None:  # signature only; _SvcTool.run does the work
        return None

    tool = _SvcTool.from_function(
        stub,
        name=reg.name,
        structured_output=False,
        title=reg.title or None,
        description=reg.description or reg.name,
        annotations=ToolAnnotations(
            read_only_hint=reg.hints.read_only,
            destructive_hint=reg.hints.destructive,
            idempotent_hint=reg.hints.idempotent,
            open_world_hint=False,
        ),
        meta={META_LONG: reg.hints.long, META_AUDIENCE: reg.audience},
    )
    tool.parameters = dict(reg.input_schema)

    async def run_call(arguments: dict[str, Any], mcp_ctx: Context[Any, Any]) -> CallToolResult:
        return cast("CallToolResult", await tools.call(reg, arguments, mcp_ctx))

    tool.run_call = run_call
    return tool


def _filter_manager(manager: Any, tools: DomainTools) -> None:
    """Wrap the instance's tool manager so reader requests neither list nor reach operator tools."""
    orig_get, orig_list = manager.get_tool, manager.list_tools

    def get_tool(name: str) -> Any:
        tool = orig_get(name)
        return None if tool is not None and tools.hidden(name) else tool

    def list_tools() -> list[Any]:
        return [t for t in orig_list() if not tools.hidden(t.name)]

    manager.get_tool = get_tool
    manager.list_tools = list_tools


# --- install -------------------------------------------------------------------------------------------------------


def install(ctx: FeatureContext) -> None:
    """Register every domain tool of the service; add the ``tools`` profile settings key when there is one."""
    service = ctx.service
    if not service.tools:
        return
    tools = DomainTools(ctx)
    manager = ctx.mcp._tool_manager  # the SDK has no public way to add a tool with a hand-written schema
    for reg in service.tools.values():
        tool = _tool_for(tools, reg)
        manager._tools[tool.name] = tool
    _filter_manager(manager, tools)
    ctx.mcp.middleware.append(_scope_middleware)
    ctx.settings["tools"] = {"namespace": f"{service.tool}.", "audiences": list(AUDIENCES)}
