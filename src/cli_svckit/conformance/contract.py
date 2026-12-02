"""Contract-1.0 wrappers: the service's ``svc <method> --json`` commands still conform (``assert_conforms``)."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Sequence
from typing import Any

from cli_svckit.api.service import Service
from cli_svckit.conformance._core import Fail, Skip, Target, expect
from cli_svckit.conformance.report import CheckResult

CONTRACT = "contract-1.0"


def _invoke(service: Service, method: str, params: dict[str, Any]) -> dict[str, Any]:
    from typer.testing import CliRunner

    from cli_svckit.compat10 import contract_provider
    from cli_svckit.contract.typer_cli import make_svc_app

    app = make_svc_app(contract_provider(service))
    request = json.dumps({"svckit": "1.0", "id": "kit-1", "method": method, "params": params})
    out = CliRunner().invoke(app, [method, "--json"], input=request)
    lines = [ln for ln in out.stdout.splitlines() if ln.strip() and ln.lstrip().startswith("{")]
    expect(lines, f"svc {method} --json printed nothing (exit {out.exit_code})")
    doc = json.loads(lines[-1])
    expect(isinstance(doc, dict) and doc.get("svckit") == "1.0", f"svc {method}: not a contract-1.0 envelope")
    expect(doc.get("id") == "kit-1", f"svc {method}: response id does not echo the request")
    return doc  # type: ignore[no-any-return]


async def contract_describe(t: Target) -> str:
    assert t.service is not None
    doc = await asyncio.to_thread(_invoke, t.service, "describe", {})
    expect(doc.get("ok") is True, f"describe failed: {doc.get('error')}")
    methods = doc["result"].get("methods", [])
    expect("describe" in methods, "describe: methods must include 'describe'")
    return f"methods {methods}"


async def contract_health(t: Target) -> str:
    assert t.service is not None
    doc = await asyncio.to_thread(_invoke, t.service, "health", {})
    expect(doc.get("ok") is True, f"health failed: {doc.get('error')}")
    expect("status" in doc["result"], "health: result has no status")
    return str(doc["result"]["status"])


async def contract_in_process(t: Target) -> list[CheckResult]:
    from cli_svckit.conformance._core import run_checks

    if t.service is None:
        raise Skip("needs an in-process provider")
    return await run_checks([(f"{CONTRACT}.describe", contract_describe), (f"{CONTRACT}.health", contract_health)], t)


async def contract_command(argv: Sequence[str], timeout_s: float = 60) -> CheckResult:
    """``testing.assert_conforms`` against the real command (``argv`` = the tool, without ``svc``)."""
    from cli_svckit.testing import assert_conforms

    cid = f"{CONTRACT}.assert-conforms"
    try:
        report = await asyncio.to_thread(assert_conforms, list(argv), timeout_s=timeout_s)
    except AssertionError as exc:
        return CheckResult(cid, False, str(exc).strip().splitlines()[0][:300] if str(exc).strip() else "violations")
    except Exception as exc:
        return CheckResult(cid, False, f"{type(exc).__name__}: {exc}")
    return CheckResult(cid, bool(report.ok), f"methods {sorted(report.methods)}")


__all__ = ["Fail", "contract_command", "contract_in_process"]
