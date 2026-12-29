"""Pipeline environments of a composition: images from a host build spec, change-aware.

An ``Environment(pipeline=...)`` deploys a :class:`piceli.Pipeline`'s app.
The composition module and the pipeline live in the composition's own
repository, which the controller follows like a source and imports at the
followed commit (:class:`CompositionRepo`). Its images come from the
pipeline's host builds (``Build.spec("host-build.toml", builder="host")``):

- a ``[context.X] source = "X"`` reads the composition's :class:`Source`
  named ``X`` at the environment's revision; a context without ``source``
  reads the composition repository (paths relative to the spec's directory);
- each ``[[output.image]]`` has a **change key** (:func:`image_keys`): its
  output table, the spec's build table, and the Git blob id of every file the
  contexts it reads include (``contexts = [...]``, default all) at their
  commits. No changed key: nothing is built. Otherwise one build runs for the
  images whose key changed (0.68.0: it assembles only those, and a command
  declared ``{ run = [...], images = [...] }`` runs only when it names one of
  them); the others keep their cached image and apply as no-op;
- the build compiles only the platforms the environment's pods can run on
  (0.68.0, :func:`placement` and :func:`build_platforms`): the nodes of its
  ``on_nodes``, else the nodes matching every workload's node selector, else
  every declared node; 0.74.0: a spec that declares ``build.platforms``
  builds every one of them (one OCI index a release can copy by digest);
- third-party images (``Registry.in_cluster(mirror=[ref@digest])`` of the
  cluster, and the pipeline's own delivery ``mirror=``) are copied into the
  in-cluster registry when the environment syncs; nodes pull them from there.

:func:`environment_pipeline` turns the pipeline into the one that deploys the
environment (its namespace, stack, nodes, quota, the controller's kubeconfig,
the in-cluster registry), so ``env_up`` plans, approves and applies it like
any 0.14 environment, with the pipeline's checks, rollback and approval policy.

Importing this module is side-effect free.
"""

from __future__ import annotations

import copy
import dataclasses
import hashlib
import posixpath
import shutil
import sys
import tomllib
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Any

from piceli.infra import CompositionError, Source
from piceli.infra.composition import Composition, EnvItem, load_composition

IMAGE_KEY_REVISION = "piceli.image-key.v1"
#: 0.114.0: the line ``build job-run --early-platforms`` prints once a
#: platform's images are built and delivered (:func:`run_spec_build`).
PLATFORM_MARKER = "PICELI-PLATFORM-BUILT "


def _invalid(message: str) -> CompositionError:
    return CompositionError("composition-invalid", message)


# ---------------------------------------------------------------- the repo


@dataclass(frozen=True)
class RepoSettings:
    """The composition's own repository, as the controller config records it.

    :param name: Its source name (a composition :class:`Source` with the same
        URL keeps its name).
    :param url: The remote.
    :param branch: The branch the controller follows (default ``main``).
    :param entry: The composition module, relative to the repository root.
    """

    name: str
    url: str
    branch: str = "main"
    entry: str = "infra.py"

    def __post_init__(self) -> None:
        from piceli.envs.model import Branch, EnvError

        Source(self.url, name=self.name)  # validates both
        try:
            Branch(self.branch)
        except EnvError:
            raise _invalid("the composition branch is one exact branch name") from None
        path = PurePosixPath(self.entry)
        if (
            path.is_absolute()
            or ".." in path.parts
            or path.suffix != ".py"
            or "\\" in self.entry
        ):
            raise _invalid("the composition entry is a .py path inside its repository")

    @property
    def source(self) -> Source:
        return Source(self.url, name=self.name)

    def to_dict(self) -> dict[str, str]:
        return {
            "name": self.name,
            "url": self.url,
            "branch": self.branch,
            "entry": self.entry,
        }

    @classmethod
    def from_dict(cls, value: Mapping[str, Any]) -> RepoSettings:
        try:
            return cls(
                name=str(value["name"]),
                url=str(value["url"]),
                branch=str(value.get("branch") or "main"),
                entry=str(value.get("entry") or "infra.py"),
            )
        except (KeyError, TypeError, AttributeError):
            raise _invalid("invalid composition repository settings") from None


class CompositionRepo:
    """Import the composition module from its repository at a commit.

    One working tree is kept per loaded commit under ``root`` (the pipeline's
    spec, checks and module files live there while it is in use); loading a
    new commit removes the others and forgets the modules imported from them,
    so a changed helper module next to ``infra.py`` is imported afresh.

    :param settings: :class:`RepoSettings`.
    :param sources: The :class:`~piceli.infra.sources.SourceSet` holding its
        mirror (the repository is one of its sources).
    :param root: The controller's directory for these checkouts.
    """

    def __init__(self, settings: RepoSettings, sources: Any, root: Path) -> None:
        self.settings = settings
        self.sources = sources
        self.root = root
        self.commit: str | None = None
        self.checkout: Path | None = None
        self.composition: Composition | None = None

    def load(self, commit: str) -> Composition:
        """The composition at ``commit`` (kept when it is already loaded).

        :raises CompositionError: ``composition-invalid`` (the module fails to
            import or is not a valid composition); the previous one stays.
        """
        if commit == self.commit and self.composition is not None:
            return self.composition
        key = self.settings.name
        self.sources.fetch(key)
        tree = self.root / commit[:20] / "src"
        if not (tree / ".git").exists():
            if tree.parent.exists():
                shutil.rmtree(tree.parent)
            tree.parent.mkdir(parents=True)
            remote = self.sources.remotes[key]
            remote._git(
                "clone", "--quiet", "--shared", "--no-checkout",
                str(remote.mirror_dir), str(tree), what="clone",
            )  # fmt: skip
            remote._git(
                "checkout", "--quiet", "--detach", commit, what="checkout", cwd=tree
            )
        try:
            composition = load_composition(self.settings.entry, tree)
        except CompositionError:
            _forget(tree)
            if commit != self.commit:
                shutil.rmtree(tree.parent, ignore_errors=True)
            raise
        previous = self.checkout
        self.commit, self.checkout, self.composition = commit, tree, composition
        for item in self.root.iterdir():
            if item != tree.parent and item.is_dir():
                if previous is not None and item == previous.parent:
                    _forget(previous)
                shutil.rmtree(item, ignore_errors=True)
        return composition


