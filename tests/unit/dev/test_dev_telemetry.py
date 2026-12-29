"""0.142.0: runs and holds of docker and native build hosts as OpenTelemetry,
sent by the client to ``BuildHost(report=)``; a caller's ``TRACEPARENT``."""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import threading
import time
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest

from piceli.dev import telemetry
from piceli.dev.client import RunRequest, run
from piceli.dev.hosts import (
    DockerQueue,
    Entry,
    FileQueue,
    NativePort,
    hold_record,
    host_queue,
)
from piceli.dev.model import BuildHost, DevBuilds, DevProfile
from piceli.dev.pack import SourceRequest
from piceli.dev.scheduler import Scheduler
from piceli.hosts.model import HostReport
from piceli.infra.cluster import ClusterError
from tests.unit.dev.test_pack import repo

IMAGE = "ghcr.io/example/builder@sha256:" + "a" * 64
CALLER = "00-4bf92f3577b34da6a3ce929d0e0e4736-00f067aa0ba902b7-01"


class Collector:
    """A local OTLP/HTTP receiver; ``delay`` makes it a stuck one."""

    def __init__(self) -> None:
        self.requests: list[tuple[str, dict[str, str], dict[str, Any]]] = []
        self.delay = 0.0
        self.status = 200
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:
                body = self.rfile.read(int(self.headers["Content-Length"]))
                time.sleep(outer.delay)
                outer.requests.append(
                    (self.path, dict(self.headers.items()), json.loads(body))
                )
                try:
                    self.send_response(outer.status)
                    self.end_headers()
                    self.wfile.write(b"{}")
                except OSError:
                    pass

            def log_message(self, *_args: Any) -> None:
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"

    def spans(self) -> list[dict[str, Any]]:
        return [
            {**span, "attributes": attributes(span)}
            for path, _headers, body in self.requests
            if path == "/v1/traces"
            for resource in body["resourceSpans"]
            for scope in resource["scopeSpans"]
            for span in scope["spans"]
        ]

    def events(self) -> list[dict[str, Any]]:
        return [
            {**record, "attributes": attributes(record)}
            for path, _headers, body in self.requests
            if path == "/v1/logs"
            for resource in body["resourceLogs"]
            for scope in resource["scopeLogs"]
            for record in scope["logRecords"]
        ]


def attributes(item: dict[str, Any]) -> dict[str, Any]:
    found = {}
    for pair in item["attributes"]:
        ((kind, value),) = pair["value"].items()
        if kind == "intValue":
            value = int(value)
        if kind == "arrayValue":
            value = [v["stringValue"] for v in value["values"]]
        found[pair["key"]] = value
    return found


@pytest.fixture
def collector() -> Iterator[Collector]:
    found = Collector()
    yield found
    found.server.shutdown()
    found.server.server_close()


def native(tmp_path: Path, *urls: str, **options: Any) -> BuildHost:
    return BuildHost.native(
        "laptop",
        state_dir=str(tmp_path / "state"),
        report=[HostReport(url, **options) for url in urls],
    )


def _dev(*hosts: BuildHost, timeout: str = "1h") -> DevBuilds:
    return DevBuilds(
        node=None, image=IMAGE, hosts=list(hosts),
        profiles=[DevProfile("sh", tools=["sh"], toolchain=None, timeout=timeout)],
    )  # fmt: skip


def go(tmp_path: Path, host: BuildHost, script: str, **options: Any) -> Any:
    timeout = options.pop("timeout", "1h")
    said: list[str] = []
    app = repo(tmp_path / "shop", {"t.sh": script})
    dev = _dev(host, timeout=timeout)
    result = run(
        NativePort(host, dev, poll=0.05), dev,
        RunRequest(
            SourceRequest("shop", app, None), ["sh", "t.sh"], requester="agent-1",
            **options,
        ),
        say=said.append, host=host,
    )  # fmt: skip
    return result, said


# ------------------------------------------------------------------ declared


