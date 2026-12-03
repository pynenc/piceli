"""Debug symbols of builds, kept by GNU build id (0.100.0).

A host build can declare a directory of symbol files (``[output] symbols``).
Every ELF (Executable and Linkable Format) file in it that carries a
``NT_GNU_BUILD_ID`` note is kept here under that id, so a debugger or a
profiler can fetch the symbols of the exact binary it looks at (served by
:mod:`piceli.infra.symbols_server`).

* :func:`read_build_id` reads the note in pure Python (32 and 64 bit, both
  byte orders); a file that is not ELF, or has no build id, has none.
* :class:`SymbolStore` keeps ``<root>/<id[:2]>/<id>.debug`` and a small JSON
  index (``<root>/index.json``: when each id was added, its size, the
  references that recorded it, whether it is pinned). Writes are atomic.
* Retention is its own, apart from the build cache prune: the newest
  :data:`DEFAULT_KEEP` ids stay, and every pinned id (one a release or deploy
  recorded) stays for good until it is unpinned by hand.
* 0.101.0: the ids of the images a deployed environment runs are kept like
  pinned ones (``deployed``, :meth:`SymbolStore.keep_deployed`, set from the
  controller's status by ``builder serve``), and stop being kept that way
  when no environment runs them; a pin by hand is never touched.
* 0.101.0: a symbol file can be moved: its source is removed once a copy of
  the same size is kept (:func:`collect` with ``remove``, and
  :meth:`SymbolStore.index_directory` with ``move``), so the folder a build
  writes does not grow by one file per build.

Importing this module runs nothing.
"""

from __future__ import annotations

import contextlib
import fcntl
import json
import os
import re
import shutil
import struct
import tempfile
import threading
import time
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, BinaryIO, cast

#: Newest ids kept by :meth:`SymbolStore.prune` (pinned ids are kept besides).
DEFAULT_KEEP = 30
INDEX_REVISION = "piceli.symbols-index.v1"
#: A build id is 20 bytes (SHA-1) or 32 bytes (SHA-256), as lower-case hex.
BUILD_ID = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")

_SHT_NOTE = 7
_PT_NOTE = 4
_NT_GNU_BUILD_ID = 3
_MAX_NOTE_BYTES = 1 << 20
_MAX_TABLE_BYTES = 1 << 20


# --------------------------------------------------------------- ELF notes
def _notes(data: bytes, order: str) -> Iterator[tuple[bytes, int, bytes]]:
    """``(name, type, desc)`` of each note in ``data`` (4-byte aligned)."""
    position = 0
    while position + 12 <= len(data):
        namesz, descsz, kind = struct.unpack_from(order + "III", data, position)
        position += 12
        name_end = position + namesz
        desc_start = position + ((namesz + 3) & ~3)
        desc_end = desc_start + descsz
        if name_end > len(data) or desc_end > len(data):
            return
        yield data[position:name_end], kind, data[desc_start:desc_end]
        position = desc_start + ((descsz + 3) & ~3)


def build_id_of_notes(data: bytes, order: str = "<") -> str | None:
    """The hex ``NT_GNU_BUILD_ID`` in the note bytes ``data``, else ``None``.

    ``order`` is ``"<"`` (little endian) or ``">"`` (big endian). Only 20 and
    32 byte ids count.
    """
    for name, kind, desc in _notes(data, order):
        if kind == _NT_GNU_BUILD_ID and name == b"GNU\x00" and len(desc) in (20, 32):
            return desc.hex()
    return None


def _read_at(stream: BinaryIO, offset: int, size: int, limit: int) -> bytes | None:
    if offset <= 0 or size <= 0 or size > limit:
        return None
    stream.seek(offset)
    data = stream.read(size)
    return data if len(data) == size else None


def read_build_id(path: Path) -> str | None:
    """The GNU build id of the ELF file ``path`` (lower-case hex), else ``None``.

    ``None``: not ELF, truncated, or no ``NT_GNU_BUILD_ID`` note. Looks at the
    note sections first (a ``.debug`` file keeps its sections, not its
    segments), then at the note segments.
    """
    try:
        with path.open("rb") as stream:
            return _read_build_id(stream)
    except (OSError, struct.error):
        return None


