"""Typed declarations of a deployment pipeline: target, build, delivery, pipeline.

Everything here is a declaration: constructing these objects reads no file,
contacts no cluster and runs no tool. ``piceli deploy`` (see
:mod:`piceli.pipeline.runner`) turns a :class:`Pipeline` into one journaled run
of the stages ``inputs → build → deliver → plan → apply → checks``.

Relative paths (a kubeconfig, a build spec, the state directory) resolve from
the directory of the Python file that declares them, so
``piceli deploy deploy/app.py:pipeline`` works from any working directory.
"""

from __future__ import annotations

import re
import sys
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal, NamedTuple, overload

from piceli.approval_policy import ApprovalPolicy, ApprovalPolicyError
from piceli.pipeline.errors import PipelineError

if TYPE_CHECKING:
    from piceli.app import App
    from piceli.app.environment import Environment
    from piceli.artifacts.build_spec import BuildSpec
    from piceli.artifacts.host_build import HostBuildSpec
    from piceli.envs.model import BranchEnv, EnvConfig
    from piceli.k8s.ops.exec_credentials import ExecPolicy
    from piceli.pipeline.secrets import Secrets
    from piceli.restore.model import RestorePoints

#: Host of the placeholder a build image handle renders to before delivery.
HANDLE_HOST = "pipeline.piceli.invalid"
_HANDLE = re.compile(re.escape(HANDLE_HOST) + r"/([a-z0-9][a-z0-9_-]{0,62}):unresolved")
_ALIAS = re.compile(r"[a-z][a-z0-9_-]{0,62}")
_LABEL = re.compile(r"[a-z0-9](?:[-a-z0-9]{0,61}[a-z0-9])?")
_PINNED = re.compile(r"[^@\s]+@sha256:[0-9a-f]{64}")
STAGES = ("inputs", "build", "deliver", "plan", "apply", "checks")
#: Every stage a run can have, in run order. ``prerollout`` exists only for a
#: pipeline whose app declares a pre-rollout check and ``backup`` (restore
#: points) only for one that declares ``restore_points``, so the runs, plans,
#: hashes, events and summaries of every other pipeline keep the six stages
#: above. The checks run first, so a new image is checked before any writer
#: is stopped; ``backup`` stays before ``plan`` because the executor compares
#: each object against the plan and stopping writers changes them.
ALL_STAGES = (
    "inputs",
    "build",
    "deliver",
    "prerollout",
    "backup",
    "plan",
    "apply",
    "checks",
)


def ordered_stages(names: Iterable[str]) -> tuple[str, ...]:
    """``names`` that are stages, in run order."""
    wanted = set(names)
    return tuple(name for name in ALL_STAGES if name in wanted)


def stages_for(app: Any, *, restore_points: bool = False) -> tuple[str, ...]:
    """The stages of a run of a pipeline whose app is ``app``.

    ``prerollout`` is added when the app declares a pre-rollout check and
    ``backup`` when the pipeline declares ``restore_points``.
    """
    names = list(STAGES)
    if getattr(app, "pre_rollouts", ()):
        names.append("prerollout")
    if restore_points:
        names.append("backup")
    return ordered_stages(names)


def _caller_dir() -> Path | None:
    """Directory of the first calling file outside this package, if any."""
    frame = sys._getframe(1)
    while frame is not None:
        name = frame.f_globals.get("__name__", "")
        if not str(name).startswith("piceli.pipeline"):
            path = frame.f_globals.get("__file__")
            return Path(path).resolve().parent if isinstance(path, str) else None
        frame = frame.f_back  # type: ignore[assignment]
    return None  # pragma: no cover


def _resolve(value: str | Path, base: Path | None) -> Path:
    path = Path(value).expanduser()
    if path.is_absolute() or base is None:
        return path
    return base / path


# ------------------------------------------------------------------ target


class TargetNode(NamedTuple):
    """A node the target must have: its name and, optionally, its UID."""

    name: str
    uid: str | None = None


class _KubeconfigAccessor:
    """``Target.kubeconfig(...)`` builds a target; ``target.kubeconfig`` is its path."""

    @overload
    def __get__(self, instance: None, owner: type[Target]) -> Callable[..., Target]: ...

    @overload
    def __get__(self, instance: Target, owner: type[Target]) -> Path: ...

    def __get__(
        self, instance: Target | None, owner: type[Target]
    ) -> Callable[..., Target] | Path:
        if instance is None:
            return owner.from_kubeconfig
        return instance._resolved()[0]