def _forget(tree: Path) -> None:
    """Drop the modules imported from ``tree`` and its ``sys.path`` entries."""
    for name, module in list(sys.modules.items()):
        location = getattr(module, "__file__", None)
        if isinstance(location, str) and Path(location).is_relative_to(tree):
            del sys.modules[name]
    sys.path[:] = [item for item in sys.path if not Path(item).is_relative_to(tree)]


# ---------------------------------------------------------------- builds


@dataclass(frozen=True)
class SpecBuild:
    """One host build of a pipeline environment.

    :param name: The spec's name.
    :param path: The spec file, relative to the composition repository root.
    :param spec: The parsed spec (read at the environment's commit).
    :param contexts: Context name → ``(source, directory in it)``.
    :param facts: The ``Build(node_facts=)`` the owner declared, if any.
    """

    name: str
    path: str
    spec: Any
    contexts: Mapping[str, tuple[str, str]]
    facts: Mapping[str, Any] | None = None


@dataclass(frozen=True)
class ImageKey:
    """An output image's change key and the sources it reads."""

    build: str
    image: str
    key: str
    sources: Mapping[str, str] = field(default_factory=dict)


def spec_paths(pipeline: Any, checkout: Path) -> list[tuple[str, Any]]:
    """``(spec path relative to the composition repository, Build)`` per build.

    :raises CompositionError: ``component-build-unsupported`` for a Docker
        build (it needs a Docker engine); ``composition-invalid`` for a spec
        outside the repository.
    """
    found: list[tuple[str, Any]] = []
    for build in pipeline.builds:
        if build.builder != "host" or build.path is None:
            raise CompositionError(
                "component-build-unsupported",
                f"pipeline {pipeline.name!r}: a composition builds host builds "
                '(Build.spec("host-build.toml", builder="host")); a Docker build '
                "needs a Docker engine",
            )
        try:
            relative = build.path.resolve().relative_to(checkout.resolve())
        except ValueError:
            raise _invalid(
                f"pipeline {pipeline.name!r}: its build spec is outside the "
                "composition repository"
            ) from None
        found.append((relative.as_posix(), build))
    return found


def _norm(path: str) -> str:
    value = posixpath.normpath(path or ".")
    if value.startswith("..") or value.startswith("/"):
        raise _invalid("a build context points outside its repository")
    return "" if value == "." else value


def load_spec(
    text: bytes, path: str, *, repo: str, facts: Mapping[str, Any] | None = None
) -> SpecBuild:
    """Parse a host build spec read from the composition repository at ``path``.

    A context with ``source = "X"`` reads source ``X`` (``path`` inside it);
    one without reads the composition repository ``repo``, relative to the
    spec's directory.

    :raises CompositionError: ``composition-invalid``.
    """
    from piceli.artifacts.build_spec import BuildSpecError
    from piceli.artifacts.host_build import HOST_BUILD_REVISION, HostBuildSpec

    try:
        document = tomllib.loads(text.decode())
    except (tomllib.TOMLDecodeError, UnicodeDecodeError):
        raise _invalid(f"the build spec {path} is not valid TOML") from None
    if document.get("revision") != HOST_BUILD_REVISION:
        raise _invalid(f"the build spec {path} is not a {HOST_BUILD_REVISION} spec")
    directory = posixpath.dirname(path)
    try:
        spec = HostBuildSpec.from_dict(document, Path("/") / directory)
    except BuildSpecError as error:
        # 0.41.0: a command naming an unstaged path says which one.
        detail = f": {error}" if error.code == "host-build-path-not-staged" else ""
        raise _invalid(
            f"the build spec {path} is invalid ({error.code}){detail}"
        ) from None
    if spec.files:
        # 0.39: the controller builds and delivers images only.
        raise _invalid(
            f"the build spec {path} declares [[output.files]]; the controller "
            "builds images only. Build files with `piceli artifacts build-spec run`"
        )
    contexts: dict[str, tuple[str, str]] = {}
    for context in spec.contexts:
        if context.source is None:
            contexts[context.name] = (
                repo,
                _norm(posixpath.join(directory, context.path or ".")),
            )
        else:
            contexts[context.name] = (context.source, _norm(context.path or "."))
    return SpecBuild(spec.name, path, spec, contexts, facts)


