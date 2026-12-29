"""``piceli dev exec``: a command Piceli does not start itself, with an entry
in its machine's ledger (0.145.0).

The command runs here, at once, as a child of this process with its terminal;
the ledger (:mod:`piceli.dev.ledger`) is entered beside it. What it used is
read from ``/proc`` when this process is on the host's machine
(:class:`piceli.dev.measure.TreeWatch`), and from a service's cgroup when that
service does the work (``nix build`` asks ``nix-daemon.service``: what other
clients of the service use at the same time is then counted too). From another
machine (``piceli dev exec --host H -- ssh H nix build ...``) nothing is
measured: what was declared stays what is expected.

Importing this module is side-effect free.
"""

from __future__ import annotations

import re
import secrets
import signal
import subprocess
import sys
import time
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from piceli.dev import measure

SCHEMA = "piceli.dev-exec.v1"
CLASSES = ("round", "agent", "normal")
UNIT = re.compile(r"[A-Za-z0-9][A-Za-z0-9@_.:-]{0,120}\.service")


def on_machine(host: Any) -> bool:
    """Whether this process runs on ``host``'s machine."""
    from piceli.dev.model import local_machine, short_name

    if host.kind == "native":
        return True
    if host.machine:
        return short_name(host.machine) == local_machine()
    return host.kind == "docker" and "ssh://" not in str(host.engine_context() or "")


class _Unit:
    """What a systemd service's cgroup uses while the command runs."""

    def __init__(self, unit: str) -> None:
        self.cgroup = measure.CGROUP / "system.slice" / unit
        self.cpu = measure.CpuWatch(
            cgroup=self.cgroup, read=lambda: measure._cpu_seconds(self.cgroup)
        )
        self.memory = measure.MemoryWatch(cgroup=self.cgroup)

    def start(self) -> _Unit:
        self.cpu.start()
        self.memory.start()
        return self

    def stop(self) -> dict[str, Any]:
        known = self.cpu.first is not None
        cpu, memory = self.cpu.stop(), self.memory.stop()
        return {
            **(cpu if known else {}),  # else it would be the command's own
            **{k: memory[k] for k in ("anon_peak_bytes",) if k in memory},
        }


def _together(*parts: dict[str, Any]) -> dict[str, Any]:
    """The command's use and its service's, added."""
    found: dict[str, Any] = {}
    for part in parts:
        for key, value in part.items():
            found[key] = round(found.get(key, 0) + value, 2)
    return found


@contextmanager
def _signals(process: subprocess.Popen[bytes], seen: list[int]) -> Iterator[None]:
    """A signal that ends this command ends the command it runs, whose exit
    is then waited for. A terminal's Ctrl-C reaches both by itself."""

    def pass_on(number: int, _frame: Any) -> None:
        seen.append(number)
        if number != signal.SIGINT or not sys.stdin.isatty():
            process.send_signal(number)

    before = {}
    for number in (signal.SIGTERM, signal.SIGHUP, signal.SIGINT):
        try:
            before[number] = signal.signal(number, pass_on)
        except ValueError:  # not the main thread
            break
    try:
        yield
    finally:
        for number, handler in before.items():
            signal.signal(number, handler)


def run_command(
    host: Any,
    dev: Any,
    command: Sequence[str],
    *,
    class_: str,
    name: str | None,
    cores: float | None,
    memory: int | None,
    unit: str | None,
    requester: str,
    traceparent: str | None,
    say: Callable[[str], None],
    stdout: int | None = None,
    home: Any = None,
) -> dict[str, Any]:
    """Run ``command`` to its end; ``piceli.dev-exec.v1``. ``name``: commands
    of one name share what they are expected to use; without one, only the
    same words do. ``home``: its machine's ledger (default ``host``'s)."""
    from piceli.dev.client import new_run_id
    from piceli.dev.hosts import machine_mates
    from piceli.dev.ledger import (
        LedgerJob,
        command_id,
        home_of,
        native_capacity,
    )
    from piceli.dev.telemetry import describe_command, reports_of, scope_of, send

    called = (name or Path(command[0]).name)[:64]
    run = f"exec-{new_run_id()}-{secrets.token_hex(2)}"
    here = on_machine(host)
    load = {"start": measure.host_load()} if here else {}
    service = _Unit(unit).start() if unit and here else None
    started = time.time()
    body: dict[str, Any] = {
        "schema": SCHEMA,
        "id": run,
        "name": called,
        "class": class_,
        "requester": requester,
        "host": host.name,
        "machine": host.machine,
        "started": round(started, 3),
    }
    try:
        process = subprocess.Popen(list(command), stdout=stdout)
    except OSError as error:
        if service is not None:
            service.stop()
        say(f"piceli: {command[0]} did not start ({error})")
        return {**body, "ended": round(time.time(), 3), "exit_code": 127}
    seen: list[int] = []
    with _signals(process, seen):
        home = home or home_of(host, dev)
        if home is None:
            say(f"piceli: the machine of {host.name} has no ledger (no docker host)")
        entry = LedgerJob(
            home,
            {
                "id": run,
                "kind": "command",
                "class": class_,
                "key": f"exec/{called if name else command_id(command)}",
                "name": called,
                "host": host.name,
                "requester": requester,
                "declared": {"cores": cores, "memory_bytes": memory},
                **({"capacity": native_capacity()} if host.kind == "native" else {}),
            },
            say,
        ).enter()
        watch = measure.TreeWatch(process.pid).start() if here else None
        code = process.wait()
    measured = _together(
        watch.stop() if watch is not None else {},
        service.stop() if service is not None else {},
    )
    if unit and here and service is not None and service.cpu.first is None:
        say(f"piceli: what {unit} used is not known (no such cgroup here)")
    ended = time.time()
    facts = entry.leave(
        measured, "cancelled" if seen else "failed" if code else "passed"
    )
    code = 128 - code if code < 0 else code
    result = {
        **body,
        "ended": round(ended, 3),
        "exit_code": code,
        **({"interrupted": True} if seen else {}),
        **({"measured": measured} if measured else {}),
        **({"host_load": {**load, "end": measure.host_load()}} if here else {}),
        **({"ledger": facts} if facts else {}),
    }
    reporting = next(
        (item for item in [host, *machine_mates(dev, host)] if reports_of(item)), None
    )
    if reporting is not None:
        from piceli.dev.reports import pack

        told = {**result, "traceparent": traceparent}
        send(
            reports_of(reporting),
            describe_command(told, cluster=scope_of(reporting.name)),
            say=say,
            what=f"command {called}",
            left=pack("command", reporting.name, told, {}),
        )
    return result
