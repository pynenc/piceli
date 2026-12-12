"""Builds without a container VM: host toolchain, shared target dir, OCI layers.

A ``host-build.toml`` (revision ``piceli.host-build.v1``) declares the same
named contexts as a ``build.toml``, the host tools a build may run (``cargo``,
``cargo-zigbuild``, ``zig`` …), the commands, and the images to assemble from
their outputs. Nothing runs in a container, so on macOS no Docker Desktop VM
is needed:

* Contexts are staged, exactly their declared files with content-derived
  mtimes, into ``<cache>/stage/<name>`` (the same path every build, so the
  compiler's incremental state stays valid).
* Commands run on the host with a minimal environment: ``PATH`` holds only
  the directories of the declared tools (each pinned by sha256 in the plan)
  and the system default; ``CARGO_TARGET_DIR`` is ``<cache>/target/<arch>-<page size>``, shared
  by every host build of that architecture and page size that uses the same cache directory.
* Each image is a digest-pinned base pulled over OCI Distribution plus one
  deterministic layer per declared file mapping
  (:mod:`piceli.artifacts.oci_layers`), written as an OCI image-layout tar
  that delivery pushes by digest, skipping blobs the registry has.

The build compiles for one node. Its facts (:class:`~piceli.artifacts.node_facts.NodeFacts`:
platform, page size) are read at plan time; commands, ``env`` and image file
paths may use ``{platform}``, ``{arch}``, ``{rust_arch}``, ``{page_size}``
and ``{page_size_log2}``, and the plan hash covers the substituted values.

``build.shared_commands`` (0.23) are commands whose result is the same for
every platform (a ``wasm32`` browser bundle, generated assets). They use no
placeholder, run before ``build.commands`` with their own target directory,
``<cache>/target/shared`` (``$CARGO_TARGET_DIR`` for them,
``$PICELI_SHARED_TARGET_DIR`` for every command), and an image copies their
outputs with ``shared_files``. A multi-platform build runs them once, with its
first platform (:mod:`piceli.artifacts.multi_platform`).

``build.shared_commands_alongside = true`` (0.78.0, opt-in) starts them at
the same time as the platform's commands instead of before them
(:mod:`piceli.artifacts.host_execution`): an image is assembled once its
platform's commands and the shared commands it needs have finished. A
platform command must then not read the shared outputs.

A command for some images only (0.68.0): an entry of ``build.commands`` or
``build.shared_commands`` may be ``{ run = [...], images = ["web"] }``. A
build of some images (`HostBuildSpec.for_images`, what a pipeline build of
the changed images asks) runs it only when it makes one of those images, and
assembles only those images. A plain argv list runs in every build.

``[output] symbols = "<dir>"`` (0.100.0) names a directory under the target
directory (placeholders allowed; ``$CARGO_TARGET_DIR/`` in front is accepted)
whose ELF files with a GNU build id the build copies to ``symbols/<id>.debug``
for the build host to keep (:mod:`piceli.artifacts.symbol_store`).

Build once, promote (0.103.0): a command table may declare ``reuse =
"<name>"`` with ``reads``, ``reuse_command``, ``reuse_profile``,
``reuse_into`` and (when the build has more than one context)
``reads_context`` (:class:`CommandReuse`). At run time the step computes the
key of the named output over the staged context's files under ``reads``
(:mod:`piceli.dev.outputs`, the formula of ``piceli dev run --publish``) and,
when a development run on the build host stored it, copies it into
``reuse_into`` instead of running the command
(:mod:`piceli.artifacts.host_execution`). ``reuse`` without the other keys is
refused (``invalid-spec``); the spec digest and the plan hash cover them.
0.105.0: ``reads`` entries may be ``"CONTEXT:PATH"`` (an unknown context is
``reuse-reads-unknown``), ``reuse_env`` and ``reuse_toolchain`` put the run's
``--env`` and its toolchain version in the key, and a reused directory
replaces ``reuse_into`` whole.

* `HostBuildSpec.from_toml` parses and validates; nothing runs.
* `HostBuildSpec.plan` scans the contexts and pins the tools (hashes them). It
  starts no process and contacts nothing.
* `HostBuildSpec.run` needs a `HostBuildGrant` for the exact plan hash.

Importing this module runs nothing.
"""

from __future__ import annotations

import dataclasses
import fcntl
import os
import re
import shutil
import threading
import time
import tomllib
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, Any, ClassVar

from piceli.artifacts.build_context import (
    BuildContextError,
    ContextManifest,
    ContextSelection,
)
from piceli.artifacts.build_spec import (
    _ENV_KEY,
    _ENV_VALUE,
    _NAME,
    _REPOSITORY,
    _USER,
    BUILD_RECEIPT_REVISION,
    MAX_SPEC_BYTES,
    BuildReceipt,
    BuildSpecError,
    ContextSpec,
    PinnedImage,
    Runner,
    _abs_path,
    _argv,
    _BuildLog,
    _changed_sources,
    _context_label,
    _default_runner,
    _fail,
    _keys,
    _match,
    _now,
    _rel_path,
    parse_labels,
    source_refusal,
)
from piceli.artifacts.host_collector import CollectorSpec
from piceli.artifacts.host_toolchains import GO_ENV, RUST_ENV
from piceli.artifacts.host_toolchains import parse as parse_toolchains
from piceli.artifacts.host_toolchains import resolve as resolve_toolchains
from piceli.artifacts.node_facts import PLACEHOLDERS, NodeFacts
from piceli.artifacts.plan import canonical, digest
from piceli.artifacts.process import ToolPin
from piceli.artifacts.source_identity import (
    InputsLock,
    InputsSpec,
    SourceIdentityError,
    open_sources,
)
from piceli.maintenance import heavy

if TYPE_CHECKING:
    from piceli.artifacts.multi_platform import PlatformGroup

HOST_BUILD_REVISION = "piceli.host-build.v1"
#: The platforms a host build can target.
HOST_PLATFORMS = frozenset({"linux/amd64", "linux/arm64"})
HOST_PREVIEW_REVISION = "piceli.host-build-preview.v1"
DEFAULT_TIMEOUT = 1800.0
_TOOL = re.compile(r"[A-Za-z0-9][A-Za-z0-9._+-]{0,63}")
_PLACEHOLDER = re.compile(r"\{(" + "|".join(PLACEHOLDERS) + r")\}")
#: 0.37: ``{source_rev:<context>}`` in a ``build.env`` value, the full commit
#: of the source the named context reads; substituted when the build runs,
#: after the plan hash, so a new commit alone does not change the plan.
SOURCE_REV = re.compile(r"\{source_rev:([^{}]*)\}")
_DIR_SPEC = re.compile(r"([0-9]{1,10}):([0-9]{1,10}):(0?[0-7]{3,4})")
#: Variables passed from the caller's environment when set: locators only.
_PASSTHROUGH = (
    "HOME",
    "USER",
    "TMPDIR",
    "CARGO_HOME",
    "RUSTUP_HOME",
    "RUSTUP_TOOLCHAIN",
    "SSL_CERT_FILE",
    "NIX_SSL_CERT_FILE",
)
#: The shared commands' target directory, for every command (0.23).
SHARED_TARGET_ENV = "PICELI_SHARED_TARGET_DIR"
#: Set by Piceli; a build's ``env`` cannot override them.
_RESERVED = frozenset(
    {"PATH", "CARGO_TARGET_DIR", "SOURCE_DATE_EPOCH", SHARED_TARGET_ENV}
)


def _template(
    value: str,
    what: str,
    check: Callable[[Any, str], Any],
    *,
    source_rev: bool = False,
) -> str:
    """Validate ``value`` with placeholders standing in for plain text;
    ``source_rev`` also allows ``{source_rev:<context>}``."""
    rendered = _PLACEHOLDER.sub("x", value)
    if source_rev:
        rendered = SOURCE_REV.sub("x", rendered)
    if "{" in rendered or "}" in rendered:
        allowed = [*PLACEHOLDERS, *(["source_rev:<context>"] if source_rev else [])]
        raise _fail(f"{what}: only {{{'}, {'.join(allowed)}}} may be in braces")
    check(rendered, what)
    return value


def uses_placeholder(value: str) -> str | None:
    """The first ``{placeholder}`` in ``value``, else ``None``."""
    match = _PLACEHOLDER.search(value)
    return match.group(0) if match else None


def substitute(value: str, facts: NodeFacts) -> str:
    values = facts.placeholders()
    return _PLACEHOLDER.sub(lambda match: values[match.group(1)], value)


def substitute_source_revs(value: str, revs: Mapping[str, str]) -> str:
    """``value`` with each ``{source_rev:<context>}`` replaced by ``revs``."""
    return SOURCE_REV.sub(lambda match: revs[match.group(1)], value)


def default_cache_dir() -> Path:
    """``$XDG_CACHE_HOME/piceli/host-build`` (``~/.cache/…`` without it)."""
    root = os.environ.get("XDG_CACHE_HOME") or str(Path.home() / ".cache")
    return Path(root) / "piceli" / "host-build"


