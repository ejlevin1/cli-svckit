# svc/1 goldens of cli-svckit 0.2.1

What a 0.2 client sees of the reference provider (`cli_svckit.conformance.reference.build_reference(up=True)`),
recorded from the tag `v0.2.1`. Release 0.3.0 only adds to it (domain tools, the optional `tools` settings key), so
`tests/test_compat_02_client.py` requires the current reference to equal these files on every 0.2 surface.

| file | surface |
| --- | --- |
| `tools.json` | the `svc.*` entries of `tools/list` (domain tools are filtered out) |
| `resources.json`, `templates.json` | `resources/list`, `resources/templates/list` |
| `settings.json` | the profile extension in the server capabilities (`io.github.ejlevin1.svckit/profile`) |
| `op_stop.json`, `op_restart.json` | the op document of a STOP and a RESTART (op ids normalised to `op-<id>`) |
| `mcp_info.json` | the `mcp info --json` document (pid normalised to 4242) |

Never edit these by hand. To re-record (only when a 0.2 surface changes on purpose):

```sh
git worktree add "$TMPDIR/v021" v0.2.1
(cd "$TMPDIR/v021" && uv run --all-extras python <repo>/tests/compat/svc1-0.2/dump_surfaces.py <repo>/tests/compat/svc1-0.2)
git worktree remove --force "$TMPDIR/v021"
```

`dump_surfaces.py` runs on any tree: the test imports it to measure the current reference the same way. The files are
synthetic library output (an in-process fake); nothing was captured from a real machine.
