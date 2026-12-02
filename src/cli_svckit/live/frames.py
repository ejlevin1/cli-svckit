"""Frame builders and validators.

``status``, ``progress``, ``event`` and ``gap`` follow the svckit frame schemas; ``log`` carries OpenTelemetry
Logs data-model records (OTLP/JSON field names), ``test`` carries CTRF 0.3.0 test objects and ``message`` carries
OpenTelemetry GenAI (semconv v0.1.0) messages. Unknown frame types pass through as raw JSON.
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import replace
from typing import Any

from cli_svckit.api.types import Frame, FrameType

MAX_FRAME_BYTES = 64 * 1024
"""Largest serialised frame (``Frame.to_json``) that is delivered unchanged."""

Redactor = Callable[[Frame], "Frame | None"]
"""Provider-supplied hook: return the (possibly rewritten) frame, or ``None`` to drop it."""

SEVERITY_TEXTS = ("TRACE", "DEBUG", "INFO", "WARN", "ERROR", "FATAL")
CTRF_STATUSES = ("passed", "failed", "skipped", "pending", "other")
GENAI_ROLES = ("system", "user", "assistant", "tool")
CTRF_SPEC_VERSION = "0.3.0"
GENAI_SEMCONV_VERSION = "0.1.0"

_HEX32 = re.compile(r"^[0-9a-f]{32}$")
_HEX16 = re.compile(r"^[0-9a-f]{16}$")


class FrameError(ValueError):
    """A frame does not match its type's schema."""


def _kind(frame: Frame) -> str:
    return frame.type.value if isinstance(frame.type, FrameType) else frame.type


def _num(v: Any) -> bool:
    return isinstance(v, int | float) and not isinstance(v, bool)


# --- builders ---------------------------------------------------------------------------------------------------


def status(state: str, message: str = "", *, id: str | None = None, time: float | None = None) -> Frame:
    """A ``status`` frame: the source is in ``state``."""
    data: dict[str, Any] = {"state": state}
    if message:
        data["message"] = message
    return check(Frame(FrameType.STATUS, data, time=time, id=id))


def progress(
    done: float, total: float | None = None, message: str = "", *, id: str | None = None, time: float | None = None
) -> Frame:
    """A ``progress`` frame: ``done`` of ``total`` units (``total`` None when unknown)."""
    data: dict[str, Any] = {"done": done, "total": total}
    if message:
        data["message"] = message
    return check(Frame(FrameType.PROGRESS, data, time=time, id=id))


def event(name: str, data: Any = None, *, id: str | None = None, time: float | None = None) -> Frame:
    """An ``event`` frame: something named ``name`` happened."""
    body: dict[str, Any] = {"name": name}
    if data is not None:
        body["data"] = data
    return check(Frame(FrameType.EVENT, body, time=time, id=id))


def gap(dropped: int, reason: str = "", *, id: str | None = None, time: float | None = None) -> Frame:
    """A ``gap`` frame: ``dropped`` frames were lost."""
    body: dict[str, Any] = {"dropped": dropped}
    if reason:
        body["reason"] = reason
    return check(Frame(FrameType.GAP, body, time=time, id=id))


def _any_value(v: Any) -> dict[str, Any]:
    if isinstance(v, bool):
        return {"boolValue": v}
    if isinstance(v, int):
        return {"intValue": str(v)}
    if isinstance(v, float):
        return {"doubleValue": v}
    return {"stringValue": str(v)}


def log_record(
    body: str,
    *,
    severity: str = "INFO",
    severity_number: int | None = None,
    time_unix_nano: int | None = None,
    attributes: Mapping[str, Any] | None = None,
    trace_id: str | None = None,
    span_id: str | None = None,
) -> dict[str, Any]:
    """One OpenTelemetry Logs data-model record (OTLP/JSON names)."""
    sev = severity.upper()
    if sev not in SEVERITY_TEXTS:
        raise FrameError(f"severity must be one of {SEVERITY_TEXTS}")
    number = severity_number if severity_number is not None else {"TRACE": 1, "DEBUG": 5, "INFO": 9}.get(sev)
    if number is None:
        number = {"WARN": 13, "ERROR": 17, "FATAL": 21}[sev]
    rec: dict[str, Any] = {"severityText": sev, "severityNumber": number, "body": {"stringValue": body}}
    if time_unix_nano is not None:
        rec["timeUnixNano"] = str(time_unix_nano)
    if attributes:
        rec["attributes"] = [{"key": k, "value": _any_value(v)} for k, v in attributes.items()]
    if trace_id:
        rec["traceId"] = trace_id
    if span_id:
        rec["spanId"] = span_id
    return rec


