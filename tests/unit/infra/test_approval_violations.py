"""0.147.0: a deploy that waits says what its plan has outside the policy."""

from __future__ import annotations

import json
from typing import Any

from typer.testing import CliRunner

from piceli.gitops.ports import EnvOutcome
from piceli.gitops.state import approve_request
from piceli.gitops.wait import outcome
from piceli.k8s.cli import app as cli
from tests.unit.infra.test_controller_otel import _main_root, world

__all__ = ["world"]

PLAN = "sha256:" + "d" * 64
DRIFT = "drift StatefulSet/db (also written by kubectl-set)"
WHY = [DRIFT, "max_objects: 12 changed objects > 10"]


def _waits(world: dict[str, Any]) -> list[str]:
    """``main`` waits for an approval; the controller's log."""

    def env_up(pipeline: Any, name: str, **kwargs: Any) -> dict[str, Any]:
        if name == "main" and kwargs["approve"] != PLAN:
            return {
                "state": "approval-required",
                "plan_hash": PLAN,
                "reason": "approval-policy-exceeded",
                "policy": {"allowed": False, "violations": WHY},
            }
        return {"state": "ready", "namespace": f"ns-{name}"}

    lines: list[str] = []
    world["ports"].env_up = env_up
    world["controller"].log = lines.append
    return lines


def test_status_log_trace_and_history_name_the_rule_and_the_object(
    world: dict[str, Any],
) -> None:
    controller, channel, signals = (
        world["controller"], world["channel"], world["signals"],
    )  # fmt: skip
    lines = _waits(world)
    status = controller.poll_once()
    main = status["envs"]["main"]
    assert main["approval_violations"] == WHY
    assert any(f"(outside the policy: {', '.join(WHY)}); piceli" in x for x in lines)
    state, body = outcome(status, "main", main["commit"], seen=True)
    assert state == "approval-required" and body["approval_violations"] == WHY
    where = ["--state-dir", str(channel.directory), "--json"]
    shown = CliRunner().invoke(cli, ["gitops", "status", *where])
    assert DRIFT in shown.output, shown.output
    run = CliRunner().invoke(cli, ["gitops", "history", "main", *where])
    assert f"outside the approval policy: {DRIFT}" in run.output, run.output

    required = signals.events("piceli.deploy.approval.required")[0]
    assert list(required.attributes["piceli.approval.violations"]) == WHY
    channel.add_request(*approve_request("main", PLAN, via="cli"))
    main = controller.poll_once()["envs"]["main"]
    assert main["state"] == "deployed" and "approval_violations" not in main
    wait = signals.tree(_main_root(signals))["approval wait"]
    assert list(wait.attributes["piceli.approval.violations"]) == WHY
    assert list(wait.attributes["piceli.approval.rules"]) == ["drift", "max_objects"]
    # The deploy that was approved still says why it had to wait.
    runs = CliRunner().invoke(cli, ["gitops", "history", "main", *where])
    assert f'"violations": {json.dumps(WHY)[:20]}' in " ".join(runs.output.split())


def test_only_the_valid_part_of_a_decision_is_kept() -> None:
    def kept(violations: Any, state: str = "approval-required") -> tuple[str, ...]:
        value = {"state": state, "policy": {"violations": violations}}
        return EnvOutcome.from_result(value).violations

    assert kept(None) == kept("drift") == kept([7, "", None]) == ()
    assert kept(WHY, "ready") == ()
    many = kept([f"delete ConfigMap/{'x' * 300}{i}" for i in range(50)])
    assert len(many) == 20 and many[-1] == "and 31 more"
    assert all(len(item) <= 256 for item in many)
