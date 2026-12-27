"""Install and remove the GitOps controller: render, plan with a hash, apply.

``piceli gitops enable`` renders the controller's objects
(:func:`render_controller`), plans them against the live cluster
(:func:`plan_objects`: ``create``, ``apply`` or ``no-op`` per object) and
applies the plan only when the caller presents its hash. ``piceli gitops
disable`` plans the deletion of the same objects the same way; it never
deletes an environment, the namespace or (without ``delete_state``) the
state volume.

What the controller is allowed to do (the least it needs):

- in its namespace (Role): ConfigMaps (status, requests), Leases, Jobs,
  Pods and their logs, PersistentVolumeClaims and Events: the cluster
  build Jobs and their caches run here;
- cluster-wide (ClusterRole ``piceli-gitops``): read nodes (build and
  delivery facts); create, read and delete namespaces (one per branch);
  read and delete persistent volumes (a branch teardown removes the volumes
  bound to its claims); and
  create RoleBindings that bind **only** the ``piceli-gitops-deployer``
  ClusterRole (the ``bind`` verb is limited to that name), which is how it
  gets rights inside each environment's namespace and nowhere else;
- ``piceli-gitops-deployer`` (a ClusterRole used only through those
  RoleBindings): the namespaced kinds an app deploys, the ``scale``
  subresource of Deployments and StatefulSets (restore points) and reads of
  ``metrics.k8s.io`` pods and nodes (so a release can grant them to its own
  Role);
- with ``cluster_rbac=True`` (the owner's opt-in, for apps that declare
  ClusterRoles): ClusterRoles and ClusterRoleBindings too.

The Git credentials stay in the owner's Secret: the Deployment mounts it as
files; nothing here reads it, and the ConfigMap never holds a credential.

The controller's age identity (0.109.0) is the Secret
:data:`SOPS_AGE_SECRET`, mounted optional at :data:`SOPS_AGE_DIR` with
``SOPS_AGE_KEY_FILE`` pointing at it, so a composition's ``Sops(...)``
secret sources decrypt in the cluster. ``gitops enable`` writes it from the
local credential ``<cluster>-gitops-age`` (:func:`render_sops_age_secret`);
a plan hashes and shows only a SHA-256 of its value (:func:`redacted`).

Importing this module is side-effect free.
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import re
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from piceli.gitops import GitOpsError
from piceli.gitops.config import ControllerConfig
from piceli.integrity import ENV as SELF_CHECK_ENV
from piceli.integrity import MANIFEST as SELF_CHECK_MANIFEST

PLAN_SCHEMA = "piceli.gitops-install-plan.v1"
NAME = "piceli-gitops"
DEPLOYER = "piceli-gitops-deployer"
STATE_CLAIM = "piceli-gitops-state"
CONFIG_MAP = "piceli-gitops-config"
MANAGED = {"app.kubernetes.io/managed-by": "piceli", "piceli.io/component": "gitops"}
ENV_LABEL = "piceli.io/gitops-env"
CONFIG_DIR = "/etc/piceli-gitops"
STATE_DIR = "/var/lib/piceli-gitops"
CREDENTIALS_DIR = "/var/run/piceli-gitops/git"
#: 0.109.0: the Secret holding the controller's age identity (``keys.txt``,
#: what ``age-keygen`` writes), mounted optional: without it the pod starts
#: and only a ``Sops(...)`` source fails (it cannot decrypt).
SOPS_AGE_SECRET = "piceli-sops-age"
SOPS_AGE_KEY = "keys.txt"
SOPS_AGE_DIR = "/var/run/piceli/sops-age"
SOPS_AGE_KEY_FILE = f"{SOPS_AGE_DIR}/{SOPS_AGE_KEY}"
#: The variable sops reads its age identities from (a file, never the key).
SOPS_AGE_ENV = "SOPS_AGE_KEY_FILE"
_IMAGE = re.compile(r"[a-z0-9][a-z0-9./:_-]*@sha256:[0-9a-f]{64}")
_QUANTITY = re.compile(r"[0-9]+(?:Ki|Mi|Gi|Ti)")
_NAME = re.compile(r"[a-z0-9](?:[-a-z0-9.]{0,251}[a-z0-9])?")
_RBAC = "rbac.authorization.k8s.io"

#: Namespaced resources an app deploys (the deployer role).
DEPLOYER_RULES: tuple[dict[str, Any], ...] = (
    {
        "apiGroups": [""],
        "resources": [
            "configmaps", "secrets", "services", "serviceaccounts",
            "persistentvolumeclaims", "pods", "pods/log", "pods/exec",
            "pods/portforward", "events", "resourcequotas", "limitranges",
        ],
        "verbs": ["get", "list", "watch", "create", "update", "patch", "delete"],
    },
    {
        "apiGroups": ["apps"],
        "resources": ["deployments", "statefulsets", "daemonsets", "replicasets"],
        "verbs": ["get", "list", "watch", "create", "update", "patch", "delete"],
    },
    {
        # Restore points scale workloads down and back up.
        "apiGroups": ["apps"],
        "resources": ["deployments/scale", "statefulsets/scale"],
        "verbs": ["get", "update", "patch"],
    },
    {
        # Read only; lets a release grant metrics reads to its own Role
        # (the API refuses a Role wider than its creator: an escalation).
        "apiGroups": ["metrics.k8s.io"],
        "resources": ["pods", "nodes"],
        "verbs": ["get", "list", "watch"],
    },
    {
        # Checks.http and Checks.metric reach their target through the API
        # server proxy (no kubectl in the controller image): GET only.
        "apiGroups": [""],
        "resources": ["services/proxy", "pods/proxy"],
        "verbs": ["get"],
    },
    {
        "apiGroups": ["batch"],
        "resources": ["jobs", "cronjobs"],
        "verbs": ["get", "list", "watch", "create", "update", "patch", "delete"],
    },
    {
        "apiGroups": ["networking.k8s.io"],
        "resources": ["networkpolicies", "ingresses"],
        "verbs": ["get", "list", "watch", "create", "update", "patch", "delete"],
    },
    {
        "apiGroups": ["policy"],
        "resources": ["poddisruptionbudgets"],
        "verbs": ["get", "list", "watch", "create", "update", "patch", "delete"],
    },
    {
        "apiGroups": ["autoscaling"],
        "resources": ["horizontalpodautoscalers"],
        "verbs": ["get", "list", "watch", "create", "update", "patch", "delete"],
    },
    {
        "apiGroups": [_RBAC],
        "resources": ["roles", "rolebindings"],
        "verbs": ["get", "list", "watch", "create", "update", "patch", "delete"],
    },
    {
        "apiGroups": ["coordination.k8s.io"],
        "resources": ["leases"],
        "verbs": ["get", "list", "watch", "create", "update", "patch", "delete"],
    },
)  # fmt: skip


#: The rule ``cluster_rbac=True`` (``gitops enable --cluster-rbac``) adds to
#: the controller's ClusterRole.
CLUSTER_RBAC_RULE: dict[str, Any] = {
    "apiGroups": [_RBAC],
    "resources": ["clusterroles", "clusterrolebindings"],
    "verbs": ["get", "list", "watch", "create", "update", "patch", "delete", "bind", "escalate"],
}  # fmt: skip

#: The rule ``delete_volumes=True`` (``gitops enable --delete-volumes``,
#: ``Controller(delete_volumes=True)``) adds: branch teardown deletes the
#: PersistentVolumes bound to the environment's claims (a ``Retain`` storage
#: class keeps them otherwise). Kubernetes cannot narrow it to those volumes,
#: so it is the owner's opt-in; without it teardown reports them.
VOLUME_DELETE_RULE: dict[str, Any] = {
    "apiGroups": [""],
    "resources": ["persistentvolumes"],
    "verbs": ["delete"],
}

#: 0.134.0: the cluster-wide kinds ``--cluster-rbac`` covers (they need
#: ``bind`` and ``escalate``); ``--chart-cluster-kinds`` adds the others.
CHART_KINDS_BY_CLUSTER_RBAC = ("ClusterRole", "ClusterRoleBinding")


def chart_kind_rule(kind: str) -> dict[str, Any]:
    """The rule for one cluster-wide kind a chart may create (0.134.0,
    ``gitops enable --chart-cluster-kinds``). One rule per kind, so ``cluster
    init`` recognises and keeps exactly the ones the owner chose."""
    from piceli.envs.chart_rules import CLUSTER_KIND_VERBS, CLUSTER_KINDS

    group, resource = CLUSTER_KINDS[kind]
    return {
        "apiGroups": [group],
        "resources": [resource],
        "verbs": list(CLUSTER_KIND_VERBS),
    }


def live_chart_kinds(role: Mapping[str, Any] | None) -> tuple[str, ...]:
    """The kinds whose :func:`chart_kind_rule` a live ``piceli-gitops``
    ClusterRole holds."""
    from piceli.envs.chart_rules import CLUSTER_KINDS

    rules = (role or {}).get("rules") or ()
    return tuple(
        kind
        for kind in sorted(CLUSTER_KINDS)
        if kind not in CHART_KINDS_BY_CLUSTER_RBAC
        and any(_subset(chart_kind_rule(kind), rule) for rule in rules)
    )


#: Pod-template annotation of the controller's Deployment: the hash of its
#: configuration, so a changed configuration rolls the controller.
CONFIG_HASH_ANNOTATION = "piceli.io/config-hash"


def has_cluster_rbac(role: Mapping[str, Any] | None) -> bool:
    """Whether a live ``piceli-gitops`` ClusterRole holds :data:`CLUSTER_RBAC_RULE`."""
    rules = (role or {}).get("rules") or ()
    return any(_subset(CLUSTER_RBAC_RULE, rule) for rule in rules)


def has_volume_delete(role: Mapping[str, Any] | None) -> bool:
    """Whether a live ``piceli-gitops`` ClusterRole holds :data:`VOLUME_DELETE_RULE`."""
    rules = (role or {}).get("rules") or ()
    return any(_subset(VOLUME_DELETE_RULE, rule) for rule in rules)


@dataclass(frozen=True)
class InstallSettings:
    """How the controller runs (the ``enable`` options besides the config).

    :param image: The Piceli image, pinned by digest (``repo@sha256:…``).
    :param credentials_secret: The Secret with the Git credentials
        (``username``/``password`` or ``ssh-privatekey``/``known_hosts``).
    :param storage: Size of the state volume.
    :param storage_class: Its StorageClass (default: the cluster's).
    :param cluster_rbac: Allow ClusterRoles/ClusterRoleBindings (apps that
        declare cluster-scoped RBAC).
    :param delete_volumes: Let branch teardown delete the PersistentVolumes
        bound to the environment's claims (:data:`VOLUME_DELETE_RULE`).
    :param node: Pin the controller to this node (``kubernetes.io/hostname``,
        a composition's ``Controller(on=)``); default: any node.
    :param chart_kinds: 0.134.0: the cluster-wide kinds the charts of the
        composition may create (:func:`chart_kind_rule`).
    """

    image: str
    credentials_secret: str | None = None
    storage: str = "10Gi"
    storage_class: str | None = None
    cluster_rbac: bool = False
    node: str | None = None
    delete_volumes: bool = False
    chart_kinds: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if not _IMAGE.fullmatch(self.image):
            raise GitOpsError(
                "gitops-image-unpinned",
                "--image must be pinned by digest: registry/repo@sha256:<64 hex>",
            )
        if self.credentials_secret is not None and not _NAME.fullmatch(
            self.credentials_secret
        ):
            raise GitOpsError(
                "gitops-config-invalid", "invalid --credentials-secret name"
            )
        if not _QUANTITY.fullmatch(self.storage):
            raise GitOpsError("gitops-config-invalid", "--storage must be like 10Gi")
        if self.storage_class is not None and not _NAME.fullmatch(self.storage_class):
            raise GitOpsError("gitops-config-invalid", "invalid --storage-class")
        if self.node is not None and not _NAME.fullmatch(self.node):
            raise GitOpsError("gitops-config-invalid", "invalid controller node")

    def to_dict(self) -> dict[str, Any]:
        body: dict[str, Any] = {
            "image": self.image,
            "credentials_secret": self.credentials_secret,
            "storage": self.storage,
            "storage_class": self.storage_class,
            "cluster_rbac": self.cluster_rbac,
        }
        if self.node is not None:
            body["node"] = self.node
        if self.delete_volumes:
            body["delete_volumes"] = True
        if self.chart_kinds:
            body["chart_kinds"] = list(self.chart_kinds)
        return body


def _meta(name: str, namespace: str | None = None) -> dict[str, Any]:
    meta: dict[str, Any] = {"name": name, "labels": dict(MANAGED)}
    if namespace is not None:
        meta["namespace"] = namespace
    return meta


def render_controller(
    config: ControllerConfig | Any, settings: InstallSettings
) -> list[dict[str, Any]]:
    """The controller's objects, in apply order.

    ``config`` is a :class:`ControllerConfig` or a composition's
    :class:`piceli.infra.controller.CompositionConfig` (its ``namespace`` and
    ``to_dict()`` are used).
    """
    return (
        render_foundation(
            config.namespace,
            storage=settings.storage,
            storage_class=settings.storage_class,
            cluster_rbac=settings.cluster_rbac,
            delete_volumes=settings.delete_volumes,
            chart_kinds=settings.chart_kinds,
        )
        + _cluster_secrets_access(config)
        + _render_workload(config, settings)
    )


#: The Role (and binding) letting the controller read the credential Secrets
#: of the other clusters of its composition (0.15).
CLUSTERS_ROLE = f"{NAME}-clusters"


def _cluster_secrets_access(config: Any) -> list[dict[str, Any]]:
    """``get`` on exactly the other clusters' credential Secrets (none: nothing).

    Only for a composition with several clusters, so other installs (and
    their plan hashes) are unchanged.
    """
    composition = getattr(config, "composition", None)
    others = (
        (composition or {}).get("clusters")
        if isinstance(composition, Mapping)
        else None
    )
    if not others:
        return []
    from piceli.infra.multicluster import cluster_secret_names

    ns = config.namespace
    names = cluster_secret_names([str(item["name"]) for item in others])
    return [
        {
            "apiVersion": f"{_RBAC}/v1",
            "kind": "Role",
            "metadata": _meta(CLUSTERS_ROLE, ns),
            "rules": [
                {
                    "apiGroups": [""],
                    "resources": ["secrets"],
                    "resourceNames": names,
                    "verbs": ["get"],
                }
            ],
        },
        {
            "apiVersion": f"{_RBAC}/v1",
            "kind": "RoleBinding",
            "metadata": _meta(CLUSTERS_ROLE, ns),
            "roleRef": {"apiGroup": _RBAC, "kind": "Role", "name": CLUSTERS_ROLE},
            "subjects": [{"kind": "ServiceAccount", "name": NAME, "namespace": ns}],
        },
    ]


def render_foundation(
    namespace: str,
    *,
    storage: str = "10Gi",
    storage_class: str | None = None,
    cluster_rbac: bool = False,
    delete_volumes: bool = False,
    chart_kinds: Sequence[str] = (),
) -> list[dict[str, Any]]:
    """What the controller needs before it runs: namespace, identity, RBAC, state.

    ``piceli cluster init`` installs these; ``piceli gitops enable`` adds the
    configuration and the Deployment (:func:`render_controller` = both).
    """
    ns = namespace
    cluster_rules: list[dict[str, Any]] = [
        {"apiGroups": [""], "resources": ["nodes"], "verbs": ["get", "list", "watch"]},
        {
            "apiGroups": [""],
            "resources": ["namespaces"],
            "verbs": ["get", "list", "watch", "create", "patch", "delete"],
        },
        {
            # Branch teardown finds the volumes bound to the environment's
            # claims; deleting them is the opt-in VOLUME_DELETE_RULE.
            "apiGroups": [""],
            "resources": ["persistentvolumes"],
            "verbs": ["get", "list"],
        },
        {
            # Branch environments with allow_api: the API server's addresses
            # (only the EndpointSlice named `kubernetes`).
            "apiGroups": ["discovery.k8s.io"],
            "resources": ["endpointslices"],
            "resourceNames": ["kubernetes"],
            "verbs": ["get"],
        },
        {
            "apiGroups": [_RBAC],
            "resources": ["rolebindings"],
            "verbs": ["get", "list", "create", "patch", "delete"],
        },
        {
            "apiGroups": [_RBAC],
            "resources": ["clusterroles"],
            "resourceNames": [DEPLOYER],
            "verbs": ["bind"],
        },
    ]
    if cluster_rbac:
        cluster_rules.append(dict(CLUSTER_RBAC_RULE))
    if delete_volumes:
        cluster_rules.append(dict(VOLUME_DELETE_RULE))
    cluster_rules += [chart_kind_rule(kind) for kind in chart_kinds]
    own_rules = [
        {
            "apiGroups": [""],
            "resources": ["configmaps", "persistentvolumeclaims", "pods", "pods/log", "events"],
            "verbs": ["get", "list", "watch", "create", "update", "patch", "delete"],
        },
        # The in-cluster registry's claim use (``du`` in its pod), published
        # in the status for the UI, which has no exec grant.
        {"apiGroups": [""], "resources": ["pods/exec"], "verbs": ["get", "create"]},
        {
            "apiGroups": ["batch"],
            "resources": ["jobs"],
            "verbs": ["get", "list", "watch", "create", "update", "patch", "delete"],
        },
        {
            "apiGroups": ["coordination.k8s.io"],
            "resources": ["leases"],
            "verbs": ["get", "list", "watch", "create", "update", "patch", "delete"],
        },
    ]  # fmt: skip
    claim: dict[str, Any] = {
        "accessModes": ["ReadWriteOnce"],
        "resources": {"requests": {"storage": storage}},
    }
    if storage_class:
        claim["storageClassName"] = storage_class
    subject = [{"kind": "ServiceAccount", "name": NAME, "namespace": ns}]
    return [
        {"apiVersion": "v1", "kind": "Namespace", "metadata": _meta(ns)},
        {"apiVersion": "v1", "kind": "ServiceAccount", "metadata": _meta(NAME, ns)},
        {
            "apiVersion": f"{_RBAC}/v1",
            "kind": "Role",
            "metadata": _meta(NAME, ns),
            "rules": own_rules,
        },
        {
            "apiVersion": f"{_RBAC}/v1",
            "kind": "RoleBinding",
            "metadata": _meta(NAME, ns),
            "roleRef": {"apiGroup": _RBAC, "kind": "Role", "name": NAME},
            "subjects": subject,
        },
        {
            "apiVersion": f"{_RBAC}/v1",
            "kind": "ClusterRole",
            "metadata": _meta(NAME),
            "rules": cluster_rules,
        },
        {
            "apiVersion": f"{_RBAC}/v1",
            "kind": "ClusterRoleBinding",
            "metadata": _meta(NAME),
            "roleRef": {"apiGroup": _RBAC, "kind": "ClusterRole", "name": NAME},
            "subjects": subject,
        },
        {
            "apiVersion": f"{_RBAC}/v1",
            "kind": "ClusterRole",
            "metadata": _meta(DEPLOYER),
            "rules": [dict(rule) for rule in DEPLOYER_RULES],
        },
        {
            "apiVersion": "v1",
            "kind": "PersistentVolumeClaim",
            "metadata": _meta(STATE_CLAIM, ns),
            "spec": claim,
        },
    ]


def _render_workload(
    config: ControllerConfig | Any, settings: InstallSettings
) -> list[dict[str, Any]]:
    """The controller's configuration and Deployment."""
    ns = config.namespace
    volumes: list[dict[str, Any]] = [
        {"name": "config", "configMap": {"name": CONFIG_MAP}},
        {"name": "state", "persistentVolumeClaim": {"claimName": STATE_CLAIM}},
        {"name": "tmp", "emptyDir": {}},
    ]
    mounts: list[dict[str, Any]] = [
        {"name": "config", "mountPath": CONFIG_DIR, "readOnly": True},
        {"name": "state", "mountPath": STATE_DIR},
        {"name": "tmp", "mountPath": "/tmp"},
    ]
    args = [
        "gitops", "run",
        "--config", f"{CONFIG_DIR}/config.json",
        "--state-dir", STATE_DIR,
        "--service-account",
        "--namespace", ns,
    ]  # fmt: skip
    if settings.credentials_secret:
        volumes.append(
            {
                "name": "git-credentials",
                "secret": {
                    "secretName": settings.credentials_secret,
                    "defaultMode": 0o400,
                },
            }
        )
        mounts.append(
            {"name": "git-credentials", "mountPath": CREDENTIALS_DIR, "readOnly": True}
        )
        args += ["--credentials-dir", CREDENTIALS_DIR]
    # 0.109.0: the cluster's age identity for sops; optional, so a cluster
    # without one runs as before. The kubelet updates the file in place when
    # the Secret changes (also when it appears later) and sops reads it on
    # each run, so a new identity needs no restart.
    volumes.append(
        {
            "name": "sops-age",
            "secret": {
                "secretName": SOPS_AGE_SECRET,
                "defaultMode": 0o400,
                "optional": True,
            },
        }
    )
    mounts.append({"name": "sops-age", "mountPath": SOPS_AGE_DIR, "readOnly": True})
    # 0.16 Controller(telemetry=Otlp(...)): the headers and CA Secrets are
    # mounted as files (piceli.gitops.otel reads them); never their values.
    from piceli.gitops.otel import CA_DIR, HEADERS_DIR

    telemetry = getattr(config, "telemetry", None) or {}
    for key, volume, path in (
        ("headers_secret", "otlp-headers", HEADERS_DIR),
        ("ca_secret", "otlp-ca", CA_DIR),
    ):
        secret = telemetry.get(key)
        if secret:
            volumes.append(
                {"name": volume, "secret": {"secretName": secret, "defaultMode": 0o440}}
            )
            mounts.append({"name": volume, "mountPath": path, "readOnly": True})
    # 0.83.0 Controller(candidate=Candidate(copies=(CandidateCopy(credentials=
    # SECRET)))): each Secret is mounted as files (the key credentials.json);
    # the controller reads the file, never an environment variable. The mount
    # is optional: a missing Secret fails that candidate (reason
    # candidate-credentials-missing), never the controller pod.
    from piceli.gitops.candidates import CREDENTIALS_DIR as CANDIDATE_CREDENTIALS_DIR

    composition = getattr(config, "composition", None) or {}
    declared = ((composition.get("cluster") or {}).get("controller") or {}).get(
        "candidate"
    ) or {}
    candidate_secrets = sorted(
        {
            str(item["credentials"])
            for item in declared.get("copies") or ()
            if item.get("credentials")
        }
    )
    for number, candidate_secret in enumerate(candidate_secrets):
        name = f"candidate-credentials-{number}"
        volumes.append(
            {
                "name": name,
                "secret": {
                    "secretName": candidate_secret,
                    "defaultMode": 0o400,
                    "optional": True,
                },
            }
        )
        mounts.append(
            {
                "name": name,
                "mountPath": f"{CANDIDATE_CREDENTIALS_DIR}/{candidate_secret}",
                "readOnly": True,
            }
        )
    # 0.28.0 Controller(alarms=Alarms(secret=...)): each variable a target
    # names comes from the Secret's key of that name (optional: a missing
    # key fails that send, visible in the status, never the controller).
    alarm_env: list[dict[str, Any]] = []
    alarms = getattr(config, "alarms", None)
    if alarms and alarms.get("secret"):
        from piceli.gitops.alarms import Alarms

        found = Alarms.from_dict(alarms)
        alarm_env = [
            {
                "name": variable,
                "valueFrom": {
                    "secretKeyRef": {
                        "name": found.secret,
                        "key": variable,
                        "optional": True,
                    }
                },
            }
            for variable in found.variables
        ]
    # 0.134.0: a chart environment's values read from Secrets are files for
    # Helm for a moment: in memory, never on the node's disk.
    chart_env: list[dict[str, Any]] = []
    if any(item.get("chart") for item in composition.get("environments") or ()):
        from piceli.envs.chart_rules import TMPDIR, TMPDIR_ENV

        volumes.append(
            {"name": "chart", "emptyDir": {"medium": "Memory", "sizeLimit": "64Mi"}}
        )
        mounts.append({"name": "chart", "mountPath": TMPDIR})
        chart_env = [{"name": TMPDIR_ENV, "value": TMPDIR}]
    selector = {"app.kubernetes.io/name": NAME}
    config_json = json.dumps(config.to_dict(), sort_keys=True, indent=2)
    config_hash = "sha256:" + hashlib.sha256(config_json.encode()).hexdigest()
    deployment: dict[str, Any] = {
        "apiVersion": "apps/v1",
        "kind": "Deployment",
        "metadata": _meta(NAME, ns),
        "spec": {
            "replicas": 1,
            "strategy": {"type": "Recreate"},
            "selector": {"matchLabels": selector},
            "template": {
                "metadata": {
                    "labels": {**selector, **MANAGED},
                    # The ConfigMap is read at start: a new config rolls the pod.
                    "annotations": {CONFIG_HASH_ANNOTATION: config_hash},
                },
                "spec": {
                    "serviceAccountName": NAME,
                    "securityContext": {
                        "runAsNonRoot": True,
                        "runAsUser": 65532,
                        "runAsGroup": 65532,
                        "fsGroup": 65532,
                        "seccompProfile": {"type": "RuntimeDefault"},
                    },
                    "containers": [
                        {
                            "name": "controller",
                            "image": settings.image,
                            "imagePullPolicy": "IfNotPresent",
                            "command": ["piceli"],
                            "args": args,
                            "env": [
                                {"name": "HOME", "value": "/tmp"},
                                {"name": "TMPDIR", "value": "/tmp"},
                                # 0.15.1: verify the image's files at start.
                                {"name": SELF_CHECK_ENV, "value": SELF_CHECK_MANIFEST},
                                # 0.109.0: sops finds the mounted identity.
                                {"name": SOPS_AGE_ENV, "value": SOPS_AGE_KEY_FILE},
                                *alarm_env,
                                *chart_env,
                            ],
                            # A crash's last log lines become the container's
                            # last message: `cluster status` shows them.
                            "terminationMessagePolicy": "FallbackToLogsOnError",
                            "resources": {
                                "requests": {"cpu": "100m", "memory": "256Mi"},
                                "limits": {"memory": "1Gi"},
                            },
                            "securityContext": {
                                "allowPrivilegeEscalation": False,
                                "readOnlyRootFilesystem": True,
                                "capabilities": {"drop": ["ALL"]},
                            },
                            "volumeMounts": mounts,
                        }
                    ],
                    "volumes": volumes,
                },
            },
        },
    }
    if settings.node is not None:
        pod = deployment["spec"]["template"]["spec"]
        pod["nodeSelector"] = {"kubernetes.io/hostname": settings.node}
        # Pinned by name: a control-plane node is a deliberate choice.
        pod["tolerations"] = [
            {
                "key": "node-role.kubernetes.io/control-plane",
                "operator": "Exists",
                "effect": "NoSchedule",
            }
        ]
    return [
        {
            "apiVersion": "v1",
            "kind": "ConfigMap",
            "metadata": _meta(CONFIG_MAP, ns),
            "data": {"config.json": config_json},
        },
        deployment,
    ]


def render_sops_age_secret(namespace: str, identity: str) -> dict[str, Any]:
    """The Secret :data:`SOPS_AGE_SECRET` holding ``identity`` (0.109.0).

    ``identity`` is an age X25519 identity (``AGE-SECRET-KEY-1…``), the
    local credential ``<cluster>-gitops-age``; ``keys.txt`` holds it on one
    line. Never print the result: :func:`redacted` is what may be shown.
    """
    text = identity.strip() + "\n"
    return {
        "apiVersion": "v1",
        "kind": "Secret",
        "metadata": _meta(SOPS_AGE_SECRET, namespace),
        "type": "Opaque",
        "data": {SOPS_AGE_KEY: base64.b64encode(text.encode()).decode()},
    }


def redacted(manifest: Mapping[str, Any]) -> dict[str, Any]:
    """``manifest`` with each value of a Secret replaced by its SHA-256 (0.109.0).

    What a plan hashes: a changed value still changes the plan hash, and no
    plan, hash input or message carries the value itself.
    """
    body = dict(manifest)
    if body.get("kind") != "Secret":
        return body
    for field_name in ("data", "stringData"):
        values = body.get(field_name)
        if isinstance(values, Mapping):
            body[field_name] = {
                key: "sha256:" + hashlib.sha256(str(value).encode()).hexdigest()
                for key, value in values.items()
            }
    return body


# ---------------------------------------------------------------- the API

_PLURALS = {
    "Namespace": "namespaces",
    "ServiceAccount": "serviceaccounts",
    "ConfigMap": "configmaps",
    "Secret": "secrets",
    "PersistentVolumeClaim": "persistentvolumeclaims",
    "Deployment": "deployments",
    "DaemonSet": "daemonsets",
    "Service": "services",
    "Job": "jobs",
    "NetworkPolicy": "networkpolicies",
    "Role": "roles",
    "RoleBinding": "rolebindings",
    "ClusterRole": "clusterroles",
    "ClusterRoleBinding": "clusterrolebindings",
    "DNSConfig": "dnsconfigs",  # 0.108.0: Tailscale operator
}
CLUSTER_KINDS = frozenset(
    {"Namespace", "ClusterRole", "ClusterRoleBinding", "DNSConfig"}
)


def object_path(manifest: Mapping[str, Any], *, collection: bool = False) -> str:
    kind = manifest["kind"]
    api = manifest["apiVersion"]
    root = f"/api/{api}" if "/" not in api else f"/apis/{api}"
    plural = _PLURALS[kind]
    meta = manifest["metadata"]
    base = (
        f"{root}/{plural}"
        if kind in CLUSTER_KINDS
        else f"{root}/namespaces/{meta['namespace']}/{plural}"
    )
    return base if collection else f"{base}/{meta['name']}"


_METHOD_VERBS = {
    "POST": "create",
    "PATCH": "patch",
    "PUT": "update",
    "DELETE": "delete",
}


def asked_for(path: str, method: str) -> dict[str, Any]:
    """The verb, resource and namespace of a request Piceli makes (not the answer)."""
    parts = [part for part in path.split("?", 1)[0].split("/") if part]
    rest = parts[2:] if parts[:1] == ["api"] else parts[3:]
    namespace = None
    if len(rest) >= 3 and rest[0] == "namespaces":
        namespace, rest = rest[1], rest[2:]
    resource = rest[0] if rest else ""
    if len(rest) > 2:
        resource = f"{resource}/{rest[2]}"
    verb = ("get" if len(rest) > 1 else "list") if method == "GET" else None
    return {
        "verb": verb or _METHOD_VERBS.get(method, method.lower()),
        "resource": resource,
        "namespace": namespace,
    }


def api_reason(error: Any) -> str | None:
    """The API server's own reason for refusing a request (its ``Status``
    ``message``), at most 300 characters; ``None`` when it gave none."""
    body = getattr(error, "body", None)
    if isinstance(body, bytes):
        body = body.decode("utf-8", "replace")
    try:
        status = json.loads(body) if isinstance(body, str) and body else None
    except ValueError:
        return None
    message = status.get("message") if isinstance(status, dict) else None
    if not isinstance(message, str) or not message.strip():
        return None
    message = " ".join(message.split())
    return message if len(message) <= 300 else message[:297] + "..."


def _rbac_denied(status: int, reason: str | None) -> bool:
    """A 401, or a 403 that RBAC gave (``User "x" cannot patch ...``); an
    admission refusal is a 403 too, with another reason (0.92.0)."""
    if status == 401:
        return True
    return status == 403 and (reason is None or " cannot " in f" {reason} ")


class Api:
    """A tiny JSON client on a Kubernetes ``ApiClient`` (explicit kubeconfig)."""

    def __init__(
        self,
        client: Any,
        *,
        request_seconds: float = 10.0,
        field_manager: str = "piceli-gitops",
    ) -> None:
        self.client = client
        self.request_seconds = request_seconds
        self.field_manager = field_manager

    def call(
        self,
        path: str,
        method: str,
        body: Any = None,
        content: str = "application/json",
        *,
        missing_ok: bool = True,
    ) -> Any:
        """The JSON answer of one request; ``None`` for a 404 that may be.

        :raises ClusterUnreachable: no whole answer came (0.139.0: also when
            the body did not follow its headers in time), or the server was
            too busy; a :class:`GitOpsError` like every refusal."""
        from kubernetes.client.exceptions import ApiException
        from urllib3.exceptions import HTTPError

        from piceli.gitops.state import NO_ANSWER, ClusterUnreachable

        try:
            response = self.client.call_api(
                path,
                method,
                query_params=(
                    [("fieldManager", self.field_manager)]
                    if method in {"POST", "PATCH"}
                    else []
                ),
                header_params={"Accept": "application/json", "Content-Type": content},
                body=body,
                auth_settings=["BearerToken"],
                _preload_content=False,
                _request_timeout=self.request_seconds,
            )
            raw = response[0] if isinstance(response, tuple) else response
            data = raw.data  # not preloaded: the body is read here
        except ApiException as error:
            if error.status == 404 and missing_ok:
                return None
            asked = asked_for(path, method)
            where = f" in namespace {asked['namespace']}" if asked["namespace"] else ""
            # 0.92.0: the API's own reason, so a refusal that is not RBAC
            # (an immutable field, a volume that cannot grow) says what it is.
            reason = api_reason(error)
            denied = _rbac_denied(error.status, reason)
            kind = ClusterUnreachable if error.status in NO_ANSWER else GitOpsError
            raise kind(
                "gitops-cluster-failed",
                f"the API refused {asked['verb']} {asked['resource']}{where} "
                f"(HTTP {error.status})" + (f": {reason}" if reason else ""),
                details={
                    "denied" if denied else "refused": {
                        **asked,
                        "status": error.status,
                        **({"reason": reason} if reason else {}),
                    }
                },
            ) from None
        except (OSError, HTTPError) as error:
            raise ClusterUnreachable(
                "gitops-cluster-failed",
                "the API server is unreachable or did not answer in time "
                f"({type(error).__name__})",
            ) from None
        return json.loads(data or b"null")

    def text(self, path: str, query: Sequence[tuple[str, str]] = ()) -> str | None:
        """A plain-text read (a pod log); ``None`` when it is missing or refused."""
        import urllib3
        from kubernetes.client.exceptions import ApiException

        try:
            response = self.client.call_api(
                path,
                "GET",
                query_params=list(query),
                header_params={"Accept": "*/*"},
                auth_settings=["BearerToken"],
                _preload_content=False,
                _request_timeout=self.request_seconds,
            )
        except (ApiException, OSError, urllib3.exceptions.HTTPError):
            return None
        raw = response[0] if isinstance(response, tuple) else response
        data = raw.data or b""
        return data.decode("utf-8", "replace") if isinstance(data, bytes) else str(data)

    def get(self, manifest: Mapping[str, Any]) -> dict[str, Any] | None:
        value = self.call(object_path(manifest), "GET")
        return value if isinstance(value, dict) else None

    def close(self) -> None:
        close = getattr(self.client, "close", None)
        if callable(close):
            close()


@contextmanager
def connect(
    kubeconfig: Path,
    context: str,
    *,
    transport: str = "https",
    exec_policy: Any = None,
) -> Iterator[Api]:
    """An :class:`Api` for exactly ``context`` in ``kubeconfig``."""
    from piceli.k8s.ops.provider_factory import api_client_from_kubeconfig

    try:
        client = api_client_from_kubeconfig(
            kubeconfig,
            context,
            transport=transport,  # type: ignore[arg-type]
            exec_policy=exec_policy,
        )
    except ValueError as error:
        raise GitOpsError(
            "gitops-cluster-failed", f"kubeconfig refused: {error}"
        ) from None
    api = Api(client)
    try:
        yield api
    finally:
        api.close()


def _subset(desired: Any, live: Any) -> bool:
    """Whether every desired field has the same value in ``live``."""
    if isinstance(desired, Mapping):
        return isinstance(live, Mapping) and all(
            _subset(value, live.get(key)) for key, value in desired.items()
        )
    if isinstance(desired, list):
        return (
            isinstance(live, list)
            and len(desired) == len(live)
            and all(_subset(a, b) for a, b in zip(desired, live, strict=True))
        )
    return bool(desired == live)


def _canonical(value: Any) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":")).encode()


