"""``piceli builder serve``: build what the GitOps controller waits for (0.21.0).

Runs on a build host (a laptop, a Mac mini, a Linux server) next to its
container engine, with the cluster owner's credential profile:

1. read the controller's status and take the oldest wanted build nobody
   holds (``builds_wanted``; see :mod:`piceli.infra.remote_builds`), claim it
   (``build-claim``) and wait until the controller confirms the claim;
2. fetch each source at its commit with this machine's own Git access into a
   mirror cache (``~/.cache/piceli/builder/git``): HTTPS with the user's
   credential helpers, else the same repository over SSH with the host's
   keys; check it out with its ``.git`` (``~/.cache/piceli/builder/checkouts``),
   so the build can verify its identity;
3. build it in a container of the builder image on the host's engine
   (``piceli build job-run --archives-only``: the same host-build code as the
   in-cluster Job, every platform; Rust for another architecture
   cross-compiles with ``cargo zigbuild``);
4. deliver the archives itself: push them to the cluster's registry through
   a port-forward (only the blobs it lacks) and one OCI index per image over
   its platforms; or (0.22.0, when the wanted build names nodes:
   ``Controller(delivery="nodes")``) import each image into every node's
   containerd over SSH (``ctr images import``), the archive of the node's
   platform, under the content-tagged name of
   :func:`piceli.infra.remote_builds.node_reference`;
5. answer ``built`` (each image's key, pull reference, digest and
   platforms, each node's import receipt when delivered into the nodes,
   and a receipt: host, times, image, commits) or ``build-failed`` with
   the output's tail.

0.25.0: a host started with ``--publish MODULE:ATTR`` (a ``NixCache`` whose
signing key, and S3 write keys, are in its own Piceli secrets) also takes
the ``nix-publish`` builds of the ``NixRelease`` s that name it as their
builder (:mod:`piceli.infra.nix_releases`): its claim carries the cache
key's signature over the claim, never a key; it fetches the flake's source
at the commit, checks that the tag points at it, builds the attribute,
signs and pushes the closure, uploads the manifest and the tag's pointer and
answers ``nix-published``. A publish to a cache it has no keys for is never
claimed. 0.25.0: with ``--publish-only`` it claims only those, whatever the
host's kind, never an image build (said once), and needs no registry.

0.22.0: each delivered image gets its provenance (host, builder image,
commits, times; :mod:`piceli.infra.provenance`) pushed as an OCI referrer
when the registry takes it. A build whose output shows a machine-health
signature (a crashed compiler, a segfault, a corrupt cached blob;
:mod:`piceli.dev.health`) records a health event on the host; a quarantined
host claims nothing and says why until ``piceli dev release-host``.

0.29.0: a host the controller's composition no longer declares claims
nothing and says so. A failure before the build's first command (a source
this host cannot fetch, an engine that cannot start the build) answers
``build-failed`` with ``early``: the controller hands the build to another
host or its fallback at once and quarantines this host for that source
until ``piceli gitops release-host``; this host skips the builds that need
it. :meth:`BuilderServe.take_next` (``--once --take-next``) stands by for
the next build and claims it before the in-cluster fallback.
0.75.0: the early failure names its ``cause``: ``engine`` (``docker run``
exited 125) or ``source``. For ``engine`` the controller quarantines no
source but backs the host off (``controller.engine_backoff``), and this
host claims no image build while it is backed off or blocked.
:func:`check_sources` and :func:`scratch_check` are ``--check``'s
``git ls-remote`` of every source and write test inside the container.
0.137.0: the write test also runs before each build (:func:`ready_cache`): a
cache volume the build user cannot write is given to it again, and a host
where that fails hands the build over as above.

0.76.0: both answers carry the build's ``steps`` (each command's seconds,
from its container's receipt; a failed build's last line lists those that
ran), so ``piceli gitops builds`` shows a host build's step times.
0.103.0: a docker host's build container also mounts the host's development
cache read-only, so a step that declares ``reuse`` takes the output a
development run on this host published (the step's ``reuse`` says which).

0.33.0: the host claims only while it runs the controller's Piceli version
(``controller.version`` in its status). On a mismatch it claims nothing
(the controller falls back to its in-cluster build), tells the controller
its version (``build-host-version``: ``piceli builder status``, ``piceli
gitops hosts`` and the ``build-host-version`` alarm show it), writes the
controller's version into ``version_file`` when it has one, and raises
:class:`VersionMismatch`; ``builder serve`` then exits
:data:`EXIT_VERSION_MISMATCH` so its service upgrades and restarts it.
It builds in the controller's builder image (``controller.builder_image``,
the image of its own build Job), pulled again when it changes, unless
``--image`` pins another (said once).

0.89.0: an idle host renews a lease while it polls (:meth:`BuilderServe.renew_lease`,
``build-host-lease``, at most every
:data:`~piceli.infra.remote_builds.LEASE_SECONDS`), so the controller counts
it live and its in-cluster fallback waits ``host_wait`` for it. On a version
mismatch the host tells the controller until it records the host upgrading,
so the controller waits for it to restart. A build whose in-cluster fallback
Job runs is still offered (``fallback`` on the wanted build): this host
claims it, takes it over, and the controller stops the Job.

0.99.0: a release candidate's prebuilds come as ordinary ``nix-publish``
builds; a later tag publish whose plan names the prebuild (``prebuilt``)
builds nothing: the host checks the prebuild in the cache and writes the
manifest and pointers (:meth:`~piceli.infra.nix_releases.Publisher.publish_prebuilt`).
A ``nix-rehearse`` build (:meth:`BuilderServe.rehearse`) is claimed like a
publish, and only for a release this host's own composition declares in
``Candidate(rehearse=...)`` (:attr:`BuilderServe.rehearsals`): the host
writes the rehearsal host's branch pointer to the prebuild, reads that
host's status over SSH until it runs the commit with its checks passed,
fails it or times out, and answers ``nix-rehearsed``.
0.133.0: a ``nix-await`` build (:meth:`BuilderServe.await_host`) only reads the
status of a host that a ``Release(...)`` of this host's own composition
publishes (:attr:`BuilderServe.run_hosts`), for a couple of minutes at a time,
and answers ``nix-awaited``. 0.135.0: a ``nix-back`` build
(:meth:`BuilderServe.take_back`) takes such a host back to its previous system,
as ``piceli host rollback`` does, only where this host's own composition says
``Publish(on_failed_check="rollback")``; it too answers ``nix-awaited``.

0.103.0: a docker host held with ``piceli dev hold`` (its hold marker,
:mod:`piceli.dev.hosts`) claims nothing new while held: no image build,
candidate step, Nix publish or rehearsal (:attr:`BuilderServe.read_hold`).
It says why once and tells the controller at once: its lease
(``build-host-lease``) carries ``hold`` (who, why, until), and the next one
without ``hold`` ends it. A build already running goes on. Each build
container carries the labels ``piceli.io/dev-host=<host>`` and
``piceli.io/builder-build=<id>`` (:func:`docker_container`), so a hold sees
it as running work.

0.114.0: a spec build of several platforms builds them at once in the
host's free slots (:meth:`BuilderServe.platform_slots`: the host's declared
``slots`` less the development runs running on it, at most its platforms):
``job-run --parallel N``. A host with one slot, or with every slot busy,
builds one platform after another as before.

Nothing here holds a Tailscale, registry or cluster credential of its own:
the profile reaches the API, the API reaches the registry; the nodes are
reached with this host's own SSH access (its keys, its agent).

Importing this module is side-effect free.
"""

from __future__ import annotations

import contextlib
import glob
import json
import os
import re
import shutil
import socket
import stat
import subprocess
import time
import uuid
from collections import deque
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from piceli import cli_contract
from piceli.artifacts.host_execution import MOVE_SYMBOLS_ENV
from piceli.artifacts.step_records import STEP_LINES_ENV, StepLines
from piceli.infra import builds
from piceli.infra.checkouts import mirror_turn, own_checkout, settle_git

#: The container engine's named volume of the build cache (cargo targets,
#: blobs, stage), per build host.
CACHE_VOLUME = "piceli-build-cache"
#: Lines of the build's output kept for its answer (120 before 0.41.0: a
#: failing command's block, up to 200 lines, did not fit).
TAIL_LINES = 300
#: 0.41.0: how ``piceli build job-run`` introduces a failing command's output.
_FAILING_MARK = "[piceli] the failing command's last "
_FIRST_ERROR_MARK = "[piceli] the first error:"
_FAILED_STEP = re.compile(
    r"\[piceli\] .*command \d+/\d+ \(.*\): (?:failed|timed-out|output-limit)"
)
#: Lines of a failed publish's output kept for its answer.
TAIL_CHARS_LINES = 120
#: Where the builder container finds the sources: its own copy of the
#: read-only ``/work/src/<name>`` checkouts, in the build cache. The copy is
#: owned by the container's user, so Git verifies it without any exception
#: to its ownership check, and its stable path keeps the cargo targets valid
#: from one build to the next.
SOURCES = "/cache/builder-src"
#: 0.99.0: the wanted builds a ``--publish`` host serves: a NixRelease's
#: publish and a candidate's rehearsal; 0.133.0: a release run's read of a
#: host's report; 0.135.0: and its going back.
NIX_KINDS = ("nix-publish", "nix-rehearse", "nix-await", "nix-back")
#: 0.150.0: how long an answered build may stay offered before this host says
#: that it passes it over.
ANSWER_SECONDS = 120.0
#: 0.99.0: seconds between two status reads of a rehearsal host (as
#: ``piceli host wait --interval``), and the wait when the plan names none.
REHEARSE_POLL_SECONDS = 10.0
REHEARSE_TIMEOUT_SECONDS = 1800.0
#: 0.99.0: how often a rehearsal's wait asks whether it is still wanted.
_REHEARSE_CANCEL_SECONDS = 60.0


#: ``builder serve``'s exit code when the controller runs another Piceli
#: version (0.33.0): ``EX_TEMPFAIL`` of ``sysexits.h``, "try again later",
#: here after installing the controller's version.
EXIT_VERSION_MISMATCH = cli_contract.EXIT_VERSION_MISMATCH


class VersionMismatch(Exception):
    """The controller runs another Piceli version than this host (0.33.0)."""

    def __init__(self, host: str, version: str, controller: str) -> None:
        super().__init__(
            f"build host {host} runs piceli {version}, the controller {controller}"
        )
        self.host = host
        self.version = version
        self.controller = controller


def _piceli_version() -> str:
    from piceli import __version__

    return str(__version__)


def write_version_file(path: Path, version: str) -> bool:
    """Write ``version`` (one line) into ``path`` unless it already holds it,
    through a temporary file and a rename; whether it changed (0.33.0)."""
    try:
        if path.read_text().strip() == version:
            return False
    except OSError:
        pass
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.tmp")
    try:
        temporary.write_text(version + "\n")
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)
    return True


