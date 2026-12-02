"""Operation handles as resources: ``svc://ops/{id}`` (schema ``op.v1``), subscribable, bounded retention."""

from __future__ import annotations

import json
import time
from collections.abc import Callable
from typing import TYPE_CHECKING, Any

from mcp.server.mcpserver.exceptions import ResourceNotFoundError

from cli_svckit.api.types import OpHandle, op_uri

if TYPE_CHECKING:
    from cli_svckit._mcp.server import FeatureContext
    from cli_svckit.api.service import OpStore

OPS_TEMPLATE = "svc://ops/{id}"
OP_MIME_TYPE = "application/json"
#: How long a finished operation stays readable (seconds); the store's own ``keep_finished`` bounds the count.
DEFAULT_RETENTION_S = 3600.0


def op_result(handle: OpHandle) -> dict[str, Any]:
    """Tool result for an action that continues in the background: ``{"op": {"id", "uri"}}``.

    MIGRATION SEAM: lifecycle tools call this (and only this) to hand out a long-running operation. When the Python
    SDK ships the MCP Tasks extension, switch this function (and :func:`install`) to create a task instead.
    """
    return {"op": {"id": handle.id, "uri": op_uri(handle.id)}}


def _hook_store(store: OpStore, on_change: Callable[[str], None], on_finish: Callable[[str], None]) -> None:
    """Wrap the store's mutators (on the instance) so every change is reported, in order, after it is applied."""
    orig_start, orig_update, orig_finish = store.start, store.update, store.finish

    def start(*args: Any, **kwargs: Any) -> Any:
        handle = orig_start(*args, **kwargs)
        on_change(handle.id)
        return handle

    def update(handle: Any, **kwargs: Any) -> Any:
        before = store.get(handle)
        status = orig_update(handle, **kwargs)
        if status is not before:
            on_change(status.handle.id)
        return status

    def finish(handle: Any, **kwargs: Any) -> Any:
        before = store.get(handle)
        status = orig_finish(handle, **kwargs)
        if status is not before:
            on_finish(status.handle.id)
            on_change(status.handle.id)
        return status

    store.start = start  # type: ignore[method-assign]
    store.update = update  # type: ignore[method-assign]
    store.finish = finish  # type: ignore[method-assign]


def install(
    ctx: FeatureContext,
    *,
    clock: Callable[[], float] = time.monotonic,
    retention_s: float = DEFAULT_RETENTION_S,
) -> None:
    """Serve ``svc://ops/{id}`` and notify listeners on every change of the service's operation store."""
    store = ctx.service.ops
    finished_at: dict[str, float] = {}

    def on_finish(op_id: str) -> None:
        finished_at[op_id] = clock()

    def on_change(op_id: str) -> None:
        ctx.notify_updated(op_uri(op_id))

    _hook_store(store, on_change, on_finish)

    @ctx.mcp.resource(
        OPS_TEMPLATE,
        name="svc-op",
        title="Operation",
        description="Status of a long-running operation (op.v1).",
        mime_type=OP_MIME_TYPE,
    )
    def read_op(id: str) -> str:
        status = store.get(id)
        if status is not None:
            done = finished_at.get(id)
            if done is not None and clock() - done > retention_s:
                status = None
        if status is None:
            raise ResourceNotFoundError(f"Unknown operation: {id}")
        return json.dumps(status.to_json())

    ctx.settings["ops"] = {"template": OPS_TEMPLATE}
