"""0.112.0: a pod's ``configmaps-digest`` covers only the ConfigMap keys it
reads, and a live value (``HelmValue(live=True)``) is in no digest.

One settings ConfigMap holds three keys, each read by one workload: ``web``
reads ``greeting`` and ``collector`` reads ``endpoint`` through environment
variables, and ``alerts`` mounts ``allow`` as a file. A value change rolls
only the workload that reads its key; a live value rolls none. A live value
read through ``env`` or a ``subPath`` mount is refused: the kubelet
refreshes only whole-volume mounts. The text tests read the files the
renderer writes; the ones that need ``helm`` skip without it (the CI job
``comparisons`` runs them).
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest
import yaml
from typer.testing import CliRunner

from piceli.k8s.cli import app as cli

ROOT = Path(__file__).resolve().parents[3]
HELM = shutil.which("helm")
REQUIRE = os.environ.get("PICELI_COMPARISONS") == "require"
WORKLOADS = ("web", "collector", "alerts")
#: How the digest expression reads the value ``alerts.allow``.
ALLOW = "($.Values.alerts | default dict).allow"

APP = """
from piceli import (App, ConfigVolume, HelmChart, HelmValue, Mount, Pipeline,
                    PodDefaults, Resources, Security, Target)

app = App("shop", pod_defaults=PodDefaults(security=Security.restricted(
    user=10001, read_only_root_filesystem=True)))
settings = app.config(
    "shop-settings",
    {"greeting": "hello", "endpoint": "otel:4317", "allow": "10.0.0.1"},
)
resources = Resources(cpu="10m", memory="16Mi", cpu_limit="100m", memory_limit="32Mi")


def image(name):
    return f"registry.example/shop/{name}@sha256:" + "d" * 64


app.deployment("web", image=image("web"), resources=resources,
               env={"GREETING": settings.key("greeting")})
app.deployment("collector", image=image("collector"), resources=resources,
               env={"ENDPOINT": settings.key("endpoint")})
app.deployment("alerts", image=image("alerts"), resources=resources,
               env=ALERTS_ENV, volumes=ALERTS_VOLUMES)
