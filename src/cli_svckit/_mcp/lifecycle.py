"""Lifecycle feature of the svc/1 profile: ``svc.<action>`` tools and the ``svc://health|doctor|leases`` resources."""

from __future__ import annotations

import asyncio
import copy
import json
import time
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from importlib import resources
from typing import TYPE_CHECKING, Any

from mcp.server.mcpserver.context import Context
from mcp.server.mcpserver.tools.base import Tool
from mcp.types import CallToolResult, TextContent, ToolAnnotations

from cli_svckit.api.types import (
    DEFAULT_HINTS,
    Action,
    ActionError,
    ActionResult,
    Health,
    OpHandle,
)
from cli_svckit.compat10 import call_leases, can_run, current_health, run_action

if TYPE_CHECKING:
    from cli_svckit._mcp.server import FeatureContext
    from cli_svckit.api.service import ActionContext, Service

HEALTH_URI = "svc://health"
DOCTOR_URI = "svc://doctor"
LEASES_URI = "svc://leases"
HEALTH_MIME = "application/health+json"

ACTION_ORDER = (
    Action.DOCTOR,
    Action.INSTALL,
    Action.UNINSTALL,
    Action.START,
    Action.STOP,
    Action.RESTART,
    Action.PREPARE,
    Action.COMPLETE,
)


@dataclass
class LifecycleConfig:
    """Knobs tests (and embedders) may turn: when ``svc.stop`` hands back an op, progress rate, clocks."""

    stop_threshold_s: float = 10.0
    progress_interval_s: float = 0.25
    clock: Callable[[], float] = time.monotonic
    #: ``wait(task, timeout_s) -> bool`` waits for ``task`` at most ``timeout_s`` and says whether it finished.
    wait: Callable[[asyncio.Task[Any], float], Awaitable[bool]] | None = None


CONFIG = LifecycleConfig()


async def _default_wait(task: asyncio.Task[Any], timeout_s: float) -> bool:
    done, _ = await asyncio.wait({task}, timeout=max(0.0, timeout_s))
    return bool(done)


# --- schemas ---------------------------------------------------------------------------------------------------------


def _load_contract_schema(name: str) -> dict[str, Any]:
    text = resources.files("cli_svckit.contract").joinpath("schemas", f"{name}.json").read_text(encoding="utf-8")
    loaded: dict[str, Any] = json.loads(text)
    return loaded


def _inline(node: Any, defs: Mapping[str, Any], lease: Mapping[str, Any]) -> Any:
    """Replace ``$ref`` (local ``#/$defs/x`` and ``lease.json#/$defs/x``) by a copy of the target."""
    if isinstance(node, list):
        return [_inline(n, defs, lease) for n in node]
    if not isinstance(node, dict):
        return node
    ref = node.get("$ref")
    if isinstance(ref, str) and "#/$defs/" in ref:
        file, _, name = ref.partition("#/$defs/")
        target = (lease if file == "lease.json" else defs)[name]
        return _inline(copy.deepcopy(target), defs, lease)
    return {k: _inline(v, defs, lease) for k, v in node.items()}


def input_schema(action: Action) -> dict[str, Any]:
    """Input schema of ``svc.<action>``: the contract-1.0 ``params`` where one exists, else a free object."""
    name = "install" if action is Action.UNINSTALL else action.value
    if action in (Action.DOCTOR, Action.INSTALL, Action.UNINSTALL, Action.PREPARE, Action.COMPLETE):
        schema = _load_contract_schema(name)
        lease = _load_contract_schema("lease")["$defs"]
        params = _inline(schema["$defs"]["params"], schema["$defs"], lease)
        # the MCP tools default the flags the CLI always sends, so arguments may be omitted
        required = [r for r in params.get("required", []) if action in (Action.PREPARE, Action.COMPLETE)]
        params["required"] = required
        if not required:
            params.pop("required")
        params.setdefault("type", "object")
        return dict(params)
    return {"type": "object", "properties": {"args": {"type": "object"}}, "additionalProperties": True}


# --- tool results ----------------------------------------------------------------------------------------------------


def _text(doc: Mapping[str, Any], fallback: str = "") -> list[TextContent]:
    return [TextContent(type="text", text=fallback or json.dumps(doc, sort_keys=True))]


def ok_result(result: ActionResult) -> CallToolResult:
    """``structuredContent`` is the :class:`ActionResult` document."""
    return CallToolResult(content=_text(result.to_json(), result.message), structured_content=result.to_json())


def handle_result(handle: OpHandle) -> CallToolResult:
    """``{op: {id, uri}}``."""
    doc = handle.to_json()
    return CallToolResult(content=_text(doc), structured_content=doc)


