"""The wrapper a development-build run executes inside its pod (0.18.0).

Standard library only: the Job runs this file's source with ``python3 -I
-c``, so any image with ``python3`` works and the wrapper always matches
the client that created the run. Its input is the JSON spec in
``PICELI_DEV_SPEC``; its scratch is ``/work`` (the pod's emptyDir) and the
shared cache is ``/cache`` (the ``piceli-dev-cache`` claim).

1. Wait for the client's upload (``/work/upload/tree.tar.gz`` and
   ``ready``), check its SHA-256, extract it (no absolute or escaping
   paths).
2. Check the profile's tools, evict least recently used free lineages while
   the whole cache is over its budget or its disk is nearly full (0.35.0),
   and take a **lineage** of the run's key under an
   exclusive lock (the one this branch used last, else 0.53.0 the free one
   whose head is nearest this run's head in the mirror, else the most
   recently used, else a new one): a stable tree path and its
   ``CARGO_TARGET_DIR``. Never two runs on one lineage. 0.53.0: a new
   lineage is seeded with a copy of its nearest sibling (``tree/`` and
   ``target/``, reflinked where the filesystem can) when the copy fits the
   run's cap, so it starts warm.
3. Sync the tree into the lineage **keeping the mtime of unchanged files**,
   so cargo's fingerprints rebuild only what changed.
4. Optionally ``cargo fetch --locked``, then run the command with a deadline,
   streaming its output; parse cargo's output (crates compiled, build and
   test phases, test counts). 0.38.1: a lineage that grows past its cap
   while it runs stops the run (``dev-cache-over-cap``) and is evicted;
   0.48.0: only after evicting every free lineage did not make room.
   0.53.0: while other runs hold lineages, the youngest running run pauses
   instead (``SIGSTOP``) and resumes once room appears, and the others
   continue; only a run alone in the cache is stopped.
   0.131.0: before the command, idle lineages go until what the build is
   expected to add fits on the disk; a run that would not fit even alone is
   refused (``dev-cache-no-room``, :class:`Admission`).
5. Evict to the budget again (0.38.1; 0.53.0: its report lists the
   lineages), print one ``PICELI-DEV-RESULT {json}`` line, copy requested artifacts to ``/work/out/artifacts.tar.gz``
   and wait for the client to take them.

0.103.0: a run that passed stores the outputs it publishes (``publish`` in
its spec, ``piceli dev run --publish``) under ``/cache/outputs/<name>/<key>/``
(:mod:`piceli.dev.outputs`) before it releases its lineage, and logs
``published <name> (key <k>)`` or ``published nothing``, with why (a failed
run, untracked files under the reads paths, a missing path). The cache's
budget evicts stored outputs with the lineages, oldest first; the trim lists
them as ``outputs/<name>/<key>``.

Importing this module is side-effect free.
"""

from __future__ import annotations

import collections
import contextlib
import errno
import fcntl
import hashlib
import json
import os
import queue
import re
import shutil
import signal
import stat
import subprocess
import sys
import tarfile
import threading
import time
from collections.abc import Callable, Iterable, Mapping
from pathlib import Path
from typing import Any

try:  # in a pod: the wrapper bundles it under this name (jobs.wrapper_source)
    import piceli_dev_toolchains as toolchains  # type: ignore[import-not-found]
except ImportError:
    from piceli.dev import toolchains
try:  # 0.103.0: bundled the same way (jobs.wrapper_source)
    import piceli_dev_outputs as outputs  # type: ignore[import-not-found]
except ImportError:
    from piceli.dev import outputs
try:  # 0.128.0: bundled the same way (jobs.wrapper_source)
    import piceli_dev_rust_paths as rust_paths  # type: ignore[import-not-found]
except ImportError:
    from piceli.dev import rust_paths
try:  # 0.143.0: bundled the same way (jobs.wrapper_source)
    import piceli_dev_measure as measure  # type: ignore[import-not-found]
except ImportError:
    from piceli.dev import measure

RESULT_MARKER = "PICELI-DEV-RESULT "
SCHEMA = "piceli.dev-pod-result.v1"
_COMPILING = re.compile(r"^\s*Compiling \S+ v")
_FINISHED = re.compile(r"^\s*Finished `")
_TESTS = re.compile(
    r"test result: (?:ok|FAILED)\. (\d+) passed; (\d+) failed; (\d+) ignored"
)
#: ``test db::slabs::merge ... FAILED`` (0.20: the failed tests by name).
_FAILED_TEST = re.compile(r"^test (\S+) \.\.\. FAILED\s*$")
#: At most this many failed test names in a result.
FAILED_NAMES = 100


class RunError(Exception):
    """The run ends here with a registered reason (no command ran, or it broke)."""

    def __init__(self, reason: str, message: str, **extra: Any) -> None:
        super().__init__(message)
        self.reason = reason
        self.extra = extra


# ------------------------------------------------------------------ upload


#: An upload still writing parts keeps the run waiting this long past its
#: last part (a slow link), up to :data:`UPLOAD_HARD_SECONDS` in all.
UPLOAD_GRACE_SECONDS = 120
UPLOAD_HARD_SECONDS = 4 * 3600


def _last_written(upload: Path) -> float | None:
    """When the client last wrote to its upload, ``None`` before its first
    part. 0.138.0: a part that goes away between the listing and its reading
    was just joined into the archive, which counts as writing too."""
    times = []
    for pattern in ("part-*", ".part-*", "tree.tar.gz", ".tree.tar.gz"):
        for item in upload.glob(pattern):
            with contextlib.suppress(FileNotFoundError):
                times.append(item.stat().st_mtime)
    return max(times, default=None)


def wait_upload(work: Path, spec: dict[str, Any], clock: Callable[[], float]) -> Path:
    """The uploaded archive once ``ready`` exists and its digest matches.

    While the client is still writing parts (``part-*``), the wait extends.
    """
    upload = work / "upload"
    ready = upload / "ready"
    began = clock()
    deadline = began + float(spec.get("upload_timeout_seconds") or 600)
    while not ready.exists():
        now = clock()
        newest = _last_written(upload)
        if newest is not None and time.time() - newest < UPLOAD_GRACE_SECONDS:
            deadline = max(
                deadline, min(now + UPLOAD_GRACE_SECONDS, began + UPLOAD_HARD_SECONDS)
            )
        if now >= deadline:
            raise RunError(
                "dev-upload-failed",
                "no upload arrived in time"
                if newest is None
                else "the upload stopped before it completed",
            )
        time.sleep(float(spec.get("poll_seconds") or 0.5))
    archive = work / "upload" / "tree.tar.gz"
    digest = hashlib.sha256()
    with archive.open("rb") as stream:
        for block in iter(lambda: stream.read(1 << 20), b""):
            digest.update(block)
    expected = spec.get("archive_sha256")
    if expected is None and (upload / "tree.sha256").is_file():
        expected = (upload / "tree.sha256").read_text().strip()  # 0.19 uploads
    if digest.hexdigest() != expected:
        raise RunError("dev-upload-failed", "the upload does not match its SHA-256")
    return archive


def extract_plain(archive: Path, into: Path) -> None:
    """:func:`extract` of an uncompressed tar (the untracked files)."""
    extract(archive, into, mode="r:")


def extract(archive: Path, into: Path, mode: str = "r:gz") -> None:
    """Extract regular files, directories and in-tree symlinks only."""
    into.mkdir(parents=True, exist_ok=True)
    root = into.resolve()
    try:
        with tarfile.open(archive, mode) as tar:  # type: ignore[call-overload]
            for member in tar.getmembers():
                name = member.name
                shown = name[:300]
                if name.startswith("/") or ".." in Path(name).parts:
                    raise RunError(
                        "dev-upload-failed",
                        f"the archive holds an unsafe path: {shown}",
                        path=shown,
                    )
                if not (member.isfile() or member.isdir() or member.issym()):
                    raise RunError(
                        "dev-upload-failed",
                        f"the archive holds a special file: {shown}",
                        path=shown,
                    )
                if member.issym():
                    target = (root / Path(name).parent / member.linkname).resolve()
                    if root not in (target, *target.parents):
                        raise RunError(
                            "dev-upload-failed",
                            f"the archive holds a link out of the tree: {shown} -> "
                            f"{member.linkname[:300]} (ship sources link-free, or "
                            "pass the link's target as its own --source)",
                            path=shown,
                            link=member.linkname[:300],
                        )
            if sys.version_info >= (3, 12):  # noqa: UP036 - any image's python3
                tar.extractall(into, filter="tar")
            else:  # pragma: no cover - older interpreters in custom images
                tar.extractall(into)
    except (tarfile.TarError, OSError, EOFError) as error:
        raise RunError(
            "dev-upload-failed", f"the archive cannot be read ({type(error).__name__})"
        ) from None


# ------------------------------------------------------------------ git mirrors


def _mask(text: str, secrets: list[str]) -> str:
    for secret in secrets:
        if secret:
            text = text.replace(secret, "***")
    return re.sub(r"(https?://)[^/@\s]+@", r"\1***@", text)[-400:]


def _git(
    *args: str,
    cwd: Path | None = None,
    env: dict[str, str] | None = None,
    timeout: float = 600,
    input_: bytes | None = None,
) -> subprocess.CompletedProcess[bytes]:
    return subprocess.run(
        ["git", *args], cwd=cwd, env=env, input=input_, capture_output=True,
        timeout=timeout, check=False,
    )  # fmt: skip


def _mirror(cache: Path, key: str) -> Path:
    if not re.fullmatch(r"[a-z0-9._-]{1,120}", key):
        raise RunError("dev-run-invalid", "a source key is not a safe name")
    path = cache / "git" / f"{key}.git"
    if not (path / "HEAD").exists():
        path.mkdir(parents=True, exist_ok=True)
        _git("init", "--bare", "--quiet", str(path))
    return path


class _Locked:
    """An exclusive lock on a mirror (one fetch or unbundle at a time)."""

    def __init__(self, path: Path) -> None:
        self.descriptor = os.open(path / "piceli.lock", os.O_RDWR | os.O_CREAT, 0o600)

    def __enter__(self) -> _Locked:
        fcntl.flock(self.descriptor, fcntl.LOCK_EX)
        return self

    def __exit__(self, *_exc: Any) -> None:
        os.close(self.descriptor)


def _present(mirror: Path, shas: list[str]) -> list[str]:
    if not shas:
        return []
    found = _git(
        "--git-dir", str(mirror), "cat-file", "--batch-check=%(objectname) %(objecttype)",
        input_=("\n".join(f"{sha}^{{commit}}" for sha in shas) + "\n").encode(),
    )  # fmt: skip
    have = {
        line.split()[0]
        for line in found.stdout.decode().splitlines()
        if line.endswith(" commit")
    }
    return [sha for sha in shas if sha in have]


def fetch_main(
    spec: dict[str, Any], work: Path, cache: Path, secret: Path | None
) -> dict[str, Any]:
    """The init container: fetch each declared remote into its mirror, then
    write ``work/have.json``: which of each source's commits the mirror has.

    Runs before any code from the repository, with the Git credentials only
    it mounts; fetches only URLs the credentials' ``allowed`` list names (the
    composition's sources). Never fails the pod: errors are reported, masked.
    """
    work.mkdir(parents=True, exist_ok=True)
    report: dict[str, Any] = {
        "schema": "piceli.dev-have.v1",
        "git": True,
        "sources": {},
    }
    if shutil.which("git") is None:
        report["git"] = False
    allowed: set[str] = set()
    secrets: list[str] = []
    if secret is not None and (secret / "allowed").is_file():
        allowed = {
            line.strip()
            for line in (secret / "allowed").read_text().splitlines()
            if line.strip()
        }
        secrets = [
            (secret / name).read_text().strip()
            for name in ("password",)
            if (secret / name).is_file()
        ]
    askpass = work / ".askpass"
    env = {
        **os.environ,
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_ASKPASS": str(askpass),
        "HOME": str(work / "home"),
    }
    try:
        if secret is not None and (secret / "password").is_file():
            askpass.write_text(
                "#!/bin/sh\n"
                f'case "$1" in Username*) cat "{secret}/username" ;; *) cat "{secret}/password" ;; esac\n'
            )
            os.chmod(askpass, 0o700)
        for source in spec.get("sources") or ():
            name = str(source.get("name"))
            entry: dict[str, Any] = {
                "fetched": False,
                "error": None,
                "note": None,
                "present": [],
            }
            report["sources"][name] = entry
            if not report["git"]:
                entry["note"] = "the image has no git"
                continue
            try:
                mirror = _mirror(cache, str(source.get("key")))
            except (RunError, OSError) as error:
                entry["error"] = str(error)
                continue
            url = source.get("url")
            with _Locked(mirror):
                if not url:
                    entry["note"] = "no remote the cluster may fetch"
                elif url not in allowed:
                    entry["note"] = (
                        "not a declared source of the composition: not fetched"
                    )
                else:
                    try:
                        done = _git(
                            "--git-dir", str(mirror), "-c", "credential.helper=",
                            "fetch", "--quiet", "--no-tags", "--prune", str(url),
                            "+refs/heads/*:refs/remotes/origin/*", env=env, timeout=900,
                        )  # fmt: skip
                    except subprocess.TimeoutExpired:
                        entry["error"] = "the fetch timed out"
                    else:
                        if done.returncode == 0:
                            entry["fetched"] = True
                        else:
                            entry["error"] = _mask(
                                done.stderr.decode(errors="replace").strip(), secrets
                            )
                wanted = [str(source.get("head"))] + [
                    str(c) for c in source.get("candidates") or ()
                ]
                entry["present"] = _present(mirror, wanted)
                _git("--git-dir", str(mirror), "gc", "--auto", "--quiet", timeout=600)
    finally:
        askpass.unlink(missing_ok=True)
        partial = work / ".have.json.partial"
        partial.write_text(json.dumps(report, sort_keys=True))
        os.replace(partial, work / "have.json")
    return report


def _unquote(raw: bytes) -> str:
    """A path as Git's diff headers print it (C-quoted when unusual)."""
    if not raw.startswith(b'"'):
        return raw.decode("utf-8", "surrogateescape")
    body = raw[1:-1] if raw.endswith(b'"') else raw[1:]
    escaped = body.decode("latin-1").encode("latin-1").decode("unicode_escape")
    return escaped.encode("latin-1").decode("utf-8", "surrogateescape")


#: Git's file modes, as the kind of file a tree holds (0.72.0).
_KINDS = {"100644": "file", "100755": "exec", "120000": "link"}


class DeltaSource:
    """One source of a delta upload, its commit in the builder's mirror."""

    def __init__(self, name: str, mirror: Path, head: str, incoming: Path) -> None:
        self.name = name
        self.mirror = mirror
        self.head = head
        self.incoming = incoming
        self._tracked: list[tuple[str, int, str]] | None = None

    def tracked(self) -> list[tuple[str, int, str]]:
        """0.72.0: the head's tracked files as ``(kind, size, path)``, kind
        ``file``, ``exec`` or ``link``; submodules are left out."""
        if self._tracked is None:
            listed = _git(
                "--git-dir", str(self.mirror), "ls-tree", "-r", "-l", "-z", self.head
            )  # fmt: skip
            if listed.returncode != 0:
                raise RunError(
                    "dev-upload-failed", f"git ls-tree of {self.name} failed"
                )
            found = []
            for record in listed.stdout.decode("utf-8", "surrogateescape").split("\0"):
                meta, _, path = record.partition("\t")
                fields = meta.split()
                if len(fields) != 4 or fields[1] != "blob" or not path:
                    continue  # a submodule (commit) or the trailing empty record
                kind = _KINDS.get(fields[0], "file")
                found.append((kind, int(fields[3]), path))
            self._tracked = found
        return self._tracked

    def overlay(self) -> list[str]:
        """The paths this run's uncommitted diff and untracked files touch."""
        found: set[str] = set()
        diff = self.incoming / "diff"
        if diff.is_file():
            listed = _git("apply", "--numstat", "-z", str(diff), cwd=self.incoming)
            # "added\tdeleted\tpath\0", or for a rename "a\td\t\0old\0new\0".
            parts = (
                (listed.stdout or b"").decode("utf-8", "surrogateescape").split("\0")
            )
            index = 0
            while index < len(parts):
                record = parts[index]
                if not record:
                    index += 1
                    continue
                fields = record.split("\t", 2)
                if len(fields) == 3 and fields[2]:
                    found.add(fields[2])
                    index += 1
                elif len(fields) == 3:  # a rename: the next two are the paths
                    found.update(p for p in parts[index + 1 : index + 3] if p)
                    index += 3
                else:
                    index += 1
            # 0.50.0: --numstat names only a rename's or copy's new path; an
            # upload from an older client still carries renames.
            for line in diff.read_bytes().splitlines():
                for prefix in (b"rename from ", b"copy from "):
                    if line.startswith(prefix):
                        found.add(_unquote(line[len(prefix) :]))
        untracked = self.incoming / "untracked.tar"
        if untracked.is_file():
            with tarfile.open(untracked, "r:") as tar:
                found.update(m.name for m in tar.getmembers() if not m.isdir())
        return sorted(found)


def unbundle(inbox: Path, cache: Path, spec: dict[str, Any]) -> list[DeltaSource]:
    """Bring each source's bundle into its mirror; the sources, checked."""
    manifest = json.loads((inbox / "manifest.json").read_text())
    keys = {str(s.get("name")): str(s.get("key")) for s in spec.get("sources") or ()}
    found = []
    for name, entry in sorted((manifest.get("sources") or {}).items()):
        if name not in keys or not re.fullmatch(
            r"[A-Za-z0-9][A-Za-z0-9._-]{0,62}", name
        ):
            raise RunError(
                "dev-upload-failed", f"the upload names an unknown source {name}"
            )
        mirror = _mirror(cache, keys[name])
        head = str(entry.get("head"))
        incoming = inbox / "sources" / name
        with _Locked(mirror):
            if (incoming / "bundle").is_file():
                done = _git(
                    "--git-dir",
                    str(mirror),
                    "bundle",
                    "unbundle",
                    str(incoming / "bundle"),
                )
                if done.returncode != 0:
                    raise RunError(
                        "dev-upload-failed",
                        f"the bundle of {name} does not apply to the builder's mirror",
                    )
            if not _present(mirror, [head]):
                raise RunError(
                    "dev-upload-failed",
                    f"the builder's mirror lacks commit {head[:12]} of {name}",
                )
            _git("--git-dir", str(mirror), "update-ref", f"refs/piceli/h/{head}", head)
        found.append(DeltaSource(name, mirror, head, incoming))
    return found


def _archive_into(source: DeltaSource, target: Path, paths: list[str] | None) -> None:
    """``git archive`` of the head (only ``paths``, when given) into ``target``."""
    target.mkdir(parents=True, exist_ok=True)
    if paths is not None and not paths:
        return
    archive = subprocess.Popen(
        ["git", "--literal-pathspecs", "--git-dir", str(source.mirror),
         "archive", "--format=tar",
         source.head, *(["--", *paths] if paths else [])],
        stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
    )  # fmt: skip
    assert archive.stdout is not None
    with tarfile.open(fileobj=archive.stdout, mode="r|") as stream:
        if sys.version_info >= (3, 12):  # noqa: UP036 - any image's python3
            stream.extractall(target, filter="tar")
        else:  # pragma: no cover
            stream.extractall(target)
    if archive.wait() != 0:
        raise RunError("dev-upload-failed", f"git archive of {source.name} failed")


def _overlay_into(source: DeltaSource, target: Path) -> None:
    """Apply the run's uncommitted diff and untracked files in ``target``."""
    if (source.incoming / "diff").is_file():
        done = _git(
            "apply",
            "--binary",
            "--whitespace=nowarn",
            str(source.incoming / "diff"),
            cwd=target,
        )
        if done.returncode != 0:
            raise RunError(
                "dev-upload-failed",
                f"the uncommitted changes of {source.name} do not apply",
            )
    if (source.incoming / "untracked.tar").is_file():
        extract_plain(source.incoming / "untracked.tar", target)


def _in_head(source: DeltaSource, paths: list[str]) -> list[str]:
    """Which of ``paths`` exist in the head's tree."""
    if not paths:
        return []
    listed = _git(
        "--literal-pathspecs", "--git-dir", str(source.mirror),
        "ls-tree", "-r", "-z", "--name-only",
        source.head, "--", *paths,
    )  # fmt: skip
    text = (listed.stdout or b"").decode("utf-8", "surrogateescape")
    return [item for item in text.split("\0") if item]


def apply_delta(
    inbox: Path, tree: Path, cache: Path, spec: dict[str, Any]
) -> dict[str, Any]:
    """Materialize each source of a delta upload into ``tree/<name>``."""
    return materialize(unbundle(inbox, cache, spec), tree)


def materialize(sources: list[DeltaSource], tree: Path) -> dict[str, Any]:
    applied: dict[str, Any] = {}
    for source in sources:
        target = tree / source.name
        _archive_into(source, target, None)
        _overlay_into(source, target)
        applied[source.name] = {
            "mode": "delta",
            "bundle": (source.incoming / "bundle").is_file(),
            "diff": (source.incoming / "diff").is_file(),
        }
    return applied


#: A lineage refreshed in place this many times gets a full sync (what a
#: build script wrote into its tree goes).
FULL_SYNC_EVERY = 50


