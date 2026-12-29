"""0.146.0: which waiting build goes next, when a host leaves a build to its
cluster Job, and what a step's time limit does.

The real controller, the real ``builder serve`` and real Git repositories; the
in-cluster builder and the containers are fakes."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from piceli.gitops.state import (
    build_claim_request,
    build_failed_request,
    built_request,
    sync_request,
)
from piceli.infra import Controller, build_turns
from piceli.infra.builders import _job_failed, build_failed
from piceli.infra.cluster import ClusterError
from tests.unit.infra.test_async_builds import (
    _fallback_running,
    _jobs_world,
    _poll,
)
from tests.unit.infra.test_build_host_handover import _serve
from tests.unit.infra.test_remote_builds import _images, _next_try, _world

ORDER = ', build_order=("main", "*", "rc")'
LIMIT = [
    {"platform": "any", "kind": "shared-1", "tool": "npm", "state": "succeeded",
     "exit_code": 0, "seconds": 30.0},
    {"platform": "linux/amd64", "kind": "command-2", "tool": "bash",
     "state": "timed-out", "exit_code": None, "seconds": 3600.2},
]  # fmt: skip
SAID = "command-2 (bash) for linux/amd64 was stopped at its time limit (3600 s)"


# ------------------------------------------------------------------ the order


def test_an_environments_place() -> None:
    order = ("main", "rel-*", "*", "landing")
    found = {
        name: build_turns.rank(order, [name])
        for name in ("main", "rel-1", "dev", "landing")
    }
    assert found == {"main": -2, "rel-1": -1, "dev": 0, "landing": 1}
    # Without "*", the environments nobody names go last; a group counts too.
    assert build_turns.rank(("main", "rc"), ["rc"]) == -1
    assert build_turns.rank(("main",), ["other"]) == 0
    assert build_turns.rank(("prod",), ["prod-eu", "prod"]) == -1
    assert build_turns.rank((), ["main"]) == 0


@pytest.mark.parametrize(
    ("order", "builds", "why"),
    [
        ("main", ("hosts",), "lists environments"),
        (("main", ""), ("hosts",), "names environments"),
        (("main", "main"), ("hosts",), "names one twice"),
        (("main",), ("cluster",), "needs"),
    ],
)
def test_a_wrong_order_is_refused(order: Any, builds: Any, why: str) -> None:
    with pytest.raises(ClusterError, match=why):
        Controller(on="node-a", builds=builds, build_order=order)


def _two_wait(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, more: str = ORDER
) -> tuple[dict[str, Any], dict[str, dict[str, Any]]]:
    """``rc``'s build was asked for first, then ``main``'s; both wait."""
    world = _world(tmp_path, monkeypatch, host_wait="1m", more=more)
    controller = world["controller"]
    controller.poll_once()
    (first,) = controller.status()["controller"]["builds_wanted"]
    world["channel"].add_request(*build_claim_request(first["id"], "builder-1"))
    controller.poll_once()
    world["channel"].add_request(
        *built_request(first["id"], "builder-1", _images(first), {"host": "builder-1"})
    )
    assert controller.poll_once()["envs"]["main"]["state"] == "deployed"
    world["shop"].commit({"web/index.html": "<h1>rc</h1>\n"}, branch="next")
    world["shop"].tag("v0.2.0", branch="next")
    _poll(world)
    world["shop"].commit({"web/index.html": "<h1>v2</h1>\n"})
    _poll(world)
    return world, _by_owner(world)


def _by_owner(world: dict[str, Any]) -> dict[str, dict[str, Any]]:
    wanted = world["controller"].status()["controller"]["builds_wanted"]
    return {item["owner"]: item for item in wanted}


def test_a_host_takes_the_first_environments_build_first(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    world, wanted = _two_wait(tmp_path, monkeypatch)
    assert wanted["rc"]["requested_at"] < wanted["main"]["requested_at"]
    assert list(wanted) == ["main", "rc"]
    assert (wanted["main"]["rank"], wanted["rc"]["rank"]) == (-1, 1)
    host = _serve(world, tmp_path, "builder-1")
    assert host.pick()["owner"] == "main"

    # A host that has not seen main's build yet is refused rc's.
    channel = world["channel"]
    channel.add_request(*build_claim_request(wanted["rc"]["id"], "builder-1"))
    status = _poll(world, 1)
    (refused,) = status["rejected_requests"]
    assert "the build of main (web) goes first" in refused["message"]
    # Once main's build runs, another host takes rc's.
    channel.add_request(*build_claim_request(wanted["main"]["id"], "builder-1"))
    _poll(world, 1)
    channel.add_request(*build_claim_request(wanted["rc"]["id"], "builder-2"))
    _poll(world, 1)
    held = {name: item["claimed"]["host"] for name, item in _by_owner(world).items()}
    assert held == {"main": "builder-1", "rc": "builder-2"}


def test_the_fallback_waits_for_its_turn_too(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    world, wanted = _two_wait(tmp_path, monkeypatch)
    # rc waited its minute; main, asked for later, has not.
    world["clock"]["now"] += 50
    status = world["controller"].poll_once()
    assert world["ports"].builder.built == []
    assert (
        "the build of main (web) goes first and still waits"
        in (status["envs"]["rc"]["waiting_for"])
    )
    for _ in range(3):  # main's minute ends: it builds, then rc's
        status = _poll(world, 20)
    assert len(world["ports"].builder.built) == 2
    assert status["envs"]["main"]["state"] == "deployed"
    assert status["controller"]["builds_wanted"] == []


def test_without_an_order_the_oldest_goes_first(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    world, wanted = _two_wait(tmp_path, monkeypatch, more="")
    assert list(wanted) == ["rc", "main"] and "rank" not in wanted["main"]
    assert _serve(world, tmp_path, "builder-1").pick()["owner"] == "rc"
    world["channel"].add_request(*build_claim_request(wanted["rc"]["id"], "builder-1"))
    _poll(world, 1)
    assert _by_owner(world)["rc"]["claimed"]["host"] == "builder-1"


def test_the_order_survives_the_document(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The controller reads the composition from its document.
    composition = _world(tmp_path, monkeypatch, more=ORDER)["controller"].composition
    assert composition.cluster.controller.build_order == ("main", "*", "rc")


# --------------------------------------------------------------- the takeover


def _iso(epoch: float) -> str:
    from piceli.infra.remote_builds import _iso as text

    return text(epoch)


def _ran(host: list[float], cluster: list[float], *also: str) -> dict[str, Any]:
    """An environment's history with builds of ``web`` in both places."""
    runs = []
    for index, seconds in enumerate(host):
        at = 900_000.0 + index * 10_000
        times = {"started_at": _iso(at), "finished_at": _iso(at + seconds)}
        entry = {**times, "state": "done", "host": "builder-1", "via": "host"}
        runs.append({"builds": dict.fromkeys(("web", *also), entry)})
    for index, seconds in enumerate(cluster):
        at = 905_000.0 + index * 10_000
        times = {"started_at": _iso(at), "finished_at": _iso(at + 1)}
        entry = {**times, "state": "done", "timings": {"job_seconds": seconds}}
        runs.append({"builds": dict.fromkeys(("web", *also), entry)})
    return {"main": runs}


