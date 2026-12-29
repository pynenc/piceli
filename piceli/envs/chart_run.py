"""One deploy of a chart environment: ``helm upgrade --install`` with Piceli's
plan, approval, recovery and readiness wait around it.

:func:`run_chart` does the work of :func:`piceli.envs.chart.chart_up`, under
the lock of the environment's state directory:

1. **Prepare** a private directory (0700): the chart archive, the plain values,
   the values read from Secrets (0600) and Helm's own cache, config and data
   directories. It is removed on every exit; what a ``SIGKILL`` left is removed
   when the next run starts.
2. **Look** at the release (``helm history``). A revision left pending by a
   killed run of this environment is recovered; any other pending revision is
   ``chart-release-busy``.
3. **Plan**: a server-side dry run, compared object by object with the
   manifest Helm stored for the deployed revision. Secrets appear by name only.
   The hash covers the chart's files, the plain values, the uid and
   resourceVersion of the values Secrets, the deployed revision and the list of
   objects and hooks; never rendered content, which a ``lookup`` or a random
   value may change at each render.
4. **Apply** when approved, then **wait** for the workloads itself (never Helm's
   ``--wait``), so a workload expected not ready is not waited for and a failure
   says why its pods do not start.
5. **Check**, and on a failure ``helm rollback`` when the declaration asks.

**Unchanged** means: the deployed revision is the last one and this environment
wrote it with the same chart files, plain values and values Secrets; the dry run
renders exactly the manifest Helm stored for it; every object still exists and
every workload it waits for is ready. Then Helm is not run. A field somebody
edited by hand is not noticed; the plan's notes say so.

**What Piceli records** (``chart.json`` in the state directory, no value and no
digest of a secret value): the revision it is about to write, before Helm
starts, and the one it deployed. That is how it knows a pending revision is its
own.

Importing this module is side-effect free.
"""

from __future__ import annotations

import base64
import binascii
import fcntl
import json
import os
import shutil
import signal
import socket
import tempfile
import threading
import time
import uuid
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, Protocol

from piceli.envs.model import EnvError
from piceli.k8s.ops.diagnosis import (
    WORKLOAD_KINDS,
    document,
    human_lines,
    redact,
    secret_needles,
)
from piceli.k8s.ops.expect_ready import EXPECT_READY_ANNOTATION, WAITED_WORKLOADS
from piceli.pipeline.compose import canonical, digest

if TYPE_CHECKING:
    from piceli.envs.chart import ChartRequest
    from piceli.k8s.forward_watchdog import ParentWatchdog

RESULT_SCHEMA = "piceli.env-result.v1"
PLAN_SCHEMA = "piceli.chart-plan.v1"
RECORD_SCHEMA = "piceli.chart-record.v1"
EVENT_SCHEMA = "piceli.deploy-event.v1"
RECORD_NAME = "chart.json"
#: Longest time of a Helm command that only reads (history, plan).
READ_SECONDS = 180.0
#: Bytes a Helm command may print (a release holds its chart).
MAX_OUTPUT = 16 * 1024 * 1024
#: Seconds between two looks at the workloads, and between two diagnoses.
POLL_SECONDS = 1.0
DIAGNOSE_SECONDS = 2.0
#: How long the workloads must stay ready. A container without a readiness probe
#: counts as ready from its start, also when it crashes a moment later.
STEADY_SECONDS = 3.0
CRASH_RESTARTS = 3
#: How long a run waits for the Helm process of a run that was killed.
ORPHAN_SECONDS = 15.0
MAX_MESSAGE = 2000
MAX_RECOVERIES = 20
KEEP = "helm.sh/resource-policy"
HOOK = "helm.sh/hook"
#: Kinds whose removal Piceli never counts as a routine prune: their data goes.
HOLDS_DATA = frozenset({"PersistentVolumeClaim", "PersistentVolume", "Secret"})
DRIFT_NOTE = (
    "compared with the manifest of the deployed revision, not with the live "
    "objects: a change made by hand is not shown"
)


def _temporary_root() -> Path:
    """In memory when ``piceli gitops enable`` mounted a directory for it."""
    from piceli.envs.chart_rules import TMPDIR_ENV

    return Path(os.environ.get(TMPDIR_ENV) or tempfile.gettempdir())


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds").replace("+00:00", "Z")


def _plain(value: Any) -> Any:
    if isinstance(value, Mapping):
        return {str(key): _plain(item) for key, item in value.items()}
    if isinstance(value, list | tuple):
        return [_plain(item) for item in value]
    return value


# ------------------------------------------------------------------ cluster


@dataclass(frozen=True, repr=False)
class SecretObject:
    """A Secret of the namespace: its identity and its values (never printed)."""

    uid: str
    resource_version: str
    data: Mapping[str, str]


class ChartCluster(Protocol):
    """The reads a chart deploy makes itself (Helm does every write)."""

    def secret(self, name: str) -> SecretObject | None: ...

    def cluster_scoped(self, api_version: str, kind: str) -> bool | None:
        """``None`` when the API server does not know the kind."""
        ...

    def get(
        self, api_version: str, kind: str, name: str, *, cluster: bool
    ) -> dict[str, Any] | None:
        """The live object, or ``None``. :raises ProviderError:"""
        ...

    def ready(self, manifest: Mapping[str, Any]) -> bool: ...

    def diagnose(
        self, manifest: Mapping[str, Any], known: Sequence[str], *, final: bool
    ) -> dict[str, Any] | None: ...

    def close(self) -> None: ...


class ProviderCluster:
    """:class:`ChartCluster` over the provider every release uses."""

    def __init__(self, provider: Any, close: Callable[[], None] | None = None) -> None:
        self.provider = provider
        self._close = close

    def _identity(self, api_version: str, kind: str, name: str, cluster: bool) -> Any:
        from piceli.k8s.ops.discovery import ResourceIdentity

        namespace = "" if cluster else self.provider.target.namespace
        return ResourceIdentity(api_version, kind, namespace, name)

    def secret(self, name: str) -> SecretObject | None:
        found = self.get("v1", "Secret", name, cluster=False)
        if found is None:
            return None
        metadata = found["metadata"]
        return SecretObject(
            str(metadata.get("uid") or ""),
            str(metadata.get("resourceVersion") or ""),
            dict(found.get("data") or {}),
        )

    def cluster_scoped(self, api_version: str, kind: str) -> bool | None:
        from piceli.k8s.ops.discovery import ApiResource, ResourceScope, ResourceType

        found = self.provider.discover_api_resource(
            self.provider.target, ResourceType(api_version, kind)
        )
        if not isinstance(found, ApiResource):
            return None
        return found.scope is ResourceScope.CLUSTER

    def get(
        self, api_version: str, kind: str, name: str, *, cluster: bool
    ) -> dict[str, Any] | None:
        found = self.provider.get(self._identity(api_version, kind, name, cluster))
        return None if found is None else dict(found.manifest)

    def ready(self, manifest: Mapping[str, Any]) -> bool:
        from piceli.k8s.ops.discovery import (
            DiscoveredResource,
            ReadinessStatus,
            ResourceScope,
        )

        resource = DiscoveredResource.from_manifest(
            manifest, scope=ResourceScope.NAMESPACED
        )
        return self.provider.readiness(resource).status is ReadinessStatus.READY

    def diagnose(
        self, manifest: Mapping[str, Any], known: Sequence[str], *, final: bool
    ) -> dict[str, Any] | None:
        from piceli.k8s.ops.diagnosis import diagnose_workload

        try:
            return diagnose_workload(
                self.provider,
                manifest,
                crash_restarts=CRASH_RESTARTS,
                known=lambda: known,
                deadline=time.monotonic() + 20,
                final=final,
            )
        except Exception:  # unreadable pods (rights, API errors): keep waiting
            return None

    def close(self) -> None:
        if self._close is not None:
            self._close()


