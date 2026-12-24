"""0.134.0: ``piceli gitops enable`` for a composition that installs charts.

Against the in-process fake API: the version check, the cluster-wide kinds as
the owner's option, the memory-backed directory, and ``env stop``. The image
file's pinned Helm is checked here too.
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

from piceli.envs.chart_rules import CLUSTER_KIND_VERBS, TMPDIR, TMPDIR_ENV
from piceli.gitops.install import NAME, live_chart_kinds, render_foundation
from piceli.k8s.cli import app
from piceli.testing import FakeAPI, fake_cluster, write_kubeconfig
from tests.unit.infra.chart_world import INSTALL, files

ROOT = Path(__file__).resolve().parents[2]
PINNED = "@sha256:" + "a" * 64
IMAGE = "registry.example.org/piceli-controller" + PINNED
KINDS = INSTALL.replace(
    'release="shop",',
    'release="shop",\n            allow_cluster=("PriorityClass", "ClusterRole"),',
)


@pytest.fixture
def cluster(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Iterator[tuple[FakeAPI, Path]]:
    monkeypatch.chdir(tmp_path)
    api = FakeAPI(namespace="piceli-system")
    with fake_cluster(api) as running:
        yield api, write_kubeconfig(running.url, tmp_path / "kubeconfig")


def _write(content: dict[str, Any]) -> None:
    for name, text in content.items():
        path = Path(name)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(text if isinstance(text, bytes) else text.encode())


def _enable(kubeconfig: Path, *extra: str, image: str = IMAGE) -> Any:
    return CliRunner().invoke(
        app,
        [
            "gitops", "enable", "infra.py",
            "--repo", "https://git.example.org/infra.git",
            "--image", image,
            "--kubeconfig", str(kubeconfig), "--context", "fake",
            "--transport", "loopback-http", *extra,
        ],
    )  # fmt: skip


def _install(api: FakeAPI, kubeconfig: Path, *extra: str, image: str = IMAGE) -> None:
    planned = _enable(kubeconfig, *extra, image=image)
    assert planned.exit_code == 3, planned.output
    plan_hash = json.loads(planned.stdout)["plan_hash"]
    done = _enable(kubeconfig, *extra, "--approve", plan_hash, image=image)
    assert done.exit_code == 0, done.output


def _pod(api: FakeAPI) -> dict[str, Any]:
    return dict(api.objects[("Deployment", NAME)]["spec"]["template"]["spec"])


def test_the_kinds_of_allow_cluster_are_the_owners_option(
    cluster: tuple[FakeAPI, Path],
) -> None:
    api, kubeconfig = cluster
    _write(files(install=KINDS))
    planned = _enable(kubeconfig)
    assert "a chart may create PriorityClass" in planned.stderr
    assert "pass --chart-cluster-kinds" in planned.stderr
    assert "pass --cluster-rbac" in planned.stderr
    _install(api, kubeconfig)
    role = api.objects[("ClusterRole", NAME)]
    assert live_chart_kinds(role) == ()
    before = list(role["rules"])
    _install(api, kubeconfig, "--chart-cluster-kinds")
    role = api.objects[("ClusterRole", NAME)]
    # Exactly the declared kind; ClusterRole stays with --cluster-rbac.
    assert role["rules"] == [
        *before,
        {
            "apiGroups": ["scheduling.k8s.io"],
            "resources": ["priorityclasses"],
            "verbs": list(CLUSTER_KIND_VERBS),
        },
    ]
    assert live_chart_kinds(role) == ("PriorityClass",)
    planned = _enable(kubeconfig, "--chart-cluster-kinds", "--cluster-rbac")
    assert "a chart may create" not in planned.stderr
    assert "--chart-cluster-kinds" in json.loads(planned.stdout)["approve_command"]


def test_the_runners_files_are_in_memory_only_with_a_chart(
    cluster: tuple[FakeAPI, Path],
) -> None:
    api, kubeconfig = cluster
    _write(files())
    _install(api, kubeconfig)
    pod = _pod(api)
    assert {"name": "chart", "emptyDir": {"medium": "Memory", "sizeLimit": "64Mi"}} in (
        pod["volumes"]
    )
    (container,) = pod["containers"]
    assert {"name": "chart", "mountPath": TMPDIR} in container["volumeMounts"]
    assert {"name": TMPDIR_ENV, "value": TMPDIR} in container["env"]
    # Without a chart the pod is what it was.
    from tests.unit.infra.git_support import example_files
    from tests.unit.infra.test_pipeline_composition import EXAMPLE

    _write(example_files(EXAMPLE / "infra"))
    _install(api, kubeconfig)
    pod = _pod(api)
    assert [item["name"] for item in pod["volumes"]] == ["config", "state", "tmp", "sops-age"]  # fmt: skip
    assert TMPDIR_ENV not in json.dumps(pod)


def test_a_role_without_kinds_is_unchanged() -> None:
    assert render_foundation("piceli-system") == render_foundation(
        "piceli-system", chart_kinds=()
    )


def test_a_controller_too_old_for_a_chart_is_rejected(
    cluster: tuple[FakeAPI, Path],
) -> None:
    api, kubeconfig = cluster
    _write(files())
    old = _enable(
        kubeconfig, image="registry.example.org/piceli-controller:0.133.0" + PINNED
    )
    assert old.exit_code == 2
    assert json.loads(old.stdout)["reason"] == "chart-controller-too-old"
    new = "registry.example.org/piceli-controller:0.134.0" + PINNED
    assert _enable(kubeconfig, image=new).exit_code == 3
    # No tag: the same image already runs and its status says its version.
    _install(api, kubeconfig)
    status = {"schema": "piceli.gitops-status.v1", "controller": {"version": "0.133.0"}}
    api.put(
        {
            "apiVersion": "v1",
            "kind": "ConfigMap",
            "metadata": {"name": "piceli-gitops-status", "namespace": "piceli-system"},
            "data": {"status.json": json.dumps(status)},
        }
    )
    again = _enable(kubeconfig, "--poll", "5m")
    assert json.loads(again.stdout)["reason"] == "chart-controller-too-old"
    # Another image replaces the old controller: allowed.
    other = _enable(kubeconfig, image=IMAGE.replace("a" * 64, "b" * 64))
    assert other.exit_code == 3, other.output


def test_env_stop_is_rejected_for_a_chart_environment(
    cluster: tuple[FakeAPI, Path],
) -> None:
    _write(files())
    stopped = CliRunner().invoke(
        app, ["env", "stop", "client", "--cluster", "infra.py:cluster"]
    )
    assert stopped.exit_code == 2
    assert json.loads(stopped.stdout)["reason"] == "gitops-env-stop-unsupported"


def test_the_option_is_for_a_composition(cluster: tuple[FakeAPI, Path]) -> None:
    _, kubeconfig = cluster
    result = CliRunner().invoke(
        app,
        [
            "gitops", "enable", "app.py:pipeline", "--chart-cluster-kinds",
            "--repo", "https://git.example.org/app.git", "--image", IMAGE,
            "--kubeconfig", str(kubeconfig), "--context", "fake",
        ],
    )  # fmt: skip
    assert json.loads(result.stdout)["reason"] == "gitops-config-invalid"


def test_the_controller_image_pins_the_helm_ci_tests_with() -> None:
    dockerfile = (ROOT / "images" / "Dockerfile").read_text()
    controller = dockerfile.split("FROM controller AS builder")[0]
    ci = (ROOT / ".github" / "workflows" / "ci.yml").read_text()
    version = re.search(r"HELM_VERSION: v([0-9.]+)", ci)
    amd64 = re.search(r"HELM_SHA256: ([0-9a-f]{64})", ci)
    assert version is not None and amd64 is not None
    assert f"ARG HELM_VERSION={version[1]}\n" in controller
    assert f"ARG HELM_SHA256_AMD64={amd64[1]}\n" in controller
    assert re.search(r"ARG HELM_SHA256_ARM64=[0-9a-f]{64}\n", controller)
    check, install = (
        controller.index('echo "$sum  /tmp/helm.tgz" | sha256sum -c -'),
        controller.index("/usr/local/bin/helm"),
    )
    assert check < install
