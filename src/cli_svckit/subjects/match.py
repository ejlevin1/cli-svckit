"""Subject URIs: validation and pattern matching (stdlib only, no protocol types)."""

from __future__ import annotations

import fnmatch
import re
from collections.abc import Iterable, Mapping

from cli_svckit.api.types import JSON, SubjectPattern

MAX_SUBJECT_LENGTH = 512
"""Longest accepted subject URI, in characters."""

_URI = re.compile(r"[A-Za-z][A-Za-z0-9+.\-]*:(?:[A-Za-z0-9\-._~:/?#\[\]@!$&'()*+,;=]|%[0-9A-Fa-f]{2})*")


def validate_subject(uri: str) -> str:
    """Return ``uri`` when it is an RFC 3986 absolute URI (scheme required) of at most 512 characters.

    Only ASCII URI characters are accepted (anything else must be percent-encoded). Raises :class:`ValueError`.
    """
    if not isinstance(uri, str) or not uri:
        raise ValueError("subject must be a non-empty string")
    if len(uri) > MAX_SUBJECT_LENGTH:
        raise ValueError(f"subject is longer than {MAX_SUBJECT_LENGTH} characters")
    if not _URI.fullmatch(uri):
        raise ValueError("subject must be an absolute RFC 3986 URI (scheme:...) with only URI characters")
    return uri


def match_subject(
    uri: str,
    patterns: Iterable[SubjectPattern],
    attrs: Mapping[str, JSON] | None = None,
) -> bool:
    """True when some pattern's glob matches the whole ``uri`` and all of its attribute filters equal ``attrs``.

    Globs are ``fnmatch``-style and case-sensitive (``*`` ``?`` ``[seq]``; ``*`` also crosses ``/``). A pattern
    without attribute filters ignores ``attrs``; a pattern with filters needs every key present and equal.
    """
    given = attrs or {}
    for pattern in patterns:
        if not fnmatch.fnmatchcase(uri, pattern.glob):
            continue
        if all(k in given and given[k] == v for k, v in pattern.attrs.items()):
            return True
    return False
