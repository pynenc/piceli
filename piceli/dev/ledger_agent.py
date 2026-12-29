"""The program that keeps a machine's ledger, on that machine (0.145.0).

:mod:`piceli.dev.ledger` runs it as ``python3 -I -c SOURCE DIRECTORY``: in a
small container of a docker host, or as a process of a native one. One copy
runs beside each job, for as long as the job does. It reads requests, one JSON
object a line, and answers the same way:

- ``{"op": "enter", "job": {...}}``: the job is on the machine from now (less
  its ``age``). Answer: its facts (:func:`facts_of`), again whenever they
  change.
- ``{"op": "leave", "measured": {...}, "state": "passed"}``: it ended. Answer:
  its last facts, with ``"final": true``.
- the end of the input without a ``leave``: the client died; the job ended.

``DIRECTORY view`` prints what is on the machine now and ends.

A job is on the machine while its copy holds the lock of ``live/<id>.json``,
so nothing is left behind when the client, its connection or this program is
killed: the next copy finds the file unlocked and ends the job at its last
sign of life. A hold is ``detached`` (no program runs for as long as it
lasts): it ends when it is released or at its ``until``.

``jobs.jsonl`` keeps the last :data:`KEPT` ended jobs. From them come the use
to expect of a command (:func:`expected`) and the shadow queue
(:func:`replay`): when each job would have started had the machine taken
jobs in the order they came, each only once its expected use fitted. Nothing
here starts, delays or stops a job.

Standard library only. Importing it is side-effect free.
"""

from __future__ import annotations

import fcntl
import json
import math
import os
import re
import select
import sys
import time
from pathlib import Path
from typing import Any

#: Ended jobs kept, the newest.
KEPT = 2000
#: The last runs of a command whose highest use is expected of the next one.
LEARN_FROM = 5
#: Seconds between two looks at the ledger (and signs of life of a job).
TICK = 15.0
#: Jobs named in a job's facts.
NAMED = 10
_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}")
_ENDLESS = math.inf
#: Ends that say nothing of what a command needs.
_CUT_SHORT = ("gone", "cancelled")


def number(value: Any) -> float:
    """``value`` when it is a finite number of 0 or more, else 0."""
    if isinstance(value, bool) or not isinstance(value, int | float):
        return 0.0
    return float(value) if math.isfinite(value) and value >= 0 else 0.0


def _load(path: Path) -> dict[str, Any] | None:
    try:
        value = json.loads(path.read_text())
    except (OSError, ValueError):
        return None
    return value if isinstance(value, dict) else None


def machine_capacity() -> dict[str, float]:
    """The CPUs and the memory of the machine this runs on."""
    found = {"cores": float(os.cpu_count() or 0), "memory_bytes": 0.0}
    try:
        pages = os.sysconf("SC_PHYS_PAGES") * os.sysconf("SC_PAGE_SIZE")
        found["memory_bytes"] = float(max(0, pages))
    except (OSError, ValueError):
        pass
    return found


def used(measured: Any) -> dict[str, float]:
    """What a job needed, of what was measured: the cores of its busiest
    minute (else its average) and the memory its programs held."""
    if not isinstance(measured, dict):
        return {}
    cores = number(measured.get("peak_cores")) or number(measured.get("average_cores"))
    memory = number(measured.get("anon_peak_bytes")) or number(
        measured.get("peak_bytes")
    )
    return {
        **({"cores": cores} if cores else {}),
        **({"memory_bytes": memory} if memory else {}),
    }


def expected(job: dict[str, Any], ended: list[dict[str, Any]]) -> dict[str, Any]:
    """What ``job`` is expected to use: the highest of the last
    :data:`LEARN_FROM` runs of its command (``learned``), else what it
    ``declared``, else nothing is known (``none``)."""
    key = job.get("key")
    runs = [
        found
        for item in ended
        if key and item.get("key") == key and item.get("state") not in _CUT_SHORT
        if (found := used(item.get("measured")))
    ][-LEARN_FROM:]
    told = job.get("declared")
    declared = told if isinstance(told, dict) else {}
    use: dict[str, Any] = {}
    for name in ("cores", "memory_bytes"):
        seen = [item[name] for item in runs if name in item]
        value = max(seen) if seen else number(declared.get(name))
        if value:
            use[name] = round(value, 2)
    source = "learned" if runs else "declared" if use else "none"
    return {**use, "source": source, "runs": len(runs)}


