# Clients without Events or Tasks

Everything a service offers is reachable with tools and resources alone, so a generic MCP client works:

| need | how |
| --- | --- |
| health | read `svc://health` (`application/health+json`) |
| lifecycle | call `svc.start`, `svc.stop`, ... ; a long action returns `{"op": {"id", "uri"}}` |
| follow an operation | read `svc://ops/{id}` until `state` is terminal, or subscribe with `subscriptions/listen` |
| subjects | read `<tool>://subject/{subject}`, then `<tool>://subject/{subject}/{name}` |
| live data | read the snapshot `<tool>://live/{source}`, the tail `.../log` and `.../results`; poll, honouring `ttlMs` |

Without `subscriptions/listen` a client polls the same resources. Without Events there is no push, no cursor resume
and no `gap` marker; each snapshot is complete instead. Connection setup does not depend on any extension: run
`<tool> mcp info --json` ([mcp-info.md](mcp-info.md)) or spawn the stdio command.