def connect(request: ChartRequest) -> ChartCluster:
    """The namespace of ``request``, through its explicit kubeconfig and context.

    :raises EnvError: ``env-cluster-unavailable`` or the factory's own code.
    """
    from piceli.cli_contract import error_code
    from piceli.k8s.ops.provider_factory import KubeconfigTarget, build_provider

    try:
        binding = build_provider(
            KubeconfigTarget(
                request.kubeconfig.absolute(), request.context, request.namespace
            ),
            field_manager="piceli-chart",
            owner_id=f"{request.app}-{request.env}",
        )
    except (OSError, ValueError) as error:
        raise EnvError(
            error_code(error, "env-cluster-unavailable"), str(error), failed=True
        ) from None
    return ProviderCluster(binding.provider, binding.close)


# --------------------------------------------------------------------- helm


@dataclass(frozen=True, repr=False)
class Output:
    """What one Helm command did. Its text may hold secret values."""

    state: str  # succeeded, failed, timed-out, output-limit
    stdout: str
    stderr: str

    @property
    def ok(self) -> bool:
        return self.state == "succeeded"


class _Stop:
    """The ``cancel`` of a Helm process: a signal to this run, or its time limit.

    Both end Helm with SIGTERM first, so it can mark its revision failed.
    """

    def __init__(self, signalled: threading.Event, seconds: float) -> None:
        self.signalled = signalled
        self.deadline = time.monotonic() + seconds

    def is_set(self) -> bool:
        return self.signalled.is_set() or time.monotonic() >= self.deadline


def _interrupted() -> EnvError:
    return EnvError(
        "chart-interrupted",
        "the run was asked to stop; the next run of this environment continues "
        "or recovers the release",
        failed=True,
    )


class Helm:
    """The ``helm`` program for one release, with nothing ambient.

    Arguments hold names and paths only. The environment is ``PATH`` and Helm's
    own directories in the private one, which exists while :meth:`workspace` is
    entered.
    """

    def __init__(
        self,
        request: ChartRequest,
        stop: threading.Event,
        watchdog: ParentWatchdog,
    ) -> None:
        program = shutil.which("helm", path=os.environ.get("PATH") or os.defpath)
        if program is None:
            raise EnvError(
                "chart-helm-missing",
                "the helm program is not on PATH; a chart environment runs it",
            )
        self.program = os.path.abspath(program)
        self.request = request
        self.stop = stop
        self.watchdog = watchdog
        self.work: Path | None = None
        self._known: tuple[str, ...] = ()
        self._short = False
        # The name says which environment made it, so that only that
        # environment's next run (it holds the lock) removes a left-over.
        key = digest(str(request.state_dir.absolute())).removeprefix("sha256:")[:8]
        self.purpose = f"chart-{key}"

    # ----------------------------------------------------------- workspace
    def clear_leftovers(self) -> None:
        """Remove what a killed run of this environment left (secret values)."""
        from piceli.tempfiles import PREFIX, is_temporary

        for path in _temporary_root().glob(f"{PREFIX}{self.purpose}-*"):
            if is_temporary(path.name) and not path.is_symlink():
                shutil.rmtree(path, ignore_errors=True)

    @contextmanager
    def workspace(self) -> Iterator[Path]:
        from piceli.tempfiles import temporary_directory

        with temporary_directory(self.purpose, dir=_temporary_root()) as path:
            for name in ("home", "cache", "config", "data"):
                (path / name).mkdir(mode=0o700)
            self.work = path
            try:
                yield path
            finally:
                self.work = None

    def write(self, name: str, content: bytes) -> str:
        """A file of the workspace, 0600 from its first byte."""
        assert self.work is not None
        path = self.work / name
        with os.fdopen(
            os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb"
        ) as stream:
            stream.write(content)
        return str(path)

    # ----------------------------------------------------------- redaction
    def hide(self, values: Iterable[str]) -> None:
        """Values never to show: as they are, quoted, and in base64."""
        forms: set[str] = set()
        for value in values:
            text = value.strip()
            if not text:
                continue
            if len(text) < 4:
                self._short = True
            for form in {value, text}:
                forms.add(json.dumps(form)[1:-1])
                forms.add(base64.b64encode(form.encode()).decode())
                forms.add(form)
        self._known = secret_needles([list(self._known), sorted(forms)])

    @property
    def known(self) -> tuple[str, ...]:
        return self._known

    def message(self, output: Output) -> str:
        """Helm's own words, without a secret value (bounded)."""
        if output.state == "output-limit":
            return "helm printed more than Piceli reads"
        if self._short:
            return (
                "helm's message is withheld: a secret value of fewer than 4 "
                "characters cannot be removed from it safely"
            )
        text = output.stderr
        for value in self._known:
            text = text.replace(value, "[REDACTED]")
        if self.work is not None:
            text = text.replace(str(self.work), "<temporary>")
        lines = [line for line in text.splitlines() if line.strip()]
        first = next(
            (i for i, line in enumerate(lines) if line.startswith("Error:")),
            max(0, len(lines) - 10),
        )
        cleaned = "\n".join(
            redact(line, self._known, limit=1000) for line in lines[first:]
        )
        return cleaned[:MAX_MESSAGE] or "helm gave no message"

    # ----------------------------------------------------------------- run
    def _environment(self) -> dict[str, str]:
        assert self.work is not None
        return {
            "PATH": os.environ.get("PATH") or os.defpath,
            "HOME": str(self.work / "home"),
            "HELM_CACHE_HOME": str(self.work / "cache"),
            "HELM_CONFIG_HOME": str(self.work / "config"),
            "HELM_DATA_HOME": str(self.work / "data"),
            "HELM_DRIVER": "secret",
            "HELM_NO_PLUGINS": "1",
        }

    def run(
        self,
        *arguments: str,
        seconds: float = READ_SECONDS,
        started: Callable[[int], None] | None = None,
    ) -> Output:
        """:raises EnvError: ``chart-interrupted`` when this run is ended."""
        from piceli.artifacts.process import ProcessLimits, _run_process

        assert self.work is not None
        request = self.request
        pids: list[int] = []

        def begun(pid: int) -> None:
            pids.append(pid)
            self.watchdog.add(pid)  # Helm ends when this process is killed
            if started is not None:
                started(pid)

        seconds = min(max(seconds, 1.0), 3500.0)
        stop = _Stop(self.stop, seconds)
        try:
            receipt, stdout, stderr = _run_process(
                [
                    self.program,
                    *arguments,
                    "--namespace",
                    request.namespace,
                    "--kubeconfig",
                    str(request.kubeconfig.absolute()),
                    "--kube-context",
                    request.context,
                ],
                self.work,
                ProcessLimits(seconds + 60, MAX_OUTPUT),
                cancel=stop,  # type: ignore[arg-type]
                environment=self._environment(),
                on_start=begun,
            )
        except OSError:
            raise EnvError(
                "chart-helm-missing", "the helm program on PATH does not start"
            ) from None
        finally:
            for pid in pids:
                self.watchdog.remove(pid)
        state = str(receipt["state"])
        if self.stop.is_set() and state != "succeeded":
            raise _interrupted()
        return Output(
            "timed-out" if state == "cancelled" else state,
            stdout.decode(errors="replace"),
            stderr.decode(errors="replace"),
        )


# ------------------------------------------------------------------ release


