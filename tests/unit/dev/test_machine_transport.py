"""0.105.0: ``BuildHost(machine=, ssh=)``: the engine of a machine is reached
through its local socket on that machine and through ``ssh`` from any other,
and holds, queue records and ``dev hosts`` say which."""

from __future__ import annotations

import json
import subprocess
from typing import Any

import pytest

from piceli.dev.hosts import (
    ContainerCli,
    Entry,
    HostState,
    history_record,
    machine_text,
)
from piceli.dev.model import BuildHost, DevError, local_machine
from piceli.infra.cluster import ClusterError

SOCKET = "unix:///var/run/docker.sock"
SSH = "ssh://builder@shop-1.example.org"


def shop(**options: Any) -> BuildHost:
    return BuildHost.docker(
        "shop-docker", context=SOCKET, machine="shop-1", ssh=SSH, **options
    )


def test_the_local_socket_on_the_machine_and_ssh_from_any_other(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    host = shop()
    monkeypatch.setenv("PICELI_MACHINE", "Shop-1.example.org")  # short name, any case
    assert local_machine() == "shop-1"
    assert (host.transport(), host.engine_context()) == ("local", SOCKET)
    assert ContainerCli(host).argv("ps") == ["docker", "--host", SOCKET, "ps"]
    monkeypatch.setenv("PICELI_MACHINE", "laptop")
    assert (host.transport(), host.engine_context()) == ("ssh", SSH)
    assert ContainerCli(host).argv("ps") == ["docker", "--host", SSH, "ps"]
    # No context: the CLI's default on the machine, ssh elsewhere.
    bare = BuildHost.docker("shop-docker", machine="shop-1", ssh=SSH)
    assert ContainerCli(bare).argv("ps") == ["docker", "--host", SSH, "ps"]
    monkeypatch.setenv("PICELI_MACHINE", "shop-1")
    assert ContainerCli(bare).argv("ps") == ["docker", "ps"]


def test_the_machine_name_defaults_to_the_short_host_name(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("PICELI_MACHINE", raising=False)
    monkeypatch.setattr("socket.gethostname", lambda: "Laptop.local")
    assert local_machine() == "laptop"


def test_without_ssh_nothing_changes(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PICELI_MACHINE", "laptop")
    plain = BuildHost.docker("mini", context="ssh://me@mini", machine="shop-1")
    assert plain.transport() is None and plain.engine_context() == "ssh://me@mini"
    assert "ssh" not in plain.describe()  # earlier declarations keep their hashes
    assert "ssh" not in BuildHost.docker("laptop").describe()
    described = shop().describe()
    assert described["ssh"] == SSH and described["machine"] == "shop-1"
    assert BuildHost.from_dict(described) == shop()


@pytest.mark.parametrize(
    ("options", "reason"),
    [
        ({"ssh": SSH}, "needs machine"),
        ({"ssh": "http://x", "machine": "shop-1"}, "ssh://"),
        ({"ssh": "ssh://", "machine": "shop-1"}, "ssh://"),
        (
            {"ssh": SSH, "machine": "shop-1", "context": "ssh://me@other"},
            "local unix://",
        ),
        ({"ssh": SSH, "machine": "shop-1", "context": "colima"}, "local unix://"),
    ],
)
def test_an_invalid_ssh_is_refused(options: dict[str, str], reason: str) -> None:
    with pytest.raises(ClusterError, match=reason):
        BuildHost.docker("shop-docker", **options)


def test_ssh_is_for_docker_hosts() -> None:
    with pytest.raises(ClusterError, match="docker hosts only"):
        BuildHost.native("mac", machine="shop-1", ssh=SSH)


def test_hosts_and_records_name_the_machine_and_the_transport(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("PICELI_MACHINE", "laptop")
    host = shop()
    assert machine_text(host) == "machine shop-1 (ssh)"
    monkeypatch.setenv("PICELI_MACHINE", "shop-1")
    assert machine_text(host) == "machine shop-1 (local socket)"
    assert machine_text(BuildHost.docker("a", machine="shop-1")) == "machine shop-1"
    assert machine_text(BuildHost.docker("b")) == ""
    state = HostState(host, True).describe()
    assert (state["machine"], state["transport"]) == ("shop-1", "local")
    assert "transport" not in HostState(BuildHost.docker("b"), True).describe()
    entry = Entry("run-1", "agent-1", "agent", "2026-12-06T10:00:00Z")
    record = history_record("shop-docker", entry, "rust", 1.0, "shop-1", "local")
    assert (record["machine"], record["transport"]) == ("shop-1", "local")
    bare = history_record("shop-docker", entry, "rust", 1.0)
    assert "machine" not in bare and "transport" not in bare


def test_a_docker_mate_is_held_through_ssh_from_another_machine(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The hold of the node reaches a docker mate of another machine by the
    CLI's ssh transport: its container CLI runs with ``--host ssh://...``."""
    from piceli.dev.hosts import DockerQueue

    monkeypatch.setenv("PICELI_MACHINE", "laptop")
    calls: list[list[str]] = []

    def engine(argv: list[str], **_kw: Any) -> subprocess.CompletedProcess[bytes]:
        calls.append(argv)
        return subprocess.CompletedProcess(argv, 1, b"", b"")

    queue = DockerQueue(ContainerCli(shop(), runner=engine))
    queue.hold()
    assert calls and all(argv[:3] == ["docker", "--host", SSH] for argv in calls)
    assert json.dumps(calls)  # plain lists only


def test_the_error_type_is_a_dev_error_when_the_engine_is_down() -> None:
    def down(argv: list[str], **_kw: Any) -> subprocess.CompletedProcess[bytes]:
        raise FileNotFoundError

    with pytest.raises(DevError):
        ContainerCli(shop(), runner=down).run("ps")