class Target:
    """The cluster and namespace a pipeline deploys to, reached by an explicit kubeconfig.

    Build one with :meth:`Target.kubeconfig`, or with :meth:`Target.profile`
    for a credential profile made by ``piceli login`` (resolved when used, so
    no machine path is in Git). Piceli never falls back to ``~/.kube/config``,
    ``KUBECONFIG`` or the current context.

    Attributes: ``kubeconfig`` (path), ``context`` (both resolved on use for a
    profile), ``credentials`` (the profile name or ``None``), ``namespace``,
    ``cluster_uid``, ``namespace_uid``, ``nodes`` (alias →
    :class:`TargetNode`), ``transport``, ``request_seconds`` and the exec
    credential plugin opt-in ``allow_exec``, ``exec_sha256``,
    ``exec_pass_env`` and ``exec_timeout_seconds`` (the same keys and
    semantics as ``[target]`` in ``release.toml``; see
    ``docs/managed_clusters.md``).

    Invariants: every node alias is a lowercase identifier; with
    ``cluster_uid``/node UIDs set, the release verifies them against the
    server before planning; a context whose user runs an exec plugin is
    refused unless ``allow_exec=True``, and the ``exec_*`` options need it.

    Example::

        target = Target.kubeconfig(
            "cluster.kubeconfig", context="kind-shop", namespace="shop",
            nodes={"primary": ("shop-control-plane", None)},
        )
    """

    kubeconfig = _KubeconfigAccessor()

    def __init__(
        self,
        kubeconfig: str | Path | None = None,
        *,
        context: str | None = None,
        namespace: str,
        credentials: str | None = None,
        cluster_uid: str | None = None,
        namespace_uid: str | None = None,
        nodes: Mapping[str, TargetNode | tuple[str, str | None] | str] | None = None,
        transport: str = "https",
        request_seconds: float = 10.0,
        allow_exec: bool = False,
        exec_sha256: str | None = None,
        exec_pass_env: Sequence[str] = (),
        exec_timeout_seconds: float | None = None,
        base: Path | None = None,
    ) -> None:
        if credentials is not None:
            if kubeconfig is not None or context is not None:
                raise PipelineError(
                    "pipeline-invalid",
                    "a target names a credential profile or a kubeconfig and "
                    "context, not both",
                )
            from piceli.profiles import check_name

            check_name(credentials)
        elif kubeconfig is None:
            raise PipelineError("pipeline-invalid", "target kubeconfig is required")
        elif not isinstance(context, str) or not context:
            raise PipelineError("pipeline-invalid", "target context is required")
        if not isinstance(namespace, str) or not _LABEL.fullmatch(namespace):
            raise PipelineError(
                "pipeline-invalid", f"invalid target namespace {namespace!r}"
            )
        if transport not in {"https", "loopback-http"}:
            raise PipelineError(
                "pipeline-invalid", "target transport must be https or loopback-http"
            )
        parsed: dict[str, TargetNode] = {}
        for alias, value in (nodes or {}).items():
            if not isinstance(alias, str) or not _ALIAS.fullmatch(alias):
                raise PipelineError("pipeline-invalid", f"invalid node alias {alias!r}")
            if isinstance(value, str):
                node = TargetNode(value)
            else:
                name, uid = tuple(value)
                node = TargetNode(str(name), None if uid is None else str(uid))
            parsed[alias] = node
        if not allow_exec and (
            exec_sha256 is not None or exec_pass_env or exec_timeout_seconds is not None
        ):
            raise PipelineError(
                "pipeline-invalid", "exec_* target options require allow_exec=True"
            )
        if isinstance(exec_pass_env, str):
            raise PipelineError(
                "pipeline-invalid", "exec_pass_env must be a list of variable names"
            )
        from piceli.k8s.ops.exec_credentials import ExecPolicy

        try:
            ExecPolicy(
                allow_exec,
                exec_sha256,
                tuple(exec_pass_env),
                60.0 if exec_timeout_seconds is None else float(exec_timeout_seconds),
            )
        except (TypeError, ValueError) as error:
            raise PipelineError("pipeline-invalid", str(error)) from None
        values = {
            "_kubeconfig": None if kubeconfig is None else _resolve(kubeconfig, base),
            "_context": context,
            "credentials": credentials,
            "namespace": namespace,
            "cluster_uid": cluster_uid,
            "namespace_uid": namespace_uid,
            "nodes": dict(sorted(parsed.items())),
            "transport": transport,
            "request_seconds": float(request_seconds),
            "allow_exec": allow_exec,
            "exec_sha256": exec_sha256,
            "exec_pass_env": tuple(exec_pass_env),
            "exec_timeout_seconds": exec_timeout_seconds,
        }
        for key, item in values.items():
            object.__setattr__(self, key, item)

    _kubeconfig: Path | None
    _context: str | None
    credentials: str | None
    namespace: str
    cluster_uid: str | None
    namespace_uid: str | None
    nodes: dict[str, TargetNode]
    transport: str
    request_seconds: float
    allow_exec: bool
    exec_sha256: str | None
    exec_pass_env: tuple[str, ...]
    exec_timeout_seconds: float | None

    def __setattr__(self, name: str, value: Any) -> None:
        raise AttributeError("Target is immutable")

    def _resolved(self) -> tuple[Path, str]:
        """The kubeconfig and context, resolving a credential profile now."""
        if (name := self.profile_name) is not None:
            from piceli.profiles import resolve

            found = resolve(name)
            return found.kubeconfig, found.context
        assert self._kubeconfig is not None and self._context is not None
        return self._kubeconfig, self._context

    @property
    def profile_name(self) -> str | None:
        """The credential profile in use: the declared one, or ``--profile``'s."""
        from piceli.profiles import override

        return override() or self.credentials

    @property
    def context(self) -> str:
        """The kubeconfig context (of the credential profile, resolved on use)."""
        return self._resolved()[1]

    def location(self) -> tuple[str, str, str]:
        """A stable key of where this target points; never resolves a profile."""
        if self.credentials is not None:
            return (f"profile:{self.credentials}", "", self.namespace)
        return (str(self._kubeconfig), str(self._context), self.namespace)

    @classmethod
    def from_kubeconfig(
        cls,
        kubeconfig: str | Path,
        *,
        context: str,
        namespace: str,
        cluster_uid: str | None = None,
        namespace_uid: str | None = None,
        nodes: Mapping[str, TargetNode | tuple[str, str | None] | str] | None = None,
        transport: str = "https",
        request_seconds: float = 10.0,
        allow_exec: bool = False,
        exec_sha256: str | None = None,
        exec_pass_env: Sequence[str] = (),
        exec_timeout_seconds: float | None = None,
    ) -> Target:
        """A target reached with ``kubeconfig`` and ``context`` (both explicit).

        :param kubeconfig: The kubeconfig file; relative to the declaring file.
        :param context: The context in it (never ``current-context``).
        :param namespace: The namespace; it must already exist.
        :param cluster_uid: Expected ``kube-system`` namespace UID, if pinned.
        :param namespace_uid: Expected namespace UID, if pinned.
        :param nodes: Alias → ``(node name, uid or None)`` the target must have.
        :param transport: ``https``, or ``loopback-http`` for a local test API.
        :param request_seconds: Per-request timeout.
        :param allow_exec: Allow the context's exec credential plugin (GKE,
            EKS, AKS, OIDC); without it an exec user is refused.
        :param exec_sha256: Expected ``sha256:<hex>`` of the resolved plugin.
        :param exec_pass_env: Extra variables passed to the plugin
            (``PATH`` and ``HOME`` always are).
        :param exec_timeout_seconds: Limit for one plugin run (default 60).
        """
        return cls(
            kubeconfig,
            context=context,
            namespace=namespace,
            cluster_uid=cluster_uid,
            namespace_uid=namespace_uid,
            nodes=nodes,
            transport=transport,
            request_seconds=request_seconds,
            allow_exec=allow_exec,
            exec_sha256=exec_sha256,
            exec_pass_env=exec_pass_env,
            exec_timeout_seconds=exec_timeout_seconds,
            base=_caller_dir(),
        )

    @classmethod
    def profile(
        cls,
        name: str,
        *,
        namespace: str,
        cluster_uid: str | None = None,
        namespace_uid: str | None = None,
        nodes: Mapping[str, TargetNode | tuple[str, str | None] | str] | None = None,
        transport: str = "https",
        request_seconds: float = 10.0,
        allow_exec: bool = False,
        exec_sha256: str | None = None,
        exec_pass_env: Sequence[str] = (),
        exec_timeout_seconds: float | None = None,
    ) -> Target:
        """A target reached with the credential profile ``name`` (``piceli login``).

        The profile (a reference to a kubeconfig file and context kept outside
        the repository) is resolved when the target is used, never at import
        or plan-hash time; the plan hash covers its name. Inside a cluster
        (``PICELI_IN_CLUSTER=1`` or a mounted service-account token) the name
        resolves to the pod's service account. The other parameters are those
        of :meth:`Target.kubeconfig`.

        :param name: The profile name given to ``piceli login``.
        :param namespace: The namespace; it must already exist.
        """
        return cls(
            credentials=name,
            namespace=namespace,
            cluster_uid=cluster_uid,
            namespace_uid=namespace_uid,
            nodes=nodes,
            transport=transport,
            request_seconds=request_seconds,
            allow_exec=allow_exec,
            exec_sha256=exec_sha256,
            exec_pass_env=exec_pass_env,
            exec_timeout_seconds=exec_timeout_seconds,
        )

    def node(self, alias: str | None) -> tuple[str, TargetNode]:
        """The node named by ``alias``, or the only declared node."""
        if alias is None:
            if len(self.nodes) != 1:
                raise PipelineError(
                    "pipeline-invalid",
                    "this delivery needs a node: declare exactly one node in the "
                    "target or name its alias with node=",
                )
            return next(iter(self.nodes.items()))
        if alias not in self.nodes:
            raise PipelineError(
                "pipeline-invalid",
                f"node alias {alias!r} is not declared by the target; declared: "
                f"{sorted(self.nodes)}",
            )
        return alias, self.nodes[alias]

    def exec_policy(self) -> ExecPolicy:
        """The explicit authority to run the context's exec plugin (if any)."""
        from piceli.k8s.ops.exec_credentials import ExecPolicy

        return ExecPolicy(
            self.allow_exec,
            self.exec_sha256,
            self.exec_pass_env,
            60.0 if self.exec_timeout_seconds is None else self.exec_timeout_seconds,
        )

    def exec_table(self) -> dict[str, Any]:
        """The ``[target]`` exec keys of a release spec (empty without allow_exec)."""
        if not self.allow_exec:
            return {}
        table: dict[str, Any] = {
            "allow_exec": True,
            "exec_pass_env": list(self.exec_pass_env),
        }
        if self.exec_sha256 is not None:
            table["exec_sha256"] = self.exec_sha256
        if self.exec_timeout_seconds is not None:
            table["exec_timeout_seconds"] = self.exec_timeout_seconds
        return table

    def identity(self) -> dict[str, Any]:
        """What an approval binds to (never the kubeconfig path)."""
        who = (
            {"profile": self.profile_name}
            if self.profile_name is not None
            else {"context": self._context}
        )
        return {
            **who,
            "namespace": self.namespace,
            "cluster_uid": self.cluster_uid,
            "namespace_uid": self.namespace_uid,
            "nodes": {alias: list(node) for alias, node in self.nodes.items()},
        }

    def __repr__(self) -> str:
        who = (
            f"profile={self.credentials!r}"
            if self.credentials is not None
            else f"context={self._context!r}"
        )
        return (
            f"Target({who}, namespace={self.namespace!r}, nodes={sorted(self.nodes)})"
        )


# ------------------------------------------------------------------- build


