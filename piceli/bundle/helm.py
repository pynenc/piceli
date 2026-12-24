"""A client bundle as a Helm chart: one command installs it, one removes it.

``piceli bundle TARGET --helm`` turns the same bundle (the same render, after
the same safety gate for foreign clusters) into a Helm 3 chart instead of a
kustomize base and ``prepare.sh``:

- **Settings.** Each key of the app's ConfigMaps is a top-level value named
  in camelCase (``cluster-id`` becomes ``clusterId``), or only the
  keys a :class:`HelmChart` names. A required setting fails the install with
  a message naming it (Helm's ``required``).
- **Secrets.** Each Secret the app declares is rendered by the chart, never
  carried in it. Values Piceli can generate (``Random``, ``Static``,
  ``Template``) are generated at install like ``prepare.sh`` does and kept
  across ``helm upgrade`` (read back with ``lookup``); any other source (an
  import) is a value the client passes with ``--set-file NAME=FILE``, kept
  across upgrades when not passed again.
- **Images** stay pinned by digest; ``image.registry`` replaces the
  registry host of every image for a mirror; ``image.pullSecrets`` names
  pull Secrets.
- **Storage.** ``storageClass`` sets the class of every claim;
  ``deleteDataOnUninstall`` makes ``helm uninstall`` delete the claims of
  StatefulSets (their ``persistentVolumeClaimRetentionPolicy``); by default
  they stay.
- **Toggles.** A :class:`HelmToggle` is a boolean value that patches named
  objects when true (``relayOnly: true`` narrowing an egress rule).
- **Optional objects** (0.31.0). A :class:`HelmOptional` is a boolean value
  (``intake.expose``) that renders named objects only when true; since
  0.34.0 the same value can also patch other objects (``patches``), like a
  toggle.
- **Optional inputs** (0.34.0). ``HelmChart(optional_inputs=...)`` names
  secret inputs the client may leave out: their Secret keys are then
  omitted instead of failing the install.
- **Values in objects** (0.31.0). A :class:`HelmValue` is a value (a list,
  a string, a number) written at JSON pointers of named objects
  (``intake.allowNamespaces`` as a NetworkPolicy's namespace list).
- **An existing Secret** (0.31.0). ``existingSecret=NAME``: the chart makes
  no Secret and every workload reads its secret keys from the client's
  Secret ``NAME`` (it holds every key the README lists). Nothing is
  generated, so ``helm template`` and Argo CD render the same every time.
- **One existing Secret per app Secret** (0.80.0).
  ``HelmChart(existing_secrets={"api.existingSecret": ["api-tls"]})`` names
  a value that replaces only the app Secrets it lists: they are not
  rendered, their references read the value, and a generator or an input
  only they need is skipped. ``existingSecret`` still replaces every Secret
  and wins when both are set.
- **Storage size** (0.31.0). ``storage.size`` sets the size of every claim;
  ``HelmChart(storage_env={"DISK_LIMIT": 90})`` sets an environment variable
  the workloads declare to that percentage of it, in bytes.
- **Storage probe** (0.94.0). ``HelmChart(storage_probe=StorageProbe(...))``
  adds ``pre-install`` hooks that check the claims' storage class attaches
  on the cluster's nodes and fail the install with one line saying why not
  (:mod:`piceli.bundle.probe`); ``storageProbe.enabled=false`` skips it.
- **Values that need other values** (0.95.0). ``HelmOptional(when=[...])``
  renders (and patches) only when every listed boolean value is true too
  (``{{- if and (A) (B) }}``); ``HelmChart(requires={"a.on": ["b.on"]})``
  fails the install with ``a.on=true needs b.on=true`` when the first is
  true and a needed one is not.
- **Scheduling** (0.97.0). ``HelmChart(scheduling=True)`` adds the values
  ``nodeSelector``, ``tolerations`` and ``affinity``: every workload gets
  them, merged with its own (the value wins on a key; tolerations are
  added), and so do the storage probe's Job and pod (of ``affinity`` only
  ``nodeAffinity``). Since 0.98.0 ``scheduling=["web"]`` gives them only to
  the named workloads (a DaemonSet that runs on every node keeps its own),
  and to the probe when its claim is one of theirs (0.116.0: one probe Job
  per distinct placement of the workloads with claims).
- **Priority class** (0.106.0). ``HelmChart(priority_class=
  HelmPriorityClass(...))`` adds the value ``priorityClassName`` (an
  existing class such as ``system-node-critical``) that every named workload
  (or all of them) carries as ``priorityClassName``; with ``create=`` (a
  PriorityClass the app declares) it also adds ``priorityClass.create``,
  which installs that class (its value is below 1,000,000,000) and has the
  workloads use it. By default neither is rendered.
- **A patch of an optional object** (0.106.0). A value may patch an object
  another value makes optional: the object then renders only when the
  first value holds, patched when the second holds too.
- **Allowed values** (0.107.0). ``HelmChart(allowed={"mode": [...]})`` for a
  setting and ``HelmValue(allowed=[...])`` for a value list the values the
  client may set: the schema carries ``"enum"``, so ``helm install --set
  mode=typo`` fails naming the value, and ``values.yaml`` and the README list
  them. The default must be one of them.
- **Objects of a set value** (0.107.0). ``HelmValue(objects=[...])`` for a
  string or list value, and ``HelmChart(setting_objects={"environment":
  [...]})`` for a setting, render those objects only when the value is set
  (not empty: ``{{- if .Values.environment }}``); a ``HelmValue`` with
  objects needs no targets.
- **Rolling** (0.99.2). A workload's ``configmaps-digest`` hashes only the
  values its own ConfigMaps read, and its ``secrets-digest`` only the
  values of the Secrets it reads, made once per render: a value change
  rolls only the workloads that read it, and an unchanged upgrade after an
  install rolls nothing. Since 0.112.0 it hashes only the ConfigMap keys
  the pod reads (``configMapKeyRef``, the ``items`` of a volume); a read of
  the whole ConfigMap still counts every key.
- **Live values** (0.112.0). ``HelmValue(live=True)``: the program re-reads
  the value from its mounted file, so no digest hashes it and changing it
  rolls nothing. Every pod reading its ConfigMap key must mount it as a
  whole volume (no ``subPath``, no environment variable).
- **Policy probe** (0.113.0). ``HelmChart(policy_probe=PolicyProbe())`` adds
  ``post-install`` and ``post-upgrade`` hooks that check whether the
  cluster enforces NetworkPolicies and write ``enforced``, ``not enforced``
  or ``unknown`` to the ConfigMap ``<release>-policy-probe``; they never
  fail the install (:mod:`piceli.bundle.policy_probe`);
  ``policyProbe.enabled=false`` skips them.

- **Cluster-scoped names per release** (0.119.0). A declared PriorityClass,
  StorageClass, IngressClass, RuntimeClass or admission webhook configuration
  cannot hold ``:`` in its name, so the chart names it
  ``<namespace>-<name>`` (``ns-`` in front when that would start with
  ``system-``; above 253 characters, the first 244 and a hash), and the
  ``priorityClassName``, ``storageClassName``, ``ingressClassName`` and
  ``runtimeClassName`` that name it follow.

Cluster-scoped objects (ClusterRoles, their bindings and those above) are part
of the release, so ``helm uninstall`` removes them. The chart is deterministic: the
same bundle gives the same files, archive bytes and OCI digest.

Importing this module is side-effect free.
"""

from __future__ import annotations

import copy
import json
import re
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass, field, replace
from typing import Any

from piceli.bundle.build import (
    BUNDLE_ANNOTATION,
    PART_OF,
    Bundle,
    BundleError,
    BundleObject,
)
from piceli.bundle.naming import Naming
from piceli.bundle.policy_probe import PolicyProbe
from piceli.bundle.probe import CANDIDATES, StorageProbe

#: Top-level values every chart may have; a setting, input or toggle cannot
#: take these names.
RESERVED = frozenset(
    {"global", "image", "storageClass", "deleteDataOnUninstall", "storage",
     "existingSecret"}
)  # fmt: skip
#: 0.31.0: a Kubernetes quantity ``storage.size`` takes (whole numbers).
SIZE = re.compile(r"^([0-9]+(Ki|Mi|Gi|Ti|Pi|k|M|G|T|P)?)?$")
VALUE_NAME = re.compile(r"^[a-z][A-Za-z0-9]{0,62}$")
SCHEMA_DRAFT = "http://json-schema.org/draft-07/schema#"
# The annotations the chart writes, by name under the annotation domain
# (``Naming.key``). Moving an installed chart to another domain renames the
# digest keys on the pod templates, so its pods roll once; nothing else on
# the old objects changes and the old keys are not migrated.
CONFIG_DIGEST = "configmaps-digest"
SECRET_DIGEST = "secrets-digest"
NAMESPACE_ANNOTATION = "namespace"
HELM_RELEASE = "helm-release"
#: 0.112.0: appended to the description of a live value (``HelmValue(live=True)``).
LIVE_NOTE = " (applies without a restart)"
_SCALAR = re.compile(r"'?__piceli_helm_(\d+)__'?")
_KEY = re.compile(r"^(?P<indent> *)'?~~piceli_helm_(?P<site>\d+)'?: null$", re.M)
_TOKEN = re.compile(r"\{\{|\}\}|\{(?:secret:)?([a-z][a-z0-9_.-]{0,190})\}")
#: 0.117.0: ``"false"``: the cluster autoscaler does not scale the node away.
SAFE_TO_EVICT = "cluster-autoscaler.kubernetes.io/safe-to-evict"
#: 0.119.0: cluster-scoped kinds whose name cannot hold ":" (a DNS name), so
#: the chart names them per release (see :func:`_per_release`).
_PER_RELEASE_KINDS = frozenset(
    {
        "PriorityClass",
        "StorageClass",
        "IngressClass",
        "RuntimeClass",
        "MutatingWebhookConfiguration",
        "ValidatingWebhookConfiguration",
    }
)


def _per_release(items: Sequence[BundleObject]) -> frozenset[tuple[str, str]]:
    """0.119.0: ``(kind, declared name)`` of the objects named per release."""
    return frozenset(
        (item.kind, item.name)
        for item in items
        if item.cluster and item.kind in _PER_RELEASE_KINDS
    )


def _cluster_name_helper(chart: str) -> str:
    """0.119.0: (list NAMESPACE NAME) -> the name of a cluster-scoped object of
    this release: ``<namespace>-<name>``, never starting with ``system-``, at
    most 253 characters."""
    return (
        f'{{{{- define "{chart}.clusterName" -}}}}\n'
        '{{- $n := printf "%s-%s" (index . 0) (index . 1) -}}\n'
        '{{- if hasPrefix "system-" $n -}}{{- $n = printf "ns-%s" $n -}}{{- end -}}\n'
        "{{- if gt (len $n) 253 -}}\n"
        '{{- $n = printf "%s-%s" (trimAll "-." (trunc 244 $n)) '
        "(trunc 8 (sha256sum $n)) -}}\n"
        "{{- end -}}\n"
        "{{- $n -}}\n"
        "{{- end -}}\n"
    )


def _protected(bundle: Bundle) -> frozenset[str]:
    """0.117.0: the StatefulSets with one replica that mount a claim (and no
    autoscaler that could add a second)."""
    from piceli.bundle.probe import claim_owners

    manifests = [item.manifest for item in bundle.objects]
    scaled = {
        str(item["spec"]["scaleTargetRef"].get("name"))
        for item in manifests
        if item.get("kind") == "HorizontalPodAutoscaler"
        and item["spec"].get("maxReplicas", 1) > 1
    }
    return frozenset(
        str((item.get("metadata") or {}).get("name"))
        for item in claim_owners(manifests)
        if item.get("kind") == "StatefulSet"
        and (item.get("spec") or {}).get("replicas", 1) == 1
    ) - frozenset(scaled)


_POD_PATHS = {
    "Deployment": ("spec", "template", "spec"),
    "StatefulSet": ("spec", "template", "spec"),
    "DaemonSet": ("spec", "template", "spec"),
    "Job": ("spec", "template", "spec"),
    "CronJob": ("spec", "jobTemplate", "spec", "template", "spec"),
}


def value_name(key: str) -> str:
    """The camelCase value name of a ConfigMap key or generator name."""
    parts = [part for part in re.split(r"[-_.]+", key) if part]
    if not parts:
        return ""
    return (
        parts[0][:1].lower()
        + parts[0][1:]
        + "".join(part[:1].upper() + part[1:] for part in parts[1:])
    )


def _check_name(name: str, what: str) -> str:
    if not VALUE_NAME.fullmatch(name) or name in RESERVED:
        raise BundleError(
            "bundle-invalid",
            f"{what} {name!r} cannot be a chart value: use camelCase letters and "
            f"digits, not one of {sorted(RESERVED)}",
        )
    return name


# ------------------------------------------------------------ declarations


def _object_key(item: Any) -> str:
    if isinstance(item, str):
        kind, sep, name = item.partition("/")
        if not sep or not kind or not name:
            raise ValueError(f"name objects as Kind/name, got {item!r}")
        return item
    from piceli.app.app import kind_of

    name = getattr(item, "name", None)
    if not isinstance(name, str):
        raise ValueError(f"{type(item).__name__} is not a declared object")
    return f"{kind_of(item)}/{name}"


@dataclass(frozen=True)
class HelmToggle:
    """A boolean chart value that patches named objects when it is true.

    ``patches`` pairs a declared object (or ``"Kind/name"``) with a patch of
    its rendered manifest, as a list of pairs or a mapping keyed by
    ``"Kind/name"``: a mapping patch merges like :meth:`App.override
    <piceli.app.App.override>`; a list is a JSON Patch (RFC 6902: ``add``,
    ``remove``, ``replace`` and ``test``). Both renders pass the safety gate.

    0.81.0: ``default_on_reuse=True`` (with ``default=True``): a value the
    stored values lack (``helm upgrade --reuse-values`` over an older
    release) reads as true. Without it a missing value is false: a plain
    ``--reuse-values`` brings no new behaviour; ``--reset-then-reuse-values``
    turns the default on.

    Example::

        HelmToggle("UDP only to the relay", patches=[(policy, [
            {"op": "replace", "path": "/spec/egress/1/ports", "value": [...]},
        ])])
    """

    description: str
    patches: Sequence[tuple[Any, Any]] | Mapping[str, Any]
    default: bool = False
    default_on_reuse: bool = False

    def resolved(self) -> dict[str, Any]:
        """``"Kind/name"`` → patch (plain JSON values)."""
        result = _resolved_patches(self.patches)
        if not result:
            raise ValueError("a toggle patches at least one object")
        return result


def _resolved_patches(
    patches: Sequence[tuple[Any, Any]] | Mapping[str, Any],
) -> dict[str, Any]:
    """``"Kind/name"`` → patch (plain JSON values); each object once."""
    result: dict[str, Any] = {}
    pairs = list(patches.items()) if isinstance(patches, Mapping) else list(patches)
    for item, patch in pairs:
        key = _object_key(item)
        if not isinstance(patch, Mapping | list | tuple):
            raise ValueError(f"the patch of {key} must be a mapping or a list")
        if key in result:
            raise ValueError(f"{key} is patched twice; join its patches")
        result[key] = json.loads(json.dumps(patch))
    return result


def _check_path(name: str, what: str) -> tuple[str, ...]:
    """The parts of a dotted value name (``intake.expose``), each camelCase;
    the first is not a reserved value."""
    parts = tuple(name.split("."))
    if (
        not 1 <= len(parts) <= 3
        or not all(VALUE_NAME.fullmatch(part) for part in parts)
        or parts[0] in RESERVED
    ):
        raise BundleError(
            "bundle-invalid",
            f"{what} {name!r} cannot be a chart value: up to three camelCase "
            f"names joined by dots, not starting with one of {sorted(RESERVED)}",
        )
    return parts


@dataclass(frozen=True)
class HelmOptional:
    """A boolean chart value that renders named objects only when true
    (0.31.0). The objects are part of the app, so the safety gate checks
    them; with the value false (``default``) they are not installed.

    0.81.0: ``default_on_reuse=True`` (with ``default=True``): a value the
    stored values lack (``helm upgrade --reuse-values`` over an older
    release) reads as ``default``; an explicit false still turns the objects
    off. Without it, a missing value is off, as before 0.80.0: a plain
    ``--reuse-values`` brings no new object; ``--reset-then-reuse-values``
    turns the default on.

    0.34.0: ``patches`` (as for :class:`HelmToggle`: pairs of an object and
    a JSON Patch or merge patch, or a mapping keyed by ``"Kind/name"``)
    changes other objects when the value is true, so one value both adds
    objects and adjusts the ones that use them. A patched object is never
    one of its own optional objects, nor patched by another value; the
    patched render passes the safety gate too. 0.106.0: it may be an object
    another value makes optional (``A``): then the object renders only when
    ``A`` holds, and patched when this value holds too (``{{- if A }}{{-
    if B }}patched{{- else }}plain{{- end }}{{- end }}``); with ``A`` off the
    object and the patch are both absent.

    0.95.0: ``when`` lists other boolean values (toggles or optional values)
    that must also be true: the objects render, and the patches apply, only
    when this value and every one in ``when`` hold (``{{- if and (A) (B)
    }}``, each read as its own value reads). It is not transitive: list
    every value the objects need. To refuse a contradiction instead of
    leaving the objects out, see ``HelmChart(requires=...)``.

    0.95.0: ``note`` is one line of the install notes (``NOTES.txt``),
    printed only when the objects render (this value and every one in
    ``when``). It is a template line: ``{{ .Release.Namespace }}`` works.

    Example::

        HelmOptional("Expose the intake to other namespaces",
                     objects=[intake_service, intake_policy],
                     patches=[(agent, [{"op": "replace",
                         "path": "/spec/template/spec/containers/0/env/0/value",
                         "value": "0.0.0.0:4318"}])])
    """

    description: str
    objects: Sequence[Any] = ()
    default: bool = False
    patches: Sequence[tuple[Any, Any]] | Mapping[str, Any] = ()
    default_on_reuse: bool = False
    when: Sequence[str] = ()
    note: str = ""

    def install_note(self) -> str:
        """0.95.0: the note's line, or ``""``.

        :raises ValueError: a note that is not one line of text.
        """
        if not isinstance(self.note, str):
            raise ValueError(f"note must be one line of text, got {self.note!r}")
        if "\n" in self.note or "\r" in self.note or len(self.note) > 500:
            raise ValueError("note must be one line of at most 500 characters")
        return self.note.strip()

    def conditions(self) -> tuple[str, ...]:
        """0.95.0: the other values that must hold (a string is one name).

        :raises ValueError: a name that is not a string, or one named twice.
        """
        names = (self.when,) if isinstance(self.when, str) else tuple(self.when)
        if not all(isinstance(name, str) for name in names):
            raise ValueError(f"when must list value names, got {self.when!r}")
        if len(set(names)) != len(names):
            raise ValueError(f"when names a value twice: {list(names)}")
        return names

    def keys(self) -> list[str]:
        """The objects as ``"Kind/name"``."""
        keys = [_object_key(item) for item in self.objects]
        if not keys and not self.patches:
            raise ValueError("an optional value names at least one object")
        return keys

    def resolved(self) -> dict[str, Any]:
        """0.34.0: ``"Kind/name"`` → patch applied when true (may be empty)."""
        return _resolved_patches(self.patches)