@dataclass(frozen=True)
class OwnedDir:
    path: str
    uid: int
    gid: int
    mode: int


@dataclass(frozen=True)
class HostImage:
    """One image: a pinned base (or scratch) plus one layer per file mapping."""

    name: str
    repository: str
    base: PinnedImage | None = None
    files: tuple[tuple[str, str], ...] = ()
    target_files: tuple[tuple[str, str], ...] = ()
    dirs: tuple[OwnedDir, ...] = ()
    entrypoint: tuple[str, ...] | None = None
    cmd: tuple[str, ...] | None = None
    user: str | None = None
    workdir: str | None = None
    env: tuple[tuple[str, str], ...] = ()
    #: The contexts this image reads (``contexts = [...]``; ``None``: all).
    #: Only a composition controller uses it: the image's change key.
    contexts: tuple[str, ...] | None = None
    #: 0.23: files of the shared target directory (``build.shared_commands``).
    shared_files: tuple[tuple[str, str], ...] = ()
    #: 0.31.0: image config labels (``labels = {...}``), such as the OCI
    #: ``org.opencontainers.image.licenses`` a registry shows.
    labels: tuple[tuple[str, str], ...] = ()
    #: 0.94.0: an OpenTelemetry Collector built with OCB
    #: (:mod:`piceli.artifacts.host_collector`).
    collector: CollectorSpec | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "repository": self.repository,
            "base": self.base.to_dict() if self.base else None,
            "files": [list(item) for item in self.files],
            "target_files": [list(item) for item in self.target_files],
            "dirs": [dataclasses.asdict(item) for item in self.dirs],
            "entrypoint": list(self.entrypoint) if self.entrypoint else None,
            "cmd": list(self.cmd) if self.cmd else None,
            "user": self.user,
            "workdir": self.workdir,
            "env": dict(self.env),
            # Only when declared: every other spec's digest is unchanged.
            **({"contexts": list(self.contexts)} if self.contexts is not None else {}),
            **(
                {"shared_files": [list(item) for item in self.shared_files]}
                if self.shared_files
                else {}
            ),
            **({"labels": dict(self.labels)} if self.labels else {}),
            # 0.94.0: only when declared, so every other digest is unchanged.
            **({"collector": self.collector.to_dict()} if self.collector else {}),
        }

    def reads(self, contexts: tuple[str, ...]) -> tuple[str, ...]:
        """The context names this image reads, of ``contexts`` (all by default)."""
        if self.contexts is None:
            return contexts
        return tuple(name for name in contexts if name in self.contexts)


@dataclass(frozen=True)
class DerivedImage:
    """0.89.0: an image made from another image of the spec plus one layer.

    ``from`` names a built ``[[output.image]]`` of the same spec; ``files``
    maps stage paths (``<context>/<path>``) to image paths. No command runs
    for it and nothing is compiled: the files are appended to the base image
    as one layer (:mod:`piceli.artifacts.derived_image`). Its change key is
    the base image's key plus the files of its own ``contexts``.
    """

    name: str
    repository: str
    base: str
    files: tuple[tuple[str, str], ...]
    contexts: tuple[str, ...] | None = None
    labels: tuple[tuple[str, str], ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "repository": self.repository,
            "from": self.base,
            "files": [list(item) for item in self.files],
            **({"contexts": list(self.contexts)} if self.contexts is not None else {}),
            **({"labels": dict(self.labels)} if self.labels else {}),
        }

    def reads(self, contexts: tuple[str, ...]) -> tuple[str, ...]:
        """The context names this image reads, of ``contexts`` (all by default)."""
        if self.contexts is None:
            return contexts
        return tuple(name for name in contexts if name in self.contexts)


#: The keys a derived ``[[output.image]]`` takes (0.89.0).
DERIVED_KEYS = frozenset({"name", "repository", "from", "files", "contexts", "labels"})


@dataclass(frozen=True)
class HostFileOutput:
    """0.39: plain files of the build, written to ``files/<name>/<file name>``.

    ``target_files`` maps a path under the target directory (as an image's
    ``target_files`` does) to the file's name in the output: one path
    segment, which may use a placeholder (``app-cli-{arch}``) so the files of
    several platforms keep different names.
    """

    name: str
    target_files: tuple[tuple[str, str], ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "target_files": [list(item) for item in self.target_files],
        }


#: 0.103.0: the keys of a command table that reuses a stored output.
REUSE_KEYS = frozenset(
    {
        "reuse",
        "reads",
        "reads_context",
        "reuse_command",
        "reuse_profile",
        "reuse_into",
        "reuse_env",
        "reuse_toolchain",
    }
)
_PROFILE = re.compile(r"[a-z0-9](?:[-a-z0-9]{0,61}[a-z0-9])?")
_TARGET_PREFIX = "$CARGO_TARGET_DIR"


@dataclass(frozen=True)
class CommandReuse:
    """0.103.0: a command whose output a development run may have stored
    (``piceli dev run --publish NAME=PATH --reads ...``): ``name``, the
    ``reads`` paths of ``context`` (``None``: the build's only context)
    that make its key with ``command`` (the run's argv) and ``profile``,
    and ``into``, where the stored output is copied (relative to the
    build's working directory, or under ``$CARGO_TARGET_DIR``)."""

    name: str
    reads: tuple[str, ...]
    command: tuple[str, ...]
    profile: str
    into: str
    context: str | None = None
    #: 0.105.0: the run's ``--env`` variables that are part of the key.
    env: tuple[tuple[str, str], ...] = ()
    #: 0.105.0: the command whose output is the toolchain version in the key
    #: (the run's profile ``toolchain`` probe, with ``--key-toolchain``).
    toolchain: tuple[str, ...] | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "reuse": self.name,
            "reads": list(self.reads),
            **({"reads_context": self.context} if self.context is not None else {}),
            "reuse_command": list(self.command),
            "reuse_profile": self.profile,
            "reuse_into": self.into,
            # 0.105.0: only when set, so earlier specs keep their hashes.
            **({"reuse_env": dict(self.env)} if self.env else {}),
            **(
                {"reuse_toolchain": list(self.toolchain)}
                if self.toolchain is not None
                else {}
            ),
        }


def _reuse_into(value: str, what: str) -> None:
    """``reuse_into``: a relative path, or ``$CARGO_TARGET_DIR[/path]``."""
    if value == _TARGET_PREFIX:
        return
    if value.startswith(_TARGET_PREFIX + "/"):
        value = value[len(_TARGET_PREFIX) + 1 :]
    _rel_path(value, what)


def _reuse(item: Mapping[str, Any], what: str) -> CommandReuse | None:
    """0.103.0: a command table's reuse keys (``None`` without ``reuse``)."""
    from piceli.dev import outputs

    given = REUSE_KEYS & set(item)
    if not given:
        return None
    if "reuse" not in given:
        raise _fail(f"{what}: {sorted(given)[0]} needs reuse")
    missing = sorted({"reads", "reuse_command", "reuse_profile", "reuse_into"} - given)
    if missing:
        raise _fail(
            f"{what}: reuse needs reads, reuse_command, reuse_profile and "
            f"reuse_into ({', '.join(missing)} missing)"
        )
    name = _match(_NAME, item["reuse"], f"{what} reuse name")
    reads = item["reads"]
    if not isinstance(reads, list) or not 0 < len(reads) <= 64:
        raise _fail(f"{what}: reads must list 1-64 paths")
    if not all(isinstance(value, str) for value in reads):
        raise _fail(f"{what}: reads must list paths")
    context = item.get("reads_context")
    if context is not None:
        _match(_NAME, context, f"{what} reads_context")
    try:
        # 0.105.0: "CONTEXT:PATH" reads another context; the default
        # context's own paths are listed bare (the key is the same).
        pairs = [outputs.split_read(value, "reads entry") for value in reads]
    except ValueError as error:
        raise _fail(f"{what}: {error}") from None
    pairs = [(None if name == context else name, path) for name, path in pairs]
    if len(set(pairs)) != len(pairs):
        raise _fail(f"{what}: reads lists a path twice")
    normal = tuple(path if name is None else f"{name}:{path}" for name, path in pairs)
    into = item["reuse_into"]
    if not isinstance(into, str):
        raise _fail(f"invalid {what} reuse_into")
    _template(into, f"{what} reuse_into", _reuse_into)
    env = item.get("reuse_env") or {}
    if not isinstance(env, dict) or len(env) > 64:
        raise _fail(f"{what}: reuse_env is a table of at most 64 variables")
    for variable, value in env.items():
        if (
            not isinstance(variable, str)
            or not isinstance(value, str)
            or _ENV_KEY.fullmatch(variable) is None
            or _ENV_VALUE.fullmatch(value) is None
        ):
            raise _fail(f"{what}: reuse_env holds invalid variable names or values")
    toolchain = item.get("reuse_toolchain")
    return CommandReuse(
        name=name,
        reads=tuple(sorted(normal)),
        command=_argv(item["reuse_command"], f"{what} reuse_command"),
        profile=_match(_PROFILE, item["reuse_profile"], f"{what} reuse_profile"),
        into=into,
        context=context,
        env=tuple(sorted(env.items())),
        toolchain=None
        if toolchain is None
        else _argv(toolchain, f"{what} reuse_toolchain"),
    )