def refresh_in_place(
    sources: list[DeltaSource],
    lineage_tree: Path,
    previous: dict[str, Any] | None,
    stage: Path,
) -> dict[str, Any] | None:
    """Bring the lineage's tree to this run's sources by touching only what
    can differ (0.20): the lineage holds the same heads as last time, so
    only the paths last run's overlay and this run's overlay touch are
    re-read from the head, overlaid again, and copied when their content
    changed (unchanged files keep their mtime). 0.72.0: then every other
    tracked file is checked against the head (kind and size) and re-read
    when the last run's command changed it (``restored``). ``None``: not
    possible (other heads or sources, or due for a full sync)."""
    if not previous or int(previous.get("refreshed") or 0) >= FULL_SYNC_EVERY:
        return None
    heads = previous.get("sources") or {}
    if sorted(heads) != sorted(s.name for s in sources):
        return None
    if any((heads.get(s.name) or {}).get("head") != s.head for s in sources):
        return None
    counts: dict[str, Any] = {
        "written": 0, "removed": 0, "kept": 0, "removed_dirs": 0, "restored": 0
    }  # fmt: skip
    sample: list[str] = []
    for source in sources:
        paths = sorted(
            set((heads.get(source.name) or {}).get("overlay") or ())
            | set(source.overlay())
        )
        here = stage / source.name
        _archive_into(source, here, _in_head(source, paths))
        _overlay_into(source, here)
        dest_root = lineage_tree / source.name
        for path in paths:
            item, dest = here / path, dest_root / path
            if item.is_file() or item.is_symlink():
                if _same(item, dest):
                    counts["kept"] += 1
                    continue
                _place(item, dest, dest_root)
                counts["written"] += 1
            elif dest.exists() or dest.is_symlink():
                if dest.is_dir() and not dest.is_symlink():
                    shutil.rmtree(dest)
                else:
                    dest.unlink()
                counts["removed"] += 1
        # 0.72.0: what the last run's command did to tracked files (a test
        # deleting or rewriting a fixture, a run killed while one was moved)
        # is not in any overlay: every other tracked file is checked against
        # the head (kind and size) and re-read when it differs.
        wrong = differing(source, dest_root, set(paths))
        if wrong:
            restore(source, dest_root, wrong, stage / ".restore" / source.name)
            counts["restored"] += len(wrong)
            sample.extend(f"{source.name}/{path}" for path in wrong)
        counts["removed_dirs"] += prune_empty_dirs(dest_root)
    if sample:
        counts["restored_sample"] = sample[:10]
    return counts


def _place(item: Path, dest: Path, root: Path) -> None:
    """Copy ``item`` (a file or a symlink) to ``dest``, replacing whatever is
    there; a file or symlink where one of its folders goes is removed first."""
    here = root
    for part in dest.relative_to(root).parts[:-1]:
        here = here / part
        if here.is_symlink() or (here.exists() and not here.is_dir()):
            here.unlink()
    dest.parent.mkdir(parents=True, exist_ok=True)
    if dest.is_dir() and not dest.is_symlink():
        shutil.rmtree(dest)
    elif dest.exists() or dest.is_symlink():
        dest.unlink()
    if item.is_symlink():
        os.symlink(os.readlink(item), dest)
    else:
        partial = dest.parent / f".{dest.name}.piceli-sync"
        shutil.copyfile(item, partial)
        os.chmod(partial, item.stat().st_mode & 0o777)
        os.replace(partial, dest)


def _differs(dest: Path, kind: str, size: int) -> bool:
    try:
        found = dest.lstat()
    except OSError:
        return True
    if kind == "link":
        return not stat.S_ISLNK(found.st_mode) or found.st_size != size
    if not stat.S_ISREG(found.st_mode) or found.st_size != size:
        return True
    return bool(found.st_mode & 0o111) != (kind == "exec")


def differing(source: DeltaSource, root: Path, skip: set[str]) -> list[str]:
    """0.72.0: the head's tracked files (not in ``skip``) whose copy under
    ``root`` is missing or has another kind (file, executable, symlink) or
    size. One ``lstat`` per file; a same-size content change is not seen."""
    return [
        path
        for kind, size, path in source.tracked()
        if path not in skip and _differs(root / path, kind, size)
    ]


def restore(source: DeltaSource, root: Path, paths: list[str], stage: Path) -> None:
    """0.72.0: re-read ``paths`` from the head and write them under ``root``."""
    try:
        for start in range(0, len(paths), 1000):  # keep each command line short
            _archive_into(source, stage, paths[start : start + 1000])
        for path in paths:
            item = stage / path
            if item.is_file() or item.is_symlink():
                _place(item, root / path, root)
    finally:
        shutil.rmtree(stage, ignore_errors=True)


def tracked_missing(sources: list[DeltaSource], tree: Path) -> list[str]:
    """0.72.0: the tracked files of each head (less its overlay: the run's
    own diff may delete them) that ``tree`` lacks, as ``<source>/<path>``."""
    gone: list[str] = []
    for source in sources:
        skip = set(source.overlay())
        root = tree / source.name
        gone.extend(
            f"{source.name}/{path}"
            for _, _, path in source.tracked()
            if path not in skip and not os.path.lexists(root / path)
        )
    return gone


#: Folders a sync never prunes inside: build output and git's own state.
PRUNE_SKIP = frozenset({"target", ".git"})


def prune_empty_dirs(root: Path) -> int:
    """Remove the folders under ``root`` that hold nothing, bottom-up (0.36.0).

    A file removed from the tree can leave its folder empty, and a cargo glob
    member (``crates/app/*``) then fails on it. ``root`` itself and anything
    under ``target/`` or ``.git/`` stay. Also heals folders older versions
    left empty. Returns how many folders went."""
    removed = 0
    if not root.is_dir() or root.is_symlink():
        return 0
    for directory, dirs, files in os.walk(root, topdown=False):
        here = Path(directory)
        if here == root or PRUNE_SKIP.intersection(here.relative_to(root).parts):
            continue
        if not files and not any((here / d).exists() for d in dirs):
            try:
                here.rmdir()
            except OSError:
                continue
            removed += 1
    return removed


def materialized(sources: list[DeltaSource], refreshed: int) -> dict[str, Any]:
    """What a lineage's tree now holds (its ``meta.json`` ``materialized``)."""
    return {
        "refreshed": refreshed,
        "sources": {s.name: {"head": s.head, "overlay": s.overlay()} for s in sources},
    }


def delta_pin(sources: list[DeltaSource], cwd: str | None, scratch: Path) -> Any:
    """The Rust pin the run's tree will hold, read from the mirror (no full
    tree yet); ``...`` (Ellipsis) when this run's overlay changes a pin file."""
    parts = Path(str(cwd or ".")).parts
    by_name = {s.name: s for s in sources}
    source = by_name.get(parts[0]) if parts else None
    if source is None:
        return None
    inner = list(parts[1:])
    overlay = set(source.overlay())
    while True:
        for name in ("rust-toolchain.toml", "rust-toolchain"):
            path = "/".join([*inner, name])
            if path in overlay:
                return ...
            shown = _git(
                "--git-dir", str(source.mirror), "show", f"{source.head}:{path}"
            )
            if shown.returncode == 0:
                where = scratch / source.name / path
                where.parent.mkdir(parents=True, exist_ok=True)
                where.write_bytes(shown.stdout)
                return _parse_toolchain(where, scratch)
        if not inner:
            return None
        inner.pop()


# ------------------------------------------------------------------ isolation


def wait_isolated(
    spec: dict[str, Any], clock: Callable[[], float], emit: Callable[[str], None]
) -> None:
    """Return once the API server is unreachable from this pod.

    A CNI programs a new pod's NetworkPolicy a moment after its network is
    up (or never, without policy support): the repository's code must not
    run before. Fails closed after ``isolation_timeout_seconds``.
    """
    if not spec.get("isolation_check"):
        return
    import socket

    host = os.environ.get("KUBERNETES_SERVICE_HOST") or "kubernetes.default.svc"
    port = int(os.environ.get("KUBERNETES_SERVICE_PORT") or 443)
    deadline = clock() + float(spec.get("isolation_timeout_seconds") or 60)
    said = False
    while True:
        try:
            socket.create_connection((host, port), timeout=1).close()
        except OSError:
            return
        if clock() >= deadline:
            raise RunError(
                "dev-isolation-not-enforced",
                "the API server stays reachable from the run's pod: the "
                "cluster does not enforce the NetworkPolicy of piceli-dev",
            )
        if not said:
            emit("[piceli-dev] waiting for the network policy to take effect")
            said = True
        time.sleep(0.5)


# ------------------------------------------------------------------ lineages


