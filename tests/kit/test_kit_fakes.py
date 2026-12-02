"""The consumer-side fakes: call counters, fault injection and the relay expectation."""

from __future__ import annotations

from collections import Counter

import pytest

from cli_svckit import live
from cli_svckit.api.client import NotFound, ServiceClient, Unavailable
from cli_svckit.api.types import (
    Action,
    ActionError,
    ActionResult,
    Frame,
    HealthStatus,
    LiveEvent,
    OpHandle,
    ResumeToken,
)
from cli_svckit.conformance import Options, acheck_service
from cli_svckit.conformance.fakes import FakeClient, Faults, assert_relayed, build_fake_service
from cli_svckit.consumer import SvcClient


def test_fake_client_implements_the_protocol() -> None:
    assert isinstance(FakeClient(), ServiceClient)


async def test_counters_and_scripted_answers() -> None:
    fake = FakeClient()
    seen: list[float] = []
    result = await fake.call(Action.START, on_progress=lambda d, t, m: seen.append(d))
    assert isinstance(result, ActionResult) and seen == [1]
    handle = await fake.call(Action.STOP)
    assert isinstance(handle, OpHandle) and (await fake.op(handle)).state.terminal
    assert (await fake.index("repo://alice/x")).resources and not (await fake.index("repo://bob/y")).resources
    with pytest.raises(NotFound):
        await fake.read("repo://alice/x", "nope")
    assert fake.calls["call:start"] == 1 and fake.calls["call:stop"] == 1 and fake.calls["index"] == 2


async def test_watch_health_follows_set_up() -> None:
    fake = FakeClient()
    watcher = fake.watch_health()
    assert (await anext(watcher)).status is HealthStatus.OK
    fake.set_up(False)
    down = await anext(watcher)
    assert down.status is HealthStatus.FAIL and down.checks
    await fake.aclose()
    await watcher.aclose()


async def test_error_and_closed_faults() -> None:
    fake = FakeClient(faults=Faults(error=ActionError("timeout", "try later", retry_after_s=2)))
    with pytest.raises(ActionError):
        await fake.call(Action.START)
    assert fake.calls["call:start"] == 1
    await fake.aclose()
    with pytest.raises(Unavailable):
        await FakeClient.health(fake)


async def test_slow_fault_delays(monkeypatch: pytest.MonkeyPatch) -> None:
    slept: list[float] = []

    async def fake_sleep(delay: float) -> None:
        slept.append(delay)

    monkeypatch.setattr("cli_svckit.conformance.fakes.asyncio.sleep", fake_sleep)
    await FakeClient(faults=Faults(delay_s=2.5)).health()
    assert slept == [2.5]


async def test_stream_drop_and_resume() -> None:
    fake = FakeClient()
    fake.frames = [live.event("e", i) for i in range(5)]
    fake.faults = Faults(drop_stream_after=2)
    got: list[LiveEvent] = []
    with pytest.raises(Unavailable):
        async for ev in fake.live("build"):
            got.append(ev)
    assert len(got) == 2
    fake.faults = Faults()
    rest = [ev async for ev in fake.live("build", resume=got[-1].resume)]
    assert [e.frame.data["data"] for e in got + rest if isinstance(e.frame.data, dict)] == [0, 1, 2, 3, 4]  # type: ignore[index]


def test_assert_relayed() -> None:
    sent = [Frame("event", None, id=str(i)) for i in range(3)]

    def events(ids: list[str]) -> list[LiveEvent]:
        return [LiveEvent("s", Frame("event", None, id=i), ResumeToken(i)) for i in ids]

    assert_relayed(sent, events(["0", "1", "2"]))
    with pytest.raises(AssertionError, match="duplicate"):
        assert_relayed(sent, events(["0", "1", "1", "2"]))
    with pytest.raises(AssertionError, match="expected"):
        assert_relayed(sent, events(["0", "2"]))
    assert_relayed(
        sent,
        [*events(["0"]), LiveEvent("s", Frame("gap", None, id="g"), ResumeToken("g")), *events(["2"])],
        allow_gap=True,
    )
    with pytest.raises(AssertionError, match="order"):
        assert_relayed(
            sent,
            [*events(["2"]), LiveEvent("s", Frame("gap", None, id="g"), ResumeToken("g")), *events(["0"])],
            allow_gap=True,
        )


async def test_fake_service_counts_and_passes_the_kit() -> None:
    counters: Counter[str] = Counter()
    service = build_fake_service(counters=counters)
    report = await acheck_service(service, options=Options(only=("tools.", "resources.health", "resources.index-read")))
    assert report.ok, report.render()
    assert counters["health"] >= 1 and counters["index"] >= 1


async def test_fake_service_error_fault_reaches_the_client() -> None:
    service = build_fake_service(Faults(error=ActionError("timeout", "try later", retry_after_s=2)))
    async with SvcClient.in_process(service) as client:
        with pytest.raises(ActionError) as exc:
            await client.call(Action.START)
        assert exc.value.code == "timeout" and exc.value.retry_after_s == 2
