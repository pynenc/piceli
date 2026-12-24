"""A chart environment from the commit to Helm: the controller with the real
runner (``piceli.envs.chart_run``) and a fake ``helm`` program."""

from __future__ import annotations

import dataclasses
import json
import os
from pathlib import Path
from typing import Any

import pytest

from piceli.envs import chart_run
from piceli.envs.chart_rules import TMPDIR_ENV
from tests.unit.envs.chart_support import OBJECTS, Shop, bundle, encoded, secret
from tests.unit.infra.test_chart_env import _approve, _env, _runs, _world

TOKEN = "very-secret-token"


def _join(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, **options: Any) -> Any:
    found = _world(tmp_path, monkeypatch, **options)
    (tmp_path / "shop").mkdir()
    shop = Shop(tmp_path / "shop")
    monkeypatch.setenv(
        "PATH", f"{tmp_path / 'shop' / 'bin'}{os.pathsep}{os.environ['PATH']}"
    )
    memory = tmp_path / "memory"
    memory.mkdir()
    monkeypatch.setenv(TMPDIR_ENV, str(memory))
    data = {"token": encoded(TOKEN)}
    shop.set(
        secrets={"shop-values": {"uid": "u", "resource_version": "1", "data": data}}
    )

    def up(request: Any, **kwargs: Any) -> Any:
        # The fake helm renders a file of its own; the images make the chart differ.
        chart = bundle(*OBJECTS, secret("mail", "$values.smtpPassword"))
        images = json.dumps(sorted(request.images.items())).encode()
        chart = dataclasses.replace(chart, files={**chart.files, "images.json": images})
        own = dataclasses.replace(
            request, bundle=chart, kubeconfig=shop.kubeconfig, context="fake"
        )
        result = chart_run.run_chart(own, cluster=shop.reader, **kwargs)
        assert list(memory.iterdir()) == []  # nothing of a run stays
        return result

    monkeypatch.setattr("piceli.envs.chart.chart_up", up)
    return found, shop


def test_a_commit_is_planned_approved_installed_and_upgraded(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    found, _ = _join(tmp_path, monkeypatch)
    env = _env(found)
    assert env["state"] == "approval-required"
    env = _approve(found, env["plan_hash"])
    assert env["state"] == "deployed"
    assert env["chart"]["revision"] == 1
    found.worker.commit({"jobs/run.sh": "#!/bin/sh\necho v2\n"})
    env = _env(found)
    assert env["state"] == "approval-required"
    env = _approve(found, env["plan_hash"])
    assert env["state"] == "deployed"
    assert env["chart"]["revision"] == 2
    assert TOKEN not in str(env) + str(_runs(found))


def test_failures_are_told_apart(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    found, shop = _join(tmp_path, monkeypatch, extra="\n        auto_approve=True,")
    assert _env(found)["state"] == "deployed"
    found.api.commit({"README.md": "docs\n"})  # no image, no value changed
    assert _env(found)["last_action"] == "verified"

    found.checks.passed = False
    found.api.commit({"README.md": "more docs\n"})
    assert _env(found)["health"] == "degraded"  # nothing was applied
    found.worker.commit({"jobs/run.sh": "#!/bin/sh\necho v2\n"})
    assert _env(found)["reason"] == "pipeline-checks-failed"
    assert _runs(found)[0]["checks"]["results"]

    found.checks.passed = True
    shop.set(broken={"Deployment/web": "crash"})
    found.worker.commit({"jobs/run.sh": "#!/bin/sh\necho v3\n"})
    assert _env(found)["reason"] == "chart-not-ready"
