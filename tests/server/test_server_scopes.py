"""Token scopes on the endpoint, unix peer creds, the stdio shim without domain tools and the typed tool client.

All in-process: raw ASGI JSON-RPC (``httpx2.ASGITransport``), in-memory MCP transports, ``socket.socketpair()``.
"""

from __future__ import annotations

import asyncio
import json
import os
import socket
from collections.abc import AsyncIterator, Mapping
from contextlib import AsyncExitStack, asynccontextmanager
from pathlib import Path
from typing import Any

import httpx2
import pytest

from cli_svckit._mcp import http as mh
from cli_svckit._mcp import info as _info
from cli_svckit._mcp import proxy
from cli_svckit._mcp.client import Connectors
from cli_svckit._mcp.tools import PEER_KEY, SCOPE_KEY
from cli_svckit.api import (
    ActionContext,
    ActionError,
    ActionHints,
    ActionResult,
    Endpoint,
    McpInfo,
    NotFound,
    OpHandle,
    PeerCreds,
    ServiceClient,
    ServiceState,
    ToolClient,
    ToolContext,
    ToolInfo,
    ToolRegistration,
    Unavailable,
)
from cli_svckit.api.service import Service
from cli_svckit.api.types import Action
from cli_svckit.consumer import SvcClient

READER = "reader-t0ken-for-tests"
OPERATOR = "operator-t0ken-for-tests"
BASE = "http://127.0.0.1:4321"
HEADERS = {"content-type": "application/json", "accept": "application/json, text/event-stream"}
READ = ActionHints(read_only=True, destructive=False, idempotent=True, long="sync")
WRITE = ActionHints(read_only=False, destructive=True, idempotent=False, long="sync")
STATUS = "example-tool.build.status"
RESTART = "example-tool.build.restart"
LONG = "example-tool.build.long"
OBJ: dict[str, Any] = {"type": "object"}


def make_service(seen: list[ToolContext] | None = None, *, operator: bool = True) -> Service:
    box = seen if seen is not None else []
    svc = Service("example-tool", version="1.0.0", state=lambda: ServiceState(True, 7))

    @svc.action(Action.STOP, hints=ActionHints(read_only=False, destructive=True, idempotent=True, long="sync"))
    async def stop(ctx: ActionContext, args: Mapping[str, Any]) -> ActionResult:
        return ActionResult(ok=True, message="stopped")

    @svc.tool(STATUS, input_schema=OBJ, hints=READ, audience="reader", title="Build status")
    async def status(ctx: ToolContext, args: Mapping[str, Any]) -> ActionResult:
        box.append(ctx)
        if args.get("fail"):
            raise ActionError("forbidden", "not allowed")
        return ActionResult(ok=True, data={"scope": ctx.scope}, message="green")

    if operator:

        @svc.tool(RESTART, input_schema=OBJ, hints=WRITE, audience="operator")
        async def restart(ctx: ToolContext, args: Mapping[str, Any]) -> ActionResult:
            box.append(ctx)
            return ActionResult(ok=True, message="restarted")

        @svc.tool(
            LONG,
            input_schema=OBJ,
            hints=ActionHints(read_only=False, destructive=False, idempotent=False, long="handle"),
            audience="operator",
        )
        async def long(ctx: ToolContext, args: Mapping[str, Any]) -> ActionResult:
            return ActionResult(ok=True, message="long done")

    return svc


# --- raw ASGI JSON-RPC against build_app ----------------------------------------------------------------------------


@asynccontextmanager
async def served(svc: Service, *, operator_token: str | None = OPERATOR, peer: PeerCreds | None = None) -> Any:
    guarded = mh.build_app(svc, READER, operator_token=operator_token)
    inner = guarded.app
    app: Any = guarded if peer is None else mh._PeerApp(guarded, peer)
    async with inner.router.lifespan_context(inner):
        yield app


