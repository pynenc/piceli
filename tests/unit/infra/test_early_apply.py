"""0.114.0: early apply (``Environment(early_apply=True)``).

The composition of ``examples/python_composition`` with two nodes (amd64 and
arm64), a spec that declares both platforms (one OCI index) and builds on
build hosts. ``main`` runs on the arm64 node only and applies early: the
host answers its platform alone (``build-platform``), ``main`` deploys those
single-platform images and the build goes on until ``built`` (or
``build-failed``). ``rc`` asks for the same build and waits for the index.
Git, the import, the change keys and the requests are real; builds and
deployments are fakes.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

from piceli.envs import Environment
from piceli.envs.model import EnvError
from piceli.gitops import GitOpsError
from piceli.gitops.state import (
    REQUEST_KINDS,
    DirectoryChannel,
    build_claim_request,
    build_failed_request,
    build_platform_request,
    built_request,
    request,
)
from piceli.gitops.wait import outcome, summary
from piceli.infra.composition import _env_dict
from piceli.infra.controller import CompositionConfig
from piceli.k8s.cli import app as cli
from tests.unit.infra.git_support import Repo, example_files
from tests.unit.infra.test_pipeline_composition import (
    EXAMPLE,
    SUMMARY,
    FakePorts,
    _controller,
)

BOTH = ("linux/amd64", "linux/arm64")
REGISTRY = "registry.example:5000"
HOST = "builder-1"


def _digest(char: str) -> str:
    return "sha256:" + char * 64


def _files() -> dict[str, Any]:
    files = example_files(EXAMPLE / "infra")
    files["infra.py"] = (
        files["infra.py"]
        .replace(
            "from piceli.infra import Cluster, Controller, Source",
            "from piceli.infra import Cluster, Controller, Node, Source",
        )
        .replace(
            "    controller=Controller(on=REGISTRY_NODE),",
            '    nodes=[Node(REGISTRY_NODE, arch="amd64"), Node("arm-1", arch="arm64")],\n'
            '    controller=Controller(on=REGISTRY_NODE, builds=("hosts",)),',
        )
        .replace(
            '        namespace="example-main",',
            '        namespace="example-main",\n'
            '        on_nodes=["arm-1"],\n'
            "        early_apply=True,",
        )
    )
    # Both platforms, pushed as one OCI index (a registry delivery).
    files["host-build.toml"] = files["host-build.toml"].replace(
        '[build]\ntools = ["true"]',
        '[build]\nplatforms = ["linux/amd64", "linux/arm64"]\ntools = ["true"]',
    )
    return files


@pytest.fixture
def world(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    remotes = tmp_path / "remotes"
    infra = Repo(remotes, "infra", _files())
    for name in ("api", "worker"):
        repo = Repo(remotes, name, example_files(EXAMPLE / name))
        repo.tag("v0.1.0")  # rc follows api's tags: the same commits as main
        monkeypatch.setenv(f"EXAMPLE_{name.upper()}_URL", repo.url)
    monkeypatch.setenv("EXAMPLE_INFRA_URL", infra.url)
    ports = FakePorts()
    clock = {"now": 1_000_000.0}
    controller = _controller(tmp_path, infra, ports, clock)
    controller.config = CompositionConfig(
        composition=SUMMARY,
        repo=controller.config.repo,
        poll_seconds=10,
        platforms=BOTH,
    )
    return {
        "controller": controller,
        "ports": ports,
        "clock": clock,
        "channel": DirectoryChannel(tmp_path / "state"),
    }


def _wanted(status: dict[str, Any]) -> dict[str, Any]:
    (entry,) = status["controller"]["builds_wanted"]
    return entry


def _single(wanted: dict[str, Any], char: str = "a") -> dict[str, str]:
    """The early platform's manifest of each image, as the host pushed it."""
    return {
        name: f"{REGISTRY}/{item['repository']}@{_digest(char)}"
        for name, item in wanted["keys"].items()
    }


