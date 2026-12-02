"""Consumer of ``example-tool`` (or any ``svc/1`` tool) built on the typed client only.

    python example_consumer.py --in-process                     # builds the example provider in this process
    python example_consumer.py -- python example_provider.py --state-dir /tmp/example-state

Prints the health, the index of one subject, each resource (as decided by ``render_decision``) and the SSE lines
of the ``job`` source.
"""

from __future__ import annotations

import argparse
import asyncio
import sys
from collections.abc import Awaitable, Callable, Sequence
from typing import TextIO, TypeVar
from urllib.parse import quote

from cli_svckit.api.client import NotFound, ServiceClient
from cli_svckit.api.types import Content
from cli_svckit.consumer import SvcClient
from cli_svckit.fanout import Relay, encode_sse
from cli_svckit.subjects import RenderKind, render_decision

SUBJECT = "example-app://workspace-1/main"
SOURCE = "job"
_T = TypeVar("_T")


async def _per_subject(call: Callable[[str], Awaitable[_T]], subject: str) -> _T:
    """Temporary workaround (drop once the client encodes subjects).

    Call ``call(subject)``; when the client passes the subject through unescaped (builds before the client
    percent-encodes it) and the service answers NotFound, retry with the escaped form the resource URIs use."""
    try:
        return await call(subject)
    except NotFound:
        return await call(quote(subject, safe=""))


async def _read(client: ServiceClient, subject: str, name: str) -> Content:
    async def read(s: str) -> Content:
        return await client.read(s, name)

    return await _per_subject(read, subject)


async def run(
    client: ServiceClient,
    *,
    subject: str = SUBJECT,
    source: str = SOURCE,
    limit: int = 8,
    timeout: float = 10.0,
    out: TextIO | None = None,
) -> int:
    """Print the health, index, resources and job sections.

    The job follow stops after ``limit`` frames or ``timeout`` seconds: a live source need not end."""
    out = out or sys.stdout

    def say(line: str = "") -> None:
        print(line, file=out)

    health = await client.health()
    say("== health ==")
    say(f"status: {health.status.value}  up: {health.service.up}")

    index = await _per_subject(client.index, subject)
    say("== index ==")
    for spec in index.resources:
        say(f"resource {spec.name} ({spec.mime})")
    for src in index.sources:
        say(f"source {src.id}: {', '.join(str(f) for f in src.frames)}")

    say("== resources ==")
    for spec in index.resources:
        content = await _read(client, subject, spec.name)
        decision = render_decision(content.mime)
        size = len(content.data) if content.data is not None else len(content.text or "")
        say(f"{spec.name}: {decision.kind.value}, {size} bytes")
        if decision.kind in (RenderKind.MARKDOWN, RenderKind.TEXT, RenderKind.CSV_TABLE) and content.text:
            for line in content.text.strip().splitlines():
                say(f"  | {line}")
        elif decision.kind is RenderKind.IMAGE:
            say("  (image: shown by the UI)")
        elif decision.download_only:
            say(f"  (download only: {dict(decision.headers)})")

    say("== job ==")
    shown = 0
    relay = Relay(client, replay=0, grace=0.0)
    try:
        async with asyncio.timeout(timeout), relay.subscribe(source) as sub:
            async for event in sub:
                for line in encode_sse(event).decode().strip().splitlines():
                    say(line)
                say()
                shown += 1
                if shown >= limit:
                    break
    except TimeoutError:
        say(f"(stopped after {timeout:g}s with {shown} frames)")
    finally:
        await relay.aclose()
    return 0


async def amain(argv: Sequence[str]) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0] if __doc__ else None)
    parser.add_argument("--in-process", action="store_true", help="run the example provider inside this process")
    parser.add_argument("--subject", default=SUBJECT)
    parser.add_argument("command", nargs="*", help="tool command, e.g. python example_provider.py")
    ns = parser.parse_args(list(argv))
    if ns.in_process:
        from example_provider import build_service

        client = SvcClient.in_process(build_service())
    elif ns.command:
        client = SvcClient.from_command(ns.command)
    else:
        parser.error("give --in-process or the tool command")
    try:
        return await run(client, subject=ns.subject)
    finally:
        await client.aclose()


def main(argv: Sequence[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if args[:1] == ["--"]:
        args = args[1:]
    return asyncio.run(amain(args))


if __name__ == "__main__":
    raise SystemExit(main())