def _iso(seconds: float) -> str:
    return datetime.fromtimestamp(seconds, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


class BuildFailed(Exception):
    """The build failed; ``tail`` is its output's end. ``early`` (0.29.0):
    before its first command (``source``: the one it could not fetch).
    ``cause`` (0.75.0) of an early failure: ``source`` (default) or
    ``engine`` (the container engine could not start the build)."""

    def __init__(
        self,
        reason: str,
        tail: str = "",
        *,
        early: bool = False,
        source: str | None = None,
        cause: str | None = None,
    ) -> None:
        super().__init__(reason)
        self.tail = tail
        self.early = early
        self.source = source
        self.cause = (cause or "source") if early else None


#: ``docker run``'s own failure (the engine could not start the container).
ENGINE_FAILED = 125
#: 0.75.0: how the log names the cause of an early failure.
_CAUSE_TEXT = {"engine": "container engine", "source": "source"}


def _receipt_steps(
    receipt: Mapping[str, Any], entry: Mapping[str, Any]
) -> list[dict[str, Any]]:
    """0.76.0: a passed build's steps (its receipt's, as a build Job's)."""
    from piceli.infra.builders import receipt_steps

    platforms = list(entry.get("platforms") or ())
    return receipt_steps(receipt, str(platforms[0]) if platforms else "linux/amd64")


def _kept(entry: Mapping[str, Any]) -> str | None:
    """0.146.0: why ``entry`` stays with its running in-cluster Job."""
    from piceli.infra.build_turns import stays_text

    stays = (entry.get("fallback") or {}).get("kept")
    return stays_text(entry, stays) if isinstance(stays, Mapping) else None


def _failed_steps(lines: Sequence[str]) -> list[dict[str, Any]]:
    """0.76.0: the steps of a failed build's last receipt line (``state``
    ``failed``, as ``piceli build job-run`` prints it); none without one."""
    from piceli.artifacts.cluster_build import RECEIPT_MARKER, decode_receipt

    if not lines:
        return []
    try:
        receipt = decode_receipt(lines[-1][len(RECEIPT_MARKER) :])
    except (ValueError, OSError, EOFError):
        return []
    found = receipt.get("steps")
    if receipt.get("state") != "failed" or not isinstance(found, list):
        return []
    return [dict(item) for item in found if isinstance(item, Mapping)]


def _failed_facts(lines: Sequence[str]) -> dict[str, Any]:
    """0.143.0: the cache check and the machine's load, from the same line."""
    from piceli.artifacts.cluster_build import RECEIPT_MARKER, decode_receipt
    from piceli.infra.remote_builds import build_facts

    try:
        found = decode_receipt(lines[-1][len(RECEIPT_MARKER) :]) if lines else {}
    except (ValueError, OSError, EOFError):
        return {}
    return build_facts(found)


def _steps_start(lines: Sequence[str]) -> str | None:
    """0.142.0: when a failed build's first step could start, from the same
    line (``None``: an older builder image)."""
    from piceli.artifacts.cluster_build import RECEIPT_MARKER, decode_receipt

    try:
        receipt = decode_receipt(lines[-1][len(RECEIPT_MARKER) :]) if lines else {}
    except (ValueError, OSError, EOFError):
        return None
    return str(receipt.get("steps_started_at") or "") or None


def failing_output(lines: Sequence[str]) -> str:
    """What a build-failed answer carries of the build's output (0.41.0).

    When ``piceli build job-run`` printed a failing command's block, only
    that: the line naming the failed step, the first error, then the
    command's last lines, so the end of the text (what a status keeps when
    it bounds it) is the command's own last output. Else the whole tail.
    The block is already redacted by the build (secrets never reach it).
    """
    items = list(lines)
    marks = [i for i, line in enumerate(items) if _FAILING_MARK in line]
    if not marks:
        return "\n".join(items)
    start = marks[-1]
    step = [line for line in items[:start] if _FAILED_STEP.search(line)][-1:]
    command: list[str] = [items[start]]
    first: list[str] = []
    into = command
    for line in items[start + 1 :]:
        if _FIRST_ERROR_MARK in line:
            into = first
            into.append(line)
        elif "  | " in line or line.startswith("| "):
            into.append(line)
        else:
            break
    return "\n".join([*step, *first, *command])


_SCAN_REASON = re.compile(r"\(image-scan-failed\): (?P<why>.+?)(?: \[[a-z-]+\])?\s*$")


def scan_reason(lines: Sequence[str]) -> str:
    """0.100.0: why the image scan failed, from the build's output, else ``""``.

    ``piceli build job-run`` prints the rejection ``... host build failed
    (image-scan-failed): <the scanner's last error line> [code]``; the line
    is redacted already. The last one wins."""
    found = ""
    for line in lines:
        match = _SCAN_REASON.search(line)
        if match:
            found = match.group("why")
    return found


def _slug(url: str) -> str:
    import hashlib

    name = re.sub(r"[^a-z0-9._-]+", "-", url.lower().rsplit("/", 1)[-1]).strip("-")
    return f"{name or 'source'}-{hashlib.sha256(url.encode()).hexdigest()[:10]}"


_HTTPS = re.compile(r"^https://(?:[^@/]+@)?([^/:]+)/(.+)$")


def fetch_urls(url: str) -> list[str]:
    """Where to fetch ``url`` from, in order: the URL itself, then, for an
    HTTPS URL, the same repository over SSH (``git@host:path``), so a private
    repository is fetched with the host's SSH keys when HTTPS has no
    credential. The rewrite applies to this process only."""
    found = [url]
    match = _HTTPS.match(url)
    if match:
        found.append(f"git@{match.group(1)}:{match.group(2)}")
    return found


def fetch_env(environ: Mapping[str, str] | None = None) -> dict[str, str]:
    """Git's environment for fetches: never prompt (no terminal behind a build
    host), SSH in batch mode unless the user set their own SSH command. The
    user's Git config, credential helpers and SSH agent apply unchanged."""
    env = dict(os.environ if environ is None else environ)
    env["GIT_TERMINAL_PROMPT"] = "0"
    env.setdefault("GIT_SSH_COMMAND", "ssh -o BatchMode=yes")
    return env


def _tail(result: subprocess.CompletedProcess[bytes]) -> str:
    raw = result.stderr if isinstance(result.stderr, bytes) else b""
    return raw.decode("utf-8", "replace").strip()[-500:]


def _stderr(result: subprocess.CompletedProcess[bytes]) -> str:
    raw = result.stderr if isinstance(result.stderr, bytes) else b""
    return raw.decode("utf-8", "replace").strip()[-4000:]


#: 0.71.0: Git's words for a damaged repository (a mirror or a checkout), as
#: opposed to a network or credential failure, which never wipes the mirror.
CORRUPT_GIT = re.compile(
    r"pack has bad object|invalid index-pack output|\binflate\b"
    r"|object \S+ .*is corrupt|packfile \S+ .*corrupt|repository corruption"
    r"|did not receive expected object",
    re.IGNORECASE,
)


def corrupt_git(text: str) -> str | None:
    """The first line of ``text`` saying a Git repository is corrupt; ``None``
    when there is none."""
    for line in text.splitlines():
        if CORRUPT_GIT.search(line):
            return line.strip()[:300]
    return None


def export_source(
    url: str,
    commit: str,
    into: Path,
    mirrors: Path,
    run: Callable[..., subprocess.CompletedProcess[bytes]] = subprocess.run,
) -> dict[str, str] | None:
    """``commit`` of ``url`` as a Git checkout in ``into``.

    The build verifies each source's Git identity (its commit, a clean tree,
    its origin), so the checkout keeps its ``.git``: a shallow clone of the
    commit from this host's mirror (kept under ``mirrors``, so the next fetch
    is incremental), with ``origin`` the source's URL. ``into`` is kept
    between builds: files a commit does not change keep their times, so
    incremental builds (cargo) see exactly what changed. Everything is
    readable by others (:func:`make_readable`): the builder container's
    user reads it.

    0.71.0: when Git finds the mirror or the checkout corrupt
    (:data:`CORRUPT_GIT`), both are removed and the source is fetched once
    more from scratch. The repair is returned (``{"mirror", "error"}``);
    ``None`` when none was needed.

    0.115.0: a checkout that cannot be made readable is removed (or moved
    aside when it cannot be) and checked out once more; the repair then
    also carries ``"check": "readable"``.

    0.151.1: one job at a time writes the mirror; the others wait.

    :raises BuildFailed: the commit cannot be fetched or checked out.
    """
    with mirror_turn(mirrors / f"{_slug(url)}.git"):
        return _export_source(url, commit, into, mirrors, run)


def _export_source(
    url: str,
    commit: str,
    into: Path,
    mirrors: Path,
    run: Callable[..., subprocess.CompletedProcess[bytes]],
) -> dict[str, str] | None:
    """:func:`export_source` in this job's turn on the mirror."""
    mirror = mirrors / f"{_slug(url)}.git"
    _drop_broken(into)
    unreadable: str | None = None
    try:
        _export(url, commit, into, mirror, run)
        return None
    except UnreadableCheckout as error:
        unreadable = error.first
    except BuildFailed as error:
        found = corrupt_git(error.tail)
        if found is None:
            raise
    if unreadable is not None:
        _clear_checkout(into)
        _export(url, commit, into, mirror, run)
        return {"mirror": mirror.name, "error": unreadable, "check": "readable"}
    shutil.rmtree(mirror, ignore_errors=True)
    shutil.rmtree(into, ignore_errors=True)
    _export(url, commit, into, mirror, run)
    return {"mirror": mirror.name, "error": found}


class UnreadableCheckout(BuildFailed):
    """0.115.0: the checkout has entries others cannot be given read access
    to; ``problems`` lists them (``<path>: <why>``), ``first`` says the first
    (and how many more)."""

    def __init__(self, url: str, problems: Sequence[str]) -> None:
        more = f" +{len(problems) - 1} more" if len(problems) > 1 else ""
        self.problems = list(problems)
        self.first = f"{problems[0]}{more}"
        super().__init__(
            f"checkout of {url} cannot be made readable ({self.first})",
            "\n".join(problems)[-4000:],
        )


#: 0.115.0: how Git names its temporary entries under ``.git/objects``
#: (``.tmp-<pid>-pack-<hex>``, ``tmp_obj_*``, ``tmp_pack_*``, ``tmp_idx_*``,
#: ``tmp_objdir-*``).
_GIT_TEMP = (".tmp-", "tmp_")


def _remove(path: str) -> None:
    """Remove a file or a tree, whatever its modes; errors are ignored."""

    def retry(function: Callable[..., Any], failed: str, _: BaseException) -> None:
        # A directory without write or list access to its owner: give it
        # back; the second pass below then lists and removes it.
        try:
            for folder in (os.path.dirname(failed), failed):
                found = os.lstat(folder)
                if stat.S_ISDIR(found.st_mode):  # owner bits only, others kept
                    os.chmod(folder, stat.S_IMODE(found.st_mode) | 0o700)
            if function in (os.rmdir, os.unlink, os.remove):
                function(failed)
        except OSError:
            pass

    if os.path.isdir(path) and not os.path.islink(path):
        shutil.rmtree(path, onexc=retry)
        shutil.rmtree(path, ignore_errors=True)
    else:
        try:
            os.unlink(path)
        except OSError:
            pass


def make_readable(root: Path) -> list[str]:
    """Give others read access under ``root``, as ``chmod -R a+rX`` (0.115.0):
    read to files, read and execute to directories, execute to files with an
    execute bit. Symbolic links are skipped, never followed.

    Git's temporary entries under ``.git/objects`` (:data:`_GIT_TEMP`) are
    garbage once ``git gc`` ran: they are removed, never a failure. An entry
    that vanished is skipped. Returns the others that could not be changed,
    as ``<path>: <why>``."""
    problems: list[str] = []
    objects = os.path.join(root, ".git", "objects") + os.sep
    pending = [str(root)]
    while pending:
        path = pending.pop()
        if path.startswith(objects) and os.path.basename(path).startswith(_GIT_TEMP):
            _remove(path)
            continue
        try:
            found = os.lstat(path)
            if stat.S_ISLNK(found.st_mode):
                continue
            folder = stat.S_ISDIR(found.st_mode)
            mode = stat.S_IMODE(found.st_mode)
            wanted = mode | 0o444 | (0o111 if folder or mode & 0o111 else 0)
            if wanted != mode:
                os.chmod(path, wanted)
            if folder:
                with os.scandir(path) as entries:
                    pending.extend(entry.path for entry in entries)
        except FileNotFoundError:
            continue
        except OSError as error:
            problems.append(f"{path}: {error.strerror or error}")
    return problems


def _clear_checkout(into: Path) -> None:
    """0.115.0: remove a checkout; when an entry stays, the checkout is moved
    aside (``<name>.broken-<id>``) so the next one starts empty."""
    _remove(str(into))
    if not os.path.lexists(into):
        return
    aside = into.with_name(f"{into.name}.broken-{os.urandom(6).hex()}")
    try:
        os.rename(into, aside)
    except OSError:
        return
    _remove(str(aside))


def _drop_broken(into: Path) -> None:
    """0.115.0: checkouts moved aside earlier (:func:`_clear_checkout`) go,
    as far as they can."""
    try:
        aside = list(into.parent.glob(f"{glob.escape(into.name)}.broken-*"))
    except OSError:
        return
    for path in aside:
        _remove(str(path))


def checkout_problem(checkout: Path, commit: str, name: str) -> str | None:
    """Why the build would not verify ``checkout`` as source ``name`` at
    ``commit`` (0.79.0), the way it does inside the build: Git must name its
    commit, and its tree must be clean. ``None`` when it would pass.

    The text names the source and the failed check, redacted and bounded.
    """
    from piceli.artifacts.source_identity import (
        SourceIdentityError,
        capture_source_identity,
    )
    from piceli.k8s.ops.diagnosis import redact

    try:
        identity = capture_source_identity(checkout, name=name)
    except (SourceIdentityError, OSError) as error:
        return redact(str(error), limit=400)
    if identity.commit != commit:
        return f"source {name!r} is at {identity.commit[:12]}, not {commit[:12]}"
    if identity.dirty:
        return f"source {name!r} has {identity.changed_paths} changed path(s)"
    # 0.82.0: ``git status`` does not see a tracked file that is missing when
    # its index entry carries a skip-worktree or assume-unchanged flag; look
    # at the files themselves, whatever the flags say
    try:
        listed = subprocess.run(
            ["git", "-C", str(checkout), "ls-files", "-s", "-z"],
            capture_output=True,
            check=True,
            timeout=120,
        ).stdout
    except (subprocess.SubprocessError, OSError):
        return None  # the build's own check decides
    missing = []
    for entry in listed.split(b"\0"):
        info, _, raw = entry.partition(b"\t")
        if raw and not info.startswith(b"160000"):  # a gitlink is a directory
            path = raw.decode("utf-8", "surrogateescape")
            if not os.path.lexists(os.path.join(checkout, path)):
                missing.append(path)
    if missing:
        shown = ", ".join(missing[:3]) + (
            f", +{len(missing) - 3} more" if len(missing) > 3 else ""
        )
        return f"source {name!r} lacks {len(missing)} tracked file(s) ({shown})"
    return None


def export_verified(
    url: str,
    commit: str,
    into: Path,
    mirrors: Path,
    name: str,
    run: Callable[..., subprocess.CompletedProcess[bytes]] = subprocess.run,
) -> tuple[dict[str, str] | None, str | None]:
    """:func:`export_source`, then the build's own check of the checkout
    (:func:`checkout_problem`) (0.79.0).

    A checkout the build would refuse (``source-identity``) is a stale or
    damaged state ``export_source`` did not see: the checkout is removed and
    fetched again, then the mirror too. Returns the repair (``{"mirror",
    "error"}``, the first problem found, plus ``"check": "identity"`` when
    this check made it; ``None`` when none was needed) and
    the problem that remains after the last attempt (``None`` when the
    checkout passes), which the builder says in its log.
    """
    repaired = export_source(url, commit, into, mirrors, run)
    problem = checkout_problem(into, commit, name)
    if problem is None:
        return repaired, None
    mirror = mirrors / f"{_slug(url)}.git"
    first = problem
    for clear in ((into,), (into, mirror)):
        with mirror_turn(mirror):  # 0.151.1
            for path in clear:
                shutil.rmtree(path, ignore_errors=True)
            _export(url, commit, into, mirror, run)
        problem = checkout_problem(into, commit, name)
        if problem is None:
            break
    return repaired or {"mirror": mirror.name, "error": first, "check": "identity"}, (
        problem
    )


def _export(
    url: str,
    commit: str,
    into: Path,
    mirror: Path,
    run: Callable[..., subprocess.CompletedProcess[bytes]],
) -> None:
    """One attempt of :func:`export_source`; a failure's ``tail`` holds Git's
    whole error output."""
    env = fetch_env()
    if not (mirror / "HEAD").is_file():
        mirror.mkdir(parents=True, exist_ok=True)
        run(
            ["git", "init", "--quiet", "--bare", str(mirror)],
            check=False,
            capture_output=True,
        )
    # The checkout below asks the mirror for one commit by its id.
    run(
        ["git", "--git-dir", str(mirror), "config", "uploadpack.allowAnySHA1InWant", "true"],
        check=False, capture_output=True,
    )  # fmt: skip

    def present() -> bool:
        return run(
            ["git", "--git-dir", str(mirror), "cat-file", "-e", f"{commit}^{{commit}}"],
            check=False, capture_output=True,
        ).returncode == 0  # fmt: skip

    errors: list[str] = []
    said: list[str] = []
    for source in fetch_urls(url):
        if present():
            break
        # Every branch and tag first (later commits are then local), else the
        # commit alone (a server that serves unadvertised commits).
        for options, refs in (
            (["--prune"], ["+refs/heads/*:refs/heads/*", "+refs/tags/*:refs/tags/*"]),
            ([], [commit]),
        ):
            if present():
                break
            fetched = run(
                ["git", "--git-dir", str(mirror), "fetch", "--quiet", *options, source,
                 *refs],
                check=False, capture_output=True, timeout=1800, env=env,
            )  # fmt: skip
            if fetched.returncode != 0 and _tail(fetched):
                errors.append(f"{source}: {_tail(fetched)}")
                said.append(_stderr(fetched))
    if not present():
        detail = f" ({errors[-1]})" if errors else ""
        raise BuildFailed(
            f"commit {commit[:12]} of {url} cannot be fetched from this host"
            f" over HTTPS or SSH{detail}",
            "\n".join(said),
        )

    def git(*args: str) -> subprocess.CompletedProcess[bytes]:
        return run(
            ["git", "-C", str(into), *args], check=False, capture_output=True,
            timeout=1800,
        )  # fmt: skip

    if not (into / ".git").is_dir():
        shutil.rmtree(into, ignore_errors=True)
        into.mkdir(parents=True)
        git("init", "--quiet")
    settle_git(into)  # 0.151.1: a lock file that is only busy is waited for
    git("remote", "remove", "origin")
    git("remote", "add", "origin", url)
    # Files whose recorded times went stale (make_readable below changes their
    # ctime) but whose content did not change are left as they are: without
    # the refresh, the forced checkout rewrites every file.
    git("update-index", "-q", "--refresh")
    steps = (
        ("fetch", "--quiet", "--depth", "1", "--no-tags", f"file://{mirror}", commit),
        ("checkout", "--quiet", "--force", "--detach", commit),
        ("clean", "-ffdxq"),
    )
    for step in steps:
        done = git(*step)
        if done.returncode != 0:
            raise BuildFailed(
                f"checkout of {url} at {commit[:12]} failed ({step[0]}: {_tail(done)})",
                _stderr(done),
            )
    # Earlier commits' objects go: the checkout holds one commit.
    git("reflog", "expire", "--expire=now", "--all")
    git("gc", "--quiet", "--prune=now")
    # 0.115.0: in Python, not ``chmod -R``: a leftover Git temporary entry
    # failed every fetch; the paths that remain and why are said.
    problems = make_readable(into)
    if problems:
        raise UnreadableCheckout(url, problems)


def job_argv(wanted: Mapping[str, Any], parallel: int = 1) -> list[str]:
    """``piceli build job-run`` arguments for a wanted build (archives only).

    ``parallel`` (0.114.0): a spec build of several platforms builds up to
    that many at once (``--parallel``, given only above 1). 0.114.0: a
    wanted build that asks for an early platform (:func:`early_platform`)
    also gets ``--early-platforms``."""
    argv = [
        "build", "job-run", "--sources", SOURCES, "--cache", "/cache",
        "--out", "/work/out", "--registry-url", "oci://archive.local:5000",
        "--archives-only",
    ]  # fmt: skip
    for platform in wanted.get("platforms") or ("linux/amd64",):
        argv += ["--platform", str(platform)]
    if wanted.get("kind") == "spec":
        argv += ["--spec", f"{wanted['repo']}/{wanted['spec']}"]
        for name, item in sorted((wanted.get("keys") or {}).items()):
            argv += [
                "--image",
                json.dumps(
                    {
                        "image": name,
                        "repository": item["repository"],
                        "key": item["key"],
                    },
                    sort_keys=True,
                ),
            ]
        if wanted.get("facts"):
            argv += ["--facts", json.dumps(wanted["facts"], sort_keys=True)]
        if parallel > 1:
            argv += ["--parallel", str(parallel)]
        if early_platform(wanted) is not None:
            argv += ["--early-platforms"]  # 0.114.0
    else:
        for item in wanted.get("components") or ():
            argv += [
                "--component",
                json.dumps(
                    {
                        key: item[key]
                        for key in ("component", "source", "digest", "repository")
                    },
                    sort_keys=True,
                ),
            ]
    return argv


def early_platform(wanted: Mapping[str, Any]) -> str | None:
    """0.114.0: the platform the controller wants pushed as soon as it is
    built (``early_platform`` of the wanted build), else ``None``: only a
    spec build delivered through a registry, for one of its platforms."""
    platform = wanted.get("early_platform")
    if (
        not isinstance(platform, str)
        or wanted.get("kind") != "spec"
        or _nodes(wanted)
        or platform not in (wanted.get("platforms") or ())
    ):
        return None
    return platform


def _nodes(wanted: Mapping[str, Any]) -> dict[str, str]:
    """``{node: platform}`` the wanted build is imported into (0.22.0), else ``{}``."""
    deliver = wanted.get("deliver") or {}
    if deliver.get("mode") != "nodes":
        return {}
    return {str(k): str(v) for k, v in (deliver.get("nodes") or {}).items()}


def node_importer(
    targets: Mapping[str, str],
    backend: Any,
    ssh_agent_socket: Path | None = None,
) -> Callable[[str, str, str, Path], Mapping[str, Any]]:
    """``BuilderServe.node_import`` over the declared ``Node(target=...)``
    URLs (``{node: url}``): :meth:`piceli.pipeline.backend.Backend.node_deliver`
    (the validating relay into ``ctr images import -``, then the node's own
    report of the config digest), with this host's SSH agent when it runs one."""

    def run(
        node: str, image_id: str, reference: str, archive: Path
    ) -> Mapping[str, Any]:
        url = targets.get(node)
        if not url:
            raise BuildFailed(f"node {node} declares no target= on this host")
        return backend.node_deliver(
            url, image_id, reference, archive=archive, ssh_agent_socket=ssh_agent_socket
        )

    return run


def _commits(wanted: Mapping[str, Any]) -> dict[str, str]:
    if wanted.get("kind") == "spec":
        return {str(k): str(v) for k, v in (wanted.get("commits") or {}).items()}
    return {
        str(item["source"]): str(item["commit"])
        for item in wanted.get("components") or ()
    }


class _EarlyPush:
    """0.114.0: the early platform of one build, pushed on its own thread as
    soon as its ``PICELI-PLATFORM-BUILT`` line arrives (the build's output
    keeps being read meanwhile): :meth:`BuilderServe.push_platform`.
    :attr:`pushed` (``{archive: pull reference}``) and :attr:`error` are
    read after :meth:`wait`."""

    def __init__(
        self, serve: BuilderServe, entry: Mapping[str, Any], platform: str, out: Path
    ) -> None:
        self.serve = serve
        self.entry = entry
        self.platform = platform
        self.out = out
        self.pushed: dict[str, str] = {}
        self.error: BaseException | None = None
        self._thread: Any = None

    def seen(self, text: str) -> None:
        """A ``PICELI-PLATFORM-BUILT`` line: the early platform's starts its
        push (once); any other platform's is left to :meth:`BuilderServe.deliver`."""
        import threading

        from piceli.infra.pipelines import read_platform_marker

        found = read_platform_marker(text)
        if found is None or found[0] != self.platform or self._thread is not None:
            return
        self._thread = threading.Thread(
            target=self._run, args=(found[1],), name="early-platform-push", daemon=True
        )
        self._thread.start()

    def _run(self, images: Mapping[str, Mapping[str, Any]]) -> None:
        try:
            self.serve.push_platform(
                self.entry, self.platform, images, self.out, self.pushed
            )
        except BuildFailed as error:  # raised by build() once the build ends
            self.error = error
        except Exception as error:  # a registry or channel error: the build fails
            self.error = BuildFailed(
                f"the early push of {self.platform} failed: {error}"
            )

    def wait(self) -> None:
        if self._thread is not None:
            self._thread.join()


@dataclass
class BuilderServe:
    """One build host serving one controller (see the module doc)."""

    host: str
    image: str
    channel: Any
    #: Runs ``piceli`` with the argv in the builder image: the checkouts
    #: (``{name: path}``) at ``/work/src/<name>``, the archives out.
    container: Callable[
        [list[str], Mapping[str, Path], Path, Callable[[str], None]], int
    ]
    #: Push one archive to the registry; its digest-pinned pull reference
    #: (``None``: no registry to push to).
    push: Callable[[str, str, Path], str] | None
    index: Callable[[str, Mapping[str, str]], str] | None
    root: Path
    say: Callable[[str], None] = lambda _line: None
    clock: Callable[[], float] = time.time
    sleep: Callable[[float], None] = time.sleep
    claim_wait: float = 300.0
    git: Callable[..., subprocess.CompletedProcess[bytes]] = field(
        default=subprocess.run
    )
    #: 0.22.0: import one archive into one node, ``(node, config digest,
    #: reference, archive)``; returns the ``piceli.node-delivery.v1`` receipt
    #: (``None``: no node targets on this host).
    node_import: Callable[[str, str, str, Path], Mapping[str, Any]] | None = None
    #: 0.22.0: the host's health (:class:`piceli.dev.health.Health`), or None.
    health: Any = None
    #: 0.22.0: pushes a provenance document as a referrer of
    #: ``(repository, digest, body)``; ``None``: not pushed.
    attest: Callable[[str, str, bytes], Any] | None = None
    #: Machine-health signals seen in the current build's output.
    signals: list[dict[str, str]] = field(default_factory=list)
    #: 0.76.0: the current build's steps (each command's seconds), from its
    #: build container's receipt, passed or failed; sent with the answer.
    steps: list[dict[str, Any]] = field(default_factory=list)
    #: 0.71.0: sources of the current build whose corrupt mirror was
    #: re-cloned, by name (``{"mirror", "error"}``).
    repaired: dict[str, dict[str, str]] = field(default_factory=dict)
    #: Why this host claims nothing (its quarantine), once said.
    quarantine: dict[str, Any] | None = None
    #: The controller's health record of this host, from its status.
    controller_health: Mapping[str, Any] | None = None
    _said: Any = None
    #: Builds this host answered (built or failed) that the controller still
    #: lists: skipped until it drops them (0.22.0).
    answered: set[str] = field(default_factory=set)
    #: 0.146.0: builds offered once more after a step's time limit, that this
    #: host has seen offered so.
    again: set[str] = field(default_factory=set)
    #: 0.150.0: when each offered build was asked for (``requested_at``), as
    #: last seen: another time is another offer of the same build, which an
    #: answer to the one before does not settle. And when this host first
    #: passed over each build it answered.
    _offers: dict[str, Any] = field(default_factory=dict)
    _passed: dict[str, float] = field(default_factory=dict)
    #: The current build's toolchain versions (``{tool: version}``), from
    #: its receipt.
    toolchains: dict[str, str] = field(default_factory=dict)
    #: 0.145.0: where the machine's ledger is, given the builder image
    #: (:mod:`piceli.dev.ledger`); ``None``: builds are in none. ``_entry``: the build in hand's.
    ledger: Callable[[str], Any] | None = None
    _entry: Any = None
    #: 0.25.0: publishes NixReleases (:class:`piceli.infra.nix_releases.Publisher`)
    #: to the caches it holds the keys of; ``None``: claims no publish.
    publisher: Any = None
    #: 0.25.0: whether it builds images (a native host only publishes;
    #: 0.25.0: so does any host with ``--publish-only``).
    images: bool = True
    _refused: set[str] = field(default_factory=set)
    #: 0.25.0: whether it said that it leaves image builds to other hosts.
    _skipping_said: bool = False
    #: 0.26.0: each claimed controller-credential publish's one-claim
    #: private key and the sealed credential the controller answered with.
    _openers: dict[str, bytes] = field(default_factory=dict)
    _sealed: dict[str, Any] = field(default_factory=dict)
    #: 0.26.0: the build in hand's progress reports and cancel check.
    _progress: Any = None
    #: 0.27.1: why a wanted build is skipped, each said once.
    _skips: set[tuple[str, str]] = field(default_factory=set)
    #: 0.29.0: the hosts the controller's composition declares (empty: it
    #: declares none, any host may serve) and this host's quarantined
    #: sources, from its status.
    declared: list[str] = field(default_factory=list)
    blocked: dict[str, Any] = field(default_factory=dict)
    #: 0.75.0: the controller's record of this host's container engine
    #: (``controller.engine_backoff``): backed off or blocked.
    engine: dict[str, Any] = field(default_factory=dict)
    _undeclared_said: bool = False
    #: 0.33.0: this host's Piceli version (default: the running one), the
    #: controller's (``controller.version``) and the one the controller last
    #: saw from this host (``controller.build_hosts``).
    version: str = field(default_factory=_piceli_version)
    controller_version: str | None = None
    seen_version: str | None = None
    #: 0.89.0: the version the controller records this host upgrading from
    #: (``controller.build_hosts[host].upgrading``): told, not said again.
    seen_upgrading: str | None = None
    #: 0.89.0: when this host last renewed its lease (``build-host-lease``),
    #: and whether its last :meth:`pick` passed every check (it may claim).
    _leased: float | None = None
    _serving: bool = False
    _lease_said: bool = False
    #: 0.33.0: where to write the controller's version on a mismatch (the
    #: file its service installs Piceli from); ``None``: written nowhere.
    version_file: Path | None = None
    _version_sent: str | None = None
    #: 0.33.0: the controller's builder image (``controller.builder_image``),
    #: whether ``--image`` fixed this host's, and how to switch to a new one
    #: (pull it, return its container runner); ``None``: never switched.
    controller_image: str | None = None
    image_pinned: bool = False
    switch_image: Callable[[str], Any] | None = None
    _image_said: str | None = None
    #: 0.99.0: the releases this host's own composition declares in
    #: ``Candidate(rehearse=...)``, ``{release: NixHost}``
    #: (:func:`rehearsal_hosts`); a ``nix-rehearse`` of any other is refused.
    rehearsals: Mapping[str, Any] = field(default_factory=dict)
    #: 0.99.0: the candidate steps this host's own composition declares,
    #: ``{name: HostStep}`` (:func:`piceli.infra.candidate_step_runner.host_steps`);
    #: a ``candidate-step`` of any other, or of another host, is refused.
    candidate_steps: Mapping[str, Any] = field(default_factory=dict)
    #: 0.99.0: reads a rehearsal ``NixHost``'s agent status (default: over
    #: SSH with this host's keys, :func:`host_status_reader` without an
    #: infrastructure).
    host_status: Callable[[Any], Mapping[str, Any]] | None = None
    rehearse_poll: float = REHEARSE_POLL_SECONDS
    #: 0.142.0: how often a running build asks whether it is still wanted.
    cancel_poll: float = builds.CANCEL_CHECK_SECONDS
    #: 0.133.0: the hosts the ``Release(...)`` s of this host's own
    #: composition publish, ``{release: NixHost}``
    #: (:func:`piceli.gitops.release_runs.report_hosts`); a ``nix-await`` of
    #: any other is refused.
    run_hosts: Mapping[str, Any] = field(default_factory=dict)
    #: 0.135.0: those of them its own composition lets a run take back
    #: (:func:`piceli.gitops.release_runs.back_hosts`), and how: runs the
    #: host agent's ``rollback`` (default: over SSH with this host's keys).
    run_backs: frozenset[str] = frozenset()
    host_back: Callable[[Any], Mapping[str, Any]] | None = None
    #: 0.135.0: the steps of release runs this process asked to claim: one
    #: claimed before by another process of this host is never run again.
    _asked_steps: set[str] = field(default_factory=set)
    #: 0.100.0: where the symbol files of a build are kept by GNU build id
    #: (:class:`piceli.artifacts.symbol_store.SymbolStore`); ``None``: kept
    #: nowhere (``--symbols-port`` not given).
    symbols: Any = None
    #: 0.101.0: the GNU build ids of the current build's symbol files, sent
    #: with its answer (the controller keeps them in the images' provenance).
    symbol_ids: list[str] = field(default_factory=list)
    #: 0.142.0: what the current build's steps' ``start_seconds`` count from.
    steps_started_at: str | None = None
    #: 0.143.0: the current build's cache check and host load, and its steps
    #: as they start and end (a stopped build prints no receipt).
    facts: dict[str, Any] = field(default_factory=dict)
    step_lines: StepLines = field(default_factory=StepLines)
    #: 0.101.0: the build ids the controller's environments run
    #: (``controller.symbols_deployed``) as last applied to the store;
    #: ``None``: not applied yet (or a symbol was kept since).
    _symbols_synced: frozenset[str] | None = None
    #: 0.103.0: reads this host's hold (``piceli dev hold``): the live one
    #: or ``None`` (:meth:`piceli.dev.hosts.HostQueue.hold`); ``None``: the
    #: host is never held (a native host).
    read_hold: Callable[[], Mapping[str, Any] | None] | None = None
    #: 0.103.0: the hold the last :meth:`pick` found, and the one the last
    #: lease carried (a change is sent at once).
    hold: dict[str, Any] | None = None
    _lease_hold: dict[str, Any] | None = None
    #: 0.103.0: the id of the image build in hand (its container's label).
    building: str | None = None
    #: 0.114.0: this host's free slots now (its declared ``slots`` less the
    #: development runs running on it); ``None``: one platform at a time.
    free_slots: Callable[[], int] | None = None
    #: 0.137.0: makes the build cache writable right before a build, with the
    #: builder image and the build's log line (:func:`ready_cache`);
    #: ``None``: not checked.
    cache_ready: Callable[[str, Callable[[str], None]], None] | None = None

    def _skip(self, build: str, why: str) -> None:
        """Say once, plainly, why this host leaves ``build`` (0.27.1)."""
        if (build, why) not in self._skips:
            self._skips.add((build, why))
            self.say(f"builder: not building {build}: {why}")

    # ------------------------------------------------------------ choosing
    def wanted(self) -> list[dict[str, Any]]:
        status = self.channel.read_status() or {}
        controller = status.get("controller") or {}
        # 0.22.0: the controller's own record of this host (it refuses the
        # claims of a host it quarantined).
        found = (controller.get("build_health") or {}).get(self.host)
        self.controller_health = found if isinstance(found, Mapping) else None
        self.declared = [str(h) for h in controller.get("build_hosts_declared") or ()]
        blocked = (controller.get("source_quarantine") or {}).get(self.host)
        self.blocked = dict(blocked) if isinstance(blocked, Mapping) else {}
        engine = (controller.get("engine_backoff") or {}).get(self.host)
        self.engine = dict(engine) if isinstance(engine, Mapping) else {}
        version = controller.get("version")
        self.controller_version = str(version) if version else None
        image = controller.get("builder_image")
        self.controller_image = str(image) if image else None
        seen = (controller.get("build_hosts") or {}).get(self.host)
        self.seen_version = (
            str(seen.get("version") or "") or None
            if isinstance(seen, Mapping)
            else None
        )
        upgrading = seen.get("upgrading") if isinstance(seen, Mapping) else None
        self.seen_upgrading = (
            str(upgrading.get("version") or "") or None
            if isinstance(upgrading, Mapping)
            else None
        )
        self.keep_deployed_symbols(controller.get("symbols_deployed"))
        return list(controller.get("builds_wanted") or ())

    def keep_deployed_symbols(self, found: Any) -> None:
        """0.101.0: keep the symbol files of the images the controller's
        environments run (``controller.symbols_deployed``, build ids) like
        pinned ones, and let go of those no longer run (pruned again past the
        newest ``--symbols-keep``). Nothing without a store or from a
        controller that publishes no list (before 0.101.0); applied when the
        list changes or a build kept new symbols. A store that cannot be
        written is said, never a stop."""
        if self.symbols is None or not isinstance(found, (list, tuple)):
            return
        ids = frozenset(str(item) for item in found)
        if ids == self._symbols_synced:
            return
        try:
            kept, let_go = self.symbols.keep_deployed(ids)
            removed = self.symbols.prune() if let_go else []
        except OSError as error:
            self.say(f"builder: symbols: deployed ids not applied: {error}")
            return
        self._symbols_synced = ids
        if kept or let_go:
            self.say(
                f"builder: symbols: {len(kept)} kept for a deploy, "
                f"{len(let_go)} no longer deployed"
                + (f", {len(removed)} old pruned" if removed else "")
            )

    def check_version(self) -> None:
        """0.33.0: raise :class:`VersionMismatch` when the controller runs
        another Piceli version (after the last :meth:`wanted`); first tell
        the controller this host's version when it last saw another one,
        and write the controller's into :attr:`version_file`. A controller
        that publishes no version (before 0.16) is not checked.

        0.89.0: on a mismatch it is said until the controller records this
        host upgrading from its version (``upgrading``), also when the
        controller last saw this version: the controller then waits for it
        (it restarts on the controller's version) instead of taking it for
        gone."""
        from piceli.gitops.state import build_host_version_request

        wanted = self.controller_version
        mismatch = bool(wanted) and wanted not in ("unknown", self.version)
        # Said when the controller last saw another version from this host,
        # or (a mismatch) has not recorded it upgrading from this one; a host
        # on the same version shows it with its first claim.
        unseen = self.seen_version != self.version
        told = self.seen_upgrading == self.version
        if self._version_sent != self.version and (
            (unseen and self.seen_version is not None) or (mismatch and not told)
        ):
            try:
                self.channel.add_request(
                    *build_host_version_request(self.host, self.version)
                )
                self._version_sent = self.version
            except Exception as error:  # the claim refusal still stands
                self.say(f"builder: could not tell the controller ({error})")
        if not mismatch or wanted is None:
            return
        if self.version_file is not None:
            if write_version_file(self.version_file, wanted):
                self.say(f"builder: wrote {wanted} into {self.version_file}")
        raise VersionMismatch(self.host, self.version, wanted)

    def undeclared(self) -> bool:
        """0.29.0: the controller's composition declares build hosts and not
        this one: it claims nothing (said once, and again when it changes)."""
        if self.declared and self.host not in self.declared:
            if not self._undeclared_said:
                self._undeclared_said = True
                self.say(
                    f"builder: the controller's composition does not declare build "
                    f"host {self.host} (it declares {', '.join(self.declared)}); "
                    "claiming nothing. Declare it in DevBuilds(hosts=[...]) or stop "
                    f"this service (piceli builder uninstall --host {self.host})"
                )
            return True
        if self._undeclared_said:
            self._undeclared_said = False
            self.say(f"builder: build host {self.host} is declared again")
        return False

    def follow_image(self) -> bool:
        """0.33.0: use the controller's builder image when it publishes
        another one (pulled first); ``--image`` keeps its own, said once.
        Whether this host may claim (``False``: the new image is not usable)."""
        wanted = self.controller_image
        if not wanted or wanted == self.image or not self.images:
            return True
        if self.image_pinned or self.switch_image is None:
            if self._image_said != wanted:
                self._image_said = wanted
                self.say(
                    f"builder: --image {self.image} differs from the controller's "
                    f"builder image {wanted}; builds may fail if their Piceli "
                    "versions differ (drop --image to follow the controller)"
                )
            return True
        try:
            container = self.switch_image(wanted)
        except Exception as error:
            if self._image_said != wanted:
                self._image_said = wanted
                self.say(
                    f"builder: cannot use the controller's builder image {wanted} "
                    f"({error}); claiming nothing"
                )
            return False
        self.say(f"builder: builder image {self.image} -> {wanted} (the controller's)")
        self.image, self.container, self._image_said = wanted, container, None
        return True

    def _forget_answered(self, entries: Sequence[Mapping[str, Any]]) -> None:
        """0.22.0: what this host answered stays until the controller drops
        it (its next poll), so it is never built again meanwhile. 0.150.0:
        read on every poll, also while the host is held, and an offer asked
        for at another time is a new one: a build that was dropped and
        offered again while this host was held, or built something else, was
        passed over for good."""
        offers = {str(entry.get("id")): entry.get("requested_at") for entry in entries}
        for known in (self.answered, self.again):
            known &= {
                build
                for build, at in offers.items()
                if self._offers.get(build, at) == at
            }
        self._offers = offers
        self._passed = {k: v for k, v in self._passed.items() if k in self.answered}

    def _pass_over(self, entry: Mapping[str, Any]) -> None:
        """0.150.0: say it when a build this host answered is still offered
        after :data:`ANSWER_SECONDS` (the controller takes an answer within
        its poll). One it handed over stays offered to the others."""
        build = str(entry.get("id"))
        if any(i.get("host") == self.host for i in entry.get("handed_over") or ()):
            self._skip(build, "this host handed it over")
            return
        now = self.clock()
        if now - self._passed.setdefault(build, now) >= ANSWER_SECONDS:
            self._skip(
                build,
                "this host answered it already and the controller still offers "
                "it; piceli gitops cancel, then sync, offers it anew",
            )

    def pick(self) -> dict[str, Any] | None:
        self._serving = False
        entries = self.wanted()
        self._forget_answered(entries)
        self.check_version()  # 0.33.0: never claim on another version
        if not self.follow_image():
            return None
        held = self.controller_health or {}
        if held.get("quarantined"):
            if self._said != held.get("reason"):
                self.say(
                    f"builder: the controller quarantined {self.host} since "
                    f"{held.get('since')}: {held.get('reason')} (piceli gitops "
                    f"release-host {self.host}); claiming no builds"
                )
                self._said = held.get("reason")
            return None
        self._said = None
        if self.undeclared():
            return None
        self._serving = True  # 0.89.0: it may claim: an idle one renews its lease
        if self.held() is not None:  # 0.103.0: nothing new starts while held
            return None
        for entry in entries:
            if entry.get("failed"):
                # a failed build is retried by `piceli gitops sync`
                failure = entry["failed"]
                self._skip(
                    str(entry.get("id")),
                    f"it failed on {failure.get('host')} ({failure.get('reason')}); "
                    "piceli gitops sync offers it again",
                )
                continue
            if entry.get("timed_out") and entry.get("id") not in self.again:
                # 0.146.0: offered once more after a step's time limit.
                self.again.add(str(entry.get("id")))
                self.answered.discard(str(entry.get("id")))
            if str(entry.get("id")) in self.answered:
                self._pass_over(entry)
                continue
            stays = _kept(entry)
            if stays is not None:  # 0.146.0: its cluster Job ends sooner
                self._skip(str(entry.get("id")), f"left to the cluster: {stays}")
                continue
            if entry.get("kind") == "candidate-step":  # 0.99.0
                if entry.get("builder") != self.host:
                    continue
                why = self._undeclared_step(entry) or self._taken_before(entry)
                if why is not None:
                    self._skip(str(entry.get("id")), why)
                    continue
            elif entry.get("kind") in NIX_KINDS:
                if not self._can_publish(entry):
                    continue
                # 0.99.0: a rehearsal only of a release this host's own
                # composition declares as one.
                why = self._undeclared_rehearsal(entry) or self._undeclared_await(entry)
                if why is not None:
                    self._skip(str(entry.get("id")), why)
                    continue
            elif not self.images:
                if not self._skipping_said:
                    self._skipping_said = True
                    self.say(
                        f"builder: {self.host} only publishes NixReleases; "
                        "it leaves every image build to the other build hosts"
                    )
                continue
            if self.engine and entry.get("kind") not in (*NIX_KINDS, "candidate-step"):
                # 0.75.0: its container engine failed to start builds.
                record = self.engine
                self._skip(
                    str(entry.get("id")),
                    f"the container engine of this host could not start "
                    f"{record.get('failures')} build(s) in a row "
                    f"({record.get('reason')}); "
                    + (
                        f"blocked: piceli gitops release-host {self.host} "
                        "lets it try again"
                        if record.get("state") == "blocked"
                        else f"backed off until {record.get('until')}"
                    ),
                )
                continue
            blocked = sorted(set(self.blocked) & set(_commits(entry)))
            if blocked:  # 0.29.0: it could not fetch one of them
                record = self.blocked[blocked[0]] or {}
                until = record.get("until_at") or record.get("until")
                self._skip(
                    str(entry.get("id")),
                    f"this host could not fetch source {blocked[0]} "
                    f"({record.get('reason')}); "
                    + (  # 0.115.0: the block ends by itself
                        f"it tries again at {until}, or piceli gitops "
                        f"release-host {self.host} now"
                        if until
                        else f"piceli gitops release-host {self.host} lets it try again"
                    ),
                )
                continue
            claimed = entry.get("claimed") or {}
            if not claimed or claimed.get("host") == self.host:
                return entry
            self._skip(
                str(entry.get("id")),
                f"claimed by build host {claimed.get('host')} at {claimed.get('at')}",
            )
        return None

    def held(self) -> dict[str, Any] | None:
        """0.103.0: this host's live hold (``piceli dev hold``), or ``None``;
        said once when it starts and when it ends. An unreadable hold is
        none (the engine's own failure shows in the build)."""
        found: dict[str, Any] | None = None
        if self.read_hold is not None:
            try:
                value = self.read_hold()
            except Exception:  # never a reason to stop the loop
                value = None
            found = dict(value) if isinstance(value, Mapping) else None
        if found != self.hold:
            if found is not None:
                self.say(
                    f"builder: {self.host} is held by {found.get('by')} until "
                    f"{found.get('until')}: {found.get('reason')} (piceli dev "
                    "hold); claiming no builds"
                )
            else:
                self.say(f"builder: {self.host} is no longer held; claiming builds")
        self.hold = found
        return found

    def _can_publish(self, entry: Mapping[str, Any]) -> bool:
        """Whether this host publishes ``entry``: it is the release's builder
        and holds the keys of its cache (said once when it does not)."""
        if entry.get("builder") != self.host:
            return False
        if self.publisher is not None and self.publisher.cache_for(entry) is not None:
            return True
        build = str(entry.get("id"))
        if build not in self._refused:
            self._refused.add(build)
            cache = ((entry.get("plan") or {}).get("cache") or {}).get("store_url")
            self.say(
                f"builder: nix release {entry.get('release')} publishes to {cache}; "
                "this host has no keys for it (builder serve --publish "
                "MODULE:ATTR of that NixCache, with its keys in piceli secrets); "
                "not claimed"
            )
        return False

    def _undeclared_await(self, entry: Mapping[str, Any]) -> str | None:
        """0.133.0: why this host refuses the ``nix-await`` or (0.135.0)
        ``nix-back`` ``entry``, or ``None`` (also for any other kind): it logs
        in only to a host that a ``Release(...)`` of its own composition
        publishes, and takes one back only where that says so."""
        if entry.get("kind") not in ("nix-await", "nix-back"):
            return None
        back = entry.get("kind") == "nix-back"
        release = str(entry.get("release") or "")
        host = self.run_hosts.get(release)
        plan = entry.get("plan") or {}
        wait = plan.get("back" if back else "await")
        if (
            host is None
            or not isinstance(wait, Mapping)
            or wait.get("host") != host.name
            or plan.get("name") != str(host.build)
        ):
            return (
                f"this host's composition declares no Release(...) that publishes "
                f"{release} as the controller asks; it reads no host for it"
            )
        if back and (
            release not in self.run_backs
            or getattr(host, "second_key", None) is not None
        ):
            return (
                f"this host's composition does not let a release run take {release} "
                'back (Publish(on_failed_check="rollback"), and no second key)'
            )
        return None

    def _taken_before(self, entry: Mapping[str, Any]) -> str | None:
        """0.135.0: why this host leaves a release run's step that it claimed
        already, before this process: nobody knows how far the command came,
        so it runs again only when a person resumes the run."""
        if (
            entry.get("run")
            and (entry.get("claimed") or {}).get("host") == self.host
            and str(entry.get("id")) not in self._asked_steps
        ):
            return "it was started here before and did not answer; not run twice"
        return None

    def _undeclared_rehearsal(self, entry: Mapping[str, Any]) -> str | None:
        """0.99.0: why this host refuses the ``nix-rehearse`` ``entry``, or
        ``None`` (also for any other kind). Its own composition
        (:attr:`rehearsals`) must declare the release in
        ``Candidate(rehearse=...)``, and the plan must name that release's
        host, the branch it follows and its build: a controller cannot make
        this host move another host's pointer."""
        if entry.get("kind") != "nix-rehearse":
            return None
        release = str(entry.get("release") or "")
        host = self.rehearsals.get(release)
        if host is None:
            return (
                f"this host's composition declares no Candidate(rehearse=...) with "
                f"release {release}; it moves no host's pointer for it"
            )
        plan = entry.get("plan") or {}
        rehearse = plan.get("rehearse") or {}
        branch = getattr(getattr(host, "follow", None), "name", None)
        if (
            not isinstance(rehearse, Mapping)
            or rehearse.get("host") != getattr(host, "name", None)
            or rehearse.get("branch") != branch
            or plan.get("name") != str(getattr(host, "build", ""))
        ):
            return (
                f"the rehearsal of {release} names another host, branch or build "
                f"than this host's composition declares ({getattr(host, 'name', '')}, "
                f"{branch}); refused"
            )
        return None

    def claim(self, entry: Mapping[str, Any]) -> bool:
        """Claim ``entry`` and wait until the controller confirms it (another
        host may win the same poll)."""
        from piceli.gitops.state import build_claim_request

        build = str(entry["id"])
        held = (entry.get("claimed") or {}).get("host") == self.host
        if held and (build in self._openers or not self._wants_seal(entry)):
            self._sealed[build] = entry.get("sealed")
            return True
        recipient = None
        if self._wants_seal(entry):  # 0.26.0: credentials="controller"
            from piceli.dev.nix_inputs import new_recipient

            self._openers[build], recipient = new_recipient()
        proof = (
            self.publisher.proof(entry, self.host, recipient)
            if entry.get("kind") in NIX_KINDS  # 0.99.0: a rehearsal too
            else None
        )
        if entry.get("kind") == "candidate-step" and entry.get("run"):
            self._asked_steps.add(build)  # 0.135.0
        key, body = build_claim_request(build, self.host, proof, recipient)
        self.channel.add_request(key, body)
        deadline = self.clock() + self.claim_wait
        while self.clock() < deadline:
            self.sleep(5.0)
            for current in self.wanted():
                if current.get("id") == entry["id"]:
                    holder = (current.get("claimed") or {}).get("host")
                    if holder == self.host:
                        self._sealed[build] = current.get("sealed")
                        return True
                    if holder:
                        return self._refused_claim(
                            build, key, f"build host {holder} won it"
                        )
                    if self._rejection(key) is not None:
                        return self._refused_claim(build, key, "")
                    break
            else:
                # 0.27.1: said, not silent.
                return self._refused_claim(build, key, "no longer wanted")
        return self._refused_claim(
            build, key, f"the controller did not answer in {self.claim_wait:.0f}s"
        )

    def _rejection(self, key: str) -> str | None:
        """The controller's reason for refusing request ``key``, if it did."""
        try:
            status = self.channel.read_status() or {}
        except Exception:
            return None
        for item in status.get("rejected_requests") or ():
            if isinstance(item, Mapping) and item.get("request") == key:
                return str(item.get("message") or item.get("reason") or "refused")
        return None

    def _refused_claim(self, build: str, key: str, fallback: str) -> bool:
        why = self._rejection(key) or fallback
        self._skip(build, f"claim refused: {why}")
        return False

    @staticmethod
    def _wants_seal(entry: Mapping[str, Any]) -> bool:
        plan = entry.get("plan") or {}
        return (
            entry.get("kind") == "nix-publish"
            and plan.get("credentials") == "controller"
            and bool(plan.get("inputs"))
        )

    def _controller_credential(self, entry: Mapping[str, Any]) -> Any:
        """The controller's Git credential sealed for this build (0.26.0),
        opened with the claim's private key, which is then forgotten;
        ``None`` when none came."""
        from piceli.dev.nix_inputs import seal_aad, unseal

        build = str(entry["id"])
        private = self._openers.pop(build, None)
        sealed = self._sealed.pop(build, None)
        if not self._wants_seal(entry) or private is None:
            return None
        if not isinstance(sealed, Mapping) or "box" not in sealed:
            if isinstance(sealed, Mapping) and sealed.get("error"):
                self.say(f"builder: {sealed['error']}")
            return None
        try:
            found = unseal(private, sealed, seal_aad(build, self.host))
        except ValueError as error:
            self.say(f"builder: {error}")
            return None
        finally:
            del private
        return {
            "hosts": list((entry.get("plan") or {}).get("git_hosts") or ()),
            "username": str(found.get("username") or "git"),
            "token": str(found.get("token") or ""),
        }

    # ------------------------------------------------------------ building
    def quarantined(self) -> dict[str, Any] | None:
        """This host's quarantine (0.22.0), said once when it starts."""
        if self.health is None:
            return None
        try:
            found = self.health.quarantined()
        except Exception:  # an unreadable record never stops the loop
            return self.quarantine
        if found is not None and (self.quarantine or {}).get("reason") != found.get(
            "reason"
        ):
            from piceli.dev.health import describe_quarantine

            self.say(
                f"builder: {describe_quarantine(self.host, found)}; claiming no builds"
            )
        elif found is None and self.quarantine is not None:
            self.say(f"builder: {self.host} is released; claiming builds again")
        self.quarantine = found
        return found

    def _record_health(self, signal: Mapping[str, Any]) -> None:
        if self.health is None:
            return
        try:
            found = self.health.record(signal, "builder-serve")
        except Exception as error:
            self.say(f"builder: the health event was not recorded ({error})")
            return
        self.say(
            f"builder: health event on {self.host}: {signal.get('kind')}"
            + (f" ({signal.get('line')})" if signal.get("line") else "")
        )
        if found is not None:
            self.quarantined()

    def once(self) -> str | None:
        """Build one wanted build, if any; its id. 0.89.0: with nothing to
        claim, a host that may claim renews its lease (:meth:`renew_lease`)."""
        if self.quarantined() is not None:
            return None
        entry = self.pick()
        if entry is None:
            if self._serving:
                self.renew_lease()
            return None
        fallback = entry.get("fallback")
        if not self.claim(entry):
            return None
        if isinstance(fallback, Mapping):  # 0.89.0
            self.say(
                f"builder: {entry.get('id')} builds in the cluster since "
                f"{fallback.get('at')}; {self.host} takes it over (the controller "
                "stops its Job)"
            )
        return self.run(entry)

    def renew_lease(self) -> bool:
        """0.89.0: tell the controller this idle host is live
        (``build-host-lease``), at most once every
        :data:`~piceli.infra.remote_builds.LEASE_SECONDS`; only to a
        controller on this host's version (one that knows the request).
        Whether it was sent; a failure is said once and never stops the loop.

        0.103.0: it carries this host's hold (:attr:`hold`), sent at once
        when it changed since the last lease."""
        from piceli.gitops.state import build_host_lease_request
        from piceli.infra.remote_builds import LEASE_SECONDS

        if self.controller_version != self.version:
            return False
        now = self.clock()
        if (
            self._leased is not None
            and now - self._leased < LEASE_SECONDS
            and self.hold == self._lease_hold
        ):
            return False
        try:
            self.channel.add_request(
                *build_host_lease_request(self.host, self.version, hold=self.hold)
            )
        except Exception as error:
            if not self._lease_said:
                self._lease_said = True
                self.say(f"builder: could not renew the lease of {self.host} ({error})")
            return False
        self._leased, self._lease_said = now, False
        self._lease_hold = self.hold
        return True

    def take_next(self, timeout: float = 1800.0, poll: float = 2.0) -> str | None:
        """0.29.0 (``--once --take-next``): stand by for the next build this
        host may take (one already waiting, or the next one asked for),
        claim it before the in-cluster fallback and build it; its id, or
        ``None`` after ``timeout`` seconds. The standby is renewed while it
        waits and ended when it returns."""
        from piceli.gitops.state import build_standby_request
        from piceli.infra.remote_builds import STANDBY_SECONDS

        deadline = self.clock() + timeout
        renewed = -STANDBY_SECONDS
        said = False
        try:
            while self.clock() < deadline:
                if self.clock() - renewed >= STANDBY_SECONDS / 2:
                    left = min(STANDBY_SECONDS, max(deadline - self.clock(), 1.0))
                    self.channel.add_request(*build_standby_request(self.host, left))
                    renewed = self.clock()
                if self.quarantined() is None:
                    entry = self.pick()
                    if entry is not None and self.claim(entry):
                        return self.run(entry)
                    if not said and not self.undeclared():
                        said = True
                        self.say(
                            f"builder: {self.host} stands by for the next build "
                            f"(at most {timeout:.0f}s); the in-cluster fallback "
                            "waits for it"
                        )
                self.sleep(poll)
            self.say(f"builder: no build to take in {timeout:.0f}s")
            return None
        finally:
            try:
                self.channel.add_request(*build_standby_request(self.host, 0))
            except Exception:  # the standby expires by itself
                pass

    def _undeclared_step(self, entry: Mapping[str, Any]) -> str | None:
        """0.99.0: why this host refuses the ``candidate-step`` ``entry``, or
        ``None``: its own composition must declare the step, on this host,
        to the same branch, source and URL."""
        from piceli.infra.candidate_step_runner import refusal

        return refusal(
            entry, self.candidate_steps.get(str(entry.get("step") or "")), self.host
        )

    def run(self, entry: Mapping[str, Any]) -> str:
        """Build (or publish) the claimed ``entry`` and answer; its id."""
        if entry.get("kind") == "nix-publish":
            return self.release(entry)
        if entry.get("kind") == "nix-rehearse":  # 0.99.0
            return self.rehearse(entry)
        if entry.get("kind") == "nix-await":  # 0.133.0
            return self.await_host(entry)
        if entry.get("kind") == "nix-back":  # 0.135.0
            return self.take_back(entry)
        if entry.get("kind") == "candidate-step":  # 0.99.0
            return self.candidate_step(entry)
        build = str(entry["id"])
        self.say(f"builder: building {', '.join(entry.get('images') or ())} ({build})")
        began = self.clock()
        tail: deque[str] = deque(maxlen=TAIL_LINES)
        self.signals = []
        self.steps = []
        self.steps_started_at = None
        self.facts = {}
        self.step_lines = StepLines(self.clock)
        self.repaired = {}
        self.symbol_ids = []
        self._progress = self._reporter(build, tail)
        self.building = build  # 0.103.0: its container's label
        if self.ledger is not None:  # 0.145.0: returns at once
            from piceli.dev.ledger import LedgerJob, build_job

            job = build_job(self.host, entry)
            self._entry = LedgerJob(self.ledger(self.image), job, self.say).enter()
        try:
            # 0.70.0: the claim is renewed on a timer, not only by log lines.
            with self._progress.alive():
                images = self.build(entry, tail)
            self._leave_ledger("passed")
        except builds.Cancelled:
            self._leave_ledger("cancelled")
            self._stopped(build, began)
            return build
        except BuildFailed as error:
            from piceli.dev.pod import health_signal
            from piceli.gitops.state import build_failed_request

            self._leave_ledger("cancelled" if error.early else "failed")

            text = failing_output((error.tail or "\n".join(tail)).splitlines())
            stage = self._progress.current if self._progress is not None else None
            # 0.100.0: a scan failure says why (the status and journal too).
            why = scan_reason((error.tail or "\n".join(tail)).splitlines())
            reason = f"{error}: {why}" if why else str(error)
            self.channel.add_request(
                *build_failed_request(
                    build, self.host, reason, text,
                    early=error.early, source=error.source,
                    stage=stage,  # 0.41.0: fetch, build or push
                    cause=error.cause,  # 0.75.0: engine or source
                    # 0.76.0: the steps that ran (none before the first)
                    steps=() if error.early else self.steps,
                    # 0.142.0: for the build's trace (OpenTelemetry)
                    started_at=_iso(began),
                    finished_at=_iso(self.clock()),
                    steps_started_at=None if error.early else self.steps_started_at,
                    facts=None if error.early else self.facts,  # 0.143.0
                )
            )  # fmt: skip
            self.answered.add(build)
            self.say(
                f"builder: {build} failed: {reason}"
                + (
                    f" (cause: {_CAUSE_TEXT.get(error.cause or '', error.cause)}); "
                    "handed to another host or the in-cluster fallback"
                    if error.early
                    else ""
                )
            )
            signal = (
                self.signals[0] if self.signals else health_signal(text.splitlines())
            )
            if signal is not None:
                self._record_health(signal)
            return build
        finally:
            self.building = None
            self._leave_ledger("ended")  # any other error; else already left
        from piceli.gitops.state import built_request
        from piceli.infra import provenance

        receipt: dict[str, Any] = {
            "host": self.host,
            "image": self.image,
            "started_at": _iso(began),
            "finished_at": _iso(self.clock()),
            "seconds": round(self.clock() - began, 3),
            "platforms": list(entry.get("platforms") or ()),
            "commits": _commits(entry),
        }
        if self.steps_started_at:  # 0.142.0: what `start_seconds` counts from
            receipt["steps_started_at"] = self.steps_started_at
        receipt.update(self.facts)  # 0.143.0: its cache check, the host's load
        if self.toolchains:  # 0.22: what the build installed, for provenance
            receipt["toolchains"] = dict(self.toolchains)
        if self.symbol_ids:  # 0.101.0: kept in the provenance, pinned on deploy
            receipt["symbols"] = list(self.symbol_ids)
        if _nodes(entry):
            receipt["delivery"] = "nodes"
        if self.repaired:  # 0.71.0: a corrupt mirror re-cloned on the way
            receipt["source"] = {"repaired": dict(self.repaired)}
        # 0.22: a passed build that met a corrupt cache still counts.
        cached = [s for s in self.signals if s["kind"].startswith("cache-")]
        if cached:
            receipt["health"] = cached
            self._record_health(cached[0])
        record = provenance.from_receipt(receipt, self.host)
        referrers = self.attach(entry, images, record)
        if referrers:
            receipt["referrers"] = referrers
        self.channel.add_request(
            *built_request(build, self.host, images, receipt, self.steps)
        )
        self.answered.add(build)
        self.say(f"builder: {build} delivered in {receipt['seconds']:.0f}s")
        return build

    def _reporter(self, build: str, tail: deque[str]) -> builds.Progress:
        """Progress reports of ``build`` (0.26.0): its stage, its log tail."""
        return builds.Progress(
            self.channel, build, self.host, clock=self.clock, tail=lambda: tail
        )

    def _watched(self) -> Any:
        """0.142.0: around a build container: it is stopped soon after the
        controller no longer wants its build, not at the next stage."""
        stop = getattr(self.container, "stop", None)
        if self._progress is None or stop is None:
            return contextlib.nullcontext()
        progress = self._progress

        def stop_it(attempt: int) -> None:
            if attempt == 0:
                self.say(f"builder: {progress.build} is no longer wanted; stopping it")
            stop(attempt)

        return progress.watch(stop_it, self.cancel_poll)

    def _stopped(self, build: str, began: float) -> None:
        """The build is no longer wanted and stopped: tell the controller when
        (0.142.0) and what it had done (0.143.0), for its trace; a report that
        fails changes nothing."""
        from piceli.gitops.state import build_stopped_request
        from piceli.infra.pipelines import _iso_ms
        from piceli.infra.remote_builds import MAX_STEPS

        started = self.steps_started_at
        if started is None and self.step_lines.began is not None:
            started = _iso_ms(self.step_lines.began)

        self.answered.add(build)
        self.say(f"builder: {build} was cancelled; stopped")
        try:
            self.channel.add_request(
                *build_stopped_request(
                    build,
                    self.host,
                    started_at=_iso(began),
                    stopped_at=_iso(self.clock()),
                    stage=self._progress.current if self._progress else None,
                    # Its receipt's steps when it had ended, else its lines'.
                    steps=self.steps or self.step_lines.stopped(MAX_STEPS),
                    steps_started_at=started,
                    facts=self.facts,
                )
            )
        except Exception:
            pass

    def _leave_ledger(self, state: str) -> None:
        """0.145.0: the build in hand ended: so does its ledger entry, whose
        facts go with the answer (``facts``)."""
        from piceli.dev.ledger import measured_of

        entry, self._entry = self._entry, None
        if entry is None:
            return
        found = entry.leave(measured_of(self.facts), state)
        if found:
            self.facts = {**self.facts, "ledger": found}

    def _stage(self, name: str) -> None:
        if self._progress is not None:
            self._progress.stage(name)

    def _report(self) -> None:
        if self._progress is not None:
            self._progress.report()

    def release(self, entry: Mapping[str, Any]) -> str:
        """Fetch, check the tag, build and publish a NixRelease (0.25.0);
        answer ``nix-published`` or ``build-failed`` with the output's tail.
        0.151.1: the checkout is this release's own until it ends."""
        with contextlib.ExitStack() as taken:
            return self._release(entry, taken)

    def _release(self, entry: Mapping[str, Any], taken: contextlib.ExitStack) -> str:
        from piceli.gitops.state import nix_published_request
        from piceli.infra import nix_releases

        build = str(entry["id"])
        plan = entry.get("plan") or {}
        self.say(
            f"builder: publishing {entry.get('release')} {plan.get('tag')} ({build})"
        )
        tail: deque[str] = deque(maxlen=TAIL_CHARS_LINES)
        marks: dict[str, tuple[float, float]] = {}

        def line(text: str) -> None:
            tail.append(text)
            self.say(text)
            self._report()

        self._progress = self._reporter(build, tail)

        @contextlib.contextmanager
        def stage(name: str) -> Any:
            self._stage(name)  # 0.26.0: reported; a cancelled build stops
            began = self.clock()
            try:
                yield
            finally:
                marks[name] = (began, self.clock())

        began = self.clock()
        try:
            nix_releases.check_plan(plan)
            source, commit = next(iter(sorted((entry.get("commits") or {}).items())))
            url = str((entry.get("urls") or {}).get(source) or "")
            if not url or commit != plan["commit"]:
                raise BuildFailed("the publish names no source at the plan's commit")
            checkout = taken.enter_context(
                own_checkout(
                    self.root / "checkouts", f"{source}-{_slug(url)}", "release"
                )
            )
            with stage("fetch"):
                repaired = export_source(
                    url, commit, checkout, self.root / "git", self.git
                )
                if repaired is not None:
                    what = (
                        f"the checkout of source {source} could not be made readable"
                        if repaired.get("check") == "readable"
                        else f"the mirror of source {source} was corrupt"
                    )
                    line(f"builder: {what} ({repaired['error']}); re-cloned it")
                pointed = (
                    nix_releases.tag_commit(
                        url, str(plan["tag"]), self.root / "git", self.git
                    )
                    if plan.get("tag")
                    else commit  # 0.26.0: a branch's commit, or a commit alone
                )
                on_branch = not plan.get("branch") or builds.branch_contains(
                    url, str(plan["branch"]), commit, self.root / "git", self.git
                )
            if pointed != commit:
                raise BuildFailed(
                    f"tag {plan['tag']} of {source} points at "
                    f"{(pointed or 'nothing')[:12]}, not {commit[:12]}"
                )
            if not on_branch:
                raise BuildFailed(
                    f"commit {commit[:12]} is not on branch {plan['branch']} of {source}"
                )
            controller = self._controller_credential(entry)
            done = self.publisher.publish(
                entry, checkout, line, stage, controller=controller
            )
            controller = None
        except builds.Cancelled:
            self.answered.add(build)
            self.say(f"builder: {build} was cancelled; stopped")
            return build
        except Exception as error:  # every refusal answers, with its tail
            self._publish_failed(build, error, tail)
            return build
        receipt = {
            "host": self.host,
            "started_at": _iso(began),
            "finished_at": _iso(self.clock()),
            "seconds": round(self.clock() - began, 3),
            "stages": nix_releases.receipt_stages(marks),
        }
        self.channel.add_request(
            *nix_published_request(
                build, self.host, done["manifest"], done["pointers"], receipt
            )
        )
        self.answered.add(build)
        self.say(f"builder: {build} published in {receipt['seconds']:.0f}s")
        return build

    def rehearse(self, entry: Mapping[str, Any]) -> str:
        """0.99.0: rehearse a candidate's prebuilt release on its rehearsal
        host: check the prebuild in the cache, sign and upload the host's
        branch pointer to it, then read the host's status (every
        :attr:`rehearse_poll` seconds, as ``piceli host wait``) until it runs
        the commit with its checks passed, fails it, or the plan's timeout.
        Answers ``nix-rehearsed``; a failure before the wait (a missing
        prebuild, an upload) answers ``build-failed``, as a publish does."""
        import contextlib

        from piceli.gitops.state import nix_rehearsed_request
        from piceli.infra import nix_releases

        build = str(entry["id"])
        plan = entry.get("plan") or {}
        found_rehearse = plan.get("rehearse")
        rehearse = found_rehearse if isinstance(found_rehearse, Mapping) else {}
        self.say(
            f"builder: rehearsing {entry.get('release')} "
            f"{str(plan.get('commit'))[:12]} on {rehearse.get('host')} ({build})"
        )
        tail: deque[str] = deque(maxlen=TAIL_CHARS_LINES)

        def line(text: str) -> None:
            tail.append(text)
            self.say(text)
            self._report()

        @contextlib.contextmanager
        def stage(name: str) -> Any:
            self._stage(name)  # reported; a cancelled rehearsal stops
            yield

        self._progress = self._reporter(build, tail)
        # The claim stays live through a long wait: a report at least every
        # KEEPALIVE_SECONDS (an entry's claim lapses after 10 silent minutes).
        with self._progress.alive():
            try:
                nix_releases.check_plan(plan)
                why = self._undeclared_rehearsal(entry)
                if why is not None:
                    from piceli.dev.model import DevError

                    raise DevError("nix-rehearsal-undeclared", why)
                host = self.rehearsals[str(entry.get("release"))]
                pointer = self.publisher.rehearse(entry, line, stage)
            except builds.Cancelled:
                self.answered.add(build)
                self.say(f"builder: {build} was cancelled; stopped")
                return build
            except Exception as error:  # every refusal answers, with its tail
                self._publish_failed(build, error, tail)
                return build
            try:
                with stage("wait"):
                    found = self._await_rehearsal(
                        host, str(plan["commit"]), str(pointer["published_at"]),
                        float(rehearse.get("timeout") or REHEARSE_TIMEOUT_SECONDS),
                        line,
                    )  # fmt: skip
            except builds.Cancelled:
                self.answered.add(build)
                self.say(f"builder: {build} was cancelled; stopped")
                return build
        self.channel.add_request(
            *nix_rehearsed_request(
                build, self.host, found["outcome"], reason=found.get("reason"),
                message=found.get("message"), attempt=found.get("attempt"),
                published_at=str(pointer["published_at"]),
                waited_seconds=found.get("waited_seconds"),
            )
        )  # fmt: skip
        self.answered.add(build)
        self.say(
            f"builder: {build} rehearsal {found['outcome']}"
            + (f" ({found['reason']})" if found.get("reason") else "")
        )
        return build

    def await_host(self, entry: Mapping[str, Any]) -> str:
        """0.133.0: read the report of a host a release run published, until
        it runs the release's system with its checks passed, failed it, waits
        for its second signature, or the plan's (short) timeout: the
        controller asks again. Nothing is built, signed or written. Answers
        ``nix-awaited``."""
        from piceli.gitops.state import nix_awaited_request

        build = str(entry["id"])
        plan = entry.get("plan") or {}
        self.say(f"builder: reading the report of {entry.get('release')} ({build})")
        tail: deque[str] = deque(maxlen=TAIL_CHARS_LINES)

        def line(text: str) -> None:
            tail.append(text)
            self.say(text)
            self._report()

        self._progress = self._reporter(build, tail)
        with self._progress.alive():
            try:
                why = self._undeclared_await(entry)
                if why is not None:
                    raise BuildFailed(why)
                self._stage("wait")
                wait = plan["await"]
                found = self._await_rehearsal(
                    self.run_hosts[str(entry.get("release"))],
                    str(plan["commit"]), str(wait["published_at"]),
                    min(float(wait["timeout"]), REHEARSE_TIMEOUT_SECONDS), line,
                    store_path=str(wait["store_path"]),
                )  # fmt: skip
            except builds.Cancelled:
                self.answered.add(build)
                self.say(f"builder: {build} was cancelled; stopped")
                return build
            except Exception as error:  # every refusal answers, with its tail
                self._publish_failed(build, error, tail)
                return build
        self.channel.add_request(
            *nix_awaited_request(
                build, self.host, found["outcome"], reason=found.get("reason"),
                message=found.get("message"), attempt=found.get("attempt"),
                published_at=str(wait["published_at"]),
                waited_seconds=found.get("waited_seconds"),
                store_path=found.get("store_path"),
            )
        )  # fmt: skip
        self.answered.add(build)
        self.say(f"builder: {build} report read: {found['outcome']}")
        return build

    def candidate_step(self, entry: Mapping[str, Any]) -> str:
        """0.99.0: run a candidate's step as this host's own composition
        declares it (:func:`piceli.infra.candidate_step_runner.run_step`):
        fetch the source at the entry's head, run the command, commit and
        push its records; answer ``candidate-step-done``. A failure before
        the command (the source, a secret, the push credential) answers
        ``build-failed``."""
        from piceli.gitops.state import candidate_step_done_request
        from piceli.infra.candidate_step_runner import (
            load_push_credential,
            load_secrets,
            run_step,
        )

        build = str(entry["id"])
        tail: deque[str] = deque(maxlen=TAIL_CHARS_LINES)

        def line(text: str) -> None:
            tail.append(text)
            self.say(text)
            self._report()

        self.say(f"builder: candidate step {entry.get('label') or build} ({build})")
        self._progress = self._reporter(build, tail)
        # The claim stays live through the command; 0.151.1: the checkout is
        # this step's own until it ends.
        with self._progress.alive(), contextlib.ExitStack() as taken:
            try:
                why = self._undeclared_step(entry)
                if why is not None:
                    raise BuildFailed(why)
                own = self.candidate_steps[str(entry["step"])]
                source, head = next(iter(sorted((entry.get("commits") or {}).items())))
                url = own.url or str((entry.get("urls") or {}).get(source) or "")
                checkout = taken.enter_context(
                    own_checkout(self.root / "checkouts", f"step-{source}-{_slug(url)}")
                )
                self._stage("fetch")
                export_source(url, head, checkout, self.root / "git", self.git)
                secrets = load_secrets(own.step.secrets)
                # 0.135.0: a release run's step may commit nothing
                push = load_push_credential(own.step.push) if own.step.records else None
                self._stage("build")
                answer = run_step(
                    entry, own.step, checkout=checkout, git=self.git,
                    secrets=secrets, push_credential=push, clock=self.clock,
                    say=line, branch=own.branch, source_records=own.records,
                    named=str(entry["step"]) if entry.get("run") else None,
                )  # fmt: skip
                secrets = push = {}  # forgotten
            except builds.Cancelled:
                self.answered.add(build)
                self.say(f"builder: {build} was cancelled; stopped")
                return build
            except Exception as error:  # every refusal answers, with its tail
                self._publish_failed(build, error, tail)
                return build
        self.channel.add_request(*candidate_step_done_request(build, self.host, answer))
        self.answered.add(build)
        self.say(
            f"builder: {build} step {entry.get('step')} {answer['outcome']}"
            + (f" ({answer['reason']})" if answer.get("reason") else "")
        )
        return build

    def take_back(self, entry: Mapping[str, Any]) -> str:
        """0.135.0: take a host whose release failed its check back to the
        system it ran before, with its agent's own ``rollback`` (``piceli
        host rollback``): the agent switches, runs the host's checks and
        holds it there. Only from exactly the released system, and only to
        exactly the system the approved plan names. Answers ``nix-awaited``:
        ``passed`` (it runs that system), ``failed`` (it cannot, or the
        switch failed) or ``timeout`` (not reached: the controller asks
        again)."""
        from piceli.gitops.state import nix_awaited_request

        build = str(entry["id"])
        self.say(f"builder: taking {entry.get('release')} back ({build})")
        tail: deque[str] = deque(maxlen=TAIL_CHARS_LINES)
        self._progress = self._reporter(build, tail)
        with self._progress.alive():
            try:
                why = self._undeclared_await(entry)
                if why is not None:
                    raise BuildFailed(why)
                self._stage("wait")
                back = entry["plan"]["back"]
                outcome, reason, message, runs = self._back(
                    self.run_hosts[str(entry.get("release"))],
                    str(back["store_path"]), str(back["to"]),
                )  # fmt: skip
            except builds.Cancelled:
                self.answered.add(build)
                self.say(f"builder: {build} was cancelled; stopped")
                return build
            except Exception as error:  # every refusal answers, with its tail
                self._publish_failed(build, error, tail)
                return build
        self.channel.add_request(
            *nix_awaited_request(
                build, self.host, outcome, reason=reason, message=message,
                store_path=runs,
            )
        )  # fmt: skip
        self.answered.add(build)
        self.say(
            f"builder: {build} back: {outcome}" + (f" ({reason})" if reason else "")
        )
        return build

    def _back(
        self, host: Any, current: str, to: str
    ) -> tuple[str, str | None, str | None, str | None]:
        """``(outcome, reason, message, the system it runs)``."""
        read = self.host_status or host_status_reader(())

        def path(value: Any) -> str | None:
            found = value.get("store_path") if isinstance(value, Mapping) else None
            return str(found) if found else None

        try:
            status = dict(read(host) or {})
        except Exception as error:  # unreachable for now: asked again
            message = f"{host.name}: {error}"[:300]
            return "timeout", "nix-rehearsal-unreachable", message, None
        runs = path(status.get("current"))
        if runs == to:
            return "passed", None, None, runs  # an earlier try did it
        if runs != current:
            why = f"{host.name} runs another system than the release: {runs}"
            return "failed", "host-rollback-unavailable", why, runs
        if path(status.get("previous")) != to:
            why = (
                f"the previous system of {host.name} is "
                f"{path(status.get('previous')) or 'not recorded'}, not {to}"
            )
            return "failed", "host-rollback-unavailable", why, runs
        try:
            result = dict((self.host_back or host_back_runner(()))(host) or {})
        except Exception as error:
            code = str(getattr(error, "code", None) or "host-unreachable")
            broken = code in ("host-unreachable", "host-ssh-failed")
            # The session may have ended after the switch: the next try reads.
            return (
                "timeout" if broken else "failed",
                "nix-rehearsal-unreachable" if broken else code,
                f"{host.name}: {error}"[:300],
                None,
            )
        runs = path(result.get("current"))
        if result.get("state") == "rolled-back" and runs == to:
            return "passed", None, None, runs
        reason = str(result.get("reason") or "host-rollback-failed")
        return "failed", reason, f"{host.name}: rollback {result.get('state')}", runs

    def _await_rehearsal(
        self,
        host: Any,
        commit: str,
        published_at: str,
        timeout: float,
        say: Callable[[str], None],
        *,
        store_path: str | None = None,
    ) -> dict[str, Any]:
        """0.99.0: wait for ``host`` to deploy ``commit`` (the publication at
        ``published_at`` or later), as ``piceli host wait`` judges it
        (:func:`piceli.hosts.remote.outcome`). ``{outcome, reason, message,
        attempt, waited_seconds}``. ``store_path`` (0.133.0, a release run):
        only that very system counts as deployed, and a host that waits for
        its second signature ends the wait (``unsigned``).

        :raises Cancelled: the controller no longer wants the rehearsal."""
        from piceli.hosts.remote import matches, outcome, unsigned

        read = self.host_status or host_status_reader(())
        started = self.clock()
        asked = started
        last_error: str | None = None
        last_message: str | None = None
        while True:
            try:
                status = dict(read(host) or {})
                last_error = None
            except Exception as error:  # unreachable for now: read again
                code = str(getattr(error, "code", None) or "host-unreachable")
                if code != last_error:
                    say(f"  cannot read the status of {host.name}: {error} [{code}]")
                status, last_error = {}, code
                last_message = str(error)[:200]
            state, reason = (
                outcome(status, commit, published_at) if status else ("waiting", None)
            )
            attempt = status.get("last_attempt")
            attempt = attempt if matches(attempt, commit) else None
            waited = round(self.clock() - started, 1)
            self._report()
            runs = (status.get("current") or {}).get("store_path")
            if store_path is not None and state != "failed":
                if unsigned(status, commit):
                    return {"outcome": "unsigned",
                            "reason": "host-second-signature-missing",
                            "message": f"{host.name} waits for its second signature",
                            "attempt": None, "waited_seconds": waited}  # fmt: skip
                if state == "deployed" and runs != store_path:
                    state = "waiting"  # the commit, built or published before
            if state == "deployed":
                say(f"  {host.name} runs {commit[:12]} with its checks passed")
                return {"outcome": "passed", "reason": None, "message": None,
                        "attempt": attempt, "waited_seconds": waited,
                        "store_path": runs}  # fmt: skip
            if state == "failed":
                say(f"  {host.name} did not deploy {commit[:12]}: {reason}")
                return {"outcome": "failed", "reason": reason,
                        "message": f"{host.name} did not deploy {commit[:12]}",
                        "attempt": attempt, "waited_seconds": waited}  # fmt: skip
            if self.clock() - started >= timeout:
                if last_error is not None:
                    return {"outcome": "timeout",
                            "reason": "nix-rehearsal-unreachable",
                            "message": f"{host.name}: {last_message}"[:300],
                            "attempt": attempt, "waited_seconds": waited}  # fmt: skip
                return {"outcome": "timeout", "reason": "nix-rehearsal-timeout",
                        "message": f"{host.name} did not run {commit[:12]} "
                                   f"after {timeout:.0f}s",
                        "attempt": attempt, "waited_seconds": waited}  # fmt: skip
            if (
                self._progress is not None
                and self.clock() - asked >= _REHEARSE_CANCEL_SECONDS
            ):
                asked = self.clock()
                if not self._progress.wanted():
                    raise builds.Cancelled(str(self._progress.build))
            self.sleep(self.rehearse_poll)

    def _publish_failed(
        self, build: str, error: Exception, tail: Sequence[str]
    ) -> None:
        """0.99.0: answer ``build-failed`` for a NixRelease build that raised
        (its registered code, else a short text), with the output's tail."""
        from piceli.errors import ERRORS
        from piceli.gitops.state import build_failed_request

        code = getattr(error, "code", None)
        reason = (
            f"{code}: {error}" if isinstance(code, str) and code in ERRORS else
            str(error) if isinstance(error, BuildFailed | ValueError) else
            f"the publish failed ({type(error).__name__})"
        )  # fmt: skip
        at = self._progress.current if self._progress is not None else None
        self.channel.add_request(
            *build_failed_request(build, self.host, reason, "\n".join(tail), stage=at)
        )
        self.answered.add(build)
        self.say(f"builder: {build} failed: {reason}")

    def attach(
        self,
        entry: Mapping[str, Any],
        images: Mapping[str, Mapping[str, Any]],
        record: Mapping[str, Any],
    ) -> dict[str, str]:
        """Push each image's provenance as an OCI referrer (0.22.0); the
        referrer digest of each image the registry took."""
        if self.attest is None or _nodes(entry):
            return {}  # node deliveries have no registry to attach to
        from piceli.infra import provenance

        found: dict[str, str] = {}
        for name, image in sorted(images.items()):
            pull_ref = str(image.get("pull_ref") or "")
            digest = str(image.get("manifest_digest") or "")
            repository = pull_ref.split("@", 1)[0].split("/", 1)[-1]
            body = provenance.statement(repository, digest, record)
            try:
                result = self.attest(repository, digest, body) or {}
            except Exception as error:  # never fails the delivery
                result = {"state": "skipped", "reason": type(error).__name__}
            if result.get("state") == "attached" and result.get("digest"):
                found[name] = str(result["digest"])
            else:
                self.say(
                    f"builder: provenance of {name} not attached "
                    f"({result.get('reason') or 'refused'})"
                )
        return found

    def build(self, entry: Mapping[str, Any], tail: deque[str]) -> dict[str, Any]:
        from piceli.artifacts.cluster_build import RECEIPT_MARKER, decode_receipt
        from piceli.infra.remote_builds import build_facts
        from piceli.tempfiles import temporary_directory

        urls = dict(entry.get("urls") or {})
        # 0.151.1: the checkouts are this build's own until it ends.
        with (
            temporary_directory("builder") as scratch,
            contextlib.ExitStack() as taken,
        ):
            out = Path(scratch) / "out"
            out.mkdir(parents=True)
            os.chmod(out, 0o777)  # the image's user writes here
            sources: dict[str, Path] = {}
            self._stage("fetch")
            for name, commit in sorted(_commits(entry).items()):
                url = urls.get(name)
                if not url:
                    raise BuildFailed(
                        f"no URL for source {name}", early=True, source=name
                    )
                self.say(f"builder: source {name} at {commit[:12]}")
                checkout = taken.enter_context(
                    own_checkout(self.root / "checkouts", f"{name}-{_slug(url)}")
                )
                try:
                    repaired, problem = export_verified(
                        url, commit, checkout, self.root / "git", name, self.git
                    )
                except BuildFailed as error:  # 0.29.0: before the first command
                    raise BuildFailed(
                        str(error), error.tail, early=True, source=name
                    ) from None
                if repaired is not None:
                    self.repaired[name] = repaired
                    what = {
                        "identity": f"source {name} did not verify on the host",
                        "readable": f"the checkout of source {name} could not "
                        "be made readable",
                    }.get(
                        str(repaired.get("check")),
                        f"the mirror of source {name} was corrupt",
                    )
                    said = f"builder: {what} ({repaired['error']}); re-cloned it"
                    tail.append(said)
                    self.say(said)
                if problem is not None:
                    # 0.79.0: still refused after a fresh clone; the build
                    # decides, and its log already says why.
                    said = (
                        f"builder: source {name} does not verify on the host "
                        f"({problem})"
                    )
                    tail.append(said)
                    self.say(said)
                sources[name] = checkout
            receipt_line: list[str] = []

            from piceli.dev.pod import health_signal
            from piceli.infra.pipelines import PLATFORM_MARKER

            # 0.114.0: the early platform is pushed beside the build.
            wanted_early = early_platform(entry)
            early = (
                _EarlyPush(self, entry, wanted_early, out)
                if wanted_early is not None and self.push is not None
                else None
            )

            def line(text: str) -> None:
                if text.startswith(RECEIPT_MARKER):
                    receipt_line.append(text)
                    return
                if text.startswith(PLATFORM_MARKER):
                    if early is not None:
                        early.seen(text)
                    return
                stopping = self._progress is not None and bool(self._progress.dropped)
                if self._progress is not None:
                    self._progress.heard()  # 0.150.0: also a step's start or end
                if self.step_lines.take(text, stopping=stopping):  # 0.143.0
                    return
                tail.append(text)
                self.say(text)
                self._report()
                signal = health_signal((text,)) if len(self.signals) < 8 else None
                if signal is not None and all(
                    item["kind"] != signal["kind"] for item in self.signals
                ):
                    self.signals.append(signal)

            self._stage("build")
            try:
                if self.cache_ready is not None:
                    self.cache_ready(self.image, line)  # 0.137.0
                with self._watched():
                    code = self.container(
                        job_argv(entry, self.platform_slots(entry)), sources, out, line
                    )
            finally:
                if early is not None:
                    early.wait()  # its archives live in the scratch directory
            if self._progress is not None and self._progress.dropped:
                raise builds.Cancelled(str(entry["id"]))  # 0.142.0: we stopped it
            if code == ENGINE_FAILED and not receipt_line:
                # 0.29.0: the engine could not start the build on this host.
                raise BuildFailed(
                    f"the container engine could not start the build (exit {code})",
                    "\n".join(tail),
                    early=True,
                    cause="engine",  # 0.75.0: no source is to blame
                )
            if code != 0 or not receipt_line:
                # 0.76.0: a failed build's last line lists the steps that ran.
                self.steps = _failed_steps(receipt_line[-1:])
                self.steps_started_at = _steps_start(receipt_line[-1:])
                self.facts = _failed_facts(receipt_line[-1:])
                raise BuildFailed(f"the build exited {code}", "\n".join(tail))
            receipt = decode_receipt(receipt_line[-1][len(RECEIPT_MARKER) :])
            self.toolchains = dict(receipt.get("toolchains") or {})
            self.steps = _receipt_steps(receipt, entry)
            self.facts = build_facts(receipt)
            self.steps_started_at = str(receipt.get("steps_started_at") or "") or None
            if early is not None and early.error is not None:
                raise early.error  # 0.114.0: a failed early push fails the build
            self._keep_symbols(entry, out)
            self._stage("push")
            return self.deliver(
                entry, receipt, out, pushed=early.pushed if early is not None else None
            )

    def platform_slots(self, entry: Mapping[str, Any]) -> int:
        """0.114.0: how many platforms of the wanted build ``entry`` build at
        once: as many as the host has free slots (:attr:`free_slots`), at
        most its platforms, at least one. A build of several platforms at
        once uses that many slots; it takes only the free ones, so the
        development runs already running keep theirs (a run that starts
        later is not refused: the slots are read, not reserved). A host
        whose slots cannot be read builds one platform at a time."""
        platforms = len(entry.get("platforms") or ())
        if platforms < 2 or entry.get("kind") != "spec" or self.free_slots is None:
            return 1
        try:
            free = int(self.free_slots())
        except Exception as error:  # never fails the build: one at a time
            self.say(
                f"builder: free slots unknown ({type(error).__name__}); "
                "one platform at a time"
            )
            return 1
        parallel = max(1, min(platforms, free))
        if parallel > 1:
            self.say(
                f"builder: {parallel} of {platforms} platforms at once "
                f"({free} free slot(s))"
            )
        return parallel

    def _keep_symbols(self, entry: Mapping[str, Any], out: Path) -> None:
        """0.100.0: keep the symbol files the build wrote (``[output] symbols``,
        ``<platform>/<spec>/symbols/<id>.debug``) in the store, by build id,
        recording the build as their reference. A store that cannot be
        written is said, never a failed build. 0.101.0: their ids go with the
        answer (:attr:`symbol_ids`)."""
        from piceli.artifacts.symbol_store import BUILD_ID

        directories = sorted(out.glob("*/*/symbols"))
        self.symbol_ids = sorted(
            {
                path.stem
                for directory in directories
                for path in directory.glob("*.debug")
                if BUILD_ID.fullmatch(path.stem)
            }
        )
        if self.symbols is None:
            return
        added = existing = 0
        try:
            for directory in directories:
                scan = self.symbols.index_directory(directory, f"build:{entry['id']}")
                added += len(scan.added)
                existing += len(scan.existing)
            removed = self.symbols.prune() if added else []
        except OSError as error:
            self.say(f"builder: symbols not kept: {error}")
            return
        if added:  # 0.101.0: apply the deployed ids again on the next read
            self._symbols_synced = None
        if added or existing:
            self.say(
                f"builder: symbols kept: {added} new, {existing} already kept"
                + (f", {len(removed)} old pruned" if removed else "")
            )

    def push_platform(
        self,
        entry: Mapping[str, Any],
        platform: str,
        images: Mapping[str, Mapping[str, Any]],
        out: Path,
        pushed: dict[str, str],
    ) -> dict[str, str]:
        """0.114.0: push the archives of one built ``platform`` (its
        ``PICELI-PLATFORM-BUILT`` line's ``images``) while the other
        platforms still build, then send ``build-platform`` with each
        image's pull reference (``<registry>/<repository>@<manifest
        digest>``). Each pushed archive's pull reference goes into
        ``pushed`` (by its path in the receipt), so :meth:`deliver` does
        not push it again. A failed push raises, as in :meth:`deliver`."""
        from piceli.gitops.state import build_platform_request

        if self.push is None:
            raise BuildFailed("this host has no registry to push to")
        keys = {name: dict(item) for name, item in (entry.get("keys") or {}).items()}
        by_repository = {str(item["repository"]): name for name, item in keys.items()}
        refs: dict[str, str] = {}
        for archive in images.values():
            name = by_repository.get(str(archive.get("repository")))
            if name is None:
                continue  # an image of the spec this build was not asked for
            self.say(f"builder: pushing {name} for {platform} (built first)")
            pull_ref = self.push(
                str(archive["image_id"]),
                str(archive["repository"]),
                out / str(archive["archive"]),
            )
            pushed[str(archive["archive"])] = pull_ref
            refs[name] = pull_ref
        missing = sorted(set(keys) - set(refs))
        if missing:
            raise BuildFailed(
                f"the build made no image {', '.join(missing)} for {platform}"
            )
        self.channel.add_request(
            *build_platform_request(
                build=str(entry["id"]),
                host=self.host,
                platform=platform,
                images=refs,
                at=self.clock(),
            )
        )
        self.say(f"builder: {entry['id']}: {platform} pushed before the others")
        return refs

    def deliver(
        self,
        entry: Mapping[str, Any],
        receipt: Mapping[str, Any],
        out: Path,
        pushed: Mapping[str, str] | None = None,
    ) -> dict[str, Any]:
        """Push every archive of ``receipt`` and one index per image of
        several platforms; each image's key, pull reference, digest and
        platforms. 0.114.0: an archive in ``pushed`` (its path in the
        receipt: its pull reference) was pushed already, early
        (:meth:`push_platform`), and is not pushed again."""
        archives = list(receipt.get("archives") or ())
        if entry.get("kind") == "spec":
            keys = {
                name: dict(item) for name, item in (entry.get("keys") or {}).items()
            }
        else:
            keys = {
                str(item["component"]): {
                    "key": item["digest"], "repository": item["repository"],
                }
                for item in entry.get("components") or ()
            }  # fmt: skip
        if _nodes(entry):
            return self.deliver_nodes(entry, keys, archives, out)
        if self.push is None or self.index is None:
            raise BuildFailed(
                "the controller delivers to its registry and this host has none "
                "to push to (Registry.in_cluster(...))"
            )
        by_repository = {item["repository"]: name for name, item in keys.items()}
        found: dict[str, dict[str, Any]] = {}
        per_platform: dict[str, dict[str, str]] = {}
        refs: dict[str, str] = {}
        for archive in archives:
            name = by_repository.get(str(archive["repository"]))
            if name is None:
                continue  # an image of the spec this build was not asked for
            early = (pushed or {}).get(str(archive["archive"]))
            if early is not None:
                pull_ref = early  # 0.114.0: pushed while the others built
            else:
                self.say(f"builder: pushing {name} for {archive['platform']}")
                pull_ref = self.push(
                    str(archive["image_id"]),
                    str(archive["repository"]),
                    out / archive["archive"],
                )
            digest = pull_ref.rsplit("@", 1)[-1]
            per_platform.setdefault(name, {})[str(archive["platform"])] = digest
            refs.setdefault(name, pull_ref)
        for name, item in keys.items():
            digests = per_platform.get(name)
            if not digests:
                raise BuildFailed(f"the build made no image {name}")
            if len(digests) > 1:
                index = self.index(str(item["repository"]), digests)
                base = refs[name].split("@", 1)[0]
                pull_ref, digest = f"{base}@{index}", index
            else:
                pull_ref, digest = refs[name], next(iter(digests.values()))
            found[name] = {
                "key": item["key"],
                "pull_ref": pull_ref,
                "manifest_digest": digest,
                "platforms": dict(sorted(digests.items())),
            }
        return found

    def deliver_nodes(
        self,
        entry: Mapping[str, Any],
        keys: Mapping[str, Mapping[str, Any]],
        archives: Sequence[Mapping[str, Any]],
        out: Path,
    ) -> dict[str, Any]:
        """Import every image into every node the wanted build names, the
        archive of each node's platform (0.22.0)."""
        from piceli.infra.remote_builds import node_identity, node_reference

        if self.node_import is None:
            raise BuildFailed(
                "the controller delivers into the nodes and this host knows no "
                "node targets (Node(target=...))"
            )
        nodes = _nodes(entry)
        found: dict[str, dict[str, Any]] = {}
        for name, item in sorted(keys.items()):
            repository = str(item["repository"])
            by_platform = {
                str(archive["platform"]): archive
                for archive in archives
                if str(archive["repository"]) == repository
            }
            if not by_platform:
                raise BuildFailed(f"the build made no image {name}")
            configs = {
                platform: str(archive["image_id"])
                for platform, archive in sorted(by_platform.items())
            }
            reference = node_reference(repository, configs)
            receipts: dict[str, dict[str, Any]] = {}
            for node, platform in sorted(nodes.items()):
                archive = by_platform.get(platform)
                if archive is None:
                    raise BuildFailed(
                        f"node {node} runs {platform}; the build made {name} for "
                        f"{', '.join(sorted(by_platform))}"
                    )
                self.say(f"builder: importing {name} ({platform}) into node {node}")
                try:
                    receipt = dict(
                        self.node_import(
                            node, configs[platform], reference, out / archive["archive"]
                        )
                    )
                except BuildFailed:
                    raise
                except Exception as error:  # a tool or target refused
                    raise BuildFailed(
                        f"import of {name} into node {node} failed: {error}"
                    ) from None
                image = receipt.get("image") or {}
                if receipt.get("state") != "succeeded" or receipt.get("result") not in {
                    "imported",
                    "already-present",
                }:
                    raise BuildFailed(
                        f"import of {name} into node {node} ended "
                        f"{receipt.get('result') or receipt.get('state')} "
                        f"({receipt.get('reason')})"
                    )
                if image.get("config_digest") != configs[platform]:
                    raise BuildFailed(
                        f"node {node} reports config {image.get('config_digest')} "
                        f"for {name}, not {configs[platform]}"
                    )
                receipts[node] = {
                    "platform": platform,
                    "result": receipt.get("result"),
                    "reference": image.get("reference"),
                    "config_digest": image.get("config_digest"),
                    "node_target_digest": image.get("node_target_digest"),
                    "target": receipt.get("target"),
                    "seconds": receipt.get("seconds"),
                }
            found[name] = {
                "key": item["key"],
                "delivery": "nodes",
                "pull_ref": reference,
                "manifest_digest": node_identity(configs),
                "platforms": configs,
                "nodes": receipts,
            }
        return found

    def serve(self, poll: float = 15.0, once: bool = False) -> None:
        while True:
            built = self.once()
            if once:
                return
            if built is None:
                self.sleep(poll)


#: The builder container's first step: copy every read-only checkout into
#: ``SOURCES`` (``cp -a`` keeps file times; the copy is the container user's),
#: run ``piceli``, remove the copy whatever the outcome. 0.57.0: and open
#: ``/work/out`` to the host's user, who removes the scratch afterwards (the
#: directories the container's user made there were left behind for good).
#: 0.129.0: cargo's downloads stay on the cache volume, as in a build Job:
#: ``HOME`` is new in every build, so each one downloaded every crate again.
#: 0.150.0: the copy belongs to the container that made it (``.owner`` next to
#: it): one that ends late leaves the copy of the build after it alone.
_COPY_AND_RUN = f"""set -eu
dest={SOURCES}
me=${{PICELI_BUILD_CONTAINER:-$$}}
echo "$me" > "$dest.owner"
rm -rf "$dest"
trap 'if [ "$(cat "$dest.owner" 2>/dev/null)" = "$me" ]; then rm -rf "$dest" "$dest.owner"; fi; chmod -R a+rwX /work/out 2>/dev/null || true' EXIT
mkdir -p "$dest"
for src in /work/src/*/; do
  name=$(basename "$src")
  mkdir "$dest/$name"
  # 0.82.0: ``cp -a`` stops the build with its reason when it cannot copy a
  # file; the ``tar`` pipe it replaces went on (the copy then lacked the file)
  cp -a --no-preserve=ownership "${{src}}." "$dest/$name/"
  # 0.80.0: a copy that Git calls changed is named before the build starts
  if [ -e "$dest/$name/.git" ]; then
    status=$(GIT_OPTIONAL_LOCKS=0 git -C "$dest/$name" -c safe.directory='*' \\
      status --porcelain=v1 --untracked-files=all 2>&1 | head -3) || true
    if [ -n "$status" ]; then
      echo "builder: after the copy, source $name is not clean: $(echo "$status" | tr '\\n' ';')"
      # 0.82.0: the first paths as the container sees them in the mount
      echo "$status" | while read -r _code path; do
        echo "builder: in the mount: $(ls -ld "${{src}}$path" 2>&1)"
      done
      # 0.82.0: the host checked this tree against its commit, so a copy that
      # differs lost something on the way: restore the tracked files from the
      # copy's own objects (exactly the commit), say so, and check again
      GIT_OPTIONAL_LOCKS=0 git -C "$dest/$name" -c safe.directory='*' \\
        checkout --force -- . 2>&1 | tail -2 || true
      status=$(GIT_OPTIONAL_LOCKS=0 git -C "$dest/$name" -c safe.directory='*' \\
        status --porcelain=v1 --untracked-files=all 2>&1 | head -3) || true
      if [ -z "$status" ]; then
        echo "builder: source $name restored from its objects; it is clean"
      else
        echo "builder: source $name is still not clean: $(echo "$status" | tr '\\n' ';')"
      fi
    fi
  fi
done
export CARGO_HOME="${{CARGO_HOME:-/cache/cargo-home}}"
piceli "$@"
"""


def rehearsal_hosts(cluster: Any, values: Sequence[Any]) -> dict[str, Any]:
    """0.99.0: ``{release: NixHost}`` of the releases the composition
    declares in ``Controller(candidate=Candidate(rehearse=...))``:
    ``cluster`` is the ``Cluster`` that ``builder serve --cluster`` loaded,
    ``values`` the values of the composition's modules (its
    ``NixRelease`` s). A name no ``NixRelease`` has is left out."""
    from piceli.infra.nix_releases import NixRelease

    candidate = getattr(getattr(cluster, "controller", None), "candidate", None)
    named = getattr(candidate, "rehearse", None) or ()
    releases = {item.name: item for item in values if isinstance(item, NixRelease)}
    found: dict[str, Any] = {}
    for item in named:
        release = item if isinstance(item, NixRelease) else releases.get(str(item))
        if release is not None:
            found[release.name] = release.host
    return found


def host_status_reader(values: Sequence[Any]) -> Callable[[Any], dict[str, Any]]:
    """0.99.0: reads a ``NixHost``'s agent status over SSH as ``piceli host
    status --infra MODULE`` does: the server's ``Ssh(address=)`` (or the
    ``ssh://`` target), else the applied address of the ``Infrastructure``
    among ``values`` that declares the server, with its pinned host keys
    when this machine has them; always ``~/.ssh/known_hosts``. It logs in as
    the user running ``builder serve``, with that user's SSH keys and agent.

    :raises HostError, InfraError: from the read."""

    def read(host: Any) -> dict[str, Any]:
        from piceli.hosts.remote import read_status

        target, known = _host_ssh(host, values)
        return read_status(target, known_hosts=known)

    return read


def host_back_runner(values: Sequence[Any]) -> Callable[[Any], dict[str, Any]]:
    """0.135.0: runs a ``NixHost``'s agent ``rollback`` as ``piceli host
    rollback --infra MODULE`` does, reached as :func:`host_status_reader`
    reaches it. The user needs root there, or ``sudo`` without a password.

    :raises HostError, InfraError: it was not reached or did not run."""

    def back(host: Any) -> dict[str, Any]:
        from piceli.hosts.remote import control

        target, known = _host_ssh(host, values)
        return control(target, "rollback", known_hosts=known)

    return back


def _host_ssh(host: Any, values: Sequence[Any]) -> tuple[Any, Any]:
    from piceli.infra import Infrastructure
    from piceli.k8s.cli.host import ssh_for

    infra = None
    if not isinstance(host.server, str):
        infra = next(
            (
                item
                for item in values
                if isinstance(item, Infrastructure) and host.server in item.servers
            ),
            None,
        )
    target, known = ssh_for(host, infra)
    return target, known


#: 0.142.0: how many times a container's processes are asked to end (a few
#: seconds apart) before it is killed.
STOP_ATTEMPTS = 6
#: 0.150.0: how long a container left by a stopping (or stopped) ``builder
#: serve`` gets to end before it is removed.
END_SECONDS = 10.0
#: 0.150.0: the ``builder serve`` process a build container belongs to:
#: ``<machine>:<pid>:<its start>``.
PROCESS_LABEL = "piceli.io/builder-process"
_BUILD_NAME = re.compile(r"piceli-build-[0-9a-f]{16}")
#: Says ``gone`` in a container whose output folder was deleted.
_OUT_TEST = "t=/work/out/.piceli-alive; (: > $t && rm $t) 2>/dev/null || echo gone"


def _machine() -> str:
    return re.sub(r"[^A-Za-z0-9_.-]", "-", socket.gethostname())


def _process(pid: int | None = None) -> str:
    from piceli.k8s.owned_processes import process_identity

    pid = os.getpid() if pid is None else pid
    return f"{_machine()}:{pid}:{(process_identity(pid) or '?')[:16]}"


def end_container(cli: Any, name: str, wait: float = END_SECONDS) -> bool:
    """0.150.0: end a build container: its processes are asked to end, so
    what cargo compiled stays in the cache, and it is removed when it is still
    there after ``wait`` seconds. Whether the engine did it (never raises)."""
    try:
        cli.run("exec", name, "sh", "-c", "kill -TERM -1", timeout=15)
        deadline = time.monotonic() + wait
        while time.monotonic() < deadline:
            if cli.run("container", "inspect", name, timeout=15).returncode != 0:
                return True
            time.sleep(0.5)
        cli.run("rm", "-f", name, timeout=60)
        return bool(cli.run("container", "inspect", name, timeout=15).returncode)
    except Exception:  # the engine does not answer
        return False


def end_leftovers(cli: Any, host: str, say: Callable[[str], None]) -> list[str]:
    """0.150.0, at ``builder serve`` start: end the build containers of
    ``host`` whose ``builder serve`` is gone. Nobody reads them any more, they
    hold the build cache's locks, and their output folder went with the
    process. One whose process lives on this machine is left alone; one of
    another machine, or of a Piceli before 0.150.0, is ended when its output
    folder is gone. Returns the build containers of ``host`` still there."""
    from piceli.dev.hosts import BUILD_LABEL, HOST_LABEL

    listed = cli.run(
        "ps", "--filter", f"label={HOST_LABEL}={host}",
        "--filter", f"label={BUILD_LABEL}",
        "--format", '{{.Names}} {{.Label "' + PROCESS_LABEL + '"}}',
        timeout=60,
    )  # fmt: skip
    if listed.returncode != 0:
        say(f"builder: cannot list the build containers of {host}: {_tail(listed)}")
        return ["?"]
    left = []
    for row in listed.stdout.decode("utf-8", "replace").splitlines():
        name, _, process = row.strip().partition(" ")
        if not _BUILD_NAME.fullmatch(name):
            continue
        machine, _, rest = process.partition(":")
        if process and machine == _machine():
            pid = rest.partition(":")[0]
            gone = not pid.isdigit() or _process(int(pid)) != process
        else:
            done = cli.run("exec", name, "sh", "-c", _OUT_TEST, timeout=30)
            gone = done.returncode == 0 and done.stdout.split() == [b"gone"]
        if not gone:
            left.append(name)
            say(f"builder: build container {name} belongs to another builder serve")
        elif end_container(cli, name):
            say(f"builder: ended build container {name}: its builder serve is gone")
        else:
            left.append(name)
            say(
                f"builder: cannot end build container {name}: its builder serve is gone"
            )
    return left


def docker_container(
    cli: Any,
    image: str,
    cache_volume: str = CACHE_VOLUME,
    *,
    move_symbols: bool = False,
    dev_host: str | None = None,
    build_id: Callable[[], str | None] = lambda: None,
    cache_max_bytes: int | None = None,
) -> Callable[[list[str], Mapping[str, Path], Path, Callable[[str], None]], int]:
    """Run ``piceli`` with ``argv`` in the builder image on a docker build
    host: each checkout read-only at ``/work/src/<name>`` (copied to
    ``SOURCES`` first), the archives out, the build cache as a volume.

    ``move_symbols`` (0.101.1): the builder keeps symbol files, so a build
    may remove the ones it copied from its declared folder
    (:data:`piceli.artifacts.host_execution.MOVE_SYMBOLS_ENV`). Without it a
    build leaves the folder as it is.

    ``dev_host`` (0.103.0): the build host's name; the container is
    labelled with it and with the build in hand (``build_id``), so
    ``piceli dev hold`` sees it as running work.

    0.103.0: the host's development cache (the ``piceli-dev-cache`` volume)
    is mounted read-only at ``/dev-cache`` and ``PICELI_DEV_OUTPUTS`` names
    its ``outputs``, so a step that declares ``reuse`` copies what a
    development run published instead of running (:mod:`piceli.dev.outputs`).

    0.121.0: each build first keeps the cache volume off a nearly full disk,
    and under ``cache_max_bytes`` (``BuildHost(build_cache_max=)``) when given
    (:mod:`piceli.artifacts.cache_budget`).

    0.142.0: the callable has ``stop(attempt)``, which ends the running
    build: ``SIGTERM`` to every process in the container, so its script still
    cleans up and what cargo compiled stays in the cache; the container is
    killed when it is still there after :data:`STOP_ATTEMPTS` of them."""

    from piceli.artifacts.cache_budget import container_env
    from piceli.dev.hosts import BUILD_LABEL, HOST_LABEL
    from piceli.dev.hosts import CACHE_VOLUME as DEV_CACHE_VOLUME
    from piceli.dev.outputs import OUTPUTS, OUTPUTS_ENV

    current: dict[str, str] = {}

    def run(
        argv: list[str],
        sources: Mapping[str, Path],
        out: Path,
        line: Callable[[str], None],
    ) -> int:
        mounts = [
            item
            for name, path in sorted(sources.items())
            for item in ("-v", f"{path}:/work/src/{name}:ro")
        ]
        build = build_id() or "build"  # 0.103.0
        name = f"piceli-build-{uuid.uuid4().hex[:16]}"  # 0.142.0: to stop it
        current["name"] = name
        command = cli.argv(
            "run", "--rm", "--name", name,
            "--user", "65532:65532", "--cap-drop", "ALL",
            "--security-opt", "no-new-privileges",
            *mounts, "-v", f"{out}:/work/out",
            "-v", f"{cache_volume}:/cache", "-e", "HOME=/work/out/.home",
            "-v", f"{DEV_CACHE_VOLUME}:/dev-cache:ro",
            "-e", f"{OUTPUTS_ENV}=/dev-cache/{OUTPUTS}",
            "-e", f"{STEP_LINES_ENV}=1",  # 0.143.0: what a stopped build did
            "-e", f"PICELI_BUILD_CONTAINER={name}",  # 0.150.0: owns its copy
            *(("-e", f"{MOVE_SYMBOLS_ENV}=1") if move_symbols else ()),
            *(
                item
                for key, value in container_env(cache_max_bytes).items()
                for item in ("-e", f"{key}={value}")
            ),
            *(("--label", f"{HOST_LABEL}={dev_host}") if dev_host else ()),
            *(("--label", f"{BUILD_LABEL}={build}") if dev_host else ()),
            *(("--label", f"{PROCESS_LABEL}={_process()}") if dev_host else ()),
            "--entrypoint", "sh", image, "-c", _COPY_AND_RUN, "sh", *argv,
        )  # fmt: skip
        process = subprocess.Popen(
            command, stdout=subprocess.PIPE, stderr=subprocess.STDOUT
        )
        assert process.stdout is not None
        try:
            for raw in process.stdout:
                line(raw.decode("utf-8", "replace").rstrip("\n"))
            return process.wait()
        except BaseException:
            # 0.150.0: the service stops, or reading failed. The container
            # does not end with its client, and its output folder goes now.
            end_container(cli, name)
            raise
        finally:
            current.pop("name", None)
            if process.poll() is None:
                process.kill()
                process.wait()

    def stop(attempt: int) -> None:
        name = current.get("name")
        if name is None:
            return
        if attempt < STOP_ATTEMPTS:
            # Every process but the container's script (its first process),
            # which then removes its copy of the sources and ends.
            cli.run("exec", name, "sh", "-c", "kill -TERM -1", timeout=30)
        else:
            cli.run("kill", name, timeout=30)

    run.stop = stop  # type: ignore[attr-defined]
    return run


def check_sources(
    sources: Mapping[str, str],
    run: Callable[..., subprocess.CompletedProcess[bytes]] = subprocess.run,
) -> list[dict[str, Any]]:
    """``builder serve --check`` (0.29.0): whether this host reaches every
    source (``{name: url}``) with ``git ls-remote``, as the build fetches it
    (the URL, then the same repository over SSH, never prompting). One row
    per source: ``state`` ``reachable`` (``via`` the URL that answered) or
    ``unreachable`` (``detail``, Git's last message)."""
    env = fetch_env()
    rows = []
    for name, url in sorted(sources.items()):
        errors: list[str] = []
        via = None
        for candidate in fetch_urls(url) if url else ():
            try:
                done = run(
                    ["git", "ls-remote", "--heads", candidate],
                    check=False, capture_output=True, timeout=60, env=env,
                )  # fmt: skip
            except subprocess.TimeoutExpired:
                errors.append(f"{candidate}: timed out")
                continue
            if done.returncode == 0:
                via = candidate
                break
            errors.append(f"{candidate}: {_tail(done) or f'exit {done.returncode}'}")
        row: dict[str, Any] = {"source": name, "url": url}
        if via is not None:
            row.update(state="reachable", via=via)
        else:
            row.update(state="unreachable", detail=errors[-1] if errors else "no URL")
        rows.append(row)
    return rows


#: The write test inside the builder container: the archive directory and
#: the build cache, as the build writes them.
_WRITE_TEST = f"""set -eu
touch /work/out/.piceli-write-test && rm /work/out/.piceli-write-test
mkdir -p {SOURCES}.write-test && rmdir {SOURCES}.write-test
"""


def _write_test(cli: Any, image: str, cache_volume: str) -> tuple[int, str]:
    """:data:`_WRITE_TEST` as a build runs: its exit code and last error line."""
    from piceli.tempfiles import temporary_directory

    with temporary_directory("builder-check") as scratch:
        out = Path(scratch) / "out"
        out.mkdir()
        os.chmod(out, 0o777)  # the image's user writes here, as in a build
        done = cli.run(
            "run", "--rm", "--user", "65532:65532", "--cap-drop", "ALL",
            "--security-opt", "no-new-privileges", "-v", f"{out}:/work/out",
            "-v", f"{cache_volume}:/cache", "--entrypoint", "sh", image,
            "-c", _WRITE_TEST, timeout=300,
        )  # fmt: skip
    lines = (done.stderr or b"").decode("utf-8", "replace").strip().splitlines()
    return done.returncode, (lines[-1] if lines else f"exit {done.returncode}")[:300]


def scratch_check(
    cli: Any, image: str, cache_volume: str = CACHE_VOLUME
) -> dict[str, Any]:
    """``builder serve --check`` (0.29.0): run the builder image as the build
    does (its user, no capabilities, a scratch archive directory and the
    build cache mounted) and write into both. ``state`` ``writable``, or
    ``not-writable`` with the engine's last line."""
    if cli.run("volume", "inspect", cache_volume, timeout=60).returncode != 0:
        # 0.56.0: the check never creates the volume (Docker would make it root's)
        return {"state": "missing", "cache": cache_volume}
    code, detail = _write_test(cli, image, cache_volume)
    if code == 0:
        return {"state": "writable", "cache": cache_volume}
    return {"state": "not-writable", "cache": cache_volume, "detail": detail}


def prepare_cache(cli: Any, image: str, cache_volume: str = CACHE_VOLUME) -> None:
    """The build cache volume, owned by the image's user.

    0.56.0: the owner is set every time, not only when this creates the
    volume: a volume another mount created first (Docker makes it root's)
    stayed unwritable for good."""
    if cli.run("volume", "inspect", cache_volume, timeout=60).returncode != 0:
        cli.run("volume", "create", cache_volume, timeout=60)
    done = cli.run(
        "run", "--rm", "--user", "0", "-v", f"{cache_volume}:/cache",
        "--entrypoint", "chown", image, "65532:65532", "/cache", timeout=600,
    )  # fmt: skip
    if done.returncode != 0:
        tail = (done.stderr or b"").decode("utf-8", "replace").strip()[-200:]
        raise BuildFailed(
            f"cannot give the cache volume {cache_volume} to the build user: {tail}"
        )


def ready_cache(
    cli: Any,
    image: str,
    line: Callable[[str], None],
    cache_volume: str = CACHE_VOLUME,
) -> None:
    """0.137.0, right before each build: the build user can write the cache.

    A volume removed while ``builder serve`` runs comes back as root's with
    the next container that mounts it, and every build then failed on its
    first ``mkdir``. A cache that is missing or not writable is given to the
    build user again (:func:`prepare_cache`), said in the build's log. One
    that still is not writable is no fault of the build: it is handed to
    another host (``early``), this host is backed off, and the
    ``cache-not-writable`` line records a health event on it.

    An engine that cannot start the test (exit 125) or a full disk is left to
    the build itself, which reports the one and frees the other."""
    from piceli.dev.model import DevError

    def test() -> str | None:
        if cli.run("volume", "inspect", cache_volume, timeout=60).returncode != 0:
            return "the volume is missing"
        code, detail = _write_test(cli, image, cache_volume)
        if code in (0, ENGINE_FAILED) or "No space left on device" in detail:
            return None
        return detail

    try:
        problem = test()
        if problem is None:
            return
        try:
            prepare_cache(cli, image, cache_volume)
            left = test()
        except BuildFailed as error:
            left = str(error)
    except DevError as error:  # the engine does not answer
        raise BuildFailed(str(error), early=True, cause="engine") from None
    if left is None:
        line(
            f"builder: the build user could not write the cache volume "
            f"{cache_volume} ({problem}); it can again"
        )
        return
    line(f"[piceli] cache-not-writable: volume {cache_volume}: {left}")
    raise BuildFailed(
        f"the build user cannot write the cache volume {cache_volume}: {left}",
        early=True,
        cause="engine",
    )


#: 0.137.0: empties the cache as root. Everything moves aside first, so a
#: build that starts meanwhile finds an empty cache, never half of one; the
#: sources of a build (``builder-src``) stay, each build removes its own.
_CLEAR = f"""set -eu
free() {{ df -kP /cache | tail -n 1 | {{ read -r _ _ _ left _; echo "$left"; }}; }}
before=$(free)
cd /cache
rm -rf .piceli-clearing
mkdir .piceli-clearing
for entry in * .[!.]*; do
  case "$entry" in {SOURCES.rsplit("/", 1)[1]}*|.piceli-clearing) continue;; esac
  if [ -e "$entry" ] || [ -L "$entry" ]; then mv -- "$entry" .piceli-clearing/; fi
done
rm -rf .piceli-clearing
chown 65532:65532 /cache
echo "cleared $before $(free)"
"""


class CacheBusy(Exception):
    """A running container uses the build cache."""


def clear_build_cache(
    cli: Any, image: str, cache_volume: str = CACHE_VOLUME
) -> dict[str, Any]:
    """``piceli builder cache clear`` (0.137.0): empty the host's build cache
    volume and leave it to the build user. ``state`` ``cleared`` (with the
    disk's free bytes before and after) or ``missing`` (nothing to clear; the
    volume is never created here).

    :raises CacheBusy: a container that mounts the volume runs.
    :raises BuildFailed: the engine or the clearing container failed."""
    if cli.run("volume", "inspect", cache_volume, timeout=60).returncode != 0:
        return {"state": "missing", "cache": cache_volume}
    listed = cli.run(
        "ps", "--filter", f"volume={cache_volume}", "--format", "{{.Names}}",
        timeout=60,
    )  # fmt: skip
    if listed.returncode != 0:
        raise BuildFailed(f"cannot list the host's containers: {_tail(listed)}")
    running = listed.stdout.decode("utf-8", "replace").split()
    if running:
        raise CacheBusy(", ".join(sorted(running)))
    done = cli.run(
        "run", "--rm", "--user", "0", "--network", "none",
        "-v", f"{cache_volume}:/cache", "--entrypoint", "sh", image,
        "-c", _CLEAR, timeout=1800,
    )  # fmt: skip
    words = done.stdout.decode("utf-8", "replace").split()
    if done.returncode != 0 or len(words) != 3 or words[0] != "cleared":
        raise BuildFailed(
            f"the cache volume {cache_volume} was not cleared: "
            f"{_tail(done) or f'exit {done.returncode}'}"
        )
    before, after = (int(word) * 1024 for word in words[1:])
    return {
        "state": "cleared",
        "cache": cache_volume,
        "free_bytes_before": before,
        "free_bytes": after,
    }


def clean_stale_scratch(
    cli: Any, image: str, say: Callable[[str], None], temp_dir: Path | None = None
) -> int:
    """0.57.0, at ``builder serve`` start: remove the scratch directories of
    builds that were killed (``piceli-builder-*``, stale). Files the
    container's user wrote there are removed through the container, as
    root. Returns how many were removed."""
    from piceli.maintenance.cache import temporary_entries

    removed = 0
    for entry in temporary_entries(temp_dir):
        path = Path(entry["path"])
        if not entry["stale"] or not entry["name"].startswith("piceli-builder-"):
            continue
        shutil.rmtree(path, ignore_errors=True)
        if path.exists():
            cli.run(
                "run", "--rm", "--user", "0", "--network", "none",
                "-v", f"{path}:/scratch", "--entrypoint", "sh", image,
                "-c", "rm -rf /scratch/* /scratch/.[!.]* /scratch/..?*",
                timeout=600,
            )  # fmt: skip
            shutil.rmtree(path, ignore_errors=True)
        if not path.exists():
            removed += 1
    if removed:
        say(f"builder: removed {removed} scratch director(ies) of killed builds")
    return removed


def ensure_image(cli: Any, image: str, say: Callable[[str], None]) -> None:
    if cli.run("image", "inspect", image, timeout=60).returncode != 0:
        say(f"builder: pulling {image}")
        pulled = cli.run("pull", image, timeout=3600)
        if pulled.returncode != 0:
            raise BuildFailed("cannot pull the builder image")


def cleanup_root(root: Path, keep: Sequence[str] = ("git", "checkouts")) -> None:
    """Leave only the mirrors and checkouts in the builder's state directory."""
    for entry in root.iterdir() if root.is_dir() else ():
        if entry.name not in keep:
            shutil.rmtree(entry, ignore_errors=True)
