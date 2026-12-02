# Profile `svc/1`

Profile `svc/1` makes a tool that ships a local background service reachable as an MCP server
([MCP 2026-07-28](standards.md)). It sits next to the frozen [contract 1.0](contract.md) (`svc <method> --json`):
both stay supported, and the contract's `prepare`/`complete` calls are also exposed as tools.

The typed Python API ([api.md](api.md)) hides the protocol: providers describe a `Service`, consumers use a
`ServiceClient`. This page is for implementers of other clients and for readers of the wire.

## Discovery

`server/discover` returns the standard capabilities plus one extension entry, registered through the SDK extension
framework (SEP-2133):

```json schema=profile.v1
{
  "revision": "1",
  "profile": "svc/1",
  "mcp": "2026-07-28",
  "tool": "example-tool",
  "service_state": {"up": true, "pid": 4242},
  "subjects": [{"glob": "example://*", "attrs": {}}],
  "health_schema": "health.v1",
  "live": {"rate": 20}
}
```

It is found at `capabilities.extensions["io.github.ejlevin1.svckit/profile"]`. There is no endpoint extension, nothing
under `experimental`, and no custom JSON-RPC method. Connection data (URL, socket, token) is **not** on the wire; see
[mcp-info.md](mcp-info.md).

| id | role |
| --- | --- |
| `io.github.ejlevin1.svckit/profile` | the settings above; `revision` changes only for incompatible settings |
| `io.modelcontextprotocol/events` | live frames ([live.md](live.md)) |
| `io.github.ejlevin1.svckit/order`, `/icon`, `/sensitivity` | `_meta` keys on resources ([resources.md](resources.md)) |

Trace context travels in `_meta.traceparent`, `_meta.tracestate` and `_meta.baggage` (SEP-414).

## What a server offers

- Tools `svc.*` ([lifecycle.md](lifecycle.md)).
- Resources `svc://health`, `svc://doctor`, `svc://leases`, template `svc://ops/{id}`.
- Subject templates and live sources ([subjects.md](subjects.md), [resources.md](resources.md), [live.md](live.md)).
- Subscriptions with `subscriptions/listen` and `notifications/resources/updated`; there is no `ping`.

## Era compatibility

| client | what works |
| --- | --- |
| speaks `svc/1`, Events | everything, live frames pushed |
| MCP client without Events or Tasks | everything through tools and resources, live by reading snapshots ([compat-clients.md](compat-clients.md)) |
| contract-1.0 controller | unchanged: `svc <method> --json` |

A client that sees an unknown `revision` must not assume the settings keys it does not know.
