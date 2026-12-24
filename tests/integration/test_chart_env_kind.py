"""Opt-in: the chart runner (``piceli.envs.chart_up``) with the real ``helm``.

Runs only when the variables name a disposable cluster, for example::

    kind create cluster --name piceli-it --kubeconfig /tmp/it.kubeconfig
    PICELI_KIND_KUBECONFIG=/tmp/it.kubeconfig PICELI_KIND_CONTEXT=kind-piceli-it \\
      uv run pytest tests/integration/test_chart_env_kind.py

It needs ``kubectl`` and ``helm`` on ``PATH`` and network access for one
pinned public image. The test never reads the ambient kubeconfig. Every deploy
uses a ServiceAccount with the rights the GitOps controller has in an
environment's namespace, and nothing cluster-wide but reading namespaces.

1. One release through its life: install, the same again (nothing runs),
   upgrade (the generated Secret keeps its value), an upgrade whose hook fails,
   and an upgrade killed with SIGKILL while Helm holds the release pending: the
   next run goes on with the approval already given.
2. Two releases in one namespace; one breaks and is rolled back, the other
   does not notice. A cluster-wide object is not possible with these rights.

The namespace, and everything in it, is removed afterwards.
"""

from __future__ import annotations

import base64
import json
import os
import shutil
import signal
import subprocess
import sys
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
import yaml
from kind_support import CONTEXT, KUBECONFIG, get, kubectl, requires_kind, wait_for

from piceli.bundle.helm import HelmBundle, HelmChart
from piceli.envs.chart import ChartInstall, ChartRequest, SecretValues, chart_up
from piceli.envs.model import EnvError

BUSYBOX = (
    "docker.io/library/busybox:1.37.0"
    "@sha256:bdf57e528e45e4433820e045b29b4597825a1c9e38353532d90a01445013f82e"
)
TOKEN = "token-made-by-the-client"
VALUES = {"mode": "a", "hook": "", "crash": False, "cluster": False, "token": ""}
TEMPLATE = """\
{{- $old := lookup "v1" "Secret" .Release.Namespace (printf "%s-generated" .Release.Name) }}
apiVersion: v1
kind: Secret
metadata: {name: "{{ .Release.Name }}-generated"}
data:
  key: {{ if $old }}{{ index $old.data "key" }}{{ else }}{{ randAlphaNum 32 | b64enc }}{{ end }}
---
apiVersion: v1
kind: Secret
metadata: {name: "{{ .Release.Name }}-token"}
data: {token: "{{ .Values.token | b64enc }}"}
---
apiVersion: v1
kind: ConfigMap
metadata: {name: "{{ .Release.Name }}-settings"}
data: {mode: "{{ .Values.mode }}"}
---
apiVersion: apps/v1
kind: Deployment
metadata: {name: "{{ .Release.Name }}-web"}
spec:
  replicas: 1
  selector: {matchLabels: {app: "{{ .Release.Name }}-web"}}
  template:
    metadata: {labels: {app: "{{ .Release.Name }}-web"}}
    spec:
      terminationGracePeriodSeconds: 1
      containers:
        - name: web
          image: "@@IMAGE@@"
          command: ["sh", "-c", "{{ if .Values.crash }}exit 1{{ else }}sleep 3600{{ end }}"]
{{- if .Values.hook }}
---
apiVersion: batch/v1
kind: Job
metadata:
  name: "{{ .Release.Name }}-migrate"
  annotations: {helm.sh/hook: pre-upgrade}
spec:
  backoffLimit: 0
  template:
    spec:
      restartPolicy: Never
      terminationGracePeriodSeconds: 1
      containers:
        - name: migrate
          image: "@@IMAGE@@"
          command: ["sh", "-c", "{{ .Values.hook }}"]
{{- end }}
{{- if .Values.cluster }}
---
apiVersion: scheduling.k8s.io/v1
kind: PriorityClass
metadata: {name: "{{ .Release.Namespace }}-{{ .Release.Name }}"}
value: 1
{{- end }}
"""

pytestmark = [
    pytest.mark.integration,
    pytest.mark.timeout(900),
    requires_kind,
    pytest.mark.skipif(not shutil.which("helm"), reason="needs helm on PATH"),
]