class ImageHandle(str):
    """A built image a workload can use before it exists.

    ``build["api"]`` returns one. It renders as a placeholder
    (``pipeline.piceli.invalid/api:unresolved``) and ``piceli deploy``
    replaces it with the immutable reference from the delivery receipt
    (``registry@sha256:…`` or a node content tag), never a movable tag.
    """

    image: str

    def __new__(cls, image: str) -> ImageHandle:
        if not isinstance(image, str) or not re.fullmatch(
            r"[a-z0-9][a-z0-9_-]{0,62}", image
        ):
            raise PipelineError("pipeline-invalid", f"invalid image name {image!r}")
        value = super().__new__(cls, f"{HANDLE_HOST}/{image}:unresolved")
        value.image = image
        return value


def handle_images(text: str) -> set[str]:
    """0.125.0: the image names of every handle placeholder in ``text``."""
    return set(_HANDLE.findall(text))


def handle_image(value: Any) -> str | None:
    """The image name of a rendered handle placeholder, else ``None``."""
    if not isinstance(value, str):
        return None
    match = _HANDLE.fullmatch(value)
    return match[1] if match else None


@dataclass(frozen=True, init=False)
class Smoke:
    r"""A smoke check run in a built image before its receipt is written.

    The same fields as a ``smoke = {…}`` table in ``build.toml`` (see
    :doc:`containerized_builds`). The container is isolated: no network, a
    read-only root filesystem, no capabilities, bounded memory, processes and
    time.

    :param command: Arguments after the image (replace ``CMD``); empty runs the
        image's default command.
    :param env: Plain environment values for the check. They are part of the
        plan hash and are recorded in previews and receipts, so they must not
        be secrets (values that look like secret references are refused).
    :param entrypoint: Replaces the image's entrypoint (``["/bin/sh", "-c"]``
        for a shell check); the image's ``CMD`` is then not used.
    :param expect_exit: The exit code that passes (default 0).
    :param expect_stdout: A regular expression searched (``re.MULTILINE``) in
        the first 256 KiB of stdout.
    :param expect_stderr: The same for stderr.
    :param timeout_seconds: Time limit, at most 600 (default 60).

    Invalid values raise :class:`PipelineError` when the check is declared.

    Example::

        Smoke(["--version"], expect_stdout=r"^api \d+\.\d+")
    """

    command: tuple[str, ...]
    env: Mapping[str, str]
    entrypoint: tuple[str, ...] | None
    expect_exit: int
    expect_stdout: str | None
    expect_stderr: str | None
    timeout_seconds: float

    def __init__(
        self,
        command: Sequence[str] = (),
        *,
        env: Mapping[str, str] | None = None,
        entrypoint: Sequence[str] | None = None,
        expect_exit: int = 0,
        expect_stdout: str | None = None,
        expect_stderr: str | None = None,
        timeout_seconds: float = 60,
    ) -> None:
        if isinstance(command, str) or isinstance(entrypoint, str):
            raise PipelineError(
                "invalid-spec", "smoke command and entrypoint are lists of strings"
            )
        values = {
            "command": tuple(command),
            "env": dict(env or {}),
            "entrypoint": tuple(entrypoint) if entrypoint is not None else None,
            "expect_exit": expect_exit,
            "expect_stdout": expect_stdout,
            "expect_stderr": expect_stderr,
            "timeout_seconds": timeout_seconds,
        }
        for key, value in values.items():
            object.__setattr__(self, key, value)
        _check_smoke(self.to_table())

    def to_table(self) -> dict[str, Any]:
        """The ``smoke`` table of a build spec (only the fields that are set)."""
        table: dict[str, Any] = {
            "command": list(self.command),
            "expect_exit": self.expect_exit,
            "timeout_seconds": self.timeout_seconds,
        }
        if self.env:
            table["env"] = dict(self.env)
        if self.entrypoint is not None:
            table["entrypoint"] = list(self.entrypoint)
        if self.expect_stdout is not None:
            table["expect_stdout"] = self.expect_stdout
        if self.expect_stderr is not None:
            table["expect_stderr"] = self.expect_stderr
        return table


def _check_smoke(table: Mapping[str, Any]) -> None:
    from piceli.artifacts.build_spec import BuildSpecError, parse_smoke

    try:
        parse_smoke(dict(table))
    except BuildSpecError as error:
        raise PipelineError(error.code, str(error)) from None


def _with_platform(spec: BuildSpec, platform: str) -> BuildSpec:
    from piceli.artifacts.build_spec import BuildSpecError

    try:
        return spec.with_platform(platform)
    except BuildSpecError as error:
        raise PipelineError("pipeline-invalid", str(error)) from None


