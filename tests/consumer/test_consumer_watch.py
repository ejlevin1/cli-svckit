"""SvcClient.watch_subject: index on start, resource and sources signals, no payload."""

from __future__ import annotations

import asyncio

from cli_svckit import live
from cli_svckit.api.service import Service
from cli_svckit.api.types import Content, ResourceSpec, SubjectIndex, SubjectPattern
from cli_svckit.consumer import SubjectUpdate, SvcClient

SPEC = ResourceSpec("card", "Card", "application/json")
SUBJECT = "repo://alice/x"


def make() -> Service:
    svc = Service("example-tool", version="1.0.0", subjects=[SubjectPattern("repo://alice/*")])

    @svc.subject_index
    async def index(subject: str) -> SubjectIndex:
        return SubjectIndex(subject=subject, resources=(SPEC,))

    @svc.subject_resource(SPEC)
    async def card(subject: str) -> Content:
        return Content("application/json", text="{}")

    return svc


async def settle() -> None:
    for _ in range(200):
        await asyncio.sleep(0)


async def next_update(gen: object) -> SubjectUpdate:
    return await asyncio.wait_for(gen.__anext__(), 5)  # type: ignore[attr-defined]


async def test_index_on_start_then_resource_update() -> None:
    svc = make()
    async with SvcClient.in_process(svc) as client:
        gen = client.watch_subject(SUBJECT)
        first = await next_update(gen)
        assert (first.kind, first.name, first.rev) == ("index", None, 1)
        await settle()
        svc.notify_updated(SUBJECT, "card")
        upd = await next_update(gen)
        while upd.kind == "sources":  # a spare signal for the initial source list is allowed
            upd = await next_update(gen)
        assert upd.rev >= 2
        assert (upd.kind, upd.name) == ("resource", "card")
        await gen.aclose()  # type: ignore[attr-defined]


async def test_sources_signal_after_source_added() -> None:
    svc = make()
    async with SvcClient.in_process(svc) as client:
        gen = client.watch_subject(SUBJECT)
        assert (await next_update(gen)).kind == "index"
        await settle()
        svc.source("build", title="Build", frames=[live.status])
        kinds = set()
        while "sources" not in kinds:  # bounded by next_update's timeout
            kinds.add((await next_update(gen)).kind)
        await gen.aclose()  # type: ignore[attr-defined]


async def test_reconnect_yields_index_again() -> None:
    svc = make()
    async with SvcClient.in_process(svc) as client:
        gen = client.watch_subject(SUBJECT)
        assert (await next_update(gen)).kind == "index"
        await settle()
        client._subs._resync()  # what a re-opened stream does: every watcher re-reads
        seen = set()
        while "index" not in seen:
            seen.add((await next_update(gen)).kind)
        await gen.aclose()  # type: ignore[attr-defined]