@dataclass(frozen=True)
class HostBuildGrant:
    """Authority to run exactly one host build plan on this machine."""

    plan_hash: str
    expires_at: float

    def __post_init__(self) -> None:
        if (
            not isinstance(self.plan_hash, str)
            or re.fullmatch(r"sha256:[a-f0-9]{64}", self.plan_hash) is None
            or type(self.expires_at) not in (int, float)
            or not 0 < self.expires_at < 10_000_000_000
        ):
            raise BuildSpecError("invalid-grant", "invalid build grant")


@dataclass(frozen=True)
class HostBuildSpec:
    name: str
    contexts: tuple[ContextSpec, ...]
    images: tuple[HostImage, ...]
    commands: tuple[tuple[str, ...], ...]
    tools: tuple[str, ...]
    platform: str | None = None
    workdir: str = "."
    env: Mapping[str, str] = field(default_factory=dict)
    source_date_epoch: int = 0
    timeout_seconds: float = DEFAULT_TIMEOUT
    inputs: str | None = None
    base: Path = field(default=Path("."), compare=False, repr=False)
    origin: Path | None = field(default=None, compare=False, repr=False)
    facts: NodeFacts | None = field(default=None, compare=False)
    """The target node's facts (`for_node`); required to plan."""
    declared_platforms: tuple[str, ...] = ()
    """``build.platforms``: the platforms a published image is built for
    (:mod:`piceli.artifacts.multi_platform`); empty keeps one platform."""
    cache_dir: Path | None = field(default=None, compare=False, repr=False)
    """Shared stage, target and blob directory; default `default_cache_dir`."""
    toolchains: tuple[tuple[str, str], ...] = ()
    """``build.toolchains`` (0.22): ``(tool, stage path or version)`` pairs
    (:mod:`piceli.artifacts.host_toolchains`)."""
    shared_commands: tuple[tuple[str, ...], ...] = ()
    """``build.shared_commands`` (0.23): run once for every platform, first."""
    files: tuple[HostFileOutput, ...] = ()
    """``[[output.files]]`` (0.39): plain files, no image needed."""
    command_images: tuple[tuple[str, ...], ...] = ()
    """0.68.0: per ``build.commands`` entry, the images it is for (``()``: every
    build); empty when no command names images."""
    shared_command_images: tuple[tuple[str, ...], ...] = ()
    """0.68.0: the same for ``build.shared_commands``."""
    selected: tuple[str, ...] | None = None
    """0.68.0: the images this build makes (`for_images`); ``None``: all."""
    shared_commands_alongside: bool = False
    """``build.shared_commands_alongside`` (0.78.0): run the shared commands at
    the same time as the platform's commands, not before them."""
    derived: tuple[DerivedImage, ...] = ()
    """0.89.0: images appended from another image of the spec, no build."""
    scan: Any = None
    """0.94.0: the ``[scan]`` table (:class:`piceli.artifacts.scan.ScanPolicy`);
    ``None``: scan with no waivers."""
    symbols: str | None = None
    """0.100.0: ``[output] symbols``, a directory under the target directory
    (may use placeholders) whose ELF files the builder keeps by GNU build id
    (:mod:`piceli.artifacts.symbol_store`)."""
    command_reuse: tuple[CommandReuse | None, ...] = ()
    """0.103.0: per ``build.commands`` entry, the stored output it may reuse;
    empty when no command declares one."""
    shared_command_reuse: tuple[CommandReuse | None, ...] = ()
    """0.103.0: the same for ``build.shared_commands``."""

    builder_kind: ClassVar[str] = "host"
    network: ClassVar[str] = "host"

    def __post_init__(self) -> None:
        _match(_NAME, self.name, "build name")
        if self.platform is not None and self.platform not in HOST_PLATFORMS:
            raise _fail("build.platform must be linux/amd64 or linux/arm64")
        if self.declared_platforms:
            if self.platform is not None:
                raise _fail("declare build.platform or build.platforms, not both")
            if (
                len(set(self.declared_platforms)) != len(self.declared_platforms)
                or not set(self.declared_platforms) <= HOST_PLATFORMS
            ):
                raise _fail(
                    "build.platforms must list linux/amd64 and/or linux/arm64, "
                    "each once"
                )
        if not self.images and not self.files and self.symbols is None:
            raise _fail(
                "declare at least one [[output.image]], [[output.files]] or "
                "[output] symbols"
            )
        if self.symbols is not None:
            _symbols_dir(self.symbols)
        outputs: tuple[HostImage | DerivedImage, ...] = (*self.images, *self.derived)
        every = [item.name for item in outputs]
        if len(set(every)) != len(every):
            raise _fail("output image names must be unique")
        if len({item.name for item in self.files}) != len(self.files):
            raise _fail("output files names must be unique")
        names = [item.name for item in self.contexts]
        if not names or len(set(names)) != len(names):
            raise _fail("declare uniquely named contexts")
        for image in outputs:
            unknown = sorted(set(image.contexts or ()) - set(names))
            if unknown:
                raise _fail(
                    f"image {image.name!r} reads unknown context {unknown[0]!r}"
                )
        into = [item.target or item.name for item in self.contexts]
        if len(set(into)) != len(into):
            raise _fail("contexts must be staged into different directories")
        self._check_derived()
        # 0.94.0: a collector image's build is implicit; such a spec may
        # declare no command and no tool of its own.
        collectors = [item.name for item in self.images if item.collector]
        if not self.commands and not collectors:
            raise _fail("declare build.commands")
        if (not self.tools and not collectors) or len(set(self.tools)) != len(
            self.tools
        ):
            raise _fail("declare build.tools, each once")
        if collectors and not dict(self.toolchains).get("go"):
            raise _fail(
                f"image {collectors[0]!r} has a collector table, which is built "
                "with Go: pin it in build.toolchains.go (a version such as "
                '"1.26.11", or <context>/go.mod with a toolchain line)'
            )
        for command in (*self.shared_commands, *self.commands):
            if command[0] not in self.tools:
                raise _fail(
                    f"command {command[0]!r} is not a declared tool; add it to "
                    "build.tools"
                )
        for command in self.shared_commands:
            for arg in command:
                found = uses_placeholder(arg)
                if found is not None:
                    raise _fail(
                        f"build.shared_commands: {found} in {arg!r}: a shared "
                        "command runs once for every platform, so it cannot use "
                        "the node's facts; move it to build.commands"
                    )
        declared = {item.name for item in self.images}
        for what, listed, tags in (
            ("build.commands", self.commands, self.command_images),
            ("build.shared_commands", self.shared_commands, self.shared_command_images),
        ):
            if tags and len(tags) != len(listed):
                raise _fail(f"{what}: one images list per command")
            for names in tags:
                unknown = sorted(set(names) - declared)
                if unknown:
                    raise _fail(
                        f"{what}: images names {unknown[0]!r}, which is not an "
                        "[[output.image]] of this spec"
                    )
        self._check_reuse([item.name for item in self.contexts])
        if self.selected is not None:
            unknown = sorted(set(self.selected) - declared)
            if unknown:
                raise _fail(f"the build asks for image {unknown[0]!r}, not declared")
        if not isinstance(self.shared_commands_alongside, bool):
            raise _fail("build.shared_commands_alongside must be true or false")
        if self.shared_commands_alongside and not self.shared_commands:
            raise _fail("build.shared_commands_alongside needs build.shared_commands")
        for image in self.images:
            if image.shared_files and not self.shared_commands:
                raise _fail(
                    f"image {image.name!r} copies shared_files; declare "
                    "build.shared_commands"
                )
        by_name = {item.name: item for item in self.contexts}
        for key, value in self.env.items():
            for name in SOURCE_REV.findall(value):
                if name not in by_name:
                    raise _fail(
                        f"build.env {key}: {{source_rev:{name}}} names an unknown "
                        f"context; declared: {', '.join(sorted(by_name))}"
                    )
                if by_name[name].source is None:
                    raise _fail(
                        f"build.env {key}: {{source_rev:{name}}}: context "
                        f"{name!r} names no source; set its source to an "
                        "inputs source"
                    )
        if _RESERVED & set(self.env):
            raise _fail(f"build.env cannot set {sorted(_RESERVED & set(self.env))}")
        if dict(self.toolchains).get("rust") and RUST_ENV & set(self.env):
            raise _fail(
                f"build.env cannot set {sorted(RUST_ENV & set(self.env))}: "
                "build.toolchains pins rust"
            )
        if dict(self.toolchains).get("go") and "go" in self.tools:
            # A declared tool runs by the path the plan pinned: this
            # machine's go, not the one build.toolchains installs.
            raise _fail(
                "build.tools lists go, but build.toolchains pins go: a command "
                "would start this machine's go; start it from a declared sh "
                "(or make), where the pinned go is first on PATH"
            )
        if dict(self.toolchains).get("go") and GO_ENV & set(self.env):
            raise _fail(
                f"build.env cannot set {sorted(GO_ENV & set(self.env))}: "
                "build.toolchains pins go"
            )
        if (
            not isinstance(self.source_date_epoch, int)
            or isinstance(self.source_date_epoch, bool)
            or not 0 <= self.source_date_epoch < 2**32
        ):
            raise _fail("invalid source_date_epoch")
        if type(self.timeout_seconds) not in (int, float) or not (
            0 < self.timeout_seconds <= 3600
        ):
            raise _fail("timeout_seconds must be in (0, 3600]")

    def _check_reuse(self, contexts: list[str]) -> None:
        """0.103.0: one reuse entry per command, each reading a declared
        context (named when there are several); a shared command's
        ``reuse_into`` uses no node fact."""
        for what, listed, reuse in (
            ("build.commands", self.commands, self.command_reuse),
            ("build.shared_commands", self.shared_commands, self.shared_command_reuse),
        ):
            if reuse and len(reuse) != len(listed):
                raise _fail(f"{what}: one reuse entry per command")
            for item in reuse:
                if item is None:
                    continue
                if item.context is None and len(contexts) > 1:
                    raise _fail(
                        f"{what}: reuse {item.name!r} needs reads_context: the "
                        "build has more than one context"
                    )
                if item.context is not None and item.context not in contexts:
                    raise _fail(
                        f"{what}: reuse {item.name!r} reads unknown context "
                        f"{item.context!r}"
                    )
                for read in item.reads:  # 0.105.0: "CONTEXT:PATH"
                    named = read.partition(":")[0] if ":" in read else None
                    if named is not None and named not in contexts:
                        raise BuildSpecError(
                            "reuse-reads-unknown",
                            f"{what}: reuse {item.name!r} reads {read!r}: no "
                            f"context named {named!r} (contexts: "
                            f"{', '.join(contexts)})",
                        )
                found = uses_placeholder(item.into)
                if what == "build.shared_commands" and found is not None:
                    raise _fail(
                        f"build.shared_commands: {found} in reuse_into: a shared "
                        "command cannot use the node's facts"
                    )

    def _check_derived(self) -> None:
        """0.89.0: a derived image names a built image of this spec, and its
        files come from the contexts it reads (only those feed its key)."""
        built = {item.name for item in self.images}
        derived = {item.name for item in self.derived}
        for tags in (self.command_images, self.shared_command_images):
            for names in tags:
                named = sorted(set(names) & derived)
                if named:
                    raise _fail(
                        f"a command names derived image {named[0]!r}; no command "
                        "runs for a derived image (it appends files to its base)"
                    )
        staged = {item.name: item.target or item.name for item in self.contexts}
        for image in self.derived:
            if image.base == image.name:
                raise _fail(f"derived image {image.name!r} names itself in from")
            if image.base in derived:
                raise _fail(
                    f"derived image {image.name!r}: from = {image.base!r} is a "
                    "derived image; derive from a built [[output.image]]"
                )
            if image.base not in built:
                raise _fail(
                    f"derived image {image.name!r}: from = {image.base!r} is not "
                    "an [[output.image]] of this spec"
                )
            dirs = {staged[name] for name in image.reads(tuple(staged))}
            for src, _ in image.files:
                if PurePosixPath(src).parts[0] not in dirs:
                    raise _fail(
                        f"derived image {image.name!r}: file {src!r} is not in a "
                        "context it reads; add that context to its contexts"
                    )

    # --- parsing ---------------------------------------------------------

    @classmethod
    def from_toml(cls, path: Path) -> HostBuildSpec:
        try:
            raw = path.read_bytes()
        except OSError:
            raise BuildSpecError("spec-unreadable", "cannot read build spec") from None
        if len(raw) > MAX_SPEC_BYTES:
            raise _fail("build spec exceeds its byte budget")
        try:
            document = tomllib.loads(raw.decode())
        except (tomllib.TOMLDecodeError, UnicodeDecodeError) as error:
            raise _fail(f"invalid build spec TOML: {error}") from None
        spec = cls.from_dict(document, path.resolve().parent)
        return dataclasses.replace(spec, origin=path.resolve())

    @classmethod
    def from_dict(cls, value: Mapping[str, Any], base: Path) -> HostBuildSpec:
        document = dict(value)
        _keys(
            document,
            {"revision", "name", "build", "context", "output"},
            {"inputs", "scan"},
            "host build spec",
        )
        if document["revision"] != HOST_BUILD_REVISION:
            raise _fail(f"revision must be {HOST_BUILD_REVISION!r}")
        build = document["build"]
        # 0.94.0: a spec whose images include a collector may leave out
        # build.tools and build.commands (the collector's build is implicit).
        tables = (document.get("output") or {}).get("image")
        collector = isinstance(tables, list) and any(
            isinstance(item, dict) and "collector" in item for item in tables
        )
        _keys(
            build,
            set() if collector else {"tools", "commands"},
            {
                *(("tools", "commands") if collector else ()),
                "platform",
                "platforms",
                "workdir",
                "env",
                "source_date_epoch",
                "timeout_seconds",
                "toolchains",
                "shared_commands",
                "shared_commands_alongside",
            },
            "build",
        )
        platforms = build.get("platforms", [])
        if not isinstance(platforms, list) or ("platforms" in build and not platforms):
            raise _fail("build.platforms must be a non-empty list")
        tools = build.get("tools", [])
        if (
            not isinstance(tools, list)
            or not (0 if collector else 1) <= len(tools) <= 32
        ):
            raise _fail("build.tools must list 1-32 host tool names")
        for tool in tools:
            _match(_TOOL, tool, "build.tools entry")
        items = build.get("commands", [])
        if (
            not isinstance(items, list)
            or not (0 if collector else 1) <= len(items) <= 64
        ):
            raise _fail("build.commands must be a list of argv lists")
        # Other braces in a command stay literal (shell ``${VAR}``): only the
        # known placeholders are substituted.
        commands, command_images, command_reuse = _commands(items, "build.commands")
        shared = build.get("shared_commands", [])
        if not isinstance(shared, list) or (
            "shared_commands" in build and not 0 < len(shared) <= 64
        ):
            raise _fail("build.shared_commands must be a list of argv lists")
        shared_commands, shared_command_images, shared_command_reuse = _commands(
            shared, "build.shared_commands"
        )
        env = build.get("env", {})
        if not isinstance(env, dict) or len(env) > 128:
            raise _fail("build.env must be a table")
        for key, item in env.items():
            _match(_ENV_KEY, key, "build.env name")
            _template(
                item,
                "build.env value",
                lambda v, w: _match(_ENV_VALUE, v, w),
                source_rev=True,
            )
        workdir = build.get("workdir", ".")
        if workdir != ".":
            _rel_path(workdir, "build.workdir")
        contexts = document["context"]
        if not isinstance(contexts, dict) or not 0 < len(contexts) <= 32:
            raise _fail("declare 1-32 [context.<name>] tables")
        context_specs = [_context(name, item) for name, item in contexts.items()]
        output = document["output"]
        _keys(output, set(), {"image", "files", "symbols"}, "output")
        for key in ("image", "files"):
            if key in output and (
                not isinstance(output[key], list) or not 0 < len(output[key]) <= 32
            ):
                raise _fail(f"declare 1-32 [[output.{key}]] tables")
        inputs = document.get("inputs")
        if inputs is not None and (not isinstance(inputs, str) or "\x00" in inputs):
            raise _fail("inputs must be a path to an inputs.toml")
        tables = output.get("image", [])
        spec = cls(
            name=document["name"] if isinstance(document["name"], str) else "",
            contexts=tuple(context_specs),
            images=tuple(
                _image(item)
                for item in tables
                if not (isinstance(item, dict) and "from" in item)
            ),
            derived=tuple(
                _derived(item)
                for item in tables
                if isinstance(item, dict) and "from" in item
            ),
            files=tuple(_file_output(item) for item in output.get("files", [])),
            symbols=_symbols_dir(output["symbols"]) if "symbols" in output else None,
            scan=_scan_policy(document["scan"]) if "scan" in document else None,
            commands=commands,
            shared_commands=shared_commands,
            command_images=command_images,
            shared_command_images=shared_command_images,
            command_reuse=command_reuse,
            shared_command_reuse=shared_command_reuse,
            shared_commands_alongside=build.get("shared_commands_alongside", False),
            tools=tuple(tools),
            platform=build.get("platform"),
            declared_platforms=tuple(platforms),
            workdir=workdir,
            env=dict(env),
            source_date_epoch=build.get("source_date_epoch", 0),
            timeout_seconds=build.get("timeout_seconds", DEFAULT_TIMEOUT),
            inputs=inputs,
            base=base,
            toolchains=parse_toolchains(build["toolchains"])
            if "toolchains" in build
            else (),
        )
        # 0.41.0: a command naming a path its context does not stage.
        from piceli.artifacts.staged_paths import check

        check(spec)
        return spec

    def to_dict(self) -> dict[str, Any]:
        return {
            "revision": HOST_BUILD_REVISION,
            "name": self.name,
            "platform": self.platform,
            "contexts": [item.to_dict() for item in self.contexts],
            "images": [item.to_dict() for item in self.images],
            "commands": _listed(self.commands, self.command_images, self.command_reuse),
            "tools": list(self.tools),
            "workdir": self.workdir,
            "env": dict(self.env),
            "source_date_epoch": self.source_date_epoch,
            "timeout_seconds": self.timeout_seconds,
            "inputs": self.inputs,
            # Only when declared: the digest of every other spec is unchanged.
            **(
                {"platforms": list(self.declared_platforms)}
                if self.declared_platforms
                else {}
            ),
            **({"toolchains": dict(self.toolchains)} if self.toolchains else {}),
            **(
                {
                    "shared_commands": _listed(
                        self.shared_commands,
                        self.shared_command_images,
                        self.shared_command_reuse,
                    )
                }
                if self.shared_commands
                else {}
            ),
            # 0.78.0: only when on, so every other digest is unchanged.
            **(
                {"shared_commands_alongside": True}
                if self.shared_commands_alongside
                else {}
            ),
            **(
                {"files": [item.to_dict() for item in self.files]} if self.files else {}
            ),
            # 0.89.0: only when declared, so every other digest is unchanged.
            **(
                {"derived": [item.to_dict() for item in self.derived]}
                if self.derived
                else {}
            ),
            # 0.94.0: only when declared, so every other digest is unchanged.
            **({"scan": self.scan.to_dict()} if self.scan is not None else {}),
            # 0.100.0: only when declared, so every other digest is unchanged.
            **({"symbols": self.symbols} if self.symbols is not None else {}),
        }

    @property
    def spec_sha256(self) -> str:
        return digest(canonical(self.to_dict()))

    def for_node(self, facts: NodeFacts) -> HostBuildSpec:
        """This spec built for the node ``facts`` describe.

        :raises BuildSpecError: ``node-platform-mismatch`` when the spec
            declares another platform than the node's.
        """
        if self.platform is not None and self.platform != facts.platform:
            raise BuildSpecError(
                "node-platform-mismatch",
                f"build {self.name!r} declares {self.platform}; the node runs "
                f"{facts.platform}",
            )
        if self.declared_platforms and facts.platform not in self.declared_platforms:
            raise BuildSpecError(
                "node-platform-mismatch",
                f"build {self.name!r} declares {list(self.declared_platforms)}; "
                f"the node runs {facts.platform}",
            )
        return dataclasses.replace(self, facts=facts)

    def for_images(self, names: Iterable[str]) -> HostBuildSpec:
        """0.68.0: this spec making only the images ``names``: it assembles
        those, and runs a command that names images only when it names one
        of them (the plan, and its hash, hold exactly what runs).

        :raises BuildSpecError: ``invalid-spec`` for an undeclared image.
        """
        return dataclasses.replace(self, selected=tuple(sorted(set(names))))

    def _runs(self, images: tuple[str, ...]) -> bool:
        """Whether a command for ``images`` (``()``: every build) runs."""
        if not images or self.selected is None:
            return True
        return bool(set(images) & set(self.selected))

    def _kept(
        self, commands: tuple[tuple[str, ...], ...], tags: tuple[tuple[str, ...], ...]
    ) -> tuple[tuple[str, ...], ...]:
        """The ``commands`` this build runs (0.68.0)."""
        if not tags:
            return commands
        return tuple(
            command
            for command, images in zip(commands, tags, strict=True)
            if self._runs(images)
        )

    def _kept_images(
        self, commands: tuple[tuple[str, ...], ...], tags: tuple[tuple[str, ...], ...]
    ) -> tuple[tuple[str, ...], ...]:
        """The images of each command `_kept` keeps (``()``: every image)."""
        if not tags:
            return tuple(() for _ in commands)
        return tuple(images for images in tags if self._runs(images))

    def _kept_reuse(
        self,
        reuse: tuple[CommandReuse | None, ...],
        tags: tuple[tuple[str, ...], ...],
        facts: NodeFacts | None,
    ) -> tuple[CommandReuse | None, ...]:
        """0.103.0: the reuse entry of each command `_kept` keeps, its
        ``reuse_into`` with the node's facts (``()``: none declares one)."""
        if not reuse:
            return ()
        kept = [
            item
            for index, item in enumerate(reuse)
            if not tags or self._runs(tags[index])
        ]
        if not any(item is not None for item in kept):
            return ()
        return tuple(
            item
            if item is None or facts is None
            else dataclasses.replace(item, into=substitute(item.into, facts))
            for item in kept
        )

    def with_cache_dir(self, path: Path) -> HostBuildSpec:
        return dataclasses.replace(self, cache_dir=path)

    @property
    def platforms(self) -> tuple[str, ...]:
        """The one platform of the node facts, else the declared ones."""
        if self.facts is not None:
            return (self.facts.platform,)
        return (self.platform,) if self.platform else self.declared_platforms

    def base_images(self) -> dict[str, PinnedImage]:
        return {f"output.{item.name}": item.base for item in self.images if item.base}

    def load_inputs(self) -> InputsSpec | None:
        if self.inputs is None:
            return None
        path = Path(self.inputs).expanduser()
        return InputsSpec.from_toml(path if path.is_absolute() else self.base / path)

    def context_root(self, context: ContextSpec, inputs: InputsSpec | None) -> Path:
        if context.source is None:
            root = self.base
        else:
            if inputs is None:
                raise _fail(f"context {context.name!r} names a source; declare inputs")
            matches = [item for item in inputs.sources if item.name == context.source]
            if not matches:
                raise _fail(f"context {context.name!r}: unknown source")
            root = inputs.resolve(matches[0])
        if context.path in (None, "."):
            return root
        return root.joinpath(*PurePosixPath(str(context.path)).parts)

    # --- planning --------------------------------------------------------

    def plan(self, inputs: InputsSpec | None = None) -> HostBuildPlan:
        """Scan contexts and pin tools. Reads files; runs and writes nothing."""
        if self.facts is None:
            raise BuildSpecError(
                "node-facts-unavailable",
                f"host build {self.name!r} needs its target node's facts",
            )
        facts = self.facts
        inputs = inputs if inputs is not None else self.load_inputs()
        manifests: dict[str, ContextManifest] = {}
        roots: dict[str, Path] = {}
        for context in self.contexts:
            root = self.context_root(context, inputs)
            try:
                manifests[context.name] = context.selection.scan(root)
            except BuildContextError as error:
                raise BuildSpecError(
                    error.code, f"{_context_label(context)}: {error}"
                ) from None
            roots[context.name] = root
        tools: dict[str, tuple[Path, ToolPin]] = {}
        for name in self.tools:
            found = shutil.which(name)
            if found is None:
                raise BuildSpecError(
                    "host-tool-missing", f"host tool {name!r} is not on PATH"
                )
            try:
                tools[name] = (Path(found).absolute(), ToolPin.capture(Path(found)))
            except (OSError, ValueError):
                raise BuildSpecError(
                    "host-tool-missing", f"host tool {name!r} is not a regular file"
                ) from None
        commands = tuple(
            tuple(substitute(arg, facts) for arg in command)
            for command in self._kept(self.commands, self.command_images)
        )
        env = {key: substitute(value, facts) for key, value in self.env.items()}
        # A shared command sees no node fact: build.env values that use one
        # are not set for it.
        shared_env = (
            {
                key: value
                for key, value in self.env.items()
                if uses_placeholder(value) is None
            }
            if self.shared_commands
            else {}
        )
        images = tuple(
            dataclasses.replace(
                image,
                target_files=tuple(
                    (_rel_path(substitute(src, facts), "target_files key"), dest)
                    for src, dest in image.target_files
                )
                # 0.94.0: the collector's binary and notices.
                + (_collector_files(image) if image.collector else ()),
            )
            for image in self.images
            if self.selected is None or image.name in self.selected
        )
        files = tuple(
            HostFileOutput(
                item.name,
                tuple(
                    (
                        _rel_path(substitute(src, facts), "target_files key"),
                        _file_name(substitute(dest, facts)),
                    )
                    for src, dest in item.target_files
                ),
            )
            for item in self.files
        )
        for item in files:
            names = [dest for _, dest in item.target_files]
            if len(set(names)) != len(names):
                raise _fail(f"output.files {item.name!r}: two files with one name")
        pins = resolve_toolchains(self, manifests, roots)
        rust = pins.get("rust")
        if rust is not None:
            # A pinned Rust also gets the build platform's target: a host
            # build links for its node (cross-compiling with zigbuild), which
            # a rust-toolchain file written for development rarely lists.
            target = f"{substitute('{rust_arch}', facts)}-unknown-linux-gnu"
            if target not in rust["targets"]:
                pins["rust"] = {**rust, "targets": sorted([*rust["targets"], target])}
        return HostBuildPlan(
            self,
            facts,
            manifests,
            roots,
            tools,
            commands,
            env,
            images,
            pins,
            self._kept(self.shared_commands, self.shared_command_images),
            shared_env,
            files,
            self._kept_images(self.shared_commands, self.shared_command_images),
            {
                image.name: _collector_plan(image.collector)
                for image in images
                if image.collector is not None
            },
            symbols=_rel_path(substitute(self.symbols, facts), "output.symbols")
            if self.symbols is not None
            else None,
            reuse=self._kept_reuse(self.command_reuse, self.command_images, facts),
            shared_reuse=self._kept_reuse(
                self.shared_command_reuse, self.shared_command_images, None
            ),
        )

    # --- execution -------------------------------------------------------

    def run(
        self,
        grant: HostBuildGrant,
        output_dir: Path,
        *,
        inputs: InputsSpec | None = None,
        lock: InputsLock | None = None,
        runner: Runner | None = None,
        log: Path | None = None,
        cancel: threading.Event | None = None,
        progress: Callable[[str], None] | None = None,
        raw_output: Callable[[bytes], None] | None = None,
        client_factory: Callable[[str], Any] | None = None,
        shared: bool = True,
        build_start: float | None = None,
        together: PlatformGroup | None = None,
    ) -> BuildReceipt:
        """Build under ``grant``; write the image archives; return the receipt.

        ``shared=False`` skips ``build.shared_commands``: an earlier platform
        of the same build ran them into the shared target directory.
        ``build_start`` (0.78.0, ``time.time()``) is when the whole build
        began, for each step's ``start_seconds``; default: now.
        ``together`` (0.114.0): this platform builds at the same time as the
        other platforms of its build
        (:class:`~piceli.artifacts.multi_platform.PlatformGroup`): the
        group's ``stop`` is its ``cancel``, the group holds the stage and
        heavy-work locks, and its log and progress lines start with
        ``[<platform>] ``.
        """
        from piceli.artifacts.host_execution import HostExecution

        inputs = inputs if inputs is not None else self.load_inputs()
        if lock is not None and inputs is None:
            raise _fail("an inputs lock needs an inputs spec")
        plan = self.plan(inputs)
        if grant.plan_hash != plan.plan_hash:
            raise BuildSpecError("plan-not-approved", "plan hash not approved")
        if grant.expires_at <= time.time():
            raise BuildSpecError("grant-expired", "build grant expired")
        started_at = _now()
        start: InputsLock | None = None
        try:
            if inputs is not None:
                start = open_sources(inputs, lock)
        except SourceIdentityError as error:  # drift is a kind of it
            raise source_refusal(error) from None
        cache = (self.cache_dir or default_cache_dir()).absolute()
        prefix, output_lock, raw_sink = "", None, None
        if together is not None:
            # 0.114.0: one platform of several at once.
            cancel = together.stop
            prefix, output_lock = f"[{plan.platform}] ", together.output
            progress = together.progress(plan.platform, progress)
            raw_output = raw_sink = together.raw(plan.platform, raw_output)
        try:
            with _BuildLog(log, progress, raw_output, prefix, output_lock) as build_log:
                build_log.line(f"### host run {self.name} {started_at}")
                execution = HostExecution(
                    self._with_source_revs(plan, start),
                    grant,
                    cache,
                    runner or _default_runner,
                    build_log,
                    cancel,
                    client_factory,
                    run_shared=shared,
                    build_start=build_start,
                    group=together,
                )
                if together is not None:
                    together.hold(self.name, cache)
                    outputs = execution.execute(output_dir)
                else:
                    with heavy.section(f"host build {self.name}"):
                        outputs = execution.execute(output_dir)
        finally:
            if raw_sink is not None:
                raw_sink.flush()
        finished_at = _now()
        self._attest(
            plan,
            outputs,
            output_dir,
            start,
            started_at,
            finished_at,
            execution.toolchains,
            execution.collectors,
        )
        # 0.94.0: each image is scanned before it is pushed or recorded.
        from piceli.artifacts.scan import scan_build

        if together is not None:
            with together.scan:  # 0.114.0: one scanner database
                scanned = scan_build(self.scan, outputs, output_dir, cache, progress)
        else:
            scanned = scan_build(self.scan, outputs, output_dir, cache, progress)
        receipt = {
            "revision": BUILD_RECEIPT_REVISION,
            "state": "succeeded",
            "name": self.name,
            "spec_sha256": self.spec_sha256,
            "plan_hash": plan.plan_hash,
            "builder": plan.builder(),
            "node_facts": plan.facts.to_dict(),
            "base_images": {
                key: value.to_dict() for key, value in self.base_images().items()
            },
            "platforms": [plan.platform],
            "inputs_spec_sha256": inputs.spec_sha256 if inputs else None,
            "sources": start.to_dict()["sources"] if start is not None else [],
            "sources_changed_during_build": _changed_sources(inputs, start),
            "contexts": {name: item.summary() for name, item in plan.contexts.items()},
            "network": "host",
            "source_date_epoch": self.source_date_epoch,
            "outputs": outputs,
            "steps": list(execution.steps),
            # 0.22: the toolchains the spec pins, as installed for this build.
            **({"toolchains": execution.toolchains} if self.toolchains else {}),
            **scanned,  # 0.94.0: "scans" per image, or "scan": "off"
            "started_at": started_at,
            "finished_at": finished_at,
        }
        return BuildReceipt(receipt)

    def _with_source_revs(
        self, plan: HostBuildPlan, start: InputsLock | None
    ) -> HostBuildPlan:
        """``plan`` with ``{source_rev:<context>}`` in ``build.env`` replaced
        by the commits the run opened (after the plan hash: the grant
        covers the declaration, not the commit)."""
        names = {
            name for value in self.env.values() for name in SOURCE_REV.findall(value)
        }
        if not names:
            return plan
        if start is None:
            raise _fail("{source_rev:...} in build.env needs declared inputs")
        revs = {}
        for context in self.contexts:
            if context.name in names and context.source is not None:
                revs[context.name] = start.source(context.source).commit
        return dataclasses.replace(
            plan,
            env={k: substitute_source_revs(v, revs) for k, v in plan.env.items()},
            shared_env={
                k: substitute_source_revs(v, revs) for k, v in plan.shared_env.items()
            },
        )

    def _attest(
        self,
        plan: HostBuildPlan,
        outputs: dict[str, Any],
        output_dir: Path,
        start: InputsLock | None,
        started_at: str,
        finished_at: str,
        toolchains: Mapping[str, Any] | None = None,
        collectors: Mapping[str, Any] | None = None,
    ) -> None:
        """Write each image's SBOM and provenance; record them in ``outputs``.

        ``collectors`` (0.94.0): per collector image, the Go modules linked
        into its binary, which its SBOM lists."""
        from piceli.artifacts import attestations

        directory = output_dir / "attestations"
        if directory.exists():
            shutil.rmtree(directory)
        crates = attestations.cargo_packages(plan)
        sources = start.to_dict()["sources"] if start is not None else []
        for image in plan.images:  # 0.68.0: the images this build made
            entry = outputs["images"][image.name]
            for key, document in (
                (
                    "sbom",
                    attestations.sbom(
                        image.name,
                        image.repository,
                        entry,
                        crates,
                        self.source_date_epoch,
                        go_modules=attestations.go_packages(
                            (collectors or {}).get(image.name)
                        ),
                    ),
                ),
                (
                    "provenance",
                    attestations.provenance(
                        image.repository,
                        entry,
                        plan,
                        sources,
                        started_at,
                        finished_at,
                        toolchains,
                    ),
                ),
            ):
                suffix = "spdx.json" if key == "sbom" else "provenance.json"
                written = attestations.write(
                    directory / f"{image.name}.{suffix}", document
                )
                entry[key] = {
                    "path": f"attestations/{written['path']}",
                    "sha256": written["sha256"],
                }


