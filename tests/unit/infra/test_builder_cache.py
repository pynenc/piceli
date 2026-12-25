"""0.137.0: a build host's cache volume removed while ``builder serve`` runs.

The volume comes back as root's; the host gives it to the build user again
before the next build, or hands the build over. ``piceli builder cache
clear`` empties it. The same on a real engine:
``tests/integration/test_build_cache_docker.py``."""

from __future__ import annotations

import json
import subprocess
from collections import deque
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

from piceli.dev.model import BuildHost, DevError
from piceli.infra import builder_serve
from piceli.infra.builder_serve import (
    ENGINE_FAILED,
    BuildFailed,
    CacheBusy,
    clear_build_cache,
    ready_cache,
)
from piceli.k8s.cli import app
from tests.unit.infra.test_build_host_handover import _serve
from tests.unit.infra.test_remote_builds import _world

DENIED = b"mkdir: cannot create directory '/cache/builder-src': Permission denied\n"


class Engine:
    """A container engine with one cache volume: ``owner`` ``None`` (removed),
    ``root`` or ``build``."""

    def __init__(self, owner: str | None, *, stuck: bool = False) -> None:
        self.owner, self.stuck = owner, stuck
        self.stderr, self.code = DENIED, 1
        self.running = b""
        self.cleared = b"cleared 1048576 2097152\n"
        self.calls: list[tuple[str, ...]] = []

    def run(self, *args: str, timeout: float = 120) -> Any:
        self.calls.append(args)

        def done(code: int, out: bytes = b"", err: bytes = b"") -> Any:
            return subprocess.CompletedProcess(list(args), code, out, err)

        if args[:2] == ("volume", "inspect"):
            return done(0 if self.owner else 1)
        if args[:2] == ("volume", "create"):
            self.owner = "root"
            return done(0)
        if args[0] == "ps":
            return done(0, self.running)
        if "chown" in args:
            if self.stuck:
                return done(1, err=b"chown: /cache: Read-only file system")
            self.owner = "build"
            return done(0)
        if "none" in args:  # the clearing container has no network
            return done(0 if self.cleared else 1, self.cleared, b"rm: I/O error")
        return done(0) if self.owner == "build" else done(self.code, err=self.stderr)


@pytest.mark.parametrize("owner", [None, "root"])
def test_a_removed_cache_volume_is_given_to_the_build_user_again(
    owner: str | None,
) -> None:
    engine, lines = Engine(owner), []
    ready_cache(engine, "builder:1", lines.append)
    assert engine.owner == "build"
    assert len(lines) == 1 and "can again" in lines[0]
    # The next build finds it writable: one look, one test, nothing said.
    engine.calls.clear()
    ready_cache(engine, "builder:1", lines.append)
    assert [call[0] for call in engine.calls] == ["volume", "run"]
    assert len(lines) == 1


def test_a_full_disk_or_a_dead_engine_is_left_to_the_build() -> None:
    lines: list[str] = []
    for code, stderr in (
        (1, b"mkdir: cannot create directory: No space left on device"),
        (ENGINE_FAILED, b"docker: Error response from daemon"),
    ):
        engine = Engine("root")
        engine.code, engine.stderr = code, stderr
        ready_cache(engine, "builder:1", lines.append)
        assert engine.owner == "root" and not lines


def test_an_engine_that_does_not_answer_hands_the_build_over() -> None:
    class Gone:
        def run(self, *_args: str, **_kwargs: Any) -> Any:
            raise DevError("dev-host-unavailable", "docker volume timed out")

    with pytest.raises(BuildFailed, match="timed out") as caught:
        ready_cache(Gone(), "builder:1", lambda _line: None)
    assert caught.value.early and caught.value.cause == "engine"


