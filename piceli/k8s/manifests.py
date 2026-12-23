"""Read plain Kubernetes manifests for ``piceli apply``.

The input is a file, a folder or standard input: whatever ``helm template``,
``kustomize build`` or a person wrote. :func:`read_manifests` returns the
objects ready to plan, or refuses with every problem of one kind named at once.

Private values (every value of a Secret, and any field whose name says it holds
one, such as an environment variable called ``DB_PASSWORD``) are taken out of
the objects here and travel beside them, so no plan, record or message can
print them.

Importing this module is side-effect free.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import json
import re
import sys
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

from piceli.k8s.ops.discovery import (
    RELEASE_CLUSTER_KINDS,
    RELEASE_NAMESPACE_ANNOTATION,
    RELEASE_REFUSED_CLUSTER_KINDS,
    public_manifest,
)
from piceli.k8s.ops.secret_versions import PRIVATE_VALUE, replace_pointer

#: ``-`` reads standard input.
STDIN = "-"
MAX_INPUT_BYTES = 32_000_000
_SUFFIXES = frozenset({".yaml", ".yml", ".json"})
_HOOK = "helm.sh/hook"
#: Helm runs these while it installs or upgrades: the app may need them.
_DEPLOY_HOOKS = frozenset(
    {"pre-install", "post-install", "pre-upgrade", "post-upgrade", "crd-install"}
)
#: Helm runs these at other moments, so a deployment never needs them.
_OTHER_HOOKS = frozenset(
    {
        "pre-delete",
        "post-delete",
        "pre-rollback",
        "post-rollback",
        "test",
        "test-success",
        "test-failure",
    }
)
#: Built-in cluster-scoped kinds, plus the custom ones charts use most. Any
#: other cluster-scoped kind is told apart by the API server when planning.
_CLUSTER_SCOPED = frozenset(
    {
        "APIService",
        "CSIDriver",
        "ClusterIssuer",
        "ClusterRole",
        "ClusterRoleBinding",
        "ClusterSecretStore",
        "CustomResourceDefinition",
        "FlowSchema",
        "GatewayClass",
        "IngressClass",
        "MutatingAdmissionPolicy",
        "MutatingAdmissionPolicyBinding",
        "MutatingWebhookConfiguration",
        "Namespace",
        "PersistentVolume",
        "PriorityClass",
        "PriorityLevelConfiguration",
        "RuntimeClass",
        "StorageClass",
        "ValidatingAdmissionPolicy",
        "ValidatingAdmissionPolicyBinding",
        "ValidatingWebhookConfiguration",
        "VolumeAttributesClass",
    }
)


class ManifestError(ValueError):
    """The input cannot be planned. ``code`` is a registered error code."""

    def __init__(
        self, code: str, message: str, *, details: Mapping[str, Any] | None = None
    ) -> None:
        super().__init__(message)
        self.code = code
        self.details = dict(details or {})


@dataclass(frozen=True)
class PrivateField:
    """Where a private value sits in the input: the object and the field."""

    object: str
    pointer: str

    @property
    def name(self) -> str:
        """A stable input name for the release engine (not derived from the value)."""
        material = f"{self.object}{self.pointer}".encode()
        return "given-" + hashlib.sha256(material).hexdigest()[:24]


@dataclass(frozen=True)
class Manifests:
    """The objects to plan, with every private value taken out."""

    objects: tuple[dict[str, Any], ...]
    #: Per object (same order as ``objects``), the fields taken out.
    private: tuple[tuple[PrivateField, ...], ...] = ()
    #: Input name → value. Never printed, compared or stored in the clear.
    values: Mapping[str, Any] = field(default_factory=dict, repr=False)
    #: Helm hooks left out by ``skip_hooks``: ``Job/migrate (pre-upgrade)``. The
    #: app may need them, so they are part of what is approved.
    left_out: tuple[str, ...] = ()
    #: Hooks a deployment never runs (tests, deletes, rollbacks): only listed, as
    #: charts give test pods a new name on every render.
    never_run: tuple[str, ...] = ()

    @property
    def digest(self) -> str:
        """The digest of what is applied, private values aside."""
        text = json.dumps(self.objects, sort_keys=True, separators=(",", ":"))
        return "sha256:" + hashlib.sha256(text.encode()).hexdigest()


def read_manifests(
    source: str, namespace: str, *, skip_hooks: bool = False
) -> Manifests:
    """Read ``source`` (a file, a folder or ``-``) for one namespace.

    :raises ManifestError: ``manifests-unreadable``, ``manifests-invalid``,
        ``manifests-empty``, ``manifests-hooks``, ``manifests-namespace`` or
        ``manifests-cluster-kind``.
    """
    documents = [
        (where, item)
        for where, text in _texts(source)
        for item in _documents(where, text)
    ]
    objects, left_out, never_run = _without_hooks(documents, skip_hooks)
    if not objects:
        hooks = ", ".join((*left_out, *never_run))
        raise ManifestError(
            "manifests-empty",
            "the input holds no object to apply"
            + (f" (left out: {hooks})" if hooks else "")
            + "; if a command produced it, check that the command succeeded",
        )
    _place(objects, namespace)
    return replace(
        _take_private(objects), left_out=tuple(left_out), never_run=tuple(never_run)
    )


# ------------------------------------------------------------------- reading


def _texts(source: str) -> Iterator[tuple[str, str]]:
    if source == STDIN:
        yield "standard input", _decode("standard input", sys.stdin.buffer.read())
        return
    path = Path(source).expanduser()
    if path.is_dir():
        files = [
            item
            for item in sorted(path.rglob("*"))
            if item.is_file() and item.suffix in _SUFFIXES
        ]
        if any((item / "Chart.yaml").is_file() for item in (path, *path.iterdir())):
            raise ManifestError(
                "manifests-unreadable",
                f"{source} holds a Helm chart, not manifests; render it first: "
                "helm template NAME CHART > manifests.yaml",
            )
    elif path.is_file():
        files = [path]
    else:
        raise ManifestError("manifests-unreadable", f"no such file or folder: {source}")
    for item in files:
        try:
            yield str(item), _decode(str(item), item.read_bytes())
        except OSError as error:
            raise ManifestError(
                "manifests-unreadable", f"cannot read {item}: {error.strerror}"
            ) from None


def _decode(where: str, data: bytes) -> str:
    if len(data) > MAX_INPUT_BYTES:
        raise ManifestError(
            "manifests-unreadable", f"{where} is larger than {MAX_INPUT_BYTES} bytes"
        )
    try:
        return data.decode("utf-8-sig")
    except UnicodeDecodeError:
        raise ManifestError(
            "manifests-unreadable", f"{where} is not UTF-8 text"
        ) from None


def _loader() -> Any:
    """A YAML loader that reads scalars the way ``kubectl`` does.

    PyYAML turns ``on`` into true, ``12:30`` into a number and a date into an
    object; in a manifest all three are strings.
    """
    import yaml

    class Loader(yaml.SafeLoader):
        yaml_implicit_resolvers = {
            first: [
                (tag, pattern)
                for tag, pattern in resolvers
                if tag.rpartition(":")[2] not in {"timestamp", "bool", "int", "float"}
            ]
            for first, resolvers in yaml.SafeLoader.yaml_implicit_resolvers.items()
        }

    for tag, pattern, first in (
        ("bool", r"true|True|TRUE|false|False|FALSE", "tTfF"),
        ("int", r"[-+]?(0|[1-9][0-9]*|0[0-7]+|0x[0-9a-fA-F]+)", "-+0123456789"),
        (
            "float",
            r"[-+]?([0-9]+\.[0-9]*([eE][-+]?[0-9]+)?|\.[0-9]+([eE][-+]?[0-9]+)?"
            r"|[0-9]+[eE][-+]?[0-9]+)",
            "-+.0123456789",
        ),
    ):
        Loader.add_implicit_resolver(
            f"tag:yaml.org,2002:{tag}", re.compile(f"(?:{pattern})$"), list(first)
        )
    return Loader


def _documents(where: str, text: str) -> Iterator[dict[str, Any]]:
    import yaml

    try:
        loaded = list(yaml.load_all(text, Loader=_loader()))
    except yaml.YAMLError as error:
        mark = getattr(error, "problem_mark", None)
        line = f", line {mark.line + 1}" if mark is not None else ""
        # Never the parser's own message: it quotes the text, maybe a password.
        raise ManifestError(
            "manifests-invalid", f"{where}{line}: not valid YAML or JSON"
        ) from None
    for index, document in enumerate(loaded, 1):
        if document is None:
            continue
        place = f"{where}, document {index}"
        if (
            isinstance(document, dict)
            and str(document.get("kind", "")).endswith("List")
            and isinstance(document.get("items"), list)
        ):
            for item in document["items"]:
                yield _object(place, item)
        else:
            yield _object(place, document)


def _object(where: str, document: Any) -> dict[str, Any]:
    value = _json(where, document)
    metadata = value.get("metadata") if isinstance(value, dict) else None
    if (
        not isinstance(value, dict)
        or not isinstance(metadata, dict)
        or not all(
            isinstance(item, str) and item
            for item in (
                value.get("apiVersion"),
                value.get("kind"),
                metadata.get("name"),
            )
        )
    ):
        raise ManifestError(
            "manifests-invalid",
            f"{where}: every object needs apiVersion, kind and metadata.name",
        )
    value.pop("status", None)
    annotations = metadata.get("annotations")
    if isinstance(annotations, dict):
        # kubectl's copy of the whole object, Secret values included.
        annotations.pop("kubectl.kubernetes.io/last-applied-configuration", None)
    return value


def _json(where: str, value: Any) -> Any:
    """``value`` as JSON has it: text keys, and no key whose value is null
    (to the API server a null field is an absent one)."""
    if isinstance(value, dict):
        result = {}
        for key, item in value.items():
            if not isinstance(key, str):
                key = json.dumps(key) if isinstance(key, bool | int | float) else None
            if key is None:
                raise ManifestError("manifests-invalid", f"{where}: a key is not text")
            if item is not None:
                result[key] = _json(where, item)
        return result
    if isinstance(value, list):
        return [_json(where, item) for item in value]
    if isinstance(value, float) and value.is_integer():
        return int(value)
    if value is None or isinstance(value, str | bool | int | float):
        return value
    raise ManifestError(
        "manifests-invalid", f"{where}: a value is neither text, number, list nor map"
    )


# ------------------------------------------------------------------- choosing


def label(manifest: Mapping[str, Any]) -> str:
    return f"{manifest['kind']}/{manifest['metadata']['name']}"


def _without_hooks(
    documents: Sequence[tuple[str, dict[str, Any]]], skip_hooks: bool
) -> tuple[list[dict[str, Any]], list[str], list[str]]:
    """The objects, the hooks ``skip_hooks`` left out, and those never run."""
    objects: list[dict[str, Any]] = []
    left_out: list[str] = []
    never_run: list[str] = []
    needed: list[str] = []
    for _, manifest in documents:
        annotations = manifest["metadata"].get("annotations")
        declared = annotations.get(_HOOK) if isinstance(annotations, dict) else None
        if declared is None:
            objects.append(manifest)
            continue
        hooks = {item.strip() for item in str(declared).split(",") if item.strip()}
        entry = f"{label(manifest)} ({', '.join(sorted(hooks))})"
        if hooks and hooks <= _OTHER_HOOKS:
            never_run.append(entry)
        elif skip_hooks:
            left_out.append(entry)
        else:
            needed.append(entry)
    if needed:
        raise ManifestError(
            "manifests-hooks",
            "Helm would run these while installing or upgrading, and Piceli does "
            f"not run Helm hooks: {', '.join(sorted(needed))}. If the app works "
            "without them, plan again with --skip-hooks",
            details={"hooks": sorted(needed)},
        )
    return objects, sorted(left_out), sorted(never_run)


def _place(objects: list[dict[str, Any]], namespace: str) -> None:
    """Give every object its namespace; refuse what one release cannot hold."""
    elsewhere: list[str] = []
    refused: list[str] = []
    for manifest in objects:
        metadata = manifest["metadata"]
        kind = manifest["kind"]
        annotations = metadata.get("annotations")
        if kind in _CLUSTER_SCOPED or (
            not metadata.get("namespace")
            and isinstance(annotations, dict)
            and RELEASE_NAMESPACE_ANNOTATION in annotations
        ):
            if kind in RELEASE_REFUSED_CLUSTER_KINDS:
                refused.append(label(manifest))
                continue
            metadata.pop("namespace", None)
            if (manifest["apiVersion"], kind) not in RELEASE_CLUSTER_KINDS:
                metadata["annotations"] = {
                    RELEASE_NAMESPACE_ANNOTATION: namespace,
                    **(annotations or {}),
                }
        elif metadata.setdefault("namespace", namespace) != namespace:
            elsewhere.append(f"{label(manifest)} in {metadata['namespace']}")
    if refused:
        raise ManifestError(
            "manifests-cluster-kind",
            "these belong to the whole cluster, so a release never manages them: "
            f"{', '.join(sorted(refused))}. Create them first (kubectl apply) and "
            "take them out of the input",
            details={"objects": sorted(refused)},
        )
    if elsewhere:
        raise ManifestError(
            "manifests-namespace",
            f"one run covers one namespace ({namespace}), and these name another: "
            f"{', '.join(sorted(elsewhere))}. Apply them in a run of their own",
            details={"objects": sorted(elsewhere)},
        )
    seen: set[tuple[str, str, str]] = set()
    for manifest in objects:
        key = (
            manifest["apiVersion"],
            manifest["kind"],
            manifest["metadata"]["name"],
        )
        if key in seen:
            raise ManifestError(
                "manifests-invalid", f"{label(manifest)} is in the input twice"
            )
        seen.add(key)


# ------------------------------------------------------------- private values


def _take_private(objects: Sequence[dict[str, Any]]) -> Manifests:
    private: list[tuple[PrivateField, ...]] = []
    values: dict[str, Any] = {}
    for manifest in objects:
        if manifest["kind"] == "Secret" and manifest["apiVersion"] == "v1":
            _secret_data(manifest)
        fields = []
        for pointer, value in list(_private(manifest, public_manifest(manifest)[0])):
            item = PrivateField(label(manifest), pointer)
            replace_pointer(manifest, pointer, PRIVATE_VALUE)
            values[item.name] = value
            fields.append(item)
        private.append(tuple(fields))
    return Manifests(tuple(objects), tuple(private), values)


def _secret_data(manifest: dict[str, Any]) -> None:
    """``stringData`` folded into ``data``, as the API server stores it."""
    data = manifest.get("data", {})
    text = manifest.pop("stringData", {})
    if (
        not isinstance(data, dict)
        or not isinstance(text, dict)
        or not all(isinstance(item, str) for item in (*data.values(), *text.values()))
    ):
        raise ManifestError(
            "manifests-invalid",
            f"{label(manifest)}: data and stringData must map names to text",
        )
    result = {}
    for key, value in data.items():
        try:
            raw = base64.b64decode("".join(value.split()), validate=True)
        except (binascii.Error, ValueError):
            raise ManifestError(
                "manifests-invalid", f"{label(manifest)}: data {key!r} is not base64"
            ) from None
        result[key] = base64.b64encode(raw).decode()
    for key, value in text.items():
        result[key] = base64.b64encode(value.encode()).decode()
    if result:
        manifest["data"] = dict(sorted(result.items()))
    else:
        manifest.pop("data", None)


def _private(value: Any, public: Any, pointer: str = "") -> Iterator[tuple[str, Any]]:
    """The fields the public view of an object hides, with their values."""
    if isinstance(value, dict) and isinstance(public, dict):
        for key, item in value.items():
            token = key.replace("~", "~0").replace("/", "~1")
            yield from _private(item, public[key], f"{pointer}/{token}")
    elif isinstance(value, list) and isinstance(public, list):
        for index, (item, shown) in enumerate(zip(value, public, strict=True)):
            yield from _private(item, shown, f"{pointer}/{index}")
    elif value != public or type(value) is not type(public):
        yield pointer, value
