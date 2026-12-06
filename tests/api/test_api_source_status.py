"""SourceInfo.status and the library-side source-list notifications."""

from __future__ import annotations

import pytest

from cli_svckit import Frame, FrameType, Service, SourceInfo, SubjectIndex, SubjectPattern
from cli_svckit.api.types import SourceStatus


class _Sink:
    def __init__(self) -> None:
        self.calls: list[tuple[str, str | None]] = []

    def record(self, subject: str, name: str | None) -> None:
        self.calls.append((subject, name))


def _service(**kw: object) -> Service:
    return Service("example-tool", version="1.0", subjects=[SubjectPattern("job/build-1")], **kw)  # type: ignore[arg-type]


def test_info_has_no_status_before_a_status_frame() -> None:
    src = _service().source("s", title="T", frames=[FrameType.STATUS])
    assert src.info().status is None
    assert "status" not in src.info().to_json()


def test_info_status_follows_newest_status_frame() -> None:
    src = _service().source("s", title="T", frames=[FrameType.STATUS])
    src.emit(Frame(FrameType.STATUS, {"state": "waiting"}, time=1.0))
    src.emit(Frame(FrameType.LOG, "x"))
    assert src.info().status == SourceStatus("waiting", None, 1.0)
    src.emit(Frame(FrameType.STATUS, {"state": "running", "message": "go"}, time=2.0))
    info = src.info()
    assert info.status == SourceStatus("running", "go", 2.0)
    assert SourceInfo.from_json(info.to_json()) == info


def test_status_is_redacted_like_frames() -> None:
    svc = _service()
    svc.redactor = lambda f: Frame(f.type, {"state": f.data["state"], "message": "***"}, f.time, f.id)  # type: ignore[attr-defined]
    src = svc.source("s", title="T", frames=[FrameType.STATUS])
    src.emit(Frame(FrameType.STATUS, {"state": "up", "message": "secret"}, time=1.0))
    assert src.info().status == SourceStatus("up", "***", 1.0)
    svc.redactor = lambda f: None  # type: ignore[attr-defined]
    assert src.info().status is None


def test_from_json_accepts_03_shape() -> None:
    info = SourceInfo.from_json({"id": "a", "title": "", "frames": ["status"], "active": True})
    assert info.status is None
    idx = SubjectIndex.from_json(
        {"subject": "s", "resources": [], "sources": [{"id": "a", "frames": [], "active": True}]}
    )
    assert idx.sources[0].status is None


def test_add_end_remove_notify_subject_index() -> None:
    svc = _service()
    sink = _Sink()
    svc._add_update_sink(sink.record)
    src = svc.source("s", title="T", frames=[FrameType.STATUS])
    assert sink.calls == [("job/build-1", None)]
    src.end()
    src.end()  # idempotent
    assert sink.calls == [("job/build-1", None)] * 2
    assert svc.remove_source("s") is src
    assert sink.calls == [("job/build-1", None)] * 3
    assert svc.remove_source("s") is None


def test_explicit_subjects_and_no_listener_noop() -> None:
    svc = _service()
    svc.source("quiet", title="T", frames=[])  # no sink: no-op, no error
    sink = _Sink()
    svc._add_update_sink(sink.record)
    svc.source("s", title="T", frames=[], subjects=["a/1", "b/2"])
    assert sink.calls == [("a/1", None), ("b/2", None)]


def test_wildcard_service_notifies_on_source_add_end_remove() -> None:
    svc = Service("example-tool", version="1.0", subjects=[SubjectPattern("repo://alice/*")])
    sink = _Sink()
    svc._add_update_sink(sink.record)
    src = svc.source("s", title="T", frames=[FrameType.STATUS])
    assert sink.calls == [("repo://alice/*", None)]
    src.end()
    svc.remove_source("s")
    assert len(sink.calls) == 3


def test_remove_source_notifies_explicit_subjects() -> None:
    svc = _service()
    sink = _Sink()
    svc._add_update_sink(sink.record)
    svc.source("s", title="T", frames=[FrameType.STATUS], subjects=["job/x"])
    svc.remove_source("s")
    assert [c[0] for c in sink.calls] == ["job/x"] * 3


def test_status_from_json_rejects_empty_state() -> None:
    with pytest.raises(ValueError):
        SourceStatus.from_json({"state": ""})
