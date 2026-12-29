"""What the GitOps controller needs from the rest of Piceli, as one small port.

The controller (:mod:`piceli.gitops.controller`) decides *when* a branch
deploys; the work itself belongs to other modules:

- loading the ``Pipeline`` of a commit (:func:`piceli.app.render.load_target`),
  pointed at the controller's own kubeconfig and state directory;
- building its images in the cluster
  (:func:`piceli.artifacts.cluster_build.run_build_job`), unless a laptop
  pushed the images for that commit (``piceli env push``: the ConfigMap
  ``piceli-env-<branch slug>`` in the environment's namespace);
- per-branch environments (:mod:`piceli.envs`: ``env_up``, ``env_down``,
  ``namespace_for``).

:class:`Ports` is the protocol; :class:`DefaultPorts` adapts the real modules
(imported lazily, when the controller runs) and tests pass fakes. Every
adapter returns plain data, so the controller never depends on the other
modules' types.

Importing this module is side-effect free.
"""

from __future__ import annotations

import copy
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

from piceli.gitops import GitOpsError
from piceli.gitops.config import ControllerConfig

#: ``approve`` values the controller passes to :meth:`Ports.env_up`.
APPROVE_POLICY = "policy"


@dataclass(frozen=True)
class EnvOutcome:
    """What one ``env_up`` did.

    :param state: ``deployed``, ``approval-required`` or ``failed``.
    :param plan_hash: The combined plan hash (always set for
        ``approval-required``; the hash ``piceli gitops approve`` must name).
    :param namespace: The environment's namespace.
    :param reason: A registered error code when it did not deploy.
    :param action: For ``deployed``, what the deploy did when the result says
        it: ``deployed`` (it applied), ``verified`` (nothing applied; a
        changed check set ran against the running release) or
        ``unchanged`` (nothing applied, the checks were verified already).
        ``None`` when the result does not say.
    :param verification: The deploy result's ``verification`` (trigger,
        ``checks_hash``, passed) when the checks ran as a verification.
    :param run_id: The deploy run's journal id, when the result names it.
    :param combined_hash: The deploy run's combined plan hash (the
        environment's ``plan_hash`` covers it), when the result names it.
    :param plan: For ``approval-required``, the compact plan the owner
        approves (:func:`compact_plan`): object counts and changed objects
        (operation, kind, name), never values.
    :param pruned: For ``deployed``, what the deploy's prune did when it did
        something: ``{"deleted": [{kind, name}], "kept_orphaned": [{kind,
        name, namespace, why, command}]}`` (see
        :func:`piceli.pipeline.runner.pruned_objects`).
    :param expected_not_ready: The workloads the release declares with
        ``expect_ready=False``: ``{kind, name, ready, at}``.
    :param chart: 0.134.0: for an environment that installs a Helm chart,
        its ``release``, ``revision``, ``version`` and ``digest``.
    :param violations: 0.147.0: for ``approval-required``, what is outside the
        owner's approval policy (:func:`policy_violations`).
    """

    state: str
    plan_hash: str | None = None
    namespace: str | None = None
    reason: str | None = None
    action: str | None = None
    verification: Mapping[str, Any] | None = None
    run_id: str | None = None
    combined_hash: str | None = None
    plan: Mapping[str, Any] | None = None
    pruned: Mapping[str, Any] | None = None
    expected_not_ready: tuple[Mapping[str, Any], ...] = ()
    chart: Mapping[str, Any] | None = None
    violations: tuple[str, ...] = ()

    @classmethod
    def from_result(cls, value: Any) -> EnvOutcome:
        """Normalise an ``env_up`` result (a mapping or an object)."""
        if isinstance(value, EnvOutcome):
            return value

        def get(*names: str) -> Any:
            for name in names:
                found = (
                    value.get(name)
                    if isinstance(value, Mapping)
                    else getattr(value, name, None)
                )
                if found is not None:
                    return found
            return None

        state = str(get("state") or "failed")
        if state in {"ready", "deployed", "applied", "unchanged"}:
            state = "deployed"
        elif state not in {"approval-required", "failed"}:
            state = "failed"
        result = get("result")
        stages = result.get("stages") if isinstance(result, Mapping) else None
        verification = (
            result.get("verification") if isinstance(result, Mapping) else None
        )
        if not isinstance(verification, Mapping):
            verification = get("verification")
        if not isinstance(verification, Mapping):
            verification = None
        action: str | None = None
        if state == "deployed" and isinstance(stages, Mapping):
            if stages.get("apply") != "skipped":
                action = "deployed"
            else:
                action = "verified" if verification is not None else "unchanged"
        elif state == "deployed" and verification is not None:
            action = "verified"
        run_id = result.get("run_id") if isinstance(result, Mapping) else None
        pruned = result.get("pruned") if isinstance(result, Mapping) else None
        broken = (
            result.get("expected_not_ready") if isinstance(result, Mapping) else None
        )
        combined = (
            result.get("combined_hash") if isinstance(result, Mapping) else None
        ) or get("combined_hash")
        return cls(
            state=state,
            plan_hash=get("plan_hash", "combined_hash"),
            namespace=get("namespace"),
            reason=get("reason"),
            action=action,
            verification=None if verification is None else dict(verification),
            run_id=run_id if isinstance(run_id, str) else None,
            combined_hash=combined if isinstance(combined, str) else None,
            plan=compact_plan(value) if state == "approval-required" else None,
            pruned=dict(pruned)
            if state == "deployed" and isinstance(pruned, Mapping)
            else None,
            expected_not_ready=tuple(
                dict(item) for item in broken or () if isinstance(item, Mapping)
            )
            if state == "deployed"
            else (),
            chart=chart_fields(get("chart")),
            violations=policy_violations(get("policy"))
            if state == "approval-required"
            else (),
        )