class Build:
    """A containerized build (``piceli artifacts build-spec``) whose images a pipeline deploys.

    Create it with :meth:`Build.spec` (an existing ``build.toml``) or
    :meth:`Build.dockerfile` (a Dockerfile/Containerfile with one image per
    target stage). ``build["name"]`` is an :class:`ImageHandle` for one output
    image. Declaring a build reads nothing; ``piceli deploy`` plans it (a hash
    over the staged files) and skips it when its last receipt has the same
    plan hash and the images are still in the local engine.

    Only single-platform builds can feed a pipeline (a workload runs one
    image).
    """

    def __init__(
        self,
        *,
        path: Path | None = None,
        document: Mapping[str, Any] | None = None,
        base: Path | None = None,
        images: Sequence[str] | None = None,
        lock: Path | None = None,
        platform: str | None = None,
        builder: str = "docker",
        node: str | None = None,
        cache_dir: Path | None = None,
        node_facts: Mapping[str, Any] | None = None,
    ) -> None:
        if (path is None) == (document is None):
            raise PipelineError("pipeline-invalid", "a build needs a path or document")
        if builder not in BUILDERS:
            raise PipelineError(
                "pipeline-invalid",
                f"builder must be one of {sorted(BUILDERS)}, not {builder!r}",
            )
        if builder == "host" and (document is not None or platform is not None):
            raise PipelineError(
                "pipeline-invalid",
                "a host build reads a host-build.toml and builds for its node's "
                "platform (drop platform=)",
            )
        if builder == "docker" and (
            node is not None or cache_dir is not None or node_facts is not None
        ):
            raise PipelineError(
                "pipeline-invalid",
                'node=, cache_dir= and node_facts= need builder="host"',
            )
        declared_facts = None
        if node_facts is not None:
            from piceli.artifacts.node_facts import NodeFacts, NodeFactsError

            try:
                declared_facts = (
                    node_facts
                    if isinstance(node_facts, NodeFacts)
                    else NodeFacts.from_dict(node_facts)
                )
            except NodeFactsError as error:
                raise PipelineError(error.code, str(error)) from None
        self.path = path
        self.document = dict(document) if document is not None else None
        self.base = base
        self.declared_images = tuple(images) if images is not None else None
        self.lock = lock
        self.platform = platform
        #: ``"docker"`` (BuildKit, the default) or ``"host"`` (no container VM).
        self.builder = builder
        #: Target node alias whose facts a host build reads (default: the only one).
        self.node = node
        #: Shared stage/target/blob directory of a host build (default:
        #: ``<state_dir>/toolchains/host-build``).
        self.cache_dir = cache_dir
        #: Declared node facts (``NodeFacts``): a host build then needs no API read.
        self.node_facts = declared_facts
        self._spec: BuildSpec | HostBuildSpec | None = None

    @classmethod
    def spec(
        cls,
        path: str | Path,
        *,
        lock: str | Path | None = None,
        platform: str | None = None,
        builder: Literal["docker", "host"] = "docker",
        node: str | None = None,
        cache_dir: str | Path | None = None,
        node_facts: Mapping[str, Any] | None = None,
    ) -> Build:
        """A build described by a spec file (relative to the declaring file).

        :param path: The build spec: a ``build.toml`` (``builder="docker"``)
            or a ``host-build.toml`` (``builder="host"``).
        :param lock: Optional ``inputs`` lock the sources must match.
        :param platform: Build for this platform (``linux/amd64``,
            ``linux/arm64``) instead of the spec's ``platforms``, for example
            to build a published example for your own nodes. Part of the plan
            hash. Docker builds only: a host build uses its node's platform.
        :param builder: ``"docker"`` (default): BuildKit in the local Docker
            engine. ``"host"``: the host toolchain, no container VM (see
            :doc:`host_builds`); the plan reads the target node's facts.
        :param node: With ``builder="host"``: the target node alias whose
            facts (architecture, page size) the build uses; default the only
            declared node.
        :param cache_dir: With ``builder="host"``: the shared stage, target
            and blob directory (relative to the declaring file); default
            ``<state_dir>/toolchains/host-build``. Not part of the plan hash.
        :param node_facts: With ``builder="host"``: the node's facts
            (``NodeFacts`` or its dict: ``node``, ``os``, ``architecture``,
            ``kernel_version``, ``page_size``, ``page_size_source``) declared
            instead of read from the cluster, so a build needs no API. Without
            it the facts are read from the node, cached in the state directory
            on success, and the cache is used (and reported, with its age)
            when the API is unreachable. The plan hash covers the facts used.
        """
        base = _caller_dir()
        return cls(
            path=_resolve(path, base),
            base=base,
            lock=_resolve(lock, base) if lock is not None else None,
            platform=platform,
            builder=builder,
            node=node,
            cache_dir=_resolve(cache_dir, base) if cache_dir is not None else None,
            node_facts=node_facts,
        )

    @classmethod
    def dockerfile(
        cls,
        dockerfile: str,
        *,
        builder: str,
        targets: Sequence[str],
        context: str = ".",
        include: Sequence[str] = ("**",),
        exclude: Sequence[str] = (),
        sources: str | Path | None = None,
        source: str | None = None,
        platform: str = "linux/amd64",
        builder_arg: str = "BUILDER",
        args: Mapping[str, str] | None = None,
        repository: str | None = None,
        name: str | None = None,
        network: str = "none",
        timeout_seconds: float = 1800,
        smoke: Mapping[str, Smoke | Mapping[str, Any]] | None = None,
    ) -> Build:
        """One image per Dockerfile target stage, built in a pinned builder.

        :param dockerfile: Path of the Dockerfile inside ``context``. It must
            start ``ARG <builder_arg>`` / ``FROM ${<builder_arg>}`` (see
            :doc:`containerized_builds`).
        :param builder: The builder image pinned by digest (``image@sha256:…``).
        :param targets: Stage names; each becomes an image of the same name.
        :param context: Build context directory (relative to the declaring
            file, or to ``source`` when given).
        :param include: Files of the context that are staged (globs).
        :param exclude: Globs removed from ``include``.
        :param sources: An ``inputs.toml`` whose source identity is recorded.
        :param source: The source (from ``sources``) the context lives in.
        :param platform: The one platform to build.
        :param builder_arg: The ``ARG`` naming the builder image.
        :param args: Extra build args.
        :param repository: Local repository prefix; default ``piceli-build/<name>``.
        :param name: Build name; default the first target.
        :param network: ``none`` (default) or ``default``.
        :param timeout_seconds: Build time limit.
        :param smoke: Smoke checks by target name, each a :class:`Smoke` (or a
            mapping with the ``build.toml`` smoke keys). A failing check fails
            the build; the checks are part of the build's plan hash.
        """
        from piceli.artifacts.build_spec import BUILD_SPEC_REVISION

        if not targets:
            raise PipelineError("pipeline-invalid", "declare at least one target")
        smoke_tables: dict[str, dict[str, Any]] = {}
        for target, check in (smoke or {}).items():
            if target not in targets:
                raise PipelineError(
                    "pipeline-invalid", f"smoke names unknown target {target!r}"
                )
            table = check.to_table() if isinstance(check, Smoke) else dict(check)
            _check_smoke(table)
            smoke_tables[target] = table
        builder_image, sep, digest = builder.partition("@")
        if not sep or not digest.startswith("sha256:"):
            raise PipelineError(
                "pipeline-invalid", "builder must be pinned as image@sha256:<digest>"
            )
        name = name or targets[0]
        prefix = repository or f"piceli-build/{name}"
        context_table: dict[str, Any] = {
            "include": list(include),
            "exclude": list(exclude),
        }
        if context not in ("", "."):
            context_table["path"] = context
        if source is not None:
            context_table["source"] = source
        document: dict[str, Any] = {
            "revision": BUILD_SPEC_REVISION,
            "name": name,
            "builder": {"image": builder_image, "digest": digest},
            "build": {
                "platforms": [platform],
                "dockerfile": dockerfile,
                "context": "src",
                "builder_arg": builder_arg,
                "args": dict(args or {}),
                "network": network,
                "timeout_seconds": timeout_seconds,
            },
            "context": {"src": context_table},
            "output": {
                "image": [
                    {
                        "name": target,
                        "repository": f"{prefix}/{target}",
                        "tag": "{image_id:12}",
                        "target": target,
                        **(
                            {"smoke": smoke_tables[target]}
                            if target in smoke_tables
                            else {}
                        ),
                    }
                    for target in targets
                ]
            },
        }
        base = _caller_dir()
        if sources is not None:
            document["inputs"] = str(_resolve(sources, base))
        build = cls(document=document, base=base, images=list(targets))
        for target in targets:
            ImageHandle(target)  # validates the name
        return build

    def __getitem__(self, image: str) -> ImageHandle:
        if self.declared_images is not None and image not in self.declared_images:
            raise PipelineError(
                "pipeline-image-unknown",
                f"build has no image {image!r}; images: {list(self.declared_images)}",
            )
        return ImageHandle(image)

    def load(self) -> BuildSpec | HostBuildSpec:
        """Parse and validate the build spec (reads the spec file once)."""
        if self._spec is None and self.builder == "host":
            assert self.path is not None
            self._spec = load_host_spec(self.path)
        if self._spec is None:
            from piceli.artifacts.build_spec import BuildSpec

            if self.path is not None:
                check_builder(self.path, "docker")
                spec = BuildSpec.from_toml(self.path)
            else:
                assert self.document is not None
                spec = BuildSpec.from_dict(self.document, self.base or Path.cwd())
            if self.platform is not None:
                spec = _with_platform(spec, self.platform)
            if len(spec.platforms) != 1:
                raise PipelineError(
                    "pipeline-invalid",
                    f"build {spec.name!r} targets {len(spec.platforms)} platforms; a "
                    "pipeline build must target exactly one",
                )
            self._spec = spec
        return self._spec

    def image_names(self) -> tuple[str, ...]:
        """The images this build produces (loads the spec)."""
        return tuple(item.name for item in self.load().images)

    def __repr__(self) -> str:
        where = self.path.name if self.path else "dockerfile"
        suffix = ", builder='host'" if self.builder == "host" else ""
        return f"Build({where}{suffix})"


#: The declared builders of :meth:`Build.spec`.
BUILDERS = frozenset({"docker", "host"})
_REVISIONS = {"docker": "piceli.build-spec.v1", "host": "piceli.host-build.v1"}


def check_builder(path: Path, builder: str) -> None:
    """Refuse a spec file written for the other builder (clear error, early)."""
    import tomllib

    try:
        revision = tomllib.loads(path.read_text()).get("revision")
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError):
        return  # the spec parser reports it with its own code
    for other, expected in _REVISIONS.items():
        if other != builder and revision == expected:
            hint = (
                'Build.spec(path, builder="host")'
                if other == "host"
                else "Build.spec(path) (the default docker builder)"
            )
            raise PipelineError(
                "build-builder-mismatch",
                f"{path.name} is a {expected} spec; declare it with {hint}",
            )


def load_host_spec(path: Path) -> HostBuildSpec:
    from piceli.artifacts.host_build import HostBuildSpec

    check_builder(path, "host")
    spec = HostBuildSpec.from_toml(path)
    if not spec.images:
        # 0.39: a spec with only [[output.files]] has nothing to deploy.
        raise PipelineError(
            "pipeline-invalid",
            f"host build {spec.name!r} declares no [[output.image]]; a pipeline "
            "deploys images. Build its files with `piceli artifacts build-spec run`",
        )
    return spec


# ---------------------------------------------------------------- delivery


def _mirrors(value: Any) -> tuple[str, ...]:
    """Validate ``mirror=`` entries: digest-pinned references, canonical, unique."""
    from piceli.artifacts.mirror import MirrorError, MirrorSource

    if isinstance(value, str):
        raise PipelineError(
            "pipeline-invalid", "mirror must be a list of image references"
        )
    keys: dict[str, None] = {}
    for item in value or ():
        try:
            keys[MirrorSource.parse(item).key] = None
        except MirrorError as error:
            raise PipelineError(error.code, str(error)) from None
    return tuple(keys)


