"""The queue of development runs (0.18.0): slots, priorities, fair share.

With a scheduler alive, ``piceli dev run`` creates its Job suspended. Every
tick the scheduler:

1. records each finished run (its wrapper's result from the pod log; a Job
   that ended without one has the reason its pod's status gives, for example
   ``dev-run-out-of-memory`` since 0.138.0, else ``dev-run-failed``; one that
   disappeared before it ended is ``dev-run-cancelled``) and deletes its Job,
   which removes the run's scratch;
2. un-suspends queued runs into the free slots: ``round`` before ``agent``
   before ``normal``; within a priority the requester with the fewest runs
   going first (fair share); then the oldest;
3. publishes ``piceli-dev-status`` (``piceli.dev-status.v1``): slots,
   running and queued runs (with their position), the last 50 finished runs
   and the cache use, plus ``scheduler_at`` (clients suspend their Jobs only
   while it is recent).

0.38.1: while the last reported cache use is over its budget or its disk
under the floor, the queue starts one run at a time and only when none is
running (its start-time eviction trims the cache, which only free lineages
allow); while the builder node is under disk pressure it starts none. The
status says so in ``held``. The scheduler never creates a Job.

0.54.0: each queued run says why it waits (``waiting_for``); a queued run
whose client stopped beating (``piceli.io/dev-client-at``, every 30 s) for
5 minutes, or that waited past its queue timeout, is removed
(``dev-run-abandoned``); a restarted scheduler starts from the last
published cache use and recent runs.

0.101.0: while a ``round`` run is running, ``agent`` and ``normal`` runs
wait (:func:`admit`; ``waiting_for`` says so); several ``round`` runs still
share the slots, and a waiting run keeps its queue timeout. The docker and
native build hosts admit with the same rule (:mod:`piceli.dev.hosts`). A
running run whose client beats while it runs
(``piceli.io/dev-client-beats: running``) and stopped beating for
:data:`CLIENT_GONE_SECONDS` is ended (its Job deleted) and recorded as
cancelled (``dev-run-client-gone``).

0.103.0: :func:`admit` starts nothing on a held build host (``held``,
``piceli dev hold``); :func:`waiting_for` then says who holds it, until when
and why. The cluster's own queue has no hold.

0.104.0: the cluster's builder node can be held too (``piceli dev hold
--host NODE``): while the ``piceli-dev-hold`` ConfigMap says so, the queue
starts no run (``held`` cause ``dev-host-held``, ``waiting_for`` names who
holds it, until when and why); running runs go on. The status's ``held``
carries the ``hold``. A hold that cannot be read counts as none.

0.103.0: each run the scheduler starts gets a queue history record (run,
host, requester, priority, profile, ``queued_at`` its Job's creation,
``started_at`` the tick that un-suspended it, ``queue_wait_seconds``); the
status keeps the newest :data:`MAX_QUEUE_HISTORY` in ``queue_history`` and
a restarted scheduler starts from them. ``piceli cycle report`` reads them,
as it reads the docker and native hosts' own (:mod:`piceli.dev.hosts`).

0.53.0: the status's ``cache`` carries ``lineages``, each lineage as the
last finished run's end-of-run trim saw it (``at`` is its time).

It runs as a thread of the GitOps controller (``piceli gitops run``), or as
``piceli dev schedule``. Importing this module is side-effect free.
"""

from __future__ import annotations

import collections
import json
import time
from collections.abc import Callable, Iterable, Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from piceli.dev.jobs import (
    CLIENT_AT_ANNOTATION,
    CLIENT_BEATS_ANNOTATION,
    LEDGER_ANNOTATION,
    PRIORITY_LABEL,
    PROFILE_LABEL,
    QUEUE_TIMEOUT_ANNOTATION,
    REQUESTER_LABEL,
    RUN_LABEL,
    TRACEPARENT_ANNOTATION,
)
from piceli.dev.model import DevBuilds, bytes_of, cpu_of

