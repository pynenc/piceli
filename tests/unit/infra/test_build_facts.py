"""0.143.0: what the machine did to an image build, on its trace.

Memory per step, the machine's load, the cache check, the queue, and the
steps a stopped build had done. The controller, the requests, the watcher
thread and the host build's processes are real; the build container and the
cgroup are fakes.
"""

from __future__ import annotations

import json
import math
import sys
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

pytest.importorskip("opentelemetry.sdk")

from piceli.artifacts import cache_budget, step_records
from piceli.artifacts.step_records import (
    STEP_LINES_ENV,
    STEP_MARKER,
    StepLines,
    StepMemory,
    step_line,
)
from piceli.dev import measure
from piceli.gitops.build_spans import describe
from piceli.gitops.state import (
    build_failed_request,
    build_host_lease_request,
    build_stopped_request,
    built_request,
    request,
)
from piceli.infra import remote_builds
from tests.unit.host_build_support import publish_base, write_project
from tests.unit.infra.test_controller_otel import Signals
from tests.unit.infra.test_image_build_spans import (
    STEPS,
    T0,
    _builds,
    _children,
    _claimed,
    _described,
    _iso,
    _receipt,
    _seconds,
)
from tests.unit.infra.test_remote_builds import _images, _next_try, _world
from tests.unit.infra.test_stop_unwanted_build import _sleeping, _worker
from tests.unit.test_host_build import build
from tests.unit.test_registry_delivery import FakeRegistry

GIB = 2**30
MEMORY = {"peak_bytes": 6 * GIB, "anon_peak_bytes": 5 * GIB, "limit_bytes": 8 * GIB,
          "source": "kernel"}  # fmt: skip
LOAD = {
    "start": {"at": T0, "load1": 1.5, "cpus": 8, "memory_available_bytes": 20 * GIB},
    "end": {"at": T0, "load1": 9.0, "cpus": 8, "memory_pressure_some": 12.5},
}
CACHE = {"schema": "piceli.cache-budget.v1", "evicted": ["target/arm64-16384"],
         "evicted_for": "filesystem-low", "freed_bytes": 3 * GIB, "trimmed_units": 7,
         "max_bytes": cache_budget.UNLIMITED, "fs_low": True, "over_budget": False,
         "lineages": [{"private": "x"}]}  # fmt: skip


