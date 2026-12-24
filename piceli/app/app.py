"""The :class:`App` builder: typed declarations that render to resource intents."""

from __future__ import annotations

import json
import re
from collections.abc import Mapping, Sequence
from typing import TYPE_CHECKING, Any, ClassVar, Literal, Protocol

from pydantic import BaseModel, ConfigDict, Field, PrivateAttr

from piceli.app.access import Access, Forward
from piceli.app.environment import Environment, EnvironmentInvalid, apply_environment
from piceli.app.kinds import (
    Autoscaler,
    CronJob,
    DaemonSet,
    DisruptionBudget,
    GatewayRef,
    HttpRoute,
    Ingress,
    Job,
    Route,
    StatefulSet,
)
from piceli.app.model import (
    Config,
    Container,
    ContainerPort,
    Deployment,
    EnvValue,
    Labels,
    Mount,
    Name,
    NetworkPeer,
    NetworkPolicy,
    NetworkRule,
    PodDefaults,
    PreStop,
    Probe,
    Resources,
    Rule,
    Secret,
    Security,
    Service,
    ServiceAccount,
    ServicePort,
    TopologySpread,
    Volume,
    Workload,
)
from piceli.app.prerollout import (
    DEFAULT_TIMEOUT_SECONDS,
    PreRollout,
    UpgradeCheck,
    retained_mounts,
)
from piceli.app.resource import Resource, Scope, priority_class_value
from piceli.bundle.rules import RULES as SAFETY_RULES
from piceli.bundle.rules import SAFETY_ANNOTATION_PREFIX
from piceli.k8s.ops.content_digest import ROLL_ON_CHANGE_ANNOTATION, content_digests
from piceli.k8s.ops.discovery import (
    PUBLIC_FIELDS_ANNOTATION,
    RELEASE_NAMESPACE_ANNOTATION,
    ResourceScope,
)
from piceli.k8s.ops.expect_ready import EXPECT_READY_ANNOTATION
from piceli.k8s.ops.plan import (
    DeploymentComponent,
    DeploymentComposition,
    ResourceIntent,
)
from piceli.k8s.ops.secret_names import VERSIONED_SECRET_ANNOTATION

if TYPE_CHECKING:
    from piceli.app.identity import ClusterIdentity
    from piceli.k8s.ops.secret_versions import SecretVersionRef
    from piceli.k8s.ui_config import UiShortcut

_NAMESPACE = re.compile(r"[a-z0-9]([-a-z0-9]{0,61}[a-z0-9])?")


class NodeLike(Protocol):
    """A verified node, such as :class:`~piceli.k8s.release_spec.NodeRef`."""

    @property
    def name(self) -> str: ...


class ContextLike(Protocol):
    """What :meth:`App.composition` reads from a ``ReleaseContext``."""

    @property
    def namespace(self) -> str: ...

    @property
    def nodes(self) -> Mapping[str, NodeLike]: ...


class ComponentSource(Protocol):
    """A typed template that yields a component, such as ``NodeLocalRegistry``."""

    def component(self, namespace: str) -> DeploymentComponent: ...


Declared = (
    Config
    | Secret
    | Deployment
    | StatefulSet
    | DaemonSet
    | Job
    | CronJob
    | Service
    | NetworkPolicy
    | ServiceAccount
    | Autoscaler
    | DisruptionBudget
    | Ingress
    | HttpRoute
    | Resource
)
Handle = Declared | str


def _pointer(key: str) -> str:
    return "/data/" + key.replace("~", "~0").replace("/", "~1")