#: What a status, a trace and the history keep of a policy's decision.
MAX_VIOLATIONS = 20
MAX_VIOLATION = 256


def policy_violations(value: Any) -> tuple[str, ...]:
    """What a plan has outside the approval policy, as its decision says it
    (``drift StatefulSet/db (also written by kubectl-set)``), bounded: each
    starts with its rule."""
    found = value.get("violations") if isinstance(value, Mapping) else None
    if not isinstance(found, list | tuple):
        return ()
    items = [item[:MAX_VIOLATION] for item in found if isinstance(item, str) and item]
    if len(items) > MAX_VIOLATIONS:
        left = len(items) - MAX_VIOLATIONS + 1
        items = [*items[: MAX_VIOLATIONS - 1], f"and {left} more"]
    return tuple(items)


def chart_fields(value: Any) -> dict[str, Any] | None:
    """The Helm release of a chart environment as statuses and the history
    keep it (0.134.0): ``{release, revision, version, digest}``."""
    if not isinstance(value, Mapping) or not isinstance(value.get("release"), str):
        return None
    revision = value.get("revision")
    return {
        "release": value["release"][:63],
        "revision": revision if type(revision) is int else None,
        **{
            key: value[key][:128] if isinstance(value.get(key), str) else None
            for key in ("version", "digest")
        },
    }


#: Changed objects a compact plan lists (``changes_total`` is always complete).
MAX_PLAN_CHANGES = 100


