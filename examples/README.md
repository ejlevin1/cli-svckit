# Examples

## `toy_participant.py`

A complete participant written with the standard library and `cli_svckit` only.

```sh
# Contract entry point (request JSON on stdin, one JSON line out)
echo '{}' | python toy_participant.py svc describe --json

# Daemon: watches a lease directory and logs events
python toy_participant.py daemon --lease-dir /tmp/example-leases --state /tmp/example-state
```

- `svc describe|health|prepare|complete` implement the contract. The tool declares coordination kinds
  `service.*` and `x-example.*` for the service `example-svc`, and `watches_lease: true`.
- `prepare` answers `busy` (exit code 3) while a file named `busy` exists in the state directory, otherwise `ready`.
  The state directory comes from `--state`, then `$EXAMPLE_TOY_STATE`, then a folder in the system temp dir.
- `daemon` runs a `LeaseWatcher` feeding a `Quiescer` and appends lines such as
  `{"event": "prepare", "op_id": "op-20250101T000000-ab12", "t": 1735689600.0}` to `<state>/events.jsonl`
  (`event` is `prepare` or `complete`). Set `SVCKIT_WATCH_BACKEND` to `auto`, `kqueue`, `inotify` or `poll`.

Check any participant against the contract in a test:

```python
from cli_svckit.testing import assert_conforms


def test_my_tool_conforms():
    assert_conforms(["python", "toy_participant.py"])
```

## `example_provider.py` and `example_consumer.py` (profile `svc/1`)

`example_provider.py` is `example-tool`, a fake service built only from the public API (`cli_svckit.api`, `cli_svckit.live`).
`example_consumer.py` is a client built only on `SvcClient`, `Relay` and `render_decision`.

```sh
# Provider (state lives in --state-dir, default: a fresh temp dir)
python example_provider.py --state-dir /tmp/example-state mcp info --json
python example_provider.py --state-dir /tmp/example-state svc health --json
python example_provider.py --state-dir /tmp/example-state svc mcp        # stdio server
python example_provider.py --state-dir /tmp/example-state serve [--unix] # host the endpoint in the foreground

# Consumer: everything in one process, or against a tool command
python example_consumer.py --in-process
python example_consumer.py -- python example_provider.py --state-dir /tmp/example-state
```

- The `start` action runs a background task that hosts the local endpoint (loopback port or unix socket, bearer token in
  the state dir) for as long as the `svc mcp` process lives; `stop` and `restart` return an operation handle. While
  the service is down, `health` reports it and the lifecycle actions still work.
- Subjects `example-app://workspace-1/*` have `summary.md` (Markdown), `failures.csv` (CSV) and `chart.png` (a tiny PNG
  built in code), and a live source `job` that emits every frame type: status, progress, event, gap, log, test, message.
- The consumer prints the sections `== health ==`, `== index ==`, `== resources ==` (each with its `render_decision`)
  and `== job ==` (the SSE lines of the `job` source, followed through a `Relay`).
- `mcp info` names the stdio command `example-tool svc mcp`: to let `SvcClient.from_command(["example-tool"])` connect,
  put an `example-tool` wrapper that runs the provider on your `PATH`.

Run the conformance kit against the provider:

```sh
python -m cli_svckit.conformance check -- python example_provider.py --state-dir /tmp/example-state svc mcp
```

In tests: `check_service(build_service(state_dir=tmp_path))` runs it in process (`tests/examples`); the real-process
variants are marked `integration` (`pytest -m integration`).
