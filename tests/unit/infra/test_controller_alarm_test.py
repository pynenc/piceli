"""0.132.0: ``piceli gitops alarms test``: the controller sends the test.

The command and a real controller share a state directory; the controller
polls while the command sleeps. Messages are recorded, never sent.
"""

from __future__ import annotations

import json
import time
from types import SimpleNamespace
from typing import Any

import pytest
from typer.testing import CliRunner

from piceli.gitops.alarms import Alarms
from piceli.infra import Notify
from piceli.infra.controller import CompositionConfig, CompositionController
from piceli.k8s.cli import app as cli
from tests.unit.infra.test_controller import world

__all__ = ["world"]

SECRET = "https://hooks.example.org/T0/s3cr3t"


@pytest.fixture
def posted(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    found: list[dict[str, Any]] = []

    def post(url: str, body: bytes, headers: Any, timeout: float) -> None:
        if "down" in url:
            raise OSError("status 503")
        found.append({"url": url, "body": body.decode()})

    monkeypatch.setattr("piceli.train.notify._post", post)
    monkeypatch.setenv("OPS_URL", SECRET)
    monkeypatch.setenv("SLACK_URL", SECRET + "-down")
    monkeypatch.delenv("NTFY_URL", raising=False)
    return found


def _controller(world: dict[str, Any], *targets: Any) -> CompositionController:
    old = world["controller"]
    alarms = Alarms(targets=targets, secret="piceli-alarms") if targets else None
    return CompositionController(
        CompositionConfig(
            composition=old.config.composition,
            poll_seconds=old.config.poll_seconds,
            alarms=None if alarms is None else alarms.to_dict(),
        ),
        state_dir=old.state_dir,
        sources=old.sources,
        ports=world["ports"],
        channel=world["channel"],
        clock=lambda: world["clock"]["now"],
    )


def _run(
    world: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
    poll: Any,
    *options: str,
    clock: Any = time.monotonic,
) -> Any:
    # The command's own ``time`` only: the controller's Git processes keep theirs.
    monkeypatch.setattr(
        "piceli.k8s.cli.gitops_watch.time",
        SimpleNamespace(sleep=lambda _seconds: poll(), monotonic=clock),
    )
    state = str(world["controller"].state_dir)
    return CliRunner().invoke(
        cli, ["gitops", "alarms", "test", "--state-dir", state, "--json", *options]
    )


def test_each_target_says_whether_it_accepted_the_test(
    world: dict[str, Any],
    posted: list[dict[str, Any]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    controller = _controller(
        world,
        Notify.webhook(url_env="OPS_URL"),
        Notify.slack(url_env="SLACK_URL", only=["production"]),
        Notify.ntfy(url_env="NTFY_URL", events=["env-failed"], when="failure"),
        Notify.desktop(),
    )
    controller.poll_once()
    done = _run(world, monkeypatch, controller.poll_once)
    assert done.exit_code == 1, done.output
    body = json.loads(done.stdout)
    assert (body["state"], body["reason"]) == ("failed", "gitops-alarm-failed")
    assert body["targets"] == [
        {"target": 1, "kind": "webhook", "label": "webhook $OPS_URL", "state": "sent"},
        {"target": 2, "kind": "slack", "label": "slack $SLACK_URL", "state": "failed",
         "why": "status 503"},
        {"target": 3, "kind": "ntfy", "label": "ntfy $NTFY_URL", "state": "failed",
         "why": "url unset"},
        {"target": 4, "kind": "desktop", "label": "desktop", "state": "skipped",
         "why": "desktop"},
    ]  # fmt: skip
    assert "1  webhook $OPS_URL: accepted" in done.stderr
    assert "2  slack $SLACK_URL: NOT accepted (status 503)" in done.stderr
    status = json.dumps(world["channel"].read_status())
    assert "s3cr3t" not in done.output + status + json.dumps(controller.state)

    (message,) = posted
    payload = json.loads(message["body"])
    assert payload["schema"] == "piceli.alarm.v1"
    assert (payload["event"], payload["state"], payload["ok"]) == ("test", "test", True)
    assert "TEST" in payload["title"] and "Nothing is wrong" in payload["message"]
    # It is no alarm, and the request is gone.
    view = world["channel"].read_status()["controller"]["alarms"]
    assert view["open"] == [] and view["sent"] == 0 and view["failures"] == []
    assert world["channel"].requests() == {}


def test_one_target_can_be_tested(
    world: dict[str, Any],
    posted: list[dict[str, Any]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    controller = _controller(
        world,
        Notify.slack(url_env="SLACK_URL"),
        Notify.webhook(url_env="OPS_URL"),
        Notify.desktop(),
    )
    controller.poll_once()
    done = _run(world, monkeypatch, controller.poll_once, "--target", "2")
    assert done.exit_code == 0, done.output
    assert [item["target"] for item in json.loads(done.stdout)["targets"]] == [2]
    assert len(posted) == 1
    for number, words in (("3", "--follow"), ("9", "has 3 alarm target(s)")):
        done = _run(world, monkeypatch, controller.poll_once, "--target", number)
        assert done.exit_code == 2
        body = json.loads(done.stdout)
        assert body["reason"] == "gitops-request-invalid" and words in body["message"]
    assert len(posted) == 1


def test_the_request_wakes_the_controller(world: dict[str, Any]) -> None:
    from piceli.gitops.state import alarm_test_request

    controller = _controller(world, Notify.webhook(url_env="OPS_URL"))
    assert not controller.wake_requested()
    world["channel"].add_request(*alarm_test_request())
    assert controller.wake_requested()


def test_an_older_controller_is_told_apart_before_anything_is_asked(
    world: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    channel = world["channel"]
    controller = _controller(world, Notify.webhook(url_env="OPS_URL"))
    status = controller.poll_once()
    del status["controller"]["alarms"]["tests"]
    status["controller"]["version"] = "0.131.0"
    channel.publish(status)
    done = _run(world, monkeypatch, lambda: pytest.fail("it waited"))
    assert done.exit_code == 2, done.output
    body = json.loads(done.stdout)
    assert body["reason"] == "gitops-alarm-test-unsupported"
    assert "0.131.0" in body["message"] and channel.requests() == {}


def test_a_controller_without_alarms_or_status_is_said(
    world: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    def never() -> None:
        pytest.fail("it waited")

    done = _run(world, monkeypatch, never)
    assert "has not published" in json.loads(done.stdout)["message"]
    _controller(world).poll_once()
    done = _run(world, monkeypatch, never)
    assert done.exit_code == 2
    assert "declares no alarm targets" in json.loads(done.stdout)["message"]


def test_a_controller_that_does_not_answer_times_out_and_the_request_goes(
    world: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    _controller(world, Notify.webhook(url_env="OPS_URL")).poll_once()
    now = [0.0]

    def wait() -> None:
        assert len(world["channel"].requests()) == 1
        now[0] += 30

    done = _run(world, monkeypatch, wait, "--timeout", "1m", clock=lambda: now[0])
    assert done.exit_code == 2, done.output
    assert json.loads(done.stdout)["reason"] == "gitops-alarm-test-unanswered"
    assert now[0] == 60 and world["channel"].requests() == {}


def test_a_rejected_request_ends_the_wait(
    world: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The controller's targets changed between the check and the request."""
    _controller(
        world, Notify.webhook(url_env="OPS_URL"), Notify.slack(url_env="SLACK_URL")
    ).poll_once()
    newer = _controller(world, Notify.webhook(url_env="OPS_URL"))
    done = _run(world, monkeypatch, newer.poll_once, "--target", "2")
    assert done.exit_code == 2, done.output
    assert "no such alarm target" in json.loads(done.stdout)["message"]