@dataclass(frozen=True)
class ObjectPlan:
    """The plan of one controller object."""

    operation: str  # create | apply | replace | no-op | delete | absent
    #: Not in ``repr``: a Secret's manifest holds its value (0.109.0).
    manifest: Mapping[str, Any] = field(repr=False)
    live_uid: str | None = None
    #: 0.92.0: why the operation is what it is (a ``replace`` says why the
    #: object cannot be changed in place, and what goes with it).
    note: str | None = None

    def describe(self) -> dict[str, Any]:
        meta = self.manifest["metadata"]
        item: dict[str, Any] = {
            "operation": self.operation,
            "kind": self.manifest["kind"],
            "name": meta["name"],
            "cluster_scoped": self.manifest["kind"] in CLUSTER_KINDS,
        }
        if "namespace" in meta:
            item["namespace"] = meta["namespace"]
        if self.note:
            item["note"] = self.note
        return item


@dataclass(frozen=True)
class InstallPlan:
    """What ``enable``/``disable`` would do, and the hash that approves it."""

    action: str  # enable | disable
    objects: tuple[ObjectPlan, ...]
    cluster_uid: str | None
    config: Mapping[str, Any]
    schema: str = PLAN_SCHEMA

    @property
    def plan_hash(self) -> str:
        body = {
            "schema": self.schema,
            "action": self.action,
            "cluster_uid": self.cluster_uid,
            "config": self.config,
            "objects": [
                {
                    **item.describe(),
                    "live_uid": item.live_uid,
                    # 0.109.0: a Secret's values only as their SHA-256.
                    "manifest": redacted(item.manifest),
                }
                for item in self.objects
            ],
        }
        return "sha256:" + hashlib.sha256(_canonical(body)).hexdigest()

    @property
    def changes(self) -> bool:
        return any(item.operation not in {"no-op", "absent"} for item in self.objects)

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema": self.schema,
            "action": self.action,
            "plan_hash": self.plan_hash,
            "cluster_uid": self.cluster_uid,
            "changes": [item.describe() for item in self.objects],
        }


