# Changelog

All notable changes to this project are documented here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/) and the project uses semantic versioning.

## [Unreleased]

## [0.3.5] - 2026-12-06
- Added: `SvcClient.live(replay="buffer")` and `Relay(upstream_replay="buffer")` deliver the frames a source already buffered before following it live; `SourceInfo.status` carries a source's newest status in the index and the sources event; `SvcClient.watch_subject()` and `SubjectRouter.watch()` yield update signals (index, resource, sources) for a subject; the library announces source add/end/prune as subject index updates (#9) (devx build `svkupd`, ejlevin1/cli-svckit#9).
- Fixed: `SubjectRouter.index` retrieves every provider task's exception (no more "Task exception was never retrieved").
- feat(consumer): `SvcClient.live(source, replay="buffer")` replays the frames a source still buffers on subscribe, then follows live without loss or duplicates; `fanout.Relay(upstream_replay="buffer")` does the same for each new upstream.
- feat(api): `SourceInfo.status` (`SourceStatus`: state/text/time) carries the newest status frame, optional in `index.v1`; `Service.source`, `Source.end` and `Service.remove_source` call `notify_updated` for the source's subjects (source-list changes).
- feat(consumer): `SvcClient.watch_subject` yields `SubjectUpdate` signals (`index`, `resource`, `sources`); `fanout.SubjectRouter.watch` merges them across providers.
- fix(fanout): `SubjectRouter.index` retrieves every provider task's exception; a failing provider still lands in `errors`.
- feat(conformance): `live.replay-buffer` and `subjects.source-status` checks.
- docs: replay, source status and subject watching in `docs/` and the README.

## [0.3.4] - 2026-12-06
- Devcontainer runs the full suite: procps and venv mount point (devx build `svkdc2`).

## [0.3.3] - 2026-12-06
- Pinned devcontainer for the cli-svckit test suite (devx build `svkdc`).

## [0.3.1] - 2026-12-03

