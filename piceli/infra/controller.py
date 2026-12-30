"""The GitOps controller of a composition: many sources, change-aware builds.

``piceli gitops enable infra.py`` installs Piceli's controller with a
composition config (:class:`CompositionConfig`); ``piceli gitops run`` then
runs :class:`CompositionController`. One poll:

1. ``git ls-remote`` every source (one Git Secret for all); a source that
   fails is recorded and keeps its last refs.
2. Handle requests: ``approve`` a pending plan hash, ``promote`` a commit
   to an environment that follows ``Promote()`` for that source, ``sync``
   an environment now (``--component``: rebuild that component).
3. For every environment (and every branch of the branch rule) resolve its
   ``follow`` mapping to one commit per source: the **revision**
   ``{source: sha}``. It is wanted again when a followed branch moved (the
   first sight too), a new matching tag appeared after the first poll (the
   baseline), on a promotion or a sync request. A branch environment whose
   branch is gone from every ``"{branch}"`` source is torn down.
4. Deploy, one environment at a time: read each component's contract at
   its source's commit, refuse unmet needs, compute each component's source
   digest, build only the components whose digest has no image yet (and
   mirror third-party images once), render the environment and ``env_up``
   it: components whose image did not change apply as no-op.

A composition with pipeline environments (``Environment(pipeline=...)``)
is followed in its own repository too (``CompositionConfig(repo=...)``): each
poll resolves the repository's branch, imports the module at that commit when
it moved (:class:`~piceli.infra.pipelines.CompositionRepo`), and every
environment's revision includes that commit, so a change there re-renders
every environment. A pipeline environment builds its pipeline's host specs,
change-aware per output image (:mod:`piceli.infra.pipelines`).

Status (``piceli.gitops-status.v1``, additive): ``sources.<name>`` (url, the
followed refs, last poll), ``envs.<env>.revision`` and
``envs.<env>.components.<name>`` (source, commit, digest, state, health; an
output image of a pipeline environment is a component).

A named environment can be **stopped** (0.14.7): declared with
``Environment(stopped=True)`` or requested with ``piceli env stop ENV``
(``piceli env start ENV`` ends it). While stopped its workloads run no
replicas (claims and objects kept) and it is neither planned nor deployed:
its record is ``state: stopped`` with ``reason`` ``declared`` or
``requested``. **The declaration wins**: a start request of a declared stop
is refused (``gitops-env-stop-declared``); a requested stop lasts until
``env start``, also after a declared stop is removed. Starting scales the
workloads back and deploys the current revision when it moved meanwhile.

**Several clusters** (0.15, :mod:`piceli.infra.multicluster`): an
environment with ``clusters=[Placement(...)]`` has one record per cluster
(``<env>@<cluster>``), deployed through that cluster's ports
(``ports.for_cluster``), its images copied into its own registry
(``ports.fill_registry``). Each poll probes the other clusters
(``ports.probe_cluster``): an unreachable one is retried when it answers,
never failed. A ``Rollout`` holds a later wave until the earlier ones run
the revision healthy (``rollout-waiting``), or for good when one failed it
(``held``, ``rollout-stopped``). The status keeps one entry per environment
with ``clusters.<cluster>``; a placement removed is torn down there.

After every deploy step the record keeps ``checks``: the outcome of the last
checks a run of it executed (passed or failed, each check's name and code,
when, the trigger and the run), also after a rollout.

Importing this module is side-effect free.
"""

from __future__ import annotations

import dataclasses
import fnmatch
import functools
import hashlib
import json
import re
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Protocol, cast

from piceli.envs.model import (
    BRANCH,
    Branch,
    BranchEnvironments,
    Environment,
    Promote,
    Tag,
)
from piceli.gitops import GitOpsError, history
from piceli.gitops.alarms import status_view
from piceli.gitops.config import (
    DEFAULT_NAMESPACE,
    MAX_POLL_SECONDS,
    MIN_POLL_SECONDS,
    backoff,
)
from piceli.gitops.controller import (
    CHECK_DETAIL_CHARS,
    ROLLED_BACK,
    _iso,
    _seconds,
    _version,
    _version_key,
    error_code,
    expected_fields,
    failed_verification,
    failure_detail,
    failure_fingerprint,
    owner_approved,
    pruned_fields,
    pruned_line,
    replan_stale,
    step_reason,
    transient_failure,
    verified,
)
from piceli.gitops.heartbeat import HEARTBEAT_SECONDS
from piceli.gitops.ports import EnvOutcome
from piceli.gitops.repo import RemoteRefs
from piceli.gitops.state import (
    SERVED_KEY,
    STATUS_SCHEMA,
    VIOLATIONS_KEY,
    Channel,
    load_state,
    outside,
    read_json,
    refusal,
    remember_rejected,
    remove_env_dir,
    retire_requests,
    save_state,
    sweep_env_dirs,
    write_json,
)
from piceli.infra import CompositionError, Source
from piceli.infra.build_turns import TIMED_OUT, limit_text
from piceli.infra.builders import BuildItem, BuiltImage, MirrorItem
from piceli.infra.composition import COMPOSITION_SCHEMA, Composition, EnvItem
from piceli.infra.contract import ComponentContract, image_contract
from piceli.infra.remote_builds import (
    LATER_OWNER,
    WAITING,
    BuildPending,
    EarlyBuilt,
)
from piceli.infra.sources import SourceSet, describe_refs
from piceli.pipeline.errors import PipelineError

CONFIG_SCHEMA = "piceli.gitops-composition-config.v1"
#: States of a component in the status.
COMPONENT_STATES = (
    "synced", "building", "rolling", "failed", "unchanged",
    "waiting-build",  # 0.21.0: a build host builds it
    history.LATER,  # 0.125.0: used by no workload; it builds after the deploy
)  # fmt: skip
#: Errors no retry fixes: the environment waits for a new revision.
FINAL_CODES = frozenset(
    {
        ROLLED_BACK,
        "component-need-unmet",
        "component-contract-invalid",
        "component-contract-missing",
        "component-build-unsupported",
        "composition-invalid",
    }
)
#: 0.101.2: refusals another Piceli version may judge otherwise (a spec key
#: only a newer version knows). A record failed with one keeps the version
#: that judged it (``judged_by``); a controller of another version tries it
#: once more. ``invalid-spec`` is a build spec's own refusal; on the
#: controller's path it arrives wrapped as ``composition-invalid``.
VERSION_CODES = frozenset({"composition-invalid", "invalid-spec"})
#: How often the controller measures the in-cluster registry's claim (seconds).
REGISTRY_USAGE_SECONDS = 600
#: 0.35.0: how often the controller reads node disk pressure and cache use.
STORAGE_SECONDS = 60


def _dict(value: Any) -> dict[str, Any]:
    return dict(value) if isinstance(value, Mapping) else {}


def _storage_view(state: Mapping[str, Any]) -> dict[str, Any] | None:
    record = state.get("storage")
    if not isinstance(record, Mapping):
        return None
    nodes = dict(record.get("nodes") or {})
    caches = dict(record.get("caches") or {})
    if not nodes and not caches:
        return None
    return {
        "nodes": nodes,
        "caches": caches,
        "checked_at": record.get("checked_at"),
        # Added in 0.38.0: a node under disk pressure holds a Piceli cache
        # (``problem``) and the controller's eviction of it (``relief``).
        **({"problem": record["problem"]} if record.get("problem") else {}),
        **(
            {"relief": {k: v for k, v in record["relief"].items() if k != "epoch"}}
            if isinstance(record.get("relief"), Mapping)
            else {}
        ),
    }


def _cache_view(report: Mapping[str, Any]) -> dict[str, Any]:
    """The published part of a cache budget check."""
    at = report.get("at")
    return {
        **{
            key: report.get(key)
            for key in (
                "used_bytes",
                "max_bytes",
                "over_budget",
                "fs_low",
                "fs_free_bytes",
                "fs_total_bytes",
            )
        },
        "at": _iso(float(at)) if isinstance(at, int | float) else at,
    }


#: Why a named environment is stopped (its record's ``reason``).
STOP_REASONS = ("declared", "requested")
#: Failed attempts of one revision a record (and its successful run) keeps.
MAX_FAILED_ATTEMPTS = 3
#: 0.99.0: records-only moves remembered per source (the newest).
MAX_RECORDS_ONLY = 200
#: Characters of a failed attempt's log tail kept.
ATTEMPT_TAIL_CHARS = 8000  # 2000 before 0.17.0: about 80 lines
#: Workload kinds whose change in a plan rolls their pods.
#: Why an unchanged release was checked again, in the deploy log line.
_VERIFIED_WHY = {
    "checks-changed": "checks changed",
    "new-revision": "new commits, same images",
    "unverified": "not verified yet",
}

_ROLLING_KINDS = frozenset(
    {"Deployment", "StatefulSet", "DaemonSet", "Job", "CronJob", "ReplicaSet"}
)
_PINNED = re.compile(r"[a-z0-9][a-z0-9./:_-]*@sha256:[0-9a-f]{64}")
_LABEL = re.compile(r"[a-z0-9](?:[-a-z0-9]{0,61}[a-z0-9])?")
_QUANTITY = re.compile(r"[0-9]+(?:Ki|Mi|Gi|Ti)")


# ---------------------------------------------------------------- config


@dataclass(frozen=True)
class CompositionConfig:
    """What the controller of a composition watches and how it builds.

    :param composition: :meth:`Composition.to_dict` of the composition.
    :param namespace: The controller's namespace.
    :param poll_seconds: Seconds between polls of every source.
    :param builder_image: The build Job's image (pinned by digest); without
        it the controller only mirrors third-party images and deploys
        components whose images are in its cache.
    :param build_git_secret: The one Secret (``username``/``password``) the
        build Job fetches every source with.
    :param platforms: Platforms every image is built for; with several, one
        OCI index over them deploys (0.21.0; before, only the first).
    :param repo: The composition's own repository (``{"name", "url",
        "branch", "entry"}``, :class:`~piceli.infra.pipelines.RepoSettings`):
        the controller follows it and imports the module at its commit;
        ``composition`` is then the summary recorded at ``gitops enable``.
    :param telemetry: ``Otlp(...).to_dict()`` of ``Controller(telemetry=)``
        (0.16): where the controller sends OpenTelemetry
        (:mod:`piceli.gitops.otel`).
    :param alarms: ``Alarms(...).to_dict()`` of ``Controller(alarms=)``
        (0.28.0): where the controller sends its alarms
        (:mod:`piceli.gitops.alarms`).
    """

    composition: Mapping[str, Any]
    namespace: str = DEFAULT_NAMESPACE
    poll_seconds: int = 60
    max_attempts: int = 5
    backoff_seconds: int = 30
    platforms: tuple[str, ...] = ("linux/amd64",)
    builder_image: str | None = None
    build_git_secret: str = "piceli-build-git"
    builder_selector: tuple[tuple[str, str], ...] = ()
    build_storage: str = "20Gi"
    repo: Mapping[str, Any] | None = None
    telemetry: Mapping[str, Any] | None = None
    alarms: Mapping[str, Any] | None = None

    def __post_init__(self) -> None:
        if self.alarms is not None:
            from piceli.gitops.alarms import Alarms

            try:
                Alarms.from_dict(self.alarms)
            except ValueError as error:
                raise GitOpsError("gitops-config-invalid", str(error)) from None
        if self.telemetry is not None:
            from piceli.infra import Otlp

            try:
                Otlp.from_dict(self.telemetry)
            except ValueError as error:
                raise GitOpsError("gitops-config-invalid", str(error)) from None
        if self.repo is None:
            Composition.from_dict(self.composition)  # validates it
        else:
            from piceli.infra.pipelines import RepoSettings

            RepoSettings.from_dict(self.repo)
            if (
                not isinstance(self.composition, Mapping)
                or self.composition.get("schema") != COMPOSITION_SCHEMA
            ):
                raise CompositionError(
                    "composition-invalid", "unknown composition schema"
                )
        if not _LABEL.fullmatch(self.namespace):
            raise GitOpsError("gitops-config-invalid", "invalid controller namespace")
        if not MIN_POLL_SECONDS <= self.poll_seconds <= MAX_POLL_SECONDS:
            raise GitOpsError(
                "gitops-config-invalid",
                f"--poll must be {MIN_POLL_SECONDS}s to {MAX_POLL_SECONDS}s",
            )
        if not 1 <= self.max_attempts <= 100 or not 1 <= self.backoff_seconds <= 3600:
            raise GitOpsError(
                "gitops-config-invalid", "max_attempts 1-100, backoff_seconds 1-3600"
            )
        if self.builder_image is not None and not _PINNED.fullmatch(self.builder_image):
            raise GitOpsError(
                "gitops-image-unpinned",
                "--builder-image must be pinned by digest: repo@sha256:<64 hex>",
            )
        if not _LABEL.fullmatch(self.build_git_secret):
            raise GitOpsError("gitops-config-invalid", "invalid build git secret name")
        if not _QUANTITY.fullmatch(self.build_storage):
            raise GitOpsError(
                "gitops-config-invalid", "--build-storage must be like 20Gi"
            )
        object.__setattr__(self, "platforms", tuple(self.platforms) or ("linux/amd64",))
        for platform in self.platforms:
            if platform not in {"linux/amd64", "linux/arm64"}:
                raise GitOpsError(
                    "gitops-config-invalid", f"invalid platform {platform!r}"
                )

    @property
    def model(self) -> Composition:
        if self.repo is not None:
            raise GitOpsError(
                "gitops-config-invalid",
                "this composition is imported from its repository at the followed "
                "commit (CompositionController loads it)",
            )
        return Composition.from_dict(self.composition)

    @property
    def registry(self) -> Any:
        """The cluster's in-cluster registry (``None``: not declared)."""
        from piceli.infra.composition import _cluster_from

        cluster = _cluster_from(self.composition.get("cluster"))
        return None if cluster is None else cluster.registry

    @property
    def sources(self) -> tuple[Source, ...]:
        """Every source of the config: the composition's and its own repository."""
        from piceli.infra.composition import source_from

        found = {
            item["name"]: source_from(item)
            for item in self.composition.get("sources") or ()
        }
        if self.repo is not None:
            found.setdefault(
                str(self.repo["name"]),
                Source(str(self.repo["url"]), name=str(self.repo["name"])),
            )
        return tuple(found[key] for key in sorted(found))

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema": CONFIG_SCHEMA,
            "composition": dict(self.composition),
            "namespace": self.namespace,
            "poll_seconds": self.poll_seconds,
            "max_attempts": self.max_attempts,
            "backoff_seconds": self.backoff_seconds,
            "platforms": list(self.platforms),
            "build": {
                "builder_image": self.builder_image,
                "git_secret": self.build_git_secret,
                "selector": dict(self.builder_selector),
                "storage": self.build_storage,
            },
            # Only for a composition followed in its repository: other
            # configs (and their install plan hashes) are unchanged.
            **({"repo": dict(self.repo)} if self.repo is not None else {}),
            # 0.16, only when set: other configs and their hashes are unchanged.
            **(
                {"telemetry": dict(self.telemetry)}
                if self.telemetry is not None
                else {}
            ),
            # 0.28.0, only when set: other configs and their hashes are unchanged.
            **({"alarms": dict(self.alarms)} if self.alarms is not None else {}),
        }

    @classmethod
    def from_dict(cls, value: Mapping[str, Any]) -> CompositionConfig:
        if value.get("schema") != CONFIG_SCHEMA:
            raise GitOpsError(
                "gitops-config-invalid", "unknown controller config schema"
            )
        build = value.get("build") or {}
        try:
            return cls(
                composition=value["composition"],
                namespace=value.get("namespace", DEFAULT_NAMESPACE),
                poll_seconds=int(value.get("poll_seconds", 60)),
                max_attempts=int(value.get("max_attempts", 5)),
                backoff_seconds=int(value.get("backoff_seconds", 30)),
                platforms=tuple(value.get("platforms") or ("linux/amd64",)),
                builder_image=build.get("builder_image"),
                build_git_secret=build.get("git_secret") or "piceli-build-git",
                builder_selector=tuple(sorted((build.get("selector") or {}).items())),
                build_storage=build.get("storage") or "20Gi",
                repo=value.get("repo"),
                telemetry=value.get("telemetry"),
                alarms=value.get("alarms"),
            )
        except (KeyError, TypeError, ValueError) as error:
            if isinstance(error, GitOpsError):
                raise
            raise GitOpsError(
                "gitops-config-invalid", f"invalid controller config: {error}"
            ) from None
        except CompositionError as error:
            raise GitOpsError("gitops-config-invalid", str(error)) from None


def is_composition_config(document: Any) -> bool:
    return isinstance(document, Mapping) and document.get("schema") == CONFIG_SCHEMA


def load_config(path: Path) -> CompositionConfig:
    try:
        document = json.loads(path.read_text())
    except (OSError, ValueError):
        raise GitOpsError(
            "gitops-config-invalid", "cannot read the controller config file"
        ) from None
    return CompositionConfig.from_dict(document)


# ---------------------------------------------------------------- ports


class CompositionPorts(Protocol):
    """What the controller needs besides Git: pipelines, environments, builds."""

    builder: Any

    def pipeline(
        self,
        composition: Composition,
        env: EnvItem,
        contracts: Mapping[str, ComponentContract],
        images: Mapping[str, str],
    ) -> Any: ...

    def pipeline_env(
        self, composition: Composition, env: EnvItem, images: Mapping[str, str]
    ) -> Any: ...

    def prepare_env(self, pipeline: Any, name: str) -> str | None: ...

    def env_up(
        self,
        pipeline: Any,
        name: str,
        *,
        commit: str,
        receipt: Mapping[str, Any] | None,
        digests: Mapping[str, Any] | None,
        approve: str | None,
        revision: Mapping[str, str] | None = None,
    ) -> Any: ...

    def env_down(self, pipeline: Any, name: str) -> None: ...

    def env_stop(self, pipeline: Any, name: str) -> None: ...

    # Optional (0.14.7): a named environment the owner stops and starts
    # (``env_stop(pipeline, name, reason="declared"|"requested")``).
    # def env_start(self, pipeline: Any, name: str) -> None: ...
    # Optional (0.134.0): install the chart of an ``Environment(chart=)``
    # (the keywords of :func:`piceli.infra.chart_env.deploy`).
    # def chart_up(self, pipeline: Any, name: str, **kwargs: Any) -> Any: ...


class DefaultCompositionPorts:
    """The real adapters: the 0.14 environment ports plus a builder.

    :param envs: A :class:`piceli.gitops.ports.DefaultPorts` (namespaces,
        ``env_up``/``env_down``/``env_stop`` with the controller's kubeconfig).
    :param builder: A :class:`~piceli.infra.builders.LocalBuilder` or
        :class:`~piceli.infra.builders.JobBuilder`.
    """

    def __init__(
        self,
        envs: Any,
        builder: Any,
        *,
        kubeconfig: Path,
        context: str,
        state_dir: Path,
        transport: str = "https",
        remote: Any = None,
        home: bool = True,
    ) -> None:
        self.envs = envs
        self.builder = builder
        self.kubeconfig = kubeconfig
        self.context = context
        self.state_dir = state_dir
        self.transport = transport
        #: :class:`~piceli.infra.multicluster.RemoteClusters` (several clusters).
        self.remote = remote
        #: ``False`` for the ports of another cluster than the controller's.
        self.home = home
        self.log: Callable[[str], None] = getattr(envs, "log", None) or (lambda _: None)

    # ------------------------------------------------------------ clusters (0.15)
    def for_cluster(self, name: str, *, home: bool) -> DefaultCompositionPorts:
        """The ports deploying to cluster ``name`` (its own state directory).

        The home cluster is reached as the controller is; another cluster
        through the kubeconfig of its credential Secret (read again each
        time, so a rotated Secret is used at once).
        """
        from piceli.gitops.ports import DefaultPorts

        state = self.state_dir / "clusters" / name
        if home:
            kubeconfig, context, envs = self.kubeconfig, self.context, self.envs
        else:
            if self.remote is None:
                raise CompositionError(
                    "cluster-credentials-missing",
                    f"no credentials for cluster {name!r} in this controller",
                )
            kubeconfig, context = self.remote.kubeconfig(name)
            envs = RemoteEnvPorts(
                DefaultPorts(
                    kubeconfig,
                    context,
                    state,
                    namespace=self.envs.namespace,
                    config=self.envs.config,
                    transport=self.transport,
                    log=self.log,
                )
            )
        return DefaultCompositionPorts(
            envs,
            self.builder,
            kubeconfig=kubeconfig,
            context=context,
            state_dir=state,
            transport=self.transport,
            remote=self.remote,
            home=home,
        )

    def probe_cluster(self, name: str) -> dict[str, Any]:
        """``{reachable, reason}`` of another cluster's API (``GET /version``)."""
        if self.remote is None:
            return {"reachable": False, "reason": "cluster-credentials-missing"}
        contact = self.remote.probe(name)
        return {"reachable": contact.reachable, "reason": contact.reason}

    def fill_registry(
        self,
        refs: Mapping[str, str],
        *,
        home: Any,
        registry: Any,
        repositories: Mapping[str, str] | None = None,
    ) -> dict[str, str]:
        """Copy ``refs`` from the home registry into this cluster's, by digest."""
        from piceli.artifacts.registry import (
            RegistryEndpoint,
            StreamedOciRegistryClient,
        )
        from piceli.infra.multicluster import ProxiedRegistryClient, copy_images
        from piceli.k8s.ops.provider_factory import api_client_from_kubeconfig

        source = StreamedOciRegistryClient(
            RegistryEndpoint(
                host=f"{home.name}.{home.namespace}.svc",
                port=int(home.port),
                use_tls=False,
            ),
            actions="pull",
        )
        client = api_client_from_kubeconfig(
            self.kubeconfig,
            self.context,
            transport=self.transport,  # type: ignore[arg-type]
        )
        try:
            return copy_images(
                refs,
                home_host=home.host,
                target_host=registry.host,
                source=source,
                target=ProxiedRegistryClient(client, registry),
                repositories=repositories,
            )
        finally:
            client.close()

    def remove_placement(self, *, namespace: str, app: str, env: str) -> dict[str, Any]:
        """Delete what Piceli created for ``env`` in this cluster (kept: claims, Secrets)."""
        from piceli.gitops.install import connect
        from piceli.infra.multicluster import remove_placement

        with connect(self.kubeconfig, self.context, transport=self.transport) as api:
            return remove_placement(api, namespace=namespace, app=app, env=env)

    def pipeline(
        self,
        composition: Composition,
        env: EnvItem,
        contracts: Mapping[str, ComponentContract],
        images: Mapping[str, str],
    ) -> Any:
        from piceli.infra.render import environment_pipeline

        return environment_pipeline(
            composition,
            env,
            contracts,
            images,
            kubeconfig=self.kubeconfig,
            context=self.context,
            state_dir=self.state_dir / "pipelines",
            transport=self.transport,
        )

    def pipeline_env(
        self, composition: Composition, env: EnvItem, images: Mapping[str, str]
    ) -> Any:
        """The declared pipeline of ``env``, deployed by this controller (images via ``env_up``)."""
        from piceli.infra.pipelines import environment_pipeline

        return environment_pipeline(
            composition,
            env,
            kubeconfig=self.kubeconfig,
            context=self.context,
            state_dir=self.state_dir / "pipelines",
            transport=self.transport,
            **({} if self.home else {"home": False}),
        )

    def prepare_env(self, pipeline: Any, name: str) -> str | None:
        return self.envs.prepare_env(pipeline, name)  # type: ignore[no-any-return]

    def env_up(self, pipeline: Any, name: str, **kwargs: Any) -> Any:
        return self.envs.env_up(pipeline, name, **kwargs)

    def chart_up(self, pipeline: Any, name: str, **kwargs: Any) -> Any:
        """Install the environment's Helm chart (0.134.0) instead of ``env_up``."""
        from piceli.gitops.install import connect
        from piceli.infra import chart_env

        return chart_env.deploy(
            pipeline,
            name,
            kubeconfig=self.kubeconfig,
            context=self.context,
            connect=lambda: connect(
                self.kubeconfig, self.context, transport=self.transport
            ),
            say=self.log,
            **kwargs,
        )

    def env_down(self, pipeline: Any, name: str) -> None:
        self.envs.env_down(pipeline, name)
        # A failed build Job kept for diagnosis goes with its environment.
        forget = getattr(self.builder, "forget", None)
        if callable(forget):
            try:
                removed = forget(name)
            except Exception as error:  # never fail a teardown on it
                self.log(
                    f"{name}: kept build Jobs not removed ({type(error).__name__})"
                )
            else:
                for job in removed:
                    self.log(f"{name}: removed kept build Job {job}")

    def env_stop(self, pipeline: Any, name: str, reason: str = "idle") -> None:
        if reason == "idle":
            self.envs.env_stop(pipeline, name)
        else:
            self.envs.env_stop(pipeline, name, reason=reason)

    def env_start(self, pipeline: Any, name: str) -> None:
        self.envs.env_start(pipeline, name)

    def namespace_live(self, namespace: str) -> bool | None:
        live = getattr(self.envs, "namespace_live", None)
        return live(namespace) if callable(live) else None

    def registry_usage(self, registry: Any) -> dict[str, Any] | None:
        """The in-cluster registry claim's use: ``du`` of its storage in the
        registry pod (``pods/exec`` in the registry's namespace), or ``None``.

        Published in the status so the in-cluster UI, which is granted
        neither ``pods/exec`` nor ``nodes/proxy``, shows it.
        """
        from piceli.artifacts import cluster_registry as cr
        from piceli.artifacts.registry_storage import read_disk_usage
        from piceli.gitops.install import connect

        namespace = str(getattr(registry, "namespace", "") or "")
        name = str(getattr(registry, "name", "") or "")
        if not namespace or not name:
            return None
        with connect(self.kubeconfig, self.context, transport=self.transport) as api:
            found = api.call(f"/api/v1/namespaces/{namespace}/pods", "GET")
            pods = [
                item
                for item in (found or {}).get("items", [])
                if isinstance(item, dict)
                and ((item.get("metadata") or {}).get("labels") or {}).get(
                    "app.kubernetes.io/instance"
                )
                == name
                and ((item.get("metadata") or {}).get("labels") or {}).get(
                    "app.kubernetes.io/component"
                )
                == "registry"
                and (item.get("status") or {}).get("phase") == "Running"
            ]
            if not pods:
                return None
            pod = str((pods[0].get("metadata") or {}).get("name"))
            used = read_disk_usage(api.client, namespace, pod)
        if used is None:
            return None
        return {
            "used_bytes": used,
            "used_source": "du",
            "claim": cr.claim_name(registry),
        }

    def evict_dev_cache(self, dev: Any) -> dict[str, Any]:
        """0.38.0: evict the development cache to its budget now (the dev
        cache-clear Job in evict mode, critical priority), for a node under
        disk pressure. ``state``, the refusal and the budget ``report``.
        :raises DevError: the node refused the pod (with its reason)."""
        import secrets

        from piceli.dev.cluster import DevCluster
        from piceli.dev.jobs import cache_clear_job
        from piceli.gitops.install import connect

        job = cache_clear_job(
            dev, name=secrets.token_hex(4), lineage=None, crates=[], evict=True
        )
        with connect(self.kubeconfig, self.context, transport=self.transport) as api:
            result = DevCluster(api, poll_seconds=2.0).clear_cache(job, timeout=600.0)
        if result is None:
            return {"state": "failed", "reason": "dev-cache-clear-failed",
                    "job": job["metadata"]["name"]}  # fmt: skip
        return {
            "state": "passed",
            "job": job["metadata"]["name"],
            "report": result.get("budget"),
        }

    def storage(self) -> dict[str, Any]:
        """0.35.0: the nodes under disk pressure and the development cache's
        last budget check (``piceli-dev-status``), read from the API."""
        from piceli.dev.cluster import DevCluster
        from piceli.dev.scheduler import disk_pressure
        from piceli.gitops.install import connect

        with connect(self.kubeconfig, self.context, transport=self.transport) as api:
            found = api.call("/api/v1/nodes", "GET") or {}
            nodes = {}
            for node in found.get("items") or ():
                pressure = disk_pressure(node) if isinstance(node, dict) else None
                if pressure:
                    nodes[pressure["node"]] = {
                        "disk_pressure": True,
                        "since": pressure.get("since"),
                    }
            dev = DevCluster(api).status() or {}
        return {"nodes": nodes, "dev_cache": dict(dev.get("cache") or {})}


class RemoteEnvPorts:
    """The environment ports of another cluster: as the home cluster's, but
    nothing is granted to the controller's service account there (the
    cluster's credentials deploy; the controller has no identity in it)."""

    def __init__(self, envs: Any) -> None:
        self._envs = envs
        self.namespace = envs.namespace
        self.config = envs.config
        self.log = envs.log

    def __getattr__(self, name: str) -> Any:
        return getattr(self._envs, name)

    def prepare_env(self, pipeline: Any, name: str) -> str | None:
        return str(self._envs._envs().namespace_for(pipeline, name))


# ---------------------------------------------------------------- the loop


@dataclass
class _Instance:
    """One deployable environment: a named one, or one branch of the rule.

    With several clusters (0.15) there is one instance per environment and
    cluster: ``name`` is ``<env>@<cluster>`` (its record's key), ``parent``
    the environment (or branch) name, ``env`` the environment that cluster
    runs (:func:`piceli.envs.placement.placed`).
    """

    name: str
    env: EnvItem
    branch: str | None = None
    cluster: str | None = None
    parent: str | None = None

    @property
    def rules(self) -> tuple[tuple[Any, tuple[Any, ...]], ...]:
        return self.env.sources

    @property
    def group(self) -> str:
        """The environment (or branch) name every cluster of it shares."""
        return self.parent or self.name

    @property
    def deploys_as(self) -> str:
        """The name the environment ports know it by (the branch, or the env)."""
        return self.branch if self.branch is not None else self.env.name