@dataclass(frozen=True)
class HelmValue:
    """A chart value written into named objects (0.31.0).

    ``targets`` pairs a declared object (or ``"Kind/name"``) with a JSON
    pointer of its rendered manifest; the value replaces what is there.
    ``default`` (when ``None``: the rendered value at the first target) and
    its JSON type (``array``, ``string``, ``integer``, ``number``,
    ``boolean``, ``object``) go to ``values.yaml`` and the schema.

    ``allowed`` (0.107.0) lists the values the client may set (the schema's
    ``"enum"``, also listed in ``values.yaml`` and the README). It is for a
    string, integer, number or boolean value; the list is not empty, has no
    repeats, holds only that type (strings for a string value) and includes
    the default, or the build is refused (``bundle-invalid``).

    ``objects`` (0.107.0) names objects rendered only when the value is set:
    a string or list value that is not empty (Go's truth, ``{{- if
    .Values.environment }}``; a value the stored values lack is not set).
    The objects are part of the app, so the safety gate checks them, as
    those of a :class:`HelmOptional`. With ``objects``, ``targets`` may be
    empty (then ``default``, when ``None``, is ``""``). An object is
    optional under one value only, and the value cannot be named in another
    value's ``when``. Another value may patch the objects (0.106.0).

    ``live`` (0.112.0) says the program re-reads the value from its mounted
    file, so changing it restarts nothing: no pod's ``configmaps-digest``
    hashes it, and ``values.yaml``, the schema and the README say it applies
    without a restart. Every target is a key of a ConfigMap's ``data``, and
    every pod that reads that key mounts it as a configMap volume (or a
    projected configMap source) without ``subPath``: the kubelet refreshes
    only those. A key read through ``env``, ``envFrom`` or a ``subPath``
    mount is refused (``bundle-invalid``).

    Example::

        HelmValue("Namespaces whose pods may send", targets=[(
            policy, "/spec/ingress/0/from/0/namespaceSelector/matchExpressions/0/values",
        )])
    """

    description: str
    targets: Sequence[tuple[Any, str]] = ()
    default: Any = None
    allowed: Sequence[Any] | None = None
    objects: Sequence[Any] = ()
    live: bool = False

    def resolved(self) -> list[tuple[str, list[str]]]:
        """``("Kind/name", pointer parts)`` of each target."""
        result = [(_object_key(item), _pointer(path)) for item, path in self.targets]
        if (not result and not self.objects) or any(
            not parts for _key, parts in result
        ):
            raise ValueError(
                "a value names at least one target with a non-empty path, "
                "or objects it renders when set"
            )
        return result

    def keys(self) -> list[str]:
        """0.107.0: the objects rendered when set, as ``"Kind/name"``."""
        keys = [_object_key(item) for item in self.objects]
        if len(set(keys)) != len(keys):
            raise ValueError("objects names an object twice")
        return keys


@dataclass(frozen=True)
class HelmPriorityClass:
    """0.106.0: the chart values for a workload's ``priorityClassName``, and
    an optional PriorityClass object (``HelmChart(priority_class=...)``).

    Neither is in the default render. The value ``priorityClassName`` names
    an existing class (``system-node-critical``): the named workloads carry
    it (it wins over the ``priority_class=`` of the workload). With
    ``create``, the value ``priorityClass.create`` (default false) installs
    that PriorityClass and the workloads use it, unless ``priorityClassName``
    is set too (then that class is used and the new one stays unused).

    :param workloads: ``True`` for every workload, or a list of workload
        names (Deployments, StatefulSets, DaemonSets, Jobs, CronJobs). A name
        that is not a workload of the bundle is refused.
    :param create: A PriorityClass the app declares (``app.priority_class``
        or ``app.resource``), or ``"PriorityClass/name"``. It is cluster
        scoped, so ``helm uninstall`` removes it. Its value must be below
        1,000,000,000 (the system classes are above) and it must not be the
        cluster's default.

    Example::

        high = app.priority_class("shop-high", 1_000_000)
        HelmChart(pipeline, priority_class=HelmPriorityClass(["agent"], create=high))
    """

    workloads: bool | Sequence[str] = True
    create: Any = None


@dataclass(frozen=True)
class HelmChart:
    """How ``piceli bundle --helm`` names the values of a client chart.

    Point ``piceli bundle`` at this object instead of the Pipeline or App it
    wraps (``piceli bundle app.py:chart --helm --out DIR``).

    :param target: The :class:`~piceli.pipeline.Pipeline` or
        :class:`~piceli.app.App` to bundle.
    :param settings: Value name → ConfigMap key (``config.key("org")``);
        default: every key of every ConfigMap, named in camelCase.
    :param required: Values the client must set (settings or toggles are
        checked at install with Helm's ``required``). Inputs (imported
        secrets) are always required on the first install.
    :param toggles: Value name → :class:`HelmToggle`.
    :param descriptions: Value name → one line for ``values.yaml`` and the
        README.
    :param optional: 0.31.0: dotted value name (``intake.expose``) →
        :class:`HelmOptional`.
    :param values: 0.31.0: dotted value name (``intake.allowNamespaces``)
        → :class:`HelmValue`.
    :param storage_env: 0.31.0: environment variable → percent: when the
        client sets ``storage.size``, each container that declares the
        variable gets that percentage of the size, in bytes
        (``{"DISK_LIMIT": 90}``); otherwise it keeps its declared value.
    :param optional_inputs: 0.34.0: secret inputs (their value names,
        ``"privateCa"``) the client may leave out. Left out, the Secret keys
        they fill are omitted instead of failing the install; once passed, a
        value is kept across upgrades like any input.
    :param retired: 0.65.0: dotted value name → what to use instead. A value
        an older chart had: the schema still accepts it, so ``helm upgrade
        --reuse-values`` from that chart works; the chart ignores it, and the
        install notes warn when it is set.
    :param existing_secrets: 0.80.0: value name (``api.existingSecret``, or
        ``existingSecret`` itself) → the app Secrets that value replaces.
        When the client sets it to the name of a Secret they made (holding
        the keys of the Secrets it replaces), the chart does not render those
        Secrets, every reference to them reads the name, the generators that
        only they need are skipped and the imports that only they need are
        not required. A Secret is in one value. Declaring ``existingSecret``
        here limits that value to the Secrets listed; without it,
        ``existingSecret`` replaces every Secret and, when both are set,
        wins.
    :param storage_probe: 0.94.0: a :class:`~piceli.bundle.probe.StorageProbe`:
        Helm ``pre-install`` hooks check that the chart's storage class
        attaches on the cluster's nodes before the app installs (values
        ``storageProbe.enabled`` and ``storageProbe.timeoutSeconds``). Only
        for an app with at least one claim. 0.116.0: every workload that
        mounts a claim is checked where it runs, as its user.
    :param requires: 0.95.0: boolean value name (a toggle or optional value)
        → the boolean values it needs. When the first is true and a needed
        one is not, the install fails with Helm's ``fail`` and the message
        ``a.on=true needs b.on=true``; the schema, ``values.yaml`` and the
        README note it. A value needing itself, a cycle, or defaults that
        would fail the default install are refused.
    :param scheduling: 0.97.0: the chart-wide values ``nodeSelector``,
        ``tolerations`` and ``affinity``, rendered into every workload
        (merged with what it declares: the value wins on a key, tolerations
        are added) and into the storage probe's Job and pod (of
        ``affinity``, only ``nodeAffinity``: the app's pods do not exist
        yet). 0.98.0: a list of workload names instead of ``True`` gives the
        values only to those workloads, and to the storage probe when the
        workload whose claim it probes is one of them (0.116.0: each
        distinct placement of the workloads with claims has its own probe
        Job); a name that is not a workload of the bundle is refused.
    :param priority_class: 0.106.0: a :class:`HelmPriorityClass`: the value
        ``priorityClassName`` for the named workloads, and with ``create=``
        the value ``priorityClass.create`` that installs a PriorityClass.
        Not in the default render.
    :param allowed: 0.107.0: setting name → the values it accepts
        (``{"mode": ["every", "labelled", "off"]}``), strings like the
        ConfigMap's. The schema then carries ``"enum"`` and the type
        ``string`` for it (``--set-string`` for a number), and ``values.yaml``
        and the README list them. The ConfigMap's value (the default) must be
        one of them, unless the setting is required. For a
        :class:`HelmValue` use its own ``allowed=``.
    :param setting_objects: 0.107.0: setting name → objects (declared
        objects or ``"Kind/name"``) rendered only when the setting is set
        (not empty; Go's truth, so ``false`` and ``0`` are not set either):
        ``{"environment": [environment_config]}``. The safety gate checks
        them as those of a :class:`HelmOptional`; an object is optional
        under one value only. For a :class:`HelmValue` use its own
        ``objects=``.
    :param policy_probe: 0.113.0: a
        :class:`~piceli.bundle.policy_probe.PolicyProbe`: Helm
        ``post-install`` and ``post-upgrade`` hooks check whether the
        cluster's network plugin enforces NetworkPolicies and keep
        ``enforced``, ``not enforced`` or ``unknown`` in the ConfigMap
        ``<release>-policy-probe``; they never fail the install (values
        ``policyProbe.enabled`` and ``policyProbe.timeoutSeconds``).
    """

    target: Any
    settings: Mapping[str, Any] | None = None
    required: Sequence[str] = ()
    toggles: Mapping[str, HelmToggle] = field(default_factory=dict)
    descriptions: Mapping[str, str] = field(default_factory=dict)
    optional: Mapping[str, HelmOptional] = field(default_factory=dict)
    values: Mapping[str, HelmValue] = field(default_factory=dict)
    storage_env: Mapping[str, int] = field(default_factory=dict)
    optional_inputs: Sequence[str] = ()
    retired: Mapping[str, str] = field(default_factory=dict)
    existing_secrets: Mapping[str, Sequence[str]] = field(default_factory=dict)
    storage_probe: StorageProbe | None = None
    requires: Mapping[str, Sequence[str]] = field(default_factory=dict)
    scheduling: bool | Sequence[str] = False
    priority_class: HelmPriorityClass | None = None
    allowed: Mapping[str, Sequence[Any]] = field(default_factory=dict)
    setting_objects: Mapping[str, Sequence[Any]] = field(default_factory=dict)
    policy_probe: PolicyProbe | None = None
    protect_from_eviction: bool = False

    def requirements(self) -> dict[str, tuple[str, ...]]:
        """0.95.0: value name → the values it needs (checked for shape).

        :raises ValueError: a name list that is not a list of strings, an
            empty one, or one naming a value twice.
        """
        result: dict[str, tuple[str, ...]] = {}
        for name, needed in self.requires.items():
            if isinstance(needed, str) or not all(
                isinstance(item, str) for item in needed
            ):
                raise ValueError(
                    f"requires {name!r}: a list of value names, got {needed!r}"
                )
            if not needed:
                raise ValueError(f"requires {name!r} names no value")
            if len(set(needed)) != len(needed):
                raise ValueError(f"requires {name!r} names a value twice")
            result[str(name)] = tuple(needed)
        return result

    def secret_values(self) -> dict[str, tuple[str, ...]]:
        """0.80.0: value name → the app Secrets it replaces (checked for shape).

        :raises ValueError: a name that is not a Secret list, or an empty one.
        """
        result: dict[str, tuple[str, ...]] = {}
        for name, secrets in self.existing_secrets.items():
            if isinstance(secrets, str) or not all(
                isinstance(item, str) for item in secrets
            ):
                raise ValueError(
                    f"existing_secrets {name!r}: a list of Secret names, "
                    f"got {secrets!r}"
                )
            if not secrets:
                raise ValueError(f"existing_secrets {name!r} names no Secret")
            if len(set(secrets)) != len(secrets):
                raise ValueError(f"existing_secrets {name!r} names a Secret twice")
            result[str(name)] = tuple(secrets)
        return result

    def patched_values(self) -> dict[str, HelmToggle | HelmOptional]:
        """Value name → the toggle or optional value that patches objects:
        each one needs a patched render (``build_helm``'s ``variants``)."""
        result: dict[str, HelmToggle | HelmOptional] = dict(self.toggles)
        for name, item in self.optional.items():
            if item.patches:
                result[name] = item
        return result

    def setting_keys(self) -> dict[str, tuple[str, str]] | None:
        """Value name → ``(ConfigMap name, key)``, or ``None`` for the default."""
        if self.settings is None:
            return None
        result = {}
        for name, ref in self.settings.items():
            config, key = getattr(ref, "config", None), getattr(ref, "key", None)
            if not isinstance(config, str) or not isinstance(key, str):
                raise ValueError(
                    f"setting {name!r} must name a ConfigMap key (config.key(...))"
                )
            result[name] = (config, key)
        return result


# --------------------------------------------------------------- patching


def _pointer(path: str) -> list[str]:
    if path == "":
        return []
    if not path.startswith("/"):
        raise ValueError(f"a JSON pointer starts with '/', got {path!r}")
    return [part.replace("~1", "/").replace("~0", "~") for part in path[1:].split("/")]


def _walk(document: Any, parts: Sequence[str]) -> Any:
    for part in parts:
        document = document[_index(document, part)]
    return document


def _index(container: Any, part: str) -> Any:
    if not isinstance(container, list):
        return part
    if not part.isdigit():
        raise IndexError(part)
    return int(part)


class _NotApplied(ValueError):
    """A JSON Patch operation that does not apply."""


def _apply(result: Any, op: Any, path: str, parts: list[str], value: Any) -> None:
    if op == "test":
        if _walk(result, parts) != value:
            raise _NotApplied(f"test failed at {path}")
        return
    if not parts:
        raise _NotApplied("a JSON Patch cannot replace the whole object")
    parent, last = _walk(result, parts[:-1]), parts[-1]
    if op == "add" and isinstance(parent, list):
        parent.insert(len(parent) if last == "-" else _index(parent, last), value)
    elif op == "add":
        parent[last] = value
    elif op == "remove":
        del parent[_index(parent, last)]
    elif op == "replace":
        key = _index(parent, last)
        if isinstance(parent, dict) and key not in parent:
            raise KeyError(key)
        parent[key] = value
    else:
        raise _NotApplied(f"unsupported JSON Patch op {op!r}")


def json_patch(document: Any, operations: Sequence[Mapping[str, Any]]) -> Any:
    """``document`` with RFC 6902 ``add``/``remove``/``replace``/``test`` applied.

    :raises ValueError: an operation does not apply (a failed ``test``, a
        missing path, an unsupported ``op``).
    """
    result = copy.deepcopy(document)
    for operation in operations:
        op, path = operation.get("op"), operation.get("path")
        if not isinstance(path, str):
            raise ValueError("every JSON Patch operation needs a path")
        value = copy.deepcopy(operation.get("value"))
        try:
            _apply(result, op, path, _pointer(path), value)
        except (KeyError, IndexError, TypeError) as error:
            raise ValueError(f"{op} {path} does not apply") from error
    return result


def apply_toggle(
    components: Sequence[Mapping[str, Any]],
    name: str,
    toggle: HelmToggle | HelmOptional,
) -> list[dict[str, Any]]:
    """The render with ``toggle``'s patches applied (the input is unchanged);
    0.34.0: also the patches of a :class:`HelmOptional`.

    :raises BundleError: ``bundle-invalid`` when a patch names no rendered
        object or does not apply.
    """
    from piceli.app.app import merge_override

    try:
        patches = toggle.resolved()
    except ValueError as error:
        raise BundleError("bundle-invalid", f"toggle {name}: {error}") from None
    result = copy.deepcopy([dict(item) for item in components])
    found: set[str] = set()
    for component in result:
        for resource in component["resources"]:
            manifest = resource["manifest"]
            key = (
                f"{manifest.get('kind')}/{(manifest.get('metadata') or {}).get('name')}"
            )
            patch = patches.get(key)
            if patch is None:
                continue
            found.add(key)
            try:
                if isinstance(patch, list):
                    resource["manifest"] = json_patch(manifest, patch)
                else:
                    resource["manifest"] = merge_override(manifest, patch)
            except ValueError as error:
                raise BundleError(
                    "bundle-invalid", f"toggle {name}: {key}: {error}"
                ) from None
    missing = sorted(set(patches) - found)
    if missing:
        raise BundleError(
            "bundle-invalid", f"toggle {name} patches {missing}, which the render lacks"
        )
    return result


# ------------------------------------------------------------- templating


@dataclass(frozen=True)
class _Site:
    """One place the chart fills: ``expression`` (a scalar) or an optional key."""

    expression: str
    key: str = ""  # an optional key: rendered only when ``expression`` is set
    body: str = "{{ toJson . }}"


def _literal(text: str) -> str:
    """A Go template string literal (JSON quoting is a subset of Go's)."""
    return json.dumps(text, ensure_ascii=False)


def _value(path: str) -> str:
    """``$.Values.<path>``, nil-safe: a missing parent map reads as empty.

    ``helm upgrade --reuse-values`` keeps the values of the older chart,
    which may lack a map a newer chart reads (0.62.0).
    """
    first, *rest = path.split(".")
    expression = f"$.Values.{first}"
    for part in rest:
        expression = f"(({expression} | default dict).{part})"
    return expression


def _flag(path: str, default: bool, on_reuse: bool = False) -> str:
    """A boolean value for ``if``. With ``on_reuse`` (0.81.0) and a ``true``
    default, a value the stored values lack reads as its default
    (``helm upgrade --reuse-values`` over an older release leaves the key
    out): the test is the key's presence, so an explicit ``false`` still
    turns it off. Otherwise a missing value is false, as in 0.79.0: a plain
    ``--reuse-values`` brings no new default (0.80.0 applied it to every
    value; ``on_reuse`` is the owner's choice per value)."""
    ref = _value(path)
    if not (default and on_reuse):
        return ref
    return f'(or (kindIs "invalid" {ref}) {ref})'


def _group(expression: str) -> str:
    """``expression`` as one argument of a template function (0.95.0)."""
    return expression if expression.startswith("(") else f"({expression})"


def _digest(parts: Sequence[str]) -> str:
    """``sha256:<hex>`` of ``parts`` joined by spaces (Sprig's ``cat``), as JSON."""
    content = parts[0] if len(parts) == 1 else f"(cat {' '.join(parts)})"
    return f'{{{{ printf "sha256:%s" (sha256sum {content}) | toJson }}}}'


def _check_dependencies(
    when: Mapping[str, Sequence[str]],
    requires: Mapping[str, Sequence[str]],
    defaults: Mapping[str, bool],
) -> None:
    """0.95.0: ``when`` and ``requires`` name boolean values of the chart,
    never the value itself; ``requires`` has no cycle and its defaults hold.

    :raises BundleError: ``bundle-invalid``.
    """
    known = sorted(defaults)
    for name, others in sorted(when.items()):
        unknown = sorted(set(others) - set(defaults))
        if unknown:
            raise BundleError(
                "bundle-invalid",
                f"optional {name} when names {unknown}, which are not toggles or "
                f"optional values (the boolean values: {known})",
            )
        if name in others:
            raise BundleError(
                "bundle-invalid", f"optional {name} cannot wait on itself (when)"
            )
    for name, needed in sorted(requires.items()):
        unknown = sorted(({name} | set(needed)) - set(defaults))
        if unknown:
            raise BundleError(
                "bundle-invalid",
                f"requires names {unknown}, which are not toggles or optional "
                f"values (the boolean values: {known})",
            )
        if name in needed:
            raise BundleError("bundle-invalid", f"requires: {name} needs itself")
    for start in sorted(requires):
        path = [start]
        stack = [(start, iter(requires[start]))]
        while stack:
            _name, pending = stack[-1]
            other = next(pending, None)
            if other is None:
                stack.pop()
                path.pop()
                continue
            if other == start:
                cycle = " -> ".join([*path, start])
                raise BundleError("bundle-invalid", f"requires has a cycle: {cycle}")
            if other in path or other not in requires:
                continue
            path.append(other)
            stack.append((other, iter(requires[other])))
    for name, needed in sorted(requires.items()):
        for other in needed:
            if defaults[name] and not defaults[other]:
                raise BundleError(
                    "bundle-invalid",
                    f"requires: {name} defaults to true and {other} to false, "
                    f"so the default install would fail; change a default",
                )


def _text(value: Any) -> str:
    """A scalar as Helm's ``toString`` writes it (``true``, ``30``, ``0.5``)."""
    if isinstance(value, bool):
        return "true" if value else "false"
    return "" if value is None else str(value)


def _value_default(
    item: HelmValue, targets: Sequence[tuple[str, list[str]]], by_key: Mapping[str, Any]
) -> Any:
    """``item.default``, or the rendered value at its first target (as JSON)."""
    default = item.default
    if default is None and not targets:
        return ""  # 0.107.0: a value with objects only
    if default is None:
        key, pointer = targets[0]
        default = _walk(copy.deepcopy(dict(by_key[key].manifest)), pointer)
    return json.loads(json.dumps(default))