def _mirror_credentials(value: Any, base: Path | None) -> dict[str, Path]:
    """``{registry: credentials file}``; files resolve from the declaring file."""
    if value is None:
        return {}
    if not isinstance(value, Mapping):
        raise PipelineError(
            "pipeline-invalid",
            "mirror_credentials maps a registry (docker.io, ghcr.io:443 …) to a "
            "private credentials file",
        )
    result: dict[str, Path] = {}
    for registry, path in value.items():
        if not isinstance(registry, str) or not re.fullmatch(
            r"[A-Za-z0-9.-]+(?::[0-9]{1,5})?", registry
        ):
            raise PipelineError(
                "pipeline-invalid", f"invalid mirror_credentials registry {registry!r}"
            )
        result[registry.lower()] = _resolve(path, base)
    return dict(sorted(result.items()))


@dataclass(frozen=True)
class NodeLoopbackRegistry:
    """Deliver built images to a registry on one node's loopback (no public registry).

    ``piceli deploy`` releases a
    :class:`~piceli.k8s.templates.NodeLocalRegistry` (its own release and
    owner, never part of the app's release), pushes each image through a
    supervised ``kubectl port-forward``, and the app pulls
    ``127.0.0.1:<port>/<repository>@sha256:…``. Workloads that use a built
    or mirrored image and have no node selection of their own are pinned to
    that node.

    :param port: Registry port on the node loopback.
    :param node: Target node alias; default the only declared node.
    :param name: Base name of the registry objects.
    :param storage: Size of the registry's retained volume claim.
    :param image: Registry image pinned by digest; default the template's.
    :param repository: Repository prefix; default the app name.
    :param host_path: Keep the registry data in this node directory instead
        of a volume claim.
    :param existing_claim: Keep the registry data on this existing claim
        (never created, changed or deleted) instead of ``<name>-storage``.
    :param mirror: Third-party images to copy by digest into the registry
        (``docker.io/library/redis@sha256:…``); the app's references to them
        are rewritten to ``127.0.0.1:<port>/mirror/<registry>/<repository>``
        with the same digest. A tag without a digest is refused.
    :param mirror_credentials: ``{registry: credentials file}`` for mirror
        sources that need a login (private ``0600`` JSON file, as for
        :class:`Registry`); other sources are pulled anonymously.
    :param adopt: Name of an existing loopback registry Deployment in the
        namespace to take over (its objects are adopted by the registry
        release; its data stays). The registry objects take this name.
    :param replace: Like ``adopt``, but the existing Deployment is deleted
        and recreated (a backup is written first); for a registry whose
        selector, port or storage cannot be taken over in place.
    :param inherited_owners: Earlier owners of the registry objects whose
        retained objects (the claim) this registry release may take over.
    """

    port: int = 5000
    node: str | None = None
    name: str = "registry"
    storage: str = "10Gi"
    image: str | None = None
    repository: str | None = None
    host_path: str | None = None
    existing_claim: str | None = None
    mirror: Sequence[str] = ()
    mirror_credentials: Mapping[str, Path] | None = field(default=None, repr=False)
    adopt: str | None = None
    replace: str | None = None
    inherited_owners: Sequence[str] = ()

    kind = "node-loopback-registry"

    def __post_init__(self) -> None:
        object.__setattr__(self, "mirror", _mirrors(self.mirror))
        object.__setattr__(
            self,
            "mirror_credentials",
            _mirror_credentials(self.mirror_credentials, _caller_dir()),
        )
        if isinstance(self.inherited_owners, str):
            raise PipelineError(
                "pipeline-invalid", "inherited_owners must be a list of owners"
            )
        object.__setattr__(self, "inherited_owners", tuple(self.inherited_owners))
        if self.adopt is not None and self.replace is not None:
            raise PipelineError(
                "pipeline-invalid", "give adopt= or replace= for the registry, not both"
            )
        existing = self.adopt or self.replace
        if existing is not None:
            if not isinstance(existing, str) or not _LABEL.fullmatch(existing):
                raise PipelineError(
                    "pipeline-invalid", f"invalid registry name {existing!r}"
                )
            if self.name not in ("registry", existing):
                raise PipelineError(
                    "pipeline-invalid",
                    "adopt=/replace= name the registry objects; drop name= or "
                    "set it to the same value",
                )
        if self.host_path is not None and self.existing_claim is not None:
            raise PipelineError(
                "pipeline-invalid", "give host_path or existing_claim, not both"
            )
        if self.host_path is not None and (
            not isinstance(self.host_path, str)
            or not self.host_path.startswith("/")
            or self.host_path == "/"
        ):
            raise PipelineError(
                "pipeline-invalid", "host_path must be an absolute node directory"
            )

    @property
    def registry_name(self) -> str:
        """The registry objects' base name (``adopt``/``replace`` when given)."""
        return self.adopt or self.replace or self.name

    def describe(self) -> dict[str, Any]:
        described: dict[str, Any] = {
            "strategy": self.kind,
            "port": self.port,
            "node": self.node,
            "name": self.registry_name,
            "storage": self.storage,
            "image": self.image,
            "repository": self.repository,
        }
        # Keys added in 0.5.0 appear only when used, so earlier plans keep
        # their hashes.
        for key in ("host_path", "existing_claim", "adopt", "replace"):
            if getattr(self, key) is not None:
                described[key] = getattr(self, key)
        if self.inherited_owners:
            described["inherited_owners"] = list(self.inherited_owners)
        if self.mirror:
            described["mirror"] = list(self.mirror)
        if self.mirror_credentials:
            described["mirror_credentials"] = sorted(self.mirror_credentials)
        return described


@dataclass(frozen=True)
class NodeImport:
    """Import built images straight into one node's containerd (no registry).

    The node reference is a content tag of the config digest
    (``repository:sha256-<12 hex>``), so it can never move. Every layer is
    sent on every import; prefer a registry for large images. Workloads using
    a built image are pinned to the node.

    :param node: Target node alias; default the only declared node.
    :param target: ``ssh://user@host?runtime=…`` or ``docker://name?runtime=…``;
        default ``docker://<node name>?runtime=containerd`` (a kind node).
    """

    node: str | None = None
    target: str | None = None

    kind = "node-import"

    def describe(self) -> dict[str, Any]:
        return {"strategy": self.kind, "node": self.node, "target": self.target}


