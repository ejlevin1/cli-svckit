"""How a consumer may present content of a given MIME type, and the headers a download needs."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import StrEnum
from types import MappingProxyType
from typing import Final


class RenderKind(StrEnum):
    """How to show content: inline renderers or download only."""

    MARKDOWN = "markdown"
    TEXT = "text"
    JSON_TREE = "json_tree"
    CSV_TABLE = "csv_table"
    IMAGE = "image"
    DOWNLOAD = "download"


class markdown_policy:  # noqa: N801 - a namespace of constants, spelled like the module-level name in the spec
    """Constants for rendering Markdown safely (escape first, then format)."""

    DIALECT: Final = "commonmark+gfm-tables"
    ESCAPE_FIRST: Final = True
    ALLOW_IMAGES: Final = False
    ALLOW_RAW_HTML: Final = False
    LINK_SCHEMES: Final = ("http", "https")


DOWNLOAD_HEADERS: Final = MappingProxyType(
    {
        "Content-Disposition": "attachment",
        "X-Content-Type-Options": "nosniff",
        "Content-Security-Policy": "sandbox",
    }
)

_IMAGES: Final = frozenset({"image/png", "image/jpeg", "image/jpg", "image/gif", "image/webp"})
_CSV: Final = frozenset({"text/csv"})
_MARKDOWN: Final = frozenset({"text/markdown", "text/x-markdown"})
_JSON: Final = frozenset({"application/json"})


@dataclass(frozen=True)
class RenderDecision:
    """``kind`` says how to render; ``headers`` must accompany the bytes whenever they are served over HTTP."""

    mime: str
    kind: RenderKind
    headers: MappingProxyType[str, str] = field(default_factory=lambda: MappingProxyType({}))

    @property
    def download_only(self) -> bool:
        return self.kind is RenderKind.DOWNLOAD


def render_decision(mime: str) -> RenderDecision:
    """Decide how to present content of ``mime`` (parameters and case are ignored).

    Inline: Markdown, ``text/plain``, JSON (``application/json`` and ``+json``), CSV, png/jpeg/gif/webp.
    Everything else (HTML, scripts, SVG, PDF, unknown types) is download-only: attachment, nosniff and sandbox
    headers.
    """
    base = (mime or "").split(";", 1)[0].strip().lower()
    nosniff = MappingProxyType({"X-Content-Type-Options": "nosniff"})
    if base in _MARKDOWN:
        return RenderDecision(base, RenderKind.MARKDOWN, nosniff)
    if base == "text/plain":
        return RenderDecision(base, RenderKind.TEXT, nosniff)
    if base in _JSON or (base.startswith("application/") and base.endswith("+json")):
        return RenderDecision(base, RenderKind.JSON_TREE, nosniff)
    if base in _CSV:
        return RenderDecision(base, RenderKind.CSV_TABLE, nosniff)
    if base in _IMAGES:
        return RenderDecision(base, RenderKind.IMAGE, nosniff)
    return RenderDecision(base, RenderKind.DOWNLOAD, DOWNLOAD_HEADERS)
