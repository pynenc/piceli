"""0.134.0: the controller installs the client's Helm chart on every deploy.

See :mod:`tests.unit.infra.chart_world` for what is real and what is a fake.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from typer.testing import CliRunner

from piceli.envs.model import EnvError
from piceli.gitops.canary import DryPorts, dry_run
from piceli.gitops.state import request, stop_request
from piceli.infra.chart_env import require_rights
from piceli.k8s.cli import app as cli
from piceli.services.composition_control import _environment
from piceli.services.composition_history import run as history_view
from tests.unit.infra.chart_world import INSTALL, files, world

ROOT = Path(__file__).resolve().parents[3]


def _world(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, **changes: str
) -> SimpleNamespace:
    return world(tmp_path, monkeypatch, files(**changes))


def _env(found: SimpleNamespace) -> dict[str, Any]:
    found.clock["now"] += 60.0
    status = found.controller.poll_once()
    return dict(status["envs"]["client"])


def _approve(found: SimpleNamespace, plan_hash: str) -> dict[str, Any]:
    found.channel.add_request(
        *request("approve", env="client", plan_hash=plan_hash, via="cli")
    )
    return _env(found)


def _runs(found: SimpleNamespace) -> list[dict[str, Any]]:
    return list(found.channel.read_history()["envs"]["client"]["runs"])


def test_a_push_builds_the_chart_asks_and_installs_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    found = _world(tmp_path, monkeypatch)
    env = _env(found)
    assert env["state"] == "approval-required", env
    assert env["pending_plan"]["changes_total"] == 1
    assert env["pending_plan"]["counts"] == {"create": 1}
    assert "chart" not in env  # nothing installed yet
    assert "client" not in found.ports.deployed  # never the pipeline's own objects
    env = _approve(found, env["plan_hash"])
    assert env["state"] == "deployed", env
    assert env["chart"]["release"] == "shop" and env["chart"]["revision"] == 1
    assert env["checks"]["state"] == "passed"
    asked = found.helm.requests[-1]
    assert (asked.app, asked.env, asked.namespace) == (
        "example",
        "client",
        "shop-client",
    )
    # The chart holds this deploy's digests, and a third-party image's copy.
    templates = b"".join(asked.bundle.files.values()).decode()
    for reference in asked.images.values():
        assert reference.rpartition("@")[2] in templates
    assert asked.context == "controller" and asked.kubeconfig.is_absolute()
    assert asked.state_dir.is_dir() and asked.state_dir.stat().st_mode & 0o77 == 0
    # The pipeline's checks, against the release in its own namespace.
    (context,) = found.checks.contexts
    assert (context.namespace, context.release) == ("shop-client", "shop")


def test_the_history_and_the_ui_contract_show_the_release(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    found = _world(tmp_path, monkeypatch)
    env = _approve(found, _env(found)["plan_hash"])
    newest, first = _runs(found)
    assert newest["chart"] == env["chart"] and newest["recorded_by"] == "controller"
    assert newest["plan"]["changes"][0]["name"] == "api"
    assert newest["checks"]["passed"] is True and newest["approved_by"]["via"] == "cli"
    assert first["state"] == "approval-required"
    seen = history_view(newest)
    assert seen is not None and seen["chart"] == env["chart"]
    assert _environment("client", env)["chart"] == env["chart"]
    main = found.controller.status()["envs"]["main"]
    assert "chart" not in main and "chart" not in _environment("main", main)
    assert all(
        "chart" not in item
        for item in found.channel.read_history()["envs"]["main"]["runs"]
    )
    # The commands say it too.
    state = str(tmp_path / "state")
    shown = CliRunner().invoke(cli, ["gitops", "show", newest["id"], "--state-dir", state])  # fmt: skip
    assert shown.exit_code == 0, shown.output
    assert "chart release shop revision 1, version 0.1.0" in shown.output
    status = CliRunner().invoke(cli, ["gitops", "status", "--state-dir", state])
    assert "chart release shop revision 1" in status.output
    # Two runs side by side, without a Piceli release to name.
    found.worker.commit({"jobs/run.sh": "#!/bin/sh\necho v2\n"})
    _approve(found, _env(found)["plan_hash"])
    compared = CliRunner().invoke(cli, ["gitops", "compare", "client", "--state-dir", state])  # fmt: skip
    assert compared.exit_code == 0, compared.output
    assert "images changed: worker" in compared.output


def test_the_same_images_only_run_the_checks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    found = _world(tmp_path, monkeypatch, extra="\n        auto_approve=True,")
    _env(found)
    found.api.commit({"README.md": "docs\n"})  # no image reads it
    env = _env(found)
    assert env["state"] == "deployed" and env["last_action"] == "verified"
    assert env["verification"]["trigger"] == "new-revision"
    assert env["chart"]["revision"] == 1 and len(found.checks.contexts) == 2
    # Failing checks on a release nothing changed: degraded, not failed.
    found.checks.passed = False
    found.api.commit({"README.md": "more docs\n"})
    env = _env(found)
    assert env["state"] == "deployed" and env["health"] == "degraded", env
    run = _runs(found)[0]
    assert run["state"] == "degraded" and run["checks"]["results"]


def test_the_policy_and_a_stale_approval(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    found = _world(tmp_path, monkeypatch, extra="\n        auto_approve=True,")
    env = _env(found)
    assert env["state"] == "deployed", env
    assert found.helm.calls[-1] == {
        "approve": None,
        "policy": True,
        "plan_only": False,
        "checks": True,
    }


def test_an_approval_of_another_plan_is_planned_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    found = _world(tmp_path, monkeypatch)
    waiting = _env(found)["plan_hash"]
    found.helm.revision = 4  # somebody upgraded the release meanwhile
    env = _approve(found, waiting)
    assert env["state"] == "approval-required" and env["plan_hash"] != waiting


def test_failed_checks_after_an_upgrade_fail_the_deploy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    found = _world(tmp_path, monkeypatch, extra="\n        auto_approve=True,")
    found.checks.passed = False
    env = _env(found)
    assert env["state"] in {"failed", "retrying"}, env
    assert env["reason"] == "pipeline-checks-failed"
    assert env["checks"]["state"] == "failed" and env["failed_stage"] == "apply"
    run = _runs(found)[0]
    assert run["checks"]["passed"] is False and run["chart"]["release"] == "shop"


def test_a_failed_upgrade_keeps_the_running_release_in_the_status(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    found = _world(tmp_path, monkeypatch, extra="\n        auto_approve=True,")
    _env(found)
    found.helm.error = EnvError("chart-check-unknown", "a runner error", failed=True)
    found.worker.commit({"jobs/run.sh": "#!/bin/sh\necho v2\n"})
    env = _env(found)
    assert env["state"] in {"failed", "retrying"}
    assert env["reason"] == "chart-check-unknown" and env["chart"]["revision"] == 1


def test_a_check_of_an_object_the_chart_does_not_install_is_rejected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    install = INSTALL.replace(
        'values={"mode": "client"}', 'values={"cacheEnabled": False}'
    )
    app = '\nfrom piceli.checks import HttpCheck\npipeline.checks = (HttpCheck(target="service/cache"),)\n'  # fmt: skip
    found = _world(tmp_path, monkeypatch, install=install, app=app)
    env = _env(found)
    assert env["reason"] == "chart-check-unknown", env
    assert not found.helm.requests  # before Helm
    # With the value on, the same check runs.
    found.infra.commit({"infra.py": files(app=app)["infra.py"]})
    assert _env(found)["state"] == "approval-required"


def test_stop_and_start_do_not_apply(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    found = _world(tmp_path, monkeypatch, extra="\n        auto_approve=True,")
    _env(found)
    found.channel.add_request(*stop_request("client", start=False, via="cli"))
    env = _env(found)
    assert env["state"] == "deployed" and found.ports.scaled == []
    status = found.controller.status()
    rules = {item["name"]: item for item in status["controller"]["environments"]}
    assert rules["client"]["chart"] == "shop" and "chart" not in rules["main"]


def test_an_environment_that_leaves_the_declaration_keeps_its_release(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tests.unit.infra.git_support import example_files
    from tests.unit.infra.test_pipeline_composition import EXAMPLE

    found = _world(tmp_path, monkeypatch, extra="\n        auto_approve=True,")
    _env(found)
    calls = len(found.helm.calls)
    found.infra.commit({"infra.py": example_files(EXAMPLE / "infra")["infra.py"]})
    found.controller.poll_once()
    assert len(found.helm.calls) == calls and found.ports.scaled == []


def test_the_canary_only_plans_the_chart(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    found = _world(tmp_path, monkeypatch)
    body = dry_run(
        found.controller,
        DryPorts(found.ports, lambda *_a, **_k: {"plan_hash": "sha256:" + "1" * 64}),
    )
    assert body["envs"]["client"]["state"] == "ok", body
    assert [call["plan_only"] for call in found.helm.calls] == [True]


SCRIPT = """
import hashlib, sys
from pathlib import Path
from piceli.infra.chart_env import build
from piceli.infra.composition import load_composition
env = load_composition("infra.py", Path(sys.argv[1])).environment("client")
refs = {n: f"registry.example:5000/example/{n}@sha256:{'a' * 64}" for n in ("api", "worker")}
print(hashlib.sha256(build(env.chart, refs, {}).chart.archive()).hexdigest())
"""


def test_the_chart_is_the_same_bytes_in_every_process(tmp_path: Path) -> None:
    for name, content in files().items():
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content if isinstance(content, bytes) else content.encode())
    digests = {
        subprocess.run(
            [sys.executable, "-c", SCRIPT, str(tmp_path)],
            env={**os.environ, "PYTHONHASHSEED": seed, "PYTHONPATH": str(ROOT)},
            capture_output=True,
            text=True,
            check=True,
        ).stdout.strip()
        for seed in ("1", "2", "77")
    }
    assert len(digests) == 1 and len(digests.pop()) == 64


class Reviews:
    """The API's answers to SelfSubjectAccessReviews."""

    def __init__(self, denied: set[tuple[str, str]], after: int = 10**6) -> None:
        self.denied, self.after, self.asked = denied, after, 0

    def call(self, path: str, method: str, body: Any) -> dict[str, Any]:
        assert path.endswith("/selfsubjectaccessreviews") and method == "POST"
        self.asked += 1
        want = body["spec"]["resourceAttributes"]
        denied = (want["resource"], want["verb"]) in self.denied
        return {"status": {"allowed": not denied or self.asked > self.after}}


