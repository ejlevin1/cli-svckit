"""Contract-1.0 view of a :class:`~cli_svckit.api.service.Service`: ``svc <method> --json`` keeps its frozen envelopes.

:func:`contract_provider` returns an object whose methods (``describe``, ``health``, ``doctor``, ``install``,
``uninstall``, ``prepare``, ``complete``; only those the service can answer) call the same handlers the MCP tools
use. Each method takes ``params: dict`` and returns a result dict, as ``contract.server.dispatch`` expects.

The lease hook registered with ``Service.leases`` is ``fn(op, params) -> dict`` (sync or async) where ``op`` is
``"list"``, ``"prepare"`` or ``"complete"``; ``list`` returns ``{"leases": [...]}``, the others the contract-1.0
result of ``svc prepare`` / ``svc complete``.
"""

from __future__ import annotations

import asyncio
import inspect
from collections.abc import Callable, Mapping
from dataclasses import replace
from typing import TYPE_CHECKING, Any

from cli_svckit.api.types import Action, ActionError, ActionResult, Check, Health, HealthStatus, OpHandle
from cli_svckit.contract.envelope import SvcError

if TYPE_CHECKING:
    from cli_svckit.api.service import ActionContext, Service

_STATUS_TO_CONTRACT = {HealthStatus.OK: "pass", HealthStatus.WARN: "warn", HealthStatus.FAIL: "fail"}


# --- shared handler plumbing (also used by the MCP tools) -----------------------------------------------------------


async def call_leases(service: Service, op: str, params: Mapping[str, Any]) -> dict[str, Any]:
    """Call the service's lease hook (sync or async); ``{"leases": []}`` for ``list`` without a hook."""
    fn = service.leases_handler
    if fn is None:
        if op == "list":
            return {"leases": []}
        raise ActionError("unsupported", f"{op} is not supported by this service")
    out = fn(op, dict(params))
    if inspect.isawaitable(out):
        out = await out
    if not isinstance(out, Mapping):
        raise ActionError("internal", f"leases hook returned {type(out).__name__}, expected an object")
    return dict(out)


def can_run(service: Service, action: Action) -> bool:
    """True when ``action`` has a handler (registered action, doctor handler or lease hook)."""
    if action in service.actions:
        return True
    if action is Action.DOCTOR:
        return service.doctor_handler is not None
    if action in (Action.PREPARE, Action.COMPLETE):
        return service.leases_handler is not None
    return False


async def run_action(
    service: Service, action: Action, args: Mapping[str, Any], ctx: ActionContext
) -> ActionResult | OpHandle:
    """Run the handler of ``action``; doctor and lease actions fall back to their dedicated hooks."""
    reg = service.actions.get(action)
    if reg is not None:
        return await reg.handler(ctx, args)
    if action is Action.DOCTOR and service.doctor_handler is not None:
        health = await service.doctor_handler(ctx, bool(args.get("deep", False)))
        return ActionResult(ok=health.status is not HealthStatus.FAIL, data=health.to_json(), message=health.summary)
    if action in (Action.PREPARE, Action.COMPLETE) and service.leases_handler is not None:
        data = await call_leases(service, action.value, args)
        return ActionResult(ok=True, data=data)
    raise ActionError("unsupported", f"action {action.value!r} is not supported by this service")


async def current_health(service: Service) -> Health:
    """Health of the service; with the service down the status is ``fail`` and a ``service`` check says so."""
    state = service.service_state()
    health: Health | None = None
    if service.health_handler is not None:
        try:
            health = await service.health_handler()
        except Exception as exc:  # a broken probe is a failed check, not a failed read
            health = Health(
                HealthStatus.FAIL, state, (Check("health", HealthStatus.FAIL, f"health probe failed: {exc}"),)
            )
    if health is None:
        health = Health(HealthStatus.OK if state.up else HealthStatus.FAIL, state)
    if state.up:
        return health if health.service == state else replace(health, service=state)
    down = Check("service", HealthStatus.FAIL, "service is not running")
    others = tuple(c for c in health.checks if c.name != "service")
    return Health(HealthStatus.FAIL, state, (down, *others), health.summary or "service is not running")


def _run(coro: Any) -> Any:
    """Run a coroutine from the synchronous contract server; one fresh loop per call."""
    return asyncio.run(coro)


def _svc_error(exc: ActionError) -> SvcError:
    return SvcError(exc.code, exc.message, retry_after_s=exc.retry_after_s)


# --- contract-1.0 shapes ---------------------------------------------------------------------------------------------


