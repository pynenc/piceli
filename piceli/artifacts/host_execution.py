"""One run of a host build plan: sync the stage, run the tools, assemble images.

See :mod:`piceli.artifacts.host_build`. The stage of a build lives at the
same path every run (``<cache>/stage/<name>``) and is *synchronised*, not
recreated: a file whose content is unchanged keeps its mtime, a changed or
new file gets the current time, and a file no longer declared is removed. The
compiler's freshness checks then see exactly the edited files, and the shared
target directory keeps everything else.

``build.shared_commands`` (0.23) run first, into ``<cache>/target/shared``,
unless ``run_shared`` is false (a later platform of a multi-platform build).

With ``build.shared_commands_alongside`` (0.78.0) they run in a thread of
their own, started with the platform's commands; the two sides use different
target directories, so cargo's build-directory lock never makes one wait for
the other. An image is assembled once the platform's commands and every
shared command naming it (every one, for a plain argv entry) have finished;
the platform's ``[[output.files]]`` need only its commands. The first
failure on either side stops the other: its running command's process group
gets ``SIGTERM``, then ``SIGKILL`` after a grace period (a runner that takes
``cancel``, as the default one does), its step is recorded ``cancelled``,
and the build fails with the failing command's error, its step last.

0.114.0: with ``group`` (a
:class:`~piceli.artifacts.multi_platform.PlatformGroup`) this platform runs
beside the other platforms of its build. The group holds the stage lock, so
this run does not take it; one platform at a time stages (only the first:
the others find the stage ready, and never restage it under a running
build) and installs toolchains. A platform that does not run the shared
commands waits for them before its own commands (with
``shared_commands_alongside``: before assembling its images only). The
group's ``stop`` stops this platform's running command (a runner that takes
``cancel``); the step is recorded ``cancelled`` and the build fails
``cancelled``.

Each step records ``start_seconds`` (0.78.0): when it started, in seconds
from the start of the whole build, so a reader sees which steps overlapped.

0.103.0: a command that declares ``reuse``
(:class:`~piceli.artifacts.host_build.CommandReuse`) first computes its
output's key over the staged context's files under ``reads``
(:mod:`piceli.dev.outputs`) and looks in ``$PICELI_DEV_OUTPUTS/<name>/<key>/``
(the build host's development cache, mounted read-only by ``builder
serve``). A stored output is copied into ``reuse_into`` and the command is
skipped (the log says ``reused <name> (key <k>)``); otherwise the command
runs as before (``built <name> (no stored output for key <k>)``): a miss
never fails the build. The step carries ``reuse``: ``name``, ``key`` and
``outcome`` (``reused`` or ``built``).

0.124.0: when a live development run on the host is making that key, the step
waits for it and takes its output; the log names the run and the time waited,
and the step's ``reuse`` has ``waited_for`` and ``waited_seconds``, 0.149.0:
and ``waited_outcome`` (``taken``, ``maker-ended``, ``gave-up`` or ``not-copied``). It runs
its command when the run ends without the output, or after the command's time
limit (or half the time the build has left, if less).

Importing this module runs nothing.
"""

from __future__ import annotations

import collections
import hashlib
import inspect
import os
import re
import shutil
import stat
import threading
import time
from collections.abc import Callable, Iterable, Mapping
from contextlib import nullcontext
from pathlib import Path, PurePosixPath
from typing import Any

from piceli.artifacts.build_context import (
    BuildContextError,
    ContextManifest,
    _open_relative,
    verify_staged,
)
from piceli.artifacts.build_spec import (
    PROCESS_OUTPUT_BUDGET,
    BuildSpecError,
    Runner,
    _BuildLog,
)
from piceli.artifacts.host_build import (
    _PASSTHROUGH,
    _TARGET_PREFIX,
    SHARED_TARGET_ENV,
    CommandReuse,
    HostBuildGrant,
    HostBuildPlan,
    HostBuildSpec,
    HostImage,
    lock_file,
)
from piceli.artifacts.image_manifest import scan_image_stream
from piceli.artifacts.oci_layers import (
    BaseImage,
    BlobStore,
    Descriptor,
    ImageSettings,
    LayerEntry,
    LayerError,
    assemble,
    collect,
    pull_base,
    write_archive,
    write_layer,
)
from piceli.artifacts.process import ProcessLimits
from piceli.artifacts.step_records import STEP_LINES_ENV, StepMemory, step_line

MAX_ARCHIVE_BYTES = 16 * 1024**3
#: What a failed command keeps of its output (:attr:`BuildSpecError.output_tail`).
OUTPUT_TAIL_LINES = 200
OUTPUT_TAIL_BYTES = 16 * 1024
#: The first error's lines kept apart (0.19.0): printed last in the Job's log.
FIRST_ERROR_LINES = 20
_TAIL_LINE_CHARS = 500
_SECRET_NAME = re.compile(
    r"(?i)pass(?:word|wd)?|secret|token|api[_-]?key|authorization|credential"
)


#: 0.101.1: set to ``1`` by a builder that keeps symbol files (``builder
#: serve --symbols-port``); only then does a build remove the symbol files it
#: copied from its declared folder.
MOVE_SYMBOLS_ENV = "PICELI_SYMBOLS_MOVE"


#: 0.124.0: how often a step looks whether the run it waits for is done, and
#: how often its log says that it still waits.
REUSE_POLL_SECONDS = 1.0
REUSE_SAY_SECONDS = 60.0


