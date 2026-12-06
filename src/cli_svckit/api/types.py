"""Plain typed values of the svc/1 profile: health, actions, operations, subjects, live frames, connection info.

Everything here is a frozen dataclass, a ``StrEnum`` or an alias; nothing names the transport. ``to_json()`` returns
a JSON-compatible ``dict`` (the documents described by the schemas in :mod:`cli_svckit.schemas`) and
``from_json()`` reads one back (unknown keys are ignored; malformed documents raise :class:`ValueError`).
"""

from __future__ import annotations

import fnmatch
import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from enum import StrEnum
from types import MappingProxyType
from typing import Any, Literal, NewType, TypeAlias

from cli_svckit.contract.envelope import ERROR_CODES

JSON: TypeAlias = Mapping[str, "JSON"] | Sequence["JSON"] | str | int | float | bool | None
"""Any JSON value (objects as mappings, arrays as sequences)."""

JSONObject: TypeAlias = Mapping[str, JSON]
"""A JSON object."""

PROTOCOL_VERSION = "2026-07-28"
"""The protocol revision the profile is defined against (reported by ``mcp info``)."""
PROFILE = "svc/1"
"""Profile name."""
PROFILE_REVISION = "1"
"""Revision of the profile settings document (``profile.v1``)."""
MCP_INFO_SCHEMA = "svckit.mcp-info/1"
"""Value of ``schema`` in the ``mcp info --json`` document."""
HEALTH_SCHEMA = "health.v1"
"""Name of the health document schema advertised in the profile settings."""
HTTP_TRANSPORT = "streamable-http"
"""The only endpoint transport of ``mcp info``."""
OP_URI_PREFIX = "svc://ops/"
"""Operation handles live at ``svc://ops/{id}``."""


def _obj(doc: Any, what: str) -> Mapping[str, Any]:
    if isinstance(doc, str | bytes):
        try:
            doc = json.loads(doc)
        except ValueError as exc:
            raise ValueError(f"{what}: not valid JSON: {exc}") from exc
    if not isinstance(doc, Mapping):
        raise ValueError(f"{what}: must be a JSON object")
    return doc


def _str(d: Mapping[str, Any], key: str, what: str, default: str | None = None) -> str:
    value = d.get(key, default)
    if not isinstance(value, str):
        raise ValueError(f"{what}.{key}: must be a string")
    return value


def _opt_str(d: Mapping[str, Any], key: str, what: str) -> str | None:
    value = d.get(key)
    if value is not None and not isinstance(value, str):
        raise ValueError(f"{what}.{key}: must be a string or null")
    return value


def _opt_num(d: Mapping[str, Any], key: str, what: str) -> float | None:
    value = d.get(key)
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int | float):
        raise ValueError(f"{what}.{key}: must be a number or null")
    return float(value)


def _bool(d: Mapping[str, Any], key: str, what: str) -> bool:
    value = d.get(key)
    if not isinstance(value, bool):
        raise ValueError(f"{what}.{key}: must be a boolean")
    return value


def _enum(cls: Any, value: Any, what: str) -> Any:
    try:
        return cls(value)
    except ValueError:
        allowed = ", ".join(m.value for m in cls)
        raise ValueError(f"{what}: {value!r} is not one of {allowed}") from None


# --- health ---------------------------------------------------------------------------------------------------------


class HealthStatus(StrEnum):
    """Overall or per-check health."""

    OK = "ok"
    WARN = "warn"
    FAIL = "fail"


@dataclass(frozen=True)
class ServiceState:
    """Whether the service process is running (``pid`` when known)."""

    up: bool
    pid: int | None = None

    def to_json(self) -> dict[str, JSON]:
        """Return ``{"up": bool, "pid": int | null}``."""
        return {"up": self.up, "pid": self.pid}

    @classmethod
    def from_json(cls, doc: Any) -> ServiceState:
        """Read ``{"up", "pid"}``."""
        d = _obj(doc, "service")
        pid = d.get("pid")
        if pid is not None and (isinstance(pid, bool) or not isinstance(pid, int)):
            raise ValueError("service.pid: must be an integer or null")
        return cls(up=_bool(d, "up", "service"), pid=pid)


