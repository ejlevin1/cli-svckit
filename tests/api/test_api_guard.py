"""Guards for the typed public API: no module-level ``mcp`` import outside ``cli_svckit._mcp``, mypy strict clean."""

import ast
import os
import pathlib
import time

ROOT = pathlib.Path(__file__).resolve().parents[2]
PKG = ROOT / "src" / "cli_svckit"
PUBLIC = ("api", "consumer", "fanout", "live", "subjects", "conformance")
MYPY_BUDGET_S = 15.0


def _module_level_imports(tree: ast.Module):
    """Yield (lineno, module) for imports executed at import time (module body, incl. if/try, not functions)."""
    stack = list(tree.body)
    while stack:
        node = stack.pop()
        if isinstance(node, ast.Import):
            for alias in node.names:
                yield node.lineno, alias.name
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            yield node.lineno, node.module
        elif isinstance(node, ast.If):
            test = ast.unparse(node.test)
            if test not in ("TYPE_CHECKING", "typing.TYPE_CHECKING"):
                stack.extend(node.body)
            stack.extend(node.orelse)
        elif isinstance(node, ast.Try):
            stack.extend(node.body + node.orelse + node.finalbody)
            for handler in node.handlers:
                stack.extend(handler.body)
        elif isinstance(node, ast.With):
            stack.extend(node.body)


def test_no_module_level_mcp_import_outside_private_package():
    offenders = []
    for path in sorted(PKG.rglob("*.py")):
        rel = path.relative_to(PKG)
        if rel.parts[0] == "_mcp":
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for lineno, name in _module_level_imports(tree):
            if name.split(".")[0] == "mcp" or name.startswith("cli_svckit._mcp"):
                offenders.append(f"{rel}:{lineno}: {name}")
    assert offenders == [], "public modules must import the protocol layer lazily:\n" + "\n".join(offenders)


def test_guard_scanner_sees_nested_imports():
    tree = ast.parse("import os\nif X:\n    import mcp\ntry:\n    from mcp.x import y\nexcept E:\n    pass\n"
                     "if TYPE_CHECKING:\n    import mcp.types\ndef f():\n    import mcp\n")
    assert sorted(n for _, n in _module_level_imports(tree)) == ["mcp", "mcp.x", "os"]


def test_public_packages_pass_mypy_strict():
    from mypy import api

    targets = [str(PKG / name) for name in PUBLIC if (PKG / name).is_dir()]
    assert targets, "the api package at least must exist"
    start = time.monotonic()
    stdout, stderr, status = api.run(
        ["--config-file", str(ROOT / "pyproject.toml"), "--strict", "--cache-dir", os.devnull, *targets]
    )
    elapsed = time.monotonic() - start
    assert status == 0, stdout + stderr
    assert elapsed < MYPY_BUDGET_S, f"mypy took {elapsed:.1f}s"
