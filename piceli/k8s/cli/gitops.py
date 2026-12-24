"""``piceli gitops …`` and ``piceli promote``: Piceli's own GitOps controller.

- ``gitops enable PIPELINE --repo URL --branches 'main,wp-*' --image REF@sha256:…``
  plans the controller's install (exit 3 with the plan hash) and installs it
  with ``--approve HASH``; ``gitops enable infra.py --image …`` installs it
  for a composition (every source, component and environment of the module).
- ``gitops sync [ENV] [--component NAME]`` asks the controller to deploy an
  environment now (and rebuild one component).
- ``gitops disable`` plans (exit 3) and, with ``--approve HASH``, removes the
  controller; never an environment.
- ``gitops status`` shows the controller's health and every branch's commit,
  state and pending approval.
- ``gitops approve ENV HASH`` releases a deploy waiting for approval.
- ``promote [ENV] BRANCH@SHA`` asks the controller to deploy that commit to
  main, or to the named environment ENV (it then waits for ``gitops
  approve`` unless the owner allowed otherwise).
- ``gitops history [ENV]``, ``gitops show RUN`` and ``gitops compare ENV``
  (0.38.0, :mod:`piceli.k8s.cli.gitops_history`) read the deployment history.
- ``gitops run`` is the controller itself (the Deployment's entrypoint), or
  one poll locally with ``--once``.

Cluster commands take an explicit ``--kubeconfig`` and ``--context``; the
local commands take ``--state-dir`` instead. Machine output is one JSON
object on stdout; human text on stderr.

Importing this module is side-effect free.
"""

from __future__ import annotations

import re
import tempfile
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from pathlib import Path
from typing import Annotated, Any, NoReturn

import typer

from piceli.cli_contract import EXIT_APPROVAL, emit_json, reject, say
from piceli.k8s.cli.cluster_access import AllowExecOption, ExecSha256Option, exec_policy

app = typer.Typer(
    rich_markup_mode=None,
    help="Piceli's GitOps controller: deploy branches from Git, one environment each.",
    no_args_is_help=True,
)

KubeconfigOption = Annotated[
    Path | None,
    typer.Option(
        "--kubeconfig",
        help="Explicit kubeconfig file (never ~/.kube/config or KUBECONFIG)",
    ),
]
ContextOption = Annotated[
    str | None,
    typer.Option("--context", help="Kubeconfig context (required with --kubeconfig)"),
]
NamespaceOption = Annotated[
    str, typer.Option("--namespace", help="The controller's namespace")
]
TransportOption = Annotated[
    str,
    typer.Option("--transport", help="https, or loopback-http for a local test API"),
]
StateDirOption = Annotated[
    Path | None,
    typer.Option(
        "--state-dir",
        help="A local controller's state directory instead of a cluster "
        "(the one `gitops run --once --state-dir` uses)",
    ),
]
JsonOption = Annotated[
    bool, typer.Option("--json", help="Print one JSON object on stdout")
]


def _transient_errors() -> tuple[type[BaseException], ...]:
    """Network errors of a status read worth another try."""
    found: list[type[BaseException]] = [TimeoutError, ConnectionError]
    try:
        from urllib3.exceptions import HTTPError

        found.append(HTTPError)
    except ImportError:  # pragma: no cover - urllib3 comes with the client
        pass
    return tuple(found)


_TRANSIENT = _transient_errors()


@contextmanager
def _guard() -> Iterator[None]:
    from piceli.gitops import GitOpsError

    try:
        yield
    except GitOpsError as error:
        reject(error.code, str(error))


def _target(kubeconfig: Path | None, context: str | None) -> tuple[Path, str]:
    if kubeconfig is None or not context:
        reject(
            "gitops-target-required",
            "name the cluster with --kubeconfig FILE --context NAME "
            "(or a local controller with --state-dir)",
        )
    return kubeconfig, context


@contextmanager
def _api(
    kubeconfig: Path | None,
    context: str | None,
    transport: str,
    allow_exec: bool = False,
    exec_sha256: str | None = None,
) -> Iterator[Any]:
    from piceli.gitops.install import connect

    path, name = _target(kubeconfig, context)
    policy = exec_policy(allow_exec, exec_sha256)
    with _guard(), connect(path, name, transport=transport, exec_policy=policy) as api:
        yield api


def home_credentials(cluster: Any) -> tuple[Path, str]:
    """The kubeconfig and context of a composition's home ``Cluster``: its
    credential profile (``piceli login NAME``), never in Git.
    :raises ProfileError, ValueError:"""
    from piceli.profiles import resolve

    found = resolve(cluster.credentials)
    return found.kubeconfig, found.context


@contextmanager
def open_channel(
    state_dir: Path | None,
    kubeconfig: Path | None,
    context: str | None,
    namespace: str,
    transport: str,
) -> Iterator[Any]:
    """The controller's status channel: a local ``--state-dir`` or the
    cluster's ConfigMaps. :raises GitOpsError: ``gitops-target-required``,
    ``gitops-not-installed``, ``gitops-cluster-failed``."""
    from piceli.gitops import GitOpsError
    from piceli.gitops.state import DirectoryChannel

    if state_dir is not None:
        if kubeconfig is not None:
            raise GitOpsError(
                "gitops-target-required",
                "--state-dir and --kubeconfig name two controllers; pass one",
            )
        yield DirectoryChannel(state_dir)
        return
    if kubeconfig is None or not context:
        raise GitOpsError(
            "gitops-target-required",
            "name the cluster with --kubeconfig FILE --context NAME "
            "(or a local controller with --state-dir)",
        )
    from piceli.gitops.install import CONFIG_MAP, connect
    from piceli.gitops.state import ConfigMapChannel

    policy = exec_policy(False, None)
    with connect(kubeconfig, context, transport=transport, exec_policy=policy) as api:
        found = api.call(
            f"/api/v1/namespaces/{namespace}/configmaps/{CONFIG_MAP}", "GET"
        )
        if found is None:
            raise GitOpsError(
                "gitops-not-installed",
                f"no GitOps controller in namespace {namespace}; install it with "
                "piceli gitops enable",
            )
        yield ConfigMapChannel(api.client, namespace)


@contextmanager
def _channel(
    state_dir: Path | None,
    kubeconfig: Path | None,
    context: str | None,
    namespace: str,
    transport: str,
) -> Iterator[Any]:
    with (
        _guard(),
        open_channel(state_dir, kubeconfig, context, namespace, transport) as channel,
    ):
        yield channel


def _describe(plan: Any) -> None:
    say(f"gitops {plan.action} plan:")
    for item in plan.objects:
        where = (
            f" in {item.manifest['metadata']['namespace']}"
            if "namespace" in item.manifest["metadata"]
            else ""
        )
        say(
            f"  {item.operation:8} {item.manifest['kind']}/{item.manifest['metadata']['name']}{where}"
        )
    say(f"plan hash: {plan.plan_hash}")


def _run_plan(
    api: Any,
    plan: Any,
    approve: str | None,
    command: str,
    extra: dict[str, Any],
    wait: dict[str, Any] | None = None,
    canary: Callable[[Any], dict[str, Any]] | None = None,
    force: bool = False,
) -> None:
    """Show the plan; execute it when approved. ``wait`` (0.28.0, ``enable
    --wait``): ``{"namespace", "timeout", "interval"}``, then wait until
    every environment runs its revision (exit 1: a failure, 2: timeout).
    ``canary`` (0.28.0, ``enable --canary``): run before the approved plan
    replaces the controller; a failed canary refuses it unless ``force``."""
    from piceli.gitops.install import execute

    _describe(plan)
    body = {**plan.to_dict(), **extra}
    if not plan.changes:
        say("nothing to change")
        _finish_enable(api, {**body, "state": "unchanged"}, wait, None)
        return
    if approve is None:
        if canary is not None:
            say("note: --canary runs with --approve, before the controller is replaced")
        say("approve with:")
        say(f"  {command} --approve {plan.plan_hash}")
        emit_json(
            {
                **body,
                "state": "approval-required",
                "approve_command": f"{command} --approve {plan.plan_hash}",
            }
        )
        raise typer.Exit(EXIT_APPROVAL)
    if approve != plan.plan_hash:
        reject(
            "gitops-plan-changed",
            "the plan changed since it was approved (or the hash is wrong); "
            "review the new plan above",
        )
    if canary is not None:
        body["canary"] = _run_canary(api, canary, force)
    before = _last_poll(api, wait)
    with _guard():
        done = execute(api, plan, say)
    _finish_enable(
        api,
        {
            **body,
            "state": "enabled" if plan.action == "enable" else "disabled",
            "done": done,
        },
        wait,
        before,
    )


def _run_canary(
    api: Any, canary: Callable[[Any], dict[str, Any]], force: bool
) -> dict[str, Any]:
    """Run the canary; refuse a failed one (``gitops-canary-failed``) unless forced."""
    from piceli.gitops.canary import failure_text, summary_lines

    result = canary(api)
    if result.get("state") == "skipped":
        return result
    for line in summary_lines(result):
        say(line)
    if result.get("state") != "ok":
        first = failure_text(result.get("failure"))
        if not force:
            reject(
                "gitops-canary-failed",
                f"the new controller's canary failed: {first}; the live "
                "controller was not replaced",
                hints=("fix the cause, or replace it anyway with --force",),
                canary=result,
            )
        say(f"canary failed ({first}); --force: replacing the controller anyway")
    return result


def _last_poll(api: Any, wait: dict[str, Any] | None) -> str | None:
    """The controller's ``last_poll`` before an install (``None``: none yet)."""
    if wait is None:
        return None
    from piceli.gitops import GitOpsError
    from piceli.gitops.state import ConfigMapChannel

    try:
        document = ConfigMapChannel(api.client, wait["namespace"]).read_status()
    except GitOpsError:
        return None
    return ((document or {}).get("controller") or {}).get("last_poll")


def _finish_enable(
    api: Any, body: dict[str, Any], wait: dict[str, Any] | None, before: str | None
) -> None:
    if wait is None:
        emit_json(body)
        return
    from piceli.gitops.state import ConfigMapChannel
    from piceli.k8s.cli.gitops_watch import wait_rollout

    say(f"waiting up to {wait['timeout']}s for every environment to run its revision")
    code, result = wait_rollout(
        ConfigMapChannel(api.client, wait["namespace"]),
        timeout=wait["timeout"],
        interval=wait["interval"],
        since_poll=before,
    )
    emit_json({**body, "wait": result})
    if code:
        raise typer.Exit(code)


