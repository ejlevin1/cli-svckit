"""A 0.2 client of the 0.3 reference: every 0.2 surface equals the v0.2.1 goldens and ``SvcClient`` behaves as before.

The opt-in test at the end runs the real 0.2.1 ``SvcClient`` (``SVCKIT_PREV_SRC`` = a v0.2.1 checkout) against the
current reference over stdio.
"""

from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from cli_svckit.api.types import Action, ActionResult, Health, HealthStatus, OpHandle, OpState
from cli_svckit.conformance.reference import SUBJECT_GLOB, build_reference
from cli_svckit.consumer import SvcClient

ROOT = Path(__file__).resolve().parents[1]
GOLDEN = ROOT / "tests" / "compat" / "svc1-0.2"
SUBJECT = SUBJECT_GLOB.replace("*", "x")


def _load_dump() -> Any:
    spec = importlib.util.spec_from_file_location("svc1_02_dump_surfaces", GOLDEN / "dump_surfaces.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _golden(name: str) -> Any:
    return json.loads((GOLDEN / f"{name}.json").read_text(encoding="utf-8"))


@pytest.fixture
async def current() -> dict[str, Any]:
    return await _load_dump().surfaces()


@pytest.mark.parametrize("name", ["tools", "resources", "templates", "op_stop", "op_restart", "mcp_info"])
async def test_surface_equals_the_golden(current: dict[str, Any], name: str) -> None:
    assert current[name] == _golden(name)


async def test_settings_equal_the_golden_but_for_the_new_tools_key(current: dict[str, Any]) -> None:
    golden = _golden("settings")
    assert "tools" not in golden and golden["revision"] == "1"
    settings = dict(current["settings"])
    assert settings.pop("tools") == {"namespace": "example-tool.", "audiences": ["reader", "operator"]}
    assert settings == golden


async def test_lifecycle_tools_are_the_same_set() -> None:
    golden = {t["name"] for t in _golden("tools")}
    assert golden == {f"svc.{a.value}" for a in Action}


@pytest.fixture
async def client() -> Any:
    c = SvcClient.in_process(build_reference(up=True))
    try:
        yield c
    finally:
        await c.aclose()


async def test_health(client: SvcClient) -> None:
    health = await client.health()
    assert isinstance(health, Health) and health.status is HealthStatus.OK and health.service.up


async def test_call_short_and_long(client: SvcClient) -> None:
    result = await client.call(Action.START)
    assert isinstance(result, ActionResult) and result.ok and result.message == "start done"
    handle = await client.call(Action.STOP)
    assert isinstance(handle, OpHandle) and handle.action is Action.STOP and handle.tool is None


async def test_op_and_watch_op(client: SvcClient) -> None:
    handle = await client.call(Action.RESTART)
    assert isinstance(handle, OpHandle)
    status = await client.op(handle)
    assert status.state is OpState.COMPLETED and status.handle.id == handle.id
    seen = [st async for st in client.watch_op(handle)]
    assert seen and seen[-1].state.terminal
    doc = status.to_json()
    assert doc["action"] == "restart" and "tool" not in doc


async def test_index_and_read(client: SvcClient) -> None:
    index = await client.index(SUBJECT)
    assert [r.name for r in index.resources] == ["summary", "notes"]
    summary = await client.read(SUBJECT, "summary")
    assert json.loads(summary.text or "")["files"] == 3
    notes = await client.read(SUBJECT, "notes")
    assert notes.text == f"notes for {SUBJECT}"


# --- opt-in: the real 0.2.1 client ----------------------------------------------------------------------------------

PREV_SRC = os.environ.get("SVCKIT_PREV_SRC")

# Runs in a subprocess on the 0.2.1 library; connects over stdio to the CURRENT reference (a separate process).
PREV_CLIENT = """
import asyncio, json, sys
import cli_svckit
from cli_svckit.api.types import Action, OpHandle
from cli_svckit.consumer import SvcClient

prefix = sys.argv[1:]

async def runner(_argv):
    doc = {"schema": "svckit.mcp-info/1", "protocol": "2026-07-28", "profile": "svc/1",
           "service": {"up": False, "pid": None}, "endpoint": None, "stdio": [*prefix, "svc", "mcp"]}
    return json.dumps(doc)

async def main():
    client = SvcClient.from_command(prefix, runner=runner)
    try:
        health = await client.health()
        raw = await client._session.control()
        names = sorted(t.name for t in (await raw.list_tools()).tools)
        handle = await client.call(Action.STOP)
        assert isinstance(handle, OpHandle)
        terminal = [st.state.value async for st in client.watch_op(handle)][-1]
        print(json.dumps({"src": cli_svckit.__file__, "health": health.status.value, "tools": names, "op": terminal}))
    finally:
        await client.aclose()

asyncio.run(main())
"""


@pytest.mark.skipif(not PREV_SRC, reason="SVCKIT_PREV_SRC not set (path to a v0.2.1 checkout)")
def test_prev_client_against_the_current_reference(tmp_path: Path) -> None:
    assert PREV_SRC
    prev_src = Path(PREV_SRC).resolve() / "src"
    state = tmp_path / "state"
    state.mkdir(mode=0o700)
    # The server child must run the CURRENT library: `env` resets PYTHONPATH for it.
    server = ["env", f"PYTHONPATH={ROOT / 'src'}", sys.executable, "-m", "cli_svckit.conformance.reference"]
    argv = [*server, "--state-dir", str(state)]
    proc = subprocess.run(
        [sys.executable, "-c", PREV_CLIENT, *argv],
        env={**os.environ, "PYTHONPATH": str(prev_src)},
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert proc.returncode == 0, proc.stderr[-2000:]
    out = json.loads(proc.stdout.strip().splitlines()[-1])
    assert Path(out["src"]).is_relative_to(prev_src), "the client did not run on the 0.2.1 library"
    assert out["health"] in {"ok", "fail"}
    assert {f"svc.{a.value}" for a in Action} <= set(out["tools"])
    assert out["op"] == "completed"
