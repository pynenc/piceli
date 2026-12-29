"""Compositions: clusters, sources and components (skeleton, 0.14 design).

A composition module declares a :class:`Cluster`, the :class:`Source` repos
it builds from, the :class:`Component` contracts those repos carry
(``piceli.toml``), and the environments that deploy them. ``piceli cluster
init`` sets the cluster up; ``piceli gitops enable`` deploys the
environments. The signatures here are the contract between the packages
that implement them; behaviour lives in the submodules.
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Literal

from piceli._lazy import lazy_exports
from piceli.dev.model import BuildHost, DevBuilds, DevProfile
from piceli.dev.nix import NixCache
from piceli.hosts.model import Branch, HostCheck, HostReport, NixHost, Services, Tag
from piceli.pipeline.errors import PipelineError
from piceli.pipeline.model import Registry

_LABEL = re.compile(r"[a-z0-9](?:[-a-z0-9]{0,61}[a-z0-9])?")
_PIN = re.compile(r"sha256:[0-9a-f]{64}")
_IMAGE_REF = re.compile(r"[a-z0-9][a-z0-9./_-]*(?::[A-Za-z0-9._-]{1,128})?")


class CompositionError(PipelineError):
    """A composition, source or component contract was refused (``code`` is registered)."""


def _slug(text: str) -> str:
    value = re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")[:63].strip("-")
    return value or "source"


__all__ = [
    "Alarms",
    "Branch",
    "Bucket",
    "BuildHost",
    "Candidate",
    "CandidateCopy",
    "Cluster",
    "Component",
    "CompositionError",
    "Controller",
    "DevBuilds",
    "DevProfile",
    "DnsRecord",
    "Firewall",
    "Hetzner",
    "Hook",
    "HostCheck",
    "HostReport",
    "HttpState",
    "Image",
    "ImageHost",
    "Infomaniak",
    "Infrastructure",
    "LocalState",
    "NixCache",
    "NixHost",
    "NixRelease",
    "Node",
    "Notify",
    "OpenStack",
    "Otlp",
    "Porkbun",
    "PrimaryIp",
    "Promotion",
    "Provided",
    "Publish",
    "Release",
    "Rule",
    "S3Key",
    "Server",
    "Services",
    "Source",
    "Ssh",
    "Step",
    "Tag",
    "Ui",
    "UserData",
    "register_cluster",
]


@dataclass(frozen=True)
class Node:
    """A cluster node; each role becomes the label ``piceli.io/role-<role>=true``.

    ``target`` (0.22.0) is where a build host imports images into the
    node's containerd with ``ctr images import`` when the controller
    delivers into the nodes (``Controller(delivery="nodes")``):
    ``ssh://[user@]host[:port]?runtime=containerd|k3s-containerd`` (also
    ``namespace=`` and ``sudo=``, as for ``NodeImport``), or
    ``docker://<container>?runtime=containerd`` for a kind node.
    """

    name: str
    arch: Literal["amd64", "arm64"]
    roles: tuple[str, ...] = ()
    target: str | None = None

    def __post_init__(self) -> None:
        from piceli.infra.cluster import as_tuple, check_node

        object.__setattr__(self, "roles", as_tuple(self.roles, "Node(roles=)"))
        check_node(self)

    @property
    def labels(self) -> dict[str, str]:
        """``piceli.io/role-<role>=true`` per role (and ``piceli.io/builder=true``)."""
        from piceli.infra.cluster import node_labels

        return node_labels(self)


@dataclass(frozen=True)
class Otlp:
    """Where the GitOps controller sends its OpenTelemetry (traces, events, metrics).

    :param endpoint: The OTLP endpoint (``https://collector:4317`` for gRPC,
        ``https://collector:4318`` for HTTP; Piceli appends ``/v1/<signal>``
        to an HTTP endpoint). Plain ``http://`` needs ``insecure=True``
        (loopback excepted).
    :param protocol: ``"grpc"`` or ``"http/protobuf"``.
    :param headers_secret: A Secret in the controller's namespace whose keys
        are header names and values header values (``authorization``); the
        Deployment mounts it, nothing prints it.
    :param ca_secret: A Secret with ``ca.crt``: the CA that signs the
        endpoint's certificate.
    :param insecure: Send without TLS (an ``http://`` endpoint).
    :param ca_file: A CA file on this machine (PEM) that signs the
        endpoint's certificate, for exporters that run here (a merge train,
        ``piceli.train``). The controller runs in the cluster: it refuses
        ``ca_file`` and takes ``ca_secret``.

    See ``docs/opentelemetry.md`` for every span, event and metric.
    """

    endpoint: str
    protocol: Literal["grpc", "http/protobuf"] = "grpc"
    headers_secret: str | None = None
    ca_secret: str | None = None
    insecure: bool = False
    ca_file: str | None = None

    def __post_init__(self) -> None:
        from piceli.gitops.otel import OtlpConfigError, check_otlp
        from piceli.infra.cluster import ClusterError

        try:
            check_otlp(
                self.endpoint,
                self.protocol,
                self.headers_secret,
                self.ca_secret,
                self.insecure,
                ca_file=self.ca_file,
            )
        except OtlpConfigError as error:
            raise ClusterError("cluster-invalid", str(error)) from None

    def to_dict(self) -> dict[str, Any]:
        """The setting as data (Secret names, never their values)."""
        return {
            "endpoint": self.endpoint,
            "protocol": self.protocol,
            "headers_secret": self.headers_secret,
            "ca_secret": self.ca_secret,
            "insecure": self.insecure,
            # absent when unset: the controller's config hashes stay the same
            **({"ca_file": self.ca_file} if self.ca_file is not None else {}),
        }

    @classmethod
    def from_dict(cls, value: Mapping[str, Any]) -> Otlp:
        if not isinstance(value, Mapping):
            from piceli.infra.cluster import ClusterError

            raise ClusterError("cluster-invalid", "telemetry is Otlp(...)")
        return cls(
            endpoint=value.get("endpoint"),  # type: ignore[arg-type]
            protocol=value.get("protocol", "grpc"),
            headers_secret=value.get("headers_secret"),
            ca_secret=value.get("ca_secret"),
            insecure=value.get("insecure", False),
            ca_file=value.get("ca_file"),
        )


@dataclass(frozen=True)
class Controller:
    """Where the GitOps controller runs and how often it polls its sources.

    ``delete_volumes=True`` lets branch teardown delete the PersistentVolumes
    bound to the environment's claims (a ``Retain`` storage class keeps them
    otherwise); it grants the controller delete on PersistentVolumes
    cluster-wide, so it is off by default and teardown reports them instead.

    ``telemetry=Otlp(...)`` makes the controller send OpenTelemetry traces,
    events and metrics of every deploy (off when not set).

    ``builds`` (0.21.0) is where images are built, in order: ``"cluster"``
    (a Job on the builder node, the default) and ``"hosts"`` (a build host
    running ``piceli builder serve`` takes the build the controller
    publishes). ``("hosts", "cluster")`` waits ``host_wait`` for a host,
    then builds in the cluster.

    ``build_order`` (0.146.0) is which environment's image build goes first
    when several wait for a build host, first to last: ``("main", "*",
    "landing")``. A name counts before a pattern; ``"*"`` is where the
    environments nobody names go (after the named ones without it). Neither a
    host nor the in-cluster fallback starts a build while one of an
    environment before it waits; a build that runs is never stopped for
    another. Not declared: the oldest first.

    ``delivery`` (0.22.0) is how build hosts deliver what they build:
    ``"registry"`` (the default) pushes to the cluster's in-cluster
    registry; ``"nodes"`` imports each image straight into every declared
    node (``Node(target=...)``) over SSH with ``ctr images import``, the
    platform of each node's architecture, with no registry involved.
    ``quarantine_after`` health events of a build host or of the builder
    node within ``quarantine_window`` (0.22.0; a crashed compiler, a
    segfault, a machine check in a failed build's output, see
    :mod:`piceli.dev.health`) quarantine it: the controller refuses its
    build claims, or builds nothing on the node, until ``piceli gitops
    release-host NAME``. ``None``: never quarantined.

    ``alarms=Alarms(targets=[...])`` (0.28.0) sends an alarm when an
    environment fails or waits too long for a build host or an approval,
    a ``NixRelease`` fails, the composition does not import, or the
    controller restarts on a new version: once per event, to ntfy, webhook
    and Slack targets (:class:`~piceli.gitops.alarms.Alarms`).

    ``prebuilt`` (0.26.0) lets the controller take images built and pushed
    to its registry before it asks for them, by a merge train
    (``Step.images``, request ``prebuilt``): an offered image is used only
    when its key is the change key the controller computes itself for the
    component, its reference names the component's repository in this
    registry pinned by digest, and the digest is in the registry (checked
    when offered and again when used). Off by default.

    ``candidate=Candidate(environment="staging", copies=(CandidateCopy(...),))``
    (0.83.0) makes the controller prepare a release candidate of the newest
    commit that environment passed, once no newer one passed for a quiet
    time: it copies the run's images, by digest, to the outside registry
    paths declared (:class:`~piceli.gitops.candidates.Candidate`;
    ``docs/release_candidates.md``).
    """

    on: str
    poll: str = "1m"
    sync: Literal["on change"] = "on change"
    image: str | None = None
    delete_volumes: bool = False
    telemetry: Otlp | None = None
    builds: Sequence[str] = ("cluster",)
    host_wait: str = "30m"
    build_order: Sequence[str] = ()
    delivery: Literal["registry", "nodes"] = "registry"
    quarantine_after: int | None = 2
    quarantine_window: str = "24h"
    prebuilt: bool = False
    alarms: Alarms | None = None
    candidate: Candidate | None = None

    def __post_init__(self) -> None:
        from piceli.infra.cluster import check_controller

        check_controller(self)


@dataclass(frozen=True)
class Ui:
    """The UI installed in the cluster; ``forward`` = reachable only through ``piceli access ui``."""

    access: Literal["forward"] = "forward"
    on: str | None = None
    image: str | None = None

    def __post_init__(self) -> None:
        from piceli.infra.cluster import check_ui

        check_ui(self)


@dataclass(frozen=True)
class Cluster:
    """A cluster: its API, the credential profile that reaches it, its nodes and services."""

    name: str
    api: str
    credentials: str
    nodes: tuple[Node, ...] = ()
    storage_class: str | None = None
    registry: Registry | None = None
    controller: Controller | None = None
    ui: Ui | None = None
    #: 0.18.0: development builds on a builder node (``DevBuilds(...)``).
    dev: DevBuilds | None = None
    #: 0.19.0: how people reach every environment of this cluster that
    #: declares no ``access`` of its own (``Access(tailnet=True)``).
    access: Any = None
    #: 0.108.0: tailnet names resolve inside the cluster
    #: (``TailnetDns("10.43.0.53")``; ``piceli cluster init`` installs it).
    tailnet_dns: Any = None

    def __post_init__(self) -> None:
        from piceli.infra.cluster import as_tuple, check_cluster

        object.__setattr__(self, "nodes", as_tuple(self.nodes, "Cluster(nodes=)"))
        check_cluster(self)

    def node(self, name: str) -> Node | None:
        """The declared node ``name``, if any."""
        return next((node for node in self.nodes if node.name == name), None)

    def describe(self) -> dict[str, object]:
        """The declaration as data (``piceli.cluster.v1``); no credentials."""
        from piceli.infra.cluster import describe

        return describe(self)


@dataclass(frozen=True)
class Source:
    """A Git repository a composition builds components from (one Git Secret for all).

    :param url: The remote (``https://``, ``ssh://``, ``git@host:path`` or a
        local path in tests); never credentials in it.
    :param name: Its name in plans and status (default: the repository name
        from the URL, ``shop`` for ``…/shop.git``).
    :param records: (0.99.0) Glob patterns of repository paths that change
        no environment's run (``["config/release-signatures/**",
        "config/build-record.json"]``): a push that changes only such paths
        starts no run, and its commit counts as verified as its parent's
        (:mod:`piceli.infra.records`). ``*`` stays within one path segment,
        ``**`` spans any number. A path the composition module or a build
        reads is not a record.
    """

    url: str
    name: str | None = None
    records: Sequence[str] = ()

    def __post_init__(self) -> None:
        from piceli.gitops import GitOpsError
        from piceli.gitops.config import check_repo_url
        from piceli.infra.records import check_pattern

        try:
            object.__setattr__(self, "url", check_repo_url(self.url))
        except GitOpsError as error:
            raise CompositionError("composition-invalid", str(error)) from None
        if self.name is not None and not _LABEL.fullmatch(self.name):
            raise CompositionError(
                "composition-invalid", f"source name {self.name!r} is not a DNS label"
            )
        if not isinstance(self.records, list | tuple):
            raise CompositionError(
                "composition-invalid",
                "Source(records=) is a list of path patterns",
            )
        try:
            patterns = tuple(check_pattern(item) for item in self.records)
        except ValueError as error:
            raise CompositionError("composition-invalid", str(error)) from None
        object.__setattr__(self, "records", tuple(dict.fromkeys(patterns)))

    @property
    def key(self) -> str:
        """The source's name: ``name``, else the repository name of the URL."""
        if self.name is not None:
            return self.name
        tail = self.url.rstrip("/").rsplit("/", 1)[-1].rsplit(":", 1)[-1]
        return _slug(tail.removesuffix(".git"))