class OutputTail:
    """The last bytes of one command's output, redacted on the way out.

    Redaction follows the pre-rollout log rules
    (:func:`piceli.pipeline.prerollout.scrub`): known secret values first,
    then ``key=value`` pairs naming a password, token or credential, then
    any long run of token characters.
    """

    def __init__(self) -> None:
        from piceli.dev.pod import FirstError

        self.data = bytearray()
        #: 0.19: the first ``error`` line and what follows (the cause), and
        #: the recent lines a corrupted cache shows in (piceli.dev.pod).
        self.first = FirstError(FIRST_ERROR_LINES)
        self.recent: collections.deque[str] = collections.deque(maxlen=2000)
        self._partial = b""

    def feed(self, block: bytes) -> None:
        self.data += block
        if len(self.data) > 4 * OUTPUT_TAIL_BYTES:
            del self.data[: len(self.data) - 4 * OUTPUT_TAIL_BYTES]
        *lines, self._partial = (self._partial + block).split(b"\n")
        for raw in lines:
            line = raw.decode("utf-8", "replace").rstrip("\r")
            self.first.feed(line)
            self.recent.append(line)

    def first_error(self, secrets: Iterable[str] = ()) -> str:
        return self._redact(self.first.lines, secrets)

    def text(self, secrets: Iterable[str] = ()) -> str:
        lines = bytes(self.data).decode("utf-8", "replace").replace("\r", "")
        return self._redact(lines.splitlines()[-OUTPUT_TAIL_LINES:], secrets)

    @staticmethod
    def _redact(lines: Iterable[str], secrets: Iterable[str]) -> str:
        from piceli.pipeline.prerollout import _SCHEME, _SENSITIVE, _TOKEN

        known = sorted({v for v in secrets if len(v) >= 4}, key=len, reverse=True)
        kept: list[str] = []
        for line in lines:
            for value in known:
                line = line.replace(value, "<redacted>")
            line = _SCHEME.sub(lambda match: match[1] + " <redacted>", line)
            line = _SENSITIVE.sub(lambda match: match[1] + "<redacted>", line)
            line = _TOKEN.sub("<redacted>", line)
            kept.append(line[:_TAIL_LINE_CHARS])
        while kept and len("\n".join(kept).encode()) > OUTPUT_TAIL_BYTES:
            kept.pop(0)
        return "\n".join(kept)


def sync_context(root: Path, manifest: ContextManifest, destination: Path) -> int:
    """Make ``destination`` hold exactly the manifest's files; returns how many changed.

    Unchanged files (same size and sha256) are left alone, so they keep their
    mtime; others are copied (re-hashed against the manifest while copied)
    and get the current time. Anything else below ``destination`` is removed.
    """
    destination.mkdir(parents=True, exist_ok=True)
    wanted = {item.path: item for item in manifest.files}
    changed = 0
    for item in manifest.files:
        target = destination.joinpath(*PurePosixPath(item.path).parts)
        if _same(target, item.sha256, item.size):
            _chmod(target, item.executable)
            continue
        for parent in reversed(target.parents):
            if parent == destination or destination not in parent.parents:
                continue
            if parent.is_symlink() or (parent.exists() and not parent.is_dir()):
                parent.unlink()
        target.parent.mkdir(parents=True, exist_ok=True)
        if target.is_symlink() or target.is_dir():
            _remove(target)
        temporary = target.with_name(f".piceli-{os.urandom(6).hex()}")
        fd = _open_relative(root, item.path)
        hasher, size = hashlib.sha256(), 0
        try:
            with os.fdopen(os.dup(fd), "rb") as source, open(temporary, "xb") as sink:
                while block := source.read(1024 * 1024):
                    size += len(block)
                    if size > item.size:
                        break
                    hasher.update(block)
                    sink.write(block)
            if size != item.size or "sha256:" + hasher.hexdigest() != item.sha256:
                raise BuildContextError(
                    "context-changed", "context file changed while staging"
                )
            _chmod(temporary, item.executable)
            os.replace(temporary, target)
        finally:
            os.close(fd)
            if temporary.exists():
                temporary.unlink()
        changed += 1
    keep = {
        str(parent)
        for path in wanted
        for parent in PurePosixPath(path).parents
        if str(parent) != "."
    } | set(wanted)
    for current, directories, files in os.walk(destination, topdown=False):
        here = Path(current)
        for name in [*files, *directories]:
            path = here / name
            relative = path.relative_to(destination).as_posix()
            if relative not in keep:
                _remove(path)
    return changed


def _same(path: Path, sha256: str, size: int) -> bool:
    try:
        info = path.lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_size != size:
            return False
        with path.open("rb") as stream:
            return (
                "sha256:" + hashlib.file_digest(stream, "sha256").hexdigest() == sha256
            )
    except OSError:
        return False


def _chmod(path: Path, executable: bool) -> None:
    mode = 0o755 if executable else 0o644
    if stat.S_IMODE(path.lstat().st_mode) != mode:
        os.chmod(path, mode)


def _remove(path: Path) -> None:
    if path.is_dir() and not path.is_symlink():
        shutil.rmtree(path)
    else:
        path.unlink()


def _takes_cancel(runner: Any) -> bool:
    """Whether ``runner`` takes ``cancel=`` (0.78.0: the default one does)."""
    try:
        parameters = inspect.signature(runner).parameters.values()
    except (TypeError, ValueError):
        return False
    return any(
        item.name == "cancel" or item.kind is inspect.Parameter.VAR_KEYWORD
        for item in parameters
    )


class _Steps(list[dict[str, Any]]):
    """The steps that ended; ``said`` gets each one as it is added."""

    def __init__(self, said: Callable[[str, dict[str, Any]], None]) -> None:
        super().__init__()
        self.said = said

    def append(self, item: dict[str, Any]) -> None:
        super().append(item)
        self.said("ended", item)


class _Stopped(Exception):
    """A side of an overlapped build stopped because the other one failed."""


class _SideLog:
    """One side's view of a shared `_BuildLog` (0.78.0): whole lines only,
    under one lock, so two commands' output never mixes inside a line."""

    def __init__(self, log: _BuildLog, lock: threading.Lock) -> None:
        self.log = log
        self.lock = lock
        self.pending: dict[str, bytes] = {}

    def line(self, text: str) -> None:
        with self.lock:
            self.log.line(text)

    def say(self, text: str) -> None:
        with self.lock:
            self.log.say(text)

    def feed(self, stream: str, block: bytes) -> None:
        with self.lock:
            if self.log.raw is not None:
                self.log.raw(block)
            data = self.pending.pop(stream, b"") + block
            cut = data.rfind(b"\n") + 1
            self.log._write(data[:cut])
            if data[cut:]:
                self.pending[stream] = data[cut:]

    def end_step(self) -> None:
        with self.lock:
            for stream in sorted(self.pending):
                self.log._write(self.pending.pop(stream) + b"\n")


