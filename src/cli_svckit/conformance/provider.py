"""Provider checks: discovery, tools, resources, ops, subjects, plain-client pass, service-down."""

from __future__ import annotations

import asyncio
import contextlib
import json
from collections.abc import Callable
from typing import Any

from cli_svckit.api.client import NotFound
from cli_svckit.api.types import (
    DEFAULT_HINTS,
    HEALTH_SCHEMA,
    PROFILE,
    PROFILE_REVISION,
    PROTOCOL_VERSION,
    Action,
    ActionResult,
    Health,
    HealthStatus,
    OpHandle,
    SubjectPattern,
)
from cli_svckit.conformance._core import (
    EVENTS_EXT,
    PROFILE_EXT,
    CheckList,
    Fail,
    Skip,
    Stopwatch,
    Target,
    expect,
)
from cli_svckit.subjects.match import validate_subject

HEALTH_MIME = "application/health+json"
RESERVED = {PROFILE_EXT, EVENTS_EXT}
UNKNOWN_SUBJECT = "zz-no-such-scheme://nobody/none"


async def _read(t: Target, uri: str) -> tuple[str, str, Any]:
    result = await t.client._session.read_resource(uri)
    expect(result.contents, f"{uri}: empty result")
    item = result.contents[0]
    return str(getattr(item, "text", "") or ""), str(getattr(item, "mime_type", "") or ""), result


# --- discovery ------------------------------------------------------------------------------------------------------


async def discover_profile(t: Target) -> str:
    ext = (await t.extensions()).get(PROFILE_EXT)
    expect(isinstance(ext, dict), f"capabilities.extensions has no {PROFILE_EXT!r}")
    assert isinstance(ext, dict)
    want = {"revision": PROFILE_REVISION, "profile": PROFILE, "mcp": PROTOCOL_VERSION, "health_schema": HEALTH_SCHEMA}
    for key, value in want.items():
        expect(ext.get(key) == value, f"profile extension {key}: {ext.get(key)!r}, expected {value!r}")
    expect(isinstance(ext.get("tool"), str) and ext["tool"], "profile extension tool: missing")
    state = ext.get("service_state")
    expect(isinstance(state, dict) and isinstance(state.get("up"), bool) and "pid" in state, "service_state malformed")
    subjects = ext.get("subjects")
    expect(
        isinstance(subjects, list) and all(isinstance(s, dict) and "glob" in s and "attrs" in s for s in subjects),
        "subjects must be a list of {glob, attrs}",
    )
    expect(isinstance(ext.get("live"), dict), "profile extension live: missing")
    raw = await t.raw()
    expect(raw.server_info is not None and raw.server_info.name == ext["tool"], "server name differs from tool")
    return f"tool={ext['tool']}"


async def discover_no_experimental(t: Target) -> str | None:
    caps = (await t.raw()).server_capabilities
    expect(not getattr(caps, "experimental", None), f"capabilities.experimental is set: {caps.experimental!r}")
    return None


async def discover_no_endpoint(t: Target) -> str | None:
    exts = await t.extensions()
    stray = [k for k in exts if k not in RESERVED]
    expect(not stray, f"unexpected extensions: {stray}")
    expect(not any("endpoint" in k.lower() for k in exts), "an endpoint extension is advertised")
    profile = exts.get(PROFILE_EXT, {})
    leaked = [k for k in profile if "endpoint" in k.lower() or k in ("url", "token", "tokenFile", "unixSocket")]
    expect(not leaked, f"connection data on the wire: {leaked}")
    return None


# --- tools ----------------------------------------------------------------------------------------------------------


async def _tools(t: Target) -> dict[str, Any]:
    return {tool.name: tool for tool in (await (await t.raw()).list_tools()).tools}


async def tools_schemas(t: Target) -> str:
    tools = await _tools(t)
    known = {f"svc.{a.value}" for a in Action}
    expect(tools, "no tools listed")
    expect(set(tools) <= known, f"unknown tools: {sorted(set(tools) - known)}")
    for name, tool in tools.items():
        expect(isinstance(tool.input_schema, dict) and tool.input_schema.get("type") == "object", f"{name}: input")
        out = getattr(tool, "output_schema", None)
        expect(out is None or (isinstance(out, dict) and out.get("type") == "object"), f"{name}: output schema")
    return f"{len(tools)} tools"


