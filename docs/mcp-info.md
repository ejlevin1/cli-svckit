# `mcp info`

No connection data travels on the MCP wire. A tool answers `<tool> mcp info --json` instead:

```json schema=mcp-info.v1
{
  "schema": "svckit.mcp-info/1",
  "protocol": "2026-07-28",
  "profile": "svc/1",
  "service": {"up": true, "pid": 4242},
  "endpoint": {
    "transport": "streamable-http",
    "url": "http://127.0.0.1:49152/mcp",
    "unixSocket": null,
    "tokenFile": "~/.local/state/example-tool/mcp.token"
  },
  "stdio": ["example-tool", "svc", "mcp"]
}
```

`endpoint` is `null` unless the service is running (its recorded pid is alive). Exactly one of `url` and `unixSocket`
is normally set. `stdio` is the command that serves the profile on standard input and output.

`stdio` defaults to `[tool, "svc", "mcp"]`. When the tool is not on `PATH`, pass an absolute argv; it must have at
least three items and end with `svc`, `mcp`:

```python
Service("example-tool", version="1.0.0", stdio=["~/.local/example-tool/.venv/bin/example-tool", "svc", "mcp"])
```

`Service.stdio` is the validated tuple; `mcp info` and `SvcClient.in_process` advertise it.
`make_cli(service)` adds the command; the document is the typed `McpInfo`.

## The endpoint

The running service hosts Streamable HTTP at `/mcp`, on `127.0.0.1` or on a unix socket (mode 0600 in a 0700
directory). Guards, in this order:

| check | failure |
| --- | --- |
| `Authorization: Bearer <token>` equals the token in the 0600 token file in `service.state_dir` | 401 |
| `Origin`, when present, is `http://127.0.0.1` or `http://localhost` | 403 |
| `Host` is `127.0.0.1` or `localhost` | 421 |

No CORS headers are added and WebSocket is refused. The token file, socket and directory must belong to the current
user with mode 0600 (0700 for directories); symbolic links are refused.

## Consumer flow

1. Run `<tool> mcp info --json`.
2. If `endpoint` is present and `service.up`: check the token file (and socket) owner and mode, refusing looser
   permissions; connect over HTTP with the token.
3. Otherwise spawn the `stdio` command: health reports down, lifecycle tools still work.
4. If the HTTP connection fails, re-run `mcp info` once (the service may have restarted on a new port) before falling
   back to stdio.

`SvcClient.from_command(["example-tool"])` does this; `client.transport` and `client.fallback_reason` say what
happened.

## stdio proxy

`<tool> svc mcp` with the service up forwards stdio to the endpoint, so a plain stdio client sees the live service. With
the service down it answers locally. If the endpoint is gone at startup, it re-reads `mcp info` once and then serves
locally.