def error_result(error: ActionError) -> CallToolResult:
    """``isError`` with ``structuredContent.error {code, message, retry_after_s?}``."""
    body: dict[str, Any] = {"code": error.code, "message": error.message}
    if error.retry_after_s is not None:
        body["retry_after_s"] = error.retry_after_s
    return CallToolResult(
        content=[TextContent(type="text", text=error.message)], structured_content={"error": body}, is_error=True
    )


# --- progress --------------------------------------------------------------------------------------------------------


class _Progress:
    """Forwards ``ActionContext.progress`` as ``notifications/progress``, at most one per interval (last one wins)."""

    def __init__(self, ctx: Context[Any, Any], config: LifecycleConfig) -> None:
        self._ctx = ctx
        self._config = config
        self._last: float | None = None

    async def __call__(self, done: float, total: float | None, message: str) -> None:
        now = self._config.clock()
        final = total is not None and done >= total
        if self._last is not None and not final and now - self._last < self._config.progress_interval_s:
            return
        self._last = now
        try:
            await self._ctx.report_progress(done, total, message or None)
        except Exception:  # a caller that did not ask for progress must not break the action
            return


# --- the tool --------------------------------------------------------------------------------------------------------


class _SvcTool(Tool):  # type: ignore[misc]
    """A tool whose arguments are the raw JSON object (validated by the contract schema, not by a signature)."""

    run_call: Callable[[dict[str, Any], Context[Any, Any]], Awaitable[CallToolResult]] | None = None

    async def run(self, arguments: dict[str, Any], context: Context[Any, Any], convert_result: bool = False) -> Any:
        assert self.run_call is not None
        return await self.run_call(arguments, context)


def _args_of(arguments: Mapping[str, Any]) -> dict[str, Any]:
    nested = arguments.get("args")
    if isinstance(nested, Mapping) and set(arguments) == {"args"}:
        return dict(nested)
    return dict(arguments)


def _validate(action: Action, args: Mapping[str, Any]) -> None:
    """Check required keys of the input schema (the SDK does not validate a hand-set schema)."""
    for key in input_schema(action).get("required", []):
        if key not in args:
            raise ActionError("invalid", f"missing required argument {key!r}")


class Lifecycle:
    """Runs lifecycle actions for the tools and keeps the resources fresh."""

    def __init__(self, fctx: FeatureContext, config: LifecycleConfig) -> None:
        self.fctx = fctx
        self.service: Service = fctx.service
        self.config = config
        self._tasks: set[asyncio.Task[Any]] = set()
        self._last_health: str | None = None

    # ---- health / doctor / leases --------------------------------------------

    async def health(self) -> Health:
        health = await current_health(self.service)
        await self._health_seen(health)
        return health

    async def _health_seen(self, health: Health) -> None:
        text = json.dumps(health.to_json(), sort_keys=True)
        previous, self._last_health = self._last_health, text
        if previous is not None and previous != text:
            self.fctx.notify_updated(HEALTH_URI)

    async def refresh(self, action: Action) -> None:
        """After an action: health may have changed; doctor and leases views too."""
        try:
            await self.health()
        except Exception:
            pass
        if action is Action.DOCTOR:
            self.fctx.notify_updated(DOCTOR_URI)
        if action in (Action.PREPARE, Action.COMPLETE):
            self.fctx.notify_updated(LEASES_URI)

    # ---- calling an action ---------------------------------------------------

    async def call(self, action: Action, arguments: Mapping[str, Any], mcp_ctx: Context[Any, Any]) -> CallToolResult:
        if self._last_health is None:  # baseline before the action, so its first health change is notified
            try:
                await self.health()
            except Exception:
                pass
        try:
            args = _args_of(arguments)
            _validate(action, args)
            hints = self._hints(action)
            reporter = _Progress(mcp_ctx, self.config)
            if hints.long == "handle":
                result = await self._as_op(action, args, reporter)
            else:
                ctx = self.service.context(action, reporter=reporter)
                result = await run_action(self.service, action, args, ctx)
            out = handle_result(result) if isinstance(result, OpHandle) else ok_result(result)
        except ActionError as exc:
            out = error_result(exc)
        except Exception as exc:  # a crashing handler is an ``internal`` error, never a protocol error
            out = error_result(ActionError("internal", f"{type(exc).__name__}: {exc}"))
        await self.refresh(action)
        return out

    def _hints(self, action: Action) -> Any:
        reg = self.service.actions.get(action)
        return reg.hints if reg is not None else DEFAULT_HINTS[action]

    async def _as_op(self, action: Action, args: Mapping[str, Any], reporter: _Progress) -> ActionResult | OpHandle:
        """Run in the OpStore: finish within the threshold (stop) -> the result; otherwise -> the handle."""
        service = self.service
        handle = service.ops.start(action)
        ctx: ActionContext = service.context(action, reporter=None)
        ctx.op = handle

        async def work() -> ActionResult | OpHandle:
            try:
                out = await run_action(service, action, args, ctx)
            except asyncio.CancelledError:
                service.ops.finish(handle, cancelled=True)
                raise
            except ActionError as exc:
                service.ops.finish(handle, error=exc)
                await self.refresh(action)
                raise
            except Exception as exc:
                err = ActionError("internal", f"{type(exc).__name__}: {exc}")
                service.ops.finish(handle, error=err)
                await self.refresh(action)
                raise err from exc
            if isinstance(out, OpHandle):
                service.ops.finish(handle, result=ActionResult(ok=True, message=f"see {out.uri}"))
            else:
                service.ops.finish(handle, result=out)
            await self.refresh(action)
            return out

        task = asyncio.ensure_future(work())
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        task.add_done_callback(_swallow)
        threshold = 0.0 if action is Action.RESTART else self.config.stop_threshold_s
        wait = self.config.wait or _default_wait
        if await wait(task, threshold):
            return task.result()
        return handle