@app.command("enable")
def enable(
    pipeline: Annotated[
        str,
        typer.Argument(
            help="The Pipeline in the repository: path/to/file.py:ATTR (relative "
            "to the repository root), or a composition module infra.py (no :ATTR)",
            show_default=False,
        ),
    ],
    image: Annotated[
        str,
        typer.Option(
            "--image",
            help="The Piceli image the controller runs, pinned by digest "
            "(registry/repo@sha256:…); see docs/gitops.md to build one",
        ),
    ],
    repo: Annotated[
        str | None,
        typer.Option(
            "--repo",
            help="Git URL the controller polls (https://, ssh://, git@host:path); "
            "no credentials in it. Required for a pipeline; for a composition, its "
            "own repository (default: the origin remote of --root), followed when "
            "an environment deploys a pipeline",
        ),
    ] = None,
    kubeconfig: KubeconfigOption = None,
    context: ContextOption = None,
    branches: Annotated[
        str,
        typer.Option(
            "--branches", help="Comma-separated branch globs, e.g. 'main,wp-*'"
        ),
    ] = "main",
    poll: Annotated[
        str | None,
        typer.Option(
            "--poll",
            help="Poll interval: 60, 60s, 5m (default: a composition's "
            "Controller(poll=), else 60s)",
        ),
    ] = None,
    credentials_secret: Annotated[
        str | None,
        typer.Option(
            "--credentials-secret",
            help="Secret in the controller's namespace with the Git credentials "
            "(username/password or ssh-privatekey/known_hosts); mounted, never read",
        ),
    ] = None,
    namespace: NamespaceOption = "piceli-system",
    env: Annotated[
        str | None,
        typer.Option("--env", help="The pipeline's environment, if it has several"),
    ] = None,
    main_branch: Annotated[
        str,
        typer.Option(
            "--main-branch",
            help="The branch that deploys on tags; for a composition, the branch "
            "of its own repository the controller follows",
        ),
    ] = "main",
    tags: Annotated[
        str, typer.Option("--tags", help="Tag glob that deploys the main branch")
    ] = "v*",
    main_auto_approve: Annotated[
        bool,
        typer.Option(
            "--main-auto-approve",
            help="Owner's opt-in: main deploys without a hash approval when the "
            "plan is inside the pipeline's auto_approve policy",
        ),
    ] = False,
    storage: Annotated[
        str, typer.Option("--storage", help="Size of the state volume")
    ] = "10Gi",
    storage_class: Annotated[
        str | None,
        typer.Option("--storage-class", help="StorageClass of the state volume"),
    ] = None,
    cluster_rbac: Annotated[
        bool,
        typer.Option(
            "--cluster-rbac",
            help="Also allow ClusterRoles/ClusterRoleBindings (apps that declare them)",
        ),
    ] = False,
    delete_volumes: Annotated[
        bool,
        typer.Option(
            "--delete-volumes",
            help="Let branch teardown delete the PersistentVolumes bound to the "
            "environment's claims (cluster-wide delete on PersistentVolumes)",
        ),
    ] = False,
    chart_cluster_kinds: Annotated[
        bool,
        typer.Option(
            "--chart-cluster-kinds",
            help="Also allow exactly the cluster-wide kinds the composition's "
            "charts declare (ChartInstall(allow_cluster=...))",
        ),
    ] = False,
    platform: Annotated[
        list[str] | None,
        typer.Option(
            "--platform", help="Build platform (repeatable), e.g. linux/arm64"
        ),
    ] = None,
    builder_image: Annotated[
        str | None,
        typer.Option(
            "--builder-image",
            help="Image of the cluster build Job, pinned by digest; without it "
            "branches deploy only images pushed with `piceli env push`",
        ),
    ] = None,
    build_git_secret: Annotated[
        str | None,
        typer.Option(
            "--build-git-secret",
            help="Secret (username/password) the build Job fetches the "
            "repository with (default piceli-build-git)",
        ),
    ] = None,
    builder_selector: Annotated[
        list[str] | None,
        typer.Option(
            "--builder-selector",
            help="key=value label of the builder node (repeatable; default "
            "piceli.io/builder=true on amd64)",
        ),
    ] = None,
    build_storage: Annotated[
        str, typer.Option("--build-storage", help="Size of a branch's build cache")
    ] = "20Gi",
    build_registry: Annotated[
        str | None,
        typer.Option(
            "--build-registry",
            help="oci://host[:port]/prefix the build pushes to (default: the "
            "pipeline's delivery)",
        ),
    ] = None,
    node_registry: Annotated[
        str | None,
        typer.Option(
            "--node-registry", help="host[:port] nodes pull from, when different"
        ),
    ] = None,
    root: Annotated[
        Path,
        typer.Option(
            "--root",
            help="The repository's working tree: the pipeline's named "
            "environments and idle_stop are read from it (when the file is there)",
        ),
    ] = Path("."),
    approve: Annotated[
        str | None, typer.Option("--approve", help="The plan hash to execute")
    ] = None,
    allow_exec: AllowExecOption = False,
    exec_sha256: ExecSha256Option = None,
    transport: TransportOption = "https",
    wait: Annotated[
        bool,
        typer.Option(
            "--wait",
            help="After the install, wait until every environment runs its "
            "revision with its checks passed (exit 0), or report the first "
            "failure (exit 1) or the timeout (exit 2)",
        ),
    ] = False,
    timeout: Annotated[
        str,
        typer.Option(
            "--timeout", help="With --wait or --canary: give up after (15m, 1h)"
        ),
    ] = "15m",
    interval: Annotated[
        float,
        typer.Option(
            "--interval", help="With --wait or --canary: seconds between reads", min=1
        ),
    ] = 10.0,
    canary: Annotated[
        bool,
        typer.Option(
            "--canary",
            help="With --approve, for a composition: before replacing the live "
            "controller, run the new image once as a Job that imports the "
            "composition and plans every environment without applying anything; "
            "a failure refuses the replacement (gitops-canary-failed)",
        ),
    ] = False,
    force: Annotated[
        bool,
        typer.Option(
            "--force",
            help="With --canary: replace the controller even if its canary failed",
        ),
    ] = False,
) -> None:
    """Install the GitOps controller (plan first; --approve HASH installs).

    The pipeline's named environments (EnvConfig(environments=...)) and its
    idle_stop are read from the working tree (--root) into the controller's
    config, so the plan hash covers every environment's trigger. Given a
    composition module (infra.py), every source, component and environment
    of it goes into the config instead (and --branches, --env and --tags are
    not used). A composition with an Environment(pipeline=...) is also
    followed in its own repository (--repo, default the origin remote of
    --root; branch --main-branch): the controller imports the module at that
    branch's commit, and the module path is relative to --root.
    """
    from piceli.gitops.config import (
        ControllerConfig,
        parse_duration,
        parse_selector,
    )
    from piceli.gitops.install import InstallSettings, plan_objects, render_controller
    from piceli.k8s.cli.gitops_watch import parse_timeout

    waiting: dict[str, Any] | None = None
    if wait:
        waiting = {
            "namespace": namespace,
            "timeout": parse_timeout(timeout),
            "interval": interval,
        }
    composition_entry = ":" not in pipeline and pipeline.endswith(".py")
    if canary and not composition_entry:
        reject(
            "gitops-config-invalid",
            "--canary tests a composition controller (gitops enable infra.py)",
        )
    if chart_cluster_kinds and not composition_entry:
        reject(
            "gitops-config-invalid",
            "--chart-cluster-kinds is for a composition whose environments "
            "install charts (gitops enable infra.py)",
        )
    if composition_entry:
        _enable_composition(
            pipeline, root=root, image=image, kubeconfig=kubeconfig, context=context,
            poll=poll, credentials_secret=credentials_secret, namespace=namespace,
            storage=storage, storage_class=storage_class, cluster_rbac=cluster_rbac,
            delete_volumes=delete_volumes, platform=platform, builder_image=builder_image,
            build_git_secret=build_git_secret, builder_selector=builder_selector,
            build_storage=build_storage, approve=approve, allow_exec=allow_exec,
            exec_sha256=exec_sha256, transport=transport, repo=repo,
            main_branch=main_branch, wait=waiting,
            canary={"timeout": parse_timeout(timeout), "interval": interval}
            if canary else None,
            force=force, chart_cluster_kinds=chart_cluster_kinds,
        )  # fmt: skip
        return
    if repo is None:
        reject("gitops-config-invalid", "--repo is required for a pipeline")
    with _guard():
        rules, idle = environment_rules(pipeline, root, env)
        config = ControllerConfig(
            pipeline=pipeline,
            repo=repo,
            branches=tuple(branches.split(",")),
            env=env,
            poll_seconds=parse_duration(poll or "60s"),
            main_branch=main_branch,
            tags=tags,
            main_auto_approve=main_auto_approve,
            platforms=tuple(platform or ()),
            builder_image=builder_image,
            build_git_secret=build_git_secret,
            builder_selector=parse_selector(builder_selector or []),
            build_storage=build_storage,
            build_registry=build_registry,
            node_registry=node_registry,
            namespace=namespace,
            environments=rules,
            idle_stop_seconds=idle,
        )
        settings = InstallSettings(
            image=image,
            credentials_secret=credentials_secret,
            storage=storage,
            storage_class=storage_class,
            cluster_rbac=cluster_rbac,
            delete_volumes=delete_volumes,
        )
    if not config.deploys_main and config.rule(main_branch) is None:
        say(f"note: {main_branch} matches no --branches glob; tags will not deploy it")
    for rule in config.environments:
        say(
            f"environment {rule.name}: follows "
            + (
                ", ".join(
                    [f"branch {b}" for b in rule.branches]
                    + [f"tag {t}" for t in rule.tags]
                    + (["promote"] if rule.promote else [])
                )
                or "nothing"
            )
        )
    objects = render_controller(config, settings)
    command = _command_line(
        "piceli gitops enable", pipeline, kubeconfig, context, namespace,
        repo=repo, branches=branches, poll=poll, image=image,
        credentials_secret=credentials_secret, env=env, main_branch=main_branch,
        tags=tags, storage=storage, storage_class=storage_class,
        builder_image=builder_image, build_git_secret=build_git_secret,
        build_storage=build_storage, build_registry=build_registry,
        node_registry=node_registry,
        root=None if root == Path(".") else str(root),
        flags={"--main-auto-approve": main_auto_approve, "--cluster-rbac": cluster_rbac, "--delete-volumes": delete_volumes, "--allow-exec": allow_exec},
        repeat={"--platform": platform or [], "--builder-selector": builder_selector or []},
        transport=transport,
    )  # fmt: skip
    with _api(kubeconfig, context, transport, allow_exec, exec_sha256) as api:
        with _guard():
            plan = plan_objects(
                api,
                objects,
                action="enable",
                config={"controller": config.to_dict(), "install": settings.to_dict()},
            )
        _run_plan(
            api, plan, approve, command, {"controller": config.to_dict()}, waiting
        )


def _enable_composition(
    entry: str,
    *,
    root: Path,
    image: str,
    kubeconfig: Path | None,
    context: str | None,
    poll: str | None,
    credentials_secret: str | None,
    namespace: str,
    storage: str,
    storage_class: str | None,
    cluster_rbac: bool,
    delete_volumes: bool,
    platform: list[str] | None,
    builder_image: str | None,
    build_git_secret: str | None,
    builder_selector: list[str] | None,
    build_storage: str,
    approve: str | None,
    allow_exec: bool,
    exec_sha256: str | None,
    transport: str,
    repo: str | None = None,
    main_branch: str = "main",
    wait: dict[str, Any] | None = None,
    canary: dict[str, Any] | None = None,
    force: bool = False,
    chart_cluster_kinds: bool = False,
) -> None:
    """``gitops enable infra.py``: the controller of a composition."""
    from piceli.gitops.config import parse_duration, parse_selector
    from piceli.gitops.install import InstallSettings, plan_objects, render_controller
    from piceli.infra import CompositionError
    from piceli.infra.composition import load_composition
    from piceli.infra.controller import CompositionConfig

    try:
        composition = load_composition(entry, root)
        followed = (
            composition_repo(composition, entry, root, repo, main_branch)
            if composition.pipelines or repo is not None
            else None
        )
    except CompositionError as error:
        reject(error.code, str(error))
    with _guard():
        config = CompositionConfig(
            composition=composition.to_dict(),
            repo=None if followed is None else followed.to_dict(),
            namespace=namespace,
            poll_seconds=parse_duration(
                poll
                or (
                    composition.cluster.controller.poll
                    if composition.cluster is not None
                    and composition.cluster.controller is not None
                    else "60s"
                )
            ),
            # 0.21: by default every architecture the cluster's nodes declare
            # (a workload runs on any of them; a DaemonSet on all).
            platforms=tuple(platform or _node_platforms(composition)),
            builder_image=builder_image,
            build_git_secret=build_git_secret or "piceli-build-git",
            builder_selector=parse_selector(builder_selector or []),
            build_storage=build_storage,
            telemetry=(
                composition.cluster.controller.telemetry.to_dict()
                if composition.cluster is not None
                and composition.cluster.controller is not None
                and composition.cluster.controller.telemetry is not None
                else None
            ),
            alarms=(
                composition.cluster.controller.alarms.to_dict()
                if composition.cluster is not None
                and composition.cluster.controller is not None
                and composition.cluster.controller.alarms is not None
                else None
            ),
        )
        controller = (
            composition.cluster.controller if composition.cluster is not None else None
        )
        settings = InstallSettings(
            image=image,
            credentials_secret=credentials_secret,
            storage=storage,
            storage_class=storage_class,
            cluster_rbac=cluster_rbac,
            node=controller.on if controller is not None else None,
            delete_volumes=delete_volumes
            or (controller is not None and controller.delete_volumes),
            chart_kinds=_chart_kinds(composition) if chart_cluster_kinds else (),
        )
    charts = _chart_environments(composition)
    if charts:
        _refuse_old_image(image, charts)
        _note_chart_kinds(composition, cluster_rbac, chart_cluster_kinds)
    if kubeconfig is None and composition.cluster is not None:
        from piceli.profiles import ProfileError

        try:
            kubeconfig, context = home_credentials(composition.cluster)
        except (ProfileError, ValueError):
            reject(
                "gitops-target-required",
                "the cluster's credential profile is unknown here: run piceli login "
                "or pass --kubeconfig FILE --context NAME",
            )
    say(f"composition {composition.name}: sources " + ", ".join(
        f"{source.key} ({source.url})" for source in composition.sources
    ))  # fmt: skip
    if followed is not None:
        say(
            f"composition repository {followed.name} ({followed.url}): follows "
            f"branch {followed.branch}, imports {followed.entry}"
        )
    for item in composition.environments:
        rules = ", ".join(
            f"{source.key} " + "|".join(_rule_text(rule) for rule in rules)
            for source, rules in item.sources
        )
        say(f"environment {item.name} ({item.namespace}): follows {rules}")
    for release in composition.nix_releases:
        if release.key_unset:  # 0.25.0: the controller holds it, nothing else
            say(
                f"warning: nix release {release.name}: {release.key_unset}; the "
                "controller publishes nothing for it until then"
            )
    objects = render_controller(config, settings)
    ui_objects, ui = _ui_objects(composition.cluster, namespace, image)
    if composition.cluster is not None and namespace == "piceli-system":
        # The stored declaration `cluster init` keeps (piceli-cluster): the
        # same upgrade updates it, so a later `cluster init` plans nothing.
        from piceli.infra.cluster_init import cluster_config

        ui_objects = [cluster_config(composition.cluster), *ui_objects]
    seen = {_object_key(item) for item in objects}
    objects += [item for item in ui_objects if _object_key(item) not in seen]
    # 0.109.0: the cluster's age identity, before the Deployment that mounts it.
    sops_secret, sops_age = sops_age_secret(composition, namespace)
    if sops_secret is not None:
        objects = _before_controller(objects, sops_secret)
    command = _command_line(
        "piceli gitops enable", entry, kubeconfig, context, namespace,
        poll=poll, image=image, credentials_secret=credentials_secret,
        repo=repo, main_branch=None if main_branch == "main" else main_branch,
        storage=storage, storage_class=storage_class, builder_image=builder_image,
        build_git_secret=build_git_secret, build_storage=build_storage,
        root=None if root == Path(".") else str(root),
        flags={"--cluster-rbac": cluster_rbac, "--chart-cluster-kinds": chart_cluster_kinds, "--delete-volumes": delete_volumes, "--allow-exec": allow_exec},
        repeat={"--platform": platform or [], "--builder-selector": builder_selector or []},
        transport=transport,
    )  # fmt: skip
    with _api(kubeconfig, context, transport, allow_exec, exec_sha256) as api:
        if charts:
            _refuse_old_controller(api, namespace, image, charts)
        with _guard():
            plan = plan_objects(
                api,
                objects,
                action="enable",
                config={"controller": config.to_dict(), "install": settings.to_dict()},
            )
        _run_plan(
            api,
            plan,
            approve,
            command,
            {"controller": config.to_dict(), "ui": ui, "sops_age": sops_age},
            wait,
            canary=None
            if canary is None
            else _canary_runner(objects, namespace, canary),
            force=force,
        )


