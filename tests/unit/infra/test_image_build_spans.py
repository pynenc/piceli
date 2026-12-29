"""0.142.0: an image build is one trace, with its host, its queue and its steps.

Git, the controller, the requests of a build host and the SDK are real;
spans go to memory and deployments are fakes.
"""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

pytest.importorskip("opentelemetry.sdk")

from piceli.gitops.build_spans import build_result, describe, step_result
from piceli.gitops.otel import _iso_ns
from piceli.gitops.state import (
    build_claim_request,
    build_failed_request,
    build_stopped_request,
    built_request,
    request,
)
from piceli.infra import provenance
from piceli.infra.builders import BuiltImage, build_failed
from tests.unit.infra.test_async_builds import JobFake, _jobs_world, _poll
from tests.unit.infra.test_controller_otel import Signals
from tests.unit.infra.test_remote_builds import _images, _world

T0 = 1_000_000.0
STEPS = [
    {"platform": "any", "kind": "shared-1", "tool": "sh", "state": "succeeded",
     "exit_code": 0, "seconds": 5.0, "start_seconds": 0.0},
    {"platform": "linux/amd64", "kind": "command-1", "tool": "cargo",
     "state": "succeeded", "exit_code": 0, "seconds": 60.0, "start_seconds": 5.0},
    {"platform": "linux/arm64", "kind": "command-1", "tool": "cargo",
     "state": "succeeded", "exit_code": 0, "seconds": 70.0, "start_seconds": 5.0,
     "reuse": {"name": "api", "key": "a" * 64, "outcome": "reused"}},
    {"platform": "linux/amd64", "kind": "image-api", "state": "succeeded",
     "seconds": 2.0, "start_seconds": 75.0},
]  # fmt: skip


def _iso(seconds: float) -> str:
    return datetime.fromtimestamp(seconds, UTC).isoformat().replace("+00:00", "Z")