def _swallow(task: asyncio.Task[Any]) -> None:
    if not task.cancelled():
        task.exception()  # mark retrieved: failures of a detached op live in the OpStore


def _tool_for(life: Lifecycle, action: Action) -> Tool:
    name = f"svc.{action.value}"
    hints = life._hints(action)
    reg = life.service.actions.get(action)
    doc = (reg.handler.__doc__ or "").strip().splitlines()[0] if reg is not None and reg.handler.__doc__ else ""
    description = doc or f"{action.value.capitalize()} {life.service.title}."

    async def stub() -> None:  # signature only; _SvcTool.run does the work
        return None

    tool = _SvcTool.from_function(
        stub,
        name=name,
        structured_output=False,
        title=f"{action.value.capitalize()} {life.service.title}",
        description=description,
        annotations=ToolAnnotations(
            read_only_hint=hints.read_only,
            destructive_hint=hints.destructive,
            idempotent_hint=hints.idempotent,
            open_world_hint=False,
        ),
        meta={"io.github.ejlevin1.svckit/long": hints.long},
    )
    tool.parameters = input_schema(action)

    async def run_call(arguments: dict[str, Any], mcp_ctx: Context[Any, Any]) -> CallToolResult:
        return await life.call(action, arguments, mcp_ctx)

    tool.run_call = run_call
    return tool


# --- install ---------------------------------------------------------------------------------------------------------


def install(ctx: FeatureContext, config: LifecycleConfig | None = None) -> None:
    """Register the lifecycle tools for every runnable action and the three lifecycle resources."""
    life = Lifecycle(ctx, config or CONFIG)
    manager = ctx.mcp._tool_manager  # the SDK has no public way to add a tool with a hand-written schema
    for action in ACTION_ORDER:
        if can_run(ctx.service, action):
            tool = _tool_for(life, action)
            manager._tools[tool.name] = tool

    @ctx.mcp.resource(
        HEALTH_URI,
        name="health",
        title="Health",
        mime_type=HEALTH_MIME,
        description="Service health (schema health.v1).",
    )
    async def health() -> str:
        return json.dumps((await life.health()).to_json(), sort_keys=True)

    @ctx.mcp.resource(
        DOCTOR_URI,
        name="doctor",
        title="Doctor report",
        mime_type="application/json",
        description="Result of the last doctor run, or a quick one when none ran.",
    )
    async def doctor() -> str:
        service = ctx.service
        if service.doctor_handler is None and Action.DOCTOR not in service.actions:
            return json.dumps(
                {"status": "ok", "service": service.service_state().to_json(), "checks": [], "summary": ""}
            )
        actx = service.context(Action.DOCTOR)
        out = await run_action(service, Action.DOCTOR, {"deep": False}, actx)
        if isinstance(out, OpHandle):
            return json.dumps(out.to_json())
        return json.dumps(out.data, sort_keys=True)

    @ctx.mcp.resource(
        LEASES_URI,
        name="leases",
        title="Leases",
        mime_type="application/json",
        description="Active coordination leases.",
    )
    async def leases() -> str:
        return json.dumps(await call_leases(ctx.service, "list", {}), sort_keys=True)