@dataclass(frozen=True)
class Check:
    """One named health or doctor check."""

    name: str
    status: HealthStatus
    detail: str = ""

    def to_json(self) -> dict[str, JSON]:
        """Return ``{"name", "status", "detail"}``."""
        return {"name": self.name, "status": self.status.value, "detail": self.detail}

    @classmethod
    def from_json(cls, doc: Any) -> Check:
        """Read one check object."""
        d = _obj(doc, "check")
        return cls(
            name=_str(d, "name", "check"),
            status=_enum(HealthStatus, d.get("status"), "check.status"),
            detail=_str(d, "detail", "check", ""),
        )


@dataclass(frozen=True)
class Health:
    """Health of a service (schema ``health.v1``): overall ``status``, process state, checks and a summary."""

    status: HealthStatus
    service: ServiceState
    checks: tuple[Check, ...] = ()
    summary: str = ""

    def to_json(self) -> dict[str, JSON]:
        """Return the ``health.v1`` document."""
        return {
            "status": self.status.value,
            "service": self.service.to_json(),
            "checks": [c.to_json() for c in self.checks],
            "summary": self.summary,
        }

    @classmethod
    def from_json(cls, doc: Any) -> Health:
        """Read a ``health.v1`` document."""
        d = _obj(doc, "health")
        checks = d.get("checks", [])
        if not isinstance(checks, list):
            raise ValueError("health.checks: must be an array")
        return cls(
            status=_enum(HealthStatus, d.get("status"), "health.status"),
            service=ServiceState.from_json(d.get("service")),
            checks=tuple(Check.from_json(c) for c in checks),
            summary=_str(d, "summary", "health", ""),
        )


# --- actions --------------------------------------------------------------------------------------------------------


class Action(StrEnum):
    """Lifecycle actions a service may implement."""

    INSTALL = "install"
    UNINSTALL = "uninstall"
    START = "start"
    STOP = "stop"
    RESTART = "restart"
    PREPARE = "prepare"
    COMPLETE = "complete"
    DOCTOR = "doctor"


LongMode: TypeAlias = Literal["sync", "progress", "handle"]
"""How an action reports while it runs: ``sync`` (just the result), ``progress`` (progress updates, then the
result) or ``handle`` (returns an :class:`OpHandle` at once; follow it with ``op``/``watch_op``)."""


@dataclass(frozen=True)
class ActionHints:
    """Behaviour hints of an action, shown to clients."""

    read_only: bool
    destructive: bool
    idempotent: bool
    long: LongMode


DEFAULT_HINTS: Mapping[Action, ActionHints] = MappingProxyType(
    {
        Action.DOCTOR: ActionHints(read_only=False, destructive=False, idempotent=True, long="progress"),
        Action.INSTALL: ActionHints(read_only=False, destructive=False, idempotent=True, long="progress"),
        Action.UNINSTALL: ActionHints(read_only=False, destructive=True, idempotent=True, long="progress"),
        Action.START: ActionHints(read_only=False, destructive=False, idempotent=True, long="progress"),
        Action.STOP: ActionHints(read_only=False, destructive=True, idempotent=True, long="handle"),
        Action.RESTART: ActionHints(read_only=False, destructive=True, idempotent=False, long="handle"),
        Action.PREPARE: ActionHints(read_only=False, destructive=False, idempotent=True, long="sync"),
        Action.COMPLETE: ActionHints(read_only=False, destructive=False, idempotent=True, long="sync"),
    }
)
"""Hints per action when the service does not pass its own (the profile's tools table)."""


# --- domain tools ---------------------------------------------------------------------------------------------------

Audience: TypeAlias = Literal["reader", "operator"]
"""Who may see and call a domain tool: ``reader`` (any token) or ``operator`` (the operator token only)."""
Scope: TypeAlias = Literal["reader", "operator"]
"""What the caller of a request may do: ``reader`` sees reader tools only, ``operator`` sees every tool."""
AUDIENCES: tuple[Audience, ...] = ("reader", "operator")
"""Every audience, least privileged first."""
LONG_MODES: tuple[LongMode, ...] = ("sync", "progress", "handle")
"""Every long mode."""

