import importlib.metadata
import pathlib
import tomllib

import pytest

import cli_svckit
from cli_svckit import _version
from cli_svckit._version import FALLBACK

ROOT = pathlib.Path(__file__).resolve().parents[2]


@pytest.fixture(scope="module")
def meta():
    return tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))


def test_resolve_returns_installed_version():
    assert _version.resolve() == importlib.metadata.version("cli-svckit")


def test_resolve_falls_back(monkeypatch):
    def boom(name):
        raise importlib.metadata.PackageNotFoundError(name)

    monkeypatch.setattr(importlib.metadata, "version", boom)
    assert _version.resolve("nope") == "0.0.0+unknown"


def test_resolve_unknown_dist_returns_fallback():
    assert _version.resolve("no-such-dist-xyz") == FALLBACK


def test_dunder_version_matches_metadata():
    assert cli_svckit.__version__ == importlib.metadata.version("cli-svckit")


def test_pyproject_dynamic_version(meta):
    assert meta["project"]["dynamic"] == ["version"]
    assert "version" not in meta["project"]
    assert meta["tool"]["hatch"]["version"]["source"] == "vcs"
    assert "hatch-vcs>=0.4" in meta["build-system"]["requires"]
    raw = meta["tool"]["hatch"]["version"]["raw-options"]
    assert raw["fallback_version"] == "0.0.0+unknown"
    assert "v*" in raw["git_describe_command"]


def test_commitizen_config(meta):
    assert meta["tool"]["commitizen"] == {
        "name": "cz_conventional_commits",
        "version_provider": "scm",
        "tag_format": "v$version",
        "update_changelog_on_bump": True,
        "changelog_incremental": True,
        "major_version_zero": True,
    }
    assert "commitizen>=4" in meta["dependency-groups"]["dev"]
