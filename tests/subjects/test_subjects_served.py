"""A provider whose pattern carries attribute filters still serves every subject its glob matches."""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from typing import Any
from urllib.parse import quote

from mcp import Client
from mcp.server.mcpserver import MCPServer

from cli_svckit._mcp import events as events_mod
from cli_svckit._mcp import live
from cli_svckit._mcp.events import EventsRuntime
from cli_svckit._mcp.server import FeatureContext, build_server
from cli_svckit.api.service import Service
from cli_svckit.api.types import Content, FrameType, ResourceSpec, SubjectIndex, SubjectPattern
from cli_svckit.conformance.fakes import FakeClient
from cli_svckit.fanout import Provider, SubjectRouter

SUBJECT = "kanban://board/t_1:a"
LOG = ResourceSpec(name="log", title="Log", mime="text/plain")


def make_service() -> Service:
    svc = Service("example-tool", version="1.0.0", subjects=[SubjectPattern("kanban://*", {"kind": ["build"]})])
    svc.source("run", title="Run", frames=[FrameType.LOG])

    @svc.subject_index
    async def index(subject: str) -> SubjectIndex:
        return SubjectIndex(subject=subject, resources=(LOG,), sources=(svc.sources["run"].info(),))

    @svc.subject_resource(LOG)
    async def log(subject: str) -> Content:
        return Content(mime="text/plain", text=f"log of {subject}", ttl_ms=0)

    return svc


def uri(subject: str, name: str | None = None) -> str:
    base = f"example-tool://subject/{quote(subject, safe='')}"
    return base if name is None else f"{base}/{quote(name, safe='')}"


async def read_index(client: Client, subject: str) -> dict[str, Any]:
    result = await client.read_resource(uri(subject))
    return json.loads(result.contents[0].text)  # type: ignore[union-attr,no-any-return]


async def test_index_lists_resource_and_source_for_slash_colon_subject() -> None:
    async with Client(build_server(make_service())) as client:
        doc = await read_index(client, SUBJECT)
    assert doc["subject"] == SUBJECT
    assert [r["name"] for r in doc["resources"]] == ["log"]
    assert [s["id"] for s in doc["sources"]] == ["run"]


async def test_resource_reads() -> None:
    async with Client(build_server(make_service())) as client:
        result = await client.read_resource(uri(SUBJECT, "log"))
    assert result.contents[0].text == f"log of {SUBJECT}"  # type: ignore[union-attr]


async def test_literal_percent_escape_round_trips_without_double_decode() -> None:
    subject = "kanban://board/a%2Fb"
    async with Client(build_server(make_service())) as client:
        doc = await read_index(client, subject)
        text = (await client.read_resource(uri(subject, "log"))).contents[0].text  # type: ignore[union-attr]
    assert doc["subject"] == subject
    assert text == f"log of {subject}"


async def test_subject_outside_glob_gets_empty_index() -> None:
    async with Client(build_server(make_service())) as client:
        doc = await read_index(client, "repo://alice/x")
    assert doc["resources"] == [] and doc["sources"] == []


async def sources_frame(runtime: EventsRuntime, args: dict[str, Any]) -> dict[str, Any]:
    seen: list[dict[str, Any]] = []

    async def notify(method: str, params: dict[str, Any]) -> None:
        if method.endswith("/event"):
            seen.append(params["data"])

    task = asyncio.ensure_future(runtime.stream("svckit.subject.sources", args, cursor=None, notify=notify))
    for _ in range(60):
        await asyncio.sleep(0)
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)
    return seen[0]


async def test_live_sources_served_for_filtered_pattern() -> None:
    service = make_service()
    ctx = FeatureContext(mcp=MCPServer("served-test"), service=service)
    runtime = events_mod.install(ctx, EventsRuntime(ring_size=64, epoch="t1"))
    live.install(ctx)
    h = SimpleNamespace(ctx=ctx, runtime=runtime)
    frame = await sources_frame(h.runtime, {"subject": SUBJECT})
    assert frame["subject"] == SUBJECT
    assert [s["id"] for s in frame["sources"]] == ["run"]
    other = await sources_frame(h.runtime, {"subject": "repo://alice/x"})
    assert other["sources"] == []


async def test_router_still_skips_filtered_provider_without_matching_attrs() -> None:
    patterns = [SubjectPattern("kanban://*", {"kind": ["build"]})]
    router = SubjectRouter(
        {
            "plain": Provider(FakeClient(), patterns, attrs={}),
            "tagged": Provider(FakeClient(), patterns, attrs={"kind": ["build"]}),
        }
    )
    assert router.matching(SUBJECT) == ("tagged",)
