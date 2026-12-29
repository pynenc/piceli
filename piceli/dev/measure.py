"""What a machine did to a run or a build: memory and load, measured (0.143.0).

Two readings, used by the development run's wrapper (:mod:`piceli.dev.pod`,
which bundles this file) and by image build steps:

- :class:`MemoryWatch`: the most memory a cgroup (a container) held while
  something ran in it. The kernel's own peak (``memory.peak``) counts the file
  cache too, which the kernel gives back under pressure, so a build that reads
  much can touch its limit without needing it. The ``anon`` peak beside it is
  what programs allocated and cannot be given back; it is sampled.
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
from pathlib import Path
from typing import Any

CGROUP = Path("/sys/fs/cgroup")
PROC = Path("/proc")
#: Seconds between two samples of a cgroup's memory.
SAMPLE_SECONDS = 0.5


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


__all__ = ["MemoryWatch", "host_load", "load_attributes", "memory_attributes"]
