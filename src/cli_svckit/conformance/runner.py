"""``check_service`` (in-process, fast) and ``check_command`` (a real process over stdio and, when offered, HTTP)."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Sequence
from dataclasses import replace
from typing import TYPE_CHECKING, Any

from cli_svckit.api.service import Service
from cli_svckit.api.types import McpInfo, ServiceState
from cli_svckit.conformance import contract, security
from cli_svckit.conformance._core import Fail, Options, Target, expect, run_checks, wanted
from cli_svckit.conformance.events import EVENTS_CHECKS
from cli_svckit.conformance.provider import PROVIDER_CHECKS, _validate
from cli_svckit.conformance.report import CheckResult, Report

if TYPE_CHECKING:
    from cli_svckit.consumer import SvcClient

_TOKEN = "kit-token-0123456789"  # synthetic: only used against an in-process app built by the kit


# --- mcp info -------------------------------------------------------------------------------------------------------


async def _info_checks(doc: Any, options: Options) -> list[CheckResult]:
    async def schema(_: Target) -> str:
        _validate("mcp-info.v1", doc)
        return "validates"

    async def shape(_: Target) -> str:
        info = McpInfo.from_json(doc)
        expect(
            info.profile == "svc/1" and info.protocol == "2026-07-28",
            f"profile/protocol {info.profile}/{info.protocol}",
        )
        expect(
            len(info.stdio) >= 3 and list(info.stdio[-2:]) == ["svc", "mcp"],
            f"stdio command {list(info.stdio)} must end with svc mcp",
        )
        expect(info.service.up or info.endpoint is None, "an endpoint is listed while the service is down")
        return "up" if info.service.up else "down"

    t = Target(None, "info", options)  # type: ignore[arg-type]
    return await run_checks([("mcp-info.schema", schema), ("mcp-info.shape", shape)], t)


# --- in-process -----------------------------------------------------------------------------------------------------


def _count_reads(service: Service, counts: dict[str, int]) -> Any:
    """Wrap the provider's subject handlers with counters; returns a restore function."""
    saved_index = service.subject_index_handler
    saved_res = dict(service.subject_resources)
    if saved_index is not None:
        index_fn = saved_index

        async def index(subject: str) -> Any:
            counts["index"] = counts.get("index", 0) + 1
            return await index_fn(subject)

        service.subject_index_handler = index
    for name, (spec, fn) in saved_res.items():

        def wrap(fn: Any = fn, name: str = name) -> Any:
            async def read(subject: str) -> Any:
                counts[name] = counts.get(name, 0) + 1
                return await fn(subject)

            return read

        service.subject_resources[name] = (spec, wrap())

    def restore() -> None:
        service.subject_index_handler = saved_index
        service.subject_resources.clear()
        service.subject_resources.update(saved_res)

    return restore


async def acheck_service(service: Service, *, options: Options | None = None) -> Report:
    """Check ``service`` in-process (SDK in-memory transport). Pass a throwaway fixture: the kit runs its actions
    and ends its live sources."""
    from cli_svckit._mcp.http import build_app
    from cli_svckit._mcp.info import info_document
    from cli_svckit.consumer import SvcClient

    opts = options or Options()
    counts: dict[str, int] = {}
    restore = _count_reads(service, counts)
    results: list[CheckResult] = []
    try:
        client = SvcClient.in_process(service)
        target = Target(client, "memory", opts, service=service, reads=counts)
        try:
            results += await run_checks(PROVIDER_CHECKS, target)
            results += await _info_checks(info_document(service).to_json(), opts)
            probe = security.asgi_probe(build_app(service, _TOKEN))
            results += await security.run_security(probe, _TOKEN, target, valid_request=False)
            results += await contract.contract_in_process(target)
            results += await run_checks(EVENTS_CHECKS, target)
        finally:
            await client.aclose()
        results = await _with_down_pass(service, opts, results)
    finally:
        restore()
    return Report(tuple(results), f"in-process {service.tool}")


async def _with_down_pass(service: Service, opts: Options, results: list[CheckResult]) -> list[CheckResult]:
    """Replace a skipped ``service-down`` result by one measured against the same provider reporting 'down'."""
    from cli_svckit.conformance.provider import service_down
    from cli_svckit.consumer import SvcClient

    index = next((i for i, r in enumerate(results) if r.id == "service-down"), None)
    if index is None or not results[index].skipped:
        return results
    saved = service._state
    service._state = lambda: ServiceState(up=False, pid=None)
    client = SvcClient.in_process(service)
    try:
        (down,) = await run_checks([("service-down", service_down)], Target(client, "memory", opts, service=service))
    finally:
        await client.aclose()
        service._state = saved
    return [*results[:index], down, *results[index + 1 :]]


def check_service(service: Service, *, options: Options | None = None) -> Report:
    """Synchronous :func:`acheck_service` (do not call it from a running event loop)."""
    return asyncio.run(acheck_service(service, options=options))


# --- real process ---------------------------------------------------------------------------------------------------


PROXY_CHECKS = frozenset(
    {
        "tools.schemas",
        "tools.annotations",
        "resources.health",
        "resources.doctor-leases",
        "ops.progress",
        "plain-client",
    }
)
"""What a plain stdio client must get from `svc mcp` while the service runs (it proxies to the endpoint)."""