def _read_build_id(stream: BinaryIO) -> str | None:
    ident = stream.read(16)
    if len(ident) < 16 or ident[:4] != b"\x7fELF" or ident[4] not in (1, 2):
        return None
    if ident[5] not in (1, 2):
        return None
    order = "<" if ident[5] == 1 else ">"
    wide = ident[4] == 2
    if wide:
        header = stream.read(48)
        if len(header) < 48:
            return None
        (_, _, _, _, phoff, shoff, _, _, phentsize, phnum, shentsize, shnum, _) = (
            struct.unpack(order + "HHIQQQIHHHHHH", header)
        )
    else:
        header = stream.read(36)
        if len(header) < 36:
            return None
        (_, _, _, _, phoff, shoff, _, _, phentsize, phnum, shentsize, shnum, _) = (
            struct.unpack(order + "HHIIIIIHHHHHH", header)
        )
    # (type, offset, size) of each note section, then each note segment.
    places: list[tuple[int, int]] = []
    table = (
        _read_at(stream, shoff, shentsize * shnum, _MAX_TABLE_BYTES)
        if shnum and shentsize >= (64 if wide else 40)
        else None
    )
    for index in range(shnum if table else 0):
        base = index * shentsize
        if wide:
            _, kind, _, _, offset, size = struct.unpack_from(
                order + "IIQQQQ", table or b"", base
            )
        else:
            _, kind, _, _, offset, size = struct.unpack_from(
                order + "IIIIII", table or b"", base
            )
        if kind == _SHT_NOTE:
            places.append((offset, size))
    segments = (
        _read_at(stream, phoff, phentsize * phnum, _MAX_TABLE_BYTES)
        if phnum and phentsize >= (56 if wide else 32)
        else None
    )
    for index in range(phnum if segments else 0):
        base = index * phentsize
        if wide:
            kind, _, offset, _, _, size = struct.unpack_from(
                order + "IIQQQQ", segments or b"", base
            )
        else:
            kind, offset, _, _, size = struct.unpack_from(
                order + "IIIII", segments or b"", base
            )
        if kind == _PT_NOTE:
            places.append((offset, size))
    for offset, size in places:
        data = _read_at(stream, offset, size, _MAX_NOTE_BYTES)
        found = build_id_of_notes(data, order) if data else None
        if found is not None:
            return found
    return None


# ------------------------------------------------------------------- store
@dataclass
class SymbolScan:
    """What indexing a directory did."""

    added: list[str] = field(default_factory=list)
    existing: list[str] = field(default_factory=list)
    skipped: int = 0
    #: 0.101.0 (``move``): sources removed once kept, and those that could
    #: not be removed.
    removed: int = 0
    not_removed: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "added": sorted(self.added),
            "existing": sorted(self.existing),
            "skipped": self.skipped,
            "removed": self.removed,
            "not_removed": self.not_removed,
        }

    def merge(self, other: SymbolScan) -> None:
        self.added += other.added
        self.existing += other.existing
        self.skipped += other.skipped
        self.removed += other.removed
        self.not_removed += other.not_removed


def symbol_files(directory: Path) -> Iterator[Path]:
    """Every regular file under ``directory`` (symlinks are not followed)."""
    for current, names, files in os.walk(directory, followlinks=False):
        names.sort()
        for name in sorted(files):
            yield Path(current) / name


def remove_source(source: Path, kept: Path) -> bool | None:
    """0.101.0: remove ``source`` once ``kept`` holds a copy of it: ``True``
    removed, ``None`` left (a symlink, or ``kept`` missing or of another size),
    ``False`` it could not be removed (said by the caller, never a failure)."""
    try:
        if source.is_symlink() or not source.is_file():
            return None
        if kept.stat().st_size != source.lstat().st_size:
            return None
    except OSError:
        return None
    try:
        source.unlink()
    except OSError:
        return False
    return True


