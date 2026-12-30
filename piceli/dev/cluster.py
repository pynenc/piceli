"""The Kubernetes side of development runs (0.18.0): Jobs, uploads, logs.

:class:`DevCluster` is the port :mod:`piceli.dev.client` drives; tests use a
local stand-in that runs the wrapper on directories. Uploads and artifact
downloads go over ``pods/exec`` (stdin is bounded with ``head -c``: the v4
exec protocol cannot close stdin), logs over ``pods/log?follow=true``.

Importing this module is side-effect free.
"""

from __future__ import annotations

import contextlib
import json
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any, TypeVar
from urllib.parse import quote

from piceli.dev.jobs import RUN_LABEL
from piceli.dev.model import (
    CONFIG_MAP,
    HOLD_CONFIG_MAP,
    NAMESPACE,
    STATUS_CONFIG_MAP,
    DevBuilds,
    DevError,
)

_T = TypeVar("_T")
_CHUNK = 256 * 1024


def _chunks(path: Path) -> Iterator[bytes]:
    with path.open("rb") as stream:
        yield from iter(lambda: stream.read(_CHUNK), b"")


#: 0.35.0: a run's pod the scheduler cannot place for this long fails
#: (``dev-run-unschedulable``) instead of waiting for the queue timeout.
UNSCHEDULABLE_SECONDS = 60.0
#: 0.35.0: while a run waits, its state is said again this often.
WAITING_REPEAT_SECONDS = 30.0
#: 0.54.0: how often a client waiting in the queue says it is still there.
HEARTBEAT_SECONDS = 30.0
#: 0.139.0: what a waiting client says while the API server does not answer.
API_AWAY = "the API server does not answer; trying again"


def unschedulable(pod: dict[str, Any] | None) -> str | None:
    """The scheduler's reason when it cannot place ``pod`` (its
    ``PodScheduled`` condition), shortened; else ``None``."""
    for condition in ((pod or {}).get("status") or {}).get("conditions") or ():
        if (
            condition.get("type") == "PodScheduled"
            and condition.get("status") == "False"
            and condition.get("reason") == "Unschedulable"
        ):
            text = " ".join(str(condition.get("message") or "").split())
            return (
                (text[:300] + "...") if len(text) > 300 else (text or "no reason given")
            )
    return None


def pod_refusal(pod: dict[str, Any] | None) -> str | None:
    """Why the node refused or evicted ``pod`` (0.38.0): its failed status's
    reason and message (``Evicted: The node had condition: [DiskPressure].``),
    shortened; ``None`` when the pod did not fail that way."""
    status = (pod or {}).get("status") or {}
    if status.get("phase") != "Failed" or not (
        status.get("reason") or status.get("message")
    ):
        return None
    text = " ".join(
        f"{status.get('reason') or ''}: {status.get('message') or ''}".split()
    ).strip(": ")
    return (text[:300] + "...") if len(text) > 300 else text


def job_refusal(api: Any, namespace: str, job: str) -> str | None:
    """Why the Job controller could not create ``job``'s pod (0.38.0): the
    newest ``FailedCreate`` event's message (a ResourceQuota that forbids
    the priority class, an admission webhook); ``None`` when none."""
    query = f"?fieldSelector={quote(f'involvedObject.name={job}')}"
    try:
        found = api.call(f"/api/v1/namespaces/{namespace}/events{query}", "GET")
    except Exception:
        return None
    messages = [
        " ".join(str(item.get("message") or "").split())
        for item in (found or {}).get("items") or ()
        if isinstance(item, dict) and item.get("reason") == "FailedCreate"
    ]
    return messages[-1][:300] if messages else None


class _Away:
    """0.139.0: how long the API server has not answered this client.

    A read that got no answer is tried again, for ``seconds`` at most: as
    long as the queue waits for a client it does not hear from."""

    def __init__(self, seconds: float) -> None:
        self.seconds = seconds
        self.since: float | None = None

    def answered(self) -> None:
        self.since = None

    def failed(self, error: Exception) -> None:
        """:raises DevError: ``dev-api-unreachable`` once it is too long."""
        now = time.monotonic()
        if self.since is None:
            self.since = now
        if now - self.since >= self.seconds:
            raise DevError(
                "dev-api-unreachable",
                f"the API server did not answer for {round(now - self.since)}s: "
                f"{error}",
                failed=True,
            ) from None