_ALLOWED_TYPES: dict[str, Any] = {
    "string": lambda item: isinstance(item, str),
    "boolean": lambda item: isinstance(item, bool),
    "integer": lambda item: isinstance(item, int) and not isinstance(item, bool),
    "number": lambda item: (
        isinstance(item, (int, float))
        and not isinstance(item, bool)
        and item - item == 0
    ),  # finite
}


def _allowed(name: str, allowed: Any, kind: str | None) -> tuple[Any, ...]:
    """0.107.0: the checked ``allowed`` list of the value ``name`` of JSON
    type ``kind``: not empty, no repeats, every item of that type.

    :raises ValueError: any of those, or a type that cannot list values.
    """
    if kind not in _ALLOWED_TYPES:
        raise ValueError(
            f"{name}: allowed is for a string, integer, number or boolean value"
        )
    if isinstance(allowed, (str, bytes)) or not isinstance(allowed, Sequence):
        raise ValueError(f"{name}: allowed is a list, got {allowed!r}")
    if not allowed:
        raise ValueError(f"{name}: allowed lists no value")
    if not all(_ALLOWED_TYPES[kind](item) for item in allowed):
        raise ValueError(f"{name}: every allowed value is of the type {kind}")
    if len(set(allowed)) != len(allowed):
        raise ValueError(f"{name}: allowed names a value twice")
    return tuple(allowed)


def _listed(allowed: Sequence[Any]) -> str:
    return ", ".join(_text(item) for item in allowed)


def _dig(value: Any, path: Sequence[str]) -> Any:
    for part in path:
        if not isinstance(value, dict):
            return None
        value = value.get(part)
    return value


def _reads_release_name(pod: Mapping[str, Any], naming: Naming) -> bool:
    """A container of ``pod`` has an env value of ``HelmRelease.name``."""
    # ``HelmRelease.name`` reads the default key; the bundle renamed it.
    path = naming.field_path(HELM_RELEASE)
    return any(
        _dig(env, ("valueFrom", "fieldRef", "fieldPath")) == path
        for group in ("initContainers", "containers")
        for container in pod.get(group) or ()
        if isinstance(container, dict)
        for env in container.get("env") or ()
        if isinstance(env, dict)
    )


def _image_path(image: str) -> str:
    """``image`` without its registry host, as a mirror serves it."""
    first, sep, rest = image.partition("/")
    if sep and ("." in first or ":" in first or first == "localhost"):
        return rest
    return image if sep else f"library/{image}"


class _Templater:
    """Turns bundle manifests into template text, one site at a time."""

    def __init__(
        self,
        name: str,
        namespace: str,
        settings: Mapping[tuple[str, str], str],
        required: set[str],
        storage_class: str | None,
        *,
        naming: Naming | None = None,
        secret_names: frozenset[str] = frozenset(),
        secret_values: Mapping[str, str] | None = None,
        values_at: Mapping[str, Sequence[tuple[list[str], str, int]]] | None = None,
        value_defaults: Mapping[str, Any] | None = None,
        storage_env: Mapping[str, int] | None = None,
        scheduling: bool | frozenset[str] = False,
        priority: bool | frozenset[str] = False,
        priority_created: str | None = None,
        protected: frozenset[str] = frozenset(),
        per_release: frozenset[tuple[str, str]] = frozenset(),
    ) -> None:
        self.name = name
        #: 0.119.0: ``(kind, declared name)`` named from the release.
        self.per_release = per_release
        #: 0.119.0: the sites that refer to one of them (no value may set one).
        self.reference_sites: set[str] = set()
        #: 0.117.0: the StatefulSets the cluster autoscaler must not evict.
        self.protected = protected
        #: 0.97.0: workloads read nodeSelector, tolerations and affinity;
        #: 0.98.0: ``True`` every workload, a set of names only those.
        self.scheduling = scheduling
        #: 0.106.0: workloads read priorityClassName (``True`` every one, a
        #: set of names only those); ``priority_created`` is the name of the
        #: PriorityClass ``priorityClass.create`` installs, if any.
        self.priority = priority
        self.priority_created = priority_created
        #: 0.98.0: set while the storage probe's Job renders, when it is placed.
        self.place_probe = False
        self.namespace = namespace
        self.naming = naming or Naming()
        self.settings = settings
        self.required = required
        self.storage_class = storage_class
        #: 0.31.0: the app's Secrets ``existingSecret`` replaces (empty: no
        #: ``existingSecret`` value).
        self.secret_names = secret_names
        #: 0.80.0: app Secret → the value that replaces only it (empty: none).
        self.secret_values = dict(secret_values or {})
        #: 0.31.0: ``"Kind/name"`` → ``(pointer parts, value path, target
        #: number)``; the number counts the value's own targets (0.63.0).
        self.values_at = dict(values_at or {})
        #: 0.62.0: value path → its ``values.yaml`` default.
        self.value_defaults = dict(value_defaults or {})
        self.storage_env = dict(storage_env or {})
        #: 0.99.2: ConfigMap name → the value paths its content reads; 0.112.0:
        #: as ``(value path, data key)``, the key ``None`` when the value is
        #: not one data key (it counts for every reader).
        self.config_reads: dict[str, frozenset[tuple[str, str | None]]] = {}
        #: 0.99.2: app Secret name → the generator outputs it holds.
        self.secret_outputs: dict[str, tuple[str, ...]] = {}
        self.placed: set[tuple[str, int]] = set()  # (value path, target number)
        self.env_set: set[str] = set()
        self.sites: list[_Site] = []
        self.claims = False  # a StatefulSet with claim templates
        #: 0.112.0: each claim's declared size, by a name the texts show.
        self.claim_sizes: dict[str, str] = {}

    def scalar(self, expression: str) -> str:
        self.sites.append(_Site(expression))
        return f"__piceli_helm_{len(self.sites) - 1}__"

    def optional(
        self, mapping: dict[str, Any], key: str, expression: str, body: str = ""
    ) -> None:
        mapping.pop(key, None)
        self.sites.append(_Site(expression, key, body or "{{ toJson . }}"))
        mapping[f"~~piceli_helm_{len(self.sites) - 1}"] = None

    def setting(self, value: str) -> str:
        if value in self.required:
            message = f"{value} is required: --set {value}=..."
            return self.scalar(
                f"{{{{ required {_literal(message)} {_value(value)} | toString | toJson }}}}"
            )
        return self.scalar(
            f'{{{{ {_value(value)} | default "" | toString | toJson }}}}'
        )

    def manifest(self, item: BundleObject) -> dict[str, Any]:
        manifest = copy.deepcopy(dict(item.manifest))
        kind = str(manifest.get("kind"))
        metadata = manifest.setdefault("metadata", {})
        labels = metadata.setdefault("labels", {})
        labels["helm.sh/chart"] = self.scalar(
            '{{ printf "%s-%s" $.Chart.Name ($.Chart.Version | replace "+" "_") | toJson }}'
        )
        labels["app.kubernetes.io/managed-by"] = self.scalar(
            "{{ $.Release.Service | toJson }}"
        )
        annotations = metadata.get("annotations") or {}
        namespace_key = self.naming.key(NAMESPACE_ANNOTATION)
        if annotations.get(namespace_key) == self.namespace:
            annotations[namespace_key] = self.namespace_site()
        #: 0.119.0: values aim at the declared name, not the chart's.
        declared_name = str(metadata.get("name"))
        if item.cluster:
            if (kind, declared_name) in self.per_release:
                metadata["name"] = self.scalar(
                    f"{{{{ {self.reference(kind, declared_name)} | toJson }}}}"
                )
            else:
                metadata["name"] = self.cluster_name(declared_name)
        if kind in {"ClusterRoleBinding", "RoleBinding"}:
            role = manifest.get("roleRef") or {}
            if role.get("kind") == "ClusterRole" and isinstance(role.get("name"), str):
                role["name"] = self.cluster_name(role["name"])
            for subject in manifest.get("subjects") or ():
                if isinstance(subject, dict) and subject.get("namespace") == (
                    self.namespace
                ):
                    subject["namespace"] = self.namespace_site()
        if kind == "ConfigMap":
            data = manifest.get("data") or {}
            config = str(metadata.get("name"))
            for key in sorted(data):
                value = self.settings.get((config, key))
                if value is not None:
                    data[key] = self.setting(value)
        if kind == "PersistentVolumeClaim":
            self.storage(manifest.setdefault("spec", {}), str(metadata.get("name")))
        pod_path = _POD_PATHS.get(kind)
        if pod_path is not None:
            self.workload(manifest, pod_path)
        if kind == "Ingress":
            self.refer(manifest.get("spec") or {}, "ingressClassName", "IngressClass")
        key_name = declared_name if item.cluster else metadata.get("name")
        self.place_values(f"{kind}/{key_name}", manifest)
        return self.escape(manifest)

    def reference(self, kind: str, name: str) -> str:
        """0.119.0: the template expression of the ``kind`` called ``name``:
        this release's own name when the chart names it, else ``name``."""
        if (kind, name) not in self.per_release:
            return _literal(name)
        helper = _literal(f"{self.name}.clusterName")
        return f"(include {helper} (list $.Release.Namespace {_literal(name)}))"

    def refer(self, mapping: dict[str, Any], key: str, kind: str) -> None:
        """0.119.0: ``mapping[key]`` follows the name of the ``kind`` it names."""
        name = mapping.get(key)
        if isinstance(name, str) and (kind, name) in self.per_release:
            site = self.scalar(f"{{{{ {self.reference(kind, name)} | toJson }}}}")
            self.reference_sites.add(site)
            mapping[key] = site

    def place_values(self, key: str, manifest: dict[str, Any]) -> None:
        """Each :class:`HelmValue` aimed at ``key``, at its pointer."""
        for parts, value, number in self.values_at.get(key, ()):
            try:
                parent = _walk(manifest, parts[:-1])
                last = parts[-1]
                if isinstance(parent, dict):
                    current = parent.get(last)
                    if isinstance(current, str) and current in self.reference_sites:
                        raise BundleError(
                            "bundle-invalid",
                            f"value {value}: /{'/'.join(parts)} of {key} names a "
                            "cluster-scoped object the chart names per release",
                        )
                if isinstance(parent, list):
                    index = int(last)
                    if not 0 <= index < len(parent):
                        raise IndexError(last)
                    parent[index] = self.placed_value(value, parent[index])
                elif isinstance(parent, dict) and last in parent:
                    parent[last] = self.placed_value(value, parent[last])
                else:
                    raise KeyError(last)
            except BundleError:
                raise
            except (KeyError, IndexError, TypeError, ValueError):
                raise BundleError(
                    "bundle-invalid",
                    f"value {value}: {key} has nothing at /{'/'.join(parts)}",
                ) from None
            self.placed.add((value, number))

    def placed_value(self, value: str, current: Any = None) -> str:
        """The value, or its default when the values lack it (0.62.0).

        0.65.0: where the object holds a string (a ConfigMap key, an
        environment variable), a scalar value is written as one: ``"true"``."""
        ref = _value(value)
        default = self.value_defaults.get(value)
        if isinstance(current, str) and not isinstance(default, list | dict):
            text = _literal(_text(default))
            return self.scalar(
                f'{{{{ if kindIs "invalid" {ref} }}}}{{{{ {text} | toJson }}}}'
                f"{{{{ else }}}}{{{{ {ref} | toString | toJson }}}}{{{{ end }}}}"
            )
        literal = _literal(json.dumps(default))
        return self.scalar(
            f'{{{{ if kindIs "invalid" {ref} }}}}{{{{ {literal} }}}}'
            f"{{{{ else }}}}{{{{ toJson {ref} }}}}{{{{ end }}}}"
        )

    def namespace_site(self) -> str:
        return self.scalar("{{ $.Release.Namespace | toJson }}")

    def cluster_name(self, name: str) -> str:
        prefix = f"{self.namespace}:"
        if not name.startswith(prefix):
            return name
        rest = _literal(name[len(prefix) :])
        return self.scalar(
            f'{{{{ printf "%s:%s" $.Release.Namespace {rest} | toJson }}}}'
        )

    def storage(self, spec: dict[str, Any], claim: str) -> None:
        fallback = spec.get("storageClassName") or self.storage_class
        expression = "$.Values.storageClass"
        if fallback:
            default = self.reference("StorageClass", str(fallback))
            expression = f"({expression} | default {default})"
        self.optional(spec, "storageClassName", expression)
        requests = (spec.get("resources") or {}).get("requests")
        if isinstance(requests, dict) and isinstance(requests.get("storage"), str):
            self.claim_sizes[claim] = requests["storage"]
            size = _literal(requests["storage"])
            requests["storage"] = self.scalar(
                f"{{{{ {_value('storage.size')} | default {size} | toJson }}}}"
            )

    def workload(self, manifest: dict[str, Any], pod_path: Sequence[str]) -> None:
        spec = manifest.get("spec") or {}
        templates = spec.get("volumeClaimTemplates") or ()
        owner = str((manifest.get("metadata") or {}).get("name"))
        for template in templates:
            if isinstance(template, dict):
                name = (template.get("metadata") or {}).get("name")
                self.storage(template.setdefault("spec", {}), f"{name} of {owner}")
        if manifest.get("kind") == "StatefulSet" and templates:
            self.claims = True
            policy = spec.setdefault("persistentVolumeClaimRetentionPolicy", {})
            kept = _literal(str(policy.get("whenDeleted") or "Retain"))
            policy["whenDeleted"] = self.scalar(
                f'{{{{ if $.Values.deleteDataOnUninstall }}}}"Delete"{{{{ else }}}}{kept}{{{{ end }}}}'
            )
            policy.setdefault("whenScaled", "Retain")
        pod = _dig(manifest, pod_path)
        if not isinstance(pod, dict):
            return
        annotations = _dig(manifest, (*pod_path[:-1], "metadata", "annotations"))
        if isinstance(annotations, dict):
            self.digests(annotations, pod)
        if self.secret_names or self.secret_values:
            self.existing_secret(pod)
        if _reads_release_name(pod, self.naming):
            # 0.46.0: HelmRelease.name reads this pod annotation.
            meta = _dig(manifest, pod_path[:-1])
            if isinstance(meta, dict):
                notes = meta.setdefault("metadata", {}).setdefault("annotations", {})
                notes[self.naming.key(HELM_RELEASE)] = self.scalar(
                    "{{ $.Release.Name | toJson }}"
                )
        for group in ("initContainers", "containers"):
            for container in pod.get(group) or ():
                if isinstance(container, dict):
                    self.disk_env(container)
                image = container.get("image") if isinstance(container, dict) else None
                if isinstance(image, str):
                    container["image"] = self.scalar(self.image(image))
        if self.place_probe or self.schedules(manifest):
            self.schedule(pod)
        if self.prioritizes(manifest):
            self.prioritize(pod)
        self.refer(pod, "priorityClassName", "PriorityClass")
        self.refer(pod, "runtimeClassName", "RuntimeClass")
        if manifest.get("kind") == "StatefulSet" and owner in self.protected:
            self.protect(manifest, owner)
        if "imagePullSecrets" not in pod:
            self.optional(
                pod,
                "imagePullSecrets",
                _value("image.pullSecrets"),
                "{{ $names := list }}{{ range . }}"
                '{{ $names = append $names (dict "name" .) }}{{ end }}'
                "{{ toJson $names }}",
            )

    def protect(self, manifest: dict[str, Any], owner: str) -> None:
        """0.117.0: the pod annotation that keeps the cluster autoscaler from
        evicting it, under ``protectFromEviction.enabled``; where a value sets
        the replicas, only while there is one."""
        test = _flag("protectFromEviction.enabled", True, True)
        for parts, value, _number in self.values_at.get(f"StatefulSet/{owner}", ()):
            if parts == ["spec", "replicas"]:
                default = int(self.value_defaults.get(value, 1))
                test = (
                    f"and {_group(test)} (eq (int (toString ({_value(value)} "
                    f"| default {default}))) 1)"
                )
        meta = manifest["spec"]["template"].setdefault("metadata", {})
        annotations = meta.get("annotations") or {}
        meta["annotations"] = annotations
        self.optional(annotations, SAFE_TO_EVICT, test, '"false"')

    def digests(self, annotations: dict[str, Any], pod: Mapping[str, Any]) -> None:
        """The pod template's digests cover only what this pod reads (0.99.2).

        ``configmaps-digest``: the bundle's digest of the ConfigMaps the pod
        reads, and the values written into those ConfigMaps (``config_reads``).
        0.112.0: only the values of the keys the pod reads (a read of the
        whole ConfigMap counts them all); live values are left out.
        A value the pod template itself reads changes the template anyway.
        ``secrets-digest``: the bundle's digest and the generated values held
        by the Secrets the pod reads, from the same memoized
        ``<name>.secrets`` the Secrets template writes, so an install followed
        by an unchanged upgrade rolls nothing."""
        from piceli.k8s.ops.content_digest import pod_references

        refs = pod_references(pod)
        config_key = self.naming.key(CONFIG_DIGEST)
        own = annotations.get(config_key)
        if isinstance(own, str):
            keys = _config_keys(pod)
            reads = sorted(
                {
                    path
                    for name, read in keys.items()
                    for path, key in self.config_reads.get(name, ())
                    if read is None or key is None or key in read
                }
            )
            parts = [_literal(own)]
            if reads:
                listed = " ".join(_group(_value(path)) for path in reads)
                parts.append(f"(toJson (list {listed}))")
            annotations[config_key] = self.scalar(_digest(parts))
        secret_key = self.naming.key(SECRET_DIGEST)
        own = annotations.get(secret_key)
        if not isinstance(own, str):
            return
        outputs = sorted(
            {
                output
                for kind, name in refs
                if kind == "Secret"
                for output in self.secret_outputs.get(name, ())
            }
        )
        parts = [_literal(own)]
        if outputs:
            picked = " ".join(_literal(output) for output in outputs)
            parts.append(
                f'(toJson (pick (include "{self.name}.secrets" $ | fromJson) {picked}))'
            )
        if self.secret_values:
            # 0.80.0: the names of the existing Secrets join the digest, so
            # another name rolls the pods.
            parts += [
                f'({_value(path)} | default "")'
                for path in sorted(set(self.secret_values.values()))
            ]
        digest = _digest(parts)
        if self.secret_names:
            # 0.31.0: an existing Secret: its name, never its values.
            digest = (
                "{{ if $.Values.existingSecret }}"
                '{{ printf "sha256:%s" (sha256sum (printf "existing:%s" '
                "$.Values.existingSecret)) | toJson }}{{ else }}" + digest + "{{ end }}"
            )
        annotations[secret_key] = self.scalar(digest)

    def schedules(self, manifest: Mapping[str, Any]) -> bool:
        """0.98.0: whether the scheduling values reach this workload."""
        if isinstance(self.scheduling, frozenset):
            return (manifest.get("metadata") or {}).get("name") in self.scheduling
        return bool(self.scheduling)

    def schedule(self, pod: dict[str, Any]) -> None:
        """0.97.0: the pod's nodeSelector, tolerations and affinity from the
        values, merged with its own (the value wins on a key; tolerations
        are added)."""
        for key, (merged, empty, read) in SCHEDULING.items():
            ref = f"({_value(key)} | default {empty})"
            own = pod.get(key)
            expression = _value(key)
            if own:
                text = _literal(json.dumps(own, sort_keys=True, separators=(",", ":")))
                expression = merged.format(value=ref, own=f"({read} {text})")
            self.optional(pod, key, expression)

    def prioritizes(self, manifest: Mapping[str, Any]) -> bool:
        """0.106.0: whether ``priorityClassName`` reaches this workload."""
        if isinstance(self.priority, frozenset):
            return (manifest.get("metadata") or {}).get("name") in self.priority
        return bool(self.priority)

    def prioritize(self, pod: dict[str, Any]) -> None:
        """0.106.0: the pod's ``priorityClassName``: the value
        ``priorityClassName`` when set, else the class ``priorityClass.create``
        installs when true, else the pod's own (none: the key is left out)."""
        own = pod.get("priorityClassName")
        fallback = self.reference("PriorityClass", own if isinstance(own, str) else "")
        if self.priority_created is not None:
            created = _flag("priorityClass.create", False)
            fallback = (
                f"(ternary {self.reference('PriorityClass', self.priority_created)} "
                f"{fallback} "
                f"(default false {created}))"
            )
        self.optional(
            pod,
            "priorityClassName",
            f"{_value('priorityClassName')} | default {fallback}",
        )

    def image(self, image: str) -> str:
        """``image`` with ``image.registry`` in place of its registry, as JSON."""
        return (
            f'{{{{ include "{self.name}.image" (list {_literal(image)} '
            f"{_literal(_image_path(image))} {_value('image.registry')}) | toJson }}}}"
        )

    def _secret(self, name: Any) -> Any:
        if not isinstance(name, str):
            return name
        own = self.secret_values.get(name)
        if name in self.secret_names:
            # ``existingSecret`` replaces every Secret and wins over a value.
            fallback = _literal(name)
            if own is not None:
                fallback = f"({_value(own)} | default {fallback})"
            expression = f"$.Values.existingSecret | default {fallback}"
        elif own is not None:
            expression = f"{_value(own)} | default {_literal(name)}"
        else:
            return name
        return self.scalar(f"{{{{ {expression} | toJson }}}}")

    def existing_secret(self, pod: dict[str, Any]) -> None:
        """Every reference to an app Secret reads ``existingSecret`` when set
        (0.80.0: or the value that replaces that Secret)."""
        for group in ("initContainers", "containers"):
            for container in pod.get(group) or ():
                if not isinstance(container, dict):
                    continue
                for entry in container.get("env") or ():
                    ref = _dig(entry, ("valueFrom", "secretKeyRef"))
                    if isinstance(ref, dict):
                        ref["name"] = self._secret(ref.get("name"))
                for entry in container.get("envFrom") or ():
                    ref = entry.get("secretRef") if isinstance(entry, dict) else None
                    if isinstance(ref, dict):
                        ref["name"] = self._secret(ref.get("name"))
        for volume in pod.get("volumes") or ():
            if not isinstance(volume, dict):
                continue
            secret = volume.get("secret")
            if isinstance(secret, dict):
                secret["secretName"] = self._secret(secret.get("secretName"))
            for source in _dig(volume, ("projected", "sources")) or ():
                ref = source.get("secret") if isinstance(source, dict) else None
                if isinstance(ref, dict):
                    ref["name"] = self._secret(ref.get("name"))

    def disk_env(self, container: dict[str, Any]) -> None:
        """``storage_env``: the declared variable, or a share of ``storage.size``."""
        for entry in container.get("env") or ():
            if not isinstance(entry, dict):
                continue
            percent = self.storage_env.get(str(entry.get("name")))
            if percent is None or not isinstance(entry.get("value"), str):
                continue
            declared = _literal(entry["value"])
            entry["value"] = self.scalar(
                f"{{{{ if {_value('storage.size')} }}}}"
                f'{{{{ include "{self.name}.percentOf" (list {_value("storage.size")} '
                f"{int(percent)}) | toJson }}}}"
                f"{{{{ else }}}}{{{{ toJson {declared} }}}}{{{{ end }}}}"
            )
            self.env_set.add(str(entry["name"]))

    def escape(self, value: Any) -> Any:
        if isinstance(value, dict):
            for key in list(value):
                if isinstance(key, str) and "{{" in key:
                    raise BundleError(
                        "bundle-invalid",
                        "a mapping key holds '{{'; Helm cannot escape it",
                    )
                value[key] = self.escape(value[key])
            return value
        if isinstance(value, list):
            return [self.escape(item) for item in value]
        if isinstance(value, str) and "{{" in value and not _SCALAR.fullmatch(value):
            return self.scalar("{{ " + _literal(value) + " | toJson }}")
        return value

    def text(self, manifest: Mapping[str, Any]) -> str:
        import yaml

        body = yaml.safe_dump(dict(manifest), sort_keys=True, width=100000)
        body = _KEY.sub(self._key_text, body)
        return _SCALAR.sub(
            lambda match: self.sites[int(match.group(1))].expression, body
        )

    def _key_text(self, match: re.Match[str]) -> str:
        indent = match.group("indent")
        site = self.sites[int(match.group("site"))]
        return (
            f"{indent}{{{{- with {site.expression} }}}}\n"
            f"{indent}{site.key}: {site.body}\n"
            f"{indent}{{{{- end }}}}"
        )


