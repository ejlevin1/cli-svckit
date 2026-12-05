"""Live frames sent as CloudEvents decode to the real ``FrameType`` and payload (#8)."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from cli_svckit.api.client import ClientError
from cli_svckit.api.service import Service
from cli_svckit.api.types import Frame, FrameType, LiveEvent
from cli_svckit.consumer import SvcClient
from cli_svckit.consumer.client import _frame_from_cloudevent
from cli_svckit.live.cloudevents import to_cloudevent


@pytest.mark.parametrize("kind", list(FrameType))
def test_round_trip_every_frame_type(kind: FrameType) -> None:
    frame = Frame(kind, {"k": [1, "two"]}, 1700000000.5, "7")
    got = _frame_from_cloudevent(to_cloudevent(frame, "src"))
    assert got == frame
    assert isinstance(got.type, FrameType)


def test_unknown_kind_is_kept_as_bare_string() -> None:
    ce = to_cloudevent(Frame("custom", {"x": 1}, 1700000000.0, "3"), "src")
    assert ce["type"] == "dev.svckit.live.custom"
    got = _frame_from_cloudevent(ce)
    assert got.type == "custom" and not isinstance(got.type, FrameType)
    assert got.data == {"x": 1} and got.id == "3" and got.time == 1700000000.0


def test_bare_frame_path_unchanged() -> None:
    got = _frame_from_cloudevent({"type": "log", "data": {"records": []}, "time": 5.0, "id": "9"})
    assert got == Frame(FrameType.LOG, {"records": []}, 5.0, "9")


@pytest.mark.parametrize(
    "bad",
    [
        "nope",
        {"specversion": "1.0", "type": "other.type", "source": "s", "id": "1"},
        {"specversion": "1.0", "type": "dev.svckit.live.log", "source": 3, "id": "1"},
        {"specversion": "1.0", "type": "dev.svckit.live.log", "source": "s", "id": "1", "time": "not-a-time"},
    ],
)
def test_malformed_cloudevent_raises_client_error(bad: Any) -> None:
    with pytest.raises(ClientError):
        _frame_from_cloudevent(bad)


async def test_end_to_end_in_process_live() -> None:
    svc = Service("example-tool", version="1.0.0")
    src = svc.source("build", title="Build", frames=["log"])
    records = [{"line": "hello"}]

    async def produce() -> None:
        for _ in range(200):  # emit until the subscription is attached (no sleeps beyond event-loop yields)
            src.emit(Frame(FrameType.LOG, {"records": records}))
            await asyncio.sleep(0)

    async with SvcClient.in_process(svc, reconnect_delay=0.0) as client:
        it = client.live("build")
        task = asyncio.create_task(produce())
        try:
            ev: LiveEvent = await asyncio.wait_for(it.__anext__(), 3)
        finally:
            task.cancel()
            await it.aclose()
    assert ev.frame.type is FrameType.LOG
    assert ev.frame.data == {"records": records}
