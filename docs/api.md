# Typed Python API

Providers and consumers use plain, fully typed Python: dataclasses, enums, protocols and async iterators. No method
name, capability dictionary, cursor or transport appears in a signature; the protocol lives in the private
`cli_svckit._mcp`. Public packages: `cli_svckit.api`, `consumer`, `fanout`, `live`, `subjects`, `conformance`.

## Provider

```python
from collections.abc import Mapping
from pathlib import Path

from cli_svckit.api import (
    JSON, Action, ActionContext, ActionResult, Check, Content, Health, HealthStatus, ResourceSpec,
    Service, ServiceState, SubjectIndex, SubjectPattern,
)

service = Service(
    "example-tool", version="1.0.0", state_dir=Path("~/.local/state/example-tool").expanduser(),
    subjects=[SubjectPattern("example://jobs/*")],
    state=lambda: ServiceState(up=True, pid=4242),
)

@service.health
async def health() -> Health:
    return Health(HealthStatus.OK, ServiceState(up=True, pid=4242), (Check("port", HealthStatus.OK, "listening"),))

@service.action(Action.START)
async def start(ctx: ActionContext, args: Mapping[str, JSON]) -> ActionResult:
    await ctx.progress(1, 2, "starting")
    return ActionResult(ok=True, message="started")

@service.subject_index
async def index(subject: str) -> SubjectIndex:
    return SubjectIndex(subject, resources=(ResourceSpec("log", "Log", "text/plain"),))

@service.subject_resource(ResourceSpec("log", "Log", "text/plain"))
async def log(subject: str) -> Content:
    return Content("text/plain", text="hello\n", ttl_ms=1000)
```

A long action returns an `OpHandle` from `service.ops.start(Action.RESTART)` and finishes it with
`service.ops.finish(handle, result=...)`. Live data: `service.source(...)` returns a `Source`; `source.emit(Frame(...))`
never blocks. Serve with `make_cli(service)` (the `svc` and `mcp` commands, see [mcp-info.md](mcp-info.md)) or
`serve_http(service)`.

## Consumer

```python
from cli_svckit.api import Action, OpHandle
from cli_svckit.consumer import SvcClient

async def restart_and_watch() -> None:
    client = SvcClient.from_command(["example-tool"])
    try:
        print((await client.health()).status)
        result = await client.call(Action.RESTART)
        if isinstance(result, OpHandle):
            async for status in client.watch_op(result):
                print(status.state, status.progress)
        index = await client.index("example://jobs/build-1")
        for source in index.sources:
            async for event in client.live(source.id):
                print(event.frame.type, event.truncated)
                break
    finally:
        await client.aclose()
```

Replay and watching:

```python
async def follow(client: SvcClient, source: str, subject: str) -> None:
    # frames the provider still buffers first (a `gap` first when older ones were dropped), then live; no loss or
    # duplicate. A 0.3 server ignores the option and behaves as "none" (the default: start at "now").
    async for event in client.live(source, replay="buffer"):
        print(event.frame.type)
        break
    # change signals carry no payload: refetch with `index` / `read`
    async for update in client.watch_subject(subject):
        print(update.kind, update.name, update.rev)  # "index" | "resource" | "sources"
```

`SourceInfo.status` (a `SourceStatus` with `state`, `text`, `time`) is the newest `status` frame of the source.

Errors: `ActionError` (an action failed), `NotFound`, `Unavailable` (`ClientError` subclasses). Keep `event.resume`
to continue after a reconnect: `client.live(source, resume=token)`.

## Helpers

- `cli_svckit.fanout.Relay(client)`: many subscribers, one upstream stream; `SubjectRouter` merges providers.
- `cli_svckit.subjects.render_decision(mime)`: how to show content safely ([resources.md](resources.md)).
- `cli_svckit.live`: frame builders, validators, CloudEvents conversion ([live.md](live.md)).
- `cli_svckit.conformance`: the kit that checks a `Service` against the profile; use it in your own tests with
  `SvcClient.in_process(service)`, which needs no process or socket.

The library depends on `mcp` and `typer`; `rich` is optional and the lease layer has no dependency.