async def rpc(app: Any, token: str, method: str, params: dict[str, Any] | None = None) -> tuple[int, Any]:
    body: dict[str, Any] = {"jsonrpc": "2.0", "id": 1, "method": method}
    if params is not None:
        body["params"] = params
    async with httpx2.AsyncClient(transport=httpx2.ASGITransport(app=app), base_url=BASE) as c:
        r = await c.post("/mcp", json=body, headers={**HEADERS, "authorization": f"Bearer {token}"})
    if r.status_code != 200:
        return r.status_code, None
    if r.headers.get("content-type", "").startswith("text/event-stream"):
        data = [line[5:].strip() for line in r.text.splitlines() if line.startswith("data:")]
        return 200, json.loads(data[-1])
    return 200, r.json()


async def names(app: Any, token: str) -> set[str]:
    status, doc = await rpc(app, token, "tools/list")
    assert status == 200
    return {t["name"] for t in doc["result"]["tools"]}


async def call(app: Any, token: str, name: str, args: dict[str, Any] | None = None) -> dict[str, Any]:
    status, doc = await rpc(app, token, "tools/call", {"name": name, "arguments": args or {}})
    assert status == 200
    result: dict[str, Any] = doc["result"]
    return result


async def test_reader_token_lists_reader_tools_only() -> None:
    async with served(make_service()) as app:
        got = await names(app, READER)
    assert STATUS in got and "svc.stop" in got
    assert RESTART not in got and LONG not in got


async def test_reader_calling_operator_tool_answers_like_unknown() -> None:
    seen: list[ToolContext] = []
    async with served(make_service(seen)) as app:
        hidden = await call(app, READER, RESTART)
        unknown = await call(app, READER, "example-tool.build.nope")
    assert hidden["isError"] is True and unknown["isError"] is True
    assert hidden["content"][0]["text"] == f"Unknown tool: {RESTART}"
    assert unknown["content"][0]["text"] == "Unknown tool: example-tool.build.nope"
    assert set(hidden) == set(unknown)
    assert seen == []


async def test_operator_token_lists_and_calls_both() -> None:
    seen: list[ToolContext] = []
    async with served(make_service(seen)) as app:
        got = await names(app, OPERATOR)
        restart = await call(app, OPERATOR, RESTART)
        status = await call(app, OPERATOR, STATUS)
        reader_status = await call(app, READER, STATUS)
    assert {STATUS, RESTART, LONG, "svc.stop"} <= got
    assert restart["structuredContent"]["message"] == "restarted"
    assert status["structuredContent"]["data"] == {"scope": "operator"}
    assert reader_status["structuredContent"]["data"] == {"scope": "reader"}
    assert [c.scope for c in seen] == ["operator", "operator", "reader"]
    assert all(c.peer is None for c in seen)  # no peer marking: the transport cannot tell


@pytest.mark.parametrize("token", ["wrong", "", OPERATOR + "x", READER[:-1]])
async def test_wrong_token_is_401(token: str) -> None:
    async with served(make_service()) as app:
        status, _ = await rpc(app, token, "tools/list")
    assert status == 401


async def test_without_operator_token_the_operator_token_is_401() -> None:
    async with served(make_service(), operator_token=None) as app:
        op_status, _ = await rpc(app, OPERATOR, "tools/list")
        reader = await names(app, READER)
    assert op_status == 401
    assert RESTART not in reader


async def test_guard_marks_scope_and_runs_inside_using_scope() -> None:
    from cli_svckit._mcp.tools import current_peer, current_scope

    seen: list[tuple[Any, Any, str, PeerCreds | None]] = []
    peer = PeerCreds(uid=os.getuid(), pid=1234, gid=20)

    async def inner(scope: Any, receive: Any, send: Any) -> None:
        seen.append((scope.get(SCOPE_KEY), scope.get(PEER_KEY), current_scope(), current_peer()))
        await send({"type": "http.response.start", "status": 204, "headers": []})
        await send({"type": "http.response.body", "body": b""})

    app = mh._PeerApp(mh.GuardMiddleware(inner, READER, OPERATOR), peer)
    async with httpx2.AsyncClient(transport=httpx2.ASGITransport(app=app), base_url=BASE) as c:
        for token in (READER, OPERATOR):
            r = await c.post("/mcp", headers={"authorization": f"Bearer {token}"})
            assert r.status_code == 204
        r = await c.post("/mcp", headers={"authorization": f"Bearer {OPERATOR}", "origin": "http://evil.example.com"})
        assert r.status_code == 403
        r = await c.post("/mcp", headers={"authorization": f"Bearer {OPERATOR}", "host": "example.com"})
        assert r.status_code == 421
    assert seen == [("reader", peer, "reader", peer), ("operator", peer, "operator", peer)]


