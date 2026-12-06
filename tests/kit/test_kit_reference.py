"""The kit on the reference provider (in-process), its report types and CLI."""

from __future__ import annotations

import json

import pytest

from cli_svckit.conformance import CheckResult, Options, Report, acheck_service, check_service
from cli_svckit.conformance.__main__ import load_service, main
from cli_svckit.conformance.reference import build_reference

TOOLS_IDS = [
    "tools.schemas",
    "tools.annotations",
    "tools.domain-namespaced",
    "tools.reader-scope",
    "tools.shim-no-domain",
]

EXPECTED_IDS = {
    "discover.profile-extension",
    "discover.no-experimental",
    "discover.no-endpoint-extension",
    "tools.schemas",
    "tools.annotations",
    "tools.domain-namespaced",
    "tools.reader-scope",
    "tools.shim-no-domain",
    "ops.tool-doc",
    "resources.health",
    "resources.doctor-leases",
    "resources.listen-updates",
    "resources.templates",
    "resources.index-read",
    "subjects.patterns",
    "subjects.encoded",
    "subjects.unknown-fast",
    "subjects.no-provider-reads",
    "ops.progress",
    "ops.handle",
    "plain-client",
    "service-down",
    "mcp-info.schema",
    "endpoint.wrong-token-401",
    "endpoint.bad-origin-403",
    "endpoint.no-cors",
    "endpoint.loose-token-file-refused",
    "contract-1.0.describe",
    "contract-1.0.health",
    "events.list",
    "events.stream",
    "events.ordering",
    "events.resume",
    "events.heartbeat",
    "events.poll",
    "events.multiplex",
    "events.terminated",
    "events.rate-caps",
    "events.control-latency",
    "events.truncated-gap",
    "live.replay-buffer",
    "subjects.source-status",
}


async def test_reference_passes_every_check_in_process() -> None:
    report = await acheck_service(build_reference(up=True), options=Options(flood_s=0.3))
    assert report.ok, report.render()
    assert EXPECTED_IDS <= {r.id for r in report}
    assert [r.id for r in report if r.skipped] == []


async def test_down_provider_still_passes_and_checks_service_down() -> None:
    report = await acheck_service(build_reference(up=False), options=Options(only=("service-down", "discover")))
    assert report.ok, report.render()
    down = report.get("service-down")
    assert down is not None and not down.skipped


async def test_up_provider_gets_a_downed_copy_checked() -> None:
    report = await acheck_service(build_reference(up=True), options=Options(only=("service-down",)))
    result = report.get("service-down")
    assert report.ok and result is not None and not result.skipped, report.render()


async def test_only_filters_by_prefix() -> None:
    report = await acheck_service(build_reference(up=True), options=Options(only=("tools.",)))
    assert [r.id for r in report] == TOOLS_IDS


def test_check_service_is_synchronous() -> None:
    report = check_service(build_reference(up=True), options=Options(only=("discover.",)))
    assert report.ok and len(report.results) == 3


def test_report_helpers() -> None:
    rep = Report((CheckResult("a", True), CheckResult("b", False, "boom"), CheckResult("c", True, "skipped: no")), "t")
    assert not rep.ok and rep.failed_ids() == ["b"] and rep.get("zz") is None
    assert rep.to_json()["ok"] is False
    text = rep.render()
    assert "FAIL b: boom" in text and "SKIP c" in text and "2/3 checks ok, 1 FAILED" in text
    merged = rep.merge(Report((CheckResult("d", True),)), prefix="x:")
    assert merged.get("x:d") is not None


def test_cli_in_process_json(capsys: pytest.CaptureFixture[str]) -> None:
    code = main(
        ["check", "--in-process", "cli_svckit.conformance.reference:build_reference", "--only", "tools.", "--json"]
    )
    doc = json.loads(capsys.readouterr().out)
    assert code == 0 and doc["ok"] is True
    assert [r["id"] for r in doc["results"]] == TOOLS_IDS


def test_cli_usage_errors() -> None:
    assert main(["check", "--in-process", "nonsense"]) == 2
    assert main(["check", "--in-process", "cli_svckit.conformance.reference:TOOL"]) == 2
    with pytest.raises(SystemExit) as exc:
        main(["check"])
    assert exc.value.code == 2


def test_load_service_accepts_factory() -> None:
    assert load_service("cli_svckit.conformance.reference:build_reference").tool == "example-tool"


async def test_real_process_checks_make_no_mutating_call_by_default() -> None:
    """Without allow_actions, a service-less Target (a real process) never calls start/stop/restart."""
    from cli_svckit.api.types import Action
    from cli_svckit.conformance._core import Skip, Target
    from cli_svckit.conformance.provider import ops_handle, ops_progress, plain_client, service_down
    from cli_svckit.consumer import SvcClient

    service = build_reference()
    client = SvcClient.in_process(service)
    calls: list[Action] = []
    real_call = client.call

    async def counting(action: Action, *a: object, **kw: object) -> object:
        calls.append(action)
        return await real_call(action, *a, **kw)  # type: ignore[arg-type]

    client.call = counting  # type: ignore[method-assign]
    try:
        for opts, allowed in ((Options(), False), (Options(allow_actions=True), True)):
            calls.clear()
            t = Target(client, "memory", opts)  # no service: behaves like a real process
            if not allowed:
                with pytest.raises(Skip):
                    await ops_handle(t)
            await ops_progress(t)
            await plain_client(t)
            try:
                await service_down(t)
            except Skip:
                pass
            mutating = {Action.START, Action.STOP, Action.RESTART} & set(calls)
            assert bool(mutating) is allowed, (allowed, calls)
    finally:
        await client.aclose()


def test_cli_allow_actions_flag_is_wired(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[Options] = []

    def fake(argv: object, *, options: Options) -> Report:
        seen.append(options)
        return Report((CheckResult("x", True, ""),), "t")

    monkeypatch.setattr("cli_svckit.conformance.__main__.check_command", fake)
    assert main(["check", "--", "tool", "svc", "mcp"]) == 0
    assert main(["check", "--allow-actions", "--", "tool", "svc", "mcp"]) == 0
    assert [o.allow_actions for o in seen] == [False, True]


async def test_missing_tool_reports_a_failing_check_not_a_traceback() -> None:
    from cli_svckit.conformance import acheck_command

    report = await acheck_command(["/nonexistent/example-tool", "svc", "mcp"])
    assert not report.ok
    assert report.results[0].id == "mcp-info.schema"
