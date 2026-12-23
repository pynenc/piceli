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
import functools
import hashlib
import json
import math
import re
import sys
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

from piceli.k8s.ops.discovery import (
    LAST_APPLIED_ANNOTATION,
    RELEASE_CLUSTER_KINDS,
    RELEASE_NAMESPACE_ANNOTATION,
    RELEASE_REFUSED_CLUSTER_KINDS,
    shown_manifest,
)
from piceli.k8s.ops.secret_versions import PRIVATE_VALUE, replace_pointer

#: ``-`` reads standard input.
STDIN = "-"
MAX_INPUT_BYTES = 32_000_000
_TEXT_MAPS = ("labels", "annotations")
_CONTAINERS = frozenset({"containers", "initContainers"})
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

    def complete(self) -> Iterator[tuple[dict[str, Any], dict[str, Any]]]:
        """Each object as it was given, and its private values by pointer."""
        for manifest, fields in zip(self.objects, self.private, strict=True):
            whole = json.loads(json.dumps(manifest))
            values = {item.pointer: self.values[item.name] for item in fields}
            for pointer, value in values.items():
                replace_pointer(whole, pointer, value)
            yield whole, values

    @property
    def digest(self) -> str:
        """The digest of what is applied, private values aside."""
        text = json.dumps(self.objects, sort_keys=True, separators=(",", ":"))
        return "sha256:" + hashlib.sha256(text.encode()).hexdigest()


def read_manifests(
    source: str,
    namespace: str,
    *,
    skip_hooks: bool = False,
    state_dir: Path | None = None,
) -> Manifests:
    """Read ``source`` (a file, a folder or ``-``) for one namespace.

    In a folder, whatever is hidden (its name starts with a dot) and
    ``state_dir``, where this command keeps its own records, are not input.

    :raises ManifestError: ``manifests-unreadable``, ``manifests-invalid``,
        ``manifests-empty``, ``manifests-hooks``, ``manifests-namespace`` or
        ``manifests-cluster-kind``.
    """
    return _chosen(_texts(source, state_dir), namespace, skip_hooks)


def manifests_from_text(
    text: str, namespace: str, *, skip_hooks: bool = False, max_bytes: int
) -> Manifests:
    """:func:`read_manifests` for text that came from a program (an agent).

    Stricter: at most ``max_bytes``, and no YAML aliases, with which a few bytes
    grow into millions of values. The objects are what a write would hold
    (:func:`_as_written`), because a person reads them.
    """
    where = "the manifests"
    if len(text.encode("utf-8", "surrogatepass")) > max_bytes:
        raise ManifestError(
            "manifests-unreadable", f"{where} are larger than {max_bytes} bytes"
        )
    return _chosen([(where, text)], namespace, skip_hooks, program=True)


