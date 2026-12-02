"""Deliberately broken providers: each one must fail the kit with the id of the check that covers the defect."""

from __future__ import annotations

import itertools
from collections.abc import AsyncIterator, Callable
from types import SimpleNamespace
from typing import Any

import pytest

from cli_svckit._mcp import server as server_mod
from cli_svckit.api.service import Service
from cli_svckit.conformance import Options, Report, acheck_service
from cli_svckit.conformance.reference import build_reference


def tamper(monkeypatch: pytest.MonkeyPatch, change: Callable[[Any], None]) -> None:
    """Make every server built from now on go through ``change(server)`` (undone by monkeypatch)."""
    real = server_mod.build_server

    def build(service: Service) -> Any:
        server = real(service)
        change(server)
        return server

    monkeypatch.setattr(server_mod, "build_server", build)


async def run(only: str, **kw: Any) -> Report:
    return await acheck_service(build_reference(up=True), options=Options(only=(only,), **kw))


async def test_missing_annotation_fails_tools_annotations(monkeypatch: pytest.MonkeyPatch) -> None:
    def change(server: Any) -> None:
        server._tool_manager._tools["svc.stop"].annotations = None

    tamper(monkeypatch, change)
    report = await run("tools.annotations")
    assert report.failed_ids() == ["tools.annotations"]
    assert "svc.stop" in report.failed[0].detail


async def test_wrong_health_mime_fails_resources_health(monkeypatch: pytest.MonkeyPatch) -> None:
    def change(server: Any) -> None:
        server._resource_manager._resources["svc://health"].mime_type = "text/plain"

    tamper(monkeypatch, change)
    report = await run("resources.health")
    assert report.failed_ids() == ["resources.health"]
    assert "text/plain" in report.failed[0].detail


async def test_endpoint_data_on_the_wire_fails_no_endpoint_extension(monkeypatch: pytest.MonkeyPatch) -> None:
    real = Service.profile_settings

    def leaky(self: Service) -> Any:
        return {**real(self), "endpoint": {"url": "http://127.0.0.1:1/mcp"}}

    monkeypatch.setattr(Service, "profile_settings", leaky)
    report = await run("discover.no-endpoint-extension")
    assert report.failed_ids() == ["discover.no-endpoint-extension"]


async def test_experimental_capability_fails_no_experimental(monkeypatch: pytest.MonkeyPatch) -> None:
    def change(server: Any) -> None:
        real = server._lowlevel_server.get_capabilities

        def caps(*a: Any, **k: Any) -> Any:
            out = real(*a, **k)
            out.experimental = {"endpoint": {}}
            return out

        server._lowlevel_server.get_capabilities = caps

    tamper(monkeypatch, change)
    report = await run("discover.no-experimental")
    assert report.failed_ids() == ["discover.no-experimental"]


async def test_duplicate_frames_on_resume_fail_events_resume(monkeypatch: pytest.MonkeyPatch) -> None:
    from cli_svckit._mcp.events import McpEventsClient

    real = McpEventsClient.stream
    fresh = itertools.count(1000)

    async def doubling(self: Any, *a: Any, **k: Any) -> AsyncIterator[Any]:
        async for occ in real(self, *a, **k):
            yield occ
            if k.get("cursor") is not None:  # a resumed stream: replay every frame once more under a new event id
                yield type(occ)(f"dup-{next(fresh)}", occ.name, occ.timestamp, occ.data, occ.cursor, occ.truncated)

    monkeypatch.setattr(McpEventsClient, "stream", doubling)
    report = await run("events.resume")
    assert report.failed_ids() == ["events.resume"]
    assert "duplicat" in report.failed[0].detail


async def test_slow_unknown_subject_fails_subjects_unknown_fast(monkeypatch: pytest.MonkeyPatch) -> None:
    from cli_svckit.conformance import _core

    ticks = itertools.count()
    # every stopwatch reading is 0.5 s after the previous one: a provider that took half a second to say "unknown"
    monkeypatch.setattr(_core, "time", SimpleNamespace(perf_counter=lambda: next(ticks) * 0.5))
    report = await run("subjects.unknown-fast")
    assert report.failed_ids() == ["subjects.unknown-fast"]
    assert "100 ms" in report.failed[0].detail


async def test_cors_header_fails_endpoint_no_cors(monkeypatch: pytest.MonkeyPatch) -> None:
    from cli_svckit._mcp import http as http_mod

    real = http_mod.build_app

    def build(service: Service, token: str) -> Any:
        inner = real(service, token)

        async def app(scope: Any, receive: Any, send: Any) -> None:
            async def send_cors(message: dict[str, Any]) -> None:
                if message["type"] == "http.response.start":
                    message["headers"] = [*message["headers"], (b"access-control-allow-origin", b"*")]
                await send(message)

            await inner(scope, receive, send_cors)

        return app

    monkeypatch.setattr(http_mod, "build_app", build)
    report = await run("endpoint.")
    assert report.failed_ids() == ["endpoint.no-cors"]
    assert "access-control-allow-origin" in report.failed[0].detail


async def test_open_endpoint_fails_token_checks(monkeypatch: pytest.MonkeyPatch) -> None:
    from cli_svckit._mcp import http as http_mod

    def build(service: Service, token: str) -> Any:
        async def app(scope: Any, receive: Any, send: Any) -> None:
            await send({"type": "http.response.start", "status": 200, "headers": []})
            await send({"type": "http.response.body", "body": b"{}"})

        return app

    monkeypatch.setattr(http_mod, "build_app", build)
    report = await run("endpoint.")
    assert set(report.failed_ids()) == {
        "endpoint.wrong-token-401",
        "endpoint.missing-token-401",
        "endpoint.bad-origin-403",
    }


async def test_non_matching_subject_reaching_the_provider_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    from cli_svckit._mcp import resources as res_mod

    async def index_everything(service: Service, subject: str) -> Any:
        return await service.subject_index_handler(subject)  # type: ignore[misc]

    monkeypatch.setattr(res_mod, "_index", index_everything)
    report = await run("subjects.")
    assert "subjects.no-provider-reads" in report.failed_ids() or "subjects.unknown-fast" in report.failed_ids()