@dataclass(frozen=True)
class Registry:
    """Push built images to an OCI registry the nodes can pull from.

    :param url: ``oci://host[:port]/prefix``; each image goes to
        ``prefix/<image>`` and is pulled by manifest digest.
    :param node_registry: ``host[:port]`` the nodes pull from, when it differs.
    :param credentials: A private (``0600``) credentials file.
    :param ca_file: A CA bundle for the registry's TLS certificate.
    :param mirror: Third-party images to copy by digest into
        ``prefix/mirror/<registry>/<repository>`` (every platform of a
        multi-arch index); the app's references are rewritten to the copy.
    :param mirror_credentials: ``{registry: credentials file}`` for mirror
        sources that need a login.
    """

    url: str
    node_registry: str | None = None
    credentials: Path | None = field(default=None, repr=False)
    ca_file: Path | None = field(default=None, repr=False)
    mirror: Sequence[str] = ()
    mirror_credentials: Mapping[str, Path] | None = field(default=None, repr=False)

    kind = "registry"

    def __post_init__(self) -> None:
        if not isinstance(self.url, str) or not self.url.startswith("oci://"):
            raise PipelineError(
                "pipeline-invalid", "Registry url must be oci://host[:port]/prefix"
            )
        base = _caller_dir()
        for name in ("credentials", "ca_file"):
            value = getattr(self, name)
            if value is not None:
                object.__setattr__(self, name, _resolve(value, base))
        object.__setattr__(self, "mirror", _mirrors(self.mirror))
        object.__setattr__(
            self,
            "mirror_credentials",
            _mirror_credentials(self.mirror_credentials, base),
        )

    def describe(self) -> dict[str, Any]:
        described: dict[str, Any] = {
            "strategy": self.kind,
            "url": self.url,
            "node_registry": self.node_registry,
        }
        if self.mirror:
            described["mirror"] = list(self.mirror)
        if self.mirror_credentials:
            described["mirror_credentials"] = sorted(self.mirror_credentials)
        return described

    @classmethod
    def in_cluster(
        cls,
        *,
        on: str,
        storage: str = "20Gi",
        port: int = 5000,
        namespace: str = "piceli-system",
        name: str = "piceli-registry",
        repository: str | None = None,
        image: str | None = None,
        storage_class: str | None = None,
        node_port: int | None = None,
        mirror_dir: str = "/etc/containerd/certs.d",
        mirror: Sequence[str] = (),
        mirror_credentials: Mapping[str, Path] | None = None,
        node_mirror: str = "auto",
    ) -> ClusterRegistry:
        """A registry inside the cluster that every node pulls from by one name.

        ``piceli registry install`` puts a registry Deployment (pinned to node
        ``on``, data on a retained claim of ``storage``), a Service and a node
        agent (DaemonSet) in ``namespace``. The agent writes a containerd
        mirror ``<mirror_dir>/<host>/hosts.toml`` on every node, pointing the
        stable name ``<name>.<namespace>.svc:<port>`` at the Service, so every
        node pulls ``<name>.<namespace>.svc:<port>/<repository>/<image>@sha256:…``.
        See ``docs/cluster_registry.md``.

        :param on: Node (``kubernetes.io/hostname``) that runs the registry and
            keeps its data.
        :param storage: Size of the registry's retained volume claim.
        :param port: Service and registry port (part of the stable name).
        :param namespace: Namespace of the registry and its node agent.
        :param name: Base name of the registry objects (part of the stable name).
        :param repository: Repository prefix; default the app name.
        :param image: Registry image pinned by digest; default the node-local
            registry's.
        :param storage_class: StorageClass of the claim (default: the cluster's).
        :param node_port: Also expose the Service on this fixed NodePort
            (30000-32767), for builders outside the cluster that push to it.
        :param mirror_dir: The nodes' containerd ``config_path`` (k3s:
            ``/var/lib/rancher/k3s/agent/etc/containerd/certs.d``).
        :param mirror: Third-party images to copy by digest, as for
            :class:`Registry`.
        :param mirror_credentials: ``{registry: credentials file}`` for mirror
            sources that need a login.
        :param node_mirror: How nodes get the mirror: ``"containerd"`` writes
            ``<mirror_dir>/<host>/hosts.toml``; ``"k3s"`` merges the host into
            ``/etc/rancher/k3s/registries.yaml`` (never clobbering other
            entries) and writes k3s's own ``certs.d``; ``"auto"`` (default)
            picks per node: k3s for nodes labelled
            ``node.kubernetes.io/instance-type=k3s`` or
            ``piceli.io/runtime=k3s``, containerd for the others. (``mirror=``
            is the list of third-party images to copy.)
        """
        return ClusterRegistry(
            on=on,
            storage=storage,
            port=port,
            namespace=namespace,
            name=name,
            repository=repository,
            image=image,
            storage_class=storage_class,
            node_port=node_port,
            mirror_dir=mirror_dir,
            mirror=mirror,
            mirror_credentials=mirror_credentials,
            node_mirror=node_mirror,
        )


_QUANTITY = re.compile(r"[1-9][0-9]{0,8}(?:Ki|Mi|Gi|Ti)")
_NODE_NAME = re.compile(r"[a-z0-9](?:[-a-z0-9.]{0,251}[a-z0-9])?")
_REPOSITORY = re.compile(
    r"[a-z0-9]+(?:(?:[._]|__|-+)[a-z0-9]+)*(?:/[a-z0-9]+(?:(?:[._]|__|-+)[a-z0-9]+)*)*"
)
_REGISTRY_IMAGE = re.compile(r"[a-z0-9][a-z0-9./:_-]*@sha256:[0-9a-f]{64}")
_MIRROR_DIR = re.compile(r"/[A-Za-z0-9._/-]{1,250}")


#: How nodes get the in-cluster registry's mirror (``Registry.in_cluster(node_mirror=)``).
NODE_MIRRORS = ("auto", "k3s", "containerd")


@dataclass(frozen=True)
class ClusterRegistry(Registry):
    """A registry in the cluster, pulled by every node through a containerd mirror.

    Build it with :meth:`Registry.in_cluster`. It is a :class:`Registry`
    whose ``url`` is the stable name ``oci://<name>.<namespace>.svc:<port>/<repository>``:
    cluster build Jobs push to the Service by that name (cluster DNS), a
    laptop pushes through a supervised ``kubectl port-forward`` to the
    Service, and nodes pull by that name through the mirror the node agent
    writes. ``piceli registry install`` installs it; ``piceli deploy`` only
    reads whether it is ready.
    """

    url: str = ""
    on: str = ""
    storage: str = "20Gi"
    port: int = 5000
    namespace: str = "piceli-system"
    name: str = "piceli-registry"
    repository: str | None = None
    image: str | None = None
    storage_class: str | None = None
    node_port: int | None = None
    mirror_dir: str = "/etc/containerd/certs.d"
    node_mirror: str = "auto"

    kind = "cluster-registry"

    def __post_init__(self) -> None:
        def invalid(message: str) -> PipelineError:
            return PipelineError("pipeline-invalid", f"Registry.in_cluster: {message}")

        if not isinstance(self.on, str) or not _NODE_NAME.fullmatch(self.on):
            raise invalid("on= must name a node (kubernetes.io/hostname)")
        if not isinstance(self.storage, str) or not _QUANTITY.fullmatch(self.storage):
            raise invalid("storage= must be a size like 20Gi")
        if (
            isinstance(self.port, bool)
            or not isinstance(self.port, int)
            or not 0 < self.port < 65536
        ):
            raise invalid("port= must be a TCP port")
        for key in ("namespace", "name"):
            value = getattr(self, key)
            if not isinstance(value, str) or not _LABEL.fullmatch(value):
                raise invalid(f"{key}= must be a DNS label")
        if len(self.name) > 63 - len("-storage"):
            raise invalid("name= is too long (at most 55 characters)")
        if self.repository is not None and (
            not isinstance(self.repository, str)
            or not _REPOSITORY.fullmatch(self.repository)
        ):
            raise invalid("repository= must be a repository path like team/app")
        if self.image is not None and (
            not isinstance(self.image, str) or not _REGISTRY_IMAGE.fullmatch(self.image)
        ):
            raise invalid("image= must be pinned by digest (repo@sha256:<64 hex>)")
        if self.storage_class is not None and (
            not isinstance(self.storage_class, str)
            or not _NODE_NAME.fullmatch(self.storage_class)
        ):
            raise invalid("invalid storage_class=")
        if self.node_port is not None and (
            isinstance(self.node_port, bool)
            or not isinstance(self.node_port, int)
            or not 30000 <= self.node_port <= 32767
        ):
            raise invalid("node_port= must be in 30000-32767")
        if (
            not isinstance(self.mirror_dir, str)
            or not _MIRROR_DIR.fullmatch(self.mirror_dir)
            or "/../" in self.mirror_dir + "/"
            or self.mirror_dir.rstrip("/") in ("", "/etc", "/var")
        ):
            raise invalid("mirror_dir= must be the absolute containerd certs.d dir")
        if self.node_mirror not in NODE_MIRRORS:
            raise invalid('node_mirror= must be "auto", "k3s" or "containerd"')
        if self.credentials is not None or self.ca_file is not None:
            raise invalid("an in-cluster registry takes no credentials or CA file")
        if self.node_registry is not None:
            raise invalid("nodes pull by the stable name; node_registry= is not used")
        prefix = f"/{self.repository}" if self.repository else ""
        object.__setattr__(self, "url", f"oci://{self.host}{prefix}")
        super().__post_init__()

    @property
    def host(self) -> str:
        """The stable registry name every node and pod uses (``name.namespace.svc:port``)."""
        return f"{self.name}.{self.namespace}.svc:{self.port}"

    def describe(self) -> dict[str, Any]:
        described: dict[str, Any] = {
            "strategy": self.kind,
            "host": self.host,
            "repository": self.repository,
            "namespace": self.namespace,
            "name": self.name,
            "node": self.on,
            "storage": self.storage,
        }
        for key in ("image", "storage_class", "node_port"):
            if getattr(self, key) is not None:
                described[key] = getattr(self, key)
        if self.mirror_dir != "/etc/containerd/certs.d":
            described["mirror_dir"] = self.mirror_dir
        if self.node_mirror != "auto":
            described["node_mirror"] = self.node_mirror
        if self.mirror:
            described["mirror"] = list(self.mirror)
        if self.mirror_credentials:
            described["mirror_credentials"] = sorted(self.mirror_credentials)
        return described


