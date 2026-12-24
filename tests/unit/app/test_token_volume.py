"""``ServiceAccountTokenVolume``: a service account token for one container."""

from __future__ import annotations

import json
import textwrap
from pathlib import Path
from typing import Any

import pytest
import yaml
from pydantic import ValidationError
from typer.testing import CliRunner

from piceli import (
    App,
    Container,
    Mount,
    Rule,
    Security,
    ServiceAccountTokenVolume,
)
from piceli.k8s.cli import app as cli

PATH = "/var/run/secrets/kubernetes.io/serviceaccount"
NAME = "var-run-secrets-kubernetes-io-serviceaccount"
#: What Kubernetes' own admission mounts, in the form the API server stores.
PROJECTED = {
    "defaultMode": 420,
    "sources": [
        {"serviceAccountToken": {"path": "token", "expirationSeconds": 3600}},
        {
            "configMap": {
                "name": "kube-root-ca.crt",
                "items": [{"key": "ca.crt", "path": "ca.crt"}],
            }
        },
        {
            "downwardAPI": {
                "items": [
                    {
                        "path": "namespace",
                        "fieldRef": {
                            "apiVersion": "v1",
                            "fieldPath": "metadata.namespace",
                        },
                    }
                ]
            }
        },
    ],
}
MOUNT = {"name": NAME, "mountPath": PATH, "readOnly": True}


def test_the_volume_renders_token_ca_and_namespace() -> None:
    volume = ServiceAccountTokenVolume()
    assert volume.volume_name(PATH) == NAME
    assert volume.source() == {"projected": PROJECTED}
    custom = ServiceAccountTokenVolume(
        expiration_seconds=600, audience="vault", name="vault-token"
    )
    assert custom.volume_name(PATH) == "vault-token"
    assert custom.source()["projected"]["sources"][0] == {
        "serviceAccountToken": {
            "path": "token",
            "expirationSeconds": 600,
            "audience": "vault",
        }
    }


@pytest.mark.parametrize(
    "options",
    [
        {"expiration_seconds": 599},
        {"expiration_seconds": 0},
        {"expiration_seconds": 2**32 + 1},
        {"audience": ""},
        {"default_mode": 0o400},
    ],
    ids=["below-minimum", "zero", "above-maximum", "empty-audience", "unknown"],
)
def test_invalid_options_are_refused(options: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        ServiceAccountTokenVolume(**options)


def test_a_sub_path_is_refused_because_it_never_refreshes() -> None:
    with pytest.raises(ValidationError, match="the token would expire"):
        Mount(ServiceAccountTokenVolume(), sub_path="token")
    assert Mount(ServiceAccountTokenVolume(), read_only=True).read_only


@pytest.mark.parametrize("kind", ["deployment", "stateful_set", "daemon_set"])
def test_only_the_containers_that_name_it_get_a_token(kind: str) -> None:
    app = App("shop")
    account = app.service_account(
        "watcher", rules=[Rule(resources=("pods",), verbs=("get",))]
    )
    token = {PATH: ServiceAccountTokenVolume()}
    getattr(app, kind)(
        "web",
        image="w:1",
        service_account=account,
        automount_token=False,
        security=Security.restricted(user=10001),
        init=[Container(name="setup", image="s:1", volumes=token)],
        sidecars=[Container(name="watcher", image="s:1", volumes=token)],
    )
    (pod,) = [
        resource.manifest["spec"]["template"]["spec"]
        for component in app.render("shop").components
        for resource in component.resources
        if "template" in resource.manifest.get("spec", {})
    ]
    assert pod["automountServiceAccountToken"] is False
    assert pod["serviceAccountName"] == "watcher"
    assert pod["volumes"] == [{"name": NAME, "projected": PROJECTED}]
    web, watcher = pod["containers"]
    assert "volumeMounts" not in web
    assert watcher["volumeMounts"] == [MOUNT]
    assert pod["initContainers"][0]["volumeMounts"] == [MOUNT]


def test_the_main_container_can_mount_it() -> None:
    app = App("shop")
    web = app.deployment(
        "web",
        image="w:1",
        automount_token=False,
        volumes={PATH: ServiceAccountTokenVolume()},
    )
    pod = web.pod_spec(None)
    assert pod["containers"][0]["volumeMounts"] == [MOUNT]


# ----------------------------------------------------------------- bundles

MODULE = """
from piceli import (App, Container, HelmChart, Pipeline, PodDefaults, Resources,
                    Rule, Security, ServiceAccountTokenVolume, Target)

IMAGE = "registry.example/shop/web@sha256:" + "c" * 64
app = App("shop", pod_defaults=PodDefaults(security=Security.restricted(
    user=10001, read_only_root_filesystem=True)))
resources = Resources(cpu="10m", memory="16Mi", cpu_limit="100m", memory_limit="32Mi")
account = app.service_account(
    "watcher", rules=[Rule(resources=("pods",), verbs=("get",))])
token = {"/var/run/secrets/kubernetes.io/serviceaccount": ServiceAccountTokenVolume()}
app.stateful_set(
    "web", image=IMAGE, resources=resources, service_account=account,
    automount_token=False,
    init=[Container(name="setup", image=IMAGE, resources=resources, volumes=token)],
    sidecars=[Container(name="watcher", image=IMAGE, resources=resources,
                        volumes=token)],
)
pipeline = Pipeline(app, Target.profile("client", namespace="shop"))
chart = HelmChart(pipeline)
"""


@pytest.mark.parametrize("target", ["pipeline", "chart"], ids=["kustomize", "helm"])
def test_a_bundle_keeps_the_volume_and_passes_the_safety_gate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, target: str
) -> None:
    module = tmp_path / "token_app.py"
    module.write_text(textwrap.dedent(MODULE))
    out = tmp_path / "out"
    monkeypatch.chdir(tmp_path)
    helm = ["--helm"] if target == "chart" else []
    result = CliRunner().invoke(
        cli, ["bundle", f"{module}:{target}", *helm, "--out", str(out)]
    )
    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout)["state"] == "written"
    (text,) = [path.read_text() for path in out.rglob("*statefulset*web*.yaml")]
    # The volume holds no chart expression: its lines are the plain manifest.
    lines = [line for line in text.splitlines() if "{{" not in line]
    start = next(i for i, line in enumerate(lines) if line.strip() == "volumes:")
    indent = len(lines[start]) - len(lines[start].lstrip())
    block = [lines[start]]
    for line in lines[start + 1 :]:
        depth = len(line) - len(line.lstrip())
        if depth < indent or (depth == indent and not line.lstrip().startswith("-")):
            break
        block.append(line)
    volumes = yaml.safe_load("\n".join(block))["volumes"]
    assert volumes == [{"name": NAME, "projected": PROJECTED}]
    assert text.count(f"mountPath: {PATH}") == 2
    assert "automountServiceAccountToken: false" in text