def _need(job: dict[str, Any], capacity: dict[str, float]) -> tuple[float, float]:
    """The room ``job`` takes in the shadow queue: never more than there is
    (else it would never start); a hold takes the whole machine."""
    if job.get("class") == "hold":
        return capacity["cores"], capacity["memory_bytes"]
    use = job.get("expected") or {}
    return (
        min(number(use.get("cores")), capacity["cores"]),
        min(number(use.get("memory_bytes")), capacity["memory_bytes"]),
    )


def usual_seconds(jobs: list[dict[str, Any]], now: float) -> dict[str, float]:
    """How long each job of ``jobs`` that still runs is likely to last in
    all: the middle one of the last :data:`LEARN_FROM` runs of its command,
    at least what it lasted so far; a hold, to its ``until``. A job without
    either is not in it."""
    lasted: dict[str, list[float]] = {}
    for job in jobs:
        if job.get("ended") and job.get("key") and job.get("state") not in _CUT_SHORT:
            lasted.setdefault(job["key"], []).append(job["ended"] - job["arrived"])
    found = {}
    for job in jobs:
        if job.get("ended") is not None:
            continue
        past = sorted(lasted.get(str(job.get("key")), [])[-LEARN_FROM:])
        if past:
            usual = past[len(past) // 2]
        elif job.get("until"):
            usual = number(job["until"]) - job["arrived"]
        else:
            continue
        found[job["id"]] = max(usual, now - job["arrived"])
    return found


def replay(
    jobs: list[dict[str, Any]],
    capacity: dict[str, float],
    usual: dict[str, float] | None = None,
) -> dict[str, dict[str, Any]]:
    """The shadow queue: jobs start in the order they came, each once its
    expected use fits beside those that still run, and last as long as they
    really did (``usual``: how long those that still run are taken to last).

    Per job ``start`` (epoch seconds; ``None``: something it waits for has
    not ended yet) and ``behind``, the jobs it waited for."""
    placed: list[tuple[float, float, float, dict[str, Any]]] = []  # end, needs
    waiting: list[dict[str, Any]] = []
    floor = 0.0
    found: dict[str, dict[str, Any]] = {}
    room = (capacity["cores"] + 1e-6, capacity["memory_bytes"] + 1.0)
    for job in sorted(jobs, key=lambda item: (item["arrived"], item["id"])):
        came = float(job["arrived"])
        cores, memory = _need(job, capacity)
        at = max(came, floor)
        beside = [item for item in placed if item[0] > at]
        while not waiting:
            if (
                sum(item[1] for item in beside) + cores <= room[0]
                and sum(item[2] for item in beside) + memory <= room[1]
            ):
                break
            at = min(item[0] for item in beside)
            if at == _ENDLESS:
                waiting = [item[3] for item in beside]
                break
            beside = [item for item in beside if item[0] > at]
        if waiting:  # its turn is after a job that cannot start yet
            ahead = [item[3] for item in placed if item[0] > came]
            seen = {item["id"] for item in ahead}
            ahead += [item for item in waiting if item["id"] not in seen]
            found[job["id"]] = {"start": None, "behind": ahead}
            waiting.append(job)
            continue
        found[job["id"]] = {
            "start": at,
            "behind": [item[3] for item in placed if came < item[0] <= at],
        }
        floor = at
        ended = job.get("ended")
        if ended is None:
            end = at + (usual or {}).get(job["id"], _ENDLESS)
        else:
            end = at + max(0.0, float(ended) - came)
        placed = [item for item in placed if item[0] > came]
        placed.append((end, cores, memory, job))
    return found


def label(job: dict[str, Any]) -> str:
    """``<id> <kind> <class> <who>``: how a job's facts name another."""
    return " ".join(
        str(job.get(key) or "-")[:64] for key in ("id", "kind", "class", "requester")
    )


def _sum(jobs: list[dict[str, Any]], name: str) -> float:
    return round(sum(number((job.get("expected") or {}).get(name)) for job in jobs), 2)


def committed(jobs: list[dict[str, Any]]) -> dict[str, Any]:
    """What ``jobs`` are expected to use together. A hold uses nothing
    itself: it is said (``held``), not added."""
    working = [job for job in jobs if job.get("class") != "hold"]
    return {
        "jobs": len(working),
        "unknown": sum(
            (job.get("expected") or {}).get("source") == "none" for job in working
        ),
        "cores": _sum(working, "cores"),
        "memory_bytes": _sum(working, "memory_bytes"),
        "held": len(working) < len(jobs),
        "by": [label(job) for job in jobs[:NAMED]],
    }


def _busiest(
    job: dict[str, Any],
    jobs: list[dict[str, Any]],
    capacity: dict[str, float],
    now: float,
) -> dict[str, Any]:
    """The most that was committed at once while ``job`` ran, itself
    included, and for how long that was more than the machine has."""
    first, last = float(job["arrived"]), float(job.get("ended") or now)
    spans = [
        (max(first, float(item["arrived"])), min(last, item.get("ended") or now), item)
        for item in jobs
        if item.get("class") != "hold"
    ]
    spans = [item for item in spans if item[0] < item[1] or item[2] is job]
    edges = sorted({first, last, *(s for s, _, _ in spans), *(e for _, e, _ in spans)})
    top = {"cores": 0.0, "memory_bytes": 0.0}
    over = 0.0
    for at, until in zip(edges, [*edges[1:], last], strict=True):
        beside = [item for start, end, item in spans if start <= at < end]
        total = {name: _sum(beside, name) for name in top}
        top = {name: max(top[name], total[name]) for name in top}
        if any(total[name] > capacity[name] > 0 for name in top):
            over += max(0.0, until - at)
    return {"peak": top, "over_seconds": round(over, 1)}


def facts_of(
    job: dict[str, Any],
    jobs: list[dict[str, Any]],
    capacity: dict[str, float],
    now: float,
) -> dict[str, Any]:
    """What the ledger says of ``job``:

    - ``expected`` and, once it ended, ``measured``;
    - ``capacity``, and what was ``committed`` when it came;
    - ``peak``: the most committed at once while it ran, itself included, and
      ``over_seconds``, how long that was over the capacity;
    - ``wait``: the ``seconds`` it would have waited, for which jobs (``for``)
      and ``open``, whether one of them had not ended yet: the wait is then
      at least that long, and ``estimate_seconds`` is what it comes to when
      they last as long as their command usually does."""
    came = float(job["arrived"])
    before = [
        item
        for item in jobs
        if item is not job
        and (item["arrived"], item["id"]) < (came, job["id"])
        and (item.get("ended") is None or item["ended"] > came)
    ]
    turn = replay(jobs, capacity)[job["id"]]
    start = turn["start"]
    guess = None
    if start is None:
        guess = replay(jobs, capacity, usual_seconds(jobs, now))[job["id"]]["start"]
    return {
        "id": job["id"],
        **{key: job[key] for key in ("kind", "class", "key") if job.get(key)},
        "expected": job.get("expected") or {},
        **({"measured": job["measured"]} if job.get("measured") else {}),
        "capacity": capacity,
        "committed": committed(before),
        **_busiest(job, jobs, capacity, now),
        "wait": {
            "seconds": round(max(0.0, (now if start is None else start) - came), 1),
            "open": start is None,
            **(
                {}
                if guess is None
                else {"estimate_seconds": round(max(guess, now) - came, 1)}
            ),
            "for": [label(item) for item in turn["behind"][:NAMED]],
        },
    }


class Ledger:
    """The files of one machine's ledger (see the module doc)."""

    def __init__(self, directory: Path) -> None:
        self.directory = directory
        self.live = directory / "live"
        self.live.mkdir(parents=True, exist_ok=True)
        self.history = directory / "jobs.jsonl"
        self.mine: dict[str, int] = {}

    def __enter__(self) -> Ledger:
        self._lock = open(self.directory / "lock", "a")
        fcntl.flock(self._lock, fcntl.LOCK_EX)
        return self

    def __exit__(self, *_exc: Any) -> None:
        self._lock.close()

    def ended(self) -> list[dict[str, Any]]:
        """The ended jobs, oldest first; a damaged line is skipped."""
        try:
            lines = self.history.read_text().splitlines()
        except (OSError, ValueError):
            return []
        found = []
        for line in lines:
            try:
                value = json.loads(line)
                if _ID.fullmatch(value["id"]) and value["ended"] >= value["arrived"]:
                    found.append(value)
            except (ValueError, KeyError, TypeError):
                continue
        return found

    def _alive(self, path: Path) -> bool:
        if path.stem in self.mine:
            return True
        try:
            descriptor = os.open(path, os.O_RDWR)
        except OSError:
            return False
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            return True
        finally:
            os.close(descriptor)
        return False

    def jobs(self, now: float) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        """``(on the machine now, ended)``. A job whose program is gone, or
        whose hold is past its ``until``, is ended here."""
        ended, running = self.ended(), []
        for path in sorted(self.live.glob("*.json")):
            alive = self._alive(path)
            job = _load(path)
            if job is None or not isinstance(job.get("arrived"), int | float):
                if not alive:  # damaged: nothing to keep
                    path.unlink(missing_ok=True)
                continue
            if not alive and any(
                item["id"] == path.stem and item["arrived"] == job["arrived"]
                for item in ended
            ):  # killed after it wrote the job's end, before it let go of it
                path.unlink(missing_ok=True)
                continue
            if job.get("detached"):
                until = number(job.get("until"))
                if now < until:
                    running.append(job)
                    continue
                last, state = until, "expired"
            elif alive:
                running.append(job)
                continue
            else:
                last, state = path.stat().st_mtime, "gone"
            job.update(ended=max(job["arrived"], min(now, last)), state=state)
            ended = self._keep(ended, job)  # first: a kill between loses nothing
            path.unlink(missing_ok=True)
        return running, ended

    def _keep(
        self, ended: list[dict[str, Any]], job: dict[str, Any]
    ) -> list[dict[str, Any]]:
        kept = [item for item in ended if item["id"] != job["id"]]
        kept = [*kept, job][-KEPT:]
        partial = self.directory / f".jobs-{os.getpid()}"
        partial.write_text("".join(json.dumps(i, sort_keys=True) + "\n" for i in kept))
        os.replace(partial, self.history)
        return kept

    def capacity(self, jobs: list[dict[str, Any]]) -> dict[str, float]:
        """The machine's: this program's, or more when a job beside a virtual
        machine's says so (a native build next to Docker Desktop's)."""
        found = machine_capacity()
        for job in jobs:
            told = job.get("capacity")
            if isinstance(told, dict):
                found = {k: max(v, number(told.get(k))) for k, v in found.items()}
        return found

    def enter(self, job: dict[str, Any], now: float) -> dict[str, Any]:
        if not _ID.fullmatch(str(job.get("id") or "")):
            raise ValueError("a job's id is letters, digits, '.', '_' and '-'")
        running, ended = self.jobs(now)
        job = {
            **{k: v for k, v in job.items() if k != "age"},
            "arrived": round(now - number(job.get("age")), 3),
        }
        job["expected"] = (
            {**self.capacity([job]), "source": "whole-machine"}
            if job.get("class") == "hold"
            else expected(job, ended)
        )
        path = self.live / f"{job['id']}.json"
        descriptor = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
        if not job.get("detached"):
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
            self.mine[job["id"]] = descriptor
        os.ftruncate(descriptor, 0)
        os.pwrite(descriptor, json.dumps(job, sort_keys=True).encode(), 0)
        if job.get("detached"):
            os.close(descriptor)
        others = [item for item in running if item["id"] != job["id"]]
        return self._facts(job, [*others, job], ended, now)

    def _facts(
        self,
        job: dict[str, Any],
        running: list[dict[str, Any]],
        ended: list[dict[str, Any]],
        now: float,
    ) -> dict[str, Any]:
        every = [*ended, *running]
        return facts_of(job, every, self.capacity([*running, job]), now)

    def look(self, run: str, now: float) -> dict[str, Any] | None:
        """The facts of ``run`` now, and its sign of life."""
        path = self.live / f"{run}.json"
        try:
            os.utime(path)
        except OSError:
            return None
        running, ended = self.jobs(now)
        job = next((item for item in running if item["id"] == run), None)
        return None if job is None else self._facts(job, running, ended, now)

    def leave(
        self, run: str, measured: Any, state: str, now: float
    ) -> dict[str, Any] | None:
        running, ended = self.jobs(now)
        job = next((item for item in running if item["id"] == run), None)
        if job is None:  # a hold that had expired: its end is known
            return next(
                (
                    self._facts(item, running, ended, now)
                    for item in ended
                    if item["id"] == run
                ),
                None,
            )
        job.update(ended=max(job["arrived"], now), state=str(state)[:32])
        if isinstance(measured, dict) and measured:
            job["measured"] = measured
        ended = self._keep(ended, job)
        (self.live / f"{run}.json").unlink(missing_ok=True)
        descriptor = self.mine.pop(run, None)
        if descriptor is not None:
            os.close(descriptor)
        running = [item for item in running if item is not job]
        return self._facts(job, running, ended, now)

    def view(self, now: float) -> dict[str, Any]:
        """What is on the machine now, and what is free."""
        running, ended = self.jobs(now)
        capacity = self.capacity(running)
        total = committed(running)
        turns = replay([*ended, *running], capacity)
        return {
            "capacity": capacity,
            "committed": total,
            "free": {
                name: 0.0
                if total["held"]
                else round(max(0.0, capacity[name] - total[name]), 2)
                for name in capacity
            },
            "jobs": [
                {
                    **{
                        key: job.get(key)
                        for key in ("id", "kind", "class", "requester", "name", "host")
                    },
                    "arrived": job["arrived"],
                    "seconds": round(max(0.0, now - job["arrived"]), 1),
                    "expected": job.get("expected") or {},
                    # In the shadow queue it would still be waiting.
                    "would_wait": (start := turns[job["id"]]["start"]) is None
                    or start > now,
                }
                for job in sorted(running, key=lambda item: item["arrived"])
            ],
        }


def _requests(tick: float) -> Any:
    """Each request line; ``None`` after a tick without one; ends with the
    input."""
    buffer = b""
    while True:
        ready, _, _ = select.select([0], [], [], tick)
        if not ready:
            yield None
            continue
        read = os.read(0, 65536)
        if not read:
            return
        buffer += read
        *lines, buffer = buffer.split(b"\n")
        for line in lines:
            if line.strip():
                yield json.loads(line)


def main(argv: list[str], tick: float = TICK) -> int:
    def answer(facts: dict[str, Any] | None, **more: Any) -> None:
        print(json.dumps({**more, "facts": facts}, sort_keys=True), flush=True)

    directory = Path(argv[0])
    if argv[1:] == ["view"]:
        with Ledger(directory) as ledger:
            print(json.dumps(ledger.view(time.time()), sort_keys=True), flush=True)
        return 0
    keeper = Ledger(directory)
    run: str | None = None
    detached = False
    said: dict[str, Any] | None = None
    try:
        for request in _requests(tick):
            now = time.time()
            if request is None:
                if run is None or detached:
                    continue
                with keeper as ledger:
                    facts = ledger.look(run, now)
                if facts is not None and facts != said:
                    said = facts
                    answer(facts)
            elif request["op"] == "enter":
                job = dict(request["job"])
                with keeper as ledger:
                    said = ledger.enter(job, now)
                run, detached = str(job["id"]), bool(job.get("detached"))
                answer(said)
            elif request["op"] == "leave":
                with keeper as ledger:
                    facts = ledger.leave(
                        str(request.get("id") or run),
                        request.get("measured"),
                        str(request.get("state") or "ended"),
                        now,
                    )
                run = None
                answer(facts, final=True)
                return 0
    except BrokenPipeError:  # the client is gone: as the end of its input
        os.dup2(os.open(os.devnull, os.O_WRONLY), 1)
    finally:
        if run is not None and not detached:
            with keeper as ledger:
                ledger.leave(run, None, "gone", time.time())
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
