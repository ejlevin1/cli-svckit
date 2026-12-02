"""Service registrations, ActionContext, OpStore and Source (in-memory, fake clocks, no sleeps)."""

import asyncio

import pytest

from cli_svckit.api import service as s
from cli_svckit.api import types as t


def _svc(**kw):
    return s.Service("example-tool", version="1.0", **kw)


def test_service_defaults_and_state():
    svc = _svc()
    assert svc.title == "example-tool" and svc.state_dir is None and svc.subjects == ()
    assert svc.service_state() == t.ServiceState(False, None)
    up = _svc(state=lambda: t.ServiceState(True, 12))
    assert up.service_state().pid == 12
    settings = up.profile_settings()
    assert settings["service_state"] == {"up": True, "pid": 12} and settings["profile"] == "svc/1"
    with pytest.raises(ValueError):
        s.Service("", version="1")


async def test_decorators_register_handlers():
    svc = _svc()
    custom = t.ActionHints(read_only=True, destructive=False, idempotent=True, long="sync")

    @svc.action(t.Action.START)
    async def start(ctx, args):
        await ctx.progress(1, 2, "half")
        return t.ActionResult(True, {"args": dict(args)})

    @svc.action("doctor", hints=custom)
    async def doctor_action(ctx, args):
        return t.ActionResult(True)

    @svc.health
    async def health():
        return t.Health(t.HealthStatus.OK, t.ServiceState(True, 1))

    @svc.doctor
    async def doctor(ctx, deep):
        return t.Health(t.HealthStatus.WARN if deep else t.HealthStatus.OK, t.ServiceState(True, 1))

    @svc.leases
    def leases():
        return None

    @svc.subject_index
    async def index(subject):
        return t.SubjectIndex(subject)

    spec = t.ResourceSpec("log", "Log", "text/plain")

    @svc.subject_resource(spec)
    async def read_log(subject):
        return t.Content("text/plain", text=f"log of {subject}")

    assert start.__name__ == "start"  # decorators return the function unchanged
    assert svc.actions[t.Action.START].hints == t.DEFAULT_HINTS[t.Action.START]
    assert svc.actions[t.Action.DOCTOR].hints is custom
    assert svc.health_handler is health and svc.doctor_handler is doctor and svc.leases_handler is leases
    assert svc.subject_index_handler is index and svc.subject_resources["log"] == (spec, read_log)

    seen = []

    async def reporter(done, total, message):
        seen.append((done, total, message))

    ctx = svc.context(t.Action.START, reporter=reporter)
    result = await svc.actions[t.Action.START].handler(ctx, {"x": 1})
    assert result == t.ActionResult(True, {"args": {"x": 1}}) and seen == [(1, 2, "half")]
    assert (await svc.doctor_handler(ctx, True)).status is t.HealthStatus.WARN
    assert (await svc.subject_resources["log"][1]("job/1")).text == "log of job/1"


def test_decorator_misuse():
    svc = _svc()

    with pytest.raises(TypeError, match="async"):

        @svc.action(t.Action.STOP)
        def sync_handler(ctx, args):  # pragma: no cover - never called
            return t.ActionResult(True)

    @svc.action(t.Action.STOP)
    async def stop(ctx, args):  # pragma: no cover - never called
        return t.ActionResult(True)

    with pytest.raises(ValueError, match="already"):
        svc.action(t.Action.STOP)(stop)

    @svc.health
    async def h():  # pragma: no cover - never called
        return t.Health(t.HealthStatus.OK, t.ServiceState(True))

    with pytest.raises(ValueError, match="already"):
        svc.health(h)
    with pytest.raises(ValueError):
        svc.action("bogus")
    svc.source("a", title="A", frames=[t.FrameType.LOG])
    with pytest.raises(ValueError, match="already"):
        svc.source("a", title="A", frames=[])


# --- OpStore --------------------------------------------------------------------------------------------------------


def test_opstore_lifecycle():
    store = s.OpStore(clock=lambda: 1795000000.0)
    h = store.start(t.Action.RESTART, "begin")
    assert h.action is t.Action.RESTART and h.uri == f"svc://ops/{h.id}"
    assert store.get(h).state is t.OpState.WORKING and store.get(h.id).message == "begin"
    assert store.update(h, progress=1.7).progress == 1.0
    assert store.update(h, message="halfway").progress == 1.0
    done = store.finish(h, result=t.ActionResult(True, {"pid": 5}))
    assert done.state is t.OpState.COMPLETED and done.message == ""
    assert store.finish(h, cancelled=True) == done  # first outcome wins
    assert store.update(h, progress=0.1) == done
    failed = store.finish(store.start("stop"), error=t.ActionError("timeout", "slow", 2))
    assert failed.state is t.OpState.FAILED
    assert failed.error == {"code": "timeout", "message": "slow", "retry_after_s": 2}
    not_ok = store.finish(store.start("stop"), result=t.ActionResult(False, message="no"))
    assert not_ok.state is t.OpState.FAILED
    assert store.finish(store.start("stop"), cancelled=True).state is t.OpState.CANCELLED
    with pytest.raises(ValueError):
        store.finish(store.start("stop"))
    with pytest.raises(KeyError):
        store.update("missing", progress=0.5)
    assert store.get("missing") is None


def test_opstore_evicts_oldest_finished():
    store = s.OpStore(keep_finished=2)
    handles = [store.start("stop") for _ in range(3)]
    for h in handles:
        store.finish(h, cancelled=True)
    assert store.get(handles[0]) is None and store.get(handles[2]) is not None


