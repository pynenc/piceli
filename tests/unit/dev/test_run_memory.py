"""0.138.0: a run that reaches its memory limit says so, a cold build starts
fewer compilers when they would not fit, and an upload survives the moment its
parts are joined."""

from __future__ import annotations

import json
import os
import sys
import threading
import time
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

import piceli.dev.cluster as cluster
from piceli.dev import pod
from piceli.dev.cluster import DevCluster, pod_end
from piceli.dev.hosts import ContainerCli, DockerPort
from piceli.dev.model import BuildHost
from piceli.dev.scheduler import Scheduler
from tests.unit.dev.test_hosts import _started
from tests.unit.dev.test_pod import _archive, _run, _spec
from tests.unit.dev.test_scheduler import FakePort, _dev, job

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="POSIX shell")

GIB = 2**30


def _limits(monkeypatch: pytest.MonkeyPatch, folder: Path, **files: str) -> Path:
    folder.mkdir(exist_ok=True)
    for name, text in files.items():
        (folder / name.replace("_", ".", 1)).write_text(text)
    monkeypatch.setattr(pod, "CGROUP", folder)
    monkeypatch.setattr(pod.os, "cpu_count", lambda: 16)
    monkeypatch.setattr(
        pod.os, "sched_getaffinity", lambda _pid: set(range(16)), raising=False
    )
    return folder