Delivery = NodeLoopbackRegistry | NodeImport | Registry


# ---------------------------------------------------------------- pipeline


def _checks(value: Any) -> tuple[Any, ...]:
    if value is None:
        return ()
    checks = tuple(value) if isinstance(value, list | tuple) else (value,)
    for check in checks:
        if getattr(check, "referenceable", True) is False:
            raise PipelineError(
                "pipeline-check-not-referenceable",
                f"python check {check.label!r} calls a lambda, a local function or "
                "an object the plan cannot name; use a module-level function or "
                "a 'module:function' entry",
            )
    return checks


class Pipeline:
    """One application deployed from source by ``piceli deploy``.

    The run has six stages, each journaled and skipped when its content
    identity is unchanged: ``inputs`` (identify the sources and staged
    files), ``build`` (containerized builds), ``deliver`` (images to the
    node or registry, handed off by digest), with ``restore_points`` a
    ``backup`` stage (a verified restore point of the retained claims the
    release touches), ``plan`` (a release plan against
    live discovery), ``apply`` (the release engine) and ``checks``.

    :param app: The typed :class:`~piceli.app.App`.
    :param target: Where it runs (:meth:`Target.kubeconfig`), or one target
        per environment the app declares (``{"dev": Target…, "prod":
        Target…}``); then every command names one with ``--env`` and each
        environment keeps its own state under
        ``<state_dir>/environments/<name>`` (see ``docs/environments.md``).
    :param build: One :class:`Build` or several; their images are used as
        ``build["name"]`` in the app.
    :param deliver: :class:`NodeLoopbackRegistry`, :class:`NodeImport` or
        :class:`Registry`; required with a build.
    :param checks: Post-deploy checks (``piceli.checks``), one or several.
    :param rollback_on_failed_checks: Re-apply the previous release when a
        check fails (journaled).
    :param secrets: Secret generators (:class:`~piceli.pipeline.Secrets` or
        a mapping of name → generator spec).
    :param adopt: ``Kind/name`` objects the release may adopt.
    :param replace: ``Kind/name`` unmanaged objects it may delete and recreate
        (a backup is written first).
    :param owner: Release owner; default ``app.owner`` or the app name.
    :param field_manager: Server-side apply field manager; default the owner.
    :param state_dir: Local state (journal, receipts, release catalog),
        relative to the declaring file. With ``state="cluster"`` it is the
        runner's working copy of the shared state.
    :param state: ``"local"`` (default): the state directory is the state;
        ``"cluster"``: the state lives in the release namespace behind a
        release-scoped Lease lock, so any runner can plan and any other can
        apply or resume (see ``docs/state.md``).
    :param state_lease_seconds: With ``state="cluster"``, how long a runner
        that stopped renewing its lock keeps it before another may take it
        over (5-3600, default 60).
    :param execution: ``[execution]`` limits of the release engine
        (``max_seconds``, ``readiness_seconds``, ``poll_seconds`` …).
    :param approval_window_seconds: How long a release plan stays valid.
    :param cache_budget: Disk the state directory may use (``"20GiB"``,
        ``"500MB"`` or bytes). After each run, ``piceli deploy`` prunes it
        like ``piceli cache prune --budget`` (never the release state, the
        secret store, approved plans or what a rollback needs; see
        ``docs/maintenance.md``). Not part of the plan hash.
    :param auto_approve: The owner's :class:`~piceli.approval_policy.ApprovalPolicy`
        (or a mapping with ``allow``, ``deny``, ``max_objects``): ``piceli
        deploy --approve-if-policy`` runs a plan without the human hash only
        when every action is inside it. Part of the combined hash; it can
        never allow ``delete``, ``replace`` or ``adopt``.
    :param restore_points: :class:`~piceli.restore.RestorePoints` (or
        ``True`` for the defaults): before a release changes the image or
        storage settings of a workload that writes a retained claim, the
        ``backup`` stage stops its writers, archives and verifies every such
        claim (one per StatefulSet replica) and records the restore point;
        ``piceli restore`` puts one back. Part of the combined hash. See
        ``docs/restore_points.md``.
    :param envs: :class:`~piceli.envs.EnvConfig`: one namespace per Git
        branch (``piceli env up BRANCH``), isolated at render time, with a
        budget of running branch environments. Not part of the combined hash
        of ``piceli deploy``. See ``docs/environments.md``.
    :param prune: Whether a deploy deletes the objects an earlier release
        of this app created and the app no longer declares (a removed or
        renamed workload, its Service, its NetworkPolicy …), as ``delete``
        actions of the same plan, after the new objects are ready and before
        the checks. ``None`` (default): every environment deploy prunes
        (``piceli env up``, the GitOps controllers), ``piceli deploy`` does
        not; ``True``: ``piceli deploy`` prunes too; ``False``: never.
        Claims, Secrets and retained objects are never deleted: the plan
        lists them as ``kept_orphaned`` with the command that deletes them.
        An ``auto_approve`` policy covers a prune unless it denies
        ``"prune"``. See ``docs/gitops.md``.
    :param keep_releases: Release retention: after a successful apply, keep
        the newest ``keep_releases`` releases of each environment (plus the
        running one and any rollback target) and retire the rest with their
        secret versions (at least 2). ``None`` (default): keep every release.
        Not part of the combined hash. See ``docs/release_cli.md``.

    Invariants: every image the app uses is a build handle or pinned by
    digest; the release never manages the node-loopback registry.

    Example::

        pipeline = Pipeline(
            app, target, build=images, deliver=NodeLoopbackRegistry(),
            checks=Checks.http(web, "/", expect=200),
            rollback_on_failed_checks=True,
        )
    """

    def __init__(
        self,
        app: App,
        target: Target | Mapping[str, Target],
        *,
        build: Build | Sequence[Build] | None = None,
        deliver: Delivery | None = None,
        checks: Any = (),
        rollback_on_failed_checks: bool = False,
        secrets: Secrets | Mapping[str, Any] | None = None,
        adopt: Sequence[str] = (),
        replace: Sequence[str] = (),
        owner: str | None = None,
        field_manager: str | None = None,
        state_dir: str | Path = ".piceli-deploy",
        state: str = "local",
        state_lease_seconds: int = 60,
        execution: Mapping[str, Any] | None = None,
        approval_window_seconds: int = 900,
        inherited_owners: Sequence[str] = (),
        cache_budget: str | int | None = None,
        auto_approve: ApprovalPolicy | Mapping[str, Any] | None = None,
        restore_points: RestorePoints | bool | None = None,
        envs: EnvConfig | None = None,
        prune: bool | None = None,
        keep_releases: int | None = None,
    ) -> None:
        from piceli.app import App

        if not isinstance(app, App):
            raise PipelineError("pipeline-invalid", "app must be a piceli App")
        targets = _environment_targets(app, target)
        builds: tuple[Build, ...]
        if build is None:
            builds = ()
        elif isinstance(build, Build):
            builds = (build,)
        else:
            builds = tuple(build)
        if not all(isinstance(item, Build) for item in builds):
            raise PipelineError("pipeline-invalid", "build must be Build objects")
        if builds and deliver is None:
            raise PipelineError(
                "pipeline-invalid",
                "a pipeline with a build needs deliver= (NodeLoopbackRegistry(), "
                "NodeImport(), Registry(url) or Registry.in_cluster(on=NODE))",
            )
        if deliver is not None and not isinstance(
            deliver, NodeLoopbackRegistry | NodeImport | Registry
        ):
            raise PipelineError("pipeline-invalid", "unknown delivery strategy")
        if len(app.name) > 42:
            raise PipelineError(
                "pipeline-invalid", "a deployed app name has at most 42 characters"
            )
        self.app = app
        #: Target per environment (empty for a single-target pipeline).
        self.targets: dict[str, Target] = targets
        self._target: Target | None = None if targets else target  # type: ignore[assignment]
        #: The environment this pipeline was selected for (``for_environment``).
        self.environment: Environment | None = None
        self.builds = builds
        if isinstance(deliver, ClusterRegistry) and deliver.repository is None:
            # The in-cluster registry is shared: each app pushes under its name.
            import dataclasses

            deliver = dataclasses.replace(deliver, repository=app.name)
        self.deliver = deliver
        self.checks = _checks(checks)
        self.rollback_on_failed_checks = bool(rollback_on_failed_checks)
        from piceli.pipeline.secrets import Secrets, check_generators

        if secrets is None:
            self.secrets: dict[str, Any] = {}
        elif isinstance(secrets, Secrets):
            self.secrets = dict(secrets.generators)
        else:
            check_generators(secrets)
            self.secrets = dict(secrets)
        self.adopt = tuple(adopt)
        self.replace = tuple(replace)
        self.owner = owner or app.owner or app.name
        self.field_manager = field_manager or self.owner
        self.base = _caller_dir()
        self.state_dir = _resolve(state_dir, self.base)
        from piceli.state.backend import StateSettings

        try:
            self.state = StateSettings(state, state_lease_seconds)
        except ValueError as error:
            raise PipelineError("pipeline-invalid", str(error)) from None
        self.execution = dict(execution or {})
        self.approval_window_seconds = approval_window_seconds
        self.inherited_owners = tuple(inherited_owners)
        #: Bytes the state directory may use after a run (``None``: no limit).
        self.cache_budget: int | None = None
        if cache_budget is not None:
            from piceli.maintenance.cache import CacheError, parse_size

            try:
                self.cache_budget = parse_size(cache_budget)
            except CacheError as error:
                raise PipelineError("pipeline-invalid", str(error)) from None
        from piceli.restore.model import RestorePoints

        if restore_points is True:
            restore_points = RestorePoints()
        elif restore_points is False:
            restore_points = None
        if restore_points is not None and not isinstance(restore_points, RestorePoints):
            raise PipelineError(
                "pipeline-invalid", "restore_points must be RestorePoints() or True"
            )
        #: Restore points before stateful changes (``None``: not taken).
        self.restore_points: RestorePoints | None = restore_points
        growth = getattr(self.app, "claim_growth", None)
        if restore_points is None and callable(growth) and growth():
            raise PipelineError(
                "claim-growth-needs-restore-points",
                "the app grows or moves a claim (ExistingClaim(expand_to=...) or "
                "migrate_from=), which the deploy's backup stage does after a "
                "restore point: add restore_points=RestorePoints()",
            )
        try:
            #: The owner's approval policy (``auto_approve``), or ``None``.
            self.auto_approve: ApprovalPolicy | None = ApprovalPolicy.from_value(
                auto_approve
            )
        except ApprovalPolicyError as error:
            raise PipelineError(error.code, str(error)) from None
        from piceli.envs.model import EnvConfig

        if envs is not None and not isinstance(envs, EnvConfig):
            raise PipelineError("pipeline-invalid", "envs must be an EnvConfig")
        #: One namespace per Git branch (:mod:`piceli.envs`), or ``None``.
        self.envs: EnvConfig | None = envs
        if prune is not None and not isinstance(prune, bool):
            raise PipelineError("pipeline-invalid", "prune must be True, False or None")
        #: Delete what earlier releases created and the app no longer
        #: declares (``None``: only in environment deploys; see ``prune``).
        self.prune: bool | None = prune
        if keep_releases is not None and (
            isinstance(keep_releases, bool)
            or not isinstance(keep_releases, int)
            or keep_releases < 2
        ):
            raise PipelineError(
                "pipeline-invalid",
                "keep_releases must be an integer of at least 2, or None",
            )
        #: Releases retention keeps per environment (``None``: every release).
        self.keep_releases: int | None = keep_releases
        #: Set on the pipeline of one environment (:func:`piceli.envs.env_pipeline`):
        #: how its app renders into the branch namespace.
        self.branch_env: BranchEnv | None = None

    @property
    def name(self) -> str:
        return self.app.name

    @property
    def stages(self) -> tuple[str, ...]:
        """This pipeline's stages in run order (see :func:`stages_for`)."""
        return stages_for(self.app, restore_points=self.restore_points is not None)

    @property
    def restore_point_directory(self) -> Path:
        """Where this pipeline's restore points live (see ``restore_points``)."""
        from piceli.restore.model import RestorePoints

        settings = self.restore_points or RestorePoints()
        return settings.resolve_directory(self.state_dir, self.base)

    @property
    def target(self) -> Target:
        """Where this pipeline deploys.

        :raises PipelineError: ``environment-required`` for a pipeline with one
            target per environment that was not selected with
            :meth:`for_environment` (``--env``).
        """
        if self._target is None:
            raise PipelineError(
                "environment-required",
                "this pipeline deploys one target per environment "
                f"({', '.join(sorted(self.targets))}); pass --env NAME",
            )
        return self._target

    @property
    def needs_environment(self) -> bool:
        """Whether a command must select an environment (``--env``) first."""
        return self._target is None

    def for_environment(self, name: str) -> Pipeline:
        """This pipeline for one environment: its app overrides and target.

        The returned pipeline deploys ``app.for_environment(name)`` to
        ``target[name]`` with its own state directory
        (``<state_dir>/environments/<name>``), and its plan hash covers the
        environment's name and resolved values.

        :raises PipelineError: ``environment-unknown`` when the pipeline has no
            target for ``name``; ``environment-invalid`` when an override does
            not apply.
        """
        import copy

        from piceli.app.environment import EnvironmentInvalid

        if self.environment is not None:
            raise PipelineError(
                "environment-invalid",
                f"this pipeline is already environment {self.environment.name!r}",
            )
        if name not in self.targets:
            raise PipelineError(
                "environment-unknown",
                f"the pipeline has no target for environment {name!r}; "
                + (
                    f"environments: {sorted(self.targets)}"
                    if self.targets
                    else "declare target={name: Target...} for each environment"
                ),
            )
        try:
            app = self.app.for_environment(name)
        except EnvironmentInvalid as error:
            raise PipelineError(error.code, str(error)) from None
        selected = copy.copy(self)
        selected.app = app
        selected._target = self.targets[name]
        selected.environment = app.selected_environment
        selected.state_dir = self.state_dir / "environments" / name
        return selected

    def handles(self) -> Iterator[str]:
        """Image names the app uses through build handles (renders the app)."""
        from piceli.pipeline.compose import used_handles

        yield from used_handles(self)

    def __repr__(self) -> str:
        where = (
            f"targets={sorted(self.targets)}"
            if self._target is None
            else f"target={self._target!r}"
        )
        return (
            f"Pipeline(app={self.app.name!r}, {where}, "
            f"builds={len(self.builds)}, deliver={self.deliver!r})"
        )


