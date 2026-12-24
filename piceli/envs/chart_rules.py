"""The checks behind :class:`piceli.envs.chart.ChartInstall` (0.134.0).

What a chart environment may declare, the cluster-wide kinds it may name, and
its plain-data description for the composition config. Importing this module
is side-effect free.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Iterator, Mapping, Sequence
from typing import Any

from piceli.envs.model import EnvError

#: Kind → (API group, plural) of the cluster-wide kinds ``allow_cluster`` and
#: ``piceli gitops enable --chart-cluster-kind`` accept.
CLUSTER_KINDS: Mapping[str, tuple[str, str]] = {
    "ClusterRole": ("rbac.authorization.k8s.io", "clusterroles"),
    "ClusterRoleBinding": ("rbac.authorization.k8s.io", "clusterrolebindings"),
    "CustomResourceDefinition": ("apiextensions.k8s.io", "customresourcedefinitions"),
    "IngressClass": ("networking.k8s.io", "ingressclasses"),
    "MutatingWebhookConfiguration": (
        "admissionregistration.k8s.io",
        "mutatingwebhookconfigurations",
    ),
    "PriorityClass": ("scheduling.k8s.io", "priorityclasses"),
    "RuntimeClass": ("node.k8s.io", "runtimeclasses"),
    "StorageClass": ("storage.k8s.io", "storageclasses"),
    "ValidatingWebhookConfiguration": (
        "admissionregistration.k8s.io",
        "validatingwebhookconfigurations",
    ),
}
#: What the controller needs on each of them: Helm reads, creates, patches
#: and deletes the objects of its release.
CLUSTER_KIND_VERBS = ("get", "list", "watch", "create", "patch", "update", "delete")

#: The first version that installs a chart (``piceli gitops enable`` checks it).
SINCE = "0.134.0"
#: Names the memory-backed directory the controller's pod has for the runner's
#: private files (chart values read from Secrets), so no node disk holds them.
#: Unset outside the pod: the runner then uses the usual temporary directory.
TMPDIR_ENV = "PICELI_CHART_TMPDIR"
TMPDIR = "/var/run/piceli/chart"

_RELEASE = re.compile(r"[a-z0-9]([-a-z0-9]{0,51}[a-z0-9])?")
_SECRET = re.compile(r"[a-z0-9]([-a-z0-9.]{0,251}[a-z0-9])?")
_SECRET_KEY = re.compile(r"[-._a-zA-Z0-9]{1,253}")
_PATH_PART = re.compile(r"[A-Za-z_][A-Za-z0-9_-]{0,62}")
_TIMEOUT = re.compile(r"([1-9][0-9]{0,4})(s|m|h)")
_SECONDS = {"s": 1, "m": 60, "h": 3600}
#: The shortest and longest ``timeout``.
TIMEOUT_SECONDS = (1, 6 * 3600)


def _invalid(message: str) -> EnvError:
    return EnvError("env-config-invalid", message)


def timeout_seconds(timeout: Any) -> int:
    """``"10m"`` in seconds.

    :raises EnvError: ``env-config-invalid``.
    """
    match = _TIMEOUT.fullmatch(timeout) if isinstance(timeout, str) else None
    seconds = int(match[1]) * _SECONDS[match[2]] if match else 0
    if not TIMEOUT_SECONDS[0] <= seconds <= TIMEOUT_SECONDS[1]:
        raise _invalid(
            'chart: timeout is one number and unit, "90s", "10m" or "1h", from 1s to 6h'
        )
    return seconds


def value_path(path: Any, what: str) -> tuple[str, ...]:
    """The parts of a dotted value path (``smtp.password``).

    :raises EnvError: ``env-config-invalid``.
    """
    parts = tuple(path.split(".")) if isinstance(path, str) else ()
    if not parts or not all(_PATH_PART.fullmatch(part) for part in parts):
        raise _invalid(
            f"{what}: {path!r} is not a value path: names joined by dots, as "
            "smtp.password"
        )
    return parts


def leaves(values: Mapping[str, Any], prefix: tuple[str, ...] = ()) -> Iterator[Any]:
    """The path of every value that is not a non-empty mapping."""
    for key, value in values.items():
        path = (*prefix, key)
        if isinstance(value, Mapping) and value:
            yield from leaves(value, path)
        else:
            yield path


def _overlap(left: Sequence[str], right: Sequence[str]) -> bool:
    size = min(len(left), len(right))
    return tuple(left[:size]) == tuple(right[:size])


def checked_values(values: Any) -> dict[str, Any]:
    """``values`` as its own plain copy (what a ``values.yaml`` can hold).

    :raises EnvError: ``env-config-invalid``. The message names keys only.
    """
    if not isinstance(values, Mapping):
        raise _invalid("chart: values is a mapping, as in a values.yaml")

    def plain(value: Any, where: str) -> Any:
        if isinstance(value, Mapping):
            result = {}
            for key, item in value.items():
                if not isinstance(key, str) or not key:
                    raise _invalid(f"chart: {where} has a key that is not a string")
                result[key] = plain(item, f"{where}.{key}")
            return result
        if isinstance(value, list | tuple):
            return [plain(item, f"{where}[]") for item in value]
        if value is None or isinstance(value, str | bool | int):
            return value
        if isinstance(value, float) and value == value and abs(value) != float("inf"):
            return value
        raise _invalid(
            f"chart: {where} is a {type(value).__name__}; values are strings, "
            "numbers, booleans, lists and mappings"
        )

    result: dict[str, Any] = plain(values, "values")
    for key in result:
        if "." in key:
            raise _invalid(
                f"chart: values names {key!r}: nest it, as in a values.yaml "
                f"({{{key.split('.')[0]!r}: {{...}}}})"
            )
    return result


def checked_secret_values(items: Any, values: Mapping[str, Any]) -> tuple[Any, ...]:
    """``secret_values`` as a tuple; each path once, and in no plain value.

    :raises EnvError: ``env-config-invalid``.
    """
    from piceli.envs.chart import SecretValues

    if isinstance(items, SecretValues):
        items = (items,)
    if not isinstance(items, list | tuple) or not all(
        isinstance(item, SecretValues) for item in items
    ):
        raise _invalid(
            "chart: secret_values is SecretValues(SECRET, {key: value path}), "
            "or a tuple of them"
        )
    taken: list[tuple[str, ...]] = []
    plain = list(leaves(values))
    for item in items:
        for path in item.keys.values():
            parts = value_path(path, f"SecretValues({item.secret!r})")
            if any(_overlap(parts, other) for other in taken):
                raise _invalid(f"chart: two secret_values fill the value {path!r}")
            if any(_overlap(parts, other) for other in plain):
                raise _invalid(
                    f"chart: values and secret_values both fill the value {path!r}"
                )
            taken.append(parts)
    return tuple(items)


def check_secret(secret: Any, keys: Any) -> dict[str, str]:
    """The ``keys`` of one ``SecretValues``, checked.

    :raises EnvError: ``env-config-invalid``.
    """
    if not isinstance(secret, str) or not _SECRET.fullmatch(secret):
        raise _invalid(f"SecretValues: {secret!r} is not a Secret name")
    if not isinstance(keys, Mapping) or not keys:
        raise _invalid(
            f"SecretValues({secret!r}): keys maps each Secret key to a value path "
            '({"token": "pollToken"})'
        )
    for key, path in keys.items():
        if not isinstance(key, str) or not _SECRET_KEY.fullmatch(key):
            raise _invalid(f"SecretValues({secret!r}): {key!r} is not a Secret key")
        value_path(path, f"SecretValues({secret!r})")
    return dict(keys)


def cluster_kinds(kinds: Any, what: str = "chart: allow_cluster") -> tuple[str, ...]:
    """Cluster-wide kinds, sorted, each once.

    :raises EnvError: ``env-config-invalid``.
    """
    if isinstance(kinds, str) or not isinstance(kinds, list | tuple):
        raise _invalid(f'{what} is a tuple of kinds, as ("PriorityClass",)')
    unknown = sorted({str(kind) for kind in kinds if kind not in CLUSTER_KINDS})
    if unknown:
        raise _invalid(
            f"{what} names {', '.join(unknown)}; the cluster-wide kinds it takes: "
            + ", ".join(sorted(CLUSTER_KINDS))
        )
    return tuple(sorted(set(kinds)))


def declared_kinds(environments: Any) -> tuple[str, ...]:
    """Every ``allow_cluster`` kind of a composition's environments, sorted."""
    return tuple(
        sorted(
            {
                kind
                for env in environments
                if getattr(env, "chart", None) is not None
                for kind in env.chart.allow_cluster
            }
        )
    )


