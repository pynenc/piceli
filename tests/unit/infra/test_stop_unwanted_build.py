"""0.142.0: a build host stops an image build that nobody wants any more
while its command runs, not when the command ends, then takes the next one.

The controller, the requests and the watcher thread are real; the build
container is a fake whose command sleeps until it is stopped.
"""

from __future__ import annotations

import threading
import time
from pathlib import Path
from typing import Any

import pytest

from piceli.gitops.state import build_claim_request, request
from piceli.infra import builds, remote_builds
from piceli.infra.builder_serve import STOP_ATTEMPTS, docker_container
from tests.unit.infra.test_host_build_steps import _worker
from tests.unit.infra.test_remote_builds import _next_try, _world


@pytest.fixture
def world(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    return _world(tmp_path, monkeypatch)


class Sleeping:
    """A build container whose command runs until ``stop`` (or 30 s)."""

    def __init__(self, during: Any) -> None:
        self.during = during
        self.ended = threading.Event()
        self.stops: list[int] = []
        self.runs = 0

    def __call__(self, argv: Any, sources: Any, out: Path, line: Any) -> int:
        self.runs += 1
        line("[build] compiling")
        self.during()
        return 143 if self.ended.wait(30) else 0

    def stop(self, attempt: int) -> None:
        self.stops.append(attempt)
        self.ended.set()


def _sleeping(world: dict[str, Any], tmp_path: Path, during: Any) -> tuple[Any, Any]:
    worker = _worker(world, tmp_path, {}, 0)
    worker.container = Sleeping(during)
    worker.cancel_poll = 0.02
    return worker, worker.container


def test_a_replaced_build_stops_while_its_command_runs(
    world: dict[str, Any], tmp_path: Path
) -> None:
    controller = world["controller"]
    (first,) = controller.poll_once()["controller"]["builds_wanted"]

    def a_newer_commit() -> None:
        world["shop"].commit({"web/index.html": "<h1>v2</h1>\n"})
        status = _next_try(world)
        (dropped,) = status["controller"]["builds_dropped"]
        assert dropped["id"] == first["id"] and dropped["why"] == "replaced"
        assert dropped["host"] == "laptop"

    worker, container = _sleeping(world, tmp_path, a_newer_commit)
    began = time.monotonic()
    assert worker.once() == first["id"]
    assert time.monotonic() - began < 20 and container.stops[0] == 0
    kinds = [b["kind"] for b in world["channel"].requests().values()]
    assert "build-stopped" in kinds
    assert "build-failed" not in kinds and "built" not in kinds

    logged: list[str] = []
    controller.log = logged.append
    status = controller.poll_once()
    assert status["controller"]["builds_dropped"] == []
    assert any("stopped build" in item and "replaced at" in item for item in logged)
    # The host takes the build that replaced it.
    (current,) = status["controller"]["builds_wanted"]
    assert current["id"] != first["id"]
    worker.container = Sleeping(lambda: None)
    worker.container.ended.set()
    assert worker.once() == current["id"]
    assert worker.container.runs == 1


def test_a_cancelled_build_stops_too(world: dict[str, Any], tmp_path: Path) -> None:
    controller, channel = world["controller"], world["channel"]
    controller.poll_once()

    def cancel() -> None:
        channel.add_request(*request("build-cancel", name="main", by="dev"))
        controller.poll_once()

    worker, container = _sleeping(world, tmp_path, cancel)
    assert worker.once() is not None and container.stops
    assert controller.state[remote_builds.DROPPED_KEY]
    controller.poll_once()
    assert not controller.state[remote_builds.DROPPED_KEY]


def test_a_build_still_wanted_is_never_stopped(
    world: dict[str, Any], tmp_path: Path
) -> None:
    world["controller"].poll_once()
    worker, container = _sleeping(world, tmp_path, lambda: time.sleep(0.3))
    threading.Timer(0.6, container.ended.set).start()
    assert worker.once() is not None
    assert container.stops == []


class Channel:
    def __init__(self, status: Any) -> None:
        self.status = status

    def read_status(self) -> Any:
        if isinstance(self.status, Exception):
            raise self.status
        return self.status

    def add_request(self, key: str, body: Any) -> None:
        pass


def _watch(status: Any, seconds: float) -> tuple[list[int], bool]:
    progress = builds.Progress(Channel(status), "b1", "laptop", clock=time.time)
    stops: list[int] = []
    with progress.watch(stops.append, 0.01):
        time.sleep(seconds)
    return stops, progress.dropped


def _status(why: str | None, wanted: bool = False) -> dict[str, Any]:
    dropped = [{"id": "b1", "host": "laptop", "why": why}] if why else []
    return {
        "controller": {
            "builds_wanted": [{"id": "b1"}] if wanted else [],
            "builds_dropped": dropped,
        }
    }


@pytest.mark.parametrize("why", [None, "settled", "unasked"])
def test_a_build_missing_for_a_moment_goes_on(
    monkeypatch: pytest.MonkeyPatch, why: str | None
) -> None:
    """A step that failed for another reason (a source that could not be
    fetched) asks for the same build again soon."""
    assert _watch(_status(why), 0.2) == ([], False)
    monkeypatch.setattr(builds, "MISSING_SECONDS", 0.05)
    stops, dropped = _watch(_status(why), 0.4)
    assert stops and dropped


def test_a_status_that_cannot_be_read_stops_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(builds, "MISSING_SECONDS", 0.0)
    assert _watch(OSError("no answer"), 0.1) == ([], False)
    assert _watch({}, 0.1) == ([], False)


def test_a_build_asked_for_again_is_no_longer_dropped(world: dict[str, Any]) -> None:
    controller, channel = world["controller"], world["channel"]
    (wanted,) = controller.poll_once()["controller"]["builds_wanted"]
    channel.add_request(*build_claim_request(wanted["id"], "laptop"))
    controller.poll_once()
    now = world["clock"]["now"]
    remote_builds.drop(controller.state, wanted["id"], now, "settled")
    assert [i["why"] for i in remote_builds.public_dropped(controller.state)] == [
        "settled"
    ]
    status = _next_try(world)["controller"]
    assert [i["id"] for i in status["builds_wanted"]] == [wanted["id"]]
    assert status["builds_dropped"] == []


def test_only_claimed_builds_are_remembered_and_few() -> None:
    state: dict[str, Any] = {remote_builds.STATE_KEY: {}}
    for n in range(40):
        state[remote_builds.STATE_KEY][f"b{n}"] = {
            "id": f"b{n}",
            **({"claimed": {"host": "laptop"}} if n % 2 else {}),
        }
    for n in range(40):
        remote_builds.drop(state, f"b{n}", 1000.0 + n, "replaced")
    kept = remote_builds.public_dropped(state)
    assert len(kept) == remote_builds.MAX_DROPPED
    assert kept[-1]["id"] == "b39"
    assert remote_builds.stopped(state, {"id": "b39", "host": "other"}) is None
    assert remote_builds.stopped(state, {"id": "b39", "host": "laptop"}) is not None
    remote_builds.drop(state, "none", 0.0, "replaced")


def test_the_container_is_asked_to_end_then_killed(tmp_path: Path) -> None:
    calls: list[list[str]] = []

    class Cli:
        def argv(self, *args: str) -> list[str]:
            calls.append(list(args))
            return ["sh", "-c", "echo started; sleep 0.3"]

        def run(self, *args: str, timeout: float = 0) -> None:
            calls.append(list(args))

    container: Any = docker_container(Cli(), "builder:1")
    container.stop(0)  # nothing runs: nothing to stop
    assert calls == []

    def line(_text: str) -> None:
        container.stop(0)
        container.stop(STOP_ATTEMPTS)

    container(["build"], {}, tmp_path, line)
    run, asked, killed = calls
    name = run[run.index("--name") + 1]
    assert asked == ["exec", name, "sh", "-c", "kill -TERM -1"]
    assert killed == ["kill", name]
    container.stop(0)
    assert len(calls) == 3