STATUS_SCHEMA = "piceli.dev-status.v1"
PRIORITY_RANK = {"round": 0, "agent": 1, "normal": 2}
MAX_RECENT = 50
#: 0.68.0: failed runs stay in the status this long after they left
#: ``recent`` (at most :data:`MAX_FAILED`, so the ConfigMap stays small).
FAILED_SECONDS = 7 * 24 * 3600
MAX_FAILED = 60
#: 0.103.0: queue history records the status keeps (the newest).
MAX_QUEUE_HISTORY = 500
#: Log lines a finished run that did not pass keeps in the status.
RECORDED_TAIL = 30
#: A scheduler silent for longer is not alive: clients start runs at once.
ALIVE_SECONDS = 60
TICK_SECONDS = 3.0
#: 0.54.0: a queued run whose client has not said it waits for this long
#: is abandoned (its client beats every 30 s).
ABANDONED_SECONDS = 300.0
#: 0.54.0: a queued run from an older client (no beat) is abandoned once it
#: waited longer than its queue timeout, or this when it has none.
LEGACY_QUEUE_SECONDS = 7200.0
#: 0.101.0: a running run whose client beats while it runs is ended when its
#: client has not beaten for this long (it beats every 30 s).
CLIENT_GONE_SECONDS = 150.0
CLIENT_GONE = "dev-run-client-gone"
#: 0.142.0: a hold first seen this long after it was taken was not seen from
#: its start: when it drained is unknown.
HOLD_SEEN_SECONDS = 30.0
#: 0.101.0: why an ``agent`` or ``normal`` run waits behind a ``round`` run.
ROUND_WAIT = "a round run is running; agent and normal runs wait for it"


def _iso(seconds: float) -> str:
    return datetime.fromtimestamp(seconds, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _seconds(value: Any) -> float | None:
    if not isinstance(value, str):
        return None
    try:
        return (
            datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ")
            .replace(tzinfo=UTC)
            .timestamp()
        )
    except ValueError:
        return None


def _labels(job: Mapping[str, Any]) -> dict[str, str]:
    return dict((job.get("metadata") or {}).get("labels") or {})


def run_of(job: Mapping[str, Any]) -> str:
    return _labels(job).get(RUN_LABEL, "")


def state_of(job: Mapping[str, Any]) -> str:
    """``queued``, ``running``, ``complete`` or ``failed``."""
    for condition in (job.get("status") or {}).get("conditions") or ():
        if condition.get("status") == "True" and condition.get("type") in {
            "Complete",
            "Failed",
        }:
            return "complete" if condition["type"] == "Complete" else "failed"
    return "queued" if (job.get("spec") or {}).get("suspend") else "running"


def _created(job: Mapping[str, Any]) -> str:
    return str((job.get("metadata") or {}).get("creationTimestamp") or "")


def order(
    queued: Iterable[Mapping[str, Any]], running: Iterable[Mapping[str, Any]]
) -> list[Mapping[str, Any]]:
    """Queued runs in the order they start (see the module doc)."""
    counts = collections.Counter(_labels(job).get(REQUESTER_LABEL) for job in running)
    left = list(queued)
    picked: list[Mapping[str, Any]] = []
    while left:
        best = min(
            left,
            key=lambda job: (
                PRIORITY_RANK.get(_labels(job).get(PRIORITY_LABEL, "agent"), 1),
                counts[_labels(job).get(REQUESTER_LABEL)],
                _created(job),
                run_of(job),
            ),
        )
        left.remove(best)
        picked.append(best)
        counts[_labels(best).get(REQUESTER_LABEL)] += 1
    return picked


def _priority(job: Mapping[str, Any]) -> str:
    return _labels(job).get(PRIORITY_LABEL, "agent")


def round_running(running: Iterable[Mapping[str, Any]]) -> bool:
    """0.101.0: whether a ``round`` run is among ``running``."""
    return any(_priority(job) == "round" for job in running)


def admit(
    ordered: Iterable[Mapping[str, Any]],
    running: Iterable[Mapping[str, Any]],
    free: int,
    *,
    held: Mapping[str, Any] | None = None,
) -> list[Mapping[str, Any]]:
    """0.101.0: the queued runs (in :func:`order`) that start in ``free``
    slots now. While a ``round`` run is running, or one starts here, only
    ``round`` runs start: ``agent`` and ``normal`` runs wait.

    0.103.0: while ``held`` (a build host's hold, ``piceli dev hold``) none
    starts; running runs are not touched."""
    if held is not None:
        return []
    protected = round_running(running)
    picked: list[Mapping[str, Any]] = []
    for job in ordered:
        if len(picked) >= free:
            break
        if protected and _priority(job) != "round":
            continue
        picked.append(job)
        protected = protected or _priority(job) == "round"
    return picked


#: 0.143.0: the runs ahead a waiting run names.
MAX_AHEAD = 10


def _brief(job: Mapping[str, Any]) -> dict[str, Any]:
    labels = _labels(job)
    return {
        "run": run_of(job),
        "requester": labels.get(REQUESTER_LABEL),
        "priority": _priority(job),
    }


def who_is_ahead(
    running: Sequence[Mapping[str, Any]], before: Sequence[Mapping[str, Any]]
) -> dict[str, Any]:
    """0.143.0: what a run found when it asked for a slot: how many runs
    held one (``running``), how many waited in front of it (``waiting``),
    and the first :data:`MAX_AHEAD` of them (``ahead``)."""
    return {
        "running": len(running),
        "waiting": len(before),
        "ahead": [_brief(job) for job in [*running, *before][:MAX_AHEAD]],
    }


def freed_by(
    hold: Mapping[str, Any] | None,
    before: Iterable[Mapping[str, Any]],
    running: Iterable[Mapping[str, Any]],
) -> dict[str, Any]:
    """0.143.0: what a run that starts now waited for in the end: the
    ``hold`` that was there at the last look, else the runs that had a slot
    then (``before``) and have none now (``running``)."""
    if hold is not None:
        return {
            "waited_for": {
                "hold": hold.get("reason") or hold.get("message"),
                "requester": hold.get("by"),
            }
        }
    left = {run_of(job) for job in running}
    ended = [_brief(job) for job in before if run_of(job) not in left]
    return {"waited_for": ended[0]} if ended else {}


def auto_slots(dev: DevBuilds, node: Mapping[str, Any] | None) -> int:
    """``DevBuilds(slots=)``, or what the node's allocatable CPU and memory hold."""
    if isinstance(dev.slots, int):
        return dev.slots
    allocatable = ((node or {}).get("status") or {}).get("allocatable") or {}
    cpu = cpu_of(str(allocatable.get("cpu") or "0")) // max(cpu_of(dev.run_cpu), 0.001)
    memory = bytes_of(str(allocatable.get("memory") or "0")) // max(
        bytes_of(dev.run_memory), 1
    )
    return max(1, int(min(cpu, memory)))