def test_a_host_declares_where_it_reports_and_keeps_it_through_the_config() -> None:
    one = HostReport("http://127.0.0.1:4318")
    two = HostReport("http://collector:4318", insecure=True, headers_file="/run/h")
    host = BuildHost.docker("mini", report=[one, two])
    assert host.report == (one, two)
    assert BuildHost.docker("mini", report=one).report == (one,)
    again = BuildHost.from_dict(json.loads(json.dumps(host.describe())))
    assert again.describe() == host.describe()
    assert "report" not in BuildHost.docker("mini").describe()
    assert BuildHost.from_dict(BuildHost.docker("mini").describe()).report is None


def test_a_wrong_report_is_refused() -> None:
    one = HostReport("https://collector:4318")
    for report in ("https://collector:4318", [], [one, one], [one, "x"]):
        with pytest.raises(ClusterError, match="host mini: BuildHost"):
            BuildHost.docker("mini", report=report)
    with pytest.raises(ClusterError, match="docker and native hosts"):
        BuildHost.cluster("builder-1", report=one)


# ------------------------------------------------------------------ runs


def test_a_run_on_a_native_host_is_a_trace_and_an_event(
    tmp_path: Path, collector: Collector
) -> None:
    secret = tmp_path / "headers"
    secret.write_text("Authorization: Bearer s3cret\n")
    secret.chmod(0o600)
    host = native(tmp_path, collector.url, headers_file=str(secret))
    result, said = go(tmp_path, host, "exit 3")
    assert result["state"] == "failed"
    assert not any("telemetry" in line for line in said)
    assert "s3cret" not in "".join(said)
    assert {h["Authorization"] for _p, h, _b in collector.requests} == {"Bearer s3cret"}
    spans = {span["name"]: span for span in collector.spans()}
    root = spans["DEV sh agent-1"]
    assert "parentSpanId" not in root and root["status"]["code"] == 2
    found = root["attributes"]
    assert found["piceli.dev.run"] == found["cicd.pipeline.run.id"] == result["run"]
    assert found["piceli.dev.state"] == "failed"
    assert found["piceli.dev.exit_code"] == 3
    assert found["error.type"] == "dev-command-failed"
    assert found["cicd.pipeline.name"] == "dev/sh"
    assert found["cicd.pipeline.result"] == "failure"
    assert found["cicd.worker.name"] == found["piceli.dev.host"] == "laptop"
    assert found["piceli.dev.host.kind"] == "native"
    assert found["piceli.dev.queue.wait"] >= 0
    names = [span["name"] for span in collector.spans()]
    assert names.count("queue") == 1 and {"pack", "transfer"} <= set(names)
    for span in collector.spans():
        assert int(span["startTimeUnixNano"]) <= int(span["endTimeUnixNano"])
        if span is not root and span["name"] != root["name"]:
            assert span["parentSpanId"] == root["spanId"]
            assert span["attributes"]["cicd.pipeline.task.name"] == span["name"]
            assert span["attributes"]["cicd.pipeline.run.id"] == result["run"]
    (event,) = collector.events()
    assert event["eventName"] == "piceli.dev.run.finished"
    assert (event["traceId"], event["spanId"]) == (root["traceId"], root["spanId"])
    assert event["severityText"] == "ERROR"
    assert event["attributes"]["piceli.event.id"].endswith(f"{result['run']}:finished")


def test_a_run_stopped_by_its_limit_is_a_timeout(
    tmp_path: Path, collector: Collector
) -> None:
    host = native(tmp_path, collector.url)
    result, _said = go(tmp_path, host, "sleep 30", timeout="1s")
    assert result["state"] == "timed-out"
    (event,) = collector.events()
    assert event["attributes"]["cicd.pipeline.result"] == "timeout"


