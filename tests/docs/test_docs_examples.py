"""Docs examples stay true: schema-named JSON blocks validate, python blocks compile, every doc is linked."""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
DOCS = ROOT / "docs"
SCHEMAS = ROOT / "src" / "cli_svckit" / "schemas"
NEW_DOCS = [
    "profile",
    "lifecycle",
    "subjects",
    "resources",
    "live",
    "overload",
    "mcp-info",
    "compat-clients",
    "standards",
    "api",
]
FENCE = re.compile(r"^```(\S*)[ \t]*(\S*)[ \t]*\n(.*?)^```[ \t]*$", re.S | re.M)


def blocks(lang: str) -> list[tuple[str, str, str]]:
    out = []
    for path in sorted(DOCS.glob("*.md")) + [ROOT / "README.md"]:
        for m in FENCE.finditer(path.read_text(encoding="utf-8")):
            if m.group(1) == lang:
                out.append((path.name, m.group(2), m.group(3)))
    return out


def ids(items: list[tuple[str, str, str]]) -> list[str]:
    return [f"{name}#{i}" for i, (name, _, _) in enumerate(items)]


JSON_BLOCKS = blocks("json")
PY_BLOCKS = blocks("python")


@pytest.mark.parametrize("block", JSON_BLOCKS, ids=ids(JSON_BLOCKS))
def test_json_blocks(block: tuple[str, str, str]) -> None:
    _, attr, body = block
    doc = json.loads(body)
    if not attr.startswith("schema="):
        return
    jsonschema = pytest.importorskip("jsonschema")
    schema = json.loads((SCHEMAS / f"{attr[len('schema='):]}.json").read_text(encoding="utf-8"))
    jsonschema.Draft202012Validator(schema).validate(doc)


def test_key_docs_have_a_validated_example() -> None:
    named = {n for n, a, _ in JSON_BLOCKS if a.startswith("schema=")}
    assert {"profile.md", "mcp-info.md", "lifecycle.md", "subjects.md", "live.md"} <= named


@pytest.mark.parametrize("block", PY_BLOCKS, ids=ids(PY_BLOCKS))
def test_python_blocks_compile(block: tuple[str, str, str]) -> None:
    name, _, body = block
    compile(body, f"<{name}>", "exec")


@pytest.mark.parametrize("name", NEW_DOCS)
def test_doc_exists_and_is_linked(name: str) -> None:
    assert (DOCS / f"{name}.md").is_file()
    entry = (ROOT / "README.md").read_text(encoding="utf-8") + (DOCS / "design.md").read_text(encoding="utf-8")
    assert f"docs/{name}.md" in entry or f"]({name}.md)" in entry


def test_rules_mention_dependencies() -> None:
    agents = (ROOT / "AGENTS.md").read_text(encoding="utf-8")
    assert "mcp>=2.3,<3" in agents and "typer" in agents