def _cluster_uid(api: Api) -> str | None:
    found = api.call("/api/v1/namespaces/kube-system", "GET")
    return (
        (found or {}).get("metadata", {}).get("uid")
        if isinstance(found, dict)
        else None
    )


def plan_objects(
    api: Api,
    objects: Sequence[Mapping[str, Any]],
    *,
    action: str,
    config: Mapping[str, Any],
    schema: str = PLAN_SCHEMA,
) -> InstallPlan:
    """Compare ``objects`` with the live cluster (``enable``) or plan their removal."""
    planned: list[ObjectPlan] = []
    for manifest in objects:
        live = api.get(manifest)
        uid = (live or {}).get("metadata", {}).get("uid") if live else None
        if action == "disable":
            operation = "delete" if live is not None else "absent"
        elif live is None:
            operation = "create"
        elif _subset(manifest, live):
            operation = "no-op"
        else:
            operation = "apply"
        planned.append(ObjectPlan(operation, manifest, uid))
    return InstallPlan(action, tuple(planned), _cluster_uid(api), dict(config), schema)


#: How long a replaced object may take to go (its finalizers run first).
REPLACE_SECONDS = 120.0


def _claim_users(api: Api, namespace: str, claim: str) -> list[str]:
    """The pods of ``namespace`` that mount ``claim`` and have not ended."""
    found = api.call(f"/api/v1/namespaces/{namespace}/pods", "GET")
    users = []
    for pod in (found or {}).get("items") or () if isinstance(found, dict) else ():
        if (pod.get("status") or {}).get("phase") in {"Succeeded", "Failed"}:
            continue
        for volume in (pod.get("spec") or {}).get("volumes") or ():
            if (volume.get("persistentVolumeClaim") or {}).get("claimName") == claim:
                users.append(str((pod.get("metadata") or {}).get("name")))
                break
    return sorted(users)


