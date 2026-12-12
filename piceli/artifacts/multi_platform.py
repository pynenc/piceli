"""Multi-platform images: one spec built for several platforms, one image index.

An image published for other people's clusters must run on their nodes,
whatever their CPU. One spec is built once per platform and the per-platform
manifests are joined in an OCI image index; a registry tag names the index,
and each node pulls the manifest of its own platform.

* :func:`image_index` writes the index bytes. They are canonical (sorted keys,
  manifests sorted by platform), so the same manifests always give the same
  index digest.
* :class:`MultiPlatformHostBuild` runs a host build
  (:mod:`piceli.artifacts.host_build`) once per platform, with the facts of
  the platform alone (:meth:`~piceli.artifacts.node_facts.NodeFacts.for_platform`:
  no node, 4 KiB pages), into one output directory per platform. Its plan
  hash covers every platform's plan; one approval runs them all, one after
  another (the cache and its target directory are shared: `cargo zigbuild
  --target {rust_arch}-…` keeps each platform's output apart). The receipt
  lists each image once per platform (``<image>/<platform-slug>``, as a
  multi-platform ``build.toml`` does) and each image's index under
  ``outputs.indexes``; ``[[output.files]]`` (0.39) are listed under
  ``outputs.files`` and ``outputs.file_details`` as
  ``<platform-slug>/files/<name>/<file name>``.
* ``build.shared_commands`` (0.23) run once, with the first platform, into
  the shared target directory; the later platforms skip them and their images
  copy the same outputs. The receipt's ``shared_commands`` holds their steps.
  With ``build.shared_commands_alongside`` (0.78.0) they start with the
  first platform's commands instead of before them; that platform's images
  wait for them, so the next platform starts once they are done. Each
  step's ``start_seconds`` counts from the start of the whole build.
* 0.114.0: ``run(parallel=N)`` builds up to ``N`` platforms at once
  (:func:`run_together`; default 1, one after another as before). The
  platforms of one build form a :class:`PlatformGroup`: the stage lock and
  the heavy-work lock are taken once for the whole build, the contexts are
  staged once, toolchains are installed and images scanned one platform at
  a time, and each log line carries its platform. The first platform runs
  the shared commands; the others wait for them before their own commands
  (with ``shared_commands_alongside``: only before assembling their
  images). The first platform to fail stops the others (their running
  command is cancelled) and its error is raised. The receipt keeps the
  platform order, whatever order the platforms finish in.
* A Docker ``build.toml`` already builds every platform of its ``platforms``
  list; its per-platform images are joined in an index when they are
  published (:mod:`piceli.artifacts.publish`).

Importing this module runs nothing.
"""

from __future__ import annotations

import contextlib
import threading
import time
from collections.abc import Callable, Iterable, Mapping, Sequence
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from dataclasses import dataclass
from pathlib import Path
from typing import Any, TypeVar

from piceli.artifacts.build_spec import (
    BUILD_RECEIPT_REVISION,
    BuildReceipt,
    BuildSpecError,
    Runner,
    _now,
    platform_slug,
    prefixed_lines,
)
from piceli.artifacts.host_build import (
    HOST_PLATFORMS,
    HostBuildGrant,
    HostBuildPlan,
    HostBuildSpec,
    lock_file,
)
from piceli.artifacts.image_manifest import OCI_INDEX, OCI_MANIFEST
from piceli.artifacts.node_facts import NodeFacts, NodeFactsError
from piceli.artifacts.plan import canonical, digest
from piceli.artifacts.source_identity import InputsLock, InputsSpec

MULTI_PLATFORM_REVISION = "piceli.multi-platform-build.v1"
#: How often a waiting platform looks whether its group stopped (seconds).
_POLL_SECONDS = 0.1

T = TypeVar("T")