def _collector_files(image: HostImage) -> tuple[tuple[str, str], ...]:
    from piceli.artifacts.host_collector import mappings

    assert image.collector is not None
    return mappings(image.name, image.collector)


def _collector_plan(collector: CollectorSpec) -> dict[str, Any]:
    """0.94.0: what the plan hash and preview hold of one collector image."""
    return {
        "version": collector.version,
        "manifest_sha256": collector.manifest_sha256,
        "components": sum(len(items) for _, items in collector.components),
    }


def _scan_policy(value: Any) -> Any:
    """0.94.0: the ``[scan]`` table (:mod:`piceli.artifacts.scan`)."""
    from piceli.artifacts.scan import parse_policy

    return parse_policy(value)


def _commands(
    items: list[Any], what: str
) -> tuple[
    tuple[tuple[str, ...], ...],
    tuple[tuple[str, ...], ...],
    tuple[CommandReuse | None, ...],
]:
    """The argv of each command, (0.68.0) the images it is for and (0.103.0)
    the stored output it may reuse.

    An entry is an argv list (every build runs it) or ``{ run = [...],
    images = [...] }``; 0.103.0: a table may declare ``reuse`` and its keys
    (:data:`REUSE_KEYS`) with or without ``images``. The images lists are
    empty when no entry names one, the reuse entries when none declares one.
    """
    commands: list[tuple[str, ...]] = []
    tags: list[tuple[str, ...]] = []
    reuses: list[CommandReuse | None] = []
    for item in items:
        if not isinstance(item, dict):
            commands.append(_argv(item, what))
            tags.append(())
            reuses.append(None)
            continue
        _keys(item, {"run"}, {"images", *REUSE_KEYS}, f"{what} entry")
        if "images" not in item and not REUSE_KEYS & set(item):
            allowed = sorted({"run", "images", *REUSE_KEYS})
            raise _fail(f"{what} entry: expected fields {allowed}")
        images = item.get("images", [])
        if "images" in item and (
            not isinstance(images, list)
            or not 0 < len(images) <= 32
            or len(set(map(str, images))) != len(images)
        ):
            raise _fail(f"{what}: images must list 1-32 image names, each once")
        for name in images:
            _match(_NAME, name, f"{what} image name")
        commands.append(_argv(item["run"], what))
        tags.append(tuple(images))
        reuses.append(_reuse(item, what))
    return (
        tuple(commands),
        (tuple(tags) if any(tags) else ()),
        (tuple(reuses) if any(item is not None for item in reuses) else ()),
    )