class DevCluster:
    """Runs in ``piceli-dev`` through an :class:`piceli.gitops.install.Api`."""

    def __init__(self, api: Any, *, poll_seconds: float = 1.0) -> None:
        self.api = api
        self.poll_seconds = poll_seconds

    # ------------------------------------------------------------ reads
    def config(self) -> DevBuilds | None:
        """The installed declaration (``piceli-dev-config``), else ``None``."""
        found = self.api.call(
            f"/api/v1/namespaces/{NAMESPACE}/configmaps/{CONFIG_MAP}", "GET"
        )
        data = (found or {}).get("data") if isinstance(found, dict) else None
        if not isinstance(data, dict) or "config.json" not in data:
            return None
        try:
            return DevBuilds.from_dict(json.loads(data["config.json"]))
        except Exception:
            return None

    def jobs(self, selector: str | None = None) -> list[dict[str, Any]]:
        query = f"?labelSelector={quote(selector or RUN_LABEL)}"
        found = self.api.call(
            f"/apis/batch/v1/namespaces/{NAMESPACE}/jobs{query}", "GET"
        )
        return [i for i in (found or {}).get("items") or () if isinstance(i, dict)]

    def image_builds(self) -> list[str]:
        """0.151.0: the controller's image build Jobs that run now, by name:
        a hold waits for them and says when they still run. None when this
        account may not list them."""
        from piceli.artifacts.cluster_build import BUILD_LABEL
        from piceli.infra.cluster_init import NAMESPACE as SYSTEM

        query = f"?labelSelector={quote(f'{BUILD_LABEL}=true')}"
        try:
            found = self.api.call(
                f"/apis/batch/v1/namespaces/{SYSTEM}/jobs{query}", "GET"
            )
        except Exception:
            return []
        return [
            str(job["metadata"]["name"])
            for job in (found or {}).get("items") or ()
            if (job["metadata"].get("labels") or {}).get(BUILD_LABEL) == "true"
            and (job.get("status") or {}).get("active")
        ]

    def job(self, run: str) -> dict[str, Any] | None:
        found = self.jobs(f"{RUN_LABEL}={run}")
        return found[0] if found else None

    def pod(self, run: str) -> dict[str, Any] | None:
        query = f"?labelSelector={quote(f'{RUN_LABEL}={run}')}"
        found = self.api.call(f"/api/v1/namespaces/{NAMESPACE}/pods{query}", "GET")
        items = [i for i in (found or {}).get("items") or () if isinstance(i, dict)]
        return items[-1] if items else None

    # ------------------------------------------------------------ writes
    def create(self, job: dict[str, Any]) -> None:
        self.api.call(
            f"/apis/batch/v1/namespaces/{NAMESPACE}/jobs", "POST", job, missing_ok=False
        )

    def delete(self, run: str) -> None:
        from piceli.dev.jobs import run_name

        self.api.call(
            f"/apis/batch/v1/namespaces/{NAMESPACE}/jobs/{run_name(run)}",
            "DELETE",
            {"propagationPolicy": "Background"},
        )

    def unsuspend(self, run: str) -> None:
        from piceli.dev.jobs import run_name

        self.api.call(
            f"/apis/batch/v1/namespaces/{NAMESPACE}/jobs/{run_name(run)}",
            "PATCH",
            {"spec": {"suspend": False}},
            "application/merge-patch+json",
        )

    def heartbeat(self, run: str, notes: dict[str, str] | None = None) -> None:
        """0.54.0: mark the queued run's client as still waiting. 0.145.0:
        ``notes``, more annotations of its Job."""
        from datetime import UTC, datetime

        from piceli.dev.jobs import CLIENT_AT_ANNOTATION, run_name

        at = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
        self.api.call(
            f"/apis/batch/v1/namespaces/{NAMESPACE}/jobs/{run_name(run)}",
            "PATCH",
            {"metadata": {"annotations": {**(notes or {}), CLIENT_AT_ANNOTATION: at}}},
            "application/merge-patch+json",
        )

    def node(self, name: str) -> dict[str, Any] | None:
        found = self.api.call(f"/api/v1/nodes/{quote(name)}", "GET")
        return found if isinstance(found, dict) else None

    def result(self, run: str) -> dict[str, Any] | None:
        """The wrapper's result line from the run's log, if it printed one."""
        from piceli.dev.pod import RESULT_MARKER

        pod = self.pod(run)
        if pod is None:
            return None
        text = self.api.text(
            f"/api/v1/namespaces/{NAMESPACE}/pods/{pod['metadata']['name']}/log",
            [("container", "run"), ("tailLines", "5")],
        )
        for line in reversed((text or "").splitlines()):
            if line.startswith(RESULT_MARKER):
                try:
                    value = json.loads(line[len(RESULT_MARKER) :])
                except ValueError:
                    return None
                return value if isinstance(value, dict) else None
        return None

    def logs(self, run: str, tail: int | None = None) -> str | None:
        pod = self.pod(run)
        if pod is None:
            return None
        query = [("container", "run")] + ([("tailLines", str(tail))] if tail else [])
        return self.api.text(
            f"/api/v1/namespaces/{NAMESPACE}/pods/{pod['metadata']['name']}/log", query
        )

    def status(self) -> dict[str, Any] | None:
        """The scheduler's published ``piceli-dev-status``, if any."""
        from piceli.infra.cluster_init import NAMESPACE as SYSTEM

        found = self.api.call(
            f"/api/v1/namespaces/{SYSTEM}/configmaps/{STATUS_CONFIG_MAP}", "GET"
        )
        data = (found or {}).get("data") if isinstance(found, dict) else None
        try:
            value = json.loads((data or {}).get("status.json") or "null")
        except ValueError:
            return None
        return value if isinstance(value, dict) else None

    def publish(self, document: dict[str, Any]) -> None:
        """Write ``piceli-dev-status`` in ``piceli-system``."""
        from piceli.infra.cluster_init import NAMESPACE as SYSTEM

        path = f"/api/v1/namespaces/{SYSTEM}/configmaps"
        body = {
            "apiVersion": "v1",
            "kind": "ConfigMap",
            "metadata": {
                "name": STATUS_CONFIG_MAP,
                "namespace": SYSTEM,
                "labels": {"app.kubernetes.io/managed-by": "piceli"},
            },
            "data": {"status.json": json.dumps(document, sort_keys=True)},
        }
        if self.api.call(f"{path}/{STATUS_CONFIG_MAP}", "GET") is None:
            self.api.call(path, "POST", body, missing_ok=False)
        else:
            self.api.call(f"{path}/{STATUS_CONFIG_MAP}", "PUT", body, missing_ok=False)

    # ------------------------------------------------------------ hold (0.104.0)
    def _hold_path(self) -> str:
        from piceli.infra.cluster_init import NAMESPACE as SYSTEM

        return f"/api/v1/namespaces/{SYSTEM}/configmaps"

    def _hold_failed(self, error: Exception) -> DevError:
        return DevError(
            "dev-host-unavailable",
            f"the cluster's hold of its builder node could not be read or written "
            f"({type(error).__name__})",
        )

    def hold(self) -> dict[str, Any] | None:
        """0.104.0: the live hold of the builder node (``piceli dev hold``),
        or ``None``. An expired one is removed; a hold nobody can parse is
        no hold."""
        from piceli.dev.hosts import live_hold

        try:
            found = self.api.call(f"{self._hold_path()}/{HOLD_CONFIG_MAP}", "GET")
        except Exception as error:
            raise self._hold_failed(error) from None
        data = (found or {}).get("data") if isinstance(found, dict) else None
        if not isinstance(data, dict):
            return None
        try:
            value = json.loads(data.get("hold.json") or "null")
        except ValueError:
            value = None
        live = live_hold(value if isinstance(value, dict) else None)
        if live is None:
            self.release_hold()
        return live

    def take_hold(self, record: dict[str, Any]) -> bool:
        """0.104.0: hold the builder node with ``record``; ``False`` when a
        live hold is already there (the API refuses a second ConfigMap of the
        name, so taking it is atomic)."""
        from piceli.infra.cluster_init import NAMESPACE as SYSTEM

        if self.hold() is not None:
            return False
        body = {
            "apiVersion": "v1",
            "kind": "ConfigMap",
            "metadata": {
                "name": HOLD_CONFIG_MAP,
                "namespace": SYSTEM,
                "labels": {"app.kubernetes.io/managed-by": "piceli"},
            },
            "data": {"hold.json": json.dumps(record, sort_keys=True)},
        }
        try:
            self.api.call(self._hold_path(), "POST", body, missing_ok=False)
        except Exception as error:
            if self.hold() is not None:  # someone took it first
                return False
            raise self._hold_failed(error) from None
        return True

    def release_hold(self) -> None:
        """0.104.0: remove the builder node's hold (none: nothing)."""
        try:
            self.api.call(f"{self._hold_path()}/{HOLD_CONFIG_MAP}", "DELETE")
        except Exception as error:
            raise self._hold_failed(error) from None

    def put_git_secret(self, username: str, password: str, allowed: list[str]) -> bool:
        """Create or update ``piceli-dev-git``; ``True`` when it changed.

        The fetch init container of each run mounts it (the run's own
        container never does) and fetches only the ``allowed`` URLs.
        """
        import base64

        from piceli.dev.jobs import GIT_SECRET

        def b64(text: str) -> str:
            return base64.b64encode(text.encode()).decode()

        data = {
            "username": b64(username),
            "password": b64(password),
            "allowed": b64("\n".join(sorted(set(allowed))) + "\n"),
        }
        path = f"/api/v1/namespaces/{NAMESPACE}/secrets"
        found = self.api.call(f"{path}/{GIT_SECRET}", "GET")
        body = {
            "apiVersion": "v1",
            "kind": "Secret",
            "type": "Opaque",
            "metadata": {
                "name": GIT_SECRET,
                "namespace": NAMESPACE,
                "labels": {"app.kubernetes.io/managed-by": "piceli"},
            },
            "data": data,
        }
        if found is None:
            self.api.call(path, "POST", body, missing_ok=False)
            return True
        if (found or {}).get("data") == data:
            return False
        self.api.call(f"{path}/{GIT_SECRET}", "PUT", body, missing_ok=False)
        return True

    # ------------------------------------------------------------ the pod
    def wait_started(
        self,
        run: str,
        timeout: float,
        on_wait: Callable[[str], None] = lambda _w: None,
        unschedulable_timeout: float = UNSCHEDULABLE_SECONDS,
    ) -> str:
        """The run's pod name once its container runs.

        Every state change is passed to ``on_wait`` at once, and the current
        one again every :data:`WAITING_REPEAT_SECONDS` (0.35.0: never a
        silent wait).

        A read the API server does not answer is tried again at the next
        turn (0.139.0).

        :raises DevError: ``dev-run-cancelled`` (the Job went away),
            ``dev-run-failed`` (the pod ended or cannot start),
            ``dev-run-unschedulable`` (0.35.0: the scheduler found no node
            for the pod for ``unschedulable_timeout`` seconds; its reason),
            ``dev-queue-timeout``, ``dev-api-unreachable`` (0.139.0).
        """
        from piceli.dev.scheduler import ABANDONED_SECONDS
        from piceli.gitops.state import ClusterUnreachable

        away = _Away(ABANDONED_SECONDS)
        began = time.monotonic()
        deadline = began + timeout
        last = None
        said_at = began
        unschedulable_since: float | None = None
        position_at, position = 0.0, ""
        beat_at = began
        while True:
            try:
                job = self.job(run)
                pod = self.pod(run) if job is not None else None
                away.answered()
            except ClusterUnreachable as error:
                away.failed(error)
                now = time.monotonic()
                if last != API_AWAY:
                    on_wait(API_AWAY)
                    last, said_at = API_AWAY, now
                if now >= deadline:
                    raise DevError(
                        "dev-queue-timeout",
                        f"run {run} did not start in time",
                        failed=True,
                    ) from None
                time.sleep(self.poll_seconds)
                continue
            if job is None:
                raise DevError(
                    "dev-run-cancelled", f"run {run} was cancelled", failed=True
                )
            phase = ((pod or {}).get("status") or {}).get("phase")
            why = _waiting(pod)
            if pod is None and (job.get("spec") or {}).get("suspend"):
                if time.monotonic() - position_at >= 5:
                    position_at = time.monotonic()
                    # 0.139.0: only the place in the queue is read here; when
                    # that fails, the last one known stays.
                    with contextlib.suppress(Exception):
                        position = self._position(run)
                why = position or "queued"
                if time.monotonic() - beat_at >= HEARTBEAT_SECONDS:
                    beat_at = time.monotonic()
                    try:
                        self.heartbeat(run)
                    except Exception:  # the next beat tries again
                        pass
            if phase == "Running":
                return str(pod["metadata"]["name"])  # type: ignore[index]
            if phase in {"Succeeded", "Failed"}:
                raise DevError(
                    "dev-run-failed",
                    f"the run's pod ended before its upload ({phase})",
                    failed=True,
                )
            if why in {
                "ErrImagePull",
                "ImagePullBackOff",
                "InvalidImageName",
                "CreateContainerConfigError",
            }:
                raise DevError(
                    "dev-run-failed", f"the run's pod cannot start ({why})", failed=True
                )
            state = why or phase or "queued"
            now = time.monotonic()
            reason = unschedulable(pod)
            if reason is None:
                unschedulable_since = None
            else:
                state = f"Unschedulable: {reason}"
                if unschedulable_since is None:
                    unschedulable_since = now
                elif now - unschedulable_since >= unschedulable_timeout:
                    raise DevError(
                        "dev-run-unschedulable",
                        f"the run's pod found no node for "
                        f"{round(now - unschedulable_since)}s: {reason}",
                        failed=True,
                    )
            if state != last:
                on_wait(state)
                last, said_at = state, now
            elif now - said_at >= WAITING_REPEAT_SECONDS:
                on_wait(f"{state} (waiting {round(now - began)}s)")
                said_at = now
            if time.monotonic() >= deadline:
                raise DevError(
                    "dev-queue-timeout", f"run {run} did not start in time", failed=True
                )
            time.sleep(self.poll_seconds)

    def _position(self, run: str) -> str:
        """The run's place in the queue, as the scheduler published it."""
        queued = (self.status() or {}).get("queued") or ()
        found = next((q for q in queued if q.get("run") == run), None)
        if not found:
            return "queued"
        place = f"queued #{found['position']} of {len(queued)}"
        why = found.get("waiting_for")  # 0.54.0
        return f"{place}: {why}" if why else place

    def _patiently(self, read: Callable[[], _T]) -> _T:
        """0.139.0: ``read()``, again while the API server does not answer.

        :raises DevError: ``dev-api-unreachable`` when that lasts longer than
            the queue waits for a running run's client."""
        from piceli.dev.scheduler import CLIENT_GONE_SECONDS
        from piceli.gitops.state import ClusterUnreachable

        away = _Away(CLIENT_GONE_SECONDS)
        while True:
            try:
                return read()
            except ClusterUnreachable as error:
                away.failed(error)
            time.sleep(self.poll_seconds)

    def _exec(self, pod: str, command: list[str], **kwargs: Any) -> int:
        from piceli.checks.context import open_exec_socket
        from piceli.restore.cluster import stream_exec
        from piceli.restore.model import RestorePointError

        try:
            socket_ = open_exec_socket(
                self.api.client, NAMESPACE, pod, command, "run", 600,
                stdin=kwargs.get("stdin") is not None,
            )  # fmt: skip
            return stream_exec(
                socket_,
                stdout=kwargs.get("stdout") or (lambda _chunk: None),
                stdin=kwargs.get("stdin"),
                timeout=float(kwargs.get("timeout") or 600),
            )
        except (RestorePointError, OSError, ValueError) as error:
            raise DevError(
                "dev-upload-failed",
                f"exec in the run's pod failed: {type(error).__name__}: "
                f"{str(error)[:200]}",
                failed=True,
            ) from None

    def upload(
        self,
        pod: str,
        archive: Path,
        sha256: str | None = None,
        progress: Callable[[int, int, float], None] = lambda _s, _t, _e: None,
    ) -> dict[str, Any]:
        """Upload ``archive`` in resumable chunks (see :func:`upload_chunks`)."""
        return upload_chunks(
            lambda command, stdin: self._exec(pod, command, stdin=stdin, timeout=300),
            archive,
            sha256,
            progress,
        )

    def have(self, pod: str) -> dict[str, Any] | None:
        """The fetch init container's report (``/work/have.json``), if any."""
        output = bytearray()
        try:
            code = self._exec(
                pod, ["cat", "/work/have.json"], stdout=output.extend, timeout=60
            )
        except DevError:
            return None
        if code != 0:
            return None
        try:
            value = json.loads(bytes(output).decode() or "null")
        except ValueError:
            return None
        return value if isinstance(value, dict) else None

    def download(self, pod: str, dest: Path) -> None:
        dest.parent.mkdir(parents=True, exist_ok=True)
        with dest.open("wb") as stream:
            code = self._exec(
                pod,
                ["cat", "/work/out/artifacts.tar.gz"],
                stdout=stream.write,
                timeout=1800,
            )
        self._exec(pod, ["touch", "/work/out/collected"])
        if code:
            raise DevError(
                "dev-upload-failed", "the artifacts could not be copied", failed=True
            )

    def follow(self, pod: str, on_line: Callable[[str], None]) -> None:
        """Every line of the run's log until the container ends.

        A dropped stream (0.20: ``Response ended prematurely`` from a proxy or
        a flaky link) is reopened from the start and the lines already seen
        are skipped, while the pod still runs; the run is never orphaned.

        0.139.0: so is one that sent nothing for :data:`QUIET_SECONDS` (a
        quiet command, or a connection that died without a word), and one
        that dropped as the pod ended: its last lines have the result.
        """
        from urllib3.exceptions import ReadTimeoutError

        seen = drops = ended = 0
        while True:
            count = 0
            try:
                for line in self._stream(pod):
                    count += 1
                    if count > seen:
                        seen = count
                        on_line(line)
                return
            except Exception as error:  # urllib3 ProtocolError, OSError, ...
                if not self._running(pod):
                    ended += 1
                    if getattr(error, "status", None) == 404 or ended > ENDED_READS:
                        return
                elif not isinstance(error, ReadTimeoutError):
                    drops += 1
                    if drops == FOLLOW_ATTEMPTS:
                        raise DevError(
                            "dev-run-failed",
                            f"the run's log stream kept dropping: "
                            f"{type(error).__name__}",
                        ) from None
                time.sleep(min(2.0 * (drops + ended), 10.0))

    def _running(self, pod: str) -> bool:
        path = f"/api/v1/namespaces/{NAMESPACE}/pods/{quote(pod)}"
        found = self._patiently(lambda: self.api.call(path, "GET"))
        phase = ((found or {}).get("status") or {}).get("phase")
        return phase in {"Running", "Pending"}

    def _stream(self, pod: str) -> Iterator[str]:
        response = self.api.client.call_api(
            f"/api/v1/namespaces/{NAMESPACE}/pods/{quote(pod)}/log",
            "GET",
            query_params=[("container", "run"), ("follow", "true")],
            header_params={"Accept": "*/*"},
            auth_settings=["BearerToken"],
            _preload_content=False,
            _request_timeout=(CONNECT_SECONDS, QUIET_SECONDS),
        )
        raw = response[0] if isinstance(response, tuple) else response
        pending = b""
        try:
            for block in raw.stream(64 * 1024):
                pending += block
                *lines, pending = pending.split(b"\n")
                for line in lines:
                    yield line.decode("utf-8", "replace")
            if pending:
                yield pending.decode("utf-8", "replace")
        finally:
            raw.release_conn()

    def clear_cache(
        self, job: dict[str, Any], timeout: float = 900.0
    ) -> dict[str, Any] | None:
        """Run a cache-clear Job to its end; its result, then delete it."""
        from piceli.dev.jobs import CLEAR_LABEL
        from piceli.dev.pod import RESULT_MARKER

        name = job["metadata"]["labels"][CLEAR_LABEL]
        self.api.call(
            f"/apis/batch/v1/namespaces/{NAMESPACE}/jobs", "POST", job, missing_ok=False
        )
        query = f"?labelSelector={quote(f'{CLEAR_LABEL}={name}')}"
        deadline = time.monotonic() + timeout
        result = None
        stuck_since: float | None = None
        try:
            while time.monotonic() < deadline:
                found = self.api.call(
                    f"/api/v1/namespaces/{NAMESPACE}/pods{query}", "GET"
                )
                pods = [
                    i for i in (found or {}).get("items") or () if isinstance(i, dict)
                ]
                phase = ((pods[-1].get("status") or {}).get("phase")) if pods else None
                # 0.38.0: the node refused or evicted it (DiskPressure before
                # it was critical): say why, not "printed no result".
                refused = pod_refusal(pods[-1]) if pods else None
                if refused is not None:
                    raise DevError(
                        "dev-cache-clear-failed",
                        f"the cache-clear pod was rejected by the node: {refused}",
                        failed=True,
                    )
                if not pods:
                    refused = job_refusal(self.api, NAMESPACE, job["metadata"]["name"])
                    if refused is not None:
                        raise DevError(
                            "dev-cache-clear-failed",
                            f"the cache-clear pod was not created: {refused}",
                            failed=True,
                        )
                # 0.35.0: it tolerates disk pressure; any other reason it
                # cannot be placed fails it in a minute, with the reason.
                reason = unschedulable(pods[-1]) if pods else None
                if reason is None:
                    stuck_since = None
                elif stuck_since is None:
                    stuck_since = time.monotonic()
                elif time.monotonic() - stuck_since >= UNSCHEDULABLE_SECONDS:
                    raise DevError(
                        "dev-run-unschedulable",
                        f"the cache-clear pod found no node: {reason}",
                        failed=True,
                    )
                if phase in {"Succeeded", "Failed"}:
                    text = self.api.text(
                        f"/api/v1/namespaces/{NAMESPACE}/pods/"
                        f"{pods[-1]['metadata']['name']}/log",
                        [("container", "run"), ("tailLines", "5")],
                    )
                    for line in reversed((text or "").splitlines()):
                        if line.startswith(RESULT_MARKER):
                            value = json.loads(line[len(RESULT_MARKER) :])
                            result = value if isinstance(value, dict) else None
                            break
                    break
                time.sleep(self.poll_seconds)
        finally:
            self.api.call(
                f"/apis/batch/v1/namespaces/{NAMESPACE}/jobs/{job['metadata']['name']}",
                "DELETE",
                {"propagationPolicy": "Background"},
            )
        return result

    def failure(self, run: str) -> dict[str, Any] | None:
        """0.138.0: why the run's pod ended, as its status says now."""
        return pod_end(self.pod(run))

    def ended(self, run: str) -> dict[str, Any]:
        """Why the run's pod ended without a result: ``reason`` (registered)
        and, when known, ``message``, ``cause`` and ``memory`` (0.138.0).

        The log ends a moment before the pod's status says why, so this waits
        for the status, :data:`ENDED_SECONDS` at most."""
        deadline = time.monotonic() + ENDED_SECONDS
        while True:
            if self._patiently(lambda: self.job(run)) is None:
                return {"reason": "dev-run-cancelled"}
            found = self._patiently(lambda: self.failure(run))
            if found is not None or time.monotonic() >= deadline:
                return found or {"reason": "dev-run-failed"}
            time.sleep(self.poll_seconds)


