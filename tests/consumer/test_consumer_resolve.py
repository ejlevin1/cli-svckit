"""SvcClient.from_command: mcp info -> HTTP when up with a private token, else stdio; stale endpoint retry."""

from __future__ import annotations

import json
import os
from collections.abc import Sequence
from contextlib import AsyncExitStack
from pathlib import Path
from typing import Any

import pytest
from consumer_helpers import Fake, make_service

from cli_svckit._mcp.client import Connectors, memory_open
from cli_svckit._mcp.server import build_server
from cli_svckit.api.client import Unavailable
from cli_svckit.api.types import HealthStatus
from cli_svckit.consumer import SvcClient


def info_doc(*, up: bool, url: str | None, token_file: Path | None, pid: int | None = 7) -> str:
    endpoint = None if url is None or token_file is None else {
        "transport": "streamable-http",
        "url": url,
        "unixSocket": None,
        "tokenFile": str(token_file),
    }
    return json.dumps(
        {
            "schema": "svckit.mcp-info/1",
            "protocol": "2026-07-28",
            "profile": "svc/1",
            "service": {"up": up, "pid": pid if up else None},
            "endpoint": endpoint,
            "stdio": ["example-tool", "svc", "mcp"],
        }
    )


class Rig:
    """Scripted ``mcp info`` runner plus connectors that record how they were called."""

    def __init__(self, infos: list[str], broken_urls: set[str] | None = None) -> None:
        self.infos = list(infos)
        self.runs: list[list[str]] = []
        self.http_calls: list[tuple[str | None, str]] = []
        self.stdio_calls: list[list[str]] = []
        self.broken = broken_urls or set()
        self.server = build_server(make_service())

    async def runner(self, argv: Sequence[str]) -> str:
        self.runs.append(list(argv))
        return self.infos.pop(0) if len(self.infos) > 1 else self.infos[0]

    async def http(self, stack: AsyncExitStack, endpoint: Any, token: str, extensions: Sequence[Any]) -> Any:
        self.http_calls.append((endpoint.url, token))
        if endpoint.url in self.broken:
            raise ConnectionRefusedError("refused")
        return await memory_open(stack, extensions, server=self.server)

    async def stdio(self, stack: AsyncExitStack, argv: Sequence[str], extensions: Sequence[Any]) -> Any:
        self.stdio_calls.append(list(argv))
        return await memory_open(stack, extensions, server=self.server)

    def client(self) -> SvcClient:
        return SvcClient.from_command(
            ["example-tool"], runner=self.runner, connectors=Connectors(http=self.http, stdio=self.stdio)
        )


@pytest.fixture
def token(tmp_path: Path) -> Path:
    path = tmp_path / "token"
    path.write_text("s3cret-test-token\n")
    path.chmod(0o600)
    return path


async def test_up_uses_http_with_token(fake: Fake, token: Path) -> None:
    rig = Rig([info_doc(up=True, url="http://127.0.0.1:1111/mcp", token_file=token)])
    client = rig.client()
    assert (await client.health()).status is HealthStatus.OK
    assert rig.runs == [["example-tool", "mcp", "info", "--json"]]
    assert rig.http_calls == [("http://127.0.0.1:1111/mcp", "s3cret-test-token")]
    assert rig.stdio_calls == [] and client.transport == "http" and client.fallback_reason is None
    assert (await client.info()).endpoint is not None
    await client.aclose()


async def test_down_uses_stdio(fake: Fake, token: Path) -> None:
    rig = Rig([info_doc(up=False, url=None, token_file=None)])
    client = rig.client()
    await client.health()
    assert rig.http_calls == [] and rig.stdio_calls == [["example-tool", "svc", "mcp"]]
    assert client.transport == "stdio" and client.fallback_reason == "service is not running"
    await client.aclose()


async def test_stale_endpoint_reruns_info_once(fake: Fake, token: Path) -> None:
    old, new = "http://127.0.0.1:1111/mcp", "http://127.0.0.1:2222/mcp"
    rig = Rig(
        [info_doc(up=True, url=old, token_file=token), info_doc(up=True, url=new, token_file=token)],
        broken_urls={old},
    )
    client = rig.client()
    await client.health()
    assert [u for u, _ in rig.http_calls] == [old, new]
    assert len(rig.runs) == 2 and rig.stdio_calls == [] and client.transport == "http"
    await client.aclose()


async def test_second_failure_falls_back_to_stdio(fake: Fake, token: Path) -> None:
    old, new = "http://127.0.0.1:1111/mcp", "http://127.0.0.1:2222/mcp"
    rig = Rig(
        [info_doc(up=True, url=old, token_file=token), info_doc(up=True, url=new, token_file=token)],
        broken_urls={old, new},
    )
    client = rig.client()
    await client.health()
    assert [u for u, _ in rig.http_calls] == [old, new]  # never a third attempt
    assert len(rig.runs) == 2 and len(rig.stdio_calls) == 1 and client.transport == "stdio"
    assert client.fallback_reason is not None and "unreachable" in client.fallback_reason
    await client.aclose()


@pytest.mark.skipif(not hasattr(os, "getuid"), reason="POSIX permissions")
async def test_looser_token_file_is_refused(fake: Fake, token: Path) -> None:
    token.chmod(0o644)
    rig = Rig([info_doc(up=True, url="http://127.0.0.1:1111/mcp", token_file=token)])
    client = rig.client()
    await client.health()
    assert rig.http_calls == [] and len(rig.stdio_calls) == 1
    assert client.fallback_reason is not None and "0644" in client.fallback_reason
    await client.aclose()


async def test_missing_token_file_falls_back(fake: Fake, tmp_path: Path) -> None:
    rig = Rig([info_doc(up=True, url="http://127.0.0.1:1111/mcp", token_file=tmp_path / "absent")])
    client = rig.client()
    await client.health()
    assert rig.http_calls == [] and client.transport == "stdio"
    await client.aclose()


async def test_info_command_failure_is_unavailable(fake: Fake) -> None:
    async def failing(argv: Sequence[str]) -> str:
        raise FileNotFoundError("example-tool")

    client = SvcClient.from_command(["example-tool"], runner=failing)
    with pytest.raises(Unavailable):
        await client.health()
    await client.aclose()


async def test_garbage_info_is_client_error(fake: Fake) -> None:
    from cli_svckit.api.client import ClientError

    async def garbage(argv: Sequence[str]) -> str:
        return json.dumps({"schema": "other/1"})

    client = SvcClient.from_command(["example-tool"], runner=garbage)
    with pytest.raises(ClientError):
        await client.health()
    await client.aclose()