def _listed(
    commands: tuple[tuple[str, ...], ...],
    tags: tuple[tuple[str, ...], ...],
    reuse: tuple[CommandReuse | None, ...] = (),
) -> list[Any]:
    """Commands as the spec declares them: an argv list, or (0.68.0) a
    ``{"run", "images"}`` table for a command that names images, (0.103.0)
    with the reuse keys of a command that declares them."""
    if not tags and not reuse:
        return [list(item) for item in commands]
    found: list[Any] = []
    for index, command in enumerate(commands):
        images = tags[index] if tags else ()
        item = reuse[index] if reuse else None
        if not images and item is None:
            found.append(list(command))
            continue
        found.append(
            {
                "run": list(command),
                **({"images": list(images)} if images else {}),
                **(item.to_dict() if item is not None else {}),
            }
        )
    return found


def _context(name: Any, item: Any) -> ContextSpec:
    _match(_NAME, name, "context name")
    if name.startswith("piceli"):
        raise _fail("context names starting with 'piceli' are reserved")
    _keys(
        item,
        {"include"},
        {"path", "source", "into", "exclude", "max_files", "max_bytes"},
        f"context.{name}",
    )
    if not isinstance(item["include"], list) or not isinstance(
        item.get("exclude", []), list
    ):
        raise _fail(f"context.{name}: include/exclude must be lists")
    try:
        selection = ContextSelection(
            tuple(item["include"]),
            tuple(item.get("exclude", [])),
            item.get("max_files", 10_000),
            item.get("max_bytes", 64 * 1024 * 1024),
        )
    except BuildContextError as error:
        raise _fail(f"context.{name}: {error}") from None
    path = item.get("path")
    if path is not None and path != ".":
        _rel_path(path, f"context.{name}.path")
    source = item.get("source")
    if source is not None:
        _match(re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}"), source, "source")
    into = item.get("into")
    if into is not None:
        _rel_path(into, f"context.{name}.into")
    # ``target`` holds the staging directory (relative) for host builds.
    return ContextSpec(name, selection, path, source, into)


