"""Portable, bounded Kubernetes discovery contract.

The contract contains no Kubernetes client imports. Providers are injected by
callers; capture is bounded and produces a secret-safe, target-bound artifact.
"""

from __future__ import annotations

import json
import re
import time
from collections.abc import Mapping
from dataclasses import dataclass, field
from enum import StrEnum
from functools import partial
from typing import Any, Protocol

from piceli.k8s.ops.bounds import (
    bounded_call,
    object_keys,
    positive,
    seconds,
    strict_json,
    text,
    timestamp,
)

DISCOVERY_SCHEMA_VERSION = 2
RETAINED_KINDS = frozenset(
    {"Namespace", "PersistentVolume", "PersistentVolumeClaim", "Secret"}
)
#: On a cluster-scoped object, the namespace of the release that manages it.
#: A provider classifies a cluster-scoped object as managed only when this
#: annotation names its target namespace (besides the owner annotation), so
#: releases of one owner in two namespaces never adopt, change or prune each
#: other's cluster-scoped objects.
RELEASE_NAMESPACE_ANNOTATION = "piceli.io/namespace"
#: Cluster-scoped kinds a release may manage (see ``docs/typed_apps.md``).
RELEASE_CLUSTER_KINDS = frozenset(
    {
        ("rbac.authorization.k8s.io/v1", "ClusterRole"),
        ("rbac.authorization.k8s.io/v1", "ClusterRoleBinding"),
    }
)
#: Cluster-scoped kinds a release never manages, even when annotated with
#: :data:`RELEASE_NAMESPACE_ANNOTATION`: they belong to the cluster's
#: administration. Other annotated cluster-scoped kinds (custom resources
#: declared with ``App.resource(..., scope="cluster")``) are managed per
#: namespace like the RBAC kinds above.
RELEASE_REFUSED_CLUSTER_KINDS = frozenset(
    {"Namespace", "CustomResourceDefinition", "PersistentVolume"}
)

_SENSITIVE_KEY = re.compile(
    r"(^|_)(authorization|credential|password|private_key|secret|token)(_|$)", re.I
)


def _canonical_json(value: Any) -> str:
    return json.dumps(
        value, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False
    )


def _normalized_key(value: str) -> str:
    snake = re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", value)
    return re.sub(r"[^a-z0-9]+", "_", snake.lower()).strip("_")


def _reference_fields(path: tuple[str, ...]) -> frozenset[str]:
    # Only Kubernetes reference locations are public; arbitrary similarly named
    # application configuration still follows the sensitive-value rules.
    if not path:
        return frozenset()
    roots = {
        "Pod": ("spec",),
        "CronJob": ("spec", "jobTemplate", "spec", "template", "spec"),
        **dict.fromkeys(
            ("Deployment", "StatefulSet", "DaemonSet", "ReplicaSet", "Job"),
            ("spec", "template", "spec"),
        ),
    }
    root = roots.get(path[0])
    if root is None or path[1 : 1 + len(root)] != root:
        return frozenset()
    path = path[1 + len(root) :]
    if path == ("volumes", "*", "secret"):
        return frozenset({"secretName", "optional", "defaultMode", "items"})
    if path == ("volumes", "*", "projected", "sources", "*", "secret"):
        return frozenset({"name", "optional", "items"})
    if path == ("volumes", "*", "projected", "sources", "*", "serviceAccountToken"):
        # Token request settings; the token itself never appears in a manifest.
        return frozenset({"audience", "expirationSeconds", "path"})
    container = bool(path) and path[0] in {
        "containers",
        "initContainers",
        "ephemeralContainers",
    }
    if container and path[1:] == ("*", "env", "*", "valueFrom", "secretKeyRef"):
        return frozenset({"name", "key", "optional"})
    if container and path[1:] == ("*", "envFrom", "*", "secretRef"):
        return frozenset({"name", "optional"})
    if path == ("imagePullSecrets", "*"):
        return frozenset({"name"})
    return frozenset()


#: Annotation listing fields (dotted paths, ``*`` for list items) that the
#: object's author declares public although their names look sensitive, such
#: as ``spec.privateKey`` of a cert-manager Certificate (key *settings*, not
#: key material). ``App.resource(..., public=[...])`` renders it.
PUBLIC_FIELDS_ANNOTATION = "piceli.io/public-fields"
_SELECTOR_KEYS = frozenset({"name", "key", "optional"})
_TEMPLATE_KEYS = frozenset({"annotations", "labels"})


def _names_secret(normalized: str, child: Any) -> bool:
    """Whether a sensitive-looking field *points at* secret material.

    Kubernetes and operators reference Secrets by name: ``secretName``, a
    ``*File``/``*Path`` location, a ``{name, key}`` selector
    (``bearerTokenSecret``, ``passwordSecretRef``) or a metadata template
    (``secretTemplate``). None of them holds the material itself.
    """
    if isinstance(child, str):
        return normalized.endswith(("_name", "_file", "_path"))
    if isinstance(child, dict) and child:
        keys = set(child)
        if (
            keys <= _SELECTOR_KEYS
            and "name" in keys
            and all(isinstance(child[key], str) for key in keys - {"optional"})
            and isinstance(child.get("optional", False), bool)
        ):
            return True
        if keys <= _TEMPLATE_KEYS and normalized.endswith("_template"):
            return True
    return False


def _public_fields(manifest: Mapping[str, Any]) -> frozenset[str]:
    metadata = manifest.get("metadata")
    annotations = metadata.get("annotations") if isinstance(metadata, Mapping) else None
    value = (
        annotations.get(PUBLIC_FIELDS_ANNOTATION)
        if isinstance(annotations, Mapping)
        else None
    )
    if not isinstance(value, str) or manifest.get("kind") == "Secret":
        return frozenset()
    return frozenset(item.strip() for item in value.split(",") if item.strip())


_FILE_PATH = re.compile(r"/[A-Za-z0-9._@+-]+(?:/[A-Za-z0-9._@+-]+)*")


