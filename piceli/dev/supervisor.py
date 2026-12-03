"""The run's supervisor on a build host (0.101.0): the run ends with its client.

A run on a docker or native host is started by its client. When that client
goes away (killed, ``timeout``, a dropped SSH connection), the run must not
go on alone. This small stdlib-only program sits between the host and the
run's command:

- it starts the command in a new session (its own process group);
- it watches the client's lifeline: ``--stdin`` (a pipe from the client; it
  ends when the client process dies) or ``--heartbeat PATH`` (a file the
  client touches every few seconds; stale after ``--stale`` seconds);
- when the lifeline is lost it ends the command's whole process tree: its
  group and every descendant with its own group (the wrapper runs the
  user's command in a new session), ``SIGTERM`` first, then ``SIGKILL``
  after ``--grace`` seconds. Then it prints the run's result as
  cancelled with the reason ``dev-run-client-gone``, writes ``--record``
  (JSON) and exits with :data:`CLIENT_GONE_EXIT`;
- ``SIGTERM``, ``SIGINT`` or ``SIGHUP`` to it (the client cancelling, or
  ``docker rm -f``) end the group the same way, without a record.

As a container's first process it also reaps orphaned processes.

It runs as ``python3 -I -c <this file> [options] -- command...``
(:func:`piceli.dev.hosts.supervisor_source`). Importing this module is
side-effect free.
"""

from __future__ import annotations

import json
import os
import shutil
import signal
import subprocess
import sys
import threading
import time

#: The supervisor's exit code when its client went away.
CLIENT_GONE_EXIT = 75
CLIENT_GONE = "dev-run-client-gone"
#: The wrapper's result marker (:data:`piceli.dev.pod.RESULT_MARKER`).
RESULT_MARKER = "PICELI-DEV-RESULT "


def _options(argv: list[str]) -> tuple[dict[str, str], list[str]]:
    if "--" not in argv:
        raise SystemExit("usage: supervisor [options] -- command...")
    split = argv.index("--")
    head, command = argv[:split], argv[split + 1 :]
    options: dict[str, str] = {}
    index = 0
    while index < len(head):
        name = head[index].lstrip("-")
        if name == "stdin":
            options[name] = "1"
            index += 1
            continue
        options[name] = head[index + 1]
        index += 2
    if not command:
        raise SystemExit("supervisor: no command")
    return options, command


class _Child:
    """The supervised command and its process group."""

    def __init__(self, command: list[str]) -> None:
        self.process = subprocess.Popen(
            command, stdin=subprocess.DEVNULL, start_new_session=True
        )
        self.group = self.process.pid
        self.code: int | None = None

    def reap(self) -> None:
        """Collect every ended child (orphans too, as a container's pid 1)."""
        while True:
            try:
                pid, status = os.waitpid(-1, os.WNOHANG)
            except ChildProcessError:
                return
            if pid == 0:
                return
            if pid == self.process.pid:
                self.code = os.waitstatus_to_exitcode(status)
                self.process.returncode = self.code

    def tree(self) -> tuple[set[int], set[int]]:
        """The command's descendants and their process groups, now (a
        descendant whose parent ends is no longer found, so this is read
        before any signal)."""
        pids = _descendants(self.process.pid)
        groups = {self.group}
        for pid in pids:
            try:
                groups.add(os.getpgid(pid))
            except OSError:
                pass
        groups.discard(os.getpgrp())  # never this supervisor's own group
        return pids, groups

    def end(self, grace: float, poll: float) -> None:
        """``SIGTERM`` to the tree, ``SIGKILL`` to what is left after ``grace``."""
        pids, groups = self.tree()
        _signal(pids, groups, signal.SIGTERM)
        deadline = time.monotonic() + grace
        while time.monotonic() < deadline:
            self.reap()
            if self.code is not None and not _any_alive(pids, groups):
                return
            time.sleep(poll)
        more, more_groups = self.tree()
        pids |= more
        groups |= more_groups
        _signal(pids, groups, signal.SIGKILL)
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            self.reap()
            if self.code is not None and not _any_alive(pids, groups):
                return
            time.sleep(poll)


def _parents() -> dict[int, int]:
    """Every process's parent: from ``/proc`` (Linux), else ``ps``."""
    found: dict[int, int] = {}
    if os.path.isdir("/proc/self"):
        for name in os.listdir("/proc"):
            if not name.isdigit():
                continue
            try:
                with open(f"/proc/{name}/stat") as handle:
                    stat = handle.read()
            except OSError:
                continue
            # pid (comm) state ppid ...: comm may hold spaces and parentheses
            fields = stat[stat.rfind(")") + 2 :].split()
            if len(fields) > 1 and fields[1].isdigit():
                found[int(name)] = int(fields[1])
        return found
    try:
        listed = subprocess.run(
            ["ps", "-A", "-o", "pid=,ppid="],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        ).stdout
    except (OSError, subprocess.SubprocessError):
        return found
    for line in listed.splitlines():
        parts = line.split()
        if len(parts) == 2 and parts[0].isdigit() and parts[1].isdigit():
            found[int(parts[0])] = int(parts[1])
    return found


