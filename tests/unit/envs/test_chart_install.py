"""0.134.0: the declaration of an environment that installs a Helm chart."""

from __future__ import annotations

import dataclasses
import json
from typing import Any

import pytest

from piceli.envs import Branches, ChartInstall, Environment, SecretValues, Stack
from piceli.envs.model import EnvError
from piceli.infra import Cluster, Controller, Source
from piceli.infra.composition import Composition, CompositionError, _env_dict, _env_from
from piceli.pipeline.model import Registry
from tests.unit.bundle.helm_app import chart, pipeline

SOURCE = Source("https://git.example.org/shop.git", name="shop")


def _install(**changes: Any) -> ChartInstall:
    return ChartInstall(**{"chart": chart, "release": "shop", **changes})


def _env(**changes: Any) -> Environment:
    fields: dict[str, Any] = {
        "namespace": "shop-client",
        "follow": {SOURCE: "main"},
        "pipeline": pipeline,
        "chart": _install(),
    }
    return Environment("client", **{**fields, **changes})


def test_one_secret_values_is_a_tuple_and_values_are_a_copy() -> None:
    values = {"team": "blue", "limits": {"cpu": (1, 2)}}
    one = SecretValues("shop-values", {"token": "apiToken"})
    install = _install(values=values, secret_values=one)
    values["team"] = "red"
    assert install.secret_values == (one,)
    assert install.values == {"team": "blue", "limits": {"cpu": [1, 2]}}
    assert _env(chart=install).describe()["chart"]["release"] == "shop"


@pytest.mark.parametrize(
    ("changes", "says"),
    [
        ({"chart": pipeline}, "HelmChart"),
        ({"release": "Shop"}, "release"),
        ({"release": "a" * 54}, "release"),
        ({"timeout": "soon"}, "timeout"),
        ({"timeout": "0s"}, "timeout"),
        ({"timeout": "7h"}, "timeout"),
        ({"values": ["team"]}, "values is a mapping"),
        ({"values": {"team": object()}}, "values.team is a object"),
        ({"values": {"storage.size": "5Gi"}}, "nest it"),
        ({"secret_values": {"shop-values": "x"}}, "secret_values is"),
        ({"allow_cluster": "PriorityClass"}, "tuple of kinds"),
        ({"allow_cluster": ("Namespace",)}, "allow_cluster names Namespace"),
        ({"rollback_on_failure": "yes"}, "rollback_on_failure"),
        (
            {
                "secret_values": (
                    SecretValues("a", {"k": "smtp"}),
                    SecretValues("b", {"k": "smtp.password"}),
                )
            },
            "two secret_values fill",
        ),
        (
            {
                "values": {"smtp": {"password": "x"}},
                "secret_values": SecretValues("a", {"k": "smtp.password"}),
            },
            "values and secret_values both fill",
        ),
    ],
)
def test_a_wrong_declaration_says_what_is_wrong(
    changes: dict[str, Any], says: str
) -> None:
    with pytest.raises(EnvError) as raised:
        _install(**changes)
    assert raised.value.code == "env-config-invalid" and says in str(raised.value)


@pytest.mark.parametrize(
    ("secret", "keys"),
    [("Shop", {"k": "a"}), ("shop", {}), ("shop", {"a b": "a"}), ("shop", {"k": "a..b"})],
)  # fmt: skip
def test_secret_values_are_checked(secret: str, keys: dict[str, str]) -> None:
    with pytest.raises(EnvError):
        SecretValues(secret, keys)


def test_a_plain_value_in_a_secret_input_is_rejected_without_its_text() -> None:
    with pytest.raises(EnvError) as raised:
        _install(values={"apiToken": "do-not-print-me"})
    assert "secret input 'apiToken'" in str(raised.value)
    assert "do-not-print-me" not in str(raised.value)


@pytest.mark.parametrize(
    "changes",
    [
        {"clusters": (Cluster("edge", api="https://127.0.0.1:6443", credentials="e"),)},
        {"replicas": {"agent": 2}},
        {"stack": Stack("small", workloads=["agent"])},
        {"restore_points": "all"},
        {"stopped": True},
        {"early_apply": True},
        {"on_nodes": ["web-1"]},
        {"quota": {"pods": "5"}},
    ],
)
def test_what_a_chart_environment_does_not_support(changes: dict[str, Any]) -> None:
    (name,) = changes
    with pytest.raises(EnvError) as raised:
        _env(**changes)
    assert f"does not support {name}=" in str(raised.value)


def test_a_chart_needs_a_pipeline_and_a_named_environment() -> None:
    with pytest.raises(EnvError, match="needs pipeline="):
        _env(pipeline=None)
    with pytest.raises(EnvError, match="chart is ChartInstall"):
        _env(chart=chart)
    with pytest.raises(EnvError, match="not supported per branch"):
        Environment.per_branch(
            Branches("wp-*"),
            namespace="shop-{branch}",
            follow={SOURCE: "{branch}"},
            pipeline=pipeline,
            chart=_install(),
        )


def test_the_config_names_the_chart_only_when_declared_and_holds_no_value() -> None:
    plain = _env(chart=None)
    assert "chart" not in _env_dict(plain) and "chart" not in plain.describe()
    install = _install(
        values={"team": "blue"},
        secret_values=SecretValues("shop-values", {"token": "apiToken"}),
        allow_cluster=("StorageClass", "PriorityClass"),
    )
    body = _env_dict(_env(chart=install))
    assert {k: v for k, v in body.items() if k != "chart"} == _env_dict(plain)
    assert body["chart"]["values"] == ["team"]
    assert body["chart"]["allow_cluster"] == ["PriorityClass", "StorageClass"]
    assert "blue" not in json.dumps(body)
    other = _env_dict(_env(chart=_install(values={"team": "red"})))
    assert other["chart"]["values_digest"] != body["chart"]["values_digest"]
    with pytest.raises(CompositionError, match="imported from the composition"):
        _env_from(body, {"shop": SOURCE}, {}, None)


def test_a_chart_installs_on_the_home_cluster_only() -> None:
    def cluster(name: str) -> Cluster:
        return Cluster(
            name,
            api="https://127.0.0.1:6443",
            credentials=name,
            registry=Registry.in_cluster(on="web-1", repository="shop", storage="1Gi"),
        )

    home = dataclasses.replace(cluster("home"), controller=Controller(on="web-1"))
    edge = cluster("edge")
    with pytest.raises(CompositionError, match="only on the cluster that runs"):
        Composition(
            "shop", (_env(cluster=edge),), (), cluster=home, clusters=(home, edge)
        )
    Composition("shop", (_env(cluster=home),), (), cluster=home)
