"""0.104.0: ``BuildHost(machine=)`` and a hold of the cluster's builder node
(``piceli dev hold --host NODE``): the node's queue stops, and so does every
docker or native host that declares the same machine."""

from __future__ import annotations

import json
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

from piceli.dev.cluster import DevCluster
from piceli.dev.hosts import (
    ClusterQueue,
    Entry,
    FileQueue,
    MachineQueue,
    drain,
    hold_record,
    machine_mates,
)
from piceli.dev.model import BuildHost, DevBuilds, DevError, DevProfile
from piceli.dev.scheduler import Scheduler
from piceli.infra import Cluster, Node
from piceli.k8s.cli import app

IMAGE = "ghcr.io/example/builder@sha256:" + "a" * 64


class FakeApi:
    """The ConfigMaps and Jobs ``DevCluster`` touches, in memory."""

    def __init__(self, jobs: list[dict[str, Any]] | None = None) -> None:
        self.maps: dict[str, dict[str, Any]] = {}
        self.items = jobs or []

    def call(
        self,
        path: str,
        method: str,
        body: Any = None,
        content: str = "",
        *,
        missing_ok: bool = True,
    ) -> Any:
        if "/jobs" in path:
            return {"items": self.items}
        name = path.rsplit("/", 1)[-1]
        if method == "POST":
            name = body["metadata"]["name"]
            if name in self.maps:
                raise RuntimeError("409 already exists")
            self.maps[name] = body
            return body
        if method == "DELETE":
            self.maps.pop(name, None)
            return None
        return self.maps.get(name)


def running_job(run: str) -> dict[str, Any]:
    return {
        "metadata": {
            "name": f"piceli-dev-{run}",
            "creationTimestamp": "2026-12-06T07:00:00Z",
            "labels": {
                "piceli.io/dev-run": run,
                "piceli.io/dev-requester": "agent-2",
                "piceli.io/dev-priority": "agent",
            },
        },
        "spec": {"suspend": False},
        "status": {"active": 1},
    }


# ------------------------------------------------------------ the declaration


def test_machine_is_declared_validated_and_kept_when_described() -> None:
    docker = BuildHost.docker("builder-1", machine="shop-1")
    assert docker.machine == "shop-1"
    assert docker.describe()["machine"] == "shop-1"
    assert BuildHost.from_dict(docker.describe()) == docker
    for kind in (
        BuildHost.native("mac-1", machine="shop-1"),
        BuildHost.cluster("node-1", machine="shop-1"),
    ):
        assert BuildHost.from_dict(kind.describe()).machine == "shop-1"
    # Without it nothing changes: the description has no new key.
    assert "machine" not in BuildHost.docker("builder-2").describe()
    for bad in ("", "a b", "-x", "x/y", "m" * 64):
        with pytest.raises(Exception, match="machine"):
            BuildHost.docker("builder-3", machine=bad)


def test_mates_are_the_docker_and_native_hosts_of_the_same_machine() -> None:
    node = BuildHost.cluster("node-1", machine="shop-1")
    docker = BuildHost.docker("builder-1", machine="shop-1")
    native = BuildHost.native("mac-1", machine="shop-1")
    other = BuildHost.docker("builder-2", machine="shop-2")
    alone = BuildHost.docker("builder-3")
    dev = DevBuilds(
        node="node-1", image=IMAGE, hosts=[node, docker, native, other, alone]
    )
    assert [h.name for h in machine_mates(dev, node)] == ["builder-1", "mac-1"]
    assert machine_mates(dev, alone) == []  # no machine: alone
    bare = DevBuilds(node="node-1", image=IMAGE, hosts=[docker])
    assert machine_mates(bare, bare.hosts[0]) == []  # the auto node has none


# ------------------------------------------------------------ the node's hold


def test_the_cluster_keeps_one_hold_of_the_node_that_expires() -> None:
    api = FakeApi()
    port = DevCluster(api)
    assert port.hold() is None
    first = hold_record("node-1", "bench", "agent-1", 600, machine="shop-1")
    assert port.take_hold(first) is True
    found = port.hold()
    assert found is not None and found["by"] == "agent-1"
    assert found["machine"] == "shop-1"
    second = hold_record("node-1", "profiling", "agent-2", 600)
    assert port.take_hold(second) is False  # one hold at a time
    queue = ClusterQueue(port)
    assert queue.release_hold(only=second) is False  # not its hold
    assert queue.release_hold(only=first) is True
    assert port.hold() is None and queue.release_hold() is False
    # An expired hold is no hold: it is removed and taken over.
    old = hold_record("node-1", "crashed", "agent-1", 60, now=1_000_000.0)
    api.maps["piceli-dev-hold"] = {"data": {"hold.json": json.dumps(old)}}
    assert port.hold() is None and "piceli-dev-hold" not in api.maps
    api.maps["piceli-dev-hold"] = {"data": {"hold.json": json.dumps(old)}}
    assert port.take_hold(second) is True