def _image(item: Any) -> HostImage:
    _keys(
        item,
        {"name", "repository"},
        {
            "base",
            "files",
            "target_files",
            "dirs",
            "entrypoint",
            "cmd",
            "user",
            "workdir",
            "env",
            "contexts",
            "shared_files",
            "labels",
            "collector",
        },
        "output.image",
    )
    collector = None
    if "collector" in item:  # 0.94.0
        from piceli.artifacts import host_collector

        collector = host_collector.parse(item["collector"], str(item["name"]))
        host_collector.check_image(item, collector)
    contexts = item.get("contexts")
    if contexts is not None:
        # 0.95.0: an empty list is an image whose key is its own tables only
        # (an OpenTelemetry Collector built from its table).
        if (
            not isinstance(contexts, list)
            or not 0 <= len(contexts) <= 32
            or len(set(contexts)) != len(contexts)
        ):
            raise _fail("output.image.contexts must list context names, each once")
        for name in contexts:
            _match(_NAME, name, "output.image.contexts entry")
    base = None
    if item.get("base", "scratch") != "scratch":
        base = PinnedImage.from_dict(item["base"], "output.image.base")
    files = item.get("files", {})
    target_files = item.get("target_files", {})
    shared_files = item.get("shared_files", {})
    dirs = item.get("dirs", {})
    env = item.get("env", {})
    for table, what in (
        (files, "files"),
        (target_files, "target_files"),
        (shared_files, "shared_files"),
        (dirs, "dirs"),
        (env, "env"),
    ):
        if not isinstance(table, dict) or len(table) > 256:
            raise _fail(f"output.image.{what} must be a table")
    if (
        not files
        and not target_files
        and not shared_files
        and not dirs
        and collector is None
    ):
        raise _fail(f"image {item['name']!r} adds nothing to its base")
    owned = []
    for path, value in dirs.items():
        match = _DIR_SPEC.fullmatch(value) if isinstance(value, str) else None
        if match is None:
            raise _fail(
                "output.image.dirs values are 'UID:GID:MODE' (10001:10001:0700)"
            )
        owned.append(
            OwnedDir(
                _abs_path(path, "output.image.dirs path").lstrip("/"),
                int(match.group(1)),
                int(match.group(2)),
                int(match.group(3), 8),
            )
        )
    for key, value in env.items():
        _match(_ENV_KEY, key, "output.image.env name")
        _match(_ENV_VALUE, value, "output.image.env value")
    labels = parse_labels(item.get("labels", {}), "output.image.labels")
    destinations = [*files.values(), *target_files.values(), *shared_files.values()]
    for dest in destinations:
        _abs_path(dest, "output.image file destination")
    for key in shared_files:
        if uses_placeholder(key) is not None:
            raise _fail(
                f"output.image.shared_files: {key!r} uses a placeholder; shared "
                "files are the same for every platform"
            )
    if len(set(destinations)) != len(destinations):
        raise _fail(f"image {item['name']!r}: two files at one destination")
    return HostImage(
        _match(_NAME, item["name"], "output.image.name"),
        _match(_REPOSITORY, item["repository"], "output.image.repository"),
        base,
        tuple(
            sorted(
                (_rel_path(key, "output.image.files key"), value)
                for key, value in files.items()
            )
        ),
        tuple(
            sorted(
                (_template(key, "output.image.target_files key", _rel_path), value)
                for key, value in target_files.items()
            )
        ),
        tuple(sorted(owned, key=lambda entry: entry.path)),
        (collector.binary,)
        if collector is not None
        else (
            _argv(item["entrypoint"], "entrypoint") if "entrypoint" in item else None
        ),
        _argv(item["cmd"], "cmd") if "cmd" in item else None,
        _match(_USER, item["user"], "user") if "user" in item else None,
        _abs_path(item["workdir"], "workdir") if "workdir" in item else None,
        tuple(sorted(env.items())),
        tuple(contexts) if contexts is not None else None,
        tuple(
            sorted(
                (_rel_path(key, "output.image.shared_files key"), value)
                for key, value in shared_files.items()
            )
        ),
        labels,
        collector,
    )