def test_a_missing_right_names_the_kind_and_the_option() -> None:
    api = Reviews({("priorityclasses", "create"), ("priorityclasses", "delete")})
    with pytest.raises(EnvError) as raised:
        require_rights(api, ("PriorityClass", "StorageClass"), sleep=lambda _s: None)
    assert raised.value.code == "chart-right-missing"
    assert "PriorityClass (create, delete)" in str(raised.value)
    assert "--chart-cluster-kinds" in str(raised.value)
    assert "StorageClass" not in str(raised.value)
    with pytest.raises(EnvError, match="--cluster-rbac"):
        require_rights(
            Reviews({("clusterroles", "escalate")}), ("ClusterRole",), sleep=lambda _s: None
        )  # fmt: skip
    # A role widened a moment ago: asked again, then allowed.
    require_rights(
        Reviews({("priorityclasses", "create")}, after=7),
        ("PriorityClass",),
        sleep=lambda _s: None,
    )


def test_the_rights_are_asked_before_helm(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from contextlib import nullcontext

    install = INSTALL.replace(
        'release="shop",', 'release="shop",\n            allow_cluster=("PriorityClass",),'
    )  # fmt: skip
    found = _world(tmp_path, monkeypatch, install=install)
    api = Reviews({("priorityclasses", "create")})
    monkeypatch.setattr(
        "piceli.gitops.install.connect", lambda *_a, **_k: nullcontext(api)
    )
    monkeypatch.setattr("piceli.infra.chart_env.time.sleep", lambda _s: None)
    monkeypatch.setattr(
        require_rights, "__kwdefaults__", {"attempts": 2, "sleep": lambda _s: None}
    )
    env = _env(found)
    assert env["reason"] == "chart-right-missing" and not found.helm.requests
    assert json.dumps(env).count("chart-right-missing") >= 1
