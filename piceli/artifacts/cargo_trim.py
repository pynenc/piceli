"""Trim old build units inside cargo target directories (0.121.0).

A target directory every build uses is never idle, so evicting it whole either
never happens or makes the next build cold. Most of it is old: each changed
crate leaves its previous output behind for good. This module removes the
**units** not used for the longest time. A unit is everything of one
``<name>-<hash>`` in a profile's ``deps``, ``.fingerprint``, ``build`` and
``incremental``; since cargo 1.100 it is one directory,
``build/<name>/<hash>``. A profile may hold both.

Why it is safe while other builds run:

- cargo holds an exclusive ``flock`` on the profile's lock files while it
  works; a trim takes the same locks first, so the two never overlap.
- cargo rebuilds a unit whose files are missing. A unit removed too early
  costs a compilation, never a wrong result.
- the finished programs (``<profile>/<name>``) are not units and stay.

A unit's last use is when its fingerprint was written or last read. With
Linux's default ``relatime`` a second read within a day may go unrecorded, so a
unit that was read again counts as used up to a day later. On a ``noatime``
mount only the write counts: units in use may then be rebuilt.

Importing this module is side-effect free.
"""

from __future__ import annotations

import fcntl
import os
import re
import shutil
import time
from collections.abc import Callable, Iterator, Sequence
from contextlib import ExitStack
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

UNIT_DIRS = ("deps", ".fingerprint", "build", "incremental")
#: Every lock file a cargo version may take on a profile.
CARGO_LOCKS = (".cargo-lock", ".cargo-build-lock", ".cargo-artifact-lock")
#: A unit used less than this ago stays.
MIN_IDLE_SECONDS = 3600.0
#: How long a trim waits, in all, for profiles a running cargo holds.
WAIT_SECONDS = 600.0
_READ_AGAIN = 24 * 3600.0
_HASH = re.compile(r"-([0-9a-f]{16})$")
_BARE_HASH = re.compile(r"[0-9a-f]{16}")


@dataclass
class _Unit:
    profile: Path
    paths: list[Path] = field(default_factory=list)
    used: float = 0.0  # its last recorded use
    order: float = 0.0  # its latest possible use


def profiles(target: Path) -> list[Path]:
    """The cargo profile directories of a target directory
    (``[<triple>/]<profile>``)."""
    found = []
    for pattern in ("*/.cargo-lock", "*/*/.cargo-lock"):
        for item in target.glob(pattern):
            if (item.parent / "build").is_dir() or (item.parent / "deps").is_dir():
                found.append(item.parent)
    return sorted(found)


def _key(folder: str, name: str) -> str | None:
    if folder == "incremental":
        return f"incremental/{name}"
    found = _HASH.search(name.split(".", 1)[0])
    return found.group(1) if found else None


def _times(path: Path) -> Iterator[tuple[float, float]]:
    try:
        stat = path.lstat()
        yield stat.st_mtime, 0.0
        if path.is_dir() and not path.is_symlink():
            for entry in os.scandir(path):
                if entry.is_file(follow_symlinks=False):
                    inner = entry.stat(follow_symlinks=False)
                    yield inner.st_mtime, inner.st_atime
    except OSError:
        return


def _nested(profile: Path) -> Iterator[tuple[str, Path]]:
    """cargo 1.100's units: ``build/<name>/<hash>``."""
    root = profile / "build"
    if not root.is_dir() or root.is_symlink():
        return
    for package in root.iterdir():
        if _key("build", package.name) or package.is_symlink():
            continue
        for entry in package.iterdir() if package.is_dir() else ():
            if _BARE_HASH.fullmatch(entry.name) and entry.is_dir():
                yield f"{package.name}/{entry.name}", entry


def _units(profile: Path) -> list[_Unit]:
    return [*_nested_units(profile), *_flat_units(profile, UNIT_DIRS)]


def _nested_units(profile: Path) -> list[_Unit]:
    units: dict[str, _Unit] = {}
    for key, entry in _nested(profile):
        unit = units.setdefault(key, _Unit(profile, [entry]))
        for folder in (entry, entry / "fingerprint"):
            for written, read in _times(folder):
                again = folder != entry and read > written
                used = read if again else written
                unit.used = max(unit.used, used)
                unit.order = max(unit.order, used + (_READ_AGAIN if again else 0))
    return list(units.values())


def _flat_units(profile: Path, folders: Sequence[str]) -> list[_Unit]:
    units: dict[str, _Unit] = {}
    for folder in folders:
        root = profile / folder
        if not root.is_dir() or root.is_symlink():
            continue
        for entry in root.iterdir():
            key = _key(folder, entry.name)
            if key is None:
                continue
            unit = units.setdefault(key, _Unit(profile))
            unit.paths.append(entry)
            for written, read in _times(entry):
                # Reads count for fingerprints: cargo reads them on every use,
                # and nothing else does. (A backup may read everything.)
                again = folder == ".fingerprint" and read > written
                used = read if again else written
                unit.used = max(unit.used, used)
                unit.order = max(unit.order, used + (_READ_AGAIN if again else 0))
    return list(units.values())


