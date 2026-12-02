"""Frame builders/validators, CloudEvents round trip, size cap, redaction."""

from __future__ import annotations

import json

import pytest

from cli_svckit import live
from cli_svckit.api.types import Frame, FrameType


def test_every_builder_validates() -> None:
    frames = [
        live.status("running", "warming up"),
        live.progress(3, 10, "step"),
        live.progress(3),
        live.event("restarted", {"pid": 4243}),
        live.gap(12, "buffer full"),
        live.log([live.log_record("hello", severity="warn", attributes={"n": 1, "ok": True, "x": 1.5, "s": "a"})]),
        live.tests([live.ctrf_test("t1", "passed", 12), live.ctrf_test("t2", "failed", 3, message="boom")]),
        live.message("user", "hi"),
        live.message("assistant", None, parts=[{"type": "tool_call", "id": "1", "name": "f", "arguments": {}}]),
    ]
    for f in frames:
        assert live.validate(f) == []
        json.dumps(f.to_json())  # JSON-clean


@pytest.mark.parametrize(
    "frame",
    [
        Frame(FrameType.STATUS, {}),
        Frame(FrameType.STATUS, "x"),
        Frame(FrameType.PROGRESS, {"done": -1}),
        Frame(FrameType.PROGRESS, {"done": 1, "total": "many"}),
        Frame(FrameType.EVENT, {"data": 1}),
        Frame(FrameType.GAP, {"dropped": 1.5}),
        Frame(FrameType.LOG, {"records": [{"severityNumber": 99, "body": "x"}]}),
        Frame(FrameType.LOG, {"records": [{"body": "x", "traceId": "nothex"}]}),
        Frame(FrameType.TEST, {"tests": [{"name": "t", "status": "weird", "duration": 1}]}),
        Frame(FrameType.TEST, {"tests": [{"name": "t", "status": "passed"}]}),
        Frame(FrameType.MESSAGE, {"role": "robot", "parts": []}),
        Frame(FrameType.MESSAGE, {"role": "user", "parts": [{"type": "text"}]}),
        Frame(FrameType.STATUS, {"state": "up"}, time=-1.0),
        Frame(FrameType.STATUS, {"state": "up"}, id=""),
    ],
)
def test_invalid_frames_are_reported(frame: Frame) -> None:
    assert live.validate(frame)
    with pytest.raises(live.FrameError):
        live.check(frame)


def test_builder_rejects_invalid_input() -> None:
    with pytest.raises(live.FrameError):
        live.status("")
    with pytest.raises(live.FrameError):
        live.log_record("x", severity="LOUD")


def test_unknown_types_pass_through() -> None:
    raw = Frame("com.example.custom", {"anything": [1, 2]}, id="1", time=5.0)
    assert live.validate(raw) == []
    assert live.enforce_size(raw) is raw
    source, back = live.from_cloudevent(live.to_cloudevent(raw, "build"))
    assert (source, back.type, back.data) == ("build", "com.example.custom", {"anything": [1, 2]})


@pytest.mark.parametrize(
    "frame",
    [live.status("up", id="1", time=1795000000.25), live.log([live.log_record("a")], id="2", time=1795000001.5)],
)
def test_cloudevent_round_trip(frame: Frame) -> None:
    tp = "00-0af7651916cd43dd8448eb211c80319c-b7ad6b7169203331-01"
    doc = live.to_cloudevent(frame, "build", traceparent=tp)
    assert doc["specversion"] == "1.0"
    assert doc["type"] == f"dev.svckit.live.{frame.type}"
    assert doc["source"] == "build" and doc["id"] == frame.id
    assert doc["datacontenttype"] == "application/json" and doc["traceparent"] == tp
    assert doc["time"].endswith("Z")
    source, back = live.from_cloudevent(json.loads(json.dumps(doc)))
    assert source == "build"
    assert back.type == frame.type and back.data == frame.data and back.id == frame.id
    assert back.time == pytest.approx(frame.time)
    assert "traceparent" not in live.to_cloudevent(frame, "build")


@pytest.mark.parametrize(
    "doc",
    [None, {}, {"specversion": "0.3"}, {"specversion": "1.0", "type": "other.x", "source": "s", "id": "1"}],
)
def test_from_cloudevent_rejects_foreign_documents(doc: object) -> None:
    with pytest.raises(ValueError):
        live.from_cloudevent(doc)


def test_oversize_frame_is_truncated_with_note() -> None:
    big = live.event("blob", "x" * (live.MAX_FRAME_BYTES + 10), id="9", time=1.0)
    out = live.enforce_size(big)
    assert live.encoded_size(out) <= live.MAX_FRAME_BYTES
    assert out.data["truncated"] is True and "exceeded" in out.data["note"]
    assert (out.id, out.time, out.type) == ("9", 1.0, FrameType.EVENT)


def test_oversize_batches_lose_trailing_entries() -> None:
    records = [live.log_record("y" * 1000) for _ in range(200)]
    out = live.enforce_size(live.log(records, id="1", time=1.0))
    assert live.encoded_size(out) <= live.MAX_FRAME_BYTES
    assert 0 < len(out.data["records"]) < 200 and out.data["truncated"] is True
    assert live.validate(out) == []


def test_small_frame_untouched() -> None:
    f = live.status("up")
    assert live.enforce_size(f) is f


def test_redaction_hook() -> None:
    f = live.event("login", {"token": "secret"})

    def scrub(frame: Frame) -> Frame | None:
        if isinstance(frame.data, dict) and frame.data.get("name") == "drop":
            return None
        return Frame(frame.type, {"name": "login", "data": {"token": "***"}}, time=frame.time, id=frame.id)

    assert live.redact(f, None) is f
    out = live.redact(f, scrub)
    assert out is not None and out.data["data"]["token"] == "***"
    assert live.redact(live.event("drop"), scrub) is None

    def broken(frame: Frame) -> Frame | None:
        raise RuntimeError("boom")

    assert live.redact(f, broken) is None  # fail closed


def test_ctrf_report_and_log_lines() -> None:
    frames = [
        live.tests([live.ctrf_test("a", "failed", 1), live.ctrf_test("b", "passed", 2)], time=10.0),
        live.tests([live.ctrf_test("a", "passed", 1)], time=11.0),
        live.log([live.log_record("one"), live.log_record("two", severity="ERROR")]),
        live.status("up"),
    ]
    report = live.ctrf_report(frames, tool="example-tool")
    assert report["reportFormat"] == "CTRF" and report["specVersion"] == live.CTRF_SPEC_VERSION == "0.3.0"
    summary = report["results"]["summary"]
    assert (summary["tests"], summary["passed"], summary["failed"]) == (2, 2, 0)
    assert (summary["start"], summary["stop"]) == (10000, 11000)
    assert live.log_lines(frames) == ["INFO one", "ERROR two"]
    assert live.log_lines(frames, limit=1) == ["ERROR two"]