def _is_file_path(value: Any) -> bool:
    """An absolute file path (an app pointing at a mounted token file).

    A path names where a secret is mounted; it is not the secret, so a
    ``*TOKEN*`` variable holding one is a plain value and the apply goes on.
    """
    return isinstance(value, str) and _FILE_PATH.fullmatch(value) is not None


def _redact(
    value: Any, *, path: tuple[str, ...] = (), public: frozenset[str] = frozenset()
) -> tuple[Any, bool]:
    if isinstance(value, list):
        redacted_items = [
            _redact(item, path=path + ("*",), public=public) for item in value
        ]
        return [item for item, _ in redacted_items], any(
            changed for _, changed in redacted_items
        )
    if not isinstance(value, dict):
        return value, False
    result: dict[str, Any] = {}
    changed = False
    sensitive_env = _SENSITIVE_KEY.search(_normalized_key(str(value.get("name", ""))))
    for key, child in value.items():
        normalized = _normalized_key(str(key))
        child_path = path + (key,)
        reference = _reference_fields(child_path)
        sensitive = bool(
            _SENSITIVE_KEY.search(normalized)
        ) and key not in _reference_fields(path)
        if reference and isinstance(child, dict) and set(child) <= reference:
            sensitive = False
        if isinstance(child, bool):
            # A boolean switch such as ``automountServiceAccountToken`` carries
            # no secret material; string, number and object values still do.
            sensitive = False
        if sensitive and _names_secret(normalized, child):
            sensitive = False
        if key == "value" and sensitive_env and not _is_file_path(child):
            sensitive = True
        if sensitive and ".".join(child_path[1:]) in public:
            sensitive = False
        if sensitive:
            result[key] = (
                dict.fromkeys(child, "<redacted>")
                if isinstance(child, dict)
                else "<redacted>"
            )
            changed = True
        else:
            result[key], child_changed = _redact(child, path=child_path, public=public)
            changed = changed or child_changed
    return result, changed


def public_manifest(manifest: dict[str, Any]) -> tuple[dict[str, Any], bool]:
    """Shared redaction for public plans, discovery and executor validation."""
    public, changed = _redact(
        manifest, path=(manifest.get("kind", ""),), public=_public_fields(manifest)
    )
    if manifest.get("kind") == "Secret":
        for key in ("data", "stringData"):
            body = public.get(key)
            if isinstance(body, dict):
                public[key] = dict.fromkeys(body, "<redacted>")
                changed = True
    return public, changed


#: The annotation in which ``kubectl apply`` keeps a copy of the whole object,
#: Secret values included.
LAST_APPLIED_ANNOTATION = "kubectl.kubernetes.io/last-applied-configuration"
_PRIVATE_WORD = re.compile(
    r"(^|_)(pass|pwd|passphrase|secrets|tokens|credentials|dsn)(_|$)"
    r"|passw(or)?ds?(_|$)|(^|_)auth$"
    r"|(^|_)(api_?|access_?|account_|private|secret_?|encryption_|signing_|master_"
    r"|license_|shared_|ssh_|hmac_)keys?(_|$)"
)
_PRIVATE_URL = re.compile(r"://[^/\s:@]*:(?!\$[({])[^/\s@]+@")
_NOT_A_VALUE = ("_file", "_path", "_dir", "_name")
_MOUNTED = re.compile(
    r"/(app|config|data|etc|home|mnt|opt|root|run|secrets?|srv|tmp|usr|var|vault)/"
)


def _holds_private(name: Any, value: Any) -> bool:
    """Whether a variable or a ConfigMap entry holds a private value: by its
    name (``PGPASSWORD``, ``API_KEY``), or a URL with a password in it."""
    if not isinstance(value, str) or not value or value.startswith(("$(", "${")):
        return False
    word = _normalized_key(str(name))
    named = _SENSITIVE_KEY.search(word) or _PRIVATE_WORD.search(word)
    if named and not word.endswith(_NOT_A_VALUE):
        # A password may start with a slash: only a usual place is a path.
        return not (_is_file_path(value) and _MOUNTED.match(value))
    return "\n" not in value and _PRIVATE_URL.search(value) is not None


def shown_manifest(manifest: Mapping[str, Any]) -> dict[str, Any]:
    """``manifest`` as people may see it: :func:`public_manifest`, and more.

    That one decides which fields a composition must bind to a secret, so it
    has to stay as it is. This one only hides: it also covers variables and
    ConfigMap entries with other usual names for a private value, and drops
    kubectl's copy of the object.
    """
    shown = _hide(public_manifest(dict(manifest))[0])
    data = shown.get("data")
    if shown.get("kind") == "ConfigMap" and isinstance(data, dict):
        shown["data"] = {
            key: "<redacted>" if _holds_private(key, item) else item
            for key, item in data.items()
        }
    metadata = shown.get("metadata")
    annotations = metadata.get("annotations") if isinstance(metadata, dict) else None
    if isinstance(annotations, dict) and LAST_APPLIED_ANNOTATION in annotations:
        shown["metadata"] = {
            **metadata,
            "annotations": {
                key: item
                for key, item in annotations.items()
                if key != LAST_APPLIED_ANNOTATION
            },
        }
    return shown


def _hide(value: Any) -> Any:
    if isinstance(value, list):
        return [_hide(item) for item in value]
    if not isinstance(value, dict):
        return value
    result = {key: _hide(item) for key, item in value.items()}
    env = result.get("env")
    if isinstance(env, list):
        result["env"] = [
            {**item, "value": "<redacted>"}
            if isinstance(item, dict)
            and _holds_private(item.get("name"), item.get("value"))
            else item
            for item in env
        ]
    return result


class ResourceScope(StrEnum):
    NAMESPACED = "namespaced"
    CLUSTER = "cluster"


class Ownership(StrEnum):
    MANAGED = "managed"
    UNMANAGED = "unmanaged"