META_LONG = "io.github.ejlevin1.svckit/long"
"""Tool ``_meta`` key holding the long mode."""
META_AUDIENCE = "io.github.ejlevin1.svckit/audience"
"""Tool ``_meta`` key holding the audience of a domain tool."""


@dataclass(frozen=True)
class PeerCreds:
    """Credentials of the process on the other end of a local socket (when the transport can tell)."""

    uid: int
    pid: int | None = None
    gid: int | None = None


def _opt_bool(d: Mapping[str, Any], key: str, what: str, default: bool) -> bool:
    value = d.get(key)
    if value is None:
        return default
    if not isinstance(value, bool):
        raise ValueError(f"{what}.{key}: must be a boolean")
    return value


@dataclass(frozen=True)
class ToolInfo:
    """Description of one domain tool, as listed to clients (one ``tools/list`` entry)."""

    name: str
    title: str = ""
    description: str = ""
    input_schema: Mapping[str, JSON] = field(default_factory=lambda: {"type": "object"})
    hints: ActionHints = ActionHints(read_only=False, destructive=True, idempotent=False, long="sync")
    audience: Audience = "operator"

    def to_json(self) -> dict[str, JSON]:
        """Return the ``tools/list`` entry: ``name``, ``title``, ``description``, ``inputSchema``, ``annotations``
        (the ``*Hint`` keys) and ``_meta`` (long mode and audience)."""
        return {
            "name": self.name,
            "title": self.title,
            "description": self.description,
            "inputSchema": json.loads(json.dumps(self.input_schema)),
            "annotations": {
                "readOnlyHint": self.hints.read_only,
                "destructiveHint": self.hints.destructive,
                "idempotentHint": self.hints.idempotent,
                "openWorldHint": False,
            },
            "_meta": {META_LONG: self.hints.long, META_AUDIENCE: self.audience},
        }

    @classmethod
    def from_json(cls, doc: Any) -> ToolInfo:
        """Read one ``tools/list`` entry. Missing hints take the protocol defaults (not read-only, destructive, not
        idempotent); a missing long mode is ``sync`` and a missing audience ``operator``."""
        d = _obj(doc, "tool")
        name = _str(d, "name", "tool")
        if not name:
            raise ValueError("tool.name: must be a non-empty string")
        title = _opt_str(d, "title", "tool") or ""
        description = _opt_str(d, "description", "tool") or ""
        schema = _obj(d.get("inputSchema", {"type": "object"}), "tool.inputSchema")
        ann = d.get("annotations")
        ann = {} if ann is None else _obj(ann, "tool.annotations")
        meta = d.get("_meta")
        meta = {} if meta is None else _obj(meta, "tool._meta")
        long = meta.get(META_LONG)
        long = "sync" if long is None else long
        if long not in LONG_MODES:
            raise ValueError(f"tool._meta.{META_LONG}: {long!r} is not one of {', '.join(LONG_MODES)}")
        audience = meta.get(META_AUDIENCE)
        audience = "operator" if audience is None else audience
        if audience not in AUDIENCES:
            raise ValueError(f"tool._meta.{META_AUDIENCE}: {audience!r} is not one of {', '.join(AUDIENCES)}")
        hints = ActionHints(
            read_only=_opt_bool(ann, "readOnlyHint", "tool.annotations", False),
            destructive=_opt_bool(ann, "destructiveHint", "tool.annotations", True),
            idempotent=_opt_bool(ann, "idempotentHint", "tool.annotations", False),
            long=long,
        )
        return cls(
            name=name,
            title=title,
            description=description,
            input_schema=json.loads(json.dumps(schema)),
            hints=hints,
            audience=audience,
        )


