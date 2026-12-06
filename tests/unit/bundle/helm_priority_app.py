"""0.106.0: a client app with a Deployment and a DaemonSet, for the priority
class tests: ``priorityClassName`` on both, and an optional PriorityClass."""

from __future__ import annotations

from piceli import (
    App,
    HelmChart,
    HelmPriorityClass,
    Pipeline,
    PodDefaults,
    Resources,
    Security,
    Target,
)

IMAGE = "registry.example/shop/web@sha256:" + "a" * 64
NODE_IMAGE = "registry.example/shop/node@sha256:" + "b" * 64
RESOURCES = Resources(cpu="10m", memory="16Mi", cpu_limit="100m", memory_limit="64Mi")

app = App(
    "shop",
    labels={"app.kubernetes.io/part-of": "shop"},
    pod_defaults=PodDefaults(
        security=Security.restricted(
            user=10001, group=10001, fs_group=10001, read_only_root_filesystem=True
        )
    ),
)
web = app.deployment("web", image=IMAGE, resources=RESOURCES, replicas=1)
node = app.daemon_set("node-agent", image=NODE_IMAGE, resources=RESOURCES)
high = app.priority_class("shop-high", 1_000_000, description="Shop workloads")

pipeline = Pipeline(app, Target.profile("client", namespace="shop"), owner="shop")

chart = HelmChart(pipeline, priority_class=HelmPriorityClass(create=high))