def test_an_interrupted_run_is_a_cancellation(
    tmp_path: Path, collector: Collector, monkeypatch: pytest.MonkeyPatch
) -> None:
    def interrupted(*_args: Any) -> None:
        raise KeyboardInterrupt

    monkeypatch.setattr(NativePort, "follow", interrupted)
    result, _said = go(tmp_path, native(tmp_path, collector.url), "true")
    assert result["state"] == "cancelled"
    (event,) = collector.events()
    assert event["attributes"]["cicd.pipeline.result"] == "cancellation"
    assert event["severityText"] == "INFO"


def test_a_run_that_never_got_a_slot_shows_its_wait(
    tmp_path: Path, collector: Collector
) -> None:
    queue = FileQueue(tmp_path / "state" / "queue")
    assert queue.claim(0, Entry("r-0", "agent-2", "agent", "2026-10-08T07:00:00Z"))
    try:
        result, _said = go(
            tmp_path, native(tmp_path, collector.url), "true", queue_timeout=0.3
        )
    finally:
        queue.release(0)
    assert result["reason"] == "dev-queue-timeout"
    assert [span["name"] for span in collector.spans()] == ["DEV sh agent-1", "queue"]
    assert collector.events()[0]["attributes"]["cicd.pipeline.result"] == "timeout"


def test_a_client_ended_by_a_signal_still_sends_and_dies_of_the_signal(
    tmp_path: Path, collector: Collector
) -> None:
    script = (
        "import os,signal,sys,time\n"
        "from piceli import tempfiles\n"
        "from piceli.dev.model import BuildHost\n"
        "from piceli.dev.telemetry import RunReport\n"
        "from piceli.hosts.model import HostReport\n"
        "host=BuildHost.native('laptop',report=HostReport(sys.argv[1]))\n"
        "tempfiles.install_signal_cleanup()\n"
        "RunReport(host,run='r-1',requester='a',priority='agent',profile='sh',"
        "say=print).created()\n"
        "os.kill(os.getpid(),signal.SIGTERM); time.sleep(20)\n"
    )
    done = subprocess.run(
        [sys.executable, "-c", script, collector.url], timeout=60, check=False
    )
    assert done.returncode == -signal.SIGTERM
    (event,) = collector.events()
    assert event["attributes"]["piceli.dev.state"] == "cancelled"
    assert event["attributes"]["piceli.dev.run"] == "r-1"


def test_an_endpoint_that_does_not_answer_costs_a_bounded_wait_and_one_line(
    tmp_path: Path, collector: Collector, monkeypatch: pytest.MonkeyPatch
) -> None:
    other = Collector()
    try:
        collector.delay = 30
        host = native(tmp_path, collector.url, other.url)
        monkeypatch.setattr(telemetry, "REPORT_TIMEOUT", 0.5)
        record = {"run": "r-1", "state": "passed", "profile": "sh"}
        trace, _ = telemetry.describe_run(record, cluster="host:laptop", now=10**18)
        said: list[str] = []
        began = time.monotonic()
        assert not telemetry.send(
            host.report, trace, say=said.append, what="run r-1", left={}, timeout=0.5
        )
        assert time.monotonic() - began < 5
        (line,) = said
        assert "run r-1 not sent to 127.0.0.1" in line and "dropped" in line
        assert len(other.events()) == 1  # each endpoint on its own
    finally:
        other.server.shutdown()
        other.server.server_close()


def test_a_run_passes_when_its_telemetry_cannot_be_sent(tmp_path: Path) -> None:
    shown = tmp_path / "headers"
    shown.write_text("Authorization: Bearer s3cret\n")
    shown.chmod(0o644)
    host = native(tmp_path, "http://127.0.0.1:9", headers_file=str(shown))
    result, said = go(tmp_path, host, "true")
    assert result["state"] == "passed"
    (line,) = [item for item in said if "telemetry" in item]
    assert "readable by others" in line and "s3cret" not in line