@dataclass(frozen=True)
class ActionResult:
    """Outcome of an action: ``ok``, structured ``data`` and a human ``message``."""

    ok: bool
    data: Mapping[str, JSON] = field(default_factory=dict)
    message: str = ""

    def to_json(self) -> dict[str, JSON]:
        """Return ``{"ok", "data", "message"}``."""
        return {"ok": self.ok, "data": dict(self.data), "message": self.message}

    @classmethod
    def from_json(cls, doc: Any) -> ActionResult:
        """Read ``{"ok", "data", "message"}``."""
        d = _obj(doc, "result")
        data = d.get("data", {})
        if data is None:
            data = {}
        if not isinstance(data, Mapping):
            raise ValueError("result.data: must be an object")
        return cls(ok=_bool(d, "ok", "result"), data=dict(data), message=_str(d, "message", "result", ""))


class ActionError(Exception):
    """An action failed. ``code`` is one of the contract-1.0 error codes (``ERROR_CODES``)."""

    def __init__(self, code: str, message: str, retry_after_s: float | None = None) -> None:
        if code not in ERROR_CODES:
            raise ValueError(f"unknown error code {code!r}; expected one of {', '.join(ERROR_CODES)}")
        super().__init__(message)
        self.code = code
        self.message = message
        self.retry_after_s = retry_after_s

    def to_json(self) -> dict[str, JSON]:
        """Return ``{"code", "message", "retry_after_s"}``."""
        return {"code": self.code, "message": self.message, "retry_after_s": self.retry_after_s}

    @classmethod
    def from_json(cls, doc: Any) -> ActionError:
        """Read ``{"code", "message", "retry_after_s"}``."""
        d = _obj(doc, "error")
        return cls(_str(d, "code", "error"), _str(d, "message", "error", ""), _opt_num(d, "retry_after_s", "error"))

    def __repr__(self) -> str:
        return f"ActionError({self.code!r}, {self.message!r})"

    def __eq__(self, other: object) -> bool:
        if not isinstance(other, ActionError):
            return NotImplemented
        return (self.code, self.message, self.retry_after_s) == (other.code, other.message, other.retry_after_s)

    def __hash__(self) -> int:
        return hash((self.code, self.message, self.retry_after_s))


# --- operations -----------------------------------------------------------------------------------------------------


class OpState(StrEnum):
    """State of a long-running operation."""

    WORKING = "working"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLED = "cancelled"

    @property
    def terminal(self) -> bool:
        """True for ``completed``, ``failed`` and ``cancelled``."""
        return self is not OpState.WORKING


def op_uri(op_id: str) -> str:
    """Return the handle URI ``svc://ops/{id}``."""
    return f"{OP_URI_PREFIX}{op_id}"


TOOL_ACTION = "tool"
"""Value of ``action`` in the ``op.v1`` document of an operation started by a domain tool."""


@dataclass(frozen=True)
class OpHandle:
    """Reference to a running operation started by a lifecycle ``action`` or by the domain tool ``tool``.

    Exactly one of ``action`` and ``tool`` is set.
    """

    id: str
    action: Action | None
    tool: str | None = None

    def __post_init__(self) -> None:
        if (self.action is None) == (self.tool is None):
            raise ValueError("an operation handle needs exactly one of action or tool")
        if self.tool is not None and (not isinstance(self.tool, str) or not self.tool):
            raise ValueError("handle.tool must be a non-empty string")

    @property
    def uri(self) -> str:
        """``svc://ops/{id}``."""
        return op_uri(self.id)

    def to_json(self) -> dict[str, JSON]:
        """Return the handle result ``{"op": {"id", "uri"}}``."""
        return {"op": {"id": self.id, "uri": self.uri}}

    @classmethod
    def from_json(cls, doc: Any, action: Action | str | None = None, *, tool: str | None = None) -> OpHandle:
        """Read ``{"op": {"id", ...}}``; the action (or tool) is known from the call that returned it.

        ``action="tool"`` (the ``op.v1`` value of a domain operation) needs ``tool``.
        """
        d = _obj(doc, "handle")
        op = _obj(d.get("op"), "handle.op")
        op_id = _str(op, "id", "handle.op")
        if action == TOOL_ACTION:
            action = None
        if action is None:
            if tool is None:
                raise ValueError("handle: needs an action or a tool")
            return cls(id=op_id, action=None, tool=tool)
        if tool is not None:
            raise ValueError("handle: has both an action and a tool")
        return cls(id=op_id, action=_enum(Action, action, "handle.action"))