# ------------------------------------------------ chart environments (0.134.0)

_IMAGE_VERSION = re.compile(r":v?([0-9]+\.[0-9]+\.[0-9]+)[^/@]*@sha256:")


def _chart_environments(composition: Any) -> list[str]:
    """The environments that install a Helm chart."""
    return [
        item.name
        for item in composition.environments
        if getattr(item, "chart", None) is not None
    ]


def _chart_kinds(composition: Any) -> tuple[str, ...]:
    """The kinds ``--chart-cluster-kinds`` grants: those the charts declare,
    without the two ``--cluster-rbac`` is for."""
    from piceli.envs.chart_rules import declared_kinds
    from piceli.gitops.install import CHART_KINDS_BY_CLUSTER_RBAC

    return tuple(
        kind
        for kind in declared_kinds(composition.environments)
        if kind not in CHART_KINDS_BY_CLUSTER_RBAC
    )


def _note_chart_kinds(composition: Any, cluster_rbac: bool, granted: bool) -> None:
    """Say which cluster-wide kinds of the charts this install does not allow."""
    from piceli.envs.chart_rules import declared_kinds
    from piceli.gitops.install import CHART_KINDS_BY_CLUSTER_RBAC

    for kind in declared_kinds(composition.environments):
        rbac = kind in CHART_KINDS_BY_CLUSTER_RBAC
        if not (cluster_rbac if rbac else granted):
            option = "--cluster-rbac" if rbac else "--chart-cluster-kinds"
            say(
                f"warning: a chart may create {kind} (allow_cluster), which this "
                f"controller has no right to; pass {option} to allow it"
            )


def _too_old(version: str, charts: list[str]) -> NoReturn:
    from piceli.envs.chart_rules import SINCE

    reject(
        "chart-controller-too-old",
        f"environment {charts[0]} installs a chart, which needs a controller of "
        f"piceli {SINCE} or later; --image runs {version}",
        version=version,
    )


def _refuse_old_image(image: str, charts: list[str]) -> None:
    """Refuse an ``--image`` whose tag names a version without charts."""
    from piceli.envs.chart_rules import SINCE
    from piceli.k8s.cli.gitops_release import _older

    found = _IMAGE_VERSION.search(image)
    if found is not None and _older(found[1], SINCE):
        _too_old(found[1], charts)


def _refuse_old_controller(
    api: Any, namespace: str, image: str, charts: list[str]
) -> None:
    """Refuse when ``--image`` is the image that runs now (same digest) and
    its published status says a version without charts."""
    from piceli.envs.chart_rules import SINCE
    from piceli.gitops import GitOpsError
    from piceli.gitops.install import NAME
    from piceli.gitops.state import read_status
    from piceli.k8s.cli.gitops_release import _older

    try:
        live = api.call(
            f"/apis/apps/v1/namespaces/{namespace}/deployments/{NAME}", "GET"
        )
        pod = (((live or {}).get("spec") or {}).get("template") or {}).get("spec") or {}
        running = str(((pod.get("containers") or [{}])[0]).get("image") or "")
        if running.rpartition("@")[2] != image.rpartition("@")[2]:
            return
        status = read_status(api.client, namespace) or {}
    except GitOpsError:
        return  # the plan's own reads report it
    version = str((status.get("controller") or {}).get("version") or "")
    if version and _older(version, SINCE):
        _too_old(version, charts)


def sops_age_secret(
    composition: Any, namespace: str
) -> tuple[dict[str, Any] | None, str]:
    """The Secret ``piceli-sops-age`` with the cluster's age identity (0.109.0).

    The identity is the local credential ``<cluster>-gitops-age`` (``piceli
    secrets setup`` or ``piceli secrets age NAME --generate``). Returns the
    Secret (never to print) and ``present``; without the credential, no
    Secret and ``absent``, with a note when a pipeline of the composition
    reads a ``Sops(...)`` source.
    """
    from piceli.gitops.install import render_sops_age_secret
    from piceli.infra.machines.credentials import credential_present, load_credential
    from piceli.infra.machines.model import InfraError
    from piceli.infra.machines.provided import gitops_age_identity

    cluster = getattr(composition, "cluster", None)
    if cluster is None:
        return None, "absent"
    name = gitops_age_identity(cluster.name)
    try:
        if credential_present(name):
            identity = load_credential(name, "age-identity")
            return render_sops_age_secret(namespace, identity), "present"
    except InfraError as error:
        reject(error.code, str(error))
    if declares_sops(composition):
        say(
            f"note: no {name} identity stored; sops sources will not resolve in "
            f"the controller (piceli secrets age {name} --generate)"
        )
    return None, "absent"


def declares_sops(composition: Any) -> bool:
    """Whether a pipeline of the composition reads a ``Sops(...)`` source.

    Best effort, from the pipelines already imported; a component's own
    secrets are read by the controller later and are not seen here.
    """
    pipelines: list[Any] = []
    for env in getattr(composition, "environments", ()):
        pipelines.append(getattr(env, "pipeline", None))
        pipelines += [
            getattr(placement, "pipeline", None)
            for placement in composition.placements_of(env)
        ]
    for pipeline in pipelines:
        for spec in (getattr(pipeline, "secrets", None) or {}).values():
            kind = (
                spec.get("type")
                if isinstance(spec, Mapping)
                else getattr(spec, "type", None)
            )
            if kind == "sops":
                return True
    return False


def _before_controller(
    objects: list[dict[str, Any]], item: dict[str, Any]
) -> list[dict[str, Any]]:
    """``objects`` with ``item`` just before the controller's Deployment."""
    from piceli.gitops.install import NAME

    at = next(
        (
            index
            for index, found in enumerate(objects)
            if found["kind"] == "Deployment" and found["metadata"]["name"] == NAME
        ),
        len(objects),
    )
    return [*objects[:at], item, *objects[at:]]


def _canary_runner(
    objects: list[dict[str, Any]], namespace: str, options: dict[str, Any]
) -> Callable[[Any], dict[str, Any]]:
    from piceli.gitops.canary import run_canary

    def run(api: Any) -> dict[str, Any]:
        return run_canary(
            api, objects, namespace, timeout=options["timeout"],
            interval=options["interval"], say=say,
        )  # fmt: skip

    return run


def _object_key(item: Mapping[str, Any]) -> tuple[str, str | None, str]:
    meta = item["metadata"]
    return (item["kind"], meta.get("namespace"), meta["name"])


def _ui_objects(
    cluster: Any, namespace: str, image: str
) -> tuple[list[dict[str, Any]], str]:
    """The in-cluster UI's objects ``gitops enable`` re-applies, and its state.

    A composition whose ``Cluster`` declares a ``Ui`` has the UI installed by
    ``piceli cluster init``; ``gitops enable`` plans the same objects (the
    same renderer), so one upgrade moves the controller and the UI to a new
    image under one plan hash. The UI's image is ``Ui(image=)``, else
    ``Controller(image=)``, else ``--image``. States: ``included``,
    ``not-declared``, ``unavailable`` (this build has no UI renderer) and
    ``other-namespace`` (the controller is not in ``piceli-system``, where
    ``cluster init`` installs the UI).
    """
    import dataclasses

    from piceli.infra.cluster_init import NAMESPACE as UI_NAMESPACE
    from piceli.infra.cluster_init import ui_renderer

    if cluster is None or cluster.ui is None:
        return [], "not-declared"
    if namespace != UI_NAMESPACE:
        say(
            f"note: the UI lives in {UI_NAMESPACE} (piceli cluster init); this "
            f"controller is in {namespace}, so its UI is not changed"
        )
        return [], "other-namespace"
    render = ui_renderer()
    if render is None:
        return [], "unavailable"
    controller = cluster.controller
    declared = cluster.ui.image or (controller.image if controller else None)
    if declared is None:
        # The UI runs the controller's image: the one being installed.
        cluster = dataclasses.replace(
            cluster, ui=dataclasses.replace(cluster.ui, image=image)
        )
    elif cluster.ui.image is None and declared != image:
        say(
            "note: the UI runs Controller(image=...) of the composition, which "
            "is not --image; set both to upgrade them together"
        )
    try:
        objects = render(cluster)
    except ValueError as error:
        reject(str(getattr(error, "code", "ui-install-image-unpinned")), str(error))
    ui_image = next(
        (
            item["spec"]["template"]["spec"]["containers"][0]["image"]
            for item in objects
            if item["kind"] == "Deployment"
        ),
        None,
    )
    say(f"ui: piceli-ui in {UI_NAMESPACE} runs {ui_image}")
    return objects, "included"


def composition_repo(
    composition: Any, entry: str, root: Path, repo: str | None, branch: str
) -> Any:
    """The composition's own repository: ``--repo`` or the origin remote of ``root``.

    Also checks every pipeline environment's host builds: each spec is inside
    the repository and each context reads a source the environment follows
    (or the repository itself).

    :raises CompositionError: ``composition-invalid``,
        ``component-build-unsupported``.
    """
    import os
    import subprocess

    from piceli.infra import CompositionError, Source
    from piceli.infra.pipelines import RepoSettings, spec_paths

    def invalid(message: str) -> CompositionError:
        return CompositionError("composition-invalid", message)

    base = root.resolve()
    if repo is None:
        try:
            found = subprocess.run(
                ["git", "-C", str(base), "remote", "get-url", "origin"],
                capture_output=True,
                text=True,
                timeout=30,
                check=False,
                env={**os.environ, "GIT_TERMINAL_PROMPT": "0"},
            )
        except (OSError, subprocess.TimeoutExpired):
            found = None
        if found is None or found.returncode != 0 or not found.stdout.strip():
            raise invalid(
                "an environment deploys a pipeline: the controller follows the "
                "composition's repository; run from its clone (--root) with an "
                "origin remote, or pass --repo URL"
            )
        repo = found.stdout.strip()
    try:
        url = Source(repo).url
    except CompositionError:
        raise invalid("--repo is not a Git URL without credentials") from None
    path = (base / entry).resolve()
    try:
        relative = path.relative_to(base).as_posix()
    except ValueError:
        raise invalid("the composition module is outside --root") from None
    same = [source for source in composition.sources if source.url == url]
    name = same[0].key if same else Source(url).key
    settings = RepoSettings(name=name, url=url, branch=branch, entry=relative)
    for item in composition.environments:
        if item.pipeline is None:
            continue
        followed = {source.key for source, _ in item.sources} | {name}
        for _, build in spec_paths(item.pipeline, base):
            try:
                spec = build.load()
            except Exception as error:
                code = getattr(error, "code", type(error).__name__)
                raise invalid(
                    f"environment {item.name!r}: its build spec ({code})"
                ) from None
            for context in spec.contexts:
                if context.source is not None and context.source not in followed:
                    raise invalid(
                        f"environment {item.name!r}: context {context.name!r} reads "
                        f"source {context.source!r}, which it does not follow"
                    )
    return settings


def _rule_text(rule: Any) -> str:
    from piceli.envs.model import BRANCH, Branch, Tag

    if rule == BRANCH:
        return "{branch}"
    if isinstance(rule, Branch):
        return f"branch {rule.name}"
    if isinstance(rule, Tag):
        return f"tag {rule.pattern}"
    return "promote"


def environment_rules(
    entry: str, root: Path, env: str | None
) -> tuple[tuple[Any, ...], int | None]:
    """The named environments' rules and ``idle_stop`` of the pipeline at ``root``.

    Nothing when the pipeline file is not in ``root`` (0.13 behaviour: the
    controller then deploys branches and main by tags only).

    :raises GitOpsError: ``gitops-pipeline-invalid`` when it is there and
        does not load.
    """
    from piceli.gitops import GitOpsError
    from piceli.gitops.config import EnvRule

    module = entry.rpartition(":")[0]
    if not module.endswith(".py") or not (root / module).is_file():
        return (), None
    from piceli.app.render import load_target
    from piceli.pipeline import Pipeline

    try:
        value = load_target(entry, root)
        if isinstance(value, Pipeline) and env is not None:
            value = value.for_environment(env)
    except Exception as error:  # the module raised while importing
        raise GitOpsError(
            "gitops-pipeline-invalid",
            f"cannot read the environments of {entry}: {type(error).__name__}",
        ) from None
    if not isinstance(value, Pipeline):
        raise GitOpsError("gitops-pipeline-invalid", f"{entry} is not a Pipeline")
    config = value.envs
    if config is None:
        return (), None
    rules = tuple(EnvRule.from_environment(item) for item in config.environments)
    return rules, config.idle_stop_seconds