### Fixed
- `events/stream` (and every `events/*` request) now carries the MCP per-request `_meta` envelope, so an MCP
  2026-07-28 server no longer rejects it with -32602 (#6).

## [0.3.0] - 2026-12-02

### Added
- `Service.tool(...)`: providers register typed, namespaced domain tools (`<tool>.*`, for example
  `example-tool.status`) next to the lifecycle tools. The `svc.*` namespace is reserved. A handler may take a
  `ToolContext` with the caller's scope and peer credentials.
- Token scopes: the endpoint tells a `reader` token from an `operator` token. The operator token lives in
  `mcp.operator.token` and is never advertised in `mcp info`. Domain tools are filtered by scope.
- The stdio shim (`svc mcp`) never serves domain tools.
- `SvcClient.from_info`, `SvcClient.list_tools` and `SvcClient.call_tool`, and the typed `ToolClient` protocol.
- `OpStore` lookup hook and `Service.op_lookup`: a function that resolves op ids the store does not hold.
- Conformance checks `tools.domain-namespaced`, `tools.reader-scope`, `tools.shim-no-domain` and `ops.tool-doc`.
- A 0.2-client compatibility test with goldens of the 0.2 surfaces (`tests/compat/svc1-0.2`).

### Changed
- `OpHandle.action` may be `None` for an op started by a domain tool (then `tool` is set). `op.v1` adds the action
  value `"tool"` and an optional `tool` key. Lifecycle op docs are unchanged.
- The profile `revision` stays `"1"`. The optional settings key `tools` marks a 0.3 server.

### Rollback
- Pin `cli-svckit<0.3`. The only new file is `mcp.operator.token`, which 0.2 ignores.

## [0.2.1] - 2026-12-02

### Added
- `Service.notify_updated(subject, name=None)`: thread-safe, non-blocking "resource updated" call for a subject
  resource (or its index); a no-op while no server runs. `SvcClient.watch_resource(subject, name=None)` yields the
  resource now and after each update.
- `Service(stdio=[...])` advertises a custom (for example absolute) stdio argv in `mcp info`; the conformance
  `mcp-info.shape` check accepts any argv ending in `svc mcp`.
- Conformance check `subjects.encoded`: subjects with `/`, `:` and a literal `%2F` round-trip; it catches a server
  that decodes twice.

### Fixed
- A registered `subject_index` handler now scopes the `sources` of the index resource and of the
  `svckit.subject.sources` event; unknown source ids are dropped. Without a handler all sources are listed.
- `SvcClient.index` / `SvcClient.read` percent-encode the subject (and name) in the resource URI, so subjects with
  `/` and `:` resolve (ejlevin1/cli-svckit#5).
- A provider serves every subject its glob matches; pattern attributes are routing filters only.
  `match_subject(uri, patterns)` without `attrs` is glob-only; with `attrs` it is unchanged.

### Rollback
- Pin `cli-svckit==0.2.0`; nothing persisted changes.

## [0.2.0] - 2026-12-01

### Added
- Profile `svc/1`: cli-svckit as an MCP server profile, with a plain, fully typed Python API (`api`, `consumer`,
  `fanout`, `live`, `subjects`, `conformance`); the MCP protocol stays private in `cli_svckit._mcp`.
- MCP server, the `svc mcp` command and `mcp info --json`, plus an HTTP host.
- Events runtime and live frames, subjects and resources, and operation handles.
- Consumer client, relay and router.
- Conformance kit, examples and documentation for the profile.
- Package versions come from git tags (hatch-vcs).
- Conventional Commits checks: a commit-msg hook and a pull-request workflow. Git hooks now run through lefthook
  and `.githooks/` is removed.
- commitizen configuration to compute the next version and the changelog.
- Release workflow that publishes `vX.Y.Z` tags to PyPI with Trusted Publishing.

### Changed
- Core dependencies are now `mcp>=2.3,<3` and `typer>=0.12`; the `typer` extra is kept as an alias.
- Contract 1.0 (`svc <method> --json`) is unchanged.
- `__version__` is read from the installed package metadata.

### Rollback
- To go back, pin `cli-svckit<0.2`; 0.1.x has no dependencies and ignores the new profile.

## [0.1.2] - 2026-12-01

### Added

- Release workflow: tags `vX.Y.Z` publish to PyPI with Trusted Publishing (OIDC, no stored tokens); the tag must match the package version.

## [0.1.1]

### Added
- Compatibility checks: a Griffe check of the public Python API against the previous release, schema and
  lease-format compatibility tests (hypothesis-jsonschema against the frozen 1.0 schemas) and a cross-version run in CI.
- Documented compatibility policy (`docs/compatibility.md`).

### Fixed
- Contract doc examples now use the operation kinds the library and its consumers use.

## [0.1.0]

### Added
- Contract envelope (`cli_svckit.contract.envelope`): versioned JSON request/response types, error codes, exit codes,
  secret redaction, operation records, glob matching and bundled JSON schemas for every method.
- Contract client (`Participant`, `CallResult`, `negotiate`): runs a participant's `svc <method> --json` command with a
  timeout and a fail-open or fail-closed policy, and negotiates the contract version.
- Contract server (`dispatch`, `run`): lets a tool answer contract calls from a simple provider object.
- Participant discovery (`participants_from_registry`): builds participants from a registry table.
- Lease directory (`LeaseDir`, `Lease`): a durable on-disk record of each restart or update operation, with phases,
  expiry of stale leases and tombstones for finished operations.
- Participant side (`Interest`, `active_ops`, `Quiescer`): daemons learn which operations affect them, quiesce once on
  prepare, resume once on completion, and catch up after a restart.
- Lease watcher (`LeaseWatcher`): notices lease directory changes using kqueue, inotify or polling.
- Controller (`Operation`): coordinates participants through prepare, running and complete phases.
- Health and doctor helpers (`HealthResult`, `run_checks`) plus a Typer/argparse CLI wiring for the contract.
