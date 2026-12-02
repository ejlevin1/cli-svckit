"""check_command against the reference provider as a real process: stdio (service down) and HTTP (service up)."""

from __future__ import annotations

import subprocess
import sys
import time
from collections.abc import Iterator
from pathlib import Path

import pytest

from cli_svckit.conformance import Options, acheck_command

pytestmark = pytest.mark.integration


def reference(state_dir: Path) -> list[str]:
    return [sys.executable, "-m", "cli_svckit.conformance.reference", "--state-dir", str(state_dir)]


@pytest.fixture
def state_dir(tmp_path: Path) -> Path:
    path = tmp_path / "state"
    path.mkdir(mode=0o700)
    return path


@pytest.fixture
def serving(state_dir: Path) -> Iterator[subprocess.Popen[bytes]]:
    proc = subprocess.Popen([*reference(state_dir), "serve"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        deadline = time.monotonic() + 30
        while not (state_dir / "endpoint.json").exists():
            if proc.poll() is not None or time.monotonic() > deadline:
                raise RuntimeError("the reference service did not start")
            time.sleep(0.1)
        yield proc
    finally:
        proc.terminate()
        proc.wait(timeout=10)


async def test_stdio_with_the_service_down(state_dir: Path) -> None:
    report = await acheck_command([*reference(state_dir), "svc", "mcp"], options=Options(timeout_s=30))
    assert report.ok, report.render()
    ids = {r.id for r in report}
    assert {"stdio:discover.profile-extension", "stdio:tools.annotations", "mcp-info.schema"} <= ids
    down = report.get("stdio:service-down")
    assert down is not None and not down.skipped
    http = report.get("http:endpoint")
    assert http is not None and http.skipped


async def test_stdio_and_http_with_the_service_up(state_dir: Path, serving: subprocess.Popen[bytes]) -> None:
    report = await acheck_command([*reference(state_dir), "svc", "mcp"], options=Options(timeout_s=30))
    assert report.ok, report.render()
    connect = report.get("http:connect")
    assert connect is not None and connect.ok and not connect.skipped
    for check in ("http:endpoint.wrong-token-401", "http:endpoint.bad-origin-403", "http:endpoint.no-cors"):
        result = report.get(check)
        assert result is not None and result.ok and not result.skipped, check
    assert report.get("contract-1.0.assert-conforms") is not None
