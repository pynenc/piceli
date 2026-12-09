"""0.108.0: a tailnet name reached from pods of the same cluster.

``Access(in_cluster=True)`` marks each HTTPS companion so the operator's
proxy takes cluster traffic; ``Cluster(tailnet_dns=TailnetDns(...))`` makes
``piceli cluster init`` install the operator's nameserver and a CoreDNS stub.
"""

from __future__ import annotations

from typing import Any

import pytest

from piceli.envs import Access, EnvError, TailnetDns
from piceli.envs.access import COREDNS_KEY, FORWARD_CLUSTER, SKIPPED, tailnet_plan
from piceli.gitops.install import object_path
from piceli.infra import Cluster
from piceli.infra.cluster import ClusterError
from piceli.infra.cluster_init import render_objects
from tests.unit.envs.test_tailnet_access import _objects

# ------------------------------------------------------------ the companions


def test_an_https_companion_takes_cluster_traffic() -> None:
    found = _objects(Access(tailnet=True, https=True, in_cluster=True))
    ingress = found[("Ingress", "web-tailnet")]
    assert ingress["metadata"]["annotations"] == {FORWARD_CLUSTER: "true"}


def test_without_in_cluster_the_ingress_is_unchanged() -> None:
    found = _objects(Access(tailnet=True, https=True))
    assert "annotations" not in found[("Ingress", "web-tailnet")]["metadata"]


def test_the_annotation_joins_the_tags() -> None:
    access = Access(tailnet=True, https=True, in_cluster=True, tags=["tag:shop"])
    ingress = _objects(access)[("Ingress", "web-tailnet")]
    assert ingress["metadata"]["annotations"] == {
        FORWARD_CLUSTER: "true",
        "tailscale.com/tags": "tag:shop",
    }


def _service(name: str, port: int) -> dict[str, Any]:
    return {
        "kind": "Service",
        "metadata": {"name": name},
        "spec": {"selector": {"app": name}, "ports": [{"port": port}]},
    }


def test_a_plain_companion_is_reported() -> None:
    access = Access(tailnet=True, https=True, in_cluster=True)
    plan = tailnet_plan(
        [_service("db", 5432)], access, {"db": ()}, "main", "shop", http={}
    )
    assert [item["kind"] for item in plan.objects] == ["Service"]
    assert plan.notes == [
        {
            "code": SKIPPED,
            "service": "db",
            "why": "in-cluster-https-only",
            "detail": "a plain companion is not reachable by its tailnet name "
            "from the cluster; only an HTTPS companion is",
        }
    ]


def test_in_cluster_needs_https() -> None:
    with pytest.raises(EnvError, match="needs https=True"):
        Access(tailnet=True, in_cluster=True)


def test_in_cluster_is_described_only_when_on() -> None:
    assert "in_cluster" not in Access(tailnet=True).describe()
    assert Access(tailnet=True, https=True, in_cluster=True).describe()["in_cluster"]


# ------------------------------------------------------------ the cluster


def _cluster(**values: Any) -> Cluster:
    return Cluster("lab", api="https://10.0.0.1:6443", credentials="lab", **values)


def test_init_renders_the_nameserver_and_the_stub() -> None:
    objects = render_objects(_cluster(tailnet_dns=TailnetDns("10.43.0.53")), None)
    dns = next(item for item in objects if item["kind"] == "DNSConfig")
    assert dns["apiVersion"] == "tailscale.com/v1alpha1"
    assert dns["metadata"]["name"] == "piceli-tailnet"
    assert dns["spec"] == {"nameserver": {"service": {"clusterIP": "10.43.0.53"}}}
    stub = next(
        item
        for item in objects
        if item["kind"] == "ConfigMap" and item["metadata"]["name"] == "coredns-custom"
    )
    assert stub["metadata"]["namespace"] == "kube-system"
    # Only the stub's key: the merge patch leaves the ConfigMap's other keys.
    assert stub["data"] == {
        COREDNS_KEY: "ts.net:53 {\n    errors\n    cache 30\n"
        "    forward . 10.43.0.53\n}\n"
    }
    assert object_path(dns) == "/apis/tailscale.com/v1alpha1/dnsconfigs/piceli-tailnet"
    assert (
        object_path(stub) == "/api/v1/namespaces/kube-system/configmaps/coredns-custom"
    )


def test_the_domain_and_configmap_can_be_named() -> None:
    dns = TailnetDns(
        "10.43.0.53",
        domain="tail1234.ts.net",
        coredns_config="coredns-extra",
        coredns_namespace="dns",
    )
    _config, stub = dns.objects()
    assert stub["metadata"] == {"name": "coredns-extra", "namespace": "dns"}
    assert stub["data"][COREDNS_KEY].startswith("tail1234.ts.net:53 {")


def test_without_tailnet_dns_init_renders_neither() -> None:
    objects = render_objects(_cluster(), None)
    assert not [item for item in objects if item["kind"] == "DNSConfig"]
    assert "tailnet_dns" not in _cluster().describe()


def test_the_declaration_carries_it() -> None:
    described = _cluster(tailnet_dns=TailnetDns("10.43.0.53")).describe()
    assert described["tailnet_dns"] == {
        "nameserver_ip": "10.43.0.53",
        "domain": "ts.net",
        "coredns_config": "coredns-custom",
        "coredns_namespace": "kube-system",
    }


@pytest.mark.parametrize(
    ("values", "message"),
    [
        ({"nameserver_ip": "nameserver"}, "nameserver_ip"),
        ({"nameserver_ip": "10.43.0.53", "domain": "ts net"}, "domain"),
        (
            {"nameserver_ip": "10.43.0.53", "coredns_config": "Core_DNS"},
            "coredns_config",
        ),
    ],
)
def test_a_bad_tailnet_dns_is_refused(values: dict[str, str], message: str) -> None:
    with pytest.raises(EnvError, match=message):
        TailnetDns(**values)


def test_cluster_takes_only_tailnet_dns() -> None:
    with pytest.raises(ClusterError, match="tailnet_dns"):
        _cluster(tailnet_dns="10.43.0.53")