async def test_equal_tokens_never_grant_more_than_reader() -> None:
    guard = mh.GuardMiddleware(None, READER, READER)
    assert guard._admit({"authorization": f"Bearer {READER}", "host": "127.0.0.1"}) == "reader"


async def test_peer_marking_reaches_tool_context() -> None:
    seen: list[ToolContext] = []
    peer = PeerCreds(uid=os.getuid(), pid=4321, gid=None)
    async with served(make_service(seen), peer=peer) as app:
        await call(app, OPERATOR, STATUS)
        await call(app, OPERATOR, RESTART)
    assert [c.peer for c in seen] == [peer, peer]


# --- unix socket peer credentials -----------------------------------------------------------------------------------


def test_peer_creds_on_socketpair_is_this_process() -> None:
    a, b = socket.socketpair()
    try:
        peer = mh.peer_creds(a)
    finally:
        a.close()
        b.close()
    assert peer is not None
    assert peer.uid == os.getuid()
    assert peer.pid in (os.getpid(), None)
    assert peer.gid in (os.getgid(), None) or isinstance(peer.gid, int)


def test_peer_creds_is_none_for_non_unix_or_failure() -> None:
    tcp = socket.socket(socket.AF_INET, socket.SOCK_STREAM)  # never connected: no network
    try:
        assert mh.peer_creds(tcp) is None
    finally:
        tcp.close()
    assert mh.peer_creds(None) is None

    class Broken:
        family = socket.AF_UNIX

        def getsockopt(self, *args: Any) -> bytes:
            raise OSError("not supported")

    assert mh.peer_creds(Broken()) is None


def test_peer_protocol_wraps_the_app_per_unix_connection() -> None:
    class Base:
        def __init__(self) -> None:
            self.app: Any = "app"
            self.made: list[Any] = []

        def connection_made(self, transport: Any) -> None:
            self.made.append(transport)

    class Transport:
        def __init__(self, sock: Any) -> None:
            self.sock = sock

        def get_extra_info(self, name: str) -> Any:
            return self.sock if name == "socket" else None

    cls = mh.peer_protocol(Base)
    a, b = socket.socketpair()
    try:
        unix = cls()
        unix.connection_made(Transport(a))
        tcp = cls()
        tcp.connection_made(Transport(None))
    finally:
        a.close()
        b.close()
    assert isinstance(unix.app, mh._PeerApp) and unix.app.app == "app"
    assert unix.app.peer.uid == os.getuid()
    assert unix.made and tcp.made
    assert tcp.app == "app"


def test_default_peer_protocol_subclasses_uvicorn_auto() -> None:
    from uvicorn.protocols.http.auto import AutoHTTPProtocol

    assert issubclass(mh.peer_protocol(), AutoHTTPProtocol)


async def test_peer_app_marks_http_only() -> None:
    peer = PeerCreds(uid=1, pid=None, gid=None)
    scopes: list[Any] = []

    async def inner(scope: Any, receive: Any, send: Any) -> None:
        scopes.append(scope)

    app = mh._PeerApp(inner, peer)
    await app({"type": "lifespan"}, None, None)
    await app({"type": "http", "headers": []}, None, None)
    assert PEER_KEY not in scopes[0]
    assert scopes[1][PEER_KEY] is peer