def test_the_usual_time_is_the_middle_of_the_newest_of_the_same_images() -> None:
    state = {"history": _ran([9000, 100, 200, 300, 400, 500], [50])}
    assert build_turns.usual_seconds(state, ["web"]) == {"host": 300, "cluster": 50}
    # Other images: builds that share one with them, else not known.
    assert build_turns.usual_seconds(state, ["web", "api"])["host"] == 300
    assert build_turns.usual_seconds(state, ["api"]) == {"host": None, "cluster": None}
    state["history"]["rc"] = _ran([700], [], "api")["main"]
    assert build_turns.usual_seconds(state, ["web", "api"])["host"] == 700
    # A build Job without a measured time: from its start to its end.
    times = {"started_at": _iso(1000), "finished_at": _iso(1090), "state": "done"}
    state = {"history": {"main": [{"builds": {"web": times, "mirror": times}}]}}
    assert build_turns.usual_seconds(state, ["web"])["cluster"] == 90
    assert build_turns.usual_seconds({}, ["web"]) == {"host": None, "cluster": None}


def test_a_host_leaves_a_build_its_job_ends_sooner(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = _jobs_world(tmp_path, monkeypatch)
    channel, jobs, controller = (
        world["channel"], world["ports"].builder, world["controller"],
    )  # fmt: skip
    name, entry = _fallback_running(world)
    # A Job takes 20 minutes, a host 10: now it is sooner on the host.
    controller.state["history"] = _ran([600], [1200])
    (offered,) = _poll(world, 1)["controller"]["builds_wanted"]
    assert "kept" not in offered["fallback"]
    host = _serve(world, tmp_path, "builder-1")
    assert host.pick()["id"] == entry["id"]

    # After 11 minutes the Job ends in 9: the host leaves it.
    (offered,) = _poll(world, 660)["controller"]["builds_wanted"]
    kept = offered["fallback"]["kept"]
    assert (kept["cluster_seconds"], kept["host_seconds"]) == (1200, 600)
    assert 480 < kept["left_seconds"] < 560
    assert host.pick() is None and host.pick() is None
    (said,) = [line for line in host.said if "left to the cluster" in line]
    assert "takes about 20 min there and 10 min on a host" in said
    channel.add_request(*build_claim_request(entry["id"], "builder-1"))
    status = _poll(world, 1)
    assert "is likely to end first" in status["rejected_requests"][0]["message"]
    assert jobs.stopped == []

    # A Job later than its usual time by a host's whole build is taken over.
    _poll(world, 700)
    assert host.pick() is None
    _poll(world, 700)
    channel.add_request(*build_claim_request(entry["id"], "builder-1"))
    _poll(world)
    assert jobs.stopped == [name]


def test_a_job_that_has_not_started_has_no_work_to_lose() -> None:
    from piceli.infra.cluster_builds import STATE_KEY

    entry = {"id": "b", "kind": "spec", "images": ["web"],
             "fallback": {"epoch": 1000.0, "at": "then"}}  # fmt: skip
    state: dict[str, Any] = {"history": _ran([600], [700])}
    assert build_turns.kept(state, entry, 1300.0) is not None
    state[STATE_KEY] = {"b": {"phase": "pending"}}
    assert build_turns.kept(state, entry, 1300.0) is None


# ------------------------------------------------------------- the time limit


def _time_limit(world: dict[str, Any], build: str) -> dict[str, Any]:
    world["channel"].add_request(*build_claim_request(build, "builder-1"))
    _poll(world, 1)
    world["channel"].add_request(
        *build_failed_request(
            build, "builder-1", "the build exited 1", "Compiling web", steps=LIMIT
        )
    )
    return _poll(world, 1)


def test_a_build_that_reached_its_time_limit_is_built_once_more(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = _world(tmp_path, monkeypatch, host_wait="1m")
    (wanted,) = world["controller"].poll_once()["controller"]["builds_wanted"]
    host = _serve(world, tmp_path, "builder-1")
    host.answered.add(wanted["id"])  # it has just answered it
    status = _time_limit(world, wanted["id"])
    main = status["envs"]["main"]
    assert (main["state"], main["reason"]) == ("retrying", "build-waiting")
    assert "build-timed-out on builder-1 at" in main["waiting_for"]
    assert f"{SAID}; it is built once more" in main["waiting_for"]
    (again,) = status["controller"]["builds_wanted"]
    assert again["id"] == wanted["id"] and again["claimed"] is None
    assert again["requested_at"] == wanted["requested_at"]  # its place is kept
    assert again["timed_out"]["step"] == "command-2 (bash) for linux/amd64"
    # The host that answered it takes it again, once.
    assert host.pick()["id"] == wanted["id"]
    host.answered.add(wanted["id"])
    assert host.pick() is None

    # The second time it fails, by its name, and is not tried a third time.
    status = _time_limit(world, wanted["id"])
    main = status["envs"]["main"]
    assert (main["state"], main["reason"]) == ("failed", "build-timed-out")
    assert main["failure"]["reason"] == f"{SAID}, as it was the first time"
    assert main["stopped"] == "same-failure"
    assert status["controller"]["builds_wanted"] == []
    world["channel"].add_request(*sync_request("main"))
    (offered,) = _next_try(world)["controller"]["builds_wanted"]
    assert "timed_out" not in offered


def test_after_a_time_limit_the_fallback_waits_for_the_host_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = _world(tmp_path, monkeypatch, host_wait="1m")
    (wanted,) = world["controller"].poll_once()["controller"]["builds_wanted"]
    world["channel"].add_request(*build_claim_request(wanted["id"], "builder-1"))
    _poll(world, 1)
    _poll(world, 300)
    _time_limit(world, wanted["id"])
    _poll(world, 20)
    assert world["ports"].builder.built == []
    _poll(world, 60)
    assert world["ports"].builder.built


class _Outcome:
    state = "failed"
    reason: str | None = None
    seconds = 3605.0
    extra: dict[str, Any] = {}

    def public(self) -> dict[str, Any]:
        return {"state": self.state, "log_tail": "Compiling web"}


def test_a_build_job_names_its_time_limit() -> None:
    found = _job_failed(_Outcome(), "image", LIMIT)
    assert found.code == "build-timed-out" and SAID in str(found)
    assert found.details["outcome"] == {
        "state": "failed", "log_tail": "Compiling web", "reason": SAID,
    }  # fmt: skip
    whole = _Outcome()
    whole.reason = "job-deadline-exceeded"
    found = _job_failed(whole, "image")
    assert found.code == "build-timed-out"
    assert "the build Job was stopped at its time limit (3605 s)" in str(found)
    assert _job_failed(_Outcome(), "image").code == "component-build-failed"


def test_a_build_of_this_process_names_it_too() -> None:
    from piceli.artifacts.build_spec import BuildSpecError

    late = BuildSpecError("build-timed-out", "host build step failed")
    assert build_failed("m", late).code == "build-timed-out"
    other = BuildSpecError("build-failed", "host build step failed")
    assert build_failed("m", other).code == "component-build-failed"


def test_a_jobs_time_limit_is_tried_once_more_then_final(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = _jobs_world(tmp_path, monkeypatch)
    jobs = world["ports"].builder
    _fallback_running(world)

    def collect(*_a: Any) -> Any:
        raise _job_failed(_Outcome(), "image", LIMIT)

    monkeypatch.setattr(jobs, "collect", collect)
    main = _poll(world, 1)["envs"]["main"]
    if main["reason"] == "build-waiting":
        main = _poll(world)["envs"]["main"]
    assert (main["state"], main["reason"]) == ("retrying", "build-timed-out")
    assert main["failure"]["reason"] == f"{SAID}; it is built once more"
    for _ in range(6):
        main = _poll(world, 31)["envs"]["main"]
        if main["state"] == "failed":
            break
    assert (main["state"], main["stopped"]) == ("failed", "same-failure")
    assert main["reason"] == "build-timed-out"
    assert main["failure"]["reason"] == SAID


def test_the_controllers_own_history_has_the_times(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = _world(tmp_path, monkeypatch)
    controller, channel = world["controller"], world["channel"]
    (wanted,) = controller.poll_once()["controller"]["builds_wanted"]
    channel.add_request(*build_claim_request(wanted["id"], "builder-1"))
    _poll(world, 1)
    now = world["clock"]["now"]
    receipt = {
        "host": "builder-1",
        "started_at": _iso(now),
        "finished_at": _iso(now + 420),
    }
    world["clock"]["now"] += 430
    channel.add_request(
        *built_request(wanted["id"], "builder-1", _images(wanted), receipt)
    )
    assert _poll(world, 1)["envs"]["main"]["state"] == "deployed"
    found = build_turns.usual_seconds(controller.state, wanted["images"])
    assert found == {"host": 420, "cluster": None}