def compact_plan(value: Any) -> dict[str, Any] | None:
    """What an approver reviews of an ``env_up`` result, or ``None``.

    ``{combined_hash, release, counts, changes: [{operation, kind, name}],
    changes_total, kept_orphaned, create_namespace, stop, images}`` from the result's
    ``deploy`` (the combined plan) and environment plan: names, counts and
    image references only, never field values or secrets. A new namespace
    has no release plan yet (``changes`` is empty, ``create_namespace``
    true).
    """
    if not isinstance(value, Mapping):
        return None
    deploy = value.get("deploy")
    deploy = deploy if isinstance(deploy, Mapping) else {}
    stages = deploy.get("stages")
    stage = stages.get("plan") if isinstance(stages, Mapping) else None
    # 0.134.0: a chart's plan is ``deploy`` itself (no pipeline stages).
    flat = deploy if isinstance(value.get("chart"), Mapping) else {}
    stage = stage if isinstance(stage, Mapping) else flat
    source = stage.get("changes")
    if not isinstance(source, list):
        preview = stage.get("preview")
        source = preview.get("changes") if isinstance(preview, Mapping) else None
    changes = [
        {
            "operation": str(item.get("operation")),
            "kind": str(item.get("kind")),
            "name": str(item.get("name")),
        }
        for item in source or ()
        if isinstance(item, Mapping) and item.get("operation") != "no-op"
    ]
    counts = stage.get("summary") or flat.get("counts")
    kept = stage.get("kept_orphaned")
    if not isinstance(kept, list) and isinstance(stage.get("preview"), Mapping):
        kept = stage["preview"].get("kept_orphaned")
    broken = stage.get("expected_not_ready")
    if not isinstance(broken, list) and isinstance(stage.get("preview"), Mapping):
        broken = stage["preview"].get("expected_not_ready")
    images = value.get("images")
    stop = value.get("stop")
    return {
        "combined_hash": deploy.get("combined_hash")
        if isinstance(deploy.get("combined_hash"), str)
        else None,
        "release": stage.get("release")
        if isinstance(stage.get("release"), str)
        else None,
        "state": stage.get("state") if isinstance(stage.get("state"), str) else None,
        "counts": {
            str(key): count for key, count in counts.items() if type(count) is int
        }
        if isinstance(counts, Mapping)
        else {},
        "changes": changes[:MAX_PLAN_CHANGES],
        "changes_total": len(changes),
        # What a prune would keep (claims, Secrets, retained objects), with
        # the command deleting each; the deletes are in ``changes``.
        "kept_orphaned": [
            {
                key: item.get(key)
                for key in ("kind", "name", "namespace", "why", "command")
            }
            for item in kept or ()
            if isinstance(item, Mapping)
        ][:MAX_PLAN_CHANGES],
        # Workloads the release applies but does not wait for (only when any).
        **(
            {
                "expected_not_ready": [
                    {"kind": str(item.get("kind")), "name": str(item.get("name"))}
                    for item in broken
                    if isinstance(item, Mapping)
                ][:MAX_PLAN_CHANGES]
            }
            if isinstance(broken, list) and broken
            else {}
        ),
        **(
            {"chart": chart}
            if (chart := chart_fields(value.get("chart"))) is not None
            else {}
        ),
        "create_namespace": value.get("create_namespace") is True,
        "stop": [str(item) for item in stop] if isinstance(stop, list) else [],
        "images": {
            str(key): str(ref)
            for key, ref in sorted(images.items())
            if isinstance(ref, str)
        }
        if isinstance(images, Mapping)
        else {},
    }


class Ports(Protocol):
    """The controller's dependencies (see the module docstring)."""

    def load_pipeline(self, checkout: Path, entry: str, env: str | None) -> Any:
        """The ``Pipeline`` declared at ``entry`` in the ``checkout``."""
        ...

    def build(
        self,
        pipeline: Any,
        commit: str,
        *,
        cache_key: str,
        platforms: Sequence[str],
        checkout: Path,
    ) -> Mapping[str, Any]:
        """Build the pipeline's images for ``commit``; a build receipt.

        ``cache_key`` is the branch (one build cache per branch), ``checkout``
        the commit's working tree (the repository root).
        """
        ...

    def pushed_images(
        self, pipeline: Any, branch: str, namespace: str
    ) -> Mapping[str, Any] | None:
        """Images pushed from a laptop for the branch (``piceli env push``).

        ``{"commit": sha or None, "images": {name: {"digest": …,
        "pull_ref"?: …}}}`` or ``None``.
        """
        ...

    def prepare_env(self, pipeline: Any, branch: str) -> str | None:
        """Grant the controller access to the branch's namespace; its name."""
        ...

    def env_up(
        self,
        pipeline: Any,
        branch: str,
        *,
        commit: str,
        receipt: Mapping[str, Any] | None,
        digests: Mapping[str, Any] | None,
        approve: str | None,
    ) -> EnvOutcome:
        """Deploy ``commit`` to the branch environment.

        ``approve`` is ``None`` (plan only: ``approval-required`` with the
        hash), :data:`APPROVE_POLICY` (apply when the plan is inside the
        pipeline's ``auto_approve`` policy) or a combined plan hash.
        """
        ...

    def env_down(self, pipeline: Any, branch: str) -> None:
        """Remove the branch environment (never main's)."""
        ...

    def env_stop(self, pipeline: Any, branch: str) -> None:
        """Scale an idle branch environment to zero (``EnvConfig(idle_stop=...)``).

        A composition controller also passes ``reason="declared"`` or
        ``"requested"`` for a named environment the owner stopped.
        """
        ...

    def namespace_live(self, namespace: str) -> bool | None:
        """Whether ``namespace`` exists; ``None`` when it cannot be told.

        Optional: the controller removes the local state of an environment it
        no longer knows only when this answers ``False``.
        """
        ...


