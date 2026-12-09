"""0.107.0: a client app for the tests of a value that renders objects when set.

``environment`` is a setting (a key of the settings ConfigMap, default
``""``); set, it also renders the ConfigMap ``shop-environment``
(``setting_objects``). ``region`` is a ``HelmValue`` (a string, default
``""``) written into the settings ConfigMap; set, it renders
``shop-region``. ``audit.sinks`` (a list, default ``[]``) has no target:
set, it renders ``shop-audit``.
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
settings = app.config("shop-settings", {"environment": "", "region": ""})
environment = app.config("shop-environment", {"stamp.yaml": "environment: set"})
region = app.config("shop-region", {"region": "set"})
audit = app.config("shop-audit", {"sinks": "on"})
web = app.deployment(
    "web",
    image=IMAGE,
    resources=RESOURCES,
    replicas=1,
    env={"ENVIRONMENT": settings.key("environment")},
)
pipeline = Pipeline(app, Target.profile("client", namespace="shop"), owner="shop")

chart = HelmChart(
    pipeline,
    settings={"environment": settings.key("environment")},
    descriptions={"environment": "The environment stamped (empty: not stamped)"},
    setting_objects={"environment": [environment]},
    values={
        "region": HelmValue(
            "The region of the records (empty: none)",
            default="",
            targets=[("ConfigMap/shop-settings", "/data/region")],
            objects=[region],
        ),
        "audit.sinks": HelmValue(
            "Where audit records go (empty: no audit)",
            default=[],
            objects=["ConfigMap/shop-audit"],
        ),
    },
)
