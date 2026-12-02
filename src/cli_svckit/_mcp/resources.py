"""Subject resources: ``<tool>://subject/{subject}`` (index) and ``<tool>://subject/{subject}/{name}`` (content)."""

from __future__ import annotations

import contextvars
import json
from typing import TYPE_CHECKING, Any
from urllib.parse import quote

from mcp.server.mcpserver.exceptions import ResourceNotFoundError
from mcp.server.mcpserver.resources.templates import ResourceSecurity
from mcp.server.subscriptions import ResourcesListChanged

from cli_svckit.api.types import ResourceSpec, SubjectIndex
from cli_svckit.subjects import match_subject, validate_subject

if TYPE_CHECKING:
    from cli_svckit._mcp.server import FeatureContext
    from cli_svckit.api.service import Service

META_PREFIX = "io.github.ejlevin1.svckit/"
INDEX_TTL_MS = 1000
"""How long a client may cache a subject index."""
DEFAULT_CONTENT_TTL_MS = 0

_TTL: contextvars.ContextVar[tuple[int, str | None] | None] = contextvars.ContextVar("svckit_read_ttl", default=None)


def _served(service: Service, subject: str) -> bool:
    try:
        validate_subject(subject)
    except ValueError:
        return False
    # no attrs: glob-only; pattern attrs are consumer-routing filters (see fanout/router.py)
    return match_subject(subject, service.subjects)


def _entry(spec: ResourceSpec, uri: str) -> dict[str, Any]:
    doc: dict[str, Any] = spec.to_json()
    meta = {
        f"{META_PREFIX}{key}": value
        for key, value in (("order", spec.order), ("icon", spec.icon), ("sensitivity", spec.sensitivity))
        if value is not None
    }
    annotations: dict[str, Any] = {}
    if spec.audience:
        annotations["audience"] = list(spec.audience)
    if spec.priority is not None:
        annotations["priority"] = spec.priority
    doc["uri"] = uri
    doc["_meta"] = meta
    doc["annotations"] = annotations
    return doc


def _fingerprint(doc: dict[str, Any]) -> str:
    return json.dumps(doc, sort_keys=True, default=str)


async def _index(service: Service, subject: str) -> SubjectIndex:
    """The index of ``subject``; empty (and the handler untouched) when no pattern matches."""
    if not _served(service, subject):
        return SubjectIndex(subject=subject)
    if service.subject_index_handler is not None:
        found = await service.subject_index_handler(subject)
        resources = found.resources
        # a handler scopes the sources; ids unknown to the service cannot be streamed and are dropped
        sources = tuple(info for info in found.sources if info.id in service.sources)
    else:
        resources = tuple(spec for spec, _ in service.subject_resources.values())
        sources = tuple(src.info() for src in service.sources.values())
    return SubjectIndex(subject=subject, resources=resources, sources=sources)


def install(ctx: FeatureContext) -> None:
    """Register the two subject templates and advertise the subject patterns."""
    service = ctx.service
    mcp = ctx.mcp
    prefix = f"{service.tool}://subject/"
    seen: dict[str, str] = {}
    ctx.settings["subjects"] = [s.to_json() for s in service.subjects]

    def changed() -> None:
        ctx._bus.emit(ResourcesListChanged())

    def on_updated(uri: str) -> None:
        if uri.startswith(prefix):
            changed()

    ctx.add_resource_listener(on_updated)

    async def index_doc(subject: str) -> dict[str, Any]:
        index = await _index(service, subject)
        doc = index.to_json()
        base = f"{prefix}{subject}"
        doc["resources"] = [_entry(spec, f"{prefix}{_quote(subject)}/{spec.name}") for spec in index.resources]
        doc["uri"] = base
        return doc

    security = ResourceSecurity(exempt_params={"subject", "name"})

    @mcp.resource(
        f"{prefix}{{subject}}",
        name="subject-index",
        title="Subject index",
        description="Resources and live sources offered for one subject (schema index.v1).",
        mime_type="application/json",
        security=security,
    )
    async def subject_index(subject: str) -> str:
        # the SDK already percent-decodes template params: do not decode again (index and content must agree)
        doc = await index_doc(subject)
        _TTL.set((INDEX_TTL_MS, None))
        fp = _fingerprint(doc)
        if _served(service, subject):  # only served subjects are tracked: the map stays bounded by the patterns
            if seen.get(subject, fp) != fp:
                changed()
            seen[subject] = fp
        return json.dumps(doc)

    @mcp.resource(
        f"{prefix}{{subject}}/{{name}}",
        name="subject-resource",
        title="Subject resource",
        description="One resource of a subject; the index lists the available names.",
        mime_type="application/octet-stream",
        security=security,
    )
    async def subject_resource(subject: str, name: str) -> str | bytes:
        if not _served(service, subject):
            raise ResourceNotFoundError(f"no resource {name!r} for this subject")
        entry = service.subject_resources.get(name)
        if entry is None:
            raise ResourceNotFoundError(f"no resource {name!r} for this subject")
        _, handler = entry
        content = await handler(subject)
        _TTL.set((DEFAULT_CONTENT_TTL_MS if content.ttl_ms is None else content.ttl_ms, content.mime))
        return content.text if content.text is not None else (content.data or b"")

    _wrap_read(mcp)


def _quote(subject: str) -> str:
    return quote(subject, safe="")


def _wrap_read(mcp: Any) -> None:
    """Stamp ``ttlMs`` of the resource that was just read onto the ``resources/read`` result.

    The SDK (mcp 2.3) has no per-read hook, so this wraps the private ``_lowlevel_server`` request handler;
    ``test_wrap_read_hook_exists`` fails loudly when a newer SDK moves it. A list_changed notification is
    emitted when an index is re-read with changed content or when the provider calls ``notify_updated``.
    """
    entries = mcp._lowlevel_server._request_handlers
    entry = entries["resources/read"]
    inner = entry.handler

    async def read(ctx: Any, params: Any) -> Any:
        token = _TTL.set(None)
        try:
            result = await inner(ctx, params)
            stamp = _TTL.get()
        finally:
            _TTL.reset(token)
        if stamp is not None and hasattr(result, "model_copy"):
            ttl, mime = stamp
            if mime is not None:
                for item in result.contents:
                    item.mime_type = mime
            result = result.model_copy(update={"ttl_ms": ttl})
        return result

    mcp._lowlevel_server.add_request_handler("resources/read", entry.params_type, read)