@dataclass(frozen=True)
class PlanTarget:
    cluster_id: str
    namespace: str

    def __post_init__(self) -> None:
        text(self.cluster_id, "cluster_id")
        text(self.namespace, "namespace")
        if not re.fullmatch(r"[a-z0-9](?:[-a-z0-9]{0,61}[a-z0-9])?", self.namespace):
            raise ValueError("invalid namespace")


@dataclass(frozen=True, order=True)
class ResourceType:
    api_version: str
    kind: str

    def __post_init__(self) -> None:
        text(self.api_version, "api_version")
        text(self.kind, "kind")
        if not re.fullmatch(
            r"(?:[a-z0-9.-]+/)?[a-z][a-z0-9]*", self.api_version
        ) or not re.fullmatch(r"[A-Za-z][A-Za-z0-9]*", self.kind):
            raise ValueError("invalid resource type")


_DNS_SUBDOMAIN = re.compile(r"[a-z0-9](?:[-a-z0-9.]{0,251}[a-z0-9])?")
# Kinds whose API server validation only requires a valid path segment
# (``path.IsValidPathSegmentName``), not a DNS subdomain.  Bootstrap RBAC
# objects such as ``system:controller:token-cleaner`` rely on this.
_PATH_SEGMENT_NAME_KINDS = frozenset(
    ("rbac.authorization.k8s.io", kind)
    for kind in ("ClusterRole", "ClusterRoleBinding", "Role", "RoleBinding")
)


def valid_resource_name(api_version: str, kind: str, name: str) -> bool:
    """Whether Kubernetes accepts ``name`` as ``metadata.name`` for this kind.

    Most kinds require an RFC 1123 DNS subdomain.  RBAC kinds accept any path
    segment: not ``.`` or ``..`` and without ``/`` or ``%``.  Control
    characters are always refused by the caller's ``text`` bound.
    """
    if (api_version.rpartition("/")[0], kind) in _PATH_SEGMENT_NAME_KINDS:
        return name not in {".", ".."} and not any(c in name for c in "/%")
    return _DNS_SUBDOMAIN.fullmatch(name) is not None


@dataclass(frozen=True, order=True)
class ResourceIdentity:
    api_version: str
    kind: str
    namespace: str
    name: str

    def __post_init__(self) -> None:
        ResourceType(self.api_version, self.kind)
        text(self.namespace, "namespace", empty=True)
        text(self.name, "name")
        if not valid_resource_name(self.api_version, self.kind, self.name):
            raise ValueError("invalid resource name")


@dataclass(frozen=True, order=True)
class ApiResource:
    resource_type: ResourceType
    scope: ResourceScope
    plural: str

    def __post_init__(self) -> None:
        if not isinstance(self.resource_type, ResourceType) or not isinstance(
            self.scope, ResourceScope
        ):
            raise ValueError("invalid API resource type or scope")
        if not isinstance(self.plural, str) or not re.fullmatch(
            r"[a-z][a-z0-9]*", self.plural
        ):
            raise ValueError("API resource plural name is required")


class DiscoveryFailureKind(StrEnum):
    RBAC_DENIED = "rbac-denied"
    API_UNAVAILABLE = "api-unavailable"
    LIMIT_EXCEEDED = "limit-exceeded"
    INVALID_PAGE = "invalid-page"
    PROVIDER_ERROR = "provider-error"
    DEADLINE_EXCEEDED = "deadline-exceeded"


@dataclass(frozen=True, order=True)
class DiscoveryFailure:
    resource_type: ResourceType
    kind: DiscoveryFailureKind

    def __post_init__(self) -> None:
        if not isinstance(self.resource_type, ResourceType) or not isinstance(
            self.kind, DiscoveryFailureKind
        ):
            raise ValueError("invalid discovery failure")


@dataclass(frozen=True)
class DiscoveryLimits:
    max_resource_types: int = 64
    page_size: int = 100
    max_pages: int = 256
    max_resources: int = 10_000
    max_artifact_bytes: int = 10_000_000
    max_seconds: float = 30.0
    call_seconds: float = 5.0

    def __post_init__(self) -> None:
        for name, maximum in (
            ("max_resource_types", 256),
            ("page_size", 1000),
            ("max_pages", 4096),
            ("max_resources", 100_000),
            ("max_artifact_bytes", 10_000_000),
        ):
            positive(getattr(self, name), name, maximum)
        seconds(self.max_seconds, "capture")
        seconds(self.call_seconds, "call", self.max_seconds)


@dataclass(frozen=True)
class DiscoveryRequest:
    target: PlanTarget
    resource_types: tuple[ResourceType, ...]
    limits: DiscoveryLimits = DiscoveryLimits()

    def __post_init__(self) -> None:
        if (
            not isinstance(self.target, PlanTarget)
            or not isinstance(self.limits, DiscoveryLimits)
            or not isinstance(self.resource_types, tuple)
            or any(not isinstance(item, ResourceType) for item in self.resource_types)
        ):
            raise ValueError("invalid discovery request")
        resource_types = tuple(sorted(set(self.resource_types)))
        if len(resource_types) != len(self.resource_types):
            raise ValueError("duplicate requested type")
        if not resource_types:
            raise ValueError("at least one resource type is required")
        if len(resource_types) > self.limits.max_resource_types:
            raise ValueError("requested resource types exceed discovery limit")
        object.__setattr__(self, "resource_types", resource_types)


@dataclass(frozen=True)
class ResourceListRequest:
    target: PlanTarget
    api_resource: ApiResource
    page_size: int
    continuation: str | None = None