def context_files(
    sources: Any, source: str, commit: str, prefix: str, selection: Any
) -> list[list[str]]:
    """``[path, mode, blob id]`` of the files a context includes at ``commit``.

    The same selection a staged build makes (include and exclude globs, pruned
    directories, private files), read from Git without a working tree.
    """
    from piceli.artifacts.build_context import PRUNED_DIRECTORIES, Glob, _is_private

    includes = [Glob(item) for item in selection.include]
    patterns = [item.regex() for item in includes]
    excludes = [Glob(item).regex() for item in selection.exclude]
    files: list[list[str]] = []
    for path, mode, oid in sources.tree(source, commit, prefix):
        parts = tuple(path.split("/"))
        if any(
            parts[depth] in PRUNED_DIRECTORIES
            and not any(item.names_literally(parts[: depth + 1]) for item in includes)
            for depth in range(len(parts) - 1)
        ):
            continue
        if not any(item.fullmatch(path) for item in patterns) or any(
            item.fullmatch(path) for item in excludes
        ):
            continue
        if _is_private(path):
            continue
        files.append([path, mode, oid])
    return sorted(files)


def _digest(value: Any) -> str:
    from piceli.artifacts.plan import canonical, digest

    return digest(canonical(value))


def build_table(spec: Any) -> dict[str, Any]:
    """The spec's ``[build]`` (tools, commands, env, platforms …), without contexts and images."""
    return {
        key: value
        for key, value in spec.to_dict().items()
        # 0.89.0: a derived image changes its own key only.
        if key not in ("contexts", "images", "inputs", "derived")
    }


def image_keys(
    build: SpecBuild,
    revision: Mapping[str, str],
    sources: Any,
    *,
    platform: str,
) -> dict[str, ImageKey]:
    """Each output image's change key at ``revision`` (``{source: commit}``).

    :raises CompositionError: ``composition-invalid`` when a context reads a
        source the environment does not follow.
    """
    spec = build.spec
    files: dict[str, Any] = {}
    for context in spec.contexts:
        source, prefix = build.contexts[context.name]
        if source not in revision:
            raise _invalid(
                f"build {build.name!r}: context {context.name!r} reads source "
                f"{source!r}, which the environment does not follow"
            )
        sources.fetch(source)
        files[context.name] = {
            "context": context.to_dict(),
            "files": context_files(
                sources, source, revision[source], prefix, context.selection
            ),
        }
    table = build_table(spec)
    names = tuple(item.name for item in spec.contexts)
    keys: dict[str, ImageKey] = {}
    for image in spec.images:
        reads = image.reads(names)
        body = {
            "revision": IMAGE_KEY_REVISION,
            "platform": platform,
            "facts": dict(build.facts) if build.facts else None,
            "build": table,
            "image": image.to_dict(),
            "contexts": {name: files[name] for name in reads},
        }
        if spec.toolchains:
            # 0.22: a pin file in a context the image does not read still
            # rebuilds it when it changes.
            from piceli.artifacts.host_toolchains import key_files

            body["toolchains"] = key_files(spec, files)
        keys[image.name] = ImageKey(
            build.name,
            image.name,
            _digest(body),
            {
                build.contexts[name][0]: revision[build.contexts[name][0]]
                for name in reads
            },
        )
    for derived in getattr(spec, "derived", ()):
        # 0.89.0: the base image's key plus the files of its own contexts.
        # The base's other contexts do not feed it; a change there changes
        # the base key, and so this one.
        base = keys[derived.base]
        reads = derived.reads(names)
        keys[derived.name] = ImageKey(
            build.name,
            derived.name,
            _digest(
                {
                    "revision": IMAGE_KEY_REVISION,
                    "derived": derived.to_dict(),
                    "base": base.key,
                    "contexts": {name: files[name] for name in reads},
                }
            ),
            {
                **dict(base.sources),
                **{
                    build.contexts[name][0]: revision[build.contexts[name][0]]
                    for name in reads
                },
            },
        )
    return keys


@dataclass(frozen=True)
class DeriveItem:
    """0.89.0: one derived image to append in the registry, no build.

    :param component: The derived image's name.
    :param repository: Where it is pushed.
    :param key: Its change key.
    :param base: The base image's name; ``base_repository`` and
        ``base_digest`` pin the image already recorded for its key.
    :param files: The files it adds
        (:class:`~piceli.artifacts.derived_image.DerivedFile`).
    :param epoch: The spec's ``source_date_epoch`` (the layer's times).
    :param labels: Config labels it sets.
    :param commits: The sources it reads, at their commits (provenance).
    """

    component: str
    repository: str
    key: str
    base: str
    base_repository: str
    base_digest: str
    files: tuple[Any, ...]
    epoch: int = 0
    labels: tuple[tuple[str, str], ...] = ()
    commits: Mapping[str, str] = field(default_factory=dict)