@pytest.mark.parametrize(
    ("record", "result"),
    [
        ({"state": "passed"}, "success"),
        ({"state": "failed", "reason": "dev-command-failed"}, "failure"),
        ({"state": "failed", "reason": "dev-artifacts-too-large"}, "failure"),
        ({"state": "failed", "reason": "dev-run-out-of-memory"}, "error"),
        (
            {
                "state": "failed",
                "reason": "dev-command-failed",
                "health": {"kind": "x"},
            },
            "error",
        ),
        ({"state": "error", "reason": "dev-cache-over-cap"}, "error"),
        ({"state": "error", "reason": "dev-host-unavailable"}, "error"),
        ({"state": "error", "reason": "dev-run-timed-out"}, "timeout"),
        ({"state": "timed-out"}, "timeout"),
        ({"state": "cancelled", "reason": "dev-run-client-gone"}, "cancellation"),
    ],
)
def test_the_result_says_whose_red_it_is(record: dict[str, Any], result: str) -> None:
    assert telemetry.pipeline_result(record) == result


# ------------------------------------------------------------------ TRACEPARENT


def test_a_run_is_under_its_callers_span(tmp_path: Path, collector: Collector) -> None:
    host = native(tmp_path, collector.url)
    for _ in range(2):
        go(tmp_path / str(_), host, "true", traceparent=CALLER)
    spans = collector.spans()
    assert {span["traceId"] for span in spans} == {CALLER[3:35]}
    roots = [span for span in spans if span["name"] == "DEV sh agent-1"]
    assert {span["parentSpanId"] for span in roots} == {CALLER[36:52]}
    # Two runs in one trace: no two spans share an id.
    assert len({span["spanId"] for span in spans}) == len(spans)


def test_the_cli_takes_traceparent_from_its_environment(
    tmp_path: Path, collector: Collector, monkeypatch: pytest.MonkeyPatch
) -> None:
    from typer.testing import CliRunner

    import piceli.k8s.cli.dev as dev_cli
    from piceli.infra import Cluster, Node
    from piceli.k8s.cli import app

    cluster = Cluster(
        "c", api="https://10.255.0.1:6443", credentials="c",
        nodes=[Node("pi00", arch="arm64", roles=["workloads"])],
        dev=_dev(native(tmp_path, collector.url)),
    )  # fmt: skip
    monkeypatch.setattr(dev_cli, "load_cluster", lambda ref: cluster)
    monkeypatch.chdir(repo(tmp_path / "shop", {"t.sh": "true"}))
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    argv = ["dev", "run", "--cluster", "infra.py:c", "--", "sh", "t.sh"]
    monkeypatch.setenv("TRACEPARENT", CALLER)
    assert CliRunner().invoke(app, argv).exit_code == 0
    assert {span["traceId"] for span in collector.spans()} == {CALLER[3:35]}
    collector.requests.clear()
    monkeypatch.setenv("TRACEPARENT", "00-nope")
    result = CliRunner().invoke(app, argv)
    assert result.exit_code == 0 and "TRACEPARENT ignored" in result.stderr
    (root,) = [s for s in collector.spans() if "parentSpanId" not in s]
    assert root["traceId"] != CALLER[3:35]


# ------------------------------------------------------------------ holds


def _joined(queue: Any) -> None:
    for thread in queue.report.threads:
        thread.join(10)