@dataclass(frozen=True)
class DiscoveredResource:
    identity: ResourceIdentity
    _manifest_json: str = field(repr=False)
    ownership: Ownership = Ownership.UNMANAGED
    retained: bool | None = None
    content_complete: bool = True

    def __post_init__(self) -> None:
        if not isinstance(self.identity, ResourceIdentity) or not isinstance(
            self.ownership, Ownership
        ):
            raise ValueError("invalid discovered identity or ownership")
        if not isinstance(self.content_complete, bool) or (
            self.retained is not None and not isinstance(self.retained, bool)
        ):
            raise ValueError("invalid content or retention flag")
        manifest = strict_json(self._manifest_json)
        if not isinstance(manifest, dict):
            raise ValueError("manifest must be an object")
        metadata = manifest.get("metadata")
        if not isinstance(metadata, dict):
            raise ValueError("resource metadata is required")
        for key in ("uid", "resourceVersion", "name"):
            text(metadata.get(key), key)
        if not isinstance(metadata.get("annotations", {}), dict) or not isinstance(
            metadata.get("ownerReferences", []), list
        ):
            raise ValueError("invalid resource metadata")
        for owner in metadata.get("ownerReferences", []):
            if not isinstance(owner, dict):
                raise ValueError("invalid owner reference")
            text(owner.get("uid"), "owner UID")
        if (
            manifest.get("apiVersion"),
            manifest.get("kind"),
            metadata.get("namespace", ""),
            metadata.get("name"),
        ) != (
            self.identity.api_version,
            self.identity.kind,
            self.identity.namespace,
            self.identity.name,
        ):
            raise ValueError("discovered identity does not match manifest")
        retained = (
            self.identity.kind in RETAINED_KINDS
            or metadata.get("annotations", {}).get("piceli.io/retained") == "true"
        )
        if retained and self.retained is False:
            raise ValueError("retention protection cannot be disabled")
        object.__setattr__(self, "retained", bool(retained or self.retained))
        if "<redacted>" in self._manifest_json and self.content_complete:
            raise ValueError("redacted content cannot be complete")

    @classmethod
    def from_manifest(
        cls,
        manifest: Mapping[str, Any],
        *,
        scope: ResourceScope,
        ownership: Ownership = Ownership.UNMANAGED,
        retained: bool | None = None,
        content_complete: bool = True,
    ) -> DiscoveredResource:
        metadata = manifest.get("metadata")
        if not isinstance(metadata, Mapping) or not metadata.get("name"):
            raise ValueError("discovered resource metadata.name is required")
        api_version = manifest.get("apiVersion")
        kind = manifest.get("kind")
        if not isinstance(api_version, str) or not isinstance(kind, str):
            raise ValueError("discovered resource apiVersion and kind are required")
        if not isinstance(scope, ResourceScope):
            raise ValueError("invalid resource scope")
        namespace = metadata.get("namespace", "")
        if (scope is ResourceScope.NAMESPACED) != bool(namespace):
            raise ValueError("manifest namespace does not match scope")
        return cls(
            ResourceIdentity(api_version, kind, namespace, str(metadata["name"])),
            _canonical_json(manifest),
            ownership,
            retained,
            content_complete,
        )

    @property
    def manifest(self) -> dict[str, Any]:
        return json.loads(self._manifest_json)

    def public_dict(self) -> dict[str, Any]:
        manifest, redacted = public_manifest(self.manifest)
        return {
            "identity": {
                "api_version": self.identity.api_version,
                "kind": self.identity.kind,
                "namespace": self.identity.namespace,
                "name": self.identity.name,
            },
            "manifest": manifest,
            "ownership": self.ownership.value,
            "retained": self.retained,
            "content_complete": self.content_complete and not redacted,
        }

    @classmethod
    def from_public_dict(cls, value: Mapping[str, Any]) -> DiscoveredResource:
        object_keys(
            value, {"identity", "manifest", "ownership", "retained", "content_complete"}
        )
        if not isinstance(value["retained"], bool):
            raise ValueError("wire retention must be explicit")
        identity = value["identity"]
        if not isinstance(identity, Mapping):
            raise ValueError("resource identity must be an object")
        manifest = value["manifest"]
        if not isinstance(manifest, Mapping):
            raise ValueError("resource manifest must be an object")
        object_keys(identity, {"api_version", "kind", "namespace", "name"})
        return cls(
            ResourceIdentity(**identity),
            _canonical_json(manifest),
            Ownership(str(value["ownership"])),
            value["retained"],
            value["content_complete"],
        )


@dataclass(frozen=True, order=True)
class ApiDefaultedField:
    resource: ResourceIdentity
    json_pointer: str

    def __post_init__(self) -> None:
        if (
            not isinstance(self.resource, ResourceIdentity)
            or not isinstance(self.json_pointer, str)
            or not self.json_pointer.startswith("/")
            or re.search(r"~(?![01])", self.json_pointer)
        ):
            raise ValueError("defaulted field must be a JSON pointer")
        if self.json_pointer.split("/")[1] in {
            "apiVersion",
            "kind",
            "metadata",
            "data",
            "stringData",
            "status",
        }:
            raise ValueError(
                "default pointer cannot mask identity, secrets or runtime state"
            )


@dataclass(frozen=True, order=True)
class ServerDryRun:
    """What the API server would store for one desired write (private evidence).

    ``manifest_json`` is the object the server returned for a ``dryRun=All``
    request of exactly the write the executor sends for the desired manifest
    whose digest is ``desired_digest``, against the observed
    ``resource_version``. Server defaults, quantity canonicalization and
    allocated values (a Service's ``clusterIP``) are therefore included, so the
    planner can compare it with the live object faithfully.

    It can hold the same content as the live object, so it only appears in
    the private artifact (:meth:`DiscoveryArtifact.to_private_json`), never in
    the public one.
    """

    resource: ResourceIdentity
    desired_digest: str
    resource_version: str
    manifest_json: str = field(repr=False)

    def __post_init__(self) -> None:
        if not isinstance(self.resource, ResourceIdentity):
            raise ValueError("dry-run resource must be an identity")
        if not isinstance(self.desired_digest, str) or not re.fullmatch(
            r"[0-9a-f]{64}", self.desired_digest
        ):
            raise ValueError("dry-run desired digest must be a SHA-256 hex digest")
        text(self.resource_version, "dry-run resource version")
        manifest = strict_json(self.manifest_json)
        metadata = manifest.get("metadata") if isinstance(manifest, dict) else None
        if not isinstance(metadata, dict) or (
            manifest.get("apiVersion"),
            manifest.get("kind"),
            metadata.get("namespace", ""),
            metadata.get("name"),
        ) != (
            self.resource.api_version,
            self.resource.kind,
            self.resource.namespace,
            self.resource.name,
        ):
            raise ValueError("dry-run manifest does not match its resource")
        object.__setattr__(self, "manifest_json", _canonical_json(manifest))

    @property
    def manifest(self) -> dict[str, Any]:
        return json.loads(self.manifest_json)

    def to_dict(self) -> dict[str, Any]:
        return {
            "resource": self.resource.__dict__,
            "desired_digest": self.desired_digest,
            "resource_version": self.resource_version,
            "manifest": self.manifest,
        }

    @classmethod
    def from_dict(cls, value: Mapping[str, Any]) -> ServerDryRun:
        object_keys(
            value, {"resource", "desired_digest", "resource_version", "manifest"}
        )
        resource = value["resource"]
        object_keys(resource, {"api_version", "kind", "namespace", "name"})
        if not isinstance(value["manifest"], Mapping):
            raise ValueError("dry-run manifest must be an object")
        return cls(
            ResourceIdentity(**resource),
            value["desired_digest"],
            value["resource_version"],
            _canonical_json(value["manifest"]),
        )


