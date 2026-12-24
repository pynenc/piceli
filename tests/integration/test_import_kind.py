"""Opt-in: import a kubectl-made namespace from a disposable kind cluster.

Runs only when both variables name a disposable cluster and ``kubectl`` is on
``PATH``, for example::

    kind create cluster --name piceli-import --kubeconfig /tmp/import.kubeconfig
    PICELI_KIND_KUBECONFIG=/tmp/import.kubeconfig \\
    PICELI_KIND_CONTEXT=kind-piceli-import \\
      uv run pytest tests/integration/test_import_kind.py

Every ``kubectl`` call passes ``--kubeconfig`` and ``--context`` explicitly.
The test creates a unique namespace with a ConfigMap, a Secret, a
PersistentVolumeClaim and a Deployment (``kubectl create``) and a Service
(``kubectl expose``); imports it with ``piceli import live``; deploys the
generated file as it is with ``piceli deploy``; and checks that nothing
changed: no rollout (same pod template, ReplicaSets and pods), the same
cluster IP, the same data and Secret value, and every field the module
renders equals the live field. A second plan must hold no create, delete or
replace. A second test imports an image named only by a tag: the module has the
digest that runs, the plan says that the pods are replaced, and they are. (The Deployment's
``generation`` does move: the API server bumps it when annotations change,
and adoption writes the owner annotation.)
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import time
import uuid
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

from piceli.k8s.cli import app as cli
from piceli.k8s.ops.plan import manifest_contains

KUBECONFIG = os.environ.get("PICELI_KIND_KUBECONFIG", "")
CONTEXT = os.environ.get("PICELI_KIND_CONTEXT", "")

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(
        not (KUBECONFIG and CONTEXT and shutil.which("kubectl")),
        reason="set PICELI_KIND_KUBECONFIG and PICELI_KIND_CONTEXT; needs kubectl",
    ),
]

DIGEST = "sha256:65645c7bb6a0661892a8b03b89d0743208a18dd2f3f17a54ef4b76fb8e2f2a10"
TAG = "nginx:1.27-alpine"
OBJECTS = """
apiVersion: v1
kind: PersistentVolumeClaim
metadata: {name: web-data}
spec:
  accessModes: [ReadWriteOnce]
  resources: {requests: {storage: 64Mi}}
---
apiVersion: apps/v1
kind: Deployment
metadata:
  name: web
  labels: {app: web}
spec:
  replicas: 1
  selector: {matchLabels: {app: web}}
  template:
    metadata: {labels: {app: web}}
    spec:
      containers:
      - name: nginx
        image: IMAGE
        ports: [{containerPort: 80}]
        env:
        - name: GREETING
          valueFrom: {configMapKeyRef: {name: web-settings, key: greeting}}
        - name: TOKEN
          valueFrom: {secretKeyRef: {name: web-token, key: token}}
        readinessProbe:
          httpGet: {path: /, port: 80}
          periodSeconds: 2
        securityContext: {allowPrivilegeEscalation: false}
        volumeMounts: [{name: data, mountPath: /data}]
      volumes:
      - name: data
        persistentVolumeClaim: {claimName: web-data}
