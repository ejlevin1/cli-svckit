"""Subjects and names are percent-encoded by the client (in-process, no processes or sockets)."""

from __future__ import annotations

import pytest

from cli_svckit.api.client import NotFound
from cli_svckit.api.service import Service
from cli_svckit.api.types import Content, ResourceSpec, SubjectIndex, SubjectPattern
from cli_svckit.consumer import SvcClient

SUBJECTS = ["repo://alice/proj:main/src", "repo://alice/a%2Fb"]


def _spec(name: str) -> ResourceSpec:
    return ResourceSpec(
        name=name,
        title=name,
        mime="text/plain",
        order=1,
        icon="file",
        sensitivity="low",
        audience=("user",),
        priority=0.5,
    )


def make_service(stdio: list[str] | None = None) -> Service:
    svc = Service("example-tool", version="1.0.0", subjects=[SubjectPattern("repo://alice/*")], stdio=stdio)
    specs = (_spec("log"), _spec("diff"))

    @svc.subject_index
    async def index(subject: str) -> SubjectIndex:
        return SubjectIndex(subject=subject, resources=specs)

    for spec in specs:

        @svc.subject_resource(spec)
        async def read(subject: str, _n: str = spec.name) -> Content:
            return Content(mime="text/plain", text=f"{_n}|{subject}")

    return svc


@pytest.mark.parametrize("subject", SUBJECTS)
async def test_index_and_read_round_trip(subject: str) -> None:
    async with SvcClient.in_process(make_service()) as client:
        idx = await client.index(subject)
        assert idx.subject == subject
        names = [r.name for r in idx.resources]
        assert names == ["log", "diff"]
        for name in names:
            assert (await client.read(subject, name)).text == f"{name}|{subject}"


async def test_unknown_name_raises_not_found() -> None:
    async with SvcClient.in_process(make_service()) as client:
        with pytest.raises(NotFound):
            await client.read(SUBJECTS[0], "nope")


async def test_watch_resource_first_content() -> None:
    async with SvcClient.in_process(make_service()) as client:
        gen = client.watch_resource(SUBJECTS[0], "log")
        try:
            first = await anext(gen)
        finally:
            await gen.aclose()
        assert first.text == f"log|{SUBJECTS[0]}"


async def test_in_process_info_uses_service_stdio() -> None:
    argv = ["/opt/example/bin/example-tool", "svc", "mcp"]
    async with SvcClient.in_process(make_service(stdio=argv)) as client:
        assert list((await client.info()).stdio) == argv