def run_summary(job: Mapping[str, Any], now: float) -> dict[str, Any]:
    labels = _labels(job)
    status = job.get("status") or {}
    body = {
        "run": labels.get(RUN_LABEL),
        "requester": labels.get(REQUESTER_LABEL),
        "priority": labels.get(PRIORITY_LABEL),
        "profile": labels.get(PROFILE_LABEL),
        "created_at": _created(job) or None,
        "started_at": status.get("startTime"),
    }
    created, started = _seconds(body["created_at"]), _seconds(body["started_at"])
    if created is not None:
        body["waited_seconds"] = round((started or now) - created, 1)
    return body


def waiting_for(
    held: Mapping[str, Any] | None,
    slots: int,
    running: int,
    *,
    priority: str = "agent",
    round_running: bool = False,
) -> str:
    """0.54.0: why a queued run has not started, in one line (0.101.0: a
    ``round`` run running holds back ``agent`` and ``normal`` runs; 0.103.0:
    ``held`` is also a build host's hold, its ``message`` the holder)."""
    if held is not None:
        return str(held.get("message") or held.get("cause"))
    if round_running and priority != "round":
        return ROUND_WAIT
    if running >= slots:
        return f"all {slots} slot(s) busy"
    return "its turn (starting)"


def abandoned(job: Mapping[str, Any], now: float) -> bool:
    """0.54.0: whether the client waiting for this queued run is gone."""
    notes = (job.get("metadata") or {}).get("annotations") or {}
    beat = _seconds(notes.get(CLIENT_AT_ANNOTATION))
    created = _seconds(_created(job))
    try:
        patience = float(notes.get(QUEUE_TIMEOUT_ANNOTATION) or LEGACY_QUEUE_SECONDS)
    except ValueError:
        patience = LEGACY_QUEUE_SECONDS
    if created is not None and now - created > patience + ABANDONED_SECONDS:
        return True  # its client gave up waiting long ago
    return beat is not None and now - beat > ABANDONED_SECONDS


def client_gone(job: Mapping[str, Any], now: float) -> bool:
    """0.101.0: whether the client of this running run stopped beating.

    Only a Job whose client says it beats while the run runs
    (:data:`~piceli.dev.jobs.CLIENT_BEATS_ANNOTATION`) is judged; an older
    client beats only while queued."""
    notes = (job.get("metadata") or {}).get("annotations") or {}
    if notes.get(CLIENT_BEATS_ANNOTATION) != "running":
        return False
    beat = _seconds(notes.get(CLIENT_AT_ANNOTATION))
    return beat is not None and now - beat > CLIENT_GONE_SECONDS


