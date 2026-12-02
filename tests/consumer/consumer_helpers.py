"""Shared helpers for the consumer tests: a fake feature module (tools + resources) on a real in-memory server."""

from __future__ import annotations

import json
import sys
import types
from typing import Any

import pytest
from mcp.server.mcpserver import Context
from mcp_types import CallToolResult, TextContent

from cli_svckit._mcp import server as srv
from cli_svckit._mcp.server import FeatureContext, current_trace
from cli_svckit.api.service import Service
from cli_svckit.api.types import ServiceState

HEALTH = {"status": "ok", "service": {"up": True, "pid": 7}, "checks": [], "summary": "fine"}
OP_DONE = {
    "op": {"id": "o1", "uri": "svc://ops/o1"},
    "action": "restart",
    "state": "completed",
    "progress": 1.0,
    "message": "",
    "result": {"ok": True, "data": {}, "message": "done"},
    "error": None,
}


class Fake:
    """Mutable state of the fake feature; ``ctx`` is set when the server is built."""

    def __init__(self) -> None:
        self.health: dict[str, Any] = dict(HEALTH)
        self.ops: dict[str, dict[str, Any]] = {}
        self.ctx: FeatureContext | None = None

    def set_health(self, doc: dict[str, Any]) -> None:
        self.health = doc
        assert self.ctx is not None
        self.ctx.notify_updated("svc://health")


def make_service() -> Service:
    return Service("example-tool", version="1.0.0", state=lambda: ServiceState(up=True, pid=7))


def _trace() -> dict[str, str | None]:
    t = current_trace()
    return {} if t is None else {"traceparent": t.traceparent, "tracestate": t.tracestate, "baggage": t.baggage}


def install_fake_feature(monkeypatch: pytest.MonkeyPatch, fake: Fake) -> None:
    def install(ctx: FeatureContext) -> None:
        fake.ctx = ctx
        mcp = ctx.mcp

        @mcp.tool(name="svc.start")
        async def start(ctx_: Context) -> CallToolResult:  # type: ignore[type-arg]
            await ctx_.report_progress(1, 2, "half")
            await ctx_.report_progress(2, 2, "all")
            return CallToolResult(
                content=[TextContent(text="started")],
                structured_content={"ok": True, "data": {"trace": _trace()}, "message": "started"},
            )

        @mcp.tool(name="svc.stop")
        def stop() -> CallToolResult:
            err = {"code": "timeout", "message": "held by alice", "retry_after_s": 2.5}
            return CallToolResult(content=[TextContent(text="busy")], structured_content={"error": err}, is_error=True)

        @mcp.tool(name="svc.restart")
        def restart() -> CallToolResult:
            fake.ops["o1"] = OP_DONE
            return CallToolResult(
                content=[TextContent(text="op")], structured_content={"op": {"id": "o1", "uri": "svc://ops/o1"}}
            )

        @mcp.resource("svc://health", name="health", mime_type="application/health+json")
        def health() -> str:
            return json.dumps(fake.health)

        @mcp.resource("svc://ops/{id}", name="op", mime_type="application/json")
        def op(id: str) -> str:
            from mcp.server.mcpserver.exceptions import ResourceNotFoundError

            if id not in fake.ops:
                raise ResourceNotFoundError(f"Unknown operation: {id}")
            return json.dumps(fake.ops[id])

        @mcp.resource("example-tool://subject/{subject}", name="index", mime_type="application/json")
        def index(subject: str) -> str:
            return json.dumps({"subject": subject, "resources": [], "sources": []})

    mod = types.ModuleType("cli_svckit._mcp._consumer_fake")
    mod.install = install  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, mod.__name__, mod)
    monkeypatch.setattr(srv, "FEATURE_MODULES", (mod.__name__,))