def _bundle() -> HelmBundle:
    chart = {"apiVersion": "v2", "name": "shop", "version": "1.0.0"}
    return HelmBundle(
        name="shop",
        version="1.0.0",
        app_version="1.0.0",
        files={
            "Chart.yaml": yaml.safe_dump(chart).encode(),
            "values.yaml": yaml.safe_dump(VALUES).encode(),
            "templates/all.yaml": TEMPLATE.replace("@@IMAGE@@", BUSYBOX).encode(),
        },
        settings={},
        inputs={},
        toggles=(),
        required=(),
        cluster_objects=(),
        claims=False,
    )


def _request(root: Path, namespace: str, release: str, **options: Any) -> ChartRequest:
    values = {k: v for k, v in options.items() if k in VALUES}
    declared = {k: v for k, v in options.items() if k not in VALUES}
    return ChartRequest(
        app="shop",
        env=release,
        namespace=namespace,
        install=ChartInstall(
            HelmChart("shop"),
            release,
            values=values,
            secret_values=(SecretValues("shop-values", {"token": "token"}),),
            timeout="4m",
            **declared,
        ),
        bundle=_bundle(),
        images={"web": BUSYBOX},
        kubeconfig=root / "kubeconfig",
        context="shop",
        state_dir=root / f"state-{release}",
    )


@pytest.fixture
def access(tmp_path: Path, kind_namespace: str) -> Iterator[str]:
    """A kubeconfig with the controller's own rights: its deployer role in the
    namespace, and reading namespaces (the cluster's identity)."""
    from piceli.gitops.install import DEPLOYER_RULES

    name = f"deployer-{kind_namespace}"
    rbac = "rbac.authorization.k8s.io"
    subject = {
        "kind": "ServiceAccount", "name": "deployer", "namespace": kind_namespace,
    }  # fmt: skip
    reads = {"apiGroups": [""], "resources": ["namespaces"], "verbs": ["get"]}
    objects: list[dict[str, Any]] = []
    for scope, rules in (("", DEPLOYER_RULES), ("Cluster", (reads,))):
        metadata = {"name": name} | ({} if scope else {"namespace": kind_namespace})
        kind = {"apiVersion": f"{rbac}/v1", "metadata": metadata}
        role = {"apiGroup": rbac, "kind": f"{scope}Role", "name": name}
        objects += [
            {**kind, "kind": f"{scope}Role", "rules": list(rules)},
            {
                **kind, "kind": f"{scope}RoleBinding",
                "roleRef": role, "subjects": [subject],
            },
        ]  # fmt: skip
    rights = tmp_path / "rights.yaml"
    rights.write_text(yaml.safe_dump_all(objects))
    kubectl("create", "serviceaccount", "deployer", namespace=kind_namespace)
    try:
        kubectl("apply", "-f", str(rights))
        yield _kubeconfig(tmp_path, kind_namespace)
    finally:
        kubectl("delete", "clusterrolebinding,clusterrole", name, "--ignore-not-found")


def _kubeconfig(tmp_path: Path, kind_namespace: str) -> str:
    kubectl(
        "create", "secret", "generic", "shop-values", f"--from-literal=token={TOKEN}",
        namespace=kind_namespace,
    )  # fmt: skip
    token = kubectl(
        "create", "token", "deployer", "--duration=1h", namespace=kind_namespace
    ).strip()
    source = yaml.safe_load(Path(KUBECONFIG).read_text())
    context = next(c["context"] for c in source["contexts"] if c["name"] == CONTEXT)
    cluster = next(
        c["cluster"] for c in source["clusters"] if c["name"] == context["cluster"]
    )
    document = {
        "apiVersion": "v1",
        "kind": "Config",
        "current-context": "shop",
        "clusters": [{"name": "shop", "cluster": cluster}],
        "users": [{"name": "shop", "user": {"token": token}}],
        "contexts": [
            {
                "name": "shop",
                "context": {
                    "cluster": "shop", "user": "shop", "namespace": kind_namespace,
                },
            }
        ],
    }  # fmt: skip
    path = tmp_path / "kubeconfig"
    path.touch(mode=0o600)
    path.write_text(yaml.safe_dump(document))
    return kind_namespace


def _deploy(request: ChartRequest) -> dict[str, Any]:
    planned = chart_up(request)
    assert planned["state"] == "approval-required"
    return chart_up(request, approve=planned["plan_hash"])


def _failure(request: ChartRequest) -> EnvError:
    with pytest.raises(EnvError) as caught:
        _deploy(request)
    return caught.value