def derived_files(
    build: SpecBuild, image: Any, revision: Mapping[str, str], sources: Any
) -> tuple[Any, ...]:
    """0.89.0: the files of a derived image, read from Git at ``revision``.

    Each ``files`` key is a stage path (``<context dir>/<path>``): a file, or
    a directory whose staged files are all added. The context's include and
    exclude globs apply, as for a staged build.

    :raises CompositionError: ``composition-invalid`` when a path stages no
        file or is a symbolic link.
    """
    from piceli.artifacts.derived_image import DerivedFile

    staged = {item.target or item.name: item for item in build.spec.contexts}
    found: list[DerivedFile] = []
    for src, dest in image.files:
        head, _, rest = src.partition("/")
        context = staged[head]
        source, prefix = build.contexts[context.name]
        commit = revision[source]
        listed = context_files(sources, source, commit, prefix, context.selection)
        matched = [
            item
            for item in listed
            if not rest or item[0] == rest or item[0].startswith(rest + "/")
        ]
        if not matched:
            raise _invalid(
                f"derived image {image.name!r}: {src!r} stages no file at "
                f"{source}@{commit[:12]}"
            )
        for path, mode, _oid in matched:
            if mode == "120000":
                raise _invalid(
                    f"derived image {image.name!r}: {path!r} is a symbolic link"
                )
            data = sources.read(source, commit, posixpath.join(prefix, path))
            if data is None:
                raise _invalid(f"derived image {image.name!r}: {path!r} is gone")
            inner = path[len(rest) :].lstrip("/") if rest else path
            target = posixpath.join(dest, inner) if inner else dest
            found.append(DerivedFile(target, data, mode == "100755"))
    return tuple(found)


@dataclass(frozen=True)
class SpecBuildRequest:
    """One build of a host spec: the sources at their commits, the images to push.

    :param spec: The spec path relative to the composition repository.
    :param repo: The composition repository's source name.
    :param commits: Every source the build reads, at its commit (the
        composition repository included).
    :param images: Image name → ``{"repository", "key"}`` of the images to
        push (those whose key changed); 0.68.0: the build assembles only
        these, and runs only the commands for them (see the module doc).
    :param facts: Declared node facts (``Build(node_facts=)``), if any.
    :param urls: Each source's URL (the build Job fetches them).
    :param platforms: 0.68.0: the platforms to build (:func:`build_platforms`);
        empty: every platform the builder is set up for.
    :param nodes: 0.68.0: the declared nodes the environment's pods can run
        on (:func:`placement`), where a delivery into the nodes goes;
        ``None``: every node.
    """

    spec: str
    repo: str
    commits: Mapping[str, str]
    images: Mapping[str, Mapping[str, str]]
    facts: Mapping[str, Any] | None = None
    urls: Mapping[str, str] = field(default_factory=dict)
    platforms: tuple[str, ...] = ()
    nodes: tuple[str, ...] | None = None

    def describe(self) -> dict[str, Any]:
        return {
            "spec": self.spec,
            "repo": self.repo,
            "commits": dict(sorted(self.commits.items())),
            "images": {k: dict(v) for k, v in sorted(self.images.items())},
            **({"platforms": list(self.platforms)} if self.platforms else {}),
            **({"nodes": list(self.nodes)} if self.nodes is not None else {}),
        }


# ---------------------------------------------------------------- placement

#: Node labels :func:`placement` knows for a declared node; a selector's
#: other labels are ignored (they can only narrow the nodes further).
ARCH_LABEL = "kubernetes.io/arch"
HOSTNAME_LABEL = "kubernetes.io/hostname"
OS_LABEL = "kubernetes.io/os"


def _labels(node: Any) -> dict[str, str]:
    return {
        **dict(node.labels),
        HOSTNAME_LABEL: node.name,
        ARCH_LABEL: node.arch,
        OS_LABEL: "linux",
    }


def _known(key: str) -> bool:
    from piceli.infra.cluster import BUILDER_LABEL, ROLE_PREFIX

    return key in (ARCH_LABEL, HOSTNAME_LABEL, OS_LABEL, BUILDER_LABEL) or (
        key.startswith(ROLE_PREFIX)
    )


def _matching(nodes: Sequence[Any], selector: Any) -> set[str] | None:
    """The names of ``nodes`` that node names or a ``{label: value}``
    selector place pods on; ``None`` when the selector names no label a
    declared node is known to carry, or no declared node matches."""
    if not isinstance(selector, Mapping):
        found = {node.name for node in nodes if node.name in set(selector)}
        return found or None
    known = {k: v for k, v in selector.items() if _known(str(k))}
    if not known:
        return None
    found = {
        node.name
        for node in nodes
        if all(_labels(node).get(k) == v for k, v in known.items())
    }
    return found or None


def placement(env: Any, nodes: Sequence[Any]) -> tuple[str, ...] | None:
    """0.68.0: the declared ``nodes`` the pods of ``env`` can be placed on
    (sorted names), or ``None`` for every node (or when it cannot be told).

    The environment's ``on_nodes`` places every workload but a DaemonSet
    (see :func:`piceli.envs.isolation.place`). Without it, each workload's
    node selector (its own over the app's ``pod_defaults``) decides; a
    workload without one of the known labels (``kubernetes.io/arch``,
    ``kubernetes.io/hostname``, ``kubernetes.io/os``, a Piceli role label),
    an override that sets a ``nodeSelector``, or components added with
    ``app.add`` make it every node.
    """
    from piceli.app.kinds import DaemonSet
    from piceli.app.model import Workload

    if not nodes or getattr(env, "clusters", None):
        return None
    placed: set[str] | None = None
    on_nodes = getattr(env, "on_nodes", None)
    if on_nodes is not None:
        placed = _matching(nodes, on_nodes)
        if placed is None:
            return None
    app: Any = getattr(getattr(env, "pipeline", None), "app", None)
    objects = getattr(app, "objects", None)
    if app is None or objects is None:
        return None if placed is None else tuple(sorted(placed))
    workloads = [item for item in objects if isinstance(item, Workload)]
    if placed is None and (getattr(app, "_extra", None) or not workloads):
        return None
    patched = {
        name
        for _, name, patch in getattr(app, "_overrides", None) or ()
        if "nodeSelector" in repr(patch)
    }
    found = set(placed or ())
    for workload in workloads:
        if placed is not None and not isinstance(workload, DaemonSet):
            continue
        if workload.name in patched:
            return None
        matched = _matching(nodes, workload.node_labels(app.pod_defaults))
        if matched is None:
            return None
        found |= matched
    return tuple(sorted(found)) or None