def _replace(
    api: Api,
    item: ObjectPlan,
    live: Mapping[str, Any],
    log: Callable[[str], None],
    clock: Callable[[], float],
    sleep: Callable[[float], None],
) -> None:
    """Delete ``item``'s object and create it again (0.92.0).

    A claim in use by a pod that has not ended is left as it is (refused).
    A claim's bound volume with reclaim ``Retain`` is first set to
    ``Delete``, so the provisioner removes the volume and its data with the
    claim instead of leaving them on the node.
    """
    manifest = dict(item.manifest)
    meta = manifest["metadata"]
    if manifest["kind"] == "PersistentVolumeClaim":
        users = _claim_users(api, meta["namespace"], meta["name"])
        if users:
            raise GitOpsError(
                "gitops-cluster-failed",
                f"PersistentVolumeClaim/{meta['name']} is in use by pod "
                f"{', '.join(users)}; it is replaced once that ends (run init again)",
            )
        volume = (live.get("spec") or {}).get("volumeName")
        pv = api.call(f"/api/v1/persistentvolumes/{volume}", "GET") if volume else None
        policy = ((pv or {}).get("spec") or {}).get("persistentVolumeReclaimPolicy")
        if isinstance(pv, dict) and policy == "Retain":
            api.call(
                f"/api/v1/persistentvolumes/{volume}",
                "PATCH",
                {"spec": {"persistentVolumeReclaimPolicy": "Delete"}},
                "application/merge-patch+json",
                missing_ok=False,
            )
            log(f"  reclaim PersistentVolume/{volume}: Delete (was Retain)")
    precondition = {
        "uid": live["metadata"]["uid"],
        "resourceVersion": live["metadata"]["resourceVersion"],
    }
    api.call(
        object_path(manifest),
        "DELETE",
        {"preconditions": precondition, "propagationPolicy": "Background"},
    )
    deadline = clock() + REPLACE_SECONDS
    while api.get(manifest) is not None:
        if clock() >= deadline:
            raise GitOpsError(
                "gitops-cluster-failed",
                f"{manifest['kind']}/{meta['name']} was deleted but is still there "
                f"after {int(REPLACE_SECONDS)} s (a finalizer holds it); run init again",
            )
        sleep(1.0)
    api.call(object_path(manifest, collection=True), "POST", manifest, missing_ok=False)


