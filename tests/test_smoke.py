import ast
import importlib.metadata
import pathlib
import re
import sys
import tomllib

import cli_svckit

ROOT = pathlib.Path(__file__).resolve().parents[1]


def test_version_from_metadata():
    assert cli_svckit.__version__ == importlib.metadata.version("cli-svckit")
    assert re.fullmatch(
        r"(\d+!)?\d+(\.\d+)*((a|b|rc)\d+)?(\.post\d+)?(\.dev\d+)?(\+[A-Za-z0-9]+([.-][A-Za-z0-9]+)*)?",
        cli_svckit.__version__,
    )
    print(f"VERSION: {cli_svckit.__version__}")


def test_core_runtime_dependencies_are_only_mcp_and_typer():
    """Owner decision (1 Dec 2026): mcp and typer are the only core dependencies."""
    meta = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    names = sorted(re.split(r"[<>=!~ \[;]", dep, maxsplit=1)[0] for dep in meta["project"]["dependencies"])
    assert names == ["mcp", "typer"]


def test_core_imports_stdlib_only():
    """Optional extras (typer, rich, psutil) may only be imported lazily, inside functions.

    Owner decision (1 Dec 2026): mcp is a core dependency and MCP is an internal transport, so only the
    private ``_mcp`` package may import ``mcp`` (and its anyio dependency) at module level.
    """
    stdlib = set(sys.stdlib_module_names) | {"cli_svckit", "__future__"}
    for path in (ROOT / "src" / "cli_svckit").rglob("*.py"):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        allowed = {"mcp", "anyio"} if "_mcp" in path.relative_to(ROOT / "src" / "cli_svckit").parts[:-1] else set()
        for node in tree.body:  # module level only
            names = []
            if isinstance(node, ast.Import):
                names = [a.name for a in node.names]
            elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
                names = [node.module]
            for n in names:
                assert n.split(".")[0] in stdlib | allowed, f"{path.name}: top-level import of non-stdlib {n!r}"


def test_all_names_import():
    import importlib

    mod = importlib.import_module("cli_svckit")
    assert mod.__all__ == sorted(mod.__all__)
    for name in mod.__all__:
        assert hasattr(mod, name), name


def test_schemas_are_packaged():
    from importlib.resources import files

    names = sorted(p.name for p in (files("cli_svckit.contract") / "schemas").iterdir() if p.name.endswith(".json"))
    assert names == sorted(
        f"{n}.json" for n in ("complete", "describe", "doctor", "envelope", "health", "install", "lease", "prepare")
    )