# ------------------------------------------------------------ the secrets


def _secret_helper(
    name: str,
    bundle: Bundle,
    inputs: Mapping[str, str],
    optional_inputs: frozenset[str] = frozenset(),
    replaceable: Mapping[str, str] | None = None,
) -> str:
    """``<name>.secrets``: every generator output as JSON, kept across upgrades
    and made once per render (0.99.2).

    An input named in ``optional_inputs`` (value names) may stay empty.
    0.80.0: ``replaceable`` (app Secret → the value that replaces it): a
    generator whose outputs land only in Secrets whose value is set, and that
    no running generator needs, is skipped: nothing is made and an import is
    not required."""
    from piceli.bundle.prepare import required_generators
    from piceli.k8s.release_secret_spec import (
        ImportSecretSpec,
        RandomSecretSpec,
        StaticSecretSpec,
        TemplateSecretSpec,
        TlsCaSpec,
        TlsSelfSignedSpec,
    )

    generators = bundle.generators
    order = required_generators(bundle.secrets, generators)
    replaceable = replaceable or {}
    where: dict[str, tuple[int, str]] = {}
    spots: dict[str, list[tuple[int, str]]] = {}
    for number, plan in enumerate(bundle.secrets):
        for key, output in plan.keys:
            where.setdefault(output, (number, key))
            spots.setdefault(output, []).append((number, key))
    for output, found in spots.items():
        # Read an output back from a Secret that is always rendered first.
        for number, key in found:
            if bundle.secrets[number].name not in replaceable:
                where[output] = (number, key)
                break
    flags = _live_flags(bundle, order, replaceable)
    #: Secret number → the value that replaces it (0.80.0).
    replaced = {
        number: _value(replaceable[plan.name])
        for number, plan in enumerate(bundle.secrets)
        if plan.name in replaceable
    }
    # 0.99.2: generated once per render. Every include of ``<name>.secrets``
    # (the Secrets template, each workload's ``secrets-digest``) reads the
    # same values, kept on the render's root context (shared by every
    # template file); at install ``lookup`` finds nothing, so each include
    # generated new random values and the digests never matched the stored
    # Secrets.
    cache = _literal(f"_{name}.secrets")
    lines = [
        f'{{{{- define "{name}.secrets" -}}}}',
        f"{{{{- if not (hasKey . {cache}) -}}}}",
        f'{{{{- $_ := set . {cache} (include "{name}.secretsMade" .) -}}}}',
        "{{- end -}}",
        f"{{{{- get . {cache} -}}}}",
        "{{- end -}}",
        f'{{{{- define "{name}.secretsMade" -}}}}',
        "{{- $out := dict -}}",
        '{{- $v := "" -}}',
    ]
    for number, plan in enumerate(bundle.secrets):
        lines.append(
            f'{{{{- $s{number} := (lookup "v1" "Secret" .Release.Namespace '
            f"{_literal(plan.name)}) | default dict -}}}}"
        )
        lines.append(
            f'{{{{- $d{number} := (get $s{number} "data") | default dict -}}}}'
        )

    def kept(output: str) -> list[str]:
        if output not in where:
            return []
        # Without a replaceable Secret: the first Secret that holds it (0.79).
        found = spots[output] if replaceable else [where[output]]
        return [
            f"{{{{- if and (not $v) (hasKey $d{number} {_literal(key)}) -}}}}"
            f"{{{{- $v = get $d{number} {_literal(key)} | b64dec -}}}}{{{{- end -}}}}"
            for number, key in found
        ]

    lines += [line for _generator, line in flags.definitions]
    for generator in order:
        spec = generators[generator]
        out = _literal(generator)
        flag = flags.names.get(generator)
        if flag is not None:
            lines.append(f"{{{{- if {flag} -}}}}")
        if isinstance(spec, TlsCaSpec | TlsSelfSignedSpec):
            lines += _tls_lines(generator, spec, where, bundle.namespace, replaced)
            if flag is not None:
                lines.append("{{- end -}}")
            continue
        lines.append('{{- $v = "" -}}')
        if isinstance(spec, RandomSecretSpec):
            lines += kept(generator)
            lines.append(
                f'{{{{- if not $v -}}}}{{{{- $v = randBytes {spec.bytes} | replace "+" "-" '
                '| replace "/" "_" | trimAll "=" -}}{{- end -}}'
            )
        elif isinstance(spec, StaticSecretSpec):
            lines.append(f"{{{{- $v = {_literal(spec.value)} -}}}}")
        elif isinstance(spec, TemplateSecretSpec):
            parts = []
            position = 0
            for match in _TOKEN.finditer(spec.template):
                if match.start() > position:
                    parts.append(_literal(spec.template[position : match.start()]))
                token = match.group(0)
                if token in {"{{", "}}"}:
                    parts.append(_literal(token[0]))
                else:
                    parts.append(f"(get $out {_literal(match.group(1))})")
                position = match.end()
            if position < len(spec.template):
                parts.append(_literal(spec.template[position:]))
            lines.append(f"{{{{- $v = print {' '.join(parts) or _literal('')} -}}}}")
        else:
            value = inputs[generator]
            lines.append(f'{{{{- $v = {_value(value)} | default "" | toString -}}}}')
            if isinstance(spec, ImportSecretSpec) and spec.trim_newline:
                lines.append('{{- $v = regexReplaceAll "\\\\s+$" $v "" -}}')
            lines += kept(generator)
            message = (
                f"{value} is required on the first install: --set-file {value}=FILE"
            )
            if value not in optional_inputs:
                lines.append(
                    f"{{{{- if not $v -}}}}{{{{- fail {_literal(message)} -}}}}{{{{- end -}}}}"
                )
        lines.append(f"{{{{- $_ := set $out {out} $v -}}}}")
        if flag is not None:
            lines.append("{{- end -}}")
    lines += ["{{- toJson $out -}}", "{{- end -}}", ""]
    return "\n".join(lines)


@dataclass(frozen=True)
class _LiveFlags:
    """Generator → the Go variable that says it runs (absent: it always runs),
    and the lines that define those variables."""

    names: dict[str, str]
    definitions: list[tuple[str, str]]


def _live_flags(
    bundle: Bundle, order: Sequence[str], replaceable: Mapping[str, str]
) -> _LiveFlags:
    """0.80.0: which generators run when some Secrets are replaced.

    A generator runs when a Secret that is not replaced holds one of its
    outputs, or when a generator that runs reads it (a template's input).
    Only a Secret with a ``replaceable`` value can be replaced; a generator
    needed by a Secret that has none always runs."""
    from piceli.k8s.release_secret_spec import outputs

    if not replaceable:
        return _LiveFlags({}, [])
    generators = bundle.generators
    owners = {
        output.name: name
        for name, spec in generators.items()
        for output in outputs(name, spec)
    }
    holders: dict[str, set[str]] = {}  # generator → the Secrets that hold it
    for plan in bundle.secrets:
        for _key, output in plan.keys:
            holders.setdefault(owners[output], set()).add(plan.name)
    readers: dict[str, set[str]] = {}  # generator → generators that read it
    for name in order:
        spec = generators[name]
        template = getattr(spec, "template", None)
        if isinstance(template, str):
            for match in _TOKEN.finditer(template):
                owner = owners.get(match.group(1) or "")
                if owner is not None:
                    readers.setdefault(owner, set()).add(name)
    names: dict[str, str] = {}
    always: set[str] = set()
    definitions: list[tuple[str, str]] = []
    for number, name in reversed(list(enumerate(order))):
        if any(plan not in replaceable for plan in holders.get(name, ())) or (
            readers.get(name, set()) & always
        ):
            always.add(name)
            continue
        terms = {
            f"(not {_value(replaceable[plan])})" for plan in holders.get(name, ())
        } | {names[reader] for reader in readers.get(name, ())}
        ordered = sorted(terms)
        expression = ordered[0] if len(ordered) == 1 else f"(or {' '.join(ordered)})"
        names[name] = f"$run{number}"
        definitions.append((name, f"{{{{- $run{number} := {expression} -}}}}"))
    return _LiveFlags(names, definitions)


def _tls_names(names: Sequence[str], namespace: str) -> str:
    """A Go list of names; the bundle's namespace becomes the release's.

    ``intake.agent.svc`` built for namespace ``agent`` is
    ``intake.<release namespace>.svc`` in the chart (0.63.0)."""
    items = []
    for name in names:
        labels = name.split(".")
        if namespace in labels[1:]:
            at = labels.index(namespace, 1)
            text = ".".join([*labels[:at], "%s", *labels[at + 1 :]])
            items.append(f"(printf {_literal(text)} $.Release.Namespace)")
        else:
            items.append(_literal(name))
    return f"(list {' '.join(items)})"


def _tls_lines(
    generator: str,
    spec: Any,
    where: Mapping[str, tuple[int, str]],
    namespace: str,
    replaced: Mapping[int, str] | None = None,
) -> list[str]:
    """A private CA and its leaves (or one self-signed certificate), made at
    install with Sprig's ``genCA``/``genSignedCert`` (0.63.0).

    The outputs the app's Secrets hold are kept on upgrade when all of them
    are there; otherwise every output of the generator is made again (the
    CA key is not stored, so a new leaf needs a new CA). 0.80.0: an output
    held only by a Secret the client replaces cannot be read back, and nobody
    reads it, so it does not count (``replaced``: Secret number → its value)."""
    from piceli.k8s.release_secret_spec import TlsCaSpec, outputs

    if spec.rsa_bits != 2048:
        raise BundleError(
            "bundle-secret-unsupported",
            f"generator {generator!r}: a Helm chart makes 2048-bit RSA keys "
            f"(Sprig's genCA); rsa_bits={spec.rsa_bits} needs the kustomize "
            "bundle (prepare.sh) or an imported certificate",
        )
    if getattr(spec, "ip_addresses", ()) or any(
        leaf.ip_addresses for leaf in getattr(spec, "leaves", {}).values()
    ):
        raise BundleError(
            "bundle-secret-unsupported",
            f"generator {generator!r}: a chart's certificates name DNS names "
            "only; another cluster's IP addresses are not known in advance",
        )
    every = [output.name for output in outputs(generator, spec)]
    stored = [name for name in every if name in where]
    tag = "".join(ch if ch.isalnum() else "_" for ch in generator)
    lines = [f"{{{{- $keep_{tag} := {'true' if stored else 'false'} -}}}}"]
    for name in stored:
        number, key = where[name]
        missing = f"not (hasKey $d{number} {_literal(key)})"
        if replaced and number in replaced:
            missing = f"and (not {replaced[number]}) ({missing})"
        lines.append(
            f"{{{{- if {missing} -}}}}{{{{- $keep_{tag} = false -}}}}{{{{- end -}}}}"
        )
    lines.append(f"{{{{- if $keep_{tag} -}}}}")
    for name in every:
        if name in where:
            number, key = where[name]
            value = f"get $d{number} {_literal(key)} | b64dec"
        else:
            value = '""'  # not stored (the CA key): not needed once issued
        lines.append(f"{{{{- $_ := set $out {_literal(name)} ({value}) -}}}}")
    lines.append("{{- else -}}")
    if isinstance(spec, TlsCaSpec):
        lines.append(
            f"{{{{- $ca_{tag} := genCA {_literal(spec.common_name)} "
            f"{int(spec.ca_days)} -}}}}"
        )
        lines.append(
            f"{{{{- $_ := set $out {_literal(generator + '.ca.crt')} $ca_{tag}.Cert -}}}}"
        )
        lines.append(
            f"{{{{- $_ := set $out {_literal(generator + '.ca.key')} $ca_{tag}.Key -}}}}"
        )
        for leaf in sorted(spec.leaves):
            names = spec.leaves[leaf].dns_names
            lines.append(
                f"{{{{- $leaf := genSignedCert {_literal(names[0].split('.')[0])} "
                f"nil {_tls_names(names, namespace)} {int(spec.days)} $ca_{tag} -}}}}"
            )
            for part, field_name in (("crt", "Cert"), ("key", "Key")):
                lines.append(
                    f"{{{{- $_ := set $out {_literal(f'{generator}.{leaf}.{part}')} "
                    f"$leaf.{field_name} -}}}}"
                )
    else:
        names = spec.dns_names
        lines.append(
            f"{{{{- $leaf := genSelfSignedCert {_literal(names[0].split('.')[0])} "
            f"nil {_tls_names(names, namespace)} {int(spec.days)} -}}}}"
        )
        lines.append(
            f"{{{{- $_ := set $out {_literal(generator + '.crt')} $leaf.Cert -}}}}"
        )
        lines.append(
            f"{{{{- $_ := set $out {_literal(generator + '.key')} $leaf.Key -}}}}"
        )
    lines.append("{{- end -}}")
    return lines


def _secrets_template(
    name: str,
    bundle: Bundle,
    omissible: frozenset[str] = frozenset(),
    replaceable: Mapping[str, str] | None = None,
) -> str:
    """The Secrets; a key filled by a generator in ``omissible`` (an optional
    input) is left out while its value is empty. 0.80.0: a Secret in
    ``replaceable`` (name → its value) is left out when that value is set."""
    import yaml

    replaceable = replaceable or {}
    documents = [f'{{{{- $values := include "{name}.secrets" $ | fromJson }}}}']
    for plan in bundle.secrets:
        header = {
            "apiVersion": "v1",
            "kind": "Secret",
            "metadata": {
                "name": plan.name,
                "labels": {PART_OF: bundle.name},
                "annotations": {
                    bundle.naming.key(BUNDLE_ANNOTATION): (
                        f"{bundle.name}@{bundle.version}"
                    )
                },
            },
            "type": plan.type,
        }
        text = yaml.safe_dump(header, sort_keys=True)
        text = text.replace(
            "  labels:\n",
            "  labels:\n"
            "    app.kubernetes.io/managed-by: {{ $.Release.Service | toJson }}\n"
            '    helm.sh/chart: {{ printf "%s-%s" $.Chart.Name ($.Chart.Version '
            '| replace "+" "_") | toJson }}\n',
            1,
        )
        data = ""
        for key, output in plan.keys:
            line = f"  {json.dumps(key)}: {{{{ get $values {_literal(output)} | b64enc | toJson }}}}\n"
            if output in omissible:
                line = (
                    f"{{{{- if get $values {_literal(output)} }}}}\n"
                    f"{line}{{{{- end }}}}\n"
                )
            data += line
        document = "---\n" + text + "data:\n" + data
        if plan.name in replaceable:
            document = (
                f"{{{{- if not {_value(replaceable[plan.name])} }}}}\n"
                f"{document}{{{{- end }}}}\n"
            )
        documents.append(document)
    return "\n".join(documents)


# ------------------------------------------------------------------ chart