@dataclass(frozen=True)
class DiscoveryPage:
    target: PlanTarget
    api_resource: ApiResource
    resources: tuple[DiscoveredResource, ...] = ()
    defaulted_fields: tuple[ApiDefaultedField, ...] = ()
    continuation: str | None = None
    failure: DiscoveryFailureKind | None = None
    list_resource_version: str | None = None


class ApplyProbeStatus(StrEnum):
    ACCEPTED = "accepted"
    CONFLICT = "conflict"
    DENIED = "denied"
    UNSUPPORTED = "unsupported"


@dataclass(frozen=True)
class ApplyProbeResult:
    resource: ResourceIdentity
    status: ApplyProbeStatus
    conflicting_fields: tuple[str, ...] = ()


class ReadinessStatus(StrEnum):
    READY = "ready"
    NOT_READY = "not-ready"
    DENIED = "denied"
    UNSUPPORTED = "unsupported"


@dataclass(frozen=True)
class ReadinessProbeResult:
    resource: ResourceIdentity
    status: ReadinessStatus
    observed_generation: int | None = None


class DiscoveryProvider(Protocol):
    """Pure interface boundary implemented by a caller-owned provider adapter."""

    @property
    def provider_id(self) -> str: ...

    def discover_api_resource(
        self, target: PlanTarget, resource_type: ResourceType
    ) -> ApiResource | DiscoveryFailureKind: ...

    def list_resources(self, request: ResourceListRequest) -> DiscoveryPage: ...

    def probe_server_side_apply(
        self, target: PlanTarget, resource: DiscoveredResource
    ) -> ApplyProbeResult: ...

    def probe_readiness(
        self, target: PlanTarget, resource: ResourceIdentity
    ) -> ReadinessProbeResult: ...


@dataclass(frozen=True)
class DiscoveryCoverage:
    provider_id: str
    capture_id: str
    policy_revision: str
    requested: tuple[ResourceType, ...]
    completed: tuple[ResourceType, ...]
    api_resources: tuple[ApiResource, ...]
    failures: tuple[DiscoveryFailure, ...] = ()

    def __post_init__(self) -> None:
        for value in (self.provider_id, self.capture_id, self.policy_revision):
            text(value, "provenance identity")
        requested = tuple(sorted(set(self.requested)))
        completed = tuple(sorted(set(self.completed)))
        failures = tuple(sorted(set(self.failures)))
        for items in (
            self.requested,
            self.completed,
            self.api_resources,
            self.failures,
        ):
            if len(set(items)) != len(items):
                raise ValueError("duplicate coverage entry")
        api_types = [item.resource_type for item in self.api_resources]
        if len(set(api_types)) != len(api_types) or not set(api_types) <= set(
            requested
        ):
            raise ValueError("API metadata must uniquely describe requested types")
        if not set(completed) <= set(api_types):
            raise ValueError("completed coverage requires API metadata")
        if not {item.resource_type for item in failures} <= set(requested):
            raise ValueError("failure was not requested")
        if not set(completed).issubset(requested):
            raise ValueError("completed resource types must have been requested")
        if set(completed) & {failure.resource_type for failure in failures}:
            raise ValueError("resource types cannot be both complete and failed")
        object.__setattr__(self, "requested", requested)
        object.__setattr__(self, "completed", completed)
        object.__setattr__(
            self, "api_resources", tuple(sorted(set(self.api_resources)))
        )
        object.__setattr__(self, "failures", failures)

    @property
    def complete(self) -> bool:
        return (
            bool(self.requested)
            and set(self.completed) == set(self.requested)
            and not self.failures
        )

    def is_complete_for(self, api_version: str, kind: str) -> bool:
        return ResourceType(api_version, kind) in self.completed

    def identity_dict(self) -> dict[str, Any]:
        return {
            "provider_id": self.provider_id,
            "capture_id": self.capture_id,
            "policy_revision": self.policy_revision,
            "requested": [item.__dict__ for item in self.requested],
            "completed": [item.__dict__ for item in self.completed],
            "api_resources": [
                {
                    "resource_type": item.resource_type.__dict__,
                    "scope": item.scope.value,
                    "plural": item.plural,
                }
                for item in self.api_resources
            ],
            "failures": [
                {
                    "resource_type": item.resource_type.__dict__,
                    "kind": item.kind.value,
                }
                for item in self.failures
            ],
        }

    @classmethod
    def from_dict(cls, value: Mapping[str, Any]) -> DiscoveryCoverage:
        object_keys(
            value,
            {
                "provider_id",
                "capture_id",
                "policy_revision",
                "requested",
                "completed",
                "api_resources",
                "failures",
            },
        )
        for key in ("requested", "completed", "api_resources", "failures"):
            if not isinstance(value[key], list):
                raise ValueError("coverage entries must be arrays")

        def resource_type(item: Mapping[str, Any]) -> ResourceType:
            object_keys(item, {"api_version", "kind"})
            return ResourceType(**item)

        for item in value["api_resources"]:
            object_keys(item, {"resource_type", "scope", "plural"})
        for item in value["failures"]:
            object_keys(item, {"resource_type", "kind"})

        requested = tuple(resource_type(item) for item in value["requested"])
        completed = tuple(resource_type(item) for item in value["completed"])
        api_resources = tuple(
            ApiResource(
                resource_type(item["resource_type"]),
                ResourceScope(str(item["scope"])),
                item["plural"],
            )
            for item in value["api_resources"]
        )
        failures = tuple(
            DiscoveryFailure(
                resource_type(item["resource_type"]),
                DiscoveryFailureKind(str(item["kind"])),
            )
            for item in value["failures"]
        )
        return cls(
            value["provider_id"],
            value["capture_id"],
            value["policy_revision"],
            requested,
            completed,
            api_resources,
            failures,
        )


