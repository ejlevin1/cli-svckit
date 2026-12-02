# Standards

What profile `svc/1` is pinned to. Official sources only; a newer version of any of these is a deliberate change.

| standard | pinned version | used for | source |
| --- | --- | --- | --- |
| Model Context Protocol | 2026-07-28 | the transport of the profile | <https://modelcontextprotocol.io/specification/2026-07-28> |
| MCP Python SDK (`mcp`) | `>=2.3,<3` | the private implementation (`cli_svckit._mcp`) | <https://github.com/modelcontextprotocol/python-sdk> |
| Events extension `io.modelcontextprotocol/events` | SEP-3415 | live frames | <https://github.com/modelcontextprotocol/modelcontextprotocol> (SEP-3415) |
| Extensions framework | SEP-2133 | the profile extension in `server/discover` | <https://github.com/modelcontextprotocol/modelcontextprotocol> (SEP-2133) |
| Trace context in `_meta` | SEP-414 | `traceparent`, `tracestate`, `baggage` | <https://github.com/modelcontextprotocol/modelcontextprotocol> (SEP-414) |
| CloudEvents | 1.0.2 | envelope of live occurrences | <https://github.com/cloudevents/spec/blob/v1.0.2/cloudevents/spec.md> |
| JSON Schema | 2020-12 | all schemas in `src/cli_svckit/schemas/` | <https://json-schema.org/draft/2020-12> |
| CTRF | 0.3.0 | `test` frames and `results` resources | <https://ctrf.io> |
| OpenTelemetry Logs data model | stable | `log` frames | <https://opentelemetry.io/docs/specs/otel/logs/data-model/> |
| OpenTelemetry GenAI semantic conventions | v0.1.0 | `message` frames | <https://opentelemetry.io/docs/specs/semconv/gen-ai/> |
| URI Template (level 1) | RFC 6570 | resource templates | <https://www.rfc-editor.org/rfc/rfc6570> |
| URI | RFC 3986 | subject URIs | <https://www.rfc-editor.org/rfc/rfc3986> |
| CSV | RFC 4180 | CSV rendering | <https://www.rfc-editor.org/rfc/rfc4180> |
| CommonMark | 0.31 | Markdown rendering | <https://spec.commonmark.org/> |
| GitHub Flavored Markdown | tables only | Markdown rendering | <https://github.github.com/gfm/> |

Not used: OTLP, MCP logging, WebSocket, CORS.

See [profile.md](profile.md) for how the pieces fit, and [compatibility.md](compatibility.md) for what this project
itself keeps stable.