@dataclass(frozen=True)
class HelmBundle:
    """A client chart built from a bundle (see :func:`build_helm`)."""

    name: str
    version: str
    app_version: str
    files: dict[str, bytes] = field(repr=False)
    settings: dict[str, tuple[str, str]]
    inputs: dict[str, str]  # generator → value name
    toggles: tuple[str, ...]
    required: tuple[str, ...]
    cluster_objects: tuple[str, ...]
    claims: bool
    #: 0.112.0: each claim's declared size (``storage.size`` texts).
    claim_sizes: tuple[tuple[str, str], ...] = ()
    #: 0.31.0: the optional-object values, the values written into objects,
    #: and the keys an ``existingSecret`` holds (empty: not offered).
    optional: tuple[str, ...] = ()
    values: tuple[str, ...] = ()
    existing_secret_keys: tuple[str, ...] = ()
    #: 0.80.0: value → (the app Secrets it replaces, the keys its Secret holds).
    existing_secret_values: tuple[
        tuple[str, tuple[str, ...], tuple[str, ...]], ...
    ] = ()
    #: 0.34.0: the inputs the client may leave out (value names).
    optional_inputs: tuple[str, ...] = ()
    #: 0.65.0: retired value → what to use instead.
    retired: tuple[tuple[str, str], ...] = ()
    #: 0.80.0: the names the operator sees (the tool in comments and README).
    naming: Naming = field(default_factory=Naming)
    #: 0.94.0: the storage probe the chart runs before install, if any.
    storage_probe: StorageProbe | None = None
    #: 0.119.0: the longest wait of each of the probe's Jobs, in seconds.
    probe_waits: tuple[int, ...] = ()
    #: 0.95.0: (the ``if`` test, the line) of each optional value's note.
    notes: tuple[tuple[str, str], ...] = ()
    #: 0.97.0: the chart has the values nodeSelector, tolerations, affinity.
    scheduling: bool = False
    #: 0.98.0: the workloads that read them (empty: every workload).
    scheduled: tuple[str, ...] = ()
    #: 0.106.0: the chart has the value priorityClassName.
    priority: bool = False
    #: 0.106.0: the workloads that read it (empty: every workload).
    prioritized: tuple[str, ...] = ()
    #: 0.106.0: the PriorityClass ``priorityClass.create`` installs ("Kind/name").
    priority_created: str = ""
    #: 0.107.0: value name → the values it accepts (the schema's ``enum``).
    allowed: tuple[tuple[str, tuple[Any, ...]], ...] = ()
    #: 0.107.0: value or setting name → the objects it renders when set.
    set_objects: tuple[tuple[str, tuple[str, ...]], ...] = ()
    #: 0.117.0: the StatefulSets ``protectFromEviction.enabled`` covers.
    protected: tuple[str, ...] = ()
    #: 0.113.0: the network-policy probe the chart runs after install, if any.
    policy_probe: PolicyProbe | None = None
    #: 0.134.0: "Kind/name" of the workloads declared ``expect_ready=False``
    #: (not in the chart's files; a chart environment does not wait for them).
    expected_not_ready: tuple[str, ...] = ()

    def metadata(self) -> dict[str, Any]:
        return {
            "apiVersion": "v2",
            "name": self.name,
            "version": self.version,
            "appVersion": self.app_version,
            "type": "application",
            "description": f"{self.name}, packaged by {self.naming.tool_name} for a client's cluster",
        }

    @property
    def archive_name(self) -> str:
        return f"{self.name}-{self.version}.tgz"

    @property
    def tag(self) -> str:
        return self.version.replace("+", "_")

    def archive(self) -> bytes:
        """The chart archive ``helm package`` would write; byte-identical per chart."""
        from piceli.gitops import ManifestFile, gzip_bytes, tar_bytes

        return gzip_bytes(
            tar_bytes(
                [
                    ManifestFile(f"{self.name}/{path}", body)
                    for path, body in sorted(self.files.items())
                ]
            )
        )

    def oci(self) -> Any:
        """The OCI layout of ``helm push`` (Helm config and one chart layer)."""
        from piceli.chart import helm_oci

        return helm_oci(self.metadata(), self.archive(), self.archive_name)

    def public(self) -> dict[str, Any]:
        result: dict[str, Any] = {
            "chart": self.name,
            "version": self.version,
            "app_version": self.app_version,
            "settings": sorted(self.settings),
            "inputs": sorted(self.inputs.values()),
            "toggles": list(self.toggles),
            "required_values": list(self.required),
            "cluster_objects": list(self.cluster_objects),
            "optional": list(self.optional),
            "values": list(self.values),
            "existing_secret_keys": list(self.existing_secret_keys),
            "optional_inputs": list(self.optional_inputs),
        }
        if self.storage_probe is not None:
            result["storage_probe"] = {
                "timeout_seconds": self.storage_probe.timeout_seconds,
                "size": self.storage_probe.size,
            }
        if self.storage_probe is not None and self.storage_probe.choose:
            result["storage_probe"]["choose"] = True
        if self.protected:
            result["protect_from_eviction"] = list(self.protected)
        if self.policy_probe is not None:
            result["policy_probe"] = {
                "timeout_seconds": self.policy_probe.timeout_seconds
            }
        if self.priority:
            result["priority_class"] = {
                "workloads": list(self.prioritized),
                "create": self.priority_created or None,
            }
        if self.allowed:
            result["allowed"] = {name: list(items) for name, items in self.allowed}
        if self.set_objects:
            result["set_objects"] = {
                name: list(keys) for name, keys in self.set_objects
            }
        if self.existing_secret_values:
            result["existing_secrets"] = {
                name: {"secrets": list(secrets), "keys": list(keys)}
                for name, secrets, keys in self.existing_secret_values
            }
        return result


def _settings(
    bundle: Bundle, declared: Mapping[str, tuple[str, str]] | None
) -> dict[str, tuple[str, str]]:
    keys = {
        (item.name, key)
        for item in bundle.objects
        if item.kind == "ConfigMap"
        for key in (item.manifest.get("data") or {})
    }
    result: dict[str, tuple[str, str]] = {}
    if declared is None:
        for config, key in sorted(keys):
            name = _check_name(value_name(key), f"ConfigMap {config} key {key!r} as")
            if name in result:
                raise BundleError(
                    "bundle-invalid",
                    f"two ConfigMap keys become the value {name!r}; name the "
                    "settings with HelmChart(settings=...)",
                )
            result[name] = (config, key)
        return result
    for name, ref in declared.items():
        _check_name(name, "setting")
        if ref not in keys:
            raise BundleError(
                "bundle-invalid",
                f"setting {name!r} names ConfigMap {ref[0]} key {ref[1]!r}, which "
                "the bundle lacks",
            )
        result[name] = ref
    return result


def _secret_value_path(name: str) -> tuple[str, ...]:
    """The parts of an ``existing_secrets`` value name: ``existingSecret``
    itself, or a dotted value like the other optional values."""
    if name == "existingSecret":
        return ("existingSecret",)
    return _check_path(name, "existing_secrets value")


def _existing_text(secrets: Sequence[str], keys: Sequence[str]) -> str:
    return (
        f"a Secret you created with the keys {', '.join(keys)}; the chart then "
        f"does not make {', '.join(secrets)}"
    )


def _secret_values(
    bundle: Bundle, declared: Mapping[str, tuple[tuple[str, ...], tuple[str, ...]]]
) -> tuple[dict[str, tuple[str, ...]], dict[str, tuple[str, ...]]]:
    """Check ``existing_secrets`` against the app's Secrets: Secret name → the
    parts of its value, and value name → the keys its Secret must hold.

    :raises BundleError: ``bundle-invalid`` for a Secret the app lacks, a
        Secret in two values, or two Secrets of one value with a key in common
        (one Secret could not hold both)."""
    plans = {plan.name: plan for plan in bundle.secrets}
    where: dict[str, tuple[str, ...]] = {}
    owner: dict[str, str] = {}
    keys: dict[str, tuple[str, ...]] = {}
    for name, (parts, secrets) in sorted(declared.items()):
        unknown = sorted(set(secrets) - set(plans))
        if unknown:
            raise BundleError(
                "bundle-invalid",
                f"existing_secrets {name!r} names {unknown}, which the app lacks "
                f"(its Secrets: {sorted(plans)})",
            )
        held = [key for secret in secrets for key, _output in plans[secret].keys]
        repeated = sorted({key for key in held if held.count(key) > 1})
        if repeated:
            raise BundleError(
                "bundle-invalid",
                f"existing_secrets {name!r}: the Secrets share the key(s) "
                f"{repeated}, so one Secret could not hold them; use two values",
            )
        for secret in secrets:
            if secret in owner:
                raise BundleError(
                    "bundle-invalid",
                    f"Secret {secret} is in two existing_secrets values: "
                    f"{owner[secret]!r} and {name!r}",
                )
            owner[secret] = name
            where[secret] = parts
        keys[name] = tuple(sorted(held))
    return where, keys


def _config_reads(
    objects: Sequence[BundleObject],
    settings: Mapping[tuple[str, str], str],
    values_at: Mapping[str, Sequence[tuple[list[str], str, int]]],
    gates: Mapping[str, Collection[str]],
    live: Collection[str] = (),
) -> dict[str, frozenset[tuple[str, str | None]]]:
    """0.99.2: ConfigMap name → the value paths its rendered content reads.

    The same reads :meth:`_Templater.manifest` writes: a setting per key
    (``settings``: ``(ConfigMap, key)`` → value), each :class:`HelmValue`
    aimed at it (``values_at``), and the boolean values that make it
    optional or patch it (``gates``: file → value names). ``objects`` are
    the base render and every variant.

    0.112.0: each path comes with the ``data`` key it writes, or ``None``
    when it is not one key (a gate, a value aimed elsewhere in the
    ConfigMap): such a path counts for every reader. The ``live`` values
    are left out."""
    reads: dict[str, set[tuple[str, str | None]]] = {}
    for item in objects:
        if item.kind != "ConfigMap":
            continue
        found = reads.setdefault(item.name, set())
        for key in item.manifest.get("data") or {}:
            value = settings.get((item.name, key))
            if value is not None:
                found.add((value, key))
        for parts, value, _n in values_at.get(f"ConfigMap/{item.name}", ()):
            if value not in live:
                found.add((value, _data_key(parts)))
        found.update((value, None) for value in gates.get(item.file, ()))
    return {name: frozenset(paths) for name, paths in reads.items()}


def _data_key(parts: Sequence[str]) -> str | None:
    """0.112.0: the ConfigMap ``data`` key a pointer names (``/data/<key>``)."""
    return parts[1] if len(parts) == 2 and parts[0] == "data" else None


def _config_key_reads(pod: Mapping[str, Any]) -> list[tuple[str, str | None, str]]:
    """0.112.0: ``(ConfigMap, key, how)`` of each ConfigMap read of a pod spec.

    ``key`` is ``None`` for a read of the whole ConfigMap: ``envFrom``, or a
    volume (or projected source) without ``items``. ``how`` is ``env``
    (``configMapKeyRef``), ``envFrom``, ``volume``, or ``subPath``: a
    volume mount of one file, which the kubelet never refreshes. The same
    ConfigMaps as ``pod_references``."""
    containers = [
        container
        for group in ("initContainers", "containers", "ephemeralContainers")
        for container in pod.get(group) or ()
        if isinstance(container, Mapping)
    ]
    sub_paths: dict[str, set[str]] = {}
    for container in containers:
        for mount in container.get("volumeMounts") or ():
            if isinstance(mount, Mapping) and mount.get("subPath"):
                sub_paths.setdefault(str(mount.get("name")), set()).add(
                    str(mount["subPath"])
                )
    reads: list[tuple[str, str | None, str]] = []
    for volume in pod.get("volumes") or ():
        if not isinstance(volume, Mapping):
            continue
        sources = [volume.get("configMap")] + [
            source.get("configMap")
            for source in (volume.get("projected") or {}).get("sources") or ()
            if isinstance(source, Mapping)
        ]
        cuts = sub_paths.get(str(volume.get("name")), set())
        for source in sources:
            name = _ref_name(source)
            if name is None:
                continue
            assert isinstance(source, Mapping)
            items = [
                item for item in source.get("items") or () if isinstance(item, Mapping)
            ]
            if not items:
                # The whole ConfigMap: each key is the file of its own name.
                reads.append((name, None, "volume"))
                reads.extend((name, cut, "subPath") for cut in sorted(cuts))
                continue
            for item in items:
                key = str(item.get("key"))
                path = str(item.get("path") or key)
                cut = any(path == c or path.startswith(f"{c}/") for c in cuts)
                reads.append((name, key, "subPath" if cut else "volume"))
    for container in containers:
        for item in container.get("env") or ():
            source = item.get("valueFrom") if isinstance(item, Mapping) else None
            ref = source.get("configMapKeyRef") if isinstance(source, Mapping) else None
            name = _ref_name(ref)
            if name is not None:
                assert isinstance(ref, Mapping)
                reads.append((name, str(ref.get("key")), "env"))
        for item in container.get("envFrom") or ():
            ref = item.get("configMapRef") if isinstance(item, Mapping) else None
            name = _ref_name(ref)
            if name is not None:
                reads.append((name, None, "envFrom"))
    return reads


def _ref_name(ref: Any) -> str | None:
    """The ``name`` of a ConfigMap reference, when it has one."""
    name = ref.get("name") if isinstance(ref, Mapping) else None
    return name if isinstance(name, str) and name else None


def _config_keys(pod: Mapping[str, Any]) -> dict[str, frozenset[str] | None]:
    """0.112.0: ConfigMap name → the keys the pod reads (``None``: all)."""
    keys: dict[str, set[str] | None] = {}
    for name, key, _how in _config_key_reads(pod):
        known = keys.setdefault(name, set())
        if key is None or known is None:
            keys[name] = None
        else:
            known.add(key)
    return {
        name: None if read is None else frozenset(read) for name, read in keys.items()
    }


_HOW = {
    "env": "an environment variable (configMapKeyRef)",
    "envFrom": "envFrom (environment variables)",
    "subPath": "a subPath mount",
}


def _check_live(
    objects: Sequence[BundleObject],
    live: Mapping[str, Sequence[tuple[str, list[str]]]],
) -> None:
    """0.112.0: a live value is a ConfigMap key every pod mounts as a file.

    ``live``: value name → its targets (``"Kind/name"``, pointer parts).
    ``objects`` are the base render and every variant.

    :raises BundleError: ``bundle-invalid`` for a target that is not one
        key of a ConfigMap's ``data``, or a pod that reads the key through
        ``env``, ``envFrom`` or a ``subPath`` mount: the kubelet refreshes
        only a whole volume, so the program would never see a change."""
    keys: list[tuple[str, str, str]] = []  # (ConfigMap, key, value)
    for value, targets in sorted(live.items()):
        for target, parts in targets:
            kind, _, name = target.partition("/")
            key = _data_key(parts)
            if kind != "ConfigMap" or key is None:
                raise BundleError(
                    "bundle-invalid",
                    f"value {value} is live, so each target is a key of a "
                    f"ConfigMap's data (/data/<key>); {target} at "
                    f"/{'/'.join(parts)} is not",
                )
            keys.append((name, key, value))
    for item in objects:
        path = _POD_PATHS.get(item.kind)
        pod = _dig(dict(item.manifest), path) if path else None
        if not isinstance(pod, Mapping):
            continue
        for config, read, how in _config_key_reads(pod):
            if how == "volume":
                continue
            for name, key, value in keys:
                if config == name and read in (None, key):
                    raise BundleError(
                        "bundle-invalid",
                        f"value {value} is live, but {item.kind}/{item.name} "
                        f"reads ConfigMap {name} key {key} through {_HOW[how]}; "
                        "a live value is read from a configMap volume mounted "
                        "without subPath (the kubelet refreshes only those)",
                    )