def _chosen(
    texts: Iterable[tuple[str, str]],
    namespace: str,
    skip_hooks: bool,
    *,
    program: bool = False,
) -> Manifests:
    documents = [
        (where, item)
        for where, text in texts
        for item in _documents(where, text, not program)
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
    if program:
        for manifest in objects:
            _as_written(manifest, namespace)
    return replace(
        _take_private(objects), left_out=tuple(left_out), never_run=tuple(never_run)
    )


# ------------------------------------------------------------------- reading


def _texts(source: str, state_dir: Path | None) -> Iterator[tuple[str, str]]:
    if source == STDIN:
        yield "standard input", _decode("standard input", sys.stdin.buffer.read())
        return
    path = Path(source).expanduser()
    if path.is_dir():
        own = state_dir.expanduser().resolve() if state_dir is not None else None
        files = [
            item
            for item in sorted(path.rglob("*"))
            if item.suffix in _SUFFIXES
            and not any(part.startswith(".") for part in item.relative_to(path).parts)
            and (own is None or not item.resolve().is_relative_to(own))
            and item.is_file()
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


_TRUE = frozenset(
    ["y", "Y", "yes", "Yes", "YES", "on", "On", "ON", "true", "True", "TRUE"]
)
_FALSE = frozenset(
    ["n", "N", "no", "No", "NO", "off", "Off", "OFF", "false", "False", "FALSE"]
)
_NULL = frozenset(("", "~", "null", "Null", "NULL"))
_INTEGER = re.compile(
    r"([-+]?)(?:0[xX](?P<x>[0-9a-fA-F]+)|0[bB](?P<b>[01]+)|0[oO]?(?P<o>[0-7]+)"
    r"|(?P<d>0|[1-9][0-9]*))"
)
_FLOAT = re.compile(r"[-+]?(?:\.[0-9]+|[0-9]+(?:\.[0-9]*)?)(?:[eE][-+]?[0-9]+)?")
_NOT_FINITE = re.compile(r"[-+]?\.(?:inf|Inf|INF)|\.(?:nan|NaN|NAN)")
_BASES = {"x": 16, "b": 2, "o": 8, "d": 10}
_YAML_TAG = "tag:yaml.org,2002:"


def _scalar(text: str) -> bool | int | float | str | None:
    """An unquoted YAML value, read as ``kubectl`` reads it.

    ``kubectl`` follows YAML 1.1: ``yes`` and ``on`` are true, ``0644`` and
    ``0o644`` are octal. Times, dates and ``12:30`` stay text.
    """
    if text in _TRUE or text in _FALSE:
        return text in _TRUE
    if text in _NULL:
        return None
    if _NOT_FINITE.fullmatch(text):
        return float("nan")  # refused later: JSON has no such number
    if text[0] not in "+-.0123456789":
        return text
    plain = text.replace("_", "")
    if found := _INTEGER.fullmatch(plain):
        base = str(found.lastgroup)
        number = int(found[base], _BASES[base]) * (-1 if found[1] == "-" else 1)
        if -(2**63) <= number < 2**64:
            return number
    if _FLOAT.fullmatch(plain) and math.isfinite(value := float(plain)):
        return value
    return text


@functools.cache
def _loader(aliases: bool = True) -> Any:
    """A YAML loader that reads unquoted values with :func:`_scalar`."""
    import yaml

    names = {bool: "bool", int: "int", float: "float", str: "str"}

    class Loader(yaml.SafeLoader):
        def compose_node(self, parent: Any, index: Any) -> Any:
            if not aliases and self.check_event(yaml.AliasEvent):
                raise yaml.composer.ComposerError(
                    None, None, "alias", self.peek_event().start_mark
                )
            return super().compose_node(parent, index)

        def resolve(self, kind: Any, value: Any, implicit: Any) -> Any:
            if kind is not yaml.ScalarNode or not implicit[0]:
                return super().resolve(kind, value, implicit)
            if value == "<<":
                return f"{_YAML_TAG}merge"
            return _YAML_TAG + names.get(type(_scalar(value)), "null")

    def typed(*allowed: type) -> Callable[[Any, Any], Any]:
        def construct(_loader: Any, node: Any) -> Any:
            value = _scalar(node.value) if isinstance(node.value, str) else None
            if type(value) not in allowed:
                raise yaml.constructor.ConstructorError(
                    None, None, "not of the type its tag says", node.start_mark
                )
            return value

        return construct

    Loader.add_constructor(f"{_YAML_TAG}bool", typed(bool))
    Loader.add_constructor(f"{_YAML_TAG}int", typed(int))
    Loader.add_constructor(f"{_YAML_TAG}float", typed(int, float))
    Loader.add_constructor(f"{_YAML_TAG}merge", lambda _loader, node: node.value)
    return Loader


def _load(where: str, text: str, aliases: bool = True) -> list[Any]:
    """The documents of one file: JSON as it is, anything else as YAML."""
    import yaml

    if text.lstrip().startswith("{"):
        try:
            return _json_documents(text)
        except (ValueError, RecursionError):
            pass  # YAML that starts with a brace, or a mistake it will place
    try:
        return list(yaml.load_all(text, Loader=_loader(aliases)))
    except yaml.composer.ComposerError as error:
        if error.problem == "alias":
            raise ManifestError(
                "manifests-invalid",
                f"{where}: YAML aliases (*name) are not accepted here; write the "
                "values out",
            ) from None
        mark = error.problem_mark
    except (yaml.YAMLError, ValueError, LookupError, TypeError) as error:
        mark = getattr(error, "problem_mark", None)
    except (AttributeError, RecursionError):
        mark = None
    line = f", line {mark.line + 1}" if mark is not None else ""
    # Never the parser's own message: it quotes the text, maybe a password.
    raise ManifestError("manifests-invalid", f"{where}{line}: not valid YAML or JSON")


def _json_documents(text: str) -> list[Any]:
    decoder = json.JSONDecoder()
    found = []
    text = text.strip()
    while text:
        value, end = decoder.raw_decode(text)
        found.append(value)
        text = text[end:].lstrip()
    return found


def _documents(where: str, text: str, aliases: bool = True) -> Iterator[dict[str, Any]]:
    for index, document in enumerate(_load(where, text, aliases), 1):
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
    try:
        value = _json(where, document)
    except RecursionError:
        raise ManifestError(
            "manifests-invalid", f"{where}: a value contains itself"
        ) from None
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
    names = (value["apiVersion"], value["kind"], metadata["name"])
    if not all(item.isprintable() for item in names):
        raise ManifestError(
            "manifests-invalid",
            f"{where}: an apiVersion, kind or name holds control characters",
        )
    value.pop("status", None)
    annotations = metadata.get("annotations")
    if isinstance(annotations, dict):
        # kubectl's copy of the whole object, Secret values included.
        annotations.pop(LAST_APPLIED_ANNOTATION, None)
    if wrong := _not_text(value):
        raise ManifestError(
            "manifests-invalid",
            f"{where}: {label(value)}: must be text, so put it in quotes: "
            + ", ".join(wrong[:10]),
        )
    return value


def _not_text(manifest: Mapping[str, Any]) -> list[str]:
    """Fields the API server takes only as text and that are often written
    without quotes: labels, annotations, ConfigMap data and variables. Found
    here, they stop the plan; found by the API server, they stop the apply
    halfway."""
    metadata = manifest["metadata"]
    maps = [(f"/metadata/{key}", metadata.get(key)) for key in _TEXT_MAPS]
    if manifest["kind"] == "ConfigMap":
        maps.append(("/data", manifest.get("data")))
    found = []
    for where, entries in maps:
        if entries is None:
            continue
        if not isinstance(entries, dict):
            found.append(where)
            continue
        found += [
            f"{where}/{pointer_token(key)}"
            for key, item in entries.items()
            if not isinstance(item, str)
        ]
    return found + [
        pointer
        for pointer, entry in _variables(manifest)
        if not isinstance(entry.get("value", ""), str)
    ]


def _variables(value: Any, pointer: str = "") -> Iterator[tuple[str, dict[str, Any]]]:
    """Every environment variable of a manifest, with where its value sits."""
    if isinstance(value, list):
        for index, item in enumerate(value):
            yield from _variables(item, f"{pointer}/{index}")
    elif isinstance(value, dict):
        for key, item in value.items():
            here = f"{pointer}/{pointer_token(key)}"
            if key in _CONTAINERS and isinstance(item, list):
                for index, container in enumerate(item):
                    env = container.get("env") if isinstance(container, dict) else None
                    for place, entry in enumerate(env if isinstance(env, list) else ()):
                        if isinstance(entry, dict):
                            yield f"{here}/{index}/env/{place}/value", entry
            else:
                yield from _variables(item, here)


def pointer_token(key: str) -> str:
    return key.replace("~", "~0").replace("/", "~1")


def _json(where: str, value: Any) -> Any:
    """``value`` as JSON has it: text keys, and no key whose value is null
    (to the API server a null field is an absent one)."""
    if isinstance(value, dict):
        result = {}
        for key, item in value.items():
            if not isinstance(key, str):
                if isinstance(key, float) and key.is_integer():
                    key = int(key)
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
    if value is None or isinstance(value, str | bool | int):
        return value
    if isinstance(value, float) and math.isfinite(value):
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


def _reserved(manifest: Mapping[str, Any]) -> bool:
    """Whether an object would pass for one of Piceli's own records."""
    metadata = manifest["metadata"]
    labels = metadata.get("labels")
    return metadata["name"].startswith(("piceli-state-", "piceli-lock-")) or (
        isinstance(labels, dict) and "piceli.io/state" in labels
    )


def _place(objects: list[dict[str, Any]], namespace: str) -> None:
    """Give every object its namespace; refuse what one release cannot hold."""
    elsewhere: list[str] = []
    refused: list[str] = []
    reserved = sorted(label(item) for item in objects if _reserved(item))
    if reserved:
        raise ManifestError(
            "manifests-reserved",
            "Piceli keeps its own records under these names, so an input never "
            f"holds them: {', '.join(reserved)}. Take them out, or rename them",
            details={"objects": reserved},
        )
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


#: What the engine reads of an object with pods: outer maps first.
_WITH_PODS = {("apps/v1", kind) for kind in ("DaemonSet", "Deployment", "StatefulSet")}
_MAPS_OF_PODS = (
    ("spec",),
    ("spec", "template"),
    ("spec", "template", "metadata"),
    ("spec", "template", "metadata", "annotations"),
    ("spec", "template", "spec"),
)


def _as_written(manifest: dict[str, Any], namespace: str) -> None:
    """Take out what Piceli never writes or writes itself (an exported object and
    the output of ``piceli render`` have it), and put in what it adds."""
    from piceli.k8s.ops.content_digest import (
        CONFIG_DIGEST_ANNOTATION,
        SECRET_DIGEST_ANNOTATION,
        pod_template,
    )
    from piceli.k8s.ops.plan import EXECUTION_ANNOTATIONS, RUNTIME_METADATA

    def without(metadata: dict[str, Any], names: Iterable[str]) -> dict[str, Any]:
        found = metadata.pop("annotations", None) or {}
        return {key: item for key, item in found.items() if key not in names}

    metadata = manifest["metadata"]
    for key in RUNTIME_METADATA:
        metadata.pop(key, None)
    annotations = without(metadata, EXECUTION_ANNOTATIONS)
    if (manifest["apiVersion"], manifest["kind"]) in RELEASE_CLUSTER_KINDS:
        annotations.setdefault(RELEASE_NAMESPACE_ANNOTATION, namespace)
    if annotations:
        metadata["annotations"] = annotations
    if (manifest["apiVersion"], manifest["kind"]) in _WITH_PODS:
        for path in _MAPS_OF_PODS:
            value: Any = manifest
            for key in path:
                value = {} if value is None else value.get(key, {})
            if not isinstance(value, dict | None):
                raise ManifestError(
                    "manifests-invalid",
                    f"{label(manifest)}: {'.'.join(path)} is not a map",
                )
    pods = (pod_template(manifest) or {}).get("metadata")
    if pods and pods.get("annotations"):
        left = without(pods, {CONFIG_DIGEST_ANNOTATION, SECRET_DIGEST_ANNOTATION})
        if left:
            pods["annotations"] = left


# ------------------------------------------------------------- private values


def _take_private(objects: Sequence[dict[str, Any]]) -> Manifests:
    private: list[tuple[PrivateField, ...]] = []
    values: dict[str, Any] = {}
    for manifest in objects:
        if manifest["kind"] == "Secret" and manifest["apiVersion"] == "v1":
            _secret_data(manifest)
        fields = []
        for pointer, value in list(_private(manifest, shown_manifest(manifest))):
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
            yield from _private(item, public[key], f"{pointer}/{pointer_token(key)}")
    elif isinstance(value, list) and isinstance(public, list):
        for index, (item, shown) in enumerate(zip(value, public, strict=True)):
            yield from _private(item, shown, f"{pointer}/{index}")
    elif value != public or type(value) is not type(public):
        yield pointer, value
