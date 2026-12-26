"""0.20: development runs on declared build hosts (docker, native, cluster).

The native port runs the real wrapper as a process of this machine; the
docker port is checked through its container arguments (a real engine is
the opt-in ``tests/integration/test_dev_docker_host.py``); the queue and
the choice of host are pure.

0.103.0: a run that takes a slot appends a queue history record (native:
a file in the host's state directory; docker: through the run's container
into the cache volume).
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
from pathlib import Path
from typing import Any

import pytest

from piceli.dev.client import RunRequest, run
from piceli.dev.hosts import (
    DockerPort,
    Entry,
    FileQueue,
    HostState,
    NativePort,
    acquire,
    candidates,
    queue_position,
)
from piceli.dev.model import BuildHost, DevBuilds, DevError, DevProfile
from piceli.dev.pack import SourceRequest
from piceli.infra.cluster import ClusterError
from tests.unit.dev.test_pack import repo

IMAGE = "ghcr.io/example/builder@sha256:" + "a" * 64
PROFILES = [DevProfile("sh", tools=["sh"], toolchain=None)]


def _dev(*hosts: BuildHost, node: str | None = None) -> DevBuilds:
    return DevBuilds(node=node, image=IMAGE, profiles=PROFILES, hosts=list(hosts))


# ------------------------------------------------------------------ model


def test_hosts_are_declared_in_order_and_the_node_is_the_first_by_default() -> None:
    laptop = BuildHost.docker("laptop", slots=2, memory="6Gi")
    mini = BuildHost.docker("mini", context="ssh://builder@mini.tail1.ts.net")
    dev = _dev(laptop, mini, node="builder-1")
    assert [(h.name, h.kind) for h in dev.hosts] == [
        ("builder-1", "cluster"), ("laptop", "docker"), ("mini", "docker"),
    ]  # fmt: skip
    # Placed explicitly, the cluster host keeps its place.
    later = _dev(laptop, BuildHost.cluster("builder-1"), node="builder-1")
    assert [h.name for h in later.hosts] == ["laptop", "builder-1"]
    # Round trip through the cluster's config.
    assert DevBuilds.from_dict(dev.describe()).hosts == dev.hosts
    hostless = _dev(laptop)
    assert hostless.node is None and hostless.hosts == (laptop,)


@pytest.mark.parametrize(
    "build",
    [
        lambda: BuildHost.docker("Bad_Name"),
        lambda: BuildHost.docker("x", context="not a url"),
        lambda: BuildHost.native("x", context="ssh://a@b"),
        lambda: BuildHost.docker("x", slots=0),
        lambda: BuildHost.docker("x", platforms=["darwin/arm64"]),
        lambda: BuildHost.docker("x", image="example/builder:latest"),
        lambda: BuildHost("x", "cluster"),
        lambda: _dev(),
        lambda: _dev(BuildHost.cluster("other"), node="builder-1"),
        lambda: _dev(BuildHost.docker("a"), BuildHost.native("a")),
    ],
)
def test_bad_hosts_are_refused(build: Any) -> None:
    with pytest.raises(ClusterError):
        build()


# ------------------------------------------------------------------ queue


def _entry(
    run: str, requester: str = "a", priority: str = "agent", at: str = ""
) -> Entry:
    return Entry(run, requester, priority, at or f"2026-10-17T10:00:00.{run[-3:]}Z")


def test_the_host_queue_keeps_the_schedulers_order() -> None:
    waiting = [
        _entry("r-001", "agent-1"),
        _entry("r-002", "agent-1"),
        _entry("r-003", "agent-2"),
        _entry("r-004", "coord", "round"),
    ]
    running = [Entry("r-000", "agent-1", "agent", "", 0)]
    order = [queue_position(waiting, running, e.run) for e in waiting]
    # The round first; then agent-2 (agent-1 already holds a slot); then age.
    assert order == [2, 3, 1, 0]


def test_file_slots_are_exclusive_and_a_dead_waiter_is_dropped(tmp_path: Path) -> None:
    queue = FileQueue(tmp_path / "q")
    first, second = _entry("r-001"), _entry("r-002")
    queue.register(first)
    assert queue.claim(0, first) and not FileQueue(tmp_path / "q").claim(0, second)
    assert [e.run for e in FileQueue(tmp_path / "q").running()] == ["r-001"]
    (tmp_path / "q" / "waiting" / "r-009.json").write_text(
        json.dumps({**_entry("r-009").__dict__, "pid": 2**22 + 7})
    )
    assert "r-009" not in [e.run for e in queue.waiting()]
    queue.release(0)
    assert FileQueue(tmp_path / "q").running() == []


def test_acquire_waits_its_turn_and_times_out(tmp_path: Path) -> None:
    queue = FileQueue(tmp_path / "q")
    holder = _entry("r-001")
    assert queue.claim(0, holder)
    late = _entry("r-002")
    queue.register(late)
    clock = {"now": 0.0}
    seen: list[str] = []

    def tick(seconds: float) -> None:
        clock["now"] += seconds
        if clock["now"] >= 3:
            queue.release(0)

    slot = acquire(
        queue, late, 1, lambda n: queue.claim(n, late),
        timeout=60, on_wait=seen.append, clock=lambda: clock["now"], sleep=tick,
    )  # fmt: skip
    assert slot == 0 and seen and seen[0].startswith("queued #1 of 1")
    with pytest.raises(DevError) as raised:
        acquire(
            queue, _entry("r-003"), 1, lambda n: False,
            timeout=2, on_wait=lambda _s: None, clock=lambda: clock["now"], sleep=tick,
        )  # fmt: skip
    assert raised.value.code == "dev-queue-timeout"


def test_a_running_round_run_holds_back_agent_and_normal_runs_on_a_host(
    tmp_path: Path,
) -> None:
    """0.101.0: with a slot free, a normal run still waits while a round run
    runs (and says why); a second round run takes the free slot; the normal
    run starts once the round runs end."""
    from piceli.dev.hosts import queue_view
    from piceli.dev.scheduler import ROUND_WAIT

    queue = FileQueue(tmp_path / "q")
    first = _entry("r-001", "coordinator", "round")
    assert queue.claim(0, first)
    late = _entry("r-002", "agent-1", "normal")
    queue.register(late)
    view = queue_view(queue, 3)
    assert [(w["run"], w["waiting_for"]) for w in view["waiting"]] == [
        ("r-002", ROUND_WAIT)
    ]
    clock = {"now": 0.0}
    seen: list[str] = []

    def tick(seconds: float) -> None:
        clock["now"] += seconds

    with pytest.raises(DevError) as raised:
        acquire(
            queue, late, 3, lambda n: queue.claim(n, late),
            timeout=2, on_wait=seen.append, clock=lambda: clock["now"], sleep=tick,
        )  # fmt: skip
    assert raised.value.code == "dev-queue-timeout"  # never starved: it times out
    assert seen and seen[0].endswith(ROUND_WAIT)
    second = _entry("r-003", "coordinator", "round")
    queue.register(second)
    slot = acquire(
        queue, second, 3, lambda n: queue.claim(n, second),
        timeout=2, on_wait=seen.append, clock=lambda: clock["now"], sleep=tick,
    )  # fmt: skip
    assert slot == 1
    queue.unregister(second.run)
    queue.release(0)
    queue.release(1)
    slot = acquire(
        queue, late, 3, lambda n: queue.claim(n, late),
        timeout=2, on_wait=seen.append, clock=lambda: clock["now"], sleep=tick,
    )  # fmt: skip
    assert slot == 0
    queue.release(0)


# ------------------------------------------------------------------ choosing


def _state(
    host: BuildHost, up: bool = True, running: int = 0, waiting: int = 0
) -> HostState:
    return HostState(
        host, up, "down" if not up else "", ("linux/arm64",), running, waiting
    )


def test_candidates_skip_down_hosts_and_prefer_a_free_slot() -> None:
    builder = BuildHost.cluster("builder-1")
    laptop = BuildHost.docker("laptop")
    mini = BuildHost.docker("mini", context="ssh://builder@mini")
    dev = _dev(builder, laptop, mini, node="builder-1")
    states = {
        "builder-1": _state(builder, up=False),
        "laptop": _state(laptop, running=1),
        "mini": _state(mini),
    }
    chosen = candidates(dev, probe=lambda h: states[h.name])
    assert [s.host.name for s in chosen] == ["mini", "laptop"]
    assert [
        s.host.name
        for s in candidates(dev, requested="laptop", probe=lambda h: states[h.name])
    ] == ["laptop"]
    with pytest.raises(DevError) as unknown:
        candidates(dev, requested="nope", probe=lambda h: states[h.name])
    assert unknown.value.code == "dev-host-unknown"
    with pytest.raises(DevError) as none:
        candidates(dev, probe=lambda h: _state(h, up=False))
    assert none.value.code == "dev-host-unavailable" and "builder-1: down" in str(
        none.value
    )


def test_a_publish_only_host_takes_no_run_unless_named() -> None:
    from piceli.infra.cluster import ClusterError
    from piceli.k8s.cli.dev_nix import _host

    publisher = BuildHost.docker(
        "nix-builder", context="ssh://builder@builder-1.example.org", runs=False
    )
    laptop = BuildHost.docker("laptop")
    dev = _dev(publisher, laptop)
    states = {"nix-builder": _state(publisher), "laptop": _state(laptop, running=1)}
    probe = lambda h: states[h.name]  # noqa: E731
    assert [s.host.name for s in candidates(dev, probe=probe)] == ["laptop"]
    named = candidates(dev, requested="nix-builder", probe=probe)
    assert [s.host.name for s in named] == ["nix-builder"]
    with pytest.raises(DevError) as none:
        candidates(_dev(publisher), probe=probe)
    assert none.value.code == "dev-host-unavailable"
    # dev nix build's default host skips it too; --host still names it.
    assert _host(dev, None).name == "laptop"
    assert _host(dev, "nix-builder").name == "nix-builder"
    # Declared: in the plan (only when False, so other hashes stay) and in
    # dev hosts.
    assert publisher.describe()["runs"] is False
    assert "runs" not in laptop.describe()
    assert _state(publisher).describe()["runs"] is False
    assert _state(laptop).describe()["runs"] is True
    with pytest.raises(ClusterError):
        BuildHost.cluster("builder-1", runs=False)
    with pytest.raises(ClusterError):
        BuildHost.docker("laptop", runs="no")  # type: ignore[arg-type]


# ------------------------------------------------------------------ native


def test_a_native_host_runs_the_wrapper_here_and_queues_on_files(
    tmp_path: Path,
) -> None:
    app = repo(tmp_path / "shop", {"src/a.txt": "hello\n", "t.sh": "cat src/a.txt"})
    host = BuildHost.native("laptop", state_dir=str(tmp_path / "state"))
    dev = _dev(host)
    lines: list[str] = []
    result = run(
        NativePort(host, dev), dev,
        RunRequest(SourceRequest("shop", app, None), ["sh", "t.sh"], requester="agent-1"),
        log=lines.append, host=host,
    )  # fmt: skip
    assert result["state"] == "passed", result
    assert "hello" in lines
    assert result["host"] == {"name": "laptop", "kind": "native", "slots": 1,
                              "state_dir": str(tmp_path / "state")}  # fmt: skip
    assert result["node"] is None
    # The scratch goes; the cache (a lineage) stays for the next run.
    assert not list((tmp_path / "state" / "work").glob("*"))
    assert list((tmp_path / "state" / "cache" / "lineages").glob("shop-sh*/*"))
    again = run(
        NativePort(host, dev), dev,
        RunRequest(SourceRequest("shop", app, None), ["sh", "t.sh"]), host=host,
    )  # fmt: skip
    assert again["cache"]["warm"] is True
    # 0.61.0: another command finds the tree built, not its own build.
    other = run(
        NativePort(host, dev), dev,
        RunRequest(SourceRequest("shop", app, None), ["true"]), host=host,
    )  # fmt: skip
    assert other["cache"]["warm"] is False and other["cache"]["tree_warm"] is True
    # 0.103.0: each run left its queue history record, in start order.
    from piceli.dev.hosts import read_history

    records = read_history(host, dev)
    assert [r["run"] for r in records] == [
        result["run"], again["run"], other["run"],
    ]  # fmt: skip
    assert {r["host"] for r in records} == {"laptop"}
    assert records[0]["requester"] == "agent-1" and records[0]["profile"] == "sh"
    assert all(r["queue_wait_seconds"] >= 0 for r in records)


def test_native_runs_share_the_hosts_slots(tmp_path: Path) -> None:
    app = repo(tmp_path / "shop", {"t.sh": "sleep 1"})
    host = BuildHost.native("laptop", state_dir=str(tmp_path / "state"), slots=1)
    dev = _dev(host)
    waits: list[str] = []
    results: list[dict[str, Any]] = []

    def one(name: str) -> None:
        results.append(
            run(
                NativePort(host, dev, poll=0.05),
                dev,
                RunRequest(
                    SourceRequest("shop", app, "HEAD"), ["sh", "t.sh"], requester=name
                ),
                say=waits.append,
                host=host,
            )
        )

    threads = [threading.Thread(target=one, args=(f"agent-{i}",)) for i in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=120)
    assert [r["state"] for r in results] == ["passed", "passed"]
    assert any("queued #1 of 1 on laptop (1/1 busy)" in line for line in waits)


# ------------------------------------------------------------------ history


def test_a_history_record_measures_the_wait_for_a_slot() -> None:
    from datetime import UTC, datetime

    from piceli.dev.hosts import history_record

    entry = Entry("r-1", "agent-1", "round", "2026-10-17T10:00:00.000Z")
    started = datetime(2026, 10, 17, 10, 0, 42, 500_000, tzinfo=UTC).timestamp()
    assert history_record("mini", entry, "rust", started) == {
        "run": "r-1", "host": "mini", "requester": "agent-1", "priority": "round",
        "profile": "rust", "queued_at": "2026-10-17T10:00:00.000Z",
        "started_at": "2026-10-17T10:00:42.500Z", "queue_wait_seconds": 42.5,
    }  # fmt: skip
    unknown = history_record("mini", Entry("r-2", "a", "agent", ""), None, started)
    assert unknown["queued_at"] is None and unknown["queue_wait_seconds"] is None


def test_a_native_history_keeps_the_newest_1000(tmp_path: Path) -> None:
    from piceli.dev.hosts import (
        MAX_HISTORY,
        append_history,
        native_history_path,
        read_history,
    )

    assert MAX_HISTORY == 1000
    host = BuildHost.native("laptop", state_dir=str(tmp_path / "state"))
    assert read_history(host, _dev(host)) == []  # no run yet
    path = native_history_path(FileQueue(tmp_path / "state" / "queue"))
    path.write_text(
        "".join(json.dumps({"run": f"old-{n}"}) + "\n" for n in range(MAX_HISTORY))
        + "not json\n"
    )
    append_history(path, {"run": "new"})
    kept = read_history(host, _dev(host))
    assert len(path.read_text().splitlines()) == MAX_HISTORY
    assert kept[0]["run"] == "old-2" and kept[-1]["run"] == "new"


def test_the_docker_history_script_appends_under_a_bound(tmp_path: Path) -> None:
    """What a docker run's ``docker exec`` runs, here with this Python."""
    from piceli.dev.hosts import HISTORY_READ_SOURCE, HISTORY_SOURCE

    path = tmp_path / "queue-history.jsonl"
    for n in range(4):
        subprocess.run(
            [sys.executable, "-I", "-c", HISTORY_SOURCE, str(path), "3"],
            input=json.dumps({"run": f"r-{n}"}).encode(), check=True,
        )  # fmt: skip
    read = subprocess.run(
        [sys.executable, "-I", "-c", HISTORY_READ_SOURCE, str(path)],
        capture_output=True, check=True,
    )  # fmt: skip
    assert [json.loads(line)["run"] for line in read.stdout.splitlines()] == [
        "r-1", "r-2", "r-3",
    ]  # fmt: skip
    missing = subprocess.run(
        [sys.executable, "-I", "-c", HISTORY_READ_SOURCE, str(tmp_path / "none")],
        capture_output=True, check=True,
    )  # fmt: skip
    assert missing.stdout == b""


