"""0.107.0: ``HelmChart(setting_objects=...)`` and ``HelmValue(objects=[...])``
render objects when the value is set.

The objects render under ``{{- if <value> }}`` (Go's truth: not empty), the
value may have no targets, and the other values and objects render as
before. The text tests read the files the renderer writes; the ones that
need ``helm`` skip without it (the CI job ``comparisons`` runs them).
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
TARGET = "tests/unit/bundle/helm_set_value_app.py:chart"
HELM = shutil.which("helm")
REQUIRE = os.environ.get("PICELI_COMPARISONS") == "require"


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


def _module(tmp_path: Path, change: str, name: str) -> str:
    """A chart module that changes the fixture's declaration."""
    module = tmp_path / f"{name}.py"
    module.write_text(
        "import dataclasses\n"
        "from piceli import HelmOptional, HelmToggle, HelmValue\n"
        "from tests.unit.bundle.helm_set_value_app import chart as base\n"
        f"chart = dataclasses.replace(base, {change})\n"
    )
    return f"{module}:chart"


def _write(tmp_path: Path, change: str | None = None, name: str = "chart") -> Path:
    out = tmp_path / name
    target = TARGET if change is None else _module(tmp_path, change, name)
    result = _run(target, "--helm", "--out", str(out), "--version", "1.0.0")
    assert result.exit_code == 0, result.output
    return out


def _refused(tmp_path: Path, change: str, name: str) -> str:
    result = _run(
        _module(tmp_path, change, name), "--helm", "--out", str(tmp_path / name)
    )
    assert result.exit_code == 2, result.output
    body = json.loads(result.stdout)
    assert body["reason"] == "bundle-invalid", result.output
    assert not (tmp_path / name).exists()
    return str(body["message"])


def _template_file(chart: Path, kind: str, name: str) -> str:
    found = [
        path
        for path in (chart / "templates").iterdir()
        if f"kind: {kind}" in path.read_text() and f"name: {name}\n" in path.read_text()
    ]
    assert len(found) == 1, [path.name for path in found]
    return found[0].read_text()


def _template(helm: str, chart: Path, *args: str) -> list[dict[str, Any]]:
    result = subprocess.run(
        [helm, "template", "shop", str(chart), "-n", "shop", *args],
        capture_output=True,
        text=True,
        timeout=120,
        env={"PATH": os.environ["PATH"], "HOME": str(chart.parent)},
    )
    assert result.returncode == 0, result.stderr
    return [doc for doc in yaml.safe_load_all(result.stdout) if doc]


def _names(documents: list[dict[str, Any]], kind: str) -> set[str]:
    return {doc["metadata"]["name"] for doc in documents if doc["kind"] == kind}


# ------------------------------------------------------------ the templates


def test_the_objects_render_under_the_value(tmp_path: Path) -> None:
    chart = _write(tmp_path)
    for name, value in (("shop-environment", "environment"), ("shop-region", "region")):
        body = _template_file(chart, "ConfigMap", name)
        assert f"{{{{- if $.Values.{value} }}}}" in body
        assert body.rstrip().endswith("{{- end }}")
    audit = _template_file(chart, "ConfigMap", "shop-audit")
    assert "{{- if (($.Values.audit | default dict).sinks) }}" in audit


def test_the_value_is_still_written_into_its_targets(tmp_path: Path) -> None:
    settings = _template_file(_write(tmp_path), "ConfigMap", "shop-settings")
    assert "$.Values.environment" in settings and "$.Values.region" in settings
    assert "{{- if" not in settings


def test_values_readme_and_schema_name_the_objects(tmp_path: Path) -> None:
    chart = _write(tmp_path)
    values = yaml.safe_load((chart / "values.yaml").read_text())
    assert values["environment"] == "" and values["region"] == ""
    assert values["audit"] == {"sinks": []}
    text = (chart / "values.yaml").read_text()
    for key in ("environment", "region", "audit"):
        assert f"(set installs ConfigMap/shop-{key})" in text
    readme = (chart / "README.md").read_text()
    assert (
        "- `environment`: The environment stamped (empty: not stamped); set (not "
        "empty) installs ConfigMap/shop-environment" in readme
    )
    assert "set (not empty) installs ConfigMap/shop-region" in readme
    schema = json.loads((chart / "values.schema.json").read_text())["properties"]
    assert schema["region"]["type"] == "string"
    assert schema["audit"]["properties"]["sinks"]["type"] == "array"