def execute(
    api: Api,
    plan: InstallPlan,
    log: Callable[[str], None] = lambda _: None,
    *,
    failures: list[dict[str, Any]] | None = None,
    clock: Callable[[], float] | None = None,
    sleep: Callable[[float], None] | None = None,
) -> list[dict[str, Any]]:
    """Run a plan (the caller checked its hash). Deletes go in reverse order.

    With ``failures`` (0.92.0), an object the API refuses is recorded there
    (its ``describe()`` plus ``message``) and the rest of the plan still
    runs; without it, the first refusal raises. A changed object
    (``gitops-plan-changed``) always stops the plan.
    """
    import time

    done: list[dict[str, Any]] = []
    items = list(plan.objects)
    if plan.action == "disable":
        items.reverse()
    now, wait = clock or time.monotonic, sleep or time.sleep
    for item in items:
        if failures is None:
            step = _execute_one(api, item, log, now, wait)
        else:
            try:
                step = _execute_one(api, item, log, now, wait)
            except GitOpsError as error:
                if error.code != "gitops-cluster-failed":
                    raise
                failures.append({**item.describe(), "message": str(error)})
                meta = item.manifest["metadata"]
                log(f"  failed {item.manifest['kind']}/{meta['name']}: {error}")
                continue
        if step is not None:
            done.append(step)
    return done


