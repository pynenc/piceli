"""Whose turn it is on a build host's Git directories (0.151.1).

Several services may run on one build host with one state directory: one
builds images, another publishes Nix releases. They fetch the same sources, so
they used to share one checkout per source: two jobs at once met on Git's
``index.lock``, and one could switch the commit while the other read it.

- :func:`own_checkout`: a job has its checkout for itself until it ends. The
  first free one is taken, so nobody waits; a second job of the same source
  gets a directory of its own, kept for next time.
- :func:`mirror_turn`: the mirror of a source is shared; jobs fetch into it
  one after the other.
- :func:`settle_git`: a lock file that Git left behind.

The turns are ``flock`` locks on files beside the directories: they end with
their process, however it ends.
"""

from __future__ import annotations

import contextlib
import fcntl
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import IO

#: A lock file of Git older than this belongs to a Git that is gone.
STALE_GIT_SECONDS = 60.0
#: Lock files Git makes directly in a repository's directory.
_GIT_LOCKS = ("index.lock", "HEAD.lock", "config.lock", "shallow.lock")


def _open(directory: Path) -> IO[str]:
    directory.parent.mkdir(parents=True, exist_ok=True)
    return open(directory.with_name(f"{directory.name}.lock"), "a+")


@contextlib.contextmanager
def own_checkout(checkouts: Path, name: str, kind: str = "") -> Iterator[Path]:
    """The checkout directory ``name`` that no other job uses while the block
    runs: ``checkouts/name``, else ``checkouts/2/name`` and so on. ``kind``
    is a folder of its own (``release``), so that one kind of job does not
    change the files, and their times, of another. The last part of the path
    is always ``name``: a development run is named after it."""
    base = checkouts / kind if kind else checkouts
    number = 1
    while True:
        found = (base if number == 1 else base / str(number)) / name
        lock = _open(found)
        try:
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            lock.close()
            number += 1
            continue
        with lock:
            yield found
        return


@contextlib.contextmanager
def mirror_turn(mirror: Path) -> Iterator[None]:
    """Wait until no other job writes ``mirror``, then have it alone. A block
    must not ask for the same mirror again."""
    with _open(mirror) as lock:
        fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
        yield


def settle_git(
    checkout: Path,
    *,
    clock: Callable[[], float] = time.time,
    sleep: Callable[[float], None] = time.sleep,
) -> None:
    """Wait for the lock files of another Git in ``checkout`` (a person's
    command, or the last Git of a service that was killed); one that is older
    than :data:`STALE_GIT_SECONDS` is removed. Call it in
    :func:`own_checkout`: no other job uses the checkout then."""
    for name in _GIT_LOCKS:
        path = checkout / ".git" / name
        while True:
            try:
                age = clock() - path.lstat().st_mtime
            except OSError:  # it is gone
                break
            if age >= STALE_GIT_SECONDS:
                with contextlib.suppress(OSError):
                    path.unlink()
                break
            sleep(0.2)