@pytest.fixture
def world(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    # The faked exports leave no checkout to verify.
    monkeypatch.setattr(builder_serve, "checkout_problem", lambda *_a: None)
    monkeypatch.setattr(builder_serve, "export_source", lambda *_a, **_k: None)
    return _world(tmp_path, monkeypatch)


def _worker(world: dict[str, Any], tmp_path: Path, engine: Engine) -> Any:
    worker = _serve(world, tmp_path, "builder-1")
    worker.cache_ready = lambda image, line: ready_cache(engine, image, line)
    return worker


def test_the_next_build_after_the_volume_was_removed_runs(
    world: dict[str, Any], tmp_path: Path
) -> None:
    world["controller"].poll_once()
    (entry,) = world["controller"].status()["controller"]["builds_wanted"]
    engine = Engine("build")
    worker = _worker(world, tmp_path, engine)
    owners: list[str | None] = []

    def container(*_args: Any) -> int:
        owners.append(engine.owner)
        return 101

    worker.container = container
    tail: deque[str] = deque()
    for owner in ("build", None, "root"):
        engine.owner = owner
        with pytest.raises(BuildFailed, match="the build exited 101"):
            worker.build(entry, tail)
    assert owners == ["build"] * 3  # the build always starts on its own cache
    assert sum("can again" in line for line in tail) == 2


def test_a_cache_that_stays_unwritable_hands_the_build_over(
    world: dict[str, Any], tmp_path: Path
) -> None:
    controller = world["controller"]
    controller.poll_once()
    worker = _worker(world, tmp_path, Engine("root", stuck=True))
    worker.container = lambda *_a: pytest.fail("the build started")
    recorded: list[Any] = []

    class Health:
        def quarantined(self) -> None:
            return None

        def record(self, signal: Any, source: str) -> None:
            recorded.append((signal["kind"], source))

    worker.health = Health()
    assert worker.once() is not None
    assert recorded == [("cache-not-writable", "builder-serve")]
    status = controller.poll_once()
    # Not a failed environment: the build waits for another host.
    assert status["envs"]["main"]["state"] != "failed"
    assert status["envs"]["main"].get("failure") is None
    health = status["controller"]["build_health"]["builder-1"]
    assert [item["kind"] for item in health["events"]] == ["cache-not-writable"]
    assert "Read-only file system" in health["events"][0]["detail"]
    backoff = status["controller"]["engine_backoff"]["builder-1"]
    assert backoff["state"] == "backoff" and "cache volume" in backoff["reason"]


# ------------------------------------------------------------- cache clear


def test_clearing_never_touches_a_cache_in_use_nor_creates_one() -> None:
    missing = Engine(None)
    assert clear_build_cache(missing, "b:1")["state"] == "missing"
    assert [call[0] for call in missing.calls] == ["volume"]
    busy = Engine("build")
    busy.running = b"brave_curie\n"
    with pytest.raises(CacheBusy, match="brave_curie"):
        clear_build_cache(busy, "b:1")
    assert not any(call[0] == "run" for call in busy.calls)
    broken = Engine("build")
    broken.cleared = b""
    with pytest.raises(BuildFailed, match="I/O error"):
        clear_build_cache(broken, "b:1")


def test_builder_cache_clear_on_the_command_line(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from types import SimpleNamespace

    from piceli.dev import hosts
    from piceli.k8s.cli import builder

    declared = [BuildHost.docker("big"), BuildHost.native("mac")]
    dev = SimpleNamespace(
        image="builder:1",
        host=lambda name: next((h for h in declared if h.name == name), None),
    )
    engine = Engine("build")
    monkeypatch.setattr(builder, "load_cluster", lambda _ref: SimpleNamespace(dev=dev))
    monkeypatch.setattr(hosts, "ContainerCli", lambda _host: engine)

    def clear(*options: str) -> tuple[int, dict[str, Any], str]:
        result = CliRunner().invoke(
            app, ["builder", "cache", "clear", "--cluster", "infra:c", *options]
        )
        out = result.stdout.strip()
        return result.exit_code, json.loads(out) if out else {}, result.stderr

    code, body, _ = clear("--host", "big", "--json")
    assert code == 0 and body == {
        "schema": "piceli.builder-cache-clear.v1", "host": "big", "state": "cleared",
        "cache": "piceli-build-cache", "free_bytes_before": 2**30, "free_bytes": 2**31,
    }  # fmt: skip
    assert "builder:1" in engine.calls[-1]
    code, _, said = clear("--host", "big", "--image", "busybox:1")
    assert code == 0 and "1.0 GiB" in said and "2.0 GiB" in said
    assert "busybox:1" in engine.calls[-1]
    for name in ("mac", "nobody"):  # a native host builds no image
        code, body, _ = clear("--host", name, "--json")
        assert code == 2 and body["reason"] == "dev-host-unknown"
    engine.running = b"brave_curie\n"
    code, body, _ = clear("--host", "big", "--json")
    assert code == 2 and body["reason"] == "builder-cache-busy"
    engine.running, engine.cleared = b"", b""
    code, body, _ = clear("--host", "big", "--json")
    assert code == 1 and body["reason"] == "builder-cache-clear-failed"
