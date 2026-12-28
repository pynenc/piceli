"""An accepted approval is always visible to ``piceli gitops wait`` (0.141.0).

The channel keeps a copy of itself after each write of the controller. The
wait then looks at every possible moment: its status read, its read of the
queue and its second status read each fall on any later copy.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from itertools import combinations_with_replacement
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

from piceli.envs import Environment
from piceli.gitops import GitOpsError
from piceli.gitops.state import (
    SERVED_KEY,
    DirectoryChannel,
    approve_request,
    request,
)
from piceli.gitops.wait import approval_refused, look
from piceli.k8s.cli import app as cli
from tests.unit import test_gitops_controller as simple
from tests.unit.infra.test_controller import world

__all__ = ["world"]

PLAN = "sha256:" + "d" * 64


class Recorder(DirectoryChannel):
    """Copies ``(status, requests)`` after each write; fails when told to."""

    def __init__(self, directory: Path) -> None:
        super().__init__(directory)
        self.copies: list[tuple[Any, dict[str, Any]]] = []
        self.fail: set[str] = set()

    def _copy(self) -> None:
        self.copies.append((self.read_status(), self.requests()))

    def _refuse(self, what: str) -> None:
        if what in self.fail:
            raise GitOpsError("gitops-cluster-failed", "the API server is busy")

    def add_request(self, key: str, body: Any) -> None:
        super().add_request(key, body)
        self._copy()

    def remove_requests(self, keys: list[str]) -> None:
        self._refuse("remove")
        super().remove_requests(keys)
        self._copy()

    def publish(self, status: Any) -> None:
        self._refuse("publish")
        super().publish(status)
        self._copy()


class Replay:
    """Three reads of a wait, each from its own copy."""

    def __init__(self, first: Any, queue: Any, second: Any) -> None:
        self.statuses, self.queue = [first[0], second[0]], queue[1]

    def read_status(self) -> Any:
        return self.statuses.pop(0)

    def requests(self) -> Any:
        return self.queue


def _states(channel: Recorder, env: str, commit: str) -> set[str | None]:
    """What a wait can see from the approval on, at every moment."""
    return {
        look(Replay(*copies), env, commit, seen=True)[1]
        for copies in combinations_with_replacement(channel.copies, 3)
    }


Case = tuple[Any, Recorder, str, str, str, Callable[[], int]]


def _composition(world: dict[str, Any]) -> Case:
    controller, ports = world["controller"], world["ports"]
    main = controller.composition.environment("main")
    manual = Environment(
        "main",
        namespace=main.namespace,
        stack=main.stack,
        follow={source: list(items) for source, items in main.sources},
    )
    object.__setattr__(
        controller.composition,
        "environments",
        (manual, *controller.composition.environments[1:]),
    )
    channel = controller.channel = Recorder(controller.state_dir)
    status = controller.poll_once()["envs"]["main"]
    assert status["state"] == "approval-required"
    commit = status["revision"]["shop"]
    return controller, channel, "main", commit, PLAN, lambda: len(ports.deployed)


def _simple(tmp_path: Path) -> Case:
    ports = simple.FakePorts(policy=False)
    repo = simple.Repo(tmp_path)
    controller, _, _ = simple.make(tmp_path, repo, ports)
    channel = controller.channel = Recorder(controller.state_dir)
    commit = repo.push_branch("wp-1", "one")
    plan = simple.plan_hash("wp-1", commit)
    status = controller.poll_once()["envs"]["wp-1"]
    assert status["state"] == "approval-required"

    def deployed() -> int:
        return sum(call[3] == plan for call in ports.kinds("up"))

    return controller, channel, "wp-1", commit, plan, deployed


@pytest.fixture(params=["composition", "simple"])
def case(
    request: pytest.FixtureRequest,
    tmp_path: Path,
    world: dict[str, Any],
) -> Case:
    if request.param == "composition":
        return _composition(world)
    (tmp_path / "simple").mkdir()
    return _simple(tmp_path / "simple")


def test_a_wait_never_asks_again_for_an_accepted_approval(case: Case) -> None:
    controller, channel, env, commit, plan, deployed = case
    channel.copies.clear()
    channel.add_request(*approve_request(env, plan))
    status = controller.poll_once()
    assert status["envs"][env]["state"] == "deployed" and deployed() == 1
    assert channel.requests() == {}
    assert _states(channel, env, commit) == {None, "deployed"}


@pytest.mark.parametrize("broken", ["publish", "remove"])
def test_an_approval_stays_queued_until_the_status_has_it(
    case: Case, broken: str
) -> None:
    """The API server refuses one kind of write for a poll: the approval is
    not lost, not served twice and not reported as refused."""
    controller, channel, env, commit, plan, deployed = case
    channel.copies.clear()
    channel.add_request(*approve_request(env, plan))
    channel.fail = {broken}
    controller.poll_once()
    assert deployed() == 1 and len(channel.requests()) == 1
    channel.fail = set()
    status = controller.poll_once()
    assert channel.requests() == {} and deployed() == 1
    assert status["envs"][env]["state"] == "deployed"
    assert status["rejected_requests"] == []
    assert SERVED_KEY not in controller.state
    assert _states(channel, env, commit) == {None, "deployed"}


def test_a_served_request_that_vanished_is_forgotten(case: Case) -> None:
    """Else the same approval, sent again later, would be passed over."""
    controller, channel, env, _, plan, _ = case
    key, body = approve_request(env, plan)
    channel.add_request(key, body)
    channel.fail = {"remove"}
    controller.poll_once()
    assert controller.state[SERVED_KEY] == [key]
    channel.fail = set()
    DirectoryChannel.remove_requests(channel, [key])  # applied; its answer was lost
    controller.poll_once()
    assert SERVED_KEY not in controller.state


def test_requests_of_build_hosts_do_not_publish_on_their_own(
    world: dict[str, Any],
) -> None:
    controller, channel, *_ = _composition(world)
    channel.copies.clear()
    channel.add_request(*request("build-progress", id="unknown", host="builder-1"))
    controller._requests()
    # The request itself, then its removal: no status between them.
    assert len(channel.copies) == 2 and channel.requests() == {}


def test_a_refused_approval_says_why(case: Case) -> None:
    controller, channel, env, commit, plan, deployed = case
    other = "sha256:" + "e" * 64
    channel.add_request(*approve_request(env, other))
    controller.poll_once()
    assert deployed() == 0
    result = CliRunner().invoke(
        cli,
        ["gitops", "wait", env, commit[:7], "--state-dir",
         str(controller.state_dir), "--json"],
    )  # fmt: skip
    assert result.exit_code == 3, result.output
    body = json.loads(result.stdout)
    assert body["state"] == "approval-required" and body["plan_hash"] == plan
    refused = body["approval_refused"]
    assert refused["reason"] == "gitops-approval-stale"
    assert refused["plan_hash"] == other
    assert f"the approval of {other} was refused at" in result.stderr


def test_a_refusal_of_an_earlier_plan_or_environment_is_not_shown() -> None:
    def document(**entry: Any) -> dict[str, Any]:
        refused = {
            "kind": "approve", "env": "main", "plan_hash": PLAN, "message": "m",
            "reason": "gitops-approval-stale", "at": "2026-12-28T09:00:00Z",
        }  # fmt: skip
        since = {"approval_required_since": "2026-12-28T08:00:00Z"}
        return {
            "envs": {"main": since},
            "rejected_requests": [{**refused, **entry}],
        }

    assert approval_refused(document(), "main") is not None
    assert approval_refused(document(at="2026-12-28T07:00:00Z"), "main") is None
    assert approval_refused(document(env="staging"), "main") is None
    # An entry of a controller before 0.141.0 names no environment.
    assert approval_refused(document(env=None), "main") is None
    assert approval_refused(None, "main") is None
