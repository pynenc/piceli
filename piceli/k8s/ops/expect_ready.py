"""Workloads a release applies but expects not to become ready.

A release waits until every workload is ready and fails when its pods cannot
start. A workload that is broken on purpose (an alert test, a demo of a known
fault) would make every run fail. Its metadata carries
``piceli.io/expect-ready: "false"`` (``expect_ready=False`` on a typed App
workload), and the release then applies it, does not wait for it and does not
report its pods as a failure.

Like ``piceli.io/roll-on-change``, the marker is an instruction, not cluster
state. :func:`take_expect_ready` removes it from the object and keeps it as
:attr:`~piceli.k8s.ops.plan.ResourceIntent.expect_ready`, so adding it alone
changes no live object and replaces no pod. The plan names the workload
(``expected_not_ready``, part of the plan hash) and the result says whether it
was ready when the run ended.
"""

from __future__ import annotations

import dataclasses
from collections.abc import Iterable, Mapping
from typing import Any

from piceli.k8s.ops.plan import DeploymentComposition, ResourceIntent

#: Workload annotation; ``"false"`` declares that it is not expected to be ready.
EXPECT_READY_ANNOTATION = "piceli.io/expect-ready"
#: ``(apiVersion, kind)`` of what a release waits for pod by pod. A CronJob is
#: ready as soon as it exists, so the marker would mean nothing there.
WAITED_WORKLOADS = frozenset(
    {
        ("apps/v1", "Deployment"),
        ("apps/v1", "StatefulSet"),
        ("apps/v1", "DaemonSet"),
        ("batch/v1", "Job"),
        ("v1", "Pod"),
    }
)


def _taken(resource: ResourceIntent) -> ResourceIntent:
    manifest = resource.manifest
    metadata = manifest.get("metadata") or {}
    annotations = dict(metadata.get("annotations") or {})
    value = annotations.pop(EXPECT_READY_ANNOTATION, None)
    if value is None:
        return resource
    name = f"{resource.ref.kind}/{resource.ref.name}"
    if (resource.ref.api_version, resource.ref.kind) not in WAITED_WORKLOADS:
        raise ValueError(
            f"{name}: {EXPECT_READY_ANNOTATION} belongs on a Deployment, "
            "StatefulSet, DaemonSet, Job or Pod; a release waits for no pods of "
            "any other kind"
        )
    if value not in ("true", "false"):
        raise ValueError(f'{name}: {EXPECT_READY_ANNOTATION} must be "true" or "false"')
    if annotations:
        metadata["annotations"] = annotations
    else:
        metadata.pop("annotations", None)
    return dataclasses.replace(
        resource.with_manifest(manifest), expect_ready=value == "true"
    )


def take_expect_ready(composition: DeploymentComposition) -> DeploymentComposition:
    """Move every ``piceli.io/expect-ready`` marker from the object to the intent.

    :raises ValueError: on a kind a release does not wait for, or a value that
        is neither ``"true"`` nor ``"false"``.
    """
    return dataclasses.replace(
        composition,
        components=tuple(
            dataclasses.replace(
                component, resources=tuple(map(_taken, component.resources))
            )
            for component in composition.components
        ),
    )


def expected_not_ready(actions: Iterable[Mapping[str, Any]]) -> list[dict[str, str]]:
    """``{kind, name}`` of the compact plan ``actions`` that carry the mark."""
    return [
        {"kind": str(item["kind"]), "name": str(item["name"])}
        for item in actions
        if item.get("expected_not_ready")
    ]


def describe(item: Mapping[str, Any]) -> str:
    """One line for people about one entry of a result's ``expected_not_ready``."""
    name = f"{item.get('kind')}/{item.get('name')}"
    at = f" at {item['at']}" if item.get("at") else ""
    if item.get("ready") is True:
        return f"{name}: ready{at}, although it is declared expected not ready"
    if item.get("ready") is False:
        return f"{name}: not ready{at}, as declared (not waited for, not a failure)"
    return f"{name}: declared expected not ready (applied, not waited for)"