def disk_pressure(node: Mapping[str, Any] | None) -> dict[str, Any] | None:
    """0.35.0: ``{node, since, message}`` when ``node``'s ``DiskPressure``
    condition holds, else ``None``."""
    for condition in ((node or {}).get("status") or {}).get("conditions") or ():
        if (
            condition.get("type") == "DiskPressure"
            and condition.get("status") == "True"
        ):
            return {
                "node": str(((node or {}).get("metadata") or {}).get("name") or ""),
                "since": condition.get("lastTransitionTime"),
                "message": str(condition.get("message") or "")[:200] or None,
            }
    return None


class Scheduler:
    """One development-run queue over a port (:class:`piceli.dev.cluster.DevCluster`)."""

    def __init__(
        self,
        port: Any,
        dev: DevBuilds,
        *,
        clock: Callable[[], float] = time.time,
        on_finished: Callable[[dict[str, Any]], None] = lambda _record: None,
        say: Callable[[str], None] = lambda _line: None,
        git_credentials: Callable[[], tuple[str, str, list[str]] | None] | None = None,
        on_hold_ended: Callable[[dict[str, Any]], None] = lambda _record: None,
    ) -> None:
        self.git_credentials = git_credentials
        #: 0.142.0: told once of each hold of the node that ended while this
        #: scheduler ran (``hold``, ``ended_at``, ``how``, ``drained_at``,
        #: ``waited``).
        self.on_hold_ended = on_hold_ended
        self._hold: dict[str, Any] | None = None
        #: 0.142.0: each run's caller's ``traceparent``, from its Job.
        self._callers: dict[str, str] = {}
        #: 0.145.0: each run's :data:`LEDGER_ANNOTATION`, as last seen.
        self._ledger: dict[str, str] = {}
        #: 0.143.0: who was ahead of each run (:func:`who_is_ahead`), and the
        #: hold and the running runs at the last tick.
        self._queued: dict[str, dict[str, Any]] = {}
        self._before: tuple[Any, list[Any]] = (None, [])
        self._git_checked = 0.0
        self.port = port
        self.dev = dev
        self.clock = clock
        self.on_finished = on_finished
        self.say = say
        self.recent: collections.deque[dict[str, Any]] = collections.deque(
            maxlen=MAX_RECENT
        )
        self.seen: dict[str, dict[str, Any]] = {}
        #: 0.68.0: failed runs older than ``recent`` holds, newest first.
        self.failed: list[dict[str, Any]] = []
        self.cache: dict[str, Any] = {}
        self._slots: tuple[float, int] | None = None
        #: 0.35.0: the node's DiskPressure condition while it holds.
        self.node_pressure: dict[str, Any] | None = None
        self._held: dict[str, Any] | None = None
        self._restored = False
        self._hold_read = True
        #: 0.103.0: the runs this scheduler started, newest first.
        self.queue_history: collections.deque[dict[str, Any]] = collections.deque(
            maxlen=MAX_QUEUE_HISTORY
        )

    def record(self, entry: dict[str, Any]) -> None:
        cache = dict(entry.get("cache") or {})
        # 0.38.1: what the run left after its end-of-run trim, when it has it.
        trim = cache.get("trim")
        lineages = None
        if isinstance(trim, Mapping):
            # 0.53.0: the cache's lineages go to the status once, not into
            # every recent run.
            lineages = trim.get("lineages")
            if "lineages" in trim:
                entry = {
                    **entry,
                    "cache": {
                        **cache,
                        "trim": {k: v for k, v in trim.items() if k != "lineages"},
                    },
                }
        if len(self.recent) == MAX_RECENT:
            self._keep_failed(self.recent[-1])
        self.recent.appendleft(entry)
        if isinstance(trim, Mapping) and isinstance(trim.get("used_bytes"), int):
            cache.update(trim)
        used = cache.get("used_bytes")
        if isinstance(used, int):
            self.cache = {
                "used_bytes": used,
                "max_bytes": cache.get("max_bytes"),
                "at": entry.get("finished_at"),
                # 0.35.0: still over budget after eviction, or its disk low.
                **{
                    key: cache[key]
                    for key in (
                        "over_budget",
                        "fs_low",
                        "fs_free_bytes",
                        "fs_total_bytes",
                    )
                    if key in cache
                },
                # 0.53.0: each lineage at the end of that run (piceli dev status).
                **({"lineages": list(lineages)} if isinstance(lineages, list) else {}),
            }

    def _node_hold(self) -> dict[str, Any] | None:
        """0.104.0: the builder node's live hold (``piceli dev hold``)."""
        self._hold_read = True
        read = getattr(self.port, "hold", None)
        if read is None:
            return None
        try:
            found = read()
        except Exception:  # a read, never a reason to stop the queue
            self._hold_read = False
            return None
        return dict(found) if isinstance(found, Mapping) else None

    def held(self) -> dict[str, Any] | None:
        """0.38.1: why new runs are held back (``cause``, ``message``), or
        ``None``: 0.104.0: the node's hold (``dev-host-held``), else the node
        under disk pressure, else the last reported cache
        use over its budget or its disk under the floor."""
        hold = self._node_hold()
        if hold is not None:  # 0.104.0
            from piceli.dev.hosts import HELD, hold_text

            return {"cause": HELD, "message": hold_text(hold), "hold": hold}
        if self.node_pressure:
            return {
                "cause": "node-disk-pressure",
                "message": f"node {self.node_pressure.get('node')} is under disk "
                "pressure; piceli dev cache clear frees the cache",
            }
        if self.cache.get("over_budget") or self.cache.get("fs_low"):
            gib = 2**30
            used = int(self.cache.get("used_bytes") or 0)
            limit = int(self.cache.get("max_bytes") or 0)
            return {
                "cause": "cache-over-budget",
                "message": f"the cache holds {used / gib:.1f} GiB of a "
                f"{limit / gib:.1f} GiB budget"
                + (", its disk is nearly full" if self.cache.get("fs_low") else "")
                + "; one run at a time until a run's eviction trims it",
            }
        return None

    def _watch_hold(
        self,
        hold: Mapping[str, Any] | None,
        running: list[Mapping[str, Any]],
        waiting: list[Mapping[str, Any]],
        now: float,
    ) -> None:
        """0.142.0: follow the node's hold from tick to tick: when it drained,
        who waited behind it, and its end (:attr:`on_hold_ended`). A hold this
        scheduler did not see from its start has no drain time; one that
        ended while no scheduler ran is not told."""
        from piceli.dev.telemetry import waited_for

        seen = self._hold
        if seen is not None and (
            hold is None
            or any(hold.get(key) != seen["hold"].get(key) for key in ("by", "at"))
        ):
            until = _seconds(seen["hold"].get("until")) or now
            ended = min(now, until)
            self._hold = None
            try:
                self.on_hold_ended(
                    {
                        "hold": {**seen["hold"], "host": self.dev.node or "cluster"},
                        "ended_at": ended,
                        "how": "expired" if until <= now else "released",
                        "drained_at": seen["drained_at"],
                        "waited": list(seen["waited"].values()),
                    }
                )
            except Exception:  # telemetry never stops the queue
                pass
        if hold is None:
            return
        if self._hold is None:
            taken = _seconds(hold.get("at")) or now
            self._hold = {
                "hold": dict(hold),
                "drained_at": None,
                "waited": {},
                "from_start": now - taken <= HOLD_SEEN_SECONDS,
            }
        current = self._hold
        if current["from_start"] and current["drained_at"] is None and not running:
            current["drained_at"] = now
        for item in waited_for(hold, [run_summary(job, now) for job in waiting], now):
            current["waited"][item["run"]] = item

    def slots(self) -> int:
        now = self.clock()
        if self._slots is None or now - self._slots[0] > 60:
            try:
                node = self.port.node(self.dev.node) if self.dev.node else None
            except Exception:  # a read, never a reason to stop the queue
                node = None
            self.node_pressure = disk_pressure(node)
            self._slots = (now, auto_slots(self.dev, node))
        return self._slots[1]

    def restore(self) -> None:
        """0.54.0: start from the last published status (the cache use and
        recent runs), so a restarted scheduler does not show an empty cache."""
        self._restored = True
        try:
            status = self.port.status() or {}
        except Exception:  # a read, never a reason to stop the queue
            return
        if not self.cache and isinstance(status.get("cache"), dict):
            self.cache = dict(status["cache"])
        if not self.recent:
            for entry in reversed(list(status.get("recent") or ())[:MAX_RECENT]):
                if isinstance(entry, dict):
                    self.recent.appendleft(entry)
        if not self.failed:
            self.failed = [
                dict(item)
                for item in list(status.get("failed") or ())[:MAX_FAILED]
                if isinstance(item, dict)
            ]
        if not self.queue_history:  # 0.103.0
            kept = list(status.get("queue_history") or ())[:MAX_QUEUE_HISTORY]
            for item in reversed(kept):
                if isinstance(item, dict):
                    self.queue_history.appendleft(dict(item))

    def _record_start(self, job: Mapping[str, Any], now: float) -> None:
        """0.103.0: the queue history record of a run this tick starts: from
        its Job's creation (the admission request) to now."""
        labels = _labels(job)
        created = _created(job) or None
        queued = _seconds(created)
        self.queue_history.appendleft(
            {
                "run": labels.get(RUN_LABEL),
                "host": self.dev.node or "cluster",
                "requester": labels.get(REQUESTER_LABEL),
                "priority": labels.get(PRIORITY_LABEL, "agent"),
                "profile": labels.get(PROFILE_LABEL),
                "queued_at": created,
                "started_at": _iso(now),
                "queue_wait_seconds": None
                if queued is None
                else round(max(0.0, now - queued), 3),
            }
        )

    def _published_failed(self) -> list[dict[str, Any]]:
        self._trim_failed()
        return list(self.failed)

    def _keep_failed(self, entry: Mapping[str, Any]) -> None:
        """0.68.0: a run leaving ``recent`` stays in ``failed`` when it did
        not pass (cancelled runs aside), for :data:`FAILED_SECONDS`."""
        if entry.get("state") in ("passed", "cancelled"):
            return
        self.failed.insert(0, dict(entry))
        self._trim_failed()

    def _trim_failed(self) -> None:
        cutoff = self.clock() - FAILED_SECONDS
        self.failed = [
            item
            for item in self.failed
            if (_seconds(item.get("finished_at")) or 0) >= cutoff
        ][:MAX_FAILED]

    def _finish(
        self,
        job: Mapping[str, Any],
        state: str,
        now: float,
        code: str = "dev-run-cancelled",
    ) -> None:
        run = run_of(job)
        entry = {**self.seen.get(run, {}), **run_summary(job, now)}
        result = self.port.result(run) if state != "cancelled" else None
        load = result.get("host_load") if result is not None else None
        if result is not None:
            if result.get("memory"):  # 0.143.0: what it needed, measured
                entry["memory"] = result["memory"]
            entry.update(
                {
                    key: result.get(key)
                    for key in (
                        "state",
                        "exit_code",
                        "reason",
                        "durations",
                        "tests",
                        "timeline",
                    )
                }
            )
            cache = dict(result.get("cache") or {})
            cache.pop("lineage_dir", None)
            entry["cache"] = cache
            if result.get("state") != "passed":
                entry["log_tail"] = list(result.get("log_tail") or ())[-RECORDED_TAIL:]
                # 0.19: the cause survives a tail that only shows the end.
                if result.get("first_error"):
                    entry["first_error"] = list(result["first_error"])[:RECORDED_TAIL]
                # 0.67.0: what ended it, so a later look needs no log.
                # 0.138.0: and what its memory limit was.
                for key in ("signal", "cause", "health", "message", "memory"):
                    if result.get(key):
                        entry[key] = result[key]
        elif state == "cancelled":
            entry.update(state="cancelled", reason=code, exit_code=None)
        else:
            entry.update(state="error", reason="dev-run-failed", exit_code=None)
            try:  # 0.138.0: its pod's status says why (its memory limit)
                entry.update(self.port.failure(run) or {})
            except Exception:  # a read, never a reason to stop the queue
                pass
        entry["finished_at"] = _iso(now)
        self.record(entry)
        self.seen.pop(run, None)
        caller = self._callers.pop(run, None)
        ahead = self._queued.pop(run, None)
        ledger = _ledger_facts(self._ledger.pop(run, None))
        cpu = result.get("cpu") if result is not None else None
        try:
            self.on_finished(
                {
                    **entry,
                    # 0.142.0: for its trace; not in the published status.
                    **({"node": self.dev.node} if self.dev.node else {}),
                    **({"traceparent": caller} if caller else {}),
                    # 0.143.0: the same.
                    **({"queue": ahead} if ahead else {}),
                    **({"host_load": load} if load else {}),
                    # 0.145.0: the same.
                    **({"cpu": cpu} if cpu else {}),
                    **({"ledger": ledger} if ledger else {}),
                }
            )
        except Exception:  # telemetry never stops the queue
            pass
        self.say(f"dev run {run}: {entry.get('state')}")

    def sync_git_secret(self, now: float) -> None:
        """Keep ``piceli-dev-git`` equal to the controller's own Git
        credentials (a rotated token reaches runs within a minute)."""
        if self.git_credentials is None or now - self._git_checked < 60:
            return
        self._git_checked = now
        found = self.git_credentials()
        if found is not None and self.port.put_git_secret(*found):
            self.say("dev scheduler: runs' Git credentials updated")

    def tick(self) -> dict[str, Any]:
        """Record, start and publish once; the published status."""
        now = self.clock()
        if not self._restored:
            self.restore()
        try:
            self.sync_git_secret(now)
        except Exception as error:  # never stops the queue
            self.say(
                f"dev scheduler: Git credentials not synced ({type(error).__name__})"
            )
        jobs = self.port.jobs()
        current = {run_of(job) for job in jobs}
        for job in jobs:  # 0.142.0: kept: a cancelled run's Job is gone
            notes = (job.get("metadata") or {}).get("annotations") or {}
            if notes.get(LEDGER_ANNOTATION):  # 0.145.0
                self._ledger[run_of(job)] = str(notes[LEDGER_ANNOTATION])
            if notes.get(TRACEPARENT_ANNOTATION):
                self._callers[run_of(job)] = str(notes[TRACEPARENT_ANNOTATION])[:64]
        for run in [r for r in self.seen if r not in current]:
            self._finish({"metadata": {"labels": {RUN_LABEL: run}}}, "cancelled", now)
        for run in [r for r in self._callers if r not in current]:
            del self._callers[run]  # its Job is gone and its end was told
        for run in [r for r in self._queued if r not in current]:
            del self._queued[run]
        for run in [r for r in self._ledger if r not in current]:
            del self._ledger[run]
        queued, running = [], []
        for job in jobs:
            state = state_of(job)
            if state in {"complete", "failed"}:
                self._finish(job, state, now)
                try:
                    self.port.delete(run_of(job))
                except Exception:  # the Job's TTL removes it
                    pass
            elif state == "queued" and abandoned(job, now):
                # 0.54.0: its client left; it never holds a place again.
                self._finish(job, "cancelled", now, code="dev-run-abandoned")
                try:
                    self.port.delete(run_of(job))
                except Exception:  # tried again next tick
                    pass
            elif state == "queued":
                queued.append(job)
            elif client_gone(job, now):
                # 0.101.0: its client is gone; deleting the Job ends its pod.
                self._finish(job, "cancelled", now, code=CLIENT_GONE)
                try:
                    self.port.delete(run_of(job))
                except Exception:  # tried again next tick
                    pass
            else:
                running.append(job)
        slots = self.slots()
        waiting = order(queued, running)
        held = self.held()
        free = max(0, slots - len(running))
        if held is not None:
            # 0.38.1: one run at a time, none under disk pressure.
            free = (
                0
                if held["cause"] in ("node-disk-pressure", "dev-host-held") or running
                else 1
            )
            if waiting and held != self._held:
                self.say(f"dev scheduler: runs held: {held['message']}")
        self._held = held
        if self._hold_read:  # a failed read says nothing about the hold
            self._watch_hold((held or {}).get("hold"), running, waiting, now)
        was_running = list(running)
        for job in admit(waiting, running, free):
            known = self._queued.get(run_of(job))
            if known is None:  # it never waited
                self._queued[run_of(job)] = who_is_ahead([], [])
            else:
                known.update(freed_by(*self._before, was_running))
            self.port.unsuspend(run_of(job))
            self._record_start(job, now)  # 0.103.0
            job["spec"]["suspend"] = False
            running.append(job)
            self.say(f"dev run {run_of(job)}: started")
        waiting = [job for job in waiting if (job.get("spec") or {}).get("suspend")]
        for index, job in enumerate(waiting):
            if run_of(job) not in self._queued:
                self._queued[run_of(job)] = who_is_ahead(running, waiting[:index])
        self._before = (
            None if held is None else {**held, **(held.get("hold") or {})},
            list(running),
        )
        for job in running:
            self.seen[run_of(job)] = run_summary(job, now)
        for job in waiting:
            self.seen[run_of(job)] = run_summary(job, now)
        document = {
            "schema": STATUS_SCHEMA,
            "scheduler_at": _iso(now),
            "node": self.dev.node,
            "slots": slots,
            "running": [run_summary(job, now) for job in running],
            "queued": [
                {
                    **run_summary(job, now),
                    "position": index + 1,
                    "waiting_for": waiting_for(
                        held,
                        slots,
                        len(running),
                        priority=_priority(job),
                        round_running=round_running(running),
                    ),
                }
                for index, job in enumerate(waiting)
            ],
            "recent": list(self.recent),
            **({"failed": failed} if (failed := self._published_failed()) else {}),
            # 0.103.0: when each started run asked for a slot and took one.
            **(
                {"queue_history": list(self.queue_history)}
                if self.queue_history
                else {}
            ),
            "cache": dict(self.cache),
            # 0.35.0: the node is under disk pressure (runs cannot start).
            **(
                {"node_disk_pressure": self.node_pressure} if self.node_pressure else {}
            ),
            **({"held": held} if held else {}),
        }
        self.port.publish(document)
        return document


