"""``expect_ready=False``: how the marker reaches the engine, and what refuses it."""

from __future__ import annotations

import json
from typing import Any

import pytest

from piceli.app import App
from piceli.app.kinds import CronJob
from piceli.app.render import as_released
from piceli.envs.ops import _health
from piceli.gitops.controller import expected_fields
from piceli.gitops.ports import EnvOutcome, compact_plan
from piceli.k8s.ops.expect_ready import (
    EXPECT_READY_ANNOTATION,
    describe,
    take_expect_ready,
)
from piceli.k8s.ops.plan import (
    DeploymentComponent,
    DeploymentComposition,
    PlanAction,
    PlanOperation,
    ResourceIntent,
    ResourcePrecondition,
)

IMAGE = "registry.example/app@sha256:" + "a" * 64


def _app(**workload: Any) -> App:
    app = App("shop")
    config = app.config("settings", {"mode": "fast"})
    app.deployment("web", image=IMAGE, env={"MODE": config.key("mode")}, **workload)
    app.stateful_set("db", image=IMAGE, **workload)
    app.daemon_set("agent", image=IMAGE, **workload)
    app.job("seed", image=IMAGE, **workload)
    return app


def _resources(composition: DeploymentComposition) -> dict[str, ResourceIntent]:
    return {
        f"{item.ref.kind}/{item.ref.name}": item
        for component in composition.components
        for item in component.resources
    }


def _composition(manifest: dict[str, Any]) -> DeploymentComposition:
    return DeploymentComposition(
        (DeploymentComponent("app", (ResourceIntent.from_manifest(manifest),)),)
    )


def test_the_marker_moves_from_the_object_to_the_intent():
    plain = _resources(as_released(_app().render("shop")))
    marked = _resources(as_released(_app(expect_ready=False).render("shop")))
    assert {name for name, item in marked.items() if not item.expect_ready} == {
        "Deployment/web",
        "StatefulSet/db",
        "DaemonSet/agent",
        "Job/seed",
    }
    # Exactly the objects of an app without it: adding it replaces no pod.
    assert {k: v.manifest for k, v in marked.items()} == {
        k: v.manifest for k, v in plain.items()
    }


def test_the_plan_names_it_and_other_plans_keep_their_summary():
    def summary(intent: ResourceIntent) -> dict[str, Any]:
        return PlanAction(
            PlanOperation.CREATE, intent, (), ResourcePrecondition(must_not_exist=True)
        ).summary()

    plain = summary(_resources(as_released(_app().render("s")))["Deployment/web"])
    marked = summary(
        _resources(as_released(_app(expect_ready=False).render("s")))["Deployment/web"]
    )
    assert "expected_not_ready" not in plain
    assert marked == {**plain, "expected_not_ready": True}


def test_a_cron_job_is_refused():
    with pytest.raises(ValueError, match="never waits for a CronJob"):
        CronJob.model_validate(
            {
                "name": "report",
                "schedule": "@hourly",
                "containers": [{"name": "report", "image": IMAGE}],
                "expect_ready": False,
            }
        )


@pytest.mark.parametrize(
    ("manifest", "message"),
    [
        ({"apiVersion": "v1", "kind": "Service"}, "belongs on a Deployment"),
        ({"apiVersion": "batch/v1", "kind": "CronJob"}, "belongs on a Deployment"),
    ],
)
def test_the_annotation_is_refused_where_nothing_is_waited_for(manifest, message):
    metadata = {"name": "x", "annotations": {EXPECT_READY_ANNOTATION: "false"}}
    with pytest.raises(ValueError, match=message):
        take_expect_ready(_composition({**manifest, "metadata": metadata}))


def test_the_annotation_is_true_or_false():
    def taken(value: Any) -> ResourceIntent:
        metadata = {"name": "x", "annotations": {EXPECT_READY_ANNOTATION: value}}
        manifest = {"apiVersion": "apps/v1", "kind": "Deployment", "metadata": metadata}
        return _resources(take_expect_ready(_composition(manifest)))["Deployment/x"]

    assert taken("true").expect_ready is True
    assert taken("false").expect_ready is False
    assert EXPECT_READY_ANNOTATION not in json.dumps(taken("true").manifest)
    with pytest.raises(ValueError, match='must be "true" or "false"'):
        taken("no")


def test_a_line_never_calls_it_healthy():
    item = {"kind": "Deployment", "name": "web"}
    assert "not ready" in describe({**item, "ready": False, "at": "now"})
    assert "ready at now, although" in describe({**item, "ready": True, "at": "now"})
    assert "expected not ready" in describe(item)


def test_an_environment_is_as_healthy_as_its_other_workloads():
    def live(name: str, ready: int) -> dict[str, Any]:
        return {
            "kind": "Deployment",
            "metadata": {"name": name},
            "spec": {"replicas": 1},
            "status": {"readyReplicas": ready},
        }

    record = {"expected_not_ready": ["Deployment/fault"]}
    health, rows = _health(record, [live("web", 1), live("fault", 0)])
    assert health == "healthy"
    assert rows[0] == {
        "workload": "Deployment/fault",
        "replicas": 1,
        "ready": 0,
        "expected_not_ready": True,
    }
    assert _health({}, [live("web", 1), live("fault", 0)])[0] == "degraded"
    assert _health(record, [live("web", 0), live("fault", 0)])[0] == "degraded"
    # Nothing else runs: never healthy.
    assert _health(record, [live("fault", 0)])[0] == "degraded"


def test_the_controller_records_it_with_the_deploy():
    found = {"kind": "Deployment", "name": "fault", "ready": False, "at": "now"}
    outcome = EnvOutcome.from_result(
        {
            "state": "ready",
            "result": {"stages": {"apply": "done"}, "expected_not_ready": [found]},
        }
    )
    assert expected_fields({}, outcome) == {"expected_not_ready": [found]}
    plain = EnvOutcome.from_result({"state": "ready", "result": {}})
    assert expected_fields({}, plain) == {}
    # Declared before, not any more: cleared.
    assert expected_fields({"expected_not_ready": [found]}, plain) == {
        "expected_not_ready": []
    }


def test_the_plan_an_owner_approves_in_gitops_names_it():
    item = {"kind": "Deployment", "name": "fault"}
    stage = {"state": "planned", "changes": [], "expected_not_ready": [item]}
    result = {"deploy": {"stages": {"plan": stage}}}
    assert compact_plan(result)["expected_not_ready"] == [item]  # type: ignore[index]
    pending = {"state": "pending", "preview": {"expected_not_ready": [item]}}
    result = {"deploy": {"stages": {"plan": pending}}}
    assert compact_plan(result)["expected_not_ready"] == [item]  # type: ignore[index]
    assert "expected_not_ready" not in compact_plan({"deploy": {}})  # type: ignore[operator]


def test_an_app_without_the_marker_is_left_alone():
    composition = _app().render("shop")
    assert _resources(take_expect_ready(composition)) == _resources(composition)
