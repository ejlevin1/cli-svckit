"""Package version, read from installed metadata (hatch-vcs derives it from the git tag at build time)."""

from __future__ import annotations

import importlib.metadata

DIST_NAME = "cli-svckit"
FALLBACK = "0.0.0+unknown"


def resolve(dist: str = DIST_NAME) -> str:
    """Return the installed version of ``dist``, or ``FALLBACK`` when it is not installed."""
    try:
        return importlib.metadata.version(dist)
    except importlib.metadata.PackageNotFoundError:
        return FALLBACK