#: 0.138.0: how long :meth:`DevCluster.ended` waits for the pod's status.
ENDED_SECONDS = 15.0


def pod_end(pod: dict[str, Any] | None) -> dict[str, Any] | None:
    """0.138.0: why a run's ``pod`` ended, as :meth:`DevCluster.ended`;
    ``None`` while its status does not say that it ended."""
    from piceli.dev.pod import out_of_memory

    status = (pod or {}).get("status") or {}
    if status.get("reason") == "DeadlineExceeded":
        return {"reason": "dev-run-timed-out"}
    for item in status.get("containerStatuses") or ():
        ended = (item.get("state") or {}).get("terminated")
        if not ended:
            continue
        if ended.get("reason") == "OOMKilled":
            return out_of_memory(*_memory_and_jobs(pod or {}))
        code = ended.get("exitCode")
        return {
            "reason": "dev-run-failed",
            "message": f"the run's container ended without a result (exit {code}"
            + (f", {ended['reason']}" if ended.get("reason") else "")
            + ")"
            + ("; it was killed, often for memory" if code == 137 else ""),
        }
    refused = pod_refusal(pod)
    if refused is not None:
        return {"reason": "dev-run-failed", "message": f"the run's pod: {refused}"}
    return {"reason": "dev-run-failed"} if status.get("phase") == "Failed" else None


