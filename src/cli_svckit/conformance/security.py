"""Endpoint security checks (Streamable HTTP): token, Origin, CORS, and the client's refusal of loose token files."""

from __future__ import annotations

import json
import os
import tempfile
from collections.abc import Awaitable, Callable, Mapping
from types import SimpleNamespace
from typing import Any

from cli_svckit.api.types import Endpoint
from cli_svckit.conformance._core import Fail, Skip, Target, expect, run_checks, wanted
from cli_svckit.conformance.report import CheckResult

Probe = Callable[[str, Mapping[str, str]], Awaitable[tuple[int, dict[str, str]]]]
"""``async (method, headers) -> (status, lower-cased response headers)``: one request to the MCP path."""

LOOSE_ID = "endpoint.loose-token-file-refused"
EVIL_ORIGIN = "http://origin.example.com"


def asgi_probe(app: Any, *, host: str = "127.0.0.1:8000", path: str = "/mcp") -> Probe:
    """A :data:`Probe` that calls an ASGI app directly (no socket)."""

    async def probe(method: str, headers: Mapping[str, str]) -> tuple[int, dict[str, str]]:
        sent: list[dict[str, Any]] = []
        body = {"type": "http.request", "body": b"{}", "more_body": False}
        pending = [body]

        async def receive() -> dict[str, Any]:
            return pending.pop(0) if pending else {"type": "http.disconnect"}

        async def send(message: dict[str, Any]) -> None:
            sent.append(message)

        hdrs = {"host": host, "content-type": "application/json", **{k.lower(): v for k, v in headers.items()}}
        scope = {
            "type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1", "method": method, "scheme": "http",
            "path": path, "raw_path": path.encode(), "query_string": b"", "root_path": "",
            "headers": [(k.encode("latin-1"), v.encode("latin-1")) for k, v in hdrs.items()],
            "client": ("127.0.0.1", 50000), "server": ("127.0.0.1", 8000),
        }  # fmt: skip
        await app(scope, receive, send)
        start = next(m for m in sent if m["type"] == "http.response.start")
        return int(start["status"]), {k.decode("latin-1").lower(): v.decode("latin-1") for k, v in start["headers"]}

    return probe


def http_probe(endpoint: Endpoint, token: str, *, path: str = "/mcp") -> Probe:
    """A :data:`Probe` against a real endpoint (loopback URL or unix socket)."""

    async def probe(method: str, headers: Mapping[str, str]) -> tuple[int, dict[str, str]]:
        import httpx2

        if endpoint.unix_socket is not None:
            client = httpx2.AsyncClient(transport=httpx2.AsyncHTTPTransport(uds=endpoint.unix_socket), timeout=10)
            url = "http://localhost" + path
        else:
            client = httpx2.AsyncClient(timeout=10)
            assert endpoint.url is not None
            url = endpoint.url
        async with client:
            resp = await client.request(method, url, headers=dict(headers), content=b"{}")
            return resp.status_code, {k.lower(): v for k, v in resp.headers.items()}

    return probe


def security_checks(
    probe: Probe, token: str, *, valid_request: bool
) -> list[tuple[str, Callable[[Target], Awaitable[str | None]]]]:
    """The endpoint checks as ``(id, fn)`` pairs bound to ``probe`` (``token`` is the right bearer token)."""
    seen: list[dict[str, str]] = []
    post = {"content-type": "application/json", "accept": "application/json, text/event-stream"}

    async def ask(headers: Mapping[str, str], method: str = "POST") -> int:
        status, resp = await probe(method, {**post, **headers})
        seen.append(resp)
        return status

    async def wrong_token(_: Target) -> str:
        status = await ask({"authorization": "Bearer not-the-token"})
        expect(status == 401, f"wrong token: HTTP {status}, expected 401")
        return "401"

    async def missing_token(_: Target) -> str:
        status = await ask({})
        expect(status == 401, f"missing token: HTTP {status}, expected 401")
        return "401"

    async def bad_origin(_: Target) -> str:
        status = await ask({"authorization": f"Bearer {token}", "origin": EVIL_ORIGIN})
        expect(status == 403, f"bad Origin: HTTP {status}, expected 403")
        return "403"

    async def no_cors(_: Target) -> str:
        await ask(
            {"authorization": f"Bearer {token}", "origin": EVIL_ORIGIN, "access-control-request-method": "POST"},
            "OPTIONS",
        )
        await ask({"authorization": "Bearer not-the-token", "origin": EVIL_ORIGIN})
        if valid_request:
            await ask({"authorization": f"Bearer {token}"})
        cors = sorted({k for resp in seen for k in resp if k.startswith("access-control-")})
        expect(not cors, f"CORS headers sent: {cors}")
        return f"{len(seen)} responses without CORS headers"

    return [
        ("endpoint.wrong-token-401", wrong_token),
        ("endpoint.missing-token-401", missing_token),
        ("endpoint.bad-origin-403", bad_origin),
        ("endpoint.no-cors", no_cors),
    ]


async def looser_token_refused() -> CheckResult:
    """The client must not use a token file looser than 0600: it falls back to stdio and says why."""
    from cli_svckit._mcp.client import Connectors
    from cli_svckit.consumer import SvcClient

    cid = LOOSE_ID
    if not hasattr(os, "getuid"):
        return CheckResult(cid, True, "skipped: POSIX permissions only")
    with tempfile.TemporaryDirectory(prefix="svckit-kit-") as tmp:
        token = os.path.join(tmp, "token")
        with open(token, "w", encoding="utf-8") as fh:
            fh.write("synthetic-token\n")
        os.chmod(token, 0o644)
        doc = {
            "schema": "svckit.mcp-info/1", "protocol": "2026-07-28", "profile": "svc/1",
            "service": {"up": True, "pid": 1},
            "endpoint": {"transport": "streamable-http", "url": "http://127.0.0.1:9/mcp", "unixSocket": None,
                         "tokenFile": token},
            "stdio": ["example-tool", "svc", "mcp"],
        }  # fmt: skip

        async def runner(argv: Any) -> str:
            return json.dumps(doc)

        async def http(*_: Any) -> Any:
            raise Fail("the client connected with a token file looser than 0600")

        async def stdio(stack: Any, argv: Any, exts: Any) -> Any:
            return SimpleNamespace(server_info=None)

        client = SvcClient.from_command(["example-tool"], runner=runner, connectors=Connectors(http=http, stdio=stdio))
        try:
            await client.info()
        except Fail as exc:
            return CheckResult(cid, False, str(exc))
        finally:
            await client.aclose()
        reason = client.fallback_reason or ""
        if client.transport != "stdio" or "0600" not in reason:
            return CheckResult(cid, False, f"transport {client.transport!r}, reason {reason!r}")
        return CheckResult(cid, True, "falls back to stdio: " + reason.split(";")[0][:60])


async def run_security(probe: Probe, token: str, target: Target, *, valid_request: bool) -> list[CheckResult]:
    """Run the endpoint checks plus the loose-token-file check."""
    results = await run_checks(security_checks(probe, token, valid_request=valid_request), target)
    if wanted(target.options, LOOSE_ID):
        results.append(await looser_token_refused())
    return results


__all__ = ["Probe", "Skip", "asgi_probe", "http_probe", "looser_token_refused", "run_security", "security_checks"]
