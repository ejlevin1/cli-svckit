"""Check plumbing: the target of a run, options, the ``Fail``/``Skip`` signals and the runner loop."""

from __future__ import annotations

import json
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Sequence
from contextlib import AsyncExitStack, asynccontextmanager
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any
from urllib.parse import quote

from cli_svckit.api.types import Content, Frame, SubjectIndex
from cli_svckit.conformance.report import SKIPPED, CheckResult

if TYPE_CHECKING:
    from cli_svckit.api.service import Service
    from cli_svckit.consumer import SvcClient

PROFILE_EXT = "io.github.ejlevin1.svckit/profile"
EVENTS_EXT = "io.modelcontextprotocol/events"


def wanted(options: Options, check_id: str) -> bool:
    """True when ``options.only`` is empty or ``check_id`` starts with one of its prefixes."""
    return not options.only or any(check_id.startswith(p) for p in options.only)


class Fail(AssertionError):
    """A check failed; the message is the detail."""


class Skip(Exception):
    """A check cannot run against this target; the message says why."""


def expect(cond: object, message: str) -> None:
    """Raise :class:`Fail` unless ``cond`` is truthy."""
    if not cond:
        raise Fail(message)


@dataclass(frozen=True)
class Options:
    """Tunables of a run (defaults are the profile's bounds)."""

    timeout_s: float = 5.0
    unknown_subject_s: float = 0.1
    control_p95_s: float = 0.2
    flood_rate: int = 200
    flood_s: float = 1.0
    ring_overflow: int = 300
    allow_actions: bool = False
    """Let ``check_command`` call mutating actions (start/stop/restart) on the real tool. Off by default: those
    would stop a live service or start a down one. In-process runs act on a throwaway service and ignore this."""
    only: tuple[str, ...] = ()
    """Run only checks whose id starts with one of these prefixes (all when empty)."""


@dataclass
class Target:
    """What the checks talk to: a typed client, plus (in-process only) the service and a way to emit frames."""

    client: SvcClient
    transport: str
    options: Options = field(default_factory=Options)
    service: Service | None = None
    argv: Sequence[str] | None = None
    reads: dict[str, int] = field(default_factory=dict)
    cache: dict[str, Any] = field(default_factory=dict)

    @property
    def may_mutate(self) -> bool:
        """True when start/stop/restart are safe to call: an in-process service, or ``allow_actions``."""
        return self.service is not None or self.options.allow_actions

    async def raw(self) -> Any:
        """The SDK client of the control connection (the kit is the one place that reads wire details)."""
        return await self.client._session.control()

    async def extensions(self) -> dict[str, Any]:
        caps = (await self.raw()).server_capabilities
        return dict(getattr(caps, "extensions", None) or {})

    async def sample_subject(self) -> str:
        exts = await self.extensions()
        for pat in exts.get(PROFILE_EXT, {}).get("subjects", []):
            glob = str(pat.get("glob", ""))
            if glob:
                return glob.replace("*", "x").replace("?", "x")
        raise Skip("the provider declares no subject pattern")

    async def index(self, subject: str) -> SubjectIndex:
        """Index of ``subject`` (percent-encoded into the URI by the kit itself)."""
        uri = f"{await self.client._session.server_name()}://subject/{quote(subject, safe='')}"
        result = await self.client._session.read_resource(uri)
        return SubjectIndex.from_json(json.loads(result.contents[0].text))

    async def read(self, subject: str, name: str) -> Content:
        """Read resource ``name`` of ``subject`` (NotFound when unknown)."""
        uri = f"{await self.client._session.server_name()}://subject/{quote(subject, safe='')}/{quote(name, safe='')}"
        result = await self.client._session.read_resource(uri)
        item = result.contents[0]
        ttl = getattr(result, "ttl_ms", None)
        mime = str(getattr(item, "mime_type", "") or "")
        text = getattr(item, "text", None)
        if text is not None:
            return Content(mime, text=str(text), ttl_ms=ttl)
        return Content(mime, data=b"", ttl_ms=ttl)

    async def source_id(self) -> str:
        index = await self.index(await self.sample_subject())
        if not index.sources:
            raise Skip("no live source in the subject index")
        return index.sources[0].id

    @asynccontextmanager
    async def scoped(self, scope: str) -> AsyncIterator[SvcClient]:
        """A fresh in-process client whose requests run as ``scope`` (``reader``/``operator``).

        Skips when the target has no in-process service (the scope of a real endpoint comes from its token)."""
        if self.service is None:
            raise Skip("needs an in-process provider to open a session under a scope")
        from cli_svckit.consumer import SvcClient

        if scope not in ("reader", "operator"):
            raise ValueError(f"unknown scope {scope!r}")
        client = SvcClient.in_process(self.service, scope="reader" if scope == "reader" else "operator")
        try:
            yield client
        finally:
            await client.aclose()

    @asynccontextmanager
    async def shim(self) -> AsyncIterator[SvcClient]:
        """A fresh in-process client of the stdio shim's server (``domain_tools=False``); Skip without a service."""
        if self.service is None:
            raise Skip("needs an in-process provider to build the shim server")
        from cli_svckit._mcp.client import Session, memory_open
        from cli_svckit._mcp.server import build_server
        from cli_svckit.api.types import McpInfo
        from cli_svckit.consumer import SvcClient

        server = build_server(self.service, domain_tools=False)

        async def opener(stack: AsyncExitStack, extensions: Sequence[Any]) -> Any:
            return await memory_open(stack, extensions, server=server)

        info = McpInfo("2026-07-28", "svc/1", self.service.service_state(), None, self.service.stdio)
        client = SvcClient(Session(opener), in_process_info=info)
        try:
            yield client
        finally:
            await client.aclose()

    def emit(self, frame: Frame, source: str) -> None:
        """Emit ``frame`` on ``source`` (in-process only)."""
        if self.service is None:
            raise Skip("needs an in-process provider to emit frames")
        self.service.sources[source].emit(frame)


CheckFn = Callable[[Target], Awaitable["str | None"]]
CheckList = Sequence[tuple[str, CheckFn]]


async def run_checks(checks: CheckList, target: Target, *, prefix: str = "") -> list[CheckResult]:
    """Run every check; a raised :class:`Fail`/exception fails it, :class:`Skip` skips it. Never raises."""
    out: list[CheckResult] = []
    for cid, fn in checks:
        if not wanted(target.options, cid):
            continue
        try:
            detail = await fn(target)
            out.append(CheckResult(prefix + cid, True, detail or ""))
        except Skip as exc:
            out.append(CheckResult(prefix + cid, True, SKIPPED + str(exc)))
        except Fail as exc:
            out.append(CheckResult(prefix + cid, False, str(exc)))
        except Exception as exc:
            out.append(CheckResult(prefix + cid, False, f"{type(exc).__name__}: {exc}"))
    return out


class Stopwatch:
    """``perf_counter`` span."""

    def __init__(self) -> None:
        self.start = time.perf_counter()

    def elapsed(self) -> float:
        return time.perf_counter() - self.start