pipeline = Pipeline(app, Target.profile("client", namespace="shop"))
chart = HelmChart(
    pipeline,
    settings={"greeting": settings.key("greeting"),
              "endpoint": settings.key("endpoint")},
    values={"alerts.allow": HelmValue(
        "Addresses the alerts may reach",
        targets=[("ConfigMap/shop-settings", "/data/allow")],
        live=LIVE,
    )},
)
"""
#: ``alerts`` mounts only the key ``allow``, as a whole volume.
ITEMS = '{"/etc/alerts": ConfigVolume(settings, items={"allow": "allow"})}'


@pytest.fixture
def helm() -> str:
    if HELM is None:
        if REQUIRE:
            pytest.fail("PICELI_COMPARISONS=require but helm is not on PATH")
        pytest.skip("needs helm on PATH")
    return HELM


def _run(*args: str) -> Any:
    cwd = Path.cwd()
    os.chdir(ROOT)
    try:
        return CliRunner().invoke(cli, ["bundle", *args])
    finally:
        os.chdir(cwd)


def _module(
    tmp_path: Path, name: str, live: bool, volumes: str = ITEMS, env: str = "{}"
) -> str:
    module = tmp_path / f"{name}.py"
    module.write_text(
        APP.replace("ALERTS_ENV", env)
        .replace("ALERTS_VOLUMES", volumes)
        .replace("LIVE", str(live))
    )
    return f"{module}:chart"


def _write(tmp_path: Path, live: bool, name: str = "chart") -> Path:
    out = tmp_path / name
    result = _run(_module(tmp_path, name, live), "--helm", "--out", str(out))
    assert result.exit_code == 0, result.output
    return out


def _refused(tmp_path: Path, name: str, **change: str) -> str:
    out = tmp_path / name
    result = _run(_module(tmp_path, name, True, **change), "--helm", "--out", str(out))
    assert result.exit_code == 2, result.output
    body = json.loads(result.stdout)
    assert body["reason"] == "bundle-invalid", result.output
    assert not out.exists()
    return str(body["message"])


def _digest_line(out: Path, name: str) -> str:
    text = (out / "templates" / f"{name}_deployment.apps_shop_{name}.yaml").read_text()
    return next(line for line in text.splitlines() if "configmaps-digest" in line)


def _digests(helm: str, out: Path, *args: str) -> dict[str, str]:
    result = subprocess.run(
        [helm, "template", "shop", str(out), "-n", "shop", *args],
        capture_output=True,
        text=True,
        timeout=120,
        env={"PATH": os.environ["PATH"], "HOME": str(out.parent)},
    )
    assert result.returncode == 0, result.stderr
    objects = {
        (item["kind"], item["metadata"]["name"]): item
        for item in yaml.safe_load_all(result.stdout)
        if item
    }
    return {
        name: objects[("Deployment", name)]["spec"]["template"]["metadata"][
            "annotations"
        ]["piceli.io/configmaps-digest"]
        for name in WORKLOADS
    }


# ------------------------------------------------------------ one key each


def test_each_digest_reads_only_the_keys_its_pod_reads(tmp_path: Path) -> None:
    out = _write(tmp_path, live=False)
    web, collector, alerts = (_digest_line(out, name) for name in WORKLOADS)
    assert "$.Values.greeting" in web
    assert "$.Values.endpoint" not in web and ALLOW not in web
    assert "$.Values.endpoint" in collector
    assert "$.Values.greeting" not in collector and ALLOW not in collector
    assert ALLOW in alerts
    assert "$.Values.greeting" not in alerts and "$.Values.endpoint" not in alerts


def test_a_key_change_rolls_only_the_workload_that_reads_it(
    helm: str, tmp_path: Path
) -> None:
    out = _write(tmp_path, live=False)
    default = _digests(helm, out)
    greeting = _digests(helm, out, "--set", "greeting=hi")
    assert greeting["web"] != default["web"]
    assert {name: greeting[name] for name in ("collector", "alerts")} == {
        name: default[name] for name in ("collector", "alerts")
    }
    allow = _digests(helm, out, "--set", "alerts.allow=10.0.0.2")
    assert allow["alerts"] != default["alerts"]
    assert allow["web"] == default["web"]
    assert allow["collector"] == default["collector"]


# ------------------------------------------------------------ live values


def test_a_live_value_is_in_no_digest(tmp_path: Path) -> None:
    out = _write(tmp_path, live=True)
    for name in WORKLOADS:
        assert ALLOW not in _digest_line(out, name), name
    # The ConfigMap still carries the value.
    texts = [path.read_text() for path in (out / "templates").glob("*.yaml")]
    assert any("kind: ConfigMap" in text and ALLOW in text for text in texts)


def test_a_live_value_change_rolls_nothing(helm: str, tmp_path: Path) -> None:
    out = _write(tmp_path, live=True)
    default = _digests(helm, out)
    assert _digests(helm, out, "--set", "alerts.allow=10.0.0.2") == default


def test_a_live_value_says_it_applies_without_a_restart(tmp_path: Path) -> None:
    out = _write(tmp_path, live=True)
    schema = json.loads((out / "values.schema.json").read_text())
    description = schema["properties"]["alerts"]["properties"]["allow"]["description"]
    assert description == "Addresses the alerts may reach (applies without a restart)"
    assert (
        "# alerts.allow: Addresses the alerts may reach (applies without a restart)"
        in (out / "values.yaml").read_text()
    )
    assert "applies without a restart" in (out / "README.md").read_text()
    plain = _write(tmp_path, live=False, name="plain")
    assert "applies without a restart" not in (plain / "values.schema.json").read_text()


def test_a_live_value_read_through_env_is_refused(tmp_path: Path) -> None:
    message = _refused(tmp_path, "env", env='{"ALLOW": settings.key("allow")}')
    assert "alerts.allow" in message
    assert "Deployment/alerts" in message
    assert "configMapKeyRef" in message


def test_a_live_value_read_through_a_sub_path_is_refused(tmp_path: Path) -> None:
    volumes = '{"/etc/alerts/allow": Mount(ConfigVolume(settings), sub_path="allow")}'
    message = _refused(tmp_path, "sub_path", volumes=volumes)
    assert "alerts.allow" in message
    assert "Deployment/alerts" in message
    assert "subPath" in message


def test_a_live_value_mounted_as_a_whole_volume_is_accepted(tmp_path: Path) -> None:
    out = _write(tmp_path, live=True, name="whole")
    assert (out / "Chart.yaml").is_file()
    volumes = '{"/etc/alerts": ConfigVolume(settings)}'
    module = _module(tmp_path, "all_keys", True, volumes=volumes)
    result = _run(module, "--helm", "--out", str(tmp_path / "all_keys_chart"))
    assert result.exit_code == 0, result.output
    # A whole-ConfigMap read counts every key, but still not the live one.
    line = _digest_line(tmp_path / "all_keys_chart", "alerts")
    assert "$.Values.greeting" in line and "$.Values.endpoint" in line
    assert ALLOW not in line
