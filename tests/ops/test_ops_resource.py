"""In-memory tests of cli_svckit._mcp.ops (fake clock, no processes)."""

from __future__ import annotations

import json
import sys
import types
from pathlib import Path
from typing import Any

import pytest
from mcp import Client
from mcp.shared.exceptions import MCPError

from cli_svckit._mcp import ops
from cli_svckit._mcp import server as srv
from cli_svckit.api.service import OpStore, Service
from cli_svckit.api.types import Action, ActionError, ActionResult, OpHandle

SCHEMA = json.loads((Path(srv.__file__).parent.parent / "schemas" / "op.v1.json").read_text())


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


def validate(doc: Any) -> None:
    jsonschema = pytest.importorskip("jsonschema")
    jsonschema.Draft202012Validator(SCHEMA).validate(doc)


@pytest.fixture
def clock() -> Clock:
    return Clock()


@pytest.fixture
def setup(monkeypatch: pytest.MonkeyPatch, clock: Clock) -> tuple[Service, Any, list[str]]:
    service = Service("example-tool", version="1.0.0")
    service.ops = OpStore(clock=clock, keep_finished=3)
    seen: list[str] = []

    def install(ctx: srv.FeatureContext) -> None:
        ops.install(ctx, clock=clock, retention_s=100)
        ctx.add_resource_listener(seen.append)

    mod = types.ModuleType("cli_svckit._mcp.ops")
    mod.install = install  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "cli_svckit._mcp.ops", mod)
    monkeypatch.setattr(srv, "FEATURE_MODULES", ("cli_svckit._mcp.ops",))
    return service, srv.build_server(service), seen


async def read(client: Client, uri: str) -> dict[str, Any]:
    res = await client.read_resource(uri)
    assert res.contents[0].mime_type == "application/json"
    doc: dict[str, Any] = json.loads(res.contents[0].text)
    validate(doc)
    return doc


def test_op_result_seam() -> None:
    h = OpHandle(id="op-1", action=Action.STOP)
    assert ops.op_result(h) == {"op": {"id": "op-1", "uri": "svc://ops/op-1"}}


async def test_states_and_settings(setup: Any) -> None:
    service, mcp, _ = setup
    async with Client(mcp) as client:
        h = service.ops.start(Action.RESTART, "stopping")
        doc = await read(client, h.uri)
        assert doc["state"] == "working" and doc["action"] == "restart" and doc["message"] == "stopping"
        service.ops.update(h, progress=0.5, message="half")
        doc = await read(client, h.uri)
        assert doc["progress"] == 0.5 and doc["message"] == "half"
        service.ops.finish(h, result=ActionResult(ok=True, message="done"))
        doc = await read(client, h.uri)
        assert doc["state"] == "completed" and doc["result"]["ok"] is True and doc["error"] is None

        f = service.ops.start(Action.STOP)
        service.ops.finish(f, error=ActionError("timeout", "timed out", retry_after_s=5))
        doc = await read(client, f.uri)
        assert doc["state"] == "failed" and doc["error"]["code"] == "timeout"

        c = service.ops.start(Action.START)
        service.ops.finish(c, cancelled=True)
        assert (await read(client, c.uri))["state"] == "cancelled"
        ext = client.server_capabilities.extensions[srv.PROFILE_EXTENSION]
        assert ext["ops"] == {"template": "svc://ops/{id}"}


async def test_updates_reach_listener_in_order(setup: Any) -> None:
    service, _, seen = setup
    h = service.ops.start(Action.INSTALL)
    service.ops.update(h, progress=0.3)
    service.ops.update(h, progress=0.6)
    service.ops.finish(h, result=ActionResult(ok=True))
    service.ops.update(h, progress=0.9)  # finished: no change, no notification
    assert seen == [h.uri] * 4


async def test_unknown_id_is_invalid_params(setup: Any) -> None:
    _, mcp, _ = setup
    async with Client(mcp) as client:
        with pytest.raises(MCPError) as exc:
            await client.read_resource("svc://ops/nope")
        assert exc.value.error.code == -32602


async def test_ttl_expiry(setup: Any, clock: Clock) -> None:
    service, mcp, _ = setup
    async with Client(mcp) as client:
        h = service.ops.start(Action.START)
        clock.now += 1000  # working ops never expire
        assert (await read(client, h.uri))["state"] == "working"
        service.ops.finish(h, result=ActionResult(ok=True))
        clock.now += 50
        await read(client, h.uri)
        clock.now += 51
        with pytest.raises(MCPError) as exc:
            await client.read_resource(h.uri)
        assert exc.value.error.code == -32602


async def test_count_retention(setup: Any) -> None:
    service, mcp, _ = setup
    async with Client(mcp) as client:
        handles = [service.ops.start(Action.START) for _ in range(5)]
        for h in handles:
            service.ops.finish(h, result=ActionResult(ok=True))
        for h in handles[:2]:
            with pytest.raises(MCPError) as exc:
                await client.read_resource(h.uri)
            assert exc.value.error.code == -32602
        for h in handles[2:]:
            await read(client, h.uri)
