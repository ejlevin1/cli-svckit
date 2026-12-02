"""Provider-side many-to-many index between subjects and items (e.g. resource or run names)."""

from __future__ import annotations

import json
from collections.abc import Callable
from pathlib import Path

from cli_svckit.rcfile import _write_atomic  # the one atomic-write helper of the package

from .match import validate_subject

FILE_NAME = "subjects.json"


class SubjectStore:
    """Which items belong to which subject, and the other way round.

    ``directory`` (optional) persists the index to ``<directory>/subjects.json`` after every change; an existing
    file is loaded on construction (a corrupt file is ignored: the index starts empty). Lookups are dict reads,
    so an unknown subject answers immediately with an empty set.
    """

    def __init__(self, directory: Path | None = None) -> None:
        self._path = None if directory is None else Path(directory) / FILE_NAME
        self._by_subject: dict[str, set[str]] = {}
        self._by_item: dict[str, set[str]] = {}
        self._listeners: list[Callable[[str], None]] = []
        if self._path is not None:
            self._load()

    def _load(self) -> None:
        assert self._path is not None
        try:
            doc = json.loads(self._path.read_text(encoding="utf-8"))
            for subject, items in doc["subjects"].items():
                for item in items:
                    self._link(str(subject), str(item))
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            self._by_subject.clear()
            self._by_item.clear()

    def _save(self) -> None:
        if self._path is None:
            return
        doc = {"v": 1, "subjects": {s: sorted(i) for s, i in sorted(self._by_subject.items())}}
        _write_atomic(self._path, (json.dumps(doc, indent=2) + "\n").encode("utf-8"))

    def _link(self, subject: str, item: str) -> bool:
        items = self._by_subject.setdefault(subject, set())
        if item in items:
            return False
        items.add(item)
        self._by_item.setdefault(item, set()).add(subject)
        return True

    def _notify(self, subject: str) -> None:
        for cb in list(self._listeners):
            cb(subject)

    def add_listener(self, cb: Callable[[str], None]) -> Callable[[], None]:
        """Call ``cb(subject)`` after each change of a subject's items; returns the remover."""
        self._listeners.append(cb)
        return lambda: self._listeners.remove(cb) if cb in self._listeners else None

    def add(self, subject: str, item: str) -> bool:
        """Link ``item`` to ``subject`` (validated); True when the link is new."""
        validate_subject(subject)
        if not self._link(subject, item):
            return False
        self._save()
        self._notify(subject)
        return True

    def remove(self, subject: str, item: str) -> bool:
        """Unlink ``item`` from ``subject``; True when the link existed."""
        items = self._by_subject.get(subject)
        if not items or item not in items:
            return False
        items.discard(item)
        if not items:
            del self._by_subject[subject]
        subjects = self._by_item[item]
        subjects.discard(subject)
        if not subjects:
            del self._by_item[item]
        self._save()
        self._notify(subject)
        return True

    def forget_subject(self, subject: str) -> bool:
        """Drop ``subject`` and all its links."""
        items = self._by_subject.pop(subject, None)
        if not items:
            return False
        for item in items:
            subjects = self._by_item.get(item)
            if subjects is not None:
                subjects.discard(subject)
                if not subjects:
                    del self._by_item[item]
        self._save()
        self._notify(subject)
        return True

    def items(self, subject: str) -> frozenset[str]:
        """Items of ``subject`` (empty for an unknown subject)."""
        return frozenset(self._by_subject.get(subject, ()))

    def subjects(self, item: str | None = None) -> frozenset[str]:
        """Subjects linked to ``item``, or every known subject when ``item`` is ``None``."""
        if item is None:
            return frozenset(self._by_subject)
        return frozenset(self._by_item.get(item, ()))

    def __contains__(self, subject: object) -> bool:
        return subject in self._by_subject

    def __len__(self) -> int:
        return len(self._by_subject)