@pytest.fixture
def world(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    found = _world(tmp_path, monkeypatch)
    signals = Signals()
    controller = found["controller"]
    controller.telemetry = signals.telemetry(tmp_path / "state", found["clock"])
    controller.telemetry.attach(controller)
    return {**found, "signals": signals}


def _cgroup(path: Path, current: int, peak: int) -> Path:
    path.mkdir(exist_ok=True)
    (path / "memory.current").write_text(f"{current}\n")
    (path / "memory.peak").write_text(f"{peak}\n")
    (path / "memory.max").write_text("8000\n")
    (path / "memory.stat").write_text(f"anon {current // 2}\nfile 1\n")
    return path


# ------------------------------------------------------------- in the build


def test_steps_beside_each_other_share_their_memory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    group = _cgroup(tmp_path / "cgroup", 1000, 1500)
    monkeypatch.setattr(measure, "CGROUP", group)
    with StepMemory() as alone:
        _cgroup(group, 4000, 5000)
    assert alone.record() == {
        "memory": {"peak_bytes": 5000, "source": "kernel", "anon_peak_bytes": 2000,
                   "limit_bytes": 8000},
    }  # fmt: skip
    with StepMemory() as one:
        with StepMemory() as two:
            pass
    assert one.record()["memory"]["shared"] is True
    assert two.record()["memory"]["shared"] is True
    # Under the container's earlier peak: only what was sampled.
    assert one.record()["memory"]["source"] == "sampled"
    assert one.record()["memory"]["peak_bytes"] == 4000
    monkeypatch.setattr(measure, "CGROUP", tmp_path / "none")
    with StepMemory() as outside:
        pass
    assert outside.record() == {} and not step_records._running


@pytest.fixture
def registry() -> Iterator[FakeRegistry]:
    fake = FakeRegistry()
    yield fake
    fake.close()


def test_a_real_build_says_its_steps_as_they_run(
    tmp_path: Path,
    registry: FakeRegistry,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from piceli.artifacts.host_build import HostBuildGrant, HostBuildSpec
    from tests.unit.host_build_support import FACTS_16K

    project = write_project(tmp_path / "p", registry.port, publish_base(registry))
    monkeypatch.setattr(measure, "CGROUP", _cgroup(tmp_path / "cgroup", 1000, 1500))
    monkeypatch.setenv(STEP_LINES_ENV, "1")
    cache = tmp_path / "cache"
    spec = HostBuildSpec.from_toml(project).for_node(FACTS_16K).with_cache_dir(cache)
    said: list[str] = []
    receipt = spec.run(
        HostBuildGrant(spec.plan().plan_hash, time.time() + 600),
        tmp_path / "out",
        progress=said.append,
    ).to_dict()
    lines = StepLines()
    taken = [text for text in said if lines.take(text)]
    assert taken and all(text.startswith(STEP_MARKER) for text in taken)
    assert lines.ended == receipt["steps"] and not lines.running
    first = next(s for s in receipt["steps"] if s["kind"] == "command-1")
    assert first["cache"] == {"cold": "new"}
    assert first["memory"]["peak_bytes"] == 1000 and "shared" not in first["memory"]
    images = [s for s in receipt["steps"] if s["kind"].startswith("image-")]
    assert images and all(s["memory"]["limit_bytes"] == 8000 for s in images)
    # Without a builder that reads them, no line; a warm target, no reason.
    monkeypatch.delenv(STEP_LINES_ENV)
    said.clear()
    again = build(project, cache, tmp_path / "again")
    assert not [text for text in said if STEP_MARKER in text]
    assert all("cache" not in step for step in again["steps"])


def test_a_cold_target_says_why(tmp_path: Path) -> None:
    cache = tmp_path / "cache"
    target = cache / "target" / "arm64-16384"
    assert cache_budget.why_cold(cache, target) == {"cold": "new"}
    target.mkdir(parents=True)
    assert cache_budget.why_cold(cache, target) == {"cold": "new"}
    (target / "blob").write_bytes(b"x" * 9000)
    assert cache_budget.why_cold(cache, target) is None
    report = cache_budget.enforce(cache, 1, now=1_000_000.0)
    assert report["evicted"] == ["target/arm64-16384"]
    assert cache_budget.why_cold(cache, target) == {
        "cold": "evicted",
        "evicted_for": "over-budget",
        "evicted_at": "1970-01-12T13:46:40Z",
    }
    (cache / cache_budget.EVICTED_FILE).write_text("[broken")
    assert cache_budget.why_cold(cache, target) == {"cold": "new"}


# --------------------------------------------------------------- step lines


def test_the_step_lines_of_a_stopped_build() -> None:
    clock = {"now": 100.0}
    lines = StepLines(lambda: clock["now"])
    done = {**STEPS[0], "memory": MEMORY}
    assert lines.take(step_line("started", {"platform": "any", "kind": "shared-1"}, T0))
    assert lines.take(step_line("ended", done, T0))
    for platform in ("linux/amd64", "linux/arm64"):
        step = {"platform": platform, "kind": "command-1", "tool": "cargo",
                "start_seconds": 5.0}  # fmt: skip
        assert lines.take(f"[{platform}] " + step_line("started", step, T0))
    clock["now"] = 130.0
    # One was killed first and could still say it.
    killed = {"platform": "linux/arm64", "kind": "command-1", "state": "failed",
              "exit_code": -15, "seconds": 29.0, "start_seconds": 5.0}  # fmt: skip
    assert lines.take(step_line("ended", killed, T0), stopping=True)
    assert lines.began == T0
    first, second, third = lines.stopped(64)
    assert first == done
    assert second["state"] == "cancelled" and second["platform"] == "linux/arm64"
    assert third == {"platform": "linux/amd64", "kind": "command-1", "tool": "cargo",
                     "start_seconds": 5.0, "state": "cancelled",
                     "seconds": 30.0}  # fmt: skip
    # What it was stopped in is never cut.
    assert [s["state"] for s in lines.stopped(1)] == ["cancelled"]


@pytest.mark.parametrize(
    "text",
    ["compiling", f"error: {STEP_MARKER}{{}}", STEP_MARKER + "{broken}",
     STEP_MARKER + '{"step":[]}', STEP_MARKER + "[]"],
)  # fmt: skip
def test_other_lines_stay_output(text: str) -> None:
    lines = StepLines()
    assert not lines.take(text)
    assert lines.stopped(64) == []


def test_a_second_component_counts_from_the_same_start() -> None:
    lines = StepLines()
    step = {"platform": "linux/amd64", "kind": "command-1", "state": "succeeded",
            "seconds": 1.0, "start_seconds": 2.0}  # fmt: skip
    lines.take(step_line("ended", step, T0))
    lines.take(step_line("ended", step, T0 + 50))
    assert [s["start_seconds"] for s in lines.ended] == [2.0, 52.0]


# ---------------------------------------------------------------- the trace


def test_a_build_says_what_its_machine_did(world: dict[str, Any]) -> None:
    wanted = _claimed(world)
    world["clock"]["now"] = T0 + 120
    cold = {"cold": "evicted", "evicted_for": "filesystem-low",
            "evicted_at": "2026-12-28T10:00:00Z"}  # fmt: skip
    steps = [
        {**STEPS[0], "memory": {"peak_bytes": GIB, "source": "sampled"}},
        {**STEPS[1], "memory": {**MEMORY, "shared": True}, "cache": cold},
        *STEPS[2:],
    ]
    receipt = {**_receipt(wanted), "host_load": LOAD, "cache": CACHE}
    world["channel"].add_request(
        *built_request(wanted["id"], "builder-1", _images(wanted), receipt, steps)
    )
    world["controller"].poll_once()
    (root,) = _builds(world)
    found = root.attributes
    assert found["piceli.build.memory.peak_bytes"] == 6 * GIB
    assert found["piceli.build.memory.anon_peak_bytes"] == 5 * GIB
    assert found["piceli.build.memory.limit_bytes"] == 8 * GIB
    assert found["piceli.build.memory.step"] == "command-1"
    assert found["piceli.build.memory.shared"] is True
    assert found["piceli.build.host.load.start.load1"] == 1.5
    assert found["piceli.build.host.load.end.memory_pressure_some"] == 12.5
    assert found["piceli.build.cache.evicted"] == 1
    assert list(found["piceli.build.cache.evicted_units"]) == ["target/arm64-16384"]
    assert found["piceli.build.cache.evicted_for"] == "filesystem-low"
    assert found["piceli.build.cache.trimmed_units"] == 7
    assert found["piceli.build.cache.fs_low"] is True
    assert found["piceli.build.cache.over_budget"] is False
    assert "piceli.build.cache.max_bytes" not in found  # it has no size budget
    assert "private" not in json.dumps({k: str(v) for k, v in found.items()})
    by_step = {
        (s.name, s.attributes.get("piceli.build.platform")): s.attributes
        for s in _children(world, root)
    }
    compiled = by_step["command-1", "linux/amd64"]
    assert compiled["piceli.build.step.memory.peak_bytes"] == 6 * GIB
    assert compiled["piceli.build.step.memory.source"] == "kernel"
    assert compiled["piceli.build.step.memory.shared"] is True
    assert compiled["piceli.build.step.cache.cold.cause"] == "evicted"
    assert compiled["piceli.build.step.cache.cold.evicted_for"] == "filesystem-low"
    shared = by_step["shared-1", "any"]
    assert shared["piceli.build.step.memory.source"] == "sampled"
    assert "piceli.build.step.memory.shared" not in shared
    assert "piceli.build.step.cache.cold.cause" not in shared


LEDGER = {
    "id": "b1", "kind": "build", "class": "image", "key": "build/k",
    "expected": {"cores": 8.0, "source": "learned", "runs": 3},
    "capacity": {"cores": 16.0, "memory_bytes": 64 * GIB},
    "committed": {"jobs": 2, "cores": 12.0, "by": ["r1 run round ann"], "x": "private"},
    "peak": {"cores": 20.0}, "over_seconds": 60.0,
    "wait": {"seconds": 240.0, "open": False, "for": ["r1 run round ann"]},
}  # fmt: skip


def test_a_build_says_what_its_machines_ledger_says(world: dict[str, Any]) -> None:
    """0.145.0: under the same names as a run, a hold and a command."""
    wanted = _claimed(world)
    world["clock"]["now"] = T0 + 120
    receipt = {
        **_receipt(wanted), "ledger": LEDGER,
        "cpu": {"average_cores": 4.5, "peak_cores": 9.0, "x": 1},
        "memory": {"anon_peak_bytes": 5 * GIB, "peak_bytes": "many"},
    }  # fmt: skip
    world["channel"].add_request(
        *built_request(wanted["id"], "builder-1", _images(wanted), receipt, STEPS)
    )
    world["controller"].poll_once()
    (root,) = _builds(world)
    found = root.attributes
    assert found["piceli.build.cpu.peak_cores"] == 9.0
    assert found["piceli.ledger.class"] == "image"
    assert found["piceli.ledger.measured.cores"] == 9.0
    assert found["piceli.ledger.measured.memory_bytes"] == 5 * GIB
    assert found["piceli.ledger.wait.seconds"] == 240.0
    assert list(found["piceli.ledger.wait.for"]) == ["r1 run round ann"]
    assert found["piceli.ledger.over.seconds"] == 60.0
    assert "private" not in json.dumps({k: str(v) for k, v in found.items()})


def test_a_build_enters_and_leaves_the_ledger(
    world: dict[str, Any], tmp_path: Path
) -> None:
    from piceli.dev import ledger

    directory = tmp_path / "ledger"
    asked: list[str] = []

    def home(image: str) -> ledger.Home:
        asked.append(image)
        argv = (sys.executable, "-I", "-c", ledger.agent_source(), str(directory))
        return ledger.Home("builder-1", argv)

    world["controller"].poll_once()
    host = _worker(world, tmp_path, {}, 1)
    host.ledger = home
    inside: list[str] = []

    def run(argv: Any, sources: Any, out: Path, line: Any) -> int:
        deadline = time.monotonic() + 30
        while not inside and time.monotonic() < deadline:
            live = directory / "live"
            inside.extend(
                p.read_text() for p in live.glob("*.json") if p.stat().st_size
            )
            time.sleep(0.02)
        return 1  # it fails: its facts go with the answer all the same

    host.container = run
    host.once()
    assert asked == [host.image] and json.loads(inside[0])["class"] == "image"
    assert host.facts["ledger"]["kind"] == "build"
    assert not list((directory / "live").iterdir())
    (kept,) = map(json.loads, (directory / "jobs.jsonl").read_text().splitlines())
    assert kept["state"] == "failed"


def test_a_failed_build_says_it_too(world: dict[str, Any]) -> None:
    wanted = _claimed(world)
    step = {**STEPS[1], "state": "failed", "exit_code": 137, "memory": MEMORY}
    world["channel"].add_request(
        *build_failed_request(
            wanted["id"], "builder-1", "the build exited 1", "error", steps=[step],
            facts={"host_load": LOAD, "cache": CACHE},
        )
    )  # fmt: skip
    world["controller"].poll_once()
    (root,) = _builds(world)
    assert root.attributes["error.type"] == "killed"
    assert root.attributes["piceli.build.memory.peak_bytes"] == 6 * GIB
    assert root.attributes["piceli.build.host.load.end.load1"] == 9.0
    assert root.attributes["piceli.build.cache.evicted"] == 1


def test_an_older_builder_says_none_of_it() -> None:
    root, children = _described(
        requested_at=_iso(T0), started_at=_iso(T0 + 10), steps=STEPS,
        finished_at=_iso(T0 + 150),
    )  # fmt: skip
    names = {k for s in (root, *children) for k, v in s.attributes.items()
             if v is not None}  # fmt: skip
    assert not [
        name
        for name in names
        if name.startswith(
            ("piceli.build.memory", "piceli.build.host.load", "piceli.build.cache",
             "piceli.build.step.memory", "piceli.build.step.cache",
             "piceli.build.queue.ahead", "piceli.build.stopped_step")
        )
    ]  # fmt: skip


def test_what_a_host_makes_up_is_dropped() -> None:
    bad: list[Any] = [
        None, [], "x", {"peak_bytes": "1"}, {"peak_bytes": True},
        {"peak_bytes": -1}, {"peak_bytes": 2**70}, {"source": "kernel"},
    ]  # fmt: skip
    steps = [{**STEPS[0], "memory": value, "cache": value} for value in bad]
    assert remote_builds.host_steps(steps) == [STEPS[0]] * len(bad)
    (kept,) = remote_builds.host_steps(
        [{**STEPS[0], "memory": {**MEMORY, "source": "me", "shared": "yes", "x": 1},
          "cache": {"cold": "new", "evicted_for": "fun", "evicted_at": "x" * 900}}]
    )  # fmt: skip
    assert kept["memory"] == {k: v for k, v in MEMORY.items() if k != "source"}
    assert kept["cache"] == {"cold": "new"}
    broken: list[Any] = [None, [], {"host_load": 1, "cache": []}]
    for value in [*broken, {"host_load": {"start": 2}}]:
        assert remote_builds.build_facts(value) == {}
    facts = remote_builds.build_facts(
        {
            "host_load": {"start": {"load1": math.nan, "cpus": True, "x": 1},
                          "end": {"load1": 2, "memory_pressure_level": "warning",
                                  "memory_pressure_some": 400}},
            "cache": {"evicted": ["u" * 500] * 40 + [1], "evicted_for": ["x"],
                      "fs_low": "yes", "trimmed_units": -1, "freed_bytes": 1.5},
        }
    )  # fmt: skip
    assert facts["host_load"] == {"end": {"load1": 2, "memory_pressure_level":
                                          "warning"}}  # fmt: skip
    assert facts["cache"]["evicted_count"] == 41 and len(facts["cache"]) == 2
    assert len(facts["cache"]["evicted"]) == 16
    assert max(len(name) for name in facts["cache"]["evicted"]) == 128
    assert remote_builds.build_facts(facts) == facts  # host, then controller


# ------------------------------------------------------------- stopped builds


def test_a_stopped_build_sends_the_steps_it_had_done(
    world: dict[str, Any], tmp_path: Path
) -> None:
    controller, channel = world["controller"], world["channel"]
    (wanted,) = controller.poll_once()["controller"]["builds_wanted"]

    def cancel() -> None:
        channel.add_request(*request("build-cancel", name="main", by="dev"))
        controller.poll_once()

    worker, container = _sleeping(world, tmp_path, cancel)
    sleep = container.__call__
    said: list[Any] = []
    worker.say = said.append

    def run(argv: Any, sources: Any, out: Path, line: Any) -> int:
        line(step_line("ended", {**STEPS[0], "memory": MEMORY}, T0))
        line(step_line("started", {**STEPS[1], "state": None}, T0))
        return sleep(argv, sources, out, line)

    run.stop = container.stop  # type: ignore[attr-defined]
    worker.container = run
    assert worker.once() == wanted["id"]
    assert not [text for text in said if STEP_MARKER in text]
    (body,) = [b for b in channel.requests().values() if b["kind"] == "build-stopped"]
    assert [(s["kind"], s["state"]) for s in body["steps"]] == [
        ("shared-1", "succeeded"),
        ("command-1", "cancelled"),
    ]
    assert body["steps_started_at"] == _iso_ms(T0)
    controller.poll_once()
    (root,) = _builds(world)
    assert root.attributes["cicd.pipeline.result"] == "cancellation"
    assert root.attributes["piceli.build.steps"] == 2
    assert root.attributes["piceli.build.stopped_step"] == "command-1"
    assert root.attributes["piceli.build.memory.step"] == "shared-1"
    assert root.status.status_code.name == "UNSET"
    results = {
        s.name: s.attributes["cicd.pipeline.task.run.result"]
        for s in _children(world, root)
    }
    assert results["shared-1"] == "success"
    assert results["command-1"] == "cancellation"


def _iso_ms(seconds: float) -> str:
    from piceli.infra.pipelines import _iso_ms as iso

    return iso(seconds)


def test_an_older_host_that_stops_a_build_sends_no_steps(
    world: dict[str, Any],
) -> None:
    wanted = _claimed(world)
    world["channel"].add_request(*request("build-cancel", name="main", by="dev"))
    world["controller"].poll_once()
    key, body = build_stopped_request(
        wanted["id"], "builder-1", started_at=_iso(T0 + 21), stopped_at=_iso(T0 + 60)
    )
    assert not {"steps", "steps_started_at", "host_load", "cache"} & set(body)
    world["clock"]["now"] = T0 + 70
    world["channel"].add_request(key, body)
    world["controller"].poll_once()
    (root,) = _builds(world)
    assert root.attributes["piceli.build.steps"] == 0
    assert "piceli.build.stopped_step" not in root.attributes
    assert _seconds(root) == (0, 60)


def test_the_container_is_asked_for_step_lines(tmp_path: Path) -> None:
    from piceli.infra.builder_serve import docker_container

    asked: list[Any] = []

    class Cli:
        def argv(self, *args: str) -> list[str]:
            asked.extend(args)
            return ["true"]

    docker_container(Cli(), "image")([], {}, tmp_path, lambda _line: None)
    assert f"{STEP_LINES_ENV}=1" in asked


# ------------------------------------------------------------------ the queue


def test_a_build_says_what_was_ahead_of_it(world: dict[str, Any]) -> None:
    """The first build is replaced by a newer commit's while its host holds
    it: the second one finds it, and starts when the host let it go."""
    controller, channel, clock = world["controller"], world["channel"], world["clock"]
    first = _claimed(world)
    assert not controller.state[remote_builds.STATE_KEY][first["id"]]["queue"]["count"]
    world["shop"].commit({"web/index.html": "<h1>v2</h1>\n"})
    status = _next_try(world)
    (second,) = status["controller"]["builds_wanted"]
    assert second["id"] != first["id"]
    assert not {"queue", "waited_for"} & set(second)  # not in the status
    clock["now"] += 30
    stopped = clock["now"]
    channel.add_request(
        *build_stopped_request(
            first["id"], "builder-1", started_at=_iso(T0 + 21), stopped_at=_iso(stopped)
        )
    )
    controller.poll_once()
    clock["now"] += 5
    from piceli.gitops.state import build_claim_request

    channel.add_request(*build_claim_request(second["id"], "builder-1"))
    controller.poll_once()
    channel.add_request(
        *build_failed_request(second["id"], "builder-1", "the build exited 1", "x")
    )
    controller.poll_once()
    (root,) = [r for r in _builds(world)
               if r.attributes["piceli.build.id"] == second["id"]]  # fmt: skip
    found = root.attributes
    assert found["piceli.build.queue.class"] == "deploy"
    assert found["piceli.build.queue.ahead.count"] == 1
    assert found["piceli.build.queue.ahead.running"] == 1
    (ahead,) = found["piceli.build.queue.ahead.builds"]
    assert ahead == f"{first['id']} {first['kind']} stopping builder-1"
    assert found["piceli.build.queue.waited_for.build"] == first["id"]
    assert found["piceli.build.queue.waited_for.ended_at"].startswith(
        _iso(stopped).removesuffix("Z")
    )


def test_what_a_host_did_last_before_it_took_a_build() -> None:
    state: dict[str, Any] = {}
    entry = {"id": "b2", "requested_epoch": 100.0}

    def told(kind: str, body: dict[str, Any], now: float) -> None:
        remote_builds.seen(state, kind, body, now, True)

    assert remote_builds.waited_for(state, entry, "laptop", 200.0) is None
    told("built", {"id": "b0", "host": "laptop"}, 90.0)  # before it was asked for
    assert remote_builds.waited_for(state, entry, "laptop", 200.0) is None
    told("built", {"id": "b1", "host": "laptop"}, 150.0)
    found = remote_builds.waited_for(state, entry, "laptop", 200.0)
    assert found is not None and (found["id"], found["outcome"]) == ("b1", "built")
    hold = {"by": "ana", "reason": "a benchmark", "at": "2026-01-01T00:00:00Z",
            "until": "2099-01-01T00:00:00Z"}  # fmt: skip
    told("build-host-lease", build_host_lease_request("laptop", hold=hold)[1], 160.0)
    held = remote_builds.waited_for(state, entry, "laptop", 200.0)
    assert held is not None and held["hold"] == "ana"
    told("build-host-lease", build_host_lease_request("laptop")[1], 180.0)
    held = remote_builds.waited_for(state, entry, "laptop", 200.0)
    assert held == {"hold": "ana", "reason": "a benchmark",
                    "at": "1970-01-01T00:03:00Z"}  # fmt: skip
    assert "last_hold" not in remote_builds.public_hosts(state)["laptop"]
    late = {"id": "b3", "requested_epoch": 190.0}
    assert remote_builds.waited_for(state, late, "laptop", 200.0) is None


def test_a_later_build_does_not_delay_a_deploy() -> None:
    state = {
        remote_builds.STATE_KEY: {
            "a": {"id": "a", "kind": "spec", "owner": "main:later",
                  "requested_epoch": 1.0},
            "b": {"id": "b", "kind": "spec", "owner": "main", "requested_epoch": 2.0},
            "c": {"id": "c", "kind": "spec", "owner": "x", "requested_epoch": 3.0,
                  "failed": {"host": "laptop"}},
        }
    }  # fmt: skip
    deploy = remote_builds.queue_ahead(state, "stage", 10.0)
    assert (deploy["count"], deploy["class"]) == (1, "deploy")
    later = remote_builds.queue_ahead(state, "stage:later", 10.0)
    assert (later["count"], later["class"]) == (2, "later")
    root, _ = describe(
        {"id": "z", "state": "built", "queue": later,
         "waited_for": {"hold": "ana", "reason": "a benchmark", "at": _iso(T0)}},
        pipeline="shop/build", at=lambda _value: None, now=1,
    )  # fmt: skip
    found = root.attributes
    assert found["piceli.build.queue.ahead.builds"] == ["b spec waiting",
                                                        "a spec waiting"]  # fmt: skip
    assert found["piceli.build.queue.waited_for.requester"] == "ana"
    assert found["piceli.build.queue.waited_for.kind"] == "hold"


# ------------------------------------------------------------ in the cluster


@pytest.mark.parametrize("fail", [False, True])
def test_a_build_job_says_it_too(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fail: bool
) -> None:
    from piceli.artifacts.cluster_build import RECEIPT_MARKER, encode_receipt
    from piceli.infra.builders import _receipt_facts
    from tests.unit.infra.test_async_builds import _jobs_world, _poll
    from tests.unit.infra.test_image_build_spans import Jobs

    line = encode_receipt({"state": "failed", "host_load": LOAD, "cache": CACHE})
    world = _jobs_world(tmp_path, monkeypatch)
    controller, signals = world["controller"], Signals()
    controller.telemetry = signals.telemetry(tmp_path / "state", world["clock"])
    controller.telemetry.attach(controller)
    jobs: Any = Jobs()
    world["ports"].builder = controller.ports.builder = jobs
    jobs.asynchronous, jobs.fail = True, fail
    jobs.facts = _receipt_facts(line[len(RECEIPT_MARKER) :])
    controller.poll_once()
    _poll(world, 21)
    _poll(world, 30)
    jobs.done = {name for name, _ in jobs.started}
    _poll(world, 30)
    roots = [s for s in signals.roots() if s.name.startswith("BUILD ")]
    assert roots
    for root in roots:
        assert root.attributes["piceli.build.host.load.end.load1"] == 9.0
        assert root.attributes["piceli.build.cache.evicted_for"] == "filesystem-low"
        assert "piceli.build.queue.ahead.count" not in root.attributes
    assert _receipt_facts("not a receipt") == _receipt_facts(None) == {}


def test_a_failed_build_prints_its_facts(capsys: pytest.CaptureFixture[str]) -> None:
    from piceli.infra.builder_serve import _failed_facts
    from piceli.k8s.cli.build import _failed_receipt

    error = RuntimeError("cargo")
    error.steps = [STEPS[1]]  # type: ignore[attr-defined]
    error.machine = {"host_load": LOAD, "cpu": {"peak_cores": 3}}  # type: ignore[attr-defined]
    with _failed_receipt(error, CACHE):
        pass
    facts = _failed_facts(capsys.readouterr().out.splitlines()[-1:])
    assert facts["cache"]["evicted_count"] == 1
    assert facts["host_load"]["end"]["load1"] == 9.0
    assert facts["cpu"] == {"peak_cores": 3}
    assert _failed_facts([]) == {}