class PlatformGroup:
    """0.114.0: the platforms of one build that run at once (see the module doc).

    :attr:`stop` is every platform's ``cancel``: set when one fails (or the
    caller cancels), it stops the others' running commands.
    :attr:`shared_done` is set once the shared commands succeeded.
    """

    def __init__(self) -> None:
        self.stop = threading.Event()
        self.shared_done = threading.Event()
        #: Staging and toolchain installs, one platform at a time.
        self.prepare = threading.Lock()
        #: Whether a platform of the group staged the contexts already.
        self.staged = False
        #: Image scans (one scanner database), one platform at a time.
        self.scan = threading.Lock()
        #: Every write of a log line or progress line.
        self.output = threading.RLock()
        self._held = contextlib.ExitStack()
        self._holding = False
        self._hold_lock = threading.Lock()

    def hold(self, name: str, cache: Path) -> None:
        """Take the heavy-work lock and the stage lock of build ``name``
        once, for the whole group (the first platform to get here waits for
        them; :meth:`release` lets them go)."""
        from piceli.maintenance import heavy

        with self._hold_lock:
            if self._holding:
                return
            self._held.enter_context(heavy.section(f"host build {name}"))
            guard = lock_file(cache / "stage" / f"{name}.lock")
            self._held.enter_context(contextlib.closing(guard))
            self._holding = True

    def release(self) -> None:
        with self._hold_lock:
            self._held.close()
            self._holding = False

    def wait_shared(self) -> bool:
        """Until the shared commands succeeded (``True``) or the group
        stopped first (``False``)."""
        while not self.shared_done.wait(_POLL_SECONDS):
            if self.stop.is_set():
                return False
        return True

    def locked(self, callback: Callable[[str], None]) -> Callable[[str], None]:
        """``callback`` called under the output lock."""

        def call(text: str) -> None:
            with self.output:
                callback(text)

        return call

    def progress(
        self, platform: str, callback: Callable[[str], None] | None
    ) -> Callable[[str], None] | None:
        """``callback`` with ``[platform] `` before each line, under the lock."""
        if callback is None:
            return None
        return self.locked(lambda text: callback(f"[{platform}] {text}"))

    def raw(
        self, platform: str, callback: Callable[[bytes], None] | None
    ) -> _PrefixedRaw | None:
        """``callback`` given whole lines only, each with ``[platform] ``."""
        if callback is None:
            return None
        return _PrefixedRaw(callback, f"[{platform}] ".encode(), self.output)


class _PrefixedRaw:
    """A raw output sink that passes on whole lines, each with a prefix."""

    def __init__(self, sink: Callable[[bytes], None], prefix: bytes, lock: Any) -> None:
        self.sink = sink
        self.prefix = prefix
        self.lock = lock
        self.pending = b""

    def __call__(self, block: bytes) -> None:
        data = self.pending + block
        cut = data.rfind(b"\n") + 1
        self.pending = data[cut:]
        if cut:
            self._emit(data[:cut])

    def flush(self) -> None:
        """Pass on the last partial line (with a newline)."""
        if self.pending:
            data, self.pending = self.pending + b"\n", b""
            self._emit(data)

    def _emit(self, data: bytes) -> None:
        with self.lock:
            self.sink(prefixed_lines(data, self.prefix))


def _stopped(error: BaseException) -> bool:
    """Whether ``error`` is a platform's answer to its group's stop."""
    from piceli.artifacts.host_execution import _Stopped

    if isinstance(error, _Stopped):
        return True
    return isinstance(error, BuildSpecError) and error.code == "cancelled"


