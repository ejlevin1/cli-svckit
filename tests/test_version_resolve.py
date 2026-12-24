"""``resolve`` against real installed metadata: a known dist and an unknown one."""

import importlib.metadata

from cli_svckit import _version


def test_unknown_dist_returns_fallback() -> None:
    assert _version.resolve("no-such-dist-xyz") == _version.FALLBACK


def test_default_dist_returns_metadata_version() -> None:
    assert _version.resolve() == importlib.metadata.version(_version.DIST_NAME)
