"""``Service(stdio=...)`` override: validation, ``mcp info`` document, conformance shape check."""

from __future__ import annotations

import asyncio
from typing import Any

import jsonschema
import pytest

from cli_svckit import schemas
from cli_svckit._mcp.info import info_document
from cli_svckit.api.service import Service
from cli_svckit.conformance._core import Options
from cli_svckit.conformance.report import CheckResult
from cli_svckit.conformance.runner import _info_checks, tool_prefix

VALIDATOR = jsonschema.Draft202012Validator(schemas.load("mcp-info.v1"))
ABS = ["/opt/example-tool/.venv/bin/example-tool", "svc", "mcp"]
FIVE = ["/usr/bin/python3", "-I", "/opt/example-tool/example-tool.py", "svc", "mcp"]


def doc_for(stdio: Any = None) -> dict[str, Any]:
    return info_document(Service("example-tool", version="1.0.0", stdio=stdio)).to_json()


def shape(doc: Any) -> CheckResult:
    results = asyncio.run(_info_checks(doc, Options()))
    return next(r for r in results if r.id == "mcp-info.shape")


def test_default_stdio() -> None:
    svc = Service("example-tool", version="1.0.0")
    assert svc.stdio == ("example-tool", "svc", "mcp")
    assert doc_for()["stdio"] == ["example-tool", "svc", "mcp"]


def test_override_in_document_and_schema() -> None:
    doc = doc_for(ABS)
    assert doc["stdio"] == ABS
    VALIDATOR.validate(doc)


def test_stdio_is_tuple() -> None:
    assert Service("example-tool", version="1", stdio=ABS).stdio == tuple(ABS)
    assert isinstance(Service("example-tool", version="1", stdio=tuple(ABS)).stdio, tuple)


def test_five_item_argv_passes_shape_and_prefix() -> None:
    assert shape(doc_for(FIVE)).ok
    assert tool_prefix(FIVE) == FIVE[:3]


def test_two_item_argv_fails_shape() -> None:
    res = shape(doc_for(["svc", "mcp"]))
    assert not res.ok
    assert "svc mcp" in res.detail


@pytest.mark.parametrize("bad", [[], "", "tool svc mcp", ["x", ""], [1]])
def test_invalid_overrides(bad: Any) -> None:
    with pytest.raises(ValueError):
        Service("example-tool", version="1.0.0", stdio=bad)
