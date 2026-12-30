"""Development runs on build hosts (0.20.0).

``DevBuilds(hosts=[BuildHost.docker(...), BuildHost.native(...), ...])``
declares where runs may execute besides the in-cluster builder node. A run
on a host is the same stdlib wrapper (:mod:`piceli.dev.pod`) as in a pod:

- **docker**: in a Linux container of the profile's image, through a
  Docker-compatible CLI (Docker Desktop, OrbStack, colima, Podman, a Linux
  host's engine), on this machine or over the CLI's own ``ssh://``
  transport. :class:`DockerPort` speaks the client's port with the CLI:
  ``run -d`` (start), ``exec`` (upload, have), ``cp`` (artifacts),
  ``logs -f`` (the stream, resumed when it drops), ``inspect`` (why it
  ended), ``rm -f``. The cache is a named volume (``piceli-dev-cache``).
- **native**: the wrapper on this machine itself, no container
  (:class:`NativePort`): macOS-only builds; cache and queue under
  ``state_dir``.

**The queue is on the host**, not in the cluster, so it works with the
cluster or its controller down, and every client of a host shares it.
A docker host's slots are containers named ``piceli-dev-<host>-<n>``: the
engine refuses a second container of a name, so claiming a slot is atomic,
locally and over SSH. A waiting run is an attached container
(``piceli-dev-<host>-wait-<run>``) that goes away with its client. A
native host uses lock files. Waiting runs start in the cluster scheduler's
order (:func:`piceli.dev.scheduler.order`: priority, fair share per
requester, age).

:func:`candidates` orders the declared hosts for a run (requested host,
platform, health, a free slot first); the CLI falls back to the next host
when one turns out unavailable (``dev-host-unavailable``).

0.101.0: **a run ends with its client.** The run's command runs under
:mod:`piceli.dev.supervisor`, in its own process group. A native run's
supervisor watches a pipe from its client; a docker run's supervisor (the
container's first process) watches a heartbeat file that the client touches
every :data:`BEAT_SECONDS` through a ``docker exec``. When the client goes
away (killed, ``timeout``, a dropped SSH connection) the supervisor ends the
run's whole process group within seconds, the slot frees, and the run is
recorded as cancelled (``dev-run-client-gone``): a native host keeps the
record under ``state_dir/queue/ended``, a docker host in the exited
container until its slot is claimed again. ``piceli dev hosts`` shows them.

0.101.0: **a running ``round`` run is protected.** While one runs on a host,
``agent`` and ``normal`` runs wait in its queue
(:func:`piceli.dev.scheduler.admit`, the same rule as the cluster
scheduler's); several ``round`` runs still share the slots.

0.103.0: **a host can be held** (``piceli dev hold``). One hold per host, a
marker in its queue: on a docker host a container named
``piceli-dev-<host>-hold``, created and never started, its labels saying
who holds it, why, since and until when (the engine refuses a second
container of the name, so taking it is atomic); on a native host
``state_dir/queue/hold.json``, linked into place so it is never seen half
written. While held, no run starts (:func:`acquire` waits and says
``held by <who> until <t>: <reason>``); running runs are not touched. A
hold whose ``until`` has passed is no hold: every reader ignores it and
removes it, so a client that crashed never holds a host past ``--for``.
:func:`queue_view` carries ``hold``; :func:`drain` waits until no run and no
``builder serve`` build (containers labelled :data:`BUILD_LABEL`) runs.

0.103.0: **a host keeps its queue history.** When a run takes a slot, its
client appends one record to the host's history (:func:`history_record`:
run, requester, priority, profile, when it asked for a slot, when it took
one, ``queue_wait_seconds``): a native host in ``state_dir/queue/history.jsonl``,
a docker host in its cache volume (:data:`HISTORY_FILE`, written through
the run's own container). The newest :data:`MAX_HISTORY` are kept;
``piceli cycle report`` reads them (:func:`read_history`).

Importing this module is side-effect free.
"""

from __future__ import annotations

import fcntl
import json
import os
import shutil
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from piceli.dev.jobs import PRIORITY_LABEL, REQUESTER_LABEL, RUN_LABEL
from piceli.dev.model import BuildHost, DevBuilds, DevError
from piceli.dev.pod import out_of_memory
from piceli.dev.scheduler import ROUND_WAIT
from piceli.dev.supervisor import CLIENT_GONE, CLIENT_GONE_EXIT

HOST_LABEL = "piceli.io/dev-host"
SLOT_LABEL = "piceli.io/dev-slot"
WAIT_LABEL = "piceli.io/dev-waiting"
CREATED_LABEL = "piceli.io/dev-created"
#: 0.103.0: a host's hold marker (``piceli dev hold``) and what it says.
HOLD_LABEL = "piceli.io/dev-hold"
HOLD_LABELS = {
    field: f"{HOLD_LABEL}-{field}" for field in ("reason", "by", "at", "until")
}
#: 0.103.0: a ``builder serve`` build container on a docker host (its build
#: id), next to :data:`HOST_LABEL`: a hold sees it as running work.
BUILD_LABEL = "piceli.io/builder-build"
#: 0.103.0: the refusal of a second hold.
HELD = "dev-host-held"
HOLD_SCHEMA = "piceli.dev-hold.v1"
#: The named volume of a docker host's cache.
CACHE_VOLUME = "piceli-dev-cache"
#: Where a run works inside a docker host's container (the image's /tmp is
#: writable by its user; the container's layer goes with it).
WORK = "/tmp/work"
#: An exited slot container whose client did not remove it (the client
#: died) frees its slot after this long.
STALE_SECONDS = 60.0
_ARCH = {"aarch64": "linux/arm64", "arm64": "linux/arm64",
         "x86_64": "linux/amd64", "amd64": "linux/amd64"}  # fmt: skip
UNAVAILABLE = "dev-host-unavailable"
#: 0.101.0: how often a docker run's client touches its heartbeat file, how
#: old the file may get before the run is ended, and how long its processes
#: get between ``SIGTERM`` and ``SIGKILL``.
BEAT_SECONDS = 2.0
STALE_BEAT_SECONDS = 15.0
GRACE_SECONDS = 5.0
#: The heartbeat file inside a docker run's container.
HEARTBEAT_FILE = f"{WORK}/client-alive"
#: What a docker run's ``docker exec`` lifeline runs: touch the heartbeat
#: file for every line the client sends.
TOUCH_SOURCE = (
    "import os,sys\n"
    "for _ in sys.stdin.buffer:\n"
    " open(sys.argv[1],'a').close(); os.utime(sys.argv[1])\n"
)
#: 0.101.0: ended-run records a native host keeps.
MAX_ENDED = 20
#: 0.24: how a ``DevProfile(nix=True)`` run (and ``dev nix build
#: --publish``) reaches a docker host's own Nix. 0.43: the container has no
#: ``nix.conf``, so its client would ask the daemon for ``max-jobs = 1`` and
#: build one derivation at a time; ``auto`` lets independent ones run together
#: (a profile's own ``NIX_CONFIG`` still wins).
NIX_MOUNT = (
    "-v", "/nix:/nix:ro", "-e", "NIX_REMOTE=daemon", "-e", "NIX_CONFIG=max-jobs = auto",
)  # fmt: skip


def roots_mount(path: str) -> tuple[str, ...]:
    """``BuildHost.roots_dir`` in a Nix step (0.26.2): the host's directory at
    the same path, read-write, so the daemon finds the roots made there."""
    return ("-v", f"{path}:{path}")


NIX_PATH = "/nix/var/nix/profiles/default/bin:/nix/var/nix/profiles/system/sw/bin"


def supervisor_source() -> str:
    """:mod:`piceli.dev.supervisor` as a ``python3 -c`` program (0.101.0)."""
    return Path(__file__).with_name("supervisor.py").read_text()


def _iso_ms(seconds: float) -> str:
    moment = datetime.fromtimestamp(seconds, UTC)
    return moment.strftime("%Y-%m-%dT%H:%M:%S.") + f"{moment.microsecond // 1000:03d}Z"


def _unavailable(host: BuildHost, detail: str) -> DevError:
    return DevError(UNAVAILABLE, f"build host {host.name} is unavailable: {detail}")