@dataclass(frozen=True)
class OpStatus:
    """Snapshot of an operation (schema ``op.v1``). ``progress`` is 0..1 when known."""

    handle: OpHandle
    state: OpState
    progress: float | None = None
    message: str = ""
    result: ActionResult | None = None
    error: Mapping[str, JSON] | None = None

    def to_json(self) -> dict[str, JSON]:
        """Return the ``op.v1`` document."""
        doc: dict[str, JSON] = {"op": {"id": self.handle.id, "uri": self.handle.uri}}
        if self.handle.action is not None:
            doc["action"] = self.handle.action.value
        else:
            doc["action"] = TOOL_ACTION
            doc["tool"] = self.handle.tool
        doc.update(
            {
                "state": self.state.value,
                "progress": self.progress,
                "message": self.message,
                "result": None if self.result is None else self.result.to_json(),
                "error": None if self.error is None else dict(self.error),
            }
        )
        return doc

    @classmethod
    def from_json(cls, doc: Any) -> OpStatus:
        """Read an ``op.v1`` document."""
        d = _obj(doc, "op status")
        result = d.get("result")
        error = d.get("error")
        if error is not None and not isinstance(error, Mapping):
            raise ValueError("op status.error: must be an object or null")
        action = _str(d, "action", "op status")
        tool = None
        if action == TOOL_ACTION:
            tool = _str(d, "tool", "op status")
            if not tool:
                raise ValueError("op status.tool: must be a non-empty string")
        return cls(
            handle=OpHandle.from_json(d, action, tool=tool),
            state=_enum(OpState, d.get("state"), "op status.state"),
            progress=_opt_num(d, "progress", "op status"),
            message=_str(d, "message", "op status", ""),
            result=None if result is None else ActionResult.from_json(result),
            error=None if error is None else dict(error),
        )


# --- subjects and resources -----------------------------------------------------------------------------------------


@dataclass(frozen=True)
class ResourceSpec:
    """A readable resource of a subject (a log, a report, a config view, ...)."""

    name: str
    title: str
    mime: str
    description: str = ""
    order: int | None = None
    icon: str | None = None
    sensitivity: str | None = None
    audience: tuple[str, ...] = ()
    priority: float | None = None

    def to_json(self) -> dict[str, JSON]:
        """Return the resource entry of ``index.v1``."""
        return {
            "name": self.name,
            "title": self.title,
            "mime": self.mime,
            "description": self.description,
            "order": self.order,
            "icon": self.icon,
            "sensitivity": self.sensitivity,
            "audience": list(self.audience),
            "priority": self.priority,
        }

    @classmethod
    def from_json(cls, doc: Any) -> ResourceSpec:
        """Read a resource entry."""
        d = _obj(doc, "resource")
        order = d.get("order")
        if order is not None and (isinstance(order, bool) or not isinstance(order, int)):
            raise ValueError("resource.order: must be an integer or null")
        audience = d.get("audience", [])
        if not isinstance(audience, list) or not all(isinstance(a, str) for a in audience):
            raise ValueError("resource.audience: must be an array of strings")
        return cls(
            name=_str(d, "name", "resource"),
            title=_str(d, "title", "resource"),
            mime=_str(d, "mime", "resource"),
            description=_str(d, "description", "resource", ""),
            order=order,
            icon=_opt_str(d, "icon", "resource"),
            sensitivity=_opt_str(d, "sensitivity", "resource"),
            audience=tuple(audience),
            priority=_opt_num(d, "priority", "resource"),
        )


@dataclass(frozen=True)
class Content:
    """The body of a resource: exactly one of ``text`` or ``data``; ``ttl_ms`` says how long it may be cached."""

    mime: str
    text: str | None = None
    data: bytes | None = None
    ttl_ms: int | None = None

    def __post_init__(self) -> None:
        if (self.text is None) == (self.data is None):
            raise ValueError("Content needs exactly one of text or data")


