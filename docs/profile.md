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

## Domain tools and scopes

Since 0.3 a provider may register typed *domain tools* next to the lifecycle `svc.*` tools. They exist only when the
provider registers them; a 0.2 provider, client or kit sees no change.

- **Naming.** A domain tool is `<tool>.<segment>[.<segment>...]`, where `<tool>` is the profile's `tool` and every
  segment matches `[a-z][a-z0-9_-]*` (whole name at most 128 characters). The first segment `svc` is reserved for the
  lifecycle tools, so a service whose `tool` is `svc` cannot have domain tools.
- **Tool entries** carry the usual annotations plus `_meta` keys `io.github.ejlevin1.svckit/long`
  (`sync`, `progress` or `handle`) and `io.github.ejlevin1.svckit/audience` (`reader` or `operator`). A `reader` tool
  is `readOnlyHint: true` and `destructiveHint: false`.
- **Scopes.** The HTTP endpoint tells two bearer tokens apart. The reader token is `mcp.token` (unchanged, advertised
  by `mcp info`). The operator token is `mcp.operator.token` in the same state directory (0600, random), created only
  when the service has at least one operator tool; it is advertised nowhere, a consumer opts in by passing its path.
  Under `reader`, operator tools are absent from `tools/list` and calling one answers exactly like calling an unknown
  tool. The `svc.*` tools are the same under both scopes.
- **The stdio shim** (`svc mcp`) never serves domain tools and carries no `tools` settings key.
- **Ops.** A `handle` tool returns an op handle; its op document (`svc://ops/{id}`, schema `op.v1`) has
  `"action": "tool"` and `"tool": "<name>"`. Lifecycle op documents have no `tool` key.
- **Settings.** The optional `tools` key of the profile settings (`namespace`, `audiences`) is present exactly when
  the provider has domain tools:

```json schema=profile.v1
{
  "revision": "1",
  "profile": "svc/1",
  "mcp": "2026-07-28",
  "tool": "example-tool",
  "service_state": {"up": true, "pid": 4242},
  "subjects": [],
  "health_schema": "health.v1",
  "live": {},
  "tools": {"namespace": "example-tool.", "audiences": ["reader", "operator"]}
}
```

`revision` stays `"1"` on purpose: `profile.v1.json` pins it, 0.2 clients and kits validate against it, and the
revision changes only for incompatible settings. Adding an optional key is compatible; a client that does not know
`tools` ignores it, and the key is the marker that tells 0.3 clients domain tools may exist.

## Era compatibility

| client | what works |
| --- | --- |
| speaks `svc/1`, Events | everything, live frames pushed |
| MCP client without Events or Tasks | everything through tools and resources, live by reading snapshots ([compat-clients.md](compat-clients.md)) |
| contract-1.0 controller | unchanged: `svc <method> --json` |

A client that sees an unknown `revision` must not assume the settings keys it does not know.