async def test_opstore_listen_follows_until_terminal():
    store = s.OpStore()
    h = store.start(t.Action.STOP)
    got = []

    async def follow():
        async for status in store.listen(h):
            got.append(status)

    task = asyncio.create_task(follow())
    await asyncio.sleep(0)
    store.update(h, progress=0.5)
    await asyncio.sleep(0)
    store.update(h, progress=0.6)
    store.update(h, progress=0.7)  # coalesces with 0.6
    store.finish(h, result=t.ActionResult(True))
    await asyncio.wait_for(task, 1)
    assert got[0].state is t.OpState.WORKING and got[-1].state is t.OpState.COMPLETED
    assert [g.progress for g in got] == [None, 0.5, 1.0]
    assert store._watches == {}


async def test_opstore_listen_on_finished_op_yields_once():
    store = s.OpStore()
    h = store.start("stop")
    store.finish(h, cancelled=True)
    assert [st.state async for st in store.listen(h)] == [t.OpState.CANCELLED]


async def test_action_context_records_progress_on_op():
    svc = _svc()
    h = svc.ops.start(t.Action.STOP)
    ctx = s.ActionContext(svc, t.Action.STOP, ops=svc.ops, op=h)
    await ctx.progress(3, 4, "three")
    assert svc.ops.get(h).progress == 0.75 and svc.ops.get(h).message == "three"
    await ctx.progress(3)
    assert svc.ops.get(h).progress == 0.75


# --- Source ---------------------------------------------------------------------------------------------------------


def test_source_emit_is_bounded_and_stamped():
    clock = iter(range(100, 200))
    src = s.Source("s", title="S", frames=[t.FrameType.LOG], snapshot_size=3, clock=lambda: float(next(clock)))
    assert src.last_id is None and src.frames_after(None) == ((), False)
    out = [src.emit(t.Frame(t.FrameType.LOG, i)) for i in range(5)]
    assert [f.id for f in out] == ["1", "2", "3", "4", "5"] and out[0].time == 100.0
    assert [f.data for f in src.snapshot()] == [2, 3, 4] and src.dropped == 2
    assert src.emit(t.Frame("log", "x", 1.0, "keep")).id == "keep"
    frames, truncated = src.frames_after("4")
    assert [f.id for f in frames] == ["5", "keep"] and not truncated
    assert src.frames_after("1")[1] is True  # evicted
    assert src.frames_after(None)[1] is True
    assert src.info() == t.SourceInfo("s", "S", (t.FrameType.LOG,), True)


def test_source_listeners_first_last_and_end():
    calls = []
    src = s.Source("s", title="S", frames=["event"], on_first=lambda: calls.append("first"),
                   on_last=lambda: calls.append("last"))
    got_a, got_b = [], []
    off_a = src.add_listener(got_a.append)
    off_b = src.add_listener(got_b.append)
    assert calls == ["first"]
    src.emit(t.Frame("event", 1))
    off_a()
    src.emit(t.Frame("event", 2))
    off_b()
    assert calls == ["first", "last"]
    assert [f.data for f in got_a] == [1] and [f.data for f in got_b] == [1, 2]

    def broken(frame):
        raise RuntimeError("listener bug")

    src.add_listener(broken)
    src.emit(t.Frame("event", 3))  # must not raise; broken listener removed
    assert calls == ["first", "last", "first", "last"]
    tail = []
    src.add_listener(tail.append)
    src.end()
    src.end()
    assert tail == [None] and not src.active
    with pytest.raises(RuntimeError):
        src.emit(t.Frame("event", 4))
    late = []
    src.add_listener(late.append)()
    assert late == [None]


def test_source_emit_never_waits_on_slow_consumers():
    src = s.Source("s", title="S", frames=["log"], snapshot_size=10)
    q: asyncio.Queue = asyncio.Queue(maxsize=1)

    def push(frame):
        q.put_nowait(frame)  # raises QueueFull -> listener dropped, emit continues

    src.add_listener(push)
    for i in range(1000):
        src.emit(t.Frame("log", i))
    assert len(src.snapshot()) == 10 and src.dropped == 990 and q.qsize() == 1


async def test_serve_http_missing_join_is_clear(monkeypatch):
    import sys

    monkeypatch.setitem(sys.modules, "cli_svckit._mcp.http", None)
    with pytest.raises(s.MissingFeature, match="cli_svckit._mcp.http"):
        await s.serve_http(_svc())


async def test_serve_http_calls_join(monkeypatch):
    import sys
    import types

    seen = {}

    async def serve_endpoint(service, *, unix_socket=False, port=0):
        seen.update(service=service, unix_socket=unix_socket, port=port)

    fake = types.ModuleType("cli_svckit._mcp.http")
    fake.serve_endpoint = serve_endpoint
    monkeypatch.setitem(sys.modules, "cli_svckit._mcp.http", fake)
    svc = _svc()
    await s.serve_http(svc, unix_socket=True)
    assert seen == {"service": svc, "unix_socket": True, "port": 0}


def test_load_join_missing_attr_and_inner_import_errors(monkeypatch, tmp_path):
    import sys
    import types

    monkeypatch.setitem(sys.modules, "cli_svckit._fake_join", types.ModuleType("cli_svckit._fake_join"))
    with pytest.raises(s.MissingFeature, match="attr"):
        s.load_join("cli_svckit._fake_join", "attr")
    # a join module that exists but whose own import fails is a real error, not a missing feature
    (tmp_path / "svcapi_broken_join.py").write_text("import svcapi_no_such_dependency\n")
    monkeypatch.syspath_prepend(str(tmp_path))
    with pytest.raises(ModuleNotFoundError, match="svcapi_no_such_dependency"):
        s.load_join("svcapi_broken_join", "x")