def health_result(health: Health, version: str = "") -> dict[str, Any]:
    """Map a :class:`Health` to the contract-1.0 ``health`` result."""
    checks: dict[str, list[dict[str, Any]]] = {}
    for c in health.checks:
        entry: dict[str, Any] = {"status": _STATUS_TO_CONTRACT[c.status]}
        if c.detail:
            entry["output"] = c.detail
        checks.setdefault(c.name.replace(":", "_"), []).append(entry)
    out: dict[str, Any] = {
        "status": _STATUS_TO_CONTRACT[health.status],
        "live": health.service.up,
        "ready": health.status is not HealthStatus.FAIL,
        "checks": checks,
    }
    if version:
        out["version"] = version
    if health.summary:
        out["output"] = health.summary
    return out


def doctor_result(health: Health) -> dict[str, Any]:
    """Map a :class:`Health` (doctor report) to the contract-1.0 ``doctor`` result."""
    return {
        "status": health.status.value,
        "checks": [
            {"id": c.name, "area": c.name.split(":", 1)[0], "status": c.status.value, "detail": c.detail}
            for c in health.checks
        ],
    }


# --- the provider --------------------------------------------------------------------------------------------------


class _Provider:
    """Base of the per-service provider; subclasses get only the methods the service can answer."""

    def __init__(self, service: Service) -> None:
        self._service = service

    def _action(self, action: Action, params: Mapping[str, Any]) -> ActionResult:
        service = self._service
        ctx = service.context(action)

        async def go() -> ActionResult | OpHandle:
            return await run_action(service, action, params, ctx)

        try:
            out: ActionResult | OpHandle = _run(go())
        except ActionError as exc:
            raise _svc_error(exc) from exc
        if isinstance(out, OpHandle):
            raise SvcError(
                "internal", f"{action.value} returned an operation handle; not representable in contract 1.0"
            )
        if not out.ok:
            raise SvcError("internal", out.message or f"{action.value} failed", data=dict(out.data) or None)
        return out

    def describe(self, params: dict[str, Any]) -> dict[str, Any]:
        service = self._service
        methods = ["describe"]
        methods += [m for m in _METHOD_ORDER if m != "describe" and _method_available(service, m)]
        return {"tool": {"name": service.tool, "version": service.version}, "methods": methods, "services": []}

    def health(self, params: dict[str, Any]) -> dict[str, Any]:
        try:
            health = _run(current_health(self._service))
        except ActionError as exc:
            raise _svc_error(exc) from exc
        return health_result(health, self._service.version)

    def doctor(self, params: dict[str, Any]) -> dict[str, Any]:
        service = self._service
        ctx = service.context(Action.DOCTOR)
        try:
            if service.doctor_handler is not None and Action.DOCTOR not in service.actions:
                health = _run(service.doctor_handler(ctx, bool(params.get("deep", False))))
                return doctor_result(health)
            out = self._action(Action.DOCTOR, params)
        except ActionError as exc:
            raise _svc_error(exc) from exc
        return doctor_result(Health.from_json(out.data)) if "checks" in out.data else dict(out.data)

    def _lifecycle(self, action: Action, params: dict[str, Any]) -> dict[str, Any]:
        out = self._action(action, params)
        data = dict(out.data)
        data.setdefault("changed", False)
        data.setdefault("actions", [])
        return data

    def install(self, params: dict[str, Any]) -> dict[str, Any]:
        return self._lifecycle(Action.INSTALL, params)

    def uninstall(self, params: dict[str, Any]) -> dict[str, Any]:
        return self._lifecycle(Action.UNINSTALL, params)

    def prepare(self, params: dict[str, Any]) -> dict[str, Any]:
        return dict(self._action(Action.PREPARE, params).data)

    def complete(self, params: dict[str, Any]) -> dict[str, Any]:
        return dict(self._action(Action.COMPLETE, params).data)


_METHOD_ORDER = ("describe", "health", "doctor", "install", "uninstall", "prepare", "complete")
_METHOD_ACTION = {
    "doctor": Action.DOCTOR,
    "install": Action.INSTALL,
    "uninstall": Action.UNINSTALL,
    "prepare": Action.PREPARE,
    "complete": Action.COMPLETE,
}


def _method_available(service: Service, method: str) -> bool:
    if method == "health":
        return True
    action = _METHOD_ACTION.get(method)
    return action is not None and can_run(service, action)


def contract_provider(service: Service) -> object:
    """Return the contract-1.0 provider of ``service`` (for ``contract.typer_cli.make_svc_app`` / ``server.run``)."""
    hidden = [m for m in _METHOD_ORDER if not _method_available(service, m) and m != "describe"]
    # A subclass without the unavailable methods: ``implemented_methods`` looks at callable attributes.
    namespace: dict[str, Callable[..., Any] | None] = {}
    cls = type("ContractProvider10", (_Provider,), namespace)
    provider = cls(service)
    for name in hidden:
        setattr(cls, name, None)
    return provider