# --- operator token file --------------------------------------------------------------------------------------------


def test_operator_token_created_0600_only_with_an_operator_tool(tmp_path: Path) -> None:
    state = tmp_path / "state"
    token = mh.operator_token_for(make_service(), state)
    path = state / mh.OPERATOR_TOKEN_FILE
    assert token and path.read_text(encoding="ascii").strip() == token
    assert (path.stat().st_mode & 0o777) == 0o600
    assert (state.stat().st_mode & 0o777) == 0o700
    assert mh.operator_token_for(make_service(), state) == token  # stable across restarts
    reader_token = _info.read_token(_info.ensure_token(state))
    assert reader_token != token


def test_no_operator_token_without_an_operator_tool(tmp_path: Path) -> None:
    state = tmp_path / "state"
    assert mh.operator_token_for(make_service(operator=False), state) is None
    assert mh.operator_token_for(Service("example-tool", version="1.0.0"), state) is None
    assert not (state / mh.OPERATOR_TOKEN_FILE).exists()


def test_loose_operator_token_is_refused(tmp_path: Path) -> None:
    state = tmp_path / "state"
    mh.ensure_operator_token(state)
    (state / mh.OPERATOR_TOKEN_FILE).chmod(0o644)
    with pytest.raises(_info.InsecurePath):
        mh.operator_token_for(make_service(), state)


def test_operator_token_is_not_in_mcp_info(tmp_path: Path) -> None:
    state = tmp_path / "state"
    svc = make_service()
    svc.state_dir = state
    token = mh.operator_token_for(svc, state)
    assert token is not None
    token_file = _info.ensure_token(state)
    _info.write_endpoint_record(state, url="http://127.0.0.1:4321/mcp", unix_socket=None, token_file=token_file)
    doc = json.dumps(_info.info_document(svc).to_json())
    record = (state / _info.ENDPOINT_FILE).read_text(encoding="utf-8")
    for text in (doc, record):
        assert token not in text and mh.OPERATOR_TOKEN_FILE not in text


# --- stdio shim -----------------------------------------------------------------------------------------------------


async def test_serve_local_leaves_domain_tools_out(monkeypatch: pytest.MonkeyPatch) -> None:
    from cli_svckit._mcp import server as srv

    calls: list[dict[str, Any]] = []

    class FakeServer:
        async def run_stdio_async(self) -> None:
            return None

    def fake_build_server(service: Service, **kwargs: Any) -> FakeServer:
        calls.append(kwargs)
        return FakeServer()

    monkeypatch.setattr(srv, "build_server", fake_build_server)
    assert await proxy._serve_local(make_service()) == 0
    assert calls == [{"domain_tools": False}]


# --- SvcClient.from_info ----------------------------------------------------------------------------------------------


def write_token(path: Path, value: str, mode: int = 0o600) -> Path:
    path.write_text(value + "\n", encoding="ascii")
    path.chmod(mode)
    return path


class FakeConnectors:
    """``http`` talks to the real guarded app over an in-process ASGI transport; ``stdio`` must never be used."""

    def __init__(self, svc: Service) -> None:
        self.svc = svc
        self.http_calls: list[tuple[Endpoint, str]] = []
        self.stdio_calls: list[Any] = []

    async def http(self, stack: AsyncExitStack, endpoint: Endpoint, token: str, extensions: Any) -> Any:
        from mcp.client.client import Client
        from mcp.client.streamable_http import streamable_http_client

        self.http_calls.append((endpoint, token))
        guarded = mh.build_app(self.svc, READER, operator_token=OPERATOR)
        inner = guarded.app
        await stack.enter_async_context(inner.router.lifespan_context(inner))
        http = httpx2.AsyncClient(
            transport=httpx2.ASGITransport(app=guarded), base_url=BASE, headers={"authorization": f"Bearer {token}"}
        )
        stack.push_async_callback(http.aclose)
        transport = streamable_http_client(f"{BASE}/mcp", http_client=http)
        return await stack.enter_async_context(Client(transport, extensions=list(extensions), cache=None))

    async def stdio(self, stack: AsyncExitStack, argv: Any, extensions: Any) -> Any:
        self.stdio_calls.append(argv)
        raise AssertionError("from_info must never spawn stdio")

    def connectors(self) -> Connectors:
        return Connectors(http=self.http, stdio=self.stdio)