def _memory_and_jobs(pod: dict[str, Any]) -> tuple[int | None, str | None]:
    """The run container's memory limit and its ``CARGO_BUILD_JOBS``."""
    from piceli.dev.model import bytes_of

    for container in (pod.get("spec") or {}).get("containers") or ():
        if container.get("name") != "run":
            continue
        limit = ((container.get("resources") or {}).get("limits") or {}).get("memory")
        return bytes_of(str(limit)) if limit else None, build_jobs(container)
    return None, None


def build_jobs(container: dict[str, Any]) -> str | None:
    """The ``CARGO_BUILD_JOBS`` a run's container was given, if any."""
    for item in container.get("env") or ():
        if item.get("name") == "PICELI_DEV_SPEC":
            try:
                env = json.loads(item.get("value") or "{}").get("env") or {}
            except ValueError:
                return None
            return env.get("CARGO_BUILD_JOBS")
    return None


#: Reopenings of a dropped log stream before the client gives up.
FOLLOW_ATTEMPTS = 30
#: 0.139.0: reads of an ended pod's log for the lines a dropped stream missed.
ENDED_READS = 3
#: 0.139.0: a log stream silent for this long is opened again.
QUIET_SECONDS = 120.0
CONNECT_SECONDS = 10.0
#: Bytes per upload chunk, and the waits before each retry of a failed one.
CHUNK_BYTES = 4 * 1024 * 1024
RETRY_SECONDS = (1, 2, 4, 8, 16)