@dataclass(frozen=True)
class Revision:
    """One line of ``helm history``."""

    number: int
    status: str
    chart: str

    @property
    def pending(self) -> bool:
        return self.status.startswith("pending-") or self.status == "uninstalling"


@dataclass(frozen=True)
class Release:
    """The revisions Helm knows, oldest first (empty: not installed)."""

    revisions: tuple[Revision, ...] = ()

    @property
    def last(self) -> Revision | None:
        return self.revisions[-1] if self.revisions else None

    def newest(self, *statuses: str) -> Revision | None:
        return next(
            (item for item in reversed(self.revisions) if item.status in statuses),
            None,
        )

    @property
    def working(self) -> Revision | None:
        """The newest revision that was deployed (``None``: never)."""
        return self.newest("deployed") or self.newest("superseded")

    @property
    def installed(self) -> bool:
        return self.last is not None and self.last.status != "uninstalled"

    @property
    def base(self) -> Revision | None:
        """The revision Helm compares an upgrade with."""
        last = self.last
        if last is None or last.status == "uninstalled":
            return None
        if last.status == "deployed":
            return last
        if last.pending:
            return self.working or last
        return self.newest("deployed") or last

    @property
    def next(self) -> int:
        return 1 if self.last is None else self.last.number + 1


@dataclass
class Plan:
    """One plan of a chart deploy (see the module docstring)."""

    hash: str
    content: str  # the hash without the release's state
    state: dict[str, Any]  # the release's state in the hash
    release: Release
    base: Revision | None  # None: nothing was ever deployed
    inputs: dict[str, Any]
    stage: dict[str, Any]
    actions: list[dict[str, Any]]  # what the approval policy judges
    waited: list[dict[str, Any]] = field(repr=False)
    broken: list[dict[str, Any]] = field(repr=False)
    recovery: dict[str, Any] | None = None
    unchanged: bool = False


def _numbers(writing: Mapping[str, Any]) -> tuple[Any, ...]:
    """The revision a record says it writes, and the one it recovers."""
    return writing.get("revision"), writing.get("over")


def _group(manifest: Mapping[str, Any]) -> str:
    return str(manifest["apiVersion"]).rpartition("/")[0]


def _annotations(manifest: Mapping[str, Any]) -> Mapping[str, Any]:
    found = (manifest.get("metadata") or {}).get("annotations")
    return found if isinstance(found, Mapping) else {}


def _workload(manifest: Mapping[str, Any]) -> bool:
    return (manifest["apiVersion"], manifest["kind"]) in WAITED_WORKLOADS


def _name(manifest: Mapping[str, Any]) -> str:
    return f"{manifest['kind']}/{manifest['metadata']['name']}"


def _runs(
    hooks: Iterable[tuple[dict[str, Any], tuple[str, ...]]],
) -> list[tuple[dict[str, Any], tuple[str, ...]]]:
    """The hooks of a deploy: all but the chart's tests."""
    return [item for item in hooks if set(item[1]) - {"test", "test-success"}]