def test_a_released_hold_says_who_waited_for_how_long(
    tmp_path: Path, collector: Collector
) -> None:
    host = native(tmp_path, collector.url)
    queue = host_queue(host)
    now = time.time()
    record = hold_record("laptop", "page timing", "agent-1", 600, now=now - 60)
    assert queue.take_hold(record)
    waiting = tmp_path / "state" / "queue" / "waiting"
    for name, created in (("r-1", now - 90), ("r-2", now - 20)):
        entry = Entry(name, "agent-2", "agent", telemetry_iso(created))
        (waiting / f"{name}.json").write_text(
            json.dumps({**entry.__dict__, "pid": os.getpid()})
        )
    queue.report.drained(record, 0)
    assert queue.release_hold(only=record) and queue.hold() is None
    _joined(queue)
    spans = {span["name"]: span for span in collector.spans()}
    assert set(spans) == {"HOLD laptop", "drain"}
    root, drain = spans["HOLD laptop"], spans["drain"]
    assert drain["parentSpanId"] == root["spanId"]
    assert drain["traceId"] == root["traceId"]
    assert drain["attributes"]["piceli.dev.hold.drained"] is True
    assert 58 <= drain["attributes"]["piceli.dev.hold.drain.seconds"] <= 75
    found = root["attributes"]
    assert found["piceli.dev.hold.reason"] == "page timing"
    assert found["piceli.dev.hold.by"] == "agent-1"
    assert found["piceli.dev.hold.ended"] == "released"
    assert found["cicd.worker.name"] == "laptop"
    assert found["piceli.dev.hold.waited.count"] == 2
    # r-1 was queued before the hold: only its time behind it counts.
    assert [text.split()[0] for text in found["piceli.dev.hold.waited"]] == [
        "r-1", "r-2",
    ]  # fmt: skip
    assert 76 <= found["piceli.dev.hold.waited.seconds"] <= 95


def telemetry_iso(seconds: float) -> str:
    from piceli.dev.hosts import _iso_ms

    return _iso_ms(seconds)


def test_an_expired_hold_is_sent_once_by_who_finds_it(
    tmp_path: Path, collector: Collector
) -> None:
    host = native(tmp_path, collector.url)
    first, second = host_queue(host), host_queue(host)
    record = hold_record("laptop", "benchmark", "agent-1", 10, now=time.time() - 60)
    assert first.take_hold(record)
    assert second.hold() is None and first.hold() is None
    _joined(first)
    _joined(second)
    (root,) = collector.spans()
    assert root["attributes"]["piceli.dev.hold.ended"] == "expired"
    seconds = (int(root["endTimeUnixNano"]) - int(root["startTimeUnixNano"])) / 1e9
    assert seconds == 10  # its end is its --for, not when it was found


def test_only_the_docker_client_that_removed_the_marker_reports(
    collector: Collector,
) -> None:
    from piceli.dev.hosts import HOLD_LABELS, ContainerCli

    record = hold_record("mini", "benchmark", "agent-1", 10, now=time.time() - 60)
    labels = {label: record[key] for key, label in HOLD_LABELS.items()}
    removed = [b"piceli-dev-mini-hold\n", b""]

    def engine(argv: list[str], **_: Any) -> subprocess.CompletedProcess[bytes]:
        out = json.dumps(labels).encode() if argv[1] == "inspect" else b""
        return subprocess.CompletedProcess(
            argv, 0, removed.pop(0) if argv[1] == "rm" else out, b""
        )

    host = BuildHost.docker("mini", report=HostReport(collector.url))
    queue = DockerQueue(ContainerCli(host, runner=engine))
    assert queue.hold() is None and queue.hold() is None
    _joined(queue)
    assert [span["name"] for span in collector.spans()] == ["HOLD mini"]


def test_a_host_without_a_report_sends_nothing(tmp_path: Path) -> None:
    assert host_queue(BuildHost.native("x", state_dir=str(tmp_path))).report is None


# ------------------------------------------------------------------ the controller


class HeldPort:
    """A scheduler's port whose hold and Jobs the test sets."""

    def __init__(self) -> None:
        self.found: Any = None
        self.items: list[dict[str, Any]] = []

    def hold(self) -> Any:
        if isinstance(self.found, Exception):
            raise self.found
        return self.found

    def jobs(self, selector: str | None = None) -> list[dict[str, Any]]:
        return list(self.items)

    def status(self) -> None:
        return None

    def node(self, name: str) -> dict[str, Any]:
        return {}

    def unsuspend(self, run: str) -> None:
        pass

    def delete(self, run: str) -> None:
        pass

    def result(self, run: str) -> None:
        return None

    def failure(self, run: str) -> None:
        return None

    def publish(self, document: dict[str, Any]) -> None:
        self.document = document


def _job(run_id: str, created: float, suspend: bool = True) -> dict[str, Any]:
    from tests.unit.dev.test_scheduler import job

    stamp = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(created))
    return job(run_id, created=stamp, suspend=suspend)


