"""Summaries of what a source emitted: CTRF report (``test`` frames) and a plain-text log tail."""

from __future__ import annotations

from collections.abc import Iterable
from typing import Any

from cli_svckit.api.types import Frame, FrameType

from .frames import CTRF_SPEC_VERSION, CTRF_STATUSES


def _kind(frame: Frame) -> str:
    return frame.type.value if isinstance(frame.type, FrameType) else frame.type


def ctrf_report(frames: Iterable[Frame], *, tool: str = "svckit") -> dict[str, Any]:
    """Fold the ``test`` frames into one CTRF 0.3.0 report (a later result of the same name replaces an earlier)."""
    by_name: dict[str, dict[str, Any]] = {}
    start: float | None = None
    stop: float | None = None
    for f in frames:
        if _kind(f) != "test" or not isinstance(f.data, dict):
            continue
        if f.time is not None:
            start = f.time if start is None else min(start, f.time)
            stop = f.time if stop is None else max(stop, f.time)
        for t in f.data.get("tests", []):
            if isinstance(t, dict) and isinstance(t.get("name"), str):
                by_name[t["name"]] = t
    tests = list(by_name.values())
    counts = {s: sum(1 for t in tests if t.get("status") == s) for s in CTRF_STATUSES}
    summary: dict[str, Any] = {"tests": len(tests), **counts}
    summary["start"] = int((start or 0) * 1000)
    summary["stop"] = int((stop or 0) * 1000)
    results = {"tool": {"name": tool}, "summary": summary, "tests": tests}
    return {"reportFormat": "CTRF", "specVersion": CTRF_SPEC_VERSION, "results": results}


def log_lines(frames: Iterable[Frame], *, limit: int = 200) -> list[str]:
    """The last ``limit`` log lines (``SEVERITY body``) of the ``log`` frames."""
    lines: list[str] = []
    for f in frames:
        if _kind(f) != "log" or not isinstance(f.data, dict):
            continue
        for r in f.data.get("records", []):
            if not isinstance(r, dict):
                continue
            body = r.get("body")
            text = body.get("stringValue") if isinstance(body, dict) else body
            lines.append(f"{r.get('severityText', 'INFO')} {text}")
    return lines[-limit:]