def _provenance_of(entry: dict[str, Any], image: BuiltImage) -> None:
    """Keep where ``image`` was built in its component entry (0.22.0)."""
    from piceli.infra import provenance

    found = provenance.clean(image.extra.get("provenance"))
    if found is not None:
        entry["provenance"] = found
    else:
        entry.pop("provenance", None)


def _image_entry(entry: dict[str, Any], image: BuiltImage) -> None:
    """The image of a component entry, where it was built and what it is of."""
    entry["digest"] = image.manifest_digest
    entry["image"] = image.pull_ref
    _provenance_of(entry, image)
    _index_of(entry, image)
    if image.extra.get("derived_from"):  # 0.89.0: the base it pins
        entry["derived_from"] = dict(image.extra["derived_from"])
    else:
        entry.pop("derived_from", None)


def _index_of(entry: dict[str, Any], image: BuiltImage) -> None:
    """0.74.0: an image built for several platforms is one OCI index: its
    component entry says so (``media_type``) and maps each platform to its
    manifest (``platforms``). One platform keeps the entry as it was."""
    from piceli.artifacts.image_manifest import OCI_INDEX

    platforms = image.extra.get("platforms")
    if (
        isinstance(platforms, Mapping)
        and len(platforms) > 1
        and image.extra.get("delivery") != "nodes"  # config digests, no index
    ):
        entry["media_type"] = OCI_INDEX
        entry["platforms"] = {str(k): str(v) for k, v in sorted(platforms.items())}
    else:
        entry.pop("media_type", None)
        entry.pop("platforms", None)


def _later(at: str, seconds: Any) -> str:
    """0.142.0: the ISO time ``seconds`` after ``at`` (``at`` when unreadable)."""
    try:
        moment = datetime.fromisoformat(at.replace("Z", "+00:00")).timestamp()
        return _iso(moment + float(seconds))
    except (TypeError, ValueError):
        return at


def _completing_builds(record: Mapping[str, Any]) -> list[str]:
    """0.114.0: the builds an environment applied early that still build."""
    found = record.get("completing")
    if not isinstance(found, Mapping):
        return []
    builds = found.get("builds") or ([found["build"]] if found.get("build") else [])
    return [str(item) for item in builds]


def _early_platform(
    env: Any,
    nodes: Any,
    placed: Any,
    delivery: Any,
    platforms: Any,
) -> str | None:
    """0.114.0: the platform an ``early_apply`` environment deploys as soon
    as it is built: the one platform of the declared ``nodes`` its pods are
    ``placed`` on (home cluster, known placement), with a registry
    ``delivery`` and other ``platforms`` still to build. ``None``: it waits
    for every platform, as before."""
    if not getattr(env, "early_apply", False) or placed is None:
        return None
    if delivery == "nodes" or len(platforms) < 2:
        return None
    found = {f"linux/{node.arch}" for node in nodes or () if node.name in placed}
    if len(found) != 1:
        return None
    (platform,) = found
    return platform if platform in platforms else None


class _Quarantined:
    """The in-cluster builder while its node is quarantined (0.22.0): it
    mirrors, but builds nothing (``build-host-quarantined``)."""

    def __init__(self, inner: Any, reason: str) -> None:
        self._inner = inner
        self._reason = reason

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)

    def _refuse(self) -> CompositionError:
        # The reason shows in the status (failure.log_tail) and gitops wait.
        return CompositionError(
            "build-host-quarantined",
            self._reason,
            details={"outcome": {"log_tail": self._reason}},
        )

    def build(self, items: Any, checkout: Any) -> Any:
        raise self._refuse()

    def build_spec(self, request: Any, checkout: Any) -> Any:
        raise self._refuse()


def _running_images(record: Mapping[str, Any]) -> dict[str, Any]:
    """The images the environment runs, by component (the release's identity)."""
    return {
        key: entry.get("deployed_image")
        for key, entry in sorted((record.get("components") or {}).items())
        if isinstance(entry, Mapping)
    }


def _deployed_symbols(envs: Mapping[str, Any]) -> list[str]:
    """0.101.0: the GNU build ids of the symbol files of the images the
    environments run or roll out (each component's provenance ``symbols``),
    every cluster of each; ``builder serve`` keeps them like pinned ones."""
    found: set[str] = set()
    for record in envs.values():
        components = record.get("components") if isinstance(record, Mapping) else None
        for entry in (components or {}).values():
            record_of = entry.get("provenance") if isinstance(entry, Mapping) else None
            if isinstance(record_of, Mapping):
                found.update(str(item) for item in record_of.get("symbols") or ())
    return sorted(found)


def _dropped_builds(state: Mapping[str, Any]) -> list[dict[str, Any]]:
    from piceli.infra.remote_builds import public_dropped

    return public_dropped(state)


def _wanted_builds(state: Mapping[str, Any], now: float) -> list[dict[str, Any]]:
    from piceli.infra.remote_builds import public

    return public(state, now)


def _cluster_builds(state: Mapping[str, Any]) -> list[dict[str, Any]]:
    from piceli.infra.cluster_builds import public

    return public(state)


def _offers(state: Mapping[str, Any]) -> list[dict[str, Any]]:
    from piceli.infra.remote_builds import public_offers

    return public_offers(state)


def _previews_status(state: Mapping[str, Any]) -> dict[str, Any] | None:
    from piceli.infra.previews import public

    return public(state)


def _build_hosts(state: Mapping[str, Any]) -> dict[str, dict[str, Any]]:
    from piceli.infra.remote_builds import public_hosts

    return public_hosts(state)


def _source_quarantine(state: Mapping[str, Any], now: float) -> dict[str, Any]:
    from piceli.infra.remote_builds import public_source_quarantine

    return public_source_quarantine(state, now)


def _engine_backoff(state: Mapping[str, Any], now: float) -> dict[str, Any]:
    from piceli.infra.remote_builds import public_engine

    return public_engine(state, now)


def _builds_fallback(state: Mapping[str, Any]) -> dict[str, Any]:
    from piceli.infra.remote_builds import public_fallbacks

    return public_fallbacks(state)


def _standby(state: Mapping[str, Any], now: float) -> dict[str, Any]:
    from piceli.infra.remote_builds import live_standby

    return {
        host: {"since": item.get("since"), "until": item.get("until_at")}
        for host, item in live_standby(state, now).items()
    }


def _commits(revision: Any) -> str:
    """``shop@610572993f71, workspace@c5f6c1059cf8``: a revision's commits."""
    return ", ".join(f"{k}@{str(v)[:12]}" for k, v in sorted(_dict(revision).items()))


def _at(record: Mapping[str, Any]) -> str:
    """`` at shop@..., workspace@...`` of the revision a step deploys, if known."""
    commits = _commits(record.get("revision"))
    return f" at {commits}" if commits else ""


def _failing(record: Mapping[str, Any], reason: str) -> str:
    """``; failing: name: detail, ...`` of a check failure's checks (0.19)."""
    checks = record.get("checks") or {}
    if (
        reason not in {"pipeline-checks-failed", ROLLED_BACK}
        or checks.get("state") != "failed"
    ):
        return ""
    found = [
        f"{item.get('name')}: {item['detail']}"
        if item.get("detail")
        else str(item.get("name"))
        for item in checks.get("results") or ()
        if not item.get("passed")
    ]
    return f"; failing: {', '.join(found)}" if found else ""


