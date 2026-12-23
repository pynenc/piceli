"""0.125.0: with ``early_apply``, a deploy waits only for the images it uses.

The composition of ``examples/python_composition`` on build hosts, with an
image ``tool`` (and ``tool-release``, derived from it) that no workload names.
``main`` deploys once ``api`` and ``worker`` are built; ``tool`` is a second
wanted build, and the deploy's event in the history gets its digest at the end.
Git, the import, the change keys and the requests are real; builds and
deployments are fakes.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from piceli.gitops.state import (
    DirectoryChannel,
    build_cancel_request,
    build_claim_request,
    build_failed_request,
    built_request,
)
from piceli.gitops.wait import outcome, still_building
from piceli.infra.controller import CompositionConfig
from tests.unit.infra.git_support import Repo, example_files
from tests.unit.infra.test_derived_images import DerivingBuilder
from tests.unit.infra.test_pipeline_composition import (
    EXAMPLE,
    SUMMARY,
    FakePorts,
    _controller,
)

REGISTRY = "registry.example:5000"
HOST = "builder-1"
TOOL = """
[[output.image]]
name = "tool"
repository = "example/tool"
contexts = ["worker"]
base = { image = "docker.io/library/busybox:1.37.0", digest = "sha256:bdf57e528e45e4433820e045b29b4597825a1c9e38353532d90a01445013f82e" }
files = { "worker/jobs" = "/opt/tool" }
user = "65534:65534"
entrypoint = ["sh", "/opt/tool/run.sh"]

[[output.image]]
name = "tool-release"
repository = "example/tool"
from = "tool"
contexts = ["infra"]
files = { "infra/config/api.json" = "/release.json" }
"""


#: An app of its own that uses one image of the same build.
SMALL_APP = """
from piceli import App, Pipeline, Resources
from example_app import images

_app = App("landing")
_app.deployment(
    "api", image=images["api"], resources=Resources(cpu="10m", memory="16Mi")
)
small_app = Pipeline(_app, pipeline.target, build=images, deliver=registry)

