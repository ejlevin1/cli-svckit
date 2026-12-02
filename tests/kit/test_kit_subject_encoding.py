"""The ``subjects.encoded`` check: filtered patterns, double decoding, no wildcard."""

from __future__ import annotations

import urllib.parse
from typing import Any

import pytest

from cli_svckit._mcp import resources as resources_mod
from cli_svckit.api.service import Service
from cli_svckit.api.types import Content, ResourceSpec, SubjectIndex, SubjectPattern
from cli_svckit.conformance import Options, acheck_service
from cli_svckit.consumer import SvcClient

SPEC = ResourceSpec("card", "Card", "application/json")


def make(glob: str, attrs: dict[str, Any] | None = None) -> Service:
    svc = Service("example-tool", version="0.0.1", subjects=[SubjectPattern(glob, attrs or {})])

    @svc.subject_index
    async def index(subject: str) -> SubjectIndex:
        return SubjectIndex(subject=subject, resources=(SPEC,))

    @svc.subject_resource(SPEC)
    async def card(subject: str) -> Content:
        return Content("application/json", text="{}")

    return svc


async def test_filtered_provider_passes_subject_checks() -> None:
    svc = make("kanban://*", {"kind": ["build"]})
    report = await acheck_service(svc, options=Options(only=("subjects.encoded", "subjects.patterns")))
    assert report.failed_ids() == []
    assert [r.id for r in report.results if not r.skipped] == ["subjects.patterns", "subjects.encoded"]
    async with SvcClient.in_process(svc) as client:
        found = await client.index("kanban://board/t_1:a")
    assert found.resources


async def test_double_decoding_server_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    real = resources_mod._index

    async def twice(service: Service, subject: str) -> SubjectIndex:
        return await real(service, urllib.parse.unquote(subject))

    monkeypatch.setattr(resources_mod, "_index", twice)
    report = await acheck_service(make("repo://alice/*"), options=Options(only=("subjects.encoded",)))
    assert report.failed_ids() == ["subjects.encoded"]
    assert "decodes twice" in report.failed[0].detail


async def test_no_wildcard_skips() -> None:
    report = await acheck_service(make("repo://alice/one"), options=Options(only=("subjects.encoded",)))
    assert report.failed_ids() == []
    assert [r.id for r in report.results if r.skipped] == ["subjects.encoded"]


async def test_check_ids_unique() -> None:
    report = await acheck_service(make("repo://alice/*"), options=Options(only=("subjects.",)))
    ids = [r.id for r in report.results]
    assert len(ids) == len(set(ids))