def info_for(tmp_path: Path, *, up: bool = True, endpoint: bool = True) -> McpInfo:
    reader = write_token(tmp_path / "mcp.token", READER)
    ep = Endpoint("http://127.0.0.1:4321/mcp", None, str(reader)) if endpoint else None
    return McpInfo("2026-07-28", "svc/1", ServiceState(up, 7 if up else None), ep, ("example-tool", "mcp"))


@asynccontextmanager
async def from_info(svc: Service, info: McpInfo, **kwargs: Any) -> AsyncIterator[tuple[SvcClient, FakeConnectors]]:
    fakes = FakeConnectors(svc)
    client = SvcClient.from_info(info, connectors=fakes.connectors(), reconnect_delay=0.01, **kwargs)
    try:
        yield client, fakes
    finally:
        await client.aclose()
    assert fakes.stdio_calls == []


async def test_from_info_operator_token_lists_and_calls(tmp_path: Path) -> None:
    op_file = write_token(tmp_path / "mcp.operator.token", OPERATOR)
    async with from_info(make_service(), info_for(tmp_path), token_file=op_file) as (client, fakes):
        tools = await client.list_tools()
        result = await client.call_tool(RESTART)
        info = await client.info()
    assert {t.name for t in tools} == {STATUS, RESTART, LONG}
    assert all(isinstance(t, ToolInfo) for t in tools)
    status = next(t for t in tools if t.name == STATUS)
    assert status.audience == "reader" and status.title == "Build status" and status.hints == READ
    assert isinstance(result, ActionResult) and result.message == "restarted"
    assert client.transport == "http"
    assert [tok for _, tok in fakes.http_calls] == [OPERATOR]
    assert info.endpoint is not None and info.endpoint.token_file.endswith("mcp.token")


async def test_from_info_default_token_is_the_reader_one(tmp_path: Path) -> None:
    async with from_info(make_service(), info_for(tmp_path)) as (client, fakes):
        tools = await client.list_tools()
        with pytest.raises(NotFound):
            await client.call_tool(RESTART)
    assert {t.name for t in tools} == {STATUS}
    assert [tok for _, tok in fakes.http_calls] == [READER]


@pytest.mark.parametrize("case", ["down", "no-endpoint", "loose", "missing", "empty"])
async def test_from_info_refuses_without_spawning(tmp_path: Path, case: str) -> None:
    kwargs: dict[str, Any] = {}
    info = info_for(tmp_path, up=case != "down", endpoint=case != "no-endpoint")
    if case == "loose":
        kwargs["token_file"] = write_token(tmp_path / "op.token", OPERATOR, 0o644)
    elif case == "missing":
        kwargs["token_file"] = tmp_path / "absent.token"
    elif case == "empty":
        kwargs["token_file"] = write_token(tmp_path / "op.token", "")
    async with from_info(make_service(), info, **kwargs) as (client, fakes):
        with pytest.raises(Unavailable):
            await client.list_tools()
    assert fakes.http_calls == []
    assert client.transport == "unresolved"


async def test_from_info_unreachable_endpoint_is_unavailable(tmp_path: Path) -> None:
    async def http(*_: Any) -> Any:
        raise OSError("connection refused")

    async def stdio(*_: Any) -> Any:
        raise AssertionError("never")

    client = SvcClient.from_info(info_for(tmp_path), connectors=Connectors(http=http, stdio=stdio))
    try:
        with pytest.raises(Unavailable, match="unreachable"):
            await client.call_tool(STATUS)
    finally:
        await client.aclose()