environments = ["""
LANDING = """    Environment(
        "landing",
        namespace="example-landing",
        pipeline=small_app,
        cluster=cluster,
        follow={infra: "main", api: "main", worker: "main"},
        auto_approve=True,%s
    ),
"""


def _world(
    tmp_path: Path, monkeypatch: Any, *, early: bool = True, beside: str = ""
) -> dict[str, Any]:
    files = example_files(EXAMPLE / "infra")
    text = files["infra.py"]
    rc = text.index('    Environment(\n        "rc",')
    text = text[:rc] + beside + text[text.index("    Environment.per_branch(") :]
    if beside:
        text = text.replace("\nenvironments = [", SMALL_APP)
    text = text.replace(
        "controller=Controller(on=REGISTRY_NODE),",
        'controller=Controller(on=REGISTRY_NODE, builds=("hosts",)),',
    )
    if early:
        text = text.replace(
            '        namespace="example-main",',
            '        namespace="example-main",\n        early_apply=True,',
        )
    files["infra.py"] = text
    files["host-build.toml"] += TOOL
    remotes = tmp_path / "remotes"
    infra = Repo(remotes, "infra", files)
    repos = {}
    for name in ("api", "worker"):
        repos[name] = Repo(remotes, name, example_files(EXAMPLE / name))
        monkeypatch.setenv(f"EXAMPLE_{name.upper()}_URL", repos[name].url)
    monkeypatch.setenv("EXAMPLE_INFRA_URL", infra.url)
    ports = FakePorts()
    ports.builder = DerivingBuilder()
    clock = {"now": 1_000_000.0}
    controller = _controller(tmp_path, infra, ports, clock)
    controller.config = CompositionConfig(
        composition=SUMMARY, repo=controller.config.repo, poll_seconds=10
    )
    return {
        "controller": controller,
        "ports": ports,
        "clock": clock,
        "channel": DirectoryChannel(tmp_path / "state"),
        **repos,
    }


@pytest.fixture
def world(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    return _world(tmp_path, monkeypatch)


def _poll(world: dict[str, Any], seconds: float = 10.0) -> dict[str, Any]:
    world["clock"]["now"] += seconds
    return world["controller"].poll_once()


def _wanted(status: dict[str, Any]) -> dict[str, Any]:
    (entry,) = status["controller"]["builds_wanted"]
    return entry


def _build(world: dict[str, Any], wanted: dict[str, Any], char: str = "a") -> None:
    digest = "sha256:" + char * 64
    images = {
        name: {
            "key": item["key"],
            "pull_ref": f"{REGISTRY}/{item['repository']}@{digest}",
            "manifest_digest": digest,
        }
        for name, item in wanted["keys"].items()
    }
    channel = world["channel"]
    channel.add_request(*build_claim_request(wanted["id"], HOST))
    _poll(world)
    channel.add_request(*built_request(wanted["id"], HOST, images, {}))


def _deployed(world: dict[str, Any]) -> dict[str, Any]:
    """``main`` deployed, ``tool`` asked for; the status."""
    wanted = _wanted(_poll(world))
    assert sorted(wanted["images"]) == ["api", "worker"]
    _build(world, wanted)
    _poll(world)
    return _poll(world)


def _runs(world: dict[str, Any]) -> list[dict[str, Any]]:
    return world["controller"].state["history"]["main"]


def test_the_deploy_does_not_wait_for_an_image_that_no_workload_uses(
    world: dict[str, Any],
) -> None:
    status = _deployed(world)
    main = status["envs"]["main"]
    assert main["state"] == "deployed", main
    ((name, images),) = world["ports"].deployed
    assert name == "main" and sorted(images) == ["api", "worker"]
    later = _wanted(status)
    assert later["images"] == ["tool"]
    assert later["owner"] == "main" and later["later"] is True
    assert main["later"]["images"] == ["tool", "tool-release"]
    # A release that looks for it in the run is told that it still builds.
    tool = _runs(world)[-1]["components"]["tool"]
    assert tool["digest"] is None and tool["state"] == "building-later"


def test_the_deploys_run_gets_the_images_once_they_are_built(
    world: dict[str, Any],
) -> None:
    _build(world, _wanted(_deployed(world)), "b")
    status = _poll(world)
    main = status["envs"]["main"]
    assert "later" not in main and status["controller"]["builds_wanted"] == []
    assert len(world["ports"].deployed) == 1  # nothing rolls out for it
    (run,) = _runs(world)
    for components in (main["components"], run["components"]):
        assert components["tool"]["digest"] == "sha256:" + "b" * 64
        assert components["tool"]["state"] == "unchanged"
        base = components["tool-release"]["derived_from"]
        assert base == {"image": "tool", "digest": "sha256:" + "b" * 64}
    assert {"tool", "tool-release"} <= set(run["built"])
    assert run["builds"]["tool"]["host"] == HOST
    status = _poll(world)
    assert status["controller"]["builds_wanted"] == []


def test_the_wait_ends_at_the_deploy_unless_asked_for_all_of_it(
    world: dict[str, Any],
) -> None:
    status = _deployed(world)
    commit = status["envs"]["main"]["commit"]
    state, body = outcome(status, "main", commit, seen=True)
    assert state == "deployed"
    assert still_building(body) == ["tool", "tool-release"]
    assert outcome(status, "main", commit, seen=True, complete=True)[0] is None
    _build(world, _wanted(status))
    status = _poll(world)
    assert outcome(status, "main", commit, seen=True, complete=True)[0] == "deployed"


def test_a_later_build_that_fails_fails_the_environment(world: dict[str, Any]) -> None:
    wanted = _wanted(_deployed(world))
    world["channel"].add_request(
        *build_failed_request(wanted["id"], HOST, "the build exited 1", "tool: no")
    )
    main = _poll(world)["envs"]["main"]
    assert main["reason"] == "component-build-failed", main
    assert _runs(world)[0]["components"]["tool"]["state"] == "failed"


def test_a_newer_commit_keeps_the_build_it_does_not_replace(
    world: dict[str, Any],
) -> None:
    """A release of the first commit still finds its image."""
    later = _wanted(_deployed(world))
    world["api"].commit({"site/index.html": "new"}, "new page")
    status = _poll(world)
    first, second = status["controller"]["builds_wanted"]
    assert first["images"] == ["api"]  # what a deploy waits for goes first
    assert second["id"] == later["id"]
    _build(world, later, "b")
    _poll(world)
    assert _runs(world)[0]["components"]["tool"]["digest"] == "sha256:" + "b" * 64
    assert world["ports"].deployed[1:] == []


def test_both_deploys_of_the_same_image_get_it(world: dict[str, Any]) -> None:
    later = _wanted(_deployed(world))
    world["api"].commit({"site/index.html": "new"}, "new page")
    _build(world, _poll(world)["controller"]["builds_wanted"][0], "c")
    _poll(world)
    assert _wanted(_poll(world))["id"] == later["id"]
    _build(world, later, "b")
    _poll(world)
    assert [run["components"]["tool"]["digest"] for run in _runs(world)] == [
        "sha256:" + "b" * 64
    ] * 2


def test_a_newer_commit_of_the_same_image_replaces_the_older_build(
    world: dict[str, Any],
) -> None:
    later = _wanted(_deployed(world))
    world["worker"].commit({"jobs/run.sh": "echo new\n"}, "new job")
    wanted = _poll(world)["controller"]["builds_wanted"]
    assert wanted[0]["images"] == ["worker"]
    _build(world, wanted[0], "c")
    _poll(world)
    newer = _wanted(_poll(world))
    assert newer["images"] == ["tool"] and newer["id"] != later["id"]
    old, new = _runs(world)
    assert old["components"]["tool"]["state"] == "superseded"
    assert old["failed"] == [] and "tool" not in old["built"]
    assert new["components"]["tool"]["state"] == "building-later"


def test_a_controller_that_restarts_goes_on_with_it(world: dict[str, Any]) -> None:
    import json

    wanted = _wanted(_deployed(world))
    controller = world["controller"]
    controller.state = json.loads(json.dumps(controller.state))
    assert _wanted(_poll(world))["id"] == wanted["id"]


def test_cancel_drops_it_too(world: dict[str, Any]) -> None:
    _deployed(world)
    world["channel"].add_request(*build_cancel_request("main"))
    status = _poll(world)
    assert status["controller"]["builds_wanted"] == []


def test_without_early_apply_it_waits_for_every_image(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = _world(tmp_path, monkeypatch, early=False)
    assert sorted(_wanted(_poll(world))["images"]) == ["api", "tool", "worker"]


@pytest.mark.parametrize("landing_early", [False, True])
def test_environments_of_one_build_share_both_parts_of_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, landing_early: bool
) -> None:
    """0.125.1: also one that uses fewer images, and one that waits for all."""
    extra = "\n        early_apply=True," if landing_early else ""
    world = _world(tmp_path, monkeypatch, beside=LANDING % extra)
    first = _wanted(_poll(world))  # one build, though two environments ask
    assert sorted(first["images"]) == ["api", "worker"]
    _build(world, first)
    _poll(world)
    status = _poll(world)
    assert status["envs"]["main"]["state"] == "deployed"
    waits = status["envs"]["landing"]
    assert waits["state"] == ("deployed" if landing_early else "retrying")
    second = _wanted(status)
    assert second["images"] == ["tool"]
    _build(world, second, "b")
    _poll(world)
    status = _poll(world)
    for name in ("main", "landing"):
        env = status["envs"][name]
        assert env["state"] == "deployed", env
        assert env["components"]["tool"]["digest"] == "sha256:" + "b" * 64
        runs = world["controller"].state["history"][name]
        assert runs[-1]["components"]["tool"]["digest"] == "sha256:" + "b" * 64
    assert status["controller"]["builds_wanted"] == []


def test_an_app_that_cannot_be_read_waits_for_every_image() -> None:
    from piceli.infra.pipelines import used_images

    assert used_images(object()) is None