def build_platforms(
    enabled: Sequence[str],
    nodes: Sequence[Any],
    placed: Sequence[str] | None,
    *,
    every_node: bool = False,
    declared: Sequence[str] = (),
) -> tuple[str, ...]:
    """0.68.0: the ``enabled`` platforms (in their order) of the ``nodes``
    the pods can be ``placed`` on (``None``: every node).

    ``every_node`` (a delivery into the nodes, which declares them all)
    narrows to the declared nodes' platforms also when ``placed`` is
    ``None``; else an unknown placement keeps every enabled platform (a
    node the composition does not declare may run the pods). No match
    keeps every enabled platform too: the delivery refuses what is missing.

    0.74.0: ``declared``, the spec's ``build.platforms``, wins with a
    registry delivery: every declared platform is built, also those no
    node runs, and pushed as one OCI index (a release copies it by digest).
    A platform the nodes need that the spec does not declare is kept after
    them, so the build refuses it (``node-platform-mismatch``) as before.
    With a delivery into the nodes (``every_node``) nothing would keep the
    other platforms: the 0.68.0 rule stays.
    """
    needed = {
        f"linux/{node.arch}" for node in nodes if placed is None or node.name in placed
    }
    if declared and not every_node:
        return tuple(dict.fromkeys((*declared, *sorted(needed))))
    if not nodes or (placed is None and not every_node):
        return tuple(enabled)
    return tuple(item for item in enabled if item in needed) or tuple(enabled)


def used_images(pipeline: Any) -> set[str] | None:
    """0.125.0: the build images that the pipeline's app or checks name
    anywhere, or ``None`` when that cannot be told (then all are needed)."""
    import json

    from piceli.pipeline.compose import preview_context, render_app
    from piceli.pipeline.model import handle_images

    try:
        app = render_app(pipeline, preview_context(pipeline))
        read = [
            resource.manifest
            for component in app.components
            for resource in component.resources
        ]
        checks = [repr(vars(check)) for check in pipeline.checks]
    except Exception:
        return None
    return handle_images(json.dumps([read, checks], default=repr))


def inputs_for(build: Any, roots: Mapping[str, Path]) -> Any:
    """The ``InputsSpec`` that maps each context source to its checkout."""
    from piceli.artifacts.source_identity import InputsSpec, SourceSpec

    names = sorted({c.source for c in build.contexts if c.source is not None})
    if not names:
        return None
    missing = [name for name in names if name not in roots]
    if missing:
        raise _invalid(f"no checkout of source {missing[0]!r}")
    return InputsSpec(
        tuple(SourceSpec(name, str(roots[name])) for name in names),
        roots={name: roots[name] for name in names},
    )


def platform_marker(platform: str, images: Mapping[str, Mapping[str, Any]]) -> str:
    """0.114.0: the ``PICELI-PLATFORM-BUILT`` line of one built and
    delivered platform (:func:`run_spec_build`), without its line end."""
    import json

    body = {
        "platform": platform,
        "images": {name: dict(item) for name, item in sorted(images.items())},
    }
    return PLATFORM_MARKER + json.dumps(body, sort_keys=True, separators=(",", ":"))


def read_platform_marker(text: str) -> tuple[str, dict[str, dict[str, Any]]] | None:
    """0.114.0: ``(platform, {image: delivery})`` of a ``PICELI-PLATFORM-BUILT``
    line, else ``None`` (another line, or one that does not parse)."""
    import json

    if not text.startswith(PLATFORM_MARKER):
        return None
    try:
        body = json.loads(text[len(PLATFORM_MARKER) :])
    except ValueError:
        return None
    if not isinstance(body, dict) or not isinstance(body.get("platform"), str):
        return None
    images = body.get("images")
    if not isinstance(images, dict) or not all(
        isinstance(item, dict) for item in images.values()
    ):
        return None
    return body["platform"], {str(k): dict(v) for k, v in images.items()}


def _iso_ms(seconds: float) -> str:
    """0.142.0: an ISO 8601 UTC time with milliseconds."""
    from datetime import UTC, datetime

    found = datetime.fromtimestamp(seconds, UTC).isoformat(timespec="milliseconds")
    return found.replace("+00:00", "Z")