def check_release(release: Any) -> None:
    """:raises EnvError: ``env-config-invalid``."""
    if not isinstance(release, str) or not _RELEASE.fullmatch(release):
        raise _invalid(
            f"chart: release {release!r} is not a Helm release name: lowercase "
            "letters, digits and '-', at most 53 characters"
        )


def secret_inputs(target: Any) -> frozenset[str]:
    """The chart values that carry a secret of ``target`` (a Pipeline's
    imported secrets, named as the chart names them)."""
    from piceli.bundle.helm import value_name
    from piceli.bundle.prepare import _generated

    declared = getattr(target, "secrets", None) or {}
    return frozenset(
        value_name(name) for name, spec in declared.items() if not _generated(spec)
    )


def refuse_plain_secrets(values: Mapping[str, Any], inputs: Any) -> None:
    """Refuse plain ``values`` that fill one of the chart's secret inputs.

    :raises EnvError: ``env-config-invalid``, naming the value, never its text.
    """
    found = sorted(set(values) & set(inputs))
    if found:
        raise _invalid(
            f"chart: values fills the secret input {found[0]!r}; put it in a Secret "
            f'and name it with secret_values=SecretValues("...", '
            f'{{"key": "{found[0]}"}}), or use the chart\'s existing_secrets'
        )