def build_helm(
    bundle: Bundle,
    *,
    variants: Mapping[str, Bundle] | None = None,
    declaration: HelmChart | None = None,
    app_version: str | None = None,
) -> HelmBundle:
    """The chart of ``bundle``; ``variants`` are the bundles of each toggle.

    :raises BundleError: ``bundle-invalid`` (names, toggles, a build image),
        ``bundle-secret-unsupported`` (a TLS generator).
    """
    import yaml

    from piceli.bundle.prepare import client_inputs
    from piceli.chart import _APP_VERSION

    variants = dict(variants or {})
    naming = bundle.naming
    declared = declaration or HelmChart(bundle.name)
    app_version = bundle.version if app_version is None else app_version
    if not _APP_VERSION.fullmatch(app_version):
        raise BundleError(
            "bundle-invalid", "--app-version must be short printable text"
        )
    if any(item.source == "receipt" for item in bundle.images):
        raise BundleError(
            "bundle-invalid",
            "a Helm chart names its images by digest in a registry; push the "
            "build images and declare them repository@sha256:... (or use the "
            "kustomize bundle with --receipt)",
        )
    try:
        settings = _settings(bundle, declared.setting_keys())
    except ValueError as error:
        raise BundleError("bundle-invalid", str(error)) from None
    unknown_allowed = sorted(set(declared.allowed) - set(settings))
    if unknown_allowed:
        raise BundleError(
            "bundle-invalid",
            f"allowed names {unknown_allowed}, which are not settings (a "
            "HelmValue lists its own allowed values)",
        )
    inputs = {
        item["generator"]: _check_name(
            value_name(item["generator"]), f"secret input {item['generator']!r} as"
        )
        for item in client_inputs(bundle.secrets, bundle.generators)
    }
    toggles = {
        _check_name(name, "toggle"): toggle for name, toggle in declared.toggles.items()
    }
    try:
        optional = {
            name: (_check_path(name, "optional value"), item, item.keys())
            for name, item in declared.optional.items()
        }
        patched = {name for name, item in declared.optional.items() if item.resolved()}
        placed_values = {
            name: (_check_path(name, "value"), item, item.resolved())
            for name, item in declared.values.items()
        }
    except ValueError as error:
        raise BundleError("bundle-invalid", str(error)) from None
    priority = _priority(bundle, declared.priority_class)
    all_optional = dict(declared.optional)
    if priority is not None and priority.created:
        if "priorityClass.create" in optional:
            raise BundleError(
                "bundle-invalid",
                "priority_class adds the value priorityClass.create, which the "
                "chart already names",
            )
        made = HelmOptional(
            f"Install the PriorityClass <namespace>-{priority.created_name} "
            f"(value {priority.created_value}) and use it for "
            f"{_pods_of(priority.workloads)}",
            objects=[priority.created],
        )
        all_optional["priorityClass.create"] = made
        optional["priorityClass.create"] = (
            ("priorityClass", "create"),
            made,
            made.keys(),
        )
    try:
        secret_values = {
            name: (_secret_value_path(name), secrets)
            for name, secrets in declared.secret_values().items()
        }
    except ValueError as error:
        raise BundleError("bundle-invalid", str(error)) from None
    optional_inputs = frozenset(declared.optional_inputs)
    unknown_inputs = sorted(optional_inputs - set(inputs.values()))
    if unknown_inputs:
        raise BundleError(
            "bundle-invalid",
            f"optional_inputs names {unknown_inputs}, which are not secret inputs "
            f"(the inputs: {sorted(inputs.values())})",
        )
    storage_env = {}
    for env, percent in declared.storage_env.items():
        if (
            not isinstance(percent, int)
            or isinstance(percent, bool)
            or not (1 <= percent <= 100)
        ):
            raise BundleError(
                "bundle-invalid", f"storage_env {env}: a percent from 1 to 100"
            )
        storage_env[str(env)] = percent
    names = [*settings, *inputs.values(), *toggles]
    duplicated = sorted({name for name in names if names.count(name) > 1})
    if duplicated:
        raise BundleError("bundle-invalid", f"two values are named {duplicated}")
    paths = [
        parts for parts, _i, _k in (*optional.values(), *placed_values.values())
    ] + [parts for parts, _secrets in secret_values.values()]
    for parts in paths:
        clash = [
            other for other in paths
            if other != parts and other[: len(parts)] == parts
        ] or ([parts] if parts[0] in names else [])  # fmt: skip
        if clash or paths.count(parts) > 1:
            raise BundleError(
                "bundle-invalid", f"the value {'.'.join(parts)} is named twice"
            )
    scheduled = _scheduled(bundle, declared.scheduling)
    if declared.scheduling:
        taken = sorted(
            {"nodeSelector", "tolerations", "affinity"}
            & ({*names} | {parts[0] for parts in paths})
        )
        if taken:
            raise BundleError(
                "bundle-invalid",
                f"scheduling adds the values {taken}, which the chart already names",
            )
    if priority is not None and (
        "priorityClassName" in names
        or any(parts[0] == "priorityClassName" for parts in paths)
    ):
        raise BundleError(
            "bundle-invalid",
            "priority_class adds the value priorityClassName, which the chart "
            "already names",
        )
    probe = _storage_probe(bundle, declared.storage_probe, names, paths)
    protected: frozenset[str] = frozenset()
    if declared.protect_from_eviction:
        protected = _protected(bundle)
        if not protected:
            raise BundleError(
                "bundle-invalid",
                "protect_from_eviction needs a StatefulSet with one replica and "
                "a claim: the app declares none",
            )
        if "protectFromEviction" in names or any(
            parts[0] == "protectFromEviction" for parts in paths
        ):
            raise BundleError(
                "bundle-invalid", "the value protectFromEviction is named twice"
            )
    policy = _policy_probe(bundle, declared.policy_probe, names, paths)
    # 0.31.0: an existing Secret holds every key of the app's Secrets; two
    # Secrets with one key name could not share it, so it is not offered.
    secret_keys = [key for plan in bundle.secrets for key, _output in plan.keys]
    offer_existing = bool(secret_keys) and len(set(secret_keys)) == len(secret_keys)
    # 0.80.0: ``existingSecret`` declared in ``existing_secrets`` is a value
    # of its own Secrets, not the one that replaces every Secret.
    replace_all = offer_existing and "existingSecret" not in secret_values
    replaceable, secret_value_keys = _secret_values(bundle, secret_values)
    unknown = sorted(set(declared.required) - set(settings) - set(toggles))
    if unknown:
        raise BundleError(
            "bundle-invalid",
            f"required names {unknown}, which are not settings or toggles",
        )
    if set(variants) != set(toggles) | patched:
        raise BundleError(
            "bundle-invalid",
            "every toggle and patching optional value needs its rendered variant",
        )
    required = {name for name in declared.required if name in settings}
    reverse = {ref: name for name, ref in settings.items()}
    values_at: dict[str, list[tuple[list[str], str, int]]] = {}
    for name, (_parts, _item, targets) in placed_values.items():
        for number, (key, pointer) in enumerate(targets):
            values_at.setdefault(key, []).append((pointer, name, number))
    by_key = {f"{item.kind}/{item.name}": item for item in bundle.objects}
    per_release = _per_release(
        [*bundle.objects, *(item for v in variants.values() for item in v.objects)]
    )
    templater = _Templater(
        bundle.name, bundle.namespace, reverse, required, bundle.storage_class,
        naming=naming,
        secret_names=frozenset(plan.name for plan in bundle.secrets)
        if replace_all
        else frozenset(),
        secret_values={name: ".".join(path) for name, path in replaceable.items()},
        values_at=values_at, storage_env=storage_env,
        scheduling=True if scheduled is None else (scheduled or False),
        priority=False
        if priority is None
        else (True if priority.workloads is None else priority.workloads),
        priority_created=priority.created_name if priority and priority.created else None,
        protected=protected,
        per_release=per_release,
        value_defaults={
            name: _value_default(item, targets, by_key)
            for name, (_parts, item, targets) in placed_values.items()
        },
    )  # fmt: skip
    defaults = {name: toggle.default for name, toggle in toggles.items()}
    defaults.update({name: item.default for name, (_p, item, _k) in optional.items()})
    on_reuse = {name: toggle.default_on_reuse for name, toggle in toggles.items()}
    on_reuse.update(
        {name: item.default_on_reuse for name, (_p, item, _k) in optional.items()}
    )
    # 0.95.0: values that need other values.
    try:
        when = {
            name: item.conditions()
            for name, (_p, item, _k) in optional.items()
            if item.when
        }
        requires = declared.requirements()
    except ValueError as error:
        raise BundleError("bundle-invalid", str(error)) from None
    _check_dependencies(when, requires, defaults)

    # 0.107.0: values whose objects render when the value is set.
    set_values: dict[str, list[str]] = {}
    for name, (_parts, item, targets) in placed_values.items():
        if not item.objects:
            continue
        default = _value_default(item, targets, by_key)
        if not isinstance(default, (str, list)):
            raise BundleError(
                "bundle-invalid",
                f"value {name}: objects is for a string or list value (rendered "
                f"when not empty), got the default {default!r}",
            )
        try:
            set_values[name] = item.keys()
        except ValueError as error:
            raise BundleError("bundle-invalid", f"value {name}: {error}") from None
    for name, objects in sorted(declared.setting_objects.items()):
        if name not in settings:
            raise BundleError(
                "bundle-invalid",
                f"setting_objects names {name!r}, which is not a setting (a "
                f"HelmValue lists its own objects); the settings: {sorted(settings)}",
            )
        try:
            keys = HelmValue("", objects=objects).keys()
        except ValueError as error:
            raise BundleError("bundle-invalid", f"setting {name}: {error}") from None
        if not keys:
            raise BundleError(
                "bundle-invalid", f"setting_objects {name!r} names no object"
            )
        set_values[name] = keys

    def gate(name: str) -> str:
        """The test of ``name``: its own flag and, with ``when``, every other;
        0.107.0: for a value with objects, the value itself (set: not empty)."""
        if name in set_values:
            return _value(name)
        flags = [
            _flag(value, defaults[value], on_reuse[value])
            for value in (name, *when.get(name, ()))
        ]
        if len(flags) == 1:
            return flags[0]
        return "and " + " ".join(_group(flag) for flag in flags)

    depends: dict[str, str] = {}
    for name in sorted(set(when) | set(requires)):
        notes = [f"only with {other}=true" for other in when.get(name, ())]
        notes += [
            f"needs {other}=true (else the install fails)"
            for other in requires.get(name, ())
        ]
        depends[name] = "; ".join(notes)

    def noted(name: str, text: str) -> str:
        return f"{text}; {depends[name]}" if name in depends else text

    gated: dict[str, str] = {}
    for name, keys, what in (
        *((name, keys, "optional") for name, (_p, _i, keys) in optional.items()),
        *((name, keys, "value") for name, keys in set_values.items()),
    ):
        for key in keys:
            found = by_key.get(key)
            if found is None:
                raise BundleError(
                    "bundle-invalid",
                    f"{what} {name} names {key}, which the render lacks",
                )
            if found.file in gated:
                raise BundleError(
                    "bundle-invalid", f"{key} is optional under two values"
                )
            gated[found.file] = name

    base = {item.file: item for item in bundle.objects}
    order = [item.file for item in bundle.objects]
    changed: dict[str, list[str]] = {}
    for toggle, variant in variants.items():
        other = {item.file: item for item in variant.objects}
        for file in other:
            if file not in base and file not in order:
                order.append(file)
        for file in set(base) | set(other):
            mine, theirs = base.get(file), other.get(file)
            if (mine and mine.manifest) != (theirs and theirs.manifest):
                changed.setdefault(file, []).append(toggle)
    conflicts = sorted(file for file, owners in changed.items() if len(owners) > 1)
    if conflicts:
        raise BundleError(
            "bundle-invalid", f"two values patch the same object(s): {conflicts}"
        )
    # 0.106.0: another value may patch an optional object (it renders when
    # both hold); the value that makes it optional may not patch it itself.
    own_patch = sorted(
        file for file, owners in changed.items() if gated.get(file) == owners[0]
    )
    if own_patch:
        raise BundleError(
            "bundle-invalid",
            f"optional object(s) {own_patch} are also patched by the value that "
            "makes them optional; declare them already patched",
        )
    gates_of: dict[str, set[str]] = {}
    for file, name in (
        *gated.items(),
        *((file, owners[0]) for file, owners in changed.items()),
    ):
        gates_of.setdefault(file, set()).update({name, *when.get(name, ())})
    rendered = [
        *bundle.objects,
        *(item for v in variants.values() for item in v.objects),
    ]
    live = {
        name: targets
        for name, (_parts, item, targets) in placed_values.items()
        if item.live
    }
    _check_live(rendered, live)  # 0.112.0
    templater.config_reads = _config_reads(rendered, reverse, values_at, gates_of, live)
    templater.secret_outputs = {
        plan.name: tuple(output for _key, output in plan.keys)
        for plan in bundle.secrets
    }

    files: dict[str, bytes] = {}
    cluster_objects: list[str] = []
    for file in order:
        owners = changed.get(file)
        mine = base.get(file)
        if mine is not None and mine.cluster:
            cluster_objects.append(f"{mine.kind}/{mine.name}")
        header = f"# {file} ({naming.tool_name} {bundle.name} {bundle.version})\n"
        if not owners:
            assert mine is not None
            body = templater.text(templater.manifest(mine))
            if file in gated:
                flag = gate(gated[file])
                body = f"{{{{- if {flag} }}}}\n{body}{{{{- end }}}}\n"
            files[f"templates/{file}"] = (header + body).encode()
            continue
        toggle = owners[0]
        theirs = {item.file: item for item in variants[toggle].objects}.get(file)
        on = templater.text(templater.manifest(theirs)) if theirs else ""
        off = templater.text(templater.manifest(mine)) if mine else ""
        flag = gate(toggle)
        if on and off:
            body = f"{{{{- if {flag} }}}}\n{on}{{{{- else }}}}\n{off}{{{{- end }}}}\n"
        elif on:
            body = f"{{{{- if {flag} }}}}\n{on}{{{{- end }}}}\n"
        else:
            negated = f"({flag})" if flag.startswith("and ") else flag
            body = f"{{{{- if not {negated} }}}}\n{off}{{{{- end }}}}\n"
        if file in gated:
            # 0.106.0: an object another value makes optional: the patch
            # applies inside that value's gate, so with it off both are absent.
            body = f"{{{{- if {gate(gated[file])} }}}}\n{body}{{{{- end }}}}\n"
        files[f"templates/{file}"] = (header + body).encode()
    missing = sorted(
        name
        for name, (_parts, _item, targets) in placed_values.items()
        for number in range(len(targets))
        if (name, number) not in templater.placed
    )
    if missing:
        raise BundleError(
            "bundle-invalid",
            f"value(s) {sorted(set(missing))} name objects the render lacks",
        )
    unset = sorted(set(storage_env) - templater.env_set)
    if unset:
        raise BundleError(
            "bundle-invalid",
            f"storage_env names {unset}, which no container declares with a value",
        )
    if bundle.secrets:
        omissible = frozenset(
            generator for generator, value in inputs.items() if value in optional_inputs
        )
        body = _secrets_template(
            bundle.name,
            bundle,
            omissible,
            {name: ".".join(path) for name, path in replaceable.items()},
        )
        if replace_all:
            body = (
                f"{{{{- if not $.Values.existingSecret }}}}\n{body}\n{{{{- end }}}}\n"
            )
        files[naming.secrets_template] = (
            f"# The Secrets of {bundle.name}: generated once, kept across upgrades\n"
            + body
        ).encode()

    if requires:
        checks = [
            f"# {naming.product}-requires.yaml: values that need other values "
            f"({naming.tool_name} {bundle.name} {bundle.version})"
        ]
        for name, needed in sorted(requires.items()):
            for other in needed:
                first = _flag(name, defaults[name], on_reuse[name])
                second = _flag(other, defaults[other], on_reuse[other])
                message = f"{name}=true needs {other}=true"
                checks += [
                    f"{{{{- if and {_group(first)} (not {_group(second)}) }}}}",
                    f"{{{{- fail {_literal(message)} }}}}",
                    "{{- end }}",
                ]
        files[f"templates/{naming.product}-requires.yaml"] = (
            "\n".join(checks) + "\n"
        ).encode()

    if probe is not None:
        files[f"templates/{naming.product}-storage-probe.yaml"] = _probe_template(
            bundle,
            probe,
            templater,
            {
                base[file].name: gate(name)
                for file, name in gated.items()
                if file in base and base[file].kind == "StatefulSet"
            },
        ).encode()
    if policy is not None:
        files[f"templates/{naming.product}-policy-probe.yaml"] = _policy_template(
            bundle, policy, templater
        ).encode()

    descriptions = dict(declared.descriptions)
    allowed_of: dict[str, tuple[Any, ...]] = {}
    values: dict[str, Any] = {}
    schema: dict[str, Any] = {}
    comments: list[str] = []
    for name, (config, key) in sorted(settings.items()):
        default = (
            ""
            if name in required
            else str(
                next(
                    item.manifest["data"][key]
                    for item in bundle.objects
                    if item.kind == "ConfigMap" and item.name == config
                )
            )
        )
        values[name] = default
        text = descriptions.get(name) or f"ConfigMap {config}, key {key}"
        schema[name] = {
            "type": ["string", "number", "integer", "boolean"],
            "description": text,
        }
        listing = ""
        if name in declared.allowed:
            items = _checked_allowed(name, declared.allowed[name], "string")
            # A required setting starts empty: its default is not checked and
            # the schema names the value when the client sets none.
            if name not in required:
                _check_default(name, default, items)
            schema[name]["type"] = "string"
            schema[name]["enum"] = list(items)
            allowed_of[name] = items
            listing = f" (one of: {_listed(items)})"
        if name in set_values:  # 0.107.0
            listing += f" (set installs {', '.join(set_values[name])})"
        comments.append(
            f"# {name}: {text}{listing}" + (" (required)" if name in required else "")
        )
    for generator, name in sorted(inputs.items(), key=lambda item: item[1]):
        values[name] = ""
        text = descriptions.get(name) or f"secret input {generator}"
        schema[name] = {"type": "string", "description": text}
        comments.append(
            f"# {name}: {text} (optional: --set-file {name}=FILE; absent leaves its keys out)"
            if name in optional_inputs
            else f"# {name}: {text} (required on the first install: --set-file {name}=FILE)"
        )
    for name, toggle in sorted(toggles.items()):
        values[name] = toggle.default
        text = noted(name, descriptions.get(name) or toggle.description)
        schema[name] = {"type": "boolean", "description": text}
        comments.append(
            f"# {name}: {text}" + (" (required)" if name in required else "")
        )
    tree_values: dict[str, Any] = {}
    tree_schema: dict[str, Any] = {}

    def put(parts: tuple[str, ...], value: Any, node: dict[str, Any]) -> None:
        here_v, here_s = tree_values, tree_schema
        for part in parts[:-1]:
            here_v = here_v.setdefault(part, {})
            group = here_s.setdefault(
                part, {"type": "object", "additionalProperties": False,
                       "properties": {}},
            )  # fmt: skip
            here_s = group["properties"]
        here_v[parts[-1]] = value
        here_s[parts[-1]] = node

    for name, (parts, item, _keys) in sorted(optional.items()):
        text = noted(name, descriptions.get(name) or item.description)
        put(parts, item.default, {"type": "boolean", "description": text})
        comments.append(
            f"# {name}: {text} (true installs its objects"
            + (" and patches others)" if name in patched else ")")
        )
    for name, (parts, item, targets) in sorted(placed_values.items()):
        default = _value_default(item, targets, by_key)
        node: dict[str, Any] = {
            "description": (descriptions.get(name) or item.description)
            + (LIVE_NOTE if item.live else "")
        }
        kind = {list: "array", str: "string", bool: "boolean", int: "integer",
                float: "number", dict: "object"}.get(type(default))  # fmt: skip
        if kind is not None:
            node["type"] = kind
        listing = ""
        if item.allowed is not None:
            items = _checked_allowed(name, item.allowed, kind)
            _check_default(name, default, items)
            node["enum"] = list(items)
            allowed_of[name] = items
            listing = f" (one of: {_listed(items)})"
        put(parts, default, node)
        installs = (
            f" (set installs {', '.join(set_values[name])})"
            if name in set_values
            else ""
        )
        comments.append(f"# {name}: {node['description']}{listing}{installs}")
    for name, (parts, secrets) in sorted(secret_values.items()):
        text = descriptions.get(name) or _existing_text(
            secrets, secret_value_keys[name]
        )
        put(parts, "", {"type": "string", "description": text})
        comments.append(f"# {name}: {text}")
    for top in sorted(tree_values):
        values[top] = tree_values[top]
        schema[top] = tree_schema[top]
    if replace_all:
        values["existingSecret"] = ""
        schema["existingSecret"] = {
            "type": "string",
            "description": "A Secret you created holding every secret key "
            f"({', '.join(sorted(secret_keys))}); the chart then makes no Secret",
        }
        comments.append(
            "# existingSecret: a Secret you created with the keys "
            f"{', '.join(sorted(secret_keys))}; the chart then makes and reads no other"
        )
    values["storage"] = {"size": ""}
    schema["storage"] = {
        "type": "object",
        "additionalProperties": False,
        "properties": {
            "size": {
                "type": "string",
                "pattern": SIZE.pattern,
                "description": "Size of every claim; empty keeps each claim's "
                f"declared size{_declared_sizes(templater.claim_sizes)}",
            }
        },
    }
    comments.append(
        "# storage.size: size of every claim; empty keeps the declared sizes"
        f"{_declared_sizes(templater.claim_sizes)}"
    )
    values["image"] = {"registry": "", "pullSecrets": []}
    schema["image"] = {
        "type": "object",
        "additionalProperties": False,
        "properties": {
            "registry": {
                "type": "string",
                "description": "Registry host (and path) that replaces the registry "
                "of every image, for a mirror; the digests stay",
            },
            "pullSecrets": {
                "type": "array",
                "items": {"type": "string"},
                "description": "Names of existing image pull Secrets",
            },
        },
    }
    comments.append(
        "# image.registry: a mirror's host (and path) for every image; digests stay"
    )
    comments.append("# image.pullSecrets: names of existing image pull Secrets")
    values["storageClass"] = bundle.storage_class or ""
    chooses = _chooses(bundle, probe)
    schema["storageClass"] = {
        "type": "string",
        "description": "Storage class of every claim; empty for the cluster's default"
        + (f"; {_CHOSEN}" if chooses else ""),
    }
    comments.append(
        "# storageClass: storage class of every claim (empty: the cluster's default"
        + (f"; {_CHOSEN})" if chooses else ")")
    )
    if scheduled is None or scheduled:
        # 0.97.0: where every workload (and the storage probe) runs; 0.98.0:
        # or only the named ones.
        pods = _pods_of(scheduled)
        values.update(nodeSelector={}, tolerations=[], affinity={})
        schema["nodeSelector"] = {
            "type": "object",
            "additionalProperties": {"type": "string"},
            "description": f"Node labels {pods} need (merged with each "
            "workload's own; this value wins on a key)",
        }
        schema["tolerations"] = {
            "type": "array",
            "items": {"type": "object"},
            "description": f"Tolerations added to those of {pods}",
        }
        schema["affinity"] = {
            "type": "object",
            "description": f"Affinity of {pods} (merged with each workload's "
            "own; the storage probe takes only nodeAffinity)",
        }
        comments += [
            f"# nodeSelector: node labels {pods} need (merged with each "
            "workload's own)",
            f"# tolerations: added to those of {pods}",
            f"# affinity: the affinity of {pods} (merged; the storage probe "
            "takes only nodeAffinity)",
        ]
    if priority is not None:
        # 0.106.0: the class the named workloads carry; not in the default render.
        pods = _pods_of(priority.workloads)
        values["priorityClassName"] = ""
        schema["priorityClassName"] = {
            "type": "string",
            "description": f"Name of an existing PriorityClass for {pods} "
            "(for example system-node-critical); empty sets none",
        }
        comments.append(
            f"# priorityClassName: an existing PriorityClass for {pods} (empty: none)"
        )
    if templater.claims:
        values["deleteDataOnUninstall"] = False
        schema["deleteDataOnUninstall"] = {
            "type": "boolean",
            "description": "helm uninstall also deletes the StatefulSets' claims "
            "(their data); by default they stay",
        }
        comments.append(
            "# deleteDataOnUninstall: helm uninstall also deletes the data claims "
            "(default: they stay)"
        )
    if templater.protected:
        pods = ", ".join(sorted(templater.protected))
        values["protectFromEviction"] = {"enabled": True}
        schema["protectFromEviction"] = {
            "type": "object",
            "additionalProperties": False,
            "properties": {
                "enabled": {
                    "type": "boolean",
                    "description": "Keep the cluster autoscaler from evicting "
                    f"the pod of {pods} (its node is not scaled away)",
                }
            },
        }
        comments.append(
            "# protectFromEviction.enabled: the cluster autoscaler does not "
            f"evict the pod of {pods}"
        )
    if probe is not None:
        values["storageProbe"] = {
            "enabled": True,
            "timeoutSeconds": probe.timeout_seconds,
        }
        schema["storageProbe"] = {
            "type": "object",
            "additionalProperties": False,
            "properties": {
                "enabled": {
                    "type": "boolean",
                    "description": "Before install, check that storageClass "
                    f"attaches on the cluster's nodes ({probe.claim_text}, "
                    "deleted after)" + (f"; {_CHOOSES}" if chooses else ""),
                },
                "timeoutSeconds": {
                    "type": "integer",
                    "minimum": 10,
                    "maximum": 3600,
                    "description": "How long the probe waits for its pod; keep "
                    "it under helm's --timeout",
                },
            },
        }
        comments.append(
            "# storageProbe.enabled: before install, check that storageClass "
            f"attaches on these nodes ({probe.claim_text}, deleted after)"
            + (f"; {_CHOOSES}" if chooses else "")
        )
        comments.append(
            "# storageProbe.timeoutSeconds: how long the probe waits (under "
            "helm's --timeout)"
        )
        if probe.choose:
            # 0.119.0: the classes to try, in order.
            values["storageProbe"]["classes"] = []
            schema["storageProbe"]["properties"]["classes"] = {
                "type": "array",
                "maxItems": CANDIDATES,
                "items": {"type": "string", "minLength": 1},
                "description": f"With storageClass empty: {_ORDER}",
            }
            comments.append(
                f"# storageProbe.classes: with storageClass empty, {_ORDER}"
            )
    if policy is not None:
        values["policyProbe"] = {
            "enabled": True,
            "timeoutSeconds": policy.timeout_seconds,
        }
        schema["policyProbe"] = {
            "type": "object",
            "additionalProperties": False,
            "properties": {
                "enabled": {
                    "type": "boolean",
                    "description": "After install and upgrade, check whether "
                    "the cluster enforces NetworkPolicies (result in the "
                    "ConfigMap RELEASE-policy-probe; never fails the install)",
                },
                "timeoutSeconds": {
                    "type": "integer",
                    "minimum": 10,
                    "maximum": 3600,
                    "description": "How long the probe waits for its test pod; "
                    "keep it under helm's --timeout",
                },
            },
        }
        comments.append(
            "# policyProbe.enabled: after install and upgrade, check whether "
            "NetworkPolicies are enforced (a warning, never a failure)"
        )
        comments.append(
            "# policyProbe.timeoutSeconds: how long the probe waits for its "
            "test pod (under helm's --timeout)"
        )
    schema["global"] = {"type": "object"}
    retired = _retire(schema, declared.retired)
    if retired:
        comments.append(
            "# Retired (accepted, ignored): "
            + ", ".join(name for name, _hint in retired)
        )
    files["values.yaml"] = (
        f"# Values of {bundle.name} {bundle.version} (written by {naming.tool_with_helm}).\n"
        + "\n".join(comments)
        + "\n"
        + yaml.safe_dump(values, sort_keys=True, width=1000)
    ).encode()
    files["values.schema.json"] = (
        json.dumps(
            {
                "$schema": SCHEMA_DRAFT,
                "title": "Values",
                "type": "object",
                "additionalProperties": False,
                "properties": schema,
            },
            indent=2,
            sort_keys=True,
        )
        + "\n"
    ).encode()
    files["templates/_helpers.tpl"] = _helpers(bundle.name).encode()
    if per_release:
        files["templates/_helpers.tpl"] += _cluster_name_helper(bundle.name).encode()
    if probe is not None:
        # 0.94.0: the name of the probe's claim, pod and namespaced objects.
        files["templates/_helpers.tpl"] += (
            f'{{{{- define "{bundle.name}.storageProbe" -}}}}\n'
            '{{- printf "%s-storage-probe" .Release.Name | trunc 63 | trimSuffix "-" -}}\n'
            "{{- end -}}\n"
        ).encode()
    if policy is not None:
        # 0.113.0: the name of the policy probe's objects and its ConfigMap.
        files["templates/_helpers.tpl"] += (
            f'{{{{- define "{bundle.name}.policyProbe" -}}}}\n'
            '{{- printf "%s-policy-probe" .Release.Name | trunc 63 | trimSuffix "-" -}}\n'
            "{{- end -}}\n"
        ).encode()
    if bundle.secrets:
        files["templates/_helpers.tpl"] += _secret_helper(
            bundle.name,
            bundle,
            inputs,
            optional_inputs,
            {name: ".".join(path) for name, path in replaceable.items()},
        ).encode()
    try:
        notes = tuple(
            (gate(name), item.install_note())
            for name, (_p, item, _k) in sorted(optional.items())
            if item.install_note()
        )
    except ValueError as error:
        raise BundleError("bundle-invalid", str(error)) from None
    chart = HelmBundle(
        name=bundle.name,
        expected_not_ready=bundle.expected_not_ready,
        version=bundle.version,
        app_version=app_version,
        files=files,
        settings=settings,
        inputs=inputs,
        toggles=tuple(sorted(toggles)),
        required=tuple(sorted(required)),
        cluster_objects=tuple(cluster_objects),
        claims=templater.claims,
        claim_sizes=tuple(sorted(templater.claim_sizes.items())),
        optional=tuple(sorted(optional)),
        values=tuple(sorted(placed_values)),
        existing_secret_keys=tuple(sorted(secret_keys)) if replace_all else (),
        existing_secret_values=tuple(
            (name, secrets, secret_value_keys[name])
            for name, (_parts, secrets) in sorted(secret_values.items())
        ),
        optional_inputs=tuple(sorted(optional_inputs)),
        retired=retired,
        naming=naming,
        storage_probe=probe,
        probe_waits=_probe_waits(bundle, probe, templater),
        protected=tuple(sorted(protected)),
        policy_probe=policy,
        notes=notes,
        scheduling=scheduled is None or bool(scheduled),
        scheduled=tuple(sorted(scheduled or ())),
        priority=priority is not None,
        prioritized=tuple(sorted(priority.workloads or ())) if priority else (),
        priority_created=priority.created if priority else "",
        allowed=tuple(sorted(allowed_of.items())),
        set_objects=tuple(
            (name, tuple(keys)) for name, keys in sorted(set_values.items())
        ),
    )
    files["Chart.yaml"] = yaml.safe_dump(chart.metadata(), sort_keys=True).encode()
    files["templates/NOTES.txt"] = _notes(chart).encode()
    files["README.md"] = _readme(
        chart, descriptions, toggles, all_optional, declared.values, depends
    ).encode()
    return chart