def _ledger_facts(text: str | None) -> dict[str, Any]:
    """0.145.0: a run's :data:`LEDGER_ANNOTATION` (``{}``: none, or not one)."""
    from piceli.dev.ledger import MAX_FACTS, clean

    if not text or len(text) > MAX_FACTS:
        return {}
    try:
        return clean(json.loads(text))
    except ValueError:
        return {}


def alive(document: Mapping[str, Any] | None, now: float) -> bool:
    """Whether a scheduler published ``document`` recently."""
    at = _seconds((document or {}).get("scheduler_at"))
    return at is not None and now - at < ALIVE_SECONDS


def loop(
    scheduler_for: Callable[[], Scheduler | None],
    *,
    stop: Callable[[], bool],
    sleep: Callable[[float], None] = time.sleep,
    log: Callable[[str], None] = lambda _line: None,
) -> None:
    """Tick every few seconds while ``scheduler_for()`` gives a scheduler
    (``None``: development builds are not installed; checked every minute)."""
    scheduler: Scheduler | None = None
    checked = 0.0
    while not stop():
        if scheduler is None and time.monotonic() - checked >= 60:
            checked = time.monotonic()
            try:
                scheduler = scheduler_for()
            except Exception as error:
                log(f"dev scheduler: not started ({type(error).__name__})")
        if scheduler is not None:
            try:
                scheduler.tick()
            except Exception as error:  # rebuilt (a rotated token) and retried
                log(f"dev scheduler: tick failed ({type(error).__name__})")
                scheduler, checked = None, 0.0
        sleep(TICK_SECONDS)