def _statuses(namespace: str, release: str) -> list[tuple[int, str]]:
    """Revision and status of each of Helm's release Secrets."""
    found = json.loads(
        kubectl(
            "get", "secret", "-l", f"owner=helm,name={release}", "-o", "json",
            namespace=namespace,
        )
    )  # fmt: skip
    labels = [item["metadata"]["labels"] for item in found["items"]]
    return sorted((int(item["version"]), item["status"]) for item in labels)


def _mode(namespace: str, release: str) -> str:
    return str(get("configmap", f"{release}-settings", namespace)["data"]["mode"])


def test_a_release_through_its_life(tmp_path: Path, access: str) -> None:
    namespace = access

    def request(**values: Any) -> ChartRequest:
        return _request(tmp_path, namespace, "one", **values)

    def generated() -> str:
        return str(get("secret", "one-generated", namespace)["data"]["key"])

    done = _deploy(request(mode="a"))
    assert (done["state"], done["chart"]["revision"]) == ("ready", 1)
    token = get("secret", "one-token", namespace)["data"]["token"]
    assert base64.b64decode(token).decode() == TOKEN
    first = generated()

    again = _deploy(request(mode="a"))
    assert again["result"]["stages"]["apply"] == "skipped"
    assert _statuses(namespace, "one") == [(1, "deployed")]

    assert _deploy(request(mode="b"))["chart"]["revision"] == 2
    assert _mode(namespace, "one") == "b"
    assert generated() == first, "the upgrade changed the generated Secret"

    error = _failure(request(mode="c", hook="exit 1"))
    assert error.code == "chart-upgrade-failed", error
    assert _statuses(namespace, "one")[-2:] == [(2, "deployed"), (3, "failed")]
    assert _mode(namespace, "one") == "b"

    # Killed while the hook runs: Helm holds the release pending.
    values = {"mode": "d", "hook": "sleep 25"}
    approved = chart_up(request(**values))["plan_hash"]
    arguments = json.dumps([str(tmp_path), namespace, "one", values, approved])
    process = subprocess.Popen(
        [sys.executable, __file__, arguments],
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
    )  # fmt: skip
    record = tmp_path / "state-one" / "chart.json"
    try:
        wait_for(
            lambda: (
                process.poll() is not None
                or _statuses(namespace, "one")[-1] == (4, "pending-upgrade")
            ),
            message="helm holds the release pending",
        )
        assert process.poll() is None, process.communicate(timeout=60)[0]
        helm = json.loads(record.read_text())["writing"]["process"]["pid"]
        os.killpg(helm, signal.SIGKILL)  # Helm first: it cannot mark it failed
    finally:
        process.kill()
        process.communicate(timeout=60)
    assert _statuses(namespace, "one")[-1] == (4, "pending-upgrade")

    done = chart_up(request(**values), approve=approved)
    assert done["state"] == "ready"
    assert done["chart"]["recovery"]["action"] == "rollback"
    assert _statuses(namespace, "one")[-1] == (6, "deployed")
    assert _mode(namespace, "one") == "d"
    assert generated() == first
    for text in (record.read_text(), json.dumps(done)):
        assert TOKEN not in text and token not in text and first not in text


def test_two_releases_and_namespace_rights_only(tmp_path: Path, access: str) -> None:
    namespace = access

    def request(release: str, **options: Any) -> ChartRequest:
        return _request(tmp_path, namespace, release, **options)

    assert _deploy(request("one", mode="a"))["state"] == "ready"
    assert _deploy(request("two", mode="a"))["state"] == "ready"

    error = _failure(request("two", mode="b", crash=True, rollback_on_failure=True))
    assert error.code == "chart-not-ready", error
    assert error.details["rollback"] == {
        "state": "ready", "revision": 1, "new_revision": 3,
    }  # fmt: skip
    assert _mode(namespace, "two") == "a"
    assert _statuses(namespace, "one") == [(1, "deployed")]
    again = _deploy(request("one", mode="a"))
    assert again["result"]["stages"]["apply"] == "skipped"

    error = _failure(request("one", mode="a", cluster=True))
    assert error.code == "chart-cluster-scope", error
    error = _failure(
        request("one", mode="a", cluster=True, allow_cluster=("PriorityClass",))
    )
    # Helm says so while it plans or when it writes, by its version.
    assert error.code in {"chart-plan-failed", "chart-upgrade-failed"}, error
    assert "forbidden" in str(error)


if __name__ == "__main__":  # the deploy the first test kills
    _root, _namespace, _release, _values, _approved = json.loads(sys.argv[1])
    chart_up(_request(Path(_root), _namespace, _release, **_values), approve=_approved)