class EvidenceSource(StrEnum):
    SYNTHETIC = "synthetic"
    LOOPBACK = "loopback"
    LIVE = "live"


@dataclass(frozen=True)
class DiscoveryProvenance:
    """Source classification is an assertion, never a portable execution grant."""

    source: EvidenceSource = EvidenceSource.SYNTHETIC
    endpoint_id: str = "fixture"
    cluster_uid: str = ""
    namespace_uid: str = ""

    def __post_init__(self) -> None:
        if not isinstance(self.source, EvidenceSource):
            raise ValueError("invalid evidence source")
        text(self.endpoint_id, "endpoint identity")
        for value in (self.cluster_uid, self.namespace_uid):
            text(
                value,
                "server target UID",
                empty=self.source is EvidenceSource.SYNTHETIC,
            )


@dataclass(frozen=True)
class DiscoveryArtifact:
    target: PlanTarget
    captured_at: str
    limits: DiscoveryLimits
    coverage: DiscoveryCoverage
    resources: tuple[DiscoveredResource, ...]
    defaulted_fields: tuple[ApiDefaultedField, ...] = ()
    schema_version: int = DISCOVERY_SCHEMA_VERSION
    provenance: DiscoveryProvenance = DiscoveryProvenance()
    # Private plan evidence (see ServerDryRun); absent from the public form.
    server_dry_runs: tuple[ServerDryRun, ...] = ()

    def __post_init__(self) -> None:
        if (
            not isinstance(self.schema_version, int)
            or isinstance(self.schema_version, bool)
            or self.schema_version != DISCOVERY_SCHEMA_VERSION
        ):
            raise ValueError("unsupported discovery schema version")
        timestamp(self.captured_at)
        if (
            not isinstance(self.target, PlanTarget)
            or not isinstance(self.coverage, DiscoveryCoverage)
            or not isinstance(self.limits, DiscoveryLimits)
            or not isinstance(self.provenance, DiscoveryProvenance)
        ):
            raise ValueError("invalid artifact types")
        if len(self.coverage.requested) > self.limits.max_resource_types:
            raise ValueError("artifact exceeds resource type limit")
        resources = tuple(sorted(self.resources, key=lambda item: item.identity))
        if len({resource.identity for resource in resources}) != len(resources):
            raise ValueError("discovered resource identities must be unique")
        if len(resources) > self.limits.max_resources:
            raise ValueError("artifact exceeds resource limit")
        apis = {api.resource_type: api for api in self.coverage.api_resources}
        for resource in resources:
            api = apis.get(
                ResourceType(resource.identity.api_version, resource.identity.kind)
            )
            if api is None or resource.identity.namespace != (
                self.target.namespace if api.scope is ResourceScope.NAMESPACED else ""
            ):
                raise ValueError(
                    "resource type or namespace is outside discovered scope"
                )
        identities = {resource.identity for resource in resources}
        if len({resource.manifest["metadata"]["uid"] for resource in resources}) != len(
            resources
        ):
            raise ValueError("duplicate resource UID")
        if any(item.resource not in identities for item in self.defaulted_fields):
            raise ValueError("default pointer references absent resource")
        by_identity = {resource.identity: resource.manifest for resource in resources}
        for item in self.defaulted_fields:
            current: Any = by_identity[item.resource]
            try:
                for part in item.json_pointer[1:].split("/"):
                    part = part.replace("~1", "/").replace("~0", "~")
                    current = (
                        current[int(part)]
                        if isinstance(current, list) and part.isdigit()
                        else current[part]
                    )
            except (KeyError, IndexError, TypeError):
                raise ValueError("default pointer references absent value") from None
        if len(set(self.defaulted_fields)) != len(self.defaulted_fields):
            raise ValueError("duplicate default pointer")
        object.__setattr__(self, "resources", resources)
        object.__setattr__(
            self, "defaulted_fields", tuple(sorted(set(self.defaulted_fields)))
        )
        dry_runs = tuple(sorted(self.server_dry_runs))
        versions = {
            resource.identity: resource.manifest["metadata"]["resourceVersion"]
            for resource in resources
        }
        if any(not isinstance(item, ServerDryRun) for item in dry_runs):
            raise ValueError("invalid server dry-run evidence")
        if len({item.resource for item in dry_runs}) != len(dry_runs):
            raise ValueError("duplicate server dry-run evidence")
        if any(
            versions.get(item.resource) != item.resource_version for item in dry_runs
        ):
            raise ValueError("server dry-run evidence does not match discovery")
        object.__setattr__(self, "server_dry_runs", dry_runs)
        # Count private input as well as the public redacted encoding.
        private = self.to_dict()
        for item, resource in zip(private["resources"], resources, strict=True):
            item["manifest"] = resource.manifest
        if dry_runs:
            private["server_dry_runs"] = [item.to_dict() for item in dry_runs]
        if len(_canonical_json(private).encode()) > self.limits.max_artifact_bytes:
            raise ValueError("discovery artifact exceeds byte limit")

    @property
    def execution_authoritative(self) -> bool:
        return (
            self.provenance.source is not EvidenceSource.SYNTHETIC
            and self.coverage.complete
            and all(resource.content_complete for resource in self.resources)
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "provenance": self.provenance.__dict__,
            "target": self.target.__dict__,
            "captured_at": self.captured_at,
            "limits": self.limits.__dict__,
            "coverage": self.coverage.identity_dict(),
            "resources": [resource.public_dict() for resource in self.resources],
            "defaulted_fields": [
                {
                    "resource": item.resource.__dict__,
                    "json_pointer": item.json_pointer,
                }
                for item in self.defaulted_fields
            ],
        }

    def to_json(self) -> str:
        encoded = _canonical_json(self.to_dict())
        if len(encoded.encode()) > self.limits.max_artifact_bytes:
            raise ValueError("discovery artifact exceeds byte limit")
        return encoded

    def to_private_json(self) -> str:
        """Serialize exact discovery for owner-only execution recovery.

        Unlike :meth:`to_json`, this representation retains resource bodies,
        including Secret data, so that a durable deployment can reconstruct
        the identical snapshot hash. Callers must keep it in private storage;
        it is never suitable for reports, logs, receipts, or interchange.
        """
        value = self.to_dict()
        for encoded, resource in zip(value["resources"], self.resources, strict=True):
            encoded["manifest"] = resource.manifest
            encoded["content_complete"] = resource.content_complete
        if self.server_dry_runs:
            value["server_dry_runs"] = [item.to_dict() for item in self.server_dry_runs]
        result = _canonical_json(value)
        if len(result.encode()) > self.limits.max_artifact_bytes:
            raise ValueError("private discovery artifact exceeds byte limit")
        return result

    @classmethod
    def from_private_json(cls, encoded: str) -> DiscoveryArtifact:
        """Restore an exact owner-only discovery artifact without redaction."""
        value = strict_json(encoded)
        if not isinstance(value, Mapping):
            raise ValueError("private discovery artifact must be an object")
        result = cls.from_dict(value)
        if result.to_private_json() != encoded:
            raise ValueError("private discovery artifact must use canonical JSON")
        if not result.execution_authoritative:
            raise ValueError("private discovery artifact is not authoritative")
        return result

    @classmethod
    def from_dict(cls, value: Mapping[str, Any]) -> DiscoveryArtifact:
        object_keys(
            value,
            {
                "schema_version",
                "target",
                "captured_at",
                "limits",
                "coverage",
                "resources",
                "defaulted_fields",
                "provenance",
            },
            frozenset({"server_dry_runs"}),
        )
        if (
            not isinstance(value["schema_version"], int)
            or isinstance(value["schema_version"], bool)
            or value["schema_version"] != DISCOVERY_SCHEMA_VERSION
        ):
            raise ValueError("unsupported discovery schema version")
        target_value = value["target"]
        limits_value = value["limits"]
        if not isinstance(target_value, Mapping) or not isinstance(
            limits_value, Mapping
        ):
            raise ValueError("target and limits must be objects")
        object_keys(target_value, {"cluster_id", "namespace"})
        object_keys(limits_value, set(DiscoveryLimits.__dataclass_fields__))
        target = PlanTarget(**target_value)
        limits = DiscoveryLimits(**limits_value)
        coverage_value = value["coverage"]
        if not isinstance(coverage_value, Mapping):
            raise ValueError("coverage must be an object")
        for key in ("resources", "defaulted_fields"):
            if not isinstance(value[key], list):
                raise ValueError("artifact entries must be arrays")
        for item in value["defaulted_fields"]:
            object_keys(item, {"resource", "json_pointer"})
            object_keys(item["resource"], {"api_version", "kind", "namespace", "name"})
        object_keys(
            value["provenance"],
            {"source", "endpoint_id", "cluster_uid", "namespace_uid"},
        )
        resources = tuple(
            DiscoveredResource.from_public_dict(item) for item in value["resources"]
        )
        defaulted_fields = tuple(
            ApiDefaultedField(
                ResourceIdentity(**item["resource"]), item["json_pointer"]
            )
            for item in value.get("defaulted_fields", ())
        )
        dry_runs = value.get("server_dry_runs", [])
        if not isinstance(dry_runs, list) or (
            not dry_runs and "server_dry_runs" in value
        ):
            raise ValueError("server dry-run evidence must be a non-empty array")
        artifact = cls(
            target,
            value["captured_at"],
            limits,
            DiscoveryCoverage.from_dict(coverage_value),
            resources,
            defaulted_fields,
            provenance=DiscoveryProvenance(
                **(
                    value["provenance"]
                    | {"source": EvidenceSource(value["provenance"]["source"])}
                )
            ),
            server_dry_runs=tuple(ServerDryRun.from_dict(item) for item in dry_runs),
        )
        artifact.to_json()
        return artifact

    @classmethod
    def from_json(cls, value: str, *, max_bytes: int = 10_000_000) -> DiscoveryArtifact:
        decoded = strict_json(value, max_bytes)
        if not isinstance(decoded, Mapping):
            raise ValueError("discovery artifact must be an object")
        artifact = cls.from_dict(decoded)
        if len(value.encode()) > artifact.limits.max_artifact_bytes:
            raise ValueError("discovery input exceeds byte limit")
        return artifact