def run_together(
    count: int,
    run_one: Callable[[int, PlatformGroup | None], T],
    *,
    parallel: int = 1,
    cancel: threading.Event | None = None,
) -> list[T]:
    """``run_one(position, group)`` for each position ``0 … count-1``; the
    results in position order (0.114.0).

    ``parallel`` 1 (or one position): one after another, ``group`` is
    ``None``, exactly as before. Otherwise up to ``parallel`` at once, in
    position order, sharing one :class:`PlatformGroup`. A failing position
    sets ``group.stop`` (the others stop; one not started yet never
    starts); the first failure is raised, not the ``cancelled`` errors the
    stop caused. A set ``cancel`` sets ``group.stop`` too; when nothing but
    those failed, it raises ``cancelled``.
    """
    if parallel <= 1 or count <= 1:
        return [run_one(position, None) for position in range(count)]
    group = PlatformGroup()
    results: dict[int, T] = {}
    errors: list[BaseException] = []  # in the order they arrived
    lock = threading.Lock()

    def worker(position: int) -> None:
        if group.stop.is_set():
            return
        try:
            results[position] = run_one(position, group)
        except BaseException as error:
            with lock:
                errors.append(error)
            group.stop.set()

    try:
        with ThreadPoolExecutor(
            max_workers=min(parallel, count), thread_name_prefix="piceli-platform"
        ) as pool:
            pending = {pool.submit(worker, position) for position in range(count)}
            try:
                while pending:
                    _, pending = wait(
                        pending, timeout=_POLL_SECONDS, return_when=FIRST_COMPLETED
                    )
                    if cancel is not None and cancel.is_set():
                        group.stop.set()
            except BaseException:
                group.stop.set()  # an interrupt: stop every platform, then wait
                raise
    finally:
        group.release()
    # A failure may set the stop before its own error arrives (a shared
    # command alongside stops its side at once): pick the first error that
    # the stop did not cause.
    failures = [error for error in errors if not _stopped(error)]
    if failures:
        raise failures[0]
    if errors:
        raise BuildSpecError("cancelled", "build cancelled")
    if len(results) < count:
        raise BuildSpecError("cancelled", "build cancelled")
    return [results[position] for position in range(count)]


@dataclass(frozen=True)
class IndexEntry:
    """One platform manifest of an image index."""

    platform: str
    digest: str
    size: int
    media_type: str = OCI_MANIFEST

    def to_oci(self) -> dict[str, Any]:
        os_name, _, rest = self.platform.partition("/")
        arch, _, variant = rest.partition("/")
        platform = {"architecture": arch, "os": os_name}
        if variant:
            platform["variant"] = variant
        return {
            "mediaType": self.media_type,
            "digest": self.digest,
            "size": self.size,
            "platform": platform,
        }


def image_index(entries: Iterable[IndexEntry]) -> bytes:
    """The canonical OCI image index of ``entries`` (one per platform)."""
    items = sorted(entries, key=lambda item: item.platform)
    platforms = [item.platform for item in items]
    if not items or len(set(platforms)) != len(platforms):
        raise ValueError("an image index needs one manifest per platform")
    return canonical(
        {
            "schemaVersion": 2,
            "mediaType": OCI_INDEX,
            "manifests": [item.to_oci() for item in items],
        }
    )


def index_summary(body: bytes) -> dict[str, Any]:
    """``{"digest", "media_type", "size", "manifests": [...]}`` of index bytes."""
    import json

    document = json.loads(body)
    return {
        "digest": digest(body),
        "media_type": OCI_INDEX,
        "size": len(body),
        "manifests": [
            {
                "platform": "/".join(
                    part
                    for part in (
                        item["platform"]["os"],
                        item["platform"]["architecture"],
                        item["platform"].get("variant"),
                    )
                    if part
                ),
                "digest": item["digest"],
                "size": item["size"],
            }
            for item in document["manifests"]
        ],
    }


def platform_specs(
    spec: HostBuildSpec, platforms: Sequence[str] | None = None
) -> tuple[HostBuildSpec, ...]:
    """``spec`` once per platform (``platforms``, else ``build.platforms``).

    :raises BuildSpecError: ``build-platforms-invalid`` for an empty,
        repeated or unsupported list, or one the spec's ``build.platform``
        or ``build.platforms`` does not allow.
    """
    chosen = tuple(platforms) if platforms else spec.platforms
    if (
        not chosen
        or len(set(chosen)) != len(chosen)
        or not set(chosen) <= HOST_PLATFORMS
    ):
        raise BuildSpecError(
            "build-platforms-invalid",
            "declare the platforms to build: linux/amd64 and/or linux/arm64, each "
            "once (build.platforms or --platform)",
        )
    result = []
    for platform in chosen:
        try:
            facts = NodeFacts.for_platform(platform)
        except NodeFactsError as error:
            raise BuildSpecError("build-platforms-invalid", str(error)) from None
        try:
            result.append(spec.for_node(facts))
        except BuildSpecError as error:
            raise BuildSpecError("build-platforms-invalid", str(error)) from None
    return tuple(result)