class App(BaseModel):
    """A typed application: workloads, configuration and policies in one namespace.

    Declare objects with :meth:`deployment`, :meth:`stateful_set`,
    :meth:`daemon_set`, :meth:`job`, :meth:`cron_job`, :meth:`service`,
    :meth:`config`, :meth:`secret`, :meth:`service_account`,
    :meth:`network_policy`, :meth:`autoscaler`, :meth:`disruption_budget`,
    :meth:`ingress` and :meth:`http_route`, order
    components with :meth:`depends`, and render with :meth:`composition` (from
    a release context) or :meth:`render` (from a namespace). Rendering is
    pure: it never contacts a cluster.

    :param name: Application name, a DNS label.
    :param owner: The release owner expected to manage this app. It is
        recorded for tooling and never rendered: ``piceli release`` stamps
        ``piceli.io/owner`` from ``release.toml`` at apply time.
    :param labels: Labels on every object. Defaults to
        ``{"app.kubernetes.io/part-of": name}``. Workloads add their selector
        labels on top, and every pod carries them (see :attr:`release_selector`).
    :param pod_defaults: Pod settings applied to every workload (Deployment,
        StatefulSet, DaemonSet, Job, CronJob) declared on this app (:class:`~piceli.app.model.PodDefaults`): security, an extra
        node selector, the termination grace period and token automounting.
        A workload's own typed arguments win; ``override`` still patches last.

    Components: every object belongs to a component (the unit of ordering and
    readiness in a release). A workload's default component is its own name;
    a Service, NetworkPolicy, autoscaler or disruption budget joins its
    workload's component; a config or secret defaults to its own name. A
    workload depends on the components of
    every config and secret of this app that it reads; add other edges with
    :meth:`depends`.

    Example::

        app = App("shop")
        api = app.deployment(
            "api", image=ctx.image("api"), ports=[8080],
            ready=app.probe.http("/healthz", 8080),
        )
        app.service(api, port=8080)
        composition = app.composition(ctx)
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    #: Probe factories: ``app.probe.http(...)``, ``.tcp(...)``, ``.exec(...)``.
    probe: ClassVar[type[Probe]] = Probe
    #: Access factories: ``app.access.forward(local=..., path=..., health=...)``.
    access: ClassVar[type[Access]] = Access

    name: Name
    owner: str | None = Field(default=None, min_length=1, max_length=253)
    labels: Labels | None = None
    pod_defaults: PodDefaults | None = None

    _objects: list[Declared] = PrivateAttr(default_factory=list)
    _extra: list[DeploymentComponent | ComponentSource] = PrivateAttr(
        default_factory=list
    )
    _edges: list[tuple[str, str]] = PrivateAttr(default_factory=list)
    _overrides: list[tuple[str, str, dict[str, Any]]] = PrivateAttr(
        default_factory=list
    )
    _environments: dict[str, Environment] = PrivateAttr(default_factory=dict)
    _environment: Environment | None = PrivateAttr(default=None)
    _pre_rollouts: list[PreRollout] = PrivateAttr(default_factory=list)
    _quiesce: dict[str, tuple[Any, ...]] = PrivateAttr(default_factory=dict)
    _restore_verify: dict[str, Any] = PrivateAttr(default_factory=dict)
    _safety_exceptions: list[tuple[str, str, str, str]] = PrivateAttr(
        default_factory=list
    )

    def __init__(self, name: str, /, **data: Any) -> None:
        super().__init__(name=name, **data)

    # ----------------------------------------------------------- declarations

    @property
    def object_labels(self) -> dict[str, str]:
        """Labels on every object of this app."""
        if self.labels is None:
            return {"app.kubernetes.io/part-of": self.name}
        return dict(self.labels)

    @property
    def release_selector(self) -> dict[str, str]:
        """Labels every pod of this app carries: a selector for "the whole app".

        Use it with :meth:`network_policy`, for example to let only this app's
        pods connect to each other. These are :attr:`object_labels`, so they
        are stable as long as the app ``name`` and ``labels`` are.

        :raises ValueError: when the app was declared with ``labels={}``.
        """
        labels = self.object_labels
        if not labels:
            raise ValueError(
                f"app {self.name!r} has no labels (labels={{}}), so no selector "
                "matches all its pods; declare labels= on the App"
            )
        return labels

    @property
    def objects(self) -> tuple[Declared, ...]:
        """Everything declared so far, in declaration order."""
        return tuple(self._objects)

    def _declare[T: Declared](self, item: T) -> T:
        for existing in self._objects:
            if kind_of(existing) == kind_of(item) and existing.name == item.name:
                raise ValueError(f"{kind_of(item)} {item.name!r} is already declared")
        if isinstance(item, Workload):
            item.check_defaults(self.pod_defaults)
            for existing in self._objects:
                if isinstance(existing, Workload) and existing.name == item.name:
                    raise ValueError(
                        f"{existing.label} {item.name!r} is already declared; "
                        "workloads share one name space (their pods carry "
                        "app.kubernetes.io/name: <name>)"
                    )
        forward = _forward(item)
        if forward is not None:
            ident = forward.name or item.name
            for other in self._objects:
                declared = _forward(other)
                if declared is None:
                    continue
                if (declared.name or other.name) == ident:
                    raise ValueError(f"access forward {ident!r} is already declared")
                if declared.local == forward.local:
                    raise ValueError(
                        f"access forward {ident!r}: local port {forward.local} is "
                        f"already used by {declared.name or other.name!r}"
                    )
        self._objects.append(item)
        return item

    def shortcuts(self, namespace: str | None = None) -> tuple[UiShortcut, ...]:
        """The declared access forwards as access-profile entries.

        These are the same :class:`~piceli.k8s.ui_config.UiShortcut` objects an
        access profile (TOML) declares, so ``piceli access``
        consumes them unchanged. Pure: no cluster.

        :param namespace: Pinned on every entry (``None`` leaves it to the caller).
        """
        result = []
        for item in self._objects:
            if isinstance(item, Service) and item.access is not None:
                result.append(
                    item.access.shortcut(
                        item.name,
                        f"service/{item.name}",
                        item.access_port(),
                        namespace,
                        scheme=item.access_scheme(),
                    )
                )
            elif isinstance(item, Deployment) and item.access is not None:
                result.append(
                    item.access.shortcut(
                        item.name,
                        f"deployment/{item.name}",
                        item.access_port(),
                        namespace,
                        scheme=item.access_scheme(),
                    )
                )
        return tuple(result)

    def config(
        self,
        name: str,
        data: Mapping[str, str],
        *,
        component: str | None = None,
        public: Sequence[str] = (),
    ) -> Config:
        """Declare a ConfigMap with public string values.

        ``public`` (0.113.0) lists keys whose names look sensitive but hold
        no secret, as ``data.<key>`` (``public=("data.token",)``): plans show
        them instead of redacting them, and ``piceli bundle`` accepts them.
        It renders the ``piceli.io/public-fields`` annotation. A key that
        ``data`` does not declare is refused.
        """
        return self._declare(
            Config(
                name=name,
                data=dict(data),
                component=component,
                public=(public,) if isinstance(public, str) else tuple(public),
            )
        )

    def secret(
        self,
        name: str,
        data: Mapping[str, SecretVersionRef],
        *,
        type: str = "Opaque",
        component: str | None = None,
        versioned: bool = False,
    ) -> Secret:
        """Declare a Secret whose values are opaque versions from ``ctx.secret``.

        With ``versioned=True`` the Secret is rendered as ``<name>-<hash>``,
        where the hash is a short keyed digest of its values (never the
        values): a changed value is a new, immutable Secret, every workload
        that reads ``name`` is pointed at the new name in the same apply (so
        it rolls), and an old version is deleted once nothing mounts it.
        Use it for config files that carry a secret; see
        :doc:`/secrets` ("Versioned Secrets").
        """
        return self._declare(
            Secret(
                name=name,
                data=dict(data),
                type=type,
                component=component,
                versioned=versioned,
            )
        )

    def _pod_fields(
        self,
        name: str,
        *,
        image: str,
        command: Sequence[str] | None,
        args: Sequence[str] | None,
        working_dir: str | None,
        env: Mapping[str, EnvValue] | None,
        ports: Sequence[int | ContainerPort],
        ready: Probe | None,
        live: Probe | None,
        startup: Probe | None,
        resources: Resources | None,
        volumes: Mapping[str, Volume | Mount] | None,
        pull_policy: str | None,
        container: str | None,
        sidecars: Sequence[Container],
        init: Sequence[Container],
        share_process_namespace: bool,
        node: str | None,
        service_account: ServiceAccount | str | None,
        security: Security | None,
        node_selector: Mapping[str, str] | None,
        termination_grace_seconds: int | None,
        priority_class: str | None,
        automount_token: bool | None,
        labels: Mapping[str, str] | None,
        component: str | None,
        topology_spread: TopologySpread | Sequence[TopologySpread] = (),
        pre_stop: PreStop | None = None,
    ) -> dict[str, Any]:
        """The :class:`~piceli.app.model.Workload` fields shared by every pod kind."""
        if isinstance(service_account, ServiceAccount):
            if not any(existing is service_account for existing in self._objects):
                raise ValueError(
                    f"service_account={service_account.name!r} is not declared on "
                    "this app; declare it with app.service_account(...) first"
                )
            service_account = service_account.name
        main = Container.model_validate(
            {
                "name": name if container is None else container,
                "image": image,
                "command": command,
                "args": args,
                "working_dir": working_dir,
                "env": dict(env or {}),
                "ports": tuple(ports),
                "ready": ready,
                "live": live,
                "startup": startup,
                "resources": resources,
                "volumes": dict(volumes or {}),
                "pull_policy": pull_policy,
                "pre_stop": pre_stop,
            }
        )
        return {
            "name": name,
            "containers": (main, *sidecars),
            "init_containers": tuple(init),
            "share_process_namespace": share_process_namespace,
            "node": node,
            "service_account": service_account,
            "security": security,
            "node_selector": (
                dict(node_selector) if node_selector is not None else None
            ),
            "termination_grace_seconds": termination_grace_seconds,
            "priority_class": priority_class,
            "automount_token": automount_token,
            "labels": dict(labels or {}),
            "component": component,
            "topology_spread": (
                (topology_spread,)
                if isinstance(topology_spread, TopologySpread)
                else tuple(topology_spread)
            ),
        }

    def deployment(
        self,
        name: str,
        *,
        image: str,
        command: Sequence[str] | None = None,
        args: Sequence[str] | None = None,
        working_dir: str | None = None,
        env: Mapping[str, EnvValue] | None = None,
        ports: Sequence[int | ContainerPort] = (),
        ready: Probe | None = None,
        live: Probe | None = None,
        startup: Probe | None = None,
        resources: Resources | None = None,
        volumes: Mapping[str, Volume | Mount] | None = None,
        pull_policy: str | None = None,
        container: str | None = None,
        sidecars: Sequence[Container] = (),
        init: Sequence[Container] = (),
        share_process_namespace: bool = False,
        node: str | None = None,
        service_account: ServiceAccount | str | None = None,
        security: Security | None = None,
        node_selector: Mapping[str, str] | None = None,
        termination_grace_seconds: int | None = None,
        priority_class: str | None = None,
        automount_token: bool | None = None,
        replicas: int | None = None,
        strategy: str | None = None,
        selector: Mapping[str, str] | None = None,
        labels: Mapping[str, str] | None = None,
        component: str | None = None,
        access: Forward | None = None,
        roll_on_change: bool = True,
        expect_ready: bool = True,
        topology_spread: TopologySpread | Sequence[TopologySpread] = (),
        pre_stop: PreStop | None = None,
    ) -> Deployment:
        """Declare a Deployment whose main container is named after it.

        Container arguments (``image`` … ``pull_policy``) describe the main
        container (see :class:`~piceli.app.model.Container`); ``container``
        names it when it must not be named after the Deployment. ``sidecars``
        run next to it and ``init`` containers run first. The remaining
        arguments are :class:`~piceli.app.model.Deployment` fields; ``access``
        declares a loopback forward to the pods (prefer a Service's ``access``).

        ``service_account`` is a :class:`~piceli.app.model.ServiceAccount`
        from :meth:`service_account` (its pods get a token and its
        permissions) or the name of one the app does not manage.
        ``security``, ``node_selector``, ``termination_grace_seconds`` and
        ``priority_class`` (0.106.0: ``priorityClassName``, an existing class
        or one from :meth:`priority_class`) are layered over the app's
        ``pod_defaults``.

        ``replicas`` defaults to 1; leave it unset on a Deployment that an
        :meth:`autoscaler` targets.

        ``roll_on_change`` (default ``True``): the pod template carries a
        digest of the ConfigMaps and Secrets of this app that the pods read
        (``piceli.io/configmaps-digest``, ``piceli.io/secrets-digest``), so a
        changed value rolls the pods and an unchanged one does not. Set it
        to ``False`` for a program that reloads its configuration itself.
        The same argument exists on :meth:`stateful_set` and
        :meth:`daemon_set`.

        ``expect_ready`` (default ``True``): ``False`` declares that the
        workload is not expected to become ready, for example a fault kept to
        test an alert. A release applies it but neither waits for it nor fails
        because of its pods; the plan and the result name it. Also on
        :meth:`stateful_set`, :meth:`daemon_set` and :meth:`job`.

        ``topology_spread`` (0.113.0): one
        :class:`~piceli.app.model.TopologySpread` or several, rendered as
        the pods' ``topologySpreadConstraints``; each counts this
        workload's pods (its selector labels), for example
        ``TopologySpread("kubernetes.io/hostname")`` spreads the replicas
        over nodes. Also on :meth:`stateful_set`.

        ``pre_stop`` (0.113.0): a :class:`~piceli.app.model.PreStop`, the
        main container's ``lifecycle.preStop``: ``PreStop.sleep(5)`` waits
        before the stop signal (shorter than ``termination_grace_seconds``
        when that is set), ``PreStop.exec([...])`` runs a command. Also on
        :meth:`stateful_set` and :meth:`daemon_set`; sidecars take
        ``Container(pre_stop=...)``.
        """
        fields = self._pod_fields(
            name,
            image=image,
            command=command,
            args=args,
            working_dir=working_dir,
            env=env,
            ports=ports,
            ready=ready,
            live=live,
            startup=startup,
            resources=resources,
            volumes=volumes,
            pull_policy=pull_policy,
            container=container,
            sidecars=sidecars,
            init=init,
            share_process_namespace=share_process_namespace,
            node=node,
            service_account=service_account,
            security=security,
            node_selector=node_selector,
            termination_grace_seconds=termination_grace_seconds,
            priority_class=priority_class,
            automount_token=automount_token,
            labels=labels,
            component=component,
            topology_spread=topology_spread,
            pre_stop=pre_stop,
        )
        if replicas is not None:
            fields["replicas"] = replicas
        return self._declare(
            Deployment.model_validate(
                {
                    **fields,
                    "strategy": strategy,
                    "selector": dict(selector) if selector is not None else None,
                    "access": access,
                    "roll_on_change": roll_on_change,
                    "expect_ready": expect_ready,
                }
            )
        )

    def stateful_set(
        self,
        name: str,
        *,
        image: str,
        command: Sequence[str] | None = None,
        args: Sequence[str] | None = None,
        working_dir: str | None = None,
        env: Mapping[str, EnvValue] | None = None,
        ports: Sequence[int | ContainerPort] = (),
        ready: Probe | None = None,
        live: Probe | None = None,
        startup: Probe | None = None,
        resources: Resources | None = None,
        volumes: Mapping[str, Volume | Mount] | None = None,
        pull_policy: str | None = None,
        container: str | None = None,
        sidecars: Sequence[Container] = (),
        init: Sequence[Container] = (),
        share_process_namespace: bool = False,
        node: str | None = None,
        service_account: ServiceAccount | str | None = None,
        security: Security | None = None,
        node_selector: Mapping[str, str] | None = None,
        termination_grace_seconds: int | None = None,
        priority_class: str | None = None,
        automount_token: bool | None = None,
        replicas: int | None = None,
        headless: bool = True,
        service_name: str | None = None,
        pod_management: str | None = None,
        update_strategy: str | None = None,
        min_ready_seconds: int | None = None,
        selector: Mapping[str, str] | None = None,
        labels: Mapping[str, str] | None = None,
        component: str | None = None,
        roll_on_change: bool = True,
        expect_ready: bool = True,
        topology_spread: TopologySpread | Sequence[TopologySpread] = (),
        pre_stop: PreStop | None = None,
    ) -> StatefulSet:
        """Declare a StatefulSet (and its governing headless Service).

        Pod and container arguments are those of :meth:`deployment`. Mount a
        :class:`~piceli.app.model.ClaimTemplate` in ``volumes`` to give each
        pod its own PersistentVolumeClaim (``volumeClaimTemplates``); those
        claims are never created, changed or pruned by a release.

        Governing Service: with ``headless=True`` (the default) the app also
        declares a headless Service named ``service_name`` (default: the
        StatefulSet's name) that selects the pods and exposes the main
        container's ports; ``serviceName`` points at it, so each pod is
        reachable as ``<pod>.<service>``. With ``headless=False``,
        ``service_name`` names a Service declared elsewhere (or is left unset).

        :param replicas: Pods; 1 by default. Leave it unset when an
            :meth:`autoscaler` targets the StatefulSet.
        :param pod_management: ``OrderedReady`` (default) or ``Parallel``.
        :param update_strategy: ``RollingUpdate`` (default) or ``OnDelete``.

        Example::

            db = app.stateful_set(
                "db", image=ctx.image("db"), ports=[5432], replicas=3,
                volumes={"/var/lib/db": ClaimTemplate("data", size="1Gi")},
                pod_management="Parallel",
            )
        """
        fields = self._pod_fields(
            name,
            image=image,
            command=command,
            args=args,
            working_dir=working_dir,
            env=env,
            ports=ports,
            ready=ready,
            live=live,
            startup=startup,
            resources=resources,
            volumes=volumes,
            pull_policy=pull_policy,
            container=container,
            sidecars=sidecars,
            init=init,
            share_process_namespace=share_process_namespace,
            node=node,
            service_account=service_account,
            security=security,
            node_selector=node_selector,
            termination_grace_seconds=termination_grace_seconds,
            priority_class=priority_class,
            automount_token=automount_token,
            labels=labels,
            component=component,
            topology_spread=topology_spread,
            pre_stop=pre_stop,
        )
        if replicas is not None:
            fields["replicas"] = replicas
        governing = service_name or (name if headless else None)
        item = StatefulSet.model_validate(
            {
                **fields,
                "service_name": governing,
                "pod_management": pod_management,
                "update_strategy": update_strategy,
                "min_ready_seconds": min_ready_seconds,
                "selector": dict(selector) if selector is not None else None,
                "roll_on_change": roll_on_change,
                "expect_ready": expect_ready,
            }
        )
        service = None
        if headless:
            exposed = [
                port if isinstance(port, ContainerPort) else ContainerPort(port=port)
                for port in item.containers[0].ports
            ]
            several = len(exposed) > 1
            service = Service.model_validate(
                {
                    "name": governing,
                    "selector": item.selector_labels,
                    "ports": tuple(
                        ServicePort(
                            port=port.port,
                            name=(port.name or f"port-{port.port}")
                            if several
                            else None,
                            protocol=port.protocol or "TCP",
                        )
                        for port in exposed
                    ),
                    "headless": True,
                    "component": item.component_name,
                }
            )
            for existing in self._objects:
                if isinstance(existing, Service) and existing.name == service.name:
                    raise ValueError(
                        f"Service {service.name!r} is already declared; pass "
                        "service_name= for the headless Service, or headless=False"
                    )
        self._declare(item)
        if service is not None:
            self._declare(service)
        return item

    def daemon_set(
        self,
        name: str,
        *,
        image: str,
        command: Sequence[str] | None = None,
        args: Sequence[str] | None = None,
        working_dir: str | None = None,
        env: Mapping[str, EnvValue] | None = None,
        ports: Sequence[int | ContainerPort] = (),
        ready: Probe | None = None,
        live: Probe | None = None,
        startup: Probe | None = None,
        resources: Resources | None = None,
        volumes: Mapping[str, Volume | Mount] | None = None,
        pull_policy: str | None = None,
        container: str | None = None,
        sidecars: Sequence[Container] = (),
        init: Sequence[Container] = (),
        share_process_namespace: bool = False,
        node: str | None = None,
        service_account: ServiceAccount | str | None = None,
        security: Security | None = None,
        node_selector: Mapping[str, str] | None = None,
        termination_grace_seconds: int | None = None,
        priority_class: str | None = None,
        automount_token: bool | None = None,
        update_strategy: str | None = None,
        min_ready_seconds: int | None = None,
        selector: Mapping[str, str] | None = None,
        labels: Mapping[str, str] | None = None,
        component: str | None = None,
        roll_on_change: bool = True,
        expect_ready: bool = True,
        pre_stop: PreStop | None = None,
    ) -> DaemonSet:
        """Declare a DaemonSet: one pod on every node that matches.

        Pod and container arguments are those of :meth:`deployment`;
        ``node_selector`` (and the app's ``pod_defaults.node_selector``)
        chooses the nodes, and ``node=`` pins it to one verified node.

        :param update_strategy: ``RollingUpdate`` (default) or ``OnDelete``.
        """
        fields = self._pod_fields(
            name,
            image=image,
            command=command,
            args=args,
            working_dir=working_dir,
            env=env,
            ports=ports,
            ready=ready,
            live=live,
            startup=startup,
            resources=resources,
            volumes=volumes,
            pull_policy=pull_policy,
            container=container,
            sidecars=sidecars,
            init=init,
            share_process_namespace=share_process_namespace,
            node=node,
            service_account=service_account,
            security=security,
            node_selector=node_selector,
            termination_grace_seconds=termination_grace_seconds,
            priority_class=priority_class,
            automount_token=automount_token,
            labels=labels,
            component=component,
            pre_stop=pre_stop,
        )
        return self._declare(
            DaemonSet.model_validate(
                {
                    **fields,
                    "update_strategy": update_strategy,
                    "min_ready_seconds": min_ready_seconds,
                    "selector": dict(selector) if selector is not None else None,
                    "roll_on_change": roll_on_change,
                    "expect_ready": expect_ready,
                }
            )
        )

    def job(
        self,
        name: str,
        *,
        image: str,
        command: Sequence[str] | None = None,
        args: Sequence[str] | None = None,
        working_dir: str | None = None,
        env: Mapping[str, EnvValue] | None = None,
        ports: Sequence[int | ContainerPort] = (),
        ready: Probe | None = None,
        live: Probe | None = None,
        startup: Probe | None = None,
        resources: Resources | None = None,
        volumes: Mapping[str, Volume | Mount] | None = None,
        pull_policy: str | None = None,
        container: str | None = None,
        sidecars: Sequence[Container] = (),
        init: Sequence[Container] = (),
        share_process_namespace: bool = False,
        node: str | None = None,
        service_account: ServiceAccount | str | None = None,
        security: Security | None = None,
        node_selector: Mapping[str, str] | None = None,
        termination_grace_seconds: int | None = None,
        priority_class: str | None = None,
        automount_token: bool | None = None,
        restart_policy: str = "Never",
        backoff_limit: int | None = None,
        completions: int | None = None,
        parallelism: int | None = None,
        active_deadline_seconds: int | None = None,
        ttl_seconds_after_finished: int | None = None,
        labels: Mapping[str, str] | None = None,
        component: str | None = None,
        expect_ready: bool = True,
    ) -> Job:
        """Declare a Job: pods that run to completion; a release waits for it.

        Pod and container arguments are those of :meth:`deployment` (a Job
        has no ``selector``: Kubernetes chooses it). Job arguments are
        :class:`~piceli.app.kinds.Job` fields.

        Ordering: a Job is applied after the Deployments and Services of the
        release unless something depends on it; ``app.depends(api, on=job)``
        runs the Job (to completion) before ``api``.

        Changing an existing Job's pod template or ``completions`` is refused
        at plan time (``immutable-field-changed``); name it with
        ``--replace Job/<name>`` to delete it and run the new one.

        Example::

            migrate = app.job("migrate", image=ctx.image("api"),
                              command=["migrate"], backoff_limit=2)
            app.depends(api, on=migrate)
        """
        fields = self._pod_fields(
            name,
            image=image,
            command=command,
            args=args,
            working_dir=working_dir,
            env=env,
            ports=ports,
            ready=ready,
            live=live,
            startup=startup,
            resources=resources,
            volumes=volumes,
            pull_policy=pull_policy,
            container=container,
            sidecars=sidecars,
            init=init,
            share_process_namespace=share_process_namespace,
            node=node,
            service_account=service_account,
            security=security,
            node_selector=node_selector,
            termination_grace_seconds=termination_grace_seconds,
            priority_class=priority_class,
            automount_token=automount_token,
            labels=labels,
            component=component,
        )
        return self._declare(
            Job.model_validate(
                {
                    **fields,
                    "restart_policy": restart_policy,
                    "backoff_limit": backoff_limit,
                    "completions": completions,
                    "parallelism": parallelism,
                    "active_deadline_seconds": active_deadline_seconds,
                    "ttl_seconds_after_finished": ttl_seconds_after_finished,
                    "expect_ready": expect_ready,
                }
            )
        )

    def cron_job(
        self,
        name: str,
        *,
        schedule: str,
        image: str,
        command: Sequence[str] | None = None,
        args: Sequence[str] | None = None,
        working_dir: str | None = None,
        env: Mapping[str, EnvValue] | None = None,
        ports: Sequence[int | ContainerPort] = (),
        ready: Probe | None = None,
        live: Probe | None = None,
        startup: Probe | None = None,
        resources: Resources | None = None,
        volumes: Mapping[str, Volume | Mount] | None = None,
        pull_policy: str | None = None,
        container: str | None = None,
        sidecars: Sequence[Container] = (),
        init: Sequence[Container] = (),
        share_process_namespace: bool = False,
        node: str | None = None,
        service_account: ServiceAccount | str | None = None,
        security: Security | None = None,
        node_selector: Mapping[str, str] | None = None,
        termination_grace_seconds: int | None = None,
        priority_class: str | None = None,
        automount_token: bool | None = None,
        time_zone: str | None = None,
        concurrency: str | None = None,
        suspend: bool | None = None,
        starting_deadline_seconds: int | None = None,
        successful_jobs_history: int | None = None,
        failed_jobs_history: int | None = None,
        restart_policy: str = "Never",
        backoff_limit: int | None = None,
        completions: int | None = None,
        parallelism: int | None = None,
        active_deadline_seconds: int | None = None,
        ttl_seconds_after_finished: int | None = None,
        labels: Mapping[str, str] | None = None,
        component: str | None = None,
    ) -> CronJob:
        """Declare a CronJob: a Job on a ``schedule``.

        Pod, container and Job arguments are those of :meth:`job`; schedule
        arguments are :class:`~piceli.app.kinds.CronJob` fields. The Jobs it
        creates belong to the CronJob and are never managed by a release.

        Example::

            app.cron_job("report", schedule="0 3 * * *", image=ctx.image("api"),
                         command=["report"], concurrency="Forbid")
        """
        fields = self._pod_fields(
            name,
            image=image,
            command=command,
            args=args,
            working_dir=working_dir,
            env=env,
            ports=ports,
            ready=ready,
            live=live,
            startup=startup,
            resources=resources,
            volumes=volumes,
            pull_policy=pull_policy,
            container=container,
            sidecars=sidecars,
            init=init,
            share_process_namespace=share_process_namespace,
            node=node,
            service_account=service_account,
            security=security,
            node_selector=node_selector,
            termination_grace_seconds=termination_grace_seconds,
            priority_class=priority_class,
            automount_token=automount_token,
            labels=labels,
            component=component,
        )
        return self._declare(
            CronJob.model_validate(
                {
                    **fields,
                    "schedule": schedule,
                    "time_zone": time_zone,
                    "concurrency": concurrency,
                    "suspend": suspend,
                    "starting_deadline_seconds": starting_deadline_seconds,
                    "successful_jobs_history": successful_jobs_history,
                    "failed_jobs_history": failed_jobs_history,
                    "restart_policy": restart_policy,
                    "backoff_limit": backoff_limit,
                    "completions": completions,
                    "parallelism": parallelism,
                    "active_deadline_seconds": active_deadline_seconds,
                    "ttl_seconds_after_finished": ttl_seconds_after_finished,
                }
            )
        )

    def autoscaler(
        self,
        workload: Deployment | StatefulSet,
        *,
        max_replicas: int,
        min_replicas: int = 1,
        cpu: int | None = None,
        memory: int | None = None,
        scale_down_stabilization_seconds: int | None = None,
        name: str | None = None,
    ) -> Autoscaler:
        """Scale ``workload`` with a HorizontalPodAutoscaler (``autoscaling/v2``).

        ``cpu`` and ``memory`` are target average utilizations in percent of
        the containers' requests, so every container of the workload must
        request that resource (``resources=Resources(cpu=...)``).

        Replicas rule: the HPA owns the replica count. The workload must not
        set ``replicas=`` (refused); it renders ``min_replicas`` as its
        initial size, used only when the plan creates it. Once it exists a
        plan never removes or resets the live value: it declares the live
        count while Piceli still owns the field and leaves it out once the HPA
        took it over (see ``docs/compatibility.md``).

        Named after the workload unless ``name`` is given; joins its component.

        Example::

            api = app.deployment("api", image=..., resources=Resources(cpu="100m"))
            app.autoscaler(api, min_replicas=2, max_replicas=10, cpu=70)
        """
        if not isinstance(workload, Deployment | StatefulSet):
            raise ValueError(
                "an autoscaler targets a Deployment or a StatefulSet, got "
                f"{type(workload).__name__}"
            )
        self._check_declared(workload, "autoscaler")
        if "replicas" in workload.model_fields_set:
            raise ValueError(
                f"{workload.label} {workload.name!r} sets replicas= and is "
                "autoscaled; remove replicas= (the autoscaler owns the count; "
                "use min_replicas=)"
            )
        for existing in self._objects:
            if isinstance(existing, Autoscaler) and (
                existing.target_kind,
                existing.target,
            ) == (workload.kind, workload.name):
                raise ValueError(
                    f"{workload.label} {workload.name!r} already has autoscaler "
                    f"{existing.name!r}"
                )
        for resource, value in (("cpu", cpu), ("memory", memory)):
            if value is None:
                continue
            missing = [
                item.name
                for item in workload.containers
                if getattr(item.resources, resource, None) is None
            ]
            if missing:
                raise ValueError(
                    f"autoscaler on {workload.label} {workload.name!r}: {resource} "
                    f"utilization needs a {resource} request on every container; "
                    f"missing on {missing}"
                )
        return self._declare(
            Autoscaler.model_validate(
                {
                    "name": name or workload.name,
                    "target_kind": workload.kind,
                    "target": workload.name,
                    "min_replicas": min_replicas,
                    "max_replicas": max_replicas,
                    "cpu": cpu,
                    "memory": memory,
                    "scale_down_stabilization_seconds": (
                        scale_down_stabilization_seconds
                    ),
                    "component": workload.component_name,
                }
            )
        )

    def disruption_budget(
        self,
        workload: Deployment | StatefulSet | DaemonSet,
        *,
        min_available: int | str | None = None,
        max_unavailable: int | str | None = None,
        unhealthy_pod_eviction: str | None = None,
        name: str | None = None,
    ) -> DisruptionBudget:
        """Limit voluntary disruptions of ``workload``'s pods (a PodDisruptionBudget).

        Pass exactly one of ``min_available`` and ``max_unavailable``, as a pod
        count or a percentage (``"50%"``). Named after the workload unless
        ``name`` is given; joins its component.

        Example::

            app.disruption_budget(api, max_unavailable=1)
        """
        if not isinstance(workload, Deployment | StatefulSet | DaemonSet):
            raise ValueError(
                "a disruption budget protects a Deployment, StatefulSet or "
                f"DaemonSet, got {type(workload).__name__}"
            )
        self._check_declared(workload, "disruption budget")
        return self._declare(
            DisruptionBudget.model_validate(
                {
                    "name": name or workload.name,
                    "selector": workload.selector_labels,
                    "min_available": min_available,
                    "max_unavailable": max_unavailable,
                    "unhealthy_pod_eviction": unhealthy_pod_eviction,
                    "component": workload.component_name,
                }
            )
        )

    def ingress(
        self,
        name: str,
        *,
        routes: Sequence[Route],
        hosts: Sequence[str] = (),
        class_name: str | None = None,
        tls_secret: Secret | str | None = None,
        component: str | None = None,
    ) -> Ingress:
        """Declare an Ingress (``networking.k8s.io/v1``) to Services of the app.

        :param routes: :class:`~piceli.app.kinds.Route` objects, such as
            ``Route(web_service, "/")``; every host serves every route.
        :param hosts: Host names; any host when empty.
        :param class_name: ``ingressClassName`` (the cluster default when unset).
        :param tls_secret: A TLS Secret (``app.secret(..., type="kubernetes.io/tls")``
            or a name) that covers ``hosts``.
        :param component: Defaults to the first route's Service component
            when that Service is declared on the app, else ``name``.

        Example::

            web_service = app.service(web, port=3000)
            app.ingress("shop", hosts=["shop.example.com"],
                        routes=[Route(web_service, "/")])
        """
        routes = tuple(routes)
        self._check_routes(routes)
        return self._declare(
            Ingress.model_validate(
                {
                    "name": name,
                    "routes": routes,
                    "hosts": tuple(hosts),
                    "class_name": class_name,
                    "tls_secret": (
                        tls_secret.name
                        if isinstance(tls_secret, Secret)
                        else tls_secret
                    ),
                    "component": component or self._route_component(routes, name),
                }
            )
        )

    def http_route(
        self,
        name: str,
        *,
        gateway: str | GatewayRef | Sequence[str | GatewayRef],
        routes: Sequence[Route],
        hosts: Sequence[str] = (),
        component: str | None = None,
    ) -> HttpRoute:
        """Declare a Gateway API HTTPRoute (``gateway.networking.k8s.io/v1``).

        :param gateway: The parent Gateway: a name in the release namespace,
            a :class:`~piceli.app.kinds.GatewayRef` (another namespace, a
            listener ``section``), or several.
        :param routes: :class:`~piceli.app.kinds.Route` objects; one rule each.
        :param hosts: ``hostnames``; any host when empty.
        :param component: As for :meth:`ingress`.

        The cluster needs the Gateway API CRDs; rendering does not. A release
        waits only until the HTTPRoute exists, not until a Gateway accepts it.

        Example::

            app.http_route("shop", gateway="public", hosts=["shop.example.com"],
                           routes=[Route(web_service, "/")])
        """
        routes = tuple(routes)
        self._check_routes(routes)
        parents = [gateway] if isinstance(gateway, str | GatewayRef) else list(gateway)
        return self._declare(
            HttpRoute.model_validate(
                {
                    "name": name,
                    "gateways": tuple(
                        GatewayRef(item) if isinstance(item, str) else item
                        for item in parents
                    ),
                    "routes": routes,
                    "hosts": tuple(hosts),
                    "component": component or self._route_component(routes, name),
                }
            )
        )

    def _check_declared(self, item: Declared, what: str) -> None:
        if not any(existing is item for existing in self._objects):
            raise ValueError(
                f"{what}: {type(item).__name__} {item.name!r} is not declared on "
                "this app"
            )

    def _check_routes(self, routes: Sequence[Route]) -> None:
        if not routes:
            raise ValueError("pass at least one route")
        for route in routes:
            if not isinstance(route, Route):
                raise ValueError(
                    f"routes take Route(...) objects, got {type(route).__name__}"
                )
            service = self._service(route.service)
            if service is not None and route.port not in {
                *(port.port for port in service.ports),
                *(port.name for port in service.ports if port.name),
            }:
                raise ValueError(
                    f"route to service {route.service!r}: port {route.port!r} is "
                    "not one of its ports"
                )

    def _service(self, name: str) -> Service | None:
        for item in self._objects:
            if isinstance(item, Service) and item.name == name:
                return item
        return None

    def _route_component(self, routes: Sequence[Route], default: str) -> str:
        service = self._service(routes[0].service)
        return service.component_name if service is not None else default

    def service(
        self,
        workload: Workload,
        port: int | None = None,
        *,
        target_port: int | str | None = None,
        ports: Sequence[ServicePort] | None = None,
        name: str | None = None,
        type: str | None = None,
        access: Forward | None = None,
    ) -> Service:
        """Declare a Service that selects ``workload``'s pods (any pod kind).

        Pass one ``port`` (and optionally ``target_port``) or several named
        :class:`~piceli.app.model.ServicePort` objects. The Service is named
        after the workload unless ``name`` is given. ``access`` declares how
        to reach it from a laptop (``app.access.forward(local=...)``); it adds
        nothing to the manifest.
        """
        if (port is None) == (ports is None):
            raise ValueError("pass either port= or ports=")
        if ports is None:
            ports = (ServicePort(port=port, target_port=target_port),)  # type: ignore[arg-type]
        elif target_port is not None:
            raise ValueError("target_port= only applies with port=")
        return self._declare(
            Service.model_validate(
                {
                    "name": name or workload.name,
                    "selector": workload.selector_labels,
                    "ports": tuple(ports),
                    "type": type,
                    "component": workload.component_name,
                    "access": access,
                }
            )
        )

    def service_account(
        self,
        name: str,
        *,
        rules: Sequence[Rule] = (),
        cluster_rules: Sequence[Rule] = (),
        component: str | None = None,
    ) -> ServiceAccount:
        """Declare a ServiceAccount and the permissions its pods get.

        Bind it to a workload with ``app.deployment(..., service_account=sa)``.

        :param name: ServiceAccount name; the Role and RoleBinding share it.
        :param rules: Namespaced permissions (:class:`~piceli.app.model.Rule`):
            a Role and RoleBinding in the release namespace.
        :param cluster_rules: Cluster-wide permissions: a ClusterRole and
            ClusterRoleBinding named ``<namespace>:<app>:<name>``, annotated
            ``piceli.io/namespace: <namespace>``. Only the release in that
            namespace manages them; the deployer needs cluster RBAC rights.
        :param component: Deployment component; defaults to ``name``.

        Tokens: the ServiceAccount renders
        ``automountServiceAccountToken: false``; a pod bound to it with
        ``service_account=`` renders ``true`` (unless the workload sets
        ``automount_token``), so only the pods you bind get API credentials.

        Example::

            watcher = app.service_account(
                "watcher",
                rules=[Rule(resources=["pods"], verbs=["get", "list", "watch"])],
                cluster_rules=[Rule(resources=["nodes"], verbs=["get", "list"])],
            )
            app.deployment("watcher", image=..., service_account=watcher)
        """
        return self._declare(
            ServiceAccount.model_validate(
                {
                    "name": name,
                    "rules": tuple(rules),
                    "cluster_rules": tuple(cluster_rules),
                    "component": component,
                }
            )
        )

    def network_policy(
        self,
        workload: Workload | None = None,
        *,
        selector: Mapping[str, str] | None = None,
        allow_from: Sequence[Workload] = (),
        allow_from_selector: Mapping[str, str]
        | Sequence[Mapping[str, str]]
        | None = None,
        ports: Sequence[int] = (),
        ingress: Sequence[NetworkRule] = (),
        egress: Sequence[NetworkRule | Workload] = (),
        allow_dns: bool = False,
        policy_types: Sequence[Literal["Ingress", "Egress"]] = (),
        name: str | None = None,
        component: str | None = None,
    ) -> NetworkPolicy:
        """Restrict ingress and egress of selected pods (see :class:`~piceli.app.model.NetworkPolicy`).

        Select the protected pods with ``workload`` (its selector) or with
        ``selector`` (any pod labels, such as :attr:`release_selector` for
        every pod of this app). Sources are ``allow_from`` workloads and
        ``allow_from_selector`` label sets (one mapping or several), in the
        same namespace.

        ``ingress`` adds typed rules (:class:`~piceli.app.model.NetworkRule`:
        namespace selectors, CIDRs, protocols). ``egress`` lists the allowed
        destinations: a workload of this app (all ports) or a
        :class:`~piceli.app.model.NetworkRule`. Declaring egress makes the
        policy restrict egress: everything not listed is denied, DNS
        included, so pass ``allow_dns=True`` (or add
        ``NetworkRule.dns()``) unless the pods need no name resolution.
        ``policy_types`` is explicit when given; otherwise ``Egress`` (plus
        ``Ingress`` when any ingress argument is given) follows from the
        rules. ``policy_types=("Egress",)`` with no rules denies all egress.

        Named ``<workload>-ingress`` for a workload (``-egress`` when it
        declares only egress); a ``selector`` policy needs ``name``. Its component is the workload's, else ``component``,
        else ``name``.

        Example, only this app's pods may connect to its pods::

            app.network_policy(
                selector=app.release_selector,
                allow_from_selector=app.release_selector,
                name="shop-internal",
            )
        """
        if (workload is None) == (selector is None):
            raise ValueError("pass either a workload or selector=")
        if workload is None and name is None:
            raise ValueError("a network policy with selector= needs name=")
        if allow_from_selector is None:
            peers: list[Mapping[str, str]] = []
        elif isinstance(allow_from_selector, Mapping):
            peers = [allow_from_selector]
        else:
            peers = list(allow_from_selector)
        for peer in peers:
            if not peer:
                raise ValueError(
                    "allow_from_selector needs labels; an empty selector would "
                    "allow every pod in the namespace"
                )
        pod_selector = workload.selector_labels if workload else dict(selector or {})
        egress_rules: list[NetworkRule] = []
        for item in egress:
            if isinstance(item, Workload):
                if not any(item is other for other in self._objects):
                    raise ValueError(
                        f"egress names {item.label} {item.name!r}, which is not "
                        "declared in this app"
                    )
                egress_rules.append(NetworkRule(peers=(NetworkPeer.workload(item),)))
            else:
                egress_rules.append(item)
        if allow_dns:
            egress_rules.append(NetworkRule.dns())
        has_ingress = bool(peers or allow_from or ports or ingress)
        suffix = "egress" if egress_rules and not has_ingress else "ingress"
        policy_name = name or f"{workload.name}-{suffix}"  # type: ignore[union-attr]
        return self._declare(
            NetworkPolicy.model_validate(
                {
                    "name": policy_name,
                    "pod_selector": pod_selector,
                    "allow_from": (
                        *(peer.selector_labels for peer in allow_from),
                        *(dict(peer) for peer in peers),
                    ),
                    "ports": tuple(ports),
                    "ingress": tuple(ingress),
                    "egress": tuple(egress_rules),
                    "policy_types": tuple(policy_types),
                    "component": workload.component_name
                    if workload
                    else component or policy_name,
                }
            )
        )

    def safety_exception(self, item: Declared, rule: str, *, reason: str) -> None:
        """Waive one rule of the client-bundle safety gate for one object.

        ``piceli bundle`` refuses objects that break a rule for foreign
        clusters (see ``docs/client_delivery.md``): ``non-root``,
        ``read-only-root``, ``no-privilege``, ``resources``, ``network``,
        ``rbac`` and ``node-port``. An exception renders as the annotation
        ``safety.piceli.io/allow-<rule>: <reason>`` on every object ``item``
        renders (a ServiceAccount's Roles and bindings too), so the client
        sees it in their cluster; the bundle lists it in ``bundle.json`` and
        ``INSTALL.md``.

        :param item: A declared object of this app.
        :param rule: The rule to waive.
        :param reason: Why, one line (at most 200 characters), shown to the client.
        :raises ValueError: an undeclared object, an unknown rule or no reason.
        """
        if not any(item is other for other in self._objects):
            raise ValueError(
                f"{kind_of(item)} {item.name!r} is not declared on this app"
            )
        if rule not in SAFETY_RULES:
            raise ValueError(
                f"unknown safety rule {rule!r}; rules: {sorted(SAFETY_RULES)}"
            )
        if (
            not isinstance(reason, str)
            or not reason.strip()
            or len(reason) > 200
            or not reason.isprintable()
        ):
            raise ValueError("reason must be one printable line of 1-200 characters")
        key = (kind_of(item), item.name, rule)
        self._safety_exceptions = [
            entry for entry in self._safety_exceptions if entry[:3] != key
        ]
        self._safety_exceptions.append((*key, reason.strip()))

    def cluster_identity(
        self,
        *,
        image: str,
        name: str = "cluster-identity",
        directory: str = "/run/cluster-identity",
        command: Sequence[str] | None = None,
        resources: Resources | None = None,
    ) -> ClusterIdentity:
        """Read the cluster's identity (the ``kube-system`` namespace UID) at runtime.

        Declares a ServiceAccount ``name`` whose only permission is ``get`` on
        the namespace ``kube-system``, and returns a
        :class:`~piceli.app.identity.ClusterIdentity`: the init container
        that writes the UID to ``<directory>/uid``, the memory volume to mount,
        the service account and the egress rule to the API server. Wire them
        into the workload that needs the identity (see the class example).
        Nothing is a constant of one cluster, so the same bundle works in
        every cluster.

        :param image: Image of the init container: one with ``sh`` and
            ``curl`` (or BusyBox ``wget``), usually the workload's own.
        :param command: Your own program instead of the shell script; it
            must write the UID to ``$IDENTITY_FILE``.
        """
        from piceli.app.identity import ClusterIdentity, identity_rule, init_container
        from piceli.app.identity import identity_volume as volume

        account = self.service_account(name, cluster_rules=[identity_rule()])
        shared = volume()
        return ClusterIdentity(
            service_account=account,
            init=init_container(
                image=image,
                directory=directory,
                command=command,
                resources=resources,
                volume=shared,
            ),
            volumes={directory: shared},
            file=f"{directory.rstrip('/')}/uid",
        )

    def resource(
        self,
        api_version: str,
        kind: str,
        name: str,
        spec: BaseModel | Mapping[str, Any] | None = None,
        *,
        fields: Mapping[str, Any] | None = None,
        scope: Scope | None = None,
        public: Sequence[str] = (),
        labels: Mapping[str, str] | None = None,
        annotations: Mapping[str, str] | None = None,
        component: str | None = None,
    ) -> Resource:
        """Declare one object of any kind, custom resources included.

        ``spec`` is a pydantic model (for a custom resource, one generated by
        ``piceli codegen crd``; it was validated when built) or a JSON
        mapping. See :class:`~piceli.app.resource.Resource` for ``fields``,
        ``scope``, ``public`` and the ownership rules of cluster-scoped
        objects, and ``docs/crds.md``.

        Example::

            from my_crds.certificate import API_VERSION, KIND, CertificateSpec

            app.resource(API_VERSION, KIND, "shop-tls", CertificateSpec(
                secret_name="shop-tls", dns_names=["shop.example.com"],
                issuer_ref={"name": "letsencrypt", "kind": "ClusterIssuer"},
            ))
        """
        return self._declare(
            Resource.model_validate(
                {
                    "api_version": api_version,
                    "kind": kind,
                    "name": name,
                    "spec": spec,
                    "fields": dict(fields or {}),
                    "scope": scope,
                    "public": tuple(public),
                    "labels": dict(labels or {}),
                    "annotations": dict(annotations or {}),
                    "component": component,
                }
            )
        )

    def priority_class(
        self,
        name: str,
        value: int,
        *,
        description: str | None = None,
        preemption_policy: Literal["PreemptLowerPriority", "Never"] | None = None,
        labels: Mapping[str, str] | None = None,
        component: str | None = None,
    ) -> Resource:
        """Declare a PriorityClass (0.106.0), for pods to name in
        ``priority_class=``.

        It is a cluster-scoped :class:`~piceli.app.resource.Resource` (it
        follows the ownership rules of the app's ClusterRoles). ``value``
        must stay below 1,000,000,000: Kubernetes keeps that range for its
        system classes, so a user class never outranks them. The class is
        never the cluster's default (``globalDefault`` stays false).

        :raises ValueError: a ``value`` that is not an integer from
            -2147483648 up to 999999999.

        Example::

            high = app.priority_class("shop-high", 1_000_000)
            app.deployment("api", image=IMAGE, priority_class=high.name)
        """
        fields: dict[str, Any] = {
            "value": priority_class_value(value, f"priority class {name!r}")
        }
        if description is not None:
            fields["description"] = description
        if preemption_policy is not None:
            fields["preemptionPolicy"] = preemption_policy
        return self.resource(
            "scheduling.k8s.io/v1",
            "PriorityClass",
            name,
            fields=fields,
            scope="cluster",
            labels=labels,
            component=component,
        )

    # ---------------------------------------------------------- environments

    def environment(
        self, environment: str | Environment, /, **overrides: Any
    ) -> Environment:
        """Declare an environment: typed overrides of this app's objects.

        Pass a name and the overrides (see
        :class:`~piceli.app.environment.Environment`), or an ``Environment``.
        Declare environments after the objects they change: every key is
        checked against the declared objects now, so a typo fails here.

        :raises ValueError: on a duplicate name or an override that names no
            suitable object (``EnvironmentInvalid``).
        """
        if isinstance(environment, Environment):
            if overrides:
                raise ValueError("pass an Environment or a name with overrides")
            env = environment
        else:
            env = Environment(environment, **overrides)
        if env.name in self._environments:
            raise ValueError(f"environment {env.name!r} is already declared")
        apply_environment(self, env)
        self._environments[env.name] = env
        return env

    @property
    def environments(self) -> tuple[Environment, ...]:
        """The declared environments, in declaration order."""
        return tuple(self._environments.values())

    @property
    def selected_environment(self) -> Environment | None:
        """The environment this app was derived for (``for_environment``)."""
        return self._environment

    def for_environment(self, name: str | Environment) -> App:
        """A new app with the environment's overrides applied.

        This app is not changed. ``name`` is a declared environment or an
        ``Environment`` (applied even when not declared).

        :raises EnvironmentInvalid: ``environment-unknown`` for an undeclared
            name; ``environment-invalid`` when an override does not apply.
        """
        if self._environment is not None:
            raise EnvironmentInvalid(
                f"this app is already environment {self._environment.name!r}; "
                "derive other environments from the declaring app"
            )
        if isinstance(name, Environment):
            env = name
        elif name in self._environments:
            env = self._environments[name]
        else:
            raise EnvironmentInvalid(
                f"app {self.name!r} declares no environment {name!r}; declared: "
                f"{sorted(self._environments) or 'none'}",
                "environment-unknown",
            )
        objects = apply_environment(self, env)
        derived = self.model_copy()
        disabled = {key for key, on in env.enabled.items() if not on}
        derived._objects = []
        derived._extra = [
            item
            for item in self._extra
            if not (isinstance(item, DeploymentComponent) and item.name in disabled)
        ]
        derived._edges = [
            (source, target)
            for source, target in self._edges
            if source not in disabled and target not in disabled
        ]
        kept = {(kind_of(item), item.name) for item in objects}
        derived._overrides = [
            item for item in self._overrides if (item[0], item[1]) in kept
        ]
        derived._pre_rollouts = [
            item
            for item in self._pre_rollouts
            if any(
                isinstance(other, Workload) and other.name == item.workload
                for other in objects
            )
        ]
        derived._environments = dict(self._environments)
        derived._environment = env
        derived._quiesce = dict(self._quiesce)
        derived._restore_verify = dict(self._restore_verify)
        derived._safety_exceptions = [
            item for item in self._safety_exceptions if (item[0], item[1]) in kept
        ]
        for item in objects:
            derived._declare(item)
        return derived

    def added_components(self) -> set[str]:
        """Names of the ``DeploymentComponent`` objects included with :meth:`add`."""
        return {
            item.name for item in self._extra if isinstance(item, DeploymentComponent)
        }

    def override(self, item: Declared, patch: Mapping[str, Any]) -> None:
        """Set fields of ``item``'s rendered manifest that the typed model lacks.

        The escape hatch for fields with no typed argument yet (tolerations,
        an annotation, a list the model orders differently). ``patch`` is
        merged into the manifest when the app is rendered, after the typed
        fields and the app's ``pod_defaults``, in call order:

        * a mapping merges key by key, and ``None`` removes a key;
        * a list of objects that all have a unique ``name`` (containers, env,
          volumes, ports) merges item by item on ``name``; items with a new
          name are appended;
        * any other value, including any other list, replaces the rendered one.

        ``piceli import`` writes one ``override`` per imported object that has
        untyped fields, with a comment naming each field.

        Invariants: the object's identity (``apiVersion``, ``kind``,
        ``metadata.name``, ``metadata.namespace``) cannot be overridden, and a
        Secret's ``data`` and ``stringData`` cannot be overridden (secret
        values never appear in the model).

        For a ServiceAccount, the patch applies to the ServiceAccount object
        (its Role and binding objects follow from its rules).

        Example::

            app.override(api, {"spec": {"template": {"spec": {
                "tolerations": [{"key": "dedicated", "operator": "Exists"}],
            }}}})
        """
        if not any(existing is item for existing in self._objects):
            raise ValueError(
                f"override() takes an object declared on this app, got "
                f"{type(item).__name__} {getattr(item, 'name', '?')!r}"
            )
        _check_override(item, patch)
        self._overrides.append(
            (kind_of(item), item.name, json.loads(json.dumps(dict(patch))))
        )

    def add(self, component: DeploymentComponent | ComponentSource) -> None:
        """Include a component built elsewhere.

        Accepts a ``DeploymentComponent`` or a template with a
        ``component(namespace)`` method, such as
        :class:`~piceli.k8s.templates.NodeLocalRegistry`; the namespace is
        supplied at render time.
        """
        self._extra.append(component)

    def depends(self, dependent: Handle, *, on: Handle | Sequence[Handle]) -> None:
        """Make ``dependent``'s component wait for the components in ``on``.

        Arguments are declared objects or component names.
        """
        targets = [on] if isinstance(on, str | BaseModel) else list(on)
        source = _component(dependent)
        for target in targets:
            name = _component(target)
            if name == source:
                raise ValueError(f"component {source!r} cannot depend on itself")
            self._edges.append((source, name))

    def pre_rollout(
        self,
        workload: Workload,
        command: Sequence[str] | None = None,
        *,
        timeout_seconds: int = DEFAULT_TIMEOUT_SECONDS,
        upgrade: UpgradeCheck | None = None,
    ) -> PreRollout:
        """Declare what ``piceli deploy`` verifies before ``workload`` changes.

        Before the workload's pods change, Piceli runs a Job with the **new**
        image and the workload's real pod settings: environment (including
        Secret and ConfigMap references), Secret and ConfigMap mounts, security
        context, service account, resources and node selector. The check
        command runs as the container's entrypoint; the release proceeds only
        if it exits 0. Probes, ports, sidecars and init containers are not
        copied, and the Job's pod carries none of the workload's selector
        labels (no Service or NetworkPolicy selects it). Volumes that hold
        data (claims) are replaced by empty directories for ``command``: it
        checks configuration, never the retained data.

        With ``upgrade``, a second Job mounts the workload's retained claims
        read-only at their paths (see :class:`~piceli.app.prerollout.UpgradeCheck`).

        Declaring a check renders no object, so it never changes the plan
        hash of a release; the deploy plan shows it under the ``prerollout``
        stage. ``Job`` and ``CronJob`` cannot have one.

        :param workload: A Deployment, StatefulSet or DaemonSet of this app.
        :param command: argv to run in the new image; ``None`` when only
            ``upgrade`` is declared.
        :param timeout_seconds: Longest the check Job may take (10 to 3600).
        :param upgrade: Optional read-only check of the retained volumes.
        :raises ValueError: for a workload of another kind or another app, a
            second declaration for the same workload, no check at all, or an
            ``upgrade`` that names a path that is not a retained claim mount.

        Example::

            db = app.stateful_set(
                "db", image=ctx.image("db"),
                volumes={"/var/lib/db": ClaimTemplate("data", size="1Gi")},
            )
            app.pre_rollout(
                db, ["db", "check-config"],
                upgrade=UpgradeCheck(["db", "verify", "/var/lib/db"]),
            )
        """
        if not any(existing is workload for existing in self._objects):
            raise ValueError(
                "pre_rollout() takes a workload declared on this app, got "
                f"{type(workload).__name__} {getattr(workload, 'name', '?')!r}"
            )
        if not isinstance(workload, Deployment | StatefulSet | DaemonSet):
            raise ValueError(
                f"{workload.label} {workload.name!r} cannot have a pre-rollout "
                "check: only a Deployment, StatefulSet or DaemonSet does"
            )
        if any(item.workload == workload.name for item in self._pre_rollouts):
            raise ValueError(
                f"{workload.label} {workload.name!r} already has a pre-rollout check"
            )
        if command is None and upgrade is None:
            raise ValueError("pre_rollout() needs a command, an upgrade check or both")
        item = PreRollout.model_validate(
            {
                "workload": workload.name,
                "command": command,
                "timeout_seconds": timeout_seconds,
                "upgrade": upgrade,
            }
        )
        if upgrade is not None:
            retained = retained_mounts(workload)
            if not retained:
                raise ValueError(
                    f"{workload.label} {workload.name!r} mounts no retained claim "
                    "(ClaimTemplate or ExistingClaim), so an upgrade check has "
                    "nothing to open"
                )
            unknown = sorted(set(upgrade.volumes) - set(retained))
            if unknown:
                raise ValueError(
                    f"upgrade check volumes {unknown} are not retained claim mounts "
                    f"of {workload.name!r}; they are {sorted(retained)}"
                )
        self._pre_rollouts.append(item)
        return item

    @property
    def pre_rollouts(self) -> tuple[PreRollout, ...]:
        """The declared pre-rollout checks, in declaration order."""
        return tuple(self._pre_rollouts)

    def quiesce(self, workload: Workload, *hooks: Any) -> None:
        """Declare how ``workload`` makes its data complete before a restore point.

        When a pipeline with ``restore_points=`` takes a restore point of a
        claim this Deployment or StatefulSet writes, each hook
        (:class:`~piceli.restore.Quiesce`) runs in every pod of the workload,
        in order, before the writers are scaled to zero. Without hooks the
        writers are only stopped. Hooks are part of the deploy plan's hash.

        Example::

            from piceli.restore import Quiesce
            app.quiesce(cache, Quiesce.exec(["redis-cli", "SAVE"]))
        """
        from piceli.restore.model import Quiesce

        if not any(existing is workload for existing in self._objects):
            raise ValueError(
                "quiesce() takes a workload declared on this app, got "
                f"{type(workload).__name__} {getattr(workload, 'name', '?')!r}"
            )
        kind = kind_of(workload)
        if kind not in {"Deployment", "StatefulSet"}:
            raise ValueError(
                f"quiesce() takes a Deployment or StatefulSet, got {kind} "
                f"{workload.name!r}"
            )
        if not hooks or not all(isinstance(hook, Quiesce) for hook in hooks):
            raise ValueError("quiesce() takes one or more Quiesce hooks")
        key = f"{kind}/{workload.name}"
        self._quiesce[key] = (*self._quiesce.get(key, ()), *hooks)

    def quiesce_hooks(self) -> dict[str, list[dict[str, Any]]]:
        """Declared quiesce hooks per ``Kind/name``, described (JSON-safe)."""
        return {
            key: [hook.describe() for hook in hooks]
            for key, hooks in sorted(self._quiesce.items())
        }

    def restore_verify(self, workload: Workload, verify: Any) -> None:
        """Declare how a restored copy of ``workload``'s claims is checked.

        ``piceli restore --to-new-claim`` restores a restore point into
        scratch claims (never the live ones), then runs ``verify``
        (:class:`~piceli.restore.RestoreVerify`) in a Job with the workload's
        current image and pod settings, the scratch copies mounted read-only
        at the workload's mount paths. It renders no object and never changes
        a release's plan hash.

        :raises ValueError: for a workload of another app or kind, a second
            declaration, or a workload that mounts no retained claim.

        Example::

            from piceli.restore import RestoreVerify
            app.restore_verify(db, RestoreVerify(["db", "verify", "/var/lib/db"]))
        """
        from piceli.restore.model import RestoreVerify

        if not any(existing is workload for existing in self._objects):
            raise ValueError(
                "restore_verify() takes a workload declared on this app, got "
                f"{type(workload).__name__} {getattr(workload, 'name', '?')!r}"
            )
        kind = kind_of(workload)
        if kind not in {"Deployment", "StatefulSet"}:
            raise ValueError(
                f"restore_verify() takes a Deployment or StatefulSet, got {kind} "
                f"{workload.name!r}"
            )
        if not isinstance(verify, RestoreVerify):
            raise ValueError("restore_verify() takes a RestoreVerify")
        if not retained_mounts(workload):
            raise ValueError(
                f"{kind} {workload.name!r} mounts no retained claim "
                "(ClaimTemplate or ExistingClaim), so there is nothing to verify"
            )
        key = f"{kind}/{workload.name}"
        if key in self._restore_verify:
            raise ValueError(f"{key} already has a restore verify command")
        self._restore_verify[key] = verify

    def restore_verifies(self) -> dict[str, dict[str, Any]]:
        """Declared restore verify commands per ``Kind/name``, described."""
        return {
            key: verify.describe()
            for key, verify in sorted(self._restore_verify.items())
        }

    def claim_growth(self) -> dict[str, list[dict[str, Any]]]:
        """Declared claim growth and moves per ``Kind/name`` (JSON-safe).

        One entry per ``ExistingClaim`` with ``size=`` (``claim``, ``size``
        and, for a move, ``migrate_from``, ``storage_class``) and per
        ``ClaimTemplate`` with ``migrate_from=`` (``template``,
        ``migrate_from``). Carried out by a deploy's ``backup`` stage; empty
        for an app that declares none.
        """
        found: dict[str, list[dict[str, Any]]] = {}
        for item in self._objects:
            kind = kind_of(item)
            if kind not in {"Deployment", "StatefulSet"}:
                continue
            entries: dict[str, dict[str, Any]] = {}
            for container in getattr(item, "containers", ()):
                for mount in container.volumes.values():
                    volume = getattr(mount, "volume", mount)
                    growth = getattr(volume, "growth", None)
                    value = growth() if callable(growth) else None
                    if value is not None:
                        entries[json.dumps(value, sort_keys=True)] = value
            if entries:
                found[f"{kind}/{item.name}"] = [entries[key] for key in sorted(entries)]
        return dict(sorted(found.items()))

    # --------------------------------------------------------------- render

    def composition(self, ctx: ContextLike) -> DeploymentComposition:
        """Render for a release: the namespace and verified nodes come from ``ctx``.

        A release composition function can simply ``return app.composition(ctx)``.
        """
        return self.render(ctx.namespace, nodes=ctx.nodes)

    def __call__(self, ctx: ContextLike) -> DeploymentComposition:
        return self.composition(ctx)

    def render(
        self, namespace: str, *, nodes: Mapping[str, NodeLike] | None = None
    ) -> DeploymentComposition:
        """Render every declaration to ``ResourceIntent`` objects.

        :param namespace: Target namespace of every object.
        :param nodes: Verified nodes by alias, for ``node=`` pinning.
        :raises ValueError: on an unknown node alias, an unknown component in
            :meth:`depends`, or a managed claim that an ``ExistingClaim`` mounts.
        """
        if not _NAMESPACE.fullmatch(namespace or ""):
            raise ValueError(f"invalid namespace: {namespace!r}")
        nodes = {} if nodes is None else nodes
        labels = self.object_labels
        owners = {
            (kind, item.name): item.component_name
            for item in self._objects
            for kind, cls in (
                ("ConfigMap", Config),
                ("Secret", Secret),
                ("ServiceAccount", ServiceAccount),
            )
            if isinstance(item, cls)
        }
        resources: dict[str, list[ResourceIntent]] = {}
        edges: dict[str, set[str]] = {}
        claims: set[str] = set()
        for item in self._objects:
            component = item.component_name
            resources.setdefault(component, []).extend(
                self._intents(item, namespace, labels, nodes)
            )
            if isinstance(item, Workload):
                claims |= item.existing_claims()
                for ref in item.references():
                    owner = owners.get(ref)
                    if owner is not None and owner != component:
                        edges.setdefault(component, set()).add(owner)
        for source, target in self._edges:
            edges.setdefault(source, set()).add(target)
        components = [
            DeploymentComponent(name, tuple(items), tuple(edges.get(name, ())))
            for name, items in resources.items()
        ]
        for extra in self._extra:
            built = (
                extra
                if isinstance(extra, DeploymentComponent)
                else extra.component(namespace)
            )
            if built.name in resources:
                raise ValueError(f"component {built.name!r} is both declared and added")
            components.append(
                DeploymentComponent(
                    built.name,
                    built.resources,
                    (*built.dependencies, *edges.get(built.name, ())),
                )
            )
        known = {component.name for component in components}
        unknown = sorted({name for pair in self._edges for name in pair} - known)
        if unknown:
            raise ValueError(
                f"depends() names unknown components {unknown}; known: {sorted(known)}"
            )
        for component in components:
            for resource in component.resources:
                if (
                    resource.ref.kind == "PersistentVolumeClaim"
                    and resource.ref.name in claims
                ):
                    raise ValueError(
                        f"PersistentVolumeClaim {resource.ref.name!r} is mounted as "
                        "an ExistingClaim and must never be managed by the release; "
                        "remove it from the composition"
                    )
        return content_digests(DeploymentComposition(tuple(components)))

    def _intents(
        self,
        item: Declared,
        namespace: str,
        labels: Mapping[str, str],
        nodes: Mapping[str, NodeLike],
    ) -> list[ResourceIntent]:
        metadata: dict[str, Any] = {"name": item.name, "namespace": namespace}
        if labels:
            metadata["labels"] = dict(labels)
        manifest: dict[str, Any]
        extra: list[dict[str, Any]] = []
        if isinstance(item, Config):
            manifest = {
                "apiVersion": "v1",
                "kind": "ConfigMap",
                "metadata": metadata,
                "data": dict(item.data),
            }
            if item.public:
                manifest["metadata"] = {
                    **metadata,
                    "annotations": {
                        PUBLIC_FIELDS_ANNOTATION: ",".join(sorted(set(item.public)))
                    },
                }
        elif isinstance(item, Secret):
            manifest = {
                "apiVersion": "v1",
                "kind": "Secret",
                "metadata": metadata,
                "type": item.type,
                "data": dict.fromkeys(item.data, "<private>"),
            }
            if item.versioned:
                # Renamed ``<name>-<hash>`` by ``content_digests``; a new
                # value is always a new object, never a rewrite.
                manifest["metadata"] = {
                    **metadata,
                    "annotations": {
                        **(metadata.get("annotations") or {}),
                        VERSIONED_SECRET_ANNOTATION: item.name,
                    },
                }
                manifest["immutable"] = True
        elif isinstance(item, Workload):
            node_name = None
            if item.node is not None:
                if item.node not in nodes:
                    raise ValueError(
                        f"{item.label} {item.name!r} is pinned to node "
                        f"{item.node!r}, which the target does not declare; "
                        f"verified nodes: {sorted(nodes)}"
                    )
                node_name = nodes[item.node].name
            manifest = item.manifest(
                namespace,
                labels,
                node_name,
                self.pod_defaults,
                self._automount(item),
                scaled=next(
                    (
                        other.min_replicas
                        for other in self._objects
                        if isinstance(other, Autoscaler)
                        and (other.target_kind, other.target) == (item.kind, item.name)
                    ),
                    None,
                ),
            )
        elif isinstance(item, ServiceAccount):
            manifest, *extra = item.manifests(
                namespace, self.name, labels, RELEASE_NAMESPACE_ANNOTATION
            )
        elif isinstance(item, Resource):
            manifest = item.manifest(namespace, labels, RELEASE_NAMESPACE_ANNOTATION)
        else:
            manifest = item.manifest(namespace, labels)
        kind = kind_of(item)
        for target_kind, name, patch in self._overrides:
            if (target_kind, name) == (kind, item.name):
                manifest = merge_override(manifest, patch)
        exceptions = {
            f"{SAFETY_ANNOTATION_PREFIX}{rule}": reason
            for target_kind, name, rule, reason in self._safety_exceptions
            if (target_kind, name) == (kind, item.name)
        }
        if isinstance(item, Workload) and not item.roll_on_change:
            # After the overrides: an override cannot turn the opt-out off.
            exceptions[ROLL_ON_CHANGE_ANNOTATION] = "false"
        if isinstance(item, Workload) and not item.expect_ready:
            exceptions[EXPECT_READY_ANNOTATION] = "false"
        if exceptions:
            manifest, *extra = (
                merge_override(value, {"metadata": {"annotations": exceptions}})
                for value in (manifest, *extra)
            )
        intent = ResourceIntent.from_manifest(
            manifest,
            scope=ResourceScope.CLUSTER
            if isinstance(item, Resource) and item.cluster_scoped
            else None,
        )
        if isinstance(item, Secret):
            for key, reference in item.data.items():
                intent = intent.with_secret(_pointer(key), reference)
        return [intent, *(ResourceIntent.from_manifest(value) for value in extra)]

    def _automount(self, item: Workload) -> bool | None:
        """Token automounting when the workload sets none (see ``service_account``)."""
        if item.service_account is not None and any(
            isinstance(other, ServiceAccount) and other.name == item.service_account
            for other in self._objects
        ):
            return True
        return self.pod_defaults.automount_token if self.pod_defaults else None


_KINDS: dict[type, str] = {
    Config: "ConfigMap",
    Secret: "Secret",
    Deployment: "Deployment",
    StatefulSet: "StatefulSet",
    DaemonSet: "DaemonSet",
    Job: "Job",
    CronJob: "CronJob",
    Autoscaler: "HorizontalPodAutoscaler",
    DisruptionBudget: "PodDisruptionBudget",
    Ingress: "Ingress",
    HttpRoute: "HTTPRoute",
    Service: "Service",
    NetworkPolicy: "NetworkPolicy",
    ServiceAccount: "ServiceAccount",
}


def kind_of(item: Any) -> str:
    """The Kubernetes kind a declared object renders as."""
    if isinstance(item, Resource):
        return item.kind
    return _KINDS.get(type(item), type(item).__name__)


def _check_override(item: Declared, patch: Mapping[str, Any]) -> None:
    if not isinstance(patch, Mapping):
        raise ValueError("an override patch must be a mapping")
    json.dumps(dict(patch), allow_nan=False)  # plain JSON values only
    for key in ("apiVersion", "kind"):
        if key in patch:
            raise ValueError(f"an override cannot change {key}")
    metadata = patch.get("metadata")
    if metadata is not None:
        if not isinstance(metadata, Mapping):
            raise ValueError("an override's metadata must be a mapping")
        for key in ("name", "namespace"):
            if key in metadata:
                raise ValueError(f"an override cannot change metadata.{key}")
    if isinstance(item, Secret) and ({"data", "stringData"} & set(patch)):
        raise ValueError(
            "an override cannot set Secret data; secret values come from "
            "ctx.secret(...) in app.secret(...)"
        )


def _named_items(value: Any) -> list[str] | None:
    """The item names when ``value`` is a list of uniquely named objects."""
    if not isinstance(value, list):
        return None
    names = [item.get("name") if isinstance(item, dict) else None for item in value]
    if any(not isinstance(name, str) for name in names) or len(set(names)) != len(
        names
    ):
        return None
    return names  # type: ignore[return-value]


def merge_override(base: Any, patch: Any) -> Any:
    """Merge an :meth:`App.override` patch into ``base`` (see its rules).

    Pure: returns a new value and never changes ``base`` or ``patch``.
    """
    if isinstance(patch, Mapping):
        result = dict(base) if isinstance(base, Mapping) else {}
        for key, value in patch.items():
            if value is None:
                result.pop(key, None)
            else:
                result[key] = merge_override(result.get(key), value)
        return result
    if _named_items(base) is not None and _named_items(patch) is not None:
        merged = [dict(item) for item in base]
        index = {item["name"]: position for position, item in enumerate(merged)}
        for item in patch:
            position = index.get(item["name"])
            if position is None:
                merged.append(merge_override({}, item))
            else:
                merged[position] = merge_override(merged[position], item)
        return merged
    return json.loads(json.dumps(patch))


def _forward(item: Declared) -> Forward | None:
    if isinstance(item, Service | Deployment):
        return item.access
    return None


def _component(value: Handle) -> str:
    if isinstance(value, str):
        return value
    return value.component_name
