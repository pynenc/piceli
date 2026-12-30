"""0.150.0: a build container never outlives its ``builder serve`` unseen, a
build offered again is claimed again, and a silent build is said."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from piceli.artifacts.build_context import BuildContextError, _open_relative
from piceli.gitops.alarms import Alarms, observe
from piceli.gitops.state import build_claim_request, build_progress_request, request
from piceli.infra import builder_serve
from piceli.infra.builder_serve import docker_container, end_leftovers
from piceli.infra.cluster import ClusterError
from piceli.infra.remote_builds import QUIET_SECONDS, quiet
from tests.unit.infra.test_host_build_steps import _worker
from tests.unit.infra.test_remote_builds import _next_try, _world


@pytest.fixture
def world(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    return _world(tmp_path, monkeypatch)


# ---------------------------------------------------- offered again (held, busy)


def _offer(at: str, **fields: Any) -> dict[str, Any]:
    return {"id": "b1", "kind": "spec", "requested_at": at, **fields}


def _offers(worker: Any, *entries: dict[str, Any]) -> Any:
    worker.wanted = lambda: list(entries)
    return worker.pick()


def test_a_build_offered_again_during_a_hold_is_claimed_after_it(
    world: dict[str, Any], tmp_path: Path
) -> None:
    worker = _worker(world, tmp_path, {}, 0)
    first, again = _offer("2026-01-01T00:00:00Z"), _offer("2026-01-01T00:09:00Z")
    assert _offers(worker, first) == first
    worker.answered.add("b1")
    assert _offers(worker, first) is None  # the controller has not taken it yet
    worker.read_hold = lambda: {"by": "dev", "until": "later", "reason": "r"}
    assert _offers(worker) is None  # dropped, during the hold
    assert _offers(worker, again) is None
    worker.read_hold = None
    assert _offers(worker, again) == again


def test_a_build_offered_again_while_the_host_built_another_is_claimed(
    world: dict[str, Any], tmp_path: Path
) -> None:
    worker = _worker(world, tmp_path, {}, 0)
    assert _offers(worker, _offer("2026-01-01T00:00:00Z"))
    worker.answered.add("b1")
    # No poll saw it gone: only the time it was asked for tells them apart.
    again = _offer("2026-01-01T00:40:00Z")
    assert _offers(worker, again) == again


def test_an_answered_build_that_stays_offered_is_said_once(
    world: dict[str, Any], tmp_path: Path
) -> None:
    worker = _worker(world, tmp_path, {}, 0)
    said: list[str] = []
    now = [1000.0]
    worker.say, worker.clock = said.append, lambda: now[0]
    offer = _offer("2026-01-01T00:00:00Z")
    _offers(worker, offer)
    worker.answered.add("b1")
    _offers(worker, offer)
    assert said == []
    now[0] += builder_serve.ANSWER_SECONDS
    _offers(worker, offer)
    _offers(worker, offer)
    assert len(said) == 1 and "answered it already" in said[0]

    said.clear()
    _offers(worker, {**offer, "handed_over": [{"host": "laptop"}]})
    assert said == ["builder: not building b1: this host handed it over"]


def test_a_failed_build_synced_during_a_hold_is_built(
    world: dict[str, Any], tmp_path: Path
) -> None:
    """The whole way, with the real controller: fail, hold, sync, end."""
    controller, channel = world["controller"], world["channel"]
    controller.poll_once()
    worker = _worker(world, tmp_path, {"state": "failed"}, 1)
    build = worker.once()
    assert build is not None
    worker.read_hold = lambda: {"by": "dev", "until": "later", "reason": "r"}
    controller.poll_once()
    world["clock"]["now"] += 60
    channel.add_request(*request("sync", env="main", by="dev"))
    status = _next_try(world)
    offered = [i["id"] for i in status["controller"]["builds_wanted"]]
    assert offered == [build]
    assert worker.once() is None
    worker.read_hold = None
    assert worker.once() == build


# ------------------------------------------------------------- the containers


class Engine:
    """Containers by name: their process label, and whether their output
    folder is there; ``stubborn`` ones end only with ``rm -f``."""

    def __init__(self, **containers: tuple[str, bool]) -> None:
        self.containers = {k.replace("_", "-"): v for k, v in containers.items()}
        self.stubborn: set[str] = set()
        self.calls: list[tuple[str, ...]] = []

    def run(self, *args: str, timeout: float = 0) -> Any:
        self.calls.append(args)

        def done(code: int = 0, out: str = "") -> Any:
            return subprocess.CompletedProcess(args, code, out.encode(), b"")

        if args[0] == "ps":
            return done(
                out="".join(f"{k} {v[0]}\n" for k, v in self.containers.items())
            )
        name = args[2] if args[0] in ("container", "rm") else args[1]
        if name not in self.containers:
            return done(1)
        if args[0] == "rm" or ("kill" in args[-1] and name not in self.stubborn):
            del self.containers[name]
        elif args[0] == "exec" and args[-1] == builder_serve._OUT_TEST:
            return done(out="" if self.containers[name][1] else "gone\n")
        return done()


A, B, D = (f"piceli_build_{c * 16}" for c in "abd")


def test_only_containers_nobody_serves_are_ended(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(builder_serve, "END_SECONDS", 0)
    here = builder_serve._process()
    machine = here.split(":")[0]
    engine = Engine(
        **{
            A: (here, False),  # this process lives
            B: (f"{machine}:{os.getpid()}:another-start", True),  # a reused pid
            D: ("other-machine:1:x", True),
            f"piceli_build_{'e' * 16}": ("", False),  # before 0.150.0, folder lost
            "someone_elses": ("", False),
        }
    )
    said: list[str] = []
    left = end_leftovers(engine, "laptop", said.append)
    assert left == [A.replace("_", "-"), D.replace("_", "-")]
    assert sorted(engine.containers) == sorted([*left, "someone-elses"])
    assert engine.calls[0][:3] == ("ps", "--filter", "label=piceli.io/dev-host=laptop")
    assert sum("is gone" in text for text in said) == 2


def test_a_container_that_does_not_end_is_removed() -> None:
    engine = Engine(**{A: ("", True)})
    name = A.replace("_", "-")
    engine.stubborn.add(name)
    assert builder_serve.end_container(engine, name, wait=0)
    assert engine.calls[-2] == ("rm", "-f", name) and not engine.containers

    class Down:
        def run(self, *args: str, timeout: float = 0) -> Any:
            raise OSError("no engine")

    assert not builder_serve.end_container(Down(), name, wait=0)


def test_a_stopping_service_ends_its_container_before_the_folder_goes(
    tmp_path: Path,
) -> None:
    seen: list[tuple[str, bool]] = []

    class Cli:
        argv_: list[str] = []

        def argv(self, *args: str) -> list[str]:
            self.argv_ = list(args)
            return ["sh", "-c", "echo started; exec sleep 30"]

        def run(self, *args: str, timeout: float = 0) -> Any:
            seen.append((args[0], tmp_path.exists()))
            return SimpleNamespace(returncode=1)

    def line(_text: str) -> None:
        raise KeyboardInterrupt  # what a stop signal becomes

    cli = Cli()
    container: Any = docker_container(cli, "builder:1", dev_host="laptop")
    with pytest.raises(KeyboardInterrupt):
        container(["build"], {}, tmp_path, line)
    assert seen[0] == ("exec", True)
    label = f"{builder_serve.PROCESS_LABEL}={builder_serve._process()}"
    assert label in cli.argv_


def _copy_script(tmp_path: Path, name: str, command: str) -> subprocess.Popen[bytes]:
    script = builder_serve._COPY_AND_RUN.replace("/cache/", f"{tmp_path}/cache/")
    script = script.replace("/work/", f"{tmp_path}/work/").replace("cp -a", "cp -R")
    script = script.replace("--no-preserve=ownership ", "")
    bin_ = tmp_path / f"bin-{name}"
    bin_.mkdir()
    (bin_ / "piceli").write_text(f"#!/bin/sh\n{command}\n")
    (bin_ / "piceli").chmod(0o755)
    env = {"PATH": f"{bin_}:{os.environ['PATH']}", "PICELI_BUILD_CONTAINER": name}
    return subprocess.Popen(["sh", "-c", script, "sh"], env=env, stdin=subprocess.PIPE)


def test_a_container_that_ends_late_leaves_the_next_builds_sources(
    tmp_path: Path,
) -> None:
    (tmp_path / "cache").mkdir()
    source = tmp_path / "work" / "src" / "app"
    source.mkdir(parents=True)
    (source / "file").write_text("x")
    copy = tmp_path / "cache" / "builder-src"

    late = _copy_script(tmp_path, "one", f"echo > {tmp_path}/one-runs; read _")
    try:
        for _ in range(400):
            if (tmp_path / "one-runs").exists():
                break
            subprocess.run(["sleep", "0.02"], check=True)
        end_late = f"echo > {tmp_path}/two-runs; read _; test -f {copy}/app/file"
        following = _copy_script(tmp_path, "two", end_late)
        for _ in range(400):
            if (tmp_path / "two-runs").exists():
                break
            subprocess.run(["sleep", "0.02"], check=True)
        late.communicate(b"\n", timeout=20)
        assert (copy / "app" / "file").exists()
        following.communicate(b"\n", timeout=20)
        assert following.returncode == 0
        assert not copy.exists()  # its own copy it removes
        assert not copy.with_name("builder-src.owner").exists()
    finally:
        for process in (late, following):
            process.kill()


def test_a_removed_context_folder_is_named(tmp_path: Path) -> None:
    with pytest.raises(BuildContextError, match="workspace is gone") as found:
        _open_relative(tmp_path / "workspace", "a/b")
    assert found.value.code == "context-missing"


# ----------------------------------------------------------- a build says nothing


def test_a_silent_build_is_in_the_status_and_an_alarm(world: dict[str, Any]) -> None:
    controller, channel, clock = world["controller"], world["channel"], world["clock"]
    (wanted,) = controller.poll_once()["controller"]["builds_wanted"]
    channel.add_request(*build_claim_request(wanted["id"], "laptop"))

    def report(output_at: float) -> dict[str, Any]:
        channel.add_request(
            *build_progress_request(
                wanted["id"], "laptop", "build", "one\n[build] web",
                builder_serve._iso(clock["now"]),
                output_at=builder_serve._iso(output_at),
            )
        )  # fmt: skip
        return dict(controller.poll_once())

    began = clock["now"]
    status = report(began)
    assert "no output" not in str(status["envs"]["main"])
    assert "build-quiet:main" not in observe(status, clock["now"], 600)

    for _ in range(QUIET_SECONDS // 300):  # the host lives; the build is silent
        clock["now"] += 300
        status = report(began)
    assert "no output and no step ended since" in str(status["envs"]["main"])
    alarm = observe(status, clock["now"], 600)["build-quiet:main"]
    assert alarm.environment == "main" and "its last line: [build] web" in alarm.text
    assert "on laptop" in alarm.text and "piceli gitops cancel main" in alarm.next
    assert "build-quiet:main" not in observe(status, clock["now"], 600, None, 3600)

    status = report(clock["now"])
    assert "build-quiet:main" not in observe(status, clock["now"], 600)


def test_only_an_image_build_that_builds_can_be_silent() -> None:
    said = {"stage": "build", "output_at": "2026-01-01T00:00:00Z"}
    entry = {"id": "b1", "kind": "spec", "claimed": {"host": "h"}, "progress": said}
    assert quiet(entry, 1767225600.0 + 90) == ("2026-01-01T00:00:00Z", 90.0)
    for other in (
        {"claimed": None},
        {"kind": "nix-publish"},
        {"kind": "candidate-step"},
        {"progress": {**said, "stage": "push"}},
        {"progress": {"stage": "build"}},  # a host before 0.150.0
        {"progress": None},
    ):
        assert quiet({**entry, **other}, 1767225600.0) is None


def test_quiet_after_is_declared() -> None:
    assert Alarms().quiet_seconds == 1200 and "quiet_after" not in Alarms().to_dict()
    alarms = Alarms.from_dict(Alarms(quiet_after="1h").to_dict())
    assert alarms.quiet_seconds == 3600
    for bad in ("10s", "soon"):
        with pytest.raises(ClusterError, match="quiet_after"):
            Alarms(quiet_after=bad)