def _iso(seconds: float) -> str:
    return datetime.fromtimestamp(seconds, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _epoch(text: Any) -> float | None:
    """An ISO time (``Z``, an offset, or none: UTC) as seconds, else ``None``."""
    if not isinstance(text, str) or not text:
        return None
    try:
        moment = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    return (moment if moment.tzinfo else moment.replace(tzinfo=UTC)).timestamp()


def hold_record(
    host: str,
    reason: str,
    by: str,
    seconds: float,
    now: float | None = None,
    machine: str | None = None,
) -> dict[str, Any]:
    """0.103.0: a hold of ``host`` for ``seconds`` from ``now`` (0.104.0:
    ``machine``, the machine a hold of the builder node covers)."""
    now = time.time() if now is None else now
    return {
        "host": host,
        "reason": " ".join(str(reason).split())[:200],
        "by": str(by)[:63],
        "at": _iso(now),
        "until": _iso(now + seconds),
        **({"machine": machine} if machine else {}),
    }


def live_hold(
    value: Mapping[str, Any] | None, now: float | None = None
) -> dict[str, Any] | None:
    """0.103.0: ``value`` when it is a hold whose ``until`` has not passed,
    else ``None`` (an unreadable one is no hold either)."""
    if not isinstance(value, Mapping):
        return None
    until = _epoch(value.get("until"))
    if until is None or until <= (time.time() if now is None else now):
        return None
    return {
        key: str(value.get(key) or "")
        for key in (
            "host",
            *HOLD_LABELS,
            *(("machine",) if value.get("machine") else ()),
        )
    }


def hold_end(hold: Mapping[str, Any]) -> float:
    """0.151.0: when a live hold ends (seconds since the epoch)."""
    return _epoch(hold.get("until")) or 0.0


def hold_text(hold: Mapping[str, Any]) -> str:
    """0.103.0: ``held by <who> until <t>: <reason>``."""
    return f"held by {hold.get('by')} until {hold.get('until')}: {hold.get('reason')}"


# ------------------------------------------------------------------ queue


@dataclass
class Entry:
    """A run in a host's queue: waiting, or holding ``slot``."""

    run: str
    requester: str
    priority: str
    created: str
    slot: int | None = None

    def job(self) -> dict[str, Any]:
        """The Job shape :func:`piceli.dev.scheduler.order` reads."""
        return {
            "metadata": {
                "labels": {
                    RUN_LABEL: self.run,
                    REQUESTER_LABEL: self.requester,
                    PRIORITY_LABEL: self.priority,
                },
                "creationTimestamp": self.created,
            }
        }


class HostQueue:
    """The slots and waiting runs of one host (see the module doc)."""

    #: 0.142.0: sends the holds that end here
    #: (:class:`piceli.dev.telemetry.HoldReport`), for a host with ``report``.
    report: Any = None

    def _hold_ended(
        self, record: Mapping[str, Any], waiting: Sequence[Entry] | None = None
    ) -> None:
        """0.142.0: this queue just removed the hold ``record`` (``waiting``:
        the runs queued then; ``None``: read now). Never raises."""
        if self.report is None:
            return
        try:
            found = self.waiting() if waiting is None else waiting
            self.report.ended(record, _summaries(found))
        except Exception:  # telemetry never stops a run or a hold
            pass

    def running(self) -> list[Entry]:  # pragma: no cover - interface
        raise NotImplementedError

    def waiting(self) -> list[Entry]:  # pragma: no cover - interface
        raise NotImplementedError

    def ended(self) -> list[dict[str, Any]]:
        """0.101.0: runs the host ended because their client went away."""
        return []

    def hold(self) -> dict[str, Any] | None:
        """0.103.0: the host's live hold, or ``None`` (an expired one is
        removed)."""
        return None

    def take_hold(self, record: Mapping[str, Any], image: str = "") -> bool:
        """0.103.0: hold the host with ``record``; ``False`` when a live hold
        is already there (an expired one is removed and taken over)."""
        raise NotImplementedError  # pragma: no cover - interface

    def release_hold(self, only: Mapping[str, Any] | None = None) -> bool:
        """0.103.0: remove the hold (only ``only``, when given: a hold taken
        since by someone else stays); whether one was removed."""
        raise NotImplementedError  # pragma: no cover - interface

    def builds(self) -> list[str]:
        """0.103.0: the ids of the ``builder serve`` builds running here."""
        return []


def _summaries(entries: Sequence[Entry]) -> list[dict[str, Any]]:
    return [
        {
            "run": item.run,
            "requester": item.requester,
            "priority": item.priority,
            "created_at": item.created,
        }
        for item in entries
    ]


def _same_hold(found: Mapping[str, Any] | None, only: Mapping[str, Any]) -> bool:
    return found is not None and all(
        str(found.get(key) or "") == str(only.get(key) or "") for key in ("by", "at")
    )


def queue_position(
    queue_waiting: Sequence[Entry], running: Sequence[Entry], run: str
) -> int:
    """``run``'s 0-based place among the waiting runs, in start order."""
    from piceli.dev.scheduler import order

    ordered = order([e.job() for e in queue_waiting], [e.job() for e in running])
    names = [job["metadata"]["labels"][RUN_LABEL] for job in ordered]
    return names.index(run) if run in names else len(names)


def _ordered(
    waiting: Sequence[Entry], running: Sequence[Entry]
) -> list[Mapping[str, Any]]:
    from piceli.dev.scheduler import order

    return order([e.job() for e in waiting], [e.job() for e in running])


def queue_view(queue: HostQueue, slots: int) -> dict[str, Any]:
    """0.101.0: a host's running and waiting runs, each waiting one with
    its place and why it waits (``waiting_for``), and its ended records.
    0.103.0: and its ``hold`` (while held, every waiting run says so)."""
    from piceli.dev.scheduler import admit, round_running, run_of, waiting_for

    hold = queue.hold()  # 0.103.0
    held = None if hold is None else {"cause": HELD, "message": hold_text(hold)}
    running = queue.running()
    waiting = queue.waiting()
    running_jobs = [item.job() for item in running]
    ordered = _ordered(waiting, running)
    taken = {item.slot for item in running}
    free = len([n for n in range(slots) if n not in taken])
    starting = {run_of(job) for job in admit(ordered, running_jobs, free, held=held)}
    by_run = {item.run: item for item in waiting}
    listed = []
    for index, job in enumerate(ordered):
        item = by_run[run_of(job)]
        listed.append(
            {
                "run": item.run,
                "requester": item.requester,
                "priority": item.priority,
                "created_at": item.created or None,
                "position": index + 1,
                "waiting_for": "its turn (starting)"
                if item.run in starting
                else waiting_for(
                    held,
                    slots,
                    len(running),
                    priority=item.priority,
                    round_running=round_running(running_jobs),
                ),
            }
        )
    return {
        "running": [
            {
                "run": item.run,
                "requester": item.requester,
                "priority": item.priority,
                "slot": item.slot,
            }
            for item in running
        ],
        "waiting": listed,
        "ended": queue.ended(),
        # 0.103.0: the host's live hold (piceli dev hold), or None.
        "hold": hold,
    }


def acquire(
    queue: HostQueue,
    entry: Entry,
    slots: int,
    claim: Callable[[int], bool],
    *,
    timeout: float,
    on_wait: Callable[[str], None],
    clock: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
    poll: float = 1.0,
    host: str = "host",
    queued: dict[str, Any] | None = None,
) -> int:
    """Wait for ``entry``'s turn and a free slot, then ``claim`` it.

    ``entry`` is already registered as waiting. Returns the slot. 0.103.0:
    while the host is held it waits (its line says who holds it, until when
    and why). 0.143.0: ``queued`` gets who was ahead of it and what it waited
    for (:func:`piceli.dev.scheduler.who_is_ahead`).

    :raises DevError: ``dev-queue-timeout``.
    """
    from piceli.dev.scheduler import (
        admit,
        freed_by,
        round_running,
        run_of,
        who_is_ahead,
    )

    deadline = clock() + timeout
    shown = ""
    queued = {} if queued is None else queued
    queued.update(who_is_ahead([], []))
    before: tuple[Any, Any] | None = None  # the hold and the runs it saw last
    while True:
        hold = queue.hold()  # 0.103.0: nothing starts on a held host
        running = queue.running()
        waiting = queue.waiting()
        if not any(item.run == entry.run for item in waiting):
            waiting = [*waiting, entry]
        taken = {item.slot for item in running}
        free = [n for n in range(slots) if n not in taken]
        place = queue_position(waiting, running, entry.run)
        running_jobs = [item.job() for item in running]
        # 0.101.0: one admission rule with the cluster scheduler's.
        ordered = _ordered(waiting, running)
        starts = admit(ordered, running_jobs, len(free), held=hold)
        if any(run_of(job) == entry.run for job in starts):
            for slot in free:
                if claim(slot):
                    if before is not None:
                        queued.update(freed_by(*before, running_jobs))
                    return slot
        if before is None:
            queued.update(who_is_ahead(running_jobs, ordered[:place]))
        before = (hold, running_jobs)
        state = (
            f"queued #{place + 1} of {len(waiting)} on {host} "
            f"({len(running)}/{slots} busy)"
        )
        if hold is not None:
            state += f": {hold_text(hold)}"
        elif entry.priority != "round" and round_running(running_jobs):
            state += f": {ROUND_WAIT}"
        if state != shown:
            shown = state
            on_wait(state)
        if clock() >= deadline:
            raise DevError(
                "dev-queue-timeout", f"no free slot on {host} within {timeout:.0f}s"
            )
        sleep(poll)


def still_running(queue: HostQueue) -> list[dict[str, Any]]:
    """0.103.0: what runs on the host: each run (``run``, ``requester``,
    ``priority``) and each ``builder serve`` build (``build``)."""
    return [
        *(
            {"run": item.run, "requester": item.requester, "priority": item.priority}
            for item in queue.running()
        ),
        *({"build": build} for build in queue.builds()),
    ]


def describe_running(items: Sequence[Mapping[str, Any]]) -> str:
    """0.103.0: what :func:`still_running` found, in one line."""
    return ", ".join(
        f"build {item['build']}"
        if "build" in item
        else f"run {item.get('run')} ({item.get('requester')}, {item.get('priority')})"
        for item in items
    )


def drain(
    queue: HostQueue,
    *,
    timeout: float,
    on_wait: Callable[[str], None] = lambda _line: None,
    clock: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
    poll: float = 2.0,
) -> list[dict[str, Any]]:
    """0.103.0: wait until nothing runs on the held host, at most
    ``timeout`` seconds; what still runs then (empty: drained)."""
    deadline = clock() + timeout
    shown = ""
    while True:
        found = still_running(queue)
        if not found or clock() >= deadline:
            return found
        line = f"waiting for {describe_running(found)} to end"
        if line != shown:
            shown = line
            on_wait(line)
        sleep(min(poll, max(deadline - clock(), 0.0)))


#: 0.104.0: how a hold of the builder node says it also holds a machine-mate.
MATE_NOTE = "machine {machine}, held with {host}"


def machine_mates(dev: DevBuilds, host: BuildHost) -> list[BuildHost]:
    """0.104.0: the docker and native hosts that declare the same ``machine``
    as ``host`` (none when it declares none), in declaration order."""
    if not host.machine:
        return []
    return [
        item
        for item in dev.hosts
        if item.name != host.name
        and item.kind != "cluster"
        and item.machine == host.machine
    ]


def host_queue(host: BuildHost) -> HostQueue:
    """0.103.0: a docker or native host's queue (the cluster's builder node
    has none of its own: see :class:`ClusterQueue`)."""
    if host.kind == "docker":
        return DockerQueue(ContainerCli(host))
    root = Path(
        host.state_dir or Path.home() / ".cache" / "piceli" / "dev" / host.name
    ).expanduser()
    return FileQueue(root / "queue", host)


def _hold_report(host: BuildHost | None) -> Any:
    """0.142.0: what sends ``host``'s holds, or ``None`` without ``report``."""
    if host is None or not host.report:
        return None
    from piceli.dev.telemetry import HoldReport, reports_of

    return HoldReport(host) if reports_of(host) else None


class ClusterQueue(HostQueue):
    """0.104.0: the cluster's builder node as a queue that can be held: its
    runs are the Jobs running, its hold the ``piceli-dev-hold`` ConfigMap
    that the dev scheduler reads (:meth:`piceli.dev.cluster.DevCluster.hold`)."""

    def __init__(self, port: Any) -> None:
        self.port = port

    def running(self) -> list[Entry]:
        from piceli.dev.scheduler import run_of, state_of

        found = []
        for job in self.port.jobs():
            if state_of(job) != "running":
                continue
            labels = (job.get("metadata") or {}).get("labels") or {}
            found.append(
                Entry(
                    run_of(job),
                    str(labels.get(REQUESTER_LABEL) or ""),
                    str(labels.get(PRIORITY_LABEL) or "agent"),
                    str((job.get("metadata") or {}).get("creationTimestamp") or ""),
                )
            )
        return found

    def waiting(self) -> list[Entry]:
        return []

    def builds(self) -> list[str]:
        """0.151.0: the image build Jobs of the GitOps controller."""
        listed = getattr(self.port, "image_builds", None)
        return list(listed()) if callable(listed) else []

    def hold(self) -> dict[str, Any] | None:
        return live_hold(self.port.hold())

    def take_hold(self, record: Mapping[str, Any], image: str = "") -> bool:
        return bool(self.port.take_hold(dict(record)))

    def release_hold(self, only: Mapping[str, Any] | None = None) -> bool:
        found = self.port.hold()
        if found is None or (only is not None and not _same_hold(found, only)):
            return False
        self.port.release_hold()
        return True


class MachineQueue(HostQueue):
    """0.104.0: a hold of the builder node, which also holds every docker and
    native host that declares the same machine.

    The node's hold (``primary``, a :class:`ClusterQueue`) is the one that
    counts: it is what ``hold()`` says and what a second hold meets. Each mate
    gets a hold of its own in its own queue, saying which hold it follows, so
    its admission, its ``builder serve`` and ``piceli dev hosts`` need nothing
    new. :meth:`drain` (through ``running`` and ``builds``) waits for the node
    and for every mate. A mate that cannot be held undoes the whole hold."""

    def __init__(
        self,
        primary: HostQueue,
        host: BuildHost,
        mates: Sequence[tuple[BuildHost, HostQueue]],
    ) -> None:
        self.primary = primary
        self.host = host
        self.mates = list(mates)
        self._taken: list[tuple[BuildHost, HostQueue, dict[str, Any]]] = []

    def running(self) -> list[Entry]:
        return [
            *self.primary.running(),
            *(entry for _host, queue in self.mates for entry in queue.running()),
        ]

    def waiting(self) -> list[Entry]:
        return []

    def builds(self) -> list[str]:
        return [
            *self.primary.builds(),
            *(build for _host, queue in self.mates for build in queue.builds()),
        ]

    def hold(self) -> dict[str, Any] | None:
        return self.primary.hold()

    def _mate_record(
        self, record: Mapping[str, Any], mate: BuildHost
    ) -> dict[str, Any]:
        note = MATE_NOTE.format(machine=self.host.machine, host=self.host.name)
        return {
            **{k: v for k, v in record.items() if k != "machine"},
            "host": mate.name,
            "reason": f"{record.get('reason')} ({note})"[:200],
        }

    def _follows(self, hold: Mapping[str, Any] | None) -> bool:
        note = MATE_NOTE.format(machine=self.host.machine, host=self.host.name)
        return hold is not None and str(hold.get("reason") or "").endswith(f"({note})")

    def take_hold(self, record: Mapping[str, Any], image: str = "") -> bool:
        if not self.primary.take_hold(record, image):
            return False
        self._taken = []
        try:
            for mate, queue in self.mates:
                own = self._mate_record(record, mate)
                if not queue.take_hold(own, mate.image or image):
                    current = queue.hold()
                    raise DevError(
                        HELD,
                        f"build host {mate.name} (machine {self.host.machine}) is "
                        + (hold_text(current) if current else "held by someone else"),
                    )
                self._taken.append((mate, queue, own))
        except Exception:
            self.release_hold(only=record)
            raise
        return True

    def release_hold(self, only: Mapping[str, Any] | None = None) -> bool:
        released = self.primary.release_hold(only)
        for _mate, queue, own in list(self._taken):
            try:
                queue.release_hold(only=own)
            except DevError:  # it ends at its own ``until``
                pass
        if only is None:  # --release: every mate that follows the node's hold
            for _mate, queue in self.mates:
                try:
                    if self._follows(queue.hold()):
                        queue.release_hold()
                except DevError:
                    pass
        self._taken = []
        return released


class FileQueue(HostQueue):
    """A native host's queue: lock files in ``directory`` (this machine)."""

    def __init__(self, directory: Path, host: BuildHost | None = None) -> None:
        self.directory = directory
        self.report = _hold_report(host)  # 0.142.0
        (directory / "slots").mkdir(parents=True, exist_ok=True)
        (directory / "waiting").mkdir(parents=True, exist_ok=True)
        self.held: dict[int, int] = {}

    def ended_path(self, run: str) -> Path:
        """0.101.0: where a run's supervisor records that its client left."""
        return self.directory / "ended" / f"{run}.json"

    def ended(self) -> list[dict[str, Any]]:
        found = []

        def written(path: Path) -> float:
            try:
                return path.stat().st_mtime
            except OSError:
                return 0.0

        paths = sorted(
            (self.directory / "ended").glob("*.json"), key=written, reverse=True
        )
        for index, path in enumerate(paths):
            if index >= MAX_ENDED:
                path.unlink(missing_ok=True)
                continue
            try:
                value = json.loads(path.read_text())
            except (OSError, ValueError):
                continue
            if isinstance(value, dict):
                found.append({"run": path.stem, **value})
        return found

    @property
    def hold_path(self) -> Path:
        """0.103.0: the host's hold (``state_dir/queue/hold.json``)."""
        return self.directory / "hold.json"

    def _read_hold(self) -> dict[str, Any] | None:
        try:
            value = json.loads(self.hold_path.read_text())
        except FileNotFoundError:
            return None
        except (OSError, ValueError):
            value = None
        return value if isinstance(value, dict) else {}

    def hold(self) -> dict[str, Any] | None:
        found = self._read_hold()
        if found is None:
            return None
        live = live_hold(found)
        if live is None:  # expired or unreadable: no hold, removed
            try:
                self.hold_path.unlink()
            except FileNotFoundError:  # another reader removed it (and says so)
                return None
            self._hold_ended(found)
        return live

    def take_hold(self, record: Mapping[str, Any], image: str = "") -> bool:
        # Written whole, then linked into place: the link fails when a hold
        # is there (as O_EXCL would), and no reader sees it half written.
        partial = self.directory / f".hold-{os.getpid()}-{time.time_ns()}.json"
        partial.write_text(json.dumps(dict(record), sort_keys=True))
        try:
            for _attempt in range(2):
                try:
                    os.link(partial, self.hold_path)
                    return True
                except FileExistsError:
                    if self.hold() is not None:
                        return False
            return False
        finally:
            partial.unlink(missing_ok=True)

    def release_hold(self, only: Mapping[str, Any] | None = None) -> bool:
        found = self._read_hold()
        if found is None:
            return False
        if only is not None and not _same_hold(found, only):
            return False
        waiting = self.waiting() if self.report is not None else None
        try:
            self.hold_path.unlink()
        except FileNotFoundError:  # it expired and another reader removed it
            return True
        self._hold_ended(found, waiting)
        return True

    def _alive(self, pid: int) -> bool:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return False
        except PermissionError:
            return True
        return True

    def register(self, entry: Entry) -> None:
        path = self.directory / "waiting" / f"{entry.run}.json"
        path.write_text(json.dumps({**entry.__dict__, "pid": os.getpid()}))

    def unregister(self, run: str) -> None:
        (self.directory / "waiting" / f"{run}.json").unlink(missing_ok=True)

    def waiting(self) -> list[Entry]:
        found = []
        for path in sorted((self.directory / "waiting").glob("*.json")):
            try:
                value = json.loads(path.read_text())
            except (OSError, ValueError):
                continue
            if not self._alive(int(value.pop("pid", 0) or 0)):
                path.unlink(missing_ok=True)  # its client died
                continue
            found.append(Entry(**{k: value.get(k) for k in Entry.__dataclass_fields__}))
        return found

    def running(self) -> list[Entry]:
        found = []
        for lock in sorted((self.directory / "slots").glob("*.lock")):
            slot = int(lock.stem)
            if slot in self.held:
                meta = self._meta(slot)
                if meta is not None:
                    found.append(meta)
                continue
            descriptor = os.open(lock, os.O_RDWR | os.O_CREAT, 0o600)
            try:
                fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError:
                meta = self._meta(slot)
                found.append(meta or Entry("?", "?", "normal", "", slot))
                continue
            finally:
                os.close(descriptor)
        return found

    def _meta(self, slot: int) -> Entry | None:
        try:
            value = json.loads((self.directory / "slots" / f"{slot}.json").read_text())
        except (OSError, ValueError):
            return None
        return Entry(**{k: value.get(k) for k in Entry.__dataclass_fields__})

    def claim(self, slot: int, entry: Entry) -> bool:
        descriptor = os.open(
            self.directory / "slots" / f"{slot}.lock", os.O_RDWR | os.O_CREAT, 0o600
        )
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            os.close(descriptor)
            return False
        self.held[slot] = descriptor
        (self.directory / "slots" / f"{slot}.json").write_text(
            json.dumps({**entry.__dict__, "slot": slot})
        )
        return True

    def release(self, slot: int) -> None:
        descriptor = self.held.pop(slot, None)
        if descriptor is not None:
            (self.directory / "slots" / f"{slot}.json").unlink(missing_ok=True)
            os.close(descriptor)


# ------------------------------------------------------------------ docker


class ContainerCli:
    """A Docker-compatible CLI for one host (local, ``ssh://`` or a context)."""

    def __init__(
        self,
        host: BuildHost,
        runner: Callable[..., subprocess.CompletedProcess[bytes]] = subprocess.run,
        popen: Callable[..., subprocess.Popen[bytes]] = subprocess.Popen,
    ) -> None:
        self.host = host
        self.runner = runner
        self.popen = popen

    def argv(self, *args: str) -> list[str]:
        context = self.host.engine_context()  # 0.105.0: ssh from another machine
        prefix = [self.host.cli]
        if context and "://" in context:
            prefix += ["--host", context]
        elif context:
            prefix += ["--context", context]
        return [*prefix, *args]

    def run(
        self, *args: str, input: bytes | None = None, timeout: float = 120
    ) -> subprocess.CompletedProcess[bytes]:
        try:
            return self.runner(
                self.argv(*args),
                input=input,
                capture_output=True,
                timeout=timeout,
                check=False,
            )
        except FileNotFoundError:
            raise _unavailable(self.host, f"{self.host.cli} is not installed") from None
        except subprocess.TimeoutExpired:
            raise _unavailable(
                self.host, f"{self.host.cli} {args[0] if args else ''} timed out"
            ) from None

    def text(self, *args: str, timeout: float = 120) -> str:
        done = self.run(*args, timeout=timeout)
        return done.stdout.decode("utf-8", "replace") if done.returncode == 0 else ""

    def platform(self, timeout: float = 15) -> str:
        """The engine's own platform (``linux/arm64``).

        :raises DevError: ``dev-host-unavailable`` (no engine reachable).
        """
        done = self.run("info", "--format", "{{.Architecture}}", timeout=timeout)
        if done.returncode != 0:
            detail = done.stderr.decode("utf-8", "replace").strip().splitlines()
            raise _unavailable(self.host, (detail[-1] if detail else "no engine")[:200])
        arch = done.stdout.decode().strip()
        return _ARCH.get(arch, f"linux/{arch}")


def _labels(text: str) -> dict[str, str]:
    found = {}
    for part in text.split(","):
        key, sep, value = part.partition("=")
        if sep:
            found[key.strip()] = value.strip()
    return found


class DockerQueue(HostQueue):
    """A docker host's queue: its containers (see the module doc)."""

    def __init__(self, cli: ContainerCli) -> None:
        self.cli = cli
        self.host = cli.host.name
        self.report = _hold_report(cli.host)  # 0.142.0

    def _list(self, label: str) -> list[dict[str, Any]]:
        listed = self.cli.text(
            "ps", "-a",
            "--filter", f"label={HOST_LABEL}={self.host}",
            "--filter", f"label={label}",
            "--format", "{{.Names}}\t{{.State}}\t{{.Labels}}\t{{.Status}}",
        )  # fmt: skip
        found = []
        for line in listed.splitlines():
            name, _, rest = line.partition("\t")
            state, _, rest = rest.partition("\t")
            labels, _, status = rest.partition("\t")
            found.append(
                {
                    "name": name,
                    "state": state,
                    "labels": _labels(labels),
                    "status": status,
                }
            )
        return found

    @staticmethod
    def _entry(item: Mapping[str, Any]) -> Entry:
        labels = item["labels"]
        slot = labels.get(SLOT_LABEL)
        return Entry(
            labels.get(RUN_LABEL, "?"),
            labels.get(REQUESTER_LABEL, "?"),
            labels.get(PRIORITY_LABEL, "normal"),
            labels.get(CREATED_LABEL, ""),
            int(slot) if slot is not None and slot.isdigit() else None,
        )

    def running(self) -> list[Entry]:
        # An exited slot container is not busy: claiming its slot removes it
        # once it is stale (its client died; see DockerPort._reap).
        return [
            self._entry(item)
            for item in self._list(SLOT_LABEL)
            if item["state"] in {"running", "created", "restarting", "paused"}
        ]

    def waiting(self) -> list[Entry]:
        return [
            self._entry(item)
            for item in self._list(WAIT_LABEL)
            if item["state"] == "running"
        ]

    def ended(self) -> list[dict[str, Any]]:
        """0.101.0: exited slot containers whose client went away (kept
        until their slot is claimed again)."""
        return [
            {
                "run": self._entry(item).run,
                "state": "cancelled",
                "reason": CLIENT_GONE,
                "status": item["status"],
            }
            for item in self._list(SLOT_LABEL)
            if item["state"] == "exited"
            and item["status"].startswith(f"Exited ({CLIENT_GONE_EXIT})")
        ]

    def _hold_labels(self) -> dict[str, str] | None:
        raw = self.cli.text(
            "inspect", "--format", "{{json .Config.Labels}}", hold_name(self.host)
        )
        if not raw.strip():
            return None
        try:
            value = json.loads(raw)
        except ValueError:
            return {}
        if not isinstance(value, dict):
            return {}
        return {str(k): str(v) for k, v in value.items()}

    def _hold_of(self, labels: Mapping[str, str]) -> dict[str, Any]:
        return {"host": self.host} | {
            key: labels.get(label, "") for key, label in HOLD_LABELS.items()
        }

    def hold(self) -> dict[str, Any] | None:
        labels = self._hold_labels()
        if labels is None:
            return None
        live = live_hold(self._hold_of(labels))
        if live is None:  # expired: no hold, removed
            self._remove_hold(self._hold_of(labels))
        return live

    def _remove_hold(
        self, record: Mapping[str, Any], waiting: Sequence[Entry] | None = None
    ) -> None:
        """Remove the marker. 0.142.0: the engine answers ``rm`` with the name
        it removed, so of several clients only that one reports its end."""
        done = self.cli.run("rm", "-f", hold_name(self.host), timeout=60)
        if done.returncode == 0 and (done.stdout or b"").strip():
            self._hold_ended(record, waiting)

    def take_hold(self, record: Mapping[str, Any], image: str = "") -> bool:
        """The marker is a container created from ``image`` (one the host
        has for its runs; pulled first when it is missing), never started."""
        if self.cli.run("image", "inspect", image, timeout=60).returncode != 0:
            pulled = self.cli.run("pull", image, timeout=1800)
            if pulled.returncode != 0:
                tail = pulled.stderr.decode("utf-8", "replace").strip()[-200:]
                raise _unavailable(self.cli.host, f"cannot pull {image}: {tail}")
        argv = [
            "create", "--name", hold_name(self.host),
            "--label", f"{HOST_LABEL}={self.host}",
            "--label", f"{HOLD_LABEL}=1",
            *(
                item
                for key, label in HOLD_LABELS.items()
                for item in ("--label", f"{label}={record.get(key) or ''}")
            ),
            "--network", "none", image,
        ]  # fmt: skip
        for _attempt in range(2):
            done = self.cli.run(*argv, timeout=120)
            if done.returncode == 0:
                return True
            message = done.stderr.decode("utf-8", "replace")
            if "already in use" not in message and "Conflict" not in message:
                raise _unavailable(
                    self.cli.host, f"cannot create the hold: {message.strip()[-300:]}"
                )
            if self.hold() is not None:  # an expired one is removed: try again
                return False
        return False

    def release_hold(self, only: Mapping[str, Any] | None = None) -> bool:
        labels = self._hold_labels()
        if labels is None:
            return False
        if only is not None and not _same_hold(self._hold_of(labels), only):
            return False
        self._remove_hold(
            self._hold_of(labels), self.waiting() if self.report is not None else None
        )
        return True

    def builds(self) -> list[str]:
        return [
            item["labels"].get(BUILD_LABEL) or "?"
            for item in self._list(BUILD_LABEL)
            if item["state"] in {"running", "created", "restarting", "paused"}
        ]


def slot_name(host: str, slot: int) -> str:
    return f"piceli-dev-{host}-{slot}"


def hold_name(host: str) -> str:
    """0.103.0: the hold marker of a docker host."""
    return f"piceli-dev-{host}-hold"


def wait_name(host: str, run: str) -> str:
    return f"piceli-dev-{host}-wait-{run}"


def _env(job: Mapping[str, Any]) -> dict[str, str]:
    container = job["spec"]["template"]["spec"]["containers"][0]
    return {item["name"]: item["value"] for item in container.get("env") or ()}


@dataclass
class _Started:
    """A run this port started: its container and slot."""

    container: str
    slot: int
    waiter: subprocess.Popen[bytes] | None = None
    lifeline: Lifeline | None = None


class Lifeline:
    """0.101.0: a docker run's client touching the run's heartbeat file.

    One ``docker exec -i`` stays open into the run's container; a thread
    sends it a line every ``beat`` seconds and it touches
    :data:`HEARTBEAT_FILE` for each. When the client dies the lines stop
    (and the exec's input closes), so the file goes stale and the run's
    supervisor ends the run. A dropped exec is started again.
    """

    def __init__(
        self, cli: ContainerCli, container: str, *, beat: float = BEAT_SECONDS
    ) -> None:
        self.cli = cli
        self.container = container
        self.beat = beat
        self.stopping = False
        self.process: subprocess.Popen[bytes] | None = None
        self.thread = threading.Thread(
            target=self._loop, name=f"piceli-lifeline-{container}", daemon=True
        )

    def start(self) -> Lifeline:
        self.thread.start()
        return self

    def _open(self) -> subprocess.Popen[bytes] | None:
        try:
            return self.cli.popen(
                self.cli.argv(
                    "exec", "-i", self.container,
                    "python3", "-I", "-c", TOUCH_SOURCE, HEARTBEAT_FILE,
                ),
                stdin=subprocess.PIPE,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )  # fmt: skip
        except OSError:
            return None

    def _loop(self) -> None:
        wake = threading.Event()
        while not self.stopping:
            process = self.process
            if process is None or process.poll() is not None:
                process = self.process = self._open()
            try:
                if process is not None and process.stdin is not None:
                    process.stdin.write(b".\n")
                    process.stdin.flush()
            except (OSError, ValueError):
                pass  # opened again on the next beat
            wake.wait(self.beat)

    def stop(self) -> None:
        self.stopping = True
        process = self.process
        if process is None:
            return
        try:
            if process.stdin is not None:
                process.stdin.close()
            process.wait(timeout=10)
        except (OSError, subprocess.TimeoutExpired):
            process.kill()


class DockerPort:
    """The client's port on a docker build host (see the module doc).

    ``create`` keeps the run's Job (built by :func:`piceli.dev.jobs.run_job`
    as for the cluster); ``wait_started`` waits in the host's queue, then
    starts the run's container in its slot.
    """

    def __init__(
        self,
        host: BuildHost,
        dev: DevBuilds,
        *,
        cli: ContainerCli | None = None,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
        poll: float = 1.0,
        platform: str | None = None,
        cache_volume: str = CACHE_VOLUME,
    ) -> None:
        self.host = host
        self.dev = dev
        self.cache_volume = cache_volume
        self.cli = cli or ContainerCli(host)
        self.queue = DockerQueue(self.cli)
        self.clock = clock
        self.sleep = sleep
        self.poll = poll
        self.platform = platform
        self.jobs: dict[str, dict[str, Any]] = {}
        self.started: dict[str, _Started] = {}
        #: 0.143.0: who was ahead of each run, and what it waited for.
        self.queued: dict[str, dict[str, Any]] = {}

    # ------------------------------------------------------------ setup
    def _image(self, job: Mapping[str, Any]) -> str:
        return self.host.image or str(
            job["spec"]["template"]["spec"]["containers"][0]["image"]
        )

    def _ensure(self, image: str, on_wait: Callable[[str], None]) -> None:
        if self.cli.run("image", "inspect", image, timeout=60).returncode != 0:
            on_wait(f"pulling the run image on {self.host.name}")
            pulled = self.cli.run("pull", *self._platform_args(), image, timeout=1800)
            if pulled.returncode != 0:
                tail = pulled.stderr.decode("utf-8", "replace").strip()[-200:]
                raise _unavailable(self.host, f"cannot pull the run image: {tail}")
        volume = self.cache_volume
        if self.cli.run("volume", "inspect", volume, timeout=60).returncode != 0:
            self.cli.run("volume", "create", volume, timeout=60)
        # The image's user owns the cache (the volume starts root's). 0.56.0:
        # every run, so a volume another mount created first is fixed too.
        done = self.cli.run(
            "run", "--rm", "--user", "0", "-v", f"{volume}:/cache",
            "--entrypoint", "chown", image, "65532:65532", "/cache",
            timeout=600,
        )  # fmt: skip
        if done.returncode != 0:
            tail = done.stderr.decode("utf-8", "replace").strip()[-200:]
            raise _unavailable(
                self.host, f"cannot give the cache volume to the run user: {tail}"
            )

    def _platform_args(self) -> list[str]:
        return ["--platform", self.platform] if self.platform else []

    # ------------------------------------------------------------ port
    def create(self, job: dict[str, Any]) -> None:
        run = job["metadata"]["labels"][RUN_LABEL]
        self.jobs[run] = job

    def wait_started(
        self,
        run: str,
        timeout: float,
        on_wait: Callable[[str], None],
        unschedulable_timeout: float | None = None,  # 0.35.0: no scheduler here
    ) -> str:
        job = self.jobs[run]
        labels = job["metadata"]["labels"]
        image = self._image(job)
        self._ensure(image, on_wait)
        entry = Entry(
            run,
            labels.get(REQUESTER_LABEL, "anonymous"),
            labels.get(PRIORITY_LABEL, "agent"),
            _iso_ms(time.time()),
        )
        waiter = self._wait(entry, image)
        try:
            slot = acquire(
                self.queue,
                entry,
                self.host.slots,
                lambda n: self._claim(n, entry, job, image),
                timeout=timeout,
                on_wait=on_wait,
                clock=self.clock,
                sleep=self.sleep,
                poll=self.poll,
                host=self.host.name,
                queued=self.queued.setdefault(run, {}),
            )
        finally:
            self._stop_waiting(waiter)
        container = slot_name(self.host.name, slot)
        self.started[run] = _Started(
            container, slot, lifeline=Lifeline(self.cli, container).start()
        )
        self._record_start(container, entry, job)  # 0.103.0
        if json.loads(_env(job)["PICELI_DEV_SPEC"]).get("sources"):
            self._wait_for_have(container)
        return container

    def _record_start(
        self, container: str, entry: Entry, job: Mapping[str, Any]
    ) -> None:
        """0.103.0: append the run's queue history record to the host's
        cache volume, through the run's own container. Never fails the run."""
        from piceli.dev.jobs import PROFILE_LABEL

        labels = job["metadata"]["labels"]
        record = history_record(
            self.host.name,
            entry,
            labels.get(PROFILE_LABEL),
            time.time(),
            self.host.machine,
            self.host.transport(),
        )
        try:
            self.cli.run(
                "exec", "-i", container, "python3", "-I", "-c", HISTORY_SOURCE,
                f"/cache/{HISTORY_FILE}", str(MAX_HISTORY),
                input=json.dumps(record, sort_keys=True).encode(), timeout=30,
            )  # fmt: skip
        except DevError:
            pass  # a lost record, never a failed run

    def _wait(self, entry: Entry, image: str) -> subprocess.Popen[bytes]:
        """An attached container that marks ``entry`` waiting; it exits (and is
        removed) when this client closes its stdin or dies."""
        name = wait_name(self.host.name, entry.run)
        try:
            waiter = self.cli.popen(
                self.cli.argv(
                    "run", "--rm", "-i", "--name", name,
                    "--label", f"{HOST_LABEL}={self.host.name}",
                    "--label", f"{WAIT_LABEL}=1",
                    "--label", f"{RUN_LABEL}={entry.run}",
                    "--label", f"{REQUESTER_LABEL}={entry.requester}",
                    "--label", f"{PRIORITY_LABEL}={entry.priority}",
                    "--label", f"{CREATED_LABEL}={entry.created}",
                    "--network", "none", "--memory", "32m",
                    "--entrypoint", "python3", image,
                    "-c", "import sys; sys.stdin.read()",
                ),
                stdin=subprocess.PIPE,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )  # fmt: skip
        except FileNotFoundError:
            raise _unavailable(self.host, f"{self.host.cli} is not installed") from None
        deadline = self.clock() + 60
        while self.clock() < deadline:
            if waiter.poll() is not None:
                raise _unavailable(self.host, "the queue marker did not start")
            if any(item.run == entry.run for item in self.queue.waiting()):
                return waiter
            self.sleep(0.2)
        self._stop_waiting(waiter)
        raise _unavailable(self.host, "the queue marker did not start in 60s")

    def _stop_waiting(self, waiter: subprocess.Popen[bytes] | None) -> None:
        if waiter is None:
            return
        try:
            if waiter.stdin is not None:
                waiter.stdin.close()
            waiter.wait(timeout=20)
        except (OSError, subprocess.TimeoutExpired):
            waiter.kill()

    def _claim(
        self, slot: int, entry: Entry, job: Mapping[str, Any], image: str
    ) -> bool:
        name = slot_name(self.host.name, slot)
        argv = self._run_argv(name, slot, entry, job, image)
        started = self.cli.run(*argv, timeout=300)
        if started.returncode == 0:
            return True
        message = started.stderr.decode("utf-8", "replace")
        if "already in use" in message or "Conflict" in message:
            self._reap(name)
            return False
        raise _unavailable(self.host, f"cannot start the run: {message.strip()[-300:]}")

    def _reap(self, name: str) -> None:
        """Free a slot left by a client that died (its container exited a
        while ago and nobody removed it)."""
        raw = self.cli.text("inspect", "--format", "{{json .State}}", name)
        try:
            state = json.loads(raw or "{}")
        except ValueError:
            return
        if state.get("Running") or not state.get("FinishedAt"):
            return
        if state.get("ExitCode") == CLIENT_GONE_EXIT:
            # 0.101.0: its supervisor ended it, its client is gone: free now.
            self.cli.run("rm", "-f", name, timeout=60)
            return
        try:
            finished = (
                datetime.strptime(str(state["FinishedAt"])[:19], "%Y-%m-%dT%H:%M:%S")
                .replace(tzinfo=UTC)
                .timestamp()
            )
        except ValueError:
            return
        if time.time() - finished > STALE_SECONDS:
            self.cli.run("rm", "-f", name, timeout=60)

    def _run_argv(
        self, name: str, slot: int, entry: Entry, job: Mapping[str, Any], image: str
    ) -> list[str]:
        from piceli.dev.model import bytes_of

        env = _env(job)
        spec = json.loads(env["PICELI_DEV_SPEC"])
        # No API server to cut off here; the container is the boundary.
        spec["isolation_check"] = False
        # 0.35.0: the disk floor is a node's (DiskPressure); a host keeps the budget.
        spec.pop("cache_min_free_ratio", None)
        if self.host.cache_max:  # 0.48.0: the host's own budget
            spec["cache_max_bytes"] = bytes_of(self.host.cache_max)
        container = job["spec"]["template"]["spec"]["containers"][0]
        limits = (container.get("resources") or {}).get("limits") or {}
        memory = self.host.memory or limits.get("memory")
        argv = [
            "run", "-d", "--name", name,
            "--label", f"{HOST_LABEL}={self.host.name}",
            "--label", f"{SLOT_LABEL}={slot}",
            "--label", f"{RUN_LABEL}={entry.run}",
            "--label", f"{REQUESTER_LABEL}={entry.requester}",
            "--label", f"{PRIORITY_LABEL}={entry.priority}",
            "--label", f"{CREATED_LABEL}={entry.created}",
            "--user", "65532:65532",
            "--cap-drop", "ALL",
            "--security-opt", "no-new-privileges",
            "--pids-limit", "16384",
            "-v", f"{self.cache_volume}:/cache",
            "-e", f"PICELI_DEV_SPEC={json.dumps(spec, sort_keys=True)}",
            "-e", f"PICELI_DEV_WORK={WORK}",
            "-e", f"HOME={WORK}/home",
            "-e", f"TMPDIR={WORK}/tmp",
            "-e", f"PICELI_DEV_WRAPPER={self._wrapper()}",
            "-e", f"PICELI_DEV_SUPERVISOR={supervisor_source()}",
            *self._platform_args(),
        ]  # fmt: skip
        if memory:
            argv += ["--memory", str(bytes_of(str(memory)))]
        if self.host.cpu:
            argv += ["--cpus", str(self.host.cpu).rstrip("m")]
        nix = ""
        if spec.get("nix"):
            # 0.24: the host's Nix, read-only: its store and its daemon's
            # socket; builds run in the daemon's own sandbox on the host.
            argv += [*NIX_MOUNT]
            nix = f'export PATH="$PATH:{NIX_PATH}"; '
        fetch = (
            'PICELI_DEV_ROLE=fetch python3 -I -c "$PICELI_DEV_WRAPPER"; '
            if spec.get("sources")
            else ""
        )
        # 0.101.0: the run under its supervisor (the container's first
        # process), which ends it when the client's heartbeat stops.
        inner = f'{nix}{fetch}exec python3 -I -c "$PICELI_DEV_WRAPPER"'
        argv += ["-e", f"PICELI_DEV_RUN={inner}"]
        script = (
            f"mkdir -p {WORK}/home {WORK}/tmp; "
            'exec python3 -I -c "$PICELI_DEV_SUPERVISOR" '
            f"--heartbeat {HEARTBEAT_FILE} --stale {STALE_BEAT_SECONDS:g} "
            f"--grace {GRACE_SECONDS:g} --run {entry.run} "
            '-- sh -c "$PICELI_DEV_RUN"'
        )
        return [*argv, "--entrypoint", "sh", image, "-c", script]

    @staticmethod
    def _wrapper() -> str:
        from piceli.dev.jobs import wrapper_source

        return wrapper_source()

    def _wait_for_have(self, container: str) -> None:
        deadline = self.clock() + 300
        while self.clock() < deadline:
            if self._exec(container, ["test", "-e", f"{WORK}/have.json"]) == 0:
                return
            if not self._running(container):
                return
            self.sleep(0.3)

    def _running(self, container: str) -> bool:
        return (
            self.cli.text(
                "inspect", "--format", "{{.State.Running}}", container
            ).strip()
            == "true"
        )

    def _exec(
        self,
        container: str,
        command: list[str],
        stdin: Iterator[bytes] | None = None,
        stdout: Callable[[bytes], Any] | None = None,
        timeout: float = 600,
    ) -> int:
        data = b"".join(stdin) if stdin is not None else None
        args = ["exec", *(["-i"] if data is not None else []), container, *command]
        try:
            done = self.cli.run(*args, input=data, timeout=timeout)
        except DevError as error:
            raise DevError(
                "dev-upload-failed", f"exec in the run's container failed: {error}",
                failed=True,
            ) from None  # fmt: skip
        if stdout is not None:
            stdout(done.stdout)
        return done.returncode

    def have(self, pod: str) -> dict[str, Any] | None:
        output = bytearray()
        if self._exec(pod, ["cat", f"{WORK}/have.json"], stdout=output.extend) != 0:
            return None
        try:
            value = json.loads(bytes(output).decode() or "null")
        except ValueError:
            return None
        return value if isinstance(value, dict) else None

    def upload(
        self,
        pod: str,
        archive: Path,
        sha256: str | None = None,
        progress: Callable[[int, int, float], None] = lambda _s, _t, _e: None,
    ) -> dict[str, Any]:
        from piceli.dev.cluster import upload_chunks

        return upload_chunks(
            lambda command, stdin: self._exec(pod, command, stdin=stdin, timeout=300),
            archive,
            sha256,
            progress,
            root=WORK,
        )

    def download(self, pod: str, dest: Path) -> None:
        dest.parent.mkdir(parents=True, exist_ok=True)
        copied = self.cli.run(
            "cp", f"{pod}:{WORK}/out/artifacts.tar.gz", str(dest), timeout=1800
        )
        self._exec(pod, ["touch", f"{WORK}/out/collected"])
        if copied.returncode != 0:
            raise DevError(
                "dev-upload-failed", "the artifacts could not be copied", failed=True
            )

    def follow(self, pod: str, on_line: Callable[[str], None]) -> None:
        """Every line of the run's output until its container ends; a dropped
        stream is resumed (the lines already seen are skipped)."""
        seen = 0
        for _attempt in range(20):
            process = self.cli.popen(
                self.cli.argv("logs", "-f", pod),
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
            )
            assert process.stdout is not None
            for count, raw in enumerate(process.stdout, start=1):
                if count > seen:
                    seen = count
                    on_line(raw.decode("utf-8", "replace").rstrip("\n"))
            process.wait()
            if not self._running(pod):
                return
            self.sleep(1.0)

    def ended(self, run: str) -> dict[str, Any]:
        started = self.started.get(run)
        if started is None:
            return {"reason": "dev-run-cancelled"}
        raw = self.cli.text("inspect", "--format", "{{json .State}}", started.container)
        if not raw.strip():
            return {"reason": "dev-run-cancelled"}
        try:
            state = json.loads(raw)
        except ValueError:
            return {"reason": "dev-run-failed"}
        if state.get("OOMKilled"):  # 0.138.0: with the limit and what to do
            return out_of_memory(*self._memory_and_jobs(started.container))
        if state.get("ExitCode") == CLIENT_GONE_EXIT:
            return {"reason": CLIENT_GONE}
        return {
            "reason": "dev-run-failed",
            "message": "the run's container ended without a result "
            f"(exit {state.get('ExitCode')})",
        }

    def _memory_and_jobs(self, container: str) -> tuple[int | None, str | None]:
        """The container's memory limit and its ``CARGO_BUILD_JOBS``."""
        raw = self.cli.text(
            "inspect", "--format",
            '{"memory": {{json .HostConfig.Memory}}, "env": {{json .Config.Env}}}',
            container,
        )  # fmt: skip
        try:
            found = json.loads(raw)
            env = [str(item).partition("=") for item in found["env"] or ()]
            spec: dict[str, Any] = next(
                (
                    json.loads(value)
                    for name, _, value in env
                    if name == "PICELI_DEV_SPEC"
                ),
                {},
            )
            limit = int(found["memory"] or 0) or None
        except (ValueError, KeyError, TypeError):
            return None, None
        return limit, (spec.get("env") or {}).get("CARGO_BUILD_JOBS")

    def delete(self, run: str) -> None:
        started = self.started.pop(run, None)
        if started is not None:
            if started.lifeline is not None:
                started.lifeline.stop()
            self.cli.run("rm", "-f", started.container, timeout=120)
        self.cli.run("rm", "-f", wait_name(self.host.name, run), timeout=60)


# ------------------------------------------------------------------ native


class NativePort:
    """The client's port on a native build host: the wrapper as a process of
    this machine (no container), its cache and queue under ``state_dir``."""

    def __init__(
        self,
        host: BuildHost,
        dev: DevBuilds,
        *,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
        poll: float = 0.5,
        python: str = sys.executable,
        grace: float = GRACE_SECONDS,
    ) -> None:
        self.host = host
        self.grace = grace
        self.dev = dev
        self.root = Path(
            host.state_dir or Path.home() / ".cache" / "piceli" / "dev" / host.name
        ).expanduser()
        self.queue = FileQueue(self.root / "queue", host)
        self.clock = clock
        self.sleep = sleep
        self.poll = poll
        self.python = python
        self.jobs: dict[str, dict[str, Any]] = {}
        self.slots: dict[str, int] = {}
        self.queued: dict[str, dict[str, Any]] = {}  # 0.143.0
        self.processes: dict[str, subprocess.Popen[bytes]] = {}
        self.cancelled: set[str] = set()

    def _work(self, run: str) -> Path:
        return self.root / "work" / run

    def create(self, job: dict[str, Any]) -> None:
        self.jobs[job["metadata"]["labels"][RUN_LABEL]] = job

    def _environment(self, run: str, role: str | None = None) -> dict[str, str]:
        from piceli.dev.jobs import wrapper_source  # noqa: F401 (same source)

        spec = json.loads(_env(self.jobs[run])["PICELI_DEV_SPEC"])
        spec["isolation_check"] = False
        spec.pop("cache_min_free_ratio", None)  # 0.35.0: a node's floor
        if self.host.cache_max:  # 0.48.0: the host's own budget
            from piceli.dev.model import bytes_of

            spec["cache_max_bytes"] = bytes_of(self.host.cache_max)
        # This machine's own rustup honours rust-toolchain.toml itself, and
        # its own ~/.cargo already holds the crates.
        spec["provision_toolchains"] = False
        spec["own_cargo_home"] = True
        env = {
            **os.environ,
            "PICELI_DEV_SPEC": json.dumps(spec, sort_keys=True),
            "PICELI_DEV_WORK": str(self._work(run)),
            "PICELI_DEV_CACHE": str(self.root / "cache"),
        }
        if role:
            env["PICELI_DEV_ROLE"] = role
        return env

    def wait_started(
        self,
        run: str,
        timeout: float,
        on_wait: Callable[[str], None],
        unschedulable_timeout: float | None = None,  # 0.35.0: no scheduler here
    ) -> str:
        from piceli.dev.jobs import wrapper_source

        labels = self.jobs[run]["metadata"]["labels"]
        entry = Entry(
            run,
            labels.get(REQUESTER_LABEL, "anonymous"),
            labels.get(PRIORITY_LABEL, "agent"),
            _iso_ms(time.time()),
        )
        self.queue.register(entry)
        try:
            slot = acquire(
                self.queue,
                entry,
                self.host.slots,
                lambda n: self.queue.claim(n, entry),
                timeout=timeout,
                on_wait=on_wait,
                clock=self.clock,
                sleep=self.sleep,
                poll=self.poll,
                host=self.host.name,
                queued=self.queued.setdefault(run, {}),
            )
        finally:
            self.queue.unregister(run)
        self.slots[run] = slot
        self._record_start(entry)  # 0.103.0
        work = self._work(run)
        work.mkdir(parents=True, exist_ok=True)
        (self.root / "cache").mkdir(parents=True, exist_ok=True)
        source = wrapper_source()
        spec = json.loads(_env(self.jobs[run])["PICELI_DEV_SPEC"])
        if spec.get("sources"):
            subprocess.run(
                [self.python, "-I", "-c", source],
                env=self._environment(run, "fetch"),
                capture_output=True,
                timeout=600,
                check=False,
            )
        # 0.101.0: the wrapper under its supervisor, which ends it when this
        # client goes away (the pipe on its input closes). The supervisor
        # also holds the slot's lock until the run's processes are gone.
        self.processes[run] = subprocess.Popen(
            [
                self.python, "-I", "-c", supervisor_source(),
                "--stdin", "--grace", f"{self.grace:g}", "--run", run,
                "--record", str(self.queue.ended_path(run)),
                "--remove", str(work),
                "--", self.python, "-I", "-c", source,
            ],
            env=self._environment(run),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            start_new_session=True,
            pass_fds=tuple(
                descriptor
                for held, descriptor in self.queue.held.items()
                if held == slot
            ),
        )  # fmt: skip
        return run

    def _record_start(self, entry: Entry) -> None:
        """0.103.0: append the run's queue history record
        (``state_dir/queue/history.jsonl``). Never fails the run."""
        from piceli.dev.jobs import PROFILE_LABEL

        labels = self.jobs[entry.run]["metadata"]["labels"]
        record = history_record(
            self.host.name,
            entry,
            labels.get(PROFILE_LABEL),
            time.time(),
            self.host.machine,
            self.host.transport(),
        )
        try:
            append_history(native_history_path(self.queue), record)
        except OSError:
            pass  # a lost record, never a failed run

    def have(self, pod: str) -> dict[str, Any] | None:
        try:
            value = json.loads((self._work(pod) / "have.json").read_text())
        except (OSError, ValueError):
            return None
        return value if isinstance(value, dict) else None

    def upload(
        self,
        pod: str,
        archive: Path,
        sha256: str | None = None,
        progress: Callable[[int, int, float], None] = lambda _s, _t, _e: None,
    ) -> dict[str, Any]:
        began = time.monotonic()
        upload = self._work(pod) / "upload"
        upload.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(archive, upload / ".tree.tar.gz")
        os.replace(upload / ".tree.tar.gz", upload / "tree.tar.gz")
        if sha256:
            (upload / "tree.sha256").write_text(sha256)
        (upload / "ready").touch()
        size = archive.stat().st_size
        progress(size, size, time.monotonic() - began)
        return {
            "bytes": size,
            "chunks": 1,
            "retries": 0,
            "seconds": round(time.monotonic() - began, 3),
        }

    def download(self, pod: str, dest: Path) -> None:
        out = self._work(pod) / "out"
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(out / "artifacts.tar.gz", dest)
        (out / "collected").touch()

    def follow(self, pod: str, on_line: Callable[[str], None]) -> None:
        process = self.processes.get(pod)
        if process is None or process.stdout is None:
            return
        for raw in process.stdout:
            on_line(raw.decode("utf-8", "replace").rstrip("\n"))
        process.wait()

    def ended(self, run: str) -> dict[str, Any]:
        if run in self.cancelled or run not in self.processes:
            return {"reason": "dev-run-cancelled"}
        if self.processes[run].returncode == CLIENT_GONE_EXIT:
            return {"reason": CLIENT_GONE}
        return {"reason": "dev-run-failed"}

    def delete(self, run: str) -> None:
        process = self.processes.pop(run, None)
        if process is not None and process.poll() is None:
            self.cancelled.add(run)
            # The supervisor ends the run's processes (SIGTERM, then SIGKILL
            # after its grace), then itself.
            try:
                os.killpg(process.pid, 15)
                process.wait(timeout=self.grace + 10)
            except (ProcessLookupError, subprocess.TimeoutExpired):
                try:
                    os.killpg(process.pid, 9)
                except ProcessLookupError:
                    pass
        if process is not None and process.stdin is not None:
            try:
                process.stdin.close()
            except OSError:
                pass
        slot = self.slots.pop(run, None)
        if slot is not None:
            self.queue.release(slot)
        shutil.rmtree(self._work(run), ignore_errors=True)


# ------------------------------------------------------------------ history

#: 0.103.0: queue history records a docker or native host keeps (the newest).
MAX_HISTORY = 1000
#: 0.103.0: a docker host's queue history, in its cache volume.
HISTORY_FILE = "queue-history.jsonl"
#: 0.103.0: what a docker run's ``docker exec`` runs to append one record
#: (its input) to the history file (``argv[1]``), keeping the newest
#: ``argv[2]`` lines, under a lock (runs start at once on several slots).
HISTORY_SOURCE = (
    "import fcntl,sys\n"
    "new=sys.stdin.read().strip()\n"
    "with open(sys.argv[1],'a+') as f:\n"
    " fcntl.flock(f,fcntl.LOCK_EX); f.seek(0)\n"
    " kept=[l for l in f.read().splitlines() if l.strip()]+[new]\n"
    " f.seek(0); f.truncate()\n"
    " f.write(''.join(l+'\\n' for l in kept[-int(sys.argv[2]):]))\n"
)
#: 0.103.0: what reads it back (nothing when there is no file yet).
HISTORY_READ_SOURCE = (
    "import sys\n"
    "try:\n sys.stdout.write(open(sys.argv[1]).read())\n"
    "except FileNotFoundError:\n pass\n"
)


def machine_text(host: BuildHost) -> str:
    """0.105.0: ``machine shop-1`` and, when the host declares ``ssh``, how
    this client reaches it (``local socket`` or ``ssh``); ``""`` without a
    machine."""
    if not host.machine:
        return ""
    transport = host.transport()
    return f"machine {host.machine}" + (
        f" ({'local socket' if transport == 'local' else 'ssh'})" if transport else ""
    )


def history_record(
    host: str,
    entry: Entry,
    profile: str | None,
    started: float,
    machine: str | None = None,
    transport: str | None = None,
) -> dict[str, Any]:
    """0.103.0: one queue history record: ``entry`` asked for a slot on
    ``host`` at ``queued_at`` (its queue entry's creation) and took one at
    ``started`` (seconds since the epoch). 0.105.0: the host's ``machine``
    and the ``transport`` this client used, when the host declares them."""
    queued = _epoch(entry.created) if entry.created else None
    return {
        "run": entry.run,
        "host": host,
        **({"machine": machine} if machine else {}),
        **({"transport": transport} if transport else {}),
        "requester": entry.requester,
        "priority": entry.priority,
        "profile": profile,
        "queued_at": entry.created or None,
        "started_at": _iso_ms(started),
        "queue_wait_seconds": None
        if queued is None
        else round(max(0.0, started - queued), 3),
    }


def append_history(
    path: Path, record: Mapping[str, Any], limit: int = MAX_HISTORY
) -> None:
    """0.103.0: append ``record`` to the history file ``path``, keeping the
    newest ``limit`` lines (the same as :data:`HISTORY_SOURCE`)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a+", encoding="utf-8") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        handle.seek(0)
        kept = [line for line in handle.read().splitlines() if line.strip()]
        kept.append(json.dumps(record, sort_keys=True))
        handle.seek(0)
        handle.truncate()
        handle.write("".join(f"{line}\n" for line in kept[-limit:]))


def parse_history(text: str) -> list[dict[str, Any]]:
    """0.103.0: the records of a history file, oldest first (an unreadable
    line is skipped)."""
    found = []
    for line in text.splitlines():
        try:
            value = json.loads(line)
        except ValueError:
            continue
        if isinstance(value, dict):
            found.append(value)
    return found


def native_history_path(queue: FileQueue) -> Path:
    """0.103.0: a native host's queue history (``state_dir/queue/history.jsonl``)."""
    return queue.directory / "history.jsonl"


def read_history(
    host: BuildHost,
    dev: DevBuilds,
    *,
    cli: ContainerCli | None = None,
    cache_volume: str = CACHE_VOLUME,
) -> list[dict[str, Any]]:
    """0.103.0: a docker or native host's queue history, oldest first (none
    for the cluster's host: its scheduler keeps its own in its status).

    A docker host reads it from its cache volume with the image it already
    has (``--pull never``), never pulling one or creating the volume.

    :raises DevError: ``dev-host-unavailable`` (no engine answers, or the
        history cannot be read).
    """
    if host.kind == "native":
        root = Path(
            host.state_dir or Path.home() / ".cache" / "piceli" / "dev" / host.name
        ).expanduser()
        try:
            text = (root / "queue" / "history.jsonl").read_text()
        except FileNotFoundError:
            return []
        except OSError as error:
            raise _unavailable(
                host, f"its queue history is unreadable ({type(error).__name__})"
            ) from None
        return parse_history(text)
    if host.kind != "docker":
        return []
    cli = cli or ContainerCli(host)
    cli.platform()  # DevError when no engine answers
    if cli.run("volume", "inspect", cache_volume, timeout=60).returncode != 0:
        return []  # no run yet
    done = cli.run(
        "run", "--rm", "--pull", "never", "--network", "none",
        "--user", "65532:65532", "-v", f"{cache_volume}:/cache:ro",
        "--entrypoint", "python3", host.image or dev.image, "-I", "-c",
        HISTORY_READ_SOURCE, f"/cache/{HISTORY_FILE}",
        timeout=120,
    )  # fmt: skip
    if done.returncode != 0:
        raise _unavailable(host, "its queue history is unreadable")
    return parse_history(done.stdout.decode("utf-8", "replace"))


# ------------------------------------------------------------------ choosing


@dataclass
class HostState:
    """A host's health and load, as :func:`candidates` sees it."""

    host: BuildHost
    up: bool
    detail: str = ""
    platforms: tuple[str, ...] = ()
    running: int = 0
    waiting: int = 0
    notes: list[str] = field(default_factory=list)
    #: 0.22.0: :func:`piceli.dev.health.view` (``None``: not tracked here).
    health: dict[str, Any] | None = None
    #: 0.53.0: the host cache's last budget check (:func:`host_cache`).
    cache: dict[str, Any] | None = None
    #: 0.101.0: its runs, waiting runs and why they wait (:func:`queue_view`).
    queue: dict[str, Any] | None = None

    @property
    def hold(self) -> dict[str, Any] | None:
        """0.103.0: the host's live hold (``piceli dev hold``), or ``None``."""
        found = (self.queue or {}).get("hold")
        return dict(found) if isinstance(found, Mapping) else None

    @property
    def quarantined(self) -> str | None:
        """Why the host is quarantined, or ``None``."""
        if self.health and self.health.get("quarantined"):
            return str(self.health.get("reason") or "quarantined")
        return None

    def describe(self) -> dict[str, Any]:
        return {
            "name": self.host.name,
            "kind": self.host.kind,
            **({"machine": self.host.machine} if self.host.machine else {}),
            # 0.105.0: how this client reaches the engine (ssh declared).
            **(
                {"transport": transport} if (transport := self.host.transport()) else {}
            ),
            "up": self.up,
            "detail": self.detail,
            "platforms": list(self.platforms),
            "slots": self.host.slots,
            "running": self.running,
            "waiting": self.waiting,
            "quarantined": self.quarantined is not None,
            "health": self.health,
            # 0.25.0: False: the host only publishes Nix releases.
            "runs": self.host.runs,
            # 0.53.0: its cache use and lineages (docker and native hosts).
            "cache": self.cache,
            # 0.101.0: running and waiting runs (why each waits), ended ones.
            "queue": self.queue,
        }


def native_platform() -> str:
    machine = os.uname().machine
    system = sys.platform
    arch = {"arm64": "arm64", "aarch64": "arm64", "x86_64": "amd64"}.get(
        machine, machine
    )
    return f"{'darwin' if system == 'darwin' else 'linux'}/{arch}"


def _health(host: BuildHost, cli: Any = None) -> dict[str, Any] | None:
    """``host``'s health view (0.22.0); ``None`` when unreadable or untracked."""
    from piceli.dev.health import Health

    try:
        found = Health.of(host, cli)
        return None if found is None else found.view()
    except (DevError, OSError):
        return None


def probe(host: BuildHost, cluster_up: Callable[[], bool] | None = None) -> HostState:
    """Whether ``host`` can take a run now, its queue and its health."""
    if host.kind == "native":
        queue = FileQueue(
            Path(host.state_dir or Path.home() / ".cache/piceli/dev" / host.name)
            .expanduser() / "queue",
            host,
        )  # fmt: skip
        view = queue_view(queue, host.slots)
        return HostState(
            host, True, platforms=tuple(host.platforms) or (native_platform(),),
            running=len(view["running"]), waiting=len(view["waiting"]),
            health=_health(host), queue=view,
        )  # fmt: skip
    if host.kind == "cluster":
        up = cluster_up() if cluster_up is not None else True
        return HostState(
            host, up, "" if up else "the cluster or its builder node is not reachable",
            platforms=tuple(host.platforms),
        )  # fmt: skip
    cli = ContainerCli(host)
    try:
        own = cli.platform()
    except DevError as error:
        return HostState(host, False, str(error))
    view = queue_view(DockerQueue(cli), host.slots)
    return HostState(
        host, True, platforms=tuple(host.platforms) or (own,),
        running=len(view["running"]), waiting=len(view["waiting"]),
        health=_health(host, cli), queue=view,
    )  # fmt: skip


def candidates(
    dev: DevBuilds,
    *,
    requested: str | None = None,
    platform: str | None = None,
    probe: Callable[[BuildHost], HostState] = probe,
) -> list[HostState]:
    """The hosts to try for a run, best first: the requested one only, else
    every host that is up, not quarantined (0.22.0), builds ``platform`` and
    takes runs (0.25.0: not ``runs=False``), one with a free slot first
    (0.103.0: and not held), then by declaration order.

    :raises DevError: ``dev-host-unknown`` (no such host), ``dev-host-unavailable``
        (none is up for the platform).
    """
    # 0.25.0: a host that only publishes is never a default choice.
    hosts = [item for item in dev.hosts if item.runs]
    if requested is not None:
        hosts = [item for item in dev.hosts if item.name == requested]
        if not hosts:
            raise DevError(
                "dev-host-unknown",
                f"no build host {requested!r}; declared: "
                + ", ".join(item.name for item in dev.hosts),
            )
    if not hosts:
        raise DevError(
            UNAVAILABLE,
            "every declared build host only publishes Nix releases (runs=False: "
            + ", ".join(item.name for item in dev.hosts)
            + "); name one with --host, or declare a host that takes runs",
        )
    states = [probe(item) for item in hosts]
    usable = [
        state
        for state in states
        if state.up
        and state.quarantined is None
        and (
            platform is None
            or platform in state.platforms
            or state.host.kind == "docker"  # emulated, slower
        )
    ]
    if not usable:
        detail = "; ".join(
            f"{s.host.name}: "
            + (
                f"quarantined: {s.quarantined} (piceli dev release-host "
                f"{s.host.name} clears it)"
                if s.up and s.quarantined is not None
                else s.detail or "not " + str(platform)
            )
            for s in states
        )
        raise DevError(UNAVAILABLE, f"no build host can take the run ({detail})")
    order = {state.host.name: index for index, state in enumerate(states)}
    usable.sort(
        key=lambda s: (
            # 0.103.0: a held host has no free slot for a new run.
            0 if s.running < s.host.slots and not s.waiting and s.hold is None else 1,
            order[s.host.name],
        )
    )
    return usable


#: 0.53.0: what a host's cache report keeps (its budget check's fields).
_CACHE_FIELDS = (
    "at", "used_bytes", "max_bytes", "over_budget", "held_bytes", "lineages",
)  # fmt: skip


def host_cache(
    host: BuildHost, dev: DevBuilds, *, cache_volume: str = CACHE_VOLUME
) -> dict[str, Any] | None:
    """0.53.0: a docker or native host's cache use and lineages, from the
    budget check its last run wrote (:data:`piceli.dev.pod.BUDGET_FILE`);
    ``None`` when there is none or it is unreadable.

    A docker host reads it from its cache volume with the image it already
    has (``--pull never``), never pulling one."""
    from piceli.dev.pod import BUDGET_FILE

    try:
        if host.kind == "native":
            root = Path(
                host.state_dir or Path.home() / ".cache" / "piceli" / "dev" / host.name
            ).expanduser()
            text = (root / "cache" / BUDGET_FILE).read_text()
        elif host.kind == "docker":
            cli = ContainerCli(host)
            # 0.56.0: a read never creates the volume (Docker would make it root's)
            if cli.run("volume", "inspect", cache_volume, timeout=60).returncode != 0:
                return None
            done = cli.run(
                "run", "--rm", "--pull", "never", "--network", "none",
                "--user", "65532:65532", "-v", f"{cache_volume}:/cache:ro",
                "--entrypoint", "python3", host.image or dev.image, "-I", "-c",
                f"print(open('/cache/{BUDGET_FILE}').read())",
                timeout=60,
            )  # fmt: skip
            if done.returncode != 0:
                return None
            text = done.stdout.decode("utf-8", "replace")
        else:
            return None
        found = json.loads(text)
    except (DevError, OSError, ValueError):
        return None
    if not isinstance(found, dict):
        return None
    return {key: found[key] for key in _CACHE_FIELDS if key in found}


def clear_host_cache(
    host: BuildHost,
    dev: DevBuilds,
    *,
    lineage: str | None = None,
    crates: Sequence[str] = (),
    registry_src: bool = False,
    cache_volume: str = CACHE_VOLUME,
) -> dict[str, Any]:
    """``piceli dev cache clear --host``: empty a docker or native host's free
    lineages (or only ``crates``); a lineage a run holds is skipped (busy).
    0.77.0: and ``crates``' extracted sources, or with ``registry_src`` only
    extracted sources (:func:`piceli.dev.pod.clear_cache`).

    :raises DevError: ``dev-host-unavailable``, ``dev-cache-clear-failed``.
    """
    from piceli.dev.pod import CLEAR_SCHEMA, RESULT_MARKER, clear_cache

    if host.kind == "native":
        root = Path(
            host.state_dir or Path.home() / ".cache" / "piceli" / "dev" / host.name
        ).expanduser()
        return clear_cache(
            root / "cache", lineage, list(crates), registry_src=registry_src
        )
    from piceli.dev.jobs import wrapper_source

    cli = ContainerCli(host)
    if cli.run("volume", "inspect", cache_volume, timeout=60).returncode != 0:
        # 0.56.0: no volume, nothing to clear (and never create it root's)
        return {"schema": CLEAR_SCHEMA, "cleared": [], "busy": []}
    image = host.image or dev.image
    spec = json.dumps(
        {
            "lineage": lineage,
            "crates": list(crates),
            **({"registry_src": True} if registry_src else {}),
        }
    )
    done = cli.run(
        "run", "--rm", "--user", "65532:65532", "--network", "none",
        "-v", f"{cache_volume}:/cache",
        "-e", f"PICELI_DEV_SPEC={spec}", "-e", "PICELI_DEV_ROLE=clear",
        "--entrypoint", "python3", image, "-I", "-c", wrapper_source(),
        timeout=1800,
    )  # fmt: skip
    for line in reversed(done.stdout.decode("utf-8", "replace").splitlines()):
        if line.startswith(RESULT_MARKER):
            value = json.loads(line[len(RESULT_MARKER) :])
            if isinstance(value, dict):
                return value
    tail = done.stderr.decode("utf-8", "replace").strip()[-300:]
    raise DevError(
        "dev-cache-clear-failed", f"the cache clear on {host.name} failed: {tail}"
    )
