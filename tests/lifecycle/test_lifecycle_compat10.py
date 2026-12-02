"""compat10: the contract-1.0 provider of a Service passes ``assert_conforms`` and prints frozen envelopes."""

from __future__ import annotations

import io
import json
import uuid
from collections.abc import Mapping
from typing import Any

import pytest

from cli_svckit import testing
from cli_svckit.api.service import ActionContext, Service
from cli_svckit.api.types import Action, ActionError, ActionResult, Check, Health, HealthStatus, ServiceState
from cli_svckit.compat10 import contract_provider
from cli_svckit.contract import server as contract_server
from cli_svckit.contract.envelope import METHODS, Request


def make_service(*, up: bool = True) -> Service:
    svc = Service("example-tool", version="1.2.3", state=lambda: ServiceState(up=up, pid=7 if up else None))

    @svc.health
    async def health() -> Health:
        return Health(HealthStatus.OK, ServiceState(up=up), (Check("db", HealthStatus.OK, "fine"),))

    @svc.doctor
    async def doctor(ctx: ActionContext, deep: bool) -> Health:
        return Health(HealthStatus.WARN, ServiceState(up=up), (Check("disk:root", HealthStatus.WARN, "80%"),))

    @svc.action(Action.INSTALL)
    async def install(ctx: ActionContext, args: Mapping[str, Any]) -> ActionResult:
        if args.get("scope") == "system":
            raise ActionError("requires_root", "needs root")
        return ActionResult(ok=True, data={"changed": not args.get("dry_run"), "actions": []})

    @svc.action(Action.UNINSTALL)
    async def uninstall(ctx: ActionContext, args: Mapping[str, Any]) -> ActionResult:
        return ActionResult(ok=True)

    @svc.leases
    def leases(op: str, params: Mapping[str, Any]) -> dict[str, Any]:
        if op == "prepare":
            return {"state": "ready", "op_id": params["op"]["id"], "quiesced": True, "in_flight": []}
        return {"state": "resumed", "actions": []}

    return svc


@pytest.fixture
def in_process(monkeypatch: pytest.MonkeyPatch) -> None:
    """Route ``assert_conforms`` to ``dispatch`` of the provider named by ``cmd[0]`` (no subprocess)."""
    providers: dict[str, Any] = {}

    def run_raw(cmd: list[str], method: str, params: dict[str, Any], timeout_s: float) -> Any:
        req = Request(method=method, params=params, id=uuid.uuid4().hex, caller={"tool": "t"})
        line, rc = contract_server.dispatch(providers[cmd[0]], method, req.to_json())
        return req.id, rc, line + "\n", ""

    monkeypatch.setattr(testing, "_run_raw", run_raw)
    monkeypatch.setattr(testing, "_providers", providers, raising=False)


def conform(provider: object, **kw: Any) -> testing.ConformanceReport:
    testing._providers["p"] = provider  # type: ignore[attr-defined]
    return testing.assert_conforms(["p"], **kw)


@pytest.mark.usefixtures("in_process")
def test_provider_passes_assert_conforms() -> None:
    report = conform(contract_provider(make_service()))
    assert report.ok
    assert set(report.methods) == {"health", "doctor", "install", "uninstall", "prepare", "complete"}


@pytest.mark.usefixtures("in_process")
def test_every_method_conforms_singly() -> None:
    provider = contract_provider(make_service())
    for method in ("health", "doctor", "install", "uninstall", "prepare", "complete"):
        assert conform(provider, methods=[method]).ok, method


@pytest.mark.usefixtures("in_process")
def test_minimal_service_declares_only_what_it_can() -> None:
    provider = contract_provider(Service("example-tool", version="1"))
    assert contract_server.implemented_methods(provider) == ["describe", "health"]
    assert conform(provider).ok


@pytest.mark.usefixtures("in_process")
def test_service_down_is_a_failed_health_not_an_error() -> None:
    line, rc = contract_server.dispatch(contract_provider(make_service(up=False)), "health", "")
    doc = json.loads(line)
    assert doc["ok"] is True and doc["result"]["status"] == "fail" and doc["result"]["live"] is False
    assert rc == 1


def test_action_error_maps_to_contract_error() -> None:
    req = Request(method="install", params={"dry_run": False, "confirm": True, "scope": "system"}, id="r1")
    line, rc = contract_server.dispatch(contract_provider(make_service()), "install", req.to_json())
    doc = json.loads(line)
    assert doc["ok"] is False and doc["error"]["code"] == "requires_root"
    assert rc == 1


def test_run_prints_one_frozen_envelope_line() -> None:
    out = io.StringIO()
    rc = contract_server.run(contract_provider(make_service()), ["health", "--json"], stdin=io.StringIO(""), stdout=out)
    lines = out.getvalue().strip().splitlines()
    assert rc == 0 and len(lines) == 1
    doc = json.loads(lines[0])
    assert set(doc) >= {"ok", "result"} and doc["result"]["checks"] == {"db": [{"status": "pass", "output": "fine"}]}
    assert doc["result"]["version"] == "1.2.3"


def test_provider_methods_are_contract_methods() -> None:
    assert set(contract_server.implemented_methods(contract_provider(make_service()))) <= set(METHODS)