def _environment_targets(app: App, target: Any) -> dict[str, Target]:
    """Validate ``target``: one Target, or one per declared environment."""
    if isinstance(target, Target):
        return {}
    if not isinstance(target, Mapping) or not target:
        raise PipelineError(
            "pipeline-invalid",
            "target must be a Target or a mapping of environment name to Target",
        )
    declared = {env.name for env in app.environments}
    targets: dict[str, Target] = {}
    seen: dict[tuple[str, str, str], str] = {}
    for name, value in sorted(target.items()):
        if not isinstance(value, Target):
            raise PipelineError(
                "pipeline-invalid", f"target[{name!r}] must be a Target"
            )
        if name not in declared:
            raise PipelineError(
                "pipeline-invalid",
                f"target names environment {name!r}, which the app does not "
                f"declare; declared: {sorted(declared) or 'none'} "
                "(app.environment(name, ...))",
            )
        where = value.location()
        if where in seen:
            raise PipelineError(
                "pipeline-invalid",
                f"environments {seen[where]!r} and {name!r} target the same "
                "context and namespace; give each environment its own namespace",
            )
        seen[where] = name
        targets[name] = value
    return targets


def pinned(reference: str) -> bool:
    """Whether ``reference`` is ``repository@sha256:<64 hex>``."""
    return bool(_PINNED.fullmatch(reference))
