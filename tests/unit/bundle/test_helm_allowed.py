"""0.107.0: allowed values (a schema ``enum``) for a setting and a ``HelmValue``.

``HelmChart(allowed={"mode": [...]})`` lists what a setting accepts and
``HelmValue(allowed=[...])`` what a value accepts. The schema carries
``"enum"``; ``values.yaml`` and the README list the values. The default must
be one of them; the list is not empty, has no repeats and holds the value's
own type. The text tests read the files the renderer writes; the ones that
need ``helm`` skip without it (the CI job ``comparisons`` runs them).
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path
from typing import Any

import jsonschema
import pytest
import yaml
from typer.testing import CliRunner

from piceli.k8s.cli import app as cli

ROOT = Path(__file__).resolve().parents[3]
TARGET = "tests/unit/bundle/helm_allowed_app.py:chart"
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
        "from piceli import HelmValue\n"
        "from tests.unit.bundle.helm_allowed_app import chart as base\n"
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


def _schema(chart: Path) -> dict[str, Any]:
    document = json.loads((chart / "values.schema.json").read_text())
    return document["properties"]  # type: ignore[no-any-return]


def _template(helm: str, chart: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [helm, "template", "shop", str(chart), "-n", "shop", *args],
        capture_output=True,
        text=True,
        timeout=120,
        env={"PATH": os.environ["PATH"], "HOME": str(chart.parent)},
    )


def _value(name: str, allowed: str, default: str, target: str = "level") -> str:
    """A ``values=`` change with one ``HelmValue`` of the fixture's ConfigMap."""
    return (
        f"values={{'x.{name}': HelmValue('x', default={default}, "
        f"allowed={allowed}, targets=[('ConfigMap/shop-settings', '/data/{target}')])}}"
    )


# ------------------------------------------------------------ the schema


def test_a_setting_carries_its_allowed_values_in_the_schema(tmp_path: Path) -> None:
    mode = _schema(_write(tmp_path))["mode"]
    assert mode["enum"] == ["every", "labelled", "off"]
    assert mode["type"] == "string"
    assert mode["description"] == "Which pods are tagged"


def test_a_value_carries_its_allowed_values_in_the_schema(tmp_path: Path) -> None:
    properties = _schema(_write(tmp_path))
    assert properties["log"]["properties"]["level"]["enum"] == ["debug", "info", "warn"]
    assert properties["log"]["properties"]["level"]["type"] == "string"
    assert properties["pool"]["properties"]["workers"]["enum"] == [1, 2, 4]
    assert properties["pool"]["properties"]["workers"]["type"] == "integer"
    assert properties["pool"]["properties"]["fast"]["enum"] == [False]
    assert properties["pool"]["properties"]["fast"]["type"] == "boolean"


def test_a_value_without_allowed_has_no_enum(tmp_path: Path) -> None:
    change = (
        "allowed={}, values={'x.free': HelmValue('x', default='a', "
        "targets=[('ConfigMap/shop-settings', '/data/level')])}"
    )
    properties = _schema(_write(tmp_path, change))
    assert "enum" not in properties["mode"]
    assert properties["mode"]["type"] == ["string", "number", "integer", "boolean"]
    assert "enum" not in properties["x"]["properties"]["free"]


def test_the_schema_rejects_a_typo_and_names_the_value(tmp_path: Path) -> None:
    """What Helm does with the schema, without Helm: ``mode=labeled`` fails."""
    document = json.loads((_write(tmp_path) / "values.schema.json").read_text())
    validator = jsonschema.Draft7Validator(document)
    assert not list(validator.iter_errors({"mode": "labelled"}))
    assert not list(validator.iter_errors({"pool": {"workers": 4}}))
    errors = list(validator.iter_errors({"mode": "labeled"}))
    assert [list(error.path) for error in errors] == [["mode"]]
    assert "labeled" in errors[0].message
    for bad in ({"log": {"level": "loud"}}, {"pool": {"workers": 3}},
                {"pool": {"fast": True}}):  # fmt: skip
        assert list(validator.iter_errors(bad)), bad


