"""Typed options that replace raw overrides (0.113.0).

``app.config(public=...)``, ``topology_spread=`` and ``pre_stop=`` render the
same object an ``app.override`` with the raw fields renders.
"""

from __future__ import annotations

from typing import Any

import pytest

from piceli import App, Container, PodDefaults, PreStop, TopologySpread
from piceli.app.render import rendered
from piceli.bundle.build import BundleError, build_bundle
from tests.unit.bundle.fixtures import app as bundle_app
from tests.unit.bundle.fixtures import components

IMAGE = "registry.example/web@sha256:" + "1" * 64


def _manifest(app: App, kind: str, name: str) -> dict[str, Any]:
    return next(
        resource.manifest
        for component in app.render("shop").components
        for resource in component.resources
        if (resource.ref.kind, resource.ref.name) == (kind, name)
    )


def _pod_patch(**fields: Any) -> dict[str, Any]:
    return {"spec": {"template": {"spec": fields}}}


# ------------------------------------------------------------ config public


def test_config_public_renders_the_annotation_an_override_would() -> None:
    typed = App("shop")
    typed.config(
        "collector",
        {"token": "public-id", "endpoint": "https://collector.example.org"},
        public=["data.token", "data.endpoint", "data.token"],
    )
    raw = App("shop")
    config = raw.config(
        "collector",
        {"token": "public-id", "endpoint": "https://collector.example.org"},
    )
    raw.override(
        config,
        {
            "metadata": {
                "annotations": {"piceli.io/public-fields": "data.endpoint,data.token"}
            }
        },
    )
    manifest = _manifest(typed, "ConfigMap", "collector")
    assert manifest == _manifest(raw, "ConfigMap", "collector")
    assert manifest["metadata"]["annotations"] == {
        "piceli.io/public-fields": "data.endpoint,data.token"
    }


def test_config_without_public_has_no_annotation() -> None:
    app = App("shop")
    app.config("collector", {"endpoint": "https://collector.example.org"})
    assert "annotations" not in _manifest(app, "ConfigMap", "collector")["metadata"]


@pytest.mark.parametrize("field", ["data.missing", "token", "spec.token", "data."])
def test_config_public_refuses_an_undeclared_key(field: str) -> None:
    app = App("shop")
    with pytest.raises(ValueError, match="is not a declared key"):
        app.config("collector", {"token": "public-id"}, public=[field])


def test_config_public_value_is_not_redacted_in_the_render() -> None:
    app = App("shop")
    app.config("collector", {"token": "public-id"}, public=["data.token"])
    app.config("hidden", {"token": "public-id"})
    documents = {
        resource["manifest"]["metadata"]["name"]: resource["manifest"]
        for component in rendered(app.render("shop"), {})
        for resource in component["resources"]
    }
    assert documents["collector"]["data"] == {"token": "public-id"}
    assert documents["hidden"]["data"] == {"token": "<redacted>"}


def _bundle_with_config(**config: Any) -> None:
    shop, generators = bundle_app()
    shop.config("collector", {"token": "public-id"}, **config)
    build_bundle(
        components(shop, generators),
        name="shop",
        version="1.2.3",
        namespace="shop",
        generators=generators.generators,
        receipt_names=["web"],
        environment="client",
        storage_class="fast",
    )


def test_bundle_accepts_a_public_config_key() -> None:
    _bundle_with_config(public=["data.token"])
    with pytest.raises(BundleError) as caught:
        _bundle_with_config()
    assert caught.value.code == "bundle-secret-value"


# --------------------------------------------------------- topology spread


def test_topology_spread_renders_what_an_override_would() -> None:
    typed = App("shop")
    typed.deployment(
        "web",
        image=IMAGE,
        replicas=3,
        topology_spread=TopologySpread("kubernetes.io/hostname"),
    )
    raw = App("shop")
    web = raw.deployment("web", image=IMAGE, replicas=3)
    raw.override(
        web,
        _pod_patch(
            topologySpreadConstraints=[
                {
                    "maxSkew": 1,
                    "topologyKey": "kubernetes.io/hostname",
                    "whenUnsatisfiable": "DoNotSchedule",
                    "labelSelector": {"matchLabels": {"app.kubernetes.io/name": "web"}},
                }
            ]
        ),
    )
    assert _manifest(typed, "Deployment", "web") == _manifest(raw, "Deployment", "web")


def test_topology_spread_list_uses_the_workload_selector() -> None:
    app = App("shop")
    app.deployment(
        "web",
        image=IMAGE,
        replicas=3,
        selector={"tier": "front"},
        topology_spread=[
            TopologySpread(
                "topology.kubernetes.io/zone",
                max_skew=2,
                when_unsatisfiable="ScheduleAnyway",
            ),
            TopologySpread("kubernetes.io/hostname"),
        ],
    )
    pod = _manifest(app, "Deployment", "web")["spec"]["template"]["spec"]
    assert pod["topologySpreadConstraints"] == [
        {
            "maxSkew": 2,
            "topologyKey": "topology.kubernetes.io/zone",
            "whenUnsatisfiable": "ScheduleAnyway",
            "labelSelector": {"matchLabels": {"tier": "front"}},
        },
        {
            "maxSkew": 1,
            "topologyKey": "kubernetes.io/hostname",
            "whenUnsatisfiable": "DoNotSchedule",
            "labelSelector": {"matchLabels": {"tier": "front"}},
        },
    ]


