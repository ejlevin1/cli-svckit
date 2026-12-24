"""Tests for ``cli_svckit._version.resolve``."""

from __future__ import annotations

import importlib.metadata

from cli_svckit._version import DIST_NAME, FALLBACK, resolve


def test_resolve_unknown_dist_returns_fallback() -> None:
    assert resolve("no-such-dist-xyz") == FALLBACK


def test_resolve_installed_dist_matches_metadata() -> None:
    assert resolve() == importlib.metadata.version(DIST_NAME)
