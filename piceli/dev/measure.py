"""What a machine did to a run or a build: memory and load, measured (0.143.0).

Readings used by the development run's wrapper (:mod:`piceli.dev.pod`,
which bundles this file) and by image build steps:

- :class:`MemoryWatch`: the most memory a cgroup (a container) held while
  something ran in it. The kernel's own peak (``memory.peak``) counts the file
  cache too, which the kernel gives back under pressure, so a build that reads
  much can touch its limit without needing it. The ``anon`` peak beside it is
  what programs allocated and cannot be given back; it is sampled.
- :class:`CpuWatch` (0.145.0): the cores it used, on average and in its busiest
  minute. On a machine with more work than cores a job gets less than it would
  use alone, so both are then too low.
- :class:`TreeWatch` (0.145.0): the same two for a command and everything it
  starts, without a container (``piceli dev exec``).
- :func:`host_load`: the machine's load, free memory and memory pressure now.
  Inside a container these are the machine's, not the container's (with Docker
  Desktop: its virtual machine's).

Records only: nothing here changes what runs. Nothing raises; what a machine
does not say is left out. Standard library only. Importing it is side-effect
free.
"""

from __future__ import annotations

import os
import re
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

CGROUP = Path("/sys/fs/cgroup")
PROC = Path("/proc")
_TICKS = os.sysconf("SC_CLK_TCK")
#: Seconds between two samples of a cgroup's memory.
SAMPLE_SECONDS = 0.5
#: Seconds between two readings of the CPU time used, and the span whose
#: highest average is the peak: shorter bursts say little of what a job needs.
CPU_SECONDS = 5.0
PEAK_SECONDS = 60.0


def _read(path: Path) -> str:
    try:
        return path.read_text()
    except (OSError, ValueError):
        return ""


def _number(text: str) -> int | None:
    text = text.strip()
    return int(text) if text.isdigit() else None


class MemoryWatch:
    """The memory of the cgroup this process is in, from ``start()`` to
    ``stop()``.

    ``report()``: ``peak_bytes`` with its ``source``, ``anon_peak_bytes``
    (sampled) and ``limit_bytes``; ``{}`` outside a container. ``source`` is
    ``kernel`` (``memory.peak``) or ``sampled``: the kernel keeps one peak
    for the container's whole life, so a step that stayed under an earlier
    step's peak has only the samples. ``whole``: this is the container's
    whole life, its peak is the kernel's in any case.
    """

    def __init__(
        self,
        *,
        whole: bool = False,
        cgroup: Path | None = None,
        every: float = SAMPLE_SECONDS,
    ) -> None:
        self.whole = whole
        self.cgroup = CGROUP if cgroup is None else cgroup
        self.every = every
        self.before = self._peak()
        self.current = 0
        self.anon = 0
        self._done = threading.Event()
        self._thread: threading.Thread | None = None

    def _peak(self) -> int | None:
        return _number(_read(self.cgroup / "memory.peak"))

    def sample(self) -> None:
        self.current = max(
            self.current, _number(_read(self.cgroup / "memory.current")) or 0
        )
        for line in _read(self.cgroup / "memory.stat").splitlines():
            name, _, value = line.partition(" ")
            if name == "anon":
                self.anon = max(self.anon, _number(value) or 0)
                break

    def start(self) -> MemoryWatch:
        self.sample()
        if self.current:  # a cgroup of its own: worth watching
            self._thread = threading.Thread(
                target=self._loop, name="piceli-memory", daemon=True
            )
            self._thread.start()
        return self

    def _loop(self) -> None:
        while not self._done.wait(self.every):
            self.sample()

    def stop(self) -> dict[str, Any]:
        self._done.set()
        if self._thread is not None:
            self._thread.join(2)
            self._thread = None
            self.sample()
        return self.report()

    def __enter__(self) -> MemoryWatch:
        return self.start()

    def __exit__(self, *_exc: Any) -> None:
        self.stop()

    def report(self) -> dict[str, Any]:
        after = self._peak()
        kernel = after is not None and (
            self.whole or self.before is None or after > self.before
        )
        peak = after if kernel else self.current
        limit = _number(_read(self.cgroup / "memory.max"))
        if not peak:
            return {}
        return {
            "peak_bytes": peak,
            "source": "kernel" if kernel else "sampled",
            **({"anon_peak_bytes": self.anon} if self.anon else {}),
            **({"limit_bytes": limit} if limit else {}),
        }