async def tools_annotations(t: Target) -> None:
    tools = await _tools(t)
    bad = []
    for action, hints in DEFAULT_HINTS.items():
        tool = tools.get(f"svc.{action.value}")
        if tool is None:
            continue
        ann = tool.annotations
        got = None if ann is None else (ann.read_only_hint, ann.destructive_hint, ann.idempotent_hint)
        want = (hints.read_only, hints.destructive, hints.idempotent)
        if got != want:
            bad.append(f"svc.{action.value}: {got} != {want}")
    expect(not bad, "annotations differ from the table (read_only, destructive, idempotent): " + "; ".join(bad))


# --- resources ------------------------------------------------------------------------------------------------------


async def resources_health(t: Target) -> str:
    text, mime, _ = await _read(t, "svc://health")
    expect(mime == HEALTH_MIME, f"svc://health mime type {mime!r}, expected {HEALTH_MIME!r}")
    doc = json.loads(text)
    health = Health.from_json(doc)
    _validate("health.v1", doc)
    return health.status.value


async def resources_doctor_leases(t: Target) -> None:
    for uri in ("svc://doctor", "svc://leases"):
        text, mime, _ = await _read(t, uri)
        expect(mime.startswith("application/json"), f"{uri}: mime type {mime!r}")
        expect(isinstance(json.loads(text), dict), f"{uri}: not a JSON object")


async def resources_listen_updates(t: Target) -> str:
    seen: list[Health] = []

    async def first() -> None:
        async for h in t.client.watch_health():
            seen.append(h)
            return

    await asyncio.wait_for(first(), t.options.timeout_s)
    expect(seen, "watch_health yielded nothing")
    return "initial value delivered"


async def resources_templates(t: Target) -> None:
    raw = await t.raw()
    templates = {r.uri_template for r in (await raw.list_resource_templates()).resource_templates}
    tool = (await t.extensions())[PROFILE_EXT]["tool"]
    need = {"svc://ops/{id}"}
    if (await t.extensions())[PROFILE_EXT].get("subjects"):
        need |= {f"{tool}://subject/{{subject}}", f"{tool}://subject/{{subject}}/{{name}}"}
    expect(need <= templates, f"missing resource templates: {sorted(need - templates)}")
    res = {str(r.uri) for r in (await raw.list_resources()).resources}
    expect({"svc://health", "svc://doctor", "svc://leases"} <= res, "svc://health|doctor|leases not all listed")
    caps = raw.server_capabilities
    expect(getattr(caps.resources, "subscribe", False), "resources.subscribe not advertised")
    expect(getattr(caps.resources, "list_changed", False), "resources.listChanged not advertised")


async def resources_index_read(t: Target) -> str:
    subject = await t.sample_subject()
    index = await t.index(subject)
    expect(index.subject == subject, f"index subject {index.subject!r} != {subject!r}")
    for spec in index.resources:
        content = await t.read(subject, spec.name)
        expect(content.mime == spec.mime, f"{spec.name}: mime {content.mime!r} != indexed {spec.mime!r}")
        expect(content.ttl_ms is not None, f"{spec.name}: read carries no ttlMs")
    try:
        await t.read(subject, "no-such-resource-name")
    except NotFound:
        pass
    else:
        raise Fail("reading an unknown resource name did not raise NotFound (-32602)")
    return f"{len(index.resources)} resources"


# --- subjects -------------------------------------------------------------------------------------------------------


async def subjects_patterns(t: Target) -> str:
    exts = (await t.extensions())[PROFILE_EXT]
    globs = [s["glob"] for s in exts["subjects"]]
    expect(globs, "no subject pattern declared")
    subject = await t.sample_subject()
    expect(any(SubjectPattern(g).matches(subject) for g in globs), f"sample subject {subject!r} matches no pattern")
    return f"{len(globs)} patterns"


