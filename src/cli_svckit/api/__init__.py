"""Typed public API of the svc/1 profile: provider (:class:`Service`), consumer protocol and plain value types.

No transport detail appears here; the protocol implementation is private and loaded lazily.
"""

from __future__ import annotations

from cli_svckit.api.cli import make_cli
from cli_svckit.api.client import ClientError, NotFound, ProgressCallback, ServiceClient, Unavailable
from cli_svckit.api.service import (
    ActionContext,
    ActionRegistration,
    MissingFeature,
    OpStore,
    Service,
    Source,
    serve_http,
)
from cli_svckit.api.types import (
    DEFAULT_HINTS,
    JSON,
    Action,
    ActionError,
    ActionHints,
    ActionResult,
    Check,
    Content,
    Endpoint,
    Frame,
    FrameType,
    Health,
    HealthStatus,
    LiveEvent,
    McpInfo,
    OpHandle,
    OpState,
    OpStatus,
    ResourceSpec,
    ResumeToken,
    ServiceState,
    SourceInfo,
    SubjectIndex,
    SubjectPattern,
)

__all__ = [
    "DEFAULT_HINTS",
    "JSON",
    "Action",
    "ActionContext",
    "ActionError",
    "ActionHints",
    "ActionRegistration",
    "ActionResult",
    "Check",
    "ClientError",
    "Content",
    "Endpoint",
    "Frame",
    "FrameType",
    "Health",
    "HealthStatus",
    "LiveEvent",
    "McpInfo",
    "MissingFeature",
    "NotFound",
    "OpHandle",
    "OpState",
    "OpStatus",
    "OpStore",
    "ProgressCallback",
    "ResourceSpec",
    "ResumeToken",
    "Service",
    "ServiceClient",
    "ServiceState",
    "Source",
    "SourceInfo",
    "SubjectIndex",
    "SubjectPattern",
    "Unavailable",
    "make_cli",
    "serve_http",
]