def log(records: Sequence[Mapping[str, Any]], *, id: str | None = None, time: float | None = None) -> Frame:
    """A ``log`` frame: a batch of OTel log records (see :func:`log_record`)."""
    return check(Frame(FrameType.LOG, {"records": [dict(r) for r in records]}, time=time, id=id))


def ctrf_test(
    name: str,
    status: str,
    duration: float = 0,
    *,
    message: str | None = None,
    suite: str | None = None,
    file_path: str | None = None,
    tags: Sequence[str] = (),
) -> dict[str, Any]:
    """One CTRF 0.3.0 test object (``duration`` in milliseconds)."""
    t: dict[str, Any] = {"name": name, "status": status, "duration": duration}
    if message is not None:
        t["message"] = message
    if suite is not None:
        t["suite"] = suite
    if file_path is not None:
        t["filePath"] = file_path
    if tags:
        t["tags"] = list(tags)
    return t


def tests(results: Sequence[Mapping[str, Any]], *, id: str | None = None, time: float | None = None) -> Frame:
    """A ``test`` frame: CTRF test objects (see :func:`ctrf_test`)."""
    return check(Frame(FrameType.TEST, {"tests": [dict(t) for t in results]}, time=time, id=id))


def message(
    role: str,
    text: str | None = None,
    *,
    parts: Sequence[Mapping[str, Any]] = (),
    finish_reason: str | None = None,
    id: str | None = None,
    time: float | None = None,
) -> Frame:
    """A ``message`` frame: one OTel GenAI message (``text`` becomes a text part)."""
    all_parts = ([{"type": "text", "content": text}] if text is not None else []) + [dict(p) for p in parts]
    data: dict[str, Any] = {"role": role, "parts": all_parts}
    if finish_reason is not None:
        data["finish_reason"] = finish_reason
    return check(Frame(FrameType.MESSAGE, data, time=time, id=id))


# --- validation -------------------------------------------------------------------------------------------------


def validate(frame: Frame) -> list[str]:
    """Return the problems of ``frame`` (empty when valid). Unknown types are always valid."""
    problems: list[str] = []
    if frame.id is not None and (not isinstance(frame.id, str) or not frame.id):
        problems.append("id: must be a non-empty string")
    if frame.time is not None and (not _num(frame.time) or frame.time < 0):
        problems.append("time: must be a number >= 0")
    check_data = _CHECKS.get(_kind(frame))
    if check_data is not None:
        problems += [f"data.{p}" if p[0] != ":" else f"data{p}" for p in check_data(frame.data)]
    return problems


def check(frame: Frame) -> Frame:
    """Return ``frame`` unchanged or raise :class:`FrameError`."""
    problems = validate(frame)
    if problems:
        raise FrameError(f"invalid {_kind(frame)} frame: " + "; ".join(problems))
    return frame


def _check_status(d: Any) -> list[str]:
    if not isinstance(d, dict):
        return [": must be an object"]
    out = []
    if not isinstance(d.get("state"), str) or not d["state"]:
        out.append("state: required non-empty string")
    if "message" in d and not isinstance(d["message"], str):
        out.append("message: must be a string")
    return out


def _check_progress(d: Any) -> list[str]:
    if not isinstance(d, dict):
        return [": must be an object"]
    out = []
    if not _num(d.get("done")) or d["done"] < 0:
        out.append("done: required number >= 0")
    total = d.get("total")
    if total is not None and (not _num(total) or total < 0):
        out.append("total: must be a number >= 0 or null")
    if "message" in d and not isinstance(d["message"], str):
        out.append("message: must be a string")
    return out


def _check_event(d: Any) -> list[str]:
    if not isinstance(d, dict):
        return [": must be an object"]
    return [] if isinstance(d.get("name"), str) and d["name"] else ["name: required non-empty string"]


def _check_gap(d: Any) -> list[str]:
    if not isinstance(d, dict):
        return [": must be an object"]
    out = []
    if not isinstance(d.get("dropped"), int) or isinstance(d["dropped"], bool) or d["dropped"] < 0:
        out.append("dropped: required integer >= 0")
    if "reason" in d and not isinstance(d["reason"], str):
        out.append("reason: must be a string")
    return out


