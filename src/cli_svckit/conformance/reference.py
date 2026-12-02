"""A small, fully conformant provider of profile ``svc/1`` (the kit's self-test and a template for fakes).

``build_reference()`` returns a :class:`~cli_svckit.api.service.Service` named ``example-tool`` with every action,
health, doctor, leases, one subject pattern with two resources, and a live source ``build``. Run it as a real
process with ``python -m cli_svckit.conformance.reference [--state-dir DIR] [svc mcp | mcp info --json | serve]``.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import sys
from collections.abc import Mapping
from pathlib import Path

from cli_svckit.api.service import ActionContext, Service, ToolContext
from cli_svckit.api.types import (
    JSON,
    Action,
    ActionHints,
    ActionResult,
    Check,
    Content,
    Frame,
    Health,
    HealthStatus,
    OpHandle,
    ResourceSpec,
    ServiceState,
    SubjectIndex,
    SubjectPattern,
)
from cli_svckit.procs import pid_alive

TOOL = "example-tool"
SUBJECT_GLOB = "repo://alice/*"
SOURCE = "build"
SUMMARY = ResourceSpec("summary", "Summary", "application/json", description="Subject summary", order=1)
NOTES = ResourceSpec("notes", "Notes", "text/plain", description="Free text", order=2, sensitivity="internal")


def _running_pid(state_dir: Path | None) -> int | None:
    """Pid recorded by a running ``serve`` process of this reference, else ``None``."""
    if state_dir is None:
        return None
    try:
        pid = json.loads((state_dir / "endpoint.json").read_text(encoding="utf-8"))["pid"]
    except (OSError, ValueError, KeyError, TypeError):
        return None
    return pid if isinstance(pid, int) and not isinstance(pid, bool) and pid_alive(pid) else None


def build_reference(*, state_dir: Path | None = None, up: bool | None = None) -> Service:
    """Build the reference service. ``up`` pins the process state; ``None`` derives it from ``state_dir``."""

    def state() -> ServiceState:
        if up is not None:
            return ServiceState(up=up, pid=os.getpid() if up else None)
        pid = _running_pid(state_dir)
        return ServiceState(up=pid is not None, pid=pid)

    service = Service(
        TOOL,
        version="1.0.0",
        title="Example Tool",
        state_dir=state_dir,
        subjects=[SubjectPattern(SUBJECT_GLOB, {"kind": "repo"})],
        state=state,
    )
    source = service.source(SOURCE, title="Build", frames=["status", "log", "event"])
    service.source("deploy", title="Deploy", frames=["status", "event"])

    @service.health
    async def health() -> Health:
        return Health(HealthStatus.OK, service.service_state(), (Check("core", HealthStatus.OK, "fine"),), "ok")

    @service.doctor
    async def doctor(ctx: ActionContext, deep: bool) -> Health:
        await ctx.progress(1, 2, "checking")
        await ctx.progress(2, 2, "done")
        return Health(HealthStatus.OK, service.service_state(), (Check("deep" if deep else "quick", HealthStatus.OK),))

    @service.leases
    def leases(op: str, params: Mapping[str, JSON]) -> dict[str, JSON]:
        if op == "list":
            return {"leases": []}
        if op == "prepare":
            held = params.get("op")
            op_id = held.get("id", "") if isinstance(held, Mapping) else ""
            return {"state": "ready", "op_id": op_id, "quiesced": True, "in_flight": []}
        return {"state": "resumed", "actions": []}

    async def short(ctx: ActionContext, args: Mapping[str, JSON]) -> ActionResult:
        await ctx.progress(1, 2, "working")
        await ctx.progress(2, 2, "done")
        with contextlib.suppress(RuntimeError):  # the source may have ended
            source.emit(_status("done"))
        return ActionResult(ok=True, message=f"{ctx.action.value} done")

    async def long(ctx: ActionContext, args: Mapping[str, JSON]) -> OpHandle:
        handle = ctx.ops.start(ctx.action, "started")
        ctx.ops.finish(handle, result=ActionResult(ok=True, message=f"{ctx.action.value} done"))
        return handle

    for act in (Action.INSTALL, Action.UNINSTALL, Action.START):
        service.action(act)(short)
    service.action(Action.STOP)(long)
    service.action(Action.RESTART)(long)

    @service.subject_index
    async def index(subject: str) -> SubjectIndex:
        return SubjectIndex(subject, (SUMMARY, NOTES), tuple(src.info() for src in service.sources.values()))

    @service.subject_resource(SUMMARY)
    async def summary(subject: str) -> Content:
        return Content("application/json", text=json.dumps({"subject": subject, "files": 3}), ttl_ms=1000)

    @service.subject_resource(NOTES)
    async def notes(subject: str) -> Content:
        return Content("text/plain", text=f"notes for {subject}", ttl_ms=5000)

    _domain_tools(service)
    return service


def _domain_tools(service: Service) -> None:
    """One reader tool (``ref.echo``) and one operator tool (``ref.run``, a ``handle`` tool) for the kit."""
    schema: dict[str, JSON] = {"type": "object", "properties": {"text": {"type": "string"}}}

    @service.tool(
        f"{TOOL}.ref.echo",
        input_schema=schema,
        hints=ActionHints(read_only=True, destructive=False, idempotent=True, long="sync"),
        audience="reader",
        title="Echo",
        description="Return the arguments.",
    )
    async def echo(ctx: ToolContext, args: Mapping[str, JSON]) -> ActionResult:
        return ActionResult(ok=True, message="echo", data={"args": dict(args)})

    @service.tool(
        f"{TOOL}.ref.run",
        input_schema={"type": "object", "properties": {}},
        hints=ActionHints(read_only=False, destructive=True, idempotent=False, long="handle"),
        audience="operator",
        title="Run",
        description="Start a background run and finish it.",
    )
    async def run(ctx: ToolContext, args: Mapping[str, JSON]) -> OpHandle:
        handle = ctx.ops.start(tool=f"{TOOL}.ref.run", message="started")
        ctx.ops.finish(handle, result=ActionResult(ok=True, message="run done"))
        return handle


def _status(state: str) -> Frame:
    from cli_svckit import live

    return live.status(state)


def main(argv: list[str] | None = None) -> int:
    """Entry point: ``[--state-dir DIR] [serve [--unix] | <cli arguments>]``."""
    args = list(sys.argv[1:] if argv is None else argv)
    state_dir: Path | None = None
    if args[:1] == ["--state-dir"] and len(args) >= 2:
        state_dir, args = Path(args[1]), args[2:]
    service = build_reference(state_dir=state_dir)
    if args[:1] == ["serve"]:
        from cli_svckit.api.service import serve_http

        try:
            asyncio.run(serve_http(service, unix_socket="--unix" in args))
        except KeyboardInterrupt:
            pass
        return 0
    from cli_svckit.api.cli import make_cli

    make_cli(service)(args=args, prog_name=TOOL)
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
