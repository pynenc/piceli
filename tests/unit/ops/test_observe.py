import json
import socket
import stat
import time
from pathlib import Path
from unittest.mock import patch

import pytest

from piceli.k8s.observe import (
    ForwardScope,
    ForwardSupervisor,
    InventoryReader,
    ObservationRef,
    ObservedObject,
    PortForward,
    PreferenceStore,
    UserPreferences,
    archive_resources,
    kubectl_logs_command,
    observe_session,
    run_port_forward,
)
from piceli.k8s.port_owner import PortOwner
from piceli.k8s.ui_config import UiConfig
from tests.ports import worker_port

SCOPE = ForwardScope(context="lab", cluster="sha256:" + "0" * 16)


class Archive:
    session_id = "a" * 32

    def to_dict(self) -> dict[str, object]:
        return {
            "composition": [
                {
                    "resources": [
                        {
                            "resource": {
                                "api_version": "v1",
                                "kind": "Service",
                                "namespace": "demo",
                                "name": "api",
                            }
                        }
                    ]
                }
            ]
        }


class Reader(InventoryReader):
    def get(self, ref: ObservationRef) -> ObservedObject | None:
        if ref.name == "api":
            return ObservedObject(
                ref, uid="one", phase="Ready", images=("demo@sha256:abc",)
            )
        return None

    def list(self, api_version: str, kind: str, namespace: str):
        if (api_version, kind, namespace) == ("v1", "Service", "demo"):
            yield ObservedObject(
                ObservationRef("v1", "Service", "demo", "api"), uid="one"
            )
            yield ObservedObject(
                ObservationRef("v1", "Service", "demo", "outside"), uid="two"
            )


def test_observation_marks_declared_and_undeclared_objects_without_manifests() -> None:
    archive = Archive()
    assert archive_resources(archive) == (
        ObservationRef("v1", "Service", "demo", "api"),
    )
    report = observe_session(archive, Reader(), include_common_types=False)
    assert report.declared[0].state == "present"
    assert [item.ref.name for item in report.undeclared] == ["outside"]
    encoded = json.dumps(report.to_dict())
    assert "private_bindings" not in encoded
    assert "manifest" not in encoded


def test_observation_returns_a_scan_warning_when_a_lazy_listing_fails() -> None:
    class LazyFailureReader(Reader):
        def list(self, api_version: str, kind: str, namespace: str):
            yield from super().list(api_version, kind, namespace)
            raise ValueError("invalid external object")

    report = observe_session(Archive(), LazyFailureReader(), include_common_types=False)

    assert report.declared[0].state == "present"
    assert report.undeclared == ()
    assert report.scan_errors == ("v1/Service: ValueError",)


def test_preferences_are_owner_only_and_build_loopback_command(tmp_path: Path) -> None:
    store = PreferenceStore(tmp_path / "observe.json")
    forward = PortForward("web", "demo", "service/web", 18080, 3000)
    store.replace_user(UserPreferences("dev-user", (forward,)))
    assert stat.S_IMODE(store.path.stat().st_mode) == 0o600
    loaded = store.load()["dev-user"].forwards[0]
    assert loaded.command(
        kubectl="kubectl", kubeconfig=Path("/tmp/kube"), context="lab"
    ) == [
        "kubectl",
        "--kubeconfig",
        "/tmp/kube",
        "--context",
        "lab",
        "--namespace",
        "demo",
        "port-forward",
        "service/web",
        "18080:3000",
        "--address",
        "127.0.0.1",
    ]


def test_forward_health_path_is_private_preference_metadata(tmp_path: Path) -> None:
    store = PreferenceStore(tmp_path / "observe.json")
    forward = PortForward("web", "demo", "service/web", 18080, 3000, "/healthz")
    store.replace_user(UserPreferences("dev-user", (forward,)))

    assert store.load()["dev-user"].forwards == (forward,)
    with pytest.raises(ValueError, match="health path"):
        PortForward("bad", "demo", "service/api", 18081, 80, "relative")


def test_forward_supervisor_probe_distinguishes_open_loopback_from_missing_port(
    tmp_path: Path,
) -> None:
    forward = PortForward("api", "demo", "service/api", worker_port(), 80)
    assert not ForwardSupervisor._probe(forward)

    listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    listener.bind(("127.0.0.1", 0))
    listener.listen(1)
    try:
        reachable = PortForward(
            "api", "demo", "service/api", listener.getsockname()[1], 80
        )
        assert ForwardSupervisor._probe(reachable)
    finally:
        listener.close()


def test_port_forward_runner_rejects_non_loopback_commands() -> None:
    with pytest.raises(ValueError, match="loopback"):
        run_port_forward(
            ["kubectl", "port-forward", "service/api", "80:80", "--address", "0.0.0.0"]
        )


def test_forward_supervisor_owns_only_saved_loopback_processes(tmp_path: Path) -> None:
    store = PreferenceStore(tmp_path / "observe.json")
    supervisor = ForwardSupervisor(
        preferences=store,
        user="dev-user",
        kubeconfig=tmp_path / "kubeconfig",
        context="lab",
        kubectl="definitely-not-kubectl",
        scope=SCOPE,
    )
    supervisor.add_or_update(
        PortForward("api", "demo", "service/api", worker_port(), 80)
    )
    supervisor.start("api")
    try:
        deadline = time.monotonic() + 60
        while time.monotonic() < deadline and not supervisor.statuses()[0].error:
            time.sleep(0.01)
        status = supervisor.statuses()[0]
        assert status.name == "api"
        assert status.state in {"backoff", "failed"}
        supervisor.stop("api")
        assert supervisor.statuses()[0].state == "stopped"
    finally:
        supervisor.close()


