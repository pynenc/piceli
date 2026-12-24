"""Acceptance: a workload declared ``expect_ready=False`` never fails a run.

The shop pipeline of ``test_deploy_pipeline`` plus ``fault``, a Deployment
whose image does not exist. The fake API reports ``fault`` as not ready with
a pod in ``ImagePullBackOff``; ``readiness_seconds`` is long, so a run that
waited for it would not end within the asserted time.
"""

from __future__ import annotations

import json
import sys
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import jsonschema
import pytest
from typer.testing import CliRunner

from piceli.k8s.cli import app as cli
from piceli.k8s.ops.expect_ready import EXPECT_READY_ANNOTATION
from tests.acceptance import fake_api
from tests.acceptance.test_deploy_pipeline import deploy
from tests.acceptance.test_mcp_loop import SHOP, agent  # noqa: F401
from tests.acceptance.test_release_cli import release_env  # noqa: F401
from tests.acceptance.test_run_summaries import summary_of

NO_IMAGE = "registry.example/none@sha256:" + "0" * 64
FAULT = f'app.deployment("fault", image="{NO_IMAGE}"%s)\n'
STATUS_SCHEMA = json.loads(
    (
        Path(__file__).resolve().parents[2]
        / "docs"
        / "schemas"
        / "piceli-status-v1.schema.json"
    ).read_text()
)


def _declare(tmp_path: Path, extra: str = ", expect_ready=False") -> None:
    """(Re)declare ``fault`` with ``extra`` arguments."""
    path = tmp_path / "app.py"
    lines = [
        line
        for line in path.read_text().splitlines(keepends=True)
        if '"fault"' not in line
    ]
    at = next(i for i, line in enumerate(lines) if '"web", image=' in line)
    path.write_text("".join([*lines[: at + 1], FAULT % extra, *lines[at + 1 :]]))
    for name in [name for name in sys.modules if name.startswith("_piceli_render_")]:
        del sys.modules[name]  # each command is a process of its own


def _broken(api: Any, *names: str) -> None:
    """``names`` never become ready (their pods cannot pull their image); every
    other workload does."""
    original = api._readiness

    def readiness(value: dict[str, Any]) -> None:
        api.ready = value["metadata"]["name"] not in names
        original(value)
        api.ready = False  # the fake API makes failing pods only while it is

    api._readiness = readiness
    api.ready = False
    for name in names:
        api.fail_pods(name, reason="ImagePullBackOff", exit_code=None, restarts=0)


@pytest.fixture
def broken(shop: Any) -> Iterator[tuple[Any, Path]]:
    api, tmp_path = shop
    path = tmp_path / "app.py"
    path.write_text(
        path.read_text().replace('"readiness_seconds": 1', '"readiness_seconds": 25')
    )
    _broken(api, "fault")
    yield api, tmp_path


def test_the_run_is_green_and_says_the_workload_is_not_ready(broken) -> None:
    api, tmp_path = broken
    _declare(tmp_path)
    code, events, result = deploy(tmp_path, "--plan", "--json")
    assert code == 0, result.output
    assert "expected not ready: Deployment/fault" in result.stderr
    assert events[-1]["stages"]["plan"]["preview"]["expected_not_ready"] == [
        {"kind": "Deployment", "name": "fault"}
    ]

    started = time.monotonic()
    code, events, result = deploy(tmp_path, "--auto-approve", "--json")
    assert code == 0, result.output
    assert time.monotonic() - started < 15
    [found] = events[-1]["expected_not_ready"]
    assert (found["kind"], found["name"], found["ready"]) == (
        "Deployment",
        "fault",
        False,
    )
    assert "Deployment/fault: not ready at " in result.stderr
    # Applied, and the marker is an instruction, not part of the object.
    live = api.objects[("Deployment", "fault")]
    assert EXPECT_READY_ANNOTATION not in json.dumps(live)
    # Its pods are never read: no diagnosis.
    assert not any(item["path"].endswith("/pods") for item in api.requests)
    summary, markdown = summary_of(events[-1])
    assert summary["failure"] is None
    assert summary["expected_not_ready"] == [found]
    assert "#### Expected not ready" in markdown

    # A run with nothing to apply still says it, as the last execution saw it.
    code, events, result = deploy(tmp_path, "--auto-approve", "--json")
    assert code == 0, result.output
    assert events[-1]["stages"]["apply"] == "skipped"
    assert events[-1]["expected_not_ready"] == [found]


def test_without_the_marker_the_same_workload_fails_the_run(broken) -> None:
    _api, tmp_path = broken
    _declare(tmp_path, "")
    code, events, _ = deploy(tmp_path, "--auto-approve", "--json")
    assert code == 1
    assert events[-1]["reason"] == "pipeline-apply-crashloop"
    assert "expected_not_ready" not in events[-1]


def test_another_broken_workload_still_fails_and_is_the_only_cause(broken) -> None:
    api, tmp_path = broken
    _declare(tmp_path)
    del api._readiness
    _broken(api, "fault", "web")
    code, events, _ = deploy(tmp_path, "--auto-approve", "--json")
    assert code == 1
    assert events[-1]["reason"] == "pipeline-apply-crashloop"
    summary, _ = summary_of(events[-1])
    assert [cause["name"] for cause in summary["failure"]["causes"]] == ["web"]


