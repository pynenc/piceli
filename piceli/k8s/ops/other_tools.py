"""Which other deployment tool manages a live object.

Helm, Argo CD and Flux leave marks on the objects they write: annotations,
labels and field manager names. ``piceli apply`` reads those marks before it
plans, because two tools that both write one object undo each other.

Importing this module is side-effect free.
"""

from __future__ import annotations

from collections.abc import Mapping, Set
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from piceli.k8s.ops.plan import ObservedResource

_HELM_RELEASE = "meta.helm.sh/release-name"
_ARGO_TRACKING = "argocd.argoproj.io/tracking-id"
_FLUX_LABELS = (
    ("kustomize.toolkit.fluxcd.io/name", "Kustomization"),
    ("helm.toolkit.fluxcd.io/name", "HelmRelease"),
)
_ARGO_MANAGERS = frozenset({"argocd-controller", "argocd-application-controller"})
_FLUX_MANAGERS = frozenset({"kustomize-controller", "helm-controller"})


@dataclass(frozen=True)
class OwningTool:
    """The tool, and what it calls the thing that holds the object.

    ``gitops``: the tool reconciles, so it undoes any change made elsewhere.
    """

    tool: str
    name: str
    gitops: bool

    def __str__(self) -> str:
        return f"{self.tool} ({self.name})" if self.name else self.tool


def owning_tool(resource: ObservedResource) -> OwningTool | None:
    """The tool that manages ``resource``, or ``None``.

    Argo CD and Flux win over Helm: both can install Helm charts, and then
    they are the ones that write the object again.
    """
    return tool_of(
        resource.intent.manifest.get("metadata") or {},
        {entry.manager for entry in resource.field_managers},
    )


def tool_of(metadata: Mapping[str, Any], managers: Set[str]) -> OwningTool | None:
    """:func:`owning_tool` from an object's metadata and field manager names."""
    annotations = _strings(metadata.get("annotations"))
    labels = _strings(metadata.get("labels"))
    if _ARGO_TRACKING in annotations or managers & _ARGO_MANAGERS:
        application = annotations.get(_ARGO_TRACKING, "").partition(":")[0]
        return OwningTool(
            "Argo CD", f"application {application}" if application else "", True
        )
    for label, kind in _FLUX_LABELS:
        if label in labels:
            return OwningTool("Flux", f"{kind} {labels[label]}", True)
    if managers & _FLUX_MANAGERS:
        return OwningTool("Flux", "", True)
    if _HELM_RELEASE in annotations:
        return OwningTool("Helm", f"release {annotations[_HELM_RELEASE]}", False)
    return None


def _strings(value: object) -> dict[str, str]:
    if not isinstance(value, Mapping):
        return {}
    return {str(key): str(item) for key, item in value.items()}