class _SharedSide:
    """The shared commands of an overlapped build, in a thread (0.78.0)."""

    def __init__(
        self, execution: HostExecution, cwd: Path, env: Mapping[str, str]
    ) -> None:
        self.execution = execution
        self.cwd = cwd
        self.env = env
        self.done = 0  # how many shared commands have succeeded
        self.finished = False
        self.error: BaseException | None = None
        self.condition = threading.Condition()
        self.thread = threading.Thread(
            target=self._run, name="piceli-shared-commands", daemon=True
        )

    def start(self) -> None:
        self.execution.shared_target.mkdir(parents=True, exist_ok=True)
        self.thread.start()

    def _run(self) -> None:
        try:
            commands = self.execution.plan.shared_commands
            for index, command in enumerate(commands, start=1):
                self.execution._command(index, command, self.cwd, self.env, shared=True)
                with self.condition:
                    self.done = index
                    self.condition.notify_all()
            if self.execution.group is not None:  # 0.114.0
                self.execution.group.shared_done.set()
        except BaseException as error:
            with self.condition:
                self.error = error
            self.execution._stop(None)
        finally:
            with self.condition:
                self.finished = True
                self.condition.notify_all()

    def wait(self, count: int) -> None:
        """Until the first ``count`` shared commands succeeded; raises the
        shared side's error when it failed first."""
        with self.condition:
            self.condition.wait_for(
                lambda: self.done >= count or self.finished or self.error is not None
            )
            error = self.error
        if error is not None:
            raise error

    def join(self) -> None:
        self.thread.join()