def capture_discovery(
    provider: DiscoveryProvider,
    request: DiscoveryRequest,
    *,
    capture_id: str,
    captured_at: str,
    policy_revision: str,
    deadline: float | None = None,
) -> DiscoveryArtifact:
    """Capture bounded pages without constructing or owning a provider client."""
    timestamp(captured_at)
    for value in (capture_id, policy_revision, provider.provider_id):
        text(value, "capture provenance")
    deadline = min(
        deadline if deadline is not None else float("inf"),
        time.monotonic() + request.limits.max_seconds,
    )
    provenance = getattr(provider, "provenance", DiscoveryProvenance())
    if provenance.source is not EvidenceSource.SYNTHETIC:
        verifier = getattr(provider, "verify_target", None)
        if verifier is None:
            raise ValueError(
                "non-synthetic capture requires observed target verification"
            )
        bounded_call(
            lambda: verifier(deadline=deadline),
            min(deadline, time.monotonic() + request.limits.call_seconds),
        )
    api_resources: list[ApiResource] = []
    failures: list[DiscoveryFailure] = []
    completed: list[ResourceType] = []
    resources: list[DiscoveredResource] = []
    defaulted_fields: list[ApiDefaultedField] = []
    total_pages = 0

    def artifact() -> DiscoveryArtifact:
        return DiscoveryArtifact(
            request.target,
            captured_at,
            request.limits,
            DiscoveryCoverage(
                provider.provider_id,
                capture_id,
                policy_revision,
                request.resource_types,
                tuple(completed),
                tuple(api_resources),
                tuple(failures),
            ),
            tuple(resources),
            tuple(defaulted_fields),
            provenance=provenance,
        )

    # Reserve enough space for terminal coverage and bounded failure accounting.
    if (
        len(_canonical_json(artifact().to_dict()).encode())
        + 512 * len(request.resource_types)
        > request.limits.max_artifact_bytes
    ):
        raise ValueError("discovery byte budget cannot hold coverage")

    for resource_type in request.resource_types:
        try:
            api_result = bounded_call(
                partial(provider.discover_api_resource, request.target, resource_type),
                min(deadline, time.monotonic() + request.limits.call_seconds),
            )
        except TimeoutError:
            api_result = DiscoveryFailureKind.DEADLINE_EXCEEDED
        except PermissionError:
            api_result = DiscoveryFailureKind.RBAC_DENIED
        except Exception:
            api_result = DiscoveryFailureKind.PROVIDER_ERROR
        if isinstance(api_result, DiscoveryFailureKind):
            failures.append(DiscoveryFailure(resource_type, api_result))
            continue
        if (
            not isinstance(api_result, ApiResource)
            or api_result.resource_type != resource_type
        ):
            failures.append(
                DiscoveryFailure(resource_type, DiscoveryFailureKind.INVALID_PAGE)
            )
            continue
        api_resources.append(api_result)
        continuation: str | None = None
        seen_continuations: set[str | None] = set()
        list_version: str | None = None
        type_failed = False
        while True:
            if total_pages >= request.limits.max_pages:
                failures.append(
                    DiscoveryFailure(resource_type, DiscoveryFailureKind.LIMIT_EXCEEDED)
                )
                type_failed = True
                break
            if continuation in seen_continuations:
                failures.append(
                    DiscoveryFailure(resource_type, DiscoveryFailureKind.INVALID_PAGE)
                )
                type_failed = True
                break
            seen_continuations.add(continuation)
            page_request = ResourceListRequest(
                request.target,
                api_result,
                request.limits.page_size,
                continuation,
            )
            try:
                page = bounded_call(
                    partial(provider.list_resources, page_request),
                    min(deadline, time.monotonic() + request.limits.call_seconds),
                )
            except TimeoutError:
                failures.append(
                    DiscoveryFailure(
                        resource_type, DiscoveryFailureKind.DEADLINE_EXCEEDED
                    )
                )
                type_failed = True
                break
            except PermissionError:
                failures.append(
                    DiscoveryFailure(resource_type, DiscoveryFailureKind.RBAC_DENIED)
                )
                type_failed = True
                break
            except Exception:
                failures.append(
                    DiscoveryFailure(resource_type, DiscoveryFailureKind.PROVIDER_ERROR)
                )
                type_failed = True
                break
            total_pages += 1
            if (
                not isinstance(page, DiscoveryPage)
                or page.target != request.target
                or page.api_resource != api_result
                or len(page.resources) > request.limits.page_size
                or (
                    page.continuation is not None
                    and (
                        not isinstance(page.continuation, str)
                        or not page.continuation
                        or len(page.continuation) > 4096
                    )
                )
                or (
                    list_version is not None
                    and page.list_resource_version != list_version
                )
                or (
                    page.failure is None
                    and provenance.source is not EvidenceSource.SYNTHETIC
                    and not page.list_resource_version
                )
            ):
                failures.append(
                    DiscoveryFailure(resource_type, DiscoveryFailureKind.INVALID_PAGE)
                )
                type_failed = True
                break
            list_version = page.list_resource_version
            if page.failure is not None:
                failures.append(DiscoveryFailure(resource_type, page.failure))
                type_failed = True
                break
            if len(resources) + len(page.resources) > request.limits.max_resources:
                failures.append(
                    DiscoveryFailure(resource_type, DiscoveryFailureKind.LIMIT_EXCEEDED)
                )
                type_failed = True
                break
            previous_resources = len(resources)
            previous_defaults = len(defaulted_fields)
            resources.extend(page.resources)
            defaulted_fields.extend(page.defaulted_fields)
            try:
                candidate = artifact()
                private_bytes = sum(
                    len(item._manifest_json.encode()) for item in resources
                )
                if (
                    private_bytes
                    + len(candidate.to_json().encode())
                    + 512 * len(request.resource_types)
                    > request.limits.max_artifact_bytes
                ):
                    raise OverflowError
            except (ValueError, TypeError, AttributeError, OverflowError) as error:
                del resources[previous_resources:]
                del defaulted_fields[previous_defaults:]
                kind = (
                    DiscoveryFailureKind.LIMIT_EXCEEDED
                    if isinstance(error, OverflowError) or "byte limit" in str(error)
                    else DiscoveryFailureKind.INVALID_PAGE
                )
                failures.append(DiscoveryFailure(resource_type, kind))
                type_failed = True
                break
            continuation = page.continuation
            if continuation is None:
                break
        if not type_failed:
            completed.append(resource_type)

    # A namespace or cluster can be replaced while a paginated capture is running.
    if provenance.source is not EvidenceSource.SYNTHETIC:
        assert verifier is not None
        bounded_call(
            lambda: verifier(deadline=deadline),
            min(deadline, time.monotonic() + request.limits.call_seconds),
        )
    return artifact()
