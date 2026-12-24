"""Acceptance: import a kubectl-made namespace, deploy the module, re-plan.

The fake API server (``piceli.testing``) stands in for the cluster. The
generated module (0.130.0: a complete ``Pipeline``) is planned and applied with
``piceli deploy`` exactly as it was written. When the images are pinned by
digest, the adoption changes no content; an image named only by a tag gets the
digest that runs, and the plan says that the pods are replaced once. A second
plan changes nothing.
"""

from __future__ import annotations

import base64
import copy
import json
from pathlib import Path
from typing import Any

from typer.testing import CliRunner

from piceli.importing.clean import scrub, strip_defaults
from piceli.k8s.cli import app as cli
from piceli.k8s.ops.plan import manifest_contains
from piceli.testing import TARGET, FakeAPI, fake_cluster

NS = TARGET.namespace
DIGEST = "sha256:" + "4" * 64
PASSWORD = base64.b64encode(b"kept-across-the-import").decode()


def _stack(image: str) -> list[dict[str, Any]]:
    meta = lambda name, **extra: {"name": name, "namespace": NS, **extra}  # noqa: E731
    return [
        {
            "apiVersion": "v1",
            "kind": "ConfigMap",
            "metadata": meta("settings"),
            "data": {"mode": "fast"},
        },
        {
            "apiVersion": "v1",
            "kind": "Secret",
            "metadata": meta("cache-auth"),
            "type": "Opaque",
            "data": {"password": PASSWORD},
        },
        {
            "apiVersion": "v1",
            "kind": "PersistentVolumeClaim",
            "metadata": meta("cache-data"),
            "spec": {
                "accessModes": ["ReadWriteOnce"],
                "resources": {"requests": {"storage": "1Gi"}},
            },
        },
        {
            "apiVersion": "apps/v1",
            "kind": "Deployment",
            "metadata": meta("cache", labels={"app": "cache"}),
            "spec": {
                "replicas": 1,
                "selector": {"matchLabels": {"app": "cache"}},
                "template": {
                    "metadata": {"labels": {"app": "cache"}},
                    "spec": {
                        "containers": [
                            {
                                "name": "redis",
                                "image": image,
                                "ports": [{"containerPort": 6379}],
                                "env": [
                                    {
                                        "name": "MODE",
                                        "valueFrom": {
                                            "configMapKeyRef": {
                                                "name": "settings",
                                                "key": "mode",
                                            }
                                        },
                                    },
                                    {
                                        "name": "PASSWORD",
                                        "valueFrom": {
                                            "secretKeyRef": {
                                                "name": "cache-auth",
                                                "key": "password",
                                            }
                                        },
                                    },
                                ],
                                "securityContext": {"runAsNonRoot": True},
                                "volumeMounts": [
                                    {"name": "data", "mountPath": "/data"}
                                ],
                            }
                        ],
                        "volumes": [
                            {
                                "name": "data",
                                "persistentVolumeClaim": {"claimName": "cache-data"},
                            }
                        ],
                    },
                },
            },
        },
        {
            "apiVersion": "v1",
            "kind": "Service",
            "metadata": meta("cache", labels={"app": "cache"}),
            "spec": {
                "ports": [{"port": 6379, "targetPort": 6379}],
                "selector": {"app": "cache"},
            },
        },
        {
            "apiVersion": "networking.k8s.io/v1",
            "kind": "NetworkPolicy",
            "metadata": meta("cache-ingress"),
            "spec": {
                "podSelector": {"matchLabels": {"app": "cache"}},
                "policyTypes": ["Ingress"],
                "ingress": [{"ports": [{"port": 6379, "protocol": "TCP"}]}],
            },
        },
        {
            "apiVersion": "v1",
            "kind": "Pod",
            "metadata": meta("cache-5d9c7-abcde", labels={"app": "cache"}),
            "spec": {"containers": [{"name": "redis", "image": image}]},
            "status": {
                "containerStatuses": [
                    {
                        "name": "redis",
                        "imageID": f"docker.io/library/redis@{DIGEST}",
                    }
                ]
            },
        },
    ]


def _seed(api: FakeAPI, image: str) -> None:
    api.field_ownership = True
    for item in _stack(image):
        content = {k: v for k, v in item.items() if k not in {"apiVersion", "kind"}}
        stored = api.put(item, managers=[("kubectl-create", "Update", content)])
        if item["kind"] == "Pod":  # put() replaces status for known kinds only
            api.objects[("Pod", item["metadata"]["name"])]["status"] = item["status"]
        assert stored