class HostExecution:
    """Runs a `HostBuildPlan`; see the module docstring."""

    def __init__(
        self,
        plan: HostBuildPlan,
        grant: HostBuildGrant,
        cache: Path,
        runner: Runner,
        log: _BuildLog,
        cancel: threading.Event | None,
        client_factory: Callable[[str], Any] | None = None,
        run_shared: bool = True,
        build_start: float | None = None,
        group: Any = None,
    ) -> None:
        self.plan = plan
        self.spec: HostBuildSpec = plan.spec
        self.grant = grant
        self.cache = cache
        self.runner = runner
        self.log: Any = log  # 0.78.0: a _SideLog when overlapped
        self.cancel = cancel
        self.client_factory = client_factory
        #: 0.143.0: each one is said when it is added (:meth:`_say_step`).
        self.steps: list[dict[str, Any]] = _Steps(self._say_step)
        # 0.22.0: a cached blob whose bytes no longer match its digest is
        # discarded and made again; the line marks the build host's health
        # (piceli.dev.pod.HEALTH_SIGNATURES, kind cache-corrupt).
        self.store = BlobStore(
            cache,
            on_discard=self._discarded,
        )
        self.stage = cache / "stage" / self.spec.name
        # One target directory per architecture and page size: a cache shared
        # by nodes with other page sizes would rebuild jemalloc and everything
        # above it on each switch (B28).
        facts = plan.facts
        self.target = cache / "target" / f"{facts.architecture}-{facts.page_size}"
        self.total = len(plan.commands)
        #: 0.23: the shared commands' target, the same for every platform.
        self.shared_target = cache / "target" / "shared"
        self.run_shared = run_shared
        #: 0.22: what provisioning did per pinned tool (the receipt's ``toolchains``).
        self.toolchains: dict[str, dict[str, Any]] = {}
        #: 0.94.0: per collector image, its Go release and linked modules.
        self.collectors: dict[str, dict[str, Any]] = {}
        #: 0.78.0: the whole build's start (``time.time()``), for ``start_seconds``.
        self.build_start = time.time() if build_start is None else build_start
        #: 0.78.0: overlapped shared commands: set to stop the other side.
        #: 0.114.0: with ``group``, the group's ``stop`` (every platform's).
        self.group = group
        self.stop = threading.Event() if group is None else group.stop
        self.failing: str | None = None  # the first failing command's label
        self.overlap = bool(
            self.spec.shared_commands_alongside and run_shared and plan.shared_commands
        )
        self.logs: dict[bool, Any] = {False: log, True: log}
        if self.overlap:
            lock = threading.Lock()
            self.logs = {False: _SideLog(log, lock), True: _SideLog(log, lock)}
            # Every line of this side, not only its commands', under the lock.
            self.log = self.logs[False]
        self._lock = threading.Lock()
        self._runner_stops = _takes_cancel(runner)
        #: 0.143.0: for the build host, which may have to stop this build.
        self._step_lines = os.environ.get(STEP_LINES_ENV) == "1"
        #: 0.143.0: why a target directory starts empty, by ``shared``, until
        #: the first command that builds in it takes it into its record.
        self.cold: dict[bool, dict[str, Any]] = {}

    def _offset(self) -> float:
        """0.78.0: seconds since the build started (a step's ``start_seconds``)."""
        return round(max(0.0, time.time() - self.build_start), 3)

    def _say_step(self, event: str, step: dict[str, Any]) -> None:
        """0.143.0: one line per step that ``started`` or ``ended``, when the
        builder reads them (:mod:`piceli.artifacts.step_records`)."""
        if self._step_lines:
            self.log.say(step_line(event, step, self.build_start))

    def _stop(self, label: str | None) -> None:
        """Stop the other side of an overlapped build; the first label wins."""
        with self._lock:
            if self.failing is None and label is not None:
                self.failing = label
        self.stop.set()

    def _discarded(self, value: str, reason: str) -> None:
        text = (
            f"[piceli] cache-corrupt: blob {value} discarded ({reason}); "
            "fetching or writing it again"
        )
        self.log.line(text)
        self.log.say(text)

    # ---------------------------------------------------------------- run
    def execute(self, output_dir: Path) -> dict[str, Any]:
        from piceli.artifacts.cache_budget import in_use

        # 0.35.0: what this build uses is the last evicted over the budget;
        # 0.121.0: and never while it runs (another build may evict).
        units = [self.stage, self.target, self.shared_target, self.cache / "blobs"]
        if os.environ.get("CARGO_HOME"):  # 0.129.0: counts when on the cache
            units.append(Path(os.environ["CARGO_HOME"]))
        with in_use(self.cache, units):
            return self._execute(output_dir)

    def _execute(self, output_dir: Path) -> dict[str, Any]:
        # 0.114.0: a group holds the stage lock for all its platforms.
        guard = (
            lock_file(self.cache / "stage" / f"{self.spec.name}.lock")
            if self.group is None
            else None
        )
        try:
            with self.group.prepare if self.group is not None else nullcontext():
                self._note_cold()
                self._stage_once()
                self.target.mkdir(parents=True, exist_ok=True)
                environment = self._environment()
                shared = self._environment(shared=True)
                before = dict(environment)
                self._toolchains(environment)
            # The shared commands get the same toolchain selection.
            shared.update(
                (key, value)
                for key, value in environment.items()
                if before.get(key) != value
            )
            self._output_folder(output_dir)
            cwd = self.stage.joinpath(*PurePosixPath(self.spec.workdir).parts)
            self._rust_paths(cwd, environment, self.target)
            if self.plan.shared_commands:
                self._rust_paths(cwd, shared, self.shared_target)
            if self.overlap:
                files, details, images = self._overlapped(
                    cwd, environment, shared, output_dir
                )
            else:
                self._shared_commands(cwd, shared)
                alongside = self.spec.shared_commands_alongside
                if not alongside:
                    self._wait_shared()  # 0.114.0: they may read its outputs
                for index, command in enumerate(self.plan.commands, start=1):
                    self._command(index, command, cwd, environment)
                self._collectors(environment)
                if alongside:
                    self._wait_shared()  # 0.114.0: its images copy their outputs
                files, details, images = self._outputs(output_dir, None)
        except LayerError as error:
            raise BuildSpecError(
                error.code, str(error), steps=tuple(self.steps)
            ) from None
        finally:
            if guard is not None:
                guard.close()
        outputs: dict[str, Any] = {"files": files, "images": images}
        if details:
            outputs["file_details"] = details
        if self.plan.symbols is not None:
            outputs["symbols"] = self._symbols(output_dir, self.plan.symbols)
        return outputs

    def _output_folder(self, output_dir: Path) -> None:
        """0.150.0: after the wait for the build's turn, before its first
        command: the output folder can be written. A mounted one may have been
        deleted meanwhile, and tools whose ``HOME`` is in it then loop."""
        try:
            output_dir.mkdir(parents=True, exist_ok=True)
            probe = output_dir / f".piceli-{os.urandom(6).hex()}"
            probe.touch()
            probe.unlink()
        except OSError as error:
            raise BuildSpecError(
                "build-output-gone",
                f"the output folder {output_dir} cannot be written "
                f"({error.strerror}); no command ran",
                steps=tuple(self.steps),
            ) from None

    def _note_cold(self) -> None:
        """0.143.0: before anything makes them: the targets that start empty."""
        from piceli.artifacts.cache_budget import why_cold

        found = {False: why_cold(self.cache, self.target)}
        if self.plan.shared_commands and self.run_shared:
            found[True] = why_cold(self.cache, self.shared_target)
        self.cold = {key: value for key, value in found.items() if value}

    def _symbols(self, output_dir: Path, declared: str) -> dict[str, Any]:
        """0.100.0: copy the ELF files with a GNU build id of ``[output]
        symbols`` to ``symbols/<id>.debug`` (the builder keeps them by id);
        ``{"dir", "ids": {id: size}, "skipped", "removed"}``. 0.101.0: each
        copied file is removed from the declared folder (moved), so the folder
        does not grow by one file per build; a file that cannot be removed is
        said, never a failure."""
        from piceli.artifacts import symbol_store

        start = self._offset()
        began = time.monotonic()
        source = self._source(self.target, declared)
        if not source.is_dir():
            raise BuildSpecError(
                "host-output-missing",
                f"{declared!r} is not a directory (output.symbols)",
                steps=tuple(self.steps),
            )
        destination = output_dir / "symbols"
        if destination.exists():
            shutil.rmtree(destination)
        # 0.101.1: move only when the builder that runs this build keeps the
        # files (it sets MOVE_SYMBOLS_ENV); otherwise this output would be
        # their only copy, and it is removed after the build.
        found = symbol_store.collect(
            source, destination, remove=os.environ.get(MOVE_SYMBOLS_ENV) == "1"
        )
        found.setdefault("removed", 0)
        not_removed = found.pop("not_removed", 0)
        text = (
            f"[piceli] {self.plan.platform}: symbols: {len(found['ids'])} "
            f"file(s) with a build id, {found['skipped']} skipped, "
            f"{found['removed']} moved out of {declared}"
            + (f", {not_removed} could not be removed" if not_removed else "")
        )
        self.log.line(text)
        self.log.say(text)
        self.steps.append(
            {
                "platform": self.plan.platform,
                "kind": "symbols",
                "state": "succeeded",
                "seconds": round(time.monotonic() - began, 3),
                "start_seconds": start,
            }
        )
        return {"dir": "symbols", **found}

    def _outputs(
        self, output_dir: Path, side: _SharedSide | None
    ) -> tuple[dict[str, str], dict[str, dict[str, Any]], dict[str, Any]]:
        """Files and images, after the commands; ``side``: each image first
        waits for the shared commands it needs (0.78.0)."""
        self._verify_consumed()
        files, details = self._files(output_dir)
        images_dir = output_dir / "images"
        if images_dir.exists():
            shutil.rmtree(images_dir)
        images_dir.mkdir(parents=True)
        bases: dict[str, BaseImage] = {}
        images = {}
        for image in self.plan.images:
            if side is not None:
                needed = self._shared_needed(image.name)
                if needed > side.done:
                    self.log.say(
                        f"[piceli] image {image.name}: waiting for shared "
                        f"command(s) 1-{needed}"
                    )
                side.wait(needed)
            start = self._offset()
            began = time.monotonic()
            self._say_step(
                "started",
                {
                    "platform": self.plan.platform,
                    "kind": f"image-{image.name}",
                    "start_seconds": start,
                },
            )
            with StepMemory() as memory:  # 0.143.0
                images[image.name] = self._image(image, images_dir, bases)
            if image.collector is not None:  # 0.94.0
                from piceli.artifacts.host_collector import summary

                images[image.name]["collector"] = summary(
                    image.collector, self.collectors.get(image.name) or {}
                )
            # 0.17.0: each image's assembly time (base pull, layers, archive).
            self.steps.append(
                {
                    "platform": self.plan.platform,
                    "kind": f"image-{image.name}",
                    "state": "succeeded",
                    "seconds": round(time.monotonic() - began, 3),
                    "start_seconds": start,
                    **memory.record(),
                }
            )
        return files, details, images

    def _shared_needed(self, image: str) -> int:
        """How many shared commands (from the first) must have finished
        before ``image`` is assembled: up to the last one naming it (any
        plain argv entry names every image)."""
        tags = self.plan.shared_images or tuple(() for _ in self.plan.shared_commands)
        needed = 0
        for index, images in enumerate(tags, start=1):
            if not images or image in images:
                needed = index
        return needed

    def _overlapped(
        self,
        cwd: Path,
        environment: Mapping[str, str],
        shared: Mapping[str, str],
        output_dir: Path,
    ) -> tuple[dict[str, str], dict[str, dict[str, Any]], dict[str, Any]]:
        """0.78.0: the shared commands in a thread, beside the platform's."""
        side = _SharedSide(self, cwd, shared)
        text = (
            f"[piceli] {self.plan.platform}: {len(self.plan.shared_commands)} "
            "shared command(s) run alongside the platform's commands"
        )
        self.log.line(text)
        self.log.say(text)
        side.start()
        try:
            for index, command in enumerate(self.plan.commands, start=1):
                self._command(index, command, cwd, environment)
            self._collectors(environment)
            result = self._outputs(output_dir, side)
            side.wait(len(self.plan.shared_commands))
        except BaseException as error:
            self._stop(None)
            side.join()
            if isinstance(error, _Stopped) and side.error is not None:
                raise self._last(side.error) from None
            raise self._last(error) from None
        side.join()
        return result

    def _last(self, error: BaseException) -> BaseException:
        """``error`` with every step recorded so far, its failing step last."""
        if not isinstance(error, BuildSpecError):
            return error
        failing = error.steps[-1] if error.steps else None
        steps = [step for step in self.steps if step is not failing]
        if failing is not None:
            steps.append(failing)
        return BuildSpecError(
            error.code,
            str(error),
            steps=tuple(steps),
            output_tail=error.output_tail,
            first_error=error.first_error,
        )

    def _files(
        self, output_dir: Path
    ) -> tuple[dict[str, str], dict[str, dict[str, Any]]]:
        """0.39: copy ``[[output.files]]`` to ``files/<name>/<file name>``.

        Returns ``outputs.files`` (``{path: sha256}``, the shape a Docker
        build's receipt has) and ``outputs.file_details`` (per path: the
        output's name, the file name, platform, sha256 and size).
        """
        files: dict[str, str] = {}
        details: dict[str, dict[str, Any]] = {}
        files_dir = output_dir / "files"
        if files_dir.exists():
            shutil.rmtree(files_dir)
        for item in self.plan.files:
            start = self._offset()
            began = time.monotonic()
            directory = files_dir / item.name
            directory.mkdir(parents=True)
            for src, name in item.target_files:
                source = self._source(self.target, src)
                if source.is_symlink() or not source.is_file():
                    raise BuildSpecError(
                        "host-output-missing",
                        f"{src!r} is not a regular file (output.files {item.name!r})",
                        steps=tuple(self.steps),
                    )
                target = directory / name
                shutil.copyfile(source, target, follow_symlinks=False)
                os.chmod(target, 0o755 if os.access(source, os.X_OK) else 0o644)
                hasher = hashlib.sha256()
                size = 0
                with target.open("rb") as stream:
                    while block := stream.read(1024 * 1024):
                        hasher.update(block)
                        size += len(block)
                sha = "sha256:" + hasher.hexdigest()
                path = f"files/{item.name}/{name}"
                files[path] = sha
                details[path] = {
                    "output": item.name,
                    "file": name,
                    "platform": self.plan.platform,
                    "sha256": sha,
                    "size": size,
                }
            self.steps.append(
                {
                    "platform": self.plan.platform,
                    "kind": f"files-{item.name}",
                    "state": "succeeded",
                    "seconds": round(time.monotonic() - began, 3),
                    "start_seconds": start,
                }
            )
        return files, details

    def _stage_once(self) -> None:
        """Stage the contexts; in a group (0.114.0) only the first platform
        does: the others' contexts are the same, and restaging could remove
        what a running platform's commands wrote into the stage."""
        if self.group is not None and self.group.staged:
            text = "[piceli] stage: staged by another platform of this build"
            self.log.line(text)
            self.log.say(text)
            return
        changed = self._stage()
        if self.group is not None:
            self.group.staged = True
        self.log.say(f"[piceli] stage: {changed} file(s) changed since last build")

    def _wait_shared(self) -> None:
        """0.114.0: in a group, a platform that does not run the shared
        commands waits until the platform that runs them succeeded."""
        if self.group is None or self.run_shared or not self.plan.shared_commands:
            return
        if not self.group.shared_done.is_set():
            text = f"[piceli] {self.plan.platform}: waiting for the shared command(s)"
            self.log.line(text)
            self.log.say(text)
        if not self.group.wait_shared():
            raise BuildSpecError(
                "cancelled", "build cancelled", steps=tuple(self.steps)
            )

    def _stage(self) -> int:
        self.stage.mkdir(parents=True, exist_ok=True)
        wanted = {item.target or item.name for item in self.spec.contexts}
        for entry in list(self.stage.iterdir()):
            if entry.name not in wanted:
                _remove(entry)
        changed = 0
        for context in self.spec.contexts:
            try:
                changed += sync_context(
                    self.plan.context_roots[context.name],
                    self.plan.contexts[context.name],
                    self.stage.joinpath(
                        *PurePosixPath(context.target or context.name).parts
                    ),
                )
            except BuildContextError as error:
                raise BuildSpecError(error.code, str(error)) from None
        return changed

    def _shared_commands(self, cwd: Path, env: Mapping[str, str]) -> None:
        if not self.plan.shared_commands:
            return
        if not self.run_shared:
            text = (
                f"[piceli] {self.plan.platform}: {len(self.plan.shared_commands)} "
                "shared command(s) already ran for this build; skipped"
            )
            self.log.line(text)
            self.log.say(text)
            return
        self.shared_target.mkdir(parents=True, exist_ok=True)
        for index, command in enumerate(self.plan.shared_commands, start=1):
            self._command(index, command, cwd, env, shared=True)
        if self.group is not None:  # 0.114.0: the other platforms go on
            self.group.shared_done.set()

    def _environment(self, shared: bool = False) -> dict[str, str]:
        environment = {
            key: os.environ[key] for key in _PASSTHROUGH if key in os.environ
        }
        directories: list[str] = []
        for path, _ in self.plan.tools.values():
            if str(path.parent) not in directories:
                directories.append(str(path.parent))
        environment["PATH"] = os.pathsep.join([*directories, os.defpath])
        target = self.shared_target if shared else self.target
        environment["CARGO_TARGET_DIR"] = str(target)
        # 0.116.1: cargo-zigbuild links its `ar` and `lib` wrappers in one
        # cache folder when it starts, and two that start together fail
        # ("File exists"). One folder per target directory: platforms built
        # at once, and shared commands alongside, never share it.
        environment["CARGO_ZIGBUILD_CACHE_DIR"] = str(target / ".zigbuild-cache")
        environment["SOURCE_DATE_EPOCH"] = str(self.spec.source_date_epoch)
        # 0.68.0: declared, even when this build runs none of them (they are
        # for other images): its commands may read their earlier outputs.
        if self.spec.shared_commands:
            environment[SHARED_TARGET_ENV] = str(self.shared_target)
        environment.update(self.plan.shared_env if shared else self.plan.env)
        return environment

    def _toolchains(self, environment: dict[str, str]) -> None:
        """Install ``build.toolchains`` once into the cache and select them."""
        if not self.plan.toolchains:
            return
        from piceli.artifacts.host_toolchains import provision

        start = self._offset()
        began = time.monotonic()
        self._say_step(
            "started",
            {
                "platform": self.plan.platform,
                "kind": "toolchains",
                "start_seconds": start,
            },
        )
        try:
            self.toolchains = provision(
                self.cache,
                self.plan.toolchains,
                environment,
                self.log.say,
            )
        except BuildSpecError as error:
            raise BuildSpecError(
                error.code, str(error), steps=tuple(self.steps)
            ) from None
        self.steps.append(
            {
                "platform": self.plan.platform,
                "kind": "toolchains",
                "state": "succeeded",
                "seconds": round(time.monotonic() - began, 3),
                "start_seconds": start,
            }
        )

    def _rust_paths(self, cwd: Path, env: dict[str, str], target: Path) -> None:
        """0.128.0: the same bytes as a development run of these sources
        (:mod:`piceli.dev.rust_paths`)."""
        from piceli.dev import rust_paths

        contexts = [
            self.stage.joinpath(*PurePosixPath(item.target or item.name).parts)
            for item in self.spec.contexts
        ]
        rust_paths.refresh(
            target,
            fixed=rust_paths.select(env, self.cache, [cwd, *contexts]),
            say=lambda text: self.log.say(f"[piceli] {text}"),
        )

    def _collectors(self, environment: Mapping[str, str]) -> None:
        """0.94.0: build each collector image's binary and notices
        (:mod:`piceli.artifacts.host_collector`), after the commands."""
        from piceli.artifacts.host_collector import build

        for image in self.plan.images:
            if image.collector is not None:
                self.collectors[image.name] = build(self, image, environment)

    def _command(
        self,
        index: int,
        command: tuple[str, ...],
        cwd: Path,
        env: Mapping[str, str],
        repaired: bool = False,
        shared: bool = False,
        program: Path | None = None,
        kind: str | None = None,
        title: str | None = None,
    ) -> None:
        """Run one step. ``program``, ``kind`` and ``title`` (0.94.0): a
        program Piceli installed (not a declared tool), its step kind and
        its log label."""
        if self.cancel is not None and self.cancel.is_set():
            raise BuildSpecError(
                "cancelled", "build cancelled", steps=tuple(self.steps)
            )
        if self.grant.expires_at <= time.time():
            raise BuildSpecError("grant-expired", "build grant expired")
        if self.overlap and self.stop.is_set():
            raise _Stopped()
        path = self.plan.tools[command[0]][0] if program is None else program
        self._verify_tools()
        if kind is not None:
            step = {"platform": self.plan.platform, "kind": kind, "tool": command[0]}
            label = title or kind
        elif shared:
            # 0.23: once for every platform of the build.
            step = {"platform": "any", "kind": f"shared-{index}", "tool": command[0]}
            total = len(self.plan.shared_commands)
            label = f"shared command {index}/{total} ({command[0]})"
        else:
            step = {
                "platform": self.plan.platform,
                "kind": f"command-{index}",
                "tool": command[0],
            }
            label = f"{self.plan.platform} command {index}/{self.total} ({command[0]})"
        target = self.shared_target if shared else self.target
        log = self.logs[shared]
        reused: dict[str, Any] | None = None
        if kind is None and not repaired:
            # 0.103.0: a stored output of a development run, instead of the run.
            listed = self.plan.shared_reuse if shared else self.plan.reuse
            reuse = listed[index - 1] if listed else None
            if reuse is not None:
                start = self._offset()
                began = time.monotonic()
                reused = self._reuse(reuse, cwd, env, label, log)
                if reused["outcome"] == "reused":
                    self.steps.append(
                        {
                            **step,
                            "state": "succeeded",
                            "exit_code": None,
                            "seconds": round(time.monotonic() - began, 3),
                            "start_seconds": start,
                            "reuse": reused,
                        }
                    )
                    return
        log.line(f"### {label} started")
        log.say(f"[piceli] {label}: running")
        tail = OutputTail()

        def output(stream: str, block: bytes) -> None:
            log.feed(stream, block)
            tail.feed(block)

        # 0.78.0: overlapped, the other side's failure stops this command.
        # 0.114.0: in a group, so does another platform's failure.
        stoppable = self.overlap or self.group is not None
        stop: dict[str, Any] = (
            {"cancel": self.stop} if stoppable and self._runner_stops else {}
        )
        start = self._offset()
        self._say_step("started", {**step, "start_seconds": start})
        with StepMemory() as memory:  # 0.143.0
            receipt, stdout, stderr = self.runner(
                [str(path), *command[1:]],
                cwd,
                ProcessLimits(self.spec.timeout_seconds, PROCESS_OUTPUT_BUDGET),
                dict(env),
                self.grant.expires_at,
                on_output=output,
                **stop,
            )
        if not tail.data:  # a runner that only returns the output
            tail.feed(bytes(stdout or b"") + bytes(stderr or b""))
        self._verify_tools()
        state = receipt["state"]
        seconds = round(float(receipt["seconds"]), 3)
        cold = self.cold.pop(shared, None)
        self.steps.append(
            {
                **step,
                "state": state,
                "exit_code": receipt["exit_code"],
                "seconds": seconds,
                "start_seconds": start,
                **({"reuse": reused} if reused is not None else {}),
                **memory.record(),
                **({"cache": cold} if cold else {}),
            }
        )
        log.end_step()
        if self.overlap and self.stop.is_set() and state == "cancelled":
            text = f"[piceli] {label}: stopped after {seconds}s" + (
                f" because {self.failing} failed" if self.failing else ""
            )
            log.line(f"### {text}")
            log.say(text)
            raise _Stopped()
        if self.group is not None and self.stop.is_set() and state == "cancelled":
            # 0.114.0: another platform failed (or the build was cancelled).
            text = f"[piceli] {label}: stopped after {seconds}s"
            log.line(f"### {text}")
            log.say(text)
            raise BuildSpecError(
                "cancelled", "build cancelled", steps=tuple(self.steps)
            )
        log.line(f"### {label} {state} {seconds}s")
        log.say(f"[piceli] {label}: {state} in {seconds}s")
        if state != "succeeded":
            from piceli.dev.pod import clear_crates, clear_incremental, corrupt_crates

            crates, damage = (
                corrupt_crates(list(tail.recent))
                if state != "timed-out" and not repaired
                else ([], None)
            )
            if crates or damage == "incremental":
                # 0.19: a damaged cached artifact (a loader or link failure),
                # not the code: clear those crates and run the step once more.
                # 0.20: an ICE in rustc's incremental state: drop incremental/.
                removed = (
                    clear_incremental(target)
                    if damage == "incremental"
                    else clear_crates(target, crates)
                )
                log.say(
                    f"[piceli] {label}: corrupted cache ({damage}): cleared "
                    f"{', '.join(crates)} ({removed} entries); running once more"
                )
                self.steps[-1]["repaired"] = {"kind": damage, "crates": crates}
                self._command(
                    index,
                    command,
                    cwd,
                    env,
                    repaired=True,
                    shared=shared,
                    program=program,
                    kind=kind,
                    title=title,
                )
                return
            code = "build-timed-out" if state == "timed-out" else "build-failed"
            secrets = [value for key, value in env.items() if _SECRET_NAME.search(key)]
            if self.overlap:
                self._stop(label)  # 0.78.0: stop the other side now
            raise BuildSpecError(
                code,
                f"host build step failed: {label}"
                if self.overlap
                else "host build step failed",
                steps=tuple(self.steps),
                output_tail=tail.text(secrets),
                first_error=tail.first_error(secrets),
            )

    def _reuse(
        self,
        reuse: CommandReuse,
        cwd: Path,
        env: Mapping[str, str],
        label: str,
        log: Any,
    ) -> dict[str, Any]:
        """0.103.0: copy a stored output into ``reuse_into`` when the build
        host has one for this step's key; the step's ``reuse``."""
        from piceli.dev import outputs

        default = reuse.context or self.spec.contexts[0].name
        wanted: dict[str, list[str]] = {}
        for read in reuse.reads:  # 0.105.0: "CONTEXT:PATH" or a bare PATH
            named, path = outputs.split_read(read)
            wanted.setdefault(named or default, []).append(path)
        entries: list[tuple[str, str, bool]] = []
        for context, paths in wanted.items():
            entries += outputs.prefixed(
                (
                    (item.path, item.sha256.removeprefix("sha256:"), item.executable)
                    for item in self.plan.contexts[context].files
                    if outputs.under(item.path, paths)
                ),
                None if context == default else context,
            )
        digest = outputs.reads_digest(entries)
        toolchain, said = self._reuse_toolchain(reuse, cwd, env)
        if said:
            log.line(f"### {label}: {said}")
            log.say(f"[piceli] {label}: {said}")
        key = outputs.key(
            reuse.name,
            digest,
            reuse.command,
            reuse.profile,
            dict(reuse.env),
            toolchain,
        )
        found: dict[str, Any] = {"name": reuse.name, "key": key, "outcome": "built"}
        root = os.environ.get(outputs.OUTPUTS_ENV)
        entry, waited = (
            self._stored_or_made(Path(root), reuse.name, key, label, log)
            if root
            else (None, {})
        )
        found.update(waited)
        after = (
            f", after waiting {waited['waited_seconds']:.0f}s for run "
            f"{waited['waited_for']}"
            if waited
            else ""
        )
        why = f"no stored output for key {key[:16]}{after}"
        if entry is not None:
            into = cwd.joinpath(*PurePosixPath(reuse.into).parts)
            if reuse.into.partition("/")[0] == _TARGET_PREFIX:
                rest = reuse.into.partition("/")[2]
                into = Path(env["CARGO_TARGET_DIR"]).joinpath(
                    *PurePosixPath(rest).parts
                )
            try:
                # 0.105.0: a directory output replaces the directory whole.
                outputs.replace_into(entry, into)
                found["outcome"] = "reused"
            except OSError as error:
                if waited:
                    found["waited_outcome"] = "not-copied"
                why = (
                    f"the stored output for key {key[:16]} could not be copied "
                    f"({type(error).__name__})"
                )
        text = (
            f"{label}: reused {reuse.name} (key {key[:16]}{after})"
            if found["outcome"] == "reused"
            else f"{label}: built {reuse.name} ({why})"
        )
        log.line(f"### {text}")
        log.say(f"[piceli] {text}")
        return found

    def _reuse_wait_limit(self) -> float:
        """0.124.0: how long a step waits for a run at most: its command's
        time limit, and half of the time the build has left."""
        left = max(0.0, self.grant.expires_at - time.time())
        return min(float(self.spec.timeout_seconds), left / 2)

    def _stored_or_made(
        self, root: Path, name: str, key: str, label: str, log: Any
    ) -> tuple[Path | None, dict[str, Any]]:
        """0.124.0: the stored entry of ``name`` at ``key``; while a live run
        is making it, wait for that run. Then what was waited for and how
        long (``{}``: nothing). A cancelled build stops waiting."""
        from piceli.dev import outputs

        began = time.monotonic()
        limit = self._reuse_wait_limit()
        run: str | None = None
        told = 0.0
        while True:
            # Who makes it is read before the store: a run that finishes
            # between the two has stored its output already.
            maker = outputs.making(root, name, key)
            entry = outputs.lookup(root, name, key)
            waited = time.monotonic() - began
            if entry is not None or maker is None or waited >= limit:
                break
            text = ""
            if maker != run:
                run, told = maker, waited
                text = f"waiting for run {maker}, which is making {name}"
            elif waited - told >= REUSE_SAY_SECONDS:
                told = waited
                text = f"still waiting for run {maker} ({waited:.0f}s)"
            if text:
                text = f"{label}: {text} (key {key[:16]})"
                log.line(f"### {text}")
                log.say(f"[piceli] {text}")
            self.stop.wait(REUSE_POLL_SECONDS)
            if self.stop.is_set() and self.overlap:
                raise _Stopped()
            if self.stop.is_set() or (self.cancel is not None and self.cancel.is_set()):
                raise BuildSpecError(
                    "cancelled", "build cancelled", steps=tuple(self.steps)
                )
        if run is None:
            return entry, {}
        return entry, {
            "waited_for": run,
            "waited_seconds": round(waited, 3),
            "waited_outcome": "taken"
            if entry is not None
            else "maker-ended"
            if maker is None
            else "gave-up",
        }

    def _reuse_toolchain(
        self, reuse: CommandReuse, cwd: Path, env: Mapping[str, str]
    ) -> tuple[str | None, str]:
        """0.105.0: the toolchain version in the key, from ``reuse_toolchain``
        (its output's digest), and what to say when it is declared but cannot
        be read: the key is then made without it, so put the version in
        ``reuse_command``."""
        if reuse.toolchain is None:
            return None, ""
        from piceli.dev import outputs

        unread = (
            f"toolchain version not read ({reuse.toolchain[0]}); the key is made "
            "without it: put the version in reuse_command"
        )
        pinned = self.plan.tools.get(reuse.toolchain[0])
        if pinned is None:  # only a declared (pinned) tool is run
            return None, unread
        try:
            receipt, stdout, _stderr = self.runner(
                [str(pinned[0]), *reuse.toolchain[1:]],
                cwd,
                ProcessLimits(60, 1 << 16),
                dict(env),
                self.grant.expires_at,
            )
        except OSError:
            return None, unread
        self._verify_tools()
        if receipt.get("state") != "succeeded" or not (stdout or b"").strip():
            return None, unread
        return outputs.toolchain_digest(bytes(stdout)), ""

    def _verify_tools(self) -> None:
        for _, pin in self.plan.tools.values():
            try:
                pin.verify()
            except (OSError, ValueError):
                raise BuildSpecError(
                    "tool-pin-mismatch", "a host tool changed", steps=tuple(self.steps)
                ) from None

    def _verify_consumed(self) -> None:
        for context in self.spec.contexts:
            try:
                verify_staged(
                    self.plan.context_roots[context.name],
                    self.plan.contexts[context.name],
                )
            except BuildContextError as error:
                raise BuildSpecError(error.code, str(error)) from None
        origin = self.spec.origin
        if origin is not None:
            try:
                same = (
                    HostBuildSpec.from_toml(origin).spec_sha256 == self.spec.spec_sha256
                )
            except BuildSpecError:
                same = False
            if not same:
                raise BuildSpecError("spec-changed", "build spec changed")

    # -------------------------------------------------------------- images
    def _source(self, root: Path, path: str) -> Path:
        source = root.joinpath(*PurePosixPath(path).parts)
        try:
            resolved = source.resolve(strict=True)
        except OSError:
            raise BuildSpecError(
                "host-output-missing",
                f"the build produced no {path!r} for its outputs",
                steps=tuple(self.steps),
            ) from None
        if not resolved.is_relative_to(root.resolve()):
            raise BuildSpecError(
                "host-output-missing", "an image file leaves its directory"
            )
        return source

    def _image(
        self, image: HostImage, images_dir: Path, bases: dict[str, BaseImage]
    ) -> dict[str, Any]:
        platform, epoch = self.plan.platform, self.spec.source_date_epoch
        base = None
        if image.base is not None:
            key = image.base.ref
            if key not in bases:
                self.log.say(f"[piceli] base {image.base.image}: pulling by digest")
                bases[key] = pull_base(
                    key,
                    platform,
                    self.store,
                    client_factory=self.client_factory,
                    cancel=self.cancel,
                )
            base = bases[key]
        layers: list[tuple[Descriptor, str]] = []
        files: list[tuple[str, str, int]] = []
        #: 0.83.0: the layer of each file mapping, by its container path.
        mappings: list[dict[str, str]] = []
        if image.dirs:
            entries = [
                LayerEntry(str(parent), "dir", 0o755)
                for item in image.dirs
                for parent in reversed(PurePosixPath(item.path).parents)
                if str(parent) != "."
            ] + [
                LayerEntry(item.path, "dir", item.mode, uid=item.uid, gid=item.gid)
                for item in image.dirs
            ]
            written = write_layer(self.store, entries, mtime=epoch, cancel=self.cancel)
            layers.append((written.descriptor, "directories"))
        sources = (
            [(self.stage, src, dest) for src, dest in image.files]
            + [(self.target, src, dest) for src, dest in image.target_files]
            + [(self.shared_target, src, dest) for src, dest in image.shared_files]
        )
        for root, src, dest in sorted(sources, key=lambda item: item[2]):
            entries = collect(self._source(root, src), dest)
            written = write_layer(self.store, entries, mtime=epoch, cancel=self.cancel)
            layers.append((written.descriptor, f"copy {dest}"))
            mappings.append({"mapping": dest, "digest": written.descriptor.digest})
            files.extend(written.files)
        built = assemble(
            self.store,
            base,
            layers,
            ImageSettings(
                entrypoint=image.entrypoint,
                cmd=image.cmd,
                user=image.user,
                workdir=image.workdir,
                env=image.env,
                labels=image.labels,
            ),
            platform,
            epoch=epoch,
        )
        archive = write_archive(self.store, built, images_dir / f"{image.name}.oci.tar")
        with archive.open("rb") as stream:
            push = scan_image_stream(stream, max_bytes=MAX_ARCHIVE_BYTES)
        if (
            push.config_digest != built.config.digest
            or push.manifest_digest != built.manifest.digest
            or "/".join(push.platform.split("/")[:2]) != platform
        ):
            raise BuildSpecError(
                "host-build-invalid", "assembled image is inconsistent"
            )
        own = {item.digest for item, _ in layers}
        self.log.say(
            f"[piceli] image {image.name}: {built.manifest.digest[7:19]} "
            f"({len(built.layers)} layers, {len(own)} built here)"
        )
        return {
            "image_id": built.config.digest,
            "digest": built.manifest.digest,
            "manifest_size": built.manifest.size,
            "platform": platform,
            "ref": f"{image.repository}@{built.manifest.digest}",
            "archive": f"images/{image.name}.oci.tar",
            "size_bytes": sum(item.size for item in built.layers) + built.config.size,
            "base": (
                {"reference": base.reference, "manifest": base.manifest_digest}
                if base is not None
                else None
            ),
            "layers": [
                {
                    "digest": item.digest,
                    "diff_id": item.diff_id,
                    "size": item.size,
                    "origin": "build" if item.digest in own else "base",
                }
                for item in built.layers
            ],
            # 0.83.0: one layer per declared file mapping (the run's
            # summary and the deploy history list them).
            "mappings": mappings,
            "files": [
                {"path": "/" + path, "sha256": sha, "size": size}
                for path, sha, size in sorted(files)
            ],
        }
