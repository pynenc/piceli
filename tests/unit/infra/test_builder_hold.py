"""0.151.0: while the cluster's builder node is held (``piceli dev hold``), no
image build Job starts on it: neither the in-cluster fallback of a build that
waits for a build host, nor a build of a controller that builds only in the
cluster. The build waits and says until when; a Job that runs goes on.

The real controller and real Git repositories; the builder, the hold's
ConfigMap and the cluster are fakes.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from piceli.dev.cluster import DevCluster
from piceli.dev.hosts import hold_record
from piceli.dev.model import DevBuilds
from piceli.gitops.state import ConfigMapChannel
from piceli.infra import Node
from piceli.infra.remote_builds import HANDOVER_SECONDS
from tests.unit.dev.test_machine_hold import FakeApi, running_job
from tests.unit.infra.test_async_builds import JobFake
from tests.unit.infra.test_remote_builds import _world

IMAGE = "ghcr.io/example/builder@sha256:" + "a" * 64
NODE = "my-cluster-worker"


def _declare(controller: Any, /, **values: Any) -> None:
    """Set ``values`` on the cluster that the composition declares."""
    for name, value in values.items():
        object.__setattr__(controller.composition.cluster, name, value)


def _held_world(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    nodes: tuple[Node, ...] = (Node(NODE, arch="amd64"),),
    builder: Any = None,
) -> dict[str, Any]:
    """Builds on hosts, then in the cluster after 20 s; ``world["hold"]`` is
    what ``piceli dev hold`` wrote."""
    world = _world(tmp_path, monkeypatch, host_wait="20s")
    controller = world["controller"]
    _declare(controller, nodes=nodes, dev=DevBuilds(node=NODE, image=IMAGE))
    if builder is not None:
        controller.ports.builder = builder
    world["hold"] = None
    world["channel"].read_hold = lambda: world["hold"]
    world["lines"] = []
    controller.log = world["lines"].append
    return world


def _hold(world: dict[str, Any], seconds: float = 600) -> None:
    now = world["clock"]["now"]
    world["hold"] = hold_record(
        NODE, reason="measure the disk", by="agent-1", seconds=seconds, now=now
    )


def _poll(world: dict[str, Any], seconds: float = 0) -> dict[str, Any]:
    world["clock"]["now"] += seconds
    status: dict[str, Any] = world["controller"].poll_once()
    return status


def _iso(seconds: float) -> str:
    return datetime.fromtimestamp(seconds, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def test_the_fallback_waits_until_the_hold_is_released(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = _held_world(tmp_path, monkeypatch)
    built = world["ports"].builder.built
    _hold(world)
    until = _iso(world["clock"]["now"] + 600)
    _poll(world)
    status = _poll(world, 120)  # far past host_wait
    main = status["envs"]["main"]
    assert built == []
    assert main["state"] == "retrying" and main["reason"] == "build-waiting"
    assert main["waiting_for"].endswith(
        f"; the in-cluster fallback waits: builder node {NODE} is held by agent-1 "
        f"until {until}: measure the disk"
    )
    assert status["controller"]["builder_hold"]["by"] == "agent-1"

    world["hold"] = None  # released
    status = _poll(world, 10)
    assert built == [], "the build hosts held with the node may claim it first"
    assert "builder_hold" not in status["controller"]
    ends = _iso(world["clock"]["now"] + HANDOVER_SECONDS)
    assert f"in-cluster fallback at {ends}" in (status["envs"]["main"]["waiting_for"])
    status = _poll(world, HANDOVER_SECONDS + 1)
    assert built, "the fallback did not build after the hold"
    assert status["envs"]["main"]["state"] == "deployed"
    said = [line for line in world["lines"] if line.startswith("the builder node is")]
    assert len(said) == 2, said  # once when it starts, once when it ends


def test_a_hold_nobody_releases_ends_by_itself(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = _held_world(tmp_path, monkeypatch)
    _hold(world, seconds=300)
    _poll(world)
    _poll(world, 120)
    assert world["ports"].builder.built == []
    _poll(world, 181)  # its record is still there, its time is over
    _poll(world, HANDOVER_SECONDS + 1)
    assert world["ports"].builder.built


def test_a_hold_that_cannot_be_read_lasts_until_its_own_end(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = _held_world(tmp_path, monkeypatch)
    _hold(world, seconds=300)
    _poll(world)

    def broken() -> Any:
        raise RuntimeError("503 from the API")

    world["channel"].read_hold = broken
    _poll(world, 60)
    _poll(world, 60)
    assert world["ports"].builder.built == []
    assert sum("not readable" in line for line in world["lines"]) == 1
    _poll(world, 181)
    _poll(world, HANDOVER_SECONDS + 1)
    assert world["ports"].builder.built


def test_a_hold_nobody_ever_read_holds_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = _held_world(tmp_path, monkeypatch)

    def broken() -> Any:
        raise RuntimeError("403 from the API")

    world["channel"].read_hold = broken
    _poll(world)
    _poll(world, 21)
    assert world["ports"].builder.built


@pytest.mark.parametrize(
    ("nodes", "waits"),
    [
        ((Node(NODE, arch="amd64", roles=("builder",)),), True),
        ((Node(NODE, arch="amd64"), Node("n2", arch="amd64", roles=("builder",))), False),
    ],
    ids=["the-builder", "another-node"],
)  # fmt: skip
def test_only_a_hold_of_the_node_the_jobs_run_on_counts(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    nodes: tuple[Node, ...],
    waits: bool,
) -> None:
    world = _held_world(tmp_path, monkeypatch, nodes=nodes)
    _hold(world)
    _poll(world)
    _poll(world, 21)
    assert (world["ports"].builder.built == []) is waits


@pytest.mark.parametrize("jobs", [False, True], ids=["waits-for-jobs", "async"])
def test_a_controller_that_builds_only_in_the_cluster_waits_too(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, jobs: bool
) -> None:
    fake = JobFake() if jobs else None
    if fake is not None:
        fake.asynchronous = True
    world = _held_world(tmp_path, monkeypatch, builder=fake)
    controller = world["controller"]
    cluster = controller.composition.cluster
    _declare(controller, controller=replace(cluster.controller, builds=("cluster",)))
    _hold(world)
    main = _poll(world)["envs"]["main"]
    assert controller.ports.builder.built == []
    assert main["state"] == "retrying" and main["reason"] == "build-waiting", main
    assert "in the cluster: builder node" in main["waiting_for"]
    assert main["attempts"] == 0  # waiting is not a failed attempt
    world["hold"] = None
    _poll(world, 601)
    if fake is not None:
        assert fake.started
    else:
        assert controller.ports.builder.built


def test_a_job_that_runs_when_the_hold_starts_goes_on(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    jobs = JobFake()
    world = _held_world(tmp_path, monkeypatch, builder=jobs)
    jobs.asynchronous = True
    _poll(world)
    _poll(world, 21)
    started = list(jobs.started)
    assert started
    _hold(world)
    _poll(world, 11)
    assert jobs.stopped == [] and jobs.started == started
    jobs.done |= {name for name, _work in started}
    status = _poll(world, 11)
    assert status["envs"]["main"]["state"] == "deployed"


def test_the_channel_reads_what_dev_hold_wrote() -> None:
    api = FakeApi()
    record = hold_record(NODE, reason="r", by="agent-1", seconds=600)
    assert DevCluster(api).take_hold(record)  # type: ignore[arg-type]
    channel = ConfigMapChannel.__new__(ConfigMapChannel)
    channel._read = api.maps.get  # type: ignore[method-assign]
    assert channel.read_hold() == record
    api.maps.clear()
    assert channel.read_hold() is None
    api.maps["piceli-dev-hold"] = {"data": {"hold.json": "not json"}}
    assert channel.read_hold() is None


def test_dev_hold_waits_for_image_build_jobs() -> None:
    def job(name: str, active: int) -> dict[str, Any]:
        labels = {"piceli.io/build": "true"}
        return {"metadata": {"name": name, "labels": labels}, "status": {"active": active}}  # fmt: skip

    api = FakeApi([job("build-1", 1), job("build-2", 0), running_job("r1")])
    cluster = DevCluster(api)  # type: ignore[arg-type]
    assert cluster.image_builds() == ["build-1"]

    def denied(*_args: Any, **_more: Any) -> Any:
        raise RuntimeError("403")

    api.call = denied  # type: ignore[method-assign]
    assert cluster.image_builds() == []