def test_one_that_becomes_ready_is_shown_and_is_no_failure(shop) -> None:
    _api, tmp_path = shop
    _declare(tmp_path)
    code, events, result = deploy(tmp_path, "--auto-approve", "--json")
    assert code == 0, result.output
    assert events[-1]["expected_not_ready"][0]["ready"] is True
    assert "although it is declared expected not ready" in result.stderr


def test_the_marker_alone_writes_nothing_and_the_next_run_does_not_wait(shop) -> None:
    api, tmp_path = shop
    api.server_defaults = True
    _declare(tmp_path, "")
    code, events, result = deploy(tmp_path, "--auto-approve", "--json")
    assert code == 0, result.output
    first = events[-1]["release"]
    before = json.dumps(api.objects[("Deployment", "fault")]["spec"])
    version = api.objects[("Deployment", "fault")]["metadata"]["resourceVersion"]

    _declare(tmp_path)
    code, events, result = deploy(tmp_path, "--plan", "--json")
    assert code == 0, result.output
    stage = events[-1]["stages"]["plan"]
    assert set(stage["summary"]) == {"no-op"}
    assert stage["expected_not_ready"] == [{"kind": "Deployment", "name": "fault"}]
    code, events, result = deploy(tmp_path, "--auto-approve", "--json")
    assert code == 0, result.output
    # Another release (its record says not to wait), the same object.
    assert events[-1]["release"] != first
    assert events[-1]["stages"]["apply"] == "done"
    live = api.objects[("Deployment", "fault")]
    assert json.dumps(live["spec"]) == before
    assert live["metadata"]["resourceVersion"] == version

    # And back: the plan and its hash no longer name it.
    _declare(tmp_path, "")
    code, events, _ = deploy(tmp_path, "--plan", "--json")
    assert events[-1]["stages"]["plan"]["release"] == first
    assert "expected_not_ready" not in events[-1]["stages"]["plan"]


def test_status_is_up_and_names_it(broken, monkeypatch) -> None:
    monkeypatch.setitem(fake_api.TYPES, "pods", ("v1", "Pod", True))
    api, tmp_path = broken
    _declare(tmp_path)
    code, _, result = deploy(tmp_path, "--auto-approve", "--json")
    assert code == 0, result.output

    command = ["status", str(tmp_path / "app.py:pipeline")]

    def status() -> dict[str, Any]:
        document = json.loads(CliRunner().invoke(cli, [*command, "--json"]).stdout)
        jsonschema.validate(document, STATUS_SCHEMA)
        return dict(document)

    document = status()
    assert document["state"] == "up"
    fault = next(item for item in document["workloads"] if item["name"] == "fault")
    assert (fault["health"], fault["ready"]) == ("unavailable", False)
    assert fault["expected_not_ready"] is True
    text = CliRunner().invoke(cli, command).output
    assert "(declared expected not ready)" in text
    # Declared broken is not declared absent.
    del api.objects[("Deployment", "fault")]
    assert status()["state"] == "degraded"


def test_a_raw_manifest_takes_the_annotation_and_an_approver_reads_it(
    agent,  # noqa: F811
) -> None:
    mark = (
        f'metadata: {{name: web, annotations: {{{EXPECT_READY_ANNOTATION}: "false"}}}}'
    )
    text = SHOP.replace("metadata: {name: web}", mark)
    assert text != SHOP
    # No environment variable: its hidden value would make every plan a change.
    text = "\n".join(line for line in text.splitlines() if "env:" not in line)
    _broken(agent.api, "web")
    planned = agent.loop.plan(text)
    assert "Deployment/web is declared expected not ready" in agent.text(planned)
    agent.sign(planned)
    done = agent.loop.apply(planned["request"])
    assert done["state"] == "succeeded"
    assert done["execution"]["expected_not_ready"][0]["ready"] is False
    live = agent.api.objects[("Deployment", "web")]["metadata"]
    assert EXPECT_READY_ANNOTATION not in live["annotations"]
    again = agent.loop.plan(text.replace("mode: blue", "mode: green"))
    assert "Deployment/web (expected not ready)" in agent.text(again)


def test_a_rollback_does_not_wait_for_it_either(release_env) -> None:  # noqa: F811
    """A rollback plans from the stored release, which holds the mark."""
    api, tmp_path = release_env
    compose = tmp_path / "compose.py"
    mark = (
        f'meta("worker") | {{"annotations": {{"{EXPECT_READY_ANNOTATION}": "false"}}}}'
    )
    compose.write_text(compose.read_text().replace('meta("worker")', mark))
    _broken(api, "worker")
    spec = tmp_path / "release.toml"

    def release(*args: str) -> dict[str, Any]:
        result = CliRunner().invoke(cli, ["release", *args, "--spec", str(spec)])
        assert result.exit_code == 0, result.output
        return dict(json.loads(result.stdout))

    first = release("apply", "--auto-approve")["release"]
    spec.write_text(spec.read_text().replace('"blue"', '"green"'))
    assert release("apply", "--auto-approve")["release"] != first
    done = release("rollback", "previous", "--auto-approve")
    assert done["release"] == first
    assert done["execution"]["expected_not_ready"][0]["ready"] is False
    shown = CliRunner().invoke(cli, ["release", "status", "--spec", str(spec)])
    assert "Deployment/worker: not ready at " in shown.stderr