def run_spec_build(
    request: SpecBuildRequest,
    roots: Mapping[str, Path],
    *,
    platforms: Sequence[str],
    cache: Path,
    out: Path,
    deliver: Any,
    say: Any = lambda _: None,
    index: Any = None,
    parallel: int = 1,
    early_platforms: bool = False,
) -> dict[str, Any]:
    """Build ``request``'s spec from checkouts (``roots``) and push its changed images.

    With several ``platforms`` and ``index(repository, {platform: digest})``
    (0.21.0), each image also gets one OCI index over its platforms: its
    ``pull_ref`` and ``manifest_digest`` are the index's (what deploys, on
    every node's architecture) and ``platforms`` maps each platform to its
    manifest.

    ``deliver(image, archive, image_id, repository)`` pushes one image and
    returns its delivery receipt. Returns ``{"images": {name: {"pull_ref",
    "manifest_digest", "key", "platform", "timings"}}, "commands": [...]}``
    for the first platform. ``timings`` (0.17.0): ``commands_seconds`` (the
    spec's commands, shared by every image), ``assemble_seconds`` and
    ``push_seconds``; ``commands``: each command's ``index``, ``tool``,
    ``seconds`` and ``state``. ``build.shared_commands`` (0.23) run once,
    with the first platform; their steps are ``shared_commands`` (same keys)
    and their time counts in the first platform's ``commands_seconds``.
    ``steps`` (0.75.0): every platform's steps as a host build's receipt
    lists them (``platform``, ``kind``, ``tool``, ``state``, ``exit_code``,
    ``seconds``). A failed build's error carries the steps that ran in its
    ``steps``.

    ``parallel`` (0.114.0, ``build job-run --parallel``, given by the build
    host from its free slots): build up to that many platforms at once
    (:func:`piceli.artifacts.multi_platform.run_together`; the first platform
    still runs the shared commands, the others wait for them). Delivery and
    the result stay in the order of ``platforms``, after every platform is
    built; the first failure stops the others and is raised. Default 1: one
    platform after another, each delivered before the next is built.

    ``early_platforms`` (0.114.0, ``build job-run --early-platforms``): once
    a platform's images are built and delivered, print one line
    ``PICELI-PLATFORM-BUILT {"platform", "images": {name: ...}}`` to
    stdout, each image's delivery as the receipt's ``archives`` name it
    (``archive``, ``platform``, ``repository``, ``image_id``, ``digest``;
    a pushing build: ``pull_ref`` and ``manifest_digest``). A build host
    pushes that platform at once. With ``parallel``, the first platform is
    delivered as soon as it is built, not after the others; the result is
    the same.
    """
    import contextlib
    import time

    from piceli.artifacts.build_spec import BuildSpecError
    from piceli.artifacts.host_build import HostBuildGrant, HostBuildSpec
    from piceli.artifacts.multi_platform import PlatformGroup, run_together
    from piceli.artifacts.node_facts import NodeFacts
    from piceli.infra.builders import _pinned

    root = roots[request.repo]
    path = root.joinpath(*PurePosixPath(request.spec).parts)
    results: dict[str, Any] = {}
    per_platform: dict[str, dict[str, str]] = {}
    commands: list[dict[str, Any]] = []
    shared: list[dict[str, Any]] = []
    installed: dict[str, str] = {}
    ran_steps: list[dict[str, Any]] = []
    declared = NodeFacts.from_dict(request.facts) if request.facts else None
    build_start = time.time()  # 0.78.0: every step's start_seconds counts from it
    from piceli.dev.measure import host_load

    load = {"start": host_load()}  # 0.143.0: the machine, before and after
    #: 0.114.0: each platform's steps once built (a failure lists them).
    built_steps: dict[str, list[dict[str, Any]]] = {}

    def build(
        position: int, group: PlatformGroup | None
    ) -> tuple[Path, dict[str, Any]]:
        platform = platforms[position]
        facts = (
            declared
            if declared is not None and declared.platform == platform
            else NodeFacts.for_platform(platform)
        )
        try:
            # 0.68.0: only the images asked for, and only their commands.
            spec = HostBuildSpec.from_toml(path).for_images(request.images)
            inputs = inputs_for(spec, roots)
            spec = spec.for_node(facts).with_cache_dir(cache)
            plan = spec.plan(inputs)
            grant = HostBuildGrant(plan.plan_hash, time.time() + 7200)
            directory = out / platform.replace("/", "-") / spec.name
            (say if group is None else group.locked(say))(
                f"[build] {spec.name} for {platform}"
            )
            # 0.114.0: platforms at once share one group.
            together: dict[str, Any] = {} if group is None else {"together": group}
            receipt = spec.run(
                grant,
                directory,
                inputs=inputs,
                progress=say,
                # The shared commands run with the first platform only.
                shared=position == 0,
                build_start=build_start,
                **together,
            ).to_dict()
        except BuildSpecError as error:
            from piceli.infra.builders import build_failed, refusal_detail

            if group is not None and group.stop.is_set() and error.code == "cancelled":
                raise  # 0.114.0: stopped by another platform's failure
            # 0.26.3: a context error names the context and its path (in the
            # Job: /work/src/<source>/...); the code alone said too little.
            # 0.79.0: a source refusal names the source and the failed check.
            detail = refusal_detail(error)
            failed = build_failed(
                f"build {request.spec}: host build failed ({error.code}){detail}",
                error,
            )
            # 0.75.0: the steps that ran, the failing one last (0.114.0:
            # those of the platforms built, in the order of `platforms`).
            failed.steps_started_at = _iso_ms(build_start)  # type: ignore[attr-defined]
            failed.host_load = {**load, "end": host_load()}  # type: ignore[attr-defined]
            failed.steps = [  # type: ignore[attr-defined]
                *(
                    dict(item)
                    for name in platforms
                    for item in built_steps.get(name, ())
                ),
                *(dict(item) for item in error.steps if isinstance(item, dict)),
            ]
            raise failed from None
        built_steps[platform] = [
            item for item in receipt.get("steps") or () if isinstance(item, dict)
        ]
        return directory, receipt

    def take(
        platform: str,
        directory: Path,
        receipt: dict[str, Any],
        group: PlatformGroup | None = None,
    ) -> None:
        nonlocal commands, shared
        #: 0.114.0: what the marker names, each image's delivery.
        marked: dict[str, dict[str, Any]] = {}
        if receipt.get("toolchains"):  # 0.22: the versions, for provenance
            from piceli.dev.toolchains import versions

            installed.update(versions(receipt["toolchains"]))
        steps = [item for item in receipt.get("steps") or () if isinstance(item, dict)]
        ran_steps.extend(dict(item) for item in steps)
        ran: list[dict[str, Any]] = [
            {
                "index": int(str(item["kind"]).partition("-")[2]),
                "tool": str(item.get("tool")),
                "seconds": float(item.get("seconds") or 0),
                "state": str(item.get("state")),
            }
            for item in steps
            if str(item.get("kind")).startswith("command-")
        ]
        ran_shared: list[dict[str, Any]] = [
            {
                "index": int(str(item["kind"]).partition("-")[2]),
                "tool": str(item.get("tool")),
                "seconds": float(item.get("seconds") or 0),
                "state": str(item.get("state")),
            }
            for item in steps
            if str(item.get("kind")).startswith("shared-")
        ]
        if not shared:
            shared = ran_shared
        assembled = {
            str(item["kind"])[len("image-") :]: float(item.get("seconds") or 0)
            for item in steps
            if str(item.get("kind")).startswith("image-")
        }
        if not commands:
            commands = ran
        for name, wanted in sorted(request.images.items()):
            entry = receipt["outputs"]["images"].get(name)
            if entry is None:
                raise CompositionError(
                    "component-build-failed", f"the build made no image {name!r}"
                )
            began = time.monotonic()
            delivered = deliver(
                name,
                (directory / entry["archive"]).absolute(),
                entry["image_id"],
                wanted["repository"],
            )
            image = _pinned(delivered, name)
            archived = delivered.get("archived")
            marked[name] = (
                dict(archived)
                if isinstance(archived, Mapping)
                else {
                    "pull_ref": image.pull_ref,
                    "manifest_digest": image.manifest_digest,
                }
            )
            per_platform.setdefault(name, {})[platform] = image.manifest_digest
            results.setdefault(
                name,
                {
                    **image.to_dict(),
                    "platform": platform,
                    "key": wanted["key"],
                    "timings": {
                        "commands_seconds": round(
                            sum(float(item["seconds"]) for item in (*ran_shared, *ran)),
                            3,
                        ),
                        "assemble_seconds": assembled.get(name, 0.0),
                        "push_seconds": round(time.monotonic() - began, 3),
                    },
                },
            )
        if early_platforms:
            # One whole line; beside another platform, under its output lock.
            lock: Any = group.output if group is not None else contextlib.nullcontext()
            with lock:
                sys.stdout.write("\n" + platform_marker(platform, marked) + "\n")
                sys.stdout.flush()

    #: 0.114.0: positions already delivered while the others still build.
    taken: set[int] = set()

    def build_early(
        position: int, group: PlatformGroup | None
    ) -> tuple[Path, dict[str, Any]]:
        """A platform's build; with ``early_platforms``, the first platform
        is delivered (and its marker printed) as soon as it is built."""
        directory, receipt = build(position, group)
        if early_platforms and position == 0:
            take(platforms[0], directory, receipt, group)
            taken.add(position)
        return directory, receipt

    if parallel <= 1 or len(platforms) <= 1:
        # One platform after another, each delivered before the next builds.
        for position, platform in enumerate(platforms):
            take(platform, *build(position, None))
    else:
        # 0.114.0: built at once, then delivered in the order of `platforms`
        # (with `early_platforms`, the first one at once, see build_early).
        built_all = run_together(len(platforms), build_early, parallel=parallel)
        for position, (platform, (directory, receipt)) in enumerate(
            zip(platforms, built_all, strict=True)
        ):
            if position not in taken:
                take(platform, directory, receipt)
    if index is not None and len(platforms) > 1:
        for name, entry in results.items():
            digests = per_platform[name]
            found = index(request.images[name]["repository"], digests)
            base = str(entry["pull_ref"]).split("@", 1)[0]
            entry.update(
                pull_ref=f"{base}@{found}",
                manifest_digest=found,
                platform=None,
                platforms=dict(sorted(digests.items())),
            )
    built: dict[str, Any] = {
        "images": results,
        "commands": commands,
        "steps": ran_steps,
        # 0.142.0: what each step's ``start_seconds`` counts from.
        "steps_started_at": _iso_ms(build_start),
        "host_load": {**load, "end": host_load()},
    }
    if shared:
        built["shared_commands"] = shared
    if installed:
        built["toolchains"] = dict(sorted(installed.items()))
    return built


