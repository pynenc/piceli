"""The budget of a build cache claim (0.35.0).

A cluster build Job (``piceli build job-run``) keeps its cargo targets,
staged contexts and blobs on a cache claim. On a storage class without
quotas (k3s ``local-path``) nothing stops that claim from growing past its
size until the node's disk is full. So before each build the Job measures
the claim and evicts the least recently used **units** (each
``target/<arch>-<page size>``, ``target/shared``, each ``stage/<name>`` and
``blobs``) while the cache holds more than its budget (by default 80% of
the claim) or its filesystem has less than 15% free.

Host builds record the units they use in ``.piceli-used.json`` at the
cache's root (:func:`mark_used`); a unit never recorded counts as used when
its directory last changed. The report (``piceli.cache-budget.v1``) goes
into the build receipt as ``cache``.

0.121.0: a docker build host (``piceli builder serve``) has the same check
on its cache volume: always the free-disk floor, and a size budget when its
``BuildHost(build_cache_max=)`` gives one. Such a host runs several builds
at once, so a build holds what it uses (:func:`in_use`) and a held unit is
counted, never evicted.

0.121.0: before any unit goes whole, the oldest cargo build units inside the
``target`` directories go (:mod:`piceli.artifacts.cargo_trim`), also in a
target that running builds use.

0.129.0: cargo's downloads (``cargo-home``) are a unit too, the last to go:
they are small and every Rust build uses them.

Importing this module is side-effect free.
"""

from __future__ import annotations

import fcntl
import json
import math
import os
import time
from collections.abc import Callable, Iterable, Iterator, Sequence
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import IO, Any

#: Environment variables of a build Job: its cache's budget in bytes and
#: the share of the filesystem to keep free.
MAX_BYTES_ENV = "PICELI_CACHE_MAX_BYTES"
MIN_FREE_ENV = "PICELI_CACHE_MIN_FREE_RATIO"
USED_FILE = ".piceli-used.json"
#: 0.121.0: one lock file per unit; a build holds a shared ``flock`` on it.
LOCKS = ".piceli-in-use"
#: 0.143.0: when each unit was last evicted, and why.
EVICTED_FILE = ".piceli-evicted.json"
MAX_EVICTED = 256
#: "No size budget": only the free-disk floor applies.
UNLIMITED = 1 << 62
#: With only the floor, a target used within a day goes whole only when less
#: than this share of the disk is free (its old units are trimmed before that).
_RECENT_SECONDS = 24 * 3600.0
_CRITICAL_RATIO = 0.05
#: Top-level directories whose children are units; other top-level
#: directories are one unit each.
_SPLIT = ("target", "stage")
#: 0.129.0: cargo's home on the cache (crates it downloaded and extracted).
CARGO_HOME = "cargo-home"
_EVICTABLE = (*_SPLIT, "blobs", CARGO_HOME)