class SymbolStore:
    """``<root>/<id[:2]>/<id>.debug`` plus ``<root>/index.json``.

    Safe for several threads and processes (a lock file guards the index);
    a reader of a file never sees it half written.
    """

    def __init__(
        self,
        root: Path,
        keep: int = DEFAULT_KEEP,
        clock: Callable[[], float] = time.time,
    ) -> None:
        if keep < 0:
            raise ValueError("keep must be 0 or more")
        self.root = root
        self.keep = keep
        self.clock = clock
        self._thread_lock = threading.Lock()

    # -------------------------------------------------------------- paths
    def path(self, build_id: str) -> Path:
        if BUILD_ID.fullmatch(build_id) is None:
            raise ValueError(f"invalid build id {build_id!r}")
        return self.root / build_id[:2] / f"{build_id}.debug"

    @property
    def index_path(self) -> Path:
        return self.root / "index.json"

    def open(self, build_id: str) -> BinaryIO | None:
        """The stored file opened for reading, else ``None`` (unknown id)."""
        if BUILD_ID.fullmatch(build_id) is None:
            return None
        try:
            return self.path(build_id).open("rb")
        except OSError:
            return None

    # -------------------------------------------------------------- index
    @contextlib.contextmanager
    def _locked(self) -> Iterator[None]:
        self.root.mkdir(parents=True, exist_ok=True)
        with self._thread_lock, (self.root / ".lock").open("a+") as stream:
            fcntl.flock(stream.fileno(), fcntl.LOCK_EX)
            yield

    def entries(self) -> dict[str, dict[str, Any]]:
        """``{id: {"added", "size", "refs", "pinned"}}`` (empty without an index)."""
        try:
            document = json.loads(self.index_path.read_text())
            found = document["entries"]
        except (OSError, ValueError, KeyError, TypeError):
            return {}
        if not isinstance(found, dict):
            return {}
        return {
            key: dict(value)
            for key, value in found.items()
            if BUILD_ID.fullmatch(str(key)) and isinstance(value, dict)
        }

    def _save(self, entries: dict[str, dict[str, Any]]) -> None:
        document = {"revision": INDEX_REVISION, "entries": entries}
        self._atomic(
            self.index_path,
            lambda stream: stream.write(
                json.dumps(document, sort_keys=True, indent=1).encode()
            ),
        )

    def _atomic(self, target: Path, write: Callable[[BinaryIO], Any]) -> None:
        """Write ``target`` through a temporary file in its directory, then
        rename it; the temporary file never outlives a failure."""
        target.parent.mkdir(parents=True, exist_ok=True)
        descriptor, name = tempfile.mkstemp(dir=target.parent, prefix=".tmp-")
        temporary = Path(name)
        try:
            with os.fdopen(descriptor, "wb") as stream:
                write(stream)
            os.chmod(temporary, 0o644)
            os.replace(temporary, target)
        finally:
            temporary.unlink(missing_ok=True)

    # ---------------------------------------------------------------- add
    def has(self, build_id: str) -> bool:
        try:
            return self.path(build_id).is_file()
        except ValueError:
            return False

    def add(
        self, source: Path, ref: str | None = None, build_id: str | None = None
    ) -> str | None:
        """Keep the file ``source`` under its build id; the id, else ``None``
        (not ELF or no build id: nothing is kept).

        A file already kept is not copied again; ``ref`` (what recorded it,
        for example ``build:b-12``) is added to its references when new.
        """
        found = build_id or read_build_id(source)
        if found is None or BUILD_ID.fullmatch(found) is None:
            return None
        with self._locked():
            entries = self.entries()
            target = self.path(found)
            entry = entries.get(found)
            if entry is None or not target.is_file():
                self._atomic(target, lambda stream: _copy(source, stream))
                entry = {
                    "added": round(self.clock(), 3),
                    "size": target.stat().st_size,
                    "refs": list(entry.get("refs") or ()) if entry else [],
                    "pinned": bool(entry and entry.get("pinned")),
                    **({"deployed": True} if entry and entry.get("deployed") else {}),
                }
                entries[found] = entry
                changed = True
            else:
                changed = False
            refs: list[str] = list(cast("Iterable[str]", entry.get("refs") or ()))
            if ref is not None and ref not in refs:
                entry["refs"] = [*refs, ref]
                changed = True
            if changed:
                self._save(entries)
        return found

    def index_directory(
        self, directory: Path, ref: str | None = None, move: bool = False
    ) -> SymbolScan:
        """Keep every ELF file with a build id under ``directory``; a file
        already kept changes nothing (unless ``ref`` is new for it).

        0.101.0, ``move``: each such file is removed once the store holds a
        copy of the same size (:func:`remove_source`); other files, and the
        files under a symlinked ``directory``, are never removed."""
        scan = SymbolScan()
        move = move and not directory.is_symlink()
        for path in symbol_files(directory):
            found = None if path.is_symlink() else read_build_id(path)
            if found is None:
                scan.skipped += 1
                continue
            if self.has(found) and ref is None:
                scan.existing.append(found)
            else:
                existed = self.has(found)
                self.add(path, ref, found)
                (scan.existing if existed else scan.added).append(found)
            if move:
                gone = remove_source(path, self.path(found))
                if gone:
                    scan.removed += 1
                elif gone is False:
                    scan.not_removed += 1
        return scan

    # ---------------------------------------------------------- retention
    def pin(self, build_id: str, ref: str | None = None) -> bool:
        """Keep ``build_id`` for good (a release or deploy recorded it);
        ``False`` when it is not in the store."""
        if BUILD_ID.fullmatch(build_id) is None:
            raise ValueError(f"invalid build id {build_id!r}")
        with self._locked():
            entries = self.entries()
            entry = entries.get(build_id)
            if entry is None or not self.path(build_id).is_file():
                return False
            entry["pinned"] = True
            refs: list[str] = list(cast("Iterable[str]", entry.get("refs") or ()))
            if ref is not None and ref not in refs:
                entry["refs"] = [*refs, ref]
            self._save(entries)
        return True

    def unpin(self, build_id: str) -> bool:
        """Let ``build_id`` be pruned again; ``False`` when it is not kept."""
        if BUILD_ID.fullmatch(build_id) is None:
            raise ValueError(f"invalid build id {build_id!r}")
        with self._locked():
            entries = self.entries()
            entry = entries.get(build_id)
            if entry is None:
                return False
            entry["pinned"] = False
            self._save(entries)
        return True

    def keep_deployed(self, build_ids: Iterable[str]) -> tuple[list[str], list[str]]:
        """0.101.0: keep exactly ``build_ids`` (the ids of the images the
        deployed environments run) like pinned ones; an id no longer among
        them is let go (pruned again past the newest ``keep``). A pin by hand
        is never changed; ids not in the store are ignored. Returns the ids
        newly kept and those let go."""
        wanted = {str(key) for key in build_ids if BUILD_ID.fullmatch(str(key))}
        kept: list[str] = []
        let_go: list[str] = []
        with self._locked():
            entries = self.entries()
            for key, entry in sorted(entries.items()):
                if key in wanted and not entry.get("deployed"):
                    entry["deployed"] = True
                    kept.append(key)
                elif key not in wanted and entry.get("deployed"):
                    entry.pop("deployed")
                    let_go.append(key)
            if kept or let_go:
                self._save(entries)
        return kept, let_go

    def prune(self, keep: int | None = None, dry_run: bool = False) -> list[str]:
        """Remove every id that is neither pinned (0.101.0: nor deployed)
        nor among the newest ``keep`` (default: the store's); returns the
        removed ids, oldest first. Also forgets index entries whose file is
        gone and removes stray files."""
        limit = self.keep if keep is None else keep
        if limit < 0:
            raise ValueError("keep must be 0 or more")
        with self._locked():
            entries = self.entries()
            present = {
                key: value for key, value in entries.items() if self.path(key).is_file()
            }
            loose = [
                key
                for key, value in present.items()
                if not value.get("pinned") and not value.get("deployed")
            ]
            loose.sort(key=lambda key: (float(present[key].get("added") or 0), key))
            drop = loose[: max(0, len(loose) - limit)]
            if dry_run:
                return drop
            for key in drop:
                self.path(key).unlink(missing_ok=True)
                with contextlib.suppress(OSError):
                    self.path(key).parent.rmdir()
                present.pop(key)
            if present != entries:
                self._save(present)
        return drop