class SchedulerPort:
    def __init__(self, jobs: list[dict[str, Any]], hold: Any) -> None:
        self.items = jobs
        self.current = hold
        self.unsuspended: list[str] = []
        self.published: list[dict[str, Any]] = []

    def jobs(self, selector: str | None = None) -> list[dict[str, Any]]:
        return self.items

    def hold(self) -> Any:
        if isinstance(self.current, Exception):
            raise self.current
        return self.current

    def unsuspend(self, run: str) -> None:
        self.unsuspended.append(run)

    def node(self, name: str) -> dict[str, Any]:
        return {"status": {"allocatable": {"cpu": "8", "memory": "16Gi"}}}

    def publish(self, document: dict[str, Any]) -> None:
        self.published.append(document)


def queued_job(run: str) -> dict[str, Any]:
    found = running_job(run)
    found["spec"]["suspend"] = True
    found["status"] = {}
    return found


def test_a_held_node_starts_no_run_until_the_hold_ends() -> None:
    record = hold_record("node-1", "bench", "agent-1", 600, machine="shop-1")
    port = SchedulerPort([running_job("busy"), queued_job("q1")], record)
    dev = DevBuilds(node="node-1", image=IMAGE, slots=3)
    scheduler = Scheduler(port, dev, clock=lambda: 1000.0)
    status = scheduler.tick()
    assert port.unsuspended == []  # a free slot, and nothing starts
    assert [r["run"] for r in status["running"]] == ["busy"]  # not touched
    assert status["held"]["cause"] == "dev-host-held"
    assert status["held"]["hold"]["by"] == "agent-1"
    (waiting,) = status["queued"]
    assert waiting["waiting_for"].startswith("held by agent-1 until ")
    assert waiting["waiting_for"].endswith(": bench")
    port.current = None  # the hold ends
    scheduler.tick()
    assert port.unsuspended == ["q1"]


def test_a_hold_that_cannot_be_read_does_not_stop_the_queue() -> None:
    port = SchedulerPort([queued_job("q1")], RuntimeError("api down"))
    Scheduler(port, DevBuilds(node="n", image=IMAGE, slots=1), clock=lambda: 5.0).tick()
    assert port.unsuspended == ["q1"]


# ------------------------------------------------------------ the machine's hold


def machine_queue(tmp_path: Path, api: FakeApi) -> tuple[MachineQueue, dict[str, Any]]:
    node = BuildHost.cluster("node-1", machine="shop-1")
    mate = BuildHost.native("mac-1", machine="shop-1", state_dir=str(tmp_path / "mac"))
    files = FileQueue(tmp_path / "mac" / "queue")
    return MachineQueue(ClusterQueue(DevCluster(api)), node, [(mate, files)]), {
        "files": files
    }


def test_holding_the_node_holds_its_machine_mates(tmp_path: Path) -> None:
    api = FakeApi()
    queue, parts = machine_queue(tmp_path, api)
    record = hold_record("node-1", "bench", "agent-1", 600, machine="shop-1")
    assert queue.take_hold(record) is True
    assert queue.hold() is not None  # the node
    mate_hold = parts["files"].hold()  # what builder serve on the machine reads
    assert mate_hold is not None and mate_hold["host"] == "mac-1"
    assert mate_hold["reason"] == "bench (machine shop-1, held with node-1)"
    assert mate_hold["until"] == record["until"] and mate_hold["by"] == "agent-1"
    # A second hold meets the node's.
    other, _ = machine_queue(tmp_path, api)
    assert other.take_hold(hold_record("node-1", "x", "agent-2", 60)) is False
    # Ending it ends both; --release (a fresh command) ends the mates it made.
    assert queue.release_hold(only=record) is True
    assert queue.hold() is None and parts["files"].hold() is None
    assert queue.take_hold(record) is True
    fresh, _ = machine_queue(tmp_path, api)
    assert fresh.release_hold() is True
    assert parts["files"].hold() is None and fresh.hold() is None


def test_a_mate_held_by_someone_else_refuses_the_whole_hold(tmp_path: Path) -> None:
    api = FakeApi()
    queue, parts = machine_queue(tmp_path, api)
    theirs = hold_record("mac-1", "their bench", "agent-9", 600)
    assert parts["files"].take_hold(theirs)
    with pytest.raises(DevError, match=r"mac-1.*their bench"):
        queue.take_hold(hold_record("node-1", "bench", "agent-1", 600))
    assert DevCluster(api).hold() is None  # the node's hold was undone
    assert (parts["files"].hold() or {})["by"] == "agent-9"  # theirs stays


def test_the_drain_waits_for_the_node_and_the_mates(tmp_path: Path) -> None:
    api = FakeApi([running_job("on-node")])
    queue, parts = machine_queue(tmp_path, api)
    assert parts["files"].claim(0, Entry("on-mac", "agent-3", "agent", "2026-12-06"))
    try:
        found = drain(queue, timeout=0)
    finally:
        parts["files"].release(0)
    assert sorted(item["run"] for item in found) == ["on-mac", "on-node"]
    api.items = []
    assert drain(queue, timeout=0) == []