# ------------------------------------------------------------------ upload
def test_a_part_that_goes_away_while_the_upload_is_read_is_looked_at_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The client joins the last parts between the listing and the reading."""
    data = b"the tree"
    upload = tmp_path / "upload"
    upload.mkdir()
    part = upload / "part-00000"
    part.write_bytes(data)
    listed = Path.glob
    joined: list[bool] = []

    def glob(self: Path, pattern: str) -> Any:
        found = list(listed(self, pattern))
        if part in found and not joined:
            joined.append(True)
            os.replace(part, upload / "tree.tar.gz")
            (upload / "ready").touch()
        return iter(found)

    monkeypatch.setattr(Path, "glob", glob)
    archive = pod.wait_upload(tmp_path, _spec(data, ["true"]), time.monotonic)
    assert joined and archive.read_bytes() == data


def test_joining_a_large_upload_counts_as_writing(tmp_path: Path) -> None:
    """Its parts are old by then, or gone; the archive is what grows."""
    upload = tmp_path / "upload"
    upload.mkdir()
    (upload / "tree.tar.gz").write_bytes(b"half")
    done = threading.Timer(0.3, (upload / "ready").touch)
    done.start()
    spec = _spec(b"half", ["true"], upload_timeout_seconds=0.05)
    try:
        assert pod.wait_upload(tmp_path, spec, time.monotonic).is_file()
    finally:
        done.join()


# ------------------------------------------------------- fewer compilers
JOBS = ["sh", "-c", 'echo "jobs=$CARGO_BUILD_JOBS"']


def test_a_cold_build_starts_the_compilers_that_fit_and_a_warm_one_all(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _limits(monkeypatch, tmp_path / "cg", memory_max=f"{10 * GIB}\n")
    data = _archive({"app/a.txt": "x"})
    spec = _spec(data, JOBS, env={"CARGO_BUILD_JOBS": "10"})
    cold, lines = _run(tmp_path, data, spec, "w1")
    assert "jobs=5" in lines and cold["cargo_build_jobs"] == 5
    assert any("cold build with 10.0 GiB of memory" in line for line in lines)
    warm, lines = _run(tmp_path, data, spec, "w2")
    assert warm["cache"]["warm"] is True
    assert "jobs=10" in lines and "cargo_build_jobs" not in warm
    # Another command there still finds most crates built.
    other = {**spec, "command": [*JOBS, "other"]}
    again, lines = _run(tmp_path, data, other, "w3")
    assert again["cache"]["tree_warm"] is True and again["cache"]["warm"] is False
    assert "jobs=10" in lines


def test_a_number_chosen_for_the_run_is_taken_as_it_is(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _limits(monkeypatch, tmp_path / "cg", memory_max=str(10 * GIB))
    data = _archive({"app/a.txt": "x"})
    spec = _spec(data, JOBS, env={"CARGO_BUILD_JOBS": "10"}, build_jobs_set=True)
    _, lines = _run(tmp_path, data, spec)
    assert "jobs=10" in lines


@pytest.mark.parametrize(
    ("limit", "env", "config", "cpu", "jobs"),
    [
        (str(10 * GIB), {}, "", "max 100000", 5),  # 16 CPUs
        (str(10 * GIB), {"CARGO_BUILD_JOBS": "3"}, "", "", None),  # fits
        (str(10 * GIB), {}, "[build]\njobs = 4\n", "", None),
        (str(10 * GIB), {}, "[build]\njobs = 12\n", "", 5),
        (str(10 * GIB), {}, "", "400000 100000", None),  # 4 CPUs
        (str(GIB), {}, "", "", 1),
        (str(64 * GIB), {}, "", "", None),
        ("max", {}, "", "", None),
        ("", {}, "", "", None),  # no cgroup: a Mac
    ],
)
def test_the_number_of_compilers_of_a_cold_build(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    limit: str,
    env: dict[str, str],
    config: str,
    cpu: str,
    jobs: int | None,
) -> None:
    _limits(monkeypatch, tmp_path / "cg", memory_max=limit, cpu_max=cpu)
    app = tmp_path / "app"
    (app / ".cargo").mkdir(parents=True)
    (app / ".cargo" / "config.toml").write_text(config)
    assert pod.cold_jobs(env, app, None) == jobs


# ----------------------------------------------------------- out of memory
def test_a_compiler_killed_at_the_limit_ends_the_run_as_out_of_memory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    folder = _limits(
        monkeypatch, tmp_path / "cg", memory_max=str(10 * GIB), memory_events="oom 0\n"
    )
    data = _archive({"app/a.txt": "x"})
    killed = (
        f"printf 'oom 1\\noom_kill 1\\n' > {folder}/memory.events; "
        "echo '(signal: 9, SIGKILL: kill)'; exit 101"
    )
    result, _ = _run(tmp_path, data, _spec(data, ["sh", "-c", killed]))
    assert (result["state"], result["reason"]) == ("failed", "dev-run-out-of-memory")
    assert result["cause"] == "out-of-memory" and result["exit_code"] == 101
    assert result["memory"] == {
        "limit_bytes": 10 * GIB,
        "peak_bytes": 10 * GIB,
        "source": "limit",  # 0.143.0: this kernel measured nothing
    }
    assert "10.0 GiB" in result["message"]
    assert "--env CARGO_BUILD_JOBS=2" in result["message"]  # it had 5
    # That build is not finished: the next one is as careful.
    again, lines = _run(tmp_path, data, _spec(data, JOBS), "w2")
    assert again["cache"]["tree_warm"] is True and "jobs=5" in lines


def test_a_kill_the_kernel_did_not_count_stays_a_failed_command(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _limits(monkeypatch, tmp_path / "cg", memory_events="oom_kill 3\n")
    data = _archive({"app/a.txt": "x"})
    result, _ = _run(tmp_path, data, _spec(data, ["sh", "-c", "kill -9 $$"]))
    assert result["reason"] == "dev-command-failed"
    assert result["cause"] == "out-of-memory"  # 0.67.0: likely, not certain


@pytest.mark.parametrize(
    ("limit", "jobs", "advice"),
    [
        (10 * GIB, None, "--env CARGO_BUILD_JOBS=3"),
        (10 * GIB, "10", "--env CARGO_BUILD_JOBS=3"),
        (10 * GIB, "5", "--env CARGO_BUILD_JOBS=2"),
        (64 * GIB, "10", "--env CARGO_BUILD_JOBS=5"),
        (10 * GIB, "1", "it; give the profile more memory"),
        (None, None, "it; give the profile more memory"),
    ],
)
def test_the_advice_is_always_fewer_compilers_than_before(
    limit: int | None, jobs: str | None, advice: str
) -> None:
    assert advice in pod.out_of_memory(limit, jobs)["message"]


def _pod(terminated: dict[str, Any] | None, **status: Any) -> dict[str, Any]:
    spec = json.dumps({"env": {"CARGO_BUILD_JOBS": "10"}})
    state = {"terminated": terminated} if terminated else {"running": {}}
    return {
        "metadata": {"name": "p"},
        "spec": {
            "containers": [
                {
                    "name": "run",
                    "env": [{"name": "PICELI_DEV_SPEC", "value": spec}],
                    "resources": {"limits": {"memory": "10Gi"}},
                }
            ]
        },
        "status": {"containerStatuses": [{"name": "run", "state": state}], **status},
    }


OOM = {"reason": "OOMKilled", "exitCode": 137}


def test_a_pods_status_says_why_its_run_ended() -> None:
    assert pod_end(None) is None and pod_end(_pod(None)) is None
    killed = pod_end(_pod(OOM))
    assert killed is not None and killed["reason"] == "dev-run-out-of-memory"
    assert killed["memory"]["limit_bytes"] == 10 * GIB
    other = pod_end(_pod({"reason": "Error", "exitCode": 137}))
    assert other is not None and other["reason"] == "dev-run-failed"
    assert "exit 137, Error" in other["message"] and "memory" in other["message"]
    late = pod_end(_pod(None, phase="Failed", reason="DeadlineExceeded"))
    assert late == {"reason": "dev-run-timed-out"}
    evicted = pod_end({"status": {"phase": "Failed", "reason": "Evicted"}})
    assert evicted is not None and "Evicted" in evicted["message"]


def test_the_client_waits_for_the_status_that_follows_the_log(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The log ends a moment before the pod's status names the kill."""
    seen = [_pod(None), _pod(None), _pod(OOM)]
    monkeypatch.setattr(DevCluster, "job", lambda self, run: {"spec": {}})
    monkeypatch.setattr(DevCluster, "pod", lambda self, run: seen.pop(0))
    port = DevCluster(object(), poll_seconds=0)
    assert port.ended("r1")["reason"] == "dev-run-out-of-memory" and not seen
    monkeypatch.setattr(cluster, "ENDED_SECONDS", 0.0)
    monkeypatch.setattr(DevCluster, "pod", lambda self, run: None)
    assert port.ended("r1") == {"reason": "dev-run-failed"}
    monkeypatch.setattr(DevCluster, "job", lambda self, run: None)
    assert port.ended("r1") == {"reason": "dev-run-cancelled"}


