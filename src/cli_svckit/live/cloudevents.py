"""CloudEvents 1.0 envelope for frames: type ``dev.svckit.live.<frame>``."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from cli_svckit.api.types import Frame, FrameType

TYPE_PREFIX = "dev.svckit.live."


def _rfc3339(t: float) -> str:
    return datetime.fromtimestamp(t, tz=UTC).isoformat().replace("+00:00", "Z")


def _epoch(s: str) -> float:
    return datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp()


def to_cloudevent(frame: Frame, source: str, traceparent: str | None = None) -> dict[str, Any]:
    """Wrap ``frame`` of live source ``source`` as a CloudEvents 1.0 structured-mode JSON object."""
    kind = frame.type.value if isinstance(frame.type, FrameType) else frame.type
    doc: dict[str, Any] = {
        "specversion": "1.0",
        "id": frame.id if frame.id is not None else "0",
        "source": source,
        "type": TYPE_PREFIX + kind,
        "datacontenttype": "application/json",
        "data": frame.data,
    }
    if frame.time is not None:
        doc["time"] = _rfc3339(frame.time)
    if traceparent:
        doc["traceparent"] = traceparent
    return doc


def from_cloudevent(doc: Any) -> tuple[str, Frame]:
    """Return ``(source, frame)`` from a CloudEvent made by :func:`to_cloudevent`; raise ValueError otherwise."""
    if not isinstance(doc, dict) or doc.get("specversion") != "1.0":
        raise ValueError("not a CloudEvents 1.0 object")
    typ, source, ident = doc.get("type"), doc.get("source"), doc.get("id")
    if not isinstance(typ, str) or not typ.startswith(TYPE_PREFIX) or len(typ) == len(TYPE_PREFIX):
        raise ValueError(f"type must start with {TYPE_PREFIX!r}")
    if not isinstance(source, str) or not isinstance(ident, str):
        raise ValueError("source and id must be strings")
    kind = typ[len(TYPE_PREFIX) :]
    when = doc.get("time")
    frame = Frame(
        type=FrameType(kind) if kind in FrameType._value2member_map_ else kind,
        data=doc.get("data"),
        time=_epoch(when) if isinstance(when, str) else None,
        id=ident,
    )
    return source, frame
