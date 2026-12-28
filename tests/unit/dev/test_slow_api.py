"""0.139.0: an API server that sends headers and then no body does not end
``piceli dev run``, while its run waits in the queue or while it runs."""

from __future__ import annotations

import json
import tempfile
import threading
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest

import piceli.dev.cluster as cluster
import piceli.dev.scheduler as scheduler
from piceli.dev.client import RunRequest, run
from piceli.dev.cluster import DevCluster
from piceli.dev.model import DevError
from piceli.dev.pack import SourceRequest
from piceli.gitops import GitOpsError
from piceli.gitops.install import Api
from piceli.gitops.state import ClusterUnreachable
from piceli.k8s.ops.provider_factory import api_client_from_kubeconfig
from tests.unit.dev.local_port import LocalPort
from tests.unit.dev.test_client import DEV
from tests.unit.dev.test_pack import repo

Answer = tuple[int, Any]


def _kubeconfig(server: str) -> dict[str, Any]:
    return {
        "apiVersion": "v1",
        "kind": "Config",
        "clusters": [{"name": "test", "cluster": {"server": server}}],
        "users": [{"name": "test", "user": {}}],
        "contexts": [{"name": "test", "context": {"cluster": "test", "user": "test"}}],
    }


@contextmanager
def _serving(
    answer: Callable[[str], Answer | None], seconds: float = 0.3
) -> Iterator[Api]:
    """An :class:`Api` of a server on this machine. ``answer(path)`` is a
    status and a body (text or JSON); ``None``: headers, then no body."""
    over = threading.Event()

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            found = answer(self.path)
            status, body = found if found is not None else (200, "x" * 10)
            data = (body if isinstance(body, str) else json.dumps(body)).encode()
            self.send_response(status)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.flush()
            if found is None:
                over.wait(30)
                self.close_connection = True
                return
            self.wfile.write(data)

        do_POST = do_PATCH = do_DELETE = do_GET

        def log_message(self, *_args: Any) -> None:
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server.daemon_threads = True
    thread = threading.Thread(target=server.serve_forever, args=(0.02,), daemon=True)
    thread.start()
    with tempfile.TemporaryDirectory() as folder:
        config = Path(folder) / "config"
        config.write_text(
            json.dumps(_kubeconfig(f"http://127.0.0.1:{server.server_port}"))
        )
        client = api_client_from_kubeconfig(config, "test", transport="loopback-http")
    try:
        yield Api(client, request_seconds=seconds)
    finally:
        over.set()
        server.shutdown()
        server.server_close()
        client.close()
        thread.join(5)


@pytest.mark.parametrize("seconds", [0.3, 1.0])
def test_a_body_that_never_comes_is_the_typed_error(seconds: float) -> None:
    """0.140.0: with every version of ``kubernetes`` Piceli allows; before 36 it
    dropped a ``float`` timeout and waited for ever."""
    with _serving(lambda _path: None, seconds) as api:
        with pytest.raises(ClusterUnreachable) as raised:
            api.call("/api/v1/nodes/web-1", "GET")
    assert raised.value.code == "gitops-cluster-failed"
    assert "did not answer in time (ReadTimeoutError)" in str(raised.value)


@pytest.mark.parametrize(
    ("status", "again"), [(503, True), (429, True), (403, False), (409, False)]
)
def test_a_busy_server_is_worth_another_try_and_a_refusal_is_not(
    status: int, again: bool
) -> None:
    with _serving(lambda _path: (status, {})) as api:
        with pytest.raises(GitOpsError) as raised:
            api.call("/api/v1/nodes/web-1", "GET")
    assert isinstance(raised.value, ClusterUnreachable) is again


class Cluster(DevCluster):
    """The reads go to the server; the pod is the local stand-in's."""

    def __init__(self, api: Api, local: LocalPort) -> None:
        super().__init__(api, poll_seconds=0.02)
        self.local = local
        self.create = local.create  # type: ignore[method-assign]
        self.have = local.have  # type: ignore[method-assign]
        self.upload = local.upload  # type: ignore[method-assign]
        self.download = local.download  # type: ignore[method-assign]
        self.delete = local.delete  # type: ignore[method-assign]


class Server:
    """A queued run that starts once its place was asked for twice. Each part
    named in ``slow`` gets no body the first time it is asked for."""

    def __init__(self, local: LocalPort, slow: set[str]) -> None:
        self.local, self.slow = local, set(slow)
        self.asked: list[str] = []
        self.log: list[str] = []
        self.logs_opened = 0

    def part(self, path: str) -> str:
        for name, text in (
            ("status", "/configmaps/"),
            ("job", "/jobs?"),
            ("log", "/log?"),
            ("pod", "/pods/"),
            ("pods", "/pods?"),
        ):
            if text in path:
                return name
        raise AssertionError(path)

    def __call__(self, path: str) -> Answer | None:
        part = self.part(path)
        self.asked.append(part)
        if part in self.slow:
            self.slow.discard(part)
            return None
        run_id = next(iter(self.local.jobs))
        started = self.asked.count("status") >= 2
        phase = "Running" if self.local.threads[run_id].is_alive() else "Succeeded"
        pod = {"metadata": {"name": run_id}, "status": {"phase": phase}}
        if part == "status":
            queued = {"queued": [{"run": run_id, "position": 1}]}
            return 200, {"data": {"status.json": json.dumps(queued)}}
        if part == "job":
            return 200, {"items": [{"spec": {"suspend": not started}}]}
        if part == "pods":
            if started and self.local.threads[run_id].ident is None:
                self.local.threads[run_id].start()
                pod["status"] = {"phase": "Running"}
            return 200, {"items": [pod] if started else []}
        if part == "pod":
            return 200, pod
        self.logs_opened += 1
        self.local.follow(run_id, self.log.append)
        self.local.lines[run_id].put(None)  # the next reader gets it all too
        return 200, "\n".join(self.log) + "\n"