def _copy(source: Path, stream: BinaryIO) -> None:
    with source.open("rb") as origin:
        shutil.copyfileobj(origin, stream, 1024 * 1024)


def collect(source: Path, destination: Path, remove: bool = False) -> dict[str, Any]:
    """Copy each ELF file with a build id under ``source`` to
    ``destination/<id>.debug`` (a build's output); a summary
    ``{"ids": {id: size}, "skipped": n}``.

    0.101.0, ``remove``: each copied file is then removed from ``source``
    (only a file whose build id was collected and whose copy has its size;
    never a symlink, never under a symlinked ``source``); the summary adds
    ``removed`` and, when some could not be removed, ``not_removed``."""
    destination.mkdir(parents=True, exist_ok=True)
    ids: dict[str, int] = {}
    skipped = 0
    copied: list[tuple[Path, Path]] = []
    for path in symbol_files(source):
        found = None if path.is_symlink() else read_build_id(path)
        if found is None:
            skipped += 1
            continue
        target = destination / f"{found}.debug"
        if found not in ids:
            shutil.copyfile(path, target)
            os.chmod(target, 0o644)
            ids[found] = target.stat().st_size
        copied.append((path, target))
    summary: dict[str, Any] = {"ids": ids, "skipped": skipped}
    if remove:
        outcomes = (
            [remove_source(path, target) for path, target in copied]
            if not source.is_symlink()
            else []
        )
        summary["removed"] = outcomes.count(True)
        if outcomes.count(False):
            summary["not_removed"] = outcomes.count(False)
    return summary