def _execute_one(
    api: Api,
    item: ObjectPlan,
    log: Callable[[str], None],
    clock: Callable[[], float],
    sleep: Callable[[float], None],
) -> dict[str, Any] | None:
    manifest = dict(item.manifest)
    if item.operation == "create":
        api.call(
            object_path(manifest, collection=True),
            "POST",
            manifest,
            missing_ok=False,
        )
    elif item.operation in {"apply", "delete", "replace"}:
        live = api.get(manifest)
        if live is None or live["metadata"].get("uid") != item.live_uid:
            raise GitOpsError(
                "gitops-plan-changed",
                "an object changed since the plan; plan again",
            )
        if item.operation == "replace":
            _replace(api, item, live, log, clock, sleep)
            log(f"  replace {manifest['kind']}/{manifest['metadata']['name']}")
            return item.describe()
        meta = {
            "uid": live["metadata"]["uid"],
            "resourceVersion": live["metadata"]["resourceVersion"],
        }
        if item.operation == "apply":
            body = {**manifest, "metadata": {**manifest["metadata"], **meta}}
            api.call(
                object_path(manifest),
                "PATCH",
                body,
                "application/merge-patch+json",
                missing_ok=False,
            )
        else:
            api.call(
                object_path(manifest),
                "DELETE",
                {"preconditions": meta, "propagationPolicy": "Background"},
            )
    else:
        return None
    log(f"  {item.operation} {manifest['kind']}/{manifest['metadata']['name']}")
    return item.describe()


