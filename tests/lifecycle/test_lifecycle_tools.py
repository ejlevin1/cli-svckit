"""In-memory tests of cli_svckit._mcp.lifecycle (svc.* tools, svc://health|doctor|leases)."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Mapping
from typing import Any

import anyio
import pytest
from mcp import Client

from cli_svckit._mcp import lifecycle
from cli_svckit._mcp import server as srv
from cli_svckit.api.service import ActionContext, Service
from cli_svckit.api.types import (
    DEFAULT_HINTS,
    Action,
    ActionError,
    ActionResult,
    Check,
    Health,
    HealthStatus,
    OpHandle,
    OpState,
    ServiceState,
)


class Box:
    up = True
    gate: asyncio.Event | None = None
    health_status = HealthStatus.OK


def make_service(box: Box | None = None) -> Service:
    box = box or Box()
    svc = Service("example-tool", version="1.2.3", state=lambda: ServiceState(up=box.up, pid=42 if box.up else None))

    @svc.health
    async def health() -> Health:
        return Health(box.health_status, ServiceState(up=box.up), (Check("db", box.health_status, "x"),))

    @svc.doctor
    async def doctor(ctx: ActionContext, deep: bool) -> Health:
        await ctx.progress(1, 2, "half")
        return Health(HealthStatus.OK, ServiceState(up=box.up), (Check("disk:root", HealthStatus.OK, "fine"),))

    for action in (Action.INSTALL, Action.UNINSTALL, Action.START):

        async def simple(ctx: ActionContext, args: Mapping[str, Any], _a: Action = action) -> ActionResult:
            await ctx.progress(1, 3, "one")
            await ctx.progress(2, 3, "two")
            await ctx.progress(3, 3, "three")
            if args.get("fail"):
                raise ActionError("requires_root", "need root", retry_after_s=2.5)
            return ActionResult(ok=True, message=f"{_a.value} done", data={"changed": True, "actions": []})

        svc.action(action)(simple)

    @svc.action(Action.STOP)
    async def stop(ctx: ActionContext, args: Mapping[str, Any]) -> ActionResult:
        if box.gate is not None:
            await box.gate.wait()
        box.up = False
        return ActionResult(ok=True, message="stopped")

    @svc.action(Action.RESTART)
    async def restart(ctx: ActionContext, args: Mapping[str, Any]) -> ActionResult:
        await ctx.progress(1, 2, "restarting")
        return ActionResult(ok=True, message="restarted")

    @svc.leases
    def leases(op: str, params: Mapping[str, Any]) -> dict[str, Any]:
        if op == "list":
            return {"leases": [{"id": "op-1"}]}
        return {"state": "ready", "op_id": "op-1", "quiesced": True, "in_flight": []}

    return svc


@pytest.fixture
def box() -> Box:
    return Box()


@pytest.fixture
def config(monkeypatch: pytest.MonkeyPatch) -> lifecycle.LifecycleConfig:
    cfg = lifecycle.LifecycleConfig(progress_interval_s=0.0)
    monkeypatch.setattr(lifecycle, "CONFIG", cfg)
    return cfg


def server_for(service: Service) -> Any:
    return srv.build_server(service)


async def settle(svc: Service, op_id: str) -> Any:
    status = svc.ops.get(op_id)
    for _ in range(100):
        status = svc.ops.get(op_id)
        if status is not None and status.state.terminal:
            break
        await asyncio.sleep(0)
    return status


async def test_annotations_match_table(box: Box, config: lifecycle.LifecycleConfig) -> None:
    async with Client(server_for(make_service(box))) as client:
        tools = {t.name: t for t in (await client.list_tools()).tools}
    assert set(tools) == {f"svc.{a.value}" for a in Action}
    for action in Action:
        ann = tools[f"svc.{action.value}"].annotations
        hints = DEFAULT_HINTS[action]
        assert ann is not None
        assert (ann.read_only_hint, ann.destructive_hint, ann.idempotent_hint) == (
            hints.read_only,
            hints.destructive,
            hints.idempotent,
        )
    assert tools["svc.prepare"].input_schema["properties"]["op"]["type"] == "object"  # lease.json inlined
    assert "$ref" not in json.dumps(tools["svc.prepare"].input_schema)


async def test_tools_only_for_registered_actions(config: lifecycle.LifecycleConfig) -> None:
    svc = Service("example-tool", version="1")

    @svc.action(Action.START)
    async def start(ctx: ActionContext, args: Mapping[str, Any]) -> ActionResult:
        return ActionResult(ok=True)

    async with Client(server_for(svc)) as client:
        assert [t.name for t in (await client.list_tools()).tools] == ["svc.start"]


async def test_progress_delivered(box: Box, config: lifecycle.LifecycleConfig) -> None:
    seen: list[tuple[float, float | None, str | None]] = []

    async def on_progress(progress: float, total: float | None, message: str | None) -> None:
        seen.append((progress, total, message))

    async with Client(server_for(make_service(box))) as client:
        res = await client.call_tool("svc.start", {}, progress_callback=on_progress)
    assert not res.is_error
    assert res.structured_content == {"ok": True, "data": {"changed": True, "actions": []}, "message": "start done"}
    assert seen == [(1, 3, "one"), (2, 3, "two"), (3, 3, "three")]


async def test_progress_rate_limited(box: Box, config: lifecycle.LifecycleConfig) -> None:
    config.clock = lambda: 0.0
    config.progress_interval_s = 1.0
    seen: list[float] = []

    async def on_progress(progress: float, total: float | None, message: str | None) -> None:
        seen.append(progress)

    async with Client(server_for(make_service(box))) as client:
        await client.call_tool("svc.install", {}, progress_callback=on_progress)
    assert seen == [1, 3]  # first goes through, the second is within the interval, the final one always


async def test_error_shape(box: Box, config: lifecycle.LifecycleConfig) -> None:
    async with Client(server_for(make_service(box))) as client:
        res = await client.call_tool("svc.install", {"fail": True})
    assert res.is_error
    assert res.structured_content == {"error": {"code": "requires_root", "message": "need root", "retry_after_s": 2.5}}


async def test_crashing_handler_is_internal_error(config: lifecycle.LifecycleConfig) -> None:
    svc = Service("example-tool", version="1")

    @svc.action(Action.START)
    async def start(ctx: ActionContext, args: Mapping[str, Any]) -> ActionResult:
        raise RuntimeError("boom")

    async with Client(server_for(svc)) as client:
        res = await client.call_tool("svc.start", {})
    assert res.is_error and res.structured_content is not None
    assert res.structured_content["error"]["code"] == "internal"


async def test_missing_required_argument_is_invalid(box: Box, config: lifecycle.LifecycleConfig) -> None:
    async with Client(server_for(make_service(box))) as client:
        res = await client.call_tool("svc.prepare", {})
    assert res.is_error and res.structured_content is not None
    assert res.structured_content["error"]["code"] == "invalid"


async def test_stop_fast_returns_result(box: Box, config: lifecycle.LifecycleConfig) -> None:
    async with Client(server_for(make_service(box))) as client:
        res = await client.call_tool("svc.stop", {})
    assert res.structured_content is not None and res.structured_content["ok"] is True


async def test_stop_over_threshold_returns_handle(box: Box, config: lifecycle.LifecycleConfig) -> None:
    box.gate = asyncio.Event()
    seen: list[float] = []

    async def wait(task: asyncio.Task[Any], timeout_s: float) -> bool:
        seen.append(timeout_s)
        return False  # pretend the threshold passed

    config.wait = wait
    svc = make_service(box)
    async with Client(server_for(svc)) as client:
        res = await client.call_tool("svc.stop", {})
        assert seen == [10.0]
        assert res.structured_content is not None
        op = res.structured_content["op"]
        assert op["uri"] == f"svc://ops/{op['id']}"
        status = svc.ops.get(op["id"])
        assert status is not None and status.state is OpState.WORKING
        box.gate.set()
        status = await settle(svc, op["id"])
    assert status is not None and status.state is OpState.COMPLETED


async def test_restart_always_handle(box: Box, config: lifecycle.LifecycleConfig) -> None:
    waits: list[float] = []

    async def wait(task: asyncio.Task[Any], timeout_s: float) -> bool:
        waits.append(timeout_s)
        return False

    config.wait = wait
    svc = make_service(box)
    async with Client(server_for(svc)) as client:
        res = await client.call_tool("svc.restart", {})
        assert waits == [0.0]
        assert res.structured_content is not None and "op" in res.structured_content
        status = await settle(svc, res.structured_content["op"]["id"])
    assert status is not None and status.state is OpState.COMPLETED
    assert status.progress == 1.0


async def test_handler_returned_handle_is_passed_on(config: lifecycle.LifecycleConfig) -> None:
    svc = Service("example-tool", version="1")
    inner: list[OpHandle] = []

    @svc.action(Action.RESTART)
    async def restart(ctx: ActionContext, args: Mapping[str, Any]) -> OpHandle:
        inner.append(ctx.ops.start(Action.RESTART))
        return inner[0]

    async def wait(task: asyncio.Task[Any], timeout_s: float) -> bool:
        await asyncio.wait({task})
        return True

    config.wait = wait
    async with Client(server_for(svc)) as client:
        res = await client.call_tool("svc.restart", {})
    assert res.structured_content == inner[0].to_json()


async def test_service_down_behaviour(box: Box, config: lifecycle.LifecycleConfig) -> None:
    box.up = False
    async with Client(server_for(make_service(box))) as client:
        health = json.loads((await client.read_resource("svc://health")).contents[0].text)
        assert health["status"] == "fail"
        assert health["service"] == {"up": False, "pid": None}
        assert health["checks"][0]["name"] == "service" and health["checks"][0]["status"] == "fail"
        for tool in ("svc.start", "svc.install", "svc.doctor"):
            res = await client.call_tool(tool, {})
            assert not res.is_error, tool


async def test_health_resource_mime_and_content(box: Box, config: lifecycle.LifecycleConfig) -> None:
    async with Client(server_for(make_service(box))) as client:
        listed = {str(r.uri): r for r in (await client.list_resources()).resources}
        assert listed["svc://health"].mime_type == "application/health+json"
        read = await client.read_resource("svc://health")
    doc = json.loads(read.contents[0].text)
    assert Health.from_json(doc).status is HealthStatus.OK


async def test_doctor_and_leases_read(box: Box, config: lifecycle.LifecycleConfig) -> None:
    async with Client(server_for(make_service(box))) as client:
        doctor = json.loads((await client.read_resource("svc://doctor")).contents[0].text)
        leases = json.loads((await client.read_resource("svc://leases")).contents[0].text)
        res = await client.call_tool("svc.doctor", {"deep": True})
    assert doctor["checks"][0]["name"] == "disk:root"
    assert leases == {"leases": [{"id": "op-1"}]}
    assert res.structured_content is not None and res.structured_content["data"]["status"] == "ok"


async def test_health_change_reaches_listener(box: Box, config: lifecycle.LifecycleConfig) -> None:
    async with Client(server_for(make_service(box))) as client:
        async with client.listen(resource_subscriptions=["svc://health"]) as sub:
            await client.read_resource("svc://health")  # baseline
            box.health_status = HealthStatus.WARN
            await client.call_tool("svc.start", {})  # an action re-checks health
            with anyio.fail_after(5):
                event = await sub.__anext__()
    assert getattr(event, "uri", None) == "svc://health"


async def test_prepare_through_leases_hook(box: Box, config: lifecycle.LifecycleConfig) -> None:
    async with Client(server_for(make_service(box))) as client:
        res = await client.call_tool("svc.prepare", {"op": {"id": "op-1"}, "poll": 0})
    assert res.structured_content is not None and res.structured_content["data"]["state"] == "ready"
