# Lifecycle tools

Each lifecycle action is one MCP tool named `svc.<action>`. Providers register handlers with
`Service.action(Action.X)`; the library supplies the schemas, hints, progress and operation handles.

| tool | read-only | destructive | idempotent | reports |
| --- | --- | --- | --- | --- |
| `svc.doctor` | false | false | true | progress; `deep` may return an op handle |
| `svc.install` | false | false | true | progress |
| `svc.uninstall` | false | true | true | progress |
| `svc.start` | false | false | true | progress |
| `svc.stop` | false | true | true | op handle when it takes longer than 10 s |
| `svc.restart` | false | true | false | op handle |
| `svc.prepare` | false | false | true | synchronous |
| `svc.complete` | false | false | true | synchronous |

Input schemas reuse the contract-1.0 `params` schemas where one exists (`doctor`, `install`, `uninstall`, `prepare`,
`complete`); the others take an optional `args` object. The hints are the `readOnlyHint`, `destructiveHint` and
`idempotentHint` tool annotations; `DEFAULT_HINTS` holds the table and a provider may override it per action.

## Progress

A short call that was given a progress token reports `notifications/progress` while it runs; the typed API shows
this as `ActionContext.progress(done, total, message)` on the provider side and `on_progress` on the consumer side.

## Operation handles

A long action returns at once:

```json schema=op.v1
{
  "op": {"id": "op-20261201T120000-ab12", "uri": "svc://ops/op-20261201T120000-ab12"},
  "action": "restart",
  "state": "working",
  "progress": 0.5,
  "message": "stopping",
  "result": null,
  "error": null
}
```

The handle result of the call itself is only `{"op": {"id", "uri"}}`. Read or subscribe to `svc://ops/{id}` for the
document above. `state` is `working`, `completed`, `failed` or `cancelled`; the last three are terminal. Finished
operations are kept in memory up to a bound, so an old id answers not found.

## Errors

A failed call has `isError: true` and `structuredContent.error`:

```json
{"error": {"code": "timeout", "message": "service did not stop in time", "retry_after_s": 5}}
```

`code` is one of the contract-1.0 error codes; `retry_after_s` is optional. Typed API: `ActionError`.

## Service down

With the service not running, `svc://health` still answers and reports a failing status with `service.up` false;
`svc.start`, `svc.install` and `svc.doctor` keep working because they are served by the tool itself, not by the
service. See [mcp-info.md](mcp-info.md) for how a consumer reaches a tool in that state.

## Resources

| uri | mime | content |
| --- | --- | --- |
| `svc://health` | `application/health+json` | `health.v1` |
| `svc://doctor` | `application/json` | last doctor result |
| `svc://leases` | `application/json` | lease files ([coordination.md](coordination.md)) |
| `svc://ops/{id}` | `application/json` | `op.v1` |

All are subscribable.
