"""Dump the 0.2 wire surfaces of the reference provider (works on v0.2.1 and on later trees).

Usage: ``python dump_surfaces.py [OUT_DIR]`` with the tree to measure importable (``uv run`` inside its checkout).
Prints the surfaces as one JSON document, or writes one file per surface into OUT_DIR. Synthetic library output only:
the reference is an in-process fake with a pinned pid-free state.
"""

from __future__ import annotations

import asyncio
import json
import re
import sys
from pathlib import Path
from typing import Any

PID = 4242


def _norm(text: str) -> str:
    return re.sub(r"\d{8}T\d{6}-[0-9a-f]+|[0-9a-f]{12,}", "<id>", text)


def _dump(obj: Any) -> Any:
    return json.loads(json.dumps(obj.model_dump(mode="json", by_alias=True, exclude_none=True)))


async def surfaces() -> dict[str, Any]:
    from cli_svckit._mcp.info import info_document
    from cli_svckit.api.types import Action
    from cli_svckit.conformance.reference import build_reference
    from cli_svckit.consumer import SvcClient

    service = build_reference(up=True)
    client = SvcClient.in_process(service)
    out: dict[str, Any] = {}
    try:
        raw = await client._session.control()
        tools = [_dump(t) for t in (await raw.list_tools()).tools]
        out["tools"] = sorted((t for t in tools if t["name"].startswith("svc.")), key=lambda t: t["name"])
        out["resources"] = sorted((_dump(r) for r in (await raw.list_resources()).resources), key=lambda r: r["uri"])
        templates = (await raw.list_resource_templates()).resource_templates
        out["templates"] = sorted((_dump(r) for r in templates), key=lambda r: r["uriTemplate"])
        ext = dict(raw.server_capabilities.extensions or {})["io.github.ejlevin1.svckit/profile"]
        out["settings"] = json.loads(re.sub(r'"pid": \d+', f'"pid": {PID}', json.dumps(ext)))
        handle = await client.call(Action.STOP)
        result = await client._session.read_resource(handle.uri)
        out["op_stop"] = json.loads(_norm(result.contents[0].text))
        handle = await client.call(Action.RESTART)
        result = await client._session.read_resource(handle.uri)
        out["op_restart"] = json.loads(_norm(result.contents[0].text))
        info = info_document(service).to_json()
        out["mcp_info"] = json.loads(re.sub(r'"pid": \d+', f'"pid": {PID}', json.dumps(info)))
    finally:
        await client.aclose()
    return json.loads(_norm(json.dumps(out)))


def main() -> None:
    data = asyncio.run(surfaces())
    if len(sys.argv) > 1:
        out = Path(sys.argv[1])
        out.mkdir(parents=True, exist_ok=True)
        for name, doc in data.items():
            (out / f"{name}.json").write_text(json.dumps(doc, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    else:
        print(json.dumps(data, indent=2, sort_keys=True))


if __name__ == "__main__":
    main()
