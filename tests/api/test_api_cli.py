"""make_cli: help, the exit-2 path for join modules that are missing, and the happy path with fake join modules."""

import json
import sys
import types

import pytest
from typer.testing import CliRunner

from cli_svckit.api import types as t
from cli_svckit.api.cli import make_cli
from cli_svckit.api.service import Service
from cli_svckit.contract.envelope import METHODS

runner = CliRunner()


def _svc():
    return Service("example-tool", version="1.0", title="Example tool")


@pytest.fixture
def missing_joins(monkeypatch):
    for name in ("cli_svckit.compat10", "cli_svckit._mcp.server", "cli_svckit._mcp.info"):
        monkeypatch.setitem(sys.modules, name, None)


class _Provider:
    def describe(self, params):
        return {"tool": {"name": "example-tool", "version": "1.0"}}

    def health(self, params):
        return {"status": "pass", "live": True, "ready": True, "checks": {}}


@pytest.fixture
def fake_joins(monkeypatch):
    compat = types.ModuleType("cli_svckit.compat10")
    compat.contract_provider = lambda service: _Provider()
    server = types.ModuleType("cli_svckit._mcp.server")
    server.run_stdio = lambda service: 0 if service.tool == "example-tool" else 1
    info = types.ModuleType("cli_svckit._mcp.info")
    info.info_document = lambda service: t.McpInfo(
        t.PROTOCOL_VERSION,
        t.PROFILE,
        service.service_state(),
        None,
        (service.tool, "svc", "mcp"),
    )
    for mod in (compat, server, info):
        monkeypatch.setitem(sys.modules, mod.__name__, mod)


def test_help_lists_groups(missing_joins):
    app = make_cli(_svc())
    res = runner.invoke(app, ["--help"])
    assert res.exit_code == 0 and "svc" in res.output and "mcp" in res.output and "Example tool" in res.output
    res = runner.invoke(app, ["mcp", "--help"])
    assert res.exit_code == 0 and "info" in res.output
    res = runner.invoke(app, ["svc", "--help"])
    assert res.exit_code == 0 and "mcp" in res.output and all(m in res.output for m in METHODS)


def test_missing_join_modules_exit_2(missing_joins):
    app = make_cli(_svc())
    for argv, module in [
        (["svc", "health", "--help"], None),
        (["svc", "health"], "cli_svckit.compat10"),
        (["svc", "mcp"], "cli_svckit._mcp.server"),
        (["mcp", "info", "--json"], "cli_svckit._mcp.info"),
    ]:
        res = runner.invoke(app, argv)
        if module is None:
            assert res.exit_code == 0
            continue
        assert res.exit_code == 2, (argv, res.output)
        assert module in res.output and "not available in this build" in res.output


def test_with_join_modules(fake_joins):
    app = make_cli(_svc())
    res = runner.invoke(app, ["mcp", "info", "--json"])
    assert res.exit_code == 0, res.output
    doc = json.loads(res.output.strip().splitlines()[-1])
    assert doc["schema"] == "svckit.mcp-info/1" and doc["stdio"] == ["example-tool", "svc", "mcp"]
    assert t.McpInfo.from_json(doc).service == t.ServiceState(False, None)
    res = runner.invoke(app, ["mcp", "info"])
    assert res.exit_code == 0 and "down" in res.output and "example-tool svc mcp" in res.output
    assert runner.invoke(app, ["svc", "mcp"]).exit_code == 0
    res = runner.invoke(app, ["svc", "health", "--json"])
    assert res.exit_code == 0, res.output
    assert json.loads(res.output.strip().splitlines()[-1])["result"]["status"] == "pass"
    res = runner.invoke(app, ["svc", "--help"])
    assert "describe" in res.output and "install" not in res.output