def test_values_and_readme_list_the_allowed_values(tmp_path: Path) -> None:
    chart = _write(tmp_path)
    values = (chart / "values.yaml").read_text()
    assert "# mode: Which pods are tagged (one of: every, labelled, off)" in values
    assert "# log.level: How much the app logs (one of: debug, info, warn)" in values
    assert "# pool.workers: Workers per pod (one of: 1, 2, 4)" in values
    assert "# pool.fast: Skip the checks (one of: false)" in values
    readme = (chart / "README.md").read_text()
    assert (
        "- `mode`: Which pods are tagged; one of `every`, `labelled`, `off`" in readme
    )
    assert (
        "- `log.level`: How much the app logs; one of `debug`, `info`, `warn`" in readme
    )
    assert "- `pool.workers`: Workers per pod; one of `1`, `2`, `4`" in readme


def test_the_default_values_are_unchanged(tmp_path: Path) -> None:
    chart = _write(tmp_path)
    values = yaml.safe_load((chart / "values.yaml").read_text())
    assert values["mode"] == "every"
    assert values["log"] == {"level": "info"}
    assert values["pool"] == {"workers": 2, "fast": False}


# ------------------------------------------------------------ the refusals


def test_a_default_outside_the_allowed_values_is_refused(tmp_path: Path) -> None:
    message = _refused(
        tmp_path,
        "values={'x.level': HelmValue('x', default='loud', "
        "allowed=['debug', 'info'], targets=[('ConfigMap/shop-settings', '/data/level')])}",
        "value-default",
    )
    assert "x.level" in message and "'loud'" in message and "debug, info" in message


def test_the_rendered_default_must_be_allowed_too(tmp_path: Path) -> None:
    """With no ``default=`` the value read at the target is the default."""
    message = _refused(
        tmp_path,
        "values={'x.level': HelmValue('x', allowed=['debug', 'warn'], "
        "targets=[('ConfigMap/shop-settings', '/data/level')])}",
        "rendered-default",
    )
    assert "x.level" in message and "'info'" in message


def test_a_setting_default_outside_the_allowed_values_is_refused(
    tmp_path: Path,
) -> None:
    message = _refused(tmp_path, "allowed={'mode': ['labelled', 'off']}", "setting")
    assert "mode" in message and "'every'" in message and "labelled, off" in message


def test_an_empty_allowed_list_is_refused(tmp_path: Path) -> None:
    assert "allowed lists no value" in _refused(
        tmp_path, "allowed={'mode': []}", "empty-setting"
    )
    assert "allowed lists no value" in _refused(
        tmp_path, _value("level", "[]", "'info'"), "empty-value"
    )


def test_allowed_values_that_repeat_are_refused(tmp_path: Path) -> None:
    assert "allowed names a value twice" in _refused(
        tmp_path, "allowed={'mode': ['every', 'every', 'off']}", "twice-setting"
    )
    assert "allowed names a value twice" in _refused(
        tmp_path, _value("size", "[1, 1.0]", "0.5", "workers"), "twice-number"
    )


@pytest.mark.parametrize(
    ("change", "text"),
    [
        ("allowed={'mode': ['every', 1]}", "of the type string"),
        ("allowed={'mode': ['every', None]}", "of the type string"),
        (_value("level", "['info', 3]", "'info'"), "of the type string"),
        (_value("size", "[1, '2']", "1", "workers"), "of the type integer"),
        (_value("size", "[1, 2.5]", "1", "workers"), "of the type integer"),
        (_value("size", "[1, True]", "1", "workers"), "of the type integer"),
        (_value("ratio", "[0.5, 'x']", "0.5", "workers"), "of the type number"),
        (_value("flag", "[True, 'yes']", "True", "fast"), "of the type boolean"),
        (_value("flag", "[True, 1]", "True", "fast"), "of the type boolean"),
    ],
)
def test_allowed_values_of_another_type_are_refused(
    tmp_path: Path, change: str, text: str
) -> None:
    assert text in _refused(tmp_path, change, "wrong-type")