def test_forward_supervisor_leaves_an_external_port_owner_untouched(
    tmp_path: Path,
) -> None:
    store = PreferenceStore(tmp_path / "observe.json")
    listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    listener.bind(("127.0.0.1", 0))
    listener.listen(1)
    try:
        port = listener.getsockname()[1]
        supervisor = ForwardSupervisor(
            preferences=store,
            user="dev-user",
            kubeconfig=tmp_path / "kubeconfig",
            context="lab",
            scope=SCOPE,
        )
        owner = PortOwner(port=port, pid=4242, command="other-dashboard --serve")
        with (
            patch("piceli.k8s.observe.subprocess.Popen") as spawn,
            patch("piceli.k8s.observe.port_owner", return_value=owner),
        ):
            supervisor.add_or_update(
                PortForward("api", "demo", "service/api", port, 80)
            )
            supervisor.start("api")
            try:
                status = supervisor.statuses()[0]
                # Another process: its pid only, never its command line.
                assert status.owner == PortOwner(port=port, pid=4242).to_dict()
                assert "pid 4242" in (status.error or "")
                assert "other-dashboard" not in (status.error or "")
                assert status.state == "failed"
                assert status.health == "conflict"
                assert (status.error or "").startswith(
                    "loopback port is occupied by an external process"
                )
                spawn.assert_not_called()
                # The conflict is final: once the owner frees the port, the
                # supervisor does not silently take it back.
                listener.close()
                supervisor.tick()
                assert supervisor.statuses()[0].state == "failed"
                spawn.assert_not_called()
            finally:
                supervisor.close()
    finally:
        listener.close()


def test_log_command_is_bounded_and_shell_free() -> None:
    assert kubectl_logs_command(
        kubectl="kubectl",
        kubeconfig=Path("/tmp/kube"),
        context="lab",
        namespace="demo",
        target="deployment/api",
        tail=50,
        previous=True,
    ) == [
        "kubectl",
        "--kubeconfig",
        "/tmp/kube",
        "--context",
        "lab",
        "--namespace",
        "demo",
        "logs",
        "deployment/api",
        "--tail=50",
        "--previous",
    ]
    with pytest.raises(ValueError, match="tail"):
        kubectl_logs_command(
            kubectl="kubectl",
            kubeconfig=Path("/tmp/kube"),
            context=None,
            namespace="demo",
            target="pod/api",
            tail=10_001,
        )


@pytest.fixture
def ui_config() -> UiConfig:
    return UiConfig.model_validate(
        {
            "shortcuts": [
                {
                    "id": "web",
                    "label": "Web UI",
                    "target": "service/web",
                    "local_port": 3000,
                    "remote_port": 3000,
                    "path": "/login",
                },
                {
                    "id": "metrics",
                    "label": "Metrics",
                    "target": "service/metrics",
                    "namespace": "monitoring",
                    "local_port": 18084,
                    "remote_port": 9090,
                },
            ]
        }
    )


def test_forward_supervisor_has_no_shortcuts_without_config(tmp_path: Path) -> None:
    supervisor = ForwardSupervisor(
        preferences=PreferenceStore(tmp_path / "observe.json"),
        user="tester",
        kubeconfig=tmp_path / "kubeconfig",
        context="lab",
    )
    assert supervisor.shortcuts_status(namespace="test-ns") == []
    with pytest.raises(ValueError, match="unknown shortcut"):
        supervisor.quick_start("web", namespace="test-ns")


def test_forward_supervisor_shortcuts_and_dynamic_management(
    tmp_path: Path, ui_config: UiConfig
) -> None:
    store = PreferenceStore(tmp_path / "observe.json")
    supervisor = ForwardSupervisor(
        preferences=store,
        user="tester",
        kubeconfig=tmp_path / "kubeconfig",
        context="lab",
        kubectl="definitely-not-kubectl",
        shortcuts=ui_config.shortcuts,
        namespace="served-ns",
    )
    try:
        # Check shortcuts status
        scs = {s["id"]: s for s in supervisor.shortcuts_status(namespace="test-ns")}
        assert set(scs) == {"web", "metrics"}
        assert scs["web"]["namespace"] == "test-ns"
        assert scs["web"]["url"] == "http://127.0.0.1:3000/login"
        assert scs["metrics"]["namespace"] == "monitoring"
        assert supervisor.shortcuts_status()[0]["namespace"] == "served-ns"

        # Quick start configured shortcut
        supervisor.quick_start("web", namespace="test-ns")
        web_status = [s for s in supervisor.statuses() if s.name == "web"][0]
        assert web_status.local_port == 3000
        assert web_status.target == "service/web"
        assert web_status.namespace == "test-ns"

        # Add custom forward
        custom = PortForward("custom-fwd", "test-ns", "service/custom", 9090, 8080)
        supervisor.add_or_update(custom, persist=True)
        assert any(s.name == "custom-fwd" for s in supervisor.statuses())

        # Remove custom forward
        supervisor.remove("custom-fwd", persist=True)
        assert not any(s.name == "custom-fwd" for s in supervisor.statuses())
    finally:
        supervisor.close()