def removable(
    objects: Sequence[Mapping[str, Any]], *, delete_state: bool
) -> list[Mapping[str, Any]]:
    """What ``disable`` removes: never the namespace, the state volume only on request."""
    return [
        item
        for item in objects
        if item["kind"] != "Namespace"
        and (delete_state or item["kind"] != "PersistentVolumeClaim")
    ]


def grant_env_access(
    kubeconfig: Path,
    context: str,
    namespace: str,
    *,
    controller_namespace: str,
    branch: str,
    transport: str = "https",
) -> None:
    """Create the env namespace (if missing) and bind the deployer role in it."""
    namespace_body = {
        "apiVersion": "v1",
        "kind": "Namespace",
        "metadata": {
            "name": namespace,
            "labels": {**MANAGED, ENV_LABEL: _label_value(branch)},
        },
    }
    binding = {
        "apiVersion": f"{_RBAC}/v1",
        "kind": "RoleBinding",
        "metadata": _meta(DEPLOYER, namespace),
        "roleRef": {"apiGroup": _RBAC, "kind": "ClusterRole", "name": DEPLOYER},
        "subjects": [
            {"kind": "ServiceAccount", "name": NAME, "namespace": controller_namespace}
        ],
    }
    with connect(kubeconfig, context, transport=transport) as api:
        for manifest in (namespace_body, binding):
            if api.get(manifest) is None:
                api.call(
                    object_path(manifest, collection=True),
                    "POST",
                    manifest,
                    missing_ok=False,
                )