def _index(wanted: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """What a host answers when every platform is built: one index each."""
    return {
        name: {
            "key": item["key"],
            "pull_ref": f"{REGISTRY}/{item['repository']}@{_digest('c')}",
            "manifest_digest": _digest("c"),
            "platforms": {"linux/arm64": _digest("a"), "linux/amd64": _digest("b")},
        }
        for name, item in wanted["keys"].items()
    }


def _poll(world: dict[str, Any], seconds: float = 0.0) -> dict[str, Any]:
    world["clock"]["now"] += seconds
    return world["controller"].poll_once()


def _early(world: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
    """Ask, claim, answer the arm64 platform: ``main`` applies it early."""
    channel = world["channel"]
    wanted = _wanted(_poll(world))
    channel.add_request(*build_claim_request(wanted["id"], HOST))
    _poll(world)
    channel.add_request(
        *build_platform_request(
            build=wanted["id"],
            host=HOST,
            platform="linux/arm64",
            images=_single(wanted),
            at=world["clock"]["now"],
        )
    )
    return wanted, _poll(world)


# ------------------------------------------------------------- declaration


def test_early_apply_is_declared_only_when_true_so_hashes_stay_equal() -> None:
    plain = Environment("dev", namespace="shop-dev")
    early = Environment("dev", namespace="shop-dev", early_apply=True)
    assert "early_apply" not in plain.describe()
    assert "early_apply" not in _env_dict(plain)
    assert early.describe() == {**plain.describe(), "early_apply": True}
    assert _env_dict(early) == {**_env_dict(plain), "early_apply": True}
    with pytest.raises(EnvError, match="early_apply"):
        Environment("dev", namespace="shop-dev", early_apply="yes")  # type: ignore[arg-type]


def test_the_controller_reads_early_apply_from_the_composition(
    world: dict[str, Any],
) -> None:
    _poll(world)
    found = {
        env.name: getattr(env, "early_apply", False)
        for env in world["controller"].composition.environments
    }
    assert found["main"] is True and found["rc"] is False


# ------------------------------------------------------------------- ask


def test_the_wanted_build_names_the_early_platform_and_builds_it_first(
    world: dict[str, Any],
) -> None:
    status = _poll(world)
    wanted = _wanted(status)  # main and rc ask for the same build
    assert wanted["early_platform"] == "linux/arm64"
    assert wanted["early_owner"] == "main"
    assert wanted["platforms"] == ["linux/arm64", "linux/amd64"]
    assert status["envs"]["main"]["reason"] == "build-waiting"
    assert world["ports"].deployed == []


# --------------------------------------------------------------- requests


def test_build_platform_is_a_request_kind_with_a_strict_body() -> None:
    assert "build-platform" in REQUEST_KINDS
    ref = f"{REGISTRY}/example/api@{_digest('a')}"
    _, body = build_platform_request(
        build="0" * 20,
        host=HOST,
        platform="linux/arm64",
        images={"api": ref},
        at=1_000_000.5,
    )
    assert body["kind"] == "build-platform" and body["id"] == "0" * 20
    assert body["images"] == {"api": ref} and body["at"] == 1_000_000.5


@pytest.mark.parametrize(
    "change",
    [
        {"build": "not-a-build"},
        {"platform": "arm64"},
        {"images": {}},
        {"images": {"api": f"{REGISTRY}/example/api:latest"}},
        {"images": {"api": f"{REGISTRY}/example/api@sha256:abc"}},
        {"images": {"API!": f"{REGISTRY}/example/api@{_digest('a')}"}},
        {"at": "now"},
    ],
)
def test_a_bad_build_platform_request_is_refused(change: dict[str, Any]) -> None:
    fields: dict[str, Any] = {
        "build": "0" * 20,
        "host": HOST,
        "platform": "linux/arm64",
        "images": {"api": f"{REGISTRY}/example/api@{_digest('a')}"},
        "at": 1.0,
        **change,
    }
    with pytest.raises(GitOpsError) as raised:
        build_platform_request(**fields)
    assert raised.value.code == "gitops-request-invalid"


def test_the_controller_refuses_an_unknown_build_another_host_or_platform(
    world: dict[str, Any],
) -> None:
    channel = world["channel"]
    wanted = _wanted(_poll(world))
    channel.add_request(*build_claim_request(wanted["id"], HOST))
    _poll(world)
    for build, host, platform in (
        ("f" * 20, HOST, "linux/arm64"),
        (wanted["id"], "builder-2", "linux/arm64"),
        (wanted["id"], HOST, "linux/amd64"),
    ):
        channel.add_request(
            *build_platform_request(
                build=build,
                host=host,
                platform=platform,
                images=_single(wanted),
                at=world["clock"]["now"],
            )
        )
        status = _poll(world, 1.0)
        rejected = status["rejected_requests"][-1]
        assert rejected["kind"] == "build-platform", rejected
        assert "early" not in _wanted(status)
    # A digest that is not pinned never reaches the controller's checks.
    key, body = request(
        "build-platform",
        id=wanted["id"],
        host=HOST,
        platform="linux/arm64",
        images={name: ref.split("@")[0] for name, ref in _single(wanted).items()},
        at=1.0,
    )
    channel.add_request(key, body)
    status = _poll(world, 1.0)
    assert "not pinned by its digest" in status["rejected_requests"][-1]["message"]
    assert world["ports"].deployed == []


# ------------------------------------------------------------ early apply


def test_build_platform_deploys_the_early_environment_and_keeps_the_build(
    world: dict[str, Any],
) -> None:
    wanted, status = _early(world)
    main = status["envs"]["main"]
    assert main["state"] == "deployed", main
    name, images = world["ports"].deployed[-1]
    assert name == "main"
    single = _single(wanted)
    assert {key: images[key] for key in single} == single
    assert main["components"]["api"]["early_platform"] == "linux/arm64"
    assert main["completing"]["build"] == wanted["id"]
    assert main["completing"]["platform"] == "linux/arm64"
    assert main["completing"]["platforms_left"] == ["linux/amd64"]
    # The build goes on: still wanted, with the early images kept.
    entry = _wanted(status)
    assert entry["id"] == wanted["id"]
    assert entry["early"]["platform"] == "linux/arm64"
    # Not remembered under the (every platform) change key.
    controller = world["controller"]
    for name, item in wanted["keys"].items():
        assert controller._cached(name, item["key"]) is None
    # A deployed record is not due: nothing applies again, the build is kept
    # (not pruned) while it builds.
    deployed = len(world["ports"].deployed)
    status = _poll(world, 3600.0)
    assert len(world["ports"].deployed) == deployed
    assert _wanted(status)["id"] == wanted["id"]
    assert status["envs"]["main"]["completing"]["build"] == wanted["id"]


def test_another_environment_on_the_same_key_waits_for_the_index(
    world: dict[str, Any],
) -> None:
    wanted, status = _early(world)
    assert status["envs"]["rc"]["reason"] == "build-waiting"
    status = _poll(world, 20.0)  # rc asks again: still waiting
    assert status["envs"]["rc"]["reason"] == "build-waiting"
    assert all(name == "main" for name, _ in world["ports"].deployed)
    world["channel"].add_request(*built_request(wanted["id"], HOST, _index(wanted), {}))
    status = _poll(world)
    rc = status["envs"]["rc"]
    assert rc["state"] == "approval-required", rc  # rc has no auto_approve
    assert rc["components"]["api"]["digest"] == _digest("c")
    assert "early_platform" not in rc["components"]["api"]


def test_a_build_that_is_running_is_not_counted_as_waiting_for_a_host(
    world: dict[str, Any],
) -> None:
    """0.124.0: each environment that waited for the build has its times: the
    one that applied a platform early, and the one that took all of it."""
    channel, clock = world["channel"], world["clock"]
    wanted = _wanted(_poll(world))
    channel.add_request(*build_claim_request(wanted["id"], HOST))
    _poll(world, 10)
    channel.add_request(
        *build_platform_request(
            build=wanted["id"],
            host=HOST,
            platform="linux/arm64",
            images=_single(wanted),
            at=clock["now"],
        )
    )
    status = _poll(world, 600)
    main = status["envs"]["main"]
    assert main["state"] == "deployed", main
    phases = main["cycle"]["phases"]
    assert phases["waiting-for-host"] == 10.0 and phases["building"] == 600.0
    assert "waiters" not in _wanted(status)
    # Both waited for it; the early one is not given a second build's times.
    channel.add_request(*built_request(wanted["id"], HOST, _index(wanted), {}))
    status = _poll(world, 300)
    rc = status["envs"]["rc"]
    assert rc["state"] == "approval-required", rc
    phases = rc["cycle"]["phases"]
    assert phases["waiting-for-host"] == 10.0
    assert "host_build" not in status["envs"]["main"]


def test_built_clears_completing_without_a_second_rollout(
    world: dict[str, Any],
) -> None:
    wanted, _ = _early(world)
    deployed = list(world["ports"].deployed)
    world["channel"].add_request(*built_request(wanted["id"], HOST, _index(wanted), {}))
    status = _poll(world)
    main = status["envs"]["main"]
    assert main["state"] == "deployed" and main.get("completing") is None
    assert [name for name, _ in world["ports"].deployed].count("main") == [
        name for name, _ in deployed
    ].count("main")
    assert status["controller"]["builds_wanted"] == []
    # The build's record names the index: the key now gives it.
    controller = world["controller"]
    for name, item in wanted["keys"].items():
        image = controller._cached(name, item["key"])
        assert image is not None and image.manifest_digest == _digest("c")


def test_a_build_that_fails_after_the_early_apply_fails_the_environment(
    world: dict[str, Any],
) -> None:
    wanted, _ = _early(world)
    world["channel"].add_request(
        *build_failed_request(
            wanted["id"], HOST, "the build exited 1", "linux/amd64: link failed"
        )
    )
    status = _poll(world)
    main = status["envs"]["main"]
    assert main["reason"] == "component-build-failed", main
    assert main["state"] in {"retrying", "failed"}
    assert main.get("completing") is None
    assert summary(status)["main"]["last_error"]["reason"] == "component-build-failed"
    # Its retry meets the same failed build: the environment fails.
    for _ in range(3):
        status = _poll(world, 3600.0)
        if status["envs"]["main"]["state"] == "failed":
            break
    assert status["envs"]["main"]["state"] == "failed"
    assert status["envs"]["main"]["reason"] == "component-build-failed"


def test_without_early_apply_nothing_names_an_early_platform(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    files = _files()
    files["infra.py"] = files["infra.py"].replace("        early_apply=True,\n", "")
    remotes = tmp_path / "remotes"
    infra = Repo(remotes, "infra", files)
    for name in ("api", "worker"):
        repo = Repo(remotes, name, example_files(EXAMPLE / name))
        repo.tag("v0.1.0")
        monkeypatch.setenv(f"EXAMPLE_{name.upper()}_URL", repo.url)
    monkeypatch.setenv("EXAMPLE_INFRA_URL", infra.url)
    controller = _controller(tmp_path, infra, FakePorts(), {"now": 1_000_000.0})
    controller.config = CompositionConfig(
        composition=SUMMARY, repo=controller.config.repo, poll_seconds=10,
        platforms=BOTH,
    )  # fmt: skip
    wanted = _wanted(controller.poll_once())
    assert "early_platform" not in wanted
    assert wanted["platforms"] == list(BOTH)


# --------------------------------------------------------- status and wait


def _document(**record: Any) -> dict[str, Any]:
    commit = "b" * 40
    base = {
        "branch": "dev",
        "state": "deployed",
        "commit": commit,
        "revision": {"shop": commit},
        "deployed_commit": commit,
        "deployed_revision": {"shop": commit},
        "attempts": 0,
    }
    return {
        "schema": "piceli.gitops-status.v1",
        "controller": {"state": "running"},
        "envs": {"dev": {**base, **record}},
    }


COMPLETING = {
    "build": "0" * 20,
    "platform": "linux/arm64",
    "platforms_left": ["linux/amd64"],
    "since": "2026-12-12T10:00:00Z",
}


def test_status_and_wait_show_completing() -> None:
    document = _document(completing=COMPLETING)
    assert summary(document)["dev"]["completing"] == COMPLETING
    assert summary(_document())["dev"]["completing"] is None
    state, body = outcome(document, "dev", "b" * 7, seen=False)
    assert state == "deployed" and body["completing"] == COMPLETING


def test_wait_complete_waits_for_completing_and_fails_with_the_build() -> None:
    commit = "b" * 7
    early = _document(completing=COMPLETING)
    assert outcome(early, "dev", commit, seen=True, complete=True)[0] is None
    done = _document()
    assert outcome(done, "dev", commit, seen=True, complete=True)[0] == "deployed"
    retrying = _document(state="retrying", reason="component-build-failed")
    assert outcome(retrying, "dev", commit, seen=True, complete=True)[0] is None
    failed = _document(
        state="failed", reason="component-build-failed", failed_stage="build"
    )
    state, body = outcome(failed, "dev", commit, seen=True, complete=True)
    assert state == "failed" and body["cause"] == "component-build-failed"


def test_the_wait_command_with_complete(tmp_path: Path) -> None:
    DirectoryChannel(tmp_path).publish(_document(completing=COMPLETING))
    base = ["gitops", "wait", "dev", "b" * 7, "--state-dir", str(tmp_path)]
    result = CliRunner().invoke(cli, [*base, "--json"])
    assert result.exit_code == 0, result.stdout + result.stderr
    body = json.loads(result.stdout)
    assert body["state"] == "deployed" and body["completing"] == COMPLETING
    result = CliRunner().invoke(
        cli,
        [*base, "--complete", "--timeout", "1", "--interval", "1", "--stall", "0",
         "--json"],
    )  # fmt: skip
    assert result.exit_code == 1
    assert json.loads(result.stdout)["state"] == "timed-out"
    assert "completing linux/amd64" in result.stderr
    DirectoryChannel(tmp_path).publish(_document())
    result = CliRunner().invoke(cli, [*base, "--complete", "--json"])
    assert result.exit_code == 0 and json.loads(result.stdout)["state"] == "deployed"


def test_gitops_status_names_the_platforms_still_building(tmp_path: Path) -> None:
    DirectoryChannel(tmp_path).publish(_document(completing=COMPLETING))
    result = CliRunner().invoke(cli, ["gitops", "status", "--state-dir", str(tmp_path)])
    assert result.exit_code == 0, result.stderr
    assert "applied linux/arm64 early, completing linux/amd64" in result.stderr
