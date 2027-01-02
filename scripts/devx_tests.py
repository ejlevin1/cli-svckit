#!/usr/bin/env python3
"""Run the pytest suite for devx managed tests: one mode flag per call, stdlib only.

The repo config now runs the suite with devx's pytest runner. This wrapper stays for builds whose `unit` step was
snapshotted before that change; remove it, with its tests, once none are left.

Modes: --all, --ids KEY..., --packages PATH..., --match RE. A case key is "<suite> > <name>". Keys listed in
DEVX_TEST_SKIP_IDS (one per line) are deselected in every mode. The report goes to DEVX_RESULTS_DIR/pytest.xml.
The exit code is pytest's.
"""

from __future__ import annotations

import argparse
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SEP = " > "
PYTEST = ["uv", "run", "--locked", "--all-extras", "pytest", "-q"]


def parse_skip_ids(text: str | None) -> list[str]:
    """Skip keys, one per line; blank lines and the trailing "+N more" line are not keys."""
    keys = []
    for line in (text or "").splitlines():
        line = line.strip()
        if line and not re.fullmatch(r"\+\d+ more", line):
            keys.append(line)
    return keys


def key_to_node_id(key: str, root: Path = ROOT) -> str | None:
    """Map "<suite> > <name>" to a pytest node id, or None when it cannot be mapped."""
    suite, sep, name = key.partition(SEP)
    suite, name = suite.strip(), name.strip()
    if not sep or not suite or not name:
        return None
    if "/" in suite or suite.endswith(".py"):
        return f"{suite}::{name}"
    parts = suite.split(".")
    for n in range(len(parts), 0, -1):
        rel = Path(*parts[:n]).with_suffix(".py")
        if (root / rel).is_file():
            return "::".join([rel.as_posix(), *parts[n:], name])
    return None


def deselect_args(keys: list[str], root: Path = ROOT) -> list[str]:
    args: list[str] = []
    for key in keys:
        node = key_to_node_id(key, root)
        if node is None:
            print(f"devx_tests: cannot map skip id, ignored: {key}", file=sys.stderr)
        else:
            args += ["--deselect", node]
    return args


def collected_ids(output: str) -> list[str]:
    return [ln.strip() for ln in output.splitlines() if "::" in ln and not ln.startswith(" ")]


def filter_match(ids: list[str], pattern: str) -> list[str]:
    rx = re.compile(pattern)
    return [i for i in ids if rx.search(i)]


def final_code(rc: int, selected: bool) -> int:
    """pytest's code, except that "nothing collected" (5) is fine when something was selected (all skipped)."""
    return 0 if rc == 5 and selected else rc


def _env() -> dict[str, str]:
    env = dict(os.environ)
    git = subprocess.run(["git", "rev-parse", "--git-dir"], cwd=ROOT, capture_output=True, check=False)
    if git.returncode != 0:
        env["SETUPTOOLS_SCM_PRETEND_VERSION_FOR_CLI_SVCKIT"] = "0.0.0"
    return env


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    g = ap.add_mutually_exclusive_group(required=True)
    g.add_argument("--all", action="store_true")
    g.add_argument("--ids", nargs="*", metavar="KEY")
    g.add_argument("--packages", nargs="*", metavar="PATH")
    g.add_argument("--match", metavar="RE")
    a = ap.parse_args(argv)

    env = _env()
    if subprocess.run(["uv", "sync", "--locked", "--all-extras"], cwd=ROOT, env=env, check=False).returncode:
        return 127
    results = Path(os.environ.get("DEVX_RESULTS_DIR") or os.environ.get("TMPDIR") or tempfile.gettempdir())
    skip = deselect_args(parse_skip_ids(os.environ.get("DEVX_TEST_SKIP_IDS")))
    base = [*PYTEST, f"--junitxml={results / 'pytest.xml'}", *skip]

    targets: list[str] = []
    if a.ids is not None:
        for key in a.ids:
            node = key_to_node_id(key)
            if node is None:
                print(f"devx_tests: cannot map id, skipped: {key}", file=sys.stderr)
            else:
                targets.append(node)
    elif a.packages is not None:
        targets = list(a.packages)
    elif a.match is not None:
        col = subprocess.run(
            [*PYTEST, "--collect-only"], cwd=ROOT, env=env, capture_output=True, text=True, check=False
        )
        if col.returncode not in (0, 5):
            sys.stderr.write(col.stdout + col.stderr)
            return col.returncode
        targets = filter_match(collected_ids(col.stdout), a.match)

    if not a.all and not targets:
        print("devx_tests: no test selected", file=sys.stderr)
        return 5
    rc = subprocess.run([*base, *targets], cwd=ROOT, env=env, check=False).returncode
    return final_code(rc, selected=bool(targets))


if __name__ == "__main__":
    sys.exit(main())