@dataclass(frozen=True)
class MultiPlatformHostPlan:
    """The per-platform plans of one host build, and their combined hash."""

    name: str
    plans: tuple[HostBuildPlan, ...]

    @property
    def platforms(self) -> tuple[str, ...]:
        return tuple(plan.platform for plan in self.plans)

    @property
    def plan_hash(self) -> str:
        """One platform: that plan's own hash. Several: a hash over all of them."""
        if len(self.plans) == 1:
            return self.plans[0].plan_hash
        return digest(
            canonical(
                {
                    "revision": MULTI_PLATFORM_REVISION,
                    "plans": {plan.platform: plan.plan_hash for plan in self.plans},
                }
            )
        )

    def preview(self) -> dict[str, Any]:
        if len(self.plans) == 1:
            return self.plans[0].preview()
        return {
            "revision": MULTI_PLATFORM_REVISION,
            "name": self.name,
            "plan_hash": self.plan_hash,
            "platforms": list(self.platforms),
            "builds": {plan.platform: plan.preview() for plan in self.plans},
            "executes_code": True,
            "uses_container_engine": False,
            "push": False,
        }


@dataclass(frozen=True)
class MultiPlatformHostBuild:
    """A host build for several platforms (see the module docstring)."""

    spec: HostBuildSpec
    platforms: tuple[str, ...] = ()

    def specs(self) -> tuple[HostBuildSpec, ...]:
        return platform_specs(self.spec, self.platforms or None)

    def plan(self, inputs: InputsSpec | None = None) -> MultiPlatformHostPlan:
        """Plan every platform. Reads files and hashes tools; runs nothing."""
        inputs = inputs if inputs is not None else self.spec.load_inputs()
        return MultiPlatformHostPlan(
            self.spec.name, tuple(item.plan(inputs) for item in self.specs())
        )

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
        parallel: int = 1,
    ) -> BuildReceipt:
        """Build every platform under ``grant``; return one combined receipt.

        One platform keeps the single-platform receipt and output layout.
        ``parallel`` (0.114.0): how many platforms build at once (default 1:
        one after another); see :func:`run_together`.
        """
        inputs = inputs if inputs is not None else self.spec.load_inputs()
        plan = self.plan(inputs)
        if grant.plan_hash != plan.plan_hash:
            raise BuildSpecError("plan-not-approved", "plan hash not approved")
        if grant.expires_at <= time.time():
            raise BuildSpecError("grant-expired", "build grant expired")
        options: dict[str, Any] = {
            "inputs": inputs,
            "lock": lock,
            "runner": runner,
            "log": log,
            "cancel": cancel,
            "progress": progress,
            "raw_output": raw_output,
            "client_factory": client_factory,
        }
        specs = self.specs()
        if len(specs) == 1:
            return specs[0].run(grant, output_dir, **options)
        started_at = _now()
        options["build_start"] = time.time()

        def one(position: int, group: PlatformGroup | None) -> dict[str, Any]:
            item, item_plan = specs[position], plan.plans[position]
            slug = platform_slug(item_plan.platform)
            # The combined approval covers this plan; `run` re-plans and
            # refuses a drift since.
            approved = HostBuildGrant(item_plan.plan_hash, grant.expires_at)
            # The shared commands run with the first platform only.
            together: dict[str, Any] = {} if group is None else {"together": group}
            return item.run(
                approved,
                output_dir / slug,
                shared=position == 0,
                **together,
                **options,
            ).to_dict()

        built = run_together(len(specs), one, parallel=parallel, cancel=cancel)
        # The platform order of the plan, whatever order they finished in.
        receipts = {
            item_plan.platform: receipt
            for item_plan, receipt in zip(plan.plans, built, strict=True)
        }
        return BuildReceipt(
            combine_receipts(self.spec, plan, receipts, started_at, output_dir)
        )