def _read_meta(path: Path) -> dict[str, Any]:
    try:
        value = json.loads((path / "meta.json").read_text())
    except (OSError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def _write_meta(path: Path, meta: dict[str, Any]) -> None:
    partial = path / ".meta.json.partial"
    partial.write_text(json.dumps(meta))
    os.replace(partial, path / "meta.json")


def _try_lock(path: Path) -> int | None:
    path.mkdir(parents=True, exist_ok=True)
    descriptor = os.open(path / "lock", os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        os.close(descriptor)
        return None
    return descriptor


def du(path: Path) -> int:
    """Bytes on disk under ``path`` (allocated blocks, links not followed)."""
    total = 0
    for directory, _dirs, files in os.walk(path):
        for name in files:
            try:
                total += os.lstat(os.path.join(directory, name)).st_blocks * 512
            except OSError:
                continue
    return total


#: 0.35.0: the share of a cache claim its contents may use before the least
#: recently used lineages (or build targets) are evicted.
CACHE_BUDGET = 0.8
#: The artifacts of one run together, unless its spec says otherwise.
ARTIFACT_MAX_BYTES = 512 << 20
#: 0.35.0: the share of the cache's filesystem kept free. On a storage class
#: without quotas (k3s ``local-path``) a claim is a directory on the node's
#: disk: its size is not enforced and a full cache is a full node.
MIN_FREE_RATIO = 0.15
#: 0.35.0: the last budget check of a cache, kept at its root.
BUDGET_FILE = ".piceli-budget.json"
BUDGET_SCHEMA = "piceli.cache-budget.v1"
#: How long the measured size of what is not evictable (toolchains, cargo's
#: home, Git mirrors) is reused before it is measured again.
OTHER_TTL_SECONDS = 600


def filesystem(path: Path) -> tuple[int, int]:
    """``(free, total)`` bytes of the filesystem holding ``path`` (0, 0 unknown)."""
    try:
        found = os.statvfs(path)
    except OSError:
        return 0, 0
    return found.f_bavail * found.f_frsize, found.f_blocks * found.f_frsize


def _remove_tree(path: Path) -> None:
    for child in list(path.iterdir()) if path.is_dir() else ():
        if child.is_dir() and not child.is_symlink():
            shutil.rmtree(child, ignore_errors=True)
        else:
            child.unlink(missing_ok=True)
    shutil.rmtree(path, ignore_errors=True)


def _read_budget(cache: Path) -> dict[str, Any]:
    try:
        value = json.loads((cache / BUDGET_FILE).read_text())
    except (OSError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def _write_budget(cache: Path, report: dict[str, Any]) -> None:
    try:
        partial = cache / f".{BUDGET_FILE}.partial"
        partial.write_text(json.dumps(report, sort_keys=True))
        os.replace(partial, cache / BUDGET_FILE)
    except OSError:
        pass  # a report, never a reason to fail the run


def other_bytes(cache: Path, skip: Iterable[str], now: float) -> tuple[int, float]:
    """Bytes under ``cache`` outside ``skip`` and when they were measured
    (at most every :data:`OTHER_TTL_SECONDS`)."""
    known = _read_budget(cache)
    at, value = known.get("other_at"), known.get("other_bytes")
    if (
        isinstance(at, int | float)
        and isinstance(value, int)
        and 0 <= now - at < OTHER_TTL_SECONDS
    ):
        return value, float(at)
    skipped = {*skip, BUDGET_FILE}
    total = 0
    for child in cache.iterdir() if cache.is_dir() else ():
        if child.name in skipped:
            continue
        if child.is_dir() and not child.is_symlink():
            total += du(child)
        else:
            try:
                total += child.lstat().st_blocks * 512
            except OSError:
                continue
    return total, now


def shrink(
    cache: Path,
    units: list[tuple[float, int, str, Callable[[], bool]]],
    held: int,
    other: int,
    max_bytes: int,
    min_free_ratio: float,
    free_share: float = 0.0,
    reserve: int = 0,
    spare: Iterable[str] = (),
) -> dict[str, Any]:
    """Evict ``units`` (``(last_used, bytes, name, remove)``), least recently
    used first, while the cache is over ``max_bytes`` or its filesystem has
    less than ``min_free_ratio`` free; the budget report.

    0.90.0: with ``free_share``, the budget is also at most what the cache
    holds plus that share of its filesystem's free space now (the report's
    ``max_bytes``; ``cap_bytes`` is the configured one, ``limited_by`` says
    which applies: ``cap`` or ``disk``).

    ``held`` is what busy units hold (counted, never evicted) and ``other``
    what is not evictable. ``remove()`` returns whether the unit went.

    0.131.0: ``reserve`` bytes must stay free above that floor too; when not
    even every unit's bytes give them, nothing goes for them. The units named
    in ``spare`` go last, and only over the budget, never for the disk.
    """
    spared = frozenset(spare)
    used = held + other + sum(size for _at, size, _name, _remove in units)
    cap_bytes = max_bytes
    if free_share > 0:
        free_now, _total = filesystem(cache)
        max_bytes = min(max_bytes, used + int(free_now * free_share))
    evicted: list[str] = []
    freed = 0
    if reserve > 0:
        free, total = filesystem(cache)
        gain = sum(size for _at, size, name, _remove in units if name not in spared)
        if free + gain < total * min_free_ratio + reserve:
            reserve = 0

    def low() -> bool:
        if min_free_ratio <= 0:
            return False
        free, total = filesystem(cache)
        return total > 0 and free < total * min_free_ratio + reserve

    why = None
    for _at, size, name, remove in sorted(
        units, key=lambda item: (item[2] in spared, item[0])
    ):
        over = used > max_bytes
        if not over and (name in spared or not low()):
            break
        why = why or ("over-budget" if over else "filesystem-low")
        if remove():
            used -= size
            freed += size
            evicted.append(name)
    free, total = filesystem(cache)
    report = {
        "schema": BUDGET_SCHEMA,
        "used_bytes": used,
        "max_bytes": max_bytes,
        "cap_bytes": cap_bytes,
        "limited_by": "disk" if max_bytes < cap_bytes else "cap",
        "free_share": free_share,
        "other_bytes": other,
        "held_bytes": held,
        "evicted": evicted,
        "freed_bytes": freed,
        "over_budget": used > max_bytes,
        "fs_free_bytes": free,
        "fs_total_bytes": total,
        "fs_low": bool(min_free_ratio > 0 and total and free < total * min_free_ratio),
        "min_free_ratio": min_free_ratio,
    }
    if why:
        report["evicted_for"] = why
    return report


def budget_line(report: Mapping[str, Any]) -> str:
    """0.90.0: the run's cache budget and why, as its log prints it."""
    gib = 2**30
    limit = int(report.get("max_bytes") or 0) / gib
    cap = int(report.get("cap_bytes") or 0) / gib
    free = int(report.get("fs_free_bytes") or 0) / gib
    share = float(report.get("free_share") or 0)
    why = (
        f"the cache plus {share:.0%} of its disk's {free:.1f} GiB free, under "
        f"the configured {cap:.1f} GiB"
        if report.get("limited_by") == "disk"
        else f"the configured budget; its disk has {free:.1f} GiB free"
    )
    return f"[piceli-dev] cache budget: {limit:.1f} GiB ({why})"


def _listed(path: Path, meta: dict[str, Any], *, busy: bool) -> dict[str, Any]:
    """0.53.0: one lineage as a budget report lists it."""
    return {
        "name": f"{path.parent.name}/{path.name}",
        "bytes": int(meta.get("bytes") or 0),
        "last_used": meta.get("last_used"),
        "busy": busy,
        "run": meta.get("run") or meta.get("last_run"),
        "hint": meta.get("hint"),
        "taken_at": meta.get("taken_at") if busy else None,
        "paused": meta.get("paused") if busy else None,
        # 0.131.0: what the run that holds it is expected to grow it to.
        **({"expected_bytes": meta["expects"]} if busy and "expects" in meta else {}),
    }


#: 0.143.0: a note per lineage that is gone (``<key>--<n>.json``): when, why
#: and for which run. Only to say why a later run is cold.
GONE = ".piceli-gone"
MAX_GONE = 256


def _commands(meta: Mapping[str, Any]) -> list[str]:
    found = meta.get("commands")
    return [str(key) for key in found] if isinstance(found, dict) else []


def note_gone(
    cache: Path, name: str, why: str, run: Any = None, commands: Iterable[str] = ()
) -> None:
    """0.143.0: remember that the lineage ``name`` (``KEY/N``) was removed:
    ``why`` is ``over-budget`` or ``filesystem-low`` (an eviction, for
    ``run``), ``over-cap`` (its own run grew it too much) or ``damaged``."""
    folder = cache / GONE
    note = folder / f"{name.replace('/', '--')}.json"
    body = {
        "lineage": name, "at": time.time(), "why": why,
        "run": None if run is None else str(run), "commands": list(commands),
    }  # fmt: skip
    try:
        folder.mkdir(exist_ok=True)
        partial = note.with_suffix(f".{os.getpid()}.partial")
        partial.write_text(json.dumps(body, sort_keys=True))
        os.replace(partial, note)
        notes = [(item.stat().st_mtime, item) for item in folder.glob("*.json")]
        for _at, item in sorted(notes, reverse=True)[MAX_GONE:]:
            item.unlink(missing_ok=True)
    except OSError:
        pass  # a note, never a reason to fail a run


def _gone(cache: Path, pattern: str) -> list[dict[str, Any]]:
    """The notes of the lineages of a key, newest first."""
    found = []
    for path in (cache / GONE).glob(pattern):
        try:
            note = json.loads(path.read_text())
            found.append((float(note["at"]), str(note["lineage"]), note))
        except (OSError, ValueError, KeyError, TypeError):
            continue
    return [item[2] for item in sorted(found, key=lambda i: i[:2], reverse=True)]


def cold_cause(
    cache: Path, lineage: Lineage, spec: Mapping[str, Any], base: str
) -> dict[str, Any] | None:
    """0.143.0: why the run's build does not start warm; ``None`` when it does.

    ``cause``:

    - ``other-lineage``: another run held the lineage that built this command
      (``lineage``), or all the lineages there were;
    - ``evicted``: the lineage was removed (``evicted_for``: ``over-budget``,
      ``filesystem-low`` or ``over-cap``; ``evicted_run``: for which run, or
      by it; ``evicted_at``);
    - ``damaged``: it was removed because its files were damaged;
    - ``cleared``: ``piceli dev cache clear`` emptied it;
    - ``unfinished``: the last run in it was killed before it ended;
    - ``command``: built before, but never with this command;
    - ``toolchain``: only lineages of another toolchain are there
      (``lineage``, one of them);
    - ``new``: the first build of this source and profile.

    ``base``: the lineage key before the toolchain's digest."""
    if lineage.warm and lineage.command_warm is not False:
        return None
    if lineage.elsewhere:
        return {"cause": "other-lineage", "lineage": lineage.elsewhere}
    if not lineage.created and not lineage.warm:
        return {"cause": "cleared" if lineage.emptied else "unfinished"}
    key, command = str(spec["lineage_key"]), command_key(dict(spec))
    notes = _gone(cache, f"{key}--*.json")
    same = [note for note in notes if command in (note.get("commands") or ())]
    if same or (lineage.created and notes and not lineage.beside):
        note = (same or notes)[0]
        if note.get("why") == "damaged":
            return {"cause": "damaged", "lineage": note["lineage"]}
        return {
            "cause": "evicted",
            "lineage": note["lineage"],
            "evicted_for": note.get("why"),
            "evicted_run": note.get("run"),
            "evicted_at": time.strftime(
                "%Y-%m-%dT%H:%M:%SZ", time.gmtime(float(note["at"]))
            ),
        }
    if lineage.warm:
        return {"cause": "command"}
    if lineage.beside:
        return {"cause": "other-lineage", "lineage": lineage.beside}
    variant = re.compile(re.escape(base) + r"-[0-9a-f]{10}")
    others = {
        path.parent.name
        for path in (cache / "lineages").glob("*/*")
        if path.name.isdigit()
    } | {str(n["lineage"]).split("/")[0] for n in _gone(cache, f"{base}-*.json")}
    others = {name for name in others if name != key and variant.fullmatch(name)}
    if others:
        return {"cause": "toolchain", "lineage": max(others)}
    return {"cause": "new"}


def evict(
    cache: Path,
    limit: int,
    *,
    min_free_ratio: float = 0.0,
    free_share: float = 0.0,
    reserve: int = 0,
    spare: Iterable[str] = (),
    now: float | None = None,
    run: Any = None,
) -> dict[str, Any]:
    """Keep the development cache within its budget (0.35.0: everything in
    it counts, not only the lineages' recorded bytes).

    Removes least recently used free lineages while the cache holds more
    than ``limit`` bytes, or its filesystem has less than ``min_free_ratio``
    free (0.90.0: and with ``free_share``, see :func:`shrink`). A lineage a
    run holds is counted, never removed. A free lineage
    without a size, or one a run took and never released (a killed pod), is
    measured first. Writes the report to :data:`BUDGET_FILE` and returns it.

    0.53.0: the report's ``lineages`` lists the lineages left, free or busy
    (``name``, ``bytes``, ``last_used``, ``busy``, ``run``, ``hint``,
    ``taken_at``, ``paused``).

    0.71.0: it lists quarantined lineages too (``quarantined`` true,
    ``error``, ``path`` under the cache, ``bytes`` ``None``: unknown, never
    counted), until a person removes them.

    0.103.0: the stored outputs (``outputs/<name>/<key>``,
    :func:`piceli.dev.outputs.units`) are evicted with the free lineages,
    oldest first; ``evicted`` names them so.

    0.131.0: ``reserve`` and ``spare``: see :func:`shrink`.

    0.143.0: ``run``: whom the room is for; each evicted lineage leaves a
    note (:func:`note_gone`), so a later cold run can say why it is cold.
    """
    now = time.time() if now is None else now
    cache.mkdir(parents=True, exist_ok=True)
    held = 0
    units: list[tuple[float, int, str, Callable[[], bool]]] = []
    locks: list[int] = []
    listed: list[dict[str, Any]] = []
    built: dict[str, list[str]] = {}  # 0.143.0: the commands each one finished
    lineages = cache / "lineages"
    try:
        for path in sorted(lineages.glob("*/*")):
            if not path.name.isdigit() or not path.is_dir():
                continue
            meta = _read_meta(path)
            if meta.get("quarantined"):
                # 0.71.0: never measured, locked nor evicted (never read).
                listed.append(
                    {
                        **_listed(path, meta, busy=False),
                        "bytes": None,
                        "quarantined": True,
                        "error": meta.get("quarantined"),
                        "path": f"lineages/{path.parent.name}/{path.name}",
                    }
                )
                continue
            changed = path.stat().st_mtime  # before the lock file touches it
            descriptor = _try_lock(path)
            if descriptor is None:
                held += int(meta.get("bytes") or 0)
                listed.append(_listed(path, meta, busy=True))
                continue
            locks.append(descriptor)
            if "bytes" not in meta or meta.get("taken_at"):
                meta["bytes"] = du(path)
                meta["last_used"] = float(
                    meta.get("last_used") or meta.get("taken_at") or changed
                )
                meta.pop("taken_at", None)
                meta.pop("paused", None)
                meta.pop("expects", None)
                if meta.get("run"):  # a killed run's mark
                    meta["last_run"] = meta.pop("run")
                _write_meta(path, meta)
            listed.append(_listed(path, meta, busy=False))
            built[f"{path.parent.name}/{path.name}"] = _commands(meta)

            def remove(path: Path = path) -> bool:
                _remove_tree(path)
                return True

            units.append(
                (
                    float(meta.get("last_used") or 0),
                    int(meta.get("bytes") or 0),
                    f"{path.parent.name}/{path.name}",
                    remove,
                )
            )
        # 0.71.0: a quarantined lineage is never read, so never measured.
        # 0.103.0: the published outputs are units too, oldest first.
        units.extend(outputs.units(cache))
        other, other_at = other_bytes(
            cache, ("lineages", QUARANTINE, outputs.OUTPUTS), now
        )
        listed.extend(quarantined(cache))
        report = shrink(
            cache,
            units,
            held,
            other,
            limit,
            min_free_ratio,
            free_share,
            reserve,
            spare,
        )
    finally:
        for descriptor in locks:
            os.close(descriptor)
    gone = set(report["evicted"])
    for name in report["evicted"]:
        if name in built:
            note_gone(cache, name, str(report.get("evicted_for")), run, built[name])
    report.update(
        at=now,
        other_at=other_at,
        lineages=[item for item in listed if item["name"] not in gone],
    )
    _write_budget(cache, report)
    return report


#: 0.38.1: how often a running command's cache disk is checked (statvfs),
#: and the least time between two measurements of its lineage (``du``).
WATCH_SECONDS = 15.0
MEASURE_SECONDS = 60.0
#: A lineage on a disk that looks fine is still measured this many
#: :data:`MEASURE_SECONDS` apart (a filesystem statvfs cannot see).
REMEASURE_FACTOR = 10
#: Under the disk floor a run stops once its lineage grew this much.
GROWTH_SLACK_BYTES = 1 << 30
#: 0.56.0: a run paused this long that still does not fit stops, so its
#: lineage is freed for the runs that wait (paused runs held their
#: lineages while the oldest run kept the cache over its budget).
PAUSE_LIMIT_SECONDS = 600.0


class CacheWatch:
    """0.38.1: holds a run's lineage to its cap while the command runs.

    ``cap`` is the budget minus what the rest of the cache held when the run
    took its lineage. Every :data:`WATCH_SECONDS` it reads the cache's disk
    (statvfs, cheap): the lineage's size is its last measurement plus what
    the disk lost since. Only when that estimate passes the cap, or the disk
    is under its floor, is the lineage measured (``du``, at most every
    :data:`MEASURE_SECONDS`). Calling it says whether the run must stop:
    ``stopped`` is then ``"over-cap"`` (the lineage passed its cap) or
    ``"filesystem-low"`` (the disk is under its floor and the lineage grew
    by :data:`GROWTH_SLACK_BYTES` in this run).

    0.53.0: with ``lineages`` (the last budget report's list) it stops a run
    only when no other lineage is busy. While others are, the youngest
    running run pauses (``paused``, for :func:`run_command` to ``SIGSTOP``
    its group) and resumes once its bytes fit the cap again, or once no
    older run is busy; every other run continues (the budget is soft while
    runs share it, and the oldest always proceeds). ``pauses`` lists each
    pause (``reason``, ``seconds``).

    0.56.0: a run paused for ``pause_limit`` seconds that still does not
    fit stops (``stopped``), so its lineage can be evicted.
    """

    def __init__(
        self,
        lineage: Path,
        cap: int,
        start_bytes: int,
        *,
        min_free_ratio: float = 0.0,
        every: float = WATCH_SECONDS,
        measure_every: float = MEASURE_SECONDS,
        slack: int = GROWTH_SLACK_BYTES,
        clock: Callable[[], float] = time.monotonic,
        make_room: Callable[[int], int] | None = None,
        lineages: Callable[[], list[dict[str, Any]]] | None = None,
        taken_at: float = 0.0,
        emit: Callable[[str], None] = lambda _line: None,
        pause_limit: float = PAUSE_LIMIT_SECONDS,
    ) -> None:
        self.lineage = lineage
        self.pause_limit = pause_limit
        self.name = f"{lineage.parent.name}/{lineage.name}"
        self.cap = cap
        self.make_room = make_room
        self.lineages = lineages
        self.taken_at = taken_at
        self.emit = emit
        self.start_bytes = self.bytes = start_bytes
        self.min_free_ratio = min_free_ratio
        self.every = every
        self.measure_every = measure_every
        self.slack = slack
        self.clock = clock
        self.stopped: str | None = None
        self.paused: dict[str, Any] | None = None
        self.pauses: list[dict[str, Any]] = []
        self.measured = 0
        self._paused_at = 0.0
        self._continued = False
        now = clock()
        self.checked_at = self.measured_at = now
        free, total = filesystem(lineage)
        self.disk_used = total - free if total else None

    def _low(self) -> bool:
        free, total = filesystem(self.lineage)
        return bool(
            self.min_free_ratio > 0 and total and free < total * self.min_free_ratio
        )

    def __call__(self) -> bool:
        if self.stopped:
            return True
        now = self.clock()
        if now - self.checked_at < self.every:
            return False
        self.checked_at = now
        grew = self.bytes > self.start_bytes + self.slack
        if self.paused is not None:
            # 0.53.0: paused, the lineage does not grow; make room and see.
            if self.make_room is not None:
                self.cap = self.make_room(self.bytes)
            self._decide(now, self._low() and grew)
            return self.stopped is not None
        free, total = filesystem(self.lineage)
        used = total - free if total else None
        low = bool(
            self.min_free_ratio > 0 and total and free < total * self.min_free_ratio
        )
        grown = (
            max(0, used - self.disk_used)
            if used is not None and self.disk_used is not None
            else None
        )
        suspect = low or grown is None or self.bytes + grown > self.cap
        wait = self.measure_every * (1 if suspect else REMEASURE_FACTOR)
        if now - self.measured_at < wait:
            return False
        self.bytes, self.measured_at, self.disk_used = du(self.lineage), now, used
        self.measured += 1
        try:  # so a start-time eviction elsewhere counts its real size
            _write_meta(self.lineage, {**_read_meta(self.lineage), "bytes": self.bytes})
        except OSError:
            pass
        grew = self.bytes > self.start_bytes + self.slack
        if (self.bytes > self.cap or (low and grew)) and self.make_room is not None:
            # 0.48.0: free lineages go before a running one is stopped.
            self.cap = self.make_room(self.bytes)
            low = self._low()
        self._decide(now, low and grew)
        return self.stopped is not None

    def _decide(self, now: float, low: bool) -> None:
        """0.53.0: stop, pause, continue or resume, from the cap and the
        other busy lineages."""
        why = "over-cap" if self.bytes > self.cap else "filesystem-low" if low else None
        if why is None:
            if self.paused is not None:
                self._resume(now, "room in the cache")
            return
        others = [
            item
            for item in (self.lineages() if self.lineages is not None else ())
            if item.get("busy") and item.get("name") != self.name
        ]
        if not others:  # this lineage alone is over the budget
            if self.paused is not None:
                self._resume(now, "no other run holds the cache")
            self.stopped = why
            return

        def age(item: dict[str, Any]) -> float:
            return float(item.get("taken_at") or 0)

        running = [item for item in others if not item.get("paused")]
        held = sum(int(item.get("bytes") or 0) for item in others) / 2**30
        if self.paused is not None:
            older = [item for item in others if age(item) < self.taken_at]
            if not older:
                self._resume(now, "the oldest run in the cache")
            elif now - self._paused_at >= self.pause_limit:
                waited = now - self._paused_at
                self._resume(now, "it stops instead")
                self.stopped = why
                self.emit(
                    f"[piceli-dev] run stopped ({why}): paused {waited:.0f} s while "
                    f"{len(older)} older run(s) still ran; its lineage "
                    "is freed for the runs that wait"
                )
            return
        older = any(age(item) < self.taken_at for item in running)
        if older and all(age(item) <= self.taken_at for item in running):
            self.paused = {"since": time.time(), "reason": why}
            self._paused_at = now
            self._mark()
            self.emit(
                f"[piceli-dev] run paused ({why}): its lineage holds "
                f"{self.bytes / 2**30:.1f} GiB over its cap of "
                f"{self.cap / 2**30:.1f} GiB while {len(others)} other run(s) "
                f"hold {held:.1f} GiB; it resumes when room appears"
            )
        elif not self._continued:
            self._continued = True
            self.emit(
                f"[piceli-dev] cache over budget ({why}): {len(others)} other "
                f"run(s) hold {held:.1f} GiB; this run continues (the budget is "
                "soft while runs share it)"
            )

    def _mark(self) -> None:
        try:
            meta = _read_meta(self.lineage)
            meta.pop("paused", None)
            if self.paused is not None:
                meta["paused"] = self.paused
            _write_meta(self.lineage, meta)
        except OSError:
            pass

    def _resume(self, now: float, because: str) -> None:
        assert self.paused is not None
        seconds = round(now - self._paused_at, 3)
        self.pauses.append({"reason": self.paused["reason"], "seconds": seconds})
        self.paused = None
        self._mark()
        self.emit(f"[piceli-dev] run resumed after {seconds:.0f} s ({because})")

    @property
    def paused_seconds(self) -> float:
        """0.53.0: the time this run spent paused (the deadline skips it)."""
        current = self.clock() - self._paused_at if self.paused is not None else 0
        return sum(float(item["seconds"]) for item in self.pauses) + current

    def close(self) -> None:
        """0.53.0: end a pause the command outlived (it was killed)."""
        if self.paused is not None:
            self._resume(self.clock(), "the command ended")


class Lineage:
    """A taken lineage: its directory, lock and whether it was built before.

    0.53.0: ``seed_from`` is the nearest sibling to copy into a new one."""

    def __init__(
        self,
        path: Path,
        descriptor: int,
        warm: bool,
        seed_from: Path | None = None,
        *,
        command_warm: bool | None = None,
        waited: float = 0.0,
        created: bool = False,
        emptied: bool = False,
        elsewhere: str | None = None,
        beside: str | None = None,
        no_copy: dict[str, Any] | None = None,
    ) -> None:
        self.path = path
        self.descriptor = descriptor
        #: Built before, by any command (the tree and some of target/).
        self.warm = warm
        self.seed_from = seed_from
        #: 0.61.0: this lineage last finished the run's own command key
        #: (``None``: the run has no key).
        self.command_warm = command_warm
        #: 0.61.0: seconds the run waited for a busy lineage warm for it.
        self.waited = waited
        #: 0.143.0, for :func:`cold_cause`: made for this run; emptied by
        #: ``piceli dev cache clear``; the busy lineage that finished this
        #: command; any busy one.
        self.created = created
        self.emptied = emptied
        self.elsewhere = elsewhere
        self.beside = beside
        #: 0.151.2: the copy there was no room for (:func:`no_room`), which
        #: the run would have started from otherwise.
        self.no_copy = no_copy

    def give_back(self) -> None:
        """0.131.0: the run was refused before it touched the lineage: as it
        was before the run took it (a new one goes)."""
        meta = _read_meta(self.path)
        if not self.warm and not (self.path / "target").exists():
            self.drop()
            return
        for key in ("taken_at", "run", "paused", "expects"):
            meta.pop(key, None)
        try:
            _write_meta(self.path, meta)
        finally:
            os.close(self.descriptor)

    def release(self, hint: str | None, run: str, command: str | None = None) -> int:
        """Record the run and free the lineage; the bytes it holds."""
        meta = _read_meta(self.path)
        for key in ("taken_at", "run", "paused", "expects"):
            meta.pop(key, None)
        now = time.time()
        meta.update(
            last_used=now,
            bytes=du(self.path),
            hint=hint,
            runs=int(meta.get("runs") or 0) + 1,
            last_run=run,
        )
        if command:
            # 0.61.0: the command keys this lineage finished, newest kept.
            done = dict(meta.get("commands") or {})
            done[command] = now
            meta["commands"] = dict(
                sorted(done.items(), key=lambda item: -float(item[1]))[:COMMAND_KEYS]
            )
        _write_meta(self.path, meta)
        os.close(self.descriptor)
        return int(meta["bytes"])

    def drop(self) -> int:
        """0.38.1: remove the lineage (it went over its cap) while still
        holding it; the bytes it held."""
        size = du(self.path)
        try:
            _remove_tree(self.path)
        finally:
            os.close(self.descriptor)
        return size


_SHA = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")


def distance(mirror: Path, one: str, two: str) -> int | None:
    """0.53.0: the commits between two heads (``git rev-list --count
    one...two``); ``None`` when either is not in the mirror or Git fails."""
    if not (_SHA.fullmatch(one) and _SHA.fullmatch(two)):
        return None
    if one == two:
        return 0
    try:
        done = _git(
            "--git-dir", str(mirror), "rev-list", "--count", f"{one}...{two}",
            timeout=60,
        )  # fmt: skip
    except (OSError, subprocess.SubprocessError):
        return None
    try:
        return int(done.stdout.strip()) if done.returncode == 0 else None
    except ValueError:
        return None


#: 0.61.0: how many command keys a lineage remembers.
COMMAND_KEYS = 16
#: 0.61.0: the environment that changes what cargo builds (part of the key).
_BUILD_ENV = re.compile(r"(CARGO_.*|RUST.*|CC|CXX|CFLAGS|CXXFLAGS|LDFLAGS|TARGET_.*)")
#: 0.61.0: how long a run waits for a busy lineage warm for its command
#: before it takes a cold one (``warm_wait_seconds`` in the spec).
WARM_WAIT_SECONDS = 120.0


def command_key(spec: dict[str, Any]) -> str | None:
    """0.61.0: what a lineage must have built for a run to be warm: the
    command up to ``--`` (test filters and binary arguments do not change
    what cargo compiles), the working directory and the build environment
    (``RUSTFLAGS``, ``CARGO_*``...). ``None`` without a command."""
    command = [str(part) for part in spec.get("command") or ()]
    if not command:
        return None
    if "--" in command:
        command = command[: command.index("--")]
    env = {
        str(key): str(value)
        for key, value in (spec.get("env") or {}).items()
        if _BUILD_ENV.fullmatch(str(key))
    }
    document = {"command": command, "cwd": str(spec.get("cwd") or "."), "env": env}
    return hashlib.sha256(json.dumps(document, sort_keys=True).encode()).hexdigest()[
        :16
    ]


def _finished(meta: dict[str, Any], key: str | None) -> bool:
    return bool(key) and key in (meta.get("commands") or {})


def nearest(
    items: list[tuple[dict[str, Any], Path]],
    hint: str | None,
    near: DeltaSource | None,
    command: str | None = None,
) -> tuple[dict[str, Any], Path] | None:
    """0.53.0: the lineage a run prefers among ``items`` (``(meta, path)``):
    the same hint (branch); else the smallest distance from its head to
    ``near``'s head in ``near``'s mirror; else the most recently used.

    0.61.0: only among the lineages that finished the run's ``command`` key,
    when any did: one warm for other commands only still compiles
    everything for a new target, profile or ``RUSTFLAGS``."""
    if not items:
        return None
    warm = [item for item in items if _finished(item[0], command)]
    if warm:
        items = warm

    def recent(item: tuple[dict[str, Any], Path]) -> float:
        return float(item[0].get("last_used") or 0)

    same = [item for item in items if hint and item[0].get("hint") == hint]
    if same:
        return max(same, key=recent)
    if near is not None:
        ranked = []
        for item in items:
            held = (item[0].get("materialized") or {}).get("sources") or {}
            head = (held.get(near.name) or {}) if isinstance(held, dict) else {}
            found = (
                distance(near.mirror, str(head.get("head")), near.head)
                if isinstance(head, dict) and head.get("head")
                else None
            )
            if found is not None:
                ranked.append((found, -recent(item), item))
        if ranked:
            return min(ranked, key=lambda entry: entry[:2])[2]
    return max(items, key=recent)


def _seeded(lineage: Path) -> str:
    """0.131.0: when a lineage began as a copy, and of which."""
    meta = _read_meta(lineage)
    if not meta.get("seeded_from"):
        return ""
    at = meta.get("seeded_at")  # none: seeded before 0.131.0
    when = (
        time.strftime(" at %Y-%m-%dT%H:%M:%SZ", time.gmtime(at))
        if isinstance(at, int | float)
        else ""
    )
    return f"; seeded from {meta['seeded_from']}{when}"


def _warmth(lineage: Lineage) -> str:
    """0.61.0: ``warm`` only when the lineage finished this very command.

    0.151.2: and the copy there was no room for."""
    warm = lineage.warm and lineage.command_warm is not False
    text = (
        "warm"
        if warm
        else "cold for this command, built before by others"
        if lineage.warm
        else "cold"
    )
    if lineage.waited >= 1:
        text += f", waited {lineage.waited:.0f} s for {'it' if warm else 'a warm one'}"
    if lineage.no_copy:
        gib = 2**30
        text += (
            f"; no room to copy {lineage.no_copy['lineage']}: "
            f"{lineage.no_copy['bytes'] / gib:.1f} GiB, the "
            + (
                "cache's disk can spare"
                if lineage.no_copy["limited_by"] == "disk"
                else "cache's budget leaves"
            )
            + f" {lineage.no_copy['room_bytes'] / gib:.1f} GiB"
        )
    return text


def no_room(source: Path, size: int, room: int, limited_by: str) -> dict[str, Any]:
    """0.151.2: why ``source`` was not copied (the result's ``cache.no_copy``):
    its ``bytes``, and the ``room_bytes`` the ``budget`` or the ``disk``
    (``limited_by``) left for a copy."""
    return {
        "lineage": f"{source.parent.name}/{source.name}",
        "bytes": size,
        "room_bytes": max(0, room),
        "limited_by": limited_by,
    }


def take_lineage(
    cache: Path,
    spec: dict[str, Any],
    clock: Callable[[], float],
    near: DeltaSource | None = None,
    room: int | None = None,
    no_copy: dict[str, Any] | None = None,
) -> Lineage:
    """The free lineage this run builds in (waits while all are busy).

    0.53.0: ``near`` (the run's first source) ranks free lineages by how
    close their head is to the run's (:func:`nearest`); a new lineage names
    the nearest sibling to seed from.

    0.151.2: ``room`` is what that copy may take (``None``: any size), and
    ``no_copy`` says that there is none (:func:`no_room`). A new lineage
    without its copy builds everything, so the run then waits for the busy
    lineage warm for its command, as at ``max_lineages``, and takes the
    nearest free one; only when every one stays busy does it start empty."""
    key = str(spec["lineage_key"])
    if not re.fullmatch(r"[A-Za-z0-9._-]{1,120}", key):
        raise RunError("dev-run-invalid", "the lineage key is not a safe name")
    root = cache / "lineages" / key
    root.mkdir(parents=True, exist_ok=True)
    most = max(1, int(spec.get("max_lineages") or 1))
    hint = spec.get("lineage_hint")
    command = command_key(spec)
    started = clock()
    deadline = started + float(spec.get("timeout_seconds") or 3600)
    patience = float(spec.get("warm_wait_seconds", WARM_WAIT_SECONDS) or 0)
    refused = no_copy is not None
    measured: dict[Path, int] = {}
    while True:
        select = os.open(root / ".select.lock", os.O_RDWR | os.O_CREAT, 0o600)
        try:
            fcntl.flock(select, fcntl.LOCK_EX)
            free: list[tuple[int, dict[str, Any], Path, int]] = []
            existing = sorted(
                int(path.name) for path in root.iterdir() if path.name.isdigit()
            )
            # 0.71.0: a lineage marked quarantined (its rename out failed) is
            # never taken, seeded from nor counted; its number stays used.
            shelved = {
                index
                for index in existing
                if _read_meta(root / str(index)).get("quarantined")
            }
            taken_numbers = set(existing)
            existing = [index for index in existing if index not in shelved]
            for index in list(existing):
                path = root / str(index)
                descriptor = _try_lock(path)
                if descriptor is None:
                    continue
                meta = _read_meta(path)
                if meta.get("damaged"):
                    # 0.69.0: a run judged it damaged and never removed it
                    # (its pod was killed): remove it, never build in it.
                    try:
                        _remove_tree(path)
                    finally:
                        os.close(descriptor)
                    note_gone(cache, f"{key}/{index}", "damaged", None, _commands(meta))
                    existing.remove(index)
                    taken_numbers.discard(index)
                    continue
                free.append((index, meta, path, descriptor))
            chosen = None
            seed = None
            # 0.61.0: no free lineage finished this command but a busy one
            # did (a cold build of a new target can take ten times as long
            # as a warm one): start a new lineage seeded from it when there
            # is room, else wait for it a while.
            busy = [index for index in existing if all(i[0] != index for i in free)]
            warm_elsewhere = (
                command is not None
                and not any(_finished(item[1], command) for item in free)
                and any(_finished(_read_meta(root / str(i)), command) for i in busy)
            )
            wait = warm_elsewhere and clock() - started < patience
            grow = len(existing) < most and (not free or warm_elsewhere)
            if grow:
                # 0.53.0: the nearest sibling with a build to copy.
                siblings = [
                    (_read_meta(root / str(i)), root / str(i))
                    for i in existing
                    if (root / str(i) / "target").is_dir()
                    and not _read_meta(root / str(i)).get("damaged")
                ]
                found = nearest(siblings, hint, near, command)
                if found and not refused:
                    size = int(found[0].get("bytes") or 0) or measured.get(found[1], 0)
                    if not size:
                        size = measured[found[1]] = du(found[1])
                    if room is None or size <= room:
                        seed, no_copy = found[1], None
                    else:
                        no_copy = no_room(found[1], size, room, "budget")
                if found and seed is None:  # 0.151.2: no room for the copy
                    grow = not free and not wait
            if free and not grow and not wait:
                best = nearest(
                    [(item[1], item[2]) for item in free], hint, near, command
                )
                chosen = next(item for item in free if best and item[2] == best[1])
            elif grow:
                index = next(
                    i for i in range(len(taken_numbers) + 1) if i not in taken_numbers
                )
                path = root / str(index)
                descriptor = _try_lock(path)
                if descriptor is not None:
                    chosen = (index, {}, path, descriptor)
            for item in free:
                if item is not chosen:
                    os.close(item[3])
            if chosen is not None:
                _index, meta, path, descriptor = chosen
                # 0.35.0: a lineage whose run never releases it (a killed
                # pod) keeps this mark; the next eviction measures it again.
                # 0.53.0: with its run, for the budget report.
                meta = {k: v for k, v in meta.items() if k not in ("paused", "expects")}
                _write_meta(
                    path,
                    {**meta, "taken_at": time.time(), "run": spec.get("run")},
                )
                return Lineage(
                    path,
                    descriptor,
                    # 0.151.2: a copy whose first run was killed holds a build.
                    bool(meta.get("runs", _commands(meta))),
                    seed,
                    command_warm=_finished(meta, command) if command else None,
                    waited=round(clock() - started, 3),
                    created=_index not in existing,
                    emptied=meta.get("runs") == 0,
                    elsewhere=next(
                        (
                            f"{key}/{i}"
                            for i in busy
                            if command and _finished(_read_meta(root / str(i)), command)
                        ),
                        None,
                    ),
                    beside=f"{key}/{busy[0]}" if busy else None,
                    no_copy=no_copy,
                )
        finally:
            os.close(select)
        if clock() >= deadline:
            raise RunError("dev-run-timed-out", "no free lineage in time")
        time.sleep(float(spec.get("poll_seconds") or 0.5))


# ---------------------------------------------- room before a run (0.131.0)
#: 0.131.0: how big lineages were when their runs ended, at the cache's root:
#: ``{"<lineage key>/<command key>/<kind>": {end, grew, complete, alone, at}}``.
#: It outlives the lineages, so a cold build's size is known.
SIZES_FILE = ".piceli-sizes.json"
MAX_SIZES = 256
#: An older record says little about today's build.
SIZE_TTL_SECONDS = 30 * 86400


def _read_sizes(cache: Path) -> dict[str, dict[str, Any]]:
    try:
        value = json.loads((cache / SIZES_FILE).read_text())
    except (OSError, ValueError):
        return {}
    oldest = time.time() - SIZE_TTL_SECONDS
    return {
        name: item
        for name, item in (value.items() if isinstance(value, dict) else ())
        if isinstance(item, dict) and float(item.get("at") or 0) > oldest
    }


def _write_sizes(cache: Path, sizes: Mapping[str, dict[str, Any]]) -> None:
    newest = sorted(sizes.items(), key=lambda item: -float(item[1]["at"]))
    partial = cache / f"{SIZES_FILE}.partial"
    partial.write_text(json.dumps(dict(newest[:MAX_SIZES]), sort_keys=True))
    os.replace(partial, cache / SIZES_FILE)


def _forget_sizes(cache: Path, lineage: str | None) -> None:
    """``piceli dev cache clear``: forget what the builds of ``lineage``
    (``KEY/N``, ``KEY``, a root source name; ``None``: all) are expected to
    need, also when no lineage of it is left."""
    if not (cache / SIZES_FILE).is_file():
        return
    with contextlib.suppress(OSError), _Locked(cache):
        kept = {}
        for name, item in _read_sizes(cache).items():
            key = name.split("/", 1)[0]
            if lineage is not None and not (
                key == lineage.split("/", 1)[0] or key.startswith(f"{lineage}-")
            ):
                kept[name] = item
        _write_sizes(cache, kept)


def _kind(lineage: Lineage) -> str:
    """How a lineage a run took starts: ``new``, ``other`` (built before by
    other commands only) or ``warm``; a copy is ``seeded``."""
    if not lineage.warm:
        return "new"
    return "other" if lineage.command_warm is False else "warm"


def record_size(
    cache: Path,
    spec: dict[str, Any],
    kind: str,
    start: int,
    end: int,
    *,
    complete: bool,
    alone: bool,
) -> None:
    """0.131.0: a run's lineage held ``start`` bytes before its command and
    ``end`` after. A run that did not pass (``complete`` false) only raises
    what is known. ``alone``: no other command built in the lineage."""
    command = command_key(spec)
    if not command:
        return
    name = f"{spec['lineage_key']}/{command}/{kind}"
    found = {"end": end, "grew": max(0, end - start)}
    try:
        with _Locked(cache):
            sizes = _read_sizes(cache)
            known = sizes.get(name)
            if known and not complete:
                complete = bool(known.get("complete")) and end <= int(known["end"])
                found = {key: max(found[key], int(known[key])) for key in found}
            sizes[name] = {
                **found, "complete": complete, "alone": alone, "at": time.time(),
            }  # fmt: skip
            _write_sizes(cache, sizes)
    except OSError:
        pass  # bookkeeping, never a reason to fail the run


def expected_growth(
    cache: Path, spec: dict[str, Any], kind: str, start: int, sibling: int = 0
) -> tuple[int, int]:
    """0.131.0: the bytes a run is expected to add to a lineage of ``start``
    bytes: ``(least, likely)``, from how the last runs of its command ended.

    They differ when the only known size also counts what other commands
    built. ``sibling``: the size of a lineage that finished this command.
    ``(0, 0)`` when nothing is known."""
    command = command_key(spec)
    prefix = f"{spec['lineage_key']}/{command}/"
    known = {
        name: item
        for name, item in (_read_sizes(cache) if command else {}).items()
        if name.startswith(prefix)
    }
    own = known.get(prefix + kind)
    least = 0
    if own:
        least = max(0, min(int(own["grew"]), int(own["end"]) - start))
        if own.get("complete"):
            return least, least
    if kind not in ("new", "other"):
        return least, least
    least = likely = max(least, sibling - start)
    if known:
        last = max(known.values(), key=lambda item: float(item["at"]))
        likely = max(least, int(last["end"]) - start)
        if last.get("alone"):
            least = likely
    return least, likely


def _busy(path: Path) -> bool:
    descriptor = _try_lock(path)
    if descriptor is not None:
        os.close(descriptor)
    return descriptor is None


def running_beside(cache: Path, own: Path) -> list[tuple[str, Path]]:
    """0.131.0: ``(run, lineage)`` of every other run that holds a lineage."""
    found = []
    for path in sorted((cache / "lineages").glob("*/*")):
        if path == own or not path.name.isdigit():
            continue
        meta = _read_meta(path)
        # Without the mark it is an eviction that holds the lock for a moment.
        if meta.get("taken_at") and _busy(path):
            found.append((str(meta.get("run") or "?"), path))
    return found


def running_growth(cache: Path, own: Path, *, measure: bool) -> tuple[int, int]:
    """0.131.0: the bytes other running runs are still expected to write, and
    how many of them. ``measure`` reads their lineages' sizes now (``du``);
    otherwise their last measured size counts, which can only be too small."""
    total = runs = 0
    for path in sorted((cache / "lineages").glob("*/*")):
        if path == own or not path.name.isdigit():
            continue
        meta = _read_meta(path)
        expects = meta.get("expects")
        if not isinstance(expects, int) or not _busy(path):
            continue
        left = expects - (du(path) if measure else int(meta.get("bytes") or 0))
        if left > 0:
            total, runs = total + left, runs + 1
    return total, runs


def _reflinks(folder: Path) -> bool:
    """Whether a copy in ``folder`` takes no space of its own."""
    one, two = folder / ".piceli-reflink", folder / ".piceli-reflink.copy"
    try:
        one.write_bytes(b"0" * 8192)
        done = subprocess.run(
            ["cp", "--reflink=always", str(one), str(two)],
            capture_output=True, check=False,
        )  # fmt: skip
        return done.returncode == 0
    except OSError:
        return False
    finally:
        one.unlink(missing_ok=True)
        two.unlink(missing_ok=True)


def preferred(
    cache: Path, spec: dict[str, Any], near: DeltaSource | None
) -> tuple[str, ...]:
    """0.131.0: the free lineage this run would take, for :func:`evict` to
    spare (none: ``()``)."""
    root = cache / "lineages" / str(spec["lineage_key"])
    items = []
    for path in sorted(root.glob("*")):
        if path.name.isdigit() and path.is_dir() and not _busy(path):
            meta = _read_meta(path)
            if not meta.get("quarantined") and not meta.get("damaged"):
                items.append((meta, path))
    best = nearest(items, spec.get("lineage_hint"), near, command_key(spec))
    return (f"{root.name}/{best[1].name}",) if best else ()


class Admission:
    """0.131.0: whether a run that took ``lineage`` has room to build, before
    its command starts (:meth:`decide`).

    The run is expected to add what the last run of its command added
    (:func:`expected_growth`), a copied lineage its copy too. That, plus what
    running runs are still expected to write, must leave the cache's disk its
    floor (``min_free_ratio``) free. Idle lineages are evicted for it, least
    recently used first, never the run's own nor the one it copies; none goes
    when all of them would not be enough.

    When it fits only once the runs beside it end (their lineages can go
    then), it starts all the same and shares the disk: :class:`CacheWatch`
    pauses the youngest run while the disk is low. A run that would not fit
    even then is refused, as the watch would stop it in the end.
    A run expected to grow by ``slack`` at most is always admitted: the stop
    during a run (:class:`CacheWatch`) would not end it either.
    """

    def __init__(
        self,
        cache: Path,
        lineage: Lineage,
        spec: dict[str, Any],
        *,
        limit: int,
        cap: int,
        other_bytes: int,
        min_free_ratio: float,
        slack: int,
        emit: Callable[[str], None],
    ) -> None:
        self.cache = cache
        self.lineage = lineage
        self.spec = spec
        self.limit = limit
        self.cap = cap
        #: What the budget leaves a lineage that is alone in the cache.
        self.alone_cap = max(0, limit - other_bytes)
        self.ratio = min_free_ratio
        self.slack = slack
        self.emit = emit
        #: The lineage to copy, when there is room for the copy.
        self.seed_from = lineage.seed_from
        self.running: tuple[int, int] = (0, 0)
        self.idle = 0  # what the idle lineages hold, at the last eviction
        #: The evictions made for the run (:func:`evict`'s reports).
        self.evictions: list[dict[str, Any]] = []
        self.report: dict[str, Any] = {}
        self._over_budget = False

    def _plans(self) -> list[tuple[str, int, int, int, int]]:
        """``(kind, start, copied, least, likely)``, the preferred one first."""
        found = []
        source, sibling = self.lineage.seed_from, 0
        if source is not None:
            meta = _read_meta(source)
            size = int(meta.get("bytes") or 0) or du(source)
            if _finished(meta, command_key(self.spec)):
                sibling = size
            if size <= self.cap:
                copied = 0 if _reflinks(self.lineage.path) else size
                least, likely = expected_growth(self.cache, self.spec, "seeded", size)
                found.append(("seeded", size, copied, copied + least, copied + likely))
        kind = _kind(self.lineage)
        start = int(_read_meta(self.lineage.path).get("bytes") or 0)
        growth = expected_growth(self.cache, self.spec, kind, start, sibling)
        return [*found, (kind, start, 0, *growth)]

    def _free(self) -> int:
        free, total = filesystem(self.cache)
        return free - int(total * self.ratio)

    def spare(self) -> int:
        """0.151.2: what the disk has left over its floor and what running
        runs are still expected to write."""
        return self._free() - self.running[0]

    def _fits(self, kind: str, grow: int, end: int) -> bool:
        """Whether there is room now, idle lineages evicted if that helps."""
        if grow <= self.slack:
            return True
        self._over_budget = end > self.alone_cap and not running_beside(
            self.cache, self.lineage.path
        )
        if self._over_budget:
            return False
        self.running = running_growth(self.cache, self.lineage.path, measure=False)
        if self._free() >= grow + self.running[0]:
            return True
        if self.running[0]:
            self.running = running_growth(self.cache, self.lineage.path, measure=True)
            if self._free() >= grow + self.running[0]:
                return True
        source = self.lineage.seed_from if kind == "seeded" else None
        report = evict(
            self.cache,
            self.limit,
            min_free_ratio=self.ratio,
            reserve=grow + self.running[0],
            run=self.spec.get("run"),
            spare=() if source is None else (f"{source.parent.name}/{source.name}",),
        )
        self.idle = max(
            0, report["used_bytes"] - report["held_bytes"] - report["other_bytes"]
        )
        if report["evicted"]:
            self.evictions.append(report)
            self.emit(
                f"[piceli-dev] cache room: evicted {len(report['evicted'])} idle "
                f"lineage(s), {report['freed_bytes'] / 2**30:.1f} GiB, before this "
                "run starts"
            )
        return self._free() >= grow + self.running[0]

    def _fits_later(self, grow: int) -> list[str]:
        """The runs beside this one, when it fits once they end: with every
        idle lineage and theirs gone. ``[]``: it never fits."""
        beside = running_beside(self.cache, self.lineage.path)
        if self._over_budget or not beside:
            return []
        room = self._free() + self.idle
        held = sum(int(_read_meta(path).get("bytes") or 0) for _run, path in beside)
        if room + held < grow:  # their last measured size can be too small
            held = sum(du(path) for _run, path in beside)
        return [run for run, _path in beside] if room + held >= grow else []

    def decide(self) -> None:
        """Make room, or refuse the run; records what it is expected to grow
        to (``expects`` in the lineage's meta) for the runs after it.

        :raises RunError: ``dev-cache-no-room``."""
        _free, total = filesystem(self.cache)
        if self.ratio <= 0 or not total:
            return
        gib = 2**30
        plans = self._plans()
        small = plans[0][4] <= self.slack  # admitted anyway: waits for nobody
        # One run at a time, so each counts the ones before it.
        with contextlib.nullcontext() if small else _Locked(self.cache):
            shared: list[str] = []
            for (kind, start, copied, least, likely), later in [
                *((plan, False) for plan in plans),
                *((plan, True) for plan in plans),
            ]:
                grow = None
                for size in dict.fromkeys((likely, least)):
                    if later:
                        shared = self._fits_later(size)
                    if shared or (
                        not later and self._fits(kind, size, start + size - copied)
                    ):
                        grow = size
                        break
                free, _total = filesystem(self.cache)
                self.report = {
                    "kind": kind,
                    "expected_growth_bytes": likely if grow is None else grow,
                    "running_growth_bytes": self.running[0],
                    "fs_free_bytes": free,
                    "floor_bytes": int(total * self.ratio),
                    **({"shares_with": shared} if shared else {}),
                }
                if grow is not None:
                    break
            else:
                raise RunError(
                    "dev-cache-no-room",
                    self._refusal(least, start),
                    admission={**self.report, "expected_growth_bytes": least},
                )
            if kind != "seeded":
                self.seed_from = None
            meta = _read_meta(self.lineage.path)
            _write_meta(self.lineage.path, {**meta, "expects": start + grow - copied})
        if likely > self.slack:
            others, runs = self.running
            self.emit(
                f"[piceli-dev] cache room: this run may add {likely / gib:.1f} GiB"
                + (f" and {runs} running run(s) {others / gib:.1f} GiB" if runs else "")
                + f"; the disk has {free / gib:.1f} GiB free and keeps "
                f"{total * self.ratio / gib:.1f} GiB"
                + ("" if grow == likely else ": it may be stopped while it builds")
            )
        if shared:
            limit = float(self.spec.get("cache_pause_seconds") or PAUSE_LIMIT_SECONDS)
            self.emit(
                f"[piceli-dev] cache room: shares the disk with {', '.join(shared)}; "
                "this run may pause until they end (it stops when it stays paused "
                f"for {limit / 60:.0f} min without room)"
            )

    def _refusal(self, grow: int, start: int) -> str:
        gib = 2**30
        size = f"its lineage is expected to grow by {grow / gib:.1f} GiB"
        if self._over_budget:
            return (
                f"run refused before it started: {size} to "
                f"{(start + grow) / gib:.1f} GiB, more than the "
                f"{self.alone_cap / gib:.1f} GiB the cache's budget leaves one lineage"
            )
        free, total = filesystem(self.cache)
        beside = len(running_beside(self.cache, self.lineage.path))
        return (
            f"run refused before it started: {size}, and the cache's disk has "
            f"{free / gib:.1f} GiB free, of which {total * self.ratio / gib:.1f} GiB "
            f"({self.ratio:.0%}) must stay free"
            + "; evicting every idle lineage"
            + (f", and those of the {beside} running run(s) too," if beside else "")
            + " would not make enough room"
        )


#: 0.53.0: the directories of a cargo profile whose entries are named after
#: a build unit (``<name>-<hash>``, a library with a ``lib`` prefix).
UNIT_DIRS = ("deps", ".fingerprint", "build", "incremental")


def _stems(name: str) -> set[str]:
    stem = name.split(".", 1)[0]
    return {stem, stem.removeprefix("lib")} - {""}


def _copy_dir(source: Path, dest: Path) -> str:
    """Copy a directory, reflinked where the filesystem can; the method."""
    try:
        done = subprocess.run(
            ["cp", "-a", "--reflink=auto", str(source), str(dest)],
            capture_output=True, check=False,
        )  # fmt: skip
        if done.returncode == 0 or dest.exists():
            return "cp"  # files that vanished meanwhile: the fix-up handles them
    except OSError:
        pass
    shutil.rmtree(dest, ignore_errors=True)  # cp rejects the flag (BSD, busybox)
    try:
        shutil.copytree(source, dest, symlinks=True, copy_function=shutil.copy2)
    except shutil.Error:
        pass  # files that vanished meanwhile: the fix-up handles them
    return "copytree"


def fix_copy(source: Path, copy: Path, *, units: bool) -> int:
    """0.53.0: make a copy of a directory that changed while it was copied
    safe to build on; the build units dropped.

    A copied file whose size or mtime differs from the source's now, or
    that is gone from the source, is removed. With ``units`` (a cargo
    target), every entry of its unit (the same ``<name>-<hash>`` under the
    profile's :data:`UNIT_DIRS`) goes with it, so cargo rebuilds that unit;
    cargo's ``.cargo-lock`` files go too."""
    stale: dict[Path, list[set[str]]] = {}
    for directory, dirs, files in os.walk(copy):
        here = Path(directory)
        relative = here.relative_to(copy)
        links = [name for name in dirs if (here / name).is_symlink()]
        for name in [*files, *links]:
            copied = here / name
            if units and name == ".cargo-lock":
                copied.unlink(missing_ok=True)
                continue
            original = source / relative / name
            try:
                one, two = copied.lstat(), original.lstat()
                if copied.is_symlink() or original.is_symlink():
                    same = (
                        copied.is_symlink()
                        and original.is_symlink()
                        and os.readlink(copied) == os.readlink(original)
                    )
                else:
                    same = (one.st_size, one.st_mtime_ns) == (
                        two.st_size,
                        two.st_mtime_ns,
                    )
            except OSError:
                same = False
            if same:
                continue
            copied.unlink(missing_ok=True)
            parts = (*relative.parts, name)
            hit = next(
                (i for i, part in enumerate(parts[:-1]) if i and part in UNIT_DIRS),
                None,
            )
            if units and hit is not None:
                stale.setdefault(copy.joinpath(*parts[:hit]), []).append(
                    _stems(parts[hit + 1])
                )
    dropped = 0
    for profile, groups in stale.items():
        merged: list[set[str]] = []  # libfoo-1a.rlib and foo-1a.d: one unit
        for group in groups:
            joined = [known for known in merged if known & group]
            merged = [known for known in merged if not known & group]
            merged.append(group.union(*joined))
        dropped += len(merged)
        stems = set().union(*merged)
        for folder in UNIT_DIRS:
            found = profile / folder
            for entry in list(found.iterdir()) if found.is_dir() else ():
                if not _stems(entry.name) & stems:
                    continue
                if entry.is_dir() and not entry.is_symlink():
                    shutil.rmtree(entry, ignore_errors=True)
                else:
                    entry.unlink(missing_ok=True)
    return dropped


def seed_lineage(lineage: Path, source: Path, cap: int) -> dict[str, Any] | None:
    """0.53.0: copy ``source`` (a sibling lineage, free or busy) into the new
    ``lineage``: its ``tree/`` and ``target/``, then :func:`fix_copy`. The
    seed report (``from``, ``bytes``, ``seconds``, ``method``,
    ``dropped_units``), or ``None`` when the source does not fit ``cap``.

    The new lineage's meta records ``seeded_from`` and the source's
    ``fetched``, and no ``materialized``: its first sync is full (unchanged
    files keep their mtime).

    0.151.2: also the ``commands`` the source had finished when the copy
    began, so the copy is warm for them too. One the source no longer lists
    at the end (its target was removed meanwhile) does not count."""
    known = _read_meta(source)
    size = int(known.get("bytes") or 0) or du(source)
    if size > cap or not (source / "target").is_dir():  # gone since it was chosen
        return None
    began = time.monotonic()
    method = "copytree"
    dropped = 0
    try:
        for part in ("tree", "target"):
            if (source / part).is_dir():
                method = _copy_dir(source / part, lineage / part)
                dropped += fix_copy(
                    source / part, lineage / part, units=part == "target"
                )
    except OSError:
        for part in ("tree", "target"):
            shutil.rmtree(lineage / part, ignore_errors=True)
        raise
    name = f"{source.parent.name}/{source.name}"
    held = du(lineage)
    meta = _read_meta(lineage)
    meta.pop("materialized", None)
    meta.pop("own_crates_aged", None)
    meta.update(seeded_from=name, seeded_at=time.time(), bytes=held)
    if known.get("fetched"):
        meta["fetched"] = known["fetched"]
    still = _commands(_read_meta(source))
    done = {key: known["commands"][key] for key in _commands(known) if key in still}
    if done:
        meta["commands"] = done
    _write_meta(lineage, meta)
    return {
        "from": name,
        "bytes": held,
        "seconds": round(time.monotonic() - began, 3),
        "method": method,
        "dropped_units": dropped,
    }


# ------------------------------------------- a seeded lineage's crates (0.131.0)
_LOCKED_NAME = re.compile(r"""^name\s*=\s*["']([^"']+)["']""", re.MULTILINE)
_LOCKED_SOURCE = re.compile(r"^source\s*=", re.MULTILINE)
_PACKAGE_NAME = re.compile(
    r"""^\[package\]\s*$(?:\n(?!\[).*)*?\nname\s*=\s*["']([^"']+)["']""", re.MULTILINE
)


def own_crates(tree: Path) -> set[str]:
    """0.131.0: the crates whose source is the tree itself (path crates): the
    packages of its ``Cargo.lock`` files that name no ``source``; without a
    lock file, every ``Cargo.toml``'s package."""
    locks: list[Path] = []
    manifests: list[Path] = []
    for directory, dirs, files in os.walk(tree):
        dirs[:] = [d for d in dirs if d not in ("target", ".git", "node_modules")]
        if "Cargo.lock" in files:
            locks.append(Path(directory) / "Cargo.lock")
        if "Cargo.toml" in files:
            manifests.append(Path(directory) / "Cargo.toml")
    names: set[str] = set()
    for lock in locks:
        for package in lock.read_text(errors="replace").split("[[package]]")[1:]:
            found = _LOCKED_NAME.search(package)
            if found and not _LOCKED_SOURCE.search(package):
                names.add(found.group(1))
    if not locks:
        for manifest in manifests:
            found = _PACKAGE_NAME.search(manifest.read_text(errors="replace"))
            if found:
                names.add(found.group(1))
    return names


def age_crates(target: Path, names: Iterable[str]) -> list[str]:
    """0.131.0: forget that ``names`` are built in ``target``, so cargo
    compiles each once more; the crates that were.

    Cargo keeps a path crate fresh when its workspace moves (paths in its
    records are relative) and ignores that ``CARGO_MANIFEST_DIR`` and
    ``CARGO_BIN_EXE_*`` changed. Only the records go; the artifacts are
    written again in place."""
    wanted = {_crate(name) for name in names}
    aged: set[str] = set()
    for record in rust_paths.records(target):
        if record.name == ".fingerprint":  # <name>-<hash>/ in one folder
            units = [(unit.name.rpartition("-")[0], unit) for unit in record.iterdir()]
        else:  # cargo 1.100: build/<name>/<hash>/fingerprint
            units = [(record.parent.parent.name, record)]
        for name, unit in units:
            if _crate(name) in wanted:
                shutil.rmtree(unit)
                aged.add(name)
    return sorted(aged)


def _same(source: Path, dest: Path) -> bool:
    try:
        left, right = source.lstat(), dest.lstat()
    except OSError:
        return False
    if source.is_symlink() or dest.is_symlink():
        return (
            source.is_symlink()
            and dest.is_symlink()
            and os.readlink(source) == os.readlink(dest)
        )
    if not dest.is_file() or left.st_size != right.st_size:
        return False
    if (left.st_mode & 0o111) != (right.st_mode & 0o111):
        return False
    with source.open("rb") as one, dest.open("rb") as two:
        while True:
            block = one.read(1 << 20)
            if block != two.read(1 << 20):
                return False
            if not block:
                return True


def sync_tree(source: Path, dest: Path) -> dict[str, int]:
    """Make ``dest`` hold ``source``; unchanged files keep their mtime.

    0.71.0: then removes every folder left empty (:func:`prune_empty_dirs`),
    bottom-up: never ``dest`` itself nor anything in a ``target`` or
    ``.git`` folder."""
    counts = {"written": 0, "removed": 0, "kept": 0, "removed_dirs": 0}
    dest.mkdir(parents=True, exist_ok=True)
    wanted: set[str] = set()
    for directory, dirs, files in os.walk(source):
        relative = os.path.relpath(directory, source)
        base = dest if relative == "." else dest / relative
        if relative != ".":
            wanted.add(relative)
        if base.is_symlink() or (base.exists() and not base.is_dir()):
            base.unlink()
        base.mkdir(exist_ok=True)
        for name in [*files, *[d for d in dirs if (Path(directory) / d).is_symlink()]]:
            item = Path(directory) / name
            target = base / name
            key = os.path.normpath(os.path.join(relative, name))
            wanted.add(key)
            if _same(item, target):
                counts["kept"] += 1
                continue
            if target.is_dir() and not target.is_symlink():
                shutil.rmtree(target)
            elif target.exists() or target.is_symlink():
                target.unlink()
            if item.is_symlink():
                os.symlink(os.readlink(item), target)
            else:
                partial = base / f".{name}.piceli-sync"
                shutil.copyfile(item, partial)
                os.chmod(partial, item.stat().st_mode & 0o777)
                os.replace(partial, target)
            counts["written"] += 1
        dirs[:] = [d for d in dirs if not (Path(directory) / d).is_symlink()]
    for directory, dirs, files in os.walk(dest, topdown=False):
        relative = os.path.relpath(directory, dest)
        for name in [*files, *[d for d in dirs if (Path(directory) / d).is_symlink()]]:
            key = os.path.normpath(os.path.join(relative, name))
            if key not in wanted:
                os.unlink(os.path.join(directory, name))
                counts["removed"] += 1
        if relative != "." and relative not in wanted:
            shutil.rmtree(directory, ignore_errors=True)
            counts["removed_dirs"] += 1
    # 0.71.0: folders left empty go too, also those the source itself has
    # empty (Git tracks no empty folder: one in an upload is a leftover of a
    # branch switch, and a cargo glob member fails on it).
    counts["removed_dirs"] += prune_empty_dirs(dest)
    return counts


# ------------------------------------------------------------------ command


# ------------------------------------------------- corrupted cargo caches (0.19)
#: A rustc crash (an ICE: internal compiler error), in every rustc's words.
_ICE = re.compile(
    r"internal compiler error|thread 'rustc'(?: \(\d+\))? panicked"
    r"|the compiler unexpectedly panicked"
)
#: Output that means a cached artifact is damaged, not the code: the loader
#: refusing a proc-macro ``.so``, invalid crate metadata, a linker reading a
#: truncated or garbled object (a run killed mid-write, a faulty disk).
_CORRUPT = (
    # 0.20: rustc's incremental state broke the compiler itself (an ICE in
    # dep_graph/serialized.rs on a faulty node): drop incremental/, retry.
    # 0.64.0: rustc 1.97 says "thread 'rustc' (1169) panicked" and "the
    # compiler unexpectedly panicked", without "internal compiler error".
    ("incremental", _ICE),
    (
        "loader",
        re.compile(
            r"error while loading shared libraries|cannot open shared object"
            r"|invalid ELF header|R_X86_64_[A-Z0-9_]+|\bld\.so\b"
            r"|(?:failed|cannot) to load proc[- ]macro|proc[- ]macro .* could not be loaded"
        ),
    ),
    (
        "metadata",
        re.compile(r"E0786|found invalid metadata files|invalid metadata version"),
    ),
    (
        "link",
        re.compile(
            r"undefined (?:hidden )?symbol|file truncated|file format not recognized"
            r"|malformed archive|archive has no index"
        ),
    ),
)
_ARTIFACT = re.compile(
    r"(?:/deps/(?:lib)?|/incremental/|/build/|/\.fingerprint/)"
    r"([A-Za-z0-9_-]+)-([0-9a-z]{1,24})(?=[./\s'\"`]|$)"
)
_TICKED = re.compile(r"for crate `([A-Za-z0-9_-]+)`")
_COULD_NOT_COMPILE = re.compile(r"could not compile `([A-Za-z0-9_-]+)`")
_ENTRY = re.compile(r"^(?:lib)?([A-Za-z0-9_-]+)-[0-9a-z]{1,24}(?:\..*)?$")
_ARTIFACT_DIRS = frozenset({"deps", ".fingerprint", "build", "incremental"})


def _crate(name: str) -> str:
    return name.replace("-", "_")


def corrupt_crates(lines: list[str]) -> tuple[list[str], str | None]:
    """The crates whose cached artifacts a failed build's output blames, and
    the kind of damage (``loader``, ``metadata``, ``link``); ``([], None)``
    for an ordinary failure."""
    for kind, signature in _CORRUPT:
        hits = [line for line in lines if signature.search(line)]
        if not hits:
            continue
        found: set[str] = set()
        for line in hits:
            found |= {_crate(match[0]) for match in _ARTIFACT.findall(line)}
            found |= {_crate(name) for name in _TICKED.findall(line)}
        if kind == "link":  # the objects are the failing crate's own
            for line in lines:
                found |= {_crate(match[0]) for match in _ARTIFACT.findall(line)}
                found |= {_crate(name) for name in _COULD_NOT_COMPILE.findall(line)}
        return sorted(found), kind
    return [], None


# ------------------------------------------------- machine health (0.22)
#: Output that points at the machine rather than the code: a compiler that
#: crashed, a process killed by a hardware fault, a link that lost symbols, a
#: cached blob whose bytes no longer match their digest. A build host that
#: shows these repeatedly is quarantined (:mod:`piceli.dev.health`).
HEALTH_SIGNATURES = (
    ("internal-compiler-error", _ICE),
    (
        "link-symbol",
        re.compile(
            r"undefined (?:hidden )?symbol|hidden symbol `[^`']*' is(?:n't)? "
            r"(?:referenced|defined)"
        ),
    ),
    ("segfault", re.compile(r"Segmentation fault|SIGSEGV|signal: 11\b")),
    ("illegal-instruction", re.compile(r"Illegal instruction|SIGILL|signal: 4\b")),
    ("bus-error", re.compile(r"\bBus error\b|SIGBUS|signal: 7\b")),
    (
        "machine-check",
        re.compile(r"\bmce: |[Mm]achine [Cc]heck|Hardware Error"),
    ),
    ("cache-corrupt", re.compile(r"\[piceli\] cache-corrupt: ")),
    # A host build step repaired its cargo cache (piceli.artifacts.host_execution).
    ("cache-repaired", re.compile(r"\[piceli\] .*: corrupted cache \(")),
    # 0.137.0: a build host's cache volume its build user cannot write
    # (piceli.infra.builder_serve.ready_cache).
    ("cache-not-writable", re.compile(r"\[piceli\] cache-not-writable: ")),
)


#: 0.67.0: a process killed by a signal, in cargo's, rustc's and gcc's words
#: (``(signal: 9, SIGKILL: kill)``, ``ld terminated with signal 9``).
_SIGNAL_LINE = re.compile(
    r"\(signal: (\d+)(?:, (SIG[A-Z0-9]+))?|terminated with signal (\d+)"
)
#: 0.67.0: what a signal says about a failed run. SIGKILL is almost always
#: the kernel's out-of-memory killer or the container's memory limit.
#: By name: numbers differ between Linux and macOS (7 is SIGBUS on one,
#: SIGEMT on the other).
SIGNAL_CAUSES = {
    "SIGKILL": "out-of-memory",
    "SIGSEGV": "host-or-toolchain",
    "SIGBUS": "host-or-toolchain",
    "SIGILL": "host-or-toolchain",
}


def failure_signal(code: int | None, lines: Iterable[str]) -> dict[str, Any] | None:
    """0.67.0: the signal that ended a failed run, as ``{"number", "name",
    "from", "cause"}``: the command's own (a negative code, or a shell's
    128 + N), else the first one its output names (a linker or a test
    binary killed under cargo); ``None`` when there is none."""
    number, name, where = None, None, "command"
    if code is not None and code < 0:
        number = -code
    elif code is not None and 128 < code < 128 + 65:
        number = code - 128
    if number is None:
        for line in lines:
            found = _SIGNAL_LINE.search(line)
            if found:
                number, where = int(found.group(1) or found.group(3)), "output"
                name = found.group(2)  # the text's name holds on any system
                break
    if number is None:
        return None
    if name is None:
        try:
            name = signal.Signals(number).name
        except ValueError:
            name = f"signal {number}"
    found_signal: dict[str, Any] = {"number": number, "name": name, "from": where}
    cause = SIGNAL_CAUSES.get(name)
    if cause:
        found_signal["cause"] = cause
    return found_signal


def health_signal(lines: Iterable[str]) -> dict[str, str] | None:
    """The first line of ``lines`` with a machine-health signature, as
    ``{"kind", "line"}``; ``None`` when there is none."""
    for line in lines:
        for kind, signature in HEALTH_SIGNATURES:
            if signature.search(line):
                return {"kind": kind, "line": line.strip()[:300]}
    return None


def clear_incremental(target: Path) -> int:
    """Remove every ``incremental/`` directory of a cargo target (every
    profile and triple); how many went."""
    removed = 0
    for root, dirs, _files in os.walk(target):
        if "incremental" in dirs:
            shutil.rmtree(Path(root) / "incremental", ignore_errors=True)
            dirs.remove("incremental")
            removed += 1
        dirs[:] = [d for d in dirs if d not in _ARTIFACT_DIRS]
    return removed


# ------------------------------------------------- damaged lineages (0.69.0)
#: 0.69.0: rustc itself killed by a fault while compiling (not a test binary:
#: only the build's output, before cargo's ``Finished``, is read).
_RUSTC_CRASH = re.compile(
    r"rustc interrupted by SIG(?:SEGV|BUS)"
    r"|process didn't exit successfully: `(?:[^`\s]*/)?rustc(?:\s[^`]*)?` "
    r"\(signal: (?:\d+, SIG(?:SEGV|BUS)|(?:7|11)\b)"
)
#: 0.69.0: a process killed by a fault, in any words (with a path: below).
_FAULT = re.compile(r"SIGSEGV|SIGBUS|\(signal: (?:7|11)\b")
#: 0.69.0: a linker refusing a file, the file first (``rust-lld: error:
#: /cache/.../deps/libarrow_ord-05e6.rlib(...)``); never ``undefined symbol``.
_LINKER_FILE = re.compile(
    r"\b(?:rust-lld|ld\.lld|ld\.gold|lld|ld|mold): (?:(?:fatal )?error: )?(/\S+)"
)
#: 0.69.0: kinds of corrupted cache that, still there after their repair,
#: mean the damage is elsewhere in the target (never ``link``: an undefined
#: symbol twice is usually the code's own).
_PERSISTENT = ("incremental", "loader", "metadata")


def lineage_damage(
    lines: list[str], target: Path, *, persisted: bool = False
) -> str | None:
    """0.69.0: the line that says a lineage's whole cargo ``target`` is
    damaged, not one crate's artifacts or its incremental state; ``None``
    for an ordinary failure.

    ``lines`` is the build's output (not the tests'). Damage is rustc killed
    by SIGSEGV or SIGBUS, a process killed by one of them that names a path
    inside ``target``, or a linker refusing a file inside ``target``. With
    ``persisted`` (the output of a retry after a repair), a corrupted cache
    of a kind in :data:`_PERSISTENT` counts too.
    """
    inside = str(target).rstrip("/") + "/"
    for line in lines:
        if _RUSTC_CRASH.search(line):
            return line.strip()[:300]
        if inside in line and _FAULT.search(line):
            return line.strip()[:300]
        found = _LINKER_FILE.search(line)
        if found and found.group(1).startswith(inside):
            return line.strip()[:300]
    if persisted:
        for kind, signature in _CORRUPT:
            if kind in _PERSISTENT:
                hit = next((line for line in lines if signature.search(line)), None)
                if hit is not None:
                    return hit.strip()[:300]
    return None


def clear_target(lineage: Path) -> int:
    """0.69.0: remove a lineage's whole cargo ``target`` (its tree, the
    sources, stays); how many top-level entries went. The commands it
    finished are forgotten: the next build is cold."""
    target = lineage / "target"
    removed = len(list(target.iterdir())) if target.is_dir() else 0
    _remove_tree(target)
    target.mkdir(parents=True, exist_ok=True)
    meta = _read_meta(lineage)
    meta.pop("commands", None)
    _write_meta(lineage, meta)
    return removed


def clear_crates(target: Path, crates: list[str]) -> int:
    """Remove the named crates' artifacts (deps, fingerprints, build script
    outputs, incremental state) from a cargo target directory; how many
    entries went."""
    wanted = {_crate(name) for name in crates}
    removed = 0
    for root, dirs, _files in os.walk(target):
        here = Path(root)
        if here.name in _ARTIFACT_DIRS:
            for entry in list(here.iterdir()):
                found = _ENTRY.match(entry.name)
                if found and _crate(found.group(1)) in wanted:
                    if entry.is_dir() and not entry.is_symlink():
                        shutil.rmtree(entry, ignore_errors=True)
                    else:
                        entry.unlink(missing_ok=True)
                    removed += 1
            dirs[:] = []  # never below an artifact directory
    return removed


# --------------------------------------- damaged registry sources (0.77.0)
#: 0.77.0: cargo or rustc could not read or parse a file (rustc's
#: ``couldn't read `PATH`: stream did not contain valid UTF-8``, cargo's
#: ``failed to parse manifest at `PATH```, a lexer refusing a byte). It is a
#: damaged extracted crate only when that file is under the cargo home's
#: ``registry/src/``: in the same line or in the few that follow it (cargo's
#: ``Caused by:``, rustc's `` --> PATH``).
_UNREADABLE = re.compile(
    r"couldn't read |failed to (?:read|parse manifest at|load manifest)"
    r"|stream did not contain valid UTF-8|invalid UTF-8|invalid character"
    r"|unknown start of token"
)
#: How many lines after such a line may name its file.
_UNREADABLE_SPAN = 4
#: An extracted crate's directory: ``NAME-VERSION``.
_SRC_DIR = re.compile(r"^([A-Za-z0-9_-]+?)-(\d+\.\d+\.\d+(?:[-+][0-9A-Za-z.+-]*)?)$")
#: 0.77.0: cargo's package cache locks in a cargo home, in the order its
#: ``MutateExclusive`` mode (``cargo clean gc``) takes them. Cargo holds the
#: first while it downloads and extracts crates, and the second (shared)
#: through a whole build.
CARGO_LOCKS = (".package-cache", ".package-cache-mutate")
#: 0.77.0: how long a run's repair waits for cargo's extraction lock.
REGISTRY_LOCK_SECONDS = 120.0
#: 0.77.0: how long ``piceli dev cache clear`` waits for a cargo home's
#: builds to end before it reports that home busy.
REGISTRY_CLEAR_LOCK_SECONDS = 60.0


def registry_src_damage(lines: list[str], home: Path) -> list[dict[str, str]]:
    """0.77.0: the extracted crates under ``home/registry/src/`` that a
    failed build could not read or parse, each once, as ``{"index",
    "crate", "line"}`` (``crate`` is ``NAME-VERSION``); ``[]`` when none."""
    root = str(home).rstrip("/") + "/registry/src/"
    pattern = re.compile(
        r"(?<![^\s`'\"(])" + re.escape(root) + r"([A-Za-z0-9_.+-]+)/([A-Za-z0-9_.+-]+)"
    )
    found: dict[tuple[str, str], str] = {}
    for at, line in enumerate(lines):
        if not _UNREADABLE.search(line):
            continue
        for offset, near in enumerate(lines[at : at + 1 + _UNREADABLE_SPAN]):
            if offset and FirstError._START.match(near):
                break  # the next error is another one's
            hit = pattern.search(near)
            if hit is None:
                continue
            index, crate = hit.group(1), hit.group(2)
            if index not in (".", "..") and _SRC_DIR.match(crate):
                found.setdefault((index, crate), line.strip()[:300])
            break
    return [
        {"index": index, "crate": crate, "line": line}
        for (index, crate), line in sorted(found.items())
    ]


def _cargo_lock(home: Path, wait: float, *, mutate: bool) -> list[int] | None:
    """0.77.0: hold cargo's own package cache lock of ``home`` exclusively:
    the extraction lock, and with ``mutate`` also the one every build holds
    shared (as ``cargo clean gc`` does). The descriptors, or ``None`` when
    not held within ``wait`` seconds (or ``home`` cannot hold them)."""
    deadline = time.monotonic() + wait
    held: list[int] = []
    try:
        for name in CARGO_LOCKS[: 2 if mutate else 1]:
            descriptor = os.open(home / name, os.O_RDWR | os.O_CREAT, 0o644)
            held.append(descriptor)
            while True:
                try:
                    fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    if time.monotonic() >= deadline:
                        raise
                    time.sleep(0.2)
    except OSError:
        for descriptor in held:
            os.close(descriptor)
        return None
    return held


def remove_registry_src(home: Path, index: str, crate: str) -> bool:
    """0.77.0: remove one extracted crate, ``home/registry/src/INDEX/CRATE``;
    cargo extracts it again from its ``.crate`` in ``registry/cache/`` on the
    next build. Only a real directory strictly inside ``registry/src/INDEX/``
    goes: no ``..``, no symbolic link on the way (``registry``, ``src``, the
    index or the crate). ``True`` when it is gone (or already was)."""
    if index in ("", ".", "..") or "/" in index or not _SRC_DIR.match(crate):
        return False
    src = home / "registry" / "src"
    try:
        real = src.resolve(strict=True)
        if real != home.resolve(strict=True) / "registry" / "src":
            return False  # registry/ or src/ is a link elsewhere
    except OSError:
        return False
    path = src / index / crate
    if (src / index).is_symlink() or path.is_symlink():
        return False
    if not path.exists():
        return True
    if not path.is_dir() or path.resolve().parent.parent != real:
        return False
    _remove_tree(path)
    return not path.exists()


def reextract_registry_src(
    home: Path, damaged: list[dict[str, str]], wait: float
) -> dict[str, Any] | None:
    """0.77.0: remove the damaged extracted crates of a cargo home under
    cargo's extraction lock (never while a cargo extracts there); the
    repair's record, or ``None`` when the lock was not free in time."""
    held = _cargo_lock(home, wait, mutate=False)
    if held is None:
        return None
    try:
        removed = [
            item["crate"]
            for item in damaged
            if remove_registry_src(home, item["index"], item["crate"])
        ]
    finally:
        for descriptor in held:
            os.close(descriptor)
    return {
        "kind": "registry-src-reextracted",
        "crates": removed,
        "entries": len(removed),
        "paths": [f"registry/src/{item['index']}/{item['crate']}" for item in damaged],
    }


def _src_wanted(name: str, crates: list[str] | tuple[str, ...]) -> bool:
    found = _SRC_DIR.match(name)
    if found is None:
        return False
    if not crates:
        return True
    return any(
        name == wanted or _crate(found.group(1)) == _crate(wanted) for wanted in crates
    )


def clear_registry_src(
    cache: Path,
    crates: list[str] | tuple[str, ...] = (),
    wait: float = REGISTRY_CLEAR_LOCK_SECONDS,
) -> tuple[list[dict[str, Any]], list[str]]:
    """0.77.0: remove extracted crates (``registry/src/*/NAME-VERSION``) from
    every cargo home of the cache: all, or only ``crates`` (a name: every
    version; ``NAME-VERSION``: that one). Never ``registry/cache`` (the
    ``.crate`` files) nor ``registry/index``. A cargo home whose builds still
    hold cargo's lock after ``wait`` seconds is skipped. ``(removed, busy)``."""
    removed: list[dict[str, Any]] = []
    busy: list[str] = []
    homes = cache / "cargo-home"
    for home in sorted(homes.iterdir()) if homes.is_dir() else ():
        src = home / "registry" / "src"
        if home.is_symlink() or not src.is_dir():
            continue
        held = _cargo_lock(home, wait, mutate=True)
        if held is None:
            busy.append(home.name)
            continue
        try:
            gone = [
                f"{index.name}/{entry.name}"
                for index in sorted(src.iterdir())
                if index.is_dir() and not index.is_symlink()
                for entry in sorted(index.iterdir())
                if _src_wanted(entry.name, crates)
                and remove_registry_src(home, index.name, entry.name)
            ]
        finally:
            for descriptor in held:
                os.close(descriptor)
        if gone:
            removed.append({"cargo_home": home.name, "removed": gone})
    return removed, busy


# ------------------------------------------- quarantined lineages (0.71.0)
#: 0.71.0: where a lineage whose files the filesystem cannot read goes, under
#: the cache's root. Never read nor removed by Piceli: a person removes it.
QUARANTINE = "quarantine"
#: 0.71.0: errors that say the filesystem under a lineage is damaged, not
#: the run: EUCLEAN ("Structure needs cleaning", 117 on Linux; macOS lacks
#: the name), EIO, EBADMSG (a checksum error), EROFS, and ENOTEMPTY (a
#: folder that cannot be listed whole, so not removed).
LINEAGE_FAULTS = frozenset(
    {
        getattr(errno, "EUCLEAN", 117),
        errno.EIO,
        errno.EBADMSG,
        errno.EROFS,
        errno.ENOTEMPTY,
    }
)


def lineage_fault(error: OSError, lineage: Path) -> str | None:
    """0.71.0: ``"<errno name>: <path>"`` when ``error`` is a filesystem
    fault on a path inside ``lineage`` (:data:`LINEAGE_FAULTS`); ``None``
    for any other error (a missing file, a full disk, a path outside)."""
    if error.errno not in LINEAGE_FAULTS:
        return None
    inside = str(lineage).rstrip("/") + "/"
    for name in (error.filename, error.filename2):
        if name is None:
            continue
        path = os.fsdecode(name)
        if path.startswith(inside) or path == str(lineage):
            code = errno.errorcode.get(error.errno or 0, str(error.errno))
            if error.errno == getattr(errno, "EUCLEAN", 117):
                code = "EUCLEAN"
            return f"{code}: {path}"[:400]
    return None


def quarantine_lineage(
    cache: Path, lineage: Path, fault: str, run: Any = None
) -> dict[str, Any]:
    """0.71.0: set a damaged lineage aside, out of ``lineages/``, in one
    rename to ``quarantine/<key>-<n>-<time>``; nothing inside it is read or
    removed. A ``<name>.json`` next to it says why. When even the rename
    fails, its ``meta.json`` gets ``quarantined`` (if it can be written):
    :func:`take_lineage` never takes it again. ``moved_to`` is ``None``
    then; ``marked`` says whether the mark was written."""
    key, index = lineage.parent.name, lineage.name
    now = time.time()
    stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime(now))
    name = f"{key}-{index}-{stamp}"
    record: dict[str, Any] = {
        "kind": "lineage-quarantined",
        "lineage": f"{key}/{index}",
        "error": fault,
        "at": now,
        "run": run,
        "moved_to": None,
        "marked": False,
    }
    # 0.143.0: ``commands`` unknown: the damaged folder is never read.
    note_gone(cache, f"{key}/{index}", "damaged", run)
    shelf = cache / QUARANTINE
    try:
        shelf.mkdir(parents=True, exist_ok=True)
        suffix = 0
        while (shelf / name).exists():
            suffix += 1
            name = f"{key}-{index}-{stamp}-{suffix}"
        os.rename(lineage, shelf / name)
        record["moved_to"] = f"{QUARANTINE}/{name}"
    except OSError:
        try:
            _write_meta(lineage, {**_read_meta(lineage), "quarantined": fault})
            record["marked"] = True
        except OSError:
            pass
        return record
    try:
        note = shelf / f"{name}.json"
        partial = shelf / f".{name}.json.partial"
        partial.write_text(json.dumps(record, sort_keys=True))
        os.replace(partial, note)
    except OSError:
        pass  # the listing still shows the folder, without its reason
    return record


def quarantined(cache: Path) -> list[dict[str, Any]]:
    """0.71.0: the quarantined lineages, as a budget report lists them
    (``quarantined`` true, ``bytes`` ``None``: never measured, so the
    damaged folder is never read). They stay until a person removes them."""
    shelf = cache / QUARANTINE
    found: list[dict[str, Any]] = []
    try:
        entries = sorted(shelf.iterdir()) if shelf.is_dir() else []
    except OSError:
        return found
    for path in entries:
        if path.name.endswith(".json") or path.name.startswith("."):
            continue
        try:
            note = json.loads((shelf / f"{path.name}.json").read_text())
        except (OSError, ValueError):
            note = {}
        note = note if isinstance(note, dict) else {}
        found.append(
            {
                "name": f"{QUARANTINE}/{path.name}",
                "lineage": note.get("lineage"),
                "bytes": None,
                "last_used": note.get("at"),
                "busy": False,
                "run": note.get("run"),
                "quarantined": True,
                "error": note.get("error"),
                "path": f"{QUARANTINE}/{path.name}",
            }
        )
    return found


CLEAR_SCHEMA = "piceli.dev-cache-clear.v1"


def _selected(cache: Path, lineage: str | None) -> list[Path]:
    """Lineage directories matching ``KEY/N``, ``KEY`` or a root source name
    (every key ``NAME-...``); all without ``lineage``."""
    roots = cache / "lineages"
    found = []
    for key in sorted(roots.iterdir()) if roots.is_dir() else ():
        for path in sorted(key.iterdir(), key=lambda item: item.name):
            if not path.name.isdigit():
                continue
            name = f"{key.name}/{path.name}"
            if (
                lineage is None
                or lineage in (name, key.name)
                or key.name.startswith(f"{lineage}-")
            ):
                found.append(path)
    return found


def clear_cache(
    cache: Path,
    lineage: str | None = None,
    crates: list[str] | tuple[str, ...] = (),
    *,
    registry_src: bool = False,
    lock_wait: float = REGISTRY_CLEAR_LOCK_SECONDS,
) -> dict[str, Any]:
    """Empty the cargo target of free lineages (0.19.0), or only ``crates``'
    artifacts; a lineage a run holds is skipped (``busy``).

    0.77.0: ``crates`` also removes those crates' extracted sources from the
    cache's cargo homes (``sources``); ``registry_src`` removes only
    extracted sources (all, or ``crates``'), no lineage's target. A cargo
    home some build still uses is skipped (``sources_busy``)."""
    cleared: list[dict[str, Any]] = []
    busy: list[str] = []
    result: dict[str, Any] = {"schema": CLEAR_SCHEMA, "cleared": cleared, "busy": busy}
    if crates or registry_src:
        result["sources"], result["sources_busy"] = clear_registry_src(
            cache, crates, lock_wait
        )
    if registry_src:
        return result
    for path in _selected(cache, lineage):
        name = f"{path.parent.name}/{path.name}"
        if _read_meta(path).get("quarantined"):
            continue  # 0.71.0: never read; a person removes it
        descriptor = _try_lock(path)
        if descriptor is None:
            busy.append(name)
            continue
        try:
            target = path / "target"
            if crates:
                cleared.append(
                    {"lineage": name, "entries": clear_crates(target, list(crates))}
                )
                continue
            size = du(target)
            shutil.rmtree(target, ignore_errors=True)
            meta = {**_read_meta(path), "runs": 0, "bytes": du(path)}
            meta.pop("commands", None)  # 0.151.2: nothing of them is left
            (path / "meta.json").write_text(json.dumps(meta))
            cleared.append({"lineage": name, "bytes": size})
        finally:
            os.close(descriptor)
    if not crates:
        _forget_sizes(cache, lineage)
    return result


def clear_main(
    spec: dict[str, Any], cache: Path, emit: Callable[[str], None] = print
) -> dict[str, Any]:
    """The cache-clear Job's entry (``PICELI_DEV_ROLE=clear``); with
    ``evict`` (0.38.0) the budget eviction a run does, its report as ``budget``."""
    if spec.get("evict"):
        budget = evict(
            cache,
            int(spec.get("cache_max_bytes") or 1 << 62),
            min_free_ratio=float(spec.get("cache_min_free_ratio") or 0),
            free_share=float(spec.get("cache_free_share") or 0),
        )
        result = {"schema": CLEAR_SCHEMA, "cleared": [], "busy": [], "budget": budget}
        emit(RESULT_MARKER + json.dumps(result, sort_keys=True))
        return result
    result = clear_cache(
        cache,
        spec.get("lineage"),
        [str(c) for c in spec.get("crates") or ()],
        registry_src=bool(spec.get("registry_src")),
    )
    emit(RESULT_MARKER + json.dumps(result, sort_keys=True))
    return result


class FirstError:
    """The first ``error`` line of a build and the lines after it, so a long
    log's cause survives a short tail."""

    _START = re.compile(r"^\s*error(?:\[E\d+\])?:")

    def __init__(self, lines: int = 20) -> None:
        self.limit = lines
        self.lines: list[str] = []

    def feed(self, line: str) -> None:
        if (self.lines and len(self.lines) < self.limit) or (
            not self.lines and self._START.match(line)
        ):
            self.lines.append(line)


class CargoOutput:
    """What cargo's output tells: crates compiled, build/test split, tests."""

    def __init__(self, clock: Callable[[], float]) -> None:
        self.clock = clock
        self.compiled = 0
        self.finished_at: float | None = None
        self.tests: dict[str, Any] = {
            "passed": 0, "failed": 0, "ignored": 0, "suites": 0,
        }  # fmt: skip
        self.failed_names: list[str] = []

    def feed(self, line: str) -> None:
        failed = _FAILED_TEST.match(line)
        if failed and len(self.failed_names) < FAILED_NAMES:
            if failed.group(1) not in self.failed_names:
                self.failed_names.append(failed.group(1))
        if _COMPILING.match(line):
            self.compiled += 1
        elif self.finished_at is None and _FINISHED.match(line):
            self.finished_at = self.clock()
        found = _TESTS.search(line)
        if found:
            self.tests["passed"] += int(found.group(1))
            self.tests["failed"] += int(found.group(2))
            self.tests["ignored"] += int(found.group(3))
            self.tests["suites"] += 1


def _locked_crates(cwd: Path, top: Path) -> int | None:
    for directory in (cwd, *cwd.parents):
        lock = directory / "Cargo.lock"
        if lock.is_file():
            return lock.read_text(errors="replace").count("[[package]]")
        if directory == top:
            break
    return None


# ------------------------------------------------------------ memory (0.138.0)
#: Where a run in a pod or container reads its own memory limit (cgroup v2).
CGROUP = Path("/sys/fs/cgroup")
#: What one compiler of a cold build is given: cargo starts one per CPU, and a
#: machine with many CPUs then needs more memory than the run has.
COLD_JOB_BYTES = 2 * 2**30
_JOBS = re.compile(r"^\s*(?:build\s*\.\s*)?jobs\s*=\s*(-?\d+)", re.MULTILINE)
_JOBS_ENV = "CARGO_BUILD_JOBS"


def _cgroup(name: str) -> str:
    try:
        return (CGROUP / name).read_text()
    except OSError:
        return ""


def memory_limit() -> int | None:
    """The run's own memory limit in bytes; ``None`` when it has none."""
    value = _cgroup("memory.max").strip()
    return int(value) if value.isdigit() else None


def memory_kills() -> int:
    """How many of the run's processes the kernel killed for memory so far."""
    for line in _cgroup("memory.events").splitlines():
        name, _, count = line.partition(" ")
        if name == "oom_kill" and count.strip().isdigit():
            return int(count)
    return 0


def cpus() -> int:
    """The CPUs cargo would start a compiler for."""
    try:
        count = len(os.sched_getaffinity(0))  # type: ignore[attr-defined,unused-ignore]
    except AttributeError:
        count = os.cpu_count() or 1
    quota, _, period = _cgroup("cpu.max").strip().partition(" ")
    if quota.isdigit() and period.isdigit() and int(period):
        count = min(count, max(1, int(quota) // int(period)))
    return count


def cold_jobs(env: Mapping[str, str], cwd: Path, home: Path | None) -> int | None:
    """How many compilers a cold build may run at once so that they fit in the
    run's memory; ``None`` when what cargo would start fits anyway. The number
    in ``env`` or in the project's cargo config is the most, never raised."""
    limit = memory_limit()
    if limit is None:
        return None
    wanted = env.get(_JOBS_ENV) or ""
    for path in [] if wanted else rust_paths.config_files([cwd], home):
        with contextlib.suppress(OSError):
            found = _JOBS.search(path.read_text(errors="replace"))
            if found:
                wanted = found.group(1)
                break
    # Cargo reads a negative number as "all CPUs but that many".
    most = int(wanted) if wanted.isdigit() and int(wanted) else cpus()
    jobs = max(1, limit // COLD_JOB_BYTES)
    return jobs if jobs < most else None


def out_of_memory(limit: int | None, jobs: str | None = None) -> dict[str, Any]:
    """The result of a run the kernel ended at its memory ``limit``, with what
    to do; ``jobs`` is its ``CARGO_BUILD_JOBS``, if set. The kernel ends it
    when it cannot get more, so its peak is the limit."""
    fewer = None
    if limit:
        fewer = max(1, limit // (3 * 2**30))
    if jobs is not None and jobs.isdigit():
        fewer = min(int(jobs) // 2, fewer or int(jobs))
    size = "its memory limit" + (f" of {limit / 2**30:.1f} GiB" if limit else "")
    more = "give the profile more memory"
    return {
        "reason": "dev-run-out-of-memory",
        "cause": "out-of-memory",
        "message": f"the run reached {size} and the kernel ended it; "
        + (f"run again with --env {_JOBS_ENV}={fewer}, or {more}" if fewer else more),
        # 0.143.0: ``source``: not measured (the wrapper's own reading wins).
        **(
            {"memory": {"limit_bytes": limit, "peak_bytes": limit, "source": "limit"}}
            if limit
            else {}
        ),
    }


def run_command(
    command: list[str],
    cwd: Path,
    env: dict[str, str],
    timeout: float,
    emit: Callable[[str], None],
    on_line: Callable[[str], None],
    stop: Callable[[], bool] | None = None,
    paused: Callable[[], bool] | None = None,
) -> tuple[int | None, bool]:
    """Run ``command``; ``(exit code, timed out)``. Its whole group is killed
    at the deadline, or (0.38.1) once ``stop()`` says so. 0.53.0: while
    ``paused()`` says so the group is stopped (``SIGSTOP``, then
    ``SIGCONT``), and the paused time extends the deadline, by at most
    ``timeout`` in all (a run's Job allows twice its timeout)."""
    process = subprocess.Popen(
        command,
        cwd=cwd,
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        start_new_session=True,
    )
    lines: queue.Queue[str | None] = queue.Queue()

    def read() -> None:
        assert process.stdout is not None
        for raw in iter(process.stdout.readline, b""):
            lines.put(raw.decode("utf-8", "replace").rstrip("\r\n"))
        lines.put(None)

    reader = threading.Thread(target=read, daemon=True)
    reader.start()
    deadline = time.monotonic() + timeout
    timed_out = False
    stopped_at: float | None = None  # 0.53.0: while the group is paused
    granted = 0.0  # paused time given back so far (at most ``timeout``)

    def signal_group(sig: int) -> None:
        try:
            os.killpg(process.pid, sig)
        except ProcessLookupError:
            pass

    while True:
        try:
            line = lines.get(timeout=0.2)
        except queue.Empty:
            line = ""
        if line is None:
            break
        if line or line == "":
            if line:
                emit(line)
                on_line(line)
        halt = stop is not None and stop()
        if paused is not None and not halt and process.poll() is None:
            want, now = paused(), time.monotonic()
            if want and stopped_at is None:
                signal_group(signal.SIGSTOP)
                stopped_at = now
            elif not want and stopped_at is not None:
                signal_group(signal.SIGCONT)
                extra = min(now - stopped_at, timeout - granted)
                deadline, granted = deadline + extra, granted + extra
                stopped_at = None
        late = time.monotonic() >= deadline + (
            0.0 if stopped_at is None else timeout - granted
        )
        if (late or halt) and process.poll() is None:
            timed_out = late
            if stopped_at is not None:  # a stopped process gets no SIGTERM
                signal_group(signal.SIGCONT)
                stopped_at = None
            for sig in (signal.SIGTERM, signal.SIGKILL):
                try:
                    os.killpg(process.pid, sig)
                except ProcessLookupError:
                    break
                try:
                    process.wait(5)
                    break
                except subprocess.TimeoutExpired:
                    continue
    code = process.wait()
    reader.join(5)
    return code, timed_out


# ------------------------------------------------------------------ artifacts


def left_out_message(left_out: list[dict[str, Any]], limit: int) -> str:
    """0.129.0: which artifacts did not fit, and the option that makes room."""
    mib = 1 << 20
    shown = [f"{i['name']} ({i['bytes'] / mib:.1f} MiB)" for i in left_out[:20]]
    if len(left_out) > len(shown):
        shown.append(f"{len(left_out) - len(shown)} more")
    return (
        f"{len(left_out)} artifact(s) not copied, over the {limit / mib:.0f} MiB "
        f"limit for all of them together: {', '.join(shown)}; raise it with "
        "--artifact-max SIZE"
    )


def _matching(pattern: str, cwd: Path, target: Path) -> dict[str, Path]:
    """The files ``pattern`` names, by the name they get in the archive."""
    if pattern.startswith("/") or ".." in Path(pattern).parts:
        return {}
    if pattern == "target" or pattern.startswith("target/"):
        base, rest, prefix = target, pattern[len("target/") :], "target/"
    else:
        base, rest, prefix = cwd, pattern, ""
    try:
        paths = sorted(base.glob(rest))
    except (ValueError, NotImplementedError):  # "target", "": no pattern of files
        return {}
    return {
        prefix + str(path.relative_to(base)): path
        for path in paths
        if path.is_file() and not path.is_symlink()
    }


def unmatched(patterns: list[str], cwd: Path, target: Path) -> list[str]:
    """0.143.0: the ``--artifact`` patterns that name no file."""
    return [item for item in patterns if not _matching(item, cwd, target)]


def unmatched_message(patterns: list[str]) -> str:
    """0.143.0: said once, naming the patterns; never a failure."""
    shown = [f"'{item[:200]}'" for item in patterns[:20]]
    if len(patterns) > len(shown):
        shown.append(f"{len(patterns) - len(shown)} more")
    return (
        f"--artifact matched no file: {', '.join(shown)} (a pattern counts from "
        "the command's directory; target/... is cargo's target directory)"
    )


def collect(
    patterns: list[str], cwd: Path, target: Path, out: Path, limit: int
) -> tuple[list[str], list[dict[str, Any]]]:
    """Pack the files matching ``patterns`` (``target/...`` is the target dir):
    their names, and (0.129.0) ``{"name", "bytes"}`` of each file left out
    because it did not fit in ``limit`` bytes with those before it."""
    found: dict[str, Path] = {}
    for pattern in patterns:
        found.update(_matching(pattern, cwd, target))
    if not found:
        return [], []
    out.mkdir(parents=True, exist_ok=True)
    total = 0
    names: list[str] = []
    left_out: list[dict[str, Any]] = []
    with tarfile.open(out / "artifacts.tar.gz", "w:gz") as tar:
        for name, path in sorted(found.items()):
            size = path.stat().st_size
            if total + size > limit:
                left_out.append({"name": name, "bytes": size})
                continue
            total += size
            tar.add(path, arcname=name)
            names.append(name)
    return names, left_out


def _final_key(entry: Mapping[str, Any], version: str | None) -> str:
    """The key an output is stored at: with ``key_toolchain`` it is finished
    here, from ``version`` (the digest of the profile's toolchain probe)."""
    if (
        entry.get("key_toolchain")
        and version is not None
        and entry.get("reads_digest")
        and entry.get("command") is not None
    ):
        return outputs.key(
            str(entry.get("name")),
            str(entry["reads_digest"]),
            entry["command"],
            str(entry.get("profile")),
            entry.get("env") or None,
            version,
        )
    return str(entry.get("key") or "")


def announce(
    entries: list[dict[str, Any]],
    cache: Path,
    run: Any,
    emit: Callable[[str], None],
    version: str | None = None,
) -> list[outputs.Making]:
    """0.124.0: claim the outputs a run will publish, so an image build that
    needs one waits for this run instead of making it too. A claim that
    cannot be made is said and never fails the run."""
    claims: list[outputs.Making] = []
    for entry in entries:
        if entry.get("refused") is not None:
            continue
        name = str(entry.get("name"))
        try:
            claims.append(
                outputs.announce(
                    cache / outputs.OUTPUTS, name, _final_key(entry, version), run
                )
            )
        except (OSError, ValueError) as error:
            emit(
                f"[piceli-dev] image builds will not wait for {name} "
                f"({type(error).__name__})"
            )
    return claims


def publish(
    entries: list[dict[str, Any]],
    passed: bool,
    lineage: Path | None,
    cache: Path,
    run: Any,
    emit: Callable[[str], None],
    version: str | None = None,
) -> list[dict[str, Any]]:
    """0.103.0: store what a run publishes (its spec's ``publish``) under
    ``cache/outputs`` (:func:`piceli.dev.outputs.store`) when it passed. A
    path is relative to the run's tree (``<root>/...``) or, ``target/...``,
    to its target directory. One log line each; the result's ``published``.

    0.105.0: an entry that asks for the toolchain in its key
    (``key_toolchain``) gets its final key here, from ``version`` (the digest
    of the profile's toolchain probe); when the probe gave none, the key stays
    the one without it and the log says so."""
    done: list[dict[str, Any]] = []
    for entry in entries:
        name, key = str(entry.get("name")), _final_key(entry, version)
        if entry.get("key_toolchain") and version is None:
            emit(
                f"[piceli-dev] toolchain version not read ({name}); the key is "
                "made without it: put the version in the command"
            )
        path = str(entry.get("path") or "")
        why = entry.get("refused")
        if why is None and not passed:
            why = "the run did not pass"
        if why is None and (
            lineage is None or path.startswith("/") or ".." in path.split("/")
        ):
            why = "no path in the run's tree"
        stored: dict[str, Any] = {}
        if why is None and lineage is not None:
            shown = path
            if path == "target" or path.startswith("target/"):
                source = lineage / "target" / path[len("target/") :]
            else:
                source = lineage / "tree" / path
                shown = path.partition("/")[2] or path  # without the root's name
            if source.is_symlink() or not (source.is_file() or source.is_dir()):
                why = f"{shown} does not exist after the run"
            else:
                meta = {
                    field: entry.get(field)
                    for field in ("reads_digest", "command", "profile", "path")
                }
                if entry.get("env"):  # 0.105.0
                    meta["env"] = entry["env"]
                if entry.get("reads"):
                    meta["reads"] = entry["reads"]
                meta["run"] = run
                try:
                    stored = outputs.store(
                        cache / outputs.OUTPUTS, name, key, source, meta
                    )
                except (OSError, ValueError) as error:
                    why = f"storing it failed ({type(error).__name__})"
        if why is None:
            emit(f"[piceli-dev] published {name} (key {key[:16]})")
            done.append(
                {
                    "name": name,
                    "key": key,
                    "state": "published",
                    "bytes": stored["bytes"],
                }
            )
        else:
            emit(f"[piceli-dev] published nothing ({name}): {why}")
            done.append({"name": name, "key": key, "state": "skipped", "reason": why})
    return done


# ------------------------------------------------------------------ main


def _probe(spec: dict[str, Any], env: dict[str, str] | None = None) -> bytes | None:
    """The output of the profile's toolchain probe (``rustc --version``);
    ``None`` when it has none or cannot run."""
    probe = spec.get("toolchain_probe")
    if not probe or shutil.which(probe[0]) is None:
        return None
    try:
        return subprocess.run(
            probe, capture_output=True, timeout=120, check=False, env=env
        ).stdout
    except (OSError, subprocess.SubprocessError):
        return None


# ------------------------------------------------- the source's toolchain (0.20)
# 0.22: parsing and installing live in piceli.dev.toolchains (shared with host
# builds); the wrapper ships it next to this file (jobs.wrapper_source).


def _toolchain_error(error: Any) -> RunError:
    if error.kind == "checksum":
        return RunError("dev-toolchain-checksum", str(error))
    if error.kind == "failed":
        return RunError("dev-toolchain-failed", str(error))
    return RunError("dev-toolchain-invalid", str(error))


def rust_toolchain(tree: Path, cwd: str | None) -> dict[str, Any] | None:
    """The Rust toolchain the source pins, as rustup reads it: the nearest
    ``rust-toolchain.toml`` (or legacy ``rust-toolchain``) from the run's
    directory up to the tree's root; ``None`` when there is none.

    :raises RunError: ``dev-toolchain-invalid`` (an unreadable pin).
    """
    root = tree.resolve()
    here = (root / str(cwd or ".")).resolve()
    while True:
        for name in ("rust-toolchain.toml", "rust-toolchain"):
            path = here / name
            if path.is_file():
                return _parse_toolchain(path, root)
        if here == root or root not in here.parents:
            return None
        here = here.parent


def _parse_toolchain(path: Path, root: Path) -> dict[str, Any]:
    try:
        return toolchains.parse_rust(
            path.read_text(errors="replace"), path.name, str(path.relative_to(root))
        )
    except toolchains.ToolchainError as error:
        raise _toolchain_error(error) from None


def provision_rust(
    cache: Path,
    pin: dict[str, Any],
    emit: Callable[[str], None],
    clock: Callable[[], float] = time.monotonic,
) -> tuple[dict[str, str], dict[str, Any]]:
    """Install the pinned toolchain once into the cache (``rustup``, under a
    lock, keyed by channel, targets and components) and return the
    environment that selects it, and what was done."""
    began = clock()
    try:
        installed, env = toolchains.provision_rust(
            cache, pin, lambda line: emit(f"[piceli-dev] {line}")
        )
    except toolchains.ToolchainError as error:
        raise _toolchain_error(error) from None
    report = {**pin, "installed": installed, "seconds": 0.0}
    if installed:
        report["seconds"] = round(clock() - began, 3)
    return env, report


def provision_tools(
    cache: Path,
    declared: dict[str, str],
    tree: Path,
    env: dict[str, str],
    emit: Callable[[str], None],
) -> tuple[list[str], dict[str, Any]]:
    """0.22: the profile's node, binaryen and wasm-bindgen pins (paths
    relative to the tree's root, or versions), installed once into the
    cache; returns the ``bin`` directories for ``PATH`` and the report."""
    root = tree.resolve()

    def read(path: str) -> bytes:
        where = (root / path).resolve()
        if root not in where.parents or not where.is_file():
            raise toolchains.ToolchainError("invalid", f"{path}: no such pin file")
        return where.read_bytes()

    try:
        wanted = toolchains.check_declared(declared, "toolchains")
        wanted.pop("rust", None)  # the source's own rust-toolchain.toml
        pins = toolchains.resolve(wanted, read)
        _, paths, report = toolchains.provision(
            cache, pins, lambda line: emit(f"[piceli-dev] {line}"), env=env
        )
    except toolchains.ToolchainError as error:
        raise _toolchain_error(error) from None
    return paths, report


class Timeline:
    """Contiguous phases with wall-clock times (0.20): every second of a run
    belongs to one phase, so a trace has no unattributed gap."""

    def __init__(self, clock: Callable[[], float] = time.time) -> None:
        self.clock = clock
        self.items: list[dict[str, Any]] = []
        self.current: dict[str, Any] | None = None

    def phase(self, name: str, at: float | None = None) -> None:
        now = self.clock() if at is None else at
        if self.current is not None:
            self.current["end"] = round(now, 3)
            self.items.append(self.current)
        self.current = {"phase": name, "start": round(now, 3)}

    def close(self) -> list[dict[str, Any]]:
        if self.current is not None:
            self.current["end"] = round(self.clock(), 3)
            self.items.append(self.current)
            self.current = None
        return list(self.items)


def main(
    spec: dict[str, Any],
    work: Path,
    cache: Path,
    *,
    emit: Callable[[str], None] = lambda line: print(line, flush=True),
    clock: Callable[[], float] = time.monotonic,
) -> dict[str, Any]:
    """Run one development build; returns (and prints) its result."""
    began = clock()
    timeline = Timeline()
    timeline.phase("upload")
    # 0.143.0: what the machine did to the run; the container is the run's own.
    # 0.145.0: and the cores it used.
    machine = measure.MachineWatch(CGROUP).start()
    durations: dict[str, float] = {}
    result: dict[str, Any] = {
        "schema": SCHEMA,
        "run": spec.get("run"),
        "state": "error",
        "exit_code": None,
        "reason": None,
        "durations": durations,
        "tests": None,
        "cache": {},
        "log_tail": [],
        "artifacts": [],
    }
    tail: collections.deque[str] = collections.deque(
        maxlen=int(spec.get("log_tail_lines") or 80)
    )
    lineage: Lineage | None = None
    first: FirstError | None = None
    limit: int | None = None
    watch: CacheWatch | None = None
    min_free = float(spec.get("cache_min_free_ratio") or 0)
    slack = int(spec.get("cache_growth_slack_bytes") or GROWTH_SLACK_BYTES)
    refused = False  # 0.131.0: no room; the lineage goes back untouched
    kills = 0  # 0.138.0: processes killed for memory before the command
    build_jobs: str | None = None
    started_as = "new"
    tree = work / "tree"
    collected = False
    passed = False
    version: str | None = None  # 0.105.0: the toolchain's identity in a key
    # 0.124.0: claimed as early as the key is known: at once, or after the
    # toolchain probe when its version is in the key.
    publishes = list(spec.get("publish") or ())
    claims = announce(
        [entry for entry in publishes if not entry.get("key_toolchain")],
        cache,
        spec.get("run"),
        emit,
    )
    for scratch in ("home", "tmp"):
        (work / scratch).mkdir(parents=True, exist_ok=True)
    try:
        archive = wait_upload(work, spec, clock)
        timeline.phase("extract")
        step = clock()
        inbox = work / "in"
        extract(archive, inbox)
        archive.unlink(missing_ok=True)
        sources: list[DeltaSource] | None = None
        full = False
        if (inbox / "manifest.json").is_file():  # 0.19: a Git delta
            sources = unbundle(inbox, cache, spec)
        else:  # a whole tree (0.18 clients, images without git)
            os.replace(inbox, tree)
        timeline.phase("isolation")
        wait_isolated(spec, clock, emit)
        timeline.phase("toolchain")
        missing = [
            tool for tool in spec.get("tools") or () if shutil.which(tool) is None
        ]
        if missing:
            raise RunError(
                "dev-tool-missing",
                "the profile's image lacks " + ", ".join(missing),
                missing_tools=missing,
            )
        # 0.20: the toolchain the source pins (rust-toolchain.toml), installed
        # once into the cache, not the image's.
        selected: dict[str, str] = {}
        if sources is not None:
            # 0.20: read from the mirror; the tree is built after the lineage
            # is known (in place when it can be).
            pin = delta_pin(sources, spec.get("cwd"), work / "pin")
            if pin is ...:  # this run changes a pin file: build the tree now
                result["applied"] = materialize(sources, tree)
                full = True
                pin = rust_toolchain(tree, spec.get("cwd"))
        else:
            pin = rust_toolchain(tree, spec.get("cwd"))
        if pin is not None:
            if spec.get("provision_toolchains", True) and shutil.which("rustup"):
                selected, done_report = provision_rust(cache, pin, emit, clock)
                result["toolchain"] = {"rust": done_report}
            else:  # a native host: its own rustup reads the file itself
                result["toolchain"] = {"rust": {**pin, "installed": False}}
        probed = _probe(spec, {**os.environ, **selected} if selected else None)
        toolchain = (
            "none" if probed is None else hashlib.sha256(probed).hexdigest()[:10]
        )
        if probed is not None and probed.strip():
            version = outputs.toolchain_digest(probed)  # 0.105.0: for the keys
        claims += announce(
            [entry for entry in publishes if entry.get("key_toolchain")],
            cache,
            spec.get("run"),
            emit,
            version,
        )
        timeline.phase("lineage")
        limit = int(spec.get("cache_max_bytes") or 1 << 62)
        share = float(spec.get("cache_free_share") or 0)
        base = str(spec["lineage_key"])
        if toolchain != "none":
            spec = {**spec, "lineage_key": f"{spec['lineage_key']}-{toolchain}"}
        near = sources[0] if sources else None
        budget = evict(
            cache,
            limit,
            min_free_ratio=min_free,
            free_share=share,
            # 0.131.0: never this run's own lineage for the disk's sake.
            spare=preferred(cache, spec, near),
            run=spec.get("run"),
        )
        if share > 0:
            # 0.90.0: the run's budget, fixed for the run: the smaller of the
            # configured one and the cache plus a share of its disk's free space.
            limit = int(budget["max_bytes"])
            emit(budget_line(budget))
        if budget["evicted"]:
            emit(
                f"[piceli-dev] cache budget: evicted {len(budget['evicted'])} "
                f"lineage(s), {budget['freed_bytes'] / 2**30:.1f} GiB "
                f"({budget.get('evicted_for')})"
            )
        if budget["over_budget"] or budget["fs_low"]:
            emit(
                f"[piceli-dev] cache over budget: {budget['used_bytes'] / 2**30:.1f} "
                f"GiB of {limit / 2**30:.1f} GiB"
                + (", its disk is nearly full" if budget["fs_low"] else "")
                + "; piceli dev cache clear"
            )
        # 0.71.0: a lineage whose files the filesystem cannot read (EUCLEAN,
        # EIO: a damaged folder on the node's disk) is set aside and the run
        # continues once on a new lineage.
        set_aside: dict[str, Any] | None = None
        no_copy: dict[str, Any] | None = None
        while True:
            lineage = take_lineage(
                cache,
                spec,
                clock,
                near,
                room=max(0, limit - int(budget["used_bytes"])),
                no_copy=no_copy,
            )
            cold = cold_cause(cache, lineage, spec, base)  # 0.143.0
            # 0.38.1: the lineage's cap is the budget less what the rest of the
            # cache held (other lineages, toolchains, cargo's home, mirrors).
            taken = _read_meta(lineage.path)
            taken_bytes = int(taken.get("bytes") or 0)
            cap = max(0, limit - (int(budget["used_bytes"]) - taken_bytes))
            result["cache"] = {
                "lineage": f"{lineage.path.parent.name}/{lineage.path.name}",
                "used_bytes": budget["used_bytes"],
                "max_bytes": limit,
            }
            # 0.131.0: room for the build first, or no build.
            admission = Admission(
                cache,
                lineage,
                spec,
                limit=limit,
                cap=cap,
                other_bytes=int(budget["other_bytes"]),
                min_free_ratio=min_free,
                slack=slack,
                emit=emit,
            )
            try:
                admission.decide()
            except RunError as error:
                refused = True
                emit(f"[piceli-dev] {error}")
                raise
            for made in admission.evictions:
                budget = {
                    **made,
                    "evicted": [*budget["evicted"], *made["evicted"]],
                    "freed_bytes": budget["freed_bytes"] + made["freed_bytes"],
                }
                cap = max(0, limit - (int(budget["used_bytes"]) - taken_bytes))
            seeded = None
            copied = lineage.seed_from is None  # nothing to copy
            if admission.seed_from is not None:
                # 0.53.0: a new lineage starts from a copy of its nearest sibling.
                try:
                    seeded = seed_lineage(lineage.path, admission.seed_from, cap)
                    copied = seeded is not None
                except OSError as error:
                    copied = True  # it says why, and starts cold
                    emit(
                        f"[piceli-dev] seeding the lineage failed, it starts cold: {error}"
                    )
                if seeded is not None:
                    taken_bytes = int(seeded["bytes"])
            if not copied:
                # 0.151.2: no room for the copy after all (the disk's floor, or
                # its source grew): an empty lineage is not the next best.
                source = lineage.seed_from
                assert source is not None
                if (source / "target").is_dir():
                    size = int(_read_meta(source).get("bytes") or 0) or du(source)
                    no_copy = (
                        no_room(source, size, cap, "budget")
                        if size > cap
                        else no_room(source, size, admission.spare(), "disk")
                    )
                lineage.give_back()
                lineage = None
                continue
            result["cache"] = {
                "lineage": f"{lineage.path.parent.name}/{lineage.path.name}",
                "lineage_dir": str(lineage.path),
                "warm": "seeded"
                if seeded
                else (
                    lineage.warm
                    if lineage.command_warm is None
                    else lineage.warm and lineage.command_warm
                ),
                **(
                    {"tree_warm": lineage.warm, "command_key": command_key(spec)}
                    if lineage.command_warm is not None
                    else {}
                ),
                **(
                    {"warm_wait_seconds": lineage.waited} if lineage.waited >= 1 else {}
                ),
                **({"seed": seeded} if seeded else {}),
                **({"no_copy": lineage.no_copy} if lineage.no_copy else {}),
                **({"cold": cold} if cold else {}),
                **({"admission": admission.report} if admission.report else {}),
                "evicted": budget["evicted"],
                "used_bytes": budget["used_bytes"],
                "max_bytes": limit,
                "cap_bytes": cap,
                "lineage_bytes": taken_bytes,
                # 0.35.0: the whole cache counts; what eviction freed and
                # whether the cache or its disk is still over its limit.
                **{
                    key: budget[key]
                    for key in (
                        "other_bytes",
                        "freed_bytes",
                        "over_budget",
                        "fs_free_bytes",
                        "fs_total_bytes",
                        "fs_low",
                    )
                },
            }
            emit(
                f"[piceli-dev] lineage {result['cache']['lineage']} "
                + (
                    f"(seeded from {seeded['from']}: {seeded['bytes'] / 2**30:.1f} GiB "
                    f"in {seeded['seconds']:.1f} s by {seeded['method']}, "
                    f"{seeded['dropped_units']} unit(s) to rebuild)"
                    if seeded
                    else f"({_warmth(lineage)}{_seeded(lineage.path)})"
                )
            )
            started_as = "seeded" if seeded else _kind(lineage)
            timeline.phase("sync")
            try:
                lineage_tree = lineage.path / "tree"
                if sources is not None:
                    meta = _read_meta(lineage.path)
                    previous = meta.pop("materialized", None)
                    if previous is not None:
                        # 0.50.0: a run killed mid-sync leaves no record, so the next
                        # run syncs fully instead of trusting a stale overlay list.
                        _write_meta(lineage.path, meta)
                    counts = (
                        refresh_in_place(
                            sources, lineage_tree, previous, work / "stage"
                        )
                        if not full and lineage_tree.is_dir()
                        else None
                    )
                    if counts is not None:
                        result["sync"] = {**counts, "mode": "in-place"}
                        refreshed = int((previous or {}).get("refreshed") or 0) + 1
                        result["applied"] = {
                            item.name: {
                                "mode": "delta",
                                "bundle": (item.incoming / "bundle").is_file(),
                                "diff": (item.incoming / "diff").is_file(),
                            }
                            for item in sources
                        }
                    else:
                        if not full:
                            result["applied"] = materialize(sources, tree)
                            full = True  # 0.71.0: a retry on a new lineage reuses it
                        result["sync"] = sync_tree(tree, lineage_tree)
                        refreshed = 0
                    if result["sync"].get("restored"):
                        emit(
                            f"[piceli-dev] restored {result['sync']['restored']} "
                            "tracked file(s) an earlier run's command changed: "
                            + ", ".join(result["sync"]["restored_sample"][:3])
                        )
                    # 0.72.0: never run on a tree that lacks a tracked file.
                    gone = tracked_missing(sources, lineage_tree)
                    if gone:
                        raise RunError(
                            "dev-tree-mismatch",
                            "the lineage's tree does not match the uploaded "
                            f"commit: {len(gone)} tracked file(s) missing, "
                            + ", ".join(gone[:5]),
                            missing=gone[:20],
                        )
                    _write_meta(
                        lineage.path,
                        {
                            **_read_meta(lineage.path),
                            "materialized": materialized(sources, refreshed),
                        },
                    )
                else:
                    result["sync"] = sync_tree(tree, lineage_tree)
                    meta = _read_meta(lineage.path)
                    if meta.pop("materialized", None) is not None:
                        _write_meta(lineage.path, meta)
                (lineage.path / "target").mkdir(exist_ok=True)
                break
            except OSError as error:
                fault = lineage_fault(error, lineage.path)
                if fault is None:
                    raise
                earlier, set_aside = (
                    set_aside,
                    quarantine_lineage(cache, lineage.path, fault, spec.get("run")),
                )
                if set_aside["moved_to"] is None and not set_aside["marked"]:
                    raise RunError(
                        "dev-lineage-damaged",
                        f"the lineage's files cannot be read ({fault}) and it "
                        "cannot be set aside: remove it by hand",
                        quarantined=set_aside,
                    ) from error
                os.close(lineage.descriptor)
                lineage = None
                shutil.rmtree(work / "stage", ignore_errors=True)
                if earlier is not None:
                    raise RunError(
                        "dev-lineage-damaged",
                        f"a new lineage's files cannot be read either ({fault}; "
                        f"before: {earlier['error']}): both are set aside, the "
                        "cache's disk needs checking",
                        quarantined=[earlier, set_aside],
                    ) from error
                emit(
                    f"[piceli-dev] lineage {set_aside['lineage']} is damaged "
                    f"({fault}): set aside in "
                    f"{set_aside['moved_to'] or 'place, marked quarantined'}; "
                    "remove it by hand; continuing on a new lineage"
                )
        if set_aside is not None:
            result["cache"]["repaired"] = {
                **{k: v for k, v in set_aside.items() if k != "at"},
                "crates": [],
                "entries": 0,
                "first_error": [set_aside["error"]],
            }
            result["cache"]["quarantined"] = dict(set_aside)
        assert lineage is not None  # the loop breaks with one, or raises
        shutil.rmtree(tree, ignore_errors=True)
        shutil.rmtree(work / "stage", ignore_errors=True)
        shutil.rmtree(inbox, ignore_errors=True)
        durations["sync"] = round(clock() - step, 3)
        cwd = (lineage.path / "tree" / str(spec.get("cwd") or ".")).resolve()
        if lineage.path.resolve() not in cwd.parents and cwd != lineage.path.resolve():
            raise RunError(
                "dev-run-invalid",
                f"the working directory leaves the tree: {str(spec.get('cwd'))[:300]}",
            )
        target = lineage.path / "target"
        target.mkdir(exist_ok=True)
        env = {
            **os.environ,
            **{str(k): str(v) for k, v in (spec.get("env") or {}).items()},
        }
        env.update(selected)
        env["CARGO_TARGET_DIR"] = str(target)
        if not spec.get("own_cargo_home"):
            # A native host keeps the user's own ~/.cargo (its crates, and
            # --offline works); everywhere else the cache's, per toolchain.
            env["CARGO_HOME"] = str(cache / "cargo-home" / toolchain)
        # 0.128.0: the same bytes as an image build of this tree.
        rust_paths.refresh(
            target,
            fixed=rust_paths.select(env, cache, [cwd]),
            say=lambda text: emit(f"[piceli-dev] {text}"),
        )
        meta = _read_meta(lineage.path)
        if meta.get("seeded_from") and not meta.get("own_crates_aged"):
            # 0.131.0: once, also in a lineage an older Piceli seeded.
            aged = age_crates(target, own_crates(lineage.path / "tree"))
            _write_meta(lineage.path, {**meta, "own_crates_aged": True})
            result["cache"]["own_crates_aged"] = len(aged)
            if aged:
                emit(
                    f"[piceli-dev] seeded from {meta['seeded_from']}: the tree's own "
                    f"{len(aged)} crate(s) compile once more, so that no program "
                    "keeps a path of that lineage; downloaded crates stay built"
                )
        cargo_home = rust_paths.cargo_home(env)
        # 0.138.0: a cold build compiles every crate, as many at once as there
        # are CPUs; --env CARGO_BUILD_JOBS=N is taken as it is.
        # A lineage that ran another command keeps most crates: not cold.
        cold = not seeded and not _read_meta(lineage.path).get("commands")
        jobs = (
            cold_jobs(env, cwd, cargo_home)
            if cold and not spec.get("build_jobs_set")
            else None
        )
        if jobs is not None:
            env[_JOBS_ENV] = str(jobs)
            result["cargo_build_jobs"] = jobs
            emit(
                f"[piceli-dev] cold build with {(memory_limit() or 0) / 2**30:.1f} "
                f"GiB of memory: {_JOBS_ENV}={jobs} for this run "
                f"(--env {_JOBS_ENV}=N chooses another)"
            )
        build_jobs = env.get(_JOBS_ENV)
        kills = memory_kills()
        env["PICELI_DEV_RUN"] = str(spec.get("run"))
        declared = dict(spec.get("toolchains") or {})
        if declared and spec.get("provision_toolchains", True):
            # 0.22: the profile's node, binaryen and wasm-bindgen pins.
            timeline.phase("toolchain")
            paths, tools = provision_tools(
                cache, declared, lineage.path / "tree", env, emit
            )
            env["PATH"] = os.pathsep.join([*paths, env.get("PATH") or os.defpath])
            result["toolchain"] = {**(result.get("toolchain") or {}), **tools}
        if spec.get("prefetch") == "cargo" and (cwd / "Cargo.lock").is_file():
            timeline.phase("fetch")
            step = clock()
            # 0.20: this lineage already fetched this exact Cargo.lock into
            # this CARGO_HOME: nothing to fetch, skip cargo's 2 s check.
            lock = hashlib.sha256((cwd / "Cargo.lock").read_bytes()).hexdigest()
            home = env.get("CARGO_HOME") or str(Path.home() / ".cargo")
            key = f"{lock}:{home}:{cwd.relative_to(lineage.path)}"
            meta = _read_meta(lineage.path)
            if meta.get("fetched") == key and Path(home).is_dir():
                result["prefetch"] = "cached"
            else:
                emit("[piceli-dev] cargo fetch --locked")
                code, _ = run_command(
                    ["cargo", "fetch", "--locked"], cwd, env, 600, emit, tail.append
                )
                result["prefetch"] = "ok" if code == 0 else "failed"
                if code == 0:
                    _write_meta(lineage.path, {**meta, "fetched": key})
            durations["fetch"] = round(clock() - step, 3)
        cargo = CargoOutput(clock)
        errors = first = FirstError(int(spec.get("first_error_lines") or 20))
        building: collections.deque[str] = collections.deque(maxlen=2000)

        health: list[dict[str, str]] = []

        def show(line: str) -> None:
            emit(rust_paths.real_names(line, cargo_home, target))

        def seen(line: str) -> None:
            line = rust_paths.real_names(line, cargo_home, target)
            found = health_signal((line,)) if len(health) < 8 else None
            if found is not None and all(h["kind"] != found["kind"] for h in health):
                health.append(found)
            tail.append(line)
            cargo.feed(line)
            errors.feed(line)
            if cargo.finished_at is None:  # the build, not the tests' output
                building.append(line)

        timeline.phase("command")
        step = clock()
        attempt_step = step
        command = [str(part) for part in spec["command"]]
        emit("[piceli-dev] running " + " ".join(command))
        timeout = float(spec.get("timeout_seconds") or 3600)

        room: dict[str, Any] = {}

        def make_room(lineage_bytes: int) -> int:
            """Evict free lineages; the run's new cap."""
            report = evict(cache, limit, min_free_ratio=min_free, run=spec.get("run"))
            room.update(report, lineage_bytes=lineage_bytes)
            if report["evicted"]:
                emit(
                    f"[piceli-dev] cache budget: evicted {len(report['evicted'])} "
                    f"free lineage(s), {report['freed_bytes'] / 2**30:.1f} GiB, "
                    "to make room for this run"
                )
            return max(0, limit - (int(report["used_bytes"]) - lineage_bytes))

        watch = CacheWatch(
            lineage.path,
            cap,
            taken_bytes,
            make_room=make_room,
            min_free_ratio=min_free,
            every=float(spec.get("cache_watch_seconds") or WATCH_SECONDS),
            measure_every=float(spec.get("cache_measure_seconds") or MEASURE_SECONDS),
            slack=slack,
            # 0.53.0: pause instead of stop while other runs hold lineages.
            lineages=lambda: list(room.get("lineages") or ()),
            taken_at=float(taken.get("taken_at") or time.time()),
            emit=emit,
            pause_limit=float(spec.get("cache_pause_seconds") or PAUSE_LIMIT_SECONDS),
        )

        def paused() -> bool:
            return watch is not None and watch.paused is not None

        code, timed_out = run_command(
            command, cwd, env, timeout, show, seen, watch, paused
        )
        watch.close()

        def build_failed() -> bool:
            assert watch is not None
            return bool(code) and not timed_out and not watch.stopped

        # 0.77.0: a crate cargo extracted into the cache's cargo home is
        # damaged (a byte flipped at rest): cargo or rustc cannot read or
        # parse a file under registry/src/. Remove that crate's directory
        # (cargo extracts it again from its .crate) and run once more.
        home = None if spec.get("own_cargo_home") else Path(env["CARGO_HOME"])
        src_damage = (
            registry_src_damage(list(building), home)
            if home is not None and build_failed()
            else []
        )
        src_failed: str | None = None
        if src_damage and home is not None:
            timeline.phase("repair")
            names = ", ".join(item["crate"] for item in src_damage)
            left = max(1.0, timeout - (clock() - step) + watch.paused_seconds)
            repair = reextract_registry_src(
                home, src_damage, min(REGISTRY_LOCK_SECONDS, left)
            )
            if repair is None or not repair["crates"]:
                src_failed = (
                    f"the cargo home's extracted source of {names} is damaged "
                    + (
                        "and cargo's package cache lock stayed held"
                        if repair is None
                        else "and could not be removed"
                    )
                    + f": {src_damage[0]['line']}; run piceli dev cache clear "
                    "--registry-src "
                    + " ".join(f"--crate {item['crate']}" for item in src_damage)
                    + ", then again"
                )
                result["cache"]["suspect"] = {
                    "kind": "registry-src",
                    "crates": [item["crate"] for item in src_damage],
                }
                emit(f"[piceli-dev] {src_failed}")
            else:
                emit(
                    f"[piceli-dev] corrupted cache (registry-src-reextracted): "
                    f"removed the extracted source of {', '.join(repair['crates'])} "
                    "from the cargo home; running once more"
                )
                result["cache"]["repaired"] = {
                    **repair,
                    "first_error": list(errors.lines),
                }
                cargo = CargoOutput(clock)
                errors.lines.clear()
                building.clear()
                tail.clear()
                left = max(1.0, timeout - (clock() - step) + watch.paused_seconds)
                timeline.phase("command")
                attempt_step = clock()
                code, timed_out = run_command(
                    command, cwd, env, left, show, seen, watch, paused
                )
                watch.close()
                again = (
                    registry_src_damage(list(building), home) if build_failed() else []
                )
                if again:
                    # Once per run: damaged again right after a fresh
                    # extraction points at the machine, not the cache.
                    src_failed = (
                        "the cargo home's extracted source of "
                        + ", ".join(item["crate"] for item in again)
                        + " is damaged again after it was extracted afresh "
                        f"({again[0]['line']}): this build host may be corrupting "
                        "files; check its disk and memory (a memory test, the "
                        "kernel log, a filesystem check)"
                    )
                    emit(f"[piceli-dev] {src_failed}")
        # 0.69.0: a lineage that held a build before (warm or seeded) can
        # carry damage its repairs below do not reach.
        held_build = bool(lineage.warm or seeded)
        crates, damage = (
            corrupt_crates(list(building))
            if build_failed() and src_failed is None
            else ([], None)
        )
        damaged = (
            lineage_damage(list(building), target)
            if held_build
            and build_failed()
            and damage != "incremental"
            and src_failed is None
            else None
        )
        if damaged:
            pass  # the whole target, below
        elif crates or damage == "incremental":
            # 0.19: a damaged cached artifact, not the code: clear those
            # crates and run once more (a run killed mid-write, a bad disk).
            # 0.20: an ICE in the incremental state: drop incremental/.
            timeline.phase("repair")
            removed = (
                clear_incremental(target)
                if damage == "incremental"
                else clear_crates(target, crates)
            )
            emit(
                f"[piceli-dev] corrupted cache ({damage}): cleared "
                f"{', '.join(crates) or 'incremental/'} ({removed} entries); "
                "running once more"
            )
            prior = result["cache"].get("repaired")
            result["cache"]["repaired"] = {
                "kind": damage,
                "crates": crates,
                "entries": removed,
                "first_error": list(errors.lines),
                **({"after": prior["kind"]} if prior else {}),
            }
            cargo = CargoOutput(clock)
            errors.lines.clear()
            building.clear()
            tail.clear()
            left = max(1.0, timeout - (clock() - step) + watch.paused_seconds)
            timeline.phase("command")
            attempt_step = clock()
            code, timed_out = run_command(
                command, cwd, env, left, show, seen, watch, paused
            )
            watch.close()
            if held_build and build_failed():
                damaged = lineage_damage(list(building), target, persisted=True)
        elif damage:
            result["cache"]["suspect"] = {"kind": damage}
        if damaged:
            # 0.69.0: the damage is not (only) in incremental/ or one crate's
            # artifacts (rustc panicking on a dependency's metadata, a linker
            # refusing a cached rlib, rustc killed by SIGSEGV): drop the
            # lineage's whole target/ and run once more, cold. Once per run.
            timeline.phase("repair")
            before = result["cache"].get("repaired")
            _write_meta(lineage.path, {**_read_meta(lineage.path), "damaged": damaged})
            left = timeout - (clock() - step) + watch.paused_seconds
            removed = clear_target(lineage.path) if left >= 1 else 0
            result["cache"]["repaired"] = {
                "kind": "lineage",
                "crates": [],
                "entries": removed,
                "reason": damaged,
                "first_error": list(errors.lines),
                **({"after": before.get("kind")} if before else {}),
            }
            if left < 1:
                emit(
                    f"[piceli-dev] damaged lineage ({damaged}); no time left to "
                    "run once more"
                )
            else:
                emit(
                    f"[piceli-dev] damaged lineage ({damaged}): removed its "
                    f"target/ ({removed} entries); running once more, cold"
                )
                cargo = CargoOutput(clock)
                errors.lines.clear()
                building.clear()
                tail.clear()
                timeline.phase("command")
                attempt_step = clock()
                code, timed_out = run_command(
                    command, cwd, env, left, show, seen, watch, paused
                )
                watch.close()
                damaged = (
                    lineage_damage(list(building), target, persisted=True)
                    if build_failed()
                    else None
                )
                if damaged is None:
                    meta = _read_meta(lineage.path)
                    meta.pop("damaged", None)
                    _write_meta(lineage.path, meta)
            if damaged:
                # 0.69.0: never hand a damaged lineage to the next run.
                result["cache"]["damaged"] = damaged
        ended = clock()
        current = timeline.current
        if current is not None and cargo.finished_at is not None:
            # Split the command at cargo's Finished line: build, then tests.
            current["phase"] = "build"
            timeline.phase(
                "test" if cargo.tests["suites"] else "after-build",
                at=float(current["start"]) + (cargo.finished_at - attempt_step),
            )
        durations["command"] = round(ended - step, 3)
        if cargo.finished_at is not None:
            durations["build"] = round(cargo.finished_at - step, 3)
            if cargo.tests["suites"]:
                durations["test"] = round(ended - cargo.finished_at, 3)
        if cargo.tests["suites"] or cargo.failed_names:
            result["tests"] = dict(cargo.tests)
            if cargo.failed_names:
                result["tests"]["failed_names"] = list(cargo.failed_names)
        locked = _locked_crates(cwd, lineage.path / "tree")
        result["cache"].update(
            crates_compiled=cargo.compiled,
            crates_locked=locked,
            hit_ratio=(
                round(max(0.0, 1 - cargo.compiled / locked), 3) if locked else None
            ),
        )
        result["exit_code"] = code
        repaired = result["cache"].get("repaired") or {}
        if (code and not timed_out) or repaired:
            # 0.22: what the build host's health record counts. A link error
            # alone is the code's own unless a cache repair blamed the cache.
            counted = [h for h in health if repaired or h["kind"] != "link-symbol"]
            if counted:
                result["health"] = {**counted[0], "repaired": bool(repaired)}
            elif repaired:
                result["health"] = {
                    "kind": f"cache-{repaired.get('kind')}",
                    "line": next(iter(repaired.get("first_error") or ()), ""),
                    "repaired": True,
                }
        result["cache"]["lineage_bytes"] = watch.bytes
        if watch.pauses:
            result["cache"]["paused"] = list(watch.pauses)
        if watch.stopped:
            gib = 2**30
            result["cache"].update(over_cap=True, stopped_for=watch.stopped)
            result["cache"]["cap_bytes_at_stop"] = watch.cap
            rest = (
                int(room["used_bytes"]) - int(room["lineage_bytes"]) if room else None
            )
            others = (
                max(0, int(room.get("held_bytes") or 0) - int(room["lineage_bytes"]))
                if room
                else 0
            )
            # 0.50.0: the cap that stopped the run, which shrinks while it
            # runs when other runs' lineages grow (it was the start's cap).
            # 0.53.0: other runs' lineages pause it instead; a stop is a
            # lineage alone over the budget.
            why = (
                f"its lineage held {watch.bytes / gib:.1f} GiB, over its cap of "
                f"{watch.cap / gib:.1f} GiB: the cache's budget of "
                f"{limit / gib:.1f} GiB less "
                + (
                    f"{rest / gib:.1f} GiB the rest of the cache holds"
                    + (
                        f", {others / gib:.1f} GiB of it in lineages other runs hold"
                        if others
                        else ""
                    )
                    + f" (its cap at the start was {cap / gib:.1f} GiB)"
                    if rest is not None
                    else "the rest of the cache"
                )
                if watch.stopped == "over-cap"
                else f"the cache's disk fell under {min_free:.0%} free while its "
                f"lineage grew to {watch.bytes / gib:.1f} GiB"
            )
            emit(f"[piceli-dev] run stopped: {why}; the lineage is evicted")
            result.update(
                {
                    "state": "error",
                    "reason": "dev-cache-over-cap",
                    "message": f"run stopped: {why}",
                }
            )
        elif timed_out:
            result.update(state="timed-out", reason="dev-run-timed-out")
        elif code == 0:
            result["state"] = "passed"
        elif src_failed is not None:
            # 0.77.0: a damaged registry source the repair could not cure.
            result.update(
                state="failed", reason="dev-registry-src-damaged", message=src_failed
            )
        else:
            result.update(state="failed", reason="dev-command-failed")
        passed = result["state"] == "passed"
        timeline.phase("artifacts")
        missed = unmatched(list(spec.get("artifacts") or ()), cwd, target)
        if missed:  # 0.143.0: said, not a failure
            emit(f"[piceli-dev] {unmatched_message(missed)}")
            result["artifacts_unmatched"] = missed
        max_bytes = int(spec.get("artifact_max_bytes") or ARTIFACT_MAX_BYTES)
        result["artifacts"], left_out = collect(
            list(spec.get("artifacts") or ()), cwd, target, work / "out", max_bytes
        )
        if left_out:
            # 0.129.0: never without a word, and a run that lacks a file it was
            # asked for has not passed.
            why = left_out_message(left_out, max_bytes)
            emit(f"[piceli-dev] {why}")
            result.update(artifacts_left_out=left_out, artifact_max_bytes=max_bytes)
            if passed:
                result.update(
                    state="failed", reason="dev-artifacts-too-large", message=why
                )
        collected = bool(result["artifacts"])
    except RunError as error:
        result.update(
            state="error", reason=error.reason, message=str(error), **error.extra
        )
    finally:
        shutil.rmtree(tree, ignore_errors=True)
        shutil.rmtree(work / "in", ignore_errors=True)
        (work / "upload" / "tree.tar.gz").unlink(missing_ok=True)
        if spec.get("publish"):
            # 0.103.0: before the lineage goes back (another run may take it).
            try:
                result["published"] = publish(
                    list(spec["publish"]),
                    passed,
                    None if lineage is None else lineage.path,
                    cache,
                    spec.get("run"),
                    emit,
                    version,
                )
            except Exception as error:  # a report, never the run's outcome
                emit(f"[piceli-dev] published nothing: {type(error).__name__}")
        for claim in claims:  # 0.124.0: stored, or never will be
            with contextlib.suppress(OSError):
                claim.close()
        dropped = None
        if lineage is not None:
            built = _read_meta(lineage.path).get("commands") or {}
            held = None
            try:
                if refused:
                    lineage.give_back()
                elif watch is not None and watch.stopped:
                    held = dropped = lineage.drop()
                    note_gone(
                        cache, f"{lineage.path.parent.name}/{lineage.path.name}",
                        "over-cap", spec.get("run"), built,
                    )  # fmt: skip
                elif result["cache"].get("damaged"):
                    # 0.69.0: still damaged after its cold retry (or no time
                    # for one): removed, the next run starts a new lineage.
                    dropped = lineage.drop()
                    note_gone(
                        cache, f"{lineage.path.parent.name}/{lineage.path.name}",
                        "damaged", spec.get("run"), built,
                    )  # fmt: skip
                    emit(
                        "[piceli-dev] the lineage is still damaged; it is "
                        "removed and the next run starts a new one"
                    )
                else:
                    # 0.138.0: a build killed for memory did not finish: the
                    # next one on this lineage is still a cold one.
                    unfinished = watch is not None and memory_kills() > kills
                    held = lineage.release(
                        spec.get("lineage_hint"),
                        str(spec.get("run")),
                        None if unfinished else command_key(spec),
                    )
            except OSError:
                pass
            if held is not None and watch is not None and min_free > 0:
                record_size(
                    cache,
                    spec,
                    started_as,
                    watch.start_bytes,
                    held,
                    complete=passed,
                    alone=set(built) <= {command_key(spec)},
                )
        if limit is not None and lineage is not None:
            # 0.38.1: trim at the end of every run too, so the cache never
            # sits over its budget until the next run starts.
            try:
                trim = evict(cache, limit, min_free_ratio=min_free, run=spec.get("run"))
            except OSError:
                trim = None
            if trim is not None:
                result["cache"]["trim"] = {
                    key: trim[key]
                    for key in (
                        "evicted",
                        "freed_bytes",
                        "used_bytes",
                        "over_budget",
                        "fs_free_bytes",
                        "fs_low",
                        "lineages",  # 0.53.0: for the status
                    )
                }
                if dropped is not None:
                    result["cache"]["trim"]["dropped_bytes"] = dropped
                if trim["evicted"]:
                    emit(
                        f"[piceli-dev] cache budget after the run: evicted "
                        f"{len(trim['evicted'])} lineage(s), "
                        f"{trim['freed_bytes'] / 2**30:.1f} GiB "
                        f"({trim.get('evicted_for')})"
                    )
    if result["state"] != "passed":
        result["log_tail"] = list(tail)
        if first is not None and first.lines:
            result["first_error"] = list(first.lines)
        # 0.67.0: the signal that ended it and what that says; only when the
        # command failed by itself (Piceli's own stops also kill).
        ended_by = (
            failure_signal(result.get("exit_code"), list(tail))
            if result.get("reason") == "dev-command-failed"
            else None
        )
        if ended_by is not None:
            result["signal"] = ended_by
            if ended_by.get("cause"):
                result["cause"] = ended_by["cause"]
            if ended_by["name"] == "SIGKILL" and memory_kills() > kills:
                # 0.138.0: the kernel counted it, so it was its memory limit.
                result.update(out_of_memory(memory_limit(), build_jobs))
    result.update(machine.stop())
    durations["total"] = round(clock() - began, 3)
    result["timeline"] = timeline.close()
    emit(RESULT_MARKER + json.dumps(result, sort_keys=True))
    if collected:
        done = work / "out" / "collected"
        deadline = clock() + float(spec.get("collect_timeout_seconds") or 300)
        while not done.exists() and clock() < deadline:
            time.sleep(float(spec.get("poll_seconds") or 0.5))
    return result


if __name__ == "__main__":  # pragma: no cover - runs inside the pod
    # /work and /cache in a pod or container; a native build host (0.20.0)
    # names its own directories.
    WORK = Path(os.environ.get("PICELI_DEV_WORK") or "/work")
    CACHE = Path(os.environ.get("PICELI_DEV_CACHE") or "/cache")
    if os.environ.get("PICELI_DEV_ROLE") == "fetch":
        found = Path("/etc/piceli-git")
        fetch_main(
            json.loads(os.environ["PICELI_DEV_SPEC"]),
            WORK,
            CACHE,
            found if found.is_dir() else None,
        )
    elif os.environ.get("PICELI_DEV_ROLE") == "clear":
        clear_main(json.loads(os.environ["PICELI_DEV_SPEC"]), CACHE)
    else:
        main(json.loads(os.environ["PICELI_DEV_SPEC"]), WORK, CACHE)