async def test_from_info_never_runs_a_runner(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from cli_svckit.consumer import client as cc

    async def boom(argv: Any) -> str:
        raise AssertionError("from_info must not run mcp info")

    monkeypatch.setattr(cc, "_default_runner", boom)
    async with from_info(make_service(), info_for(tmp_path)) as (client, _):
        assert (await client.call_tool(STATUS)).message == "green"  # type: ignore[union-attr]


# --- call_tool / list_tools / in_process ------------------------------------------------------------------------------


async def test_call_tool_errors() -> None:
    client = SvcClient.in_process(make_service(), reconnect_delay=0.01)
    try:
        with pytest.raises(ValueError, match="use call"):
            await client.call_tool("svc.stop")
        with pytest.raises(ActionError) as err:
            await client.call_tool(STATUS, {"fail": True})
        assert err.value.code == "forbidden"
        with pytest.raises(NotFound):
            await client.call_tool("example-tool.build.nope")
    finally:
        await client.aclose()


async def test_call_tool_handle_follows_the_op() -> None:
    client = SvcClient.in_process(make_service(), reconnect_delay=0.01)
    try:
        handle = await client.call_tool(LONG)
        assert isinstance(handle, OpHandle)
        assert handle.tool == LONG and handle.action is None
        last = None
        async with asyncio.timeout(5):
            async for status in client.watch_op(handle):
                last = status
        assert last is not None and last.state.terminal
        assert (await client.op(handle)).state == last.state
    finally:
        await client.aclose()


async def test_in_process_scopes() -> None:
    seen: list[ToolContext] = []
    svc = make_service(seen)
    reader = SvcClient.in_process(svc, scope="reader", reconnect_delay=0.01)
    operator = SvcClient.in_process(svc, reconnect_delay=0.01)
    try:
        assert {t.name for t in await reader.list_tools()} == {STATUS}
        with pytest.raises(NotFound):
            await reader.call_tool(RESTART)
        assert {t.name for t in await operator.list_tools()} == {STATUS, RESTART, LONG}
        await reader.call_tool(STATUS)
        await operator.call_tool(STATUS)
        assert (await reader.call(Action.STOP)).message == "stopped"  # type: ignore[union-attr]
    finally:
        await reader.aclose()
        await operator.aclose()
    assert [c.scope for c in seen] == ["reader", "operator"]


def test_in_process_rejects_an_unknown_scope() -> None:
    with pytest.raises(ValueError):
        SvcClient.in_process(make_service(), scope="admin")  # type: ignore[arg-type]


async def test_list_tools_without_domain_tools_is_empty() -> None:
    client = SvcClient.in_process(Service("example-tool", version="1.0.0"), reconnect_delay=0.01)
    try:
        assert await client.list_tools() == ()
    finally:
        await client.aclose()


# --- protocols and exports --------------------------------------------------------------------------------------------


class Fake02Client:
    """A 0.2-style fake: ServiceClient methods only."""

    async def info(self) -> Any: ...
    async def health(self) -> Any: ...
    def watch_health(self) -> Any: ...
    async def call(self, action: Any, args: Any = None, *, on_progress: Any = None) -> Any: ...
    async def op(self, handle: Any) -> Any: ...
    def watch_op(self, handle: Any) -> Any: ...
    async def index(self, subject: str) -> Any: ...
    async def read(self, subject: str, name: str) -> Any: ...
    def live(self, source: str, *, resume: Any = None) -> Any: ...
    async def aclose(self) -> None: ...


def test_protocols() -> None:
    fake = Fake02Client()
    assert isinstance(fake, ServiceClient)
    assert not isinstance(fake, ToolClient)
    client = SvcClient.in_process(make_service())
    assert isinstance(client, ServiceClient) and isinstance(client, ToolClient)


def test_api_exports() -> None:
    import cli_svckit.api as api

    for name in ("ToolClient", "ToolContext", "ToolRegistration", "ToolInfo", "PeerCreds"):
        assert name in api.__all__ and hasattr(api, name)
    assert ToolRegistration is api.ToolRegistration
