"""Saved forwards record the cluster they are for (B5).

No test starts a real process: ``Popen`` is replaced, and every preference
file lives under ``tmp_path``.
"""

from __future__ import annotations

import json
import socket
from pathlib import Path
from unittest.mock import patch

import pytest
from typer.testing import CliRunner

from piceli.k8s.cli.observe import app as observe_app
from piceli.k8s.observe import (
    ForwardScope,
    ForwardSupervisor,
    PortForward,
    PreferenceStore,
    UserPreferences,
    forward_scope,
)

runner = CliRunner()


def _kubeconfig(path: Path, server: str = "https://127.0.0.1:6443") -> Path:
    path.write_text(
        "apiVersion: v1\nkind: Config\n"
        f'clusters: [{{name: c, cluster: {{server: "{server}"}}}}]\n'
        "users: [{name: u, user: {token: not-a-real-token}}]\n"
        "contexts: [{name: lab, context: {cluster: c, user: u}}]\n"
    )
    return path


def test_scope_is_the_context_and_a_digest_of_the_server(tmp_path: Path) -> None:
    one = forward_scope(_kubeconfig(tmp_path / "a"), "lab")
    assert one is not None and one.context == "lab"
    assert one.cluster.startswith("sha256:") and len(one.cluster) == 23
    # The same cluster through another file matches; the path is not stored.
    assert forward_scope(_kubeconfig(tmp_path / "b"), "lab") == one
    other = forward_scope(_kubeconfig(tmp_path / "c", "https://10.0.0.1"), "lab")
    assert other is not None and other != one
    assert "6443" not in json.dumps(one.public_dict())
    assert forward_scope(tmp_path / "a", "missing") is None
    assert forward_scope(tmp_path / "absent", "lab") is None
    with pytest.raises(ValueError):
        ForwardScope(context="lab", cluster="https://127.0.0.1")


def test_store_round_trips_scope_and_reads_legacy_entries(tmp_path: Path) -> None:
    scope = ForwardScope("lab", "sha256:" + "a" * 16)
    store = PreferenceStore(tmp_path / "observe.json")
    scoped = PortForward("web", "demo", "service/web", 18080, 80, scope=scope)
    legacy = PortForward("api", "demo", "service/api", 18081, 80)
    store.replace_user(UserPreferences("dev-user", (legacy, scoped)))
    raw = json.loads(store.path.read_text())
    assert "scope" not in raw["users"][0]["forwards"][0]  # older readers still work
    assert store.load()["dev-user"].forwards == (legacy, scoped)


def test_a_forward_added_to_a_supervisor_is_saved_with_the_scope(
    tmp_path: Path,
) -> None:
    scope = ForwardScope("lab", "sha256:" + "a" * 16)
    store = PreferenceStore(tmp_path / "observe.json")
    supervisor = ForwardSupervisor(
        preferences=store,
        user="dev-user",
        kubeconfig=tmp_path / "kubeconfig",
        context="lab",
        scope=scope,
    )
    try:
        supervisor.add_or_update(PortForward("web", "demo", "service/web", 1234, 80))
    finally:
        supervisor.close()
    (saved,) = store.load()["dev-user"].forwards
    assert saved.scope == scope


def test_forward_save_scopes_with_kubeconfig_and_context(tmp_path: Path) -> None:
    kubeconfig = _kubeconfig(tmp_path / "kubeconfig")
    store = tmp_path / "prefs.json"
    base = [
        "forward-save",
        "--user",
        "dev-user",
        "--namespace",
        "demo",
        "--target",
        "service/web",
        "--local-port",
        "18080",
        "--remote-port",
        "80",
        "--preferences",
        str(store),
    ]
    result = runner.invoke(
        observe_app,
        [*base, "--name", "web", "--kubeconfig", str(kubeconfig), "--context", "lab"],
    )
    assert result.exit_code == 0, result.output
    result = runner.invoke(observe_app, [*base, "--name", "bad", "--context", "lab"])
    assert result.exit_code == 2
    assert json.loads(result.stdout)["reason"] == "invalid-forward-preference"
    (saved,) = PreferenceStore(store).load()["dev-user"].forwards
    assert saved.scope == forward_scope(kubeconfig, "lab")
    listed = runner.invoke(
        observe_app,
        ["forward-list", "--user", "dev-user", "--preferences", str(store)],
    )
    assert json.loads(listed.stdout)["forwards"][0]["scope"]["context"] == "lab"


def test_supervisor_does_not_call_a_foreign_listener_healthy(tmp_path: Path) -> None:
    """A probe answered by someone else's process is a conflict, not healthy (B8).

    The test drives every step itself: it holds its port from the first line
    to the last (no free-then-rebind window another process could take), the
    background probe thread is not started (only the explicit ``tick`` calls
    probe), and the start preflight sees the port free, as it was when the
    forward started before the foreign listener appeared.
    """
    from piceli.k8s.port_owner import PortOwner

    with (
        patch("piceli.k8s.observe.subprocess.Popen") as spawn,
        patch.object(ForwardSupervisor, "_stop_process") as stop,
        patch.object(ForwardSupervisor, "_ensure_thread_locked"),
        patch.object(ForwardSupervisor, "_port_available", return_value=True),
        socket.socket() as listener,
    ):
        listener.bind(("127.0.0.1", 0))
        port = int(listener.getsockname()[1])
        supervisor = ForwardSupervisor(
            kubeconfig=tmp_path / "kubeconfig",
            context="lab",
            shortcuts=(),
        )
        forward = PortForward("web", "demo", "service/web", port, 80)
        spawn.return_value.poll.return_value = None
        spawn.return_value.pid = 111
        try:
            supervisor.add_or_update(forward, persist=False)
            supervisor.start("web")
            listener.listen(8)  # someone else now answers on the port
            supervisor._forwards["web"].next_probe = 0.0  # probe now
            with patch.object(
                ForwardSupervisor,
                "_owner",
                return_value=PortOwner(port, 999, "other-project dev"),
            ):
                supervisor.tick()
            (status,) = supervisor.statuses()
            assert status.health == "conflict"
            assert status.state == "failed"
            stop.assert_called_once()
            # Our own process answering is healthy.
            supervisor.start("web")
            supervisor._forwards["web"].next_probe = 0.0
            with patch.object(
                ForwardSupervisor, "_owner", return_value=PortOwner(port, 111)
            ):
                supervisor.tick()
            assert supervisor.statuses()[0].health == "healthy"
        finally:
            supervisor.close()