# ---------------------------------------------------------------- render


def mirror_list(composition: Composition, pipeline: Any) -> tuple[str, ...]:
    """Third-party images of the environment: the cluster registry's and the pipeline's."""
    from piceli.pipeline.model import NodeLoopbackRegistry, Registry

    found = list(getattr(composition.registry, "mirror", ()) or ())
    deliver = getattr(pipeline, "deliver", None)
    if isinstance(deliver, NodeLoopbackRegistry | Registry):
        found += list(deliver.mirror)
    return tuple(dict.fromkeys(found))


def delivery(composition: Composition, pipeline: Any, registry: Any = None) -> Any:
    """The in-cluster registry as the pipeline's delivery (its repository, every mirror).

    ``registry``: another cluster's registry (0.15), else the composition's.
    """
    registry = registry or composition.registry
    return dataclasses.replace(
        registry,
        repository=registry.repository or composition.name,
        # The home registry's mirrors: they are the copies the controller has.
        mirror=mirror_list(composition, pipeline),
    )


def env_config_of(composition: Composition, env: EnvItem) -> Any:
    """The ``EnvConfig`` holding exactly ``env`` (its stack, nodes and quota)."""
    from piceli.envs.model import BranchEnvironments, EnvConfig, Environment

    # 0.19.1: the environment's Access, else its cluster's (0.19.0 lost both
    # here, so a GitOps deploy rendered no tailnet companion).
    cluster_access = getattr(getattr(env, "cluster", None), "access", None)
    if isinstance(env, BranchEnvironments):
        config = dataclasses.replace(env.env_config(), branch_stack=env.stack)
        if config.branch_access is None and cluster_access is not None:
            config = dataclasses.replace(config, branch_access=cluster_access)
        return config
    single = Environment(
        env.name,
        namespace=env.namespace,
        stack=env.stack,
        on_nodes=env.on_nodes,
        replicas=env.replicas,
        quota=env.quota,
        auto_approve=env.auto_approve,
        access=env.access or cluster_access,
    )
    prefix = (composition.name + "-")[:39].rstrip("-") + "-"
    if not prefix[0].isalpha():
        prefix = "env-" + prefix
    return EnvConfig(
        prefix=prefix[:40],
        main_branch=env.name,
        branches=(env.name,),
        environments=[single],
    )


