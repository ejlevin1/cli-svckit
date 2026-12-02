"""Every shipped svc/1 schema is a valid 2020-12 schema, its examples validate, and the API emits valid docs."""

import jsonschema
import pytest

from cli_svckit import schemas
from cli_svckit.api import types as t
from cli_svckit.api.service import Service

EXPECTED = [
    "frame-event.v1",
    "frame-gap.v1",
    "frame-progress.v1",
    "frame-status.v1",
    "health.v1",
    "index.v1",
    "mcp-info.v1",
    "op.v1",
    "profile.v1",
]


def _validator(name):
    return jsonschema.Draft202012Validator(schemas.load(name))


def test_schema_names():
    assert schemas.names() == EXPECTED


@pytest.mark.parametrize("name", EXPECTED)
def test_schema_is_valid_and_examples_validate(name):
    doc = schemas.load(name)
    assert doc["$schema"] == "https://json-schema.org/draft/2020-12/schema"
    assert doc["$id"] == f"{schemas.BASE_URI}{name}.json"
    jsonschema.Draft202012Validator.check_schema(doc)
    assert doc["examples"]
    v = jsonschema.Draft202012Validator(doc)
    for example in doc["examples"]:
        v.validate(example)


def test_load_rejects_bad_names():
    assert schemas.load("health.v1.json")["title"] == "health.v1"
    with pytest.raises(ValueError):
        schemas.load("../x.v1")
    with pytest.raises(FileNotFoundError):
        schemas.load("nope.v1")


def test_mcp_info_good_and_bad_docs():
    v = _validator("mcp-info.v1")
    good = t.McpInfo(
        t.PROTOCOL_VERSION,
        t.PROFILE,
        t.ServiceState(True, 9),
        t.Endpoint(None, "~/.example-tool/run/mcp.sock", "~/.example-tool/mcp.token"),
        ("example-tool", "svc", "mcp"),
    ).to_json()
    v.validate(good)
    down = t.McpInfo(t.PROTOCOL_VERSION, t.PROFILE, t.ServiceState(False), None, ("example-tool", "svc", "mcp"))
    v.validate(down.to_json())
    bad = [
        {**good, "schema": "svckit.mcp-info/2"},
        {k: val for k, val in good.items() if k != "stdio"},
        {**good, "stdio": []},
        {**good, "service": {"up": "yes", "pid": None}},
        {**good, "endpoint": {**good["endpoint"], "url": None, "unixSocket": None}},
        {**good, "endpoint": {**good["endpoint"], "url": "http://203.0.113.5:80/mcp", "unixSocket": None}},
        {**good, "endpoint": {**good["endpoint"], "transport": "websocket"}},
    ]
    for doc in bad:
        assert not v.is_valid(doc), doc


def test_api_documents_validate():
    h = t.Health(t.HealthStatus.OK, t.ServiceState(True, 3), (t.Check("db", t.HealthStatus.WARN, "slow"),))
    _validator("health.v1").validate(h.to_json())
    handle = t.OpHandle("op-1", t.Action.STOP)
    _validator("op.v1").validate(t.OpStatus(handle, t.OpState.WORKING, 0.25, "stopping").to_json())
    done = t.OpStatus(handle, t.OpState.COMPLETED, 1.0, "", t.ActionResult(True, {"pid": 3}))
    _validator("op.v1").validate(done.to_json())
    op_schema = schemas.load("op.v1")
    handle_schema = {"$defs": op_schema["$defs"], "$ref": "#/$defs/handle"}
    jsonschema.Draft202012Validator(handle_schema).validate(handle.to_json())
    idx = t.SubjectIndex(
        "job/1",
        (t.ResourceSpec("log", "Log", "text/plain"),),
        (t.SourceInfo("s", "S", (t.FrameType.GAP,), False),),
    )
    _validator("index.v1").validate(idx.to_json())
    for kind, data in [
        ("status", {"state": "up"}),
        ("progress", {"done": 1, "total": None}),
        ("event", {"name": "x"}),
        ("gap", {"dropped": 2}),
    ]:
        _validator(f"frame-{kind}.v1").validate(t.Frame(kind, data, 1.0, "1").to_json())
    svc = Service("example-tool", version="1.0", subjects=[t.SubjectPattern("job/*", {"kind": "job"})])
    _validator("profile.v1").validate(svc.profile_settings())