def git_credentials_of(
    directory: Path | None, urls: Iterable[str]
) -> Callable[[], tuple[str, str, list[str]] | None]:
    """The controller's mounted Git Secret (``username``, ``password``) and
    the canonical URLs runs may fetch (the composition's sources)."""
    from piceli.dev.delta import canonical_url

    allowed = sorted({u for u in (canonical_url(url) for url in urls) if u})

    def read() -> tuple[str, str, list[str]] | None:
        if directory is None or not (directory / "password").is_file():
            return None
        username = (
            (directory / "username").read_text().strip()
            if (directory / "username").is_file()
            else "x-access-token"
        )
        return username, (directory / "password").read_text().strip(), allowed

    return read


def start_thread(
    make_api: Callable[[], Any],
    *,
    on_finished: Callable[[dict[str, Any]], None] = lambda _record: None,
    log: Callable[[str], None] = lambda _line: None,
    git_credentials: Callable[[], tuple[str, str, list[str]] | None] | None = None,
    on_hold_ended: Callable[[dict[str, Any]], None] = lambda _record: None,
) -> Callable[[], None]:
    """Run the queue on a daemon thread (the GitOps controller's); returns its stop.

    The thread idles while development builds are not installed
    (``piceli-dev-config`` absent) and starts queueing once they are.
    """
    import threading

    from piceli.dev.cluster import DevCluster

    stopping = threading.Event()

    def scheduler_for() -> Scheduler | None:
        port = DevCluster(make_api())
        dev = port.config()
        if dev is None:
            return None
        log(f"dev scheduler: queueing development runs on {dev.node}")
        return Scheduler(
            port, dev, on_finished=on_finished, say=log,
            git_credentials=git_credentials, on_hold_ended=on_hold_ended,
        )  # fmt: skip

    thread = threading.Thread(
        target=loop,
        args=(scheduler_for,),
        kwargs={"stop": stopping.is_set, "sleep": stopping.wait, "log": log},
        name="piceli-dev-scheduler",
        daemon=True,
    )
    thread.start()

    def stop() -> None:
        stopping.set()
        thread.join(10)

    return stop