def combine_receipts(
    spec: HostBuildSpec,
    plan: MultiPlatformHostPlan,
    receipts: Mapping[str, Mapping[str, Any]],
    started_at: str,
    output_dir: Path,
) -> dict[str, Any]:
    """One receipt for every platform; writes each image's index JSON."""
    images: dict[str, Any] = {}
    indexes: dict[str, Any] = {}
    for image in spec.images:
        entries = []
        for platform, receipt in receipts.items():
            slug = platform_slug(platform)
            entry = dict(receipt["outputs"]["images"][image.name])
            for key in ("archive", "sbom", "provenance", "scan"):
                value = entry.get(key)
                if isinstance(value, str):
                    entry[key] = f"{slug}/{value}"
                elif isinstance(value, Mapping):
                    entry[key] = {**value, "path": f"{slug}/{value['path']}"}
            images[f"{image.name}/{slug}"] = entry
            entries.append(
                IndexEntry(platform, entry["digest"], entry["manifest_size"])
            )
        body = image_index(entries)
        path = output_dir / "indexes" / f"{image.name}.index.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(body)
        indexes[image.name] = {
            **index_summary(body),
            "repository": image.repository,
            "path": f"indexes/{image.name}.index.json",
        }
    files: dict[str, str] = {}
    details: dict[str, Any] = {}
    symbols: dict[str, Any] = {}  # 0.100.0: per platform, under <slug>/symbols
    for platform, receipt in receipts.items():
        slug = platform_slug(platform)
        outputs = receipt["outputs"]
        if outputs.get("symbols"):
            symbols[slug] = {**outputs["symbols"], "dir": f"{slug}/symbols"}
        for path, sha in outputs.get("files", {}).items():
            files[f"{slug}/{path}"] = sha
        for path, entry in outputs.get("file_details", {}).items():
            details[f"{slug}/{path}"] = entry
    first = next(iter(receipts.values()))
    return {
        "revision": BUILD_RECEIPT_REVISION,
        "state": "succeeded",
        "name": spec.name,
        "spec_sha256": spec.spec_sha256,
        "plan_hash": plan.plan_hash,
        "builder": first["builder"],
        "platforms": list(plan.platforms),
        "node_facts": {
            platform: receipt["node_facts"] for platform, receipt in receipts.items()
        },
        "base_images": first["base_images"],
        "inputs_spec_sha256": first["inputs_spec_sha256"],
        "sources": first["sources"],
        "sources_changed_during_build": _changed(receipts.values()),
        "contexts": first["contexts"],
        "network": "host",
        "source_date_epoch": spec.source_date_epoch,
        "outputs": {
            "files": files,
            "images": images,
            "indexes": indexes,
            **({"file_details": details} if details else {}),
            **({"symbols": symbols} if symbols else {}),
        },
        "builds": {
            platform: {
                "plan_hash": receipt["plan_hash"],
                "steps": receipt["steps"],
                "started_at": receipt["started_at"],
                "finished_at": receipt["finished_at"],
            }
            for platform, receipt in receipts.items()
        },
        "steps": [step for receipt in receipts.values() for step in receipt["steps"]],
        **_shared(spec, receipts),
        **_scans(receipts),  # 0.94.0
        "started_at": started_at,
        "finished_at": _now(),
    }


def _shared(
    spec: HostBuildSpec, receipts: Mapping[str, Mapping[str, Any]]
) -> dict[str, Any]:
    """``{"shared_commands": {"ran_with", "steps"}}`` when the spec declares them."""
    if not spec.shared_commands:
        return {}
    platform, first = next(iter(receipts.items()))
    steps = [
        step
        for step in first["steps"]
        if str(step.get("kind", "")).startswith("shared-")
    ]
    return {"shared_commands": {"ran_with": platform, "steps": steps}}


def _changed(receipts: Iterable[Mapping[str, Any]]) -> list[str] | None:
    """The union of every platform's changed sources (``None``: unknown)."""
    names: set[str] = set()
    for receipt in receipts:
        value = receipt["sources_changed_during_build"]
        if value is None:
            return None
        names.update(value)
    return sorted(names)


def _scans(receipts: Mapping[str, Mapping[str, Any]]) -> dict[str, Any]:
    """0.94.0: each platform's image scans (:func:`piceli.artifacts.scan.combined`)."""
    from piceli.artifacts.scan import combined

    return combined(receipts)
