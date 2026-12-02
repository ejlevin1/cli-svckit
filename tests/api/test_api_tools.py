"""In-memory tests of domain tools: Service.tool, ToolContext, tool ops, op lookup, scopes and the tools feature."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Mapping
from typing import Any

import jsonschema
import pytest
from mcp import Client

from cli_svckit import schemas
from cli_svckit._mcp import lifecycle
from cli_svckit._mcp import server as srv
from cli_svckit._mcp.tools import PEER_KEY, SCOPE_KEY, current_peer, current_scope, using_scope
from cli_svckit.api.service import ActionContext, OpStore, Service, ToolContext
from cli_svckit.api.types import (
    Action,
    ActionError,
    ActionHints,
    ActionResult,
    OpHandle,
    OpState,
    OpStatus,
    PeerCreds,
    ToolInfo,
)

READ = ActionHints(read_only=True, destructive=False, idempotent=True, long="sync")
WRITE = ActionHints(read_only=False, destructive=True, idempotent=False, long="sync")
OBJ: dict[str, Any] = {"type": "object"}
STATUS_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {"build": {"type": "string"}, "verbose": {"type": "boolean"}},
    "required": ["build"],
    "additionalProperties": False,
}


class Box:
    gate: asyncio.Event | None = None
    seen: list[ToolContext]

    def __init__(self) -> None:
        self.seen = []


def make_service(box: Box | None = None) -> Service:
    box = box or Box()
    svc = Service("example-tool", version="1.0.0")

    @svc.action(Action.STOP, hints=ActionHints(read_only=False, destructive=True, idempotent=True, long="handle"))
    async def stop(ctx: ActionContext, args: Mapping[str, Any]) -> ActionResult:
        return ActionResult(ok=True, message="stopped")

    @svc.tool(
        "example-tool.build.status",
        input_schema=STATUS_SCHEMA,
        hints=READ,
        audience="reader",
        title="Build status",
    )
    async def status(ctx: ToolContext, args: Mapping[str, Any]) -> ActionResult:
        """Status of a build."""
        box.seen.append(ctx)
        return ActionResult(ok=True, data={"build": args["build"], "state": "green"}, message="green")

    @svc.tool(
        "example-tool.build.run",
        input_schema=OBJ,
        hints=ActionHints(read_only=False, destructive=False, idempotent=False, long="progress"),
    )
    async def run(ctx: ToolContext, args: Mapping[str, Any]) -> ActionResult:
        box.seen.append(ctx)
        await ctx.progress(1, 2, "half")
        await ctx.progress(2, 2, "done")
        if args.get("fail"):
            raise ActionError("forbidden", "not allowed")
        if args.get("crash"):
            raise RuntimeError("boom")
        return ActionResult(ok=True, message="ran")

    @svc.tool(
        "example-tool.build.deploy",
        input_schema=OBJ,
        hints=ActionHints(read_only=False, destructive=True, idempotent=False, long="handle"),
        description="Deploy a build.",
    )
    async def deploy(ctx: ToolContext, args: Mapping[str, Any]) -> ActionResult:
        box.seen.append(ctx)
        await ctx.progress(1, 2, "deploying")
        if box.gate is not None:
            await box.gate.wait()
        if args.get("fail"):
            raise ActionError("timeout", "too slow", retry_after_s=1.0)
        return ActionResult(ok=True, data={"deployed": True}, message="deployed")

    return svc


@pytest.fixture
def config(monkeypatch: pytest.MonkeyPatch) -> lifecycle.LifecycleConfig:
    cfg = lifecycle.LifecycleConfig(progress_interval_s=0.0)
    monkeypatch.setattr(lifecycle, "CONFIG", cfg)
    return cfg


async def settle(svc: Service, op_id: str) -> OpStatus | None:
    status = svc.ops.get(op_id)
    for _ in range(100):
        status = svc.ops.get(op_id)
        if status is not None and status.state.terminal:
            break
        await asyncio.sleep(0)
    return status


def _op_validator() -> jsonschema.Draft202012Validator:
    return jsonschema.Draft202012Validator(schemas.load("op.v1"))


# --- registration refusals ------------------------------------------------------------------------------------------


async def _h(ctx: ToolContext, args: Mapping[str, Any]) -> ActionResult:
    return ActionResult(ok=True)


@pytest.mark.parametrize(
    "name",
    [
        "other-tool.status",  # wrong namespace
        "example-tool",  # no segment
        "example-tool.",  # empty segment
        "example-tool.Build",  # upper case
        "example-tool.1build",  # starts with a digit
        "example-tool.build..x",  # empty inner segment
        "example-tool.build x",  # space
        "svc.status",  # reserved
        "example-tool." + "a" * 120,  # too long
        "",
    ],
)
def test_bad_names_refused(name: str) -> None:
    svc = Service("example-tool", version="1")
    with pytest.raises(ValueError):
        svc.tool(name, input_schema=OBJ, hints=READ)(_h)
    assert svc.tools == {}


def test_name_rules_accept_segments_and_max_length() -> None:
    svc = Service("example-tool", version="1")
    svc.tool("example-tool.build.status_x-2", input_schema=OBJ, hints=READ)(_h)
    name = "example-tool." + "a" * (128 - len("example-tool."))
    svc.tool(name, input_schema=OBJ, hints=READ)(_h)
    assert set(svc.tools) == {"example-tool.build.status_x-2", name}


def test_svc_service_cannot_register_tools() -> None:
    svc = Service("svc", version="1")
    with pytest.raises(ValueError, match="reserved"):
        svc.tool("svc.status", input_schema=OBJ, hints=READ)(_h)


def test_duplicate_refused() -> None:
    svc = Service("example-tool", version="1")
    deco = svc.tool("example-tool.a", input_schema=OBJ, hints=READ)
    deco(_h)
    with pytest.raises(ValueError, match="already registered"):
        svc.tool("example-tool.a", input_schema=OBJ, hints=READ)(_h)
    with pytest.raises(ValueError, match="already registered"):
        deco(_h)


@pytest.mark.parametrize("schema", [{}, {"type": "array"}, {"type": "string"}, [], "object"])
def test_schema_must_be_object(schema: Any) -> None:
    svc = Service("example-tool", version="1")
    with pytest.raises(ValueError, match="object schema"):
        svc.tool("example-tool.a", input_schema=schema, hints=READ)(_h)


def test_schema_is_deep_copied() -> None:
    schema: dict[str, Any] = {"type": "object", "properties": {"x": {"type": "string"}}}
    svc = Service("example-tool", version="1")
    svc.tool("example-tool.a", input_schema=schema, hints=READ)(_h)
    schema["properties"]["x"]["type"] = "integer"
    assert svc.tools["example-tool.a"].input_schema == {"type": "object", "properties": {"x": {"type": "string"}}}


@pytest.mark.parametrize(
    "hints",
    [
        ActionHints(read_only=False, destructive=False, idempotent=True, long="sync"),
        ActionHints(read_only=True, destructive=True, idempotent=True, long="sync"),
    ],
)
def test_reader_tool_must_be_read_only(hints: ActionHints) -> None:
    svc = Service("example-tool", version="1")
    with pytest.raises(ValueError, match="reader"):
        svc.tool("example-tool.a", input_schema=OBJ, hints=hints, audience="reader")(_h)


def test_bad_audience_hints_and_sync_handler_refused() -> None:
    svc = Service("example-tool", version="1")
    with pytest.raises(ValueError, match="audience"):
        svc.tool("example-tool.a", input_schema=OBJ, hints=READ, audience="admin")(_h)  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="hints"):
        svc.tool("example-tool.a", input_schema=OBJ, hints=None)(_h)  # type: ignore[arg-type]

    def sync(ctx: ToolContext, args: Mapping[str, Any]) -> ActionResult:
        return ActionResult(ok=True)

    with pytest.raises(TypeError):
        svc.tool("example-tool.a", input_schema=OBJ, hints=READ)(sync)
    assert svc.tools == {}


def test_tool_name_still_a_string() -> None:
    svc = Service("example-tool", version="1")
    assert svc.tool == "example-tool"
    assert isinstance(svc.tool, str)
    assert f"{svc.tool}.x" == "example-tool.x"
    assert json.dumps({"tool": svc.tool}) == '{"tool": "example-tool"}'
    assert svc.profile_settings()["tool"] == "example-tool"
    svc.tool = "other-tool"
    assert svc.tool == "other-tool"
    svc.tool("other-tool.a", input_schema=OBJ, hints=READ)(_h)
    assert "other-tool.a" in svc.tools


def test_registration_info_and_toolinfo_round_trip() -> None:
    svc = make_service()
    info = svc.tools["example-tool.build.status"].info()
    assert info == ToolInfo(
        name="example-tool.build.status",
        title="Build status",
        description="Status of a build.",
        input_schema=STATUS_SCHEMA,
        hints=READ,
        audience="reader",
    )
    assert ToolInfo.from_json(info.to_json()) == info
    assert ToolInfo.from_json(json.dumps(info.to_json())) == info
    bare = ToolInfo.from_json({"name": "example-tool.x"})
    assert (bare.hints.read_only, bare.hints.long, bare.audience) == (False, "sync", "operator")
    with pytest.raises(ValueError):
        ToolInfo.from_json({"name": "x", "_meta": {"io.github.ejlevin1.svckit/audience": "admin"}})
    with pytest.raises(ValueError):
        ToolInfo.from_json({"name": "x", "_meta": {"io.github.ejlevin1.svckit/long": "later"}})
    with pytest.raises(ValueError):
        ToolInfo.from_json({"title": "no name"})


# --- op handles and the op store -------------------------------------------------------------------------------------


def test_op_handle_needs_exactly_one() -> None:
    with pytest.raises(ValueError):
        OpHandle("op-1", None)
    with pytest.raises(ValueError):
        OpHandle("op-1", Action.STOP, tool="example-tool.a")
    with pytest.raises(ValueError):
        OpHandle("op-1", None, tool="")
    assert OpHandle("op-1", None, tool="example-tool.a").tool == "example-tool.a"
    store = OpStore()
    with pytest.raises(ValueError):
        store.start()
    with pytest.raises(ValueError):
        store.start(Action.STOP, tool="example-tool.a")
    assert store.start(Action.STOP, "m").action is Action.STOP  # positional form still works
    assert store.start(tool="example-tool.a").tool == "example-tool.a"


def test_lifecycle_op_doc_unchanged_and_tool_op_doc() -> None:
    store = OpStore()
    stop = store.start(Action.STOP)
    doc = store.get(stop)
    assert doc is not None
    assert list(doc.to_json()) == ["op", "action", "state", "progress", "message", "result", "error"]
    assert "tool" not in doc.to_json()
    tool = store.start(tool="example-tool.build.deploy")
    tdoc = store.finish(tool, result=ActionResult(ok=True, message="ok")).to_json()
    assert tdoc["action"] == "tool" and tdoc["tool"] == "example-tool.build.deploy"
    _op_validator().validate(tdoc)
    _op_validator().validate(doc.to_json())
    assert OpStatus.from_json(tdoc).handle == tool
    assert OpStatus.from_json(doc.to_json()).handle == stop
    missing = dict(tdoc)
    del missing["tool"]
    assert not _op_validator().is_valid(missing)
    with pytest.raises(ValueError):
        OpStatus.from_json(missing)
    assert OpHandle.from_json(tool.to_json(), "tool", tool=tool.tool) == tool
    with pytest.raises(ValueError):
        OpHandle.from_json(tool.to_json(), "tool")


async def test_op_lookup_read_through() -> None:
    journal = {
        "op-old": OpStatus(OpHandle("op-old", None, tool="example-tool.build.deploy"), OpState.COMPLETED, 1.0, "done")
    }
    svc = Service("example-tool", version="1")

    @svc.op_lookup
    def lookup(op_id: str) -> OpStatus | None:
        return journal.get(op_id)

    assert svc.ops.get("op-old") == journal["op-old"]
    assert svc.ops.get("op-none") is None
    seen = [s async for s in svc.ops.listen("op-old")]
    assert seen == [journal["op-old"]]
    with pytest.raises(KeyError):
        svc.ops.update("op-old", progress=0.5)  # looked-up ops are read-only here
    with pytest.raises(ValueError, match="already"):
        svc.op_lookup(lookup)

    async def async_lookup(op_id: str) -> None:
        return None

    with pytest.raises(TypeError):
        Service("example-tool", version="1").op_lookup(async_lookup)
    assert OpStore(lookup=journal.get).get("op-old") is journal["op-old"]


# --- the server feature ----------------------------------------------------------------------------------------------


async def test_list_shows_schema_annotations_meta(config: lifecycle.LifecycleConfig) -> None:
    with using_scope("operator"):
        async with Client(srv.build_server(make_service())) as client:
            tools = {t.name: t for t in (await client.list_tools()).tools}
    assert set(tools) == {
        "svc.stop",
        "example-tool.build.status",
        "example-tool.build.run",
        "example-tool.build.deploy",
    }
    st = tools["example-tool.build.status"]
    assert st.input_schema == STATUS_SCHEMA
    assert st.title == "Build status" and st.description == "Status of a build."
    assert st.annotations is not None
    assert (st.annotations.read_only_hint, st.annotations.destructive_hint, st.annotations.idempotent_hint) == (
        True,
        False,
        True,
    )
    assert st.annotations.open_world_hint is False
    assert st.meta == {"io.github.ejlevin1.svckit/long": "sync", "io.github.ejlevin1.svckit/audience": "reader"}
    dep = tools["example-tool.build.deploy"]
    assert dep.meta == {"io.github.ejlevin1.svckit/long": "handle", "io.github.ejlevin1.svckit/audience": "operator"}
    info = ToolInfo.from_json(dep.model_dump(by_alias=True, mode="json"))
    assert info.audience == "operator" and info.hints.long == "handle" and info.hints.destructive


async def test_sync_call_gets_context(config: lifecycle.LifecycleConfig) -> None:
    box = Box()
    peer = PeerCreds(uid=501, pid=7, gid=20)
    with using_scope("operator", peer=peer):
        async with Client(srv.build_server(make_service(box))) as client:
            res = await client.call_tool("example-tool.build.status", {"build": "b1"})
    assert not res.is_error
    assert res.structured_content == {"ok": True, "data": {"build": "b1", "state": "green"}, "message": "green"}
    ctx = box.seen[0]
    assert (ctx.tool, ctx.scope, ctx.peer, ctx.op) == ("example-tool.build.status", "operator", peer, None)


async def test_progress_call(config: lifecycle.LifecycleConfig) -> None:
    seen: list[tuple[float, float | None, str | None]] = []

    async def on_progress(progress: float, total: float | None, message: str | None) -> None:
        seen.append((progress, total, message))

    with using_scope("operator"):
        async with Client(srv.build_server(make_service())) as client:
            res = await client.call_tool("example-tool.build.run", {}, progress_callback=on_progress)
    assert not res.is_error
    assert res.structured_content == {"ok": True, "data": {}, "message": "ran"}
    assert seen == [(1, 2, "half"), (2, 2, "done")]


async def test_handle_call_returns_op_at_once(config: lifecycle.LifecycleConfig) -> None:
    box = Box()
    box.gate = asyncio.Event()
    svc = make_service(box)
    validator = _op_validator()
    with using_scope("operator"):
        async with Client(srv.build_server(svc)) as client:
            res = await client.call_tool("example-tool.build.deploy", {})
            assert not res.is_error and res.structured_content is not None
            op = res.structured_content["op"]
            assert op["uri"] == f"svc://ops/{op['id']}"
            working = json.loads((await client.read_resource(op["uri"])).contents[0].text)
            validator.validate(working)
            assert (working["action"], working["tool"], working["state"]) == (
                "tool",
                "example-tool.build.deploy",
                "working",
            )
            box.gate.set()
            await settle(svc, op["id"])
            done = json.loads((await client.read_resource(op["uri"])).contents[0].text)
    validator.validate(done)
    assert done["state"] == "completed"
    assert done["result"] == {"ok": True, "data": {"deployed": True}, "message": "deployed"}
    assert box.seen[0].op is not None and box.seen[0].op.tool == "example-tool.build.deploy"


async def test_handle_call_failure_lands_in_op(config: lifecycle.LifecycleConfig) -> None:
    svc = make_service()
    with using_scope("operator"):
        async with Client(srv.build_server(svc)) as client:
            res = await client.call_tool("example-tool.build.deploy", {"fail": True})
            assert res.structured_content is not None
            status = await settle(svc, res.structured_content["op"]["id"])
    assert status is not None and status.state is OpState.FAILED
    assert status.error == {"code": "timeout", "message": "too slow", "retry_after_s": 1.0}


async def test_invalid_arguments(config: lifecycle.LifecycleConfig) -> None:
    box = Box()
    with using_scope("operator"):
        async with Client(srv.build_server(make_service(box))) as client:
            missing = await client.call_tool("example-tool.build.status", {})
            extra = await client.call_tool("example-tool.build.status", {"build": "b", "nope": 1})
    for res in (missing, extra):
        assert res.is_error and res.structured_content is not None
        assert res.structured_content["error"]["code"] == "invalid"
    assert box.seen == []


async def test_action_error_and_crash(config: lifecycle.LifecycleConfig) -> None:
    with using_scope("operator"):
        async with Client(srv.build_server(make_service())) as client:
            failed = await client.call_tool("example-tool.build.run", {"fail": True})
            crashed = await client.call_tool("example-tool.build.run", {"crash": True})
    assert failed.is_error and failed.structured_content == {"error": {"code": "forbidden", "message": "not allowed"}}
    assert crashed.is_error and crashed.structured_content is not None
    assert crashed.structured_content["error"] == {"code": "internal", "message": "RuntimeError: boom"}


async def test_reader_scope_hides_operator_tools(config: lifecycle.LifecycleConfig) -> None:
    box = Box()
    with using_scope("reader"):
        async with Client(srv.build_server(make_service(box))) as client:
            names = {t.name for t in (await client.list_tools()).tools}
            hidden = await client.call_tool("example-tool.build.run", {})
            unknown = await client.call_tool("example-tool.build.nope", {})
            reader = await client.call_tool("example-tool.build.status", {"build": "b"})
            stop = await client.call_tool("svc.stop", {})
    assert names == {"svc.stop", "example-tool.build.status"}
    assert hidden.is_error and unknown.is_error
    # byte-identical to an unknown tool, up to the name the caller sent
    assert hidden.model_dump_json() == unknown.model_dump_json().replace(
        "example-tool.build.nope", "example-tool.build.run"
    )
    assert [c.text for c in hidden.content] == ["Unknown tool: example-tool.build.run"]
    assert not reader.is_error
    assert not stop.is_error
    assert [c.scope for c in box.seen] == ["reader"]


async def test_default_scope_is_reader(config: lifecycle.LifecycleConfig) -> None:
    async with Client(srv.build_server(make_service())) as client:
        names = {t.name for t in (await client.list_tools()).tools}
    assert "example-tool.build.run" not in names and "example-tool.build.status" in names


async def test_domain_tools_off(config: lifecycle.LifecycleConfig) -> None:
    with using_scope("operator"):
        async with Client(srv.build_server(make_service(), domain_tools=False)) as client:
            names = {t.name for t in (await client.list_tools()).tools}
            settings = _profile(client)
    assert names == {"svc.stop"}
    assert "tools" not in settings


async def test_settings_key_only_with_tools(config: lifecycle.LifecycleConfig) -> None:
    async with Client(srv.build_server(make_service())) as client:
        on = _profile(client)
    async with Client(srv.build_server(Service("example-tool", version="1"))) as client:
        off = _profile(client)
    assert on["tools"] == {"namespace": "example-tool.", "audiences": ["reader", "operator"]}
    assert "tools" not in off
    jsonschema.Draft202012Validator(schemas.load("profile.v1")).validate(on)


def _profile(client: Client) -> dict[str, Any]:
    ext = client.server_capabilities.extensions or {}
    settings: dict[str, Any] = ext[srv.PROFILE_EXTENSION]
    return settings


async def test_lifecycle_handle_op_has_no_tool_key(config: lifecycle.LifecycleConfig) -> None:
    config.stop_threshold_s = 0.0
    svc = make_service()
    with using_scope("operator"):
        async with Client(srv.build_server(svc)) as client:
            res = await client.call_tool("svc.stop", {})
            assert res.structured_content is not None
            if "op" in res.structured_content:
                await settle(svc, res.structured_content["op"]["id"])
                doc = json.loads((await client.read_resource(res.structured_content["op"]["uri"])).contents[0].text)
                assert "tool" not in doc and doc["action"] == "stop"
    status = [s for s in svc.ops._ops.values()]
    assert status and all("tool" not in s.to_json() for s in status)


# --- scope helpers ---------------------------------------------------------------------------------------------------


class _Req:
    def __init__(self, scope: dict[str, Any]) -> None:
        self.scope = scope


class _ReqCtx:
    def __init__(self, scope: dict[str, Any]) -> None:
        self.request = _Req(scope)


class _McpCtx:
    def __init__(self, scope: dict[str, Any]) -> None:
        self.request_context = _ReqCtx(scope)


def test_scope_helpers() -> None:
    assert current_scope() == "reader"
    assert current_peer() is None
    peer = PeerCreds(uid=1)
    with using_scope("operator", peer=peer):
        assert current_scope() == "operator" and current_peer() is peer
        assert current_scope(_McpCtx({})) == "operator"
        assert current_scope(_McpCtx({SCOPE_KEY: "reader"})) == "reader"
        assert current_scope(_McpCtx({SCOPE_KEY: "root"})) == "reader"  # unknown marking fails closed
        assert current_peer(_McpCtx({PEER_KEY: PeerCreds(uid=2)})) == PeerCreds(uid=2)
        assert current_peer(_McpCtx({PEER_KEY: "x"})) is None
    assert current_scope() == "reader"
    with using_scope("reader"):
        assert current_scope(_ReqCtx({SCOPE_KEY: "operator"})) == "operator"
        assert current_scope(object()) == "reader"
    with pytest.raises(ValueError):
        with using_scope("root"):  # type: ignore[arg-type]
            pass


async def test_scope_middleware_marks_request() -> None:
    from cli_svckit._mcp.tools import _scope_middleware

    seen: list[tuple[str, PeerCreds | None]] = []

    async def call_next(ctx: Any) -> Any:
        seen.append((current_scope(), current_peer()))
        return None

    peer = PeerCreds(uid=3)
    await _scope_middleware(_ReqCtx({SCOPE_KEY: "operator", PEER_KEY: peer}), call_next)
    await _scope_middleware(_ReqCtx({}), call_next)
    with using_scope("operator"):
        await _scope_middleware(_ReqCtx({SCOPE_KEY: "reader"}), call_next)
    assert seen == [("operator", peer), ("reader", None), ("reader", None)]
    assert current_scope() == "reader"