def _command_line(
    head: str,
    pipeline: str | None,
    kubeconfig: Path | None,
    context: str | None,
    namespace: str,
    *,
    flags: dict[str, bool],
    repeat: dict[str, list[str]],
    transport: str,
    **options: str | None,
) -> str:
    import shlex

    parts = [head] + ([pipeline] if pipeline else [])
    parts += ["--kubeconfig", str(kubeconfig), "--context", str(context)]
    if namespace != "piceli-system":
        parts += ["--namespace", namespace]
    defaults = {
        "branches": "main",
        "poll": "60s",
        "main_branch": "main",
        "tags": "v*",
        "storage": "10Gi",
        "build_storage": "20Gi",
    }
    for key, value in options.items():
        if value is not None and defaults.get(key) != value:
            parts += ["--" + key.replace("_", "-"), value]
    for option, values in repeat.items():
        for value in values:
            parts += [option, value]
    parts += [flag for flag, on in flags.items() if on]
    if transport != "https":
        parts += ["--transport", transport]
    return shlex.join(parts)


def controller_refs(namespace: str) -> list[dict[str, Any]]:
    """The controller's objects by name (what ``disable`` looks for)."""
    from piceli.gitops.install import (
        CLUSTERS_ROLE,
        CONFIG_MAP,
        DEPLOYER,
        NAME,
        SOPS_AGE_SECRET,
        STATE_CLAIM,
    )

    rbac = "rbac.authorization.k8s.io/v1"
    named = [
        ("v1", "ServiceAccount", NAME, namespace),
        (rbac, "Role", NAME, namespace),
        (rbac, "RoleBinding", NAME, namespace),
        (rbac, "Role", CLUSTERS_ROLE, namespace),
        (rbac, "RoleBinding", CLUSTERS_ROLE, namespace),
        (rbac, "ClusterRole", NAME, None),
        (rbac, "ClusterRoleBinding", NAME, None),
        (rbac, "ClusterRole", DEPLOYER, None),
        ("v1", "PersistentVolumeClaim", STATE_CLAIM, namespace),
        ("v1", "ConfigMap", CONFIG_MAP, namespace),
        ("v1", "ConfigMap", "piceli-gitops-status", namespace),
        ("v1", "ConfigMap", "piceli-gitops-requests", namespace),
        ("apps/v1", "Deployment", NAME, namespace),
        # 0.109.0: the cluster's age identity (enable wrote it; the local
        # credential keeps it, so enable puts it back).
        ("v1", "Secret", SOPS_AGE_SECRET, namespace),
    ]
    return [
        {
            "apiVersion": api,
            "kind": kind,
            "metadata": {"name": name, **({"namespace": ns} if ns else {})},
        }
        for api, kind, name, ns in named
    ]


@app.command("disable")
def disable(
    kubeconfig: KubeconfigOption = None,
    context: ContextOption = None,
    namespace: NamespaceOption = "piceli-system",
    delete_state: Annotated[
        bool,
        typer.Option(
            "--delete-state",
            help="Also delete the state volume (Git mirror, receipts, last-seen commits)",
        ),
    ] = False,
    approve: Annotated[
        str | None, typer.Option("--approve", help="The plan hash to execute")
    ] = None,
    allow_exec: AllowExecOption = False,
    exec_sha256: ExecSha256Option = None,
    transport: TransportOption = "https",
) -> None:
    """Remove the controller (plan first; --approve HASH removes). Never an environment."""
    from piceli.gitops.install import plan_objects, removable

    objects = removable(controller_refs(namespace), delete_state=delete_state)
    command = _command_line(
        "piceli gitops disable", None, kubeconfig, context, namespace,
        flags={"--delete-state": delete_state, "--allow-exec": allow_exec},
        repeat={}, transport=transport,
    )  # fmt: skip
    with _api(kubeconfig, context, transport, allow_exec, exec_sha256) as api:
        with _guard():
            plan = plan_objects(
                api,
                objects,
                action="disable",
                config={"namespace": namespace, "delete_state": delete_state},
            )
        _run_plan(
            api,
            plan,
            approve,
            command,
            {
                "kept": ["namespaces of the environments", "Namespace/" + namespace]
                + (
                    []
                    if delete_state
                    else ["PersistentVolumeClaim/piceli-gitops-state"]
                )
            },
        )


def _node_platforms(composition: Any) -> tuple[str, ...]:
    """``linux/<arch>`` of every node the composition's cluster declares;
    ``linux/amd64`` when it declares none."""
    cluster = getattr(composition, "cluster", None)
    found = sorted(
        {
            f"linux/{node.arch}"
            for node in getattr(cluster, "nodes", None) or ()
            if getattr(node, "arch", None) in {"amd64", "arm64"}
        }
    )
    return tuple(found) or ("linux/amd64",)


def _health(status: dict[str, Any] | None, ready: bool | None, now: float) -> str:
    from piceli.gitops.liveness import silence

    if status is None:
        return "starting" if ready else "down"
    controller = status.get("controller") or {}
    if ready is False:
        return "down"
    # 0.16.0: the heartbeat when the controller publishes one, else the last poll.
    quiet = silence(controller, now)
    if quiet["age"] is not None and quiet["age"] > quiet["limit"]:
        return "stale"
    # 0.27.1: a composition head that failed to import is not healthy.
    problem = (
        controller.get("last_error")
        or controller.get("composition_problem")
        # 0.38.0: a node under disk pressure holds a Piceli cache.
        or controller.get("storage_problem")
    )
    return "degraded" if problem else "healthy"


def status_body(channel: Any, namespace: str) -> dict[str, Any]:
    """The body of ``gitops status --json`` (``piceli.gitops-status.v1``):
    the published document, the controller's health and liveness, and the
    per-environment summary. :raises GitOpsError:"""
    import time

    document = channel.read_status()
    ready: bool | None = None
    live: dict[str, Any] | None = None
    api_client = getattr(channel, "client", None)
    if api_client is not None:
        from piceli.gitops import liveness
        from piceli.gitops.install import NAME, Api

        deployment = Api(api_client).call(
            f"/apis/apps/v1/namespaces/{namespace}/deployments/{NAME}", "GET"
        )
        rollout = (deployment or {}).get("status") or {}
        ready = bool(rollout.get("availableReplicas") or rollout.get("readyReplicas"))
        # 0.15.1: the controller's pod, not only its last document.
        live = liveness.check(Api(api_client), namespace, document, time.time())
    body: dict[str, Any] = {
        "schema": "piceli.gitops-status.v1",
        "health": _health(document, ready, time.time()),
        "deployment_ready": ready,
        **(document or {"controller": None, "envs": {}, "rejected_requests": []}),
    }
    if live is not None:
        body["controller_live"] = live
    from piceli.gitops.wait import summary

    # 0.17.0: per environment, what an agent needs (stage, attempt, retry, error).
    body["summary"] = summary(document)
    return body


@app.command("status")
def status(
    kubeconfig: KubeconfigOption = None,
    context: ContextOption = None,
    namespace: NamespaceOption = "piceli-system",
    state_dir: StateDirOption = None,
    transport: TransportOption = "https",
    as_json: JsonOption = False,
) -> None:
    """Controller health, repository, last poll and every branch's state."""
    with _channel(state_dir, kubeconfig, context, namespace, transport) as channel:
        with _guard():
            body = status_body(channel, namespace)
    health = body["health"]
    live = body.get("controller_live")
    controller = body.get("controller") or {}
    say(
        f"gitops controller: {health}"
        + (f" (last poll {controller.get('last_poll')}" if controller else "")
        + (
            f", heartbeat {controller['heartbeat_at']}"
            if controller.get("heartbeat_at")
            else ""
        )
        + (")" if controller else "")
    )
    if live is not None and live.get("message"):
        say(f"  controller {live['state']}: {live['message']}")
    if live is not None and live.get("status_is_stale"):
        say(f"  NOTE: {live['note']}; the states below are as of then")
    if controller:
        say(
            f"  repo {controller.get('repo')} branches {','.join(controller.get('branches') or [])}"
        )
        if controller.get("last_error"):
            detail = controller.get("last_error_detail")
            say(
                f"  last error: {controller['last_error']}"
                + (f": {detail}" if detail else "")
            )
        if controller.get("composition_problem"):  # 0.27.1
            say(f"  {controller['composition_problem']}")
        if controller.get("storage_problem"):  # 0.38.0
            say(f"  {controller['storage_problem']}")
    for key, source in (body.get("sources") or {}).items():
        if source.get("error"):
            # 0.19: Git's masked message (an expired token, a wrong URL).
            say(f"  source {key}: {source.get('error_detail') or source['error']}")
    for branch, env in (body.get("envs") or {}).items():
        line = f"  {branch}: {env.get('state')} {str(env.get('commit') or '')[:12]}"
        if env.get("namespace"):
            line += f" in {env['namespace']}"
        chart = env.get("chart")
        if chart:  # 0.134.0: the Helm release it runs
            line += (
                f"; chart release {chart.get('release')} revision "
                f"{chart.get('revision') or '?'} ({chart.get('version') or '?'} "
                f"{str(chart.get('digest') or '')[:19]})"
            )
        if env.get("state") == "approval-required":
            line += f"; approve: piceli gitops approve {branch} {env.get('plan_hash')}"
        elif env.get("reason"):
            line += f" ({env['reason']})"
        if env.get("waiting_for"):  # 0.27.1: what a waiting build waits for
            line += f"; {env['waiting_for']}"
        completing = env.get("completing") or {}
        if completing.get("build"):  # 0.114.0: applied early, the rest builds
            line += (
                f"; applied {completing.get('platform')} early, completing "
                + ", ".join(completing.get("platforms_left") or ("?",))
            )
        later = (env.get("later") or {}).get("images")
        if later:  # 0.125.0: no workload uses them, so no deploy waits
            line += f"; still building {', '.join(later)} (used by no workload)"
        if env.get("blocked"):  # 0.27.1: nothing steps (no composition)
            line += f"; not stepped: {env['blocked']}"
        verification = env.get("verification") or {}
        if env.get("health") == "degraded":
            failing = [
                f"{item.get('check')} ({item['detail']})"
                if item.get("detail")
                else str(item.get("check"))
                for item in verification.get("failed") or ()
            ]
            line += "; degraded, failing checks: " + (", ".join(failing) or "?")
        elif env.get("last_action") == "verified":
            line += f"; verified ({verification.get('trigger')}), rolled nothing"
        checks = env.get("checks") or {}
        if checks.get("total"):
            line += (
                f"; checks {checks.get('state')} {checks.get('passed')}/"
                f"{checks.get('total')} at {checks.get('at')}"
            )
            if checks.get("failed"):
                details = {
                    item.get("name"): item.get("detail")
                    for item in checks.get("results") or ()
                    if not item.get("passed")
                }
                line += (
                    " (failing: "
                    + ", ".join(
                        f"{name}: {details[name]}" if details.get(name) else name
                        for name in checks["failed"]
                    )
                    + ")"
                )
        say(line)
        for cluster, entry in (env.get("clusters") or {}).items():
            # 0.15: one line per cluster of an environment on several.
            part = f"    {cluster}: {entry.get('state')}"
            if entry.get("reason"):
                part += f" ({entry['reason']})"
            if entry.get("state") == "unreachable":
                part += f"; last contact {entry.get('last_contact') or 'never'}"
            cluster_checks = entry.get("checks") or {}
            if cluster_checks.get("total"):
                part += (
                    f"; checks {cluster_checks.get('state')} "
                    f"{cluster_checks.get('passed')}/{cluster_checks.get('total')}"
                )
            say(part)
    for name, release in (body.get("nix_releases") or {}).items():
        # 0.25.0: a NixRelease the controller publishes.
        line = (
            f"  nix release {name}: {release.get('state')} "
            f"{release.get('tag') or ''} {str(release.get('commit') or '')[:12]}"
        ).rstrip()
        if release.get("state") == "approval-required":
            line += f"; approve: {release.get('approve_command')}"
        elif release.get("state") == "published":
            line += (
                f"; manifest {(release.get('published') or {}).get('manifest_sha256')}"
            )
        elif release.get("state") == "failed":
            line += f" ({(release.get('failure') or {}).get('reason')})"
        elif release.get("state") == "rejected":
            refusal = release.get("refusal") or {}
            line += f" ({release.get('reason')}: {refusal.get('message')})"
        if pinned := release.get("pinned"):
            line += (
                f"; pinned {pinned.get('input')} {str(pinned.get('commit'))[:12]} "
                f"verified on {pinned.get('environment')} "
                f"(run {pinned.get('verified_run')})"
            )
        say(line)
    if body.get("candidates"):
        # 0.83.0: the release candidates (Controller(candidate=)).
        from piceli.gitops.candidates import describe

        for item in body["candidates"]:
            say(f"  {describe(item)}")
    for name, item in sorted((body.get("release_runs") or {}).items()):
        if item.get("run"):  # 0.133.0: the release runs (gitops release)
            from piceli.gitops.release_runs import describe as describe_run

            say(f"  release {name}: {describe_run(item['run'])[0]}")
    if as_json:
        emit_json(body)


