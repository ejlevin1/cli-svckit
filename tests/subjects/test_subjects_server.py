"""In-memory MCP tests of the subject templates (no processes, no sockets)."""

from __future__ import annotations

import json
import time
from typing import Any
from urllib.parse import quote

import pytest
from mcp import Client
from mcp.server.mcpserver import MCPServer
from mcp.server.subscriptions import ResourcesListChanged
from mcp.shared.exceptions import MCPError

from cli_svckit._mcp import resources
from cli_svckit._mcp.server import FeatureContext, build_server
from cli_svckit.api.service import Service
from cli_svckit.api.types import Content, FrameType, ResourceSpec, SubjectIndex, SubjectPattern

SUBJECT = "repo://alice/project"
LOG = ResourceSpec(
    name="log",
    title="Log",
    mime="text/plain",
    order=1,
    icon="file",
    sensitivity="low",
    audience=("user",),
    priority=0.5,
)


def make_service(fail_on_index: bool = False) -> Service:
    svc = Service("example-tool", version="1.0.0", subjects=[SubjectPattern("repo://alice/*")])
    svc.source("run", title="Run", frames=[FrameType.LOG])

    @svc.subject_index
    async def index(subject: str) -> SubjectIndex:
        if fail_on_index:
            raise AssertionError("handler must not be called")
        return SubjectIndex(subject=subject, resources=(LOG,), sources=(svc.sources["run"].info(),))

    @svc.subject_resource(LOG)
    async def log(subject: str) -> Content:
        return Content(mime="text/plain", text=f"log of {subject}", ttl_ms=5000)

    return svc


def uri(subject: str, name: str | None = None) -> str:
    base = f"example-tool://subject/{quote(subject, safe='')}"
    return base if name is None else f"{base}/{name}"


async def test_templates_listed_and_settings() -> None:
    async with Client(build_server(make_service())) as client:
        templates = (await client.list_resource_templates()).resource_templates
        assert {t.uri_template for t in templates} >= {
            "example-tool://subject/{subject}",
            "example-tool://subject/{subject}/{name}",
        }
        ext = client.server_capabilities.extensions["io.github.ejlevin1.svckit/profile"]  # type: ignore[index]
        assert ext["subjects"][0]["glob"] == "repo://alice/*"


async def test_index_read_has_ttl_meta_and_sources() -> None:
    async with Client(build_server(make_service())) as client:
        result = await client.read_resource(uri(SUBJECT))
        assert result.ttl_ms > 0
        doc = json.loads(result.contents[0].text)  # type: ignore[union-attr]
        assert result.contents[0].mime_type == "application/json"
        assert doc["subject"] == SUBJECT
        res = doc["resources"][0]
        assert res["name"] == "log" and res["uri"] == uri(SUBJECT, "log")
        assert res["_meta"] == {
            "io.github.ejlevin1.svckit/order": 1,
            "io.github.ejlevin1.svckit/icon": "file",
            "io.github.ejlevin1.svckit/sensitivity": "low",
        }
        assert res["annotations"] == {"audience": ["user"], "priority": 0.5}
        assert doc["sources"][0]["id"] == "run"
        assert SubjectIndex.from_json(doc).resources[0].name == "log"


async def test_resource_read_matches_index_and_ttl() -> None:
    async with Client(build_server(make_service())) as client:
        doc = json.loads((await client.read_resource(uri(SUBJECT))).contents[0].text)  # type: ignore[union-attr]
        result = await client.read_resource(doc["resources"][0]["uri"])
        assert result.ttl_ms == 5000
        assert result.contents[0].text == f"log of {SUBJECT}"  # type: ignore[union-attr]
        assert result.contents[0].mime_type == "text/plain"


async def test_unknown_subject_is_fast_and_never_calls_handler() -> None:
    async with Client(build_server(make_service(fail_on_index=True))) as client:
        start = time.monotonic()
        result = await client.read_resource(uri("repo://bob/other"))
        assert time.monotonic() - start < 0.1
        doc = json.loads(result.contents[0].text)  # type: ignore[union-attr]
        assert doc["resources"] == [] and doc["sources"] == []


async def test_wrong_name_and_unserved_subject_are_invalid_params() -> None:
    async with Client(build_server(make_service())) as client:
        for target in (uri(SUBJECT, "nope"), uri("repo://bob/x", "log")):
            with pytest.raises(MCPError) as err:
                await client.read_resource(target)
            assert err.value.error.code == -32602


async def test_list_changed_when_index_changes(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(resources, "INDEX_TTL_MS", 0)  # the client honours ttlMs: do not serve from its cache
    svc = make_service()
    state = {"specs": (LOG,)}

    async def dynamic(subject: str) -> SubjectIndex:
        return SubjectIndex(subject=subject, resources=state["specs"])

    svc.subject_index_handler = dynamic
    mcp = MCPServer("example-tool")
    ctx = FeatureContext(mcp=mcp, service=svc)
    events: list[Any] = []
    ctx._bus.subscribe(events.append)
    resources.install(ctx)
    async with Client(mcp) as client:
        await client.read_resource(uri(SUBJECT))
        await client.read_resource(uri(SUBJECT))
        assert not any(isinstance(e, ResourcesListChanged) for e in events)
        state["specs"] = (LOG, ResourceSpec(name="report", title="Report", mime="text/markdown"))
        await client.read_resource(uri(SUBJECT))
        assert sum(isinstance(e, ResourcesListChanged) for e in events) == 1
        ctx.notify_updated(uri(SUBJECT))
        assert sum(isinstance(e, ResourcesListChanged) for e in events) == 2


async def test_percent_encoded_subject_index_matches_read() -> None:
    subject = "repo://alice/a%20b"
    async with Client(build_server(make_service())) as client:
        doc = json.loads((await client.read_resource(uri(subject))).contents[0].text)  # type: ignore[union-attr]
        assert [r["name"] for r in doc["resources"]] == ["log"]
        result = await client.read_resource(doc["resources"][0]["uri"])
        assert result.contents[0].text == f"log of {subject}"  # type: ignore[union-attr]


def test_wrap_read_hook_exists() -> None:
    handlers = build_server(make_service())._lowlevel_server._request_handlers
    assert hasattr(handlers["resources/read"], "handler")
