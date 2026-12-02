"""``example-tool``: a provider of profile ``svc/1`` written against the public API only.

    python example_provider.py [--state-dir DIR] svc mcp          # stdio server
    python example_provider.py [--state-dir DIR] mcp info --json
    python example_provider.py [--state-dir DIR] svc health --json
    python example_provider.py [--state-dir DIR] serve [--unix]   # host the endpoint in the foreground

The "service" is fake: ``start`` runs a background task that hosts the local endpoint, ``stop`` cancels it.
Subjects ``example-app://workspace-1/*`` offer a Markdown summary, a CSV of failures, a tiny PNG chart and a live
source ``job`` that carries every frame type.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import struct
import sys
import tempfile
import zlib
from collections.abc import Mapping
from pathlib import Path

from cli_svckit import live
from cli_svckit.api.cli import make_cli
from cli_svckit.api.service import ActionContext, Service, serve_http
from cli_svckit.api.types import (
    JSON,
    Action,
    ActionResult,
    Check,
    Content,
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
SUBJECT_GLOB = "example-app://workspace-1/*"
SUMMARY = ResourceSpec("summary.md", "Summary", "text/markdown", description="Run summary", order=1)
FAILURES = ResourceSpec("failures.csv", "Failures", "text/csv", description="Failed tests", order=2)
CHART = ResourceSpec("chart.png", "Chart", "image/png", description="Pass/fail chart", order=3)
JOB = "job"
FRAME_TYPES = ["status", "progress", "event", "gap", "log", "test", "message"]


def make_png(width: int = 8, height: int = 4) -> bytes:
    """A tiny RGB PNG (left half green, right half red), built in code."""

    def chunk(kind: bytes, body: bytes) -> bytes:
        crc = zlib.crc32(kind + body) & 0xFFFFFFFF
        return struct.pack(">I", len(body)) + kind + body + struct.pack(">I", crc)

    row = b"\x00" + b"\x30\xa0\x30" * (width // 2) + b"\xc0\x30\x30" * (width - width // 2)
    header = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", header)
        + chunk(b"IDAT", zlib.compress(row * height))
        + chunk(b"IEND", b"")
    )


def _recorded_pid(state_dir: Path | None) -> int | None:
    """Pid of the process hosting the endpoint (from its ``endpoint.json``), if that process is alive."""
    if state_dir is None:
        return None
    try:
        pid = json.loads((state_dir / "endpoint.json").read_text(encoding="utf-8"))["pid"]
    except (OSError, ValueError, KeyError, TypeError):
        return None
    return pid if isinstance(pid, int) and not isinstance(pid, bool) and pid_alive(pid) else None


def build_service(*, state_dir: Path | None = None, up: bool | None = None, unix_socket: bool = False) -> Service:
    """Build ``example-tool``. ``state_dir`` defaults to a fresh temp dir; ``up`` pins the reported state."""
    if state_dir is None:
        state_dir = Path(tempfile.mkdtemp(prefix="example-tool-"))
    state_dir.mkdir(parents=True, exist_ok=True)
    runner: list[asyncio.Task[None]] = []

    def state() -> ServiceState:
        if up is not None:
            return ServiceState(up=up, pid=os.getpid() if up else None)
        pid = _recorded_pid(state_dir)
        return ServiceState(up=pid is not None, pid=pid)

    service = Service(
        TOOL,
        version="1.0.0",
        title="Example Tool",
        state_dir=state_dir,
        subjects=[SubjectPattern(SUBJECT_GLOB)],
        state=state,
    )

    def run_job() -> None:
        """Produce one run of the job (called when the first listener attaches): one frame of every type."""
        for frame in (
            live.status("running", "job started"),
            live.progress(1, 4, "compiling"),
            live.event("compiled", {"units": 12}),
            live.gap(2, "slow consumer"),
            live.log([live.log_record("warming up", severity="INFO")]),
            live.tests(
                [
                    live.ctrf_test("test_login", "passed", 12),
                    live.ctrf_test("test_export", "failed", 40, message="boom"),
                ]
            ),
            live.message("assistant", "2 tests ran, 1 failed"),
            live.status("done"),
        ):
            job.emit(frame)

    job = service.source(JOB, title="Example job", frames=FRAME_TYPES, on_first=run_job)

    def running() -> bool:
        return bool(runner) and not runner[0].done()

    @service.health
    async def health() -> Health:
        st = service.service_state()
        status = HealthStatus.OK if st.up else HealthStatus.FAIL
        return Health(
            status, st, (Check("endpoint", status, "serving" if st.up else "stopped"),), "ok" if st.up else "down"
        )

    @service.doctor
    async def doctor(ctx: ActionContext, deep: bool) -> Health:
        await ctx.progress(1, 2, "checking state dir")
        ok = state_dir is not None and state_dir.is_dir()
        await ctx.progress(2, 2, "done")
        status = HealthStatus.OK if ok else HealthStatus.FAIL
        return Health(status, service.service_state(), (Check("deep" if deep else "quick", status),))

    @service.leases
    def leases(op: str, params: Mapping[str, JSON]) -> dict[str, JSON]:
        if op == "list":
            return {"leases": []}
        if op == "prepare":
            held = params.get("op")
            op_id = held.get("id", "") if isinstance(held, Mapping) else ""
            return {"state": "ready", "op_id": op_id, "quiesced": True, "in_flight": []}
        return {"state": "resumed", "actions": []}

    async def start_endpoint() -> None:
        if running():
            return
        task = asyncio.ensure_future(serve_http(service, unix_socket=unix_socket))
        runner[:] = [task]
        for _ in range(500):  # wait until the endpoint record shows up (or the task dies)
            if task.done() or _recorded_pid(state_dir) is not None:
                break
            await asyncio.sleep(0.01)
        if task.done():
            runner.clear()
            task.result()

    async def stop_endpoint() -> None:
        if not runner:
            return
        task = runner.pop()
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError, Exception):
            await task

    @service.action(Action.START)
    async def start(ctx: ActionContext, args: Mapping[str, JSON]) -> ActionResult:
        await ctx.progress(1, 2, "starting")
        if up is None:
            await start_endpoint()
        await ctx.progress(2, 2, "started")
        return ActionResult(ok=True, message="started")

    async def long_action(ctx: ActionContext, args: Mapping[str, JSON]) -> OpHandle:
        handle = ctx.ops.start(ctx.action, "working")
        if ctx.action is Action.STOP and up is None:
            # The endpoint may be serving this very call: stop it after the handle is returned.
            asyncio.get_running_loop().call_later(0.05, lambda: asyncio.ensure_future(stop_endpoint()))
        ctx.ops.finish(handle, result=ActionResult(ok=True, message=f"{ctx.action.value} done"))
        return handle

    service.action(Action.STOP)(long_action)
    service.action(Action.RESTART)(long_action)

    async def simple(ctx: ActionContext, args: Mapping[str, JSON]) -> ActionResult:
        await ctx.progress(1, 1, ctx.action.value)
        return ActionResult(ok=True, message=f"{ctx.action.value} done")

    service.action(Action.INSTALL)(simple)
    service.action(Action.UNINSTALL)(simple)

    @service.subject_index
    async def index(subject: str) -> SubjectIndex:
        return SubjectIndex(subject, (SUMMARY, FAILURES, CHART), (job.info(),))

    @service.subject_resource(SUMMARY)
    async def summary(subject: str) -> Content:
        text = f"# Summary\n\nSubject: `{subject}`\n\n| tests | passed | failed |\n| --- | --- | --- |\n| 2 | 1 | 1 |\n"
        return Content("text/markdown", text=text, ttl_ms=1000)

    @service.subject_resource(FAILURES)
    async def failures(subject: str) -> Content:
        return Content("text/csv", text="test,message\r\ntest_export,boom\r\n", ttl_ms=1000)

    @service.subject_resource(CHART)
    async def chart(subject: str) -> Content:
        return Content("image/png", data=make_png(), ttl_ms=60000)

    return service


def main(argv: list[str] | None = None) -> int:
    """Entry point: ``[--state-dir DIR] [serve [--unix] | <cli arguments>]``."""
    args = list(sys.argv[1:] if argv is None else argv)
    state_dir: Path | None = None
    if args[:1] == ["--state-dir"] and len(args) >= 2:
        state_dir, args = Path(args[1]), args[2:]
    unix = "--unix" in args
    service = build_service(state_dir=state_dir, unix_socket=unix)
    if args[:1] == ["serve"]:
        with contextlib.suppress(KeyboardInterrupt):
            asyncio.run(serve_http(service, unix_socket=unix))
        return 0
    make_cli(service)(args=args, prog_name=TOOL)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