@app.command("wait")
def wait(
    env: Annotated[str, typer.Argument(help="The environment (pipeline), e.g. main")],
    commit: Annotated[
        str,
        typer.Argument(help="A commit of one of its sources (7 to 40 hex characters)"),
    ],
    kubeconfig: KubeconfigOption = None,
    context: ContextOption = None,
    namespace: NamespaceOption = "piceli-system",
    state_dir: StateDirOption = None,
    transport: TransportOption = "https",
    timeout: Annotated[
        int,
        typer.Option(
            "--timeout",
            help="Give up after this many seconds in all (0: no total limit; "
            "the wait ends on a state or a stall)",
            min=0,
        ),
    ] = 1800,
    stall: Annotated[
        int,
        typer.Option(
            "--stall",
            help="Give up when the controller, or the build host that claimed "
            "the build, reports nothing new for this many seconds (state "
            "stalled; 0: off)",
            min=0,
        ),
    ] = 600,
    interval: Annotated[
        float,
        typer.Option("--interval", help="Seconds between two status reads", min=1),
    ] = 10.0,
    complete: Annotated[
        bool,
        typer.Option(
            "--complete",
            help="An environment that applies early (early_apply): wait also "
            "until its build ends (its other platforms, and images that no workload "
            "uses); fail if it fails",
        ),
    ] = False,
    as_json: JsonOption = False,
) -> None:
    """Wait until ENV runs COMMIT: deployed, failed (stage, cause), stalled or
    timed out. Slow is not stuck: with ``--timeout 0`` only a state or a
    stall (``controller-not-live``, ``build-host-silent``,
    ``api-unreachable``) ends it."""
    import time

    from piceli.gitops import GitOpsError
    from piceli.gitops.state import ClusterUnreachable
    from piceli.gitops.wait import (
        COMMIT,
        WAIT_SCHEMA,
        Stall,
        Unnamed,
        approval_pending,
        approve_command,
        outcome,
        retry_cause,
        still_building,
    )

    if not COMMIT.fullmatch(commit):
        reject("gitops-request-invalid", "COMMIT is 7 to 40 lowercase hex characters")
    started = time.monotonic()
    seen, last, state = False, None, None
    body: dict[str, Any] = {"env": env, "commit": commit}
    stalled: dict[str, Any] | None = None
    deadline = Stall(stall)
    passed_over = Unnamed()
    unreadable: tuple[type[BaseException], ...] = (ClusterUnreachable, *_TRANSIENT)
    unread_since: float | None = None
    with _channel(state_dir, kubeconfig, context, namespace, transport) as channel:
        while True:
            try:
                document = channel.read_status()
                state, body = outcome(
                    document, env, commit, seen=seen, complete=complete
                )
                if state == "approval-required":
                    # 0.102.0: an approval already sent, not served yet, is
                    # waited for.
                    try:
                        queued = channel.requests()
                    except ClusterUnreachable:
                        raise
                    except Exception:  # no right to list requests
                        queued = {}
                    if approval_pending(queued, env, body.get("plan_hash")):
                        state, body["approval_pending"] = None, True
                    else:
                        # 0.118.0: served since the status was read? The
                        # controller publishes before it removes the request.
                        document = channel.read_status()
                        state, body = outcome(
                            document, env, commit, seen=seen, complete=complete
                        )
            except unreadable as error:
                # 0.48.0: a slow or dropped read of the API is retried until
                # --timeout, never the end of the wait. 0.102.0: also until
                # --stall seconds of reads in a row failed.
                now = time.monotonic()
                waited = now - started
                unread_since = now if unread_since is None else unread_since
                state = None
                if stall and now - unread_since >= stall:
                    stalled = {
                        "cause": "api-unreachable",
                        "silent_seconds": round(now - unread_since, 1),
                        "host": None,
                    }
                if stalled or (timeout and waited >= timeout):
                    break
                # 0.114.0: the error's own words, so a slow wait can be explained.
                said = " ".join(str(error).split())[:160]
                say(
                    f"{env}: status read failed ({type(error).__name__}"
                    + (f": {said}" if said else "")
                    + "); retrying"
                )
                time.sleep(
                    min(interval, max(0.0, timeout - waited)) if timeout else interval
                )
                continue
            except GitOpsError as error:
                reject(error.code, str(error))
            unread_since = None
            if state is None and passed_over.observe(
                document, seen=bool(body.get("seen"))
            ):
                state, body["cause"] = "superseded", "not-named"
            if state is None:
                stalled = deadline.observe(document, env, time.monotonic())
            seen = bool(body.get("seen"))
            # 0.114.0: a retrying line names the last attempt's cause and detail.
            cause = retry_cause(body) if body.get("state") == "retrying" else None
            # 0.114.0: an early apply names the platforms still building.
            left = still_building(body)
            line = (
                body.get("state"),
                body.get("stage"),
                body.get("attempt"),
                cause,
                tuple(left or ()),
            )
            if line != last:
                last = line
                say(
                    f"{env}: {body.get('state')}"
                    + (f", stage {body['stage']}" if body.get("stage") else "")
                    + (f", attempt {body['attempt']}" if body.get("attempt") else "")
                    + (
                        f", next retry {body['next_retry_at']}"
                        if body.get("next_retry_at")
                        else ""
                    )
                    + (f"; {cause}" if cause else "")
                    + (f"; completing {', '.join(left)}" if left else "")
                )
            waited = time.monotonic() - started
            if state is not None or stalled or (timeout and waited >= timeout):
                break
            time.sleep(
                min(interval, max(0.0, timeout - waited)) if timeout else interval
            )
    result = {
        "schema": WAIT_SCHEMA,
        **body,
        **({"cause": stalled["cause"], "stalled": stalled} if stalled else {}),
        "state": state or ("stalled" if stalled else "timed-out"),
        "env_state": body.get("state"),
        "waited_seconds": round(time.monotonic() - started, 1),
    }
    say(
        f"{env} {commit}: {result['state']}"
        + (
            f" in stage {result.get('stage')} ({result.get('cause')})"
            if result["state"] == "failed"
            else ""
        )
        + (
            # 0.114.0: applied early; the other platforms still build.
            f"; completing {', '.join(still_building(result))}"
            if result["state"] == "deployed" and still_building(result)
            else ""
        )
        + (
            f": {stalled['cause']}"
            + (f" ({stalled['host']})" if stalled["host"] else "")
            + f", nothing new for {int(stalled['silent_seconds'])}s"
            if stalled
            else ""
        )
    )
    error = result.get("controller_error") or {}
    if error.get("detail"):
        # 0.19: the controller cannot read Git; nothing new will deploy.
        say(f"  controller: {error['detail']} ({error['reason']})")
    failing = [
        f"{item['name']}: {item['detail']}" if item.get("detail") else item["name"]
        for item in result.get("failed_checks") or ()
    ]
    if failing:
        say("  failing checks: " + "; ".join(failing))
    if result["state"] == "approval-required":
        result["approve_command"] = approve_command(
            env, result.get("plan_hash"), kubeconfig=kubeconfig, context=context,
            namespace=namespace, state_dir=state_dir, transport=transport,
        )  # fmt: skip
        say("approve with:")
        say(f"  {result['approve_command']}")
    if as_json:
        emit_json(result)
    if result["state"] == "approval-required":
        raise typer.Exit(EXIT_APPROVAL)
    if result["state"] != "deployed":
        raise typer.Exit(1)


#: 0.52.0: one trace per host release (``gitops approve``, ``gitops build``).
TraceparentOption = Annotated[
    str | None,
    typer.Option(
        "--traceparent",
        help="A NixRelease: the W3C traceparent (00-<32 hex>-<16 hex>-<2 hex>) "
        "its publish and the hosts' deploy join",
    ),
]


@app.command("approve")
def approve_env(
    env: Annotated[
        str, typer.Argument(help="The branch (environment) waiting for approval")
    ],
    plan_hash: Annotated[
        str, typer.Argument(help="The plan hash `gitops status` shows")
    ],
    traceparent: TraceparentOption = None,
    kubeconfig: KubeconfigOption = None,
    context: ContextOption = None,
    namespace: NamespaceOption = "piceli-system",
    state_dir: StateDirOption = None,
    transport: TransportOption = "https",
) -> None:
    """Approve the pending plan of ENV; the controller applies it on its next poll."""
    from piceli.gitops.state import approve_request

    with _guard():
        key, body = approve_request(env, plan_hash, via="cli", traceparent=traceparent)
    with _channel(state_dir, kubeconfig, context, namespace, transport) as channel:
        with _guard():
            channel.add_request(key, body)
    say(
        f"approval of {env} recorded; the controller applies it on its next poll if the plan is unchanged"
    )
    emit_json(
        {"state": "requested", "request": key, "env": env, "plan_hash": plan_hash}
    )


cache_app = typer.Typer(
    help="The cluster build cache (cargo targets on the build cache claim).",
    no_args_is_help=True,
)
app.add_typer(cache_app, name="cache")


@cache_app.command("clear")
def cache_clear(
    crate: Annotated[
        list[str] | None,
        typer.Option("--crate", help="Only this crate's artifacts (repeat)"),
    ] = None,
    kubeconfig: KubeconfigOption = None,
    context: ContextOption = None,
    namespace: NamespaceOption = "piceli-system",
    state_dir: StateDirOption = None,
    transport: TransportOption = "https",
) -> None:
    """Ask the controller to empty its build cache (a corrupted cargo cache)."""
    from piceli.gitops.state import cache_clear_request

    with _guard():
        key, body = cache_clear_request(list(crate or ()))
    with _channel(state_dir, kubeconfig, context, namespace, transport) as channel:
        with _guard():
            channel.add_request(key, body)
    say(
        "build cache clear recorded"
        + (f" ({', '.join(body['crates'])})" if body["crates"] else "")
        + "; the controller runs it between steps, on its next poll "
        "(controller.cache_clear in gitops status)"
    )
    emit_json({"state": "requested", "request": key, "crates": body["crates"]})


@app.command("sync")
def sync(
    env: Annotated[
        str | None,
        typer.Argument(help="The environment to deploy now (default: every one)"),
    ] = None,
    component: Annotated[
        str | None,
        typer.Option(
            "--component",
            help="Also rebuild this component, even when its source did not change "
            "(a composition controller)",
        ),
    ] = None,
    kubeconfig: KubeconfigOption = None,
    context: ContextOption = None,
    namespace: NamespaceOption = "piceli-system",
    state_dir: StateDirOption = None,
    transport: TransportOption = "https",
) -> None:
    """Ask the controller to deploy ENV now at its revision (--component: rebuild one)."""
    from piceli.gitops.state import sync_request

    with _guard():
        key, body = sync_request(env, component)
    with _channel(state_dir, kubeconfig, context, namespace, transport) as channel:
        with _guard():
            channel.add_request(key, body)
    say(
        f"sync of {env or 'every environment'} recorded; the controller deploys it "
        "on its next poll (an approval may still be required)"
    )
    emit_json(
        {
            "state": "requested",
            "request": key,
            "env": env,
            "component": component,
        }
    )


def _requester(by: str | None) -> str | None:
    """Who asks (``--by``, else this machine's user name): recorded with the build."""
    if by:
        return by
    import getpass

    try:
        return getpass.getuser()
    except (KeyError, OSError):
        return None


@app.command("build")
def build(
    name: Annotated[
        str, typer.Argument(help="The NixRelease (its host) or environment to build")
    ],
    ref: Annotated[
        str | None,
        typer.Option(
            "--ref",
            help="A tag of the release, its branch or a full commit (default: "
            "the newest); an environment builds the commit it follows",
        ),
    ] = None,
    approve: Annotated[
        str | None,
        typer.Option(
            "--approve",
            help="Approve the plan in one go when its digest is this sha256:... "
            "(a NixRelease)",
        ),
    ] = None,
    by: Annotated[
        str | None, typer.Option("--by", help="Who asks (default: your user name)")
    ] = None,
    traceparent: TraceparentOption = None,
    kubeconfig: KubeconfigOption = None,
    context: ContextOption = None,
    namespace: NamespaceOption = "piceli-system",
    state_dir: StateDirOption = None,
    transport: TransportOption = "https",
) -> None:
    """Ask the controller to build NAME now: a NixRelease plans --ref, an
    environment rebuilds its images; the same gate, plan and approval apply."""
    from piceli.gitops.state import build_request

    with _guard():
        key, body = build_request(
            name, ref, via="cli", by=_requester(by), approve=approve,
            traceparent=traceparent,
        )  # fmt: skip
    with _channel(state_dir, kubeconfig, context, namespace, transport) as channel:
        with _guard():
            channel.add_request(key, body)
    say(
        f"build of {name}" + (f" at {ref}" if ref else "") + " recorded; the "
        "controller plans it on its next poll (piceli gitops builds --target "
        f"{name}; approve with piceli gitops approve {name} DIGEST"
        + (" unless the digest is the one given" if approve else "")
        + ")"
    )
    emit_json(
        {
            "state": "requested",
            "request": key,
            "name": name,
            "ref": ref,
            "trigger": {"kind": "cli", "by": body.get("by")},
            "approve": approve,
        }
    )


@app.command("cancel")
def cancel(
    name: Annotated[
        str, typer.Argument(help="The NixRelease or environment whose build to cancel")
    ],
    by: Annotated[
        str | None, typer.Option("--by", help="Who asks (default: your user name)")
    ] = None,
    kubeconfig: KubeconfigOption = None,
    context: ContextOption = None,
    namespace: NamespaceOption = "piceli-system",
    state_dir: StateDirOption = None,
    transport: TransportOption = "https",
) -> None:
    """Cancel NAME's queued or running build: unclaimed it is dropped,
    claimed the build host stops at its next stage."""
    from piceli.gitops.state import build_cancel_request

    with _guard():
        key, body = build_cancel_request(name, via="cli", by=_requester(by))
    with _channel(state_dir, kubeconfig, context, namespace, transport) as channel:
        with _guard():
            channel.add_request(key, body)
    say(
        f"cancel of {name}'s build recorded; the controller drops it on its next "
        "poll (gitops-build-not-running in gitops status when none runs)"
    )
    emit_json({"state": "requested", "request": key, "name": name})