def _derived(item: dict[str, Any]) -> DerivedImage:
    """0.89.0: an ``[[output.image]]`` with ``from``: a derived image."""
    extra = sorted(set(item) - DERIVED_KEYS)
    if extra:
        raise _fail(
            f"derived image {item.get('name')!r} cannot set {extra[0]!r}: a "
            "derived image takes only name, repository, from, files, contexts "
            "and labels (it is its base plus one layer of files)"
        )
    _keys(
        item,
        {"name", "repository", "from", "files"},
        {"contexts", "labels"},
        "output.image",
    )
    files = item["files"]
    if not isinstance(files, dict) or not 0 < len(files) <= 256:
        raise _fail(
            f"derived image {item['name']!r}: files must map 1-256 stage paths "
            "to image paths"
        )
    destinations = [
        _abs_path(dest, "output.image file destination") for dest in files.values()
    ]
    if len(set(destinations)) != len(destinations):
        raise _fail(f"image {item['name']!r}: two files at one destination")
    contexts = item.get("contexts")
    if contexts is not None:
        if (
            not isinstance(contexts, list)
            or not 0 < len(contexts) <= 32
            or len(set(contexts)) != len(contexts)
        ):
            raise _fail("output.image.contexts must list context names, each once")
        for name in contexts:
            _match(_NAME, name, "output.image.contexts entry")
    return DerivedImage(
        _match(_NAME, item["name"], "output.image.name"),
        _match(_REPOSITORY, item["repository"], "output.image.repository"),
        _match(_NAME, item["from"], "output.image.from"),
        tuple(
            sorted(
                (_rel_path(key, "output.image.files key"), value)
                for key, value in files.items()
            )
        ),
        tuple(contexts) if contexts is not None else None,
        parse_labels(item.get("labels", {}), "output.image.labels"),
    )


