"""The example provider and consumer: in-process (default) and as real processes (integration)."""

from __future__ import annotations

import io
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from cli_svckit.conformance import Options, acheck_command, check_service

EXAMPLES = Path(__file__).resolve().parents[2] / "examples"
PROVIDER = EXAMPLES / "example_provider.py"


def test_example_service_passes_the_kit(tmp_path: Path) -> None:
    from example_provider import build_service

    # up=False: the kit runs start/stop; never open a real endpoint (sockets) in the default suite.
    report = check_service(build_service(state_dir=tmp_path / "state", up=False))
    assert report.ok, report.render()


def test_png_is_valid() -> None:
    from example_provider import make_png

    png = make_png()
    assert png.startswith(b"\x89PNG\r\n\x1a\n") and png.endswith(b"IEND\xaeB`\x82")


def test_job_source_has_every_frame_type(tmp_path: Path) -> None:
    from example_provider import build_service

    service = build_service(state_dir=tmp_path / "state")
    seen: set[str] = set()
    service.sources["job"].add_listener(lambda frame: seen.add(str(frame.type)) if frame is not None else None)
    assert seen == {"status", "progress", "event", "gap", "log", "test", "message"}


async def test_consumer_in_process_prints_sections(tmp_path: Path) -> None:
    from example_consumer import run
    from example_provider import build_service

    from cli_svckit.consumer import SvcClient

    out = io.StringIO()
    client = SvcClient.in_process(build_service(state_dir=tmp_path / "state"))
    try:
        assert await run(client, out=out) == 0
    finally:
        await client.aclose()
    text = out.getvalue()
    for section in ("== health ==", "== index ==", "== resources ==", "== job =="):
        assert section in text
    assert "summary.md: markdown" in text
    assert "failures.csv: csv_table" in text
    assert "chart.png: image" in text
    # The SSE `event:` line is the frame type; the CloudEvents `live.` type prefix is decoded away (#8).
    assert "event: status\n" in text and "event: message\n" in text
    assert "event: live." not in text


def provider(state_dir: Path) -> list[str]:
    return [sys.executable, str(PROVIDER), "--state-dir", str(state_dir)]


@pytest.fixture
def state_dir(tmp_path: Path) -> Path:
    path = tmp_path / "state"
    path.mkdir(mode=0o700)
    return path


@pytest.mark.integration
def test_cli_health_and_info(state_dir: Path) -> None:
    info = subprocess.run([*provider(state_dir), "mcp", "info", "--json"], capture_output=True, text=True, timeout=60)
    assert info.returncode == 0 and '"svckit.mcp-info/1"' in info.stdout
    health = subprocess.run(
        [*provider(state_dir), "svc", "health", "--json"], capture_output=True, text=True, timeout=60
    )
    envelope = json.loads(health.stdout)
    assert health.returncode == 1 and envelope["ok"] is True
    assert envelope["result"]["status"] == "fail" and envelope["result"]["live"] is False


@pytest.mark.integration
async def test_kit_over_stdio_service_down(state_dir: Path) -> None:
    report = await acheck_command([*provider(state_dir), "svc", "mcp"], options=Options(timeout_s=60))
    assert report.ok, report.render()
    down = report.get("stdio:service-down")
    assert down is not None and not down.skipped


@pytest.mark.integration
async def test_start_brings_the_endpoint_up(state_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from cli_svckit.consumer import SvcClient

    # `mcp info` names the stdio command `example-tool svc mcp`, so the tool must be on PATH under that name.
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    wrapper = bin_dir / "example-tool"
    wrapper.write_text("#!/bin/sh\nexec " + " ".join(f"'{a}'" for a in provider(state_dir)) + ' "$@"\n')
    wrapper.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}:{os.environ['PATH']}")
    argv = provider(state_dir)
    async with SvcClient.from_command(["example-tool"]) as client:
        assert not (await client.health()).service.up
        result = await client.call("start")
        assert getattr(result, "ok", True)
        assert (await client.health()).service.up
        report = await acheck_command([*argv, "svc", "mcp"], options=Options(timeout_s=60))
        assert report.ok, report.render()
        connect = report.get("http:connect")
        assert connect is not None and connect.ok and not connect.skipped