def environment_pipeline(
    composition: Composition,
    env: EnvItem,
    *,
    kubeconfig: Path,
    context: str,
    state_dir: Path,
    transport: str = "https",
    home: bool = True,
) -> Any:
    """The pipeline that deploys ``env``: the declared one, in the controller's hands.

    ``home=False`` (0.15): ``env`` runs on another cluster than the
    controller's; the declared cluster UID and node aliases (the home
    cluster's) are not pinned there, and the delivery is that cluster's
    registry.

    The app, checks, rollback, restore points and approval policy are the
    pipeline's; the target is the controller's kubeconfig and the
    environment's namespace (the declared cluster UID and node aliases stay),
    the delivery is the in-cluster registry (``env_up`` is given the built
    images by digest), and ``envs`` is this one environment.

    :raises CompositionError: ``composition-invalid`` for a pipeline with one
        target per app environment (select one: ``pipeline.for_environment``).
    """
    from piceli.approval_policy import ApprovalPolicy
    from piceli.envs.model import Environment
    from piceli.pipeline.model import Target

    pipeline = env.pipeline
    if pipeline.needs_environment:
        raise _invalid(
            f"environment {env.name!r}: its pipeline has one target per app "
            "environment; pass pipeline.for_environment(NAME)"
        )
    declared = pipeline.target
    namespace = env.namespace if isinstance(env, Environment) else env.prefix + "main"
    derived = copy.copy(pipeline)
    derived._target = Target(
        kubeconfig,
        context=context,
        namespace=namespace,
        cluster_uid=declared.cluster_uid if home else None,
        nodes=declared.nodes if home else None,
        transport=transport,
        request_seconds=declared.request_seconds,
    )
    derived.state_dir = state_dir / env.name
    derived.deliver = delivery(
        composition,
        pipeline,
        None if home else getattr(env.cluster, "registry", None),
    )
    derived.envs = env_config_of(composition, env)
    if derived.auto_approve is None and env.auto_approve:
        derived.auto_approve = ApprovalPolicy()
    policy = getattr(env, "restore_points", None)
    if policy is not None:
        derived.restore_points = environment_restore_points(
            policy, pipeline, f"environment {env.name!r}"
        )
    return derived


def environment_restore_points(policy: Any, pipeline: Any, what: str) -> Any:
    """The ``RestorePoints`` (or ``None``) an environment's policy gives.

    ``"off"``: none; ``"touched"`` / ``"all"``: the pipeline's settings (or
    the defaults) with that ``include``; a ``RestorePoints``: as given.

    :raises CompositionError: ``composition-invalid`` for ``"off"`` when the
        app grows or moves a claim (only the backup stage does that).
    """
    from piceli.restore.model import RestorePoints

    if isinstance(policy, RestorePoints):
        return policy
    if policy == "off":
        growth = getattr(pipeline.app, "claim_growth", None)
        if callable(growth) and growth():
            raise _invalid(
                f'{what}: restore_points="off", but the app grows or moves a '
                "claim, which only the deploy's backup stage does"
            )
        return None
    declared = pipeline.restore_points or RestorePoints()
    return declared.model_copy(update={"include": policy})


def mirror_target(
    composition: Composition, pipeline: Any, reference: str, registry: Any = None
) -> str:
    """The in-cluster repository a third-party image is copied to."""
    from piceli.pipeline.compose import mirror_repository

    holder = copy.copy(pipeline)
    holder.deliver = delivery(composition, pipeline, registry)
    return mirror_repository(holder, reference)


def key_of(reference: str) -> str:
    """A cache key for a mirrored reference."""
    return "sha256:" + hashlib.sha256(reference.encode()).hexdigest()
