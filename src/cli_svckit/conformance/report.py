"""Typed results of a conformance run."""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass

SKIPPED = "skipped: "


@dataclass(frozen=True)
class CheckResult:
    """Outcome of one check. A skipped check is ``ok`` with a ``detail`` starting with ``skipped:``."""

    id: str
    ok: bool
    detail: str = ""

    @property
    def skipped(self) -> bool:
        """True when the check did not run (it neither passed nor failed)."""
        return self.ok and self.detail.startswith(SKIPPED)


@dataclass(frozen=True)
class Report:
    """All results of one run, in execution order."""

    results: tuple[CheckResult, ...]
    target: str = ""

    def __iter__(self) -> Iterator[CheckResult]:
        return iter(self.results)

    @property
    def ok(self) -> bool:
        """True when no check failed."""
        return all(r.ok for r in self.results)

    @property
    def failed(self) -> tuple[CheckResult, ...]:
        """The failed checks."""
        return tuple(r for r in self.results if not r.ok)

    def get(self, check_id: str) -> CheckResult | None:
        """First result with this id, or ``None``."""
        return next((r for r in self.results if r.id == check_id), None)

    def failed_ids(self) -> list[str]:
        """Ids of the failed checks."""
        return [r.id for r in self.failed]

    def merge(self, other: Report, *, prefix: str = "") -> Report:
        """New report with ``other``'s results appended (ids prefixed with ``prefix``)."""
        extra = tuple(CheckResult(prefix + r.id, r.ok, r.detail) for r in other.results)
        return Report((*self.results, *extra), self.target)

    def to_json(self) -> dict[str, object]:
        """``{"target", "ok", "results": [{"id", "ok", "detail"}]}``."""
        return {
            "target": self.target,
            "ok": self.ok,
            "results": [{"id": r.id, "ok": r.ok, "detail": r.detail} for r in self.results],
        }

    def render(self) -> str:
        """Plain-text listing, one line per check, failures first marked ``FAIL``."""
        lines = []
        for r in self.results:
            mark = "SKIP" if r.skipped else ("ok  " if r.ok else "FAIL")
            lines.append(f"{mark} {r.id}" + (f": {r.detail}" if r.detail and not r.skipped else ""))
        bad = len(self.failed)
        lines.append(f"{len(self.results) - bad}/{len(self.results)} checks ok" + (f", {bad} FAILED" if bad else ""))
        return "\n".join(lines)
