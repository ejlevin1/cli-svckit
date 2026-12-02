"""``python -m cli_svckit.conformance check [--in-process module:attr] [--json] [-- <tool> svc mcp]``."""

from __future__ import annotations

import argparse
import importlib
import json
import sys
from collections.abc import Sequence

from cli_svckit.api.service import Service
from cli_svckit.conformance._core import Options
from cli_svckit.conformance.report import Report
from cli_svckit.conformance.runner import check_command, check_service


def load_service(spec: str) -> Service:
    """``module:attr`` -> a Service (``attr`` may be a Service or a zero-argument callable returning one)."""
    module, sep, attr = spec.partition(":")
    if not sep or not module or not attr:
        raise ValueError(f"expected module:attr, got {spec!r}")
    obj = getattr(importlib.import_module(module), attr)
    service = obj() if callable(obj) and not isinstance(obj, Service) else obj
    if not isinstance(service, Service):
        raise ValueError(f"{spec} is not a Service")
    return service


def main(argv: Sequence[str] | None = None) -> int:
    """Run the kit; exit 0 when every check passed, 1 when one failed, 2 on a usage error."""
    args = list(sys.argv[1:] if argv is None else argv)
    command: list[str] = []
    if "--" in args:
        at = args.index("--")
        args, command = args[:at], args[at + 1 :]
    parser = argparse.ArgumentParser(prog="python -m cli_svckit.conformance")
    sub = parser.add_subparsers(dest="cmd", required=True)
    check = sub.add_parser("check", help="check a provider of profile svc/1")
    check.add_argument("--in-process", metavar="module:attr", help="check this Service in-process (fast)")
    check.add_argument(
        "--only", action="append", default=[], metavar="PREFIX", help="run only checks with this id prefix"
    )
    check.add_argument(
        "--allow-actions",
        action="store_true",
        help="real-process runs: also call start/stop/restart (stops a live service, starts a down one; "
        "use on a throwaway instance only)",
    )
    check.add_argument("--json", action="store_true", help="print the report as JSON")
    ns = parser.parse_args(args)
    if ns.in_process is None and not command:
        parser.error("give --in-process module:attr or `-- <tool> svc mcp`")
    opts = (
        Options(only=tuple(ns.only))
        if ns.in_process
        else Options(timeout_s=30, only=tuple(ns.only), allow_actions=ns.allow_actions)
    )
    try:
        report: Report = (
            check_service(load_service(ns.in_process), options=opts)
            if ns.in_process
            else check_command(command, options=opts)
        )
    except (ValueError, ImportError, AttributeError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    print(json.dumps(report.to_json(), indent=2) if ns.json else report.render())
    return 0 if report.ok else 1


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