def _label_value(text: str) -> str:
    value = re.sub(r"[^A-Za-z0-9._-]+", "-", text)[:63].strip("-._")
    return value or "branch"


# ---------------------------------------------------------------- in the pod

SERVICE_ACCOUNT_DIR = Path("/var/run/secrets/kubernetes.io/serviceaccount")


def service_account_kubeconfig(
    path: Path,
    *,
    account_dir: Path = SERVICE_ACCOUNT_DIR,
    environ: Mapping[str, str] | None = None,
) -> str:
    """Write an explicit kubeconfig for the pod's service account; its context.

    Used only by ``piceli gitops run --service-account`` inside the
    controller's pod: the token and CA the kubelet mounts, the API address
    from ``KUBERNETES_SERVICE_HOST``/``_PORT``. The file is 0600 and written
    again before each poll (the kubelet rotates the token).
    """
    env = os.environ if environ is None else environ
    host, port = env.get("KUBERNETES_SERVICE_HOST"), env.get("KUBERNETES_SERVICE_PORT")
    token_file = account_dir / "token"
    if not host or not port or not token_file.is_file():
        raise GitOpsError(
            "gitops-cluster-failed", "not running in a pod with a service account"
        )
    token = token_file.read_text().strip()
    server = f"https://{f'[{host}]' if ':' in host else host}:{port}"
    document = {
        "apiVersion": "v1",
        "kind": "Config",
        "clusters": [
            {
                "name": "in-cluster",
                "cluster": {
                    "server": server,
                    "certificate-authority": str(account_dir / "ca.crt"),
                },
            }
        ],
        "users": [{"name": NAME, "user": {"token": token}}],
        "contexts": [
            {"name": NAME, "context": {"cluster": "in-cluster", "user": NAME}}
        ],
    }
    path.parent.mkdir(parents=True, exist_ok=True)
    handle = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(handle, "w") as stream:
        json.dump(document, stream)
    return NAME