# ------------------------------------------------- folders declared by specs
_SPEC_MARKER = b"piceli.host-build.v1"
_SKIP_DIRS = frozenset({".git", "target", "node_modules", ".venv", "__pycache__"})
_PLATFORMS = ("linux/amd64", "linux/arm64")


def host_specs(checkouts: Path, depth: int = 4) -> Iterator[Path]:
    """The host build specs (``*.toml`` of revision ``piceli.host-build.v1``)
    under the checkout directories ``checkouts``, at most ``depth`` deep."""
    if not checkouts.is_dir():
        return
    base = len(checkouts.parts)
    for current, names, files in os.walk(checkouts, followlinks=False):
        if len(Path(current).parts) - base >= depth:
            names[:] = []
        names[:] = sorted(name for name in names if name not in _SKIP_DIRS)
        for name in sorted(files):
            if not name.endswith(".toml"):
                continue
            path = Path(current) / name
            try:
                with path.open("rb") as stream:
                    if _SPEC_MARKER in stream.read(65536):
                        yield path
            except OSError:
                continue


def declared_directories(specs: Iterator[Path], caches: list[Path]) -> list[Path]:
    """The existing symbol directories the ``specs`` declare, as a build on
    this host would write them: ``<cache>/target/<arch>-<page size>/<path>``
    for each cache and each known platform (``{arch}`` and the other
    placeholders substituted)."""
    from piceli.artifacts.host_build import HostBuildSpec, substitute
    from piceli.artifacts.node_facts import NodeFacts

    found: list[Path] = []
    for path in specs:
        try:
            declared = HostBuildSpec.from_toml(path).symbols
        except Exception:  # not a valid spec: nothing to index from it
            continue
        if declared is None:
            continue
        for platform in _PLATFORMS:
            facts = NodeFacts.for_platform(platform)
            relative = substitute(declared, facts)
            for cache in caches:
                for target in sorted((cache / "target").glob("*")):
                    candidate = target.joinpath(*relative.split("/"))
                    if (
                        target.name != "shared"
                        and candidate.is_dir()
                        and candidate not in found
                    ):
                        found.append(candidate)
    return found


def index_declared(
    store: SymbolStore,
    checkouts: Path,
    caches: list[Path],
    say: Callable[[str], None] = lambda _line: None,
    move: bool = False,
) -> SymbolScan:
    """Keep the symbol files already on this host in the folders the specs
    under ``checkouts`` declare (see :func:`declared_directories`), without
    waiting for a build. A file already kept changes nothing.

    0.101.0, ``move`` (``builder serve`` at start): each file kept is removed
    from its folder once the store holds a copy of the same size."""
    total = SymbolScan()
    for directory in declared_directories(host_specs(checkouts), caches):
        scan = store.index_directory(directory, move=move)
        say(
            f"builder: symbols: {directory}: {len(scan.added)} added, "
            f"{len(scan.existing)} already kept, {scan.skipped} skipped"
            + (f", {scan.removed} moved" if move else "")
            + (f", {scan.not_removed} could not be removed" if scan.not_removed else "")
        )
        total.merge(scan)
    return total