def _encoded_variants(globs: list[str]) -> list[str]:
    glob = next((g for g in globs if "*" in g), None)
    if glob is None:
        raise Skip("no wildcard subject pattern")
    pattern = SubjectPattern(glob)
    out: list[str] = []
    for fill in ("a:b/c", "a%2Fb"):
        cand = glob.replace("*", fill, 1).replace("*", "x").replace("?", "x")
        try:
            validate_subject(cand)
        except ValueError:
            continue
        if pattern.matches(cand):
            out.append(cand)
    return out


async def subjects_encoded(t: Target) -> str:
    """Subjects with ``/``, ``:`` and a literal ``%2F`` round-trip through the typed client and the raw reads."""
    exts = (await t.extensions())[PROFILE_EXT]
    variants = _encoded_variants([str(s["glob"]) for s in exts["subjects"]])
    for s in variants:
        raw = await t.index(s)
        expect(raw.subject == s, f"index of {s!r} came back as {raw.subject!r}: the server decodes twice")
        typed = await t.client.index(s)
        expect(typed.subject == s, f"typed index of {s!r} came back as {typed.subject!r}")
        expect(
            [r.name for r in typed.resources] == [r.name for r in raw.resources]
            and [x.id for x in typed.sources] == [x.id for x in raw.sources],
            f"typed and raw index of {s!r} differ",
        )
        for res in typed.resources:
            await t.client.read(s, res.name)
    return f"{len(variants)} subjects round-trip"


async def subjects_unknown_fast(t: Target) -> str:
    """A subject no pattern serves: an empty index or NotFound, never slow, never a provider read."""
    await t.sample_subject()
    watch = Stopwatch()
    try:
        index = await t.index(UNKNOWN_SUBJECT)
    except NotFound:
        index = None
    took = watch.elapsed()
    expect(index is None or (not index.resources and not index.sources), "an unserved subject got a non-empty index")
    expect(took < t.options.unknown_subject_s, f"unknown subject took {took * 1000:.0f} ms, bound 100 ms")
    watch = Stopwatch()
    try:
        await t.read(UNKNOWN_SUBJECT, "summary")
    except NotFound:
        pass
    else:
        raise Fail("reading a resource of an unserved subject did not raise NotFound (-32602)")
    took = max(took, watch.elapsed())
    expect(took < t.options.unknown_subject_s, f"unknown subject took {took * 1000:.0f} ms, bound 100 ms")
    return f"{took * 1000:.1f} ms"


async def subjects_no_reads(t: Target) -> None:
    if t.service is None:
        raise Skip("read counters need an in-process provider")
    before = sum(t.reads.values())
    await t.index(UNKNOWN_SUBJECT)
    with contextlib.suppress(NotFound):
        await t.read(UNKNOWN_SUBJECT, "summary")
    expect(sum(t.reads.values()) == before, f"a non-matching subject reached the provider: {dict(t.reads)}")


# --- ops and progress -----------------------------------------------------------------------------------------------


def _collector(seen: list[tuple[float, float | None, str]]) -> Callable[[float, float | None, str], None]:
    def collect(done: float, total: float | None, message: str) -> None:
        seen.append((done, total, message))

    return collect


async def _until_terminal(t: Target, handle: OpHandle) -> None:
    async for st in t.client.watch_op(handle):
        if st.state.terminal:
            return


async def ops_progress(t: Target) -> str:
    tools = await _tools(t)
    for action in (Action.START, Action.INSTALL, Action.DOCTOR):
        if f"svc.{action.value}" not in tools:
            continue
        if action is Action.START and not t.may_mutate:
            continue
        seen: list[tuple[float, float | None, str]] = []
        args = {"dry_run": True} if action is Action.INSTALL else {}
        result = await t.client.call(action, args, on_progress=_collector(seen))
        expect(isinstance(result, (ActionResult, OpHandle)), f"svc.{action.value}: unexpected result")
        expect(seen, f"svc.{action.value}: no progress notifications")
        return f"svc.{action.value}: {len(seen)} progress"
    raise Skip("no short action offered")