def test_the_scheduler_follows_a_hold_of_the_builder_node() -> None:
    clock = {"now": 1_790_000_000.0}
    port, ended = HeldPort(), []
    scheduler = Scheduler(
        port, DevBuilds(node="builder-1", image=IMAGE, slots=1),
        clock=lambda: clock["now"], on_hold_ended=ended.append,
    )  # fmt: skip
    port.found = hold_record("builder-1", "timing", "agent-1", 600, now=clock["now"])
    port.items = [
        _job("r-0", clock["now"] - 5, suspend=False), _job("r-1", clock["now"] - 5),
    ]  # fmt: skip
    scheduler.tick()
    clock["now"] += 40
    port.items = port.items[1:]
    scheduler.tick()  # drained; r-1 still waits
    clock["now"] += 10
    port.found = RuntimeError("api down")
    scheduler.tick()  # a failed read is not the hold's end
    assert ended == []
    port.items = []  # r-1 gave up before the hold ended
    port.found = hold_record(
        "builder-1", "timing", "agent-1", 600, now=clock["now"] - 50
    )
    scheduler.tick()
    clock["now"] += 10
    port.found = None
    scheduler.tick()
    scheduler.tick()
    (found,) = ended
    assert found["how"] == "released" and found["ended_at"] == clock["now"]
    assert found["drained_at"] == 1_790_000_040.0
    (waited,) = found["waited"]
    assert (waited["run"], waited["seconds"]) == ("r-1", 40.0)


def test_the_controller_sends_a_run_under_its_caller_and_a_hold(
    tmp_path: Path,
) -> None:
    pytest.importorskip("opentelemetry.sdk")
    from piceli.dev.jobs import TRACEPARENT_ANNOTATION
    from tests.unit.infra.test_controller_otel import Signals

    signals = Signals()
    clock = {"now": 1_790_000_000.0}
    controller = signals.telemetry(tmp_path, clock)
    port = HeldPort()
    scheduler = Scheduler(
        port, DevBuilds(node="builder-1", image=IMAGE, slots=1),
        clock=lambda: clock["now"], on_finished=controller.dev_run,
        on_hold_ended=controller.dev_hold,
    )  # fmt: skip
    good, bad = _job("r-1", clock["now"] - 5), _job("r-2", clock["now"] - 5)
    good["metadata"]["annotations"] = {TRACEPARENT_ANNOTATION: CALLER}
    bad["metadata"]["annotations"] = {TRACEPARENT_ANNOTATION: "00-nope"}
    port.items = [good, bad]
    port.found = hold_record("builder-1", "timing", "agent-1", 600, now=clock["now"])
    scheduler.tick()
    clock["now"] += 30
    scheduler.tick()
    port.items, port.found = [], None
    scheduler.tick()
    spans = signals.spans.get_finished_spans()
    roots = {
        span.attributes["piceli.dev.run"]: span
        for span in spans
        if "piceli.dev.run" in span.attributes
    }
    assert f"{roots['r-1'].context.trace_id:032x}" == CALLER[3:35]
    assert f"{roots['r-1'].parent.span_id:016x}" == CALLER[36:52]
    assert roots["r-2"].parent is None
    assert roots["r-1"].attributes["cicd.worker.name"] == "builder-1"
    assert roots["r-1"].attributes["cicd.pipeline.result"] == "cancellation"
    (hold,) = [span for span in spans if span.name == "HOLD builder-1"]
    assert hold.attributes["piceli.dev.hold.waited.count"] == 2
    (drain,) = [span for span in spans if span.name == "drain"]
    assert drain.parent.span_id == hold.context.span_id
    assert "traceparent" not in json.dumps(port.document)
    events = signals.events("piceli.dev.run.finished")
    assert events[0].trace_id == roots["r-1"].context.trace_id or (
        events[1].trace_id == roots["r-1"].context.trace_id
    )