class _Run:
    """One call of :func:`run_chart` (it holds the environment's lock)."""

    def __init__(
        self,
        request: ChartRequest,
        *,
        approve: str | None,
        approve_if_policy: bool,
        plan_only: bool,
        on_event: Callable[[Any], None] | None,
        checks: Callable[[], Mapping[str, Any]] | None,
        say: Callable[[str], None],
        cluster: ChartCluster,
        helm: Helm,
        stop: threading.Event,
    ) -> None:
        from piceli.gitops.config import parse_duration

        self.request = request
        self.approve = approve
        self.approve_if_policy = approve_if_policy
        self.plan_only = plan_only
        self.on_event = on_event
        self.checks = checks
        self.say = say
        self.cluster = cluster
        self.helm = helm
        self.stop = stop
        self.release_name = request.install.release
        self.timeout = float(parse_duration(request.install.timeout))
        self.deadline = time.monotonic() + self.timeout
        self.chart_digest = digest(
            {
                path: digest(base64.b64encode(body).decode())
                for path, body in request.bundle.files.items()
            }
        )
        stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%S%fZ")
        self.run_id = f"{stamp}-{uuid.uuid4().hex[:8]}"
        self.record = self._read_record()
        self.files: tuple[str, ...] = ()
        self.inputs: dict[str, Any] = {}
        self.recovered: dict[str, Any] | None = None
        self.decision: Any = None
        self.scopes: dict[tuple[str, str], bool] = {}
        #: Set once Helm writes for this plan: what a failure rolls back to.
        self.applying = False
        self.before: int | None = None
        self.finishing = False  # an earlier run made this plan's write

    # -------------------------------------------------------------- record
    @property
    def _record_path(self) -> Path:
        return self.request.state_dir / RECORD_NAME

    def _read_record(self) -> dict[str, Any]:
        fresh = {
            "schema": RECORD_SCHEMA,
            "release": self.release_name,
            "namespace": self.request.namespace,
        }
        try:
            found = json.loads(self._record_path.read_text())
        except (OSError, ValueError):
            return fresh
        same = isinstance(found, dict) and all(
            found.get(key) == value for key, value in fresh.items()
        )
        return found if same else fresh

    def _save(self, **values: Any) -> None:
        from piceli.pipeline.journal import write_private

        for key, value in values.items():
            if value is None:
                self.record.pop(key, None)
            else:
                self.record[key] = value
        write_private(
            self._record_path, json.dumps(self.record, sort_keys=True, indent=2)
        )

    def _settle(self, state: str) -> None:
        deployed = self.record.get("deployed")
        if deployed and deployed.get("state") != state:
            self._save(deployed={**deployed, "state": state})

    def _writing(self, action: str, **values: Any) -> None:
        """Say which revision Helm is about to write, before it starts."""
        self._save(
            writing={
                "action": action,
                "run_id": self.run_id,
                "commit": self.request.commit,
                "at": _now(),
                **values,
            }
        )

    def _started(self, pid: int) -> None:
        self._save(
            writing={
                **self.record["writing"],
                "process": {"pid": pid, "host": socket.gethostname()},
            }
        )

    def _await_orphan(self) -> None:
        """Helm of a killed run gets SIGTERM from its watchdog: let it end."""
        process = (self.record.get("writing") or {}).get("process") or {}
        pid = process.get("pid")
        if type(pid) is not int or pid <= 1 or process["host"] != socket.gethostname():
            return
        end = time.monotonic() + ORPHAN_SECONDS
        while time.monotonic() < end and not self.stop.is_set():
            try:
                os.killpg(pid, 0)
            except OSError:
                return
            time.sleep(0.1)

    # -------------------------------------------------------------- events
    def _emit(
        self, stage: str, state: str, detail: Mapping[str, Any] | None = None
    ) -> None:
        if self.on_event is None:
            return
        self.on_event(
            {
                "schema": EVENT_SCHEMA,
                "event": "stage",
                "run_id": self.run_id,
                "stage": stage,
                "state": state,
                "at": _now(),
                **({"detail": json.loads(canonical(detail))} if detail else {}),
            }
        )

    # -------------------------------------------------------------- inputs
    def _secret_values(self) -> tuple[dict[str, Any], list[dict[str, Any]]]:
        """The value tree of ``secret_values`` and the Secrets' identities."""
        from piceli.k8s.ops.kubernetes_provider import ProviderError

        tree: dict[str, Any] = {}
        identities = []
        for item in self.request.install.secret_values:
            try:
                found = self.cluster.secret(item.secret)
            except ProviderError as error:
                raise EnvError(
                    "env-cluster-unavailable",
                    f"cannot read the Secret {item.secret} ({error.category})",
                    failed=True,
                ) from None
            if found is None:
                raise EnvError(
                    "chart-secret-missing",
                    f"the Secret {item.secret} named by secret_values does not "
                    f"exist in the namespace {self.request.namespace}",
                )
            for key, path in sorted(item.keys.items()):
                try:
                    raw = base64.b64decode(found.data[key], validate=True).decode()
                except KeyError:
                    raise EnvError(
                        "chart-secret-missing",
                        f"the Secret {item.secret} has no key {key!r}",
                    ) from None
                except (binascii.Error, ValueError):
                    raise EnvError(
                        "chart-secret-missing",
                        f"the key {key!r} of the Secret {item.secret} is not text",
                    ) from None
                self.helm.hide([raw])
                *parents, leaf = path.split(".")
                node = tree
                for part in parents:
                    node = node.setdefault(part, {})
                    if not isinstance(node, dict):
                        break
                if not isinstance(node, dict) or leaf in node:
                    raise EnvError(
                        "env-config-invalid",
                        f"secret_values sets the value {path} twice",
                    )
                node[leaf] = raw
            identities.append(
                {
                    "name": item.secret,
                    "uid": found.uid,
                    "resource_version": found.resource_version,
                    "keys": dict(sorted(item.keys.items())),
                }
            )
        return tree, identities

    def _prepare(self) -> None:
        """The files Helm reads, and what identifies them."""
        values = _plain(self.request.install.values)
        secret, identities = self._secret_values()
        bundle = self.request.bundle
        chart = self.helm.write(bundle.archive_name, bundle.archive())
        # JSON is YAML that no parser reads in two ways.
        plain = self.helm.write("values.yaml", canonical(values).encode())
        files = [chart, "--values", plain]
        if secret:
            path = self.helm.write("secret-values.yaml", canonical(secret).encode())
            files += ["--values", path]
        self.files = tuple(files)
        self.inputs = {
            "chart": self.chart_digest,
            "values": digest(values),
            "secrets": identities,
        }

    # ---------------------------------------------------------------- look
    def _look(self) -> Release:
        output = self.helm.run("history", self.release_name, "--output", "json")
        if not output.ok:
            if "release: not found" in output.stderr:
                return Release()
            raise self._failed("chart-plan-failed", "helm cannot read the release")(
                output
            )
        try:
            return Release(
                tuple(
                    sorted(
                        (
                            Revision(
                                int(item["revision"]),
                                str(item["status"]),
                                str(item.get("chart") or ""),
                            )
                            for item in json.loads(output.stdout)
                        ),
                        key=lambda item: item.number,
                    )
                )
            )
        except (ValueError, KeyError, TypeError):
            raise EnvError(
                "chart-plan-failed",
                "helm history printed something that is not a release's history",
                failed=True,
            ) from None

    def _failed(self, code: str, what: str) -> Callable[[Output], EnvError]:
        def error(output: Output) -> EnvError:
            message = self.helm.message(output)
            timed_out = output.state == "timed-out"
            return EnvError(
                "chart-timeout" if timed_out else code,
                f"{what}{' in time' if timed_out else ''}: {message}",
                failed=True,
                details={
                    "helm": message,
                    # What `gitops status` shows of a failed step.
                    "outcome": {"stage": "helm", "log_tail": message},
                },
            )

        return error

    def _own(self, last: Revision) -> bool:
        """Whether the pending ``last`` was written by a run of this environment."""
        writing = self.record.get("writing") or {}
        if writing.get("over") == last.number:
            return True  # a recovery of it that was killed as well
        action = {
            "pending-install": "upgrade",
            "pending-upgrade": "upgrade",
            "pending-rollback": "rollback",
            "uninstalling": "uninstall",
        }.get(last.status)
        return (
            action is not None
            and writing.get("action") == action
            and writing.get("revision") == last.number
            and writing.get("chart") in (None, last.chart)
        )

    def _recovery(self, release: Release) -> dict[str, Any] | None:
        """What frees a release left pending, or ``None`` when it is free.

        :raises EnvError: ``chart-release-busy`` when it is not this run's.
        """
        last = release.last
        if last is None or last.status in {
            "deployed",
            "failed",
            "superseded",
            "uninstalled",
        }:
            return None
        working = release.working
        name, namespace = self.release_name, self.request.namespace
        if not last.pending or not self._own(last):
            command = (
                f"helm rollback {name} {working.number} -n {namespace}"
                if working is not None
                else f"helm uninstall {name} -n {namespace}"
            )
            raise EnvError(
                "chart-release-busy",
                f"revision {last.number} of the release {name} is {last.status} "
                "and this environment did not write it: another helm may be "
                f"running. When none is, free it with: {command}",
                details={"revision": last.number, "status": last.status},
            )
        if working is None or last.status == "uninstalling":
            return {
                "action": "uninstall",
                "revision": last.number,
                "status": last.status,
            }
        return {
            "action": "rollback",
            "revision": last.number,
            "status": last.status,
            "to": working.number,
        }

    # ---------------------------------------------------------------- plan
    def _documents(self, text: str) -> list[dict[str, Any]]:
        from piceli.k8s.manifests import ManifestError, _documents

        try:
            found = [dict(item) for item in _documents("the chart", text)]
        except ManifestError as error:  # its message never quotes the text
            raise EnvError("chart-plan-failed", str(error), failed=True) from None
        # Secrets the chart generates: hidden in what Helm says from here on.
        self.helm.hide(
            secret_needles(item for item in found if item["kind"] == "Secret")
        )
        return found

    def _render(
        self, recovery: Mapping[str, Any] | None
    ) -> tuple[list[dict[str, Any]], list[tuple[dict[str, Any], tuple[str, ...]]]]:
        """The objects and the hooks (with their events) of a server dry run."""
        name = self.release_name
        failed = self._failed("chart-plan-failed", "helm cannot plan the release")
        if recovery is None:
            output = self.helm.run(
                "upgrade", "--install", name, *self.files, "--reset-values",
                "--dry-run=server", "--output", "json",
            )  # fmt: skip
            if not output.ok:
                self._explain_scope(output)
                raise failed(output)
            body = self._release_json(output)
            objects = self._documents(str(body.get("manifest") or ""))
            hooks = [
                (manifest, tuple(str(event) for event in hook.get("events") or ()))
                for hook in body.get("hooks") or ()
                for manifest in self._documents(str(hook.get("manifest") or ""))
            ]
            return objects, hooks
        # Helm refuses to upgrade a pending release, dry run included;
        # `template` renders it against the cluster all the same.
        output = self.helm.run(
            "template", name, *self.files, "--dry-run=server",
            *(("--is-upgrade",) if recovery["action"] == "rollback" else ()),
        )  # fmt: skip
        if not output.ok:
            self._explain_scope(output)
            raise failed(output)
        return self._split_hooks(output.stdout)

    def _explain_scope(self, planned: Output) -> None:
        """Say that a cluster-wide object is not allowed, if that is the reason.

        Helm reads every object while it plans. Without rights to a kind that
        the environment does not allow, it fails with the API server's words,
        so the objects are rendered without the cluster.

        :raises EnvError: ``chart-cluster-scope``.
        """
        if planned.state != "failed":
            return
        output = self.helm.run("template", self.release_name, *self.files)
        if not output.ok:
            return
        try:
            objects, hooks = self._split_hooks(output.stdout)
            self._check_scope([*objects, *(item for item, _ in _runs(hooks))])
        except EnvError as error:
            if error.code == "chart-cluster-scope":
                raise

    def _split_hooks(
        self, text: str
    ) -> tuple[list[dict[str, Any]], list[tuple[dict[str, Any], tuple[str, ...]]]]:
        objects, hooks = [], []
        for manifest in self._documents(text):
            events = _annotations(manifest).get(HOOK)
            if events is None:
                objects.append(manifest)
            else:
                names = (item.strip().lower() for item in str(events).split(","))
                hooks.append((manifest, tuple(names)))
        return objects, hooks

    def _release_json(self, output: Output) -> dict[str, Any]:
        text = output.stdout
        try:
            found, _ = json.JSONDecoder().raw_decode(text[text.index("{") :])
        except ValueError:
            found = None
        if not isinstance(found, dict):
            raise EnvError(
                "chart-plan-failed",
                "helm did not print the release as JSON",
                failed=True,
            )
        return found

    def _cluster_scoped(self, manifest: Mapping[str, Any]) -> bool:
        from piceli.k8s.manifests import _CLUSTER_SCOPED

        version, kind = str(manifest["apiVersion"]), str(manifest["kind"])
        if kind in _CLUSTER_SCOPED or (version, kind) == ("v1", "Node"):
            return True
        if "." not in _group(manifest):
            return False  # core, apps, batch, autoscaling, policy
        found = self.scopes.get((version, kind))
        if found is None:
            found = self.cluster.cluster_scoped(version, kind)
            if found is None:
                raise EnvError(
                    "env-cluster-unavailable",
                    f"the API server does not say whether {kind} ({version}) is "
                    "cluster-wide",
                    failed=True,
                )
            self.scopes[version, kind] = found
        return found

    def _key(self, manifest: Mapping[str, Any]) -> tuple[str, str, str, str]:
        namespace = (
            ""
            if self._cluster_scoped(manifest)
            else manifest["metadata"].get("namespace") or self.request.namespace
        )
        return (
            _group(manifest),
            str(manifest["kind"]),
            str(namespace),
            str(manifest["metadata"]["name"]),
        )

    def _check_scope(self, manifests: Iterable[Mapping[str, Any]]) -> None:
        allowed = set(self.request.install.allow_cluster)
        outside = sorted(
            {
                _name(item)
                for item in manifests
                if item["kind"] not in allowed and self._cluster_scoped(item)
            }
        )
        if outside:
            kinds = sorted({item.partition("/")[0] for item in outside})
            raise EnvError(
                "chart-cluster-scope",
                f"the chart makes cluster-wide objects ({', '.join(outside)}) that "
                "the environment does not allow; add "
                f"{', '.join(kinds)} to ChartInstall(allow_cluster=...)",
                details={"objects": outside},
            )

    def _base_manifests(self, base: Revision | None) -> list[dict[str, Any]]:
        if base is None:
            return []
        output = self.helm.run(
            "get", "manifest", self.release_name, "--revision", str(base.number)
        )
        if not output.ok:
            raise self._failed(
                "chart-plan-failed", f"helm cannot read revision {base.number}"
            )(output)
        return self._documents(output.stdout)

    def _state(self, release: Release, base: Revision | None) -> dict[str, Any]:
        """The release's state in the hash.

        After a killed run it is the state that run was approved for (kept in
        the record with what it was writing): a revision left pending, one Helm
        could only mark failed when it was stopped, and the rollback that
        recovered them need no second approval.
        """
        last = release.last
        writing = self.record.get("writing") or {}
        if last is not None:
            mine: tuple[Mapping[str, Any], ...] = ()
            if last.pending or last.status == "failed":
                mine = (writing,) if last.number in _numbers(writing) else ()
            elif last.status == "deployed":
                mine = tuple(
                    item
                    for item in (writing, self.record.get("recovered") or {})
                    if item.get("action") == "rollback"
                    and item.get("revision") == last.number
                )
            for item in mine:
                if item.get("state") is not None:
                    return dict(item["state"])
            # ``pending-rollback``: going back after a failure that was seen.
            if last.status in {"failed", "superseded", "pending-rollback"}:
                return {"revision": last.number, "state": "failed"}
        if base is None or release.working is None:
            return {"revision": 0, "state": "none"}
        return {"revision": base.number, "state": "deployed"}

    def _plan(self) -> Plan:
        request, install = self.request, self.request.install
        release = self._look()
        recovery = self._recovery(release)
        base = release.base
        rendered, hooks = self._render(recovery)
        hooks = _runs(hooks)
        self._check_scope([*rendered, *(item for item, _ in hooks)])
        new = {self._key(item): item for item in rendered}
        old = {self._key(item): item for item in self._base_manifests(base)}
        uninstall = recovery is not None and recovery["action"] == "uninstall"
        never = release.working is None
        settled = release.last is not None and release.last.status == "deployed"

        rows: list[tuple[str, tuple[str, str, str, str]]] = []
        for key, manifest in new.items():
            if uninstall and key in old:
                kept = _annotations(old[key]).get(KEEP) == "keep"
                rows.append(("apply" if kept else "replace", key))
            elif never or key not in old:
                rows.append(("create", key))
            else:
                rows.append(("no-op" if old[key] == manifest else "apply", key))
        for key, manifest in old.items():
            if key not in new:
                kept = _annotations(manifest).get(KEEP) == "keep"
                rows.append(("keep" if kept else "delete", key))
        rows.sort(key=lambda row: (row[1], row[0]))

        changes: list[dict[str, Any]] = []
        counts: dict[str, int] = {}
        orphaned = []
        if uninstall:
            changes.append(
                {
                    "operation": "delete",
                    "kind": "HelmRelease",
                    "name": self.release_name,
                    "why": f"revision {release.last.number} was never finished"  # type: ignore[union-attr]
                    " and nothing was deployed before it",
                }
            )
            counts["delete"] = 1
        for operation, (_group_name, kind, namespace, name) in rows:
            if operation == "keep":
                where = f" -n {namespace}" if namespace else ""
                orphaned.append(
                    {
                        "kind": kind,
                        "name": name,
                        "namespace": namespace or None,
                        "why": f"the chart marks it {KEEP}: keep",
                        "command": f"kubectl delete {kind.lower()} {name}{where}",
                    }
                )
                continue
            if operation == "no-op" and not settled:
                # The last revision failed: what is live may be its objects.
                operation = "apply"
            counts[operation] = counts.get(operation, 0) + 1
            if operation == "no-op":
                continue
            outside = namespace != request.namespace
            changes.append(
                {
                    "operation": operation,
                    "kind": kind,
                    "name": name,
                    **({"cluster_scoped": True} if outside else {}),
                    **({"namespace": namespace} if outside and namespace else {}),
                    # Removing what the chart no longer declares is a prune,
                    # except for objects that hold data.
                    **(
                        {"prune": True}
                        if operation == "delete"
                        and not uninstall
                        and kind not in HOLDS_DATA
                        else {}
                    ),
                }
            )
        actions = list(changes)
        phase = "install" if uninstall or not release.installed else "upgrade"
        for manifest, events in hooks:
            when = [
                item for item in events if item in {f"pre-{phase}", f"post-{phase}"}
            ]
            if not when:
                continue
            entry = {
                "kind": str(manifest["kind"]),
                "name": str(manifest["metadata"]["name"]),
                **(
                    {"cluster_scoped": True}
                    if self._key(manifest)[2] != request.namespace
                    else {}
                ),
            }
            changes.append({"operation": "runs", **entry, "events": when})
            # A hook makes its object: the policy judges it as a create.
            actions.append({"operation": "create", **entry})
            counts["runs"] = counts.get("runs", 0) + 1

        declared = set(request.bundle.expected_not_ready)
        workloads = [item for item in new.values() if _workload(item)]
        broken = [
            item
            for item in workloads
            if _name(item) in declared
            or _annotations(item).get(EXPECT_READY_ANNOTATION) == "false"
        ]
        waited = [item for item in workloads if item not in broken]
        content = {
            "schema": PLAN_SCHEMA,
            "app": request.app,
            "environment": request.env,
            "namespace": request.namespace,
            "release": self.release_name,
            **self.inputs,
            "names": [list(key) for key in sorted(new)],
            "hooks": sorted(
                [list(self._key(item)), sorted(events)] for item, events in hooks
            ),
            "expected_not_ready": sorted(_name(item) for item in broken),
            "rollback_on_failure": install.rollback_on_failure,
            "policy": None if request.policy is None else request.policy.identity(),
        }
        state = self._state(release, base)
        plan_hash = digest(
            {
                **content,
                "base": state,
                "objects": [[operation, *key] for operation, key in rows],
                # A rollback restores the approved state; an uninstall does not.
                "recovery": recovery if uninstall else None,
            }
        )
        plan = Plan(
            hash=plan_hash,
            content=digest(content),
            state=state,
            release=release,
            base=None if never else base,
            inputs=self.inputs,
            stage={
                "state": "planned",
                "release": self.release_name,
                "mode": phase,
                "summary": counts,
                "changes": changes,
                "notes": [DRIFT_NOTE],
                **({"kept_orphaned": orphaned} if orphaned else {}),
                **(
                    {
                        "expected_not_ready": [
                            {"kind": item["kind"], "name": item["metadata"]["name"]}
                            for item in broken
                        ]
                    }
                    if broken
                    else {}
                ),
                **({"recovery": recovery} if recovery else {}),
            },
            actions=actions,
            waited=waited,
            broken=broken,
            recovery=recovery,
        )
        plan.unchanged = (
            settled
            and self._same_inputs(plan)
            and all(operation == "no-op" for operation, _ in rows)
            and (self.record["deployed"].get("state") != "applied")
            and self._healthy(list(new.values()), waited)
        )
        if plan.unchanged:  # Helm does not run, so neither do its hooks
            plan.stage["changes"] = []
            plan.stage["summary"] = {
                key: count for key, count in counts.items() if key != "runs"
            }
            plan.actions = []
        return plan

    def _same_inputs(self, plan: Plan) -> bool:
        """The last revision is this environment's, with these very inputs."""
        deployed = self.record.get("deployed") or {}
        last = plan.release.last
        return (
            last is not None
            and last.status == "deployed"
            and deployed.get("revision") == last.number
            and deployed.get("inputs") == plan.inputs
        )

    # ----------------------------------------------------------- readiness
    def _live(self, manifest: Mapping[str, Any]) -> dict[str, Any] | None:
        return self.cluster.get(
            manifest["apiVersion"],
            manifest["kind"],
            manifest["metadata"]["name"],
            cluster=self._cluster_scoped(manifest),
        )

    def _is_ready(self, manifest: Mapping[str, Any], live: Any) -> bool:
        if live is None:
            # A finished Job may already be cleaned up.
            return (
                manifest["kind"] == "Job"
                and (manifest.get("spec") or {}).get("ttlSecondsAfterFinished")
                is not None
            )
        return not _workload(manifest) or self.cluster.ready(live)

    def _healthy(
        self, objects: list[dict[str, Any]], waited: list[dict[str, Any]]
    ) -> bool:
        from piceli.k8s.ops.kubernetes_provider import ProviderError

        for manifest in objects:
            try:
                live = self._live(manifest)
            except ProviderError as error:
                if error.status in {401, 403} or error.category == "scope-mismatch":
                    if _workload(manifest):
                        return False
                    continue  # not ours to read: it cannot be told
                raise self._unreachable(error) from None
            if manifest not in waited:
                if live is None:
                    return False
            elif not self._is_ready(manifest, live):
                return False
        return True

    @staticmethod
    def _unreachable(error: Any) -> EnvError:
        return EnvError(
            "env-cluster-unavailable",
            f"cannot read the release's objects ({error.category})",
            failed=True,
        )

    def _wait(self, plan: Plan) -> None:
        """Wait for the workloads; fail at once when pods cannot start.

        :raises EnvError: ``chart-not-ready`` or ``chart-interrupted``.
        """
        from piceli.k8s.ops.kubernetes_provider import ProviderError

        left = list(plan.waited)
        started = said = time.monotonic()
        looked = 0.0
        steady: float | None = None  # when all of them were ready
        while True:
            seen: dict[str, dict[str, Any] | None] = {}
            for manifest in list(left):
                try:
                    live = self._live(manifest)
                    seen[_name(manifest)] = live
                    if self._is_ready(manifest, live):
                        left.remove(manifest)
                except ProviderError as error:
                    if error.status in {401, 403}:
                        raise self._unreachable(error) from None
                    # An API server that does not answer now may in a moment.
            now = time.monotonic()
            if not left:
                if not plan.waited or (
                    steady is not None and now - steady >= STEADY_SECONDS
                ):
                    return
                # All of them again: one that crashed is not ready any more.
                steady = now if steady is None else steady
                left = list(plan.waited)
                if self.stop.wait(min(POLL_SECONDS, STEADY_SECONDS)):
                    raise _interrupted()
                continue
            steady = None
            expired = now >= self.deadline
            if expired or now - looked >= DIAGNOSE_SECONDS:
                looked = now
                found = [
                    diagnosis
                    for manifest in left
                    if manifest["kind"] in WORKLOAD_KINDS
                    and (live := seen.get(_name(manifest))) is not None
                    and (
                        diagnosis := self.cluster.diagnose(
                            live, self.helm.known, final=expired
                        )
                    )
                    is not None
                ]
                fatal = any(item["fatal"] for item in found)
                if expired or fatal:
                    self._not_ready(left, found, fatal)
            if now - said >= 15:
                said = now
                self.say(
                    f"[chart] waiting for {', '.join(_name(item) for item in left)} "
                    f"({int(now - started)}s)"
                )
            if self.stop.wait(min(POLL_SECONDS, max(0.01, self.deadline - now))):
                raise _interrupted()

    def _not_ready(
        self, left: list[dict[str, Any]], found: list[dict[str, Any]], fatal: bool
    ) -> None:
        diagnosis = document("apply-crashloop" if fatal else "readiness-timeout", found)
        names = ", ".join(_name(item) for item in left)
        lines = human_lines(diagnosis)
        raise EnvError(
            "chart-not-ready",
            f"the pods of {names} cannot start"
            if fatal
            else f"{names} not ready after {self.request.install.timeout}",
            failed=True,
            details={
                "diagnosis": diagnosis,
                "outcome": {"stage": "readiness", "log_tail": "\n".join(lines)},
            },
        )

    def _expected(self, plan: Plan) -> list[dict[str, Any]]:
        """One look at each workload declared expected not ready."""
        from piceli.k8s.ops.kubernetes_provider import ProviderError

        result = []
        for manifest in plan.broken:
            entry = {"kind": manifest["kind"], "name": manifest["metadata"]["name"]}
            try:
                live = self._live(manifest)
                entry["ready"] = live is not None and self.cluster.ready(live)
                entry["at"] = _now()
            except ProviderError:
                pass  # listed without a state
            result.append(entry)
        return result

    # ------------------------------------------------------------ approval
    def _body(self, plan: Plan, revision: int | None = None) -> dict[str, Any]:
        request = self.request
        if revision is None and plan.release.installed and plan.release.last:
            revision = plan.release.last.number
        return {
            "schema": RESULT_SCHEMA,
            "app": request.app,
            "environment": request.env,
            "namespace": request.namespace,
            "commit": request.commit,
            "images": dict(request.images),
            "plan_hash": plan.hash,
            "deploy": {
                "schema": PLAN_SCHEMA,
                "combined_hash": plan.hash,
                "stages": {
                    "plan": plan.stage,
                    "apply": {
                        "action": "skip" if plan.unchanged else "apply",
                        "release": self.release_name,
                    },
                },
            },
            "chart": {
                "release": self.release_name,
                "revision": revision,
                "version": request.bundle.version,
                "digest": self.chart_digest,
                **({"recovery": self.recovered} if self.recovered else {}),
            },
        }

    def _refused(self, plan: Plan) -> dict[str, Any] | None:
        """``approval-required``, or ``None`` when ``plan`` may run."""
        if self.approve is not None:
            if self.approve != plan.hash:
                raise EnvError(
                    "env-plan-changed",
                    "the approved hash is not the environment's current plan; plan again",
                )
            return None
        body = {**self._body(plan), "state": "approval-required"}
        if not self.approve_if_policy:
            return body
        policy = self.request.policy
        if policy is None:
            return {
                **body,
                "reason": "approval-policy-exceeded",
                "policy": {
                    "allowed": False,
                    "violations": ["no-policy: the environment declares no policy"],
                },
            }
        self.decision = policy.evaluate(plan.actions)
        if self.decision.allowed:
            return None
        return {
            **body,
            "reason": "approval-policy-exceeded",
            "policy": self.decision.to_dict(),
        }

    # -------------------------------------------------------------- writes
    def _recover(self, plan: Plan) -> None:
        """Free a release a killed run of this environment left pending."""
        recovery = plan.recovery
        assert recovery is not None
        number, status = recovery["revision"], recovery["status"]
        failed = self._failed(
            "chart-rollback-failed",
            f"the release was left {status} by a killed run and helm cannot free it",
        )
        # Recorded before it starts: a kill in the middle leaves a trace.
        recovery = {**recovery, "at": _now()}
        earlier = list(self.record.get("recoveries") or ())[1 - MAX_RECOVERIES :]
        self._save(recoveries=[*earlier, recovery])
        if recovery["action"] == "uninstall":
            self.say(f"[chart] revision {number} was never finished: uninstalling it")
            self._writing("uninstall", revision=number, over=number)
            output = self.helm.run(
                "uninstall", self.release_name, "--wait",
                "--timeout", f"{int(self.timeout)}s",
                seconds=self.timeout + 5, started=self._started,
            )  # fmt: skip
            if not output.ok:
                raise failed(output)
            self._save(writing=None, deployed=None, previous=None, recovered=None)
        else:
            target = recovery["to"]
            self.say(
                f"[chart] revision {number} was left {status} by a killed run: "
                f"rolling back to {target}"
            )
            output, written = self._helm_rollback(plan.release, target, plan.state)
            if not output.ok or written is None:
                raise failed(output)
            recovery = {**recovery, "new_revision": written}
            self._save(recoveries=[*earlier, recovery])
        self.recovered = recovery

    def _helm_rollback(
        self, release: Release, target: int, stands_for: dict[str, Any] | None = None
    ) -> tuple[Output, int | None]:
        """``helm rollback`` to ``target``; the revision it wrote.

        ``stands_for``: the state the new one counts as in the plan's hash (a
        recovery, see :meth:`_state`).
        """
        last = release.last
        assert last is not None
        self._writing(
            "rollback",
            revision=last.number + 1,
            to=target,
            over=last.number if last.pending else None,
            **({} if stands_for is None else {"state": stands_for}),
        )
        output = self.helm.run(
            "rollback", self.release_name, str(target),
            "--timeout", f"{int(self.timeout)}s",
            seconds=self.timeout + 5, started=self._started,
        )  # fmt: skip
        try:
            after = self._look()
        except EnvError:
            return output, None  # not known: the next run looks again
        if after.last is not None and after.last.pending:
            return output, None  # still ours: the next run goes on
        written = after.last.number if after.last is not None else None
        if output.ok and written is not None:
            known = next(
                (
                    item
                    for item in (
                        self.record.get("deployed"),
                        self.record.get("previous"),
                    )
                    if item and item.get("revision") == target
                ),
                None,
            )
            self._save(
                writing=None,
                deployed=None
                if known is None
                else {**known, "revision": written, "state": "rolled-back"},
                previous=None,
                recovered=None
                if stands_for is None
                else {"action": "rollback", "revision": written, "state": stands_for},
            )
        else:
            self._save(writing=None)
        return output, written

    def _upgrade(self, plan: Plan) -> int:
        """The client's command. Returns the revision it wrote."""
        bundle = self.request.bundle
        entry = {
            "revision": plan.release.next,
            "chart": f"{bundle.name}-{bundle.version}",
            "version": bundle.version,
            "plan_hash": self.approve or plan.hash,
            "inputs": plan.inputs,
        }
        self._writing("upgrade", state=plan.state, **entry)
        self.say(
            f"[chart] helm upgrade --install {self.release_name} "
            f"({bundle.name} {bundle.version}) in {self.request.namespace}"
        )
        seconds = max(1.0, self.deadline - time.monotonic())
        output = self.helm.run(
            "upgrade", "--install", self.release_name, *self.files, "--reset-values",
            # A little less than the run's own limit: Helm ends by itself.
            "--timeout", f"{max(1, int(seconds) - 5)}s", "--output", "json",
            seconds=seconds, started=self._started,
        )  # fmt: skip
        if not output.ok:
            error = self._failed("chart-upgrade-failed", "helm upgrade failed")(output)
            try:
                last = self._look().last
            except EnvError:
                raise error from None
            if last is None or not last.pending:
                self._save(writing=None)  # its outcome is known
            raise error
        try:
            revision = int(self._release_json(output)["version"])
        except (EnvError, KeyError, TypeError, ValueError):
            last = self._look().last
            revision = plan.release.next if last is None else last.number
        self._deployed({**entry, "revision": revision})
        return revision

    def _deployed(self, entry: Mapping[str, Any]) -> None:
        self._save(
            deployed={
                **{
                    key: entry.get(key)
                    for key in ("revision", "chart", "version", "plan_hash", "inputs")
                },
                "commit": self.request.commit,
                "at": _now(),
                "state": "applied",
            },
            previous=self.record.get("deployed"),
            writing=None,
        )

    def _adopt_finished(self, plan: Plan) -> None:
        """Helm finished but the run was killed before it could record it."""
        writing = self.record.get("writing") or {}
        last = plan.release.last
        if (
            last is not None
            and last.status == "deployed"
            and writing.get("action") == "upgrade"
            and writing.get("revision") == last.number
            and writing.get("chart") == last.chart
        ):
            self._deployed(writing)

    def _rolled_back(self, plan: Plan, error: EnvError) -> None:
        """Go back to the revision deployed before, when declared; ``error``
        says what became of it."""
        if not self.request.install.rollback_on_failure:
            return
        target = self.before
        if target is None:
            result: dict[str, Any] = {
                "state": "unavailable",
                "message": "nothing was deployed before",
            }
        else:
            try:
                with self.helm.workspace():
                    result = self._roll_back_to(plan, target)
            except EnvError as failure:
                result = {
                    "state": "failed",
                    "revision": target,
                    "reason": "chart-rollback-failed",
                    "message": str(failure),
                }
        error.details["rollback"] = result
        if result["state"] == "ready":
            error.details["run_state"] = "rolled-back"
            suffix = f"rolled back to revision {result['revision']}"
        else:
            suffix = f"not rolled back: {result['message']}"
        error.args = (f"{error}; {suffix}",)

    def _roll_back_to(self, plan: Plan, target: int) -> dict[str, Any]:
        release = self._look()
        if release.last is None or (
            release.last == plan.release.last and not self.finishing
        ):
            return {"state": "not-needed", "message": "helm wrote no revision"}
        self.say(f"[chart] rolling back to revision {target}")
        output, written = self._helm_rollback(release, target)
        if output.ok and written is not None:
            return {"state": "ready", "revision": target, "new_revision": written}
        return {
            "state": "failed",
            "revision": target,
            "reason": "chart-rollback-failed",
            "message": self.helm.message(output),
        }

    # ----------------------------------------------------------------- run
    def deploy(self) -> tuple[dict[str, Any], Plan]:
        """Everything but the checks. The body's state says how far it went."""
        self._await_orphan()
        self.helm.clear_leftovers()
        plan: Plan | None = None
        try:
            with self.helm.workspace():
                self._emit("plan", "running")
                self._prepare()
                plan = self._plan()
                self._emit("plan", "done", {"plan_hash": plan.hash})
                if self.plan_only:
                    return {**self._body(plan), "state": "planned"}, plan
                self._adopt_finished(plan)
                # The approved write was made; only the wait was cut short.
                finish = (
                    self._same_inputs(plan)
                    and self.record["deployed"].get("state") == "applied"
                )
                approved = (
                    finish
                    and self.approve is not None
                    and self.approve == self.record["deployed"].get("plan_hash")
                )
                refused = None if approved else self._refused(plan)
                if refused is not None:
                    return refused, plan
                if plan.recovery is not None:
                    before = plan
                    self._emit("apply", "running")
                    self._recover(plan)
                    plan = self._plan()
                    if before.recovery["action"] == "uninstall":  # type: ignore[index]
                        # The approval covered it and what is installed after.
                        if plan.content != before.content:
                            raise EnvError(
                                "env-plan-changed",
                                "the unfinished release was removed and the plan "
                                "changed; plan again",
                            )
                    elif (refused := self._refused(plan)) is not None:
                        return refused, plan
                revision = plan.release.last.number if plan.release.last else 0
                if plan.unchanged:
                    self.say(f"[chart] {self.release_name}: nothing to change")
                    self._emit("apply", "skipped")
                else:
                    self._emit("apply", "running")
                    self.deadline = time.monotonic() + self.timeout
                    working = plan.release.working
                    self.before = None if working is None else working.number
                    self.finishing = finish
                    if finish:
                        previous = self.record.get("previous") or {}
                        self.before = previous.get("revision")
                    self.applying = True
                    if not finish:
                        revision = self._upgrade(plan)
            # The secret values are gone from the disk; the rest needs none.
            if not plan.unchanged:
                self._wait(plan)
                self._emit("apply", "done")
        except EnvError as error:
            if (
                plan is not None
                and self.applying
                and error.code
                in {
                    "chart-not-ready",
                    "chart-upgrade-failed",
                    "chart-timeout",
                }
            ):
                if error.code == "chart-not-ready":
                    self._settle("failed")
                self._emit("apply", "failed", {"reason": error.code})
                self._rolled_back(plan, error)
            raise
        broken = self._expected(plan)
        deleted = [
            {"kind": item["kind"], "name": item["name"]}
            for item in plan.stage["changes"]
            if item["operation"] == "delete" and item["kind"] != "HelmRelease"
        ]
        kept = plan.stage.get("kept_orphaned") or []
        body = self._body(plan, revision)
        body["state"] = "ready"
        body["result"] = {
            "state": "ready",
            "run_id": self.run_id,
            "combined_hash": plan.hash,
            "release": self.release_name,
            "images": dict(self.request.images),
            "stages": {
                "plan": "done",
                "apply": "skipped" if plan.unchanged else "done",
            },
            **({"expected_not_ready": broken} if broken else {}),
            **(
                {"pruned": {"deleted": deleted, "kept_orphaned": kept}}
                if not plan.unchanged and (deleted or kept)
                else {}
            ),
            **(
                {"approved_by": "policy"}
                if self.approve is None and self.decision is not None
                else {}
            ),
        }
        return body, plan

    def verify(self, body: dict[str, Any], plan: Plan) -> dict[str, Any]:
        """The pipeline's checks. A failure rolls back only what this run wrote."""
        applied = body["result"]["stages"]["apply"] == "done"
        if self.checks is None:
            self._settle("ready")
            body["result"]["stages"]["checks"] = "skipped"
            return body
        self._emit("checks", "running")
        error: Exception | None = None
        verification: dict[str, Any] = {}
        try:
            verification = dict(self.checks())
        except Exception as raised:
            error = raised
        if error is None and verification.get("passed") is True:
            self._settle("ready")
            self._emit("checks", "done")
            body["result"]["verification"] = verification
            body["result"]["stages"]["checks"] = "done"
            return body
        self._settle("failed")
        self._emit("checks", "failed")
        failure = (
            error
            if isinstance(error, EnvError)
            else EnvError(
                "pipeline-checks-failed",
                f"release {self.release_name} failed its checks"
                + (f" ({type(error).__name__})" if error is not None else ""),
                failed=True,
                details={"output": verification, "run_state": "failed"},
            )
        )
        if applied:
            with _signals(self.stop):
                self._rolled_back(plan, failure)
        raise failure from None


