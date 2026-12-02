"""Conformance kit for profile ``svc/1``: check a provider in-process or as a real process; fakes for consumers.

``check_service(service)`` is fast (in-memory transport). ``check_command(["example-tool", "svc", "mcp"])`` runs
the real command over stdio and, when ``mcp info`` reports an endpoint, over HTTP. Both return a :class:`Report`
of :class:`CheckResult`. Command line: ``python -m cli_svckit.conformance check [--in-process module:attr] [--json]
[-- <tool> svc mcp]``.
"""

from __future__ import annotations

from cli_svckit.conformance._core import Options
from cli_svckit.conformance.report import CheckResult, Report
from cli_svckit.conformance.runner import acheck_command, acheck_service, check_command, check_service

__all__ = [
    "CheckResult",
    "Options",
    "Report",
    "acheck_command",
    "acheck_service",
    "check_command",
    "check_service",
]
