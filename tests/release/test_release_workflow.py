"""Text-level checks of the release and CI workflows (stdlib only)."""

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
RELEASE = (ROOT / ".github/workflows/release.yml").read_text()
CI = (ROOT / ".github/workflows/ci.yml").read_text()


def test_triggers() -> None:
    assert 'tags: ["v*"]' in RELEASE
    assert "workflow_dispatch:" in RELEASE


def test_no_pyproject_version_comparison() -> None:
    assert "tomllib" not in RELEASE
    assert "pyproject" not in RELEASE.replace("# ", "").split("jobs:")[1]


def test_checkout_fetches_full_history() -> None:
    build = RELEASE.split("publish:")[0]
    assert "fetch-depth: 0" in build
    assert "persist-credentials: false" in build


def test_built_version_check() -> None:
    assert "Check built version" in RELEASE
    assert "TAG: ${{ github.event.inputs.tag || github.ref_name }}" in RELEASE
    assert "cli_svckit-${ver}.tar.gz" in RELEASE
    assert RELEASE.index("uv build") < RELEASE.index("Check built version")
    run_blocks = re.findall(r"run: \|\n(.*?)(?=\n      - |\Z)", RELEASE, re.S)
    assert all("${{" not in b for b in run_blocks)


def test_publish_job() -> None:
    publish = RELEASE.split("  publish:")[1]
    assert "environment: pypi" in publish
    assert "id-token: write" in publish
    assert "id-token" not in RELEASE.split("  publish:")[0]


def test_uses_pinned_to_sha() -> None:
    uses = re.findall(r"uses:\s*(\S+)", RELEASE)
    assert len(uses) == 5
    for u in uses:
        assert re.fullmatch(r"[\w.-]+/[\w.-]+@[0-9a-f]{40}", u), u


def test_ci_test_job_checkout_fetches_tags() -> None:
    m = re.search(r"^  test:\n(.*?)(?=^  \w[\w-]*:\n|\Z)", CI, re.S | re.M)
    assert m
    test_job = m.group(1)
    assert "fetch-depth: 0" in test_job