def test_the_status_shows_the_reason_and_the_limit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import contextlib

    from piceli.k8s.cli import dev as dev_cli

    class Killed(FakePort):
        def failure(self, run: str) -> dict[str, Any] | None:
            return pod_end(_pod(OOM))

    class Unreadable(FakePort):
        def failure(self, run: str) -> dict[str, Any] | None:
            raise OSError("the API is away")

    port = Killed([job("r1", suspend=False, done="Failed")])
    status = Scheduler(port, _dev(1), clock=lambda: 1000.0).tick()
    entry = status["recent"][0]
    assert (entry["state"], entry["reason"]) == ("error", "dev-run-out-of-memory")
    assert entry["memory"]["peak_bytes"] == entry["memory"]["limit_bytes"] == 10 * GIB
    assert entry["memory"]["source"] == "limit"

    away = Unreadable([job("r1", suspend=False, done="Failed")])
    status_away = Scheduler(away, _dev(1), clock=lambda: 1000.0).tick()
    assert status_away["recent"][0]["reason"] == "dev-run-failed"

    view = {
        "node": "n", "slots": 1, "running": [], "queued": [], "cache": {},
        "scheduler": {"alive": True}, "recent": [entry],
    }  # fmt: skip
    monkeypatch.setattr(
        dev_cli, "_port", lambda *a: contextlib.nullcontext((None, _dev(1)))
    )
    monkeypatch.setattr(dev_cli, "queue_view", lambda *a: view)
    shown = CliRunner().invoke(dev_cli.app, ["status", "--cluster", "infra:cluster"])
    assert shown.exit_code == 0, shown.output
    assert "(dev-run-out-of-memory)" in shown.output
    assert "its memory limit of 10.0 GiB" in shown.output


def test_a_docker_host_says_the_limit_too() -> None:
    import subprocess

    def engine(argv: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[bytes]:
        if "{{json .State}}" in argv:
            said: Any = {"OOMKilled": True, "ExitCode": 137}
        else:
            spec = json.dumps({"env": {"CARGO_BUILD_JOBS": "4"}})
            said = {"memory": 2 * GIB, "env": [f"PICELI_DEV_SPEC={spec}", "A=b"]}
        return subprocess.CompletedProcess(argv, 0, json.dumps(said).encode(), b"")

    host = BuildHost.docker("mini")
    port = DockerPort(host, _dev(1))
    port.cli = ContainerCli(host, runner=engine)
    port.started["r1"] = _started("piceli-dev-mini-0")
    ended = port.ended("r1")
    assert ended["reason"] == "dev-run-out-of-memory"
    assert ended["memory"]["limit_bytes"] == 2 * GIB
    assert "CARGO_BUILD_JOBS=1" in ended["message"]