def _checked_allowed(name: str, allowed: Any, kind: str | None) -> tuple[Any, ...]:
    """0.107.0: :func:`_allowed`, refused as ``bundle-invalid``."""
    try:
        return _allowed(name, allowed, kind)
    except ValueError as error:
        raise BundleError("bundle-invalid", str(error)) from None


def _check_default(name: str, default: Any, allowed: Sequence[Any]) -> None:
    """0.107.0: the default is one of the allowed values (else ``bundle-invalid``)."""
    if default not in allowed:
        raise BundleError(
            "bundle-invalid",
            f"{name}: the default {_text(default)!r} is not one of the allowed "
            f"values ({_listed(allowed)})",
        )


def _storage_probe(
    bundle: Bundle,
    declared: Any,
    names: Sequence[str],
    paths: Sequence[tuple[str, ...]],
) -> StorageProbe | None:
    """0.94.0: the declared probe, checked: a pinned image, a claim to
    probe, no value of its name, and every object past the safety gate."""
    from piceli.bundle.probe import first_claim, gate

    if declared is None:
        return None
    if not isinstance(declared, StorageProbe):
        raise BundleError("bundle-invalid", "storage_probe must be a StorageProbe")
    probe = declared.checked()
    manifests = [item.manifest for item in bundle.objects]
    if first_claim(manifests) is None:
        raise BundleError(
            "bundle-invalid",
            "storage_probe needs a claim to probe: the app declares no "
            "PersistentVolumeClaim or claim template; remove storage_probe",
        )
    if "storageProbe" in names or any(parts[0] == "storageProbe" for parts in paths):
        raise BundleError("bundle-invalid", "the value storageProbe is named twice")
    gate(
        bundle.name,
        bundle.namespace,
        {bundle.naming.key(BUNDLE_ANNOTATION): f"{bundle.name}@{bundle.version}"},
        probe,
        manifests,
    )
    return probe


def _policy_probe(
    bundle: Bundle,
    declared: Any,
    names: Sequence[str],
    paths: Sequence[tuple[str, ...]],
) -> PolicyProbe | None:
    """0.113.0: the declared policy probe, checked: a pinned image, a
    timeout in range, no value of its name, and every object past the
    safety gate."""
    from piceli.bundle.policy_probe import gate

    if declared is None:
        return None
    if not isinstance(declared, PolicyProbe):
        raise BundleError("bundle-invalid", "policy_probe must be a PolicyProbe")
    probe = declared.checked()
    if "policyProbe" in names or any(parts[0] == "policyProbe" for parts in paths):
        raise BundleError("bundle-invalid", "the value policyProbe is named twice")
    gate(
        bundle.name,
        bundle.namespace,
        {bundle.naming.key(BUNDLE_ANNOTATION): f"{bundle.name}@{bundle.version}"},
        probe,
    )
    return probe


def _scheduled(
    bundle: Bundle, declared: Any, what: str = "scheduling"
) -> frozenset[str] | None:
    """0.98.0: the workloads ``HelmChart(scheduling=...)`` names: ``None``
    for every workload (``True``), empty for none (``False``).

    :raises BundleError: ``bundle-invalid``: not a boolean or a list of
        names, an empty list, or a name that is not a workload of the bundle.
    """
    if isinstance(declared, bool):
        return None if declared else frozenset()
    if (
        isinstance(declared, str)
        or not isinstance(declared, Sequence)
        or not all(isinstance(name, str) and name for name in declared)
    ):
        raise BundleError(
            "bundle-invalid",
            f"{what}: True or a list of workload names, got {declared!r}",
        )
    if not declared:
        raise BundleError(
            "bundle-invalid",
            f"{what} names no workload: list one, or pass False",
        )
    workloads = sorted(
        {item.name for item in bundle.objects if item.kind in _POD_PATHS}
    )
    unknown = sorted(set(declared) - set(workloads))
    if unknown:
        raise BundleError(
            "bundle-invalid",
            f"{what} names {unknown}, which are not workloads of the bundle "
            f"(its workloads: {workloads})",
        )
    return frozenset(declared)


@dataclass(frozen=True)
class _Priority:
    """0.106.0: a checked :class:`HelmPriorityClass`."""

    workloads: frozenset[str] | None  # None: every workload
    created: str = ""  # "PriorityClass/name" the create value installs
    created_name: str = ""
    created_value: int = 0


def _priority(bundle: Bundle, declared: Any) -> _Priority | None:
    """0.106.0: the checked ``HelmChart(priority_class=...)``: the workloads
    that read ``priorityClassName`` and the PriorityClass ``create`` names
    (below 1,000,000,000, never the cluster's default).

    :raises BundleError: ``bundle-invalid``.
    """
    from piceli.app.resource import priority_class_value

    if declared is None:
        return None
    if not isinstance(declared, HelmPriorityClass):
        raise BundleError(
            "bundle-invalid", "priority_class must be a HelmPriorityClass"
        )
    workloads = _scheduled(bundle, declared.workloads, "priority_class workloads")
    if workloads is not None and not workloads:
        raise BundleError(
            "bundle-invalid",
            "priority_class names no workload: list one, or pass True",
        )
    if declared.create is None:
        return _Priority(workloads)
    try:
        key = _object_key(declared.create)
    except ValueError as error:
        raise BundleError("bundle-invalid", f"priority_class create: {error}") from None
    found = next(
        (item for item in bundle.objects if f"{item.kind}/{item.name}" == key), None
    )
    if found is None or found.kind != "PriorityClass":
        raise BundleError(
            "bundle-invalid",
            f"priority_class create names {key}, which is not a PriorityClass "
            "of the render (declare it with app.priority_class)",
        )
    manifest = found.manifest
    try:
        value = priority_class_value(manifest.get("value"), key)
    except ValueError as error:
        raise BundleError("bundle-invalid", f"priority_class create: {error}") from None
    if manifest.get("globalDefault"):
        raise BundleError(
            "bundle-invalid",
            f"priority_class create: {key} is the cluster's default class; a chart "
            "must not change every pod's priority",
        )
    return _Priority(workloads, key, found.name, value)


def _pods_of(scheduled: Collection[str] | None) -> str:
    """0.98.0: whose pods the scheduling values place, in words."""
    if not scheduled:
        return "every pod"
    return "the pods of " + ", ".join(sorted(scheduled))


#: 0.97.0: scheduling value → (the merge with a pod's own, the empty value,
#: the function that reads the pod's own JSON).
SCHEDULING = {
    "nodeSelector": ("(merge (deepCopy {value}) {own})", "dict", "fromJson"),
    "tolerations": ("(concat {own} {value})", "list", "fromJsonArray"),
    "affinity": ("(merge (deepCopy {value}) {own})", "dict", "fromJson"),
}


def _probe_pod(
    bundle: Bundle,
    annotation: Mapping[str, str],
    workload: Mapping[str, Any] | None,
    index: int = 0,
) -> str:
    """0.97.0: the probe pod's JSON (``PROBE_POD``) with the scheduling
    values set the way :meth:`_Templater.schedule` sets a workload's; of
    ``affinity`` only ``nodeAffinity`` (the app's pods do not exist yet).
    0.116.0: the pod of ``workload`` (a pod spec), the template variables
    numbered after the first placement."""
    from piceli.bundle.probe import as_json, pod_manifest

    pod = pod_manifest(bundle.name, annotation, workload)
    node = _value("affinity.nodeAffinity")
    suffix = str(index + 1) if index else ""
    pod_var, spec_var = f"$probePod{suffix}", f"$probeSpec{suffix}"
    return (
        # No left trim on the first action: it would eat the space after
        # ``value:``.
        f"{{{{ {pod_var} := fromJson {_literal(as_json(pod))} -}}}}"
        f"{{{{- {spec_var} := {pod_var}.spec -}}}}"
        f"{{{{- with (merge (deepCopy ({_value('nodeSelector')} | default dict)) "
        f"({spec_var}.nodeSelector | default dict)) -}}}}"
        f'{{{{- $_ := set {spec_var} "nodeSelector" . -}}}}{{{{- end -}}}}'
        f"{{{{- with (concat ({spec_var}.tolerations | default list) "
        f"({_value('tolerations')} | default list)) -}}}}"
        f'{{{{- $_ := set {spec_var} "tolerations" . -}}}}{{{{- end -}}}}'
        f"{{{{- with {node} -}}}}"
        f'{{{{- $_ := set {spec_var} "affinity" (dict "nodeAffinity" .) -}}}}'
        "{{- end -}}"
        f"{{{{ {pod_var} | toJson | toJson }}}}"
    )


#: 0.118.0: what a ``choose`` probe adds to the texts of the values.
_CHOSEN = "for claim templates the storage probe picks a class that attaches"
_CHOOSES = "with storageClass empty it picks a class for the claim templates"
#: 0.119.0: the order a ``choose`` probe tries the classes in, in words.
_ORDER = (
    "the storage classes to try, in this order (at most 5); empty: the "
    "cluster's default class, then from cheap to dear where the disk type is "
    "known (Google, AWS and Azure disks), then by name"
)


def _chooses(bundle: Bundle, probe: StorageProbe | None) -> bool:
    """Whether the probe picks the class when ``storageClass`` is empty: it
    was asked to, and the app declares no class of its own."""
    from piceli.bundle.probe import first_claim

    if probe is None or not probe.choose:
        return False
    claim = first_claim([item.manifest for item in bundle.objects]) or {}
    return not (claim.get("storageClassName") or bundle.storage_class)


def _probe_waits(
    bundle: Bundle, probe: StorageProbe | None, templater: _Templater
) -> tuple[int, ...]:
    """0.119.0: the longest wait of each Job of the probe, in seconds."""
    from piceli.bundle.probe import claim_sizes, job_seconds, placements

    if probe is None:
        return ()
    manifests = [item.manifest for item in bundle.objects]
    return tuple(
        job_seconds(
            probe, 1 if probe.size else len(claim_sizes(manifests, item.workloads))
        )
        for item in placements(manifests, templater.schedules)
    )


def _probe_template(
    bundle: Bundle,
    probe: StorageProbe,
    templater: _Templater,
    gates: Mapping[str, str],
) -> str:
    """0.94.0: the probe's hook objects, rendered when ``storageProbe.enabled``.

    0.117.0: ``gates``: the test under which each optional StatefulSet renders,
    so ``choose`` creates no claims for one left out."""
    from piceli.bundle.probe import (
        CHOICE_ANNOTATION,
        Names,
        first_claim,
        hook_objects,
    )

    manifests = [item.manifest for item in bundle.objects]
    claim = first_claim(manifests) or {}
    fallback = claim.get("storageClassName") or bundle.storage_class
    storage_class = "$.Values.storageClass | default " + templater.reference(
        "StorageClass", str(fallback or "")
    )
    timeout = (
        f"({_value('storageProbe.timeoutSeconds')} | default "
        f"{int(probe.timeout_seconds)} | int)"
    )
    name = f'{{{{ include "{bundle.name}.storageProbe" $ | toJson }}}}'
    names = Names(
        name=templater.scalar(name),
        cluster=templater.scalar(
            '{{ printf "%s:%s:storage-probe" $.Release.Namespace $.Release.Name | toJson }}'
        ),
        namespace=bundle.namespace,
        image=templater.scalar(templater.image(probe.pinned)),
        timeout=templater.scalar(f"{{{{ {timeout} | toString | toJson }}}}"),
        deadline=templater.scalar(
            f"{{{{ add (mul {timeout} {CANDIDATES}) 60 }}}}"
            if probe.choose
            else f"{{{{ add {timeout} 60 }}}}"
        ),
        storage_class=templater.scalar(
            f"{{{{ {storage_class} | toString | toJson }}}}"
        ),
        pull_secrets=templater.scalar(
            "{{ $probePull := list }}"
            f"{{{{ range ({_value('image.pullSecrets')} | default list) }}}}"
            '{{ $probePull = append $probePull (dict "name" .) }}{{ end }}'
            "{{ $probePull | toJson | toJson }}"
        ),
    )
    annotation = {
        bundle.naming.key(BUNDLE_ANNOTATION): f"{bundle.name}@{bundle.version}"
    }
    if probe.choose:
        skipped = "".join(
            f"{{{{ if not ({test}) }}}}{{{{ $skip = append $skip {_literal(name)} }}}}"
            "{{ end }}"
            for name, test in sorted(gates.items())
        )
        size = _value("storage.size")
        names = replace(
            names,
            size=templater.scalar(f'{{{{ {size} | default "" | toString | toJson }}}}'),
            skip=templater.scalar(
                "{{ $skip := list }}" + skipped + "{{ $skip | toJson | toJson }}"
            ),
            note=bundle.naming.key(CHOICE_ANNOTATION),
        )
    from piceli.bundle.probe import claim_sizes, placements

    # 0.116.0: one Job per distinct scheduling and user among the claim
    # workloads; after the first, its name numbered (within 63 characters).
    where = placements(manifests, templater.schedules)
    include = f'(include "{bundle.name}.storageProbe" $ | trunc 60 | trimSuffix "-")'
    names = replace(
        names,
        pods=tuple(
            templater.scalar(_probe_pod(bundle, annotation, placement.pod, index))
            if placement.placed
            else None
            for index, placement in enumerate(where)
        ),
        jobs=tuple(
            templater.scalar(f'{{{{ printf "%s-{n}" {include} | toJson }}}}')
            for n in range(2, len(where) + 1)
        ),
    )
    # 0.119.0: the claims' real sizes, and a deadline that covers each one.
    chosen_size = f'({_value("storage.size")} | default "")'
    declared_sizes = [
        [probe.size] if probe.size else claim_sizes(manifests, placement.workloads)
        for placement in where
    ]
    tries = CANDIDATES if probe.choose else 1
    names = replace(
        names,
        sizes=tuple(
            None
            if probe.size
            else templater.scalar(
                f"{{{{ if {chosen_size} }}}}{{{{ list {chosen_size} | toJson | toJson }}}}"
                f"{{{{ else }}}}{{{{ {_literal(json.dumps(sizes))} | toJson }}}}{{{{ end }}}}"
            )
            for sizes in declared_sizes
        ),
        deadlines=tuple(
            templater.scalar(f"{{{{ add (mul {timeout} {tries * len(sizes)}) 60 }}}}")
            for sizes in declared_sizes
        ),
        classes=templater.scalar(
            f"{{{{ {_value('storageProbe.classes')} | default list | toJson | toJson }}}}"
        )
        if probe.choose
        else "[]",
    )
    documents = []
    jobs = iter(where)
    try:
        for manifest in hook_objects(
            bundle.name, annotation, probe, manifests, names, where
        ):
            if manifest["kind"] == "Job":
                templater.place_probe = next(jobs).placed
            documents.append(
                "---\n"
                + templater.text(
                    templater.manifest(BundleObject("storage-probe.yaml", manifest))
                )
            )
    finally:
        templater.place_probe = False
    header = (
        f"# The storage probe of {bundle.name}: before install, a claim in "
        "storageClass must attach on these nodes "
        f"({bundle.naming.tool_name} {bundle.name} {bundle.version})\n"
    )
    flag = _flag("storageProbe.enabled", True, True)
    return header + f"{{{{- if {flag} }}}}\n" + "".join(documents) + "{{- end }}\n"