"""


def kubectl(*args: str, namespace: str | None = None, stdin: str = "") -> str:
    command = ["kubectl", "--kubeconfig", KUBECONFIG, "--context", CONTEXT]
    if namespace:
        command += ["--namespace", namespace]
    return subprocess.run(
        command + list(args),
        input=stdin,
        check=True,
        capture_output=True,
        text=True,
        timeout=300,
        env={
            "PATH": os.environ["PATH"],
            "HOME": os.environ.get("HOME", "/tmp"),
            "KUBECONFIG": KUBECONFIG,
        },
    ).stdout


@pytest.fixture
def namespace():
    name = "import-" + uuid.uuid4().hex[:8]
    kubectl("create", "namespace", name)
    try:
        yield name
    finally:
        kubectl("delete", "namespace", name, "--wait=false")


def _get(namespace: str, kind: str, name: str) -> dict[str, Any]:
    return json.loads(kubectl("get", kind, name, "-o", "json", namespace=namespace))


def _state(namespace: str) -> dict[str, Any]:
    deployment = _get(namespace, "deployment", "web")
    replica_sets = json.loads(
        kubectl(
            "get", "replicasets", "-l", "app=web", "-o", "json", namespace=namespace
        )
    )["items"]
    pods = json.loads(
        kubectl("get", "pods", "-l", "app=web", "-o", "json", namespace=namespace)
    )["items"]
    return {
        "spec": deployment["spec"],
        "pods": sorted(item["metadata"]["uid"] for item in pods),
        "replica_sets": sorted(item["metadata"]["name"] for item in replica_sets),
        "cluster_ip": _get(namespace, "service", "web")["spec"]["clusterIP"],
        "service_ports": _get(namespace, "service", "web")["spec"]["ports"],
        "config": _get(namespace, "configmap", "web-settings")["data"],
        "secret": _get(namespace, "secret", "web-token")["data"],
        "claim": _get(namespace, "pvc", "web-data")["spec"],
    }


def _fields_match(app: Path, namespace: str) -> None:
    """Every field the module renders equals the live field (secret data aside)."""
    rendered = CliRunner().invoke(
        cli, ["render", f"{app}:pipeline", "--format", "json"]
    )
    assert rendered.exit_code == 0, rendered.output
    for component in json.loads(rendered.stdout)["components"]:
        for resource in component["resources"]:
            desired = resource["manifest"]
            if desired["kind"] == "Secret":
                desired = {k: v for k, v in desired.items() if k != "data"}
            live = _get(namespace, desired["kind"], desired["metadata"]["name"])
            assert manifest_contains(live, desired), desired["metadata"]["name"]


def _deploy(app: Path, *args: str) -> tuple[dict[str, Any], str]:
    result = CliRunner().invoke(cli, ["deploy", f"{app}:pipeline", *args, "--json"])
    assert result.exit_code == 0, result.output
    return json.loads(result.stdout.splitlines()[-1]), result.stderr


def _operations(final: dict[str, Any]) -> dict[str, str]:
    return {
        f"{item['kind']}/{item['name']}": item["operation"]
        for item in final["stages"]["plan"]["changes"]
    }


def _make(namespace: str, image: str) -> None:
    kubectl(
        "create", "configmap", "web-settings", "--from-literal=greeting=hello",
        namespace=namespace,
    )  # fmt: skip
    kubectl(
        "create", "secret", "generic", "web-token", "--from-literal=token=kept-value",
        namespace=namespace,
    )  # fmt: skip
    objects = OBJECTS.replace("IMAGE", image)
    kubectl("create", "-f", "-", namespace=namespace, stdin=objects)
    kubectl(
        "expose", "deployment", "web", "--port", "8080", "--target-port", "80",
        namespace=namespace,
    )  # fmt: skip
    kubectl(
        "rollout", "status", "deployment/web", "--timeout=240s", namespace=namespace
    )


def _import(namespace: str, out: Path) -> dict[str, Any]:
    imported = CliRunner().invoke(
        cli,
        ["import", "live", "--kubeconfig", KUBECONFIG, "--context", CONTEXT,
         "--namespace", namespace, "--name", "web", "--out", str(out)],
    )  # fmt: skip
    assert imported.exit_code == 0, imported.output
    module = out.read_text()
    assert "kept-value" not in module and "a2VwdC12YWx1ZQ" not in module
    summary: dict[str, Any] = json.loads(imported.stdout)
    return summary


ADOPTED = {
    "ConfigMap/web-settings": "adopt",
    "Secret/web-token": "adopt",
    "Deployment/web": "adopt",
    "Service/web": "adopt",
}


def test_import_live_deploy_and_replan(namespace: str, tmp_path: Path) -> None:
    _make(namespace, f"{TAG}@{DIGEST}")
    out = tmp_path / "app.py"
    summary = _import(namespace, out)
    modes = {(item["kind"], item["name"]): item["as"] for item in summary["objects"]}
    assert modes == {
        ("ConfigMap", "web-settings"): "typed",
        ("Secret", "web-token"): "typed",
        ("Deployment", "web"): "typed",
        ("Service", "web"): "typed",
        ("PersistentVolumeClaim", "web-data"): "existing-claim",
    }
    before = _state(namespace)
    _fields_match(out, namespace)

    planned, said = _deploy(out, "--plan")
    assert _operations(planned) == ADOPTED
    assert "replaces its pods" not in said
    applied, _ = _deploy(out, "--approve", planned["combined_hash"])
    assert applied["state"] == "ready", applied
    time.sleep(2)
    assert _state(namespace) == before  # no rollout, same IP, same data and value
    _fields_match(out, namespace)

    again, _ = _deploy(out, "--plan")
    assert set(_operations(again).values()) <= {"apply"}, _operations(again)
    assert _state(namespace) == before


def test_a_tag_is_pinned_to_the_digest_that_runs(
    namespace: str, tmp_path: Path
) -> None:
    _make(namespace, TAG)
    out = tmp_path / "app.py"
    (image,) = _import(namespace, out)["images"]
    assert image["image"] == TAG
    assert image["module_image"].startswith(f"{TAG}@sha256:")
    before = _state(namespace)

    planned, said = _deploy(out, "--plan")
    assert _operations(planned) == ADOPTED
    assert "adopting Deployment/web replaces its pods once" in said
    applied, _ = _deploy(out, "--approve", planned["combined_hash"])
    assert applied["state"] == "ready", applied
    after = _state(namespace)
    assert len(after["replica_sets"]) == len(before["replica_sets"]) + 1
    assert after["cluster_ip"] == before["cluster_ip"]
    assert after["secret"] == before["secret"]
