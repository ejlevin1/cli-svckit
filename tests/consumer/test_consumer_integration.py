"""Opt-in: SvcClient against a real ``svc mcp`` stdio subprocess (``pytest -m integration``)."""

from __future__ import annotations

import json
import sys
from collections.abc import Sequence

import pytest

from cli_svckit.consumer import SvcClient

SERVER = (
    "from cli_svckit.api.service import Service\n"
    "from cli_svckit._mcp.server import run_stdio\n"
    "raise SystemExit(run_stdio(Service('example-tool', version='1.0.0')))\n"
)


@pytest.mark.integration
async def test_stdio_subprocess_roundtrip() -> None:
    info = {
        "schema": "svckit.mcp-info/1",
        "protocol": "2026-07-28",
        "profile": "svc/1",
        "service": {"up": False, "pid": None},
        "endpoint": None,
        "stdio": [sys.executable, "-c", SERVER],
    }

    async def runner(argv: Sequence[str]) -> str:
        return json.dumps(info)

    client = SvcClient.from_command(["example-tool"], runner=runner)
    try:
        assert await client._session.server_name() == "example-tool"  # noqa: SLF001
        assert client.transport == "stdio" and (await client.info()).service.up is False
    finally:
        await client.aclose()