@dataclass(frozen=True)
class SubjectPattern:
    """Subjects a service serves: a shell-style ``glob`` plus static attributes."""

    glob: str
    attrs: Mapping[str, JSON] = field(default_factory=dict)

    def matches(self, subject: str) -> bool:
        """True when ``subject`` matches ``glob`` (case-sensitive)."""
        return fnmatch.fnmatchcase(subject, self.glob)

    def to_json(self) -> dict[str, JSON]:
        """Return ``{"glob", "attrs"}``."""
        return {"glob": self.glob, "attrs": dict(self.attrs)}


# --- live -----------------------------------------------------------------------------------------------------------


class FrameType(StrEnum):
    """Well-known frame types; sources may use other strings too."""

    STATUS = "status"
    PROGRESS = "progress"
    EVENT = "event"
    GAP = "gap"
    LOG = "log"
    TEST = "test"
    MESSAGE = "message"


@dataclass(frozen=True)
class Frame:
    """One item of a live source. ``time`` (epoch seconds) and ``id`` are stamped by the source when left empty."""

    type: FrameType | str
    data: JSON = None
    time: float | None = None
    id: str | None = None

    def to_json(self) -> dict[str, JSON]:
        """Return ``{"type", "id", "time", "data"}`` (schemas ``frame-<type>.v1``)."""
        kind = self.type.value if isinstance(self.type, FrameType) else self.type
        return {"type": kind, "id": self.id, "time": self.time, "data": self.data}

    @classmethod
    def from_json(cls, doc: Any) -> Frame:
        """Read a frame; known types become :class:`FrameType`."""
        d = _obj(doc, "frame")
        kind = _str(d, "type", "frame")
        typ: FrameType | str = FrameType(kind) if kind in FrameType._value2member_map_ else kind
        return cls(type=typ, data=d.get("data"), time=_opt_num(d, "time", "frame"), id=_opt_str(d, "id", "frame"))


@dataclass(frozen=True)
class SourceStatus:
    """The newest ``status`` frame of a source: ``state`` plus optional ``text`` and ``time`` (epoch seconds)."""

    state: str
    text: str | None = None
    time: float | None = None

    def to_json(self) -> dict[str, JSON]:
        """Return ``{"state", "text", "time"}``."""
        return {"state": self.state, "text": self.text, "time": self.time}

    @classmethod
    def from_json(cls, doc: Any) -> SourceStatus:
        """Read a source status."""
        d = _obj(doc, "source.status")
        state = _str(d, "state", "source.status")
        if not state:
            raise ValueError("source.status.state must not be empty")
        return cls(
            state=state,
            text=_opt_str(d, "text", "source.status"),
            time=_opt_num(d, "time", "source.status"),
        )


@dataclass(frozen=True)
class SourceInfo:
    """A live source of a subject: which frame types it emits, whether it is active and its last status."""

    id: str
    title: str
    frames: tuple[FrameType | str, ...]
    active: bool
    status: SourceStatus | None = None

    def to_json(self) -> dict[str, JSON]:
        """Return the source entry of ``index.v1`` (``status`` only when known)."""
        doc: dict[str, JSON] = {
            "id": self.id,
            "title": self.title,
            "frames": [f.value if isinstance(f, FrameType) else f for f in self.frames],
            "active": self.active,
        }
        if self.status is not None:
            doc["status"] = self.status.to_json()
        return doc

    @classmethod
    def from_json(cls, doc: Any) -> SourceInfo:
        """Read a source entry."""
        d = _obj(doc, "source")
        frames = d.get("frames", [])
        if not isinstance(frames, list) or not all(isinstance(f, str) for f in frames):
            raise ValueError("source.frames: must be an array of strings")
        return cls(
            id=_str(d, "id", "source"),
            title=_str(d, "title", "source", ""),
            frames=tuple(FrameType(f) if f in FrameType._value2member_map_ else f for f in frames),
            active=_bool(d, "active", "source"),
            status=None if d.get("status") is None else SourceStatus.from_json(d["status"]),
        )