def _content(api: FakeAPI) -> dict[tuple[str, str], Any]:
    result = {}
    for (kind, name), value in api.objects.items():
        if kind in {"Namespace", "Pod"}:
            continue
        clean = scrub(value)
        clean["metadata"].pop("annotations", None)
        if kind == "Secret":
            clean["data"] = copy.deepcopy(value["data"])
        result[(kind, name)] = strip_defaults(clean)
    return result


def _import(cluster: Any, tmp_path: Path) -> dict[str, Any]:
    cluster.kubeconfig(tmp_path / "kubeconfig")
    result = CliRunner().invoke(
        cli,
        ["import", "live", "--kubeconfig", str(tmp_path / "kubeconfig"),
         "--context", "fake", "--namespace", NS, "--transport", "loopback-http",
         "--name", "shop", "--out", str(tmp_path / "app.py")],
    )  # fmt: skip
    assert result.exit_code == 0, result.output
    assert {request["method"] for request in cluster.api.requests} == {"GET"}
    assert PASSWORD not in (tmp_path / "app.py").read_text()
    summary: dict[str, Any] = json.loads(result.stdout)
    return summary


def _deploy(tmp_path: Path, *args: str) -> tuple[dict[str, Any], str]:
    result = CliRunner().invoke(
        cli, ["deploy", f"{tmp_path / 'app.py'}:pipeline", *args, "--json"]
    )
    assert result.exit_code == 0, result.output
    final: dict[str, Any] = json.loads(result.stdout.splitlines()[-1])
    return final, result.stderr


def _operations(final: dict[str, Any]) -> dict[str, str]:
    return {
        f"{item['kind']}/{item['name']}": item["operation"]
        for item in final["stages"]["plan"]["changes"]
    }


ADOPTED = {
    "ConfigMap/settings": "adopt",
    "Secret/cache-auth": "adopt",
    "Deployment/cache": "adopt",
    "Service/cache": "adopt",
    "NetworkPolicy/cache-ingress": "adopt",
}


def test_the_generated_pipeline_adopts_the_namespace_and_changes_nothing(
    tmp_path: Path,
) -> None:
    with fake_cluster() as cluster:
        _seed(cluster.api, f"redis:7.2@{DIGEST}")
        before = _content(cluster.api)
        summary = _import(cluster, tmp_path)
        assert set(summary["adopt"]) == set(ADOPTED)

        planned, said = _deploy(tmp_path, "--plan")
        assert _operations(planned) == ADOPTED
        assert "replaces its pods" not in said
        _deploy(tmp_path, "--approve", planned["combined_hash"])
        assert _content(cluster.api) == before  # adoption changed no content

        # With or without the list: nothing is left to adopt.
        again, _ = _deploy(tmp_path, "--plan")
        assert _operations(again) == {}

        # every rendered field is exactly what the cluster holds
        for (kind, name), value in before.items():
            live = cluster.api.objects[(kind, name)]
            if kind in {"Secret", "PersistentVolumeClaim"}:
                continue
            assert manifest_contains(
                live, {k: v for k, v in value.items() if k != "metadata"}
            )


def test_a_tag_is_pinned_and_the_plan_says_the_pods_are_replaced(
    tmp_path: Path,
) -> None:
    with fake_cluster() as cluster:
        _seed(cluster.api, "redis:7.2")
        summary = _import(cluster, tmp_path)
        assert summary["images"][0]["module_image"] == f"redis:7.2@{DIGEST}"
        planned, said = _deploy(tmp_path, "--plan")
        assert _operations(planned) == ADOPTED
        assert "adopting Deployment/cache replaces its pods once" in said
        assert "image redis:7.2\n" in said and f"-> redis:7.2@{DIGEST}" in said
        assert planned["stages"]["plan"]["replaces_pods"] == [
            {
                "kind": "Deployment",
                "name": "cache",
                "changes": [
                    {
                        "path": "/spec/template/spec/containers/0/image",
                        "before": "redis:7.2",
                        "after": f"redis:7.2@{DIGEST}",
                    }
                ],
            }
        ]


def test_without_the_list_the_refusal_prints_it_whole(tmp_path: Path) -> None:
    with fake_cluster() as cluster:
        _seed(cluster.api, f"redis:7.2@{DIGEST}")
        _import(cluster, tmp_path)
        app = tmp_path / "app.py"
        source = app.read_text()
        start = source.index("    adopt=[")
        end = source.index("    ],\n", start) + len("    ],\n")
        app.write_text(source[:start] + source[end:])
        result = CliRunner().invoke(cli, ["deploy", f"{app}:pipeline", "--plan"])
        assert result.exit_code == 2, result.output
        assert "add this to the Pipeline:\n" in result.stderr
        shown = result.stderr[result.stderr.index("    adopt=[") :]
        assert shown[: shown.index("    ],\n") + 7].count('",\n') == len(ADOPTED)
        assert "Pipeline(adopt=" not in result.stderr  # not one per object