@app.command("builds")
def builds(
    target: Annotated[
        str | None, typer.Option("--target", help="Only this target's builds")
    ] = None,
    stage: Annotated[
        str | None,
        typer.Option(
            "--state",
            help="Only builds in this stage (queued, building, published, failed, "
            "...), or active for the unfinished ones",
        ),
    ] = None,
    kubeconfig: KubeconfigOption = None,
    context: ContextOption = None,
    namespace: NamespaceOption = "piceli-system",
    state_dir: StateDirOption = None,
    transport: TransportOption = "https",
    as_json: JsonOption = False,
) -> None:
    """List every build the controller knows (NixRelease publishes, image
    builds, train handoffs): trigger, commit, host, stage, step times, log
    tail, targets."""
    import time

    from piceli.infra import builds as projection

    if stage is not None and stage != "active" and stage not in projection.STAGES:
        reject(
            "gitops-request-invalid",
            f"--state is active or one of {', '.join(projection.STAGES)}",
        )
    with _channel(state_dir, kubeconfig, context, namespace, transport) as channel:
        with _guard():
            status = channel.read_status()
            read = getattr(channel, "read_history", None)
            history = read() if callable(read) else None
    if status is None:
        reject("gitops-not-installed", "no GitOps controller status")
    document = projection.records(
        status, history, now=time.time(), target=target, state=stage
    )
    say(f"{len(document['builds'])} build(s)")
    for item in document["builds"]:
        trigger = item["trigger"]
        ref = item.get("tag") or item.get("branch") or ""
        say(
            f"  {item['kind']:<13} {item.get('target') or '-':<20} {item['stage']:<17} "
            f"{(item.get('commit') or '')[:12]:<12} {ref:<16} "
            f"{trigger.get('kind') or '-'}"
            + (f" by {trigger['by']}" if trigger.get("by") else "")
            + (f" on {item['host']}" if item.get("host") else "")
            + (
                f"; runs on {', '.join(item['running_on'])}"
                if item["running_on"]
                else ""
            )
            + (
                "; published, host not switched yet"
                if item.get("host_switch") == "not-switched-yet"
                else ""
            )
            + _commands_line(item.get("steps") or ())
        )
    if as_json:
        emit_json(document)


def _commands_line(steps: Any) -> str:
    """0.75.0: a build's command steps and their seconds, for ``gitops builds``.
    0.103.0: then each reuse step's outcome (``reused site``, ``built site``)."""
    ran = [
        step
        for step in steps
        if str(step.get("kind") or "").startswith(("command-", "shared-"))
        and isinstance(step.get("seconds"), int | float)
    ]
    if not ran:
        return ""
    reuse = [
        f"{step['reuse'].get('outcome')} {step['reuse'].get('name')}"
        + (
            f" after waiting {step['reuse']['waited_seconds']:.0f}s for run "
            f"{step['reuse'].get('waited_for')}"
            if isinstance(step["reuse"].get("waited_seconds"), int | float)
            else ""
        )
        for step in ran
        if isinstance(step.get("reuse"), dict)
    ]
    return _ran_line(ran) + (f"; {', '.join(reuse)}" if reuse else "")


def _ran_line(ran: list[Any]) -> str:
    """The command steps' count and seconds (0.75.0)."""
    total = sum(float(step["seconds"]) for step in ran)
    starts = [step.get("start_seconds") for step in ran]
    if all(isinstance(item, int | float) for item in starts):
        # 0.78.0: overlapping steps (shared commands run alongside): the
        # wall time from the first start to the last end, then the sum.
        span = max(float(s["start_seconds"]) + float(s["seconds"]) for s in ran) - min(
            float(s["start_seconds"]) for s in ran
        )
        if span < total - 1:
            return f"; {len(ran)} command(s) in {span:.0f}s ({total:.0f}s of work)"
    return f"; {len(ran)} command(s) in {total:.0f}s"


HostArgument = Annotated[
    str,
    typer.Argument(help="The build host (as builder serve names it) or builder node"),
]
SinceOption = Annotated[
    str | None,
    typer.Option(
        "--since",
        help="Only images whose build ended at or after this ISO time "
        "(2026-10-01, 2026-10-01T12:00:00Z)",
    ),
]


@app.command("suspects")
def suspects(
    host: Annotated[
        str,
        typer.Option(
            "--host", help="The build host or builder node whose images to list"
        ),
    ],
    since: SinceOption = None,
    kubeconfig: KubeconfigOption = None,
    context: ContextOption = None,
    namespace: NamespaceOption = "piceli-system",
    state_dir: StateDirOption = None,
    transport: TransportOption = "https",
    as_json: JsonOption = False,
) -> None:
    """List the deployed images a build host (or node) built, in every environment."""
    from piceli.infra import provenance

    try:
        moment = provenance.parse_since(since)
    except ValueError as error:
        reject("gitops-request-invalid", str(error))
    with _channel(state_dir, kubeconfig, context, namespace, transport) as channel:
        with _guard():
            document = channel.read_status()
    found = provenance.suspects(document, host, moment)
    say(
        f"{len(found)} deployed image(s) built on {host}"
        + (f" since {since}" if since else "")
        + (f"; rebuild them: piceli gitops rebuild --host {host}" if found else "")
    )
    for item in found:
        built = item.get("provenance") or {}
        say(
            f"  {item['env']}"
            + (f"@{item['cluster']}" if item.get("cluster") else "")
            + f" {item['component']}: {item.get('image')} "
            f"(built {built.get('started_at')} .. {built.get('finished_at')})"
        )
    if as_json:
        emit_json(
            {
                "schema": "piceli.gitops-suspects.v1",
                "host": host,
                "since": since,
                "images": found,
            }
        )


@app.command("rebuild")
def rebuild(
    host: Annotated[
        str,
        typer.Option(
            "--host", help="Rebuild every deployed image this host (or node) built"
        ),
    ],
    since: SinceOption = None,
    kubeconfig: KubeconfigOption = None,
    context: ContextOption = None,
    namespace: NamespaceOption = "piceli-system",
    state_dir: StateDirOption = None,
    transport: TransportOption = "https",
) -> None:
    """Ask the controller to rebuild the images a host built and deploy them."""
    from piceli.gitops.state import rebuild_request

    with _guard():
        key, body = rebuild_request(host, since)
    with _channel(state_dir, kubeconfig, context, namespace, transport) as channel:
        with _guard():
            channel.add_request(key, body)
    say(
        f"rebuild of the images built on {host}"
        + (f" since {since}" if since else "")
        + " recorded; the controller drops their cached builds and deploys each "
        "environment that runs one on its next poll (an approval may still be "
        "required; controller.last_rebuild in gitops status)"
    )
    emit_json({"state": "requested", "request": key, "host": host, "since": since})


@app.command("hosts")
def hosts(
    kubeconfig: KubeconfigOption = None,
    context: ContextOption = None,
    namespace: NamespaceOption = "piceli-system",
    state_dir: StateDirOption = None,
    transport: TransportOption = "https",
    as_json: JsonOption = False,
) -> None:
    """The health events, quarantine, source blocks and container-engine
    backoff the controller recorded per build host, and (0.89.0) whether
    its in-cluster fallback waits for each host (busy, live, upgrading,
    stale; 0.103.0: held, with its hold)."""
    with _channel(state_dir, kubeconfig, context, namespace, transport) as channel:
        with _guard():
            document = channel.read_status() or {}
    from piceli.gitops.alarms import version_mismatches

    controller = document.get("controller") or {}
    found = controller.get("build_health") or {}
    # 0.75.0: sources a host could not fetch, and hosts whose container
    # engine could not start a build (backed off or blocked).
    sources = controller.get("source_quarantine") or {}
    engine = controller.get("engine_backoff") or {}
    # 0.33.0: hosts that claim nothing until they run the controller's version.
    mismatched = version_mismatches(controller)
    for name, seen in mismatched.items():
        say(
            f"{name:<16} host  VERSION MISMATCH: piceli {seen}, the controller "
            f"{controller.get('version')}; it claims nothing until upgraded"
        )
    for name, item in sorted(engine.items()):
        blocked = item.get("state") == "blocked"
        say(
            f"{name:<16} host  "
            + (
                "ENGINE BLOCKED"
                if blocked
                else f"engine backoff until {item.get('until')}"
            )
            + f": the container engine could not start {item.get('failures')} "
            f"build(s) in a row since {item.get('since')} (last at {item.get('at')}: "
            f"{item.get('reason')}); cause: container engine"
            + (f" (piceli gitops release-host {name})" if blocked else "")
        )
    for name, held in sorted(sources.items()):
        for source, item in sorted((held or {}).items()):
            failures = item.get("failures")
            say(
                f"{name:<16} host  SOURCE BLOCKED {source} since {item.get('at')}"
                # 0.115.0: failures in a row (each doubles the block).
                + (f" ({failures} failure(s) in a row)" if failures else "")
                + f": {item.get('reason')}; cause: source; "
                # 0.115.0: when it tries again, and how to let it try now.
                + (
                    f"tries again at {item.get('until')}; "
                    f"piceli gitops release-host {name} now"
                    if item.get("until")
                    else f"piceli gitops release-host {name}"
                )
            )
    # 0.89.0: whether the in-cluster fallback waits for each host, and why not.
    from piceli.infra.build_host_status import liveness
    from piceli.infra.remote_builds import CLAIM_STALE_SECONDS, LEASE_SECONDS

    alive = liveness(controller)
    for name, item in alive.items():
        state = item["state"]
        hold = item.get("hold") or {}
        held = (
            f"HELD until {hold.get('until')}: {hold.get('reason')} (by "
            f"{hold.get('by')}; piceli dev hold)"
        )
        if state == "busy":
            text = f"busy: builds {', '.join(item['builds'])}"
            if hold:  # 0.103.0: held while a build it took still runs
                text += f"; {held}"
        elif state == "held":  # 0.103.0
            text = (
                f"{held}: it claims nothing new; the in-cluster fallback waits for it"
            )
        elif state == "live":
            text = f"live: last heard {item['last_seen']} ({item['seen']})"
        elif state == "upgrading":
            moving = item["upgrading"]
            text = (
                f"UPGRADING: runs piceli {moving.get('version')}, restarts on "
                f"{moving.get('to')} (since {moving.get('since')}); the fallback "
                f"waits for it until {item['until']}"
            )
        elif state == "stale":
            text = (
                f"STALE: last heard {item['last_seen']} ({item['seen']}), over "
                f"{int(CLAIM_STALE_SECONDS // 60)} min ago: taken for gone; the "
                "in-cluster fallback does not wait for it (an idle builder serve "
                f"renews its lease every {int(LEASE_SECONDS // 60)} min)"
            )
        else:
            text = "never seen: is builder serve running there?"
        say(f"{name:<16} host  {text}")
    if not found and not mismatched and not sources and not engine:
        say("no health events or blocks recorded for any build host or builder node")
    for name, entry in sorted(found.items()):
        line = f"{name:<16} {entry.get('kind') or '?':<5} "
        if entry.get("quarantined"):
            line += (
                f"QUARANTINED since {entry.get('since')}: {entry.get('reason')} "
                f"(piceli gitops release-host {name})"
            )
        else:
            line += f"{entry.get('recent', 0)} recent health event(s)"
        say(line)
    if as_json:
        emit_json(
            {
                "schema": "piceli.gitops-hosts.v1",
                "hosts": found,
                "controller_version": controller.get("version"),
                "version_mismatch": mismatched,
                "source_quarantine": sources,  # 0.75.0
                "engine_backoff": engine,  # 0.75.0
                "liveness": alive,  # 0.89.0
            }
        )


@app.command("release-host")
def release_host(
    host: HostArgument,
    kubeconfig: KubeconfigOption = None,
    context: ContextOption = None,
    namespace: NamespaceOption = "piceli-system",
    state_dir: StateDirOption = None,
    transport: TransportOption = "https",
) -> None:
    """Ask the controller to forget a build host's health events (end its quarantine)."""
    from piceli.gitops.state import host_release_request

    with _guard():
        key, body = host_release_request(host)
    with _channel(state_dir, kubeconfig, context, namespace, transport) as channel:
        with _guard():
            channel.add_request(key, body)
    say(
        f"release of {host} recorded; the controller forgets its health events "
        "on its next poll (a docker or native host's own record: piceli dev "
        "release-host)"
    )
    emit_json({"state": "requested", "request": key, "host": host})