@dataclass(frozen=True)
class SubjectIndex:
    """What a service offers for one subject (schema ``index.v1``)."""

    subject: str
    resources: tuple[ResourceSpec, ...] = ()
    sources: tuple[SourceInfo, ...] = ()

    def to_json(self) -> dict[str, JSON]:
        """Return the ``index.v1`` document."""
        return {
            "subject": self.subject,
            "resources": [r.to_json() for r in self.resources],
            "sources": [s.to_json() for s in self.sources],
        }

    @classmethod
    def from_json(cls, doc: Any) -> SubjectIndex:
        """Read an ``index.v1`` document."""
        d = _obj(doc, "index")
        resources = d.get("resources", [])
        sources = d.get("sources", [])
        if not isinstance(resources, list) or not isinstance(sources, list):
            raise ValueError("index.resources and index.sources must be arrays")
        return cls(
            subject=_str(d, "subject", "index"),
            resources=tuple(ResourceSpec.from_json(r) for r in resources),
            sources=tuple(SourceInfo.from_json(s) for s in sources),
        )


ResumeToken = NewType("ResumeToken", str)
"""Opaque position in a live stream; pass it back to resume after the last event seen."""


@dataclass(frozen=True)
class LiveEvent:
    """One frame delivered to a live reader. ``truncated`` is True when frames before it were lost."""

    source: str
    frame: Frame
    resume: ResumeToken
    truncated: bool = False


# --- connection info ------------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class Endpoint:
    """Where the running service listens: a loopback ``url`` or a ``unix_socket``, with its bearer-token file."""

    url: str | None
    unix_socket: str | None
    token_file: str

    def __post_init__(self) -> None:
        if self.url is None and self.unix_socket is None:
            raise ValueError("Endpoint needs a url or a unix_socket")

    def to_json(self) -> dict[str, JSON]:
        """Return ``{"transport", "url", "unixSocket", "tokenFile"}``."""
        return {
            "transport": HTTP_TRANSPORT,
            "url": self.url,
            "unixSocket": self.unix_socket,
            "tokenFile": self.token_file,
        }

    @classmethod
    def from_json(cls, doc: Any) -> Endpoint:
        """Read the endpoint object of ``mcp info``."""
        d = _obj(doc, "endpoint")
        transport = d.get("transport", HTTP_TRANSPORT)
        if transport != HTTP_TRANSPORT:
            raise ValueError(f"endpoint.transport: unsupported {transport!r}")
        return cls(
            url=_opt_str(d, "url", "endpoint"),
            unix_socket=_opt_str(d, "unixSocket", "endpoint"),
            token_file=_str(d, "tokenFile", "endpoint"),
        )


@dataclass(frozen=True)
class McpInfo:
    """The ``<tool> mcp info --json`` document (schema ``svckit.mcp-info/1``): how a consumer connects."""

    protocol: str
    profile: str
    service: ServiceState
    endpoint: Endpoint | None
    stdio: tuple[str, ...]

    def to_json(self) -> dict[str, JSON]:
        """Return the ``svckit.mcp-info/1`` document."""
        return {
            "schema": MCP_INFO_SCHEMA,
            "protocol": self.protocol,
            "profile": self.profile,
            "service": self.service.to_json(),
            "endpoint": None if self.endpoint is None else self.endpoint.to_json(),
            "stdio": list(self.stdio),
        }

    @classmethod
    def from_json(cls, doc: Any) -> McpInfo:
        """Read the document (a mapping or its JSON text). Raises ValueError on a wrong ``schema`` or shape."""
        d = _obj(doc, "mcp info")
        if d.get("schema") != MCP_INFO_SCHEMA:
            raise ValueError(f"mcp info.schema: expected {MCP_INFO_SCHEMA!r}, got {d.get('schema')!r}")
        stdio = d.get("stdio")
        if not isinstance(stdio, list) or not stdio or not all(isinstance(a, str) for a in stdio):
            raise ValueError("mcp info.stdio: must be a non-empty array of strings")
        endpoint = d.get("endpoint")
        return cls(
            protocol=_str(d, "protocol", "mcp info"),
            profile=_str(d, "profile", "mcp info"),
            service=ServiceState.from_json(d.get("service")),
            endpoint=None if endpoint is None else Endpoint.from_json(endpoint),
            stdio=tuple(stdio),
        )