def retarget(pipeline: Any, kubeconfig: Path, context: str, state_dir: Path) -> Any:
    """``pipeline`` reached through the controller's kubeconfig and state.

    A pipeline declares the kubeconfig of its author's machine; inside the
    cluster the controller reaches the same cluster with its own service
    account. The namespace, node and UID pins stay as declared.
    """
    from piceli.pipeline.model import Target

    declared = pipeline.target
    selected = copy.copy(pipeline)
    selected._target = Target(
        kubeconfig,
        context=context,
        namespace=declared.namespace,
        cluster_uid=declared.cluster_uid,
        namespace_uid=declared.namespace_uid,
        nodes=declared.nodes,
        transport=declared.transport,
        request_seconds=declared.request_seconds,
    )
    selected.state_dir = state_dir
    return selected


class DefaultPorts:
    """The real adapters: load, build in the cluster, environments.

    :param kubeconfig: The controller's kubeconfig (explicit file).
    :param context: Its context.
    :param state_dir: Where pipelines keep their local state (the volume).
    :param namespace: The controller's namespace (for access grants).
    """

    def __init__(
        self,
        kubeconfig: Path,
        context: str,
        state_dir: Path,
        *,
        namespace: str,
        config: ControllerConfig,
        transport: str = "https",
        log: Callable[[str], None] = lambda _: None,
    ) -> None:
        self.kubeconfig = kubeconfig
        self.context = context
        self.state_dir = state_dir
        self.namespace = namespace
        self.config = config
        self.transport = transport
        self.log = log

    def load_pipeline(self, checkout: Path, entry: str, env: str | None) -> Any:
        from piceli.app.render import RenderError, load_target
        from piceli.pipeline import Pipeline, PipelineError

        try:
            value = load_target(entry, checkout)
        except (RenderError, PipelineError) as error:
            raise GitOpsError(
                "gitops-pipeline-invalid", f"cannot load {entry}: {error}"
            ) from None
        except Exception as error:  # the module raised while importing
            raise GitOpsError(
                "gitops-pipeline-invalid",
                f"importing {entry} failed: {type(error).__name__}",
            ) from None
        if not isinstance(value, Pipeline):
            raise GitOpsError("gitops-pipeline-invalid", f"{entry} is not a Pipeline")
        if env is not None:
            value = value.for_environment(env)
        return retarget(
            value, self.kubeconfig, self.context, self.state_dir / "pipelines"
        )

    def build(
        self,
        pipeline: Any,
        commit: str,
        *,
        cache_key: str,
        platforms: Sequence[str],
        checkout: Path,
    ) -> Mapping[str, Any]:
        from piceli.artifacts.cluster_build import (
            DEFAULT_PLATFORMS,
            ClusterBuildConfig,
            run_build_job,
        )
        from piceli.pipeline import PipelineError

        config = self.config
        if config.builder_image is None:
            raise GitOpsError(
                "gitops-config-invalid",
                "no --builder-image: this controller deploys only images pushed "
                "with piceli env push",
            )
        settings: dict[str, Any] = {
            "image": config.builder_image,
            "repo": config.repo,
            "namespace": self.namespace,
            "storage": config.build_storage,
            "repo_root": checkout,
            "registry_url": config.build_registry,
            "node_registry": config.node_registry,
        }
        if config.build_git_secret:
            settings["git_secret"] = config.build_git_secret
        if config.builder_selector:
            settings["selector"] = dict(config.builder_selector)
        try:
            receipt = run_build_job(
                pipeline,
                commit,
                cache_key=cache_key,
                platforms=tuple(platforms) or DEFAULT_PLATFORMS,
                config=ClusterBuildConfig(**settings),
                approve=None,  # the controller applies the owner's settings
                say=self.log,
            )
        except PipelineError as error:
            raise GitOpsError(error.code, str(error), details=error.details) from None
        return dict(receipt)

    def pushed_images(
        self, pipeline: Any, branch: str, namespace: str
    ) -> Mapping[str, Any] | None:
        import json

        from piceli.gitops.install import connect
        from piceli.k8s.cli.env_push import configmap_name

        name = configmap_name(branch)
        with connect(self.kubeconfig, self.context, transport=self.transport) as api:
            found = api.call(f"/api/v1/namespaces/{namespace}/configmaps/{name}", "GET")
        data = (found or {}).get("data") or {} if isinstance(found, dict) else {}
        try:
            images = json.loads(data.get("images") or "null")
        except ValueError:
            return None
        if not isinstance(images, dict) or not images:
            return None
        return {"commit": data.get("commit"), "images": images}

    def _envs(self) -> Any:
        try:
            import piceli.envs as envs  # type: ignore[import-not-found,unused-ignore]
        except ImportError:
            raise GitOpsError(
                "gitops-port-unavailable", "branch environments are not available"
            ) from None
        return envs

    def prepare_env(self, pipeline: Any, branch: str) -> str | None:
        from piceli.gitops.install import grant_env_access

        namespace = str(self._envs().namespace_for(pipeline, branch))
        grant_env_access(
            self.kubeconfig,
            self.context,
            namespace,
            controller_namespace=self.namespace,
            branch=branch,
            transport=self.transport,
        )
        return namespace

    def env_up(
        self,
        pipeline: Any,
        branch: str,
        *,
        commit: str,
        receipt: Mapping[str, Any] | None,
        digests: Mapping[str, Any] | None,
        approve: str | None,
        on_stage: Callable[[Any], None] | None = None,
        revision: Mapping[str, str] | None = None,
    ) -> EnvOutcome:
        kwargs: dict[str, Any] = {"commit": commit, "approve": approve}
        options: dict[str, Any] = {}
        if on_stage is not None:
            # 0.17.0: the runner's stage events (the status shows the stage).
            options["on_event"] = on_stage
        if revision:
            # 0.88.0: the source commits; an unchanged release is checked
            # again for commits its checks did not pass for yet.
            options["revision"] = dict(revision)
        if options:
            kwargs["runner_options"] = options
        # "policy": the owner's ApprovalPolicy, or EnvConfig(auto_approve=True)
        # for a branch; also without a policy when the owner allows branches.
        envs = getattr(pipeline, "envs", None)
        by_config = bool(
            envs is not None and envs.auto_approve and not envs.is_fixed(branch)
        )
        if approve == APPROVE_POLICY or (approve is None and by_config):
            kwargs.update(approve=None, approve_if_policy=True)
        if digests is not None:
            kwargs["digests"] = dict(digests)
        else:
            kwargs["build_receipt"] = receipt
        return EnvOutcome.from_result(self._envs().env_up(pipeline, branch, **kwargs))

    def env_down(self, pipeline: Any, branch: str) -> None:
        result = self._envs().env_down(pipeline, branch, approve_if_policy=True)
        if result.get("state") == "approval-required":
            raise GitOpsError(
                "gitops-step-failed",
                f"removing the environment of {branch} needs the owner: piceli "
                f"env down {branch} --approve {result.get('env_hash')} (or "
                "EnvConfig(auto_approve=True))",
            )
        self._forget_builds(pipeline, branch)

    def _forget_builds(self, pipeline: Any, branch: str) -> None:
        """Delete the failed build Job kept for ``branch`` (it builds no more)."""
        if self.config.builder_image is None:
            return
        from piceli.artifacts.cluster_build import (
            BUILD_LABEL,
            CACHE_LABEL,
            BuildCluster,
            slug,
        )
        from piceli.pipeline.backend import Backend

        try:
            cluster = BuildCluster(Backend()._api(pipeline.target), self.namespace)
            removed = cluster.remove_kept(
                {BUILD_LABEL: "true", CACHE_LABEL: slug(branch, 50)}
            )
        except Exception as error:  # never fail a teardown on it
            self.log(f"{branch}: kept build Jobs not removed ({type(error).__name__})")
            return
        for job in removed:
            self.log(f"{branch}: removed kept build Job {job}")

    def namespace_live(self, namespace: str) -> bool | None:
        from piceli.gitops.install import connect

        try:
            with connect(
                self.kubeconfig, self.context, transport=self.transport
            ) as api:
                found = api.call(f"/api/v1/namespaces/{namespace}", "GET")
        except GitOpsError:
            return None  # unknown: never delete on it
        return isinstance(found, dict)

    def env_stop(self, pipeline: Any, branch: str, reason: str = "idle") -> None:
        """Scale ``branch`` to zero: ``idle`` (a branch environment's idle stop),
        ``declared`` or ``requested`` (a named environment the owner stopped)."""
        result = self._envs().env_stop(
            pipeline,
            branch,
            approve_if_policy=True,
            reason=reason,
            named=reason in {"declared", "requested"},
        )
        if result.get("state") == "approval-required":
            raise GitOpsError(
                "gitops-step-failed",
                f"stopping the environment of {branch} needs EnvConfig(idle_stop=...)",
            )

    def env_start(self, pipeline: Any, branch: str) -> None:
        """Scale a stopped environment back to its recorded replicas."""
        self._envs().env_start(pipeline, branch)