@pytest.mark.parametrize(
    "slow",
    [{"status"}, {"job"}, {"pods"}, {"log"}, {"log", "pod"}],
    ids=lambda parts: "-".join(sorted(parts)),
)
def test_a_read_without_a_body_does_not_end_the_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, slow: set[str]
) -> None:
    """``status``, ``job`` and ``pods`` are read while the run is queued,
    ``log`` and ``pod`` while it runs."""
    monkeypatch.setattr(cluster, "QUIET_SECONDS", 0.5)
    real_monotonic = cluster.time.monotonic
    began = real_monotonic()
    # The place in the queue is read every 5 s: make those pass quickly.
    monkeypatch.setattr(
        cluster,
        "time",
        _Clock(lambda: began + (real_monotonic() - began) * 50),
    )
    app = repo(tmp_path / "shop", {"t.sh": "echo built"})
    local = LocalPort(tmp_path / "cluster")
    server = Server(local, slow)
    said: list[str] = []
    lines: list[str] = []
    with _serving(server) as api:
        result = run(
            Cluster(api, local),
            DEV,
            RunRequest(SourceRequest("shop", app, "HEAD"), ["sh", "t.sh"]),
            say=said.append,
            log=lines.append,
            suspend=True,
        )
    assert not server.slow, "the slow read did not happen"
    assert result["state"] == "passed", result
    assert lines.count("built") == 1
    assert any("queued #1 of 1" in text for text in said)
    assert any(cluster.API_AWAY in text for text in said) is bool(
        slow & {"job", "pods"}
    )


class _Clock:
    """``time`` for the module under test, with another ``monotonic``."""

    def __init__(self, monotonic: Callable[[], float]) -> None:
        import time

        self.monotonic, self.sleep = monotonic, lambda _s: time.sleep(0.02)


def test_the_client_gives_up_when_the_server_stays_away(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def away(*_args: Any, **_kwargs: Any) -> Any:
        raise ClusterUnreachable("gitops-cluster-failed", "no answer")

    now = [0.0]
    clock = _Clock(lambda: now[0])
    clock.sleep = lambda _s: now.__setitem__(0, now[0] + 10)
    monkeypatch.setattr(cluster, "time", clock)
    port = DevCluster(type("Away", (), {"call": away})())

    said: list[str] = []
    with pytest.raises(DevError) as raised:
        port.wait_started("run-1", 3600, said.append)
    assert raised.value.code == "dev-api-unreachable"
    assert now[0] == scheduler.ABANDONED_SECONDS and said == [cluster.API_AWAY]

    now[0] = 0.0
    with pytest.raises(DevError) as raised:
        port.ended("run-1")
    assert raised.value.code == "dev-api-unreachable"
    assert now[0] == scheduler.CLIENT_GONE_SECONDS

    now[0] = 0.0
    with pytest.raises(DevError) as raised:
        port.wait_started("run-1", 60, said.append)
    assert raised.value.code == "dev-queue-timeout" and now[0] == 60


def test_a_stream_that_drops_as_the_pod_ends_still_gives_its_last_lines(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from urllib3.exceptions import ProtocolError

    opened: list[int] = []

    def stream(self: DevCluster, pod: str) -> Any:
        opened.append(1)
        yield "one"
        if len(opened) == 1:
            raise ProtocolError("Response ended prematurely")
        yield "the result"

    monkeypatch.setattr(DevCluster, "_stream", stream)
    monkeypatch.setattr(DevCluster, "_running", lambda self, pod: False)
    monkeypatch.setattr(cluster.time, "sleep", lambda _s: None)
    seen: list[str] = []
    DevCluster(object()).follow("pod-1", seen.append)
    assert seen == ["one", "the result"]


def test_a_quiet_log_is_opened_again_as_often_as_needed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from urllib3.exceptions import ReadTimeoutError

    opened: list[int] = []

    def stream(self: DevCluster, pod: str) -> Any:
        opened.append(1)
        yield "one"
        if len(opened) < 3 * cluster.FOLLOW_ATTEMPTS:
            raise ReadTimeoutError(None, "", "Read timed out.")  # type: ignore[arg-type]
        yield "two"

    monkeypatch.setattr(DevCluster, "_stream", stream)
    monkeypatch.setattr(DevCluster, "_running", lambda self, pod: True)
    monkeypatch.setattr(cluster.time, "sleep", lambda _s: None)
    seen: list[str] = []
    DevCluster(object()).follow("pod-1", seen.append)
    assert seen == ["one", "two"]