@dataclass(frozen=True)
class Component:
    """A component whose contract is the ``piceli.toml`` in its source at the environment's ref.

    :param name: The component (``[component.<name>]`` in ``piceli.toml``);
        its workload and Service are named after it.
    :param source: The :class:`Source` that holds its contract and code.
    :param settings: Overrides of the contract's ``settings`` (env vars).
    :param options: ``{"contract": {...}}`` for :meth:`image`: the contract
        of a third-party image (ports, health, volumes, settings; no build).
    """

    name: str
    source: Source | None = None
    image_ref: str | None = None
    pin: str | None = None
    options: dict[str, object] = field(default_factory=dict)
    settings: Mapping[str, str] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not isinstance(self.name, str) or not _LABEL.fullmatch(self.name):
            raise CompositionError(
                "composition-invalid",
                f"component name {self.name!r} is not a DNS label",
            )
        if (self.source is None) == (self.image_ref is None):
            raise CompositionError(
                "composition-invalid",
                f"component {self.name!r} has a source or is Component.image(...)",
            )
        if self.source is not None and not isinstance(self.source, Source):
            raise CompositionError(
                "composition-invalid", f"component {self.name!r}: source is a Source"
            )
        if self.image_ref is not None and (
            not _IMAGE_REF.fullmatch(self.image_ref)
            or not isinstance(self.pin, str)
            or not _PIN.fullmatch(self.pin)
        ):
            raise CompositionError(
                "composition-invalid",
                f"component {self.name!r}: Component.image(ref, pin='sha256:<64 hex>')",
            )
        if not isinstance(self.settings, Mapping) or not all(
            isinstance(k, str) and isinstance(v, str) for k, v in self.settings.items()
        ):
            raise CompositionError(
                "composition-invalid", f"component {self.name!r}: settings are strings"
            )

    @classmethod
    def image(
        cls,
        ref: str,
        *,
        pin: str,
        name: str | None = None,
        contract: Mapping[str, Any] | None = None,
        settings: Mapping[str, str] | None = None,
    ) -> Component:
        """A third-party image (no source): mirrored into the in-cluster registry.

        ``ref`` is the image (``redis:7.2``), ``pin`` its manifest digest; the
        controller copies ``ref@pin`` into the in-cluster registry when it
        syncs, and nodes pull it from there, never from a hosted registry.
        ``contract`` takes the ``piceli.toml`` keys of a component except
        ``build`` (``{"ports": {"redis": 6379}}``).
        """
        derived = ref.rsplit("/", 1)[-1].split(":", 1)[0]
        return cls(
            name=name or derived,
            image_ref=ref,
            pin=pin,
            options={"contract": dict(contract or {})},
            settings=dict(settings or {}),
        )

    @property
    def mirrored(self) -> str | None:
        """``ref@pin`` of a third-party image (``None`` for a built component)."""
        if self.image_ref is None:
            return None
        return f"{self.image_ref}@{self.pin}"