#: A file name in ``[[output.files]]``: one path segment (as ``publish-files``
#: names its layers), placeholders allowed.
_FILE_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._+-]{0,254}")


def _file_name(value: Any, what: str = "output.files file name") -> str:
    return _match(_FILE_NAME, value, what)


def _file_output(item: Any) -> HostFileOutput:
    _keys(item, {"name", "target_files"}, set(), "output.files")
    name = _match(_NAME, item["name"], "output.files.name")
    table = item["target_files"]
    if not isinstance(table, dict) or not 0 < len(table) <= 256:
        raise _fail("output.files.target_files must map 1-256 paths to file names")
    for dest in table.values():
        if not isinstance(dest, str):
            raise _fail("invalid output.files file name")
        _template(dest, "output.files file name", _file_name)
    if len(set(table.values())) != len(table):
        raise _fail(f"output.files {name!r}: two files with one name")
    return HostFileOutput(
        name,
        tuple(
            sorted(
                (_template(key, "output.files.target_files key", _rel_path), value)
                for key, value in table.items()
            )
        ),
    )


#: 0.100.0: the target directory's variable, accepted as a prefix of
#: ``[output] symbols`` (no other variable is expanded in a spec).
_TARGET_DIR_PREFIXES = ("$CARGO_TARGET_DIR/", "${CARGO_TARGET_DIR}/")


def _symbols_dir(value: Any) -> str:
    """``[output] symbols``: a relative path under the target directory,
    placeholders allowed; ``$CARGO_TARGET_DIR/`` in front is the same path."""
    if not isinstance(value, str):
        raise _fail("output.symbols must be a path under the target directory")
    for prefix in _TARGET_DIR_PREFIXES:
        if value.startswith(prefix):
            value = value[len(prefix) :]
            break
    return _template(value, "output.symbols", _rel_path)


@dataclass(frozen=True)
class HostBuildPlan:
    """Everything a host build will do, computed without running anything."""

    spec: HostBuildSpec
    facts: NodeFacts
    contexts: Mapping[str, ContextManifest]
    context_roots: Mapping[str, Path] = field(repr=False)
    tools: Mapping[str, tuple[Path, ToolPin]] = field(repr=False)
    commands: tuple[tuple[str, ...], ...]
    env: Mapping[str, str]
    images: tuple[HostImage, ...]
    #: 0.22: ``{tool: pin}`` of ``build.toolchains`` (versions read at plan time).
    toolchains: Mapping[str, Mapping[str, Any]] = field(default_factory=dict)
    #: 0.23: ``build.shared_commands`` and the ``build.env`` they see (the
    #: values without a placeholder).
    shared_commands: tuple[tuple[str, ...], ...] = ()
    shared_env: Mapping[str, str] = field(default_factory=dict)
    #: 0.39: ``[[output.files]]`` with the node's facts substituted.
    files: tuple[HostFileOutput, ...] = ()
    #: 0.78.0: per shared command, the images it is for (``()``: every one).
    #: The spec digest covers it; not hashed again.
    shared_images: tuple[tuple[str, ...], ...] = ()
    #: 0.94.0: per collector image, its version, manifest sha256 and how many
    #: components it lists (:mod:`piceli.artifacts.host_collector`).
    collectors: Mapping[str, Mapping[str, Any]] = field(default_factory=dict)
    #: 0.100.0: ``[output] symbols`` with the node's facts substituted.
    symbols: str | None = None
    #: 0.103.0: per command (``commands``), the stored output it may reuse,
    #: ``reuse_into`` with the node's facts (``()``: none declares one).
    reuse: tuple[CommandReuse | None, ...] = ()
    #: 0.103.0: the same per shared command.
    shared_reuse: tuple[CommandReuse | None, ...] = ()

    @property
    def platform(self) -> str:
        return self.facts.platform

    def builder(self) -> dict[str, Any]:
        """``{"kind": "host", "tools": {name: sha256}}``."""
        return {
            "kind": "host",
            "tools": {name: pin.sha256 for name, (_, pin) in self.tools.items()},
        }

    @property
    def plan_hash(self) -> str:
        return digest(
            canonical(
                {
                    "revision": HOST_PREVIEW_REVISION,
                    "spec_sha256": self.spec.spec_sha256,
                    "node": self.facts.placeholders(),
                    "contexts": {
                        name: item.sha256 for name, item in self.contexts.items()
                    },
                    "tools": self.builder()["tools"],
                    "commands": [list(item) for item in self.commands],
                    "env": dict(self.env),
                    "images": [item.to_dict() for item in self.images],
                    # Only when declared: every other plan hash is unchanged.
                    **(
                        {"toolchains": {k: dict(v) for k, v in self.toolchains.items()}}
                        if self.toolchains
                        else {}
                    ),
                    **self._shared(),
                    # Only when declared: every other plan hash is unchanged.
                    **(
                        {"files": [item.to_dict() for item in self.files]}
                        if self.files
                        else {}
                    ),
                    # 0.94.0: only when declared.
                    **(
                        {"collectors": {k: dict(v) for k, v in self.collectors.items()}}
                        if self.collectors
                        else {}
                    ),
                    # 0.100.0: only when declared.
                    **({"symbols": self.symbols} if self.symbols is not None else {}),
                    # 0.103.0: only when declared.
                    **self._reuse(),
                }
            )
        )

    def _reuse(self) -> dict[str, Any]:
        """0.103.0: the reuse entries of the commands, only when declared."""
        found: dict[str, Any] = {}
        for name, reuse in (
            ("reuse", self.reuse),
            ("shared_reuse", self.shared_reuse),
        ):
            if reuse:
                found[name] = [
                    None if item is None else item.to_dict() for item in reuse
                ]
        return found

    def _shared(self) -> dict[str, Any]:
        """The shared commands and their env, only when declared."""
        if not self.shared_commands:
            return {}
        return {
            "shared_commands": [list(item) for item in self.shared_commands],
            "shared_env": dict(self.shared_env),
            # 0.78.0: only when on, so every other plan hash is unchanged.
            **(
                {"shared_commands_alongside": True}
                if self.spec.shared_commands_alongside
                else {}
            ),
        }

    def preview(self) -> dict[str, Any]:
        spec = self.spec
        return {
            "revision": HOST_PREVIEW_REVISION,
            "name": spec.name,
            "spec_sha256": spec.spec_sha256,
            "plan_hash": self.plan_hash,
            "builder": self.builder(),
            "node_facts": self.facts.to_dict(),
            "platform": self.platform,
            "base_images": {
                key: value.to_dict() for key, value in spec.base_images().items()
            },
            "contexts": {name: item.summary() for name, item in self.contexts.items()},
            "commands": [list(item) for item in self.commands],
            "env": dict(self.env),
            "images": {
                image.name: {
                    "repository": image.repository,
                    "base": image.base.to_dict() if image.base else None,
                    "layers": len(image.files)
                    + len(image.target_files)
                    + len(image.shared_files)
                    + (1 if image.dirs else 0),
                }
                for image in self.images
            },
            "source_date_epoch": spec.source_date_epoch,
            **(
                {"toolchains": {k: dict(v) for k, v in self.toolchains.items()}}
                if self.toolchains
                else {}
            ),
            **self._shared(),
            **(
                {
                    "files": {
                        item.name: [
                            f"files/{item.name}/{dest}" for _, dest in item.target_files
                        ]
                        for item in self.files
                    }
                }
                if self.files
                else {}
            ),
            **(
                {"collectors": {k: dict(v) for k, v in self.collectors.items()}}
                if self.collectors
                else {}
            ),
            **({"symbols": self.symbols} if self.symbols is not None else {}),
            **self._reuse(),  # 0.103.0
            "executes_code": True,
            "uses_container_engine": False,
            "push": False,
        }


def lock_file(path: Path) -> Any:
    """An exclusive ``flock`` on ``path`` (held while the returned file is open)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    stream = open(path, "a+")  # noqa: SIM115 - closed by the caller
    fcntl.flock(stream.fileno(), fcntl.LOCK_EX)
    return stream
