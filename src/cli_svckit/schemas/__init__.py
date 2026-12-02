"""JSON Schemas (2020-12) of the svc/1 profile documents: ``health.v1``, ``mcp-info.v1``, ``op.v1``, ...

``load(name)`` returns one schema as a dict; ``names()`` lists them. The contract-1.0 schemas stay in
:mod:`cli_svckit.contract` (``load_schema``).
"""

from __future__ import annotations

import importlib.resources
import json
import re
from typing import Any

BASE_URI = "https://github.com/ejlevin1/cli-svckit/schemas/"
"""Prefix of every schema ``$id`` (``<BASE_URI><name>.json``)."""

_NAME = re.compile(r"^[a-z][a-z0-9-]*\.v[0-9]+$")


def names() -> list[str]:
    """Return the names of the shipped schemas (without ``.json``), sorted."""
    root = importlib.resources.files(__name__)
    return sorted(p.name[: -len(".json")] for p in root.iterdir() if p.name.endswith(".json"))


def load(name: str) -> dict[str, Any]:
    """Load schema ``name`` (for example ``"mcp-info.v1"``; a trailing ``.json`` is accepted)."""
    if name.endswith(".json"):
        name = name[: -len(".json")]
    if not _NAME.match(name):
        raise ValueError(f"bad schema name: {name!r}")
    res = importlib.resources.files(__name__).joinpath(f"{name}.json")
    if not res.is_file():
        raise FileNotFoundError(f"no svc/1 schema named {name!r}")
    data: dict[str, Any] = json.loads(res.read_text(encoding="utf-8"))
    return data