def _policy_template(bundle: Bundle, probe: PolicyProbe, templater: _Templater) -> str:
    """0.113.0: the policy probe's hook objects, rendered when
    ``policyProbe.enabled``."""
    from piceli.bundle.policy_probe import Names, hook_objects

    timeout = (
        f"({_value('policyProbe.timeoutSeconds')} | default "
        f"{int(probe.timeout_seconds)} | int)"
    )
    include = f'(include "{bundle.name}.policyProbe" $)'
    names = Names(
        name=templater.scalar(f"{{{{ {include} | toJson }}}}"),
        client=templater.scalar(f'{{{{ printf "%s-client" {include} | toJson }}}}'),
        namespace=bundle.namespace,
        image=templater.scalar(templater.image(probe.pinned)),
        timeout=templater.scalar(f"{{{{ {timeout} | toString | toJson }}}}"),
        deadline=templater.scalar(f"{{{{ add {timeout} 60 }}}}"),
        pull_secrets=templater.scalar(
            "{{ $policyPull := list }}"
            f"{{{{ range ({_value('image.pullSecrets')} | default list) }}}}"
            '{{ $policyPull = append $policyPull (dict "name" .) }}{{ end }}'
            "{{ $policyPull | toJson | toJson }}"
        ),
    )
    annotation = {
        bundle.naming.key(BUNDLE_ANNOTATION): f"{bundle.name}@{bundle.version}"
    }
    documents = [
        "---\n"
        + templater.text(
            templater.manifest(BundleObject("policy-probe.yaml", manifest))
        )
        for manifest in hook_objects(bundle.name, annotation, probe, names)
    ]
    header = (
        f"# The network-policy probe of {bundle.name}: after install and "
        "upgrade, whether NetworkPolicies are enforced, kept in the ConfigMap "
        "RELEASE-policy-probe; it never fails the install "
        f"({bundle.naming.tool_name} {bundle.name} {bundle.version})\n"
    )
    flag = _flag("policyProbe.enabled", True, True)
    return header + f"{{{{- if {flag} }}}}\n" + "".join(documents) + "{{- end }}\n"


def _helpers(name: str) -> str:
    # 0.99.2: no ``<name>.config`` (every value): a workload's
    # ``configmaps-digest`` reads only the values of its own ConfigMaps.
    return (
        f'{{{{- define "{name}.image" -}}}}\n'
        '{{- $registry := index . 2 | default "" -}}\n'
        "{{- if $registry -}}\n"
        '{{- printf "%s/%s" (trimSuffix "/" $registry) (index . 1) -}}\n'
        "{{- else -}}\n"
        "{{- index . 0 -}}\n"
        "{{- end -}}\n"
        "{{- end -}}\n"
        # 0.31.0: (list QUANTITY PERCENT) -> that share of the quantity, in bytes.
        f'{{{{- define "{name}.percentOf" -}}}}\n'
        "{{- $q := index . 0 | toString -}}\n"
        '{{- $n := regexFind "^[0-9]+" $q | atoi -}}\n'
        '{{- $u := regexFind "[A-Za-z]+$" $q -}}\n'
        '{{- $m := dict "" 1 "k" 1000 "M" 1000000 "G" 1000000000 "T" 1000000000000 '
        '"P" 1000000000000000 "Ki" 1024 "Mi" 1048576 "Gi" 1073741824 '
        '"Ti" 1099511627776 "Pi" 1125899906842624 -}}\n'
        "{{- div (mul $n (get $m $u) (index . 1)) 100 -}}\n"
        "{{- end -}}\n"
    )


def _shown(chart: HelmBundle) -> list[str]:
    """The cluster-scoped objects as the README names them."""
    result = []
    for key in chart.cluster_objects:
        kind, _sep, name = key.partition("/")
        if kind in _PER_RELEASE_KINDS:
            name = f"<namespace>-{name}"
        result.append(f"{kind}/{name}")
    return result


def _install_command(chart: HelmBundle, source: str = "<chart>") -> str:
    parts = [f"helm install {chart.name} {source} --version {chart.version}"]
    parts.append(f"-n {chart.name} --create-namespace")
    parts += [f"--set {name}=..." for name in chart.required]
    parts += [
        f"--set-file {name}=FILE"
        for name in sorted(chart.inputs.values())
        if name not in chart.optional_inputs
    ]
    return " ".join(parts)


def _retire(
    schema: dict[str, Any], retired: Mapping[str, str]
) -> tuple[tuple[str, str], ...]:
    """Add each retired value to ``schema`` (any type, ignored); a name the
    chart still uses is refused (0.65.0)."""
    result = []
    for name, hint in sorted(retired.items()):
        parts = _check_path(str(name), "retired value")
        here = schema
        for part in parts[:-1]:
            group = here.setdefault(
                part, {"type": "object", "additionalProperties": False,
                       "properties": {}},
            )  # fmt: skip
            if "properties" not in group:
                raise BundleError(
                    "bundle-invalid", f"retired value {name}: {part} is a value"
                )
            here = group["properties"]
        if parts[-1] in here:
            raise BundleError(
                "bundle-invalid", f"retired value {name} is still a value of the chart"
            )
        here[parts[-1]] = {"description": f"Retired, ignored: {hint}"}
        result.append((str(name), str(hint)))
    return tuple(result)


def _notes(chart: HelmBundle) -> str:
    lines = [
        f"{chart.name} {chart.version} is installed in namespace {{{{ .Release.Namespace }}}}.",
        "",
        "Status:   kubectl -n {{ .Release.Namespace }} get pods",
        "Remove:   helm uninstall {{ .Release.Name }} -n {{ .Release.Namespace }}",
    ]
    if chart.claims:
        lines += [
            "{{- if .Values.deleteDataOnUninstall }}",
            "Uninstall also deletes the data claims of the StatefulSets.",
            "{{- else }}",
            "The data claims of the StatefulSets stay after uninstall; delete the",
            "namespace to remove them: kubectl delete namespace {{ .Release.Namespace }}",
            "{{- end }}",
        ]
    for name, hint in chart.retired:
        lines += [
            f'{{{{- if not (kindIs "invalid" {_value(name)}) }}}}',
            f"WARNING: {name} is retired and ignored: {hint}",
            "{{- end }}",
        ]
    for test, line in chart.notes:  # 0.95.0: HelmOptional(note=...)
        lines += [f"{{{{- if {test} }}}}", line, "{{- end }}"]
    if chart.policy_probe is not None:
        # 0.113.0: the probe runs after these notes print; its result stays.
        lines += [
            f"{{{{- if {_flag('policyProbe.enabled', True, True)} }}}}",
            "NetworkPolicies: once the install finishes, see whether this "
            "cluster enforces them (enforced, not enforced or unknown):",
            "  kubectl -n {{ .Release.Namespace }} get configmap "
            f'{{{{ include "{chart.name}.policyProbe" . }}}} '
            '-o jsonpath=\'{.data.result}{": "}{.data.detail}{"\\n"}\'',
            "{{- end }}",
        ]
    return "\n".join(lines) + "\n"


def _one_of(chart: HelmBundle, name: str) -> str:
    """0.107.0: ``; one of `a`, `b```, or nothing when ``name`` takes any value."""
    items = dict(chart.allowed).get(name)
    if items is None:
        return ""
    return "; one of " + ", ".join(f"`{_text(item)}`" for item in items)


def _installs(chart: HelmBundle, name: str) -> str:
    """0.107.0: the README's note of the objects a set value renders."""
    keys = dict(chart.set_objects).get(name)
    return f"; set (not empty) installs {', '.join(keys)}" if keys else ""


def _declared_sizes(sizes: Mapping[str, str]) -> str:
    """`` (declared: 20Gi)`` when every claim declares one size, else each
    claim with its size; nothing without a claim (0.112.0)."""
    if not sizes:
        return ""
    if len(set(sizes.values())) == 1:
        return f" (declared: {next(iter(sizes.values()))})"
    listed = ", ".join(f"{name} {size}" for name, size in sorted(sizes.items()))
    return f" (declared: {listed})"


def _readme(
    chart: HelmBundle,
    descriptions: Mapping[str, str],
    toggles: Mapping[str, HelmToggle],
    optional: Mapping[str, HelmOptional] | None = None,
    placed: Mapping[str, HelmValue] | None = None,
    depends: Mapping[str, str] | None = None,
) -> str:
    depends = depends or {}
    lines = [
        f"# {chart.name}",
        "",
        f"Written by `{chart.naming.tool_with_helm}`. Install:",
        "",
        "```sh",
        _install_command(chart),
        "```",
        "",
        "Remove:",
        "",
        "```sh",
        f"helm uninstall {chart.name} -n {chart.name}",
        "```",
        "",
        "Uninstall removes every object of the chart, the cluster-scoped ones "
        "included"
        + (f" ({', '.join(_shown(chart))})" if chart.cluster_objects else "")
        + ", and the Secrets it generated.",
    ]
    if chart.claims:
        lines += [
            "",
            "The claims of StatefulSets (the data) stay after uninstall unless "
            "`deleteDataOnUninstall=true` (Kubernetes 1.27 or later); delete the "
            "namespace to remove them.",
        ]
    lines += ["", "## Values", ""]
    for name in sorted(chart.settings):
        config, key = chart.settings[name]
        text = descriptions.get(name) or f"ConfigMap {config}, key {key}"
        flag = " (required)" if name in chart.required else ""
        lines.append(
            f"- `{name}`{flag}: {text}{_one_of(chart, name)}{_installs(chart, name)}"
        )
    for name in sorted(chart.inputs.values()):
        text = descriptions.get(name) or "a secret input"
        if name in chart.optional_inputs:
            lines.append(
                f"- `{name}` (optional, `--set-file {name}=FILE`): {text}; left "
                "out, its Secret keys are omitted; once passed, kept across "
                "upgrades when not passed again"
            )
            continue
        lines.append(
            f"- `{name}` (required on the first install, `--set-file {name}=FILE`): "
            f"{text}; kept across upgrades when not passed again"
        )
    for name in sorted(toggles):
        text = descriptions.get(name) or toggles[name].description
        note = f"; {depends[name]}" if name in depends else ""
        lines.append(f"- `{name}` (true or false): {text}{note}")
    for name, item in sorted((optional or {}).items()):
        text = descriptions.get(name) or item.description
        objects = ", ".join(item.keys())
        effect = f"true installs {objects}" if objects else ""
        patches = ", ".join(item.resolved())
        if patches:
            effect += (" and patches " if effect else "true patches ") + patches
        note = f"; {depends[name]}" if name in depends else ""
        if item.note:  # 0.95.0
            note += f"; the install notes then say: `{item.install_note()}`"
        lines.append(f"- `{name}` (true or false): {text}; {effect}{note}")
    for name, value in sorted((placed or {}).items()):
        text = descriptions.get(name) or value.description
        live = LIVE_NOTE if value.live else ""  # 0.112.0
        lines.append(
            f"- `{name}`: {text}{live}{_one_of(chart, name)}{_installs(chart, name)}"
        )
    if chart.existing_secret_keys:
        keys = ", ".join(f"`{key}`" for key in chart.existing_secret_keys)
        lines.append(
            "- `existingSecret`: the name of a Secret you created in the release "
            f"namespace with the keys {keys}; the chart then makes no Secret and "
            "generates nothing"
        )
    for name, secrets, keys in chart.existing_secret_values:
        names = ", ".join(f"`{secret}`" for secret in secrets)
        held = ", ".join(f"`{key}`" for key in keys)
        text = descriptions.get(name) or (
            "the name of a Secret you created in the release namespace "
            f"with the keys {held}"
        )
        lines.append(
            f"- `{name}`: {text}; the chart then does not make {names}, and the "
            "generated values and inputs only it needs are skipped (an input is "
            "not required)"
            + (
                "; `existingSecret`, when also set, replaces every Secret and wins"
                if chart.existing_secret_keys
                else ""
            )
        )
    lines += [
        "- `storage.size`: the size of every claim; empty keeps each claim's "
        f"declared size{_declared_sizes(dict(chart.claim_sizes))}. Set it at "
        "install: Kubernetes does not resize a StatefulSet's claims on upgrade",
        "- `image.registry`: a mirror's host (and path) for every image; the digests stay",
        "- `image.pullSecrets`: names of existing image pull Secrets",
        "- `storageClass`: the storage class of every claim (empty: the cluster's default)",
    ]
    if chart.claims:
        lines.append(
            "- `deleteDataOnUninstall`: uninstall also deletes the data claims"
        )
    if chart.scheduling:
        pods = _pods_of(chart.scheduled or None)
        lines += [
            f"- `nodeSelector`: node labels {pods} need, merged with each "
            "workload's own (this value wins on a key), for example "
            "`--set nodeSelector.pool=data`",
            f"- `tolerations`: tolerations added to those of {pods}",
            f"- `affinity`: the affinity of {pods}, merged with their own"
            + (
                "; the storage probe takes only `nodeAffinity`"
                if chart.storage_probe is not None
                else ""
            ),
        ]
    if chart.priority:
        pods = _pods_of(chart.prioritized or None)
        lines.append(
            f"- `priorityClassName`: the name of an existing PriorityClass for {pods}, "
            "for example `--set priorityClassName=system-node-critical`; "
            "empty sets none"
            + (
                "; it wins over `priorityClass.create`"
                if chart.priority_created
                else ""
            )
        )
    probe = chart.storage_probe
    if probe is not None:
        lines += [
            "- `storageProbe.enabled` (true or false, default true): before "
            f"install, {probe.claim_text} in `storageClass` and a pod mounting "
            "it check that the class attaches on these nodes; both are deleted "
            "after",
            "- `storageProbe.timeoutSeconds` (default "
            f"{probe.timeout_seconds}): how long the probe waits for its pod; "
            "keep it under `helm install --timeout` (5 minutes by default)",
        ]
    if probe is not None and probe.choose:
        lines.append(
            "- With `storageClass` empty, the storage probe tries the cluster's "
            "classes and creates the data claims with the first that attaches. "
            "Each claim's annotation `storage-class-choice` says which and why "
            "the others failed"
        )
        lines.append(f"- `storageProbe.classes`: with `storageClass` empty, {_ORDER}")
    if probe is not None and chart.probe_waits:
        waits = chart.probe_waits
        jobs = "1 Job" if len(waits) == 1 else f"{len(waits)} Jobs, one after another"
        lines.append(
            f"- The storage probe is {jobs}. `helm install --timeout` counts for "
            f"each Job: set it above {max(waits) + 60}s to cover the slowest case. "
            f"The whole check then takes at most {sum(waits) + 60 * len(waits)}s; "
            "a class the cluster refuses for good is given up at once"
        )
    if chart.protected:
        lines.append(
            "- `protectFromEviction.enabled` (true or false, default true): the "
            "cluster autoscaler does not evict the pod of "
            f"{', '.join(chart.protected)}, so its node is not scaled away"
        )
    policy = chart.policy_probe
    if policy is not None:
        lines += [
            "- `policyProbe.enabled` (true or false, default true): after "
            "install and upgrade, check whether the cluster enforces "
            "NetworkPolicies; the result stays in the ConfigMap "
            "`RELEASE-policy-probe`",
            "- `policyProbe.timeoutSeconds` (default "
            f"{policy.timeout_seconds}): how long the probe waits for its test "
            "pod; keep it under `helm install --timeout` (5 minutes by default)",
        ]
    lines += [
        "",
        "Generated secrets are made once at install and kept across `helm upgrade` "
        "(read back with `lookup`); they are never printed.",
    ]
    if probe is not None:
        lines += [
            "",
            "Storage probe: when the class cannot attach, the install fails "
            'with one line such as `storage class "standard" cannot attach on '
            "these nodes (FailedAttachVolume: ...): set storageClass to one of: "
            "...`. Helm 4 prints it; Argo CD shows it as the hook's termination "
            "message; with Helm 3 read it with `kubectl -n NAMESPACE logs "
            "job/RELEASE-storage-probe`. Argo CD runs the probe before every "
            "sync; set `storageProbe.enabled=false` to skip it.",
        ]
    if policy is not None:
        lines += [
            "",
            "Policy probe: the chart's NetworkPolicies isolate the app only "
            "where the cluster's network plugin enforces them. After every "
            "install and upgrade a Job checks it (a test pod whose policy denies "
            "all egress tries to reach the API server) and writes `enforced`, "
            "`not enforced` or `unknown` (with the reason) to the ConfigMap "
            "`RELEASE-policy-probe`. It warns and never fails the install. "
            "Read it with `kubectl -n NAMESPACE get configmap "
            "RELEASE-policy-probe -o jsonpath='{.data.result}: {.data.detail}'`. "
            "`not enforced` means any pod can reach the app: use a network "
            "plugin that enforces NetworkPolicies, or isolate the namespace "
            "another way. The ConfigMap stays after `helm uninstall`; delete it "
            "with `kubectl`. Set `policyProbe.enabled=false` to skip the probe.",
        ]
    if chart.existing_secret_keys:
        lines += [
            "",
            "Argo CD and `helm template` render without a cluster, so `lookup` "
            "finds nothing and generated secrets would change on every render. "
            "There, create the Secret yourself (random values for the generated "
            "keys, for example `openssl rand -base64 32`) and set "
            "`existingSecret`: nothing is generated and every render is the same. "
            "The same Secret is the one to copy a key from when other namespaces "
            "need it.",
        ]
    lines.append("")
    return "\n".join(lines)


def write_helm(directory: Any, chart: HelmBundle) -> list[str]:
    """Write the chart into ``directory`` (absent or empty); the file list.

    :raises BundleError: ``bundle-out-refused``.
    """
    import shutil

    if directory.is_symlink() or (
        directory.exists() and (not directory.is_dir() or any(directory.iterdir()))
    ):
        raise BundleError(
            "bundle-out-refused", f"{directory} must be absent or an empty directory"
        )
    created = not directory.exists()
    try:
        for path, body in sorted(chart.files.items()):
            target = directory / path
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(body)
    except OSError as error:
        if created:
            shutil.rmtree(directory, ignore_errors=True)
        raise BundleError(
            "bundle-out-refused", f"cannot write the chart: {type(error).__name__}"
        ) from None
    return sorted(chart.files)