def test_a_toggle_may_patch_an_object_of_a_set_value(tmp_path: Path) -> None:
    change = (
        "toggles={'loud': HelmToggle('Loud', patches=[('ConfigMap/shop-environment', "
        "{'data': {'stamp.yaml': 'environment: loud'}})])}"
    )
    body = _template_file(_write(tmp_path, change, "patched"), "ConfigMap",
                          "shop-environment")  # fmt: skip
    assert body.index("{{- if $.Values.environment }}") < body.index(
        "{{- if $.Values.loud }}"
    )
    assert "environment: loud" in body and "environment: set" in body


# ------------------------------------------------------------ the refusals


def test_objects_need_a_string_or_list_value(tmp_path: Path) -> None:
    message = _refused(
        tmp_path,
        "values={'x.workers': HelmValue('x', default=2, "
        "objects=['ConfigMap/shop-audit'])}",
        "integer",
    )
    assert "x.workers" in message and "string or list" in message


def test_an_object_the_render_lacks_is_refused(tmp_path: Path) -> None:
    message = _refused(
        tmp_path,
        "values={'x.on': HelmValue('x', objects=['ConfigMap/missing'])}",
        "missing",
    )
    assert "value x.on names ConfigMap/missing" in message


def test_an_object_under_two_values_is_refused(tmp_path: Path) -> None:
    message = _refused(
        tmp_path,
        "optional={'audit.on': HelmOptional('x', objects=['ConfigMap/shop-audit'])}",
        "twice",
    )
    assert "ConfigMap/shop-audit is optional under two values" in message


def test_a_value_with_neither_targets_nor_objects_is_refused(tmp_path: Path) -> None:
    message = _refused(tmp_path, "values={'x.on': HelmValue('x')}", "empty")
    assert "at least one target" in message


def test_when_cannot_name_a_set_value(tmp_path: Path) -> None:
    message = _refused(
        tmp_path,
        "optional={'x.on': HelmOptional('x', objects=['ConfigMap/shop-settings'], "
        "when=['environment'])}",
        "when",
    )
    assert "environment" in message and "not toggles or optional" in message


def test_setting_objects_names_a_setting(tmp_path: Path) -> None:
    message = _refused(
        tmp_path, "setting_objects={'region': ['ConfigMap/shop-region']}", "notset"
    )
    assert "'region', which is not a setting" in message


def test_setting_objects_names_an_object(tmp_path: Path) -> None:
    message = _refused(tmp_path, "setting_objects={'environment': []}", "none")
    assert "setting_objects 'environment' names no object" in message


def test_without_objects_the_render_is_unchanged(tmp_path: Path) -> None:
    """The objects of a set value are the only difference."""
    change = (
        "setting_objects={}, values={'region': dataclasses.replace("
        "base.values['region'], objects=()), 'audit.sinks': dataclasses.replace("
        "base.values['audit.sinks'], targets=[('ConfigMap/shop-settings', "
        "'/data/region')], objects=())}"
    )
    plain = _write(tmp_path, change, "plain")
    body = _template_file(plain, "ConfigMap", "shop-environment")
    assert "{{- if" not in body


# ------------------------------------------------------------ with helm


def test_helm_renders_the_objects_only_when_set(tmp_path: Path, helm: str) -> None:
    chart = _write(tmp_path)
    plain = _names(_template(helm, chart), "ConfigMap")
    assert "shop-settings" in plain
    assert not {"shop-environment", "shop-region", "shop-audit"} & plain
    stamped = _names(_template(helm, chart, "--set", "environment=prod"), "ConfigMap")
    assert "shop-environment" in stamped and "shop-audit" not in stamped
    placed = _names(_template(helm, chart, "--set", "region=eu"), "ConfigMap")
    assert "shop-region" in placed and "shop-environment" not in placed
    audited = _names(_template(helm, chart, "--set", "audit.sinks={a}"), "ConfigMap")
    assert "shop-audit" in audited and "shop-environment" not in audited
