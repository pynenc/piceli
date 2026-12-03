"""0.101.0: a run on a build host ends when its client goes away.

The supervisor runs as it ships (``python3 -I -c <source>``) around real
``sleep`` processes; every process a test starts is killed in ``finally``.
"""

from __future__ import annotations

import json
import os
import shutil
import signal
import subprocess
import sys
import textwrap
import time
from collections.abc import Callable
from pathlib import Path

from piceli.dev.hosts import FileQueue, supervisor_source
from piceli.dev.supervisor import CLIENT_GONE, CLIENT_GONE_EXIT, RESULT_MARKER

REPO = Path(__file__).resolve().parents[3]


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    # A zombie still answers; ``ps`` says whether it is one.
    state = subprocess.run(
        ["ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True
    ).stdout.strip()
    return bool(state) and not state.startswith("Z")


def _until(check: Callable[[], bool], timeout: float) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if check():
            return True
        time.sleep(0.05)
    return check()


def _pid(path: Path, timeout: float = 20) -> int:
    assert _until(lambda: path.exists() and path.read_text().strip() != "", timeout)
    return int(path.read_text().strip())


def _kill(*pids: int) -> None:
    for pid in pids:
        for kill in (os.killpg, os.kill):
            try:
                kill(pid, signal.SIGKILL)
            except (ProcessLookupError, PermissionError, OSError):
                pass


def _supervise(*options: str) -> list[str]:
    return [sys.executable, "-I", "-c", supervisor_source(), *options]


def test_the_result_marker_is_the_wrappers() -> None:
    from piceli.dev.pod import RESULT_MARKER as WRAPPER_MARKER

    assert RESULT_MARKER == WRAPPER_MARKER


def test_a_client_that_disappears_ends_the_run_within_the_grace(
    tmp_path: Path,
) -> None:
    """The client holds the supervisor's input; ``kill -9`` on the client
    closes it. The run ignores SIGTERM, so the supervisor kills it after
    the grace."""
    pids = tmp_path / "sleep.pid"
    record = tmp_path / "ended" / "r-1.json"
    work = tmp_path / "work"
    work.mkdir()
    command = _supervise(
        "--stdin", "--grace", "0.5", "--run", "r-1",
        "--record", str(record), "--remove", str(work),
        "--", "sh", "-c", f"trap '' TERM; sleep 300 & echo $! > {pids}; wait",
    )  # fmt: skip
    client_source = textwrap.dedent(
        f"""
        import subprocess, sys, time
        child = subprocess.Popen({command!r}, stdin=subprocess.PIPE,
                                 start_new_session=True)
        print(child.pid, flush=True)
        time.sleep(300)
        """
    )
    client = subprocess.Popen(
        [sys.executable, "-c", client_source], stdout=subprocess.PIPE, text=True
    )
    supervisor = sleeper = 0
    try:
        assert client.stdout is not None
        supervisor = int(client.stdout.readline())
        sleeper = _pid(pids)
        assert _alive(sleeper)
        client.kill()  # the client goes away
        client.wait(10)
        began = time.monotonic()
        assert _until(lambda: not _alive(sleeper), 10), "the run outlived its client"
        assert time.monotonic() - began < 5
        assert _until(lambda: not _alive(supervisor), 10)
        assert _until(record.exists, 5)
        value = json.loads(record.read_text())
        assert value["state"] == "cancelled" and value["reason"] == CLIENT_GONE
        assert value["run"] == "r-1" and "client gone" in value["message"]
        assert not work.exists()
        ended = FileQueue(tmp_path).ended()
        assert [(e["run"], e["reason"]) for e in ended] == [("r-1", CLIENT_GONE)]
    finally:
        client.kill()
        client.wait(10)
        _kill(*(pid for pid in (sleeper, supervisor) if pid))


def test_a_stale_heartbeat_ends_the_run_and_a_fresh_one_keeps_it(
    tmp_path: Path,
) -> None:
    """A docker run's lifeline: the client touches a file; once it stops,
    the run ends after ``--stale`` seconds."""
    beat = tmp_path / "client-alive"
    pids = tmp_path / "sleep.pid"
    supervisor = subprocess.Popen(
        _supervise(
            "--heartbeat", str(beat), "--stale", "0.6", "--grace", "0.5",
            "--", "sh", "-c", f"sleep 300 & echo $! > {pids}; wait",
        ),
        stdout=subprocess.PIPE,
        start_new_session=True,
    )  # fmt: skip
    sleeper = 0
    try:
        sleeper = _pid(pids)
        until = time.monotonic() + 1.5
        while time.monotonic() < until:  # the client beats
            os.utime(beat)
            time.sleep(0.1)
        assert supervisor.poll() is None and _alive(sleeper)
        assert supervisor.wait(10) == CLIENT_GONE_EXIT  # it stopped beating
        assert _until(lambda: not _alive(sleeper), 5)
        assert supervisor.stdout is not None
        last = supervisor.stdout.read().decode().strip().splitlines()[-1]
        assert last.startswith(RESULT_MARKER)
        result = json.loads(last[len(RESULT_MARKER) :])
        assert (result["state"], result["reason"]) == ("cancelled", CLIENT_GONE)
    finally:
        supervisor.kill()
        supervisor.wait(10)
        _kill(*(pid for pid in (sleeper, supervisor.pid) if pid))


def test_a_run_that_ends_keeps_its_exit_code_and_a_cancel_ends_its_group(
    tmp_path: Path,
) -> None:
    done = subprocess.Popen(
        _supervise("--stdin", "--", "sh", "-c", "exit 3"), stdin=subprocess.PIPE
    )
    try:
        assert done.wait(30) == 3  # its client still there
    finally:
        done.kill()
        done.wait(10)
    pids = tmp_path / "sleep.pid"
    record = tmp_path / "r.json"
    supervisor = subprocess.Popen(
        _supervise(
            "--stdin", "--grace", "0.5", "--record", str(record),
            "--", "sh", "-c", f"sleep 300 & echo $! > {pids}; wait",
        ),
        stdin=subprocess.PIPE,
        start_new_session=True,
    )  # fmt: skip
    sleeper = 0
    try:
        sleeper = _pid(pids)
        supervisor.send_signal(signal.SIGTERM)  # the client cancels
        assert supervisor.wait(10) == 128 + signal.SIGTERM
        assert _until(lambda: not _alive(sleeper), 5)
        assert not record.exists()  # a cancel, not a client gone
    finally:
        supervisor.kill()
        supervisor.wait(10)
        _kill(*(pid for pid in (sleeper, supervisor.pid) if pid))


def test_a_native_run_ends_and_frees_its_slot_when_its_client_is_killed(
    tmp_path: Path,
) -> None:
    """The real client (``piceli.dev.client.run`` on a native host) in its
    own process, killed with SIGKILL while its command sleeps."""
    from tests.unit.dev.test_pack import repo

    app = repo(tmp_path / "shop", {"t.sh": "echo $$ > $PIDS; exec sleep 300"})
    state = tmp_path / "state"
    pids = tmp_path / "sleep.pid"
    client_source = textwrap.dedent(
        f"""
        from pathlib import Path
        from piceli.dev.client import RunRequest, run
        from piceli.dev.hosts import NativePort
        from piceli.dev.model import BuildHost, DevBuilds, DevProfile
        from piceli.dev.pack import SourceRequest

        host = BuildHost.native("laptop", state_dir={str(state)!r})
        dev = DevBuilds(node=None, image="ghcr.io/example/builder@sha256:" + "a" * 64,
                        profiles=[DevProfile("sh", tools=["sh"], toolchain=None)],
                        hosts=[host])
        run(NativePort(host, dev, grace=0.5), dev,
            RunRequest(SourceRequest("shop", Path({str(app)!r}), None),
                       ["sh", "t.sh"], env={{"PIDS": {str(pids)!r}}}),
            host=host)
        """
    )
    # A client killed with SIGKILL cannot remove its own scratch: it goes
    # with ``tmp_path``.
    scratch = tmp_path / "client-tmp"
    scratch.mkdir()
    client = subprocess.Popen(
        [sys.executable, "-c", client_source],
        cwd=REPO,
        env={**os.environ, "PYTHONPATH": str(REPO), "TMPDIR": str(scratch)},
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    sleeper = 0
    try:
        sleeper = _pid(pids, timeout=60)
        queue = FileQueue(state / "queue")
        assert [e.slot for e in queue.running()] == [0]
        client.kill()
        client.wait(10)
        assert _until(lambda: not _alive(sleeper), 10), "the run outlived its client"
        assert _until(lambda: queue.running() == [], 10)  # the slot is free
        ended = queue.ended()
        assert [(e["state"], e["reason"]) for e in ended] == [
            ("cancelled", CLIENT_GONE)
        ]
        assert not list((state / "work").glob("*"))
    finally:
        client.kill()
        client.wait(10)
        if sleeper:
            _kill(sleeper)
        shutil.rmtree(scratch, ignore_errors=True)
