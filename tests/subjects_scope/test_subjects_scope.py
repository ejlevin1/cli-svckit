"""Handler-scoped sources (index + sources event) and ``Service.notify_updated`` -> ``SvcClient.watch_resource``."""

from __future__ import annotations

import asyncio
import contextlib
import json
import threading
from typing import Any
from urllib.parse import quote

from mcp import Client
from mcp.server.mcpserver import MCPServer

from cli_svckit._mcp import events as events_mod
from cli_svckit._mcp import live
from cli_svckit._mcp.events import EventsRuntime
from cli_svckit._mcp.server import FeatureContext, build_server
from cli_svckit.api.service import Service
from cli_svckit.api.types import Content, ResourceSpec, SourceInfo, SubjectIndex, SubjectPattern
from cli_svckit.consumer import SvcClient

SUBJECT = "repo://alice/project"
DOC = ResourceSpec(name="doc", title="Doc", mime="text/plain")


def make_service(visible: tuple[str, ...] | None) -> Service:
    """Sources a, b, c; with ``visible`` a handler lists only those (plus an id the service does not have)."""
    svc = Service("example-tool", version="1.0.0", subjects=[SubjectPattern("repo://alice/*")])
    for sid in ("a", "b", "c"):
        svc.source(sid, title=sid.upper(), frames=["status"])
    if visible is not None:

        @svc.subject_index
        async def index(subject: str) -> SubjectIndex:
            infos = tuple(svc.sources[s].info() for s in visible)
            return SubjectIndex(subject=subject, resources=(DOC,), sources=(*infos, SourceInfo("zzz", "Z", (), True)))

    return svc


def uri(subject: str, name: str | None = None) -> str:
    base = f"example-tool://subject/{quote(subject, safe='')}"
    return base if name is None else f"{base}/{name}"


async def index_ids(svc: Service) -> list[str]:
    async with Client(build_server(svc)) as client:
        doc = json.loads((await client.read_resource(uri(SUBJECT))).contents[0].text)  # type: ignore[union-attr]
    return [s["id"] for s in doc["sources"]]


async def event_ids(svc: Service) -> list[str]:
    ctx = FeatureContext(mcp=MCPServer("t"), service=svc)
    rt = events_mod.install(ctx, EventsRuntime(ring_size=64, epoch="t1"))
    live.install(ctx)
    got: list[dict[str, Any]] = []

    async def notify(method: str, params: dict[str, Any]) -> None:
        if method.endswith("/event"):
            got.append(params["data"])

    task = asyncio.ensure_future(rt.stream(live.SOURCES_EVENT, {"subject": SUBJECT}, cursor=None, notify=notify))
    for _ in range(60):
        await asyncio.sleep(0)
    task.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await task
    return [s["id"] for s in got[0]["sources"]]


async def test_handler_scopes_index_and_event_and_drops_unknown() -> None:
    assert await index_ids(make_service(("b", "c"))) == ["b", "c"]
    assert await event_ids(make_service(("b", "c"))) == ["b", "c"]


async def test_no_handler_lists_all_sources() -> None:
    assert await index_ids(make_service(None)) == ["a", "b", "c"]
    assert await event_ids(make_service(None)) == ["a", "b", "c"]


async def test_notify_updated_reaches_watcher_from_another_thread() -> None:
    svc = make_service(None)
    state = {"n": 0}

    @svc.subject_resource(DOC)
    async def doc(subject: str) -> Content:
        return Content(mime="text/plain", text=f"v{state['n']}", ttl_ms=0)

    async with SvcClient.in_process(svc) as client:
        gen = client.watch_resource(SUBJECT, "doc")
        first = await asyncio.wait_for(gen.__anext__(), 5)
        assert first.text == "v0"
        state["n"] = 1
        worker = threading.Thread(target=svc.notify_updated, args=(SUBJECT, "doc"))
        worker.start()
        worker.join()
        second = await asyncio.wait_for(gen.__anext__(), 5)
        assert second.text == "v1"
        await gen.aclose()


async def test_notify_updated_without_server_is_noop() -> None:
    svc = make_service(None)
    svc.notify_updated(SUBJECT)
    svc.notify_updated(SUBJECT, "doc")
    build_server(svc)  # built but nobody listens yet
    svc.notify_updated(SUBJECT, "doc")
    t = threading.Thread(target=svc.notify_updated, args=(SUBJECT,))
    t.start()
    t.join()


async def test_overlapping_refreshes_are_serialized_and_never_publish_stale() -> None:
    svc = Service("example-tool", version="1.0.0", subjects=[SubjectPattern("repo://alice/*")])
    for sid in ("a", "b"):
        svc.source(sid, title=sid.upper(), frames=["status"])
    gates = [asyncio.Event(), asyncio.Event()]
    calls = 0

    @svc.subject_index
    async def index(subject: str) -> SubjectIndex:
        nonlocal calls
        n = calls
        calls += 1
        if n < len(gates):
            await gates[n].wait()
        return SubjectIndex(subject=subject, resources=(DOC,), sources=(svc.sources["a" if n == 0 else "b"].info(),))

    ctx = FeatureContext(mcp=MCPServer("t"), service=svc)
    published: list[list[str]] = []

    class Bus:
        def publish(self, _event: str, doc: dict[str, Any], key: str) -> None:
            published.append([s["id"] for s in doc["sources"]])

    state = live._Live(
        ctx, Bus(), rate=1.0, clock=lambda: 0.0, wall=lambda: 0.0, sleep=asyncio.sleep, redactor=None
    )
    state.source_keys["k"] = {"subject": SUBJECT}
    state.refresh()
    await asyncio.sleep(0)
    state.refresh()  # coalesced: must not start a second concurrent handler call
    await asyncio.sleep(0)
    assert calls == 1
    gates[0].set()
    await asyncio.sleep(0.01)
    gates[1].set()
    await asyncio.sleep(0.01)
    assert published[-1] == ["b"]
    assert published == [["a"], ["b"]]
