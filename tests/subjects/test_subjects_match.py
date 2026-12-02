"""Pattern matching, validation, store and render decisions (pure, no protocol)."""

from __future__ import annotations

from pathlib import Path

import pytest

from cli_svckit.api.types import SubjectPattern
from cli_svckit.subjects import (
    DOWNLOAD_HEADERS,
    RenderKind,
    SubjectStore,
    markdown_policy,
    match_subject,
    render_decision,
    validate_subject,
)

P = SubjectPattern


@pytest.mark.parametrize(
    ("uri", "patterns", "attrs", "expected"),
    [
        ("repo://alice/x", [P("repo://alice/*")], None, True),
        ("repo://alice/x/y", [P("repo://alice/*")], None, True),
        ("repo://bob/x", [P("repo://alice/*")], None, False),
        ("REPO://alice/x", [P("repo://alice/*")], None, False),
        ("repo://alice/x", [P("repo://alice/?")], None, True),
        ("repo://alice/xy", [P("repo://alice/?")], None, False),
        ("repo://alice/x", [P("file://*"), P("repo://*")], None, True),
        ("repo://alice/x", [], None, False),
        ("repo://alice/x", [P("repo://alice")], None, False),
        ("repo://a", [P("*")], None, True),
        ("repo://alice/x", [P("repo://*", {"kind": "git"})], None, True),
        ("repo://alice/x", [P("repo://*", {"kind": "git"})], {}, False),
        ("repo://alice/x", [P("repo://*", {"kind": "git"})], {"kind": "git", "extra": 1}, True),
        ("repo://alice/x", [P("repo://*", {"kind": "git"})], {"kind": "hg"}, False),
        ("repo://alice/x", [P("repo://*", {"kind": "git"}), P("repo://*")], None, True),
        ("repo://a[1]", [P("repo://a[[]1]")], None, True),
    ],
)
def test_match_subject(
    uri: str, patterns: list[SubjectPattern], attrs: dict[str, object] | None, expected: bool
) -> None:
    assert match_subject(uri, patterns, attrs) is expected  # type: ignore[arg-type]


@pytest.mark.parametrize(
    "uri", ["repo://alice/x", "urn:isbn:0451450523", "a+b.c-d:x", "file:///tmp/a%20b", "x:" + "a" * 510]
)
def test_validate_ok(uri: str) -> None:
    assert validate_subject(uri) == uri


@pytest.mark.parametrize(
    "uri",
    ["", "alice/x", "/abs/path", "://x", "1abc:x", "x:" + "a" * 511, "repo://a b", "repo://é", "repo://a%zz", "repo://a\n"],
)
def test_validate_rejects(uri: str) -> None:
    with pytest.raises(ValueError):
        validate_subject(uri)


def test_store_many_to_many_and_persistence(tmp_path: Path) -> None:
    store = SubjectStore(tmp_path)
    assert store.items("repo://unknown") == frozenset()
    assert store.add("repo://alice/a", "run1")
    assert not store.add("repo://alice/a", "run1")
    store.add("repo://alice/a", "run2")
    store.add("repo://alice/b", "run1")
    assert store.subjects("run1") == {"repo://alice/a", "repo://alice/b"}
    assert store.subjects() == {"repo://alice/a", "repo://alice/b"}
    again = SubjectStore(tmp_path)
    assert again.items("repo://alice/a") == {"run1", "run2"}
    assert again.remove("repo://alice/a", "run1")
    assert not again.remove("repo://alice/a", "run1")
    assert SubjectStore(tmp_path).subjects("run1") == {"repo://alice/b"}
    assert again.forget_subject("repo://alice/b")
    assert "repo://alice/b" not in SubjectStore(tmp_path)


def test_store_rejects_bad_subject_and_survives_corrupt_file(tmp_path: Path) -> None:
    (tmp_path / "subjects.json").write_text("{not json")
    store = SubjectStore(tmp_path)
    assert len(store) == 0
    with pytest.raises(ValueError):
        store.add("relative/path", "x")


def test_store_in_memory_and_listener() -> None:
    store = SubjectStore()
    seen: list[str] = []
    remove = store.add_listener(seen.append)
    store.add("repo://a", "x")
    remove()
    store.add("repo://a", "y")
    assert seen == ["repo://a"]


@pytest.mark.parametrize(
    ("mime", "kind"),
    [
        ("text/markdown", RenderKind.MARKDOWN),
        ("text/markdown; charset=utf-8", RenderKind.MARKDOWN),
        ("text/plain", RenderKind.TEXT),
        ("TEXT/PLAIN", RenderKind.TEXT),
        ("application/json", RenderKind.JSON_TREE),
        ("application/health+json", RenderKind.JSON_TREE),
        ("text/csv", RenderKind.CSV_TABLE),
        ("image/png", RenderKind.IMAGE),
        ("image/jpeg", RenderKind.IMAGE),
        ("image/gif", RenderKind.IMAGE),
        ("image/webp", RenderKind.IMAGE),
    ],
)
def test_render_inline(mime: str, kind: RenderKind) -> None:
    decision = render_decision(mime)
    assert decision.kind is kind and not decision.download_only
    assert decision.headers["X-Content-Type-Options"] == "nosniff"


@pytest.mark.parametrize(
    "mime",
    [
        "text/html",
        "application/xhtml+xml",
        "image/svg+xml",
        "application/pdf",
        "text/javascript",
        "application/javascript",
        "application/x-sh",
        "application/octet-stream",
        "text/x-shellscript",
        "",
    ],
)
def test_render_download_only(mime: str) -> None:
    decision = render_decision(mime)
    assert decision.download_only
    assert dict(decision.headers) == dict(DOWNLOAD_HEADERS)
    assert decision.headers["Content-Disposition"] == "attachment"
    assert decision.headers["X-Content-Type-Options"] == "nosniff"
    assert decision.headers["Content-Security-Policy"] == "sandbox"


def test_markdown_policy() -> None:
    assert markdown_policy.ALLOW_IMAGES is False
    assert markdown_policy.LINK_SCHEMES == ("http", "https")
    assert markdown_policy.ESCAPE_FIRST is True


def test_forget_subject_notifies_once_and_unlinks_items() -> None:
    store = SubjectStore()
    store.add("repo://a", "x")
    store.add("repo://a", "y")
    seen: list[str] = []
    store.add_listener(seen.append)
    assert store.forget_subject("repo://a")
    assert seen == ["repo://a"]
    assert store.subjects("x") == frozenset() and not store.forget_subject("repo://a")
