"""The guarded ASGI app driven in-process (httpx2 ASGI transport): no socket is opened."""

from __future__ import annotations

import contextlib
import functools
import inspect
from collections.abc import AsyncIterator, Awaitable, Callable
from typing import Any

import httpx2
import pytest
from mcp import Client
from mcp.client.streamable_http import streamable_http_client

from cli_svckit._mcp import http as mh
from cli_svckit.api.service import Service
from cli_svckit.api.types import ServiceState

TOKEN = "t0ken-for-tests"
BASE = "http://127.0.0.1:4321"
BODY = {"jsonrpc": "2.0", "id": 1, "method": "ping"}
HEADERS = {"content-type": "application/json", "accept": "application/json, text/event-stream"}


def make_service() -> Service:
    return Service("example-tool", version="1.0.0", state=lambda: ServiceState(True, 7))


@contextlib.asynccontextmanager
async def served() -> AsyncIterator[Any]:
    guarded = mh.build_app(make_service(), TOKEN)
    inner = guarded.app
    async with inner.router.lifespan_context(inner):
        yield guarded


def with_app(fn: Callable[..., Awaitable[None]]) -> Callable[..., Awaitable[None]]:
    """Run the test with a guarded app whose lifespan runs in the test's own task (first parameter ``app``)."""

    @functools.wraps(fn)
    async def wrapper(*args: Any, **kwargs: Any) -> None:
        async with served() as app:
            await fn(app, *args, **kwargs)

    params = list(inspect.signature(fn).parameters.values())[1:]
    wrapper.__signature__ = inspect.Signature(params)  # type: ignore[attr-defined]
    return wrapper


def http(app: Any, **headers: str) -> httpx2.AsyncClient:
    return httpx2.AsyncClient(transport=httpx2.ASGITransport(app=app), base_url=BASE, headers=headers)


async def post(app: Any, **headers: str) -> httpx2.Response:
    async with http(app) as c:
        return await c.post("/mcp", json=BODY, headers={**HEADERS, **headers})


def no_cors(resp: httpx2.Response) -> None:
    assert not [k for k in resp.headers if k.lower().startswith("access-control-")]


@with_app
async def test_missing_token_401(app: Any) -> None:
    r = await post(app)
    assert r.status_code == 401
    no_cors(r)


@pytest.mark.parametrize("auth", ["Bearer wrong", "Basic " + TOKEN, TOKEN, "Bearer "])
@with_app
async def test_wrong_token_401(app: Any, auth: str) -> None:
    r = await post(app, authorization=auth)
    assert r.status_code == 401
    no_cors(r)


@with_app
async def test_bad_origin_403(app: Any) -> None:
    for origin in ("http://evil.example.com", "https://127.0.0.1", "http://127.0.0.1.example.com", "null"):
        r = await post(app, authorization=f"Bearer {TOKEN}", origin=origin)
        assert r.status_code == 403, origin
        no_cors(r)


@with_app
async def test_bad_host_421(app: Any) -> None:
    r = await post(app, authorization=f"Bearer {TOKEN}", host="rebind.example.com")
    assert r.status_code == 421


@pytest.mark.parametrize("origin", [None, "http://127.0.0.1", "http://localhost", "http://localhost:5173"])
@with_app
async def test_good_request_200(app: Any, origin: str | None) -> None:
    extra = {} if origin is None else {"origin": origin}
    r = await post(app, authorization=f"Bearer {TOKEN}", **extra)
    assert r.status_code == 200, r.text
    no_cors(r)


@with_app
async def test_options_preflight_has_no_cors(app: Any) -> None:
    async with http(app, authorization=f"Bearer {TOKEN}") as c:
        r = await c.options("/mcp", headers={"origin": "http://127.0.0.1", "access-control-request-method": "POST"})
    no_cors(r)


@with_app
async def test_real_client_over_asgi(app: Any) -> None:
    client = http(app, authorization=f"Bearer {TOKEN}")
    async with client, Client(streamable_http_client(f"{BASE}/mcp", http_client=client)) as mcp:
        ext = (mcp.server_capabilities.extensions or {})["io.github.ejlevin1.svckit/profile"]
        assert ext["profile"] == "svc/1"


@with_app
async def test_websocket_is_closed(app: Any) -> None:
    sent: list[dict[str, Any]] = []

    async def send(msg: dict[str, Any]) -> None:
        sent.append(msg)

    async def receive() -> dict[str, Any]:
        return {"type": "websocket.connect"}

    await app({"type": "websocket", "headers": [], "path": "/mcp"}, receive, send)
    assert sent == [{"type": "websocket.close", "code": 1008}]


async def test_serve_endpoint_needs_state_dir() -> None:
    with pytest.raises(ValueError, match="state_dir"):
        await mh.serve_endpoint(make_service())