async def ops_handle(t: Target) -> str:
    if not t.may_mutate:
        raise Skip("stop/restart would act on the real service (pass allow_actions / --allow-actions)")
    tools = await _tools(t)
    for action in (Action.STOP, Action.RESTART):
        if f"svc.{action.value}" not in tools:
            continue
        handle = await t.client.call(action)
        expect(isinstance(handle, OpHandle), f"svc.{action.value} returned no op handle")
        assert isinstance(handle, OpHandle)
        expect(handle.uri == f"svc://ops/{handle.id}", f"op uri {handle.uri!r}")
        status = await t.client.op(handle)
        expect(status.handle.id == handle.id, "op status of another operation")

        await asyncio.wait_for(_until_terminal(t, handle), t.options.timeout_s)
        try:
            await t.client.op(OpHandle("no-such-op", action))
        except NotFound:
            return f"svc.{action.value}: handle ok"
        raise Fail("an unknown op id did not raise NotFound")
    raise Skip("no stop/restart tool")


async def ops_error_shape(t: Target) -> str:
    from cli_svckit.api.types import ActionError

    tools = await _tools(t)
    if "svc.prepare" not in tools:
        raise Skip("no svc.prepare tool")
    result = await t.client._session.call_tool("svc.prepare", {"op": {}}, None)
    if not result.is_error:
        raise Skip("provider accepted an empty op")
    err = (result.structured_content or {}).get("error")
    expect(isinstance(err, dict) and "code" in err and "message" in err, "error result lacks error {code, message}")
    ActionError.from_json(err)
    return "isError + structuredContent.error"


# --- plain client, service down -------------------------------------------------------------------------------------


async def plain_client(t: Target) -> str:
    """Everything a client without the Events extension needs: tools + resources, polling instead of listening."""
    health = await t.client.health()
    expect(isinstance(health, Health), "health unreadable")
    for uri in ("svc://doctor", "svc://leases"):
        await _read(t, uri)
    tools = await _tools(t)
    if "svc.stop" in tools and t.may_mutate:
        handle = await t.client.call(Action.STOP)
        if isinstance(handle, OpHandle):
            for _ in range(200):
                if (await t.client.op(handle)).state.terminal:
                    break
                await asyncio.sleep(0.01)
            else:
                raise Fail("polled op never reached a terminal state")
    subject = await t.sample_subject()
    for spec in (await t.index(subject)).resources:
        await t.read(subject, spec.name)
    return "tools + resources only"


async def service_down(t: Target) -> str:
    health = await t.client.health()
    if health.service.up:
        raise Skip("the service is up (the in-process runner also checks a downed copy)")
    expect(health.status is HealthStatus.FAIL, f"health with the service down is {health.status.value!r}, not fail")
    expect(any(c.status is HealthStatus.FAIL for c in health.checks), "no failed check explains the down state")
    tools = await _tools(t)
    for action in (Action.START, Action.INSTALL, Action.DOCTOR):
        if action is Action.START and not t.may_mutate:
            continue
        if f"svc.{action.value}" in tools:
            await t.client.call(action, {"dry_run": True} if action is Action.INSTALL else {})
    return "health fails, start/install/doctor work"


def _validate(name: str, doc: Any) -> None:
    try:
        import jsonschema  # type: ignore[import-untyped]
    except ImportError:  # pragma: no cover - jsonschema ships with the MCP SDK
        return
    from cli_svckit import schemas

    try:
        jsonschema.validate(doc, schemas.load(name))
    except jsonschema.ValidationError as exc:
        raise Fail(f"{name}: {exc.message}") from exc


PROVIDER_CHECKS: CheckList = [
    ("discover.profile-extension", discover_profile),
    ("discover.no-experimental", discover_no_experimental),
    ("discover.no-endpoint-extension", discover_no_endpoint),
    ("tools.schemas", tools_schemas),
    ("tools.annotations", tools_annotations),
    ("resources.health", resources_health),
    ("resources.doctor-leases", resources_doctor_leases),
    ("resources.listen-updates", resources_listen_updates),
    ("resources.templates", resources_templates),
    ("resources.index-read", resources_index_read),
    ("subjects.patterns", subjects_patterns),
    ("subjects.encoded", subjects_encoded),
    ("subjects.unknown-fast", subjects_unknown_fast),
    ("subjects.no-provider-reads", subjects_no_reads),
    ("ops.progress", ops_progress),
    ("ops.handle", ops_handle),
    ("ops.error-shape", ops_error_shape),
    ("plain-client", plain_client),
    ("service-down", service_down),
]
