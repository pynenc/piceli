"""0.107.0: a client app for the allowed-values tests.

A settings ConfigMap holds ``mode`` (a setting the chart names, default
``every``) and three values the chart writes into it: ``level`` (a string),
``workers`` (an integer) and ``fast`` (a boolean). ``allowed`` lists what
each may take.
"""

from __future__ import annotations

from piceli import (
    App,
    HelmChart,
    HelmValue,
    Pipeline,
    PodDefaults,
    Resources,
    Security,
    Target,
)

IMAGE = "registry.example/shop/web@sha256:" + "a" * 64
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
settings = app.config(
    "shop-settings",
    {"mode": "every", "level": "info", "workers": "2", "fast": "false"},
)
web = app.deployment(
    "web",
    image=IMAGE,
    resources=RESOURCES,
    replicas=1,
    env={"MODE": settings.key("mode")},
)
pipeline = Pipeline(app, Target.profile("client", namespace="shop"), owner="shop")

MODES = ["every", "labelled", "off"]
chart = HelmChart(
    pipeline,
    settings={"mode": settings.key("mode")},
    descriptions={"mode": "Which pods are tagged"},
    allowed={"mode": MODES},
    values={
        "log.level": HelmValue(
            "How much the app logs",
            default="info",
            allowed=["debug", "info", "warn"],
            targets=[("ConfigMap/shop-settings", "/data/level")],
        ),
        "pool.workers": HelmValue(
            "Workers per pod",
            default=2,
            allowed=[1, 2, 4],
            targets=[("ConfigMap/shop-settings", "/data/workers")],
        ),
        "pool.fast": HelmValue(
            "Skip the checks",
            default=False,
            allowed=[False],
            targets=[("ConfigMap/shop-settings", "/data/fast")],
        ),
    },
)