def _size(path: Path) -> int:
    """Bytes freed by removing ``path`` (hard-linked files stay elsewhere)."""
    total = 0
    todo = [path]
    while todo:
        item = todo.pop()
        try:
            stat = item.lstat()
            if item.is_dir() and not item.is_symlink():
                todo.extend(item.iterdir())
            elif stat.st_nlink == 1:
                total += stat.st_blocks * 512
        except OSError:
            continue
    return total


def _remove(unit: _Unit) -> int:
    freed = 0
    # The fingerprint goes first: a trim killed half-way leaves a unit cargo
    # rebuilds, never one it takes for fresh.
    for path in sorted(unit.paths, key=lambda p: p.parent.name != ".fingerprint"):
        size = _size(path)
        if (path / "fingerprint").is_dir():
            shutil.rmtree(path / "fingerprint", ignore_errors=True)
        if path.is_dir() and not path.is_symlink():
            shutil.rmtree(path, ignore_errors=True)
        else:
            path.unlink(missing_ok=True)
        freed += size
    return freed


def _lock(profile: Path, stack: ExitStack) -> bool:
    """Take every cargo lock of ``profile`` without waiting."""
    for name in CARGO_LOCKS:
        path = profile / name
        if name != CARGO_LOCKS[0] and not path.exists():
            continue
        stream = stack.enter_context(path.open("a"))
        try:
            fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return False
    return True


def remove_old_layout(
    targets: list[Path], *, now: float | None = None
) -> dict[str, int]:
    """Remove what cargo before 1.100 left in profiles a newer cargo uses now;
    ``{"units", "bytes"}``.

    No newer cargo reads those files, so they go without waiting for the disk
    to fill. Only units surely unused for a day go: a host that builds with
    an old and a new toolchain keeps both warm. Profiles where a cargo runs
    are left for the next build."""
    now = time.time() if now is None else now
    count = freed = 0
    for target in targets:
        for profile in profiles(target):
            if (
                not (profile / ".fingerprint").is_dir()
                and not (profile / "deps").is_dir()
            ):
                continue
            if next(_nested(profile), None) is None:
                continue
            with ExitStack() as held:
                try:
                    if not _lock(profile, held):
                        continue
                    for unit in _flat_units(profile, UNIT_DIRS[:3]):
                        if now - unit.order >= _READ_AGAIN:
                            freed += _remove(unit)
                            count += 1
                except OSError:
                    continue
    return {"units": count, "bytes": freed}


def trim(
    targets: list[Path],
    needed: Callable[[int], bool],
    *,
    now: float | None = None,
    min_idle: float = MIN_IDLE_SECONDS,
    wait: float = WAIT_SECONDS,
    pause: float = 0.5,
) -> dict[str, Any]:
    """Remove the least recently used units of ``targets`` while
    ``needed(freed_bytes)``; ``{"units", "freed": {target: bytes}, "busy"}``.

    Profiles nobody builds in go first, together, oldest unit first. Then,
    while still needed, each profile a cargo held is tried until its lock is
    free or ``wait`` seconds have passed (the build that asks would wait for
    that lock anyway)."""
    now = time.time() if now is None else now
    freed: dict[Path, int] = dict.fromkeys(targets, 0)
    count = 0
    pending = [(target, item) for target in targets for item in profiles(target)]

    def attempt(items: list[tuple[Path, Path]]) -> list[tuple[Path, Path]]:
        nonlocal count
        busy = []
        with ExitStack() as held:
            units: list[tuple[_Unit, Path]] = []
            for target, profile in items:
                with ExitStack() as own:
                    try:
                        if not _lock(profile, own):
                            busy.append((target, profile))
                            continue
                        units += [(unit, target) for unit in _units(profile)]
                    except OSError:
                        continue
                    held.push(own.pop_all().__exit__)
            for unit, target in sorted(units, key=lambda item: item[0].order):
                if not needed(sum(freed.values())):
                    return []
                if now - unit.used < min_idle:
                    continue
                try:
                    freed[target] += _remove(unit)
                    count += 1
                except OSError:
                    continue
        return busy

    deadline = time.monotonic() + wait
    if needed(0):
        pending = attempt(pending)
        while pending and needed(sum(freed.values())):
            if time.monotonic() >= deadline:
                break
            time.sleep(pause)
            for item in list(pending):
                if not attempt([item]):
                    pending.remove(item)
        else:
            pending = []
    else:
        pending = []
    return {
        "units": count,
        "freed": freed,
        "busy": [str(profile) for _target, profile in pending],
    }
