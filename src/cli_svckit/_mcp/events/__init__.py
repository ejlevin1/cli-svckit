"""Events extension (SEP-3415) runtime behind an adapter; internal to ``cli_svckit``."""

from __future__ import annotations

from .adapter import EXTENSION_ID, Disconnected, EventsBackend, EventsClient, Occurrence, PollResult, TypeInfo
from .client import EventsClientExtension, EventStream, McpEventsClient
from .server import EventsError, EventsRuntime, build_extension, install

__all__ = [
    "EXTENSION_ID",
    "Disconnected",
    "EventStream",
    "EventsBackend",
    "EventsClient",
    "EventsClientExtension",
    "EventsError",
    "EventsRuntime",
    "McpEventsClient",
    "Occurrence",
    "PollResult",
    "TypeInfo",
    "build_extension",
    "install",
]