# --------------------------------------------------------------------- entry


@contextmanager
def _locked(state_dir: Path) -> Iterator[None]:
    """The environment's lock: one plan or deploy of it at a time."""
    from piceli.pipeline.journal import _private_dir

    _private_dir(state_dir)
    with open(state_dir / "chart.lock", "a+") as handle:
        try:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise EnvError(
                "pipeline-locked",
                "another deploy of this chart environment is running",
            ) from None
        yield


@contextmanager
def _signals(stop: threading.Event) -> Iterator[None]:
    """Let Helm end when this process is told to, then pass the signal on.

    Only the main thread may do it; elsewhere a signal keeps its own effect,
    and the watchdog ends Helm when the process goes.
    """
    if threading.current_thread() is not threading.main_thread():
        yield
        return
    received: list[int] = []

    def note(number: int, _frame: Any) -> None:
        received.append(number)
        stop.set()

    previous = {
        number: signal.signal(number, note)
        for number in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP)
    }
    try:
        yield
    finally:
        for number, handler in previous.items():
            signal.signal(number, signal.SIG_DFL if handler is None else handler)
        if received:
            os.kill(os.getpid(), received[0])


def run_chart(
    request: ChartRequest,
    *,
    approve: str | None = None,
    approve_if_policy: bool = False,
    plan_only: bool = False,
    on_event: Callable[[Any], None] | None = None,
    checks: Callable[[], Mapping[str, Any]] | None = None,
    say: Callable[[str], None] = lambda _: None,
    cluster: ChartCluster | None = None,
) -> dict[str, Any]:
    """:func:`piceli.envs.chart.chart_up`; tests pass their own ``cluster``."""
    from piceli.k8s.forward_watchdog import ParentWatchdog

    stop = threading.Event()
    watchdog = ParentWatchdog(grace=5.0)
    helm = Helm(request, stop, watchdog)
    reader = cluster
    try:
        with _locked(request.state_dir):
            if reader is None:
                reader = connect(request)
            run = _Run(
                request,
                approve=approve,
                approve_if_policy=approve_if_policy,
                plan_only=plan_only,
                on_event=on_event,
                checks=checks,
                say=say,
                cluster=reader,
                helm=helm,
                stop=stop,
            )
            with _signals(stop):
                body, plan = run.deploy()
            if body["state"] != "ready":
                return body
            return run.verify(body, plan)
    finally:
        watchdog.close()
        if cluster is None and reader is not None:
            reader.close()


__all__ = ["ChartCluster", "ProviderCluster", "SecretObject", "run_chart"]