async def _proxy_sees_service(t: Target) -> str:
    health = await t.client.health()
    expect(health.service.up, "stdio shows the service down while `mcp info` reports it up (not proxied)")
    return "health reports the running service"


def tool_prefix(argv: Sequence[str]) -> list[str]:
    """``[tool, "svc", "mcp"]`` -> ``[tool]`` (a command without the trailing ``svc mcp`` is returned as is)."""
    args = list(argv)
    return args[:-2] if args[-2:] == ["svc", "mcp"] else args


async def _run(argv: Sequence[str], timeout: float) -> tuple[int, str]:
    proc = await asyncio.create_subprocess_exec(
        *argv, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL, stdin=asyncio.subprocess.DEVNULL
    )
    try:
        out, _ = await asyncio.wait_for(proc.communicate(), timeout)
    except BaseException:
        proc.kill()
        await proc.wait()
        raise
    return proc.returncode or 0, out.decode("utf-8", "replace")


async def acheck_command(argv: Sequence[str], *, options: Options | None = None) -> Report:
    """Check the real command ``argv`` (``<tool> svc mcp`` or ``<tool>``): ``mcp info``, stdio, HTTP when offered.

    By default only non-mutating calls are made against the real tool (doctor, ``install`` with ``dry_run``). Checks
    that need ``svc.start``/``svc.stop``/``svc.restart`` are skipped unless ``Options.allow_actions`` is set: with it
    a live service is stopped mid-run and a down one is started, so use it on a throwaway instance only.
    """
    from cli_svckit._mcp.client import DEFAULT_CONNECTORS, Connectors
    from cli_svckit.consumer import SvcClient

    opts = options or Options(timeout_s=30)
    prefix = tool_prefix(argv)
    results: list[CheckResult] = []
    try:
        code, out = await _run([*prefix, "mcp", "info", "--json"], 60)
    except (OSError, TimeoutError) as exc:
        results.append(CheckResult("mcp-info.schema", False, f"`mcp info` did not run: {type(exc).__name__}: {exc}"))
        return Report(tuple(results), " ".join(prefix))
    try:
        doc = json.loads(out)
        info = McpInfo.from_json(doc)
    except ValueError as exc:
        results.append(CheckResult("mcp-info.schema", False, f"exit {code}: not a valid document ({exc})"))
        return Report(tuple(results), " ".join(prefix))
    results += await _info_checks(doc, opts)

    async def stdio_runner(_: Sequence[str]) -> str:
        return json.dumps({**doc, "endpoint": None, "stdio": [*prefix, "svc", "mcp"]})

    async def no_http(*_: Any) -> Any:
        raise Fail("HTTP was not requested for this pass")

    stdio_client = SvcClient.from_command(
        prefix, runner=stdio_runner, connectors=Connectors(no_http, DEFAULT_CONNECTORS.stdio)
    )
    try:
        t = Target(stdio_client, "stdio", opts, argv=prefix)
        if info.service.up:  # `svc mcp` proxies to the running service: a plain stdio client's view
            results += await run_checks([c for c in PROVIDER_CHECKS if c[0] in PROXY_CHECKS], t, prefix="stdio:")
            results += await run_checks([("proxy.sees-live-service", _proxy_sees_service)], t, prefix="stdio:")
        else:
            results += await run_checks([*PROVIDER_CHECKS, *EVENTS_CHECKS], t, prefix="stdio:")
    finally:
        await stdio_client.aclose()

    if info.endpoint is not None and info.service.up:
        results += await _http_pass(prefix, info, opts)
    else:
        results.append(
            CheckResult("http:endpoint", True, "skipped: mcp info reports no endpoint (service not running)")
        )
    if wanted(opts, "contract-1.0.assert-conforms"):
        results.append(await contract.contract_command(prefix))
    return Report(tuple(results), " ".join(prefix))


async def _http_pass(prefix: list[str], info: McpInfo, opts: Options) -> list[CheckResult]:
    from cli_svckit.consumer import SvcClient

    assert info.endpoint is not None
    client: SvcClient = SvcClient.from_command(prefix)
    out: list[CheckResult] = []
    try:
        await client.info()
        await client.health()
        if client.transport != "http":
            return [CheckResult("http:connect", False, f"used {client.transport}: {client.fallback_reason}")]
        out.append(CheckResult("http:connect", True, "connected over HTTP"))
        t = Target(client, "http", opts, argv=prefix)
        out += await run_checks([*PROVIDER_CHECKS, *EVENTS_CHECKS], t, prefix="http:")
        with open(info.endpoint.token_file, encoding="utf-8") as fh:
            token = fh.read().strip()
        probe = security.http_probe(info.endpoint, token)
        out += [replace(r, id="http:" + r.id) for r in await security.run_security(probe, token, t, valid_request=True)]
    except Exception as exc:
        out.append(CheckResult("http:connect", False, f"{type(exc).__name__}: {exc}"))
    finally:
        await client.aclose()
    return out


def check_command(argv: Sequence[str], *, options: Options | None = None) -> Report:
    """Synchronous :func:`acheck_command`."""
    return asyncio.run(acheck_command(argv, options=options))