def test_topology_spread_on_a_stateful_set() -> None:
    app = App("shop")
    app.stateful_set(
        "db",
        image=IMAGE,
        replicas=3,
        topology_spread=TopologySpread("kubernetes.io/hostname"),
    )
    pod = _manifest(app, "StatefulSet", "db")["spec"]["template"]["spec"]
    assert pod["topologySpreadConstraints"][0]["labelSelector"] == {
        "matchLabels": {"app.kubernetes.io/name": "db"}
    }


def test_topology_spread_is_validated() -> None:
    app = App("shop")
    with pytest.raises(ValueError, match="repeats"):
        app.deployment(
            "web",
            image=IMAGE,
            topology_spread=[
                TopologySpread("kubernetes.io/hostname"),
                TopologySpread("kubernetes.io/hostname", max_skew=2),
            ],
        )
    with pytest.raises(ValueError):
        TopologySpread("kubernetes.io/hostname", max_skew=0)
    with pytest.raises(ValueError):
        TopologySpread("kubernetes.io/hostname", when_unsatisfiable="Never")
    with pytest.raises(ValueError):
        TopologySpread("")


def test_no_topology_spread_renders_nothing() -> None:
    app = App("shop")
    app.deployment("web", image=IMAGE)
    pod = _manifest(app, "Deployment", "web")["spec"]["template"]["spec"]
    assert "topologySpreadConstraints" not in pod


# ---------------------------------------------------------------- pre stop


@pytest.mark.parametrize(
    ("pre_stop", "raw"),
    [
        (PreStop.sleep(5), {"sleep": {"seconds": 5}}),
        (
            PreStop.exec(["/bin/drain", "--wait"]),
            {"exec": {"command": ["/bin/drain", "--wait"]}},
        ),
    ],
)
def test_pre_stop_renders_what_an_override_would(
    pre_stop: PreStop, raw: dict[str, Any]
) -> None:
    typed = App("shop")
    typed.deployment(
        "web",
        image=IMAGE,
        container="server",
        termination_grace_seconds=30,
        pre_stop=pre_stop,
    )
    plain = App("shop")
    web = plain.deployment(
        "web", image=IMAGE, container="server", termination_grace_seconds=30
    )
    plain.override(
        web,
        _pod_patch(containers=[{"name": "server", "lifecycle": {"preStop": raw}}]),
    )
    manifest = _manifest(typed, "Deployment", "web")
    assert manifest == _manifest(plain, "Deployment", "web")
    container = manifest["spec"]["template"]["spec"]["containers"][0]
    assert container["lifecycle"] == {"preStop": raw}


def test_pre_stop_on_a_daemon_set_and_a_sidecar() -> None:
    app = App("shop")
    app.daemon_set(
        "agent",
        image=IMAGE,
        pre_stop=PreStop.sleep(3),
        sidecars=[Container(name="relay", image=IMAGE, pre_stop=PreStop.sleep(2))],
    )
    containers = _manifest(app, "DaemonSet", "agent")["spec"]["template"]["spec"][
        "containers"
    ]
    assert [item.get("lifecycle") for item in containers] == [
        {"preStop": {"sleep": {"seconds": 3}}},
        {"preStop": {"sleep": {"seconds": 2}}},
    ]


@pytest.mark.parametrize("seconds", [0, -1])
def test_pre_stop_sleep_needs_a_second_or_more(seconds: int) -> None:
    with pytest.raises(ValueError):
        PreStop.sleep(seconds)


def test_pre_stop_exec_needs_a_command() -> None:
    with pytest.raises(ValueError, match="non-empty command"):
        PreStop.exec([])


def test_pre_stop_sleep_must_be_shorter_than_the_grace_period() -> None:
    app = App("shop")
    with pytest.raises(ValueError, match="shorter than the grace period"):
        app.deployment(
            "web",
            image=IMAGE,
            termination_grace_seconds=5,
            pre_stop=PreStop.sleep(5),
        )
    app.deployment(
        "ok", image=IMAGE, termination_grace_seconds=6, pre_stop=PreStop.sleep(5)
    )


def test_pre_stop_sleep_is_checked_against_the_pod_defaults_grace() -> None:
    app = App("shop", pod_defaults=PodDefaults(termination_grace_seconds=10))
    with pytest.raises(ValueError, match="termination_grace_seconds=10"):
        app.deployment("web", image=IMAGE, pre_stop=PreStop.sleep(10))


def test_init_container_cannot_have_pre_stop() -> None:
    app = App("shop")
    with pytest.raises(ValueError, match="cannot have pre_stop"):
        app.deployment(
            "web",
            image=IMAGE,
            init=[Container(name="setup", image=IMAGE, pre_stop=PreStop.sleep(1))],
        )