def test_allowed_must_be_a_list(tmp_path: Path) -> None:
    assert "allowed is a list" in _refused(
        tmp_path, "allowed={'mode': 'every'}", "bare-setting"
    )
    assert "allowed is a list" in _refused(
        tmp_path, _value("level", "'info'", "'info'"), "bare-value"
    )


def test_a_list_or_an_object_value_cannot_list_allowed_values(tmp_path: Path) -> None:
    message = _refused(
        tmp_path, _value("names", "[['a']]", "['a']", "level"), "array-value"
    )
    assert "x.names" in message and "string, integer, number or boolean" in message


def test_allowed_for_a_name_that_is_not_a_setting_is_refused(tmp_path: Path) -> None:
    message = _refused(tmp_path, "allowed={'nope': ['a']}", "unknown")
    assert "nope" in message


# ------------------------------------------------------------ the number type


def test_a_number_value_takes_integers_and_floats(tmp_path: Path) -> None:
    change = _value("ratio", "[0.5, 1, 2.5]", "0.5", "workers")
    properties = _schema(_write(tmp_path, change))
    ratio = properties["x"]["properties"]["ratio"]
    assert (ratio["type"], ratio["enum"]) == ("number", [0.5, 1, 2.5])


# ------------------------------------------------------------ a required setting


def test_a_required_setting_may_list_allowed_values(tmp_path: Path) -> None:
    """A required setting starts empty, so its default is not checked."""
    chart = _write(tmp_path, "required=('mode',), allowed={'mode': ['a', 'b']}")
    assert _schema(chart)["mode"]["enum"] == ["a", "b"]
    assert yaml.safe_load((chart / "values.yaml").read_text())["mode"] == ""


# ------------------------------------------------------------ with helm


def test_helm_refuses_a_typo_and_names_the_value(helm: str, tmp_path: Path) -> None:
    chart = _write(tmp_path)
    result = _template(helm, chart, "--set", "mode=labeled")
    assert result.returncode != 0
    assert "mode" in result.stderr
    assert "labeled" in result.stderr or "must be one of" in result.stderr


def test_helm_refuses_a_value_outside_the_allowed_ones(
    helm: str, tmp_path: Path
) -> None:
    chart = _write(tmp_path)
    for argument in ("log.level=loud", "pool.workers=3", "pool.fast=true"):
        result = _template(helm, chart, "--set", argument)
        assert result.returncode != 0, argument
        assert argument.split(".")[-1].split("=")[0] in result.stderr


def test_helm_renders_an_allowed_value(helm: str, tmp_path: Path) -> None:
    chart = _write(tmp_path)
    default = _template(helm, chart)
    assert default.returncode == 0, default.stderr
    chosen = _template(
        helm, chart, "--set", "mode=off", "--set", "log.level=warn",
        "--set", "pool.workers=4",
    )  # fmt: skip
    assert chosen.returncode == 0, chosen.stderr
    documents = [item for item in yaml.safe_load_all(chosen.stdout) if item]
    data = next(item for item in documents if item["kind"] == "ConfigMap")["data"]
    assert (data["level"], data["workers"]) == ("warn", "4")
    web = next(item for item in documents if item["kind"] == "Deployment")
    env = web["spec"]["template"]["spec"]["containers"][0]["env"]
    assert {"name": "MODE", "value": "off"} in env


def test_the_default_render_is_the_same_with_or_without_allowed(
    helm: str, tmp_path: Path
) -> None:
    with_allowed = _write(tmp_path, None, "with")
    without = _write(
        tmp_path,
        "allowed={}, values={name: HelmValue(item.description, default=item.default, "
        "targets=item.targets) for name, item in base.values.items()}",
        "without",
    )
    first, second = _template(helm, with_allowed), _template(helm, without)
    assert first.returncode == 0, first.stderr
    assert first.stdout == second.stdout