@pytest.fixture
def world(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    found = _world(tmp_path, monkeypatch)
    signals = Signals()
    controller = found["controller"]
    controller.telemetry = signals.telemetry(tmp_path / "state", found["clock"])
    controller.telemetry.attach(controller)
    return {**found, "signals": signals}


def _claimed(world: dict[str, Any]) -> dict[str, Any]:
    """Asked at T0, claimed 20 seconds later."""
    controller = world["controller"]
    (wanted,) = controller.poll_once()["controller"]["builds_wanted"]
    world["clock"]["now"] = T0 + 20
    world["channel"].add_request(*build_claim_request(wanted["id"], "builder-1"))
    controller.poll_once()
    return dict(wanted)


def _receipt(wanted: dict[str, Any]) -> dict[str, Any]:
    return {
        "host": "builder-1",
        "started_at": _iso(T0 + 21),
        "steps_started_at": _iso(T0 + 25),
        "finished_at": _iso(T0 + 110),
        "commits": {"shop": "c" * 40},
    }


def _builds(world: dict[str, Any]) -> list[Any]:
    return [s for s in world["signals"].roots() if s.name.startswith("BUILD ")]


def _children(world: dict[str, Any], root: Any) -> list[Any]:
    return [
        s
        for s in world["signals"].spans.get_finished_spans()
        if s.context.trace_id == root.context.trace_id and s.parent is not None
    ]


def _seconds(span: Any) -> tuple[float, float]:
    return span.start_time / 1e9 - T0, span.end_time / 1e9 - T0


def test_a_host_build_is_one_trace_with_its_steps(world: dict[str, Any]) -> None:
    wanted = _claimed(world)
    world["clock"]["now"] = T0 + 120
    world["channel"].add_request(
        *built_request(
            wanted["id"], "builder-1", _images(wanted), _receipt(wanted), STEPS
        )
    )
    status = world["controller"].poll_once()
    assert status["envs"]["main"]["state"] == "deployed"
    (root,) = _builds(world)
    assert _seconds(root) == (0, 110)
    assert root.status.status_code.name == "OK"
    names = sorted(item["component"] for item in wanted["components"])
    assert len(names) > 1
    found = root.attributes
    assert found["cicd.pipeline.run.id"] == found["piceli.build.id"] == wanted["id"]
    assert found["cicd.worker.name"] == found["piceli.build.host"] == "builder-1"
    assert found["cicd.pipeline.result"] == "success"
    assert found["piceli.build.queue.wait"] == 20
    assert list(found["piceli.build.images"]) == names
    assert list(found["piceli.build.platforms"]) == ["linux/amd64", "linux/arm64"]
    assert list(found["piceli.build.environments"]) == ["main"]
    assert found["piceli.build.steps"] == 4
    assert found["piceli.build.steps.reused"] == 1

    children = _children(world, root)
    assert all(s.parent.span_id == root.context.span_id for s in children)
    at = {
        (s.name, s.attributes.get("piceli.build.platform")): _seconds(s)
        for s in children
    }
    assert at == {
        ("queue", None): (0, 20),
        ("fetch", None): (21, 25),
        ("shared-1", "any"): (25, 30),
        ("command-1", "linux/amd64"): (30, 90),
        ("command-1", "linux/arm64"): (30, 100),
        ("image-api", "linux/amd64"): (100, 102),
        ("deliver", None): (102, 110),
    }
    commands = [
        s for s in children if s.attributes.get("piceli.build.step.kind") == "command"
    ]
    # What a query of compile time per platform per build reads: each once.
    assert sorted(
        (
            s.attributes["piceli.build.platform"],
            s.attributes["piceli.build.step.seconds"],
        )
        for s in commands
    ) == [("linux/amd64", 60.0), ("linux/arm64", 70.0)]
    assert all(s.attributes["piceli.build.id"] == wanted["id"] for s in commands)
    assert all(s.attributes["piceli.build.host"] == "builder-1" for s in commands)
    reused = [s.attributes.get("piceli.build.step.reuse") for s in commands]
    assert sorted(reused, key=str) == [None, "reused"]


def test_every_image_of_the_build_links_to_it(world: dict[str, Any]) -> None:
    wanted = _claimed(world)
    world["clock"]["now"] = T0 + 120
    world["channel"].add_request(
        *built_request(
            wanted["id"], "builder-1", _images(wanted), _receipt(wanted), STEPS
        )
    )
    world["controller"].poll_once()
    (root,) = _builds(world)
    images = [
        s
        for s in world["signals"].spans.get_finished_spans()
        if s.name.startswith("build ") and s.attributes.get("piceli.image")
    ]
    built = {item["component"] for item in wanted["components"]}
    linked = [s for s in images if s.attributes["piceli.image"] in built]
    assert len(linked) == len(built)
    # The other one is a mirrored image: no build made it.
    assert all(not s.links for s in images if s not in linked)
    for image in linked:
        (link,) = image.links
        assert link.context.trace_id == root.context.trace_id
        assert link.context.span_id == root.context.span_id
        assert image.attributes["piceli.build.id"] == wanted["id"]
        assert image.attributes["piceli.build.host"] == "builder-1"


@pytest.mark.parametrize(
    ("steps", "more", "result", "error"),
    [
        ([{**STEPS[1], "state": "failed", "exit_code": 101}], {}, "failure",
         "command-failed"),
        ([{**STEPS[1], "state": "failed", "exit_code": 137}], {}, "error", "killed"),
        ([{**STEPS[1], "state": "timed-out", "exit_code": None}], {}, "timeout",
         "timeout"),
        ([], {"early": True, "cause": "engine"}, "error", "build-engine"),
        (STEPS, {"stage": "push"}, "error", "build-failed"),
    ],
)  # fmt: skip
def test_a_failed_build_says_whose_fault_it_was(
    world: dict[str, Any], steps: list[Any], more: Any, result: str, error: str
) -> None:
    wanted = _claimed(world)
    world["clock"]["now"] = T0 + 120
    world["channel"].add_request(
        *build_failed_request(
            wanted["id"], "builder-1", "the build exited 1", "error", steps=steps,
            started_at=_iso(T0 + 21), finished_at=_iso(T0 + 115),
            steps_started_at=_iso(T0 + 25), **more,
        )
    )  # fmt: skip
    world["controller"].poll_once()
    (root,) = _builds(world)
    assert root.attributes["cicd.pipeline.result"] == result
    assert root.attributes["error.type"] == error
    assert root.status.status_code.name == "ERROR"
    assert _seconds(root) == (0, 115)
    ran = [s for s in _children(world, root) if s.name.startswith("command-1")]
    if len(steps) == 1:
        (step,) = ran
        assert step.attributes["cicd.pipeline.task.run.result"] == result
        assert root.attributes["piceli.build.failed_step"] == "command-1"


def test_a_cancelled_build_is_no_error_and_says_how_long_it_went_on(
    world: dict[str, Any],
) -> None:
    wanted = _claimed(world)
    world["clock"]["now"] = T0 + 50
    world["channel"].add_request(*request("build-cancel", name="main", by="dev"))
    world["controller"].poll_once()
    assert not _builds(world)  # the host still builds it
    world["clock"]["now"] = T0 + 70
    world["channel"].add_request(
        *build_stopped_request(
            wanted["id"], "builder-1", stage="build",
            started_at=_iso(T0 + 21), stopped_at=_iso(T0 + 62),
        )
    )  # fmt: skip
    world["controller"].poll_once()
    (root,) = _builds(world)
    assert root.attributes["cicd.pipeline.result"] == "cancellation"
    assert root.status.status_code.name == "UNSET"
    assert "error.type" not in root.attributes
    assert _seconds(root) == (0, 62)
    assert root.attributes["piceli.build.dropped"] == "cancelled"
    assert root.attributes["piceli.build.stop.seconds"] == 12
    assert root.attributes["piceli.build.stage"] == "build"


class Jobs(JobFake):
    """In-cluster build Jobs that say where they ran, as the real builder."""

    fail = False
    steps_started_at = _iso(T0 + 40)

    def collect(self, kind: str, work: Any, record: Any, elapsed: float) -> Any:
        if self.fail and str(record["job"]) in self.done:
            error = build_failed("the build Job failed", RuntimeError("cargo"))
            error.steps = [{**STEPS[1], "state": "failed", "exit_code": 101}]  # type: ignore[attr-defined]
            raise error
        built = super().collect(kind, work, record, elapsed)
        if built is None:
            return None
        ran = provenance.record(
            builder="cluster-job", host="node-1", builder_image=None,
            commits={"shop": "c" * 40}, started_at=record["began"],
            finished_at=None, platforms=["linux/amd64"],
        )  # fmt: skip
        return {
            name: BuiltImage(image.pull_ref, image.manifest_digest, {"provenance": ran})
            for name, image in built.items()
        }


@pytest.mark.parametrize("fail", [False, True])
def test_an_in_cluster_build_job_is_one_trace_too(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fail: bool
) -> None:
    world = _jobs_world(tmp_path, monkeypatch)
    controller, signals = world["controller"], Signals()
    controller.telemetry = signals.telemetry(tmp_path / "state", world["clock"])
    controller.telemetry.attach(controller)
    jobs = world["ports"].builder = controller.ports.builder = Jobs()
    jobs.asynchronous, jobs.fail = True, fail
    controller.poll_once()
    _poll(world, 21)  # host_wait over: a build Job starts
    assert jobs.started
    _poll(world, 30)
    assert not [s for s in signals.roots() if s.name.startswith("BUILD ")]
    jobs.done = {name for name, _ in jobs.started}
    _poll(world, 30)
    roots = [s for s in signals.roots() if s.name.startswith("BUILD ")]
    assert roots
    for root in roots:
        found = root.attributes
        assert found["piceli.build.builder"] == "cluster-job"
        assert found["piceli.build.host"] == ("cluster" if fail else "node-1")
        assert found["cicd.pipeline.result"] == ("failure" if fail else "success")
        assert _seconds(root) == (21, 81)
        assert found["piceli.build.id"].startswith("job-")
    assert len({r.attributes["piceli.build.id"] for r in roots}) == len(roots)


def test_a_build_without_telemetry_is_recorded_as_before(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = _world(tmp_path, monkeypatch)
    wanted = _claimed(world)
    world["channel"].add_request(
        *built_request(
            wanted["id"], "builder-1", _images(wanted), _receipt(wanted), STEPS
        )
    )
    assert world["controller"].poll_once()["envs"]["main"]["state"] == "deployed"


def _described(**build: Any) -> tuple[Any, list[Any]]:
    return describe(
        {"id": "b1", "state": "built", "host": "builder-1", **build},
        pipeline="shop/build", at=_iso_ns, now=int((T0 + 200) * 1e9),
    )  # fmt: skip


def test_a_host_with_a_wrong_clock_stays_inside_the_build() -> None:
    root, children = _described(
        requested_at=_iso(T0), claimed_at=_iso(T0 + 20),
        started_at=_iso(T0 - 5000), steps_started_at=_iso(T0 - 4990),
        finished_at=_iso(T0 + 90000), steps=STEPS,
    )  # fmt: skip
    assert root.start == int(T0 * 1e9) and root.end == int((T0 + 200) * 1e9)
    assert all(root.start <= c.start <= c.end <= root.end for c in children)


def test_steps_without_a_start_follow_each_other_and_say_so() -> None:
    old = [{k: v for k, v in step.items() if k != "start_seconds"} for step in STEPS]
    _, children = _described(
        requested_at=_iso(T0), started_at=_iso(T0 + 10),
        finished_at=_iso(T0 + 150), steps=old,
    )  # fmt: skip
    steps = [c for c in children if c.path.startswith("step/")]
    assert [round(c.start / 1e9 - T0) for c in steps] == [10, 15, 15, 75]
    assert all(c.attributes["piceli.build.step.start_estimated"] for c in steps)
    assert "deliver" not in {c.name for c in children}


def test_the_result_of_a_step() -> None:
    assert step_result({"state": "succeeded"}) == "success"
    assert step_result({"state": "odd"}) == "error"
    assert build_result({"state": "failed", "steps": []}) == "error"


@pytest.mark.parametrize(
    ("outcome", "gave", "start", "seconds"),
    [("built", "maker-ended", 70.0, 5.0), ("reused", "taken", 10.0, 61.0)],
)
def test_a_wait_for_the_run_that_makes_the_output_is_a_span(
    outcome: str, gave: str, start: float, seconds: float
) -> None:
    """0.149.0: before the step that then built, or inside the one that took it."""
    reuse = {
        "name": "site", "key": "a" * 64, "outcome": outcome,
        "waited_for": "run-7", "waited_seconds": 60.0, "waited_outcome": gave,
    }  # fmt: skip
    step = {
        "platform": "any", "kind": "shared-1", "state": "succeeded", "exit_code": 0,
        "start_seconds": start, "seconds": seconds, "reuse": reuse,
    }  # fmt: skip
    _root, children = _described(
        requested_at=_iso(T0), started_at=_iso(T0 + 10),
        steps_started_at=_iso(T0 + 10), finished_at=_iso(T0 + 150), steps=[step],
    )  # fmt: skip
    spans = {item.name: item for item in children}
    wait, built = spans["wait"], spans["shared-1"]
    second = 1_000_000_000
    assert (wait.end - wait.start) / second == 60
    assert built.start == (wait.end if outcome == "built" else wait.start)
    assert wait.path != built.path
    assert wait.attributes["piceli.build.wait.step"] == "shared-1"
    for item in (wait, built):
        found = item.attributes
        assert found["piceli.build.step.waited.for"] == "run-7"
        assert found["piceli.build.step.waited.seconds"] == 60.0
        assert found["piceli.build.step.waited.outcome"] == gave
