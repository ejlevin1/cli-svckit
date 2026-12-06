# Live frames

Live data uses the Events extension `io.modelcontextprotocol/events` (SEP-3415). The Python SDK has no Events support
yet, so cli-svckit implements server and client behind one adapter (`cli_svckit._mcp.events.adapter`); the SDK's own
implementation can replace it without a change to the typed API.

## Events

Methods: `events/list`, `events/stream`, `events/poll`. Notifications: `notifications/events/active`, `event`,
`heartbeat`, `error`, `terminated`. An occurrence is `{eventId, name, timestamp, data, cursor}`; cursors are opaque and
resume a stream after the last event seen. A gap in the stream sets `truncated`. Heartbeats keep idle streams alive.
Over stdio, notifications are multiplexed by `_meta["io.modelcontextprotocol/subscriptionId"]`, and `events/stream`
does not count against concurrent-request caps.

| event type | arguments |
| --- | --- |
| `svckit.live.frame` | `{source, frames?}` (`frames` filters the frame types) |
| `svckit.subject.sources` | `{subject}` or `{pattern}`: sources of a subject appearing or ending |

## Occurrence data: CloudEvents 1.0

`data` of a `svckit.live.frame` occurrence is a CloudEvents 1.0.2 structured JSON object with `type`
`dev.svckit.live.<frame>`:

```json
{
  "specversion": "1.0",
  "id": "7",
  "source": "build-1",
  "type": "dev.svckit.live.status",
  "time": "2026-12-01T12:00:00Z",
  "datacontenttype": "application/json",
  "data": {"state": "running", "message": "2 workers"},
  "traceparent": "00-0af7651916cd43dd8448eb211c80319c-b7ad6b7169203331-01"
}
```

`cli_svckit.live.to_cloudevent` and `from_cloudevent` convert; `traceparent` is the CloudEvents distributed-tracing
extension.

## Frames

| frame | `data` |
| --- | --- |
| `status` | `{state, message?}` (`frame-status.v1`) |
| `progress` | `{done, total?, message?}` (`frame-progress.v1`) |
| `event` | `{name, data?}` (`frame-event.v1`) |
| `gap` | `{dropped, reason}` (`frame-gap.v1`): frames were lost |
| `log` | batch of OpenTelemetry Logs data-model records |
| `test` | CTRF 0.3.0 test objects |
| `message` | OpenTelemetry GenAI semantic-convention (v0.1.0) messages |

Unknown frame types pass through as raw JSON. A frame is at most 64 KiB. There is no OTLP transport and no MCP logging
channel: logs are frames. Builders and validators are in `cli_svckit.live` (`status`, `progress`, `event`, `gap`, `log`,
`tests`, `message`, `validate`, `redact`).

```json schema=frame-gap.v1
{"type": "gap", "id": "4", "time": 1795000003.0, "data": {"dropped": 12, "reason": "buffer full"}}
```

## Replay on subscribe

A new subscriber normally starts at "now" and sees nothing until the next frame. `client.live(source,
replay="buffer")` first delivers the frames the provider's `Source` still buffers (a `gap` frame first when older
ones were dropped), then follows live. The buffer is taken and the listener attached under one lock, so a concurrent
`emit` is neither lost nor doubled. A resume cursor wins over `replay`. The option travels in the `events/stream`
arguments (`replay: "buffer"`); a server that does not know it behaves as `"none"`. `fanout.Relay(...,
upstream_replay="buffer")` uses it whenever it opens a new upstream, so the first subscriber of a fresh upstream gets
the buffer; later joiners get the relay's own replay.

## Sources start on demand

A `Source` does expensive work only while someone listens: `on_first` runs when the first subscriber attaches and
`on_last` after the last leaves. Fan one source out to many readers with `cli_svckit.fanout.Relay` (50 subscribers
share one upstream stream; it also encodes Server-Sent Events). Pressure handling is in [overload.md](overload.md).
