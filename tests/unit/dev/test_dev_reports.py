"""0.148.0: runs, holds and commands of docker and native build hosts that the
cluster's controller sends (``BuildHost(report="controller")``)."""

from __future__ import annotations

import json
import sys
import time
from collections.abc import Iterator
from contextlib import nullcontext
from pathlib import Path
from typing import Any

import pytest

from piceli.dev import reports
from piceli.dev.command import run_command
from piceli.dev.hosts import hold_record, host_queue
from piceli.dev.model import BuildHost
from piceli.gitops import GitOpsError
from piceli.gitops.state import REQUESTS_CONFIGMAP, ConfigMapChannel, DirectoryChannel
from piceli.hosts.model import HostReport
from piceli.infra import Cluster
from piceli.infra.cluster import ClusterError
from tests.unit.dev.test_dev_telemetry import (
    CALLER,
    Collector,
    _dev,
    _joined,
    collector,  # noqa: F401
    go,
)


def native(tmp_path: Path, *more: Any) -> BuildHost:
    return BuildHost.native(
        "laptop",
        state_dir=str(tmp_path / "state"),
        report=[*more, "controller"],
        machine="shop-1",
    )


@pytest.fixture(autouse=True)
def _on_the_machine(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PICELI_MACHINE", "shop-1")


@pytest.fixture
def channel(tmp_path: Path) -> Iterator[DirectoryChannel]:
    found = DirectoryChannel(tmp_path / "requests")
    found.offer_reports(True)
    reports.through(lambda: nullcontext(found))
    yield found
    reports.through(None)


def left(channel: Any) -> list[dict[str, Any]]:
    return list(channel.requests().values())


def read(body: dict[str, Any], now: float | None = None) -> Any:
    return reports.trace_of(body, now=time.time() if now is None else now)


# ------------------------------------------------------------------ the model


def test_a_host_reports_through_the_controller_and_keeps_it_in_the_config() -> None:
    host = BuildHost.docker("mini", report="controller")
    assert host.report == ("controller",)
    assert BuildHost.from_dict(host.describe()) == host
    both = BuildHost.docker(
        "mini", report=["controller", HostReport("http://127.0.0.1:4318")]
    )
    kept = BuildHost.from_dict(both.describe())
    assert kept.describe() == both.describe()
    assert kept.report[-1] == "controller" and len(kept.report) == 2
    with pytest.raises(ClusterError):
        BuildHost.docker("mini", report="collector")
    twice = BuildHost.docker("mini", report=["controller", "controller"])
    assert twice.report == ("controller",)


# ----------------------------------------------------------------- the client


def test_a_run_is_the_same_trace_as_the_client_sends(
    tmp_path: Path,
    channel: DirectoryChannel,
    collector: Collector,  # noqa: F811
) -> None:
    host = native(tmp_path, HostReport(collector.url))
    result, said = go(tmp_path, host, "exit 3", traceparent=CALLER)
    assert not any("telemetry" in line for line in said)
    (body,) = left(channel)
    assert (body["kind"], body["what"], body["host"]) == (
        "dev-report", "run", "laptop",
    )  # fmt: skip
    trace = read(body)
    root = trace.spans[0]
    assert root.name == "DEV sh agent-1" and root.ok is False
    assert root.attributes["piceli.dev.run"] == result["run"]
    assert root.attributes["piceli.dev.host"] == "laptop"
    assert root.attributes["piceli.dev.host.kind"] == "native"
    assert root.attributes["piceli.dev.host.machine"] == "shop-1"
    assert {s.attributes["piceli.dev.reported_by"] for s in trace.spans} == {"client"}
    assert trace.event.attributes["piceli.dev.reported_by"] == "client"
    sent = {
        (span["name"], span["startTimeUnixNano"], span["endTimeUnixNano"])
        for span in collector.spans()
    }
    assert sent == {(s.name, str(s.start), str(s.end)) for s in trace.spans}
    assert (
        {span["traceId"] for span in collector.spans()}
        == {f"{trace.trace_id:032x}"}
        == {CALLER[3:35]}
    )


def test_a_hold_and_its_drain_are_left(
    tmp_path: Path, channel: DirectoryChannel
) -> None:
    queue = host_queue(native(tmp_path))
    record = hold_record("laptop", "page timing", "agent-1", 600, now=time.time() - 60)
    assert queue.take_hold(record)
    queue.report.drained(record, 0)
    _joined(queue)
    assert queue.release_hold(only=record)
    _joined(queue)
    found = {body["what"]: read(body) for body in left(channel)}
    assert set(found) == {"drain", "hold"}
    drain, hold = found["drain"], found["hold"]
    assert hold.trace_id == drain.trace_id
    assert hold.spans[0].name == "HOLD laptop"
    assert hold.spans[0].attributes["piceli.dev.hold.ended"] == "released"
    assert drain.spans[0].attributes["piceli.dev.hold.drained"] is True


def test_a_command_is_left(tmp_path: Path, channel: DirectoryChannel) -> None:
    host = native(tmp_path)
    result = run_command(
        host, _dev(host), [sys.executable, "-c", "raise SystemExit(4)"],
        class_="round", name="site", cores=None, memory=None, unit=None,
        requester="agent-1", traceparent=None, say=lambda _line: None, stdout=2,
    )  # fmt: skip
    assert result["exit_code"] == 4
    (body,) = left(channel)
    assert body["what"] == "command"
    (span,) = read(body).spans
    assert span.ok is False and span.attributes["piceli.dev.host"] == "laptop"


def _line(tmp_path: Path) -> str:
    result, said = go(tmp_path, native(tmp_path), "exit 0")
    assert result["state"] == "passed"  # whatever becomes of its report
    (line,) = [line for line in said if "telemetry" in line]
    return line


def test_what_is_not_taken_is_one_line_and_never_the_runs_result(
    tmp_path: Path, channel: DirectoryChannel
) -> None:
    channel.offer_reports(False)
    line = _line(tmp_path)
    assert "not sent to the controller: it takes no reports" in line
    assert left(channel) == []


def test_without_a_cluster_or_with_a_stuck_one_the_run_ends(tmp_path: Path) -> None:
    reports.through(None)
    assert "the controller: this command knows no cluster" in _line(tmp_path / "a")

    def stuck() -> Any:
        time.sleep(4)
        raise AssertionError("token s3cret")

    reports.through(stuck)
    try:
        started = time.monotonic()
        line = _line(tmp_path / "b")
        assert "the controller: it did not take it in time" in line
        assert "s3cret" not in line
        assert time.monotonic() - started < 4
    finally:
        reports.through(None)


# ---------------------------------------------------------------- the channels


class Cluster_:
    """The requests' ConfigMap: GET, POST and merge PATCH, nothing else."""

    def __init__(self, document: dict[str, Any] | None = None) -> None:
        self.document = document
        self.calls: list[tuple[str, Any]] = []

    def call_api(self, path: str, method: str, *, body: Any = None, **_: Any) -> Any:
        assert "/configmaps" in path
        self.calls.append((method, body))
        if method == "POST":
            meta = {**body["metadata"], "uid": "u", "resourceVersion": "1"}
            self.document = {**body, "metadata": meta}
        elif method == "PATCH":
            assert path.endswith(REQUESTS_CONFIGMAP) and self.document is not None
            for part, held in (
                ("data", self.document.setdefault("data", {})),
                ("annotations", self.document["metadata"].setdefault("annotations", {})),
            ):  # fmt: skip
                change = body if part == "data" else body.get("metadata") or {}
                for key, value in (change.get(part) or {}).items():
                    held.pop(key, None)
                    if value is not None:
                        held[key] = value

        class Answer:
            data = json.dumps(self.document).encode()

        return (Answer(),)


def test_a_report_needs_only_to_read_and_patch_its_own_key() -> None:
    api = Cluster_()
    controller = ConfigMapChannel(api, "piceli-system")
    controller.offer_reports(True)
    controller.add_request("approve.x", {"kind": "approve", "env": "main"})
    before = len(api.calls)
    controller.offer_reports(True)  # already said
    assert [m for m, _ in api.calls[before:]] == ["GET"]

    api.calls.clear()
    ConfigMapChannel(api, "piceli-system").add_report("dev-report.1", {"a": 1})
    assert api.calls == [
        ("GET", None),
        ("PATCH", {"data": {"dev-report.1": '{"a": 1}'}}),
    ]
    assert set(controller.requests()) == {"approve.x", "dev-report.1"}
    controller.remove_requests(["dev-report.1"])
    assert set(controller.requests()) == {"approve.x"}
    controller.add_report("dev-report.2", {})  # removing kept the annotation

    controller.offer_reports(False)
    with pytest.raises(reports.NotTaken, match=r"0\.148\.0"):
        controller.add_report("dev-report.3", {})


def test_a_controller_without_telemetry_creates_nothing() -> None:
    api = Cluster_()
    ConfigMapChannel(api, "piceli-system").offer_reports(False)
    assert [method for method, _ in api.calls] == ["GET"]


def test_reports_leave_room_for_approvals(tmp_path: Path) -> None:
    api = Cluster_()
    for found in (ConfigMapChannel(api, "x"), DirectoryChannel(tmp_path)):
        found.offer_reports(True)
        for number in range(reports.MAX_WAITING):
            found.add_report(f"dev-report.{number}", {})
        with pytest.raises(reports.NotTaken, match="too many"):
            found.add_report("dev-report.more", {})
        found.add_request("approve.x", {"kind": "approve"})
    with pytest.raises(reports.NotTaken, match="too many"):
        reports.room({"dev-report.1": "x" * reports.MAX_WAITING_BYTES}, "x")
    reports.room({"approve.1": "x" * reports.MAX_WAITING_BYTES}, "x")


# ------------------------------------------------------- what a client may say


@pytest.fixture
def body(tmp_path: Path, channel: DirectoryChannel) -> dict[str, Any]:
    go(tmp_path, native(tmp_path), "exit 0")
    (found,) = left(channel)
    return found


def test_a_large_record_loses_its_details_and_keeps_its_result(
    body: dict[str, Any],
) -> None:
    record = {
        **body["record"],
        "queue": {str(n): "x" * 900 for n in range(90)},
        "tests": {"failed": 500, "failed_names": ["t" * 50] * 500},
    }
    packed = reports.pack("run", "laptop", record, {})
    assert "queue" not in packed["record"]
    assert len(packed["record"]["tests"]["failed_names"]) == 20
    assert len(json.dumps(packed)) < reports.MAX_REPORT
    assert read(packed).spans[0].name == "DEV sh agent-1"


@pytest.mark.parametrize(
    "change",
    [
        {"what": "deploy"},
        {"what": None},
        {"host": "Not A Host"},
        {"host": ["laptop"]},
        {"record": "text"},
        {"record": {}},
        {"more": None},
        {"what": "hold"},
        {"record": {"run": "../x", "host": {}}},
        {"record": {"run": "r-1", "host": "laptop"}},
        {"more": {str(n): "x" * 900 for n in range(90)}},
    ],
    ids=lambda change: json.dumps(change)[:30],
)
def test_what_is_no_report_is_refused(
    body: dict[str, Any], change: dict[str, Any]
) -> None:
    with pytest.raises(ValueError, match="development report"):
        read({**body, **change})


def test_times_that_cannot_be_right_are_refused(body: dict[str, Any]) -> None:
    for days in (-1, 15):
        with pytest.raises(ValueError, match="times"):
            read(body, time.time() + days * 86_400)


def test_values_no_encoder_takes_are_dropped() -> None:
    deep: Any = "end"
    for _ in range(10):
        deep = [deep]
    assert reports.clean(
        {"a": float("nan"), "b": 2**70, "c": "x" * 5000, "d": object(), "e": True}
    ) == {"a": None, "b": None, "c": "x" * 1000, "d": None, "e": True}
    assert "end" not in json.dumps(reports.clean(deep))


# -------------------------------------------------------------- the controller


def test_the_controller_makes_the_trace(tmp_path: Path, body: dict[str, Any]) -> None:
    pytest.importorskip("opentelemetry.sdk")
    from tests.unit.infra.test_controller_otel import Signals

    signals = Signals()
    controller = signals.telemetry(tmp_path, {"now": time.time()})
    controller.dev_report(read(body))
    spans = signals.spans.get_finished_spans()
    (root,) = [span for span in spans if span.name == "DEV sh agent-1"]
    assert root.parent is None
    assert root.context.trace_id == read(body).trace_id
    assert root.attributes["piceli.dev.reported_by"] == "client"
    assert len(signals.events("piceli.dev.run.finished")) == 1


# ------------------------------------------------------------------ the access


KUBECONFIG = """\
apiVersion: v1
kind: Config
clusters: [{name: c, cluster: {server: "https://gate.example.org:6443"}}]
contexts: [{name: default, context: {cluster: c, user: u}}]
users: [{name: u, user: {token: s3cret}}]
"""


def _opened(monkeypatch: pytest.MonkeyPatch, **env: str) -> Any:
    from piceli.k8s.cli import cluster as cli

    for name in (cli.REPORT_KUBECONFIG, cli.REPORT_CONTEXT):
        monkeypatch.delenv(name, raising=False)
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    declared = Cluster(
        "shop", api="https://api.example.org:6443", credentials="no-such-profile"
    )
    cli.report_through(declared)
    assert reports._opener is not None
    return reports._opener()


def test_a_machine_without_the_profile_names_its_own_kubeconfig(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.setenv("HOME", str(tmp_path))
    file = tmp_path / "kubeconfig"
    file.write_text(KUBECONFIG)
    file.chmod(0o600)
    try:
        with (
            pytest.raises(reports.NotTaken, match="no credentials"),
            _opened(monkeypatch),
        ):
            pass
        with (
            pytest.raises(reports.NotTaken, match="together"),
            _opened(monkeypatch, PICELI_DEV_REPORT_KUBECONFIG=str(file)),
        ):
            pass
        access = {
            "PICELI_DEV_REPORT_KUBECONFIG": str(file),
            "PICELI_DEV_REPORT_CONTEXT": "default",
        }
        with _opened(monkeypatch, **access) as found:
            assert found.namespace == "piceli-system"
            assert found.client.configuration.host == "https://gate.example.org:6443"
        with (
            pytest.raises(reports.NotTaken, match="cannot be used"),
            _opened(monkeypatch, **{**access, "PICELI_DEV_REPORT_CONTEXT": "other"}),
        ):
            pass
    finally:
        reports.through(None)


def test_a_malformed_report_is_a_refused_request() -> None:
    from piceli.infra.controller import CompositionController

    with pytest.raises(GitOpsError) as raised:
        CompositionController._dev_report(
            type("C", (), {"clock": staticmethod(time.time)})(),  # type: ignore[arg-type]
            {"kind": "dev-report"},
        )
    assert raised.value.code == "gitops-request-invalid"
