"""0.103.0: ``piceli dev hold`` on a native build host (its queue files under
``state_dir``, no engine, no cluster): one hold per host, the drain wait,
``-- CMD`` that ends the hold, ``--release`` and ``dev hosts`` showing it."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

from piceli.dev.hosts import Entry, FileQueue
from piceli.dev.model import BuildHost, DevBuilds, DevProfile
from piceli.infra import Cluster, Node
from piceli.k8s.cli import app

IMAGE = "ghcr.io/example/builder@sha256:" + "a" * 64


@pytest.fixture
def host(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    import piceli.k8s.cli.dev as dev_cli

    state = tmp_path / "state"
    laptop = BuildHost.native("laptop", state_dir=str(state))
    cluster = Cluster(
        "c", api="https://10.255.0.1:6443", credentials="c",
        nodes=[Node("pi00", arch="arm64", roles=["workloads"])],
        dev=DevBuilds(
            node=None, image=IMAGE, hosts=[laptop],
            profiles=[DevProfile("sh", tools=["sh"], toolchain=None)],
        ),
    )  # fmt: skip
    monkeypatch.setattr(dev_cli, "load_cluster", lambda ref: cluster)
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("PICELI_DEV_REQUESTER", "agent-1")
    return {"queue": state / "queue", "hold": state / "queue" / "hold.json"}


def invoke(*args: str) -> Any:
    return CliRunner().invoke(
        app, ["dev", "hold", "--cluster", "infra.py:c", "--host", "laptop", *args]
    )


def test_a_hold_drains_stays_and_a_second_one_is_refused(
    host: dict[str, Any],
) -> None:
    result = invoke("--for", "10m", "--reason", "benchmark", "--json")
    assert result.exit_code == 0, result.stdout + result.stderr
    body = json.loads(result.stdout)
    assert body["schema"] == "piceli.dev-hold.v1"
    assert (body["host"], body["reason"], body["by"]) == (
        "laptop",
        "benchmark",
        "agent-1",
    )
    assert body["drained"] is True and body["still_running"] == []
    assert "drained: nothing runs" in result.stderr
    assert host["hold"].exists()  # it stays until --for or --release

    again = invoke("--for", "5m", "--reason", "profiling", "--requester", "agent-2")
    assert again.exit_code == 2
    refused = json.loads(again.stdout)
    assert refused["reason"] == "dev-host-held"
    assert "held by agent-1 until " in refused["message"]
    assert refused["message"].endswith(": benchmark")
    assert refused["hold"]["by"] == "agent-1"


def test_dev_hosts_shows_the_hold_with_its_time_left(host: dict[str, Any]) -> None:
    assert invoke("--for", "10m", "--reason", "benchmark").exit_code == 0
    result = CliRunner().invoke(
        app, ["dev", "hosts", "--cluster", "infra.py:c", "--json"]
    )
    assert result.exit_code == 0, result.stdout + result.stderr
    (shown,) = json.loads(result.stdout)["hosts"]
    assert shown["queue"]["hold"]["reason"] == "benchmark"
    (line,) = [item for item in result.stderr.splitlines() if "HELD" in item]
    assert "HELD by agent-1 until " in line and "left): benchmark" in line


def test_release_ends_the_hold(host: dict[str, Any]) -> None:
    assert invoke("--for", "10m", "--reason", "benchmark").exit_code == 0
    result = invoke("--release", "--json")
    assert result.exit_code == 0, result.stdout + result.stderr
    body = json.loads(result.stdout)
    assert body["released"] is True and body["hold"]["reason"] == "benchmark"
    assert not host["hold"].exists()
    again = invoke("--release", "--json")
    assert json.loads(again.stdout)["released"] is False
    assert "not held" in again.stderr


def test_the_drain_bound_passes_and_says_what_still_runs(
    host: dict[str, Any],
) -> None:
    queue = FileQueue(host["queue"])
    running = Entry("r-001", "agent-2", "round", "2026-10-17T10:00:00.000Z")
    assert queue.claim(0, running)  # held by this test: it runs on
    try:
        result = invoke(
            "--for", "10m", "--reason", "benchmark", "--drain-timeout", "0", "--json"
        )
    finally:
        queue.release(0)
    assert result.exit_code == 0, result.stdout + result.stderr
    body = json.loads(result.stdout)
    assert body["drained"] is False
    assert body["still_running"] == [
        {"run": "r-001", "requester": "agent-2", "priority": "round"}
    ]
    assert "still running: run r-001 (agent-2, round)" in result.stderr


def test_a_command_runs_while_held_and_its_exit_ends_the_hold(
    host: dict[str, Any], tmp_path: Path
) -> None:
    seen = tmp_path / "held-while-running"
    script = f'test -f "{host["hold"]}" && touch "{seen}"'
    result = invoke(
        "--for", "10m", "--reason", "benchmark", "--json", "--", "sh", "-c", script
    )
    assert result.exit_code == 0, result.stdout + result.stderr
    body = json.loads(result.stdout)
    assert body["exit_code"] == 0 and body["released"] is True
    assert seen.exists() and not host["hold"].exists()

    failing = invoke(
        "--for", "10m", "--reason", "benchmark", "--", "sh", "-c", "exit 3"
    )
    assert failing.exit_code == 3  # the command's own exit code
    assert not host["hold"].exists()


def test_an_interrupt_before_it_returns_removes_the_hold(
    host: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    import piceli.dev.hosts as dev_hosts

    def interrupted(*_args: Any, **_kwargs: Any) -> list[dict[str, Any]]:
        assert host["hold"].exists()  # taken before the drain
        raise KeyboardInterrupt

    monkeypatch.setattr(dev_hosts, "drain", interrupted)
    result = invoke("--for", "10m", "--reason", "benchmark")
    assert result.exit_code == 1
    assert "interrupted" in result.stderr
    assert not host["hold"].exists()


@pytest.mark.parametrize(
    "args",
    [
        ["--reason", "benchmark"],
        ["--for", "10m"],
        ["--for", "soon", "--reason", "benchmark"],
        ["--for", "0", "--reason", "benchmark"],
        ["--release", "--", "true"],
    ],
)
def test_a_hold_without_its_duration_or_reason_is_refused(
    host: dict[str, Any], args: list[str]
) -> None:
    result = invoke(*args)
    assert result.exit_code == 2
    assert json.loads(result.stdout)["reason"] == "dev-hold-invalid"
    assert not host["hold"].exists()
