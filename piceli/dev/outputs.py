"""Build once, promote (0.103.0): the outputs a development run publishes.

``piceli dev run --publish NAME=PATH --reads PATH`` stores the output of a
run that passed on its build host's development cache, under
``outputs/<name>/<key>/``. A host build step that declares ``reuse = NAME``
(:mod:`piceli.artifacts.host_build`) computes the same key over its staged
context and copies the stored output in instead of running its command
(:mod:`piceli.artifacts.host_execution`). Both sides use this module, so the
formula is one:

- the reads digest: sha256 over the sorted lines
  ``<path>\\0<sha256 of the content>\\0<x or ->\\n`` of every regular file
  under the reads paths (paths relative to the repository root on the run's
  side, to the context root on the builder's; POSIX separators; ``x`` when
  the file is executable);
- the key: sha256 of the canonical JSON (sorted keys, no spaces) of
  ``{"name", "reads_digest", "command", "profile"}``: the output's name, the
  digest, the run's argv and its profile name. 0.105.0: ``"env"`` (the run's
  ``--env`` variables, sorted) and ``"toolchain"`` (the digest of the
  toolchain probe's output, when the run asks for it) are added only when
  there is something to add, so a run without them keeps its 0.104.0 key.

0.105.0: the reads may come from several sources (a dev run) or contexts (a
host build): ``SOURCE:PATH``. A bare ``PATH`` is the root source's (the
build's default context). A digest line of another source starts with
``SOURCE:``; the root's lines do not, as before.

A stored entry is ``<key>/meta.json`` (name, key, reads_digest, command,
profile, run, created_at, bytes) and ``<key>/out/``: a published directory's
contents, or a published file by its name. It is written as
``.<key>.partial-*`` and renamed into place, files world-readable (the
builder reads them as another user); the newest :data:`KEEP` keys of a name
stay. The development cache's budget evicts them with the lineages, oldest
first (:func:`units`).

0.124.0: while a run is making an output, it holds a lock on a small file
next to the entries, ``.<key>.making-*`` (:func:`announce`). A host build
step that wants that key waits for it (:func:`making`) instead of making the
same output twice. The lock is the kernel's: it ends with the run's process,
however that ends, so nobody waits for a run that is gone.

Standard library only: the run's wrapper bundles it as ``piceli_dev_outputs``
(:func:`piceli.dev.jobs.wrapper_source`), and the builder image's ``piceli
build job-run`` imports it.

Importing this module is side-effect free.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import time
from collections.abc import Callable, Iterable, Mapping, Sequence
from pathlib import Path
from typing import Any

#: The directory of the outputs in a development cache.
OUTPUTS = "outputs"
#: The builder's variable naming the outputs directory it may reuse from.
OUTPUTS_ENV = "PICELI_DEV_OUTPUTS"
#: The keys kept per output name.
KEEP = 3
#: An output's name (a directory name; the same rule as a build's names).
NAME = re.compile(r"[a-z0-9][a-z0-9_-]{0,62}")
_PART = re.compile(r"[A-Za-z0-9._+@-]+")
_KEY = re.compile(r"[0-9a-f]{64}")
#: 0.105.0: a source or context name in ``SOURCE:PATH``.
_SOURCE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,62}")
#: 0.124.0: what a run id may look like where a build's log names it.
_RUN = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}")
#: A partial or replaced entry older than this is a crashed store's leftover.
STALE_SECONDS = 3600.0


def check_name(name: str) -> str:
    """``name`` when it is a valid output name.

    :raises ValueError: otherwise.
    """
    if not isinstance(name, str) or not NAME.fullmatch(name):
        raise ValueError(
            f"output name {str(name)[:64]!r}: lowercase letters, digits, - and _"
        )
    return name


def check_path(value: str, what: str = "path") -> str:
    """``value`` as a canonical relative POSIX path (``""`` for ``.``),
    without a trailing ``/``.

    :raises ValueError: an absolute path, ``..``, an empty or odd part.
    """
    text = str(value).strip()
    while text.startswith("./"):
        text = text[2:]
    text = text.rstrip("/")
    if text in ("", "."):
        return ""
    if text.startswith("/") or "\\" in text:
        raise ValueError(f"{what} {value!r}: a relative path inside the tree")
    for part in text.split("/"):
        if part in ("", ".", "..") or not _PART.fullmatch(part):
            raise ValueError(f"{what} {value!r}: a relative path inside the tree")
    return text


def under(path: str, reads: Sequence[str]) -> bool:
    """Whether ``path`` is one of ``reads`` or below one (``""``: all)."""
    return any(
        not item or path == item or path.startswith(item + "/") for item in reads
    )


def toolchain_digest(output: bytes) -> str:
    """0.105.0: the toolchain's identity in a key: the sha256 of its probe's
    output (``rustc --version``), whitespace at the ends removed."""
    return hashlib.sha256(output.strip()).hexdigest()


def split_read(item: str, what: str = "reads") -> tuple[str | None, str]:
    """0.105.0: ``SOURCE:PATH`` as ``(source, path)``; a bare ``PATH`` as
    ``(None, path)``. The path is made canonical by :func:`check_path`.

    :raises ValueError: an invalid source name or path.
    """
    head, colon, tail = str(item).partition(":")
    if not colon:
        return None, check_path(item, what)
    if not _SOURCE.fullmatch(head):
        raise ValueError(f"{what} {str(item)[:64]!r}: SOURCE is a source name")
    return head, check_path(tail, what)


def prefixed(
    entries: Iterable[tuple[str, str, bool]], source: str | None
) -> list[tuple[str, str, bool]]:
    """0.105.0: ``entries`` of a source other than the root (``None``) with
    ``SOURCE:`` before each path, as the digest lists them."""
    if source is None:
        return list(entries)
    return [(f"{source}:{path}", sha, x) for path, sha, x in entries]


def reads_digest(entries: Iterable[tuple[str, str, bool]]) -> str:
    """The reads digest of ``(path, sha256 hex, executable)`` entries."""
    lines = sorted(
        f"{path}\0{sha}\0{'x' if executable else '-'}\n"
        for path, sha, executable in entries
    )
    digest = hashlib.sha256()
    for line in lines:
        digest.update(line.encode("utf-8", "surrogateescape"))
    return digest.hexdigest()


def key(
    name: str,
    digest: str,
    command: Sequence[str],
    profile: str,
    env: Mapping[str, str] | None = None,
    toolchain: str | None = None,
) -> str:
    """The key of an output: what it is, what it read, how it was made.

    0.105.0: ``env`` (the run's declared variables) and ``toolchain`` (see
    :func:`toolchain_digest`) are in the key only when given: without them
    the key is the one of 0.104.0."""
    document: dict[str, Any] = {
        "name": name,
        "reads_digest": digest,
        "command": [str(part) for part in command],
        "profile": profile,
    }
    if env:
        document["env"] = {str(k): str(v) for k, v in env.items()}
    if toolchain:
        document["toolchain"] = toolchain
    text = json.dumps(document, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(text.encode()).hexdigest()


# ------------------------------------------------------------------ the run's side


def _git(repo: Path, *args: str, data: bytes | None = None) -> bytes:
    found = subprocess.run(
        ["git", "-C", str(repo), *args],
        input=data,
        capture_output=True,
        check=False,
    )
    if found.returncode != 0:
        raise ValueError(f"git {args[0]} failed in {repo.name}")
    return found.stdout


def _names(raw: bytes) -> list[str]:
    return [
        item.decode("utf-8", "surrogateescape") for item in raw.split(b"\0") if item
    ]


def _file_sha(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def tree_entries(
    repo: Path, reads: Sequence[str], commit: str | None = None
) -> tuple[list[tuple[str, str, bool]], str | None]:
    """The reads entries of a repository's tracked regular files under
    ``reads``, and why nothing may be published (``None``: it may).

    ``commit=None`` reads the working tree as a run ships it: the content
    on disk (a tracked file deleted there is left out), and a reads path
    that holds untracked files Git does not ignore is a reason (the
    builder's commit cannot have them). With ``commit`` the files of that
    commit. A reads path without a tracked file is a reason too.

    :raises ValueError: Git failed.
    """
    entries: list[tuple[str, str, bool]] = []
    if commit is None:
        for line in _names(_git(repo, "ls-files", "-z", "-s")):
            meta, _, path = line.partition("\t")
            mode = meta.split(" ")[0]
            if mode not in ("100644", "100755") or not under(path, reads):
                continue
            if any(item[0] == path for item in entries[-1:]):
                continue  # a conflict lists its stages
            local = repo / path
            try:
                info = local.lstat()
            except OSError:
                continue
            if not stat.S_ISREG(info.st_mode):
                continue
            entries.append((path, _file_sha(local), bool(info.st_mode & 0o111)))
        untracked = [
            path
            for path in _names(
                _git(repo, "ls-files", "-z", "--others", "--exclude-standard")
            )
            if under(path, reads)
        ]
        if untracked:
            shown = ", ".join(sorted(untracked)[:3])
            return entries, (
                f"untracked files under the reads paths ({shown}"
                + (", ..." if len(untracked) > 3 else "")
                + "): commit or ignore them"
            )
    else:
        blobs: list[tuple[str, str, bool]] = []
        for line in _names(_git(repo, "ls-tree", "-r", "-z", "--full-tree", commit)):
            meta, _, path = line.partition("\t")
            mode, kind, sha = (meta.split(" ") + ["", "", ""])[:3]
            if kind == "blob" and mode in ("100644", "100755") and under(path, reads):
                blobs.append((path, sha, mode == "100755"))
        if blobs:
            raw = _git(
                repo,
                "cat-file",
                "--batch",
                data="".join(f"{sha}\n" for _p, sha, _x in blobs).encode(),
            )
            at = 0
            for path, _sha, executable in blobs:
                end = raw.index(b"\n", at)
                size = int(raw[at:end].split(b" ")[2])
                content = raw[end + 1 : end + 1 + size]
                at = end + 1 + size + 1
                entries.append((path, hashlib.sha256(content).hexdigest(), executable))
    for item in reads:
        if not any(under(path, [item]) for path, _s, _x in entries):
            return entries, f"no tracked file under {item or '.'}"
    return entries, None


# ------------------------------------------------------------------ the store


def _readable(path: Path, executable: bool = False) -> None:
    os.chmod(path, 0o755 if executable else 0o644)


def _copy_tree(source: Path, dest: Path) -> int:
    """Copy ``source`` (a file or a directory) into the directory ``dest``:
    a directory's contents, a file by its name. Regular files and
    directories only (links and special files are left out), world-readable.
    Returns the bytes copied."""
    dest.mkdir(parents=True, exist_ok=True)
    os.chmod(dest, 0o755)
    total = 0
    if not source.is_dir():
        target = dest / source.name
        shutil.copyfile(source, target)
        _readable(target, bool(source.stat().st_mode & 0o111))
        return target.stat().st_size
    for current, directories, files in os.walk(source):
        here = Path(current)
        into = dest / here.relative_to(source)
        for name in list(directories):
            if (here / name).is_symlink():
                directories.remove(name)
                continue
            (into / name).mkdir(exist_ok=True)
            os.chmod(into / name, 0o755)
        for name in files:
            item = here / name
            info = item.lstat()
            if not stat.S_ISREG(info.st_mode):
                continue
            shutil.copyfile(item, into / name)
            _readable(into / name, bool(info.st_mode & 0o111))
            total += info.st_size
    return total


def read_meta(entry: Path) -> dict[str, Any]:
    """An entry's ``meta.json`` (``{}``: none, or unreadable)."""
    try:
        value = json.loads((entry / "meta.json").read_text())
    except (OSError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def _created(entry: Path) -> float:
    found = read_meta(entry).get("created_at")
    if isinstance(found, int | float) and not isinstance(found, bool):
        return float(found)
    try:
        return entry.stat().st_mtime
    except OSError:
        return 0.0


def _remove(path: Path) -> None:
    shutil.rmtree(path, ignore_errors=True)


def store(
    root: Path,
    name: str,
    output_key: str,
    source: Path,
    meta: Mapping[str, Any],
    *,
    now: float | None = None,
    keep: int = KEEP,
) -> dict[str, Any]:
    """Store ``source`` as ``root/<name>/<key>`` (``root``: a cache's
    ``outputs``), atomically; keep the newest ``keep`` keys of ``name``.
    Returns the entry's meta.

    :raises ValueError: an invalid name or key.
    :raises OSError: the copy failed (nothing is left of it).
    """
    check_name(name)
    if not _KEY.fullmatch(output_key):
        raise ValueError("an output key is 64 hex digits")
    now = time.time() if now is None else now
    base = root / name
    base.mkdir(parents=True, exist_ok=True)
    for directory in (root, base):
        try:
            os.chmod(directory, 0o755)
        except OSError:
            pass
    partial = base / f".{output_key}.partial-{os.getpid()}-{os.urandom(3).hex()}"
    old: Path | None = None
    try:
        partial.mkdir()
        os.chmod(partial, 0o755)
        size = _copy_tree(source, partial / "out")
        written = {
            **dict(meta),
            "name": name,
            "key": output_key,
            "created_at": now,
            "bytes": size,
            # 0.105.0: a reused directory replaces its target whole.
            "kind": "dir" if source.is_dir() else "file",
        }
        (partial / "meta.json").write_text(json.dumps(written, sort_keys=True))
        _readable(partial / "meta.json")
        final = base / output_key
        if final.exists():
            old = base / f".{output_key}.old-{os.urandom(3).hex()}"
            os.replace(final, old)
        os.replace(partial, final)
    finally:
        if partial.exists():
            _remove(partial)
        if old is not None:
            _remove(old)
    prune(base, keep, now=now)
    return written


class Making:
    """0.124.0: a run's claim that it is making an output: a locked file
    until :meth:`close` or the end of the process."""

    def __init__(self, path: Path, descriptor: int) -> None:
        self.path = path
        self._descriptor: int | None = descriptor

    def close(self) -> None:
        """Remove the file and give up its lock."""
        if self._descriptor is None:
            return
        self.path.unlink(missing_ok=True)
        os.close(self._descriptor)
        self._descriptor = None


def announce(root: Path, name: str, output_key: str, run: Any) -> Making:
    """Say that ``run`` is making ``name`` at ``output_key`` under ``root``
    (a cache's ``outputs``). The file is locked before it gets its name, so
    a reader never sees it without its lock.

    :raises ValueError: an invalid name or key.
    :raises OSError: the file could not be written or locked.
    """
    import fcntl

    check_name(name)
    if not _KEY.fullmatch(output_key):
        raise ValueError("an output key is 64 hex digits")
    base = root / name
    base.mkdir(parents=True, exist_ok=True)
    for directory in (root, base):
        with contextlib.suppress(OSError):
            os.chmod(directory, 0o755)
    mark = f"{os.getpid()}-{os.urandom(3).hex()}"
    fresh = base / f".{output_key}.claim-{mark}"
    path = base / f".{output_key}.making-{mark}"
    descriptor = os.open(fresh, os.O_CREAT | os.O_EXCL | os.O_RDWR, 0o644)
    try:
        fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        os.fchmod(descriptor, 0o644)  # the builder is another user
        os.write(descriptor, json.dumps({"run": str(run)}).encode())
        os.rename(fresh, path)
    except BaseException:
        fresh.unlink(missing_ok=True)
        os.close(descriptor)
        raise
    return Making(path, descriptor)


def _locked(path: Path) -> bytes | None:
    """The start of ``path`` while another process holds its lock, else
    ``None``. Reading is enough for the test: the builder has the cache
    read-only."""
    import fcntl

    try:
        descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError:
        return None
    try:
        if not stat.S_ISREG(os.fstat(descriptor).st_mode):
            return None
        try:
            fcntl.flock(descriptor, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except BlockingIOError:
            return os.read(descriptor, 4096)
        return None
    except OSError:  # a filesystem without locks: nobody to wait for
        return None
    finally:
        os.close(descriptor)


def making(root: Path, name: str, output_key: str) -> str | None:
    """0.124.0: the live run that is making ``name`` at ``output_key`` under
    ``root`` (``"unknown"`` when its file does not say), else ``None``."""
    if not NAME.fullmatch(name) or not _KEY.fullmatch(output_key):
        return None
    try:
        found = sorted((root / name).glob(f".{output_key}.making-*"))
    except OSError:
        return None
    for path in found:
        raw = _locked(path)
        if raw is None:
            continue
        try:
            run = json.loads(raw).get("run")
        except (ValueError, AttributeError):
            run = None
        return run if isinstance(run, str) and _RUN.fullmatch(run) else "unknown"
    return None


def prune(base: Path, keep: int = KEEP, *, now: float | None = None) -> list[str]:
    """Remove all but the newest ``keep`` keys under ``base`` (one name),
    and a crashed store's leftovers; the keys removed."""
    now = time.time() if now is None else now
    entries: list[Path] = []
    for item in base.iterdir() if base.is_dir() else ():
        if item.name.startswith(".") and (
            ".making-" in item.name or ".claim-" in item.name
        ):  # 0.124.0: what a killed run left; a live one holds its lock
            with contextlib.suppress(OSError):
                old = now - item.lstat().st_mtime > STALE_SECONDS
                if old and _locked(item) is None:
                    item.unlink()
            continue
        if not item.is_dir() or item.is_symlink():
            continue
        if item.name.startswith("."):
            try:
                stale = now - item.stat().st_mtime > STALE_SECONDS
            except OSError:
                stale = False
            if stale:
                _remove(item)
            continue
        entries.append(item)
    entries.sort(key=_created, reverse=True)
    removed = []
    for item in entries[keep:]:
        _remove(item)
        removed.append(item.name)
    return removed


def lookup(root: Path, name: str, output_key: str) -> Path | None:
    """The complete entry of ``name`` at ``output_key`` under ``root``, else
    ``None`` (a miss: nothing stored, or an entry being replaced)."""
    if not NAME.fullmatch(name) or not _KEY.fullmatch(output_key):
        return None
    entry = root / name / output_key
    meta = read_meta(entry)
    if meta.get("key") != output_key or meta.get("name") != name:
        return None
    return entry if (entry / "out").is_dir() else None


def copy_into(entry: Path, dest: Path) -> int:
    """Copy a stored entry's output into the directory ``dest`` (made when
    missing; a file there with a stored name is replaced). The bytes copied.

    :raises OSError: the copy failed.
    """
    return _copy_tree(entry / "out", dest)


def replace_into(entry: Path, dest: Path) -> int:
    """0.105.0: put a stored entry's output at ``dest``. A directory output
    *replaces* the directory ``dest`` whole: it is copied to a temporary
    sibling, then swapped in, so no file of an earlier build stays and a
    failure leaves the old directory as it was. A file output (or an entry
    stored before 0.105.0, whose kind is unknown) is copied into ``dest`` as
    :func:`copy_into` does. The bytes copied.

    :raises OSError: the copy or the swap failed (``dest`` is unchanged).
    """
    if read_meta(entry).get("kind") != "dir":
        return copy_into(entry, dest)
    parent = dest.parent
    parent.mkdir(parents=True, exist_ok=True)
    suffix = f"{os.getpid()}-{os.urandom(3).hex()}"
    fresh = parent / f".{dest.name}.piceli-new-{suffix}"
    aside = parent / f".{dest.name}.piceli-old-{suffix}"
    moved = False
    try:
        size = _copy_tree(entry / "out", fresh)
        if os.path.lexists(dest):
            os.rename(dest, aside)
            moved = True
        try:
            os.rename(fresh, dest)
        except OSError:
            if moved:
                os.rename(aside, dest)  # the old directory, as it was
                moved = False
            raise
    finally:
        if fresh.exists():
            _remove(fresh)
        if moved and os.path.lexists(aside):
            if aside.is_dir() and not aside.is_symlink():
                _remove(aside)
            else:
                aside.unlink(missing_ok=True)
    return size


def units(
    cache: Path,
) -> list[tuple[float, int, str, Callable[[], bool]]]:
    """The stored outputs of a development cache as budget units
    (``(created_at, bytes, "outputs/<name>/<key>", remove)``), for
    :func:`piceli.dev.pod.evict`."""
    found: list[tuple[float, int, str, Callable[[], bool]]] = []
    root = cache / OUTPUTS
    for base in sorted(root.iterdir()) if root.is_dir() else ():
        if not base.is_dir() or base.is_symlink():
            continue
        for entry in sorted(base.iterdir()):
            if entry.name.startswith(".") or not entry.is_dir():
                continue
            meta = read_meta(entry)
            size = meta.get("bytes")

            def remove(entry: Path = entry) -> bool:
                _remove(entry)
                return not entry.exists()

            found.append(
                (
                    _created(entry),
                    int(size) if isinstance(size, int) else 0,
                    f"{OUTPUTS}/{base.name}/{entry.name}",
                    remove,
                )
            )
    return found