def _descendants(root: int) -> set[int]:
    children: dict[int, list[int]] = {}
    for pid, parent in _parents().items():
        children.setdefault(parent, []).append(pid)
    found: set[int] = set()
    todo = [root]
    while todo:
        for child in children.get(todo.pop(), ()):
            if child not in found:
                found.add(child)
                todo.append(child)
    return found


def _signal(pids: set[int], groups: set[int], number: int) -> None:
    for group in groups:
        try:
            os.killpg(group, number)
        except (ProcessLookupError, PermissionError):
            pass
    for pid in pids:
        try:
            os.kill(pid, number)
        except (ProcessLookupError, PermissionError):
            pass


def _any_alive(pids: set[int], groups: set[int]) -> bool:
    for group in groups:
        try:
            os.killpg(group, 0)
            return True
        except ProcessLookupError:
            pass
        except PermissionError:
            return True
    for pid in pids:
        try:
            os.kill(pid, 0)
            return True
        except ProcessLookupError:
            pass
        except PermissionError:
            return True
    return False


def _touch(path: str) -> None:
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    with open(path, "a"):
        pass
    os.utime(path)


def _stale(path: str, limit: float, last: list[float]) -> float | None:
    """How long ``path`` has not been touched, when over ``limit``. A file
    gone missing counts from its last touch seen (``last``)."""
    try:
        last[0] = max(last[0], os.stat(path).st_mtime)
    except OSError:
        pass
    age = time.time() - last[0]
    return age if age > limit else None


def _record(options: dict[str, str], message: str) -> None:
    at = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    result = {
        "state": "cancelled",
        "reason": "dev-run-client-gone",  # CLIENT_GONE
        "message": message,
        "exit_code": None,
        "finished_at": at,
        **({"run": options["run"]} if options.get("run") else {}),
    }
    try:
        sys.stdout.write(RESULT_MARKER + json.dumps(result) + "\n")
        sys.stdout.flush()
    except (OSError, ValueError):
        pass  # nobody reads the output any more
    path = options.get("record")
    if path:
        try:
            os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
            with open(path + ".tmp", "w") as handle:
                json.dump(result, handle)
            os.replace(path + ".tmp", path)
        except OSError:
            pass
    remove = options.get("remove")
    if remove:
        shutil.rmtree(remove, ignore_errors=True)


def main(argv: list[str]) -> int:
    options, command = _options(argv)
    grace = float(options.get("grace", "5"))
    stale = float(options.get("stale", "15"))
    poll = float(options.get("poll", "0.2"))
    heartbeat = options.get("heartbeat")
    gone = threading.Event()
    stopped: list[int] = []

    def on_signal(number: int, _frame: object) -> None:
        stopped.append(number)

    for number in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
        signal.signal(number, on_signal)
    try:
        signal.signal(signal.SIGPIPE, signal.SIG_IGN)
    except (AttributeError, ValueError):
        pass
    touched = [time.time()]
    if heartbeat:
        _touch(heartbeat)
    child = _Child(command)
    if options.get("stdin"):

        def watch() -> None:
            try:
                while sys.stdin.buffer.read(4096):
                    pass
            except (OSError, ValueError):
                pass
            gone.set()

        threading.Thread(target=watch, daemon=True).start()
    while True:
        child.reap()
        if child.code is not None:
            return child.code
        if stopped:
            child.end(grace, poll)
            return 128 + stopped[0]
        why = ""
        if gone.is_set():
            why = "client gone: its connection to the run closed"
        elif heartbeat:
            age = _stale(heartbeat, stale, touched)
            if age is not None:
                why = f"client gone: no heartbeat for {age:.0f}s"
        if why:
            child.end(grace, poll)
            _record(options, why)
            return CLIENT_GONE_EXIT
        time.sleep(poll)


def _exit(code: int) -> None:
    """Exit now: the thread reading a client's pipe must not hold up (or
    crash) the interpreter's shutdown."""
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.flush()
        except (OSError, ValueError):
            pass
    os._exit(code & 0xFF if code >= 0 else 128 - code)


if __name__ == "__main__":
    _exit(main(sys.argv[1:]))