# Machines provisioned with OpenTofu (``piceli infra``); after Cluster, which
# a Server may name.
from piceli.infra.machines import (  # noqa: E402
    Bucket,
    DnsRecord,
    Firewall,
    Hetzner,
    Hook,
    HttpState,
    Image,
    ImageHost,
    Infomaniak,
    Infrastructure,
    LocalState,
    OpenStack,
    Porkbun,
    PrimaryIp,
    Rule,
    S3Key,
    Server,
    Ssh,
    UserData,
)

# Loaded on first use (piceli/_lazy.py): importing the facade stays cheap and
# loads no Kubernetes client.
_LAZY = {
    "Alarms": "piceli.gitops.alarms",
    "Candidate": "piceli.gitops.candidates",
    "CandidateCopy": "piceli.gitops.candidates",
    "Notify": "piceli.train.notify",
    "register_cluster": "piceli.infra.multicluster",
    "NixRelease": "piceli.infra.nix_releases",
    "Promotion": "piceli.infra.promotion",
    "Step": "piceli.gitops.candidate_steps",  # 0.99.0
    "Publish": "piceli.gitops.release_runs",  # 0.133.0
    "Release": "piceli.gitops.release_runs",  # 0.133.0
    "Provided": "piceli.infra.machines.provided",  # 0.109.0
}
__getattr__, __dir__ = lazy_exports(__name__, _LAZY, globals())

if TYPE_CHECKING:
    from piceli.gitops.alarms import Alarms
    from piceli.gitops.candidate_steps import Step
    from piceli.gitops.candidates import Candidate, CandidateCopy
    from piceli.gitops.release_runs import Publish, Release
    from piceli.infra.machines.provided import Provided
    from piceli.infra.multicluster import register_cluster
    from piceli.infra.nix_releases import NixRelease
    from piceli.infra.promotion import Promotion
    from piceli.train.notify import Notify