def _cpu_seconds(cgroup: Path) -> float | None:
    """The CPU time a cgroup used so far. ``None`` for the machine's own
    (outside a container): it says nothing of one job."""
    if not _read(cgroup / "memory.current"):
        return None
    match = re.search(r"^usage_usec (\d+)$", _read(cgroup / "cpu.stat"), re.MULTILINE)
    return int(match[1]) / 1e6 if match else None


def _children_seconds() -> float:
    """The CPU time of this process's ended children, theirs included."""
    now = os.times()
    return now.children_user + now.children_system


class CpuWatch:
    """0.145.0: the cores used from ``start()`` to ``stop()``.

    ``read`` gives the CPU seconds used so far (default: the cgroup's).
    Outside a container only the average is known, of the commands that ended.
    ``stop()``: ``average_cores`` and, when it could be sampled,
    ``peak_cores``, the average of the busiest :data:`PEAK_SECONDS`.
    """

    def __init__(
        self,
        *,
        cgroup: Path | None = None,
        read: Callable[[], float | None] | None = None,
        every: float = CPU_SECONDS,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        where = CGROUP if cgroup is None else cgroup
        self.read = read or (lambda: _cpu_seconds(where))
        self.every = every
        self.clock = clock
        self.seen: list[tuple[float, float]] = []
        self.first: tuple[float, float] | None = None
        self.peak = 0.0
        self._children = 0.0
        self._began = 0.0
        self._done = threading.Event()
        self._thread: threading.Thread | None = None

    def sample(self) -> None:
        used = self.read()
        if used is None:
            return
        at = self.clock()
        if self.seen:
            used = max(used, self.seen[-1][1])  # a process that left the sum
        self.seen.append((at, used))
        self.first = self.first or (at, used)
        while len(self.seen) > 1 and at - self.seen[1][0] >= PEAK_SECONDS:
            self.seen.pop(0)
        since, before = self.seen[0]
        if at - since >= PEAK_SECONDS:
            self.peak = max(self.peak, (used - before) / (at - since))

    def start(self) -> CpuWatch:
        self._began, self._children = self.clock(), _children_seconds()
        self.sample()
        if self.first is not None:
            self._thread = threading.Thread(
                target=self._loop, name="piceli-cpu", daemon=True
            )
            self._thread.start()
        return self

    def _loop(self) -> None:
        while not self._done.wait(self.every):
            self.sample()

    def stop(self) -> dict[str, float]:
        self._done.set()
        if self._thread is not None:
            self._thread.join(2)
            self._thread = None
            self.sample()
        return self.report()

    def report(self) -> dict[str, float]:
        if self.first is None:
            spent = _children_seconds() - self._children
            lasted = self.clock() - self._began
            if spent <= 0 or lasted <= 0:
                return {}
            return {"average_cores": round(spent / lasted, 2)}
        (began, before), (at, used) = self.first, self.seen[-1]
        if at <= began:
            return {}
        average = (used - before) / (at - began)
        return {
            "average_cores": round(average, 2),
            # Shorter than one span: all of it is its busiest part.
            "peak_cores": round(max(average, self.peak), 2),
        }


class TreeWatch:
    """0.145.0: the cores and the memory of process ``pid`` and everything it
    started, from ``/proc`` (Linux; elsewhere only the average cores, once
    the command ended). A process that left the tree (a daemon) is not in it.
    """

    def __init__(
        self, pid: int, *, proc: Path | None = None, every: float = 2.0
    ) -> None:
        self.pid = pid
        self.proc = PROC if proc is None else proc
        self.memory = 0
        self.cpu = CpuWatch(read=self._look, every=every)

    def _look(self) -> float | None:
        parents: dict[int, int] = {}
        times: dict[int, float] = {}
        for entry in self.proc.glob("[0-9]*/stat"):
            # The name, in brackets, may hold spaces and brackets itself.
            fields = _read(entry).rpartition(")")[2].split()
            if len(fields) > 14:
                pid = int(entry.parent.name)
                parents[pid] = int(fields[1])
                times[pid] = sum(int(i) for i in fields[11:15]) / _TICKS
        if self.pid not in parents:
            if self.cpu.first is None:
                return None
            # It ended since the last look: a parent that waited for it is
            # told the time of its whole tree.
            return self.cpu.first[1] + _children_seconds() - self.cpu._children
        tree, more = {self.pid}, True
        while more:
            found = {p for p, parent in parents.items() if parent in tree} - tree
            tree |= found
            more = bool(found)
        held = 0
        for pid in tree:
            match = re.search(
                r"^RssAnon:\s+(\d+) kB", _read(self.proc / str(pid) / "status"), re.M
            )
            held += int(match[1]) * 1024 if match else 0
        self.memory = max(self.memory, held)
        return sum(times[pid] for pid in tree)

    def start(self) -> TreeWatch:
        self.cpu.start()
        return self

    def stop(self) -> dict[str, Any]:
        """``average_cores``, ``peak_cores`` and ``anon_peak_bytes``."""
        found: dict[str, Any] = dict(self.cpu.stop())
        return {**found, **({"anon_peak_bytes": self.memory} if self.memory else {})}


class MachineWatch:
    """0.145.0: what the machine did to the work of one container, from
    ``start()`` to ``stop()``: ``host_load`` at both ends, ``memory``
    (:class:`MemoryWatch`) and ``cpu`` (:class:`CpuWatch`)."""

    def __init__(self, cgroup: Path | None = None) -> None:
        self.memory = MemoryWatch(whole=True, cgroup=cgroup)
        self.cpu = CpuWatch(cgroup=cgroup)
        self.load: dict[str, Any] = {}

    def start(self) -> MachineWatch:
        self.load = {"start": host_load()}
        self.memory.start()
        self.cpu.start()
        return self

    def stop(self) -> dict[str, Any]:
        memory, cpu = self.memory.stop(), self.cpu.stop()
        return {
            "host_load": {**self.load, "end": host_load()},
            **({"memory": memory} if memory else {}),
            **({"cpu": cpu} if cpu else {}),
        }


def _pressure(proc: Path) -> dict[str, float]:
    """``/proc/pressure/memory``: the share of the last 10 s in which some, or
    all, of the machine's work stood still waiting for memory."""
    found = {}
    for line in _read(proc / "pressure" / "memory").splitlines():
        match = re.match(r"(some|full) avg10=([0-9.]+)", line)
        if match:
            found[f"memory_pressure_{match[1]}"] = float(match[2])
    return found


def _mac_memory() -> dict[str, Any]:
    def ask(*argv: str) -> str:
        try:
            return subprocess.run(
                argv, capture_output=True, text=True, timeout=2, check=False
            ).stdout
        except (OSError, subprocess.SubprocessError):
            return ""

    found: dict[str, Any] = {}
    total = _number(ask("/usr/sbin/sysctl", "-n", "hw.memsize"))
    if total:
        found["memory_total_bytes"] = total
    text = ask("/usr/bin/vm_stat")
    size = re.search(r"page size of (\d+) bytes", text)
    pages = [
        int(match[1])
        for name in ("free", "inactive", "speculative")
        if (match := re.search(rf"^Pages {name}:\s+(\d+)\.", text, re.MULTILINE))
    ]
    if size and pages:
        found["memory_available_bytes"] = sum(pages) * int(size[1])
    level = ask("/usr/sbin/sysctl", "-n", "kern.memorystatus_vm_pressure_level").strip()
    name = {"1": "normal", "2": "warning", "4": "critical"}.get(level)
    if name:
        found["memory_pressure_level"] = name
    return found


def host_load(proc: Path | None = None) -> dict[str, Any]:
    """The machine now: ``at`` (epoch seconds), ``load1``, ``load5``,
    ``cpus``, ``memory_total_bytes``, ``memory_available_bytes`` and, on
    Linux, ``memory_pressure_some`` and ``memory_pressure_full`` (percent of
    the last 10 s), on macOS ``memory_pressure_level`` (``normal``,
    ``warning``, ``critical``)."""
    found: dict[str, Any] = {"at": round(time.time(), 3)}
    try:
        load = os.getloadavg()
        found.update(load1=round(load[0], 2), load5=round(load[1], 2))
    except OSError:
        pass
    cpus = os.cpu_count()
    if cpus:
        found["cpus"] = cpus
    if proc is None and sys.platform == "darwin":
        return {**found, **_mac_memory()}
    proc = PROC if proc is None else proc
    for line in _read(proc / "meminfo").splitlines():
        name, _, rest = line.partition(":")
        key = {
            "MemTotal": "memory_total_bytes",
            "MemAvailable": "memory_available_bytes",
        }.get(name)
        value = rest.split()
        if key and value and value[0].isdigit():
            found[key] = int(value[0]) * 1024
    return {**found, **_pressure(proc)}


def _amount(value: Any) -> bool:
    """A number a machine may report: never negative, NaN or over 63 bits."""
    return (
        isinstance(value, int | float)
        and not isinstance(value, bool)
        and 0 <= value < 2**63
    )


def load_attributes(prefix: str, load: Any) -> dict[str, Any]:
    """``{"start": host_load(), "end": host_load()}`` as span attributes:
    ``<prefix>.start.load1``, ``<prefix>.end.memory_available_bytes``, ...
    Anything that is not a number or a known level is dropped."""
    found: dict[str, Any] = {}
    for when in ("start", "end"):
        values = load.get(when) if isinstance(load, dict) else None
        if not isinstance(values, dict):
            continue
        for key in (
            "load1",
            "load5",
            "cpus",
            "memory_total_bytes",
            "memory_available_bytes",
            "memory_pressure_some",
            "memory_pressure_full",
        ):
            value = values.get(key)
            if _amount(value):
                found[f"{prefix}.{when}.{key}"] = value
        if values.get("memory_pressure_level") in ("normal", "warning", "critical"):
            found[f"{prefix}.{when}.memory_pressure_level"] = values[
                "memory_pressure_level"
            ]
    return found


def memory_attributes(prefix: str, memory: Any) -> dict[str, Any]:
    """:meth:`MemoryWatch.report` as span attributes: ``<prefix>.peak_bytes``,
    ``.anon_peak_bytes``, ``.limit_bytes`` and ``.source``."""
    if not isinstance(memory, dict):
        return {}
    found: dict[str, Any] = {
        f"{prefix}.{key}": memory[key]
        for key in ("peak_bytes", "anon_peak_bytes", "limit_bytes")
        if isinstance(memory.get(key), int) and _amount(memory[key])
    }
    if memory.get("source") in ("kernel", "sampled", "limit"):
        found[f"{prefix}.source"] = memory["source"]
    return found


def cpu_attributes(prefix: str, cpu: Any) -> dict[str, Any]:
    """:meth:`CpuWatch.report` as span attributes: ``<prefix>.average_cores``
    and ``<prefix>.peak_cores``."""
    if not isinstance(cpu, dict):
        return {}
    return {
        f"{prefix}.{key}": cpu[key]
        for key in ("average_cores", "peak_cores")
        if _amount(cpu.get(key))
    }


__all__ = [
    "CpuWatch",
    "MachineWatch",
    "MemoryWatch",
    "TreeWatch",
    "cpu_attributes",
    "host_load",
    "load_attributes",
    "memory_attributes",
]