def promote(
    target: Annotated[
        str,
        typer.Argument(
            help="BRANCH@SHA (to main), or the named environment followed by BRANCH@SHA"
        ),
    ],
    source: Annotated[
        str | None,
        typer.Argument(
            help="BRANCH@SHA when the first argument names an environment",
            show_default=False,
        ),
    ] = None,
    kubeconfig: KubeconfigOption = None,
    context: ContextOption = None,
    namespace: NamespaceOption = "piceli-system",
    state_dir: StateDirOption = None,
    transport: TransportOption = "https",
    from_env: Annotated[
        str | None,
        typer.Option(
            "--from",
            help="0.25.0: TARGET is a NixRelease's host; pin the newest commit "
            "this environment (its gate's) ran with passed release checks in "
            "the flake's flake.lock, commit, tag and push (plan, then --approve)",
            show_default=False,
        ),
    ] = None,
    composition: Annotated[
        Path,
        typer.Option(
            "--composition",
            "--infra",
            help="With --from: the composition module declaring the NixRelease "
            "(--infra is an older name of this option, not the machines module)",
        ),
    ] = Path("infra.py"),
    machines: Annotated[
        str | None,
        typer.Option(
            "--machines",
            help="With --from --wait (0.31.0): MODULE or MODULE:ATTR of the "
            "Infrastructure of the host's server (its applied address and "
            "pinned host keys); default: the one the composition imports",
            show_default=False,
        ),
    ] = None,
    repo: Annotated[
        Path, typer.Option("--repo", help="With --from: the flake's working copy")
    ] = Path("."),
    bump: Annotated[
        str, typer.Option("--bump", help="With --from: major, minor or patch")
    ] = "patch",
    commit: Annotated[
        str | None,
        typer.Option(
            "--commit",
            help="With --from (0.83.0): pin this commit (7 to 40 hex characters) "
            "instead of the newest; refused unless the environment passed it "
            "with its release checks",
            show_default=False,
        ),
    ] = None,
    approve: Annotated[
        str | None,
        typer.Option("--approve", help="With --from: the promotion plan's digest"),
    ] = None,
    wait: Annotated[
        bool,
        typer.Option(
            "--wait",
            help="With --from --approve: wait until the host runs the new tag "
            "with its checks passed (exit 0), or report the first failure "
            "(exit 1), the timeout (exit 2) or, at once, a publish that waits "
            "for an approval (exit 4, with the command to run)",
        ),
    ] = False,
    keep_waiting: Annotated[
        bool,
        typer.Option(
            "--keep-waiting",
            help="With --wait (0.131.0): keep waiting while the publish waits "
            "for an approval, given elsewhere (the UI, another terminal)",
        ),
    ] = False,
    timeout: Annotated[
        str, typer.Option("--timeout", help="With --wait: give up after (15m, 1h)")
    ] = "15m",
    interval: Annotated[
        float,
        typer.Option("--interval", help="With --wait: seconds between reads", min=1),
    ] = 10.0,
    as_json: JsonOption = False,
) -> None:
    """Ask the GitOps controller to deploy BRANCH@SHA to main, or to environment ENV;
    with --from, pin a verified commit in a NixRelease's flake and tag it.

    ``piceli promote wp-1@abc1234`` targets main; ``piceli promote rc
    main@abc1234`` targets the named environment ``rc`` (it must follow
    ``Promote()``). ``piceli promote web --from main`` (0.25.0) plans the
    pin of the newest commit ``main`` verified for the host ``web``'s
    gated NixRelease.
    """
    if from_env is not None:
        from piceli.k8s.cli.promote import promote_host

        if source is not None:
            reject("promote-invalid", "--from takes the host alone, not BRANCH@SHA")
        waiting = None
        if wait:
            from piceli.k8s.cli.gitops_watch import parse_timeout

            waiting = {
                "timeout": parse_timeout(timeout),
                "interval": interval,
                "keep_waiting": keep_waiting,
            }
        elif keep_waiting:
            reject("promote-invalid", "--keep-waiting goes with --wait")
        promote_host(
            target, from_env, composition=composition, repo=repo, bump=bump,
            approve=approve, kubeconfig=kubeconfig, context=context,
            state_dir=state_dir, namespace=namespace, as_json=as_json,
            wait=waiting, machines=machines, commit=commit,
        )  # fmt: skip
        return
    if commit is not None:
        reject("promote-invalid", "--commit goes with --from")
    if wait:
        reject("promote-invalid", "--wait waits for a --from promotion")
    if keep_waiting:
        reject("promote-invalid", "--keep-waiting goes with --from --wait")
    if machines is not None:
        reject("promote-invalid", "--machines goes with --from --wait")
    if approve is not None:
        reject("promote-invalid", "--approve approves a --from promotion plan")
    from piceli.gitops.state import promote_request

    env = target if source is not None else None
    with _guard():
        key, body = promote_request(source or target, env)
    with _channel(state_dir, kubeconfig, context, namespace, transport) as channel:
        with _guard():
            channel.add_request(key, body)
    say(
        f"promotion recorded; {env or 'main'} deploys it after `piceli gitops "
        "approve` (see `piceli gitops status`)"
    )
    emit_json(
        {
            "state": "requested",
            "request": key,
            "branch": body["branch"],
            "commit": body["commit"],
            **({"env": env} if env is not None else {}),
        }
    )


@app.command("run")
def run(
    config_file: Annotated[
        Path,
        typer.Option(
            "--config", help="The controller config (config.json of the ConfigMap)"
        ),
    ],
    state_dir: Annotated[
        Path,
        typer.Option(
            "--state-dir", help="The controller's state directory (its volume)"
        ),
    ],
    once: Annotated[
        bool, typer.Option("--once", help="Poll once, print the status and exit")
    ] = False,
    service_account: Annotated[
        bool,
        typer.Option(
            "--service-account",
            help="Inside the controller's pod: reach the API with the pod's "
            "service account (an explicit kubeconfig is written for it)",
        ),
    ] = False,
    kubeconfig: KubeconfigOption = None,
    context: ContextOption = None,
    namespace: Annotated[
        str | None,
        typer.Option(
            "--namespace",
            help="Publish status and read requests as ConfigMaps in this namespace "
            "(else files in --state-dir)",
        ),
    ] = None,
    credentials_dir: Annotated[
        Path | None,
        typer.Option("--credentials-dir", help="The mounted Git credentials Secret"),
    ] = None,
    local_build: Annotated[
        bool,
        typer.Option(
            "--local-build",
            help="A composition controller run outside the cluster: build "
            "components on this machine (host builds) and push them through a "
            "port-forward to the in-cluster registry, instead of a build Job",
        ),
    ] = False,
    transport: TransportOption = "https",
) -> None:
    """Run the controller loop (the Deployment's entrypoint); --once for one poll."""
    import json

    from piceli.cli_contract import stamped_lines

    with stamped_lines():  # 0.17.0: every line the controller prints has its time
        from piceli.gitops.config import ControllerConfig
        from piceli.gitops.controller import Controller
        from piceli.gitops.repo import GitRemote
        from piceli.gitops.state import controller_lock
        from piceli.infra.controller import is_composition_config

        if service_account and kubeconfig is not None:
            reject(
                "gitops-target-required",
                "--service-account and --kubeconfig exclude each other",
            )
        try:
            document = json.loads(config_file.read_text())
        except (OSError, ValueError):
            document = None
        if is_composition_config(document):
            _run_composition(
                config_file, state_dir, once=once, service_account=service_account,
                kubeconfig=kubeconfig, context=context, namespace=namespace,
                credentials_dir=credentials_dir, local_build=local_build,
                transport=transport,
            )  # fmt: skip
            return
        if local_build:
            reject(
                "gitops-config-invalid", "--local-build needs a composition controller"
            )
        with _guard():
            config = ControllerConfig.load(config_file)
        with (
            tempfile.TemporaryDirectory(prefix="piceli-gitops-") as private,
            _guard(),
            controller_lock(state_dir),
        ):
            target = _run_target(service_account, kubeconfig, context, Path(private))
            remote = GitRemote(
                config.repo, state_dir / "mirror", credentials_dir=credentials_dir
            )
            channel, closer = _run_channel(target, namespace, state_dir, transport)
            try:
                ports = _ports(target, state_dir, config, transport)
                controller = Controller(
                    config,
                    state_dir=state_dir,
                    source=remote,
                    ports=ports,
                    channel=channel,
                    log=say,
                )
                if once:
                    emit_json(controller.poll_once())
                    return
                say(
                    f"gitops controller polling {config.repo} every {config.poll_seconds}s"
                )
                refresh = _refresher(service_account, Path(private), channel, transport)
                _forever(controller, refresh)
            finally:
                closer()


@app.command("canary", hidden=True)
def canary(
    config_file: Annotated[
        Path, typer.Option("--config", help="The new controller config (config.json)")
    ],
    state_dir: Annotated[
        Path,
        typer.Option(
            "--state-dir", help="A scratch state directory (never the live one)"
        ),
    ],
    service_account: Annotated[
        bool,
        typer.Option(
            "--service-account",
            help="Inside the canary's pod: reach the API with the pod's service account",
        ),
    ] = False,
    kubeconfig: KubeconfigOption = None,
    context: ContextOption = None,
    namespace: Annotated[
        str | None,
        typer.Option(
            "--namespace",
            help="The live controller's namespace: its status is read for the "
            "images it already built",
        ),
    ] = None,
    credentials_dir: Annotated[
        Path | None,
        typer.Option("--credentials-dir", help="The mounted Git credentials Secret"),
    ] = None,
    transport: TransportOption = "https",
) -> None:
    """Test this version on a composition controller's config; apply nothing.

    ``gitops enable infra.py --approve HASH --canary`` runs it in a Job with
    the new image. It imports the composition at its branch head, resolves
    every environment's revision, loads its build specs and components and
    plans it, then prints one ``piceli.gitops-canary.v1`` JSON object.
    """
    import json

    from piceli.gitops.canary import DryPorts, dry_run, known_images
    from piceli.gitops.state import DirectoryChannel
    from piceli.infra.controller import (
        CompositionController,
        is_composition_config,
        load_config,
    )
    from piceli.infra.sources import SourceSet

    if service_account and kubeconfig is not None:
        reject(
            "gitops-target-required",
            "--service-account and --kubeconfig exclude each other",
        )
    try:
        document = json.loads(config_file.read_text())
    except (OSError, ValueError):
        document = None
    if not is_composition_config(document):
        reject("gitops-config-invalid", "the canary tests a composition controller")
    with _guard():
        config = load_config(config_file)
    with tempfile.TemporaryDirectory(prefix="piceli-canary-") as private, _guard():
        target = _run_target(service_account, kubeconfig, context, Path(private))
        if target is None:
            reject(
                "gitops-target-required",
                "the canary plans against a cluster: pass --service-account (in its "
                "pod) or --kubeconfig FILE --context NAME",
            )
        known: dict[tuple[str, str], tuple[str, str]] = {}
        if namespace is not None:
            live, closer = _run_channel(target, namespace, state_dir, transport)
            try:
                known = known_images(live.read_status())
            finally:
                closer()
        inner = _composition_ports(
            target, state_dir, config, transport, local_build=False,
            private=Path(private),
        )  # fmt: skip
        controller = CompositionController(
            config,
            state_dir=state_dir,
            sources=SourceSet(
                config.sources, state_dir / "sources", credentials_dir=credentials_dir
            ),
            ports=inner,
            channel=DirectoryChannel(state_dir / "status"),
            log=say,
        )
        emit_json(dry_run(controller, DryPorts(inner, known=known)))


def _run_composition(
    config_file: Path,
    state_dir: Path,
    *,
    once: bool,
    service_account: bool,
    kubeconfig: Path | None,
    context: str | None,
    namespace: str | None,
    credentials_dir: Path | None,
    local_build: bool,
    transport: str,
) -> None:
    """``gitops run`` of a composition controller (every source, change-aware)."""
    from piceli.gitops.state import controller_lock
    from piceli.infra.controller import CompositionController, load_config
    from piceli.infra.sources import SourceSet

    with _guard():
        config = load_config(config_file)
    with (
        tempfile.TemporaryDirectory(prefix="piceli-gitops-") as private,
        _guard(),
        controller_lock(state_dir),
    ):
        target = _run_target(service_account, kubeconfig, context, Path(private))
        if target is None:
            reject(
                "gitops-target-required",
                "the controller deploys to a cluster: pass --service-account (in its "
                "pod) or --kubeconfig FILE --context NAME",
            )
        sources = SourceSet(
            config.sources, state_dir / "sources", credentials_dir=credentials_dir
        )
        channel, closer = _run_channel(target, namespace, state_dir, transport)
        try:
            ports = _composition_ports(
                target,
                state_dir,
                config,
                transport,
                local_build=local_build,
                private=Path(private),
                asynchronous=not once,
            )
            telemetry = _controller_telemetry(
                config, state_dir, target, namespace, transport
            )
            controller = CompositionController(
                config,
                state_dir=state_dir,
                sources=sources,
                ports=ports,
                channel=channel,
                log=say,
                telemetry=telemetry,
            )
            try:
                if once:
                    emit_json(controller.poll_once())
                    return
                say(
                    f"gitops controller polling {len(sources.remotes)} source(s) "
                    f"every {config.poll_seconds}s"
                )
                telemetry.start_heartbeat()
                refresh = _refresher(service_account, Path(private), channel, transport)
                stop_dev = _dev_scheduler(
                    target, transport, telemetry, credentials_dir,
                    [source.url for source in config.sources],
                )  # fmt: skip
                try:
                    _forever(controller, refresh)
                finally:
                    stop_dev()
            finally:
                telemetry.shutdown()
        finally:
            closer()