def test_a_docker_run_records_its_start_through_its_container() -> None:
    from piceli.dev.hosts import HISTORY_SOURCE, ContainerCli
    from piceli.dev.jobs import run_job

    host = BuildHost.docker("mini", context="ssh://builder@mini")
    dev = _dev(host)
    sent: list[tuple[list[str], bytes | None]] = []

    def engine(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[bytes]:
        sent.append((argv, kwargs.get("input")))
        return subprocess.CompletedProcess(argv, 0, b"", b"")

    port = DockerPort(host, dev, cli=ContainerCli(host, runner=engine))
    job = run_job(
        dev, dev.profile(None), run="r-1",
        spec={"command": ["true"], "cwd": "shop", "lineage_key": "shop-sh", "sources": []},
        requester="agent-1", priority="round",
    )  # fmt: skip
    entry = Entry("r-1", "agent-1", "round", "2026-10-17T10:00:00.000Z")
    port._record_start("piceli-dev-mini-0", entry, job)
    ((argv, data),) = sent
    assert argv[3:] == [
        "exec", "-i", "piceli-dev-mini-0", "python3", "-I", "-c", HISTORY_SOURCE,
        "/cache/queue-history.jsonl", "1000",
    ]  # fmt: skip
    record = json.loads(data or b"")
    assert (record["run"], record["host"], record["priority"], record["profile"]) == (
        "r-1", "mini", "round", "sh",
    )  # fmt: skip
    assert record["queued_at"] == entry.created and record["queue_wait_seconds"] > 0

    def timed_out(argv: list[str], **_kwargs: Any) -> Any:
        raise subprocess.TimeoutExpired(argv, 30)

    port.cli = ContainerCli(host, runner=timed_out)
    port._record_start("piceli-dev-mini-0", entry, job)  # a lost record, no error


def test_reading_a_docker_hosts_history() -> None:
    """Through a container of the image it has (never pulled), from the
    cache volume (never created); an engine that does not answer is a
    ``dev-host-unavailable``."""
    from piceli.dev.hosts import ContainerCli, read_history

    host = BuildHost.docker("mini", context="ssh://builder@mini")
    calls: list[list[str]] = []
    answers = {"info": (0, b"x86_64\n"), "volume": (0, b""),
               "run": (0, b'{"run": "r-1"}\n{"run": "r-2"}\n')}  # fmt: skip

    def engine(argv: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[bytes]:
        calls.append(argv)
        code, out = answers[argv[3]]
        return subprocess.CompletedProcess(argv, code, out, b"no")

    cli = ContainerCli(host, runner=engine)
    assert [r["run"] for r in read_history(host, _dev(host), cli=cli)] == [
        "r-1", "r-2",
    ]  # fmt: skip
    joined = " ".join(calls[-1])
    assert "--pull never" in joined and "piceli-dev-cache:/cache:ro" in joined
    assert "/cache/queue-history.jsonl" in joined
    answers["volume"] = (1, b"")
    assert read_history(host, _dev(host), cli=cli) == []  # no run yet
    assert not any("create" in argv for argv in calls)
    answers["info"] = (1, b"")
    with pytest.raises(DevError) as raised:
        read_history(host, _dev(host), cli=cli)
    assert raised.value.code == "dev-host-unavailable"
    cluster = BuildHost.cluster("builder-1")
    assert read_history(cluster, _dev(node="builder-1")) == []


# ------------------------------------------------------------------ docker


class FakeCli:
    """Records the container CLI's argv; answers like an engine with nothing."""

    def __init__(self) -> None:
        self.calls: list[list[str]] = []

    def __call__(
        self, argv: list[str], **_kwargs: Any
    ) -> subprocess.CompletedProcess[bytes]:
        self.calls.append(argv)
        return subprocess.CompletedProcess(argv, 0, b"", b"")


def test_the_docker_port_starts_a_bounded_container_in_its_slot() -> None:
    from piceli.dev.hosts import ContainerCli
    from piceli.dev.jobs import run_job

    host = BuildHost.docker("mini", context="ssh://builder@mini", memory="6Gi", cpu="4")
    dev = _dev(host)
    fake = FakeCli()
    port = DockerPort(
        host, dev, cli=ContainerCli(host, runner=fake), platform="linux/amd64"
    )
    job = run_job(
        dev, dev.profile(None), run="r-1",
        spec={"command": ["true"], "cwd": "shop", "lineage_key": "shop-sh", "sources": []},
        requester="agent-1", priority="round",
    )  # fmt: skip
    port.create(job)
    entry = Entry("r-1", "agent-1", "round", "2026-10-17T10:00:00.000Z")
    assert port._claim(2, entry, job, IMAGE)
    argv = fake.calls[-1]
    assert argv[:3] == ["docker", "--host", "ssh://builder@mini"]
    assert argv[3:7] == ["run", "-d", "--name", "piceli-dev-mini-2"]
    joined = " ".join(argv)
    for flag in (
        "--cap-drop ALL",
        "--security-opt no-new-privileges",
        "--user 65532:65532",
        "-v piceli-dev-cache:/cache",
        "--platform linux/amd64",
        "--cpus 4",
        f"--memory {6 * 2**30}",
        "piceli.io/dev-slot=2",
        "piceli.io/dev-priority=round",
    ):
        assert flag in joined, flag  # fmt: skip
    spec = json.loads(next(a for a in argv if a.startswith("PICELI_DEV_SPEC="))[16:])
    assert spec["isolation_check"] is False
    assert (
        argv[-4:-1] == ["sh", IMAGE, "-c"] and "PICELI_DEV_ROLE=fetch" not in argv[-1]
    )


def test_a_docker_run_runs_under_its_supervisor_and_ends_with_its_client() -> None:
    """0.101.0: the container's first process is the supervisor, watching a
    heartbeat file; a container it ended (client gone) frees its slot at
    once and is reported as an ended run."""
    from piceli.dev.hosts import ContainerCli, DockerQueue
    from piceli.dev.jobs import run_job
    from piceli.dev.supervisor import CLIENT_GONE_EXIT

    host = BuildHost.docker("mini")
    dev = _dev(host)
    fake = FakeCli()
    port = DockerPort(host, dev, cli=ContainerCli(host, runner=fake))
    job = run_job(
        dev, dev.profile(None), run="r-1",
        spec={"command": ["true"], "cwd": "shop", "lineage_key": "shop-sh",
              "sources": [{"name": "shop"}]},
        requester="agent-1", priority="agent",
    )  # fmt: skip
    port.create(job)
    assert port._claim(0, _entry("r-1"), job, IMAGE)
    argv = fake.calls[-1]
    script = argv[-1]
    assert 'exec python3 -I -c "$PICELI_DEV_SUPERVISOR" --heartbeat' in script
    assert '-- sh -c "$PICELI_DEV_RUN"' in script
    env = {a.split("=", 1)[0]: a.split("=", 1)[1] for a in argv if "=" in a}
    assert "PICELI_DEV_ROLE=fetch" in env["PICELI_DEV_RUN"]
    assert "def main(argv" in env["PICELI_DEV_SUPERVISOR"]

    state = {"Running": False, "FinishedAt": "2026-10-17T10:00:00Z",
             "ExitCode": CLIENT_GONE_EXIT}  # fmt: skip

    def engine(argv: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[bytes]:
        fake.calls.append(argv)
        if "inspect" in argv:
            return subprocess.CompletedProcess(argv, 0, json.dumps(state).encode(), b"")
        if "ps" in argv:
            line = (
                "piceli-dev-mini-0\texited\tpiceli.io/dev-run=r-1,"
                f"piceli.io/dev-slot=0\tExited ({CLIENT_GONE_EXIT}) 3 seconds ago\n"
            )
            return subprocess.CompletedProcess(argv, 0, line.encode(), b"")
        return subprocess.CompletedProcess(argv, 0, b"", b"")

    port.cli = ContainerCli(host, runner=engine)
    port._reap("piceli-dev-mini-0")  # just ended, yet freed at once
    assert fake.calls[-1][-3:] == ["rm", "-f", "piceli-dev-mini-0"]
    port.started["r-1"] = port.started.get("r-1") or _started("piceli-dev-mini-0")
    assert port.ended("r-1") == {"reason": "dev-run-client-gone"}
    ended = DockerQueue(port.cli).ended()
    assert ended == [{"run": "r-1", "state": "cancelled",
                      "reason": "dev-run-client-gone",
                      "status": f"Exited ({CLIENT_GONE_EXIT}) 3 seconds ago"}]  # fmt: skip


def _started(container: str) -> Any:
    from piceli.dev.hosts import _Started

    return _Started(container, 0)


def test_every_docker_run_gives_the_cache_volume_to_the_run_user() -> None:
    """0.56.0: also a volume another mount created first (then root's)."""
    from piceli.dev.hosts import ContainerCli
    from piceli.dev.model import DevError

    host = BuildHost.docker("mini", context="ssh://builder@mini")
    fake = FakeCli()  # every volume exists
    port = DockerPort(host, _dev(host), cli=ContainerCli(host, runner=fake))
    port._ensure(IMAGE, lambda _line: None)
    chown = fake.calls[-1]
    assert "chown" in chown and chown[-2:] == ["65532:65532", "/cache"]
    assert not any("create" in call for call in fake.calls)

    def refused(argv: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[bytes]:
        return subprocess.CompletedProcess(
            argv, 1 if "chown" in argv else 0, b"", b"no"
        )

    port = DockerPort(host, _dev(host), cli=ContainerCli(host, runner=refused))
    with pytest.raises(DevError, match="cache volume"):
        port._ensure(IMAGE, lambda _line: None)


def test_reading_a_docker_hosts_cache_never_creates_the_volume() -> None:
    from piceli.dev.hosts import ContainerCli, clear_host_cache, host_cache

    host = BuildHost.docker("mini", context="ssh://builder@mini")
    calls: list[list[str]] = []

    def none(argv: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[bytes]:
        calls.append(argv)
        return subprocess.CompletedProcess(argv, 1, b"", b"no such volume")

    original = ContainerCli.__init__

    def patched(self: Any, host: Any, runner: Any = None, **kwargs: Any) -> None:
        original(self, host, runner=none, **kwargs)

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(ContainerCli, "__init__", patched)
        assert host_cache(host, _dev(host)) is None
        assert clear_host_cache(host, _dev(host))["cleared"] == []
    assert calls and all("inspect" in argv for argv in calls)


def test_a_host_with_its_own_cache_max_runs_with_that_budget() -> None:
    """0.48.0: a host with more disk than the cluster's claim keeps more warm."""
    from piceli.dev.hosts import ContainerCli
    from piceli.dev.jobs import run_job
    from piceli.infra.cluster import ClusterError as Invalid

    host = BuildHost.docker("big", context="ssh://builder@big", cache_max="300Gi")
    assert BuildHost.from_dict(host.describe()).cache_max == "300Gi"
    assert "cache_max" not in BuildHost.docker("small").describe()
    for bad in (
        lambda: BuildHost.docker("big", cache_max="10Mi"),
        lambda: BuildHost.cluster("node-1", cache_max="300Gi"),
    ):
        with pytest.raises(Invalid):
            bad()
    dev = _dev(host)
    fake = FakeCli()
    port = DockerPort(
        host, dev, cli=ContainerCli(host, runner=fake), platform="linux/amd64"
    )
    job = run_job(
        dev, dev.profile(None), run="r-1",
        spec={"command": ["true"], "cwd": "shop", "lineage_key": "shop-sh", "sources": []},
        requester="agent-1", priority="round",
    )  # fmt: skip
    port.create(job)
    entry = Entry("r-1", "agent-1", "round", "2026-10-17T10:00:00.000Z")
    assert port._claim(1, entry, job, IMAGE)
    argv = fake.calls[-1]
    spec = json.loads(next(a for a in argv if a.startswith("PICELI_DEV_SPEC="))[16:])
    assert spec["cache_max_bytes"] == 300 * 2**30


def test_a_cli_missing_makes_the_host_unavailable() -> None:
    from piceli.dev.hosts import ContainerCli, probe

    host = BuildHost.docker("ghost", cli="no-such-container-cli-xyz")
    state = probe(host)
    assert state.up is False and "not installed" in state.detail
    with pytest.raises(DevError) as raised:
        ContainerCli(host).platform()
    assert raised.value.code == "dev-host-unavailable"


def test_cli_runs_on_a_native_host_without_any_cluster(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from typer.testing import CliRunner

    import piceli.k8s.cli.dev as dev_cli
    from piceli.infra import Cluster, Node
    from piceli.k8s.cli import app

    host = BuildHost.native("laptop", state_dir=str(tmp_path / "state"))
    cluster = Cluster(
        "c", api="https://10.255.0.1:6443", credentials="c",
        nodes=[Node("pi00", arch="arm64", roles=["workloads"])],
        dev=_dev(host),
    )  # fmt: skip
    monkeypatch.setattr(dev_cli, "load_cluster", lambda ref: cluster)
    shop = repo(tmp_path / "shop", {"t.sh": "echo on-the-laptop"})
    monkeypatch.chdir(shop)
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    result = CliRunner().invoke(
        app, ["dev", "run", "--cluster", "infra.py:c", "--json", "--", "sh", "t.sh"]
    )
    assert result.exit_code == 0, result.stdout + result.stderr
    body = json.loads(result.stdout)
    assert body["state"] == "passed" and body["host"]["name"] == "laptop"
    assert "on-the-laptop" in result.stderr
    assert os.environ.get("PICELI_DEV_HOST") is None


def test_cache_clear_on_a_native_host(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from typer.testing import CliRunner

    import piceli.k8s.cli.dev as dev_cli
    from piceli.infra import Cluster, Node
    from piceli.k8s.cli import app

    host = BuildHost.native("laptop", state_dir=str(tmp_path / "state"))
    cluster = Cluster(
        "c", api="https://10.255.0.1:6443", credentials="c",
        nodes=[Node("pi00", arch="arm64", roles=["workloads"])], dev=_dev(host),
    )  # fmt: skip
    monkeypatch.setattr(dev_cli, "load_cluster", lambda ref: cluster)
    target = tmp_path / "state" / "cache" / "lineages" / "shop-sh" / "0" / "target"
    (target / "debug" / "deps").mkdir(parents=True)
    (target / "debug" / "deps" / "libshop-1.rlib").write_text("x")
    result = CliRunner().invoke(
        app,
        [
            "dev",
            "cache",
            "clear",
            "--cluster",
            "infra.py:c",
            "--host",
            "laptop",
            "--json",
        ],
    )
    assert result.exit_code == 0, result.stdout + result.stderr
    assert json.loads(result.stdout)["cleared"][0]["lineage"] == "shop-sh/0"
    assert not target.exists()


def test_a_native_run_keeps_the_users_cargo_home(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Its crates are already there, and ``cargo --offline`` keeps working."""
    app = repo(tmp_path / "shop", {"t.sh": 'echo "home=${CARGO_HOME:-unset}"'})
    host = BuildHost.native("laptop", state_dir=str(tmp_path / "state"))
    dev = _dev(host)
    monkeypatch.setenv("CARGO_HOME", str(tmp_path / "my-cargo"))
    lines: list[str] = []
    result = run(
        NativePort(host, dev), dev,
        RunRequest(SourceRequest("shop", app, None), ["sh", "t.sh"]),
        log=lines.append, host=host,
    )  # fmt: skip
    assert result["state"] == "passed"
    assert f"home={tmp_path / 'my-cargo'}" in lines


def test_a_native_hosts_cache_shows_its_lineages(tmp_path: Path) -> None:
    """0.53.0: from the budget check its last run wrote."""
    from piceli.dev import pod
    from piceli.dev.hosts import host_cache

    host = BuildHost.native("mac", state_dir=str(tmp_path))
    dev = DevBuilds(node="n", image="img@sha256:" + "a" * 64, hosts=[host])
    assert host_cache(host, dev) is None  # nothing ran there yet
    cache = tmp_path / "cache"
    (cache / "lineages" / "shop-rust" / "0").mkdir(parents=True)
    pod.evict(cache, 10**9, now=1000.0)
    found = host_cache(host, dev)
    assert found is not None and found["at"] == 1000.0
    assert [item["name"] for item in found["lineages"]] == ["shop-rust/0"]


# ------------------------------------------------------------------ hold


def test_a_hold_stops_new_runs_until_it_ends_and_says_why(tmp_path: Path) -> None:
    """0.103.0: while a host is held nothing starts there (a free slot
    too); the waiting run says who holds it, until when and why; once the
    hold is released it starts."""
    from piceli.dev.hosts import hold_record, queue_view

    queue = FileQueue(tmp_path / "q")
    record = hold_record("mini", "benchmark", "coordinator", 600)
    assert queue.take_hold(record)
    late = _entry("r-002", "agent-1", "round")
    queue.register(late)
    view = queue_view(queue, 2)
    assert view["hold"]["reason"] == "benchmark"
    assert view["hold"]["by"] == "coordinator"
    (waiting,) = view["waiting"]
    assert waiting["waiting_for"].startswith("held by coordinator until ")
    assert waiting["waiting_for"].endswith(": benchmark")
    clock = {"now": 0.0}
    seen: list[str] = []

    def tick(seconds: float) -> None:
        clock["now"] += seconds

    with pytest.raises(DevError) as raised:
        acquire(
            queue, late, 2, lambda n: queue.claim(n, late),
            timeout=2, on_wait=seen.append, clock=lambda: clock["now"], sleep=tick,
        )  # fmt: skip
    assert raised.value.code == "dev-queue-timeout"
    assert seen and "held by coordinator until " in seen[0]
    assert queue.release_hold(only=record)
    slot = acquire(
        queue, late, 2, lambda n: queue.claim(n, late),
        timeout=2, on_wait=seen.append, clock=lambda: clock["now"], sleep=tick,
    )  # fmt: skip
    assert slot == 0
    assert queue_view(queue, 2)["hold"] is None
    queue.release(0)


def test_an_expired_hold_is_no_hold_and_is_removed(tmp_path: Path) -> None:
    from piceli.dev.hosts import hold_record

    queue = FileQueue(tmp_path / "q")
    old = hold_record("mini", "crashed client", "agent-1", 60, now=1_000_000.0)
    queue.hold_path.write_text(json.dumps(old))
    assert queue.hold() is None
    assert not queue.hold_path.exists()
    # Taken over at once, also when the reader that removes it is the taker.
    queue.hold_path.write_text(json.dumps(old))
    fresh = hold_record("mini", "benchmark", "agent-2", 60)
    assert queue.take_hold(fresh)
    assert (queue.hold() or {})["by"] == "agent-2"
    assert [p.name for p in (tmp_path / "q").iterdir() if p.name.startswith(".")] == []


def test_a_second_hold_is_refused_and_only_its_owner_ends_it_on_exit(
    tmp_path: Path,
) -> None:
    from piceli.dev.hosts import hold_record

    first = hold_record("mini", "benchmark", "agent-1", 600)
    second = hold_record("mini", "profiling", "agent-2", 600)
    assert FileQueue(tmp_path / "q").take_hold(first)
    other = FileQueue(tmp_path / "q")
    assert not other.take_hold(second)
    assert (other.hold() or {})["by"] == "agent-1"
    assert not other.release_hold(only=second)  # not its hold: it stays
    assert other.hold() is not None
    assert other.release_hold()  # --release ends whoever's hold
    assert other.hold() is None and not other.release_hold()


class _Draining(FileQueue):
    """A queue whose runs and builds end after ``polls`` looks (or never)."""

    def __init__(self, directory: Path, polls: int | None) -> None:
        super().__init__(directory)
        self.polls = polls
        self.looks = 0

    def running(self) -> list[Entry]:
        self.looks += 1
        if self.polls is not None and self.looks > self.polls:
            return []
        return [Entry("r-001", "agent-1", "round", "", 0)]

    def builds(self) -> list[str]:
        if self.polls is not None and self.looks > self.polls:
            return []
        return ["b" * 20]


def test_drain_waits_for_runs_and_builds_and_reports_what_still_runs(
    tmp_path: Path,
) -> None:
    from piceli.dev.hosts import drain

    clock = {"now": 0.0}
    said: list[str] = []

    def tick(seconds: float) -> None:
        clock["now"] += max(seconds, 0.5)

    ends = _Draining(tmp_path / "a", polls=3)
    found = drain(
        ends, timeout=60, on_wait=said.append, clock=lambda: clock["now"], sleep=tick
    )
    assert found == [] and ends.looks == 4
    assert said == [f"waiting for run r-001 (agent-1, round), build {'b' * 20} to end"]
    stays = _Draining(tmp_path / "b", polls=None)
    found = drain(stays, timeout=5, clock=lambda: clock["now"], sleep=tick)
    assert found == [
        {"run": "r-001", "requester": "agent-1", "priority": "round"},
        {"build": "b" * 20},
    ]
    assert drain(stays, timeout=0, clock=lambda: clock["now"], sleep=tick) == found


class HoldEngine:
    """A container CLI with one hold container (or none) and build
    containers; records every argv."""

    def __init__(self, labels: dict[str, str] | None = None) -> None:
        self.labels = labels
        self.calls: list[list[str]] = []
        self.listed = ""

    def __call__(
        self, argv: list[str], **_kwargs: Any
    ) -> subprocess.CompletedProcess[bytes]:
        self.calls.append(argv)
        args = argv[1:]
        if args[0] == "inspect" and args[-1] == "piceli-dev-mini-hold":
            if self.labels is None:
                return subprocess.CompletedProcess(argv, 1, b"", b"No such object")
            return subprocess.CompletedProcess(
                argv, 0, json.dumps(self.labels).encode(), b""
            )
        if args[0] == "create":
            if self.labels is not None:
                message = b"Conflict. The container name is already in use"
                return subprocess.CompletedProcess(argv, 1, b"", message)
            self.labels = dict(
                item.split("=", 1) for item in args[1:] if item.startswith("piceli.io/")
            )
            return subprocess.CompletedProcess(argv, 0, b"", b"")
        if args[0] == "rm":
            self.labels = None
        if args[0] == "ps":
            return subprocess.CompletedProcess(argv, 0, self.listed.encode(), b"")
        return subprocess.CompletedProcess(argv, 0, b"", b"")


def test_a_docker_hold_is_a_created_container_and_builder_builds_are_work() -> None:
    from piceli.dev.hosts import ContainerCli, DockerQueue, hold_record

    host = BuildHost.docker("mini")
    engine = HoldEngine()
    queue = DockerQueue(ContainerCli(host, runner=engine))
    assert queue.hold() is None
    record = hold_record("mini", "benchmark", "agent-1", 600)
    assert queue.take_hold(record, IMAGE)
    (create,) = [argv for argv in engine.calls if argv[1] == "create"]
    assert create[1:4] == ["create", "--name", "piceli-dev-mini-hold"]
    joined = " ".join(create)
    for label in (
        "piceli.io/dev-host=mini",
        "piceli.io/dev-hold=1",
        "piceli.io/dev-hold-reason=benchmark",
        "piceli.io/dev-hold-by=agent-1",
        f"piceli.io/dev-hold-until={record['until']}",
    ):
        assert label in joined, label
    assert create[-1] == IMAGE and "start" not in [argv[1] for argv in engine.calls]
    assert (queue.hold() or {})["reason"] == "benchmark"
    # The engine refuses a second container of the name: a second hold.
    assert not queue.take_hold(hold_record("mini", "other", "agent-2", 600), IMAGE)
    # Expired: no hold, and the marker is removed.
    engine.labels = {
        **(engine.labels or {}),
        "piceli.io/dev-hold-until": "2026-01-01T00:00:00Z",
    }
    assert queue.hold() is None
    assert ["docker", "rm", "-f", "piceli-dev-mini-hold"] in engine.calls
    # Build containers of builder serve on this host are running work.
    engine.listed = (
        "piceli-build-1\trunning\tpiceli.io/dev-host=mini,"
        f"piceli.io/builder-build={'c' * 20}\tUp 2 minutes\n"
    )
    assert queue.builds() == ["c" * 20]


def test_a_held_host_is_not_preferred_for_a_new_run() -> None:
    from piceli.dev.hosts import hold_record

    laptop, mini = BuildHost.docker("laptop"), BuildHost.docker("mini")
    held = _state(laptop)
    held.queue = {"hold": hold_record("laptop", "benchmark", "agent-1", 600)}
    found = candidates(
        _dev(laptop, mini),
        probe=lambda h: held if h.name == "laptop" else _state(mini),
    )
    assert [state.host.name for state in found] == ["mini", "laptop"]
