"""Round-trips, defaults and validation of the plain API value types."""

import json

import pytest

from cli_svckit.api import types as t
from cli_svckit.contract.envelope import ERROR_CODES

TABLE = {
    # action: (read_only, destructive, idempotent, long)
    "doctor": (False, False, True, "progress"),
    "install": (False, False, True, "progress"),
    "uninstall": (False, True, True, "progress"),
    "start": (False, False, True, "progress"),
    "stop": (False, True, True, "handle"),
    "restart": (False, True, False, "handle"),
    "prepare": (False, False, True, "sync"),
    "complete": (False, False, True, "sync"),
}


def test_default_hints_match_tools_table():
    assert {a.value for a in t.Action} == set(TABLE)
    got = {a.value: (h.read_only, h.destructive, h.idempotent, h.long) for a, h in t.DEFAULT_HINTS.items()}
    assert got == TABLE
    with pytest.raises(TypeError):
        t.DEFAULT_HINTS[t.Action.STOP] = t.DEFAULT_HINTS[t.Action.START]  # type: ignore[index]


def test_enums_are_str_values():
    assert [s.value for s in t.HealthStatus] == ["ok", "warn", "fail"]
    assert [s.value for s in t.OpState] == ["working", "completed", "failed", "cancelled"]
    assert [s.value for s in t.FrameType] == ["status", "progress", "event", "gap", "log", "test", "message"]
    assert t.Action("stop") is t.Action.STOP and t.Action.STOP == "stop"
    assert not t.OpState.WORKING.terminal and all(s.terminal for s in t.OpState if s is not t.OpState.WORKING)


def test_health_round_trip_and_defaults():
    h = t.Health(t.HealthStatus.WARN, t.ServiceState(True, 42), (t.Check("port", t.HealthStatus.OK),), "slow")
    doc = h.to_json()
    assert doc["checks"] == [{"name": "port", "status": "ok", "detail": ""}]
    assert t.Health.from_json(json.dumps(doc)) == h
    bare = t.Health(t.HealthStatus.OK, t.ServiceState(False))
    assert bare.checks == () and bare.summary == "" and bare.service.pid is None
    with pytest.raises(ValueError, match="health.status"):
        t.Health.from_json({"status": "pass", "service": {"up": True, "pid": None}})
    with pytest.raises(ValueError, match="service.up"):
        t.Health.from_json({"status": "ok", "service": {"up": "yes", "pid": None}})


def test_action_result_and_error():
    r = t.ActionResult(True)
    assert r.data == {} and r.message == ""
    r2 = t.ActionResult(False, {"n": [1, {"x": None}]}, "nope")
    assert t.ActionResult.from_json(r2.to_json()) == r2
    for code in ERROR_CODES:
        e = t.ActionError(code, "m", 1.5)
        assert isinstance(e, Exception) and str(e) == "m"
        assert t.ActionError.from_json(e.to_json()) == e
    with pytest.raises(ValueError, match="unknown error code"):
        t.ActionError("bogus", "m")


def test_op_handle_and_status_round_trip():
    h = t.OpHandle("op-1", t.Action.RESTART)
    assert h.uri == "svc://ops/op-1"
    assert h.to_json() == {"op": {"id": "op-1", "uri": "svc://ops/op-1"}}
    assert t.OpHandle.from_json(h.to_json(), "restart") == h
    st = t.OpStatus(h, t.OpState.FAILED, None, "boom", None, t.ActionError("timeout", "boom").to_json())
    assert t.OpStatus.from_json(st.to_json()) == st
    ok = t.OpStatus(h, t.OpState.COMPLETED, 1.0, "", t.ActionResult(True, {"a": 1}))
    assert t.OpStatus.from_json(ok.to_json()) == ok


def test_subject_index_round_trip():
    spec = t.ResourceSpec("log", "Log", "text/plain", order=1, audience=("user",), priority=0.5)
    src = t.SourceInfo("s1", "Progress", (t.FrameType.STATUS, "custom"), True)
    idx = t.SubjectIndex("job/1", (spec,), (src,))
    back = t.SubjectIndex.from_json(idx.to_json())
    assert back == idx and back.sources[0].frames[1] == "custom"
    assert t.ResourceSpec("a", "A", "text/plain").audience == ()


def test_content_needs_exactly_one_body():
    assert t.Content("text/plain", text="hi").ttl_ms is None
    assert t.Content("application/octet-stream", data=b"\x00").data == b"\x00"
    with pytest.raises(ValueError):
        t.Content("text/plain")
    with pytest.raises(ValueError):
        t.Content("text/plain", text="a", data=b"a")


def test_subject_pattern_and_frame():
    p = t.SubjectPattern("job/*")
    assert p.attrs == {} and p.matches("job/1") and not p.matches("Job/1")
    f = t.Frame(t.FrameType.PROGRESS, {"done": 1}, 10.0, "1")
    assert t.Frame.from_json(f.to_json()) == f
    assert t.Frame.from_json({"type": "weird", "data": 1}).type == "weird"
    ev = t.LiveEvent("s", f, t.ResumeToken("r1"))
    assert ev.truncated is False and ev.resume == "r1"


def test_mcp_info_round_trip_and_bad_docs():
    info = t.McpInfo(
        t.PROTOCOL_VERSION,
        t.PROFILE,
        t.ServiceState(True, 7),
        t.Endpoint("http://127.0.0.1:49152/mcp", None, "~/.example-tool/mcp.token"),
        ("example-tool", "svc", "mcp"),
    )
    doc = info.to_json()
    assert doc["schema"] == "svckit.mcp-info/1" and doc["endpoint"]["transport"] == "streamable-http"
    assert t.McpInfo.from_json(doc) == info
    assert t.McpInfo.from_json(json.dumps(doc)) == info
    with pytest.raises(ValueError, match="schema"):
        t.McpInfo.from_json({**doc, "schema": "other/1"})
    with pytest.raises(ValueError, match="stdio"):
        t.McpInfo.from_json({**doc, "stdio": []})
    with pytest.raises(ValueError, match="not valid JSON"):
        t.McpInfo.from_json("{")
    with pytest.raises(ValueError):
        t.Endpoint(None, None, "tok")