def _dev_scheduler(
    target: Any,
    transport: str,
    telemetry: Any,
    credentials_dir: Path | None = None,
    source_urls: list[str] | None = None,
) -> Callable[[], None]:
    """0.18.0: the development-run queue, on a thread of this controller
    (0.19.0: it also keeps the runs' Git credentials, ``piceli-dev-git``)."""
    from piceli.dev.scheduler import git_credentials_of, start_thread
    from piceli.gitops.install import Api
    from piceli.k8s.ops.provider_factory import api_client_from_kubeconfig

    def make_api() -> Any:
        return Api(
            api_client_from_kubeconfig(target[0], target[1], transport=transport)  # type: ignore[arg-type]
        )

    record = getattr(telemetry, "dev_run", None)
    return start_thread(
        make_api,
        on_finished=record if callable(record) else (lambda _record: None),
        log=say,
        git_credentials=git_credentials_of(credentials_dir, source_urls or []),
    )


def _controller_telemetry(
    config: Any,
    state_dir: Path,
    target: tuple[Path, str] | None,
    namespace: str | None,
    transport: str,
) -> Any:
    """The controller's OpenTelemetry (:mod:`piceli.gitops.otel`): OTLP when
    ``Controller(telemetry=Otlp(...))`` or ``OTEL_EXPORTER_OTLP_*`` asks for
    it, else a no-op. Never fails the controller's start."""
    from piceli.gitops.controller import _version
    from piceli.gitops.otel import cluster_uid, for_controller, resolve

    composition = getattr(config, "composition", None) or {}
    cluster = composition.get("cluster") if isinstance(composition, Mapping) else None
    uid = None
    try:
        wanted = resolve(getattr(config, "telemetry", None)) is not None
    except Exception:
        wanted = True  # for_controller reports the refusal
    if wanted and target is not None:
        from piceli.gitops.install import connect

        try:
            with connect(target[0], target[1], transport=transport) as api:
                uid = cluster_uid(api)
        except Exception:  # the cluster's uid is optional
            uid = None
    return for_controller(
        state_dir,
        getattr(config, "telemetry", None),
        cluster=str(cluster["name"])
        if isinstance(cluster, Mapping) and cluster.get("name")
        else None,
        composition=str(composition.get("name") or "")
        if isinstance(composition, Mapping)
        else None,
        version=_version(),
        cluster_uid=uid,
        namespace=namespace,
        log=say,
    )


class _NoBuilder:
    """A composition controller without --builder-image: mirrors, never builds."""

    #: 0.27.1: never the in-cluster fallback of the build hosts (the step
    #: keeps waiting for a host and says why).
    builds_images = False

    def __init__(self, mirror: Any) -> None:
        self._mirror = mirror

    def build(self, items: Any, checkout: Any) -> Any:
        from piceli.gitops import GitOpsError

        raise GitOpsError(
            "gitops-config-invalid",
            "no --builder-image: this controller cannot build components",
        )

    def build_spec(self, request: Any, checkout: Any) -> Any:
        return self.build((), checkout)

    def mirror(self, items: Any) -> Any:
        return self._mirror.mirror(items)


class _NoMirror:
    """No registry to mirror into (``Controller(delivery="nodes")`` alone)."""

    def mirror(self, items: Any) -> Any:
        from piceli.infra import CompositionError

        if not items:
            return {}
        raise CompositionError(
            "composition-invalid",
            "a third-party image (Component.image) is copied into the in-cluster "
            "registry: declare registry=Registry.in_cluster(...)",
        )


def _composition_ports(
    target: tuple[Path, str],
    state_dir: Path,
    config: Any,
    transport: str,
    *,
    local_build: bool,
    private: Path | None = None,
    asynchronous: bool = False,
) -> Any:
    from piceli.gitops.ports import DefaultPorts
    from piceli.infra import CompositionError
    from piceli.infra.builders import JobBuilder, JobSettings, LocalBuilder
    from piceli.infra.controller import DefaultCompositionPorts
    from piceli.pipeline.backend import RegistryRoute

    registry = config.registry
    declared = (config.composition.get("cluster") or {}).get("controller") or {}
    nodes_delivery = declared.get("delivery") == "nodes" and not local_build
    if registry is None and not nodes_delivery:
        raise CompositionError(
            "composition-invalid",
            "the composition's Cluster needs registry=Registry.in_cluster(...)",
        )
    envs = DefaultPorts(
        target[0],
        target[1],
        state_dir,
        namespace=config.namespace,
        config=config,
        transport=transport,
        log=say,
    )
    if registry is None:
        # 0.22.0, Controller(delivery="nodes") without a registry: build hosts
        # build and import into the nodes; nothing is pushed or mirrored here.
        builder: Any = _NoBuilder(_NoMirror())
    elif local_build:
        route = RegistryRoute(
            push=None,
            node_registry=registry.host,
            forward=f"service/{registry.name}",
            namespace=registry.namespace,
            remote_port=registry.port,
            kubeconfig=target[0],
            context=target[1],
        )
        builder = LocalBuilder(
            route,
            platforms=tuple(config.platforms),
            cache_dir=state_dir / "build-cache",
            work_dir=state_dir / "work",
            say=say,
        )
    else:
        # In the cluster: the registry by its Service name, plain HTTP.
        route = RegistryRoute(
            push=registry.host, node_registry=registry.host, tls=False
        )
        mirror = LocalBuilder(
            route,
            platforms=tuple(config.platforms),
            cache_dir=state_dir / "build-cache",
            work_dir=state_dir / "work",
            say=say,
        )
        if config.builder_image is None:
            builder = _NoBuilder(mirror)
        else:
            from piceli.artifacts.cluster_build import BuildCluster
            from piceli.k8s.ops.provider_factory import api_client_from_kubeconfig

            cluster = BuildCluster(
                api_client_from_kubeconfig(target[0], target[1], transport=transport),  # type: ignore[arg-type]
                config.namespace,
            )
            settings = JobSettings(
                image=config.builder_image,
                namespace=config.namespace,
                registry_url=registry.url,
                node_registry=registry.host,
                git_secret=config.build_git_secret,
                selector=dict(config.builder_selector) or {"piceli.io/builder": "true"},
                storage=config.build_storage,
                platforms=tuple(config.platforms),
            )
            builder = JobBuilder(
                settings,
                {source.key: source.url for source in config.sources},
                cluster,
                mirror_route=route,
                say=say,
                # 0.42.0: the controller's loop never waits for a build Job
                # (`gitops run --once` and a dry run still wait).
                asynchronous=asynchronous,
            )
    remote = None
    if private is not None:
        # Several clusters (0.15): the others' credentials are Secrets the
        # controller reads; their kubeconfigs live in its private directory.
        from piceli.gitops.install import Api
        from piceli.infra.multicluster import RemoteClusters
        from piceli.k8s.ops.provider_factory import api_client_from_kubeconfig

        remote = RemoteClusters(
            Api(api_client_from_kubeconfig(target[0], target[1], transport=transport)),  # type: ignore[arg-type]
            namespace=config.namespace,
            private_dir=private,
            transport=transport,
        )
    return DefaultCompositionPorts(
        envs,
        builder,
        kubeconfig=target[0],
        context=target[1],
        state_dir=state_dir,
        transport=transport,
        remote=remote,
    )


def _run_target(
    service_account: bool, kubeconfig: Path | None, context: str | None, private: Path
) -> tuple[Path, str] | None:
    from piceli.gitops.install import service_account_kubeconfig

    if service_account:
        path = private / "kubeconfig"
        return path, service_account_kubeconfig(path)
    if kubeconfig is not None:
        return _target(kubeconfig, context)
    return None


def _run_channel(
    target: tuple[Path, str] | None,
    namespace: str | None,
    state_dir: Path,
    transport: str,
) -> tuple[Any, Callable[[], None]]:
    from piceli.gitops.state import ConfigMapChannel, DirectoryChannel

    if namespace is None or target is None:
        return DirectoryChannel(state_dir), lambda: None
    from piceli.k8s.ops.provider_factory import api_client_from_kubeconfig

    client = api_client_from_kubeconfig(target[0], target[1], transport=transport)  # type: ignore[arg-type]
    return ConfigMapChannel(client, namespace), client.close


def _ports(
    target: tuple[Path, str] | None, state_dir: Path, config: Any, transport: str
) -> Any:
    from piceli.gitops.ports import DefaultPorts

    if target is None:
        reject(
            "gitops-target-required",
            "the controller deploys to a cluster: pass --service-account (in its pod) "
            "or --kubeconfig FILE --context NAME",
        )
    return DefaultPorts(
        target[0],
        target[1],
        state_dir,
        namespace=config.namespace,
        config=config,
        transport=transport,
        log=say,
    )


def _refresher(
    service_account: bool, private: Path, channel: Any, transport: str
) -> Callable[[], None]:
    """Before each poll: rewrite the kubeconfig (the kubelet rotates the token)."""
    from piceli.gitops.install import service_account_kubeconfig

    def refresh() -> None:
        if not service_account:
            return
        path = private / "kubeconfig"
        context = service_account_kubeconfig(path)
        client = getattr(channel, "client", None)
        if client is not None:
            from piceli.k8s.ops.provider_factory import api_client_from_kubeconfig

            channel.client = api_client_from_kubeconfig(
                path,
                context,
                transport=transport,  # type: ignore[arg-type]
            )
            client.close()

    return refresh


#: After a failed poll the loop waits this long, doubling per failure.
RETRY_FIRST_SECONDS = 5.0
#: The longest wait between failed polls.
RETRY_MAX_SECONDS = 300.0
#: 0.28.0: between two polls, look this often for a request people made
#: (``env up``, ``sync``, ``approve``...) and poll at once when one waits.
WAKE_CHECK_SECONDS = 2.0


def _forever(
    controller: Any,
    refresh: Callable[[], None],
    *,
    stop: Callable[[], bool] | None = None,
    sleep: Callable[[float], None] | None = None,
    clock: Callable[[], float] | None = None,
    handle_signals: bool = True,
) -> None:
    """The pod's loop: poll every ``poll_seconds`` until SIGTERM.

    A failed poll (an API timeout, a dropped connection) never ends the
    process, which would crash-loop the pod: it is logged by type and
    retried after 5 s, doubling per consecutive failure up to 5 minutes; a
    successful poll restores the normal cadence. A heartbeat thread
    (0.16.0, :mod:`piceli.gitops.heartbeat`) publishes
    ``controller.heartbeat_at`` meanwhile, also during a long step.
    """
    import signal
    import time

    from piceli.gitops.heartbeat import Heartbeat

    sleep = sleep or time.sleep
    clock = clock or time.time
    stopping = {"now": False}

    def stopped() -> bool:
        return stopping["now"] or (stop is not None and stop())

    if handle_signals:

        def on_term(_signal: int, _frame: Any) -> None:
            stopping["now"] = True

        signal.signal(signal.SIGTERM, on_term)
    beat = getattr(controller, "beat", None)
    heartbeat = Heartbeat(beat, log=say) if callable(beat) else None
    if heartbeat is not None:
        heartbeat.start()
    try:
        _loop(controller, refresh, stopped, sleep, clock, handle_signals)
    finally:
        if heartbeat is not None:
            heartbeat.stop()


def _loop(
    controller: Any,
    refresh: Callable[[], None],
    stopped: Callable[[], bool],
    sleep: Callable[[float], None],
    clock: Callable[[], float],
    handle_signals: bool,
) -> None:
    import contextlib

    # The heartbeat thread never publishes through a client being replaced.
    lock = getattr(controller, "publish_lock", None) or contextlib.nullcontext()
    failures = 0
    while not stopped():
        started = clock()
        try:
            with lock:
                refresh()
        except Exception as error:  # never crash-loop on a refresh
            say(f"service account refresh failed ({type(error).__name__})")
        try:
            controller.poll_once()
        except Exception as error:  # never crash-loop on a poll
            failures += 1
            wait = min(RETRY_MAX_SECONDS, RETRY_FIRST_SECONDS * 2 ** (failures - 1))
            say(f"poll failed ({type(error).__name__}); retrying in {wait:.0f}s")
        else:
            failures = 0
            wait = controller.config.poll_seconds - (clock() - started)
            # 0.23.0: wake for a step due before the next poll (host_wait).
            due = getattr(controller, "next_due", lambda: None)()
            if due is not None:
                wait = min(wait, due - clock())
            wait = max(1.0, wait)
        _pause(controller, wait, stopped, sleep, handle_signals)


def _pause(
    controller: Any,
    wait: float,
    stopped: Callable[[], bool],
    sleep: Callable[[float], None],
    handle_signals: bool,
) -> None:
    """Sleep until the next poll, in short steps so SIGTERM stops the pod
    promptly; a controller with ``wake_requested`` (0.28.0) is asked every
    :data:`WAKE_CHECK_SECONDS` and polls at once when a request waits."""
    wake = getattr(controller, "wake_requested", None)
    since_check = 0.0
    while wait > 0 and not stopped():
        step = min(wait, 1.0) if handle_signals else wait
        if callable(wake):
            step = min(step, WAKE_CHECK_SECONDS - since_check)
        sleep(step)
        wait -= step
        since_check += step
        if callable(wake) and since_check >= WAKE_CHECK_SECONDS:
            since_check = 0.0
            try:
                woken = bool(wake())
            except Exception:  # never stop the loop on it
                woken = False
            if woken:
                say("request waiting; polling now")
                return


def register(root: typer.Typer) -> None:
    """Add ``gitops`` and ``promote`` to the root application."""
    import piceli.k8s.cli.gitops_candidate
    import piceli.k8s.cli.gitops_history
    import piceli.k8s.cli.gitops_release
    import piceli.k8s.cli.gitops_watch  # noqa: F401 - adds `gitops alarms`

    root.add_typer(app, name="gitops")
    root.command("promote")(promote)