class CompositionController:
    """Poll every source and keep each environment at its revision.

    :param config: :class:`CompositionConfig`.
    :param state_dir: The controller's private state (its volume).
    :param sources: The :class:`~piceli.infra.sources.SourceSet`.
    :param ports: :class:`CompositionPorts`.
    :param channel: Where status is published and requests arrive.
    """

    def __init__(
        self,
        config: CompositionConfig,
        *,
        state_dir: Path,
        sources: SourceSet,
        ports: CompositionPorts,
        channel: Channel,
        clock: Callable[[], float] = time.time,
        log: Callable[[str], None] = lambda _: None,
        telemetry: Any = None,
    ) -> None:
        self.config = config
        self.repo: Any = None
        self._composition: Composition | None = None
        if config.repo is not None:
            from piceli.infra.pipelines import CompositionRepo, RepoSettings

            settings = RepoSettings.from_dict(config.repo)
            sources.add(settings.source)
            self.repo = CompositionRepo(settings, sources, state_dir / "composition")
        else:
            self._composition = config.model
        self.state_dir = state_dir
        self.sources = sources
        self.ports = ports
        self.channel = channel
        self.clock = clock
        self.log = log
        self.state = load_state(state_dir)
        for key in (
            "sources",
            "env_seen",
            "promoted",
            "forced",
            "composition",
            "stops",
            "declared_stops",
            "starts",
        ):
            self.state.setdefault(key, {})
        self.refs: dict[str, RemoteRefs] = {}
        self.busy = False
        self.swept = False  # stale state is swept once, at the first full poll
        # The deploy step being recorded in the history (see _record_step).
        self._built: list[str] = []
        self._last_outcome: EnvOutcome | None = None
        #: 0.134.0: what the current step's chart run leaves for the history.
        self._chart_run: dict[str, Any] | None = None
        self._step_started: str | None = None
        self._step_env: str | None = None
        #: 0.28.0: when the step's record began waiting for a build host.
        self._waited_since: str | None = None
        self._poll_started = 0.0
        self._hold_unread = False
        self._history_digest: str | None = None
        self._runs: Any = None
        self._candidates_live: Any = None  # 0.83.0: piceli.gitops.candidates
        self._step_runs: Any = None  # the current step's run (its own cache)
        #: Each other cluster's contact this poll; whether it answered last time.
        self._polled: dict[str, dict[str, Any]] = {}
        self._reach_memory: dict[str, bool] = {}
        # 0.16.0: the heartbeat (beat) and the step's publish never interleave.
        self.publish_lock = threading.RLock()
        self.status_current = False  # whether the last publish arrived
        self.heartbeat_at: str | None = None
        self._builds: dict[str, dict[str, Any]] = {}
        #: 0.114.0: the builds this step applied early (still wanted after it).
        self._early: list[EarlyBuilt] = []
        #: 0.125.1: see :meth:`_used_images`, per loaded composition.
        self._used: tuple[Any, set[str] | None] | None = None
        #: 0.28.0: preview requests served this poll ({branch: request key}).
        self._preview_marks: dict[str, str] = {}
        #: 0.99.0: records-only answers of this poll ({(key, old, new): paths}).
        self._records_moves: dict[tuple[str, str, str], list[str] | None] = {}
        self.recovered = False  # interrupted steps and runs marked once, at start
        # 0.16: OpenTelemetry (piceli.gitops.otel); a no-op unless configured.
        from piceli.gitops.otel import ControllerTelemetry

        self.telemetry = telemetry or ControllerTelemetry.disabled(state_dir)
        self._reports_offered = False
        #: Reads a GitHub token's expiry (replaced in tests: no network).
        from piceli.gitops.token_expiry import github_token_expiry

        self.token_expiry: Callable[[Path | None], datetime | None] = (
            github_token_expiry
        )
        # 0.28.0: Controller(alarms=Alarms(...)), sent after each poll.
        from piceli.gitops.alarms import Alarms, AlarmSender

        self.alarm_sender: AlarmSender | None = (
            None
            if config.alarms is None
            else AlarmSender(Alarms.from_dict(config.alarms), log=log)
        )
        self.telemetry.attach(self)  # closes runs a crash interrupted
        # 0.25.0: the Nix host releases it publishes (piceli.infra.nix_releases).
        from piceli.infra.nix_releases import Releases

        self.nix = Releases(
            self.state, clock=self.clock, log=self.log, telemetry=self.telemetry
        )
        # 0.133.0: the release runs it moves on (piceli gitops release).
        from piceli.gitops.release_runs import ReleaseRuns

        self.release_runs = ReleaseRuns(
            self.state, self.nix, clock=self.clock, log=self.log
        )

    # ------------------------------------------------------------ helpers
    @property
    def composition(self) -> Composition:
        """The composition being deployed (imported at the followed commit in repo mode)."""
        if self._composition is None:
            raise CompositionError(
                "composition-invalid", "the composition is not loaded yet"
            )
        return self._composition

    def _envs(self) -> dict[str, dict[str, Any]]:
        envs: dict[str, dict[str, Any]] = self.state["envs"]
        return envs

    def _set(self, record: dict[str, Any], **values: Any) -> None:
        if values.get("state", "approval-required") != "approval-required":
            record.pop(VIOLATIONS_KEY, None)
        record.update(values)
        record["updated_at"] = _iso(self.clock())

    def _want(
        self,
        name: str,
        revision: Mapping[str, str],
        refs: Mapping[str, str],
        trigger: str,
    ) -> None:
        now = self.clock()
        record = self._envs().get(name)
        if (
            record is not None
            and record.get("revision") == dict(revision)
            and record.get("state") != "deleting"
            # 0.29.0: piceli gitops build (cli or ui) runs at the same
            # revision too: before, it did nothing once that was deployed.
            and not trigger.startswith(("sync", "cli build", "ui build"))
        ):
            return
        primary = next(iter(sorted(revision.values())), None)
        first = sorted(revision)[0] if revision else None
        self._envs()[name] = {
            **(record or {}),
            "branch": name,
            "commit": revision.get(first) if first else primary,
            "revision": dict(sorted(revision.items())),
            "refs": dict(sorted(refs.items())),
            "deployed_commit": (record or {}).get("deployed_commit"),
            "deployed_revision": (record or {}).get("deployed_revision"),
            "namespace": (record or {}).get("namespace"),
            "components": (record or {}).get("components") or {},
            "state": "pending",
            "trigger": trigger,
            "attempts": 0,
            "next_attempt_at": None,
            "plan_hash": None,
            # An approval not applied yet stands while the plan keeps its
            # hash (an unrelated push): env_up refuses a changed plan and the
            # controller asks again (replan_stale).
            "approved_hash": (record or {}).get("approved_hash"),
            "reason": None,
            "failure": None,
            "stopped": None,  # 0.41.0: a new revision or a sync tries again
            # Failed attempts of the previous revision belong to its runs.
            "failed_attempts": [],
            "pushed_at": _iso(now),
            "updated_at": _iso(now),
        }
        self._envs()[name].pop("judged_by", None)  # 0.101.2: judged again
        self.log(f"{name}: {trigger} -> {_commits(revision)}")

    def _fail(
        self,
        record: dict[str, Any],
        reason: str,
        error: BaseException | None = None,
    ) -> None:
        cluster = record.get("cluster")
        if (
            isinstance(cluster, str)
            and cluster != self._home
            and reason not in FINAL_CODES
        ):
            contact = self._contact(cluster, fresh=True)
            if not contact.get("reachable"):
                self._unreachable(record, contact)
                return
        attempts = int(record.get("attempts") or 0) + 1
        deleting = record.get("state") == "deleting"
        record["failure"] = None if error is None else failure_detail(error)
        same = None if deleting else self._same_failure(record, reason)
        # 0.146.0: a host built it twice up to its time limit: a next attempt
        # would only read that answer again.
        spent = not deleting and bool(getattr(error, "spent", False))
        if not deleting:
            self._remember_attempt(record, reason, attempts)
        # What runs after a failed step is uncertain: the next plan asks.
        record["deployed_plan_hash"] = None
        if not deleting and (
            reason in FINAL_CODES
            or attempts >= self.config.max_attempts
            or same is not None
            or spent
        ):
            self._set(
                record,
                state="failed",
                attempts=attempts,
                reason=reason,
                next_attempt_at=None,
            )
            # 0.101.2: the version that judged a version-dependent refusal;
            # a controller of another version tries it once more.
            if reason in VERSION_CODES:
                record["judged_by"] = _version()
            else:
                record.pop("judged_by", None)
            if spent:
                record["stopped"] = "same-failure"
                self.log(
                    f"{record['branch']}: failed ({reason}){_at(record)}; not built "
                    "again; waiting for a new revision or piceli gitops sync"
                )
                return
            if same is not None:
                # 0.41.0: the same code and output on the same inputs as the
                # attempt before: a retry would fail the same way.
                record["stopped"] = "same-failure"
                self.log(
                    f"{record['branch']}: failed ({reason}){_at(record)}; the same "
                    "failure as "
                    f"attempt {same} on the same inputs, not retried; waiting for "
                    "a new revision or piceli gitops sync"
                )
                return
            self.log(
                f"{record['branch']}: failed ({reason}){_at(record)}"
                f"{_failing(record, reason)}; waiting for a new revision"
            )
            return
        delay = backoff(self.config, attempts)  # type: ignore[arg-type]
        if reason == TIMED_OUT and (record.get("failure") or {}).get("reason"):
            record["failure"]["reason"] += "; it is built once more"  # 0.146.0
        self._set(
            record,
            state="deleting" if deleting else "retrying",
            attempts=attempts,
            reason=reason,
            next_attempt_at=self.clock() + delay,
        )
        self.log(
            f"{record['branch']}: {reason}{_failing(record, reason)}; retry in {delay}s"
        )

    def _retry_judged(self) -> None:
        """Try once more what another Piceli version refused (0.101.2).

        A record failed with a :data:`VERSION_CODES` code under another
        version, or before 0.101.2 (no ``judged_by``), goes back to pending
        as a new revision would: a newer version may accept a spec key an
        older one refused. A retry that fails the same way is stamped with
        this version and stays failed.
        """
        version = _version()
        waiting = [
            (name, record)
            for name, record in sorted(self._envs().items())
            if record.get("state") == "failed"
            and record.get("reason") in VERSION_CODES
            and record.get("judged_by") != version
            and record.get("revision")
        ]
        if not waiting:
            return
        instances = {item.name: item for item in self._instances()}
        for name, record in waiting:
            instance = instances.get(name)
            if instance is None or self._stop_reason(instance) is not None:
                continue
            judged = record.get("judged_by")
            under = f"Piceli {judged}" if judged else "an earlier Piceli"
            self.log(
                f"{name}: failed ({record['reason']}) under {under}; "
                f"retried by {version}"
            )
            record.pop("judged_by", None)
            self._set(
                record,
                state="pending",
                trigger=f"upgrade {version}",
                attempts=0,
                next_attempt_at=None,
                plan_hash=None,
                reason=None,
                failure=None,
                stopped=None,
                failed_attempts=[],
            )

    @staticmethod
    def _inputs(record: Mapping[str, Any]) -> str:
        """What a failure fingerprint covers besides the output: the
        revision and the build's change key (else the plan hash)."""
        failure = record.get("failure") or {}
        revision = record.get("revision") or {}
        key = (failure.get("change_key") if isinstance(failure, Mapping) else None) or (
            record.get("plan_hash") or ""
        )
        return ",".join(f"{k}@{v}" for k, v in sorted(revision.items())) + f";{key}"

    def _same_failure(self, record: dict[str, Any], reason: str) -> int | None:
        """The attempt this failure repeats (same code, same fingerprint, same
        revision and inputs), else ``None`` (0.41.0). Transient failures
        (unreachable, timeouts, quarantine, disk pressure) never repeat."""
        failure = record.get("failure")
        if reason == TIMED_OUT:
            # 0.146.0: a build that reached its time limit twice on the same
            # inputs, whatever it printed: a third try costs as much again.
            mark = failure_fingerprint(
                reason, {"log_tail": reason}, self._inputs(record)
            )
        elif transient_failure(reason, failure):
            return None
        else:
            mark = failure_fingerprint(reason, failure, self._inputs(record))
        record["failure_fingerprint"] = mark
        kept = [
            i for i in record.get("failed_attempts") or () if isinstance(i, Mapping)
        ]
        last = kept[-1] if kept else None
        if (
            mark is None
            or last is None
            or last.get("reason") != reason
            or last.get("fingerprint") != mark
        ):
            return None
        attempt = last.get("attempt")
        return attempt if isinstance(attempt, int) else 0

    def _remember_attempt(
        self, record: dict[str, Any], reason: str, attempt: int
    ) -> None:
        """Keep a failed attempt of this revision (its code and bounded log tail).

        A retry that succeeds clears ``failure``; its run (history) and the
        record keep the failed attempts before it (:data:`MAX_FAILED_ATTEMPTS`,
        each tail at most :data:`ATTEMPT_TAIL_CHARS`).
        """
        failure = record.get("failure") or {}
        entry: dict[str, Any] = {
            "attempt": attempt,
            "at": _iso(self.clock()),
            "reason": reason,
        }
        tail = failure.get("log_tail") if isinstance(failure, Mapping) else None
        if isinstance(tail, str) and tail:
            entry["log_tail"] = tail[-ATTEMPT_TAIL_CHARS:]
        if isinstance(failure, Mapping) and isinstance(failure.get("kept_job"), str):
            entry["kept_job"] = failure["kept_job"]
        if isinstance(failure, Mapping) and failure.get("writers_started"):
            entry["writers_started"] = list(failure["writers_started"])
        if isinstance(failure, Mapping) and failure.get("stage"):
            entry["stage"] = failure["stage"]  # 0.41.0: a build host's stage
        mark = record.pop("failure_fingerprint", None)
        if mark:
            entry["fingerprint"] = mark  # 0.41.0: compared by _same_failure
        kept = [
            item
            for item in record.get("failed_attempts") or []
            if isinstance(item, Mapping)
        ]
        record["failed_attempts"] = [*kept, entry][-MAX_FAILED_ATTEMPTS:]

    # ------------------------------------------------------------ stops
    def _stop_reason(self, instance: _Instance) -> str | None:
        """``declared``, ``requested`` or ``None``: why a named environment is stopped.

        The declaration (``Environment(stopped=True)``) wins over a request.
        """
        if not isinstance(instance.env, Environment):
            return None
        if instance.env.chart is not None:
            return None  # 0.134.0: a chart environment is never scaled to zero
        if instance.env.stopped:
            return "declared"
        if instance.group in self.state["stops"]:
            return "requested"
        return None

    def _stops(self) -> None:
        """Stop the named environments the owner stopped; start the others."""
        for instance in self._instances():
            if not isinstance(instance.env, Environment):
                continue
            why = self._stop_reason(instance)
            if why != "declared":
                self.state["declared_stops"].pop(instance.group, None)
            record = self._envs().get(instance.name)
            stopped = (
                record is not None
                and record.get("state") == "stopped"
                and record.get("reason") in STOP_REASONS
            )
            if why is not None and not stopped:
                if record is None:
                    record = self._envs().setdefault(
                        instance.name,
                        {"branch": instance.name, "state": "pending", "revision": {}},
                    )
                at = record.get("next_attempt_at")
                if record.get("stop_failed") and at is not None and at > self.clock():
                    continue
                reason = why

                def stop(item: dict[str, Any], reason: str = reason) -> None:
                    self._stop_owner(item, reason)

                self._step(record, stop)
            elif why is not None and record is not None and record.get("reason") != why:
                self._set(record, reason=why, stop=self._stop_detail(instance, why))
            elif why is None and stopped and record is not None:
                self._step(record, self._start_owner)
            elif why is None and record is not None and record.pop("stop_failed", None):
                self._set(record, next_attempt_at=None, attempts=0, reason=None)

    def _stop_detail(self, instance: _Instance, why: str) -> dict[str, Any]:
        request = self.state["stops"].get(instance.group) or {}
        declared = self.state["declared_stops"]
        return {
            "by": why,
            "via": request.get("via") if why == "requested" else "declaration",
            # 0.16.0: a declared stop's ``at`` is when the controller first
            # saw the declaration.
            "at": request.get("at")
            if why == "requested"
            else declared.setdefault(instance.group, _iso(self.clock())),
        }

    def _stop_owner(self, record: dict[str, Any], why: str) -> None:
        """Scale a named environment to zero (declared or requested); keep it."""
        name = record["branch"]
        instance = self._instance(name)
        assert instance is not None
        try:
            ports = self._ports_of(instance)
            ports.env_stop(  # type: ignore[call-arg]
                self._down_pipeline(instance.env, ports),
                instance.deploys_as,
                reason=why,
            )
        except Exception as error:
            attempts = int(record.get("attempts") or 0) + 1
            self._set(
                record,
                reason=error_code(error),
                stop_failed=True,
                attempts=attempts,
                next_attempt_at=self.clock() + backoff(self.config, attempts),  # type: ignore[arg-type]
            )
            self.log(f"{name}: stop failed ({record['reason']})")
            return
        record.pop("pending_plan", None)
        record.pop("stop_failed", None)
        self._set(
            record,
            state="stopped",
            reason=why,
            stop=self._stop_detail(instance, why),
            health="stopped",
            plan_hash=None,
            approved_hash=None,
            # Kept: scaling to zero changes no manifest, so the release the
            # owner approved is the one that starts again (not asked twice).
            attempts=0,
            next_attempt_at=None,
            stopped_at=_iso(self.clock()),
        )
        self._lifecycle(record, "stop", "stopped", **record["stop"])
        self.log(f"{name}: stopped ({why}); scaled to zero, claims kept")

    def _start_owner(self, record: dict[str, Any]) -> None:
        """Scale a named environment back; deploy its revision when it moved."""
        name = record["branch"]
        instance = self._instance(name)
        assert instance is not None
        ports = self._ports_of(instance)
        start = getattr(ports, "env_start", None)
        # 0.134.0: a stopped environment that became a chart is only deployed.
        scaled = getattr(instance.env, "chart", None) is None
        if record.get("namespace") and callable(start) and scaled:
            start(self._down_pipeline(instance.env, ports), instance.deploys_as)
        stop = record.pop("stop", None) or {}
        record.pop("stopped_at", None)
        request = self.state["starts"].pop(instance.group, None) or {}
        self._lifecycle(
            record,
            "start",
            "started",
            by="requested" if request else f"{stop.get('by') or 'stop'}-removed",
            via=request.get("via") or ("declaration" if not request else None),
            at=request.get("at"),
        )
        revision, used, missing = self._resolve(instance)
        deployed = record.get("deployed_revision")
        if not missing and deployed and dict(deployed) == revision:
            self._set(
                record,
                state="deployed",
                reason=None,
                health="healthy",
                attempts=0,
                next_attempt_at=None,
            )
            self.log(f"{name}: started; scaled back at its deployed revision")
            return
        self._set(record, state="pending", reason=None, health="unknown")
        if missing:
            self.log(f"{name}: started; waiting for a ref of {', '.join(missing)}")
            return
        record["revision"] = None  # wanted again: the revision moved while stopped
        self._want(name, revision, used, "start")

    # ------------------------------------------------------------ instances
    def _instances(self) -> list[_Instance]:
        found: list[_Instance] = []
        for item in self.composition.environments:
            if isinstance(item, Environment):
                found += self._placed(item.name, item, None)
        rule = self.composition.branch_rule
        if rule is not None:
            for branch in self._rule_branches(rule):
                found += self._placed(self._branch_env_name(rule, branch), rule, branch)
        return found

    def _placed(self, name: str, env: EnvItem, branch: str | None) -> list[_Instance]:
        """One instance, or one per cluster of the environment (0.15)."""
        from piceli.envs.placement import placed

        placements = self.composition.placements_of(env)
        if not placements:
            return [_Instance(name, env, branch)]
        return [
            _Instance(
                f"{name}@{item.name}",
                placed(env, item),
                branch,
                cluster=item.name,
                parent=name,
            )
            for item in placements
        ]

    def _group(self, name: str) -> list[_Instance]:
        """The instances of environment (or branch) ``name``: itself or its clusters."""
        return [item for item in self._instances() if item.group == name]

    def _branch_heads(self, rule: BranchEnvironments) -> dict[str, str]:
        """Each branch's head in the sources that follow ``"{branch}"`` (the
        first source that has it)."""
        heads: dict[str, str] = {}
        for source, items in rule.sources:
            refs = self.refs.get(source.key)
            if BRANCH not in items or refs is None:
                continue
            for branch, sha in refs.branches.items():
                heads.setdefault(branch, sha)
        return heads

    def _rule_branches(self, rule: BranchEnvironments) -> list[str]:
        from piceli.infra import previews

        asked = previews.on_request(self.state)
        heads = self._branch_heads(rule)
        names = {
            branch
            for branch in heads
            if (rule.branches.matches(branch) or branch in asked)
            and branch != rule.branches.fallback
            # 0.28.0: `env down`, or merged: down until its next push.
            and not previews.held_down(self.state, branch, heads[branch])
        }
        fixed = {
            item.name
            for item in self.composition.environments
            if isinstance(item, Environment)
        }
        spaces = {
            item.namespace
            for item in self.composition.environments
            if isinstance(item, Environment)
        }
        config = rule.env_config()
        found = []
        for name in sorted(names - fixed):
            try:
                namespace = config.namespace_for(name)
            except Exception:  # a branch with no letter or digit
                continue
            if namespace not in spaces:  # never a named environment's namespace
                found.append(name)
        return found

    @staticmethod
    def _branch_env_name(rule: BranchEnvironments, branch: str) -> str:
        return branch

    def _instance(self, name: str) -> _Instance | None:
        return next((item for item in self._instances() if item.name == name), None)

    def _resolve(
        self, instance: _Instance
    ) -> tuple[dict[str, str], dict[str, str], list[str]]:
        """``(revision, refs, missing)``: a commit per source, by its rule."""
        revision: dict[str, str] = {}
        used: dict[str, str] = {}
        missing: list[str] = []
        promoted = self.state["promoted"].get(instance.group) or {}
        for source, items in instance.rules:
            refs = self.refs.get(source.key)
            found: tuple[str, str] | None = None
            if source.key in promoted and any(isinstance(i, Promote) for i in items):
                found = (promoted[source.key]["ref"], promoted[source.key]["commit"])
            for item in items:
                if found is not None or refs is None:
                    break
                if item == BRANCH:
                    assert isinstance(instance.env, BranchEnvironments)
                    branch = instance.branch or ""
                    if branch not in refs.branches:
                        branch = instance.env.branches.fallback
                    if branch in refs.branches:
                        found = (f"refs/heads/{branch}", refs.branches[branch])
                elif isinstance(item, Branch) and item.name in refs.branches:
                    found = (f"refs/heads/{item.name}", refs.branches[item.name])
                elif isinstance(item, Tag):
                    tags = sorted(
                        (n for n in refs.tags if fnmatch.fnmatchcase(n, item.pattern)),
                        key=_version_key,
                    )
                    if tags:
                        found = (f"refs/tags/{tags[-1]}", refs.tags[tags[-1]])
            if found is None:
                missing.append(source.key)
            else:
                used[source.key], revision[source.key] = found
        if self.repo is not None and self.repo.commit is not None:
            key = self.repo.settings.name
            if key not in revision and key not in missing:
                revision[key] = self.repo.commit
                used[key] = f"refs/heads/{self.repo.settings.branch}"
        return revision, used, missing

    def _seen(self, instance: _Instance) -> dict[str, Any]:
        """What the triggers compare: followed heads, matching tags."""
        seen: dict[str, Any] = {}
        for source, items in instance.rules:
            refs = self.refs.get(source.key)
            if refs is None:
                continue
            heads: dict[str, str] = {}
            tags: dict[str, str] = {}
            for item in items:
                if item == BRANCH:
                    assert isinstance(instance.env, BranchEnvironments)
                    for branch in (
                        instance.branch or "",
                        instance.env.branches.fallback,
                    ):
                        if branch in refs.branches:
                            heads[branch] = refs.branches[branch]
                            break
                elif isinstance(item, Branch) and item.name in refs.branches:
                    heads[item.name] = refs.branches[item.name]
                elif isinstance(item, Tag):
                    tags.update(
                        {
                            n: sha
                            for n, sha in refs.tags.items()
                            if fnmatch.fnmatchcase(n, item.pattern)
                        }
                    )
            seen[source.key] = {"heads": heads, "tags": dict(sorted(tags.items()))}
        if self.repo is not None and self.repo.commit is not None:
            key = self.repo.settings.name
            if key not in seen:  # the loaded module's commit: a change re-renders
                seen[key] = {
                    "heads": {self.repo.settings.branch: self.repo.commit},
                    "tags": {},
                }
        return seen

    def _desired(self) -> None:
        instances = self._instances()
        known = self.state["env_seen"]
        consumed: set[str] = set()
        self._records_moves = {}  # 0.99.0: asked once per poll
        try:
            self._desired_of(instances, known, consumed)
        finally:
            for group in consumed:
                self.state["forced"].pop(group, None)
        self._removed_placements(instances)

    def _desired_of(
        self, instances: list[_Instance], known: dict[str, Any], consumed: set[str]
    ) -> None:
        for instance in instances:
            current = self._seen(instance)
            before = known.get(instance.name)
            triggers: list[str] = []
            for key, now in sorted(current.items()):
                old = (before or {}).get(key) or {"heads": {}, "tags": {}}
                for branch, sha in now["heads"].items():
                    previous = old["heads"].get(branch)
                    if previous != sha:
                        if self._records_move(instance, key, branch, previous, sha):
                            continue  # 0.99.0: records only, no run
                        triggers.append(f"push {key}/{branch}")
                if before is not None:  # the first poll is the tags' baseline
                    new = [
                        n for n, sha in now["tags"].items() if old["tags"].get(n) != sha
                    ]
                    if new:
                        latest = sorted(new, key=_version_key)[-1]
                        triggers.append(f"tag {key}/{latest}")
            known[instance.name] = {**(before or {}), **current}
            forced = self.state["forced"].get(instance.group)
            if forced is not None:
                consumed.add(instance.group)
                triggers.append(forced["trigger"])
            if self._stop_reason(instance) is not None:
                # Stopped: never planned or deployed; the start deploys the
                # revision of that moment when it moved.
                if triggers:
                    self.log(f"{instance.name}: stopped; {triggers[0]} not deployed")
                continue
            if not triggers:
                continue
            if instance.branch is not None:
                # A branch environment's run is triggered by its branch's push
                # when it is among them (not by a source it follows on main).
                own = [t for t in triggers if t.endswith(f"/{instance.branch}")]
                triggers = own + [t for t in triggers if t not in own]
            revision, used, missing = self._resolve(instance)
            if missing:
                record = self._envs().setdefault(
                    instance.name, {"branch": instance.name, "state": "pending"}
                )
                unresolved = CompositionError(
                    "composition-ref-unresolved", "a followed ref is missing"
                )
                self._set(record, reason=unresolved.code, missing_sources=missing)
                self._tag(instance)
                self.log(f"{instance.name}: waiting for a ref of {', '.join(missing)}")
                continue
            self._want(instance.name, revision, used, triggers[0])
            self._tag(instance)
        rule = self.composition.branch_rule
        if rule is None:
            return
        alive = {item.name for item in instances}
        fixed = {
            item.name
            for item in self.composition.environments
            if isinstance(item, Environment)
        }
        rule_sources = {s.key for s, items in rule.sources if BRANCH in items}
        complete = rule_sources <= set(self.refs)  # never tear down on a failed poll
        for name, record in self._envs().items():
            if name in fixed or name in alive or record.get("state") == "deleting":
                continue
            if record.get("kind") == "environment":
                continue  # a named environment's cluster: _removed_placements
            if not complete:
                continue
            known.pop(name, None)
            self._set(
                record, state="deleting", attempts=0, next_attempt_at=None, reason=None
            )
            from piceli.infra import previews

            why = {
                "requested": "env down requested",
                "merged": f"merged into {rule.branches.fallback}",
            }.get(str(previews.down_reason(self.state, name)), "branch gone")
            self.log(f"{name}: {why}; tearing its environment down")

    def _records_of(self, key: str) -> tuple[str, ...]:
        """The ``records`` of the source ``key`` (0.99.0); in repo mode the
        composition's own repository takes those of the declared source with
        its URL."""
        composition = self._composition
        if composition is None:
            return ()
        declared = {source.key: source for source in composition.sources}
        found = declared.get(key)
        if found is None and self.repo is not None and key == self.repo.settings.name:
            from piceli.gitops.config import check_repo_url

            try:
                url = check_repo_url(self.repo.settings.url)
            except GitOpsError:
                return ()
            found = next((s for s in declared.values() if s.url == url), None)
        return tuple(found.records) if found is not None else ()

    def _records_move(
        self,
        instance: _Instance,
        key: str,
        branch: str,
        old: str | None,
        new: str,
    ) -> bool:
        """Whether the head of ``key``/``branch`` moved from ``old`` to
        ``new`` changing only the source's ``records`` (0.99.0): then the
        move starts no run, and ``state["records_only"][key][new]`` names
        the commit whose run counts for it (:func:`piceli.infra.promotion.remember`).

        Not records-only: no ``records``, the first sight (no ``old``), a
        move that is no fast-forward, an empty change, or Git failed (the
        run starts, as before)."""
        from piceli.infra.records import records_only

        patterns = self._records_of(key)
        if not patterns or not old:
            return False
        asked = (key, old, new)
        if asked not in self._records_moves:
            try:
                paths = self.sources.changed_paths(key, old, new)
            except (GitOpsError, OSError, KeyError, ValueError):
                paths = None
            self._records_moves[asked] = (
                paths if paths is not None and records_only(patterns, paths) else None
            )
        paths = self._records_moves[asked]
        if paths is None:
            return False
        moves: dict[str, str] = self.state.setdefault("records_only", {}).setdefault(
            key, {}
        )
        base = str(moves.get(old) or old)
        moves.pop(new, None)
        moves[new] = base  # the newest last
        for commit in list(moves)[: max(0, len(moves) - MAX_RECORDS_ONLY)]:
            del moves[commit]
        record = self._envs().get(instance.name)
        if record is not None:
            record["records_only_last"] = {
                "source": key,
                "commit": new,
                "base": base,
                "files": len(paths),
            }
        self.log(
            f"{instance.name}: push {key}/{branch} touches records only "
            f"({len(paths)} files); no run"
        )
        return True

    def _tag(self, instance: _Instance) -> None:
        """A cluster's record names its cluster and environment (0.15)."""
        record = self._envs().get(instance.name)
        if record is None or instance.cluster is None:
            return
        record.update(
            cluster=instance.cluster,
            group=instance.group,
            deploys_as=instance.deploys_as,
            kind="environment" if isinstance(instance.env, Environment) else "branches",
        )

    def _removed_placements(self, instances: list[_Instance]) -> None:
        """Tear down a named environment's cluster that it no longer runs on.

        The record of ``<env>@<cluster>`` is no instance any more (the
        placement, or the cluster, left the composition): it is torn down
        there (:func:`piceli.infra.multicluster.remove_placement`). On the
        home cluster, never while another instance deploys to that namespace.
        """
        alive = {item.name for item in instances}
        home = self.composition.cluster.name if self.composition.cluster else None
        used = {
            (item.cluster or home, item.env.namespace)
            for item in instances
            if isinstance(item.env, Environment)
        }
        for name, record in list(self._envs().items()):
            if (
                name in alive
                or record.get("kind") != "environment"
                or not record.get("cluster")
                or record.get("state") == "deleting"
            ):
                continue
            if (record["cluster"], record.get("namespace")) in used:
                self._forget(name)
                del self._envs()[name]
                self.log(f"{name}: placement removed; its namespace is still deployed")
                continue
            self._set(
                record,
                state="deleting",
                removal=True,
                attempts=0,
                next_attempt_at=None,
                reason=None,
            )
            self.log(f"{name}: no longer placed there; removing what Piceli created")

    # ------------------------------------------------------------ requests
    def _cache_clear(self, body: Mapping[str, Any]) -> None:
        """Empty the cluster build cache (``piceli gitops cache clear``, 0.19.0).

        Requests run between steps, so no build Job uses the cache claim.
        """
        clear = getattr(self.ports.builder, "clear_cache", None)
        if clear is None:
            raise GitOpsError(
                "gitops-request-invalid",
                "this controller builds nothing in the cluster (no --builder-image)",
            )
        crates = [str(name) for name in body.get("crates") or ()]
        outcome = clear(crates)
        self.state["cache_clear"] = {
            "at": _iso(self.clock()),
            "crates": crates,
            "state": outcome.get("state"),
            # 0.38.0: why the node refused or evicted the Job's pod.
            **{k: outcome[k] for k in ("reason", "message") if outcome.get(k)},
        }
        self.log(
            "build cache cleared"
            + (f" ({', '.join(crates)})" if crates else "")
            + f": {outcome.get('state')}"
        )

    def _delivered(self, body: Mapping[str, Any]) -> None:
        """A build host's ``built`` request: checked against what this
        controller asked for and against its registry, then recorded as
        its own build would be (0.21.0)."""
        from piceli.infra import provenance, remote_builds

        asked = dict(
            (self.state.get(remote_builds.STATE_KEY) or {}).get(str(body.get("id")))
            or {}
        )
        images = remote_builds.delivered(self.state, body, self._in_registry)
        host = str(body.get("host"))
        # 0.75.0: its engine works; the environment's fallback run ends.
        # 0.115.0: its quarantine for the build's sources ends; its time kept.
        remote_builds.host_delivered(
            self.state, host, asked.get("owner"), asked, self.clock()
        )
        receipt = body.get("receipt")
        receipt = receipt if isinstance(receipt, Mapping) else {}
        self._host_build_times(asked, receipt, host)
        # 0.22.0: where it was built, kept with the image.
        record = provenance.from_receipt(receipt, host)
        # 0.31.0: the owner's next step counts these as built there, with the
        # host (gitops builds, history): the step itself takes them cached.
        owned = str(asked.get("owner"))
        if owned.endswith(LATER_OWNER):  # 0.125.0: no step waits for them
            waits = (self.state.get("later") or {}).get(
                owned.removesuffix(LATER_OWNER)
            ) or {}
            pending = waits.setdefault("builds", {})
        else:
            pending = self.state.setdefault("delivered_builds", {}).setdefault(
                owned, {}
            )
        for name in images:
            pending[name] = {
                "started_at": receipt.get("started_at") or _iso(self.clock()),
                "finished_at": receipt.get("finished_at") or _iso(self.clock()),
                "state": "done",
                "host": host[:64],
                "via": "host",  # its times are the host build's (piceli.cycle)
            }
        # 0.76.0: the host build's steps, on its first image as a build Job's
        # (none from a builder before 0.76.0; invalid ones are dropped).
        steps = remote_builds.host_steps(body.get("steps"))
        if steps and images:
            pending[sorted(images)[0]]["steps"] = steps
        for name, item in images.items():
            extra: dict[str, Any] = {"host": host, "provenance": record}
            if item["platforms"]:
                extra = {"platforms": item["platforms"], **extra}
            if item.get("nodes"):  # 0.22.0: imported into these nodes
                extra.update(delivery="nodes", nodes=list(item["nodes"]))
            self._remember(
                name,
                item["key"],
                BuiltImage(item["pull_ref"], item["manifest_digest"], extra),
            )
        for signal in receipt.get("health") or ():
            if isinstance(signal, Mapping):
                self._record_health(host, "host", signal, "builder-serve")
        # 0.29.0: a rebuild asked for (piceli gitops build) is done for the
        # images delivered: the next step takes them instead of asking again.
        owner = asked.get("owner")
        owner = (self._envs().get(str(owner)) or {}).get("group") or owner
        rebuild = self.state.get("rebuild") or {}
        if owner in rebuild:
            left = sorted(set(rebuild[owner]) - set(images))
            if left:
                rebuild[owner] = left
            else:
                rebuild.pop(owner)
        self.log(
            f"build host {body.get('host')}: delivered {', '.join(sorted(images))}"
        )
        self._host_build_span(
            asked,
            host,
            "built",
            receipt,
            steps,
            {name: item["manifest_digest"] for name, item in images.items()},
        )
        # 0.114.0: an environment that applied it early is complete; it keeps
        # its single-platform images until its next change (no rollout).
        build = str(body.get("id"))
        for name, early in sorted(self._envs().items()):
            if build in _completing_builds(early):
                self._completed(name, early, build)
                if name == str(asked.get("owner")):
                    for image in images:  # its step already counted them
                        pending.pop(image, None)
                    if not pending:
                        (self.state.get("delivered_builds") or {}).pop(name, None)
        self._wake_waiting()

    def _build_stopped(self, body: Mapping[str, Any]) -> None:
        """0.142.0: a host stopped a build that nobody wants any more: say how
        long that took, and send its trace."""
        from piceli.infra import remote_builds

        entry = remote_builds.stopped(self.state, body)
        if entry is None:
            return  # wanted again meanwhile, or forgotten
        dropped = entry["dropped"]
        self.log(
            f"build host {body.get('host')}: stopped build {entry.get('id')} "
            f"({dropped['why']} at {dropped['at']}, stopped at "
            f"{body.get('finished_at')})"
        )
        # 0.143.0: with the steps it had done (none from an older host).
        steps = remote_builds.host_steps(body.get("steps"))
        self._host_build_span(entry, body.get("host"), "cancelled", body, steps)

    def _host_build_span(
        self,
        asked: Mapping[str, Any],
        host: Any,
        state: str,
        told: Mapping[str, Any],
        steps: list[dict[str, Any]] | None = None,
        images: Mapping[str, Any] | None = None,
    ) -> None:
        """0.142.0: a build host's build of ``asked`` ended: its own trace.
        ``told``: the host's answer (times, commits; ``early``, ``cause`` and
        ``stage`` of one that failed)."""
        from piceli.infra import remote_builds

        if asked.get("kind") in ("candidate-step",) or not asked.get("images"):
            return
        owners = [str(asked.get("owner") or ""), *map(str, asked.get("waiters") or ())]
        commits = told.get("commits")
        if not isinstance(commits, Mapping):
            commits = remote_builds.sources_of(asked)
        self.telemetry.image_build(
            {
                "id": asked.get("id"),
                "state": state,
                "builder": "host",
                "host": str(host or "?")[:64],
                "images": images or dict.fromkeys(asked["images"]),
                "platforms": list(asked.get("platforms") or ()),
                "environments": sorted(
                    {name.removesuffix(LATER_OWNER) for name in owners if name}
                ),
                "commits": dict(commits),
                "requested_at": asked.get("requested_at"),
                "claimed_at": (asked.get("claimed") or {}).get("at"),
                "started_at": told.get("started_at"),
                "steps_started_at": told.get("steps_started_at"),
                "finished_at": told.get("finished_at") or _iso(self.clock()),
                "steps": steps or [],
                "early": bool(told.get("early")),
                "cause": remote_builds.early_cause(told) if told.get("early") else None,
                "stage": told.get("stage"),
                "dropped_at": (asked.get("dropped") or {}).get("at"),
                "dropped_why": (asked.get("dropped") or {}).get("why"),
                # 0.143.0
                "queue": asked.get("queue"),
                "waited_for": asked.get("waited_for"),
                "taken_over": asked.get("taken_over"),  # 0.146.0
                **remote_builds.build_facts(told),
            }
        )

    def _cluster_build_span(
        self, env: str, images: Mapping[str, Any], error: Any = None
    ) -> None:
        """0.142.0: an in-cluster build Job ended: its own trace. ``images``
        are what it built; a failed one's record is on its ``error``."""
        builder = self.ports.builder
        if error is not None:
            job = getattr(error, "cluster_build", None)
            if not isinstance(job, Mapping):
                return  # not a build Job's failure (a host's has its own span)
            record: dict[str, Any] = {"started_at": job.get("started_at")}
            names = [str(name) for name in job.get("images") or ()]
            digests: dict[str, Any] = dict.fromkeys(names)
            steps = list(getattr(error, "steps", None) or ())
        else:
            record = {}
            for image in images.values():
                found = (getattr(image, "extra", None) or {}).get("provenance")
                if isinstance(found, Mapping) and found.get("builder") == "cluster-job":
                    record = dict(found)
            if not record:
                return  # taken from a train, or built on this machine
            names = sorted(images)
            digests = {name: images[name].manifest_digest for name in names}
            steps = list(self._builds.get(names[0], {}).get("steps") or ())
        began = str(record.get("started_at") or _iso(self.clock()))
        job_times = self._builds.get(names[0], {}).get("timings") if names else None
        waited = (job_times or {}).get("start_seconds")
        identity = hashlib.sha256(f"{began}:{','.join(names)}".encode()).hexdigest()
        self.telemetry.image_build(
            {
                "id": f"job-{identity[:16]}",
                "state": "built"
                if error is None
                else "cancelled"
                if (getattr(error, "details", None) or {}).get("outcome") == "cancelled"
                else "failed",
                "builder": "cluster-job",
                "host": record.get("host") or "cluster",
                "images": digests,
                "platforms": record.get("platforms") or (),
                "environments": [env],
                "commits": record.get("commits") or {},
                "requested_at": began,
                "claimed_at": _later(began, waited) if waited is not None else None,
                "started_at": _later(began, waited or 0),
                "steps_started_at": getattr(builder, "steps_started_at", None),
                "finished_at": record.get("finished_at") or _iso(self.clock()),
                "steps": steps,
                **(getattr(builder, "facts", None) or {}),  # 0.143.0
            }
        )

    def _platform_built(self, body: Mapping[str, Any]) -> None:
        """0.114.0: a build host's ``build-platform``: one platform of a
        wanted build is pushed. Checked like ``built``
        (:func:`remote_builds.platform_built`); the build stays wanted and
        the environment that asked for that platform early deploys it at its
        next step. Nothing is remembered under the build's change key: no
        other environment takes a single-platform image."""
        from piceli.infra import remote_builds

        entry = remote_builds.platform_built(
            self.state, body, self._in_registry, self.clock()
        )
        self.log(
            f"build host {body.get('host')}: {body.get('platform')} of "
            f"{', '.join(sorted(entry.get('images') or ()))} pushed; "
            f"{entry.get('early_owner')} applies it early"
        )
        record = self._envs().get(str(entry.get("early_owner")))
        if record is not None and record.get("reason") == WAITING:
            record["next_attempt_at"] = self.clock()
            # 0.124.0: what it waited for was this platform's build.
            now = _iso(self.clock())
            self._keep_host_times(record, entry, now, str(body.get("host")))

    def _completing(self) -> None:
        """0.114.0: environments that applied a build early while its other
        platforms build. Its wanted entry is kept (not pruned: no step asks
        for it any more); a build that failed, or was cancelled, fails the
        environment as a failed build does (``component-build-failed``)."""
        from piceli.infra import remote_builds

        wanted = self.state.get(remote_builds.STATE_KEY) or {}
        failures = self.state.get(remote_builds.FAILED_KEY) or {}
        now = self.clock()
        for name, record in sorted(self._envs().items()):
            if record.get("state") != "deployed":
                continue  # it steps again: the step clears `completing`
            for build in _completing_builds(record):
                entry = wanted.get(build)
                failure = (entry or {}).get("failed") or failures.get(build)
                if failure:
                    platform = (record.pop("completing", None) or {}).get("platform")
                    record["failed_stage"] = "build"
                    self.log(
                        f"{name}: build {build} failed after it applied "
                        f"{platform or 'one platform'} early"
                    )
                    error = remote_builds.failure_error(failure, build)
                    self._fail(record, error.code, error)
                    break
                if entry is None:  # dropped without an answer (not delivered)
                    self._completed(name, record, build, gone=True)
                else:
                    entry["asked_epoch"] = now  # still wanted: kept

    def _completed(
        self, name: str, record: dict[str, Any], build: str, *, gone: bool = False
    ) -> None:
        """0.114.0: the build ``record`` applied early ended: delivered
        (``built``), or ``gone`` (no longer wanted, without an answer)."""
        completing = dict(record.get("completing") or {})
        left = [item for item in _completing_builds(record) if item != build]
        if left:
            completing.update(build=left[0], builds=left)
            if len(left) == 1:
                completing.pop("builds", None)
            record["completing"] = completing
        else:
            record.pop("completing", None)
        self.log(
            f"{name}: build {build} "
            + ("is no longer wanted" if gone else "complete")
            + f"; it keeps its {completing.get('platform')} images until its "
            "next change"
        )

    def _host_build_times(
        self, asked: Mapping[str, Any], receipt: Mapping[str, Any], host: str
    ) -> None:
        """0.28.0: a host build's times (asked, claimed, built, delivered) on
        the environments that wait for it, for their cycles (piceli.cycle).
        0.124.0: on each of them, not only the last that asked, counted from
        when it began to wait; one that applied the build early already has
        its times (:meth:`_platform_built`)."""
        owner = str(asked.get("owner"))
        for name in sorted({owner, *map(str, asked.get("waiters") or ())}):
            record = self._envs().get(name)
            if record is None or str(asked.get("id")) in _completing_builds(record):
                continue
            if name != owner and record.get("reason") != WAITING:
                continue  # it moved on
            self._keep_host_times(record, asked, receipt.get("finished_at"), host)

    def _keep_host_times(
        self,
        record: dict[str, Any],
        asked: Mapping[str, Any],
        built_at: Any,
        host: str,
    ) -> None:
        """One environment's ``host_build``: a build that another one asked
        for earlier counts for it only from when it began to wait."""
        from piceli.cycle.record import epoch

        def since_it_waits(at: Any) -> Any:
            waits, then = epoch(record.get("waiting_since")), epoch(at)
            late = waits is not None and then is not None and then < waits
            return record["waiting_since"] if late else at

        record["host_build"] = {
            "host": host[:64],
            "requested_at": since_it_waits(asked.get("requested_at")),
            "claimed_at": since_it_waits((asked.get("claimed") or {}).get("at")),
            "built_at": since_it_waits(built_at),
            "delivered_at": _iso(self.clock()),
        }

    def _prebuilt(self, body: Mapping[str, Any]) -> None:
        """A merge train's ``prebuilt`` offer (0.26.0): checked and kept until
        a step's own change key asks for it (see
        :mod:`piceli.infra.remote_builds`)."""
        from piceli.infra import remote_builds

        cluster = getattr(self._composition, "cluster", None)
        controller = getattr(cluster, "controller", None)
        if not getattr(controller, "prebuilt", False):
            raise GitOpsError(
                "gitops-request-invalid",
                "this controller takes no prebuilt images (Controller(prebuilt=True))",
            )
        if getattr(controller, "delivery", "registry") == "nodes":
            raise GitOpsError(
                "gitops-request-invalid",
                "prebuilt images go through the registry; this controller "
                "delivers into the nodes",
            )
        registry = self.composition.registry
        names = remote_builds.offered(
            self.state,
            body,
            present=self._in_registry,
            repository=self._repository,
            components=self._offerable(),
            registry=getattr(registry, "host", None),
            now=self.clock(),
        )
        self.log(f"prebuilt offer from {body.get('host')}: {', '.join(names)}")
        self._wake_waiting()

    def _offerable(self) -> list[str]:
        """The images an offer may name: the composition's components and
        the images of its pipeline environments' build specs (read from the
        composition repository's checkout)."""
        names = {item.name for item in self.composition.components}
        checkout = None if self.repo is None else self.repo.checkout
        if checkout is None:
            return sorted(names)
        from piceli.infra.pipelines import load_spec, spec_paths

        for env in self.composition.environments:
            pipeline = getattr(env, "pipeline", None)
            if pipeline is None:
                continue
            try:
                for path, _build in spec_paths(pipeline, checkout):
                    spec = load_spec(
                        (checkout / path).read_bytes(),
                        path,
                        repo=self.repo.settings.name,  # type: ignore[union-attr]
                    )
                    names |= {image.name for image in spec.spec.images}
            except (CompositionError, OSError):
                continue
        return sorted(names)

    def _build_rank(self, name: str) -> int:
        """0.146.0: an environment's place by ``Controller(build_order=)``."""
        from piceli.infra.build_turns import rank

        cluster = getattr(self._composition, "cluster", None)
        controller = getattr(cluster, "controller", None)
        order = tuple(getattr(controller, "build_order", None) or ())
        group = (self._envs().get(name) or {}).get("group")
        return rank(order, [name, str(group or "")])

    def _wake_waiting(self) -> None:
        """Environments waiting for a build go at once, not at their next try."""
        for record in self._envs().values():
            if record.get("reason") == WAITING:
                record["next_attempt_at"] = self.clock()

    def _in_registry(self, pull_ref: str) -> bool:
        route = (
            getattr(self.ports.builder, "mirror_route", None)
            or getattr(self.ports.builder, "route", None)
            or getattr(getattr(self.ports.builder, "_mirror", None), "route", None)
        )
        if route is None:
            return True  # nothing to check against (no registry route)
        name, _, digest = pull_ref.partition("@")
        repository = name.split("/", 1)[1] if "/" in name else name
        from piceli.pipeline.backend import Backend

        try:
            return Backend().registry_has(route, repository, digest)
        except Exception:
            return False

    def _dev_report(self, body: Mapping[str, Any]) -> None:
        """0.148.0: a run, hold or command of a build host, as its client
        tells it (:mod:`piceli.dev.reports`): its trace."""
        from piceli.dev.reports import trace_of

        try:
            trace = trace_of(body, now=self.clock())
        except ValueError as error:
            raise GitOpsError("gitops-request-invalid", str(error)) from None
        self.telemetry.dev_report(trace)

    def _offer_reports(self) -> None:
        """0.148.0: clients leave reports only for a controller that has
        somewhere to send them; said once per start."""
        offer = getattr(self.channel, "offer_reports", None)
        if self._reports_offered or offer is None:
            return
        try:
            offer(self.telemetry.enabled)
            self._reports_offered = True
        except GitOpsError:
            pass  # the next poll says it

    def _requests(self) -> None:
        self._offer_reports()
        try:
            pending = self.channel.requests()
        except GitOpsError as error:
            self.state["last_error"] = error.code
            return
        served = set(self.state.get(SERVED_KEY) or ())
        # A stop and a start waiting together: the later one wins.
        ordered = sorted(
            pending.items(), key=lambda item: (str(item[1].get("at") or ""), item[0])
        )
        for key, body in ordered:
            if key in served:
                continue  # 0.141.0: served by an earlier poll, only not removed
            kind = body.get("kind")
            try:
                if kind == "approve":
                    if not self.nix.approve(body):  # 0.25.0: a NixRelease
                        self._approve(body)
                elif kind == "promote":
                    self._promote(body)
                elif kind == "sync":
                    self._sync(body)
                elif kind in {"stop", "start"}:
                    self._stop_request(body, start=kind == "start")
                elif kind == "cache-clear":
                    self._cache_clear(body)
                elif kind == "build-claim":
                    from piceli.infra import remote_builds

                    self._refuse_undeclared(body)
                    self._refuse_quarantined(str(body.get("host") or ""))
                    # 0.25.0: a publish proves the cache's key; 0.99.0: so
                    # does a candidate's rehearsal.
                    publish = self.nix.claimable(body.get("id"))
                    if publish is not None:
                        self.nix.check_claim(publish, body)
                    asked = (self.state.get(remote_builds.STATE_KEY) or {}).get(
                        str(body.get("id"))
                    )
                    if isinstance(asked, Mapping):  # 0.99.0: a candidate step
                        from piceli.gitops.candidate_steps import check_claim

                        check_claim(asked, body)
                    remote_builds.claim(self.state, body, self.clock())
                    if publish is not None:  # 0.26.0: credentials="controller"
                        self.nix.seal(publish, body, self._git_credential())
                elif kind == "built":
                    self._refuse_undeclared(body)
                    self._delivered(body)
                elif kind == "build-platform":  # 0.114.0: early apply
                    self._refuse_undeclared(body)
                    self._platform_built(body)
                elif kind == "prebuilt":
                    self._prebuilt(body)
                elif kind == "nix-published":
                    publish = self.nix.entry(body.get("id"))
                    if publish is not None and publish.get("candidate"):
                        self._candidate_answer(body, rehearsal=False)  # 0.99.0
                    else:
                        self.nix.published(body)
                elif kind == "nix-rehearsed":  # 0.99.0: a candidate's rehearsal
                    self._candidate_answer(body, rehearsal=True)
                elif kind == "nix-awaited":  # 0.133.0: a release run's host
                    self._refuse_undeclared(body)
                    self.release_runs.reported(body)
                elif kind in ("release-start", "release-resume"):  # 0.133.0
                    self.release_runs.request(key, body)
                elif kind == "candidate-step-done":  # 0.99.0
                    self._refuse_undeclared(body)
                    if not self.release_runs.stepped(body):  # 0.135.0: a run's
                        self._candidate_step_done(body)
                elif kind == "build-failed":
                    from piceli.infra import remote_builds

                    self._refuse_undeclared(body)
                    asked = dict(
                        (self.state.get(remote_builds.STATE_KEY) or {}).get(
                            str(body.get("id"))
                        )
                        or {}
                    )
                    handed_over = remote_builds.failed(self.state, body, self.clock())
                    self._host_build_span(
                        asked, body.get("host"), "failed", body,
                        remote_builds.host_steps(body.get("steps")),
                    )  # fmt: skip
                    if handed_over:
                        cause = remote_builds.early_cause(body)
                        self.log(
                            f"build host {body.get('host')}: handed build "
                            f"{body.get('id')} over before it ran "
                            f"({'container engine' if cause == 'engine' else 'source'}): "
                            f"{body.get('reason')}"
                        )
                        held = remote_builds.engine_hold(
                            self.state, str(body.get("host") or "?")[:64], self.clock()
                        )
                        if cause == "engine" and held is not None:
                            self.log(
                                "build health: "
                                + remote_builds.describe_engine(
                                    str(body.get("host")), held
                                )
                            )
                    again = (
                        (self.state.get(remote_builds.STATE_KEY) or {})
                        .get(str(body.get("id")), {})
                    )  # fmt: skip
                    if again.get("timed_out") and not again.get("failed"):  # 0.146.0
                        self.log(
                            f"build host {body.get('host')}: build {body.get('id')}: "
                            f"{TIMED_OUT}: {limit_text(again['timed_out'])}; "
                            "offered once more"
                        )
                    self._build_failed_health(body)
                    self._wake_waiting()
                    self._completing()  # 0.114.0: an early apply's build failed
                elif kind == "build-stopped":  # 0.142.0
                    self._refuse_undeclared(body)
                    self._build_stopped(body)
                elif kind == "build-standby":  # 0.29.0: builder serve --take-next
                    from piceli.infra import remote_builds

                    self._refuse_undeclared(body)
                    remote_builds.standby(self.state, body, self.clock())
                elif kind == "build-host-version":  # 0.33.0: builder serve
                    from piceli.infra import remote_builds

                    # Recorded as a sighting (controller.build_hosts) below;
                    # 0.89.0: another version starts its `upgrading` grace.
                    self._refuse_undeclared(body)
                    remote_builds.host_version(
                        self.state, body, _version(), self.clock()
                    )
                    if str(body.get("version") or "") != _version():
                        self.log(
                            f"build host {body.get('host')} runs piceli "
                            f"{body.get('version')}, this controller {_version()}: "
                            "it claims nothing until it runs the same version"
                        )
                elif kind == "build-host-lease":  # 0.89.0: an idle builder serve
                    # Only a sighting (controller.build_hosts, below); 0.103.0:
                    # with the host's hold, if any.
                    self._refuse_undeclared(body)
                    self._log_hold(body)
                elif kind == "rebuild":
                    self._rebuild(body)
                elif kind == "host-release":
                    self._release_host(body)
                elif kind == "build":  # 0.26.0: started by hand
                    if not self.nix.request(body):
                        self._build_env(body)
                elif kind == "build-cancel":
                    if not self.nix.cancel(str(body.get("name")), body.get("by")):
                        self._cancel_env(body)
                elif kind == "build-progress":
                    from piceli.infra import remote_builds

                    remote_builds.progress(self.state, body, self.clock())
                elif kind == "preview":  # 0.28.0: piceli env up|down BRANCH
                    self._preview(key, body)
                elif kind == "candidate":  # 0.83.0: piceli gitops candidate
                    self._candidate_request(body)
                elif kind == "alarm-test":  # 0.132.0: piceli gitops alarms test
                    self._alarm_test(key, body)
                elif kind == "dev-report":
                    self._dev_report(body)
                    continue  # no sighting of a builder
                else:
                    raise GitOpsError("gitops-request-invalid", "unknown request kind")
                self._host_seen(str(kind), body, ok=True)
            except GitOpsError as error:
                self._host_seen(str(kind), body, ok=False)
                remember_rejected(
                    self.state, refusal(key, body, error, _iso(self.clock()))
                )
                self.log(f"request {key}: {error} ({error.code})")
        # 0.133.0: what they changed is on the volume before they go, so a
        # crash here loses no approval and no answer of a build host. 0.141.0:
        # and in the status, so a wait finds an approval queued or served.
        try:
            retire_requests(
                self.state, self.state_dir, self.channel, pending, self._published
            )
        except GitOpsError as error:
            self.state["last_error"] = error.code

    def _preview(self, key: str, body: Mapping[str, Any]) -> None:
        """``piceli env up|down BRANCH`` (0.28.0): deploy the branch's head
        now (its offered images taken, see :mod:`piceli.infra.previews`), or
        tear its environment down until its next push."""
        from piceli.infra import previews

        rule = self.composition.branch_rule
        if rule is None:
            raise GitOpsError(
                "gitops-request-invalid",
                "the composition declares no Environment.per_branch(...) rule",
            )
        branch = previews.check_branch(body.get("branch"))
        fixed = {
            item.name
            for item in self.composition.environments
            if isinstance(item, Environment)
        }
        if branch == rule.branches.fallback or branch in fixed:
            raise GitOpsError(
                "gitops-request-invalid",
                f"{branch} deploys a named environment, not a preview",
            )
        heads = self._branch_heads(rule)
        at = _iso(self.clock())
        if body.get("action") == "down":
            if branch not in self._envs() and branch not in previews.on_request(
                self.state
            ):
                raise GitOpsError(
                    "gitops-request-invalid", f"branch {branch} has no preview"
                )
            previews.down(
                self.state, branch, heads.get(branch), reason="requested", at=at
            )
            previews.serve(self.state, key)
            self.log(f"{branch}: preview down requested")
            return
        if branch not in heads:
            raise GitOpsError(
                "gitops-request-invalid",
                f"no branch {branch} in the sources the branch environments follow",
            )
        try:
            rule.env_config().namespace_for(branch)
        except Exception as error:
            raise GitOpsError(
                "gitops-request-invalid", f"branch {branch} gives no namespace"
            ) from error
        previews.up(self.state, branch, listed=rule.branches.matches(branch), at=at)
        self.state["forced"][branch] = {"trigger": "preview"}
        self._preview_marks[branch] = key
        previews.serve(self.state, key)
        self.log(f"{branch}: preview requested")

    def _preview_poll(self) -> None:
        """Before the requests: forget held branches that moved or went, and
        hold down the branches merged into the fallback branch
        (``down_when_merged=True``). Only on a complete view of the sources."""
        from piceli.infra import previews

        rule = self.composition.branch_rule
        if rule is None:
            return
        keys = [source.key for source, items in rule.sources if BRANCH in items]
        if not keys or not set(keys) <= set(self.refs):
            return
        heads = self._branch_heads(rule)
        previews.forget(self.state, heads)
        if not rule.down_when_merged:
            return
        fallback = rule.branches.fallback
        live = [
            name
            for name in self._rule_branches(rule)
            if (self._envs().get(name) or {}).get("state") != "deleting"
        ]
        for key in keys:
            refs = self.refs[key]
            main = refs.branches.get(fallback)
            mine = [
                b
                for b in live
                if b in refs.branches and heads.get(b) == refs.branches[b]
            ]
            if main is None or not mine:
                continue

            def contained(commit: str, target: str, key: str = key) -> bool:
                self.sources.fetch(key)
                return self.sources.contains(key, target, commit)

            for branch in previews.merged(self.state, mine, heads, main, contained):
                previews.down(
                    self.state,
                    branch,
                    heads[branch],
                    reason="merged",
                    at=_iso(self.clock()),
                )
                self.log(f"{branch}: merged into {fallback}")

    def _mark_previews(self) -> None:
        """The served ``env up`` requests, on their records (after
        :meth:`_desired`, so the record's revision is the branch's head)."""
        for branch, key in self._preview_marks.items():
            record = self._envs().get(branch)
            if record is not None:
                record["preview_request"] = key
        self._preview_marks = {}

    def _preview_view(
        self, name: str, record: Mapping[str, Any]
    ) -> dict[str, Any] | None:
        """A branch record's ``preview`` in the status: its URL and the last
        ``env up`` request served for it."""
        from piceli.infra import previews

        rule = self._composition.branch_rule if self._composition else None
        if rule is None or record.get("kind") == "environment":
            return None
        if name in {
            item.name
            for item in self.composition.environments
            if isinstance(item, Environment)
        }:
            return None
        branch = str(record.get("branch") or name).split("@", 1)[0]
        try:
            namespace = rule.env_config().namespace_for(branch)
        except Exception:
            return None
        found = previews.url(rule.url, namespace[len(rule.prefix) :], namespace)
        view = {
            **(
                {"request": record["preview_request"]}
                if record.get("preview_request")
                else {}
            ),
            **({"url": found} if found else {}),
        }
        return view or None

    def wake_requested(self) -> bool:
        """Whether a request people make waits (0.28.0): the run loop polls
        at once instead of at the next ``poll_seconds``."""
        from piceli.infra.previews import WAKE_KINDS

        try:
            with self.publish_lock:
                pending = self.channel.requests()
        except Exception:  # never fail the loop on it
            return False
        return any(
            isinstance(body, Mapping) and body.get("kind") in WAKE_KINDS
            for body in pending.values()
        )

    def _log_hold(self, body: Mapping[str, Any]) -> None:
        """0.103.0: log a build host's hold (``piceli dev hold``) when its
        lease starts or ends one; :func:`remote_builds.seen` keeps it."""
        from piceli.infra.remote_builds import HOSTS_KEY

        host = str(body.get("host") or "")[:64]
        before = ((self.state.get(HOSTS_KEY) or {}).get(host) or {}).get("hold")
        hold = body.get("hold")
        hold = hold if isinstance(hold, Mapping) else None
        if (before or {}).get("until") == (hold or {}).get("until"):
            return
        if hold is not None:
            self.log(
                f"build host {host} is held by {hold.get('by')} until "
                f"{hold.get('until')}: {hold.get('reason')}; it claims nothing"
            )
        else:
            self.log(f"build host {host} is no longer held")

    def _host_seen(self, kind: str, body: Mapping[str, Any], *, ok: bool) -> None:
        """0.28.0: a build host's request is a sighting (``build_hosts``)."""
        from piceli.infra import remote_builds

        remote_builds.seen(self.state, kind, body, self.clock(), ok)

    def _approve(self, body: Mapping[str, Any]) -> None:
        name = str(body.get("env"))
        waiting = [
            record
            for key, record in self._envs().items()
            if (key == name or record.get("group") == name)
            and record.get("state") == "approval-required"
            and record.get("plan_hash") == body.get("plan_hash")
        ]
        if not waiting:
            raise GitOpsError(
                "gitops-approval-stale",
                "the environment is not waiting for that plan hash",
            )
        for record in waiting:  # every cluster of it waiting for that plan
            self._approved(record, body)

    def _approved(self, record: dict[str, Any], body: Mapping[str, Any]) -> None:
        self._set(
            record,
            state="pending",
            approved_hash=body["plan_hash"],
            attempts=0,
            next_attempt_at=None,
            reason=None,
            # Recorded as the run's approver in the history (additive).
            approval={
                "via": body.get("via") if body.get("via") in ("cli", "ui") else None,
                "at": _iso(self.clock()),
                # 0.16.0: since when the plan waited (the history's
                # ``approval_wait``).
                "requested_at": record.get("approval_required_since"),
                VIOLATIONS_KEY: record.get(VIOLATIONS_KEY) or [],
            },
        )
        record.pop("approval_required_since", None)
        self.telemetry.approved(record, body.get("via"))

    def _stop_request(self, body: Mapping[str, Any], *, start: bool) -> None:
        """``piceli env stop|start ENV``: remember (or forget) the owner's stop."""
        name = str(body.get("env") or "")
        group = self._group(name)
        instance = group[0] if group else None
        if instance is None or not isinstance(instance.env, Environment):
            raise GitOpsError(
                "gitops-request-invalid",
                "stop and start name a named environment of the composition",
            )
        if instance.env.chart is not None:
            raise GitOpsError(
                "gitops-env-stop-unsupported",
                f"{name} installs a Helm chart: stop and start do not apply to it",
            )
        if start:
            if instance.env.stopped:
                raise GitOpsError(
                    "gitops-env-stop-declared",
                    f"{name} is declared stopped (Environment(stopped=True)); "
                    "remove the declaration to start it",
                )
            if self.state["stops"].pop(name, None) is not None:
                # Recorded as the start's origin in the history (0.16.0).
                self.state["starts"][name] = {
                    "via": body.get("via")
                    if body.get("via") in ("cli", "ui")
                    else None,
                    "at": str(body.get("at") or _iso(self.clock()))[:32],
                }
            return
        self.state["starts"].pop(name, None)
        via = body.get("via") if body.get("via") in ("cli", "ui") else None
        at = body.get("at") if isinstance(body.get("at"), str) else None
        self.state["stops"][name] = {
            "via": via,
            "at": (at or _iso(self.clock()))[:32],
        }

    def _promote(self, body: Mapping[str, Any]) -> None:
        name = str(body.get("env") or "")
        group = self._group(name)
        instance = group[0] if group else None
        branch, commit = str(body.get("branch")), str(body.get("commit"))
        if instance is None or not isinstance(instance.env, Environment):
            raise GitOpsError(
                "gitops-promote-not-allowed",
                "promote names a named environment of the composition",
            )
        matches: list[tuple[str, str]] = []
        for source, items in instance.rules:
            refs = self.refs.get(source.key)
            if refs is None or not any(isinstance(i, Promote) for i in items):
                continue
            head = refs.branches.get(branch)
            if head is not None and head.startswith(commit):
                matches.append((source.key, head))
        if not any(
            any(isinstance(i, Promote) for i in items) for _, items in instance.rules
        ):
            raise GitOpsError(
                "gitops-promote-not-allowed",
                "the environment follows Promote() for none of its sources",
            )
        if len(matches) != 1:
            raise GitOpsError(
                "gitops-promote-unknown",
                "the commit is not the head of that branch in exactly one source the "
                "environment promotes from",
            )
        key, full = matches[0]
        self.state["promoted"].setdefault(name, {})[key] = {
            "ref": f"refs/heads/{branch}",
            "commit": full,
        }
        self.state["forced"][name] = {"trigger": f"promote {key}/{branch}@{full[:12]}"}

    def _sync(self, body: Mapping[str, Any]) -> None:
        from piceli.infra import remote_builds

        # 0.22.0: an explicit sync retries builds a host reported failed.
        remote_builds.clear_failures(self.state)
        env = body.get("env")
        # 0.25.0: a NixRelease publishes its newest tag now; a sync of every
        # environment also retries the failed releases.
        if self.nix.sync(str(env) if env else None) and env:
            return
        component = body.get("component")
        instances = self._instances()
        names = list(dict.fromkeys(item.group for item in instances))
        targets = names if not env else [str(env)]
        if env and str(env) not in names:
            raise GitOpsError("gitops-request-invalid", "sync names no environment")
        if component is not None:
            known = {item.name for item in self.composition.components}
            known |= {
                key
                for record in self._envs().values()
                for key in record.get("components") or {}
            }
            if component not in known:
                raise GitOpsError("gitops-request-invalid", "sync names no component")
        for name in targets:
            self.state["forced"][name] = {
                "trigger": "sync" + (f" {component}" if component else "")
            }
            if component is not None:
                rebuild = self.state.setdefault("rebuild", {})
                rebuild.setdefault(name, [])
                if component not in rebuild[name]:
                    rebuild[name].append(component)

    def _group_records(self, name: str) -> dict[str, dict[str, Any]]:
        return {
            key: record
            for key, record in self._envs().items()
            if key == name or record.get("group") == name
        }

    def _build_env(self, body: Mapping[str, Any]) -> None:
        """``piceli gitops build ENV`` (0.26.0): rebuild every image of the
        environment at the commit it follows and deploy it, through its
        usual plan and approval (``--ref`` may name that commit or ref)."""
        from piceli.infra import remote_builds

        name = str(body.get("name"))
        names = {item.group for item in self._instances()}
        if name not in names:
            raise GitOpsError(
                "gitops-request-invalid", "build names no NixRelease or environment"
            )
        if body.get("approve"):
            raise GitOpsError(
                "gitops-request-invalid",
                "an environment's plan is approved with piceli gitops approve",
            )
        records = self._group_records(name)
        ref = body.get("ref")
        if ref:
            known: set[str] = set()
            for record in records.values():
                known |= {str(v) for v in (record.get("revision") or {}).values()}
                for value in (record.get("refs") or {}).values():
                    text = str(value)
                    known |= {text, text.removeprefix("refs/heads/"),
                              text.removeprefix("refs/tags/")}  # fmt: skip
            if str(ref) not in known:
                raise GitOpsError(
                    "gitops-build-ref-unknown",
                    f"environment {name} builds the commit it follows, not {ref}: "
                    "promote another one with piceli promote",
                )
        remote_builds.clear_failures(self.state)
        components = {item.name for item in self.composition.components}
        for record in records.values():
            components |= set(record.get("components") or {})
        via = body.get("via") if body.get("via") in ("cli", "ui") else "cli"
        by = f" by {str(body['by'])[:120]}" if body.get("by") else ""
        self.state["forced"][name] = {"trigger": f"{via} build{by}"}
        rebuild = self.state.setdefault("rebuild", {})
        rebuild[name] = sorted(set(rebuild.get(name) or ()) | components)

    def _cancel_env(self, body: Mapping[str, Any]) -> None:
        """``piceli gitops cancel ENV`` (0.26.0): drop the image builds the
        environment waits for on build hosts; 0.42.0: and delete its
        in-cluster build Jobs."""
        from piceli.infra import cluster_builds, remote_builds
        from piceli.infra.nix_releases import NIX_KINDS

        name = str(body.get("name"))
        owners = set(self._group_records(name))
        owners |= {owner + LATER_OWNER for owner in owners}  # 0.125.0
        if not owners:
            raise GitOpsError(
                "gitops-request-invalid", "cancel names no NixRelease or environment"
            )
        wanted = self.state.get(remote_builds.STATE_KEY) or {}
        found = [
            key
            for key, entry in wanted.items()
            if entry.get("owner") in owners and entry.get("kind") not in NIX_KINDS
        ]
        jobs = cluster_builds.owned(self.state, owners)
        if not found and not jobs:
            raise GitOpsError(
                "gitops-build-not-running",
                f"environment {name} waits for no build on a build host or "
                "in the cluster",
            )
        for key in found:
            remote_builds.cancel(self.state, key, body.get("by"), self.clock())
        for key in jobs:
            cluster_builds.cancel(
                self.state, key, body.get("by"), self.clock(), self.ports.builder
            )
        self.log(
            f"{name}: build cancelled ({len(found)} wanted build(s) dropped, "
            f"{len(jobs)} build Job(s) deleted)"
        )

    # ------------------------------------------------------------ deploy
    def _repository(self, component: str) -> str:
        registry = self.composition.registry
        prefix = (getattr(registry, "repository", None) or self.composition.name).strip(
            "/"
        )
        return f"{prefix}/{component}"

    def _builder(self) -> Any:
        """The builder of this step: the in-cluster one, or (0.21.0,
        ``Controller(builds=("hosts", ...))``) the build hosts in front of it."""
        cluster = getattr(self._composition, "cluster", None)
        controller = getattr(cluster, "controller", None)
        order = tuple(getattr(controller, "builds", None) or ("cluster",))
        blocked = self._cluster_quarantine()
        from piceli.infra.cluster_builds import ClusterBuilds

        # 0.42.0: an in-cluster build Job is started, then looked at once
        # per poll; the loop never waits for it.
        jobs = ClusterBuilds(
            self.ports.builder,
            self.state,
            platforms=self.config.platforms,
            clock=self.clock,
            owner=lambda: self._step_env,
            held=self._builder_hold,
        )
        if "hosts" not in order:
            if blocked is not None:
                # 0.22.0: a quarantined builder node makes no images.
                return _Quarantined(self.ports.builder, blocked)
            return jobs
        from piceli.gitops.config import parse_duration
        from piceli.infra.remote_builds import HostBuilds

        return HostBuilds(
            jobs,
            self.state,
            platforms=self.config.platforms,
            order=order,
            host_wait=parse_duration(getattr(controller, "host_wait", "30m")),
            clock=self.clock,
            urls={key: source.url for key, source in self.sources.sources.items()},
            # 0.22.0: Controller(delivery="nodes") names every node and the
            # platform it runs; the hosts import into each of them.
            nodes={
                node.name: f"linux/{node.arch}"
                for node in getattr(cluster, "nodes", ())
            }
            if getattr(controller, "delivery", "registry") == "nodes"
            else None,
            cluster_blocked=self._cluster_quarantine,
            cluster_held=self._builder_hold,
            hold_ended=lambda: (
                float(self.state.get("builder_hold_ended") or 0)
                if self._held_node() is not None
                else 0.0
            ),
            owner=lambda: self._step_env,
            rank=self._build_rank,
            # 0.27.1: who the build is offered to (the waiting status says).
            hosts=[
                host.name
                for host in getattr(getattr(cluster, "dev", None), "hosts", ()) or ()
                if getattr(host, "kind", None) == "docker"
                and getattr(host, "runs", True)
            ],
        )

    # ------------------------------------------------------------ build health
    def _health_policy(self) -> tuple[int | None, float]:
        """``Controller(quarantine_after=, quarantine_window=)`` (0.22.0)."""
        from piceli.dev.model import QUARANTINE_AFTER, QUARANTINE_WINDOW
        from piceli.gitops.config import parse_duration

        cluster = getattr(self._composition, "cluster", None)
        controller = getattr(cluster, "controller", None)
        after = getattr(controller, "quarantine_after", QUARANTINE_AFTER)
        window = getattr(controller, "quarantine_window", QUARANTINE_WINDOW)
        return after, float(parse_duration(window))

    def _health_events(self, name: str) -> list[Any]:
        from piceli.dev.health import HealthEvent

        entry = (self.state.get("build_health") or {}).get(name) or {}
        return [
            HealthEvent.from_dict(item)
            for item in entry.get("events") or ()
            if isinstance(item, Mapping)
        ]

    def _quarantine_of(self, name: str) -> dict[str, Any] | None:
        from piceli.dev.health import quarantine

        after, window = self._health_policy()
        return quarantine(
            self._health_events(name), after=after, window=window, now=self.clock()
        )

    def _record_health(
        self, name: str, kind: str, signal: Mapping[str, Any], source: str
    ) -> None:
        """One health event for the build host or node ``name`` (0.22.0)."""
        from piceli.dev.health import event

        entry = self.state.setdefault("build_health", {}).setdefault(
            name, {"kind": kind, "events": []}
        )
        entry["kind"] = kind
        entry["events"] = [
            *(entry.get("events") or ()),
            event(signal, source, self.clock()).to_dict(),
        ][-50:]
        found = self._quarantine_of(name)
        self.log(
            f"build health: {kind} {name}: {signal.get('kind')}"
            + (f"; QUARANTINED: {found['reason']}" if found else "")
        )

    def _held_node(self) -> str | None:
        """0.151.0: the node that ``piceli dev hold`` holds through the cluster
        (``DevBuilds.node``), when build Jobs may run on it; ``None``: the
        composition declares none, or the Jobs run on other nodes."""
        from piceli.infra.cluster import BUILDER_LABEL, node_labels

        cluster = getattr(self._composition, "cluster", None)
        node = getattr(getattr(cluster, "dev", None), "node", None)
        if not node:
            return None
        pinned = dict(self.config.builder_selector or {}).get("kubernetes.io/hostname")
        if pinned:
            return str(node) if pinned == node else None
        builders = {
            item.name
            for item in getattr(cluster, "nodes", None) or ()
            if BUILDER_LABEL in node_labels(item)
        }
        return str(node) if not builders or node in builders else None

    def _read_builder_hold(self, now: float) -> None:
        """0.151.0, once per poll: the hold of the builder node
        (``piceli-dev-hold``), kept in the state with the time the last one
        ended. One that cannot be read now lasts until its own end."""
        from piceli.dev.hosts import hold_text, live_hold

        read = getattr(self.channel, "read_hold", None)
        if not callable(read):
            return
        before = self.state.get("builder_hold")
        try:
            found = live_hold(read(), now)
            self._hold_unread = False
        except Exception as error:  # a read never stops the poll
            found = live_hold(before, now)
            if not self._hold_unread:
                self._hold_unread = True
                self.log(f"the hold of the builder node is not readable: {error}")
        if found == before:
            return
        if found is not None:
            self.state["builder_hold"] = found
            if self._held_node() is not None:
                self.log(
                    f"the builder node is {hold_text(found)}; no image build Job "
                    "starts there"
                )
        else:
            del self.state["builder_hold"]
            self.state["builder_hold_ended"] = now
            if self._held_node() is not None:
                self.log("the builder node is no longer held")

    def _builder_hold(self) -> tuple[str, float] | None:
        """0.151.0: the builder node's live hold as a sentence and its end;
        ``None``: not held, or build Jobs do not run on the held node."""
        from piceli.dev.hosts import hold_end, hold_text, live_hold

        found = live_hold(self.state.get("builder_hold"), self.clock())
        node = self._held_node() if found is not None else None
        if found is None or node is None:
            return None
        return f"builder node {node} is {hold_text(found)}", hold_end(found)

    def _cluster_quarantine(self) -> str | None:
        """Why the cluster's builder node makes no images now, or ``None``."""
        for name, entry in sorted((self.state.get("build_health") or {}).items()):
            if entry.get("kind") != "node":
                continue
            found = self._quarantine_of(name)
            if found is not None:
                return (
                    f"the cluster builder node {name} is quarantined since "
                    f"{found['since']}: {found['reason']} (piceli gitops "
                    f"release-host {name} clears it)"
                )
        return None

    def _declared_hosts(self) -> list[str]:
        """The build hosts the loaded composition declares (0.29.0)."""
        cluster = getattr(self._composition, "cluster", None)
        dev = getattr(cluster, "dev", None)
        return sorted(
            str(getattr(host, "name", ""))
            for host in (getattr(dev, "hosts", ()) or ())
            if getattr(host, "kind", None) in ("docker", "native")
        )

    def _refuse_undeclared(self, body: Mapping[str, Any]) -> None:
        """0.29.0: when the composition declares build hosts, only they may
        claim, report or answer a build; a host it no longer declares is
        refused (its builder serve says so)."""
        declared = self._declared_hosts()
        host = str(body.get("host") or "")
        if declared and host not in declared:
            raise GitOpsError(
                "gitops-request-invalid",
                f"build host {host or '?'} is not declared in the composition "
                f"(it declares {', '.join(declared)}); stop its builder serve "
                f"(piceli builder uninstall --host {host or 'HOST'}) or declare it "
                "again in DevBuilds(hosts=[...])",
            )

    def _refuse_quarantined(self, host: str) -> None:
        found = self._quarantine_of(host) if host else None
        if found is not None:
            raise GitOpsError(
                "gitops-request-invalid",
                f"build host {host} is quarantined since {found['since']}: "
                f"{found['reason']} (piceli gitops release-host {host})",
            )

    def _job_failure_health(self, error: BaseException) -> None:
        """A failed in-cluster build whose output shows a machine-health
        signature counts against the node its Job ran on."""
        if getattr(error, "from_host", None):
            return  # counted when the host answered build-failed
        if getattr(error, "code", None) == "build-host-quarantined":
            return  # nothing ran
        from piceli.dev.pod import health_signal

        details = getattr(error, "details", None) or {}
        tail = str(getattr(error, "output_tail", "") or "") or str(
            (
                (details.get("outcome") or {}) if isinstance(details, Mapping) else {}
            ).get("log_tail")
            or ""
        )
        signal = health_signal(tail.splitlines()) if tail else None
        if signal is None:
            return
        cluster = getattr(self.ports.builder, "cluster", None)
        node = getattr(cluster, "node_name", None) or "cluster"
        self._record_health(str(node), "node", signal, "build-job")

    def _build_failed_health(self, body: Mapping[str, Any]) -> None:
        from piceli.dev.pod import health_signal

        signal = health_signal(str(body.get("log_tail") or "").splitlines())
        if signal is not None:
            self._record_health(
                str(body.get("host") or "?"), "host", signal, "build-failed"
            )

    def _release_host(self, body: Mapping[str, Any]) -> None:
        """``piceli gitops release-host NAME``: forget its health events."""
        from piceli.infra import remote_builds

        name = str(body.get("host") or "")
        entry = (self.state.get("build_health") or {}).pop(name, None)
        # 0.29.0: also the sources it could not fetch.
        sources = remote_builds.release_sources(self.state, name)
        if entry is None and not sources:
            raise GitOpsError(
                "gitops-request-invalid",
                f"no health events or source quarantine are recorded for {name}",
            )
        self.state["host_release"] = {"host": name, "at": _iso(self.clock())}
        self.log(f"build health: {name} released")

    def _health_status(self) -> dict[str, Any] | None:
        from piceli.dev.health import view

        after, window = self._health_policy()
        found = {
            name: {
                "kind": entry.get("kind"),
                **view(
                    self._health_events(name),
                    after=after,
                    window=window,
                    now=self.clock(),
                ),
            }
            for name, entry in sorted((self.state.get("build_health") or {}).items())
        }
        return found or None

    def _rebuild(self, body: Mapping[str, Any]) -> None:
        """``piceli gitops rebuild --host NAME [--since T]`` (0.22.0): every
        deployed image built on that host (or node) is built again, through
        each environment's usual plan, approval and checks."""
        from piceli.infra import provenance

        host = str(body.get("host") or "")
        if not host:
            raise GitOpsError("gitops-request-invalid", "rebuild names no host")
        try:
            since = provenance.parse_since(body.get("since"))
        except ValueError as error:
            raise GitOpsError("gitops-request-invalid", str(error)) from None
        found: dict[str, set[str]] = {}
        dropped = 0
        for key, record in self._envs().items():
            group = str(record.get("group") or key)
            for name, entry in (record.get("components") or {}).items():
                if not isinstance(entry, Mapping) or not provenance.built_on(
                    entry.get("provenance"), host, since
                ):
                    continue
                found.setdefault(group, set()).add(str(name))
                digest = entry.get("source_digest")
                if digest:
                    # Its cached build result goes: no environment reuses it.
                    path = self._cache_path(str(name), str(digest))
                    if path.exists():
                        path.unlink()
                        dropped += 1
        if not found:
            raise GitOpsError(
                "gitops-request-invalid",
                f"no deployed image was built on {host}"
                + (f" since {body.get('since')}" if since else ""),
            )
        for group, names in sorted(found.items()):
            self.state["forced"][group] = {"trigger": f"sync rebuild {host}"}
            rebuild = self.state.setdefault("rebuild", {}).setdefault(group, [])
            for name in sorted(names):
                if name not in rebuild:
                    rebuild.append(name)
        self.state["last_rebuild"] = {
            "host": host,
            "since": body.get("since"),
            "at": _iso(self.clock()),
            "envs": {group: sorted(names) for group, names in sorted(found.items())},
            "dropped": dropped,
        }
        self.log(
            f"rebuild of what {host} built: "
            + "; ".join(
                f"{g}: {', '.join(sorted(n))}" for g, n in sorted(found.items())
            )
        )

    def _cache_path(self, component: str, digest: str) -> Path:
        hexa = digest.split(":", 1)[-1]
        return self.state_dir / "components" / component / f"{hexa}.json"

    def _cached(self, component: str, digest: str) -> BuiltImage | None:
        found = read_json(self._cache_path(component, digest))
        if not isinstance(found, Mapping) or not found.get("pull_ref"):
            return self._from_offer(component, digest)
        return BuiltImage(
            str(found["pull_ref"]),
            str(found.get("manifest_digest") or ""),
            # 0.22.0: where it was built (provenance) comes back with it.
            {
                str(k): v
                for k, v in found.items()
                if k not in ("pull_ref", "manifest_digest")
            },
        )

    def _from_offer(self, component: str, digest: str) -> BuiltImage | None:
        """0.26.0: a train's offer under this exact change key (computed by
        this controller), its digest still in the registry: recorded and used
        as this controller's own build."""
        from piceli.infra import remote_builds

        offer = remote_builds.take_offer(self.state, component, digest)
        if offer is None or not self._in_registry(str(offer["pull_ref"])):
            return None
        extra: dict[str, Any] = {
            "host": offer.get("host"),
            "provenance": offer.get("provenance"),
            "prebuilt": True,
        }
        if offer.get("platforms"):
            extra = {"platforms": offer["platforms"], **extra}
        image = BuiltImage(str(offer["pull_ref"]), str(offer["manifest_digest"]), extra)
        self._remember(component, digest, image)
        train = (offer.get("provenance") or {}).get("train") or {}
        self.log(
            f"{component}: prebuilt image {image.manifest_digest[:19]} from "
            f"{offer.get('host')} taken"
            + (f" (train {train.get('name')} run {train.get('run')})" if train else "")
        )
        return image

    def _unused_offer(
        self,
        entry: dict[str, Any],
        component: str,
        key: str,
        sources: Mapping[str, str],
    ) -> None:
        """0.26.0: a component built although a train offered it: the
        offer's key is not this controller's, and the sources whose commits
        differ say why (``prebuilt`` in its status entry)."""
        from piceli.infra import remote_builds

        why = remote_builds.unused_offer(self.state, component, key, sources)
        if why is None:
            return
        entry["prebuilt"] = why
        differs = ", ".join(
            f"{name} {str(item['offered'] or '-')[:12]} offered, "
            f"{str(item['here'] or '-')[:12]} here"
            for name, item in why["differs"].items()
        )
        self.log(
            f"{component}: prebuilt offer not used, its key differs"
            + (f" ({differs})" if differs else " (same commits, other inputs)")
        )

    def _remember(self, component: str, digest: str, image: BuiltImage) -> None:
        self._keep_provenance(component, digest, image)
        write_json(self._cache_path(component, digest), image.to_dict())
        self._built.append(component)  # built (or mirrored) in this step
        self.telemetry.built(component, image.manifest_digest)

    def _keep_provenance(self, component: str, digest: str, image: BuiltImage) -> None:
        """0.86.0: an image already recorded under this change key keeps the
        provenance of its build. The same image delivered or looked up again
        for a newer commit (its inputs did not change) is not a build, so its
        record does not move to that commit; the run's history says which
        commits it is current for (``current_for``). A deliberate rebuild
        (``piceli gitops build``) records the new build as before."""
        rebuilt = any(
            component in names for names in (self.state.get("rebuild") or {}).values()
        )
        old = read_json(self._cache_path(component, digest))
        before = old.get("provenance") if isinstance(old, Mapping) else None
        if (
            not rebuilt
            and isinstance(before, Mapping)
            and before.get("host")
            and old.get("manifest_digest") == image.manifest_digest
        ):
            image.extra["provenance"] = dict(before)

    def _contracts(
        self, instance: _Instance, revision: Mapping[str, str]
    ) -> dict[str, ComponentContract]:
        contracts: dict[str, ComponentContract] = {}
        for component in self.composition.stack_of(instance.env):
            if component.source is None:
                contracts[component.name] = image_contract(
                    component.name,
                    dict(component.options.get("contract") or {}),  # type: ignore[call-overload]
                )
                continue
            key = component.source.key
            self.sources.fetch(key)
            contracts[component.name] = self.sources.contract(
                key, revision[key], component.name
            )
        return contracts

    def _deploy(self, record: dict[str, Any]) -> None:
        instance = self._instance(record["branch"])
        if instance is None:
            raise CompositionError(
                "composition-invalid", f"no environment {record['branch']!r}"
            )
        name = instance.group
        if hasattr(self.ports.builder, "environment"):
            # Its build Jobs are labelled with it (removed at its teardown).
            self.ports.builder.environment = name
        if hasattr(self.ports.builder, "attempt"):
            # A retry's build Job gets a name of its own (0.17.0).
            self.ports.builder.attempt = int(record.get("attempts") or 0) + 1
        if instance.env.pipeline is not None:
            self._deploy_pipeline(record, instance)
            return
        ports = self._ports_of(instance)
        revision: dict[str, str] = dict(record["revision"])
        contracts = self._contracts(instance, revision)
        from piceli.infra.render import check_needs

        check_needs(self.composition, instance.env, contracts)
        rebuild = set((self.state.get("rebuild") or {}).get(name) or ())
        previous: dict[str, Any] = dict(record.get("components") or {})
        now = _iso(self.clock())
        components: dict[str, dict[str, Any]] = {}
        images: dict[str, BuiltImage] = {}
        to_build: list[BuildItem] = []
        to_mirror: list[MirrorItem] = []
        for component in self.composition.stack_of(instance.env):
            contract = contracts[component.name]
            if component.source is None:
                digest = str(component.mirrored)
                commit = None
                source = None
            else:
                source = component.source.key
                commit = revision[source]
                digest = self.sources.digest(source, commit, contract)
            cached = (
                None
                if component.name in rebuild
                else self._cached(component.name, digest)
            )
            if cached is not None:
                images[component.name] = cached
            elif component.source is None:
                to_mirror.append(
                    MirrorItem(component.name, digest, self._repository(component.name))
                )
            else:
                assert commit is not None and source is not None
                to_build.append(
                    BuildItem(
                        component.name,
                        source,
                        commit,
                        digest,
                        contract,
                        self._repository(component.name),
                    )
                )
            components[component.name] = {
                "source": source,
                "commit": commit,
                **({"sources": {source: commit}} if source and commit else {}),
                "source_digest": digest,
                "digest": None if cached is None else cached.manifest_digest,
                "image": None if cached is None else cached.pull_ref,
                "state": "building" if cached is None else "pending",
                "health": (previous.get(component.name) or {}).get("health", "unknown"),
                "updated_at": now,
            }
            if cached is None and source and commit:
                self._unused_offer(
                    components[component.name], component.name, digest,
                    {source: commit},
                )  # fmt: skip
        record["components"] = components
        if to_build or to_mirror:
            self._stage(record, "build")  # show "building" while it runs
            self.telemetry.build_started(
                [item.component for item in to_mirror]
                + [item.component for item in to_build]
            )
        try:
            if to_mirror:
                mirrored = self._timed(
                    [item.component for item in to_mirror],
                    lambda: self.ports.builder.mirror(to_mirror),
                )
                for key, image in mirrored.items():
                    self._remember(
                        key, str(self.composition.component(key).mirrored), image
                    )
                    images[key] = image
            if to_build:
                built = self._timed(
                    [item.component for item in to_build],
                    lambda: self._builder().build(to_build, self.sources.checkout),
                )
                for item in to_build:
                    image = built[item.component]
                    self._remember(item.component, item.digest, image)
                    images[item.component] = image
                self._cluster_build_span(name, built)
        except BuildPending:
            raise  # a build host builds them: not failed (see _step)
        except Exception as error:
            for entry in components.values():
                if entry["state"] == "building":
                    entry["state"] = "failed"
            self._build_steps([], error)  # 0.76.0: a host's, the steps that ran
            self._cluster_build_span(name, {}, error)
            self._job_failure_health(error)
            raise
        (self.state.get("rebuild") or {}).pop(name, None)
        for key, entry in components.items():
            image = images[key]
            entry["digest"] = image.manifest_digest
            entry["image"] = image.pull_ref
            _provenance_of(entry, image)
            _index_of(entry, image)
            deployed = (previous.get(key) or {}).get("deployed_image")
            entry["deployed_image"] = deployed
            entry["state"] = "unchanged" if deployed == image.pull_ref else "rolling"
        refs = self._fill(
            instance, ports, {key: image.pull_ref for key, image in images.items()}
        )
        for key, entry in components.items():
            entry["image"] = refs.get(key, entry["image"])
            entry["state"] = (
                "unchanged" if entry["deployed_image"] == entry["image"] else "rolling"
            )
        pipeline = ports.pipeline(self.composition, instance.env, contracts, refs)
        namespace = ports.prepare_env(pipeline, instance.deploys_as)
        if namespace:
            record["namespace"] = namespace
        outcome = EnvOutcome.from_result(
            replan_stale(
                record,
                lambda approve: ports.env_up(
                    pipeline,
                    instance.deploys_as,
                    commit=str(record.get("commit") or ""),
                    revision=dict(record.get("revision") or {}),
                    receipt=None,
                    digests=None,
                    approve=approve,
                    on_stage=self._stage_event(record),
                ),
                policy=bool(instance.env.auto_approve),
                log=self.log,
            )
        )
        self._outcome(record, outcome)

    def _deploy_pipeline(self, record: dict[str, Any], instance: _Instance) -> None:
        """Build the changed images of a pipeline environment, mirror, deploy."""
        from piceli.infra.pipelines import (
            SpecBuildRequest,
            build_platforms,
            image_keys,
            key_of,
            load_spec,
            mirror_list,
            mirror_target,
            placement,
            spec_paths,
        )

        if self.repo is None or self.repo.checkout is None:
            raise CompositionError(
                "composition-invalid",
                "a pipeline environment needs the composition's repository "
                "(gitops enable records it)",
            )
        name = instance.group
        env = instance.env
        pipeline = env.pipeline
        ports = self._ports_of(instance)
        repo = self.repo.settings.name
        revision: dict[str, str] = dict(record["revision"])
        rebuild = set((self.state.get("rebuild") or {}).get(name) or ())
        previous: dict[str, Any] = dict(record.get("components") or {})
        now = _iso(self.clock())
        # 0.68.0: only the platforms of the nodes the pods can run on (on
        # the home cluster, whose nodes a delivery into the nodes reaches).
        cluster = getattr(self.composition, "cluster", None)
        declared = tuple(getattr(cluster, "nodes", ()) or ())
        placed = (
            placement(env, declared) if instance.cluster in (None, self._home) else None
        )
        delivery = getattr(getattr(cluster, "controller", None), "delivery", None)
        components: dict[str, dict[str, Any]] = {}
        images: dict[str, BuiltImage] = {}
        requests: list[SpecBuildRequest] = []
        early_of: dict[int, str | None] = {}  # 0.114.0: per request
        derive: list[tuple[Any, Any, Any]] = []
        for path, build in spec_paths(pipeline, self.repo.checkout):
            self.sources.fetch(repo)
            text = self.sources.read(repo, revision[repo], path)
            if text is None:
                raise CompositionError(
                    "composition-invalid",
                    f"the build spec {path} is not in {repo} at {revision[repo][:12]}",
                )
            facts = None if build.node_facts is None else build.node_facts.to_dict()
            spec = load_spec(text, path, repo=repo, facts=facts)
            # 0.74.0: a spec's declared build.platforms are all built (one
            # OCI index a release can copy by digest), see build_platforms.
            platforms = build_platforms(
                self.config.platforms,
                declared,
                placed,
                every_node=delivery == "nodes",
                declared=spec.spec.declared_platforms,
            )
            # 0.21: an image built for several platforms deploys as one index;
            # its key covers them all (one platform keeps its 0.20 key).
            platform = ",".join(platforms)
            keys = image_keys(spec, revision, self.sources, platform=platform)
            # 0.114.0: the platform it may apply as soon as it is built.
            early = (
                None
                if spec.spec.derived
                else _early_platform(env, declared, placed, delivery, platforms)
            )
            changed: dict[str, dict[str, str]] = {}
            for image in spec.spec.images:
                if image.name in components:
                    raise CompositionError(
                        "composition-invalid", f"two builds make image {image.name!r}"
                    )
                key = keys[image.name]
                cached = (
                    None if image.name in rebuild else self._cached(image.name, key.key)
                )
                if cached is None:
                    changed[image.name] = {
                        "repository": self._repository(image.name),
                        "key": key.key,
                    }
                else:
                    images[image.name] = cached
                primary, built_at = self._built_from(
                    previous.get(image.name), key, record.get("trigger"), repo, revision
                )
                components[image.name] = {
                    "source": primary,
                    "commit": built_at,
                    "sources": dict(sorted(key.sources.items())),
                    "source_digest": key.key,
                    "digest": None if cached is None else cached.manifest_digest,
                    "image": None if cached is None else cached.pull_ref,
                    "state": "building" if cached is None else "pending",
                    "health": (previous.get(image.name) or {}).get("health", "unknown"),
                    "updated_at": now,
                }
                if cached is None:
                    self._unused_offer(
                        components[image.name], image.name, key.key, key.sources
                    )
            for derived in spec.spec.derived:  # 0.89.0: appended, not built
                self._derived_entry(
                    spec, derived, keys, components, previous, images, record, rebuild
                )
                derive.append((spec, derived, keys[derived.name]))
            if changed:
                commits = {
                    source: revision[source] for source, _ in spec.contexts.values()
                }
                commits[repo] = revision[repo]
                urls = {key: self.sources.sources[key].url for key in commits}
                requests.append(
                    SpecBuildRequest(
                        path,
                        repo,
                        commits,
                        changed,
                        facts,
                        urls,
                        platforms=platforms,
                        nodes=placed,
                    )
                )
                early_of[len(requests) - 1] = early
        # 0.125.0: images that no workload uses build after the others.
        unused = (
            self._unused(requests, derive, rebuild)
            if delivery != "nodes" and instance.cluster in (None, self._home)
            else set()
        )
        later = unused if getattr(env, "early_apply", False) else set()
        after = [
            dataclasses.replace(
                request,
                images={k: v for k, v in request.images.items() if k in unused},
            )
            for request in requests
        ]
        requests = [
            dataclasses.replace(
                request,
                images={k: v for k, v in request.images.items() if k not in unused},
            )
            for request in requests
        ]
        if not later:  # 0.125.1: the same two builds, but it waits for both
            requests += after
        for image_name in later:
            components[image_name]["state"] = history.LATER
        to_mirror = [
            MirrorItem(ref, ref, mirror_target(self.composition, pipeline, ref))
            for ref in mirror_list(self.composition, pipeline)
            if self._cached("mirror", key_of(ref)) is None
        ]
        record["components"] = components
        if any(request.images for request in requests) or to_mirror:
            self._stage(record, "build")  # show "building" while it runs
            self.telemetry.build_started(
                [name for request in requests for name in request.images]
            )
        try:
            if to_mirror:
                for ref, image in self.ports.builder.mirror(to_mirror).items():
                    self._remember("mirror", key_of(ref), image)
            for position, request in enumerate(requests):
                if not request.images:
                    continue
                builder = self._builder()
                if early_of.get(position) and hasattr(builder, "early_platform"):
                    builder.early_platform = early_of[position]
                try:
                    built = self._timed(
                        sorted(request.images),
                        functools.partial(
                            builder.build_spec, request, self.sources.checkout
                        ),
                    )
                except EarlyBuilt as ready:
                    # 0.114.0: its nodes' platform is pushed: deployed now,
                    # never remembered under the (every platform) change key.
                    self._early.append(ready)
                    for image_name, image in ready.images.items():
                        images[image_name] = image
                        self._builds[image_name] = {
                            **self._builds.get(image_name, {}),
                            "state": "done",
                            "platform": ready.platform,
                            **({"host": ready.host[:64]} if ready.host else {}),
                        }
                    continue
                for image_name, wanted in request.images.items():
                    if image_name not in built:
                        raise CompositionError(
                            "component-build-failed",
                            f"the build returned no image {image_name!r}",
                        )
                    self._remember(image_name, wanted["key"], built[image_name])
                    images[image_name] = built[image_name]
                self._build_times(name, sorted(request.images))
                self._build_steps(sorted(request.images))
                self._cluster_build_span(name, built)
            now_derived = [item for item in derive if item[1].name not in later]
            if now_derived:
                self._derive(now_derived, images, components, rebuild, revision)
        except BuildPending:
            raise  # a build host builds them: not failed (see _step)
        except Exception as error:
            for entry in components.values():
                if entry["state"] == "building":
                    entry["state"] = "failed"
            self._build_steps([], error)
            self._cluster_build_span(name, {}, error)
            self._job_failure_health(error)
            raise
        (self.state.get("rebuild") or {}).pop(name, None)
        if later:
            self._ask_later(record, after, derive, later)
        for key, entry in components.items():
            if key in later:
                continue
            image = images[key]
            _image_entry(entry, image)
            if image.extra.get("early_platform"):  # 0.114.0: one platform yet
                entry["early_platform"] = str(image.extra["early_platform"])
            else:
                entry.pop("early_platform", None)
            deployed = (previous.get(key) or {}).get("deployed_image")
            entry["deployed_image"] = deployed
            entry["state"] = "unchanged" if deployed == image.pull_ref else "rolling"
        refs = self._fill(
            instance,
            ports,
            {key: image.pull_ref for key, image in images.items()},
            mirrors=mirror_list(self.composition, pipeline),
        )
        for key, entry in components.items():
            if key in later:
                continue
            entry["image"] = refs.get(key, entry["image"])
            entry["state"] = (
                "unchanged" if entry["deployed_image"] == entry["image"] else "rolling"
            )
        target = ports.pipeline_env(self.composition, env, refs)
        namespace = ports.prepare_env(target, instance.deploys_as)
        if namespace:
            record["namespace"] = namespace
        install = getattr(env, "chart", None)

        def up(approve: str | None) -> Any:
            if install is not None:  # 0.134.0: the client's Helm chart
                return self._chart_up(record, instance, install, target, refs, approve)
            return ports.env_up(
                target,
                instance.deploys_as,
                commit=str(record.get("commit") or ""),
                revision=dict(record.get("revision") or {}),
                receipt=None,
                digests=refs,
                approve=approve,
                on_stage=self._stage_event(record),
            )

        outcome = EnvOutcome.from_result(
            replan_stale(record, up, policy=bool(env.auto_approve), log=self.log)
        )
        self._outcome(record, outcome)
        if self._early and record.get("state") == "deployed":
            # 0.114.0: applied with its nodes' platform; the others build.
            builds = [item.build for item in self._early]
            record["completing"] = {
                "build": builds[0],
                **({"builds": builds} if len(builds) > 1 else {}),
                "platform": self._early[0].platform,
                "platforms_left": sorted(
                    {left for item in self._early for left in item.left}
                ),
                "since": _iso(self.clock()),
            }
            self.log(
                f"{record['branch']}: applied {self._early[0].platform} early; "
                f"{', '.join(record['completing']['platforms_left'])} still "
                "building"
            )

    def _chart_up(
        self,
        record: dict[str, Any],
        instance: _Instance,
        install: Any,
        target: Any,
        refs: Mapping[str, str],
        approve: str | None,
    ) -> Any:
        """One deploy of an ``Environment(chart=)`` (0.134.0), instead of
        ``env_up``: same approval, stages and result. It has no run journal,
        so what the history shows of the run is kept here."""
        revision = dict(record.get("revision") or {})
        deployed = record.get("deployed_revision")
        moved = bool(deployed and dict(deployed) != revision)

        def ran(run: dict[str, Any]) -> None:
            self._chart_run = run

        return self._ports_of(instance).chart_up(
            target,
            instance.deploys_as,
            install=install,
            images=refs,
            commit=str(record.get("commit") or ""),
            approve=approve,
            on_stage=self._stage_event(record),
            trigger="new-revision" if moved else "unverified",
            on_run=ran,
        )

    def _used_images(self) -> set[str] | None:
        """0.125.1: what the apps and checks of all environments name, when one
        of them has ``early_apply``. Environments of one build so ask for the
        same parts of it, and share them. ``None``: images are not told apart."""
        from piceli.infra.pipelines import used_images

        composition = self.composition
        if self._used is None or self._used[0] is not composition:
            found: set[str] | None = None
            envs = [e for e in composition.environments if e.pipeline is not None]
            if any(getattr(env, "early_apply", False) for env in envs):
                each = [used_images(env.pipeline) for env in envs]
                if None not in each:
                    found = {name for names in each for name in names or ()}
            self._used = (composition, found)
        return None if self._used[1] is None else set(self._used[1])

    def _unused(
        self,
        requests: Sequence[Any],
        derive: Sequence[tuple[Any, Any, Any]],
        rebuild: set[str],
    ) -> set[str]:
        """0.125.0: of the images to build (and those derived from them), the
        ones that no environment uses. An image asked for by name (``gitops
        build``) is never one of them."""
        to_build = {name for request in requests for name in request.images}
        used = self._used_images() if to_build else None
        if used is None:
            return set()
        used |= rebuild
        used |= {derived.base for _, derived, _ in derive if derived.name in used}
        unused = to_build - used
        return unused | {
            derived.name for _, derived, _ in derive if derived.base in unused
        }

    def _ask_later(
        self,
        record: dict[str, Any],
        requests: Sequence[Any],
        derive: Sequence[tuple[Any, Any, Any]],
        images: set[str],
    ) -> None:
        """0.125.0: keep what is left to build once the deploy goes on (see
        :meth:`_build_later`). One per environment: what an older deploy still
        waited for, and this one does not want, is given up."""
        name = str(record["branch"])
        revision = dict(record["revision"])
        components = record["components"]
        kept = self.state.setdefault("later", {})
        keys = {item: components[item]["source_digest"] for item in sorted(images)}
        before = kept.get(name) or {}
        same = before.get("keys") == keys
        if before and not same:
            self._later_ended(name, before, "superseded")
        since = before["since"] if same else _iso(self.clock())
        # The deploys that wait for them: also earlier ones of the same images.
        waiting = [item for item in before["for"] if item != revision] if same else []
        kept[name] = {
            "revision": revision,
            "for": [*waiting, revision][-16:],
            "keys": keys,
            "since": since,
            "requests": [
                {
                    item.name: getattr(request, item.name)
                    for item in dataclasses.fields(request)
                }
                for request in requests
                if request.images
            ],
            "derived": [
                {"spec": spec.path, "name": derived.name, "base": derived.base}
                for spec, derived, _ in derive
                if derived.name in images
            ],
        }
        record["later"] = {"images": sorted(images), "since": since}
        self.log(
            f"{name}: does not wait for {', '.join(sorted(images))} "
            "(used by no workload); built after the deploy"
        )

    def _build_later(self) -> None:
        """0.125.0: once per poll, one look at the images no deploy waits for."""
        for name, later in sorted((self.state.get("later") or {}).items()):
            if name not in self._envs():
                self.state["later"].pop(name)
                continue
            before, self._step_env = self._step_env, name + LATER_OWNER
            try:
                self._later_step(later)
            except BuildPending as waiting:
                if later.get("waiting_for") != str(waiting):
                    self.log(f"{name}: later: {waiting}")
                    later["waiting_for"] = str(waiting)
            except Exception as error:
                self._later_ended(name, later, "failed", error)
            else:
                self._later_ended(name, later, "done")
            finally:
                self._step_env = before

    def _later_step(self, later: Mapping[str, Any]) -> None:
        """Build (or look at the build of) what is left of ``later``."""
        from piceli.infra.pipelines import SpecBuildRequest

        for item in later["requests"]:
            left = {
                name: wanted
                for name, wanted in item["images"].items()
                if self._cached(name, wanted["key"]) is None
            }
            if not left:
                continue
            request = SpecBuildRequest(
                **{
                    **item,
                    "images": left,
                    "platforms": tuple(item["platforms"]),
                    "nodes": None if item["nodes"] is None else tuple(item["nodes"]),
                }
            )
            built = self._builder().build_spec(request, self.sources.checkout)
            for name, wanted in left.items():
                if name not in built:
                    raise CompositionError(
                        "component-build-failed",
                        f"the build returned no image {name!r}",
                    )
                self._remember(name, wanted["key"], built[name])
        self._derive_later(later)

    def _derive_later(self, later: Mapping[str, Any]) -> None:
        from piceli.infra.pipelines import image_keys, load_spec

        revision = dict(later["revision"])
        for item in later["requests"]:
            names = {d["name"] for d in later["derived"] if d["spec"] == item["spec"]}
            if not names:
                continue
            repo = item["repo"]
            text = self.sources.read(repo, revision[repo], item["spec"])
            if text is None:
                raise CompositionError(
                    "composition-invalid",
                    f"the build spec {item['spec']} is gone from {repo}",
                )
            spec = load_spec(text, item["spec"], repo=repo, facts=item["facts"])
            keys = image_keys(
                spec, revision, self.sources, platform=",".join(item["platforms"])
            )
            wanted = [
                (spec, derived, keys[derived.name])
                for derived in spec.spec.derived
                if derived.name in names
            ]
            images = {
                derived.base: self._cached(derived.base, keys[derived.base].key)
                for _, derived, _ in wanted
            }
            self._derive(
                wanted,
                cast("dict[str, BuiltImage]", images),
                {name: {} for name in names},
                set(),
                revision,
            )

    def _later_ended(
        self,
        name: str,
        later: Mapping[str, Any],
        state: str,
        error: Exception | None = None,
    ) -> None:
        """0.125.0: what ``later`` waited for is built, failed or given up:
        said in the environment's status and in its deploys of that revision."""
        self.state["later"].pop(name, None)
        record = self._envs()[name]
        components = record.get("components") or {}
        found: dict[str, dict[str, Any]] = {}
        for image_name, key in later["keys"].items():
            image = self._cached(image_name, key)
            entry = components.get(image_name) or {}
            current = entry.get("source_digest") == key and (
                entry.get("state") == history.LATER
            )
            entry = entry if current else {}
            if image is not None:
                _image_entry(entry, image)
            entry["state"] = "unchanged" if image is not None else state
            entry["updated_at"] = _iso(self.clock())
            found[image_name] = entry
        for revision in later["for"]:
            history.complete(self.state, name, revision, found, later.get("builds"))
        if record.get("revision") == later["revision"]:
            record.pop("later", None)
        self.log(f"{name}: later: {', '.join(later['keys'])}: {state}")
        if (
            error is not None
            and record.get("state") == "deployed"
            and record.get("revision") == later["revision"]
        ):
            record["failed_stage"] = "build"
            self._fail(record, step_reason(error), error)

    def _derived_entry(
        self,
        spec: Any,
        derived: Any,
        keys: Mapping[str, Any],
        components: dict[str, dict[str, Any]],
        previous: Mapping[str, Any],
        images: Mapping[str, BuiltImage],
        record: Mapping[str, Any],
        rebuild: set[str],
    ) -> None:
        """0.89.0: the status entry of a derived image, before its append.

        A derived image is made from the base image the environment already
        runs: when the base's key is the one it last recorded but its image
        record is gone, the base would be built again; that is refused
        (``derived-base-unrecorded``), never done silently.
        """
        if derived.name in components:
            raise CompositionError(
                "composition-invalid", f"two builds make image {derived.name!r}"
            )
        base, key = keys[derived.base], keys[derived.name]
        before = previous.get(derived.base) or {}
        if (
            derived.base not in images
            and derived.base not in rebuild
            and before.get("source_digest") == base.key
            and before.get("digest")
        ):
            raise CompositionError(
                "derived-base-unrecorded",
                f"image {derived.name!r} is derived from {derived.base!r}, whose "
                f"key is unchanged but whose recorded image is gone; rebuild it "
                f"on purpose (piceli gitops sync ENV --component {derived.base})",
            )
        cached = self._cached(derived.name, key.key)
        primary, built_at = self._built_from(
            previous.get(derived.name),
            key,
            record.get("trigger"),
            self.repo.settings.name if self.repo is not None else "",
            record["revision"],
        )
        components[derived.name] = {
            "source": primary,
            "commit": built_at,
            "sources": dict(sorted(key.sources.items())),
            "source_digest": key.key,
            "digest": None if cached is None else cached.manifest_digest,
            "image": None if cached is None else cached.pull_ref,
            "state": "building" if cached is None else "pending",
            "health": (previous.get(derived.name) or {}).get("health", "unknown"),
            "updated_at": _iso(self.clock()),
        }

    def _derive(
        self,
        wanted: list[tuple[Any, Any, Any]],
        images: dict[str, BuiltImage],
        components: dict[str, dict[str, Any]],
        rebuild: set[str],
        revision: Mapping[str, str],
    ) -> None:
        """0.89.0: append the derived images whose key (or base) changed to
        the base image recorded for the base's key, pinned by its digest, in
        the registry; no build. Others keep their recorded image."""
        from piceli.infra.pipelines import DeriveItem, derived_files

        items = []
        for spec, derived, key in wanted:
            base = images[derived.base]
            cached = (
                None if derived.name in rebuild else self._cached(derived.name, key.key)
            )
            pinned = (cached.extra.get("derived_from") or {}) if cached else {}
            if cached is not None and pinned.get("digest") == base.manifest_digest:
                images[derived.name] = cached
                continue
            name = base.pull_ref.partition("@")[0]
            items.append(
                DeriveItem(
                    derived.name,
                    self._repository(derived.name),
                    key.key,
                    derived.base,
                    name.split("/", 1)[1] if "/" in name else name,
                    base.manifest_digest,
                    derived_files(spec, derived, revision, self.sources),
                    spec.spec.source_date_epoch,
                    derived.labels,
                    dict(key.sources),
                )
            )
            components[derived.name]["state"] = "building"
        if not items:
            return
        append = getattr(self.ports.builder, "derive", None)
        if append is None:
            raise CompositionError(
                "component-build-unsupported",
                "this controller's builder cannot append derived images",
            )
        done = self._timed([item.component for item in items], lambda: append(items))
        for item in items:
            if item.component not in done:
                raise CompositionError(
                    "component-build-failed",
                    f"the append returned no image {item.component!r}",
                )
            self._remember(item.component, item.key, done[item.component])
            images[item.component] = done[item.component]

    def _timed(self, names: list[str], call: Callable[[], Any]) -> Any:
        """``call()`` (a build or mirror of ``names``), its times in the step's
        ``builds`` (0.16.0; images built by one call share its times)."""
        began = _iso(self.clock())
        state = "failed"
        result: Any = None
        try:
            result = call()
            state = "done"
            return result
        finally:
            for name in names:
                self._builds[name] = {
                    "started_at": began,
                    "finished_at": _iso(self.clock()),
                    "state": state,
                }
                # 0.31.0: which machine built it (the Job's node, the host).
                image = result.get(name) if isinstance(result, Mapping) else None
                found = (getattr(image, "extra", None) or {}).get("provenance")
                if isinstance(found, Mapping) and found.get("host"):
                    self._builds[name]["host"] = str(found["host"])[:64]
                if isinstance(found, Mapping) and found.get("builder") == "cluster-job":
                    # 0.42.0: a Job looked at over several polls started then.
                    self._builds[name]["started_at"] = str(
                        found.get("started_at") or began
                    )

    def _stage(self, record: dict[str, Any], stage: str) -> None:
        """Show the stage the step is in (0.17.0: ``in_progress.stage``)."""
        progress = record.get("in_progress")
        if not isinstance(progress, dict) or progress.get("stage") == stage:
            return
        progress.update(stage=stage, stage_since=_iso(self.clock()))
        self._publish()

    def _stage_event(self, record: dict[str, Any]) -> Callable[[Any], None]:
        """The pipeline runner's stage events, as :meth:`_stage` (never raises)."""

        def seen(event: Any) -> None:
            if (
                isinstance(event, Mapping)
                and event.get("event") == "stage"
                and event.get("state") == "running"
                and isinstance(event.get("stage"), str)
            ):
                try:
                    self._stage(record, event["stage"])
                except Exception:  # a status write never fails the deploy
                    pass

        return seen

    def _build_steps(self, names: list[str], error: Any = None) -> None:
        """0.75.0: a build's steps (each command's seconds, as a host build's
        receipt lists them) on its first image's ``builds`` entry: the
        builder's for ``names``, or those a failed build's ``error`` carries
        on its first failed image. ``piceli gitops builds`` shows them."""
        if error is not None:
            ran = getattr(error, "steps", None)
            names = sorted(
                key
                for key, item in self._builds.items()
                if key != "mirror" and item.get("state") == "failed"
            )[:1]
            found = {names[0]: list(ran)} if names and ran else {}
        else:
            found = getattr(self.ports.builder, "steps", None)
        if not isinstance(found, dict):
            return
        for name in names:
            steps = found.pop(name, None)
            if isinstance(steps, list) and steps and name in self._builds:
                self._builds[name]["steps"] = [
                    dict(item) for item in steps if isinstance(item, Mapping)
                ]

    def _build_times(self, env: str, names: list[str]) -> None:
        """Each image's timings from the builder (0.17.0), in ``builds`` and the log.

        The spec's commands build every image of one Job: ``shared_with``
        names the others, whose ``commands_seconds`` is the same time.
        """
        found = getattr(self.ports.builder, "timings", None)
        if not isinstance(found, Mapping):
            return
        for name in names:
            timings = found.get(name)
            if not isinstance(timings, Mapping) or name not in self._builds:
                continue
            values = {
                key: round(float(timings.get(key) or 0), 3)
                for key in ("commands_seconds", "assemble_seconds", "push_seconds")
            }
            # 0.23.0: a build Job's time outside its commands, when known.
            job = {
                key: round(float(timings[key]), 3)
                for key in ("job_seconds", "start_seconds", "fetch_seconds")
                if isinstance(timings.get(key), int | float)
            }
            others = [item for item in names if item != name]
            self._builds[name]["timings"] = {**values, **job}
            self._builds[name]["shared_with"] = others
            total = job.get("job_seconds") or round(sum(values.values()), 3)
            self.log(
                f"{env}: built {name} in {total}s ("
                + (f"start {job['start_seconds']}s, " if "start_seconds" in job else "")
                + (f"fetch {job['fetch_seconds']}s, " if "fetch_seconds" in job else "")
                + f"commands {values['commands_seconds']}s"
                + (f", shared with {', '.join(others)}" if others else "")
                + f"; assembly {values['assemble_seconds']}s, push "
                f"{values['push_seconds']}s)"
            )

    @staticmethod
    def _built_from(
        previous: Any,
        key: Any,
        trigger: Any,
        repo: str,
        revision: Mapping[str, str],
    ) -> tuple[str, str | None]:
        """``(source, commit)`` an image was built from: the source whose change
        triggered its build (``sources`` lists every source's commit).

        An image whose key did not change keeps the source and commit it was
        built at. A rebuilt one names the source whose commit changed (the
        run's trigger first when several did); on a first build, the trigger's
        source when the image reads it, else the first source it reads.
        """
        sources = dict(key.sources)
        before = previous if isinstance(previous, Mapping) else {}
        if (
            before.get("source_digest") == key.key
            and before.get("source") in sources
            and isinstance(before.get("commit"), str)
        ):
            return str(before["source"]), str(before["commit"])
        match = re.match(r"(?:push|tag) ([^/ ]+)/", trigger or "")
        triggered = match.group(1) if match else None
        found = before.get("sources")
        old: Mapping[str, Any] = found if isinstance(found, Mapping) else {}
        changed = [
            name
            for name in sorted(sources)
            if old.get(name) not in (None, sources[name])
        ]
        if triggered in changed or (not changed and triggered in sources):
            chosen = str(triggered)
        elif changed:
            chosen = changed[0]
        else:
            chosen = next(iter(sorted(sources)), repo)
        return chosen, sources.get(chosen) or revision.get(chosen)

    def _down_pipeline(self, env: EnvItem, ports: Any = None) -> Any:
        """A pipeline that only knows the environment (for env_down, env_stop)."""
        ports = ports or self.ports
        if env.pipeline is not None:
            return ports.pipeline_env(self.composition, env, {})
        return ports.pipeline(self.composition, env, {}, {})

    # ------------------------------------------------------------ clusters
    @property
    def _home(self) -> str | None:
        cluster = self.composition.cluster
        return None if cluster is None else cluster.name

    def _ports_for(self, cluster: str | None) -> Any:
        """The ports deploying to ``cluster`` (``None``: the 0.14 single cluster)."""
        if cluster is None:
            return self.ports
        get = getattr(self.ports, "for_cluster", None)
        if not callable(get):
            raise CompositionError(
                "composition-invalid",
                "this controller deploys to its own cluster only (several clusters "
                "need piceli gitops run with credentials of each)",
            )
        return get(cluster, home=cluster == self._home)

    def _ports_of(self, instance: _Instance) -> Any:
        return self._ports_for(instance.cluster)

    def _fill(
        self,
        instance: _Instance,
        ports: Any,
        refs: Mapping[str, str],
        mirrors: tuple[str, ...] = (),
    ) -> dict[str, str]:
        """The image references ``instance``'s cluster pulls (0.15).

        Another cluster than the home one pulls from its own registry: the
        images are copied there by digest (``ports.fill_registry``) and its
        references name that registry. ``mirrors`` are the environment's
        third-party images (their home copies are copied too).
        """
        if instance.cluster is None or instance.cluster == self._home:
            return dict(refs)
        cluster = self.composition.cluster_named(instance.cluster)
        registry = getattr(cluster, "registry", None)
        home = self.composition.registry
        if registry is None or home is None:
            raise CompositionError(
                "composition-invalid",
                f"cluster {instance.cluster!r} needs registry=Registry.in_cluster(...)",
            )
        wanted = dict(refs)
        repositories: dict[str, str] = {}
        if mirrors and instance.env.pipeline is not None:
            from piceli.infra.pipelines import mirror_target

            for ref in mirrors:
                digest = ref.rpartition("@")[2]
                source = mirror_target(self.composition, instance.env.pipeline, ref)
                key = f"mirror:{ref}"
                wanted[key] = f"{home.host}/{source}@{digest}"
                repositories[key] = mirror_target(
                    self.composition, instance.env.pipeline, ref, registry=registry
                )
        copied = dict(
            ports.fill_registry(
                wanted, home=home, registry=registry, repositories=repositories
            )
        )
        return {key: copied[key] for key in refs}

    def _outcome(self, record: dict[str, Any], outcome: EnvOutcome) -> None:
        self._last_outcome = outcome
        if outcome.namespace:
            record["namespace"] = outcome.namespace
        now = _iso(self.clock())
        components = record.get("components") or {}
        if outcome.state == "deployed":
            action = outcome.action or "deployed"
            rolled = self._rolled(components, action, self._step_run(outcome))
            for key, entry in components.items():
                if entry["state"] in {"rolling", "synced"}:
                    entry["state"] = "synced" if key in rolled else "unchanged"
                entry["deployed_image"] = entry["image"]
                entry["health"] = "healthy"
                entry["updated_at"] = now
            pruned = pruned_fields(outcome)
            if outcome.chart is not None:  # 0.134.0: the Helm release
                record["chart"] = dict(outcome.chart)
            else:
                record.pop("chart", None)
            self._set(
                record,
                **pruned,
                **expected_fields(record, outcome),
                state="deployed",
                last_sync=now,
                deployed_commit=record.get("commit"),
                deployed_revision=dict(record.get("revision") or {}),
                attempts=0,
                next_attempt_at=None,
                plan_hash=None,
                approved_hash=None,
                deployed_plan_hash=owner_approved(record),
                reason=None,
                failure=None,
                health="healthy",
                last_action=action,
                verification=(
                    verified(outcome, now)
                    if action != "unchanged"
                    else record.get("verification")
                ),
            )
            if action == "unchanged":
                self._settle_checks(record)
            changed = sorted(rolled)
            # ops#98: the line names the commits, as the push line does (a
            # restarted controller's log alone shows what was deployed).
            commits = _commits(record.get("revision"))
            verb = "verified" if action == "verified" else "deployed"
            trigger = (outcome.verification or {}).get("trigger")
            self.log(
                f"{record['branch']}: {verb}{f' {commits}' if commits else ''}"
                + (
                    f" ({_VERIFIED_WHY.get(str(trigger), 'checks changed')})"
                    if action == "verified"
                    else ""
                )
                + f"; rolled {', '.join(changed) or 'nothing'}"
            )
            line = pruned_line(record["branch"], pruned)
            if line:
                self.log(line)
        elif outcome.state == "approval-required":
            record.setdefault("approval_required_since", now)
            self._set(
                record,
                state="approval-required",
                plan_hash=outcome.plan_hash,
                approved_hash=None,
                next_attempt_at=None,
                reason=outcome.reason,
                failure=None,
                **{VIOLATIONS_KEY: list(outcome.violations)},
            )
            self.log(
                f"{record['branch']}: approval required{_at(record)}"
                f"{outside(record)}; "
                "piceli gitops approve "
                f"{record['branch']} {outcome.plan_hash}"
            )
        else:
            for entry in components.values():
                if entry["state"] == "rolling":
                    entry["state"] = "failed"
            self._fail(record, outcome.reason or "gitops-step-failed")

    @staticmethod
    def _rolled(
        components: Mapping[str, Any], action: str, run: Mapping[str, Any] | None
    ) -> set[str]:
        """The components a deploy actually rolled (new digest or new template).

        Nothing when it applied nothing (``verified``, ``unchanged``). A
        component rolled when its image digest changed (not its pull
        reference: the same digest under another registry name rolls
        nothing) or, with the run's plan, when its workload changed; a plan
        that changed no workload rolled nothing.
        """
        if action != "deployed":
            return set()

        def digest(reference: Any) -> str | None:
            return reference.rpartition("@")[2] if isinstance(reference, str) else None

        changed = {
            key
            for key, entry in components.items()
            if entry.get("deployed_image") is None
            or digest(entry.get("deployed_image")) != digest(entry.get("image"))
        }
        plan = (run or {}).get("plan")
        if not isinstance(plan, Mapping):
            return changed
        changes = [
            item for item in plan.get("changes") or [] if isinstance(item, Mapping)
        ]
        workloads = {
            str(item.get("name"))
            for item in changes
            if item.get("kind") in _ROLLING_KINDS
            and item.get("operation") not in {"delete", "no-op"}
        }
        complete = len(changes) >= int(plan.get("changes_total") or 0)
        if complete and not workloads:
            return set()
        return changed | (workloads & set(components))

    def _step_run(self, outcome: EnvOutcome | None) -> dict[str, Any] | None:
        """The run journal entry of the current deploy step (``None``: none).

        Its id when the deploy result named it; else the run its environment's
        journal created during the step (one environment deploys at a time).
        0.134.0: a chart environment has no journal; its run is the step's own.
        """
        from piceli.gitops import history

        if self._chart_run is not None:
            return self._chart_run

        record = self._envs().get(self._step_env or "")
        if record is None or self._step_started is None:
            return None
        try:
            if self._step_runs is None:
                self._step_runs = history.RunReader()
            runs = self._step_runs.runs(self._run_dirs(record))
        except (OSError, ValueError):
            return None
        run_id = getattr(outcome, "run_id", None)
        if run_id:
            return next((run for run in runs if run.get("run_id") == run_id), None)
        start = _seconds(self._step_started)
        for run in runs:  # newest first
            began = history._when(run.get("started_at")).timestamp()
            if start is not None and began >= start - 1:
                return run
        return None

    def _run_dirs(self, record: Mapping[str, Any]) -> list[Path]:
        """The run journal directories of one record (its cluster's state)."""
        from piceli.gitops import history

        cluster = record.get("cluster")
        namespace = record.get("namespace")
        return history.run_dirs(
            self._state_of(cluster if isinstance(cluster, str) else None),
            str(record.get("deploys_as") or record["branch"]),
            namespace if isinstance(namespace, str) else None,
        )

    def _checks(
        self, record: dict[str, Any], run: Mapping[str, Any] | None, trigger: Any
    ) -> None:
        """Keep the last checks a run of this environment executed (status ``checks``)."""
        outcome = self._last_outcome
        if (
            outcome is not None
            and getattr(outcome, "action", None) == "unchanged"
            and not getattr(outcome, "run_id", None)
        ):
            return  # a no-op runs no checks: never another run's (0.15.0)
        checks = (run or {}).get("checks")
        if not isinstance(checks, Mapping):
            return
        results = [
            item for item in checks.get("results") or [] if isinstance(item, Mapping)
        ]
        if not results:
            return  # skipped (no checks, release already verified): the last stand
        passed = sum(1 for item in results if item.get("passed"))
        record["checks"] = {
            "state": "passed"
            if checks.get("passed") and passed == len(results)
            else "failed",
            "passed": passed,
            "total": len(results),
            "results": [
                {
                    "name": str(item.get("name") or "check")[:128],
                    "passed": bool(item.get("passed")),
                    **({"code": str(item["code"])[:64]} if item.get("code") else {}),
                    # 0.19: why a check failed (its returned reason).
                    **(
                        {"detail": str(item["detail"])[:CHECK_DETAIL_CHARS]}
                        if not item.get("passed") and item.get("detail")
                        else {}
                    ),
                }
                for item in results
            ],
            "failed": [
                str(item.get("name") or "check")[:128]
                for item in results
                if not item.get("passed")
            ],
            "at": (run or {}).get("finished_at") or _iso(self.clock()),
            "trigger": trigger if isinstance(trigger, str) else None,
            "run_id": (run or {}).get("run_id"),
            "action": record.get("last_action")
            if record.get("state") == "deployed"
            else None,
            **(
                {"rollback": dict(checks["rollback"])}
                if isinstance(checks.get("rollback"), Mapping)
                else {}
            ),
        }
        if record["checks"]["state"] == "passed" and record.get("state") == "deployed":
            record["release_checks"] = {
                "images": _running_images(record),
                "checks": record["checks"],
            }

    @staticmethod
    def _settle_checks(record: dict[str, Any]) -> None:
        """A no-op deploy settles on the running release: show its checks.

        After a failed release was rolled back, a revert deploys nothing; the
        checks of the failed run are not the running release's (0.15.0). The
        last passing checks of the same images come back, else none.
        """
        checks = record.get("checks")
        if not isinstance(checks, Mapping) or checks.get("state") == "passed":
            return
        kept = record.get("release_checks")
        if isinstance(kept, Mapping) and kept.get("images") == _running_images(record):
            record["checks"] = dict(kept["checks"])
        else:
            record["checks"] = None

    def _degraded(self, record: dict[str, Any], verification: dict[str, Any]) -> None:
        """Failing checks on an unchanged release: keep it running, mark it degraded.

        Nothing was applied (the components' images did not change), so
        nothing is rolled back and no retry runs: the environment waits for
        a new revision or ``piceli gitops sync``, whose passing verification
        clears it.
        """
        now = _iso(self.clock())
        for entry in (record.get("components") or {}).values():
            if entry.get("state") == "rolling":
                entry["state"] = "synced"
            entry["deployed_image"] = entry.get("image")
            entry["updated_at"] = now
        self._set(
            record,
            state="deployed",
            last_sync=now,
            deployed_commit=record.get("commit"),
            deployed_revision=dict(record.get("revision") or {}),
            attempts=0,
            next_attempt_at=None,
            plan_hash=None,
            approved_hash=None,
            deployed_plan_hash=None,
            reason="pipeline-checks-failed",
            failure=None,
            health="degraded",
            last_action="verified",
            verification=verification,
        )
        names = (
            ", ".join(
                f"{item['check']}: {item['detail']}"
                if item.get("detail")
                else item["check"]
                for item in verification["failed"]
            )
            or "checks"
        )
        self.log(
            f"{record['branch']}: verification failed ({names}){_at(record)}; "
            "rolled nothing, the release keeps running"
        )

    def _teardown(self, record: dict[str, Any]) -> None:
        name = record["branch"]
        if record.get("removal"):
            self._remove_placement(record)
            return
        rule = self.composition.branch_rule
        if rule is None:
            self._forget(name)
            del self._envs()[name]
            return
        cluster = record.get("cluster")
        ports = self._ports_for(cluster)
        env: EnvItem = rule
        if cluster is not None:
            from piceli.envs.placement import placed

            found = next(
                (p for p in self.composition.placements_of(rule) if p.name == cluster),
                None,
            )
            env = rule if found is None else placed(rule, found)
        # No contracts: a pipeline that only knows the environment's settings.
        ports.env_down(
            self._down_pipeline(env, ports), record.get("deploys_as") or name
        )
        remove_env_dir(self._branch_dirs(rule, cluster), record.get("namespace"))
        self._lifecycle(record, "teardown", "removed", by="removed", via="controller")
        self._forget(name)
        del self._envs()[name]
        self.log(f"{name}: environment removed")

    def _branch_dirs(
        self, rule: BranchEnvironments, cluster: str | None = None
    ) -> Path:
        """Where the rule's branch environments keep their pipeline state."""
        return self._state_of(cluster) / "pipelines" / rule.name / "branches"

    def _state_of(self, cluster: str | None) -> Path:
        """The state directory of one cluster's pipelines (0.15: ``clusters/<name>``)."""
        return (
            self.state_dir if cluster is None else self.state_dir / "clusters" / cluster
        )

    def _remove_placement(self, record: dict[str, Any]) -> None:
        """Remove what Piceli created for an environment in a cluster it left."""
        name = record["branch"]
        cluster = str(record.get("cluster"))
        namespace = record.get("namespace")
        removed: dict[str, Any] = {"deleted": [], "kept": [], "namespace": "absent"}
        if isinstance(namespace, str) and namespace:
            ports = self._ports_for(cluster)
            removed = dict(
                ports.remove_placement(
                    namespace=namespace,
                    app=self.composition.name,
                    env=str(record.get("deploys_as") or record.get("group") or name),
                )
            )
        removals = self.state.setdefault("removals", [])
        removals.append(
            {
                "env": record.get("group") or name,
                "cluster": cluster,
                "namespace": namespace,
                "at": _iso(self.clock()),
                "deleted": len(removed.get("deleted") or ()),
                "kept": list(removed.get("kept") or ())[:50],
                "namespace_state": removed.get("namespace"),
            }
        )
        del removals[:-10]
        self._forget(name)
        del self._envs()[name]
        self.log(
            f"{name}: removed from cluster {cluster} ({len(removed.get('deleted') or ())} "
            f"object(s) deleted, {len(removed.get('kept') or ())} kept)"
        )

    #: Per-environment memory besides its record (keyed by environment name).
    _MEMORY = (
        "env_seen",
        "promoted",
        "forced",
        "rebuild",
        "stops",
        "declared_stops",
        "starts",
    )

    def _forget(self, name: str) -> None:
        """Drop what the controller remembers of a removed environment."""
        for key in self._MEMORY:
            memory = self.state.get(key)
            if isinstance(memory, dict):
                memory.pop(name, None)

    def _sweep(self) -> None:
        """Once per start: drop the state of environments that no longer exist.

        The memory (triggers, promotions, pending syncs) of environments the
        composition no longer has and no record names is dropped; a record
        of an environment that is no longer declared, with no branch rule
        left to tear it down, is dropped when its namespace is gone; the
        pipeline state of a branch namespace no record names is removed when
        the namespace is gone (``namespace_live`` answers ``False``). A live
        environment's state is never deleted.
        """
        live = getattr(self.ports, "namespace_live", None)
        alive = {item.name for item in self._instances()}
        records = self._envs()
        rule = self.composition.branch_rule
        dropped: list[str] = []
        if rule is None and live is not None:
            for name, record in list(records.items()):
                if name in alive or record.get("state") == "deleting":
                    continue
                namespace = record.get("namespace")
                if isinstance(namespace, str) and live(namespace) is False:
                    del records[name]
                    dropped.append(name)
        # Memory of an environment on several clusters is keyed by its group
        # (``edge``), its records by instance (``edge@<cluster>``): both are known.
        known = alive | {item.group for item in self._instances()} | set(records)
        for key in self._MEMORY:
            memory = self.state.get(key)
            if isinstance(memory, dict):
                for name in [n for n in memory if n not in known]:
                    del memory[name]
        removed: list[str] = []
        if rule is not None:
            keep = {
                str(r.get("namespace")) for r in records.values() if r.get("namespace")
            }
            removed = sweep_env_dirs(self._branch_dirs(rule), keep, live)
        if removed or dropped:
            self.log(
                f"removed the state of {len(removed) + len(dropped)} environment(s) "
                "that no longer exist"
            )

    def _idle(self) -> list[dict[str, Any]]:
        rule = self.composition.branch_rule
        limit = None if rule is None else rule.env_config().idle_stop_seconds
        if limit is None:
            return []
        fixed = {
            item.name
            for item in self.composition.environments
            if isinstance(item, Environment)
        }
        now = self.clock()
        found = []
        for name, record in self._envs().items():
            if name in fixed or record.get("state") != "deployed":
                continue
            pushed = _seconds(record.get("pushed_at"))
            at = record.get("next_attempt_at")
            if pushed is None or now - pushed < limit or (at is not None and at > now):
                continue
            found.append(record)
        return sorted(found, key=lambda r: r["branch"])

    def _stop(self, record: dict[str, Any]) -> None:
        rule = self.composition.branch_rule
        assert rule is not None
        instance = self._instance(record["branch"])
        env: EnvItem = rule if instance is None else instance.env
        try:
            ports = self._ports_for(None if instance is None else instance.cluster)
            ports.env_stop(
                self._down_pipeline(env, ports),
                record["branch"] if instance is None else instance.deploys_as,
            )
        except Exception as error:
            attempts = int(record.get("attempts") or 0) + 1
            self._set(
                record,
                reason=error_code(error),
                attempts=attempts,
                next_attempt_at=self.clock() + backoff(self.config, attempts),  # type: ignore[arg-type]
            )
            return
        self._set(
            record,
            state="stopped",
            deployed_plan_hash=None,
            reason="idle-stop",
            attempts=0,
            next_attempt_at=None,
            stopped_at=_iso(self.clock()),
        )
        self._lifecycle(
            record, "stop", "stopped", by="idle", via="controller", reason="idle-stop"
        )
        self.log(f"{record['branch']}: no push for a while; scaled to zero")

    def next_due(self) -> float | None:
        """The earliest time an environment's step is due again (0.23.0):
        the run loop wakes then, not only every ``poll_seconds`` (a 20 s
        ``host_wait`` waited a whole poll)."""
        times = [
            float(record["next_attempt_at"])
            for record in self._envs().values()
            if record.get("state") in {"pending", "retrying"}
            and record.get("next_attempt_at") is not None
        ]
        return min(times) if times else None

    def _due(self) -> list[dict[str, Any]]:
        now = self.clock()

        def ready(record: dict[str, Any]) -> bool:
            if record.get("state") not in {"pending", "retrying", "deleting"}:
                return False
            if record.get("state") != "deleting" and not record.get("revision"):
                return False
            if record.get("stop_failed"):
                return False  # to be stopped: never deployed meanwhile
            at = record.get("next_attempt_at")
            return at is None or at <= now

        return sorted(
            (r for r in self._envs().values() if ready(r)),
            key=lambda r: (
                r["state"] != "deleting",
                r.get("pushed_at") or "",
                r.get("group") or r["branch"],
                self._wave(r),
                r["branch"],
            ),
        )

    def _step(
        self, record: dict[str, Any], work: Callable[[dict[str, Any]], None]
    ) -> None:
        if self.busy:  # pragma: no cover - guarded by the tests
            raise RuntimeError("controller steps must not overlap")
        self.busy = True
        deploy = work == self._deploy
        started = (_iso(self.clock()), record.get("trigger"), record.get("approval"))
        self._built, self._last_outcome = [], None
        self._chart_run = None
        self._builds = {}
        self._early = []
        # 0.31.0: images a build host delivered for this environment since
        # its last step: built in this step, by that host.
        delivered = self.state.get("delivered_builds") or {}
        for key in {str(record.get("branch")), str(record.get("group") or "")}:
            for name, entry in (delivered.pop(key, None) or {}).items():
                if isinstance(entry, Mapping):
                    self._built.append(str(name))
                    self._builds[str(name)] = dict(entry)
        self._step_started, self._step_env = started[0], str(record.get("branch"))
        # 0.28.0: cycle metrics (piceli.cycle): the wait and the first step.
        self._waited_since = record.get("waiting_since")
        record.setdefault("first_step_at", started[0])
        record.pop("interrupted", None)  # a new step of it runs
        record.pop("failed_stage", None)
        record.pop("stopped", None)  # 0.41.0: this step may pass
        # 0.114.0: a new step ends what an early apply left to complete (it
        # applies early again, or deploys every platform, or waits).
        record.pop("completing", None)
        record.pop("later", None)  # 0.125.0: this step says what it leaves
        # Added in 0.15.0: the step shows in the status while it runs, not
        # only when the whole poll ends (a long rollout left it minutes stale).
        record["in_progress"] = {
            "action": work.__name__.lstrip("_"),
            "since": started[0],
        }
        self._publish()
        self.telemetry.step_started(record, work.__name__.lstrip("_"))
        pending = False
        try:
            work(record)
        except BuildPending as waiting:
            # 0.21: a build host builds it; look again at the next poll. No
            # attempt is counted and nothing goes to the history.
            pending = True
            for entry in (record.get("components") or {}).values():
                if entry.get("state") == "building":
                    entry["state"] = "waiting-build"
            self._set(
                record,
                state="retrying",
                reason=WAITING,
                # 0.23.0: at the next poll counted from this poll's start
                # (counted from the step's end it missed the next poll by a
                # fraction of a second, so a wait took two polls), or when
                # host_wait ends if that is sooner.
                next_attempt_at=min(
                    [
                        (self._poll_started or self.clock())
                        + float(self.config.poll_seconds),
                        *(
                            [waiting.retry_at + 0.5]
                            if waiting.retry_at is not None
                            else []
                        ),
                    ]
                ),
            )
            # 0.27.1: what it waits for (hosts, claim, fallback), kept fresh.
            if record.get("waiting_for") != str(waiting):
                self.log(f"{record['branch']}: {waiting}")
            record["waiting_for"] = str(waiting)
            if record.get("waiting_since") is None:
                record["waiting_since"] = _iso(self.clock())
        except Exception as error:  # one bad environment never stops the loop
            if isinstance(error, PipelineError | GitOpsError):
                self.log(f"{record['branch']}: {error}")  # registered, no secret
            failed = failed_verification(error, _iso(self.clock()))
            if failed is not None and record.get("state") != "deleting":
                self._degraded(record, failed)
            else:
                # 0.17.0: the stage the step failed in (gitops wait shows it).
                stage = (record.get("in_progress") or {}).get("stage")
                record["failed_stage"] = stage or (
                    "teardown" if record.get("state") == "deleting" else "prepare"
                )
                self._fail(record, step_reason(error), error)
        finally:
            self.busy = False
            record.pop("in_progress", None)
            if not pending:
                record.pop("waiting_since", None)
                record.pop("waiting_for", None)
                # 0.22.0: a step that ended without waiting wants no build.
                from piceli.infra import cluster_builds, remote_builds

                remote_builds.settle(
                    self.state,
                    str(record.get("branch")),
                    # 0.114.0: an early apply's build goes on (other platforms).
                    keep=[item.build for item in self._early],
                    now=self.clock(),
                )
                # 0.42.0: nor a build Job.
                cluster_builds.settle(
                    self.state, str(record.get("branch")), self.ports.builder
                )
            if deploy and not pending:
                self._record_step(record, *started)
            self.telemetry.step_finished(
                record, work.__name__.lstrip("_"), self._last_outcome
            )
            save_state(self.state_dir, self.state)
            self._publish()

    def _record_step(
        self,
        record: dict[str, Any],
        started: str,
        trigger: Any,
        approval: Any,
    ) -> None:
        """Remember the deploy step in the history; keep its pending plan."""
        from piceli.gitops import history

        outcome = self._last_outcome
        run = self._step_run(outcome)
        self._checks(record, run, trigger)
        if (
            approval is None
            and outcome is not None
            and record.get("state") == "deployed"
            and record.get("last_action") == "deployed"
            and record.get("deployed_plan_hash") is None
        ):
            # Applied without an owner's approval: the policy covered it
            # (the pipeline's auto_approve or the environment's); ``at``
            # (0.16.0) is when the run it approved was created.
            approval = {
                "via": "policy",
                "at": (run or {}).get("approved_at")
                or (run or {}).get("started_at")
                or started,
            }
        if record.get("state") == "approval-required" and outcome is not None:
            record["pending_plan"] = (
                {**dict(outcome.plan), "plan_hash": outcome.plan_hash}
                if outcome.plan is not None
                else {"plan_hash": outcome.plan_hash}
            )
        else:
            record.pop("pending_plan", None)
        finished = _iso(self.clock())
        record["cycle"] = self._cycle(record, started, finished, approval, run)
        history.remember(
            self.state,
            str(record["branch"]),
            history.event(
                record,
                started_at=started,
                finished_at=finished,
                trigger=trigger if isinstance(trigger, str) else None,
                approval=approval if isinstance(approval, Mapping) else None,
                outcome=outcome,
                built=[item for item in self._built if item != "mirror"],
                builds=self._builds,
                cycle=record["cycle"],
                chart_run=self._chart_run,
            ),
        )
        if record.get("state") != "approval-required":
            record.pop("approval_required_since", None)
        if record.get("state") == "deployed":
            record["failed_attempts"] = []  # kept by this run's history event
        if record.get("approved_hash") is None:
            record.pop("approval", None)  # used (or replaced by a new plan)

    def _cycle(
        self,
        record: dict[str, Any],
        started: str,
        finished: str,
        approval: Any,
        run: Mapping[str, Any] | None,
    ) -> dict[str, Any]:
        """0.28.0: the deploy step's cycle (piceli.cycle.record.deploy_cycle)."""
        from piceli.cycle.record import deploy_cycle

        state = record.get("state")
        last = record.get("cycle") or {}
        # A later step of a commit already running and checked (a sync, a
        # retry of its checks) is its own cycle, from that step's start.
        again = last.get("ok") and last.get("commit") == record.get("commit")
        first = record.get("first_step_at") or started
        if state in {"deployed", "failed"}:  # the cycle ended
            record.pop("first_step_at", None)
        return deploy_cycle(
            target=str(record["branch"]),
            commit=record.get("commit"),
            seen_at=started if again else record.get("pushed_at"),
            first_step_at=started if again else first,
            step_started_at=started,
            finished_at=finished,
            state=state,
            checked=state == "deployed" and record.get("health") != "degraded",
            approval=approval if isinstance(approval, Mapping) else None,
            waited_since=self._waited_since,
            host_build=record.pop("host_build", None),
            builds=self._builds,
            stages=(run or {}).get("stages"),
        )

    # ------------------------------------------------------------ poll
    def poll_once(self) -> dict[str, Any]:
        """One poll and the work it found; returns the published status."""
        now = self.clock()
        self._poll_started = now
        self.state["last_poll"] = _iso(now)
        if not self.recovered:
            self.recovered = True
            self._recover()
        self.sources.new_poll()
        failed: list[str] = []
        self.refs = {}
        for key in sorted(self.sources.remotes):
            failed += self._poll_source(key, now)
        if self.repo is not None:
            failed += self._load_composition(now)
        self._check_tokens(now)
        if failed:
            self.state["last_error"] = "gitops-git-failed"
            self.state["poll_failures"] = int(self.state.get("poll_failures") or 0) + 1
            # 0.19: why, masked (the first failing source's Git message).
            first = (self.state["sources"].get(failed[0]) or {}).get(
                "last_error_detail"
            )
            self.state["last_error_detail"] = f"{failed[0]}: {first}" if first else None
        else:
            self.state["last_error"] = None
            self.state["last_error_detail"] = None
            self.state["poll_failures"] = 0
        if self._composition is None:  # nothing to deploy before the first import
            self._alarms()
            return self._publish()
        self._read_builder_hold(now)
        self._preview_poll()
        self._requests()
        self._completing()  # 0.114.0: early applies whose build goes on
        self._build_later()  # 0.125.0: images that no deploy waits for
        self._desired()
        self._retry_judged()  # 0.101.2: after an upgrade
        self._mark_previews()
        # 0.99.0: a rehearsal release is published by its candidate only.
        rehearsed = set(getattr(self._candidate_setting(), "rehearse", ()) or ())
        self.nix.poll(
            [
                item
                for item in self.composition.nix_releases
                if item.name not in rehearsed
            ],
            self.refs,
            gate=self._promotion,
            lock=self._flake_lock,
            sources=[(source.key, source.url) for source in self.composition.sources],
        )
        self._release_poll()
        if not self.swept and not failed:  # only on a complete view of the sources
            self.swept = True
            try:
                self._sweep()
            except OSError as error:  # never fail a poll on it
                self.log(f"stale state not swept ({type(error).__name__})")
        self.state["baseline"] = True
        save_state(self.state_dir, self.state)
        self._stops()
        self._polled = {}
        for record in self._due():
            if not self._reachable(record):
                continue
            if record.get("state") == "deleting":
                self._step(record, self._teardown)
                continue
            gate = self._gate(record)
            if gate is not None:
                self._hold(record, gate)
                continue
            self._step(record, self._deploy)
        for record in self._idle():
            self._step(record, self._stop)
        self._probe_clusters()
        self._registry_usage(now)
        self._storage(now)
        # 0.22.0: wanted builds no step asked for in three polls are leftovers.
        from piceli.infra import remote_builds

        dropped = remote_builds.prune(
            self.state, self.clock(), max(3 * float(self.config.poll_seconds), 300.0)
        )
        if dropped:
            self.log(f"builds no longer wanted: {', '.join(sorted(dropped))}")
        # 0.42.0: build Jobs no step looked at for half an hour are stopped.
        from piceli.infra import cluster_builds

        stopped = cluster_builds.prune(
            self.state,
            self.clock(),
            max(3 * float(self.config.poll_seconds), 1800.0),
            self.ports.builder,
        )
        if stopped:
            self.log(f"build Jobs no longer wanted: {', '.join(sorted(stopped))}")
        self._candidate_poll()
        self._alarms()
        return self._publish()

    def _release_poll(self) -> None:
        """Move the release runs on (0.133.0); never fails a poll."""
        from piceli.gitops.release_runs import GAP_SECONDS, RunView

        try:
            self.release_runs.poll(
                RunView(
                    releases=self.composition.releases,
                    targets={item.name: item for item in self.composition.nix_releases},
                    refs=self.refs,
                    module=self.repo.settings.entry if self.repo is not None else None,
                    gap=max(3 * float(self.config.poll_seconds), GAP_SECONDS),
                    sources={item.key: item for item in self.composition.sources},
                    candidate=self._candidate_setting(),
                )
            )
        except Exception as error:  # never fail a poll on it
            self.log(f"release runs not evaluated ({type(error).__name__})")

    def _alarms(self) -> None:
        """Send this poll's alarms (0.28.0); never fails a poll."""
        if self.alarm_sender is None:
            return
        memory = self.state.setdefault("alarms", {})
        try:
            self.alarm_sender.run(
                memory, self.status(), self.clock(), _iso(self.clock())
            )
        except Exception as error:  # never fail a poll on it
            self.log(f"alarms not evaluated ({type(error).__name__})")

    def _alarm_test(self, key: str, body: Mapping[str, Any]) -> None:
        """``piceli gitops alarms test`` (0.132.0): one test message per
        target, answered at once in the status (a deploy may follow)."""
        from piceli.gitops.alarms import MAX_TESTS

        if self.alarm_sender is None:
            raise GitOpsError(
                "gitops-request-invalid", "the controller declares no alarm targets"
            )
        at = _iso(self.clock())
        results = self.alarm_sender.test(self.composition.name, at, body.get("target"))
        memory = self.state.setdefault("alarms", {})
        answer = {"request": key, "at": at, "targets": results}
        memory["tests"] = [*(memory.get("tests") or ()), answer][-MAX_TESTS:]
        self._publish()

    # ------------------------------------------------------------ reach, rollout
    def _contact(self, cluster: str, *, fresh: bool = False) -> dict[str, Any]:
        """Whether ``cluster``'s API answers (probed once per poll, or ``fresh``)."""
        polled = self._polled
        if not fresh and cluster in polled:
            return dict(polled[cluster])
        probe = getattr(self.ports, "probe_cluster", None)
        found: Mapping[str, Any] = {"reachable": True, "reason": None}
        if callable(probe):
            try:
                found = probe(cluster)
            except Exception:  # never fail a poll on it
                found = {"reachable": False, "reason": "cluster-unreachable"}
        now = _iso(self.clock())
        memory = self.state.setdefault("clusters", {})
        entry = dict(memory.get(cluster) or {})
        reachable = bool(found.get("reachable"))
        entry.update(
            reachable=reachable,
            reason=None
            if reachable
            else str(found.get("reason") or "cluster-unreachable"),
            checked_at=now,
        )
        if reachable:
            entry["last_contact"] = now
        memory[cluster] = entry
        polled[cluster] = entry
        if not reachable and self._last_reach.get(cluster) is not False:
            self.log(f"cluster {cluster}: unreachable ({entry['reason']})")
        elif reachable and self._last_reach.get(cluster) is False:
            self.log(f"cluster {cluster}: reachable again")
        self._last_reach[cluster] = reachable
        return dict(entry)

    @property
    def _last_reach(self) -> dict[str, bool]:
        return self._reach_memory

    def _remote(self, record: Mapping[str, Any]) -> str | None:
        cluster = record.get("cluster")
        if isinstance(cluster, str) and cluster != self._home:
            return cluster
        return None

    def _reachable(self, record: dict[str, Any]) -> bool:
        """Probe the record's cluster; an unreachable one is put off (not failed)."""
        cluster = self._remote(record)
        if cluster is None:
            return True
        contact = self._contact(cluster)
        if contact.get("reachable"):
            record.pop("unreachable_attempts", None)
            return True
        self._unreachable(record, contact)
        save_state(self.state_dir, self.state)
        return False

    def _unreachable(self, record: dict[str, Any], contact: Mapping[str, Any]) -> None:
        """Retry at the next poll that reaches it, without counting an attempt:
        the environment's other clusters go on, and it converges when back.

        No backoff: every poll probes the cluster anyway (one short request),
        and the record is only stepped once the probe answers.
        """
        tries = int(record.get("unreachable_attempts") or 0) + 1
        record["unreachable_attempts"] = tries
        self._set(
            record,
            state="deleting" if record.get("state") == "deleting" else "retrying",
            reason=str(contact.get("reason") or "cluster-unreachable"),
            next_attempt_at=None,
        )
        if tries == 1:
            self.log(
                f"{record['branch']}: cluster {record.get('cluster')} unreachable "
                f"({record['reason']}); retried when it answers"
            )

    def _probe_clusters(self) -> None:
        """Probe every other cluster this poll did not reach (``last_contact``)."""
        names = {
            cluster
            for record in self._envs().values()
            if (cluster := self._remote(record)) is not None
        }
        names |= {item.name for item in self.composition.remote_clusters}
        for name in sorted(names):
            if name not in self._polled:
                self._contact(name)

    def _wave(self, record: Mapping[str, Any]) -> int:
        """The rollout wave of a cluster's record (0 without a rollout)."""
        group, cluster = record.get("group"), record.get("cluster")
        env = self._declared(group)
        if env is None or env.rollout is None or not isinstance(cluster, str):
            return 0
        from piceli.envs.placement import waves

        names = [p.name for p in self.composition.placements_of(env)]
        for index, wave in enumerate(waves(names, env.rollout)):
            if cluster in wave:
                return index
        return 0

    def _declared(self, group: Any) -> EnvItem | None:
        """The declared environment (or branch rule) of a group of records."""
        if not isinstance(group, str):
            return None
        item = self.composition.environment(group)
        if item is not None:
            return item
        rule = self.composition.branch_rule
        return rule

    def _gate(self, record: Mapping[str, Any]) -> str | None:
        """``None`` (deploy), ``"wait"`` or ``"stop"``: the rollout order.

        A cluster of a later wave deploys a revision only when every cluster
        of the earlier waves runs that revision, healthy (its checks passed);
        a failure there (failed, rolled back, degraded or held) stops it.
        """
        index = self._wave(record)
        if index == 0:
            return None
        from piceli.envs.placement import waves

        group = str(record.get("group"))
        env = self._declared(group)
        assert env is not None
        names = [p.name for p in self.composition.placements_of(env)]
        revision = record.get("revision")
        for wave in waves(names, env.rollout)[:index]:
            for cluster in wave:
                peer = self._envs().get(f"{group}@{cluster}")
                if peer is None or peer.get("revision") != revision:
                    return "wait"
                if peer.get("state") in {"failed", "held"} or (
                    peer.get("state") == "deployed"
                    and peer.get("health") not in {None, "healthy"}
                ):
                    return f"stop:{cluster}"
                if not (
                    peer.get("state") == "deployed"
                    and peer.get("deployed_revision") == revision
                ):
                    return "wait"
        return None

    def _hold(self, record: dict[str, Any], gate: str) -> None:
        if gate == "wait":
            waiting = CompositionError(
                "rollout-waiting", "an earlier wave has not passed this revision"
            )
            if record.get("reason") != waiting.code:
                self._set(record, reason=waiting.code)
            return
        peer = gate.partition(":")[2]
        stopped = CompositionError("rollout-stopped", f"{peer} failed this revision")
        self._set(
            record,
            state="held",
            reason=stopped.code,
            held_by=peer,
            next_attempt_at=None,
        )
        self.log(
            f"{record['branch']}: held; {peer} did not pass this revision "
            "(the rollout stops until a new revision)"
        )

    def _registry_usage(self, now: float) -> None:
        """Measure the in-cluster registry's claim, at most every
        :data:`REGISTRY_USAGE_SECONDS` (published as ``controller.registry_usage``)."""
        measure = getattr(self.ports, "registry_usage", None)
        registry = self.composition.registry
        if (
            not callable(measure)
            or getattr(registry, "kind", None) != "cluster-registry"
        ):
            return
        last = self.state.get("registry_usage")
        last = last if isinstance(last, dict) else {}
        if now - float(last.get("measured_epoch") or 0) < REGISTRY_USAGE_SECONDS:
            return
        try:
            found = measure(registry)
        except Exception as error:  # never fail a poll on it
            self.log(f"registry use not measured ({type(error).__name__})")
            found = None
        self.state["registry_usage"] = {
            **(found or {"used_bytes": None, "used_source": None}),
            "measured_at": _iso(now),
            "measured_epoch": now,
        }

    def _storage(self, now: float) -> None:
        """0.35.0: nodes under disk pressure and the build caches against
        their budgets, read at most every :data:`STORAGE_SECONDS`
        (``controller.storage``; the alarms ``node-disk-pressure`` and
        ``cache-over-budget``). Never fails a poll."""
        record = self.state.setdefault("storage", {})
        report = getattr(self.ports.builder, "cache_report", None)
        if isinstance(report, Mapping):
            claim = f"{report.get('namespace')}/{report.get('claim')}"
            record.setdefault("caches", {})[claim] = {
                **_cache_view(report),
                "clear": "piceli gitops cache clear",
            }
            self.ports.builder.cache_report = None
        read = getattr(self.ports, "storage", None)
        if not callable(read) or now - float(record.get("checked_epoch") or 0) < (
            STORAGE_SECONDS
        ):
            return
        record["checked_epoch"] = now
        try:
            found = read()
        except Exception as error:  # never fail a poll on it
            self.log(f"storage not read ({type(error).__name__})")
            return
        from piceli.dev.model import CACHE_CLAIM, NAMESPACE

        record["nodes"] = dict(found.get("nodes") or {})
        dev = found.get("dev_cache") or {}
        caches = record.setdefault("caches", {})
        if isinstance(dev.get("used_bytes"), int):
            caches[f"{NAMESPACE}/{CACHE_CLAIM}"] = {
                **_cache_view(dev),
                "clear": "piceli dev cache clear",
            }
        record["checked_at"] = _iso(now)
        self._relieve(record, now)

    def _dev_builds(self) -> Any:
        """The composition's ``Cluster(dev=DevBuilds(...))`` with an
        in-cluster node, or ``None``."""
        cluster = getattr(self._composition, "cluster", None)
        dev = getattr(cluster, "dev", None)
        return dev if getattr(dev, "node", None) else None

    def _held_caches(self, nodes: Mapping[str, Any]) -> dict[str, tuple[str, Any]]:
        """The Piceli caches on a node under disk pressure (0.38.0): by cache,
        the node and how to evict it to its budget. A cache whose node is
        not pinned (``None``) counts when any node is under pressure."""
        from piceli.dev.model import CACHE_CLAIM, NAMESPACE

        pressed = {
            name for name, item in nodes.items() if _dict(item).get("disk_pressure")
        }
        if not pressed:
            return {}
        found: dict[str, tuple[str, Any]] = {}
        builder = self.ports.builder
        evict = getattr(builder, "evict_cache", None)
        if callable(evict):
            node = getattr(builder, "cache_node", None)
            if node is None or node in pressed:
                key = str(getattr(builder, "cache_key", "build-cache"))
                found[key] = (str(node or sorted(pressed)[0]), evict)
        dev = self._dev_builds()
        relieve = getattr(self.ports, "evict_dev_cache", None)
        if dev is not None and dev.node in pressed and callable(relieve):
            found[f"{NAMESPACE}/{CACHE_CLAIM}"] = (str(dev.node), lambda: relieve(dev))
        return found

    def _relieve(self, record: dict[str, Any], now: float) -> None:
        """0.38.0: a node under disk pressure that holds a Piceli cache.

        No run or build starts there, so the budget eviction they do never
        runs: the controller starts it itself (a critical-priority Job), at
        most once per poll window (:data:`STORAGE_SECONDS` or the poll, the
        longer), and records the result under ``storage.relief``. While the
        pressure lasts, ``storage.problem`` says so and the controller is
        ``degraded``."""
        from piceli.dev.model import CACHE_CLAIM, NAMESPACE

        held = self._held_caches(_dict(record.get("nodes")))
        if not held:
            record.pop("problem", None)
            return
        nodes = sorted({node for node, _evict in held.values()})
        record["problem"] = (
            f"node {', '.join(nodes)} is under disk pressure and holds the Piceli "
            f"cache {', '.join(sorted(held))}; nothing new runs there until it has "
            "space (Piceli evicts the cache to its budget; `piceli dev cache clear` "
            "or `piceli gitops cache clear` empties it)"
        )
        relief = _dict(record.get("relief"))
        window = max(float(STORAGE_SECONDS), float(self.config.poll_seconds))
        if now - float(relief.get("epoch") or 0) < window:
            return
        results: dict[str, Any] = {}
        caches = record.setdefault("caches", {})
        for key, (node, evict) in sorted(held.items()):
            try:
                outcome = dict(evict() or {})
            except Exception as error:  # never fail a poll on it
                code = getattr(error, "code", None) or type(error).__name__
                outcome = {
                    "state": "failed",
                    "reason": code,
                    "message": str(error)[:300],
                }
            report = outcome.pop("report", None) or outcome.pop("budget", None)
            entry: dict[str, Any] = {
                "node": node,
                "state": outcome.get("state"),
                **{
                    k: outcome[k]
                    for k in ("reason", "message", "job")
                    if outcome.get(k)
                },
            }
            if isinstance(report, Mapping):
                entry.update(
                    evicted=list(report.get("evicted") or ()),
                    freed_bytes=report.get("freed_bytes"),
                )
                if isinstance(report.get("used_bytes"), int):
                    view = _cache_view({**report, "at": report.get("at") or now})
                    clear = (
                        "piceli dev cache clear"
                        if key == f"{NAMESPACE}/{CACHE_CLAIM}"
                        else "piceli gitops cache clear"
                    )
                    caches[key] = {"clear": clear, **_dict(caches.get(key)), **view}
            results[key] = entry
            self.log(
                f"disk pressure on {node}: evicted cache {key} to its budget: "
                f"{entry.get('state')}"
                + (f" ({entry['reason']})" if entry.get("reason") else "")
            )
        record["relief"] = {"epoch": now, "at": _iso(now), "caches": results}

    def _check_tokens(self, now: float) -> None:
        """Warn before a GitHub token expires (0.19.0, best effort)."""
        from piceli.gitops import token_expiry

        record = self.state.setdefault("token", {})
        if now - float(record.get("checked_epoch") or 0) < token_expiry.CHECK_SECONDS:
            return
        record["checked_epoch"] = now
        found = None
        for key in sorted(self.sources.remotes):
            remote = self.sources.remotes[key]
            if not token_expiry.is_github(remote.url):
                continue
            expires = self.token_expiry(remote.credentials_dir)
            if expires is not None and (found is None or expires < found[1]):
                found = (key, expires)
        if found is None:
            record.update(expires_at=None, source=None)
            return
        key, expires = found
        record.update(expires_at=_iso(expires.timestamp()), source=key)
        days = (expires.timestamp() - now) / 86400
        if days < token_expiry.WARN_DAYS:
            self.log(
                f"source {key}: the Git token expires at {record['expires_at']} "
                "(gitops-token-expiring): renew it in the credentials Secret"
            )

    def _warnings(self, now: float) -> list[dict[str, Any]]:
        from piceli.gitops import token_expiry

        record = self.state.get("token") or {}
        expires = record.get("expires_at")
        if not expires:
            return []
        at = datetime.strptime(expires, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=UTC)
        if (at.timestamp() - now) / 86400 >= token_expiry.WARN_DAYS:
            return []
        return [
            {
                "code": "gitops-token-expiring",
                "source": record.get("source"),
                "expires_at": expires,
            }
        ]

    def _poll_source(self, key: str, now: float) -> list[str]:
        """``git ls-remote`` one source; ``[key]`` when it failed."""
        entry = self.state["sources"].setdefault(key, {})
        try:
            refs = self.sources.ls_remote(key)
        except GitOpsError as error:
            detail = str(error)
            if entry.get("last_error_detail") != detail:
                # Once per change, not every poll (0.19: a revoked token was
                # a 30-hour silent outage).
                self.log(f"source {key}: {detail} ({error.code})")
                self.telemetry.git_failed(key, error.code, detail)
            entry.update(last_error=error.code, last_error_detail=detail)
            return [key]
        if entry.get("last_error"):
            self.log(f"source {key}: git works again")
        entry.pop("last_error_detail", None)
        self.refs[key] = refs
        entry.update(
            url=self.sources.sources[key].url,
            refs=describe_refs(refs, self._followed_refs(key, refs)),
            last_poll=_iso(now),
            last_error=None,
        )
        # 0.99.0, only when declared: the paths whose pushes start no run.
        records = self._records_of(key)
        if records:
            entry["records"] = list(records)
        else:
            entry.pop("records", None)
        return []

    def _load_composition(self, now: float) -> list[str]:
        """Import the composition at its branch's head when it moved; new sources' refs.

        A module that fails to import (or is invalid) is recorded with its
        code and not retried until the branch moves again or the controller
        runs another version (0.27.1: a newer version may import what an
        older one could not); the previous composition keeps deploying,
        also after a restart (0.27.1: the last good commit is imported
        again; before, a restarted controller deployed nothing and read no
        requests).
        """
        assert self.repo is not None
        settings = self.repo.settings
        entry = self.state["composition"]
        entry.update(source=settings.name, branch=settings.branch, entry=settings.entry)
        refs = self.refs.get(settings.name)
        if refs is None:
            return []
        commit = refs.branches.get(settings.branch)
        if commit is None:
            entry["error"] = "composition-ref-unresolved"
            return []
        if commit == self.repo.commit:
            return []
        if entry.get("failed") == commit and entry.get("failed_version") == _version():
            return self._load_last_good(now)
        try:
            composition = self._import_composition(commit)
        except (CompositionError, GitOpsError) as error:
            entry.update(error=error.code, error_detail=str(error))
            if isinstance(error, CompositionError):
                entry.update(failed=commit, failed_version=_version())
            self.log(f"composition at {commit[:12]}: {error} ({error.code})")
            return self._load_last_good(now)
        if self._composition is not None:
            self.log(f"composition {settings.name}@{commit[:12]}: re-rendering")
        entry.update(
            commit=commit,
            failed=None,
            failed_version=None,
            error=None,
            error_detail=None,
            loaded_at=_iso(now),
        )
        return self._adopt(composition, now)

    def _import_composition(self, commit: str) -> Composition:
        assert self.repo is not None
        settings = self.repo.settings
        composition = self.repo.load(commit)
        clash = [
            s.key
            for s in composition.sources
            if s.key == settings.name and s.url != settings.url
        ]
        if clash:
            raise CompositionError(
                "composition-invalid",
                f"a source is named {settings.name!r} like the composition's "
                "repository but has another URL",
            )
        return composition

    def _load_last_good(self, now: float) -> list[str]:
        """The head failed to import: with nothing loaded (a restart), import
        the last good commit again so it keeps deploying (0.27.1)."""
        assert self.repo is not None
        good = self.state["composition"].get("commit")
        if self._composition is not None or not good:
            return []
        try:
            composition = self._import_composition(str(good))
        except (CompositionError, GitOpsError) as error:
            self.log(f"composition at {str(good)[:12]} (last good): {error}")
            return []
        self.log(f"composition: deploying the last good commit {str(good)[:12]}")
        return self._adopt(composition, now)

    def _adopt(self, composition: Composition, now: float) -> list[str]:
        """Deploy ``composition`` from now on; new sources' refs."""
        self._composition = composition
        failed: list[str] = []
        for source in composition.sources:
            if source.key not in self.sources.remotes:
                self.sources.add(source)
                failed += self._poll_source(source.key, now)
        return failed

    def _composition_problem(self) -> str | None:
        """Why the composition's head is not what deploys (0.27.1), or ``None``."""
        if self.repo is None:
            return None
        entry = self.state.get("composition") or {}
        failed = entry.get("failed")
        if not failed and self._composition is not None:
            return None
        if not failed:
            if not entry.get("error"):
                return None
            return (
                f"the composition is not loaded ({entry.get('error')}: "
                f"{entry.get('error_detail') or 'no detail'}); nothing deploys"
            )
        why = entry.get("error_detail") or entry.get("error") or "no detail"
        text = f"composition at {str(failed)[:12]} failed to import ({why})"
        if self._composition is not None and self.repo.commit:
            return text + f"; deploying the last good commit {self.repo.commit[:12]}"
        return text + "; nothing deploys"

    def _followed_refs(self, key: str, refs: RemoteRefs) -> set[str]:
        wanted: set[str] = set()
        if self.repo is not None and key == self.repo.settings.name:
            wanted.add(f"refs/heads/{self.repo.settings.branch}")
        if self._composition is None:
            return wanted
        for item in self.composition.environments:
            for source, rules in item.sources:
                if source.key != key:
                    continue
                for rule in rules:
                    if rule == BRANCH and isinstance(item, BranchEnvironments):
                        wanted |= {
                            f"refs/heads/{b}"
                            for b in refs.branches
                            if item.branches.matches(b) or b == item.branches.fallback
                        }
                    elif isinstance(rule, Branch):
                        wanted.add(f"refs/heads/{rule.name}")
                    elif isinstance(rule, Promote):
                        # `piceli promote ENV BRANCH@SHA` picks any branch head.
                        wanted |= {f"refs/heads/{b}" for b in refs.branches}
                    elif isinstance(rule, Tag):
                        wanted |= {
                            f"refs/tags/{t}"
                            for t in refs.tags
                            if fnmatch.fnmatchcase(t, rule.pattern)
                        }
        return wanted

    def status(self) -> dict[str, Any]:
        """The published status (``piceli.gitops-status.v1`` with composition keys)."""
        envs = {
            name: {
                k: v
                for k, v in record.items()
                if k not in ("approved_hash", "release_checks")
            }
            for name, record in sorted(self._envs().items())
        }
        for name, record in envs.items():
            record["components"] = {
                key: {k: v for k, v in entry.items() if k != "deployed_image"}
                for key, entry in (record.get("components") or {}).items()
            }
            record.pop("preview_request", None)
            # Added in 0.28.0: the preview's URL and last env up request.
            preview = self._preview_view(name, self._envs()[name])
            if preview:
                record["preview"] = preview
        problem = self._composition_problem()
        storage_problem = _dict(self.state.get("storage")).get("problem")
        if problem is not None and self._composition is None:
            # 0.27.1: nothing steps while no composition is loaded; each
            # environment says so instead of its last (stale) state alone.
            for record in envs.values():
                record["blocked"] = problem
        envs = self._grouped(envs)
        clusters = self._clusters_status()
        loaded = self._composition
        repo = (
            {"composition_repo": dict(self.state.get("composition") or {})}
            if self.repo is not None
            else {}
        )
        return {
            "schema": STATUS_SCHEMA,
            "controller": {
                "state": "degraded"
                if self.state.get("last_error")
                or problem is not None
                or storage_problem
                else "running",
                # Added in 0.38.0: a node under disk pressure holds a Piceli
                # cache (gitops status: degraded, with this reason).
                **({"storage_problem": storage_problem} if storage_problem else {}),
                # Added in 0.27.1: the composition's head failed to import
                # (what deploys instead, or that nothing does).
                **({"composition_problem": problem} if problem else {}),
                "version": _version(),
                "repo": None,
                "branches": [],
                "composition": None if loaded is None else loaded.name,
                "poll_seconds": self.config.poll_seconds,
                "last_poll": self.state.get("last_poll"),
                # Added in 0.16.0: refreshed while the process lives, also
                # during a long step (see piceli.gitops.heartbeat).
                "heartbeat_at": self.heartbeat_at,
                "heartbeat_seconds": HEARTBEAT_SECONDS,
                "last_error": self.state.get("last_error"),
                # Added in 0.19.0: the masked cause (Git's message).
                "last_error_detail": self.state.get("last_error_detail"),
                # Added in 0.19.0: gitops-token-expiring (a GitHub token
                # that expires within 7 days).
                "warnings": self._warnings(self.clock()),
                # Added in 0.19.0: the last `piceli gitops cache clear`.
                "cache_clear": self.state.get("cache_clear"),
                # Added in 0.21.0: what this controller waits for build hosts
                # to build (piceli builder serve reads it).
                "builds_wanted": _wanted_builds(self.state, self.clock()),
                "builds_dropped": _dropped_builds(self.state),  # 0.142.0
                # Added in 0.101.0: the symbol build ids of the images the
                # environments run; builder serve keeps those symbol files.
                "symbols_deployed": _deployed_symbols(self._envs()),
                # Added in 0.42.0: the in-cluster build Jobs that run.
                "cluster_builds": _cluster_builds(self.state),
                # Added in 0.33.0: the build Job's image; builder serve builds
                # in it unless --image overrides it.
                **(
                    {"builder_image": self.config.builder_image}
                    if self.config.builder_image
                    else {}
                ),
                # Added in 0.28.0: previews on request, held down, served.
                **(
                    {"previews": found}
                    if (found := _previews_status(self.state))
                    else {}
                ),
                # Added in 0.26.0: images a merge train offered (only when any).
                **({"prebuilt": offers} if (offers := _offers(self.state)) else {}),
                # Added in 0.28.0: each build host's last sighting (its Piceli
                # version, when, its last build), once any showed up.
                **(
                    {"build_hosts": seen_hosts}
                    if (seen_hosts := _build_hosts(self.state))
                    else {}
                ),
                # Added in 0.151.0: the builder node's hold, while it lasts.
                **(
                    {"builder_hold": dict(self.state["builder_hold"])}
                    if self._builder_hold() is not None
                    else {}
                ),
                # Added in 0.29.0: the build hosts the composition declares
                # (others are refused), the sources a host could not fetch
                # (until release-host) and the hosts standing by.
                **(
                    {"build_hosts_declared": declared}
                    if (declared := self._declared_hosts())
                    else {}
                ),
                **(
                    {"source_quarantine": blocked}
                    if (blocked := _source_quarantine(self.state, self.clock()))
                    else {}
                ),
                # Added in 0.75.0: the hosts whose container engine could not
                # start a build (backed off, or blocked until release-host),
                # and the environments whose image builds went to the
                # in-cluster fallback in a row.
                **(
                    {"engine_backoff": engine}
                    if (engine := _engine_backoff(self.state, self.clock()))
                    else {}
                ),
                **(
                    {"builds_fallback": fallbacks}
                    if (fallbacks := _builds_fallback(self.state))
                    else {}
                ),
                **(
                    {"build_standby": standing}
                    if (standing := _standby(self.state, self.clock()))
                    else {}
                ),
                # Added in 0.22.0: health events and quarantine of its build
                # hosts and builder node, and the last rebuild request.
                **(
                    {"build_health": health}
                    if (health := self._health_status())
                    else {}
                ),
                **(
                    {"last_rebuild": self.state["last_rebuild"]}
                    if self.state.get("last_rebuild")
                    else {}
                ),
                # Added in 0.28.0, only with Controller(alarms=): the open
                # alarms, how many were sent and the failed sends.
                **(
                    {
                        "alarms": status_view(
                            self.alarm_sender.alarms, self.state.get("alarms") or {}
                        )
                    }
                    if self.alarm_sender is not None
                    else {}
                ),
                "poll_failures": int(self.state.get("poll_failures") or 0),
                # Added in 0.35.0: nodes under disk pressure and the build
                # caches against their budgets (alarms node-disk-pressure,
                # cache-over-budget).
                **(
                    {"storage": found_storage}
                    if (found_storage := _storage_view(self.state))
                    else {}
                ),
                # Added in 0.14.6: the registry claim's use measured by the
                # controller (``du`` in the registry pod), for the UI.
                "registry_usage": {
                    k: v
                    for k, v in (self.state.get("registry_usage") or {}).items()
                    if k in ("used_bytes", "used_source", "claim", "measured_at")
                }
                or None,
                "environments": []
                if loaded is None
                else [
                    {
                        "name": item.name,
                        "promote": any(
                            isinstance(rule, Promote)
                            for _, rules in item.sources
                            for rule in rules
                        ),
                        # Added in 0.14.7: declared Environment(stopped=True).
                        "stopped": isinstance(item, Environment) and item.stopped,
                        # Added in 0.134.0, only with chart=: its Helm release.
                        **(
                            {"chart": item.chart.release}
                            if isinstance(item, Environment) and item.chart
                            else {}
                        ),
                    }
                    for item in loaded.environments
                ],
                **repo,
            },
            "sources": {
                key: {
                    "url": value.get("url"),
                    "refs": value.get("refs") or {},
                    "last_poll": value.get("last_poll"),
                    # Added in 0.99.0, only when declared: Source(records=).
                    **({"records": value["records"]} if value.get("records") else {}),
                    **(
                        {
                            "error": value["last_error"],
                            "error_detail": value.get("last_error_detail"),
                        }
                        if value.get("last_error")
                        else {}
                    ),
                }
                for key, value in sorted(self.state["sources"].items())
            },
            "envs": envs,
            # Added in 0.25.0, only when declared: each NixRelease's latest
            # tag, publish state, timings and manifest digest.
            **({"nix_releases": releases} if (releases := self.nix.status()) else {}),
            # Added in 0.133.0, only when declared: each Release's run.
            **({"release_runs": runs} if (runs := self.release_runs.status()) else {}),
            # Added in 0.83.0, once a commit passed: each release candidate
            # (``commit``, ``state``, ``since``, ``reason``, ``copies``).
            **({"candidates": found} if (found := self._candidate_status()) else {}),
            "rejected_requests": list(self.state.get("rejected") or []),
            # Added in 0.15, only with several clusters: each cluster's reach
            # and the placements removed from them.
            **({"clusters": clusters} if clusters else {}),
            **(
                {"removals": list(self.state["removals"])}
                if self.state.get("removals")
                else {}
            ),
        }

    def _candidate_status(self) -> list[dict[str, Any]]:
        from piceli.gitops.candidates import status_view

        return status_view(self.state)

    #: Record keys of a cluster's record that only the controller uses.
    _INTERNAL = (
        "group",
        "deploys_as",
        "kind",
        "removal",
        "unreachable_attempts",
        "approval",
    )
    #: Aggregate state priority of an environment's clusters (first wins).
    _PRIORITY = (
        "failed",
        "approval-required",
        "deleting",
        "retrying",
        "pending",
        "held",
        "stopped",
        "deployed",
    )

    def _grouped(self, envs: dict[str, dict[str, Any]]) -> dict[str, dict[str, Any]]:
        """One status entry per environment; a multi-cluster one gains ``clusters``.

        Its entry is the record of its first cluster (by rollout wave) with
        the state, health and reason of the whole environment, and
        ``clusters.<name>``: ``state`` (``unreachable`` while its API does not
        answer), ``health``, ``checks``, ``revision``, ``reason``,
        ``last_contact``, ``namespace``, ``api`` and more.
        """
        groups: dict[str, list[tuple[str, dict[str, Any]]]] = {}
        result: dict[str, dict[str, Any]] = {}
        for name, record in envs.items():
            group = record.get("group")
            if isinstance(group, str) and record.get("cluster"):
                groups.setdefault(group, []).append((name, record))
            else:
                result[name] = record
        for group, members in groups.items():
            members.sort(key=lambda item: (self._wave(item[1]), item[0]))
            views = {
                str(record["cluster"]): self._cluster_view(record)
                for _, record in members
            }
            first = members[0][1]
            chosen = first
            for state in self._PRIORITY:
                found = [
                    record for _, record in members if record.get("state") == state
                ]
                if found:
                    chosen = found[0]
                    break
            health = "healthy"
            for view in views.values():
                if view.get("state") == "unreachable" or view.get("health") in {
                    "degraded",
                    "unknown",
                    None,
                }:
                    health = (
                        "degraded" if view.get("health") == "degraded" else "unknown"
                    )
                    break
            entry = {k: v for k, v in first.items() if k not in self._INTERNAL}
            entry.update(
                branch=group,
                cluster=None,
                state=chosen.get("state"),
                reason=chosen.get("reason"),
                plan_hash=chosen.get("plan_hash"),
                health=health
                if chosen.get("state") == "deployed"
                else chosen.get("health"),
                clusters=views,
            )
            entry.pop("in_progress", None)  # the cluster at work, not the first
            busy = [
                {**view["in_progress"], "cluster": name}
                for name, view in views.items()
                if view.get("in_progress")
            ]
            if busy:
                entry["in_progress"] = busy[0]
            if chosen.get("state") == "approval-required" and chosen.get(
                "pending_plan"
            ):
                entry["pending_plan"] = chosen["pending_plan"]
            entry.pop(VIOLATIONS_KEY, None)  # the waiting cluster's, not the first's
            if chosen.get(VIOLATIONS_KEY):
                entry[VIOLATIONS_KEY] = chosen[VIOLATIONS_KEY]
            result[group] = entry
        return dict(sorted(result.items()))

    def _cluster_view(self, record: Mapping[str, Any]) -> dict[str, Any]:
        cluster = str(record.get("cluster"))
        contact = (self.state.get("clusters") or {}).get(cluster) or {}
        declared = (
            self.composition.cluster_named(cluster) if self._composition else None
        )
        remote = cluster != self._home
        unreachable = remote and contact.get("reachable") is False
        state = record.get("state")
        return {
            "state": "unreachable" if unreachable and state != "stopped" else state,
            "health": record.get("health"),
            "checks": record.get("checks"),
            "revision": record.get("revision"),
            "deployed_revision": record.get("deployed_revision"),
            "reason": contact.get("reason") if unreachable else record.get("reason"),
            "last_contact": contact.get("last_contact") if remote else None,
            "namespace": record.get("namespace"),
            "api": None if declared is None else declared.api,
            "home": not remote,
            "plan_hash": record.get("plan_hash"),
            "last_sync": record.get("last_sync"),
            "components": record.get("components") or {},
            **({"held_by": record["held_by"]} if record.get("held_by") else {}),
            **({"wave": self._wave(record)} if record.get("group") else {}),
            **(
                {"in_progress": record["in_progress"]}
                if record.get("in_progress")
                else {}
            ),
        }

    def _clusters_status(self) -> dict[str, Any]:
        """``clusters.<name>``: api, home, reachable, reason, last contact (0.15)."""
        if self._composition is None or len(self.composition.clusters) < 2:
            return {}
        memory = self.state.get("clusters") or {}
        found: dict[str, Any] = {}
        for cluster in self.composition.clusters:
            entry = memory.get(cluster.name) or {}
            home = cluster.name == self._home
            found[cluster.name] = {
                "api": cluster.api,
                "home": home,
                "reachable": True if home else entry.get("reachable"),
                "reason": None if home else entry.get("reason"),
                "last_contact": None if home else entry.get("last_contact"),
                "checked_at": None if home else entry.get("checked_at"),
            }
        return found

    def _publish(self) -> dict[str, Any]:
        save_state(self.state_dir, self.state)
        with self.publish_lock:
            self.heartbeat_at = _iso(self.clock())
            status = self.status()
            try:
                self.channel.publish(status)
                self.status_current = True
            except GitOpsError as error:
                self.status_current = False
                self.log(f"status not published ({error.code})")
        self._publish_history()
        return status

    def _published(self) -> bool:
        """Publish the status; ``False`` when the API server did not take it."""
        self._publish()
        return self.status_current

    def beat(self) -> None:
        """Publish ``controller.heartbeat_at`` only (the heartbeat thread)."""
        publish = getattr(self.channel, "publish_heartbeat", None)
        with self.publish_lock:
            self.heartbeat_at = _iso(self.clock())
            if callable(publish):
                publish(self.heartbeat_at)

    def _recover(self) -> None:
        """At start: mark the steps and runs the previous process died under."""
        from piceli.gitops import history
        from piceli.gitops.recovery import (
            INTERRUPTED,
            interrupt_runs,
            interrupted_steps,
        )

        at = _iso(self.clock())
        for name, step in interrupted_steps(self._envs(), at):
            record = self._envs()[name]
            action = step.get("action")
            commits = _commits(record.get("revision")) if action == "deploy" else ""
            self.log(
                f"{name}: its {action}{f' of {commits}' if commits else ''} "
                "was interrupted (restart)"
            )
            if action != "deploy":
                continue
            entry = history.event(
                record,
                started_at=str(step.get("since") or at),
                finished_at=at,
                trigger=record.get("trigger")
                if isinstance(record.get("trigger"), str)
                else None,
                approval=None,
                outcome=None,
                built=[],
            )
            entry.update(state="interrupted", reason=INTERRUPTED, action=None)
            entry.pop("failure", None)
            history.remember(self.state, name, entry)
        try:
            marked = interrupt_runs(self.state_dir)
        except OSError as error:  # never fail a start on it
            self.log(f"interrupted runs not marked ({type(error).__name__})")
            return
        if marked:
            self.log(f"{len(marked)} run(s) interrupted by the restart marked")

    def _lifecycle(
        self,
        record: Mapping[str, Any],
        kind: str,
        state: str,
        *,
        by: Any = None,
        via: Any = None,
        at: Any = None,
        reason: Any = None,
    ) -> None:
        """Remember a stop, start or teardown in the history (0.16.0).

        ``at`` is when it was asked (a request's time), now by default.
        """
        from piceli.gitops import history

        now = _iso(self.clock())
        history.remember(
            self.state,
            str(record["branch"]),
            history.lifecycle(
                kind,
                at=now,
                started_at=self._step_started or now,
                state=state,
                by=by,
                via=via,
                reason=reason,
                namespace=record.get("namespace"),
                cluster=record.get("cluster"),
            )
            | ({"requested_at": str(at)[:32]} if at else {}),
        )

    def _git_credential(self) -> dict[str, str] | None:
        """The HTTPS token of the mounted Git Secret, for a NixRelease with
        ``credentials="controller"`` (0.26.0); never logged."""
        from piceli.dev.nix_inputs import read_controller_credential

        remote = next(iter(self.sources.remotes.values()), None)
        return read_controller_credential(getattr(remote, "credentials_dir", None))

    def _flake_lock(self, target: Any, commit: str) -> bytes | None:
        """The ``flake.lock`` of a NixRelease's commit, from the source's
        mirror (0.26.0: its private inputs go into the plan); ``None`` when
        it has none or it cannot be read."""
        from piceli.infra import promotion

        try:
            self.sources.fetch(target.source.key)
            return self.sources.read(target.source.key, commit, promotion.LOCK_FILE)
        except GitOpsError:
            return None

    def _promotion(self, target: Any, commit: str) -> dict[str, Any]:
        """A gated NixRelease's commit checked against this controller's own
        history (0.25.0, :mod:`piceli.infra.promotion`): its ``flake.lock``
        from the source's mirror, the environment's runs.

        :raises PromotionError: refused, or unreadable (never a pass)."""
        from piceli.gitops import history
        from piceli.infra import promotion

        gate, key = target.gate, target.source.key
        try:
            self.sources.fetch(key)
            lock = self.sources.read(key, commit, promotion.LOCK_FILE)
        except GitOpsError:
            raise promotion.PromotionError(
                "promotion-input-missing",
                f"{promotion.LOCK_FILE} of {key} at {commit[:12]} could not be read",
                {"input": gate.input},
            ) from None
        rev = promotion.locked_rev(lock, gate.input)
        try:
            if self._runs is None:
                self._runs = history.RunReader()
            document = self._history_document()
        except (GitOpsError, OSError, ValueError):
            document = None
        record = self._passed_commits(document)
        return promotion.verify(gate, rev, document, host=target.name, record=record)

    def _passed_commits(self, document: Any) -> dict[str, Any]:
        """The record of passed commits of the gated environments (0.25.0,
        :func:`piceli.infra.promotion.remember`), updated from ``document``;
        kept in the state, published in the history for a hand-run gate."""
        from piceli.infra import promotion

        record: dict[str, Any] = self.state.setdefault("passed_commits", {})
        releases = self._composition.nix_releases if self._composition else ()
        gates = [item.gate for item in releases if item.gate is not None]
        gates += self._candidate_gates()
        promotion.remember(
            record,
            document,
            gates,
            records_only=self.state.get("records_only") or None,
        )
        return record

    # ------------------------------------------------------------ candidates
    def _candidate_setting(self) -> Any:
        """``Controller(candidate=)`` of the composition now loaded (0.83.0)."""
        cluster = getattr(self._composition, "cluster", None)
        return getattr(getattr(cluster, "controller", None), "candidate", None)

    def _candidate_sources(self) -> list[str]:
        """The source keys of the candidate's environment (``Candidate(source=)``,
        else the first, names a candidate's commit)."""
        setting = self._candidate_setting()
        env = (
            self._composition.environment(setting.environment)
            if setting and self._composition
            else None
        )
        return [str(source.key) for source, _ in getattr(env, "sources", ())]

    def _candidate_source(self) -> str | None:
        """The key of the source whose commit names a candidate (0.85.0)."""
        setting = self._candidate_setting()
        sources = self._candidate_sources() if setting is not None else []
        named = getattr(setting, "source", None)
        if named is not None:
            return named if named in sources else None
        return sources[0] if sources else None

    def _candidate_gates(self) -> list[Any]:
        """The passed commits of the candidate's environment are recorded
        like a promotion gate's (:func:`~piceli.infra.promotion.remember`)."""
        from piceli.infra import CompositionError
        from piceli.infra.promotion import Promotion

        setting = self._candidate_setting()
        source = self._candidate_source() if setting is not None else None
        if source is None:  # no sources, or a source the environment lacks
            return []
        try:
            return [
                Promotion(
                    input=source,
                    environment=setting.environment,
                    source=source,
                )
            ]
        except CompositionError:
            return []

    def _candidates(self) -> Any:
        """The candidates state machine of the declaration now loaded, or
        ``None`` without one (:mod:`piceli.gitops.candidates`)."""
        from piceli.gitops.candidates import Candidates

        setting = self._candidate_setting()
        if setting is None:
            self._candidates_live = None
            return None
        live = self._candidates_live
        if live is None or live.candidate != setting:
            registry = getattr(self.config, "registry", None)
            fresh = Candidates(
                self.state,
                setting,
                clock=self.clock,
                log=self.log,
                registry_host=getattr(registry, "host", None),
                state_dir=self.state_dir,
                # 0.87.0: a run's image without a reference, by its digest.
                repository=self._repository,
            )
            if live is not None:  # a changed declaration keeps the running copies
                fresh._jobs = live._jobs
            self._candidates_live = live = fresh
        return live

    def _candidate_inputs(self) -> tuple[Any, dict[str, Any]]:
        """The history document (``None`` when unreadable) and the record of
        passed commits updated from it."""
        from piceli.gitops import history

        try:
            if self._runs is None:
                self._runs = history.RunReader()
            document: Any = self._history_document()
        except (GitOpsError, OSError, ValueError):
            document = None
        return document, self._passed_commits(document)

    def _candidate_poll(self) -> None:
        """Prepare the release candidates (0.83.0): the newest passed commit
        of ``Controller(candidate=)``'s environment, once it stood quiet; never
        fails a poll."""
        candidates = self._candidates()
        if candidates is None:
            return
        try:
            document, passed = self._candidate_inputs()
            candidates.poll(
                passed,
                document,
                sources=self._candidate_sources(),
                releases=self._candidate_view(),
                steps=self._candidate_steps_view(),  # 0.99.0
            )
        except Exception as error:  # never fail a poll on it
            self.log(f"candidates not evaluated ({type(error).__name__})")

    def _candidate_view(self) -> Any:
        """What the candidates' releases need this poll (0.99.0,
        :class:`~piceli.gitops.candidate_releases.ReleaseView`): the
        composition's releases, the sources' heads, each commit's
        ``flake.lock`` and the promotion gate."""
        from piceli.gitops.candidate_releases import ReleaseView

        composition = self._composition
        if composition is None:
            return None
        return ReleaseView(
            targets={item.name: item for item in composition.nix_releases},
            refs=self.refs,
            lock=self._flake_lock,
            gate=self._promotion,
            sources=[(source.key, source.url) for source in composition.sources],
        )

    def _candidate_steps_view(self) -> Any:
        """What the candidates' steps need this poll (0.99.0,
        :class:`~piceli.gitops.candidate_steps.StepView`): the composition's
        sources and releases, the sources' heads."""
        from piceli.gitops.candidate_steps import step_view

        composition = self._composition
        setting = self._candidate_setting()
        if composition is None or setting is None:
            return None
        return step_view(composition, self.refs, setting)

    def _candidate_answer(self, body: Mapping[str, Any], *, rehearsal: bool) -> None:
        """A build host's ``nix-published`` of a candidate's prebuild, or its
        ``nix-rehearsed`` (0.99.0). Without a ``Controller(candidate=)`` any
        more, the wanted build goes and the answer is refused."""
        candidates = self._candidates()
        if candidates is None:
            from piceli.infra import remote_builds

            (self.state.get(remote_builds.STATE_KEY) or {}).pop(
                str(body.get("id")), None
            )
            raise GitOpsError(
                "gitops-request-invalid",
                "this controller declares no Controller(candidate=)",
            )
        if rehearsal:
            candidates.rehearsed(body)
        else:
            candidates.published(body)

    def _candidate_step_done(self, body: Mapping[str, Any]) -> None:
        """A build host's ``candidate-step-done`` (0.99.0). Without a
        ``Controller(candidate=)`` any more, the wanted build goes and the
        answer is refused."""
        candidates = self._candidates()
        if candidates is None:
            from piceli.infra import remote_builds

            (self.state.get(remote_builds.STATE_KEY) or {}).pop(
                str(body.get("id")), None
            )
            raise GitOpsError(
                "gitops-request-invalid",
                "this controller declares no Controller(candidate=)",
            )
        candidates.step_done(body)

    def _candidate_request(self, body: Mapping[str, Any]) -> None:
        """``piceli gitops candidate request|release COMMIT``."""
        candidates = self._candidates()
        if candidates is None:
            raise GitOpsError(
                "gitops-request-invalid",
                "this controller declares no Controller(candidate=)",
            )
        if body.get("action") == "request":
            candidates._sources = tuple(self._candidate_sources())
            self._candidate_inputs()  # the commit may have passed this poll
        candidates.handle(body)

    def _history_document(self) -> dict[str, Any]:
        """``piceli.gitops-history.v1``: an environment on several clusters
        lists the runs of all of them, each with its ``cluster`` (0.15)."""
        from piceli.gitops import history

        records = self._envs()
        events = self.state.get("history") or {}
        plain = {k: v for k, v in records.items() if not v.get("cluster")}
        document = history.history(plain, events, self.state_dir, reader=self._runs)
        merged: dict[str, list[dict[str, Any]]] = {}
        for name, record in sorted(records.items()):
            if not record.get("cluster"):
                continue
            runs = self._runs.runs(self._run_dirs(record))
            own = [item for item in events.get(name) or () if isinstance(item, Mapping)]
            for entry in history.environment_runs(name, own, runs):
                entry["cluster"] = record["cluster"]
                merged.setdefault(str(record.get("group") or name), []).append(entry)
        for group, entries in merged.items():
            entries.sort(
                key=lambda item: str(item.get("started_at") or ""), reverse=True
            )
            document["envs"][group] = {"runs": entries[: history.MAX_RUNS]}
        releases = self.nix.history()
        if releases:  # 0.25.0: each NixRelease's attempts, newest first
            document["nix_releases"] = releases
        runs = self.release_runs.history()
        if runs:  # 0.133.0: each Release's runs, newest first
            document["release_runs"] = runs
        return history.bounded(document) if merged else document

    def _publish_history(self) -> None:
        """Publish each environment's runs (``piceli-gitops-history``) when they changed."""
        import hashlib

        from piceli.gitops import history

        publish = getattr(self.channel, "publish_history", None)
        if not callable(publish):
            return
        try:
            if self._runs is None:
                self._runs = history.RunReader()
            history.forget_gone(self.state, self._envs())
            document = self._history_document()
            passed = self._passed_commits(document)
            if passed:  # 0.25.0: only with a promotion gate
                document = {**document, "passed_commits": passed}
            digest = hashlib.sha256(
                json.dumps(document, sort_keys=True).encode()
            ).hexdigest()
            if digest == self._history_digest:
                return
            document["generated_at"] = _iso(self.clock())
            publish(document)
            self._history_digest = digest
        except GitOpsError as error:
            self.log(f"history not published ({error.code})")
        except (OSError, ValueError) as error:  # never fail a poll on it
            self.log(f"history not published ({type(error).__name__})")