# ------------------------------------------------------------ the command


@pytest.fixture
def world(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    import piceli.k8s.cli.dev as dev_cli

    api = FakeApi()
    mac = tmp_path / "mac"
    cluster = Cluster(
        "c", api="https://10.255.0.1:6443", credentials="c",
        nodes=[Node("pi00", arch="arm64", roles=["workloads"])],
        dev=DevBuilds(
            node="pi00", image=IMAGE,
            hosts=[
                BuildHost.cluster("pi00", machine="shop-1"),
                BuildHost.native("mac-1", machine="shop-1", state_dir=str(mac)),
                BuildHost.native("mac-2", machine="shop-2",
                                 state_dir=str(tmp_path / "other")),
            ],
            profiles=[DevProfile("sh", tools=["sh"], toolchain=None)],
        ),
    )  # fmt: skip

    @contextmanager
    def opened(*_args: Any) -> Iterator[tuple[DevCluster, None]]:
        yield DevCluster(api), None

    monkeypatch.setattr(dev_cli, "load_cluster", lambda ref: cluster)
    monkeypatch.setattr(dev_cli, "_port", opened)
    monkeypatch.setattr(dev_cli, "_cluster_up", lambda *a: True)
    monkeypatch.setattr(dev_cli, "_cluster_hold", lambda *a: DevCluster(api).hold())
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("PICELI_DEV_REQUESTER", "agent-1")
    return {
        "api": api,
        "mate": mac / "queue" / "hold.json",
        "unrelated": tmp_path / "other" / "queue" / "hold.json",
    }


def hold(*args: str, host: str = "pi00") -> Any:
    return CliRunner().invoke(
        app, ["dev", "hold", "--cluster", "infra.py:c", "--host", host, *args]
    )


def test_dev_hold_names_the_builder_node_and_holds_its_machine(
    world: dict[str, Any],
) -> None:
    result = hold("--for", "10m", "--reason", "benchmark", "--json")
    assert result.exit_code == 0, result.stdout + result.stderr
    body = json.loads(result.stdout)
    assert (body["host"], body["reason"], body["drained"]) == (
        "pi00",
        "benchmark",
        True,
    )
    assert "piceli-dev-hold" in world["api"].maps  # the scheduler's marker
    assert world["mate"].exists()  # builder serve's, on the machine
    assert not world["unrelated"].exists()  # another machine: untouched

    # The second hold is refused, naming the holder.
    again = hold("--for", "5m", "--reason", "profiling", "--requester", "agent-2")
    assert again.exit_code == 2
    assert json.loads(again.stdout)["reason"] == "dev-host-held"

    # dev hosts shows the node's and the mate's hold.
    shown = CliRunner().invoke(
        app, ["dev", "hosts", "--cluster", "infra.py:c", "--json"]
    )
    assert shown.exit_code == 0, shown.stdout + shown.stderr
    rows = {h["name"]: h for h in json.loads(shown.stdout)["hosts"]}
    assert rows["pi00"]["queue"]["hold"]["reason"] == "benchmark"
    assert rows["mac-1"]["queue"]["hold"]["by"] == "agent-1"
    assert rows["mac-1"]["machine"] == "shop-1"
    assert (rows["mac-2"]["queue"] or {}).get("hold") is None
    assert len([x for x in shown.stderr.splitlines() if "HELD by" in x]) == 2
    assert "machine shop-1" in shown.stderr

    released = hold("--release", "--json")
    assert released.exit_code == 0, released.stdout + released.stderr
    assert json.loads(released.stdout)["released"] is True
    assert "piceli-dev-hold" not in world["api"].maps
    assert not world["mate"].exists()


def test_a_command_holds_the_node_while_it_runs(world: dict[str, Any]) -> None:
    seen = world["mate"].parent.parent / "seen"
    script = f'test -f "{world["mate"]}" && touch "{seen}"'
    result = hold("--for", "10m", "--reason", "benchmark", "--", "sh", "-c", script)
    assert result.exit_code == 0, result.stdout + result.stderr
    assert seen.exists()
    assert "piceli-dev-hold" not in world["api"].maps  # its exit ended it
    assert not world["mate"].exists()


def test_builder_serve_on_a_native_host_reads_its_hold(
    world: dict[str, Any], tmp_path: Path
) -> None:
    from piceli.k8s.cli.builder import _hold_reader

    mate = BuildHost.native("mac-1", machine="shop-1", state_dir=str(tmp_path / "mac"))
    read = _hold_reader(None, mate)
    assert read() is None
    assert hold("--for", "10m", "--reason", "benchmark").exit_code == 0
    assert read()["reason"].startswith("benchmark")  # type: ignore[index]
    assert _hold_reader(None, BuildHost.cluster("pi00")) is None
