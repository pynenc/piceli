"""0.106.0: ``priorityClassName`` as a typed field and a chart value, and an
optional PriorityClass.

``App.deployment(priority_class=...)`` (and every other pod kind, and
``PodDefaults``) renders ``priorityClassName``. ``HelmChart(priority_class=
HelmPriorityClass(...))`` adds the value ``priorityClassName`` and, with
``create=``, ``priorityClass.create``; neither is in the default render. The
text tests read the template; the ones that need ``helm`` skip without it
(the CI job ``comparisons`` runs them).
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
import yaml
from typer.testing import CliRunner

from piceli import App, PodDefaults
from piceli.app.resource import PRIORITY_CLASS_LIMIT
from piceli.bundle.helm import _cluster_name_helper, _Templater
from piceli.k8s.cli import app as cli

ROOT = Path(__file__).resolve().parents[3]
HELM = shutil.which("helm")
REQUIRE = os.environ.get("PICELI_COMPARISONS") == "require"
IMAGE = "registry.example/shop/web@sha256:" + "a" * 64
WEB = "templates/web_deployment.apps_shop_web.yaml"
NODE = "templates/node-agent_daemonset.apps_shop_node-agent.yaml"
CLASS = "templates/shop-high_priorityclass.scheduling.k8s.io_cluster_shop-high.yaml"
CREATE = "(($.Values.priorityClass | default dict).create)"
NAMED = '(include "shop.clusterName" (list $.Release.Namespace "shop-high"))'
BLOCK = (
    "{{- with $.Values.priorityClassName | default "
    f'(ternary {NAMED} "" (default false {CREATE})) }}}}'
)


@pytest.fixture(autouse=True)
def _fresh_app(monkeypatch: pytest.MonkeyPatch) -> None:
    """Some charts here add classes to the app: each test imports it anew."""
    monkeypatch.delitem(
        sys.modules, "tests.unit.bundle.helm_priority_app", raising=False
    )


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
    module = tmp_path / f"{name}.py"
    module.write_text(
        "import dataclasses\n"
        "from piceli import HelmChart, HelmOptional, HelmPriorityClass\n"
        "from tests.unit.bundle.helm_priority_app import (\n"
        "    app, chart as base, high, node, pipeline, web,\n"
        ")\n"
        f"chart = dataclasses.replace(base, {change})\n"
    )
    return f"{module}:chart"


def _write(tmp_path: Path, change: str | None = None, name: str = "chart") -> Path:
    out = tmp_path / name
    target = (
        "tests/unit/bundle/helm_priority_app.py:chart"
        if change is None
        else _module(tmp_path, change, name)
    )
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
    return str(body["message"])


def _template(helm: str, chart: Path, *args: str) -> list[dict[str, Any]]:
    result = subprocess.run(
        [helm, "template", "shop", str(chart), "-n", "shop", *args],
        capture_output=True,
        text=True,
        timeout=120,
        env={"PATH": os.environ["PATH"], "HOME": str(chart.parent)},
    )
    assert result.returncode == 0, result.stderr
    return [item for item in yaml.safe_load_all(result.stdout) if item]


# ------------------------------------------------------------ the typed field


def test_a_workload_renders_its_priority_class() -> None:
    app = App("shop", pod_defaults=PodDefaults(priority_class="shop-default"))
    plain = app.deployment("plain", image=IMAGE)
    own = app.deployment("own", image=IMAGE, priority_class="system-node-critical")
    daemons = app.daemon_set("node", image=IMAGE, priority_class="shop-high")
    defaults = app.pod_defaults
    assert plain.pod_spec(None, defaults)["priorityClassName"] == "shop-default"
    assert own.pod_spec(None, defaults)["priorityClassName"] == "system-node-critical"
    assert daemons.pod_spec(None, defaults)["priorityClassName"] == "shop-high"
    assert "priorityClassName" not in plain.pod_spec(None, None)


def test_a_priority_class_below_the_system_range_is_declared() -> None:
    app = App("shop")
    item = app.priority_class("shop-high", 1_000_000, description="Shop workloads")
    assert (item.kind, item.scope, item.fields) == (
        "PriorityClass",
        "cluster",
        {"value": 1_000_000, "description": "Shop workloads"},
    )
    assert app.priority_class("low", -10, preemption_policy="Never").fields == {
        "value": -10,
        "preemptionPolicy": "Never",
    }
    assert app.priority_class("top", PRIORITY_CLASS_LIMIT - 1).fields["value"] == (
        999_999_999
    )


@pytest.mark.parametrize("value", [PRIORITY_CLASS_LIMIT, 2_000_001_000, 1.5, True])
def test_a_priority_class_at_the_system_range_is_refused(value: Any) -> None:
    with pytest.raises(ValueError, match="priority class 'bad'"):
        App("shop").priority_class("bad", value)


# ------------------------------------------------------------ the default render


def test_the_default_render_has_no_priority_class_or_priority_name(
    tmp_path: Path,
) -> None:
    out = _write(tmp_path)
    for path in (WEB, NODE):
        text = (out / path).read_text()
        assert BLOCK in text
        assert text.count("priorityClassName") == 2  # the test and the key
    assert (out / CLASS).read_text().splitlines()[1] == f"{{{{- if {CREATE} }}}}"
    values = yaml.safe_load((out / "values.yaml").read_text())
    assert values["priorityClassName"] == ""
    assert values["priorityClass"] == {"create": False}
    schema = json.loads((out / "values.schema.json").read_text())["properties"]
    assert schema["priorityClassName"]["type"] == "string"
    assert schema["priorityClass"]["properties"]["create"]["type"] == "boolean"
    readme = (out / "README.md").read_text()
    assert "`priorityClassName`: the name of an existing PriorityClass" in readme
    # a cluster object, named per release: uninstall removes it
    assert "PriorityClass/<namespace>-shop-high" in readme
    assert f"name: {{{{ {NAMED} | toJson }}}}" in (out / CLASS).read_text()


def test_a_chart_without_a_priority_class_renders_as_before(tmp_path: Path) -> None:
    out = _write(tmp_path, "priority_class=None", "plain")
    for name in (WEB, NODE, "values.yaml", "values.schema.json"):
        assert "priorityClass" not in (out / name).read_text(), name
    # the app's own PriorityClass is an ordinary object: not gated by a value
    assert "{{- if" not in (out / CLASS).read_text()


def test_only_the_named_workloads_read_the_value(tmp_path: Path) -> None:
    out = _write(tmp_path, "priority_class=HelmPriorityClass(['node-agent'])", "named")
    assert "priorityClassName" in (out / NODE).read_text()
    assert "priorityClassName" not in (out / WEB).read_text()
    values = yaml.safe_load((out / "values.yaml").read_text())
    assert "priorityClass" not in values and values["priorityClassName"] == ""
    assert "the pods of node-agent" in (out / "README.md").read_text()
    text = (out / NODE).read_text()
    assert '{{- with $.Values.priorityClassName | default "" }}' in text


def test_the_workloads_own_class_is_the_fallback(tmp_path: Path) -> None:
    module = tmp_path / "own.py"
    module.write_text(
        "from piceli import HelmChart, HelmPriorityClass, Pipeline, Target\n"
        "from tests.unit.bundle.helm_priority_app import app, pipeline\n"
        "from piceli import Resources\n"
        "app.deployment('api', image='registry.example/shop/api@sha256:'"
        " + 'c' * 64, priority_class='shop-own', resources=Resources(cpu='10m',"
        " memory='16Mi', cpu_limit='100m', memory_limit='64Mi'))\n"
        "chart = HelmChart(pipeline, priority_class=HelmPriorityClass(['api']))\n"
    )
    out = tmp_path / "own"
    result = _run(f"{module}:chart", "--helm", "--out", str(out))
    assert result.exit_code == 0, result.output
    text = (out / "templates" / "api_deployment.apps_shop_api.yaml").read_text()
    assert '{{- with $.Values.priorityClassName | default "shop-own" }}' in text


# ------------------------------------------------------------ the refusals


@pytest.mark.parametrize(
    ("change", "message"),
    [
        (
            "priority_class=HelmPriorityClass(create=app.resource("
            "'scheduling.k8s.io/v1', 'PriorityClass', 'shop-system', "
            "fields={'value': 1000000000}))",
            "must be below 1,000,000,000",
        ),
        (
            "priority_class=HelmPriorityClass(create=app.resource("
            "'scheduling.k8s.io/v1', 'PriorityClass', 'shop-default', "
            "fields={'value': 10, 'globalDefault': True}))",
            "is the cluster's default class",
        ),
        (
            "priority_class=HelmPriorityClass(create='PriorityClass/missing')",
            "names PriorityClass/missing, which is not a PriorityClass",
        ),
        (
            "priority_class=HelmPriorityClass(create=web)",
            "names Deployment/web, which is not a PriorityClass",
        ),
        (
            "priority_class=HelmPriorityClass(['nope'])",
            "priority_class workloads names ['nope'], which are not workloads",
        ),
        ("priority_class=HelmPriorityClass([])", "names no workload"),
        ("priority_class=HelmPriorityClass(False)", "names no workload"),
        ("priority_class='high'", "priority_class must be a HelmPriorityClass"),
        (
            "optional={'priorityClass.create': HelmOptional('x', objects=[high])}",
            "already names",
        ),
        (
            "optional={'priorityClassName.on': HelmOptional('x', objects=[high])}",
            "the chart already names",
        ),
    ],
    ids=[
        "system-range", "global-default", "missing", "not-a-class", "unknown",
        "empty-list", "false", "wrong-type", "create-named", "name-named",
    ],
)  # fmt: skip
def test_a_bad_priority_class_is_refused(
    tmp_path: Path, change: str, message: str
) -> None:
    assert message in _refused(tmp_path, change, "refused")


# ------------------------------------------------------------ with helm


def _classes(items: list[dict[str, Any]]) -> dict[str, str | None]:
    return {
        item["metadata"]["name"]: item["spec"]["template"]["spec"].get(
            "priorityClassName"
        )
        for item in items
        if item["kind"] in ("Deployment", "DaemonSet")
    }


def test_helm_renders_neither_by_default(helm: str, tmp_path: Path) -> None:
    items = _template(helm, _write(tmp_path))
    assert _classes(items) == {"web": None, "node-agent": None}
    assert not [item for item in items if item["kind"] == "PriorityClass"]


def test_helm_sets_an_existing_class_on_both_workloads(
    helm: str, tmp_path: Path
) -> None:
    items = _template(
        helm, _write(tmp_path), "--set", "priorityClassName=system-node-critical"
    )
    assert _classes(items) == {
        "web": "system-node-critical",
        "node-agent": "system-node-critical",
    }
    assert not [item for item in items if item["kind"] == "PriorityClass"]


def test_helm_creates_one_class_and_the_workloads_use_it(
    helm: str, tmp_path: Path
) -> None:
    items = _template(helm, _write(tmp_path), "--set", "priorityClass.create=true")
    classes = [item for item in items if item["kind"] == "PriorityClass"]
    assert [(item["metadata"]["name"], item["value"]) for item in classes] == [
        ("shop-shop-high", 1_000_000)
    ]
    assert 0 < classes[0]["value"] < PRIORITY_CLASS_LIMIT
    assert not classes[0].get("globalDefault")
    assert _classes(items) == {"web": "shop-shop-high", "node-agent": "shop-shop-high"}


def test_helm_prefers_the_named_class_over_the_created_one(
    helm: str, tmp_path: Path
) -> None:
    items = _template(
        helm, _write(tmp_path), "--set", "priorityClass.create=true",
        "--set", "priorityClassName=system-cluster-critical",
    )  # fmt: skip
    assert _classes(items) == {
        "web": "system-cluster-critical",
        "node-agent": "system-cluster-critical",
    }


# ------------------------------------------------------------ names per release


@pytest.mark.parametrize(
    ("namespace", "name"),
    [("acme", "acme-shop-high"), ("system", "ns-system-shop-high")],
)
def test_helm_names_the_class_from_the_release_namespace(
    helm: str, tmp_path: Path, namespace: str, name: str
) -> None:
    items = _template(
        helm, _write(tmp_path), "-n", namespace, "--set", "priorityClass.create=true"
    )
    classes = [i["metadata"]["name"] for i in items if i["kind"] == "PriorityClass"]
    assert classes == [name]
    assert _classes(items) == {"web": name, "node-agent": name}


PATCHED = (
    "priority_class=None, optional={'nodeClass': HelmOptional('x', objects=[high], "
    "patches=[(node, {'spec': {'template': {'spec': "
    "{'priorityClassName': 'shop-high'}}}})])}"
)


def test_a_patch_that_adds_the_class_follows_its_name(tmp_path: Path) -> None:
    out = _write(tmp_path, PATCHED, "patched")
    assert f"priorityClassName: {{{{ {NAMED} | toJson }}}}" in (out / NODE).read_text()


@pytest.mark.parametrize("on", [True, False])
def test_helm_patched_class_is_per_release_or_absent(
    helm: str, tmp_path: Path, on: bool
) -> None:
    out = _write(tmp_path, PATCHED, "patched")
    items = _template(helm, out, "-n", "beta", "--set", f"nodeClass={str(on).lower()}")
    classes = [i["metadata"]["name"] for i in items if i["kind"] == "PriorityClass"]
    assert classes == (["beta-shop-high"] if on else [])
    assert _classes(items)["node-agent"] == ("beta-shop-high" if on else None)


def test_a_long_name_is_cut_with_a_hash(helm: str, tmp_path: Path) -> None:
    chart = tmp_path / "names"
    (chart / "templates").mkdir(parents=True)
    (chart / "Chart.yaml").write_text("apiVersion: v2\nname: names\nversion: 1.0.0\n")
    (chart / "templates" / "_helpers.tpl").write_text(_cluster_name_helper("shop"))
    long = "a" * 250
    (chart / "templates" / "names.yaml").write_text(
        "".join(
            f'---\nname: {{{{ include "shop.clusterName" '
            f'(list .Release.Namespace "{name}") }}}}\n'
            for name in (long + "-b", long + "-c", "short")
        )
    )
    first, second, short = (item["name"] for item in _template(helm, chart))
    assert short == "shop-short"
    assert first != second
    for name in (first, second):
        assert len(name) == 253 and name.startswith("shop-aaa")


def test_class_references_of_other_kinds_follow_the_name() -> None:
    per_release = frozenset({("StorageClass", "fast"), ("IngressClass", "edge")})
    templater = _Templater("shop", "shop", {}, set(), None, per_release=per_release)
    claim: dict[str, Any] = {"storageClassName": "fast"}
    templater.storage(claim, "data")
    ingress = {"ingressClassName": "edge", "other": "kept"}
    templater.refer(ingress, "ingressClassName", "IngressClass")
    text = templater.text({"claim": claim, "ingress": ingress})
    for name in ("fast", "edge"):
        assert f'(list $.Release.Namespace "{name}")' in text
    assert templater.reference("StorageClass", "standard") == '"standard"'
