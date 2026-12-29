"""The chart runner: a fake ``helm`` program and a fake cluster client."""

from __future__ import annotations

import base64
import dataclasses
import json
import os
import signal
import stat
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from piceli.approval_policy import ApprovalPolicy
from piceli.envs import chart, chart_run
from piceli.envs.chart import SecretValues
from piceli.envs.model import EnvError
from piceli.errors import lookup
from piceli.gitops.ports import EnvOutcome, compact_plan
from tests.unit.envs.chart_support import (
    OBJECTS,
    TOKEN,
    Shop,
    bundle,
    claim,
    config_map,
    deployment,
    encoded,
    hook,
    priority_class,
    secret,
)

ROOT = Path(__file__).resolve().parents[3]


@pytest.fixture
def shop(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Shop:
    temporary = tmp_path / "tmp"
    temporary.mkdir()
    monkeypatch.setenv("TMPDIR", str(temporary))
    monkeypatch.setattr(tempfile, "tempdir", None)
    monkeypatch.setattr(chart_run, "POLL_SECONDS", 0.01)
    monkeypatch.setattr(chart_run, "STEADY_SECONDS", 0.03)
    made = Shop(tmp_path)
    monkeypatch.setenv("PATH", f"{tmp_path / 'bin'}:{os.environ['PATH']}")
    return made


def refused(code: str, run: Callable[[], Any]) -> EnvError:
    with pytest.raises(EnvError) as caught:
        run()
    assert caught.value.code == code, caught.value
    assert lookup(code) is not None
    return caught.value


def changes(body: dict[str, Any]) -> list[str]:
    return [
        f"{item['operation']} {item['kind']}/{item['name']}"
        for item in body["deploy"]["stages"]["plan"]["changes"]
    ]


# ------------------------------------------------------- install and upgrade


def test_install_needs_the_hash_and_then_runs_the_client_command(shop: Shop) -> None:
    body = shop.run()
    assert body["state"] == "approval-required"
    assert body["schema"] == "piceli.env-result.v1"
    assert changes(body) == [
        "create ConfigMap/settings",
        "create Secret/generated",
        "create Deployment/web",
    ]
    assert body["chart"]["revision"] is None
    assert shop.writes == [] and shop.live == {}

    done = shop.run(approve=body["plan_hash"])
    assert done["state"] == "ready"
    assert done["plan_hash"] == body["plan_hash"]
    assert done["result"]["stages"]["apply"] == "done"
    assert done["chart"] == {
        "release": "shop",
        "revision": 1,
        "version": "1.0.0",
        "digest": body["chart"]["digest"],
    }
    assert set(shop.live) == {
        "ConfigMap/settings",
        "Deployment/web",
        "Secret/generated",
    }
    assert shop.live["ConfigMap/settings"]["data"]["mode"] == "on"
    argv = next(c["argv"] for c in shop.calls if c["argv"][0] == "upgrade" and "--timeout" in c["argv"])  # fmt: skip
    assert argv[:3] == ["upgrade", "--install", "shop"]
    assert argv[3].endswith("/shop-1.0.0.tgz")
    assert "--reset-values" in argv
    assert argv[argv.index("--kube-context") + 1] == "fake"
    assert not {"--wait", "--force-conflicts", "--take-ownership"} & set(argv)
    stages = [(e["stage"], e["state"]) for e in shop.events if e["event"] == "stage"]
    assert stages[-4:] == [("plan", "running"), ("plan", "done"), ("apply", "running"), ("apply", "done")]  # fmt: skip


def test_the_body_reads_as_an_environment_outcome(shop: Shop) -> None:
    body = shop.run()
    outcome = EnvOutcome.from_result(body)
    assert outcome.state == "approval-required"
    assert outcome.plan_hash == body["plan_hash"]
    plan = compact_plan(body)
    assert plan is not None
    assert plan["counts"] == {"create": 3}
    assert plan["changes_total"] == 3
    assert plan["release"] == "shop"
    assert plan["images"] == body["images"]

    done = EnvOutcome.from_result(shop.run(approve=body["plan_hash"]))
    assert (done.state, done.action) == ("deployed", "deployed")
    assert done.run_id and done.namespace == "shop-client"
    again = EnvOutcome.from_result(shop.deploy())
    assert (again.state, again.action) == ("deployed", "unchanged")


def test_plan_only_changes_nothing(shop: Shop) -> None:
    body = shop.run(plan_only=True)
    assert body["state"] == "planned"
    assert body["plan_hash"] == shop.run()["plan_hash"]
    assert shop.writes == []


def test_upgrade_shows_what_changes_and_deletes(shop: Shop) -> None:
    shop.bundle = bundle(*OBJECTS, config_map("old", a="1"), config_map("same", a="1"))
    shop.deploy()
    shop.bundle = bundle(
        config_map(),
        deployment(image="web@sha256:2"),
        secret(),
        config_map("same", a="1"),
        config_map("new", a="1"),
        version="1.1.0",
    )
    body = shop.run()
    assert changes(body) == [
        "create ConfigMap/new",
        "delete ConfigMap/old",
        "apply Deployment/web",
    ]
    assert body["deploy"]["stages"]["plan"]["summary"] == {
        "create": 1, "delete": 1, "apply": 1, "no-op": 3,
    }  # fmt: skip
    done = shop.run(approve=body["plan_hash"])
    assert done["chart"]["revision"] == 2
    assert done["result"]["pruned"]["deleted"] == [{"kind": "ConfigMap", "name": "old"}]
    assert "ConfigMap/old" not in shop.live and "ConfigMap/new" in shop.live


def test_wrong_hash_is_refused_and_nothing_runs(shop: Shop) -> None:
    refused("env-plan-changed", lambda: shop.run(approve="sha256:" + "0" * 64))
    assert shop.writes == []


@pytest.mark.parametrize("what", ["chart", "values", "secret", "revision", "objects"])
def test_the_approved_hash_stops_fitting(shop: Shop, what: str) -> None:
    shop.give_token()
    shop.deploy()
    shop.install = dataclasses.replace(shop.install, values={"mode": "off"})
    approved = shop.run()["plan_hash"]
    if what == "chart":
        shop.bundle = bundle(*shop_objects(shop), version="1.0.1")
    elif what == "values":
        shop.install = dataclasses.replace(shop.install, values={"mode": "other"})
    elif what == "secret":
        shop.set(secrets={"shop-values": {**shop.state["secrets"]["shop-values"], "resource_version": "8"}})  # fmt: skip
    elif what == "revision":
        state = shop.state
        rows = state["releases"]["shop-client/shop"]
        rows.append({**rows[-1], "revision": 2})
        rows[0]["status"] = "superseded"
        shop.state = state
    else:
        state = shop.state
        state["releases"]["shop-client/shop"][-1]["objects"].append(config_map("x"))
        shop.state = state
    before = shop.writes
    refused("env-plan-changed", lambda: shop.run(approve=approved))
    assert shop.writes == before


def shop_objects(shop: Shop) -> list[dict[str, Any]]:
    found: list[dict[str, Any]] = json.loads(shop.bundle.files["objects.json"])
    return found


def test_the_hash_is_the_same_at_every_plan(shop: Shop) -> None:
    """Generated Secrets and values that change at each render do not move it."""
    shop.give_token()
    shop.bundle = bundle(
        *shop_objects(shop),
        secret("fresh", "$random"),
        config_map("stamp", at="$random"),
    )
    assert shop.run()["plan_hash"] == shop.run()["plan_hash"]
    shop.deploy()
    body = shop.run()
    assert body["plan_hash"] == shop.run()["plan_hash"]
    # A chart that renders something new each time is never "unchanged".
    assert changes(body) == ["apply ConfigMap/stamp", "apply Secret/fresh"]


# --------------------------------------------------------------- unchanged


def test_unchanged_does_not_run_helm_and_still_checks(shop: Shop) -> None:
    shop.bundle = bundle(*OBJECTS, hook())
    shop.deploy()
    body = shop.run()
    assert body["deploy"]["stages"]["apply"]["action"] == "skip"
    assert changes(body) == []  # its hooks do not run either
    shop.checks = lambda: {"passed": True}
    done = shop.run(approve=body["plan_hash"])
    assert done["result"]["stages"]["apply"] == "skipped"
    assert done["result"]["verification"] == {"passed": True}
    assert EnvOutcome.from_result(done).action == "verified"
    assert shop.writes == ["upgrade"]
    assert done["chart"]["revision"] == 1


@pytest.mark.parametrize("why", ["object-gone", "not-ready", "record-lost"])
def test_not_unchanged_when_it_cannot_be_said(shop: Shop, why: str) -> None:
    shop.deploy()
    if why == "object-gone":
        state = shop.state
        del state["live"]["shop-client"]["ConfigMap/settings"]
        shop.state = state
    elif why == "not-ready":
        shop.set(broken={"Deployment/web": "slow"})
    else:
        (shop.state_dir / "chart.json").unlink()
    body = shop.run()
    assert body["deploy"]["stages"]["apply"]["action"] == "apply"
    shop.set(broken={})
    if why == "record-lost":
        shop.run(approve=body["plan_hash"])
        assert shop.revisions == [(1, "superseded"), (2, "deployed")]


def test_failed_checks_of_an_unchanged_release_roll_nothing_back(shop: Shop) -> None:
    shop.install = dataclasses.replace(shop.install, rollback_on_failure=True)
    shop.deploy()
    shop.checks = lambda: {"passed": False}
    refused("pipeline-checks-failed", shop.deploy)
    assert shop.writes == ["upgrade"]


# ------------------------------------------------------------------ policy


def test_a_policy_allows_and_is_exceeded(shop: Shop) -> None:
    body = shop.run(approve_if_policy=True)
    assert (body["state"], body["reason"]) == ("approval-required", "approval-policy-exceeded")  # fmt: skip
    assert body["policy"]["violations"][0].startswith("no-policy: ")
    shop.policy = ApprovalPolicy()
    shop.bundle = bundle(*OBJECTS, claim(), config_map("old", a="1"), hook())
    done = shop.run(approve_if_policy=True)
    assert done["state"] == "ready"
    assert done["result"]["approved_by"] == "policy"
    # An object the chart no longer declares is a prune: inside the policy.
    shop.bundle = bundle(*OBJECTS, claim(), hook())
    assert shop.run(approve_if_policy=True)["state"] == "ready"
    # A claim holds data: helm would delete it, so the owner is asked.
    shop.bundle = bundle(*OBJECTS, hook())
    body = shop.run(approve_if_policy=True)
    assert body["state"] == "approval-required"
    assert body["policy"]["violations"] == ["delete PersistentVolumeClaim/data"]
    assert "PersistentVolumeClaim/data" in shop.live
    assert shop.run(approve=body["plan_hash"])["state"] == "ready"
    assert "PersistentVolumeClaim/data" not in shop.live


def test_cluster_wide_objects_are_listed_and_judged(shop: Shop) -> None:
    shop.bundle = bundle(*OBJECTS, priority_class())
    error = refused("chart-cluster-scope", shop.run)
    assert "PriorityClass/shop-high" in str(error)
    assert "allow_cluster" in str(error)
    shop.install = dataclasses.replace(shop.install, allow_cluster=("PriorityClass",))
    shop.policy = ApprovalPolicy()
    body = shop.run(approve_if_policy=True)
    assert body["policy"]["violations"] == ["cluster_scoped PriorityClass/shop-high"]
    shop.policy = ApprovalPolicy(allow={"create", "cluster_scoped"})  # type: ignore[arg-type]
    assert shop.run(approve_if_policy=True)["state"] == "ready"


def test_a_missing_right_to_a_cluster_wide_kind_names_the_setting(shop: Shop) -> None:
    """Helm reads each object while it plans, so it fails before the check."""
    message = 'cannot get resource "priorityclasses" at the cluster scope'
    shop.bundle = bundle(*OBJECTS, priority_class())
    shop.fault("upgrade", "start", "fail", dry=True, message=message)
    error = refused("chart-cluster-scope", shop.run)
    assert "allow_cluster" in str(error)
    # Allowed, but the account has no right to it: Helm's own words.
    shop.install = dataclasses.replace(shop.install, allow_cluster=("PriorityClass",))
    shop.fault("upgrade", "start", "fail", dry=True, message=message)
    assert message in str(refused("chart-plan-failed", shop.run))


def test_a_custom_kind_is_asked_of_the_api_server(shop: Shop) -> None:
    custom = {"apiVersion": "example.org/v1", "kind": "ClusterThing", "metadata": {"name": "x"}}  # fmt: skip
    shop.bundle = bundle(custom)
    refused("chart-cluster-scope", shop.run)
    shop.bundle = bundle({**custom, "kind": "Thing"})
    assert shop.run()["state"] == "approval-required"
    shop.bundle = bundle({**custom, "kind": "Unknown"})
    refused("env-cluster-unavailable", shop.run)


def test_hooks_are_listed_as_runs(shop: Shop) -> None:
    shop.bundle = bundle(*OBJECTS, hook("post-install"), hook("test"))
    plan = shop.run()["deploy"]["stages"]["plan"]
    assert plan["changes"][-1] == {
        "operation": "runs", "kind": "Job", "name": "migrate", "events": ["post-install"],
    }  # fmt: skip
    assert plan["summary"]["runs"] == 1
    shop.deploy()
    assert "runs" not in shop.run()["deploy"]["stages"]["plan"]["summary"]


def test_kept_objects_are_named_with_their_command(shop: Shop) -> None:
    kept = claim()
    kept["metadata"]["annotations"] = {"helm.sh/resource-policy": "keep"}
    shop.bundle = bundle(*OBJECTS, kept)
    shop.deploy()
    shop.bundle = bundle(*OBJECTS)
    body = shop.run()
    assert changes(body) == []
    (item,) = body["deploy"]["stages"]["plan"]["kept_orphaned"]
    assert item["command"] == "kubectl delete persistentvolumeclaim data -n shop-client"
    assert shop.run(approve=body["plan_hash"])["result"]["pruned"]["kept_orphaned"]
    assert "PersistentVolumeClaim/data" in shop.live


# --------------------------------------------------------------- readiness


def test_expected_not_ready_is_listed_and_not_waited_for(shop: Shop) -> None:
    marked = deployment("marked")
    marked["metadata"]["annotations"] = {"piceli.io/expect-ready": "false"}
    shop.bundle = bundle(
        *OBJECTS, deployment("broken"), marked,
        expected_not_ready=("Deployment/broken",),
    )  # fmt: skip
    shop.set(broken={"Deployment/broken": "crash", "Deployment/marked": "crash"})
    body = shop.run()
    names = [{"kind": "Deployment", "name": "broken"}, {"kind": "Deployment", "name": "marked"}]  # fmt: skip
    assert body["deploy"]["stages"]["plan"]["expected_not_ready"] == names
    done = shop.run(approve=body["plan_hash"])
    seen = done["result"]["expected_not_ready"]
    assert [(item["name"], item["ready"]) for item in seen] == [("broken", False), ("marked", False)]  # fmt: skip
    assert shop.deploy()["result"]["stages"]["apply"] == "skipped"


def test_a_crashing_workload_fails_at_once_with_its_cause(shop: Shop) -> None:
    shop.set(broken={"Deployment/web": "crash"})
    error = refused("chart-not-ready", shop.deploy)
    assert error.failed
    assert error.details["diagnosis"]["code"] == "apply-crashloop"
    assert "no database" in error.details["outcome"]["log_tail"]
    assert shop.revisions == [(1, "deployed")]  # the failed state is left to read
    assert shop.record["deployed"]["state"] == "failed"


def test_a_workload_that_is_ready_once_and_then_crashes_fails(
    shop: Shop, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Without a readiness probe a container is ready from its start."""
    looks: list[bool] = []

    def ready(manifest: Any) -> bool:
        looks.append(not looks)
        if looks[-1]:
            shop.set(broken={"Deployment/web": "crash"})
        return looks[-1]

    monkeypatch.setattr(shop.reader, "ready", ready)
    error = refused("chart-not-ready", shop.deploy)
    assert error.details["diagnosis"]["code"] == "apply-crashloop"
    assert looks[:2] == [True, False]


def test_a_slow_workload_ends_at_the_timeout(shop: Shop) -> None:
    shop.install = dataclasses.replace(shop.install, timeout="1s")
    shop.set(broken={"Deployment/web": "slow"})
    error = refused("chart-not-ready", shop.deploy)
    assert "Deployment/web not ready after 1s" in str(error)
    assert error.details["diagnosis"]["code"] == "readiness-timeout"


# ---------------------------------------------------------------- failures


def test_a_failed_upgrade_keeps_its_state_and_helms_words(shop: Shop) -> None:
    shop.deploy()
    shop.bundle = bundle(*OBJECTS, config_map("new", a="1"))
    approved = shop.run()["plan_hash"]
    shop.fault("upgrade", "applied", "fail", message='Deployment "web" is invalid')
    error = refused("chart-upgrade-failed", lambda: shop.run(approve=approved))
    assert error.failed
    assert 'Deployment "web" is invalid' in str(error)
    assert "level=WARN" not in str(error)
    assert error.details["outcome"]["log_tail"]
    assert shop.revisions == [(1, "deployed"), (2, "failed")]
    # The state changed, so the old approval does not cover a new attempt.
    refused("env-plan-changed", lambda: shop.run(approve=approved))
    body = shop.run()
    assert "no-op" not in body["deploy"]["stages"]["plan"]["summary"]
    shop.run(approve=body["plan_hash"])
    assert shop.revisions[-1] == (3, "deployed")


def test_a_failed_first_install_is_upgraded_not_removed(shop: Shop) -> None:
    approved = shop.run()["plan_hash"]
    shop.fault("upgrade", "pending", "fail")
    refused("chart-upgrade-failed", lambda: shop.run(approve=approved))
    assert shop.deploy()["state"] == "ready"
    assert shop.writes == ["upgrade", "upgrade"]


def test_rollback_on_failure_goes_back_to_the_deployed_revision(shop: Shop) -> None:
    shop.install = dataclasses.replace(shop.install, rollback_on_failure=True)
    shop.deploy()
    first = shop.live
    shop.bundle = bundle(config_map(), deployment(image="web@sha256:2"), secret())
    approved = shop.run()["plan_hash"]
    shop.fault("upgrade", "applied", "fail")
    error = refused("chart-upgrade-failed", lambda: shop.run(approve=approved))
    assert error.details["rollback"] == {"state": "ready", "revision": 1, "new_revision": 3}  # fmt: skip
    assert error.details["run_state"] == "rolled-back"
    assert "rolled back to revision 1" in str(error)
    assert shop.live == first
    assert shop.revisions == [(1, "superseded"), (2, "failed"), (3, "deployed")]
    # Going back to the first chart is then nothing to do.
    shop.bundle = bundle(*OBJECTS)
    assert shop.deploy()["result"]["stages"]["apply"] == "skipped"


def test_rollback_after_failed_checks_and_unready_pods(shop: Shop) -> None:
    shop.install = dataclasses.replace(shop.install, rollback_on_failure=True)
    shop.deploy()
    shop.bundle = bundle(config_map(), deployment(image="web@sha256:2"), secret())
    shop.checks = lambda: {"passed": False, "checks_hash": "x"}
    error = refused("pipeline-checks-failed", shop.deploy)
    assert error.details["run_state"] == "rolled-back"
    assert error.details["output"]["checks_hash"] == "x"
    assert shop.revisions[-1] == (3, "deployed")
    assert shop.live["Deployment/web"] == deployment()

    def broken() -> Any:
        raise RuntimeError("no such host")

    shop.checks = broken
    error = refused("pipeline-checks-failed", shop.deploy)
    assert "RuntimeError" in str(error) and "no such host" not in str(error)
    shop.checks = None
    shop.set(broken={"Deployment/web": "crash"})
    error = refused("chart-not-ready", shop.deploy)
    assert error.details["rollback"]["state"] == "ready"
    assert shop.live["Deployment/web"] == deployment()


def test_a_killed_rollback_of_a_failure_asks_again(shop: Shop) -> None:
    shop.install = dataclasses.replace(shop.install, rollback_on_failure=True)
    shop.deploy()
    shop.install = dataclasses.replace(shop.install, values={"mode": "x"})
    shop.checks = lambda: {"passed": False}
    approved = shop.run()["plan_hash"]
    shop.fault("rollback", "pending", "die")
    error = refused("pipeline-checks-failed", lambda: shop.run(approve=approved))
    assert error.details["rollback"]["state"] == "failed"
    assert error.details["run_state"] == "failed"
    assert "not rolled back" in str(error)
    assert shop.revisions[-1] == (3, "pending-rollback")
    shop.checks = None
    refused("env-plan-changed", lambda: shop.run(approve=approved))
    assert shop.deploy()["state"] == "ready"
    assert shop.live["ConfigMap/settings"]["data"]["mode"] == "x"


def test_a_first_install_has_nothing_to_go_back_to(shop: Shop) -> None:
    shop.install = dataclasses.replace(shop.install, rollback_on_failure=True)
    shop.checks = lambda: {"passed": False}
    error = refused("pipeline-checks-failed", shop.deploy)
    assert error.details["rollback"]["state"] == "unavailable"
    assert error.details["run_state"] == "failed"
    assert shop.writes == ["upgrade"]


def test_helm_that_hangs_is_ended_at_the_timeout(shop: Shop) -> None:
    shop.deploy()
    shop.install = dataclasses.replace(shop.install, timeout="2s", values={"mode": "x"})
    approved = shop.run()["plan_hash"]
    shop.fault("upgrade", "pending", "hang")
    refused("chart-timeout", lambda: shop.run(approve=approved))
    pid = int(Path(f"{shop.cluster_file}.hanging").read_text())
    with pytest.raises(ProcessLookupError):
        os.kill(pid, 0)
    # Left pending by this environment's own run: recovered with that approval.
    assert shop.revisions[-1] == (2, "pending-upgrade")
    assert shop.run(approve=approved)["state"] == "ready"


def test_a_missing_helm_is_a_clear_error(shop: Shop, monkeypatch: Any) -> None:
    monkeypatch.setenv("PATH", str(shop.root / "empty"))
    refused("chart-helm-missing", shop.run)


def test_a_dry_run_helm_refuses_fails_the_plan(shop: Shop) -> None:
    shop.fault("upgrade", "start", "fail", dry=True, message="values don't meet the schema")  # fmt: skip
    error = refused("chart-plan-failed", shop.run)
    assert "values don't meet the schema" in str(error)
    assert shop.writes == []


def test_one_deploy_at_a_time(shop: Shop) -> None:
    def inside() -> dict[str, Any]:
        refused("pipeline-locked", shop.run)
        return {"passed": True}

    shop.checks = inside
    assert shop.deploy()["state"] == "ready"


# ----------------------------------------------------------- killed and busy


class Killed(BaseException):
    """The process ends here: nothing after it runs."""


def kill_at(monkeypatch: Any, shop: Shop, step: int, approved: str) -> bool:
    """Run with a kill at the ``step``-th change of the record or of Helm's
    writes (before and after each); ``False`` when there are fewer."""
    seen = 0

    def point() -> None:
        nonlocal seen
        seen += 1
        if seen == step:
            raise Killed

    save, helm = chart_run._Run._save, chart_run.Helm.run

    def saving(self: Any, **values: Any) -> None:
        point()
        save(self, **values)
        point()

    def running(self: Any, *arguments: str, **options: Any) -> Any:
        writes = arguments[0] in {"upgrade", "rollback", "uninstall"} and (
            "--dry-run=server" not in arguments
        )
        if writes:
            point()
        output = helm(self, *arguments, **options)
        if writes:
            point()
        return output

    with monkeypatch.context() as patch:
        patch.setattr(chart_run._Run, "_save", saving)
        patch.setattr(chart_run.Helm, "run", running)
        try:
            shop.run(approve=approved)
        except Killed:
            return True
    return False


@pytest.mark.parametrize("step", range(1, 9))
def test_an_upgrade_killed_at_any_step_goes_on_with_its_approval(
    shop: Shop, monkeypatch: Any, step: int
) -> None:
    shop.deploy()
    shop.bundle = bundle(config_map(), deployment(image="web@sha256:2"), secret())
    approved = shop.run()["plan_hash"]
    kill_at(monkeypatch, shop, step, approved)
    shop.checks = lambda: {"passed": True}
    if shop.record["deployed"]["revision"] == 2 and shop.record["deployed"]["state"] == "ready":  # fmt: skip
        assert step == 8  # everything was done before the kill
        return
    done = shop.run(approve=approved)
    assert done["state"] == "ready"
    assert (
        shop.live["Deployment/web"]["spec"] == deployment(image="web@sha256:2")["spec"]
    )
    assert shop.revisions[-1][1] == "deployed"
    assert "writing" not in shop.record


@pytest.mark.parametrize("at", ["pending", "applied"])
@pytest.mark.parametrize("step", range(0, 13))
def test_a_pending_upgrade_is_rolled_back_then_upgraded(
    shop: Shop, monkeypatch: Any, at: str, step: int
) -> None:
    """Helm itself was killed, and then the recovery at any step (0: not)."""
    shop.deploy()
    shop.bundle = bundle(config_map(), deployment(image="web@sha256:2"), secret())
    approved = shop.run()["plan_hash"]
    shop.fault("upgrade", at, "die")
    refused("chart-upgrade-failed", lambda: shop.run(approve=approved))
    assert shop.revisions == [(1, "deployed"), (2, "pending-upgrade")]
    body = shop.run(plan_only=True)
    assert body["plan_hash"] == approved  # the same plan, so the same approval
    assert body["deploy"]["stages"]["plan"]["recovery"] == {
        "action": "rollback", "revision": 2, "status": "pending-upgrade", "to": 1,
    }  # fmt: skip
    assert shop.writes == ["upgrade", "upgrade"]  # planning recovers nothing
    if step:
        assert kill_at(monkeypatch, shop, step, approved)
    done = shop.run(approve=approved)
    assert done["state"] == "ready"
    assert (
        shop.live["Deployment/web"]["spec"] == deployment(image="web@sha256:2")["spec"]
    )
    assert shop.record["recoveries"][0]["action"] == "rollback"
    if not step:
        assert done["chart"]["recovery"]["to"] == 1
        assert shop.revisions[-2:] == [(3, "superseded"), (4, "deployed")]


def test_a_kill_after_a_failure_keeps_the_newer_approval(shop: Shop) -> None:
    """The retry of a failed upgrade was approved for that failed release."""
    shop.deploy()
    shop.install = dataclasses.replace(shop.install, values={"mode": "x"})
    shop.fault("upgrade", "applied", "fail")
    first = shop.run()["plan_hash"]
    refused("chart-upgrade-failed", lambda: shop.run(approve=first))
    shop.set(faults=[])
    approved = shop.run()["plan_hash"]
    assert approved != first
    shop.fault("upgrade", "applied", "die")
    refused("chart-upgrade-failed", lambda: shop.run(approve=approved))
    refused("env-plan-changed", lambda: shop.run(approve=first))
    assert shop.run(approve=approved)["state"] == "ready"
    assert shop.live["ConfigMap/settings"]["data"]["mode"] == "x"


def test_a_rollback_killed_by_itself_is_recovered(shop: Shop) -> None:
    shop.deploy()
    shop.install = dataclasses.replace(shop.install, values={"mode": "x"})
    approved = shop.run()["plan_hash"]
    shop.fault("upgrade", "applied", "die")
    refused("chart-upgrade-failed", lambda: shop.run(approve=approved))
    shop.fault("rollback", "pending", "die")
    refused("chart-rollback-failed", lambda: shop.run(approve=approved))
    assert shop.revisions[-1] == (3, "pending-rollback")
    assert shop.run(approve=approved)["state"] == "ready"
    assert shop.live["ConfigMap/settings"]["data"]["mode"] == "x"


def test_a_pending_first_install_is_removed_only_with_an_approval(shop: Shop) -> None:
    shop.policy = ApprovalPolicy()
    shop.bundle = bundle(*OBJECTS, claim())
    approved = shop.run()["plan_hash"]
    shop.fault("upgrade", "applied", "die")
    refused("chart-upgrade-failed", lambda: shop.run(approve=approved))
    assert shop.revisions == [(1, "pending-install")]
    refused("env-plan-changed", lambda: shop.run(approve=approved))
    body = shop.run(approve_if_policy=True)
    assert body["reason"] == "approval-policy-exceeded"
    assert changes(body) == [
        "delete HelmRelease/shop",
        "replace ConfigMap/settings",
        "replace PersistentVolumeClaim/data",
        "replace Secret/generated",
        "replace Deployment/web",
    ]
    assert "uninstall" not in shop.writes
    done = shop.run(approve=body["plan_hash"])
    assert done["state"] == "ready"
    assert shop.writes[-2:] == ["uninstall", "upgrade"]
    assert shop.revisions == [(1, "deployed")]
    assert done["chart"]["recovery"]["action"] == "uninstall"
    assert shop.record["recoveries"][-1]["action"] == "uninstall"


def test_an_uninstall_that_was_killed_is_finished(shop: Shop) -> None:
    approved = shop.run()["plan_hash"]
    shop.fault("upgrade", "applied", "die")
    refused("chart-upgrade-failed", lambda: shop.run(approve=approved))
    approved = shop.run()["plan_hash"]
    shop.fault("uninstall", "pending", "die")
    refused("chart-rollback-failed", lambda: shop.run(approve=approved))
    assert shop.revisions == [(1, "uninstalling")]
    assert shop.deploy()["state"] == "ready"


@pytest.mark.parametrize("revision", [1, 2])
def test_somebody_elses_pending_release_is_busy(shop: Shop, revision: int) -> None:
    if revision == 2:
        shop.deploy()
    state = shop.state
    rows = state["releases"].setdefault("shop-client/shop", [])
    status = "pending-install" if revision == 1 else "pending-upgrade"
    rows.append({"revision": revision, "status": status, "chart": "shop-1.0.0", "objects": []})  # fmt: skip
    shop.state = state
    before = shop.writes
    error = refused("chart-release-busy", shop.run)
    command = "helm uninstall shop -n shop-client" if revision == 1 else "helm rollback shop 1 -n shop-client"  # fmt: skip
    assert command in str(error)
    assert shop.writes == before


def test_a_pending_revision_of_another_chart_is_not_ours(shop: Shop) -> None:
    """The run was killed before Helm wrote; then a person used the number."""
    shop.deploy()
    state = shop.state
    rows = state["releases"]["shop-client/shop"]
    rows.append({"revision": 2, "status": "pending-upgrade", "chart": "shop-9.9.9", "objects": []})  # fmt: skip
    shop.state = state
    record = shop.record
    record["writing"] = {"action": "upgrade", "revision": 2, "chart": "shop-1.0.0"}
    (shop.state_dir / "chart.json").write_text(json.dumps(record))
    refused("chart-release-busy", shop.run)


def _start(shop: Shop, approved: str) -> subprocess.Popen[str]:
    """The deploy in a process of its own, waiting inside a hanging helm."""
    process = subprocess.Popen(
        [sys.executable, "-m", "tests.unit.envs.chart_support", str(shop.root), approved],
        cwd=ROOT, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
    )  # fmt: skip
    hanging = Path(f"{shop.cluster_file}.hanging")
    deadline = time.monotonic() + 60
    while time.monotonic() < deadline and not (
        hanging.exists() and hanging.read_text()
    ):
        assert process.poll() is None, process.communicate(timeout=30)
        time.sleep(0.02)
    return process


def _gone(pid: int) -> bool:
    deadline = time.monotonic() + 60
    while time.monotonic() < deadline:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return True
        time.sleep(0.05)
    return False


@pytest.mark.parametrize("name", ["SIGTERM", "SIGKILL"])
def test_helm_ends_with_the_run_and_the_next_one_goes_on(shop: Shop, name: str) -> None:
    shop.give_token()
    shop.deploy()
    # The same request the other process makes, on a changed release.
    state = shop.state
    state["releases"]["shop-client/shop"][0]["objects"][0]["data"]["mode"] = "before"
    shop.state = state
    (shop.state_dir / "chart.json").unlink()
    approved = shop.run()["plan_hash"]
    shop.fault("upgrade", "applied", "hang", mark=True)
    process = _start(shop, approved)
    helm = int(Path(f"{shop.cluster_file}.hanging").read_text())
    left = list((shop.root / "tmp").glob("piceli-chart-*"))
    assert len(left) == 1
    assert stat.S_IMODE(left[0].stat().st_mode) == 0o700
    process.send_signal(getattr(signal, name))
    process.communicate(timeout=60)
    assert process.returncode != 0
    assert _gone(helm)
    if name == "SIGTERM":
        assert process.returncode == -signal.SIGTERM  # its usual end
        assert list((shop.root / "tmp").iterdir()) == []
    else:
        assert list((shop.root / "tmp").iterdir()) == left  # nobody could
    # Helm marked its revision failed when it was ended: not a refusal of the
    # cluster, so the approval still covers the same upgrade.
    assert shop.revisions[-1] == (2, "failed")
    assert shop.run(approve=approved)["state"] == "ready"
    assert list((shop.root / "tmp").iterdir()) == []


# ----------------------------------------------------------- two and secrets


def test_two_releases_side_by_side(shop: Shop) -> None:
    other = Shop(shop.root, release="second")
    first = shop.deploy()
    second = other.deploy()
    assert first["plan_hash"] != second["plan_hash"]
    assert shop.revisions == other.revisions == [(1, "deployed")]
    other.fault("upgrade", "pending", "die")
    other.install = dataclasses.replace(other.install, values={"mode": "x"})
    refused("chart-upgrade-failed", other.deploy)
    assert shop.deploy()["result"]["stages"]["apply"] == "skipped"
    assert other.revisions[-1][1] == "pending-upgrade"
    assert other.deploy()["state"] == "ready"


def test_secret_values_are_nowhere(shop: Shop, capfd: Any) -> None:
    shop.give_token()
    seen: list[Any] = [shop.run(plan_only=True), shop.deploy()]
    assert shop.live["Secret/mail"]["data"]["key"] == TOKEN  # helm did get it
    for at in ("start", "applied"):
        shop.install = dataclasses.replace(shop.install, values={"mode": at})
        approved = shop.run()["plan_hash"]
        shop.fault("upgrade", at, "fail", message="cannot use $secret here")
        error = refused("chart-upgrade-failed", lambda a=approved: shop.run(approve=a))  # type: ignore[misc]
        assert "cannot use [REDACTED]" in str(error)
        seen += [str(error), error.details, repr(error)]
    generated = shop.live["Secret/generated"]["data"]["key"]
    captured = capfd.readouterr()
    seen += [shop.lines, shop.events, shop.calls, captured.out, captured.err]
    texts = [json.dumps(seen, default=str)]
    for path in shop.root.rglob("*"):
        # The fake cluster holds the release, as Helm's own Secret does.
        if path.is_file() and path != shop.cluster_file:
            texts.append(path.read_text(errors="replace"))
    hidden = [
        TOKEN,
        encoded(TOKEN),
        json.dumps(TOKEN)[1:-1],
        generated,
        base64.b64decode(generated).decode(),
    ]
    for text in texts:
        for value in hidden:
            assert value not in text
    assert list((shop.root / "tmp").iterdir()) == []
    record = shop.record["deployed"]["inputs"]["secrets"]
    assert record == [
        {"name": "shop-values", "uid": "uid-1", "resource_version": "7",
         "keys": {"smtp-password": "smtp.pass"}}
    ]  # fmt: skip


def test_a_very_short_secret_withholds_helms_message(shop: Shop) -> None:
    shop.give_token(token="abc")
    approved = shop.run()["plan_hash"]
    shop.fault("upgrade", "start", "fail", message="cannot use $secret here")
    error = refused("chart-upgrade-failed", lambda: shop.run(approve=approved))
    assert "withheld" in str(error) and "abc" not in str(error)


def test_helm_gets_a_minimal_environment(shop: Shop, monkeypatch: Any) -> None:
    monkeypatch.setenv("KUBECONFIG", "/somewhere/else")
    monkeypatch.setenv("HELM_KUBETOKEN", "ambient")
    monkeypatch.setenv("AWS_PROFILE", "ambient")
    shop.run()
    # macOS adds __CF_USER_TEXT_ENCODING to every process.
    names = {n for c in shop.calls for n in c["env"] if not n.startswith("__")}
    assert names <= {
        "PATH", "LANG", "LC_CTYPE", "HOME", "HELM_CACHE_HOME", "HELM_CONFIG_HOME",
        "HELM_DATA_HOME", "HELM_DRIVER", "HELM_NO_PLUGINS",
    }  # fmt: skip
    for call in shop.calls:
        assert call["argv"][call["argv"].index("--kubeconfig") + 1] == str(
            shop.kubeconfig
        )
        assert call["env"]["HELM_CONFIG_HOME"].startswith(str(shop.root / "tmp"))


@pytest.mark.parametrize("missing", ["secret", "key", "text"])
def test_a_missing_values_secret_is_named(shop: Shop, missing: str) -> None:
    shop.give_token()
    if missing == "secret":
        shop.set(secrets={})
    elif missing == "key":
        shop.install = dataclasses.replace(
            shop.install, secret_values=(SecretValues("shop-values", {"other": "a.b"}),)
        )
    else:
        found = shop.state["secrets"]["shop-values"]
        found["data"]["smtp-password"] = base64.b64encode(b"\xff\xfe\x00").decode()
        shop.set(secrets={"shop-values": found})
    error = refused("chart-secret-missing", shop.run)
    assert "shop-values" in str(error)
    assert shop.calls == []


def test_left_overs_of_another_environment_are_not_touched(shop: Shop) -> None:
    other = shop.root / "tmp" / "piceli-chart-00000000-abcdefgh"
    other.mkdir()
    shop.run()
    assert list((shop.root / "tmp").iterdir()) == [other]
    other.rmdir()


# ------------------------------------------------------------- the contract


def test_chart_up_delegates(shop: Shop, monkeypatch: Any) -> None:
    closed = []
    shop.reader.close = lambda: closed.append(True)  # type: ignore[method-assign]
    monkeypatch.setattr(chart_run, "connect", lambda _request: shop.reader)
    body = chart.chart_up(shop.request(), plan_only=True)
    assert body["state"] == "planned"
    done = chart.chart_up(shop.request(), approve=body["plan_hash"], checks=lambda: {"passed": True})  # fmt: skip
    assert done["result"]["verification"] == {"passed": True}
    assert closed == [True, True]


def test_the_provider_reads_what_the_runner_needs() -> None:
    from piceli.testing import fake_cluster, manifest

    with fake_cluster() as running:
        cluster = chart_run.ProviderCluster(running.provider)
        assert cluster.secret("values") is None
        running.api.put({**manifest("Secret", "values"), "data": {"a": encoded(TOKEN)}})
        found = cluster.secret("values")
        assert found is not None and found.uid and found.resource_version
        assert found.data == {"a": encoded(TOKEN)}
        assert TOKEN not in repr(found) and encoded(TOKEN) not in repr(found)
        running.api.put(manifest("Deployment", "web"))
        live = cluster.get("apps/v1", "Deployment", "web", cluster=False)
        assert live is not None
        assert isinstance(cluster.ready(live), bool)
        assert cluster.diagnose(live, (), final=False) is None
        assert cluster.cluster_scoped("rbac.authorization.k8s.io/v1", "ClusterRole")
        assert cluster.cluster_scoped("apps/v1", "Deployment") is False
        assert cluster.cluster_scoped("example.org/v1", "Unknown") is None