def _check_log(d: Any) -> list[str]:
    if not isinstance(d, dict) or not isinstance(d.get("records"), list):
        return ["records: required array"]
    out: list[str] = []
    for i, r in enumerate(d["records"]):
        if not isinstance(r, dict):
            out.append(f"records[{i}]: must be an object")
            continue
        sn = r.get("severityNumber")
        if sn is not None and (not isinstance(sn, int) or isinstance(sn, bool) or not 1 <= sn <= 24):
            out.append(f"records[{i}].severityNumber: must be an integer 1..24")
        if "body" not in r:
            out.append(f"records[{i}].body: required")
        if "traceId" in r and not (isinstance(r["traceId"], str) and _HEX32.match(r["traceId"])):
            out.append(f"records[{i}].traceId: must be 32 lowercase hex chars")
        if "spanId" in r and not (isinstance(r["spanId"], str) and _HEX16.match(r["spanId"])):
            out.append(f"records[{i}].spanId: must be 16 lowercase hex chars")
        if "timeUnixNano" in r and not isinstance(r["timeUnixNano"], str | int):
            out.append(f"records[{i}].timeUnixNano: must be a string or integer")
    return out


def _check_tests(d: Any) -> list[str]:
    if not isinstance(d, dict) or not isinstance(d.get("tests"), list):
        return ["tests: required array"]
    out: list[str] = []
    for i, t in enumerate(d["tests"]):
        if not isinstance(t, dict):
            out.append(f"tests[{i}]: must be an object")
            continue
        if not isinstance(t.get("name"), str) or not t["name"]:
            out.append(f"tests[{i}].name: required non-empty string")
        if t.get("status") not in CTRF_STATUSES:
            out.append(f"tests[{i}].status: must be one of {CTRF_STATUSES}")
        if not _num(t.get("duration")) or t["duration"] < 0:
            out.append(f"tests[{i}].duration: required number >= 0 (ms)")
    return out


def _check_message(d: Any) -> list[str]:
    if not isinstance(d, dict):
        return [": must be an object"]
    out: list[str] = []
    if d.get("role") not in GENAI_ROLES:
        out.append(f"role: must be one of {GENAI_ROLES}")
    parts = d.get("parts")
    if not isinstance(parts, list):
        return [*out, "parts: required array"]
    for i, p in enumerate(parts):
        if not isinstance(p, dict) or not isinstance(p.get("type"), str):
            out.append(f"parts[{i}]: must be an object with a string type")
        elif p["type"] == "text" and not isinstance(p.get("content"), str):
            out.append(f"parts[{i}].content: required string for a text part")
    return out


_CHECKS: dict[str, Callable[[Any], list[str]]] = {
    "status": _check_status,
    "progress": _check_progress,
    "event": _check_event,
    "gap": _check_gap,
    "log": _check_log,
    "test": _check_tests,
    "message": _check_message,
}


# --- size cap and redaction -------------------------------------------------------------------------------------

_BATCH_KEYS = {"log": "records", "test": "tests"}


def encoded_size(frame: Frame) -> int:
    """Bytes of the compact JSON form of ``frame``."""
    return len(json.dumps(frame.to_json(), separators=(",", ":"), default=str).encode("utf-8"))


def enforce_size(frame: Frame, limit: int = MAX_FRAME_BYTES) -> Frame:
    """Return ``frame`` when it fits ``limit`` bytes, else a truncated copy.

    Batch frames (``log``, ``test``) lose trailing entries and gain ``truncated``/``note``; any other frame keeps
    its type, id and time but its ``data`` becomes ``{"truncated": true, "note": ..., "bytes": <original size>}``.
    """
    size = encoded_size(frame)
    if size <= limit:
        return frame
    key = _BATCH_KEYS.get(_kind(frame))
    note = f"frame of {size} bytes exceeded the {limit} byte limit"
    if key and isinstance(frame.data, dict) and isinstance(frame.data.get(key), list):
        items = list(frame.data[key])
        while items:
            items.pop()
            cand = replace(frame, data={**frame.data, key: items, "truncated": True, "note": note})
            if encoded_size(cand) <= limit:
                return cand
    return replace(frame, data={"truncated": True, "note": note, "bytes": size})


def redact(frame: Frame, hook: Redactor | None) -> Frame | None:
    """Run the provider's redaction ``hook``; ``None`` means drop the frame. A raising hook drops the frame."""
    if hook is None:
        return frame
    try:
        return hook(frame)
    except Exception:
        return None