#: Options of ``Environment`` a chart environment does not support yet → why.
_UNSUPPORTED: Mapping[str, str] = {
    "clusters": "it installs on the composition's own cluster",
    "replicas": "set the chart's own value for them",
    "stack": "the chart holds the whole app",
    "restore_points": "Helm applies the release, so no backup stage runs",
    "stopped": "Helm would start the workloads again on the next deploy",
    "early_apply": "it waits for every platform of its images",
    "on_nodes": "use the chart's scheduling values (HelmChart(scheduling=True))",
    "quota": "Piceli adds no object of its own to a chart's namespace",
    "access": "Piceli adds no object of its own to a chart's namespace",
}


def check_environment(env: Any, what: str) -> None:
    """``chart=`` of an environment: what it needs and what it refuses.

    :raises EnvError: ``env-config-invalid``.
    """
    from piceli.envs.chart import ChartInstall

    if env.chart is None:
        return
    if not isinstance(env.chart, ChartInstall):
        raise _invalid(f"{what}: chart is ChartInstall(...)")
    if env.pipeline is None:
        raise _invalid(
            f"{what}: chart= needs pipeline= (its images, checks and approval "
            "policy are the pipeline's)"
        )
    for name, why in _UNSUPPORTED.items():
        if getattr(env, name, None):
            raise _invalid(f"{what}: chart= does not support {name}=: {why}")


def describe(install: Any) -> dict[str, Any]:
    """A :class:`ChartInstall` as plain data: value names and one digest of
    the plain values, never a value."""
    target = install.chart.target
    body = json.dumps(install.values, sort_keys=True, separators=(",", ":"))
    return {
        "release": install.release,
        "app": str(getattr(target, "name", "")),
        "values": sorted(".".join(path) for path in leaves(install.values)),
        "values_digest": "sha256:" + hashlib.sha256(body.encode()).hexdigest(),
        "secret_values": [
            {"secret": item.secret, "keys": dict(sorted(item.keys.items()))}
            for item in install.secret_values
        ],
        "timeout": install.timeout,
        "allow_cluster": list(install.allow_cluster),
        "rollback_on_failure": install.rollback_on_failure,
    }