def mark_used(cache: Path, units: Iterable[Path], now: float | None = None) -> None:
    """Record that a build uses ``units`` (directories under ``cache``) now."""
    now = time.time() if now is None else now
    names = []
    for unit in units:
        try:
            names.append(unit.relative_to(cache).as_posix())
        except ValueError:
            continue
    if not names:
        return
    try:
        cache.mkdir(parents=True, exist_ok=True)
        with (cache / f"{USED_FILE}.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            known = _used(cache)
            known.update(dict.fromkeys(names, now))
            partial = cache / f".{USED_FILE}.partial"
            partial.write_text(json.dumps(known, sort_keys=True))
            os.replace(partial, cache / USED_FILE)
    except OSError:
        pass  # bookkeeping, never a reason to fail a build


def _unit_lock(cache: Path, name: str) -> IO[str]:
    path = cache / LOCKS / f"{name.replace('/', '--')}.lock"
    path.parent.mkdir(parents=True, exist_ok=True)
    return path.open("a")


def hold(cache: Path, units: Iterable[Path]) -> list[IO[str]]:
    """0.121.0: keep ``units`` from being evicted until the returned files are
    closed (or the process ends). Waits while one is being evicted."""
    held: list[IO[str]] = []
    for unit in units:
        try:
            stream = _unit_lock(cache, unit.relative_to(cache).as_posix())
            held.append(stream)
            fcntl.flock(stream, fcntl.LOCK_SH)
        except (OSError, ValueError):
            continue  # as mark_used: never a reason to fail a build
    return held


@contextmanager
def in_use(cache: Path, units: Sequence[Path]) -> Iterator[None]:
    """0.121.0: :func:`hold` and :func:`mark_used` ``units`` for a block."""
    held = hold(cache, units)
    try:
        mark_used(cache, units)
        yield
    finally:
        for stream in held:
            stream.close()


@contextmanager
def _evicting(cache: Path) -> Iterator[None]:
    """One eviction at a time; the next one finds the room this one made."""
    try:
        stream = _unit_lock(cache, "evicting")
    except OSError:
        yield
        return
    with stream:
        fcntl.flock(stream, fcntl.LOCK_EX)
        yield


def _targets(cache: Path) -> list[Path]:
    return [unit for unit in _units(cache) if unit.parent.name == "target"]


def _used(cache: Path) -> dict[str, float]:
    try:
        value = json.loads((cache / USED_FILE).read_text())
    except (OSError, ValueError):
        return {}
    if not isinstance(value, dict):
        return {}
    return {str(k): float(v) for k, v in value.items() if isinstance(v, int | float)}


def _evicted(cache: Path) -> dict[str, dict[str, Any]]:
    try:
        value = json.loads((cache / EVICTED_FILE).read_text())
    except (OSError, ValueError):
        return {}
    return (
        {
            str(name): item
            for name, item in value.items()
            if isinstance(item, dict) and isinstance(item.get("at"), int | float)
        }
        if isinstance(value, dict)
        else {}
    )


def _note_evicted(cache: Path, names: Iterable[str], why: str, now: float) -> None:
    """0.143.0: so a later build can say why it started cold. Called while
    :func:`_evicting`: one writer at a time."""
    known = _evicted(cache)
    known.update({name: {"at": now, "for": why} for name in names})
    newest = sorted(known.items(), key=lambda item: -float(item[1]["at"]))
    partial = cache / f"{EVICTED_FILE}.partial"
    try:
        partial.write_text(json.dumps(dict(newest[:MAX_EVICTED]), sort_keys=True))
        os.replace(partial, cache / EVICTED_FILE)
    except OSError:
        pass  # bookkeeping, never a reason to fail a build


def why_cold(cache: Path, target: Path) -> dict[str, Any] | None:
    """0.143.0: why nothing compiled is in ``target`` now; ``None`` when
    something is. ``cold``: ``evicted``, with ``evicted_for`` (``over-budget``
    or ``filesystem-low``) and ``evicted_at``; or ``new``: this cache never
    evicted it, so it was never built here or a person removed it."""
    try:
        if any(target.iterdir()):
            return None
    except FileNotFoundError:
        pass
    except OSError:
        return None  # it cannot be read: nothing to say
    try:
        found = _evicted(cache).get(target.relative_to(cache).as_posix())
    except ValueError:
        return None
    if found is None:
        return {"cold": "new"}
    at = datetime.fromtimestamp(float(found["at"]), UTC)
    return {
        "cold": "evicted",
        "evicted_for": str(found.get("for")),
        "evicted_at": at.strftime("%Y-%m-%dT%H:%M:%SZ"),
    }


def _units(cache: Path) -> list[Path]:
    found: list[Path] = []
    for name in _EVICTABLE:
        top = cache / name
        if not top.is_dir() or top.is_symlink():
            continue
        if name in _SPLIT:
            found += sorted(
                child
                for child in top.iterdir()
                if child.is_dir() and not child.is_symlink()
            )
        else:
            found.append(top)
    return found


def enforce(
    cache: Path,
    max_bytes: int,
    *,
    min_free_ratio: float = 0.0,
    now: float | None = None,
) -> dict[str, Any]:
    """Evict least recently used units while ``cache`` is over ``max_bytes``
    or its filesystem has less than ``min_free_ratio`` free; the report.

    0.121.0: a unit a build holds (:func:`in_use`) stays; the report's
    ``in_use`` names those that would have gone. Old cargo units inside the
    targets go first (``trimmed_units``, ``trimmed_bytes``)."""
    with _evicting(cache):
        return _enforce(cache, max_bytes, min_free_ratio, now)


def _enforce(
    cache: Path, max_bytes: int, min_free_ratio: float, now: float | None
) -> dict[str, Any]:
    from piceli.artifacts.cargo_trim import WAIT_SECONDS, trim
    from piceli.dev import pod
    from piceli.dev.pod import _remove_tree, du, other_bytes, shrink

    now = time.time() if now is None else now
    used = _used(cache)
    units: list[tuple[float, int, str, Callable[[], bool]]] = []
    busy: list[str] = []
    skip = (*_EVICTABLE, USED_FILE, f"{USED_FILE}.lock", LOCKS, EVICTED_FILE)

    def low(ratio: float) -> bool:
        free, disk = pod.filesystem(cache)
        return disk > 0 and free < disk * ratio

    # Only a critically full disk makes a build wait for another one's cargo;
    # otherwise the next build trims what is busy now.
    wait = WAIT_SECONDS if low(_CRITICAL_RATIO) else 0.0
    floor_only = max_bytes >= UNLIMITED
    if floor_only:  # nothing is measured until old units were not enough
        trimmed = trim(_targets(cache), lambda _freed: low(min_free_ratio), wait=wait)
        if not low(min_free_ratio):
            return _with_trim({"evicted": [], "at": now}, trimmed)
    sizes = {path: du(path) for path in _units(cache)}
    other, _at = other_bytes(cache, skip, now)
    if not floor_only:
        total = other + sum(sizes.values())
        trimmed = trim(
            _targets(cache),
            lambda freed: total - freed > max_bytes or low(min_free_ratio),
            wait=wait,
        )
        for path, freed in trimmed["freed"].items():
            sizes[path] = max(0, sizes.get(path, 0) - freed)
    for path in _units(cache):
        name = path.relative_to(cache).as_posix()
        try:
            at = used.get(name, path.stat().st_mtime)
        except OSError:
            continue

        def remove(path: Path = path, name: str = name, at: float = at) -> bool:
            kept = path.parent.name == "target" or name == CARGO_HOME
            recent = kept and now - at < _RECENT_SECONDS
            if floor_only and recent and not low(_CRITICAL_RATIO):
                return False
            with _unit_lock(cache, name) as lock:
                try:
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    busy.append(name)
                    return False
                _remove_tree(path)
            return True

        order = math.inf if name == CARGO_HOME else at
        units.append((order, sizes.get(path, 0), name, remove))
    report = shrink(cache, units, 0, other, max_bytes, min_free_ratio)
    if report["evicted"]:
        _note_evicted(cache, report["evicted"], str(report.get("evicted_for")), now)
        left = _used(cache)
        for name in report["evicted"]:
            left.pop(name, None)
        try:
            (cache / USED_FILE).write_text(json.dumps(left, sort_keys=True))
        except OSError:
            pass
    if busy:
        report["in_use"] = busy
    report["at"] = now
    return _with_trim(report, trimmed)


def _with_trim(report: dict[str, Any], trimmed: dict[str, Any]) -> dict[str, Any]:
    if trimmed["units"]:
        report["trimmed_units"] = trimmed["units"]
        report["trimmed_bytes"] = sum(trimmed["freed"].values())
    return report


def from_environment(
    cache: Path, environ: Any = None, say: Any = None
) -> dict[str, Any] | None:
    """:func:`enforce` with the Job's budget (:data:`MAX_BYTES_ENV`); ``None``
    when the Job declares none.

    0.121.0: with only :data:`MIN_FREE_ENV` the floor applies alone; the cache
    is then measured only when the disk is under it (measuring a large cache
    takes minutes)."""
    environ = os.environ if environ is None else environ
    try:
        max_bytes = int(environ.get(MAX_BYTES_ENV) or 0)
        min_free = float(environ.get(MIN_FREE_ENV) or 0)
    except ValueError:
        return None
    if (max_bytes <= 0 and min_free <= 0) or not cache.is_dir():
        return None
    from piceli.artifacts.cargo_trim import remove_old_layout

    old = remove_old_layout(_targets(cache))
    if old["units"] and say is not None:
        say(
            f"[build] cache: removed {old['units']} unit(s) of an older cargo's "
            f"layout ({old['bytes'] / 2**30:.1f} GiB)"
        )
    if max_bytes <= 0:
        from piceli.dev.pod import filesystem

        free, total = filesystem(cache)
        if free >= total * min_free:
            return None
        max_bytes = UNLIMITED
    report = enforce(cache, max_bytes, min_free_ratio=min_free)
    if say is not None:
        gib = 2**30
        if report.get("trimmed_units"):
            say(
                f"[build] cache trimmed: {report['trimmed_units']} old cargo unit(s) "
                f"({report['trimmed_bytes'] / gib:.1f} GiB)"
            )
        if report["evicted"]:
            say(
                f"[build] cache budget: evicted {', '.join(report['evicted'])} "
                f"({report['freed_bytes'] / gib:.1f} GiB, {report.get('evicted_for')})"
            )
        if report.get("over_budget") or report.get("fs_low"):
            limit = "" if max_bytes == UNLIMITED else f" of {max_bytes / gib:.1f} GiB"
            busy = report.get("in_use")
            say(
                f"[build] cache over budget: {report['used_bytes'] / gib:.1f} GiB"
                + limit
                + (", its disk is nearly full" if report["fs_low"] else "")
                + (f"; running builds use {', '.join(busy)}" if busy else "")
            )
    return report


def job_env(storage: str, budget: float) -> list[dict[str, str]]:
    """The build Job's budget variables for a claim of ``storage``."""
    from piceli.dev.model import bytes_of
    from piceli.dev.pod import MIN_FREE_RATIO

    return [
        {"name": MAX_BYTES_ENV, "value": str(int(bytes_of(storage) * budget))},
        {"name": MIN_FREE_ENV, "value": str(MIN_FREE_RATIO)},
    ]


def container_env(max_bytes: int | None) -> dict[str, str]:
    """0.121.0: a docker build host's variables: the floor, and the size
    budget when the host declares one."""
    from piceli.dev.pod import MIN_FREE_RATIO

    env = {MIN_FREE_ENV: str(MIN_FREE_RATIO)}
    if max_bytes:
        env[MAX_BYTES_ENV] = str(max_bytes)
    return env
