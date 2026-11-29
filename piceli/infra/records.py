"""Records-only commits of a source (0.99.0).

A :class:`~piceli.infra.Source` may declare ``records``: glob patterns of
repository paths that change no environment's run (release signatures,
build records). A push whose every changed path matches one of them starts
no run; the environment counts its commit as verified as its parent's.

The patterns match whole repository paths (``/`` between segments, no
leading ``/``):

- ``*`` matches any characters within one segment (never ``/``);
- ``**`` as a whole segment matches any number of segments, also none
  (``a/**/b`` matches ``a/b`` and ``a/x/y/b``); a trailing ``**`` matches
  everything inside (``config/**`` matches ``config/a`` and ``config/a/b``,
  not ``config``);
- ``?`` matches one character within a segment;
- a pattern ending in ``/`` names a directory: everything below it
  (``config/`` is ``config/**``).

Importing this module is side-effect free.
"""

from __future__ import annotations

import fnmatch
from collections.abc import Iterable, Sequence
from functools import lru_cache


def check_pattern(pattern: object) -> str:
    """``pattern`` when it is a valid records pattern.

    :raises ValueError: an empty, absolute or ``..`` pattern."""
    if not isinstance(pattern, str) or not pattern.strip():
        raise ValueError("a records pattern is a non-empty string")
    if pattern != pattern.strip() or "\\" in pattern:
        raise ValueError(f"records pattern {pattern!r} has spaces or a backslash")
    if pattern.startswith("/"):
        raise ValueError(f"records pattern {pattern!r} is relative (no leading /)")
    if ".." in pattern.split("/"):
        raise ValueError(f"records pattern {pattern!r} has a .. segment")
    return pattern


@lru_cache(maxsize=256)
def _segments(pattern: str) -> tuple[str, ...]:
    if pattern.endswith("/"):
        pattern += "**"
    parts = [part for part in pattern.split("/") if part]
    # Consecutive ``**`` are one.
    folded: list[str] = []
    for part in parts:
        if part == "**" and folded and folded[-1] == "**":
            continue
        folded.append(part)
    return tuple(folded)


def _match(pattern: tuple[str, ...], path: tuple[str, ...]) -> bool:
    if not pattern:
        return not path
    head, rest = pattern[0], pattern[1:]
    if head == "**":
        if not rest:  # a trailing ``**``: everything inside, not the name itself
            return bool(path)
        return any(_match(rest, path[i:]) for i in range(len(path) + 1))
    if not path or not fnmatch.fnmatchcase(path[0], head):
        return False
    return _match(rest, path[1:])


def matches(patterns: Sequence[str], path: str) -> bool:
    """Whether the repository path ``path`` matches one of ``patterns``."""
    parts = tuple(part for part in path.split("/") if part)
    if not parts:
        return False
    return any(_match(_segments(pattern), parts) for pattern in patterns)


def records_only(patterns: Sequence[str], paths: Iterable[str]) -> bool:
    """Whether ``paths`` is non-empty and every path matches ``patterns``."""
    found = list(paths)
    if not patterns or not found:
        return False
    return all(matches(patterns, path) for path in found)
