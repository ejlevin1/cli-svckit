"""Opt-in: a real stdio subprocess serving a tiny Service."""

from __future__ import annotations

import sys

import pytest
from mcp import Client
from mcp.client.stdio import StdioServerParameters

CODE = (
    "from cli_svckit.api.service import Service\n"
    "from cli_svckit._mcp.server import run_stdio\n"
    "raise SystemExit(run_stdio(Service('example-tool', version='0.0.1')))\n"
)


@pytest.mark.integration
async def test_stdio_discover() -> None:
    params = StdioServerParameters(command=sys.executable, args=["-c", CODE])
    async with Client(params) as client:
        ext = (client.server_capabilities.extensions or {})["io.github.ejlevin1.svckit/profile"]
        assert ext["profile"] == "svc/1"