def upload_chunks(
    run_exec: Callable[[list[str], Iterator[bytes] | None], int],
    archive: Path,
    sha256: str | None,
    progress: Callable[[int, int, float], None],
    *,
    chunk_bytes: int = CHUNK_BYTES,
    sleep: Callable[[float], None] = time.sleep,
    root: str = "/work",
) -> dict[str, Any]:
    """Send ``archive`` as numbered parts, each retried on a dropped
    connection, then assemble it in the pod and mark it ready.

    ``run_exec(command, stdin)`` runs one exec in the run's pod and returns
    its exit code. Returns ``{"bytes", "chunks", "retries", "seconds"}``.

    :raises DevError: ``dev-upload-failed`` naming the chunk and the cause.
    """
    total = archive.stat().st_size
    count = max(1, -(-total // chunk_bytes))
    began = time.monotonic()
    retries = 0
    sent = 0
    with archive.open("rb") as stream:
        for index in range(count):
            data = stream.read(chunk_bytes)
            name = f"part-{index:05d}"
            script = (
                f"set -e; mkdir -p {root}/upload; "
                f"head -c {len(data)} > {root}/upload/.{name}; "
                f"mv {root}/upload/.{name} {root}/upload/{name}"
            )
            cause = ""
            for attempt in range(len(RETRY_SECONDS) + 1):
                try:
                    if run_exec(["sh", "-c", script], iter((data,))) == 0:
                        cause = ""
                        break
                    cause = "the pod could not write the part"
                except DevError as error:
                    cause = str(error)
                if attempt < len(RETRY_SECONDS):
                    retries += 1
                    sleep(RETRY_SECONDS[attempt])
            if cause:
                raise DevError(
                    "dev-upload-failed",
                    f"upload chunk {index + 1} of {count} failed "
                    f"{len(RETRY_SECONDS) + 1} times ({sent} of {total} bytes sent): {cause}",
                    failed=True,
                )
            sent += len(data)
            progress(sent, total, time.monotonic() - began)
    digest = f"printf %s {sha256} > tree.sha256; " if sha256 else ""
    finish = (
        f"set -e; cd {root}/upload; cat part-* > tree.tar.gz; rm -f part-*; "
        f"{digest}touch ready"
    )
    if run_exec(["sh", "-c", finish], None) != 0:
        raise DevError(
            "dev-upload-failed", "the pod could not assemble the upload", failed=True
        )
    return {
        "bytes": total,
        "chunks": count,
        "retries": retries,
        "seconds": round(time.monotonic() - began, 3),
    }


def _waiting(pod: dict[str, Any] | None) -> str | None:
    for status in ((pod or {}).get("status") or {}).get("initContainerStatuses") or ():
        state = status.get("state") or {}
        if "running" in state:
            return "fetching sources"
        reason = (state.get("waiting") or {}).get("reason")
        if reason:
            return str(reason)
    for status in ((pod or {}).get("status") or {}).get("containerStatuses") or ():
        reason = ((status.get("state") or {}).get("waiting") or {}).get("reason")
        if reason:
            return str(reason)
    for condition in ((pod or {}).get("status") or {}).get("conditions") or ():
        if condition.get("reason") == "Unschedulable":
            return "Unschedulable"
    return None
