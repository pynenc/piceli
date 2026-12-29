"""A Python composition: pipeline environments built from many sources (no cluster).

The composition repository (``examples/python_composition/infra``) holds the
app, its host build spec and ``infra.py``; ``api`` and ``worker`` are two
product repositories. All three are local bare remotes. Git, the import of
the composition at its commit, the change keys, triggers and the status are
real; builds and deployments are fakes.
"""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

import pytest

from piceli.gitops.state import DirectoryChannel, request
from piceli.infra.builders import (
    BuiltImage,
    JobSettings,
    MirrorItem,
    job_run_spec,
    spec_job,
)
from piceli.infra.controller import CompositionConfig, CompositionController
from piceli.infra.pipelines import RepoSettings, SpecBuildRequest
from piceli.infra.sources import SourceSet
from tests.unit.infra.git_support import Repo, example_files

EXAMPLE = Path(__file__).resolve().parents[3] / "examples" / "python_composition"
SUMMARY = {
    "schema": "piceli.composition.v1",
    "name": "example",
    "cluster": {
        "name": "my-cluster",
        "api": "https://127.0.0.1:6443",
        "registry": {
            "on": "my-cluster-worker",
            "port": 5000,
            "namespace": "piceli-system",
            "name": "piceli-registry",
            "repository": "example",
            "storage": "1Gi",
        },
    },
    "sources": [],
    "components": [],
    "environments": [],
}


class FakeBuilder:
    def __init__(self) -> None:
        self.built: list[list[str]] = []
        self.requests: list[SpecBuildRequest] = []
        self.mirrored: list[str] = []

    def build_spec(self, request: SpecBuildRequest, checkout: Any) -> dict[str, Any]:
        self.requests.append(request)
        self.built.append(sorted(request.images))
        return {
            name: BuiltImage(
                f"registry.example:5000/{wanted['repository']}@{wanted['key']}",
                wanted["key"],
            )
            for name, wanted in request.images.items()
        }

    def mirror(self, items: Sequence[MirrorItem]) -> dict[str, BuiltImage]:
        self.mirrored += [item.reference for item in items]
        return {
            item.component: BuiltImage(
                f"registry.example:5000/{item.repository}@sha256:" + "c" * 64,
                "sha256:" + "c" * 64,
            )
            for item in items
        }


class FakePorts:
    def __init__(self) -> None:
        self.builder = FakeBuilder()
        self.deployed: list[tuple[str, dict[str, str]]] = []
        self.envs: list[Any] = []
        self.removed: list[str] = []

    def pipeline(self, *args: Any) -> Any:  # pragma: no cover - contract envs only
        raise AssertionError("a pipeline environment renders no contracts")

    def pipeline_env(
        self, composition: Any, env: Any, images: Mapping[str, str]
    ) -> Any:
        self.envs.append(env)
        return {"env": env.name, "app": env.pipeline.name}

    def prepare_env(self, pipeline: Any, name: str) -> str:
        return f"ns-{name}"

    def env_up(self, pipeline: Any, name: str, **kwargs: Any) -> dict[str, Any]:
        if kwargs["approve"] is None:
            return {"state": "approval-required", "plan_hash": "sha256:" + "d" * 64}
        self.deployed.append((name, dict(kwargs["digests"])))
        return {"state": "ready", "namespace": f"ns-{name}"}

    def env_down(self, pipeline: Any, name: str) -> None:
        self.removed.append(name)

    def env_stop(self, pipeline: Any, name: str) -> None:
        pass


def _controller(
    root: Path, infra: Repo, ports: FakePorts, clock: dict[str, float]
) -> CompositionController:
    settings = RepoSettings(
        name="infra", url=infra.url, branch="main", entry="infra.py"
    )
    config = CompositionConfig(
        composition=SUMMARY, repo=settings.to_dict(), poll_seconds=10
    )
    state = root / "state"
    return CompositionController(
        config,
        state_dir=state,
        sources=SourceSet(config.sources, state / "sources"),
        ports=ports,
        channel=DirectoryChannel(state),
        clock=lambda: clock["now"],
    )


@pytest.fixture
def world(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    remotes = tmp_path / "remotes"
    infra = Repo(remotes, "infra", example_files(EXAMPLE / "infra"))
    api = Repo(remotes, "api", example_files(EXAMPLE / "api"))
    worker = Repo(remotes, "worker", example_files(EXAMPLE / "worker"))
    api.tag("v0.1.0")
    monkeypatch.setenv("EXAMPLE_INFRA_URL", infra.url)
    monkeypatch.setenv("EXAMPLE_API_URL", api.url)
    monkeypatch.setenv("EXAMPLE_WORKER_URL", worker.url)
    ports = FakePorts()
    clock = {"now": 1_000_000.0}
    controller = _controller(tmp_path, infra, ports, clock)
    return {
        "infra": infra,
        "api": api,
        "worker": worker,
        "controller": controller,
        "ports": ports,
        "state": tmp_path / "state",
    }


def _states(status: Mapping[str, Any], env: str) -> dict[str, str]:
    return {k: v["state"] for k, v in status["envs"][env]["components"].items()}


def _digests(status: Mapping[str, Any], env: str) -> dict[str, str]:
    return {k: v["digest"] for k, v in status["envs"][env]["components"].items()}


def test_the_controller_imports_the_composition_and_builds_every_image(
    world: dict[str, Any],
) -> None:
    controller, ports = world["controller"], world["ports"]
    status = controller.poll_once()
    main = status["envs"]["main"]
    assert main["state"] == "deployed", main
    # rc follows main of infra and worker (first sight) and api's latest tag;
    # it has no auto_approve: it waits for the owner's hash.
    rc = status["envs"]["rc"]
    assert (
        rc["state"] == "approval-required" and rc["refs"]["api"] == "refs/tags/v0.1.0"
    )
    # One build of the spec, every image; the third-party image mirrored once.
    assert ports.builder.built == [["api", "worker"]]
    (built,) = ports.builder.requests
    assert built.spec == "host-build.toml" and built.repo == "infra"
    assert set(built.commits) == {"infra", "api", "worker"}
    assert ports.builder.mirrored == [
        "docker.io/library/busybox@sha256:"
        "bdf57e528e45e4433820e045b29b4597825a1c9e38353532d90a01445013f82e"
    ]
    # The status: one component per output image, the WP-D schema.
    assert set(main["revision"]) == {"infra", "api", "worker"}
    api = main["components"]["api"]
    assert set(api) >= {
        "source",
        "commit",
        "digest",
        "source_digest",
        "image",
        "state",
        "health",
        "updated_at",
    }
    assert api["sources"] == {
        "api": main["revision"]["api"],
        "infra": main["revision"]["infra"],
    }
    assert main["components"]["worker"]["sources"] == {
        "worker": main["revision"]["worker"]
    }
    assert set(_states(status, "main").values()) == {"synced"}
    assert ports.deployed[-1][0] == "main"
    assert set(ports.deployed[-1][1]) == {"api", "worker"}
    repo = status["controller"]["composition_repo"]
    assert repo["source"] == "infra" and repo["commit"] == main["revision"]["infra"]
    assert status["controller"]["composition"] == "example"
    assert status["sources"]["infra"]["refs"] == {
        "refs/heads/main": main["revision"]["infra"]
    }
    # Nothing moved: nothing built or deployed again.
    controller.poll_once()
    assert len(ports.deployed) == 1 and len(ports.builder.built) == 1


def test_a_change_in_one_source_rebuilds_only_the_images_that_read_it(
    world: dict[str, Any],
) -> None:
    controller, ports = world["controller"], world["ports"]
    first = _digests(controller.poll_once(), "main")
    world["worker"].commit({"jobs/run.sh": "#!/bin/sh\necho v2\n"})
    status = controller.poll_once()
    assert ports.builder.built[-1] == ["worker"]
    assert _states(status, "main") == {"api": "unchanged", "worker": "synced"}
    after = _digests(status, "main")
    assert after["api"] == first["api"] and after["worker"] != first["worker"]
    # A file no context includes: no build; the environment applies as no-op.
    world["api"].commit({"README.md": "docs\n"})
    status = controller.poll_once()
    assert len(ports.builder.built) == 2
    assert set(_states(status, "main").values()) == {"unchanged"}
    assert len(ports.deployed) == 3


def test_a_change_in_the_composition_rerenders_without_rebuilding(
    world: dict[str, Any],
) -> None:
    controller, ports, infra = world["controller"], world["ports"], world["infra"]
    controller.poll_once()
    text = (EXAMPLE / "infra" / "infra.py").read_text()
    sha = infra.commit({"infra.py": text.replace("limit=2", "limit=3")})
    status = controller.poll_once()
    main = status["envs"]["main"]
    assert main["revision"]["infra"] == sha and main["trigger"] == "push infra/main"
    assert len(ports.builder.built) == 1  # same keys: nothing rebuilt
    assert set(_states(status, "main").values()) == {"unchanged"}
    assert len(ports.deployed) == 2  # re-rendered with the new module
    assert status["controller"]["composition_repo"]["commit"] == sha
    # A file of the composition repository that only the api image reads.
    infra.commit({"config/api.json": '{"greeting": "hi"}\n'})
    status = controller.poll_once()
    assert ports.builder.built[-1] == ["api"]
    assert _states(status, "main") == {"api": "synced", "worker": "unchanged"}


def test_a_broken_composition_keeps_the_last_good_one(world: dict[str, Any]) -> None:
    controller, infra = world["controller"], world["infra"]
    good = controller.poll_once()["controller"]["composition_repo"]["commit"]
    broken = infra.commit({"infra.py": "environments = [\n"})
    status = controller.poll_once()
    repo = status["controller"]["composition_repo"]
    assert repo["commit"] == good and repo["failed"] == broken
    assert repo["error"] == "composition-invalid"
    # main still deploys with the last good module (it follows infra's main:
    # the build spec and contexts are read at the new commit).
    assert status["envs"]["main"]["state"] == "deployed"
    assert controller.repo.commit == good
    controller.poll_once()  # not retried until the branch moves
    fixed = infra.commit({"infra.py": (EXAMPLE / "infra" / "infra.py").read_text()})
    status = controller.poll_once()
    assert status["controller"]["composition_repo"]["commit"] == fixed
    assert status["controller"]["composition_repo"]["error"] is None


def test_branch_and_tag_environments_of_a_pipeline(world: dict[str, Any]) -> None:
    controller, ports, api = world["controller"], world["ports"], world["api"]
    controller.poll_once()
    api.commit({"site/index.html": "<h1>login</h1>\n"}, branch="wp-login")
    status = controller.poll_once()
    env = status["envs"]["wp-login"]
    assert env["state"] == "deployed", env
    assert env["refs"]["api"] == "refs/heads/wp-login"
    assert env["refs"]["infra"] == "refs/heads/main"
    assert ports.builder.built[-1] == ["api"]  # worker's key is main's
    rule = ports.envs[-1]
    assert rule.stack.workloads == ("api", "cache") and rule.pipeline.name == "example"
    sha = api.tag("v1.0.0")
    status = controller.poll_once()
    rc = status["envs"]["rc"]
    assert rc["state"] == "approval-required"  # rc has no auto_approve
    assert rc["revision"]["api"] == sha
    api.delete_branch("wp-login")
    status = controller.poll_once()
    assert "wp-login" not in status["envs"] and ports.removed == ["wp-login"]


def test_sync_rebuilds_one_image_on_request(world: dict[str, Any]) -> None:
    controller, ports = world["controller"], world["ports"]
    controller.poll_once()
    channel = DirectoryChannel(world["state"])
    channel.add_request(*request("sync", env="main", component="worker"))
    status = controller.poll_once()
    assert ports.builder.built[-1] == ["worker"]
    assert status["envs"]["main"]["trigger"] == "sync worker"


def test_the_image_build_job_fetches_every_source_and_pushes_changed_images() -> None:
    settings = JobSettings(
        image="registry.example/builder@sha256:" + "f" * 64,
        namespace="piceli-system",
        registry_url="oci://piceli-registry.piceli-system.svc:5000/example",
        node_registry="piceli-registry.piceli-system.svc:5000",
        git_secret="git-token",
    )
    built = SpecBuildRequest(
        spec="host-build.toml",
        repo="infra",
        commits={"infra": "1" * 40, "worker": "2" * 40},
        images={
            "worker": {"repository": "example/worker", "key": "sha256:" + "3" * 64}
        },
        urls={"infra": "https://git.example/infra.git"},
    )
    job = spec_job(settings, built, {"worker": "https://git.example/worker.git"})
    container = job["spec"]["template"]["spec"]["containers"][0]
    env = {item["name"]: item for item in container["env"]}
    assert env["PICELI_BUILD_SOURCES"]["value"].splitlines() == [
        f"infra https://git.example/infra.git {'1' * 40}",
        f"worker https://git.example/worker.git {'2' * 40}",
    ]
    assert env["PICELI_BUILD_REGISTRY"]["value"] == (
        "oci://piceli-registry.piceli-system.svc:5000"
    )
    command = container["command"]
    assert command[command.index("--spec") + 1] == "infra/host-build.toml"
    image = json.loads(command[command.index("--image") + 1])
    assert image == {
        "image": "worker",
        "repository": "example/worker",
        "key": "sha256:" + "3" * 64,
    }
    secrets = {
        item["valueFrom"]["secretKeyRef"]["name"]
        for item in env.values()
        if "valueFrom" in item
    }
    assert secrets == {"git-token"}


SPEC = """
revision = "piceli.host-build.v1"
name = "two"

[build]
tools = ["true"]
commands = [["true"]]

[context.config]
include = ["config/**"]

[context.api]
source = "api"
include = ["site/**"]

[context.worker]
source = "worker"
include = ["jobs/**"]

[[output.image]]
name = "api"
repository = "two/api"
contexts = ["api", "config"]
files = { "api/site" = "/srv/site", "config/config/api.json" = "/srv/api.json" }

[[output.image]]
name = "worker"
repository = "two/worker"
contexts = ["worker"]
files = { "worker/jobs" = "/opt/worker" }
"""


def test_the_job_run_builds_the_spec_and_pushes_only_the_named_images(
    tmp_path: Path,
) -> None:
    sources = tmp_path / "sources"
    files = {
        "infra": {"host-build.toml": SPEC, "config/api.json": "{}\n"},
        "api": {"site/index.html": "<h1>hi</h1>\n"},
        "worker": {"jobs/run.sh": "echo hi\n"},
    }
    sources.mkdir()
    for name, content in files.items():
        repo = Repo(tmp_path / "remotes", name, content)
        repo.work.rename(sources / name)  # a Git work tree, as the Job fetches it
    pushed: list[str] = []

    def deliver(
        archive: Any, target: Any, grant: Any, *, node_registry: Any
    ) -> dict[str, Any]:
        pushed.append(target.repository)
        return {
            "state": "succeeded",
            "pull_ref": f"{node_registry}/{target.repository}@sha256:" + "8" * 64,
        }

    receipt = job_run_spec(
        sources=sources,
        spec="infra/host-build.toml",
        images=[
            {
                "image": "worker",
                "repository": "example/worker",
                "key": "sha256:" + "7" * 64,
            }
        ],
        platforms=("linux/arm64",),
        cache=tmp_path / "cache",
        out=tmp_path / "out",
        registry_url="oci://registry.example:5000",
        node_registry="registry.example:5000",
        deliver=deliver,
    )
    assert pushed == ["example/worker"]
    entry = receipt["images"]["worker"]
    assert entry["key"] == "sha256:" + "7" * 64
    assert entry["pull_ref"].startswith("registry.example:5000/example/worker@")


def _linked_sources(tmp_path: Path) -> Path:
    """The Job's layout since 0.23.0: each ``/work/src/<name>`` is a link to its
    checkout on the cache claim (``/cache/sources/<name>``)."""
    checkouts = tmp_path / "cache" / "sources"
    checkouts.mkdir(parents=True)
    sources = tmp_path / "work" / "src"
    sources.mkdir(parents=True)
    files = {
        "infra": {"host-build.toml": SPEC, "config/api.json": "{}\n"},
        "api": {"site/index.html": "<h1>hi</h1>\n"},
        "worker": {"jobs/run.sh": "echo hi\n"},
    }
    for name, content in files.items():
        repo = Repo(tmp_path / "remotes", name, content)
        repo.work.rename(checkouts / name)
        (sources / name).symlink_to(checkouts / name)
    return sources


def test_the_job_run_builds_from_sources_linked_to_the_cache_checkouts(
    tmp_path: Path,
) -> None:
    """0.26.3: a context at a source's top failed context-missing in every
    Job, its root being the script's link, not a real directory."""
    pushed: list[str] = []

    def deliver(
        archive: Any, target: Any, grant: Any, *, node_registry: Any
    ) -> dict[str, Any]:
        pushed.append(target.repository)
        return {
            "state": "succeeded",
            "pull_ref": f"{node_registry}/{target.repository}@sha256:" + "8" * 64,
        }

    receipt = job_run_spec(
        sources=_linked_sources(tmp_path),
        spec="infra/host-build.toml",
        images=[{"image": "api", "repository": "two/api", "key": "sha256:" + "7" * 64}],
        platforms=("linux/arm64",),
        cache=tmp_path / "cache",
        out=tmp_path / "out",
        registry_url="oci://registry.example:5000",
        node_registry="registry.example:5000",
        deliver=deliver,
    )
    assert pushed == ["two/api"]
    assert receipt["images"]["api"]["key"] == "sha256:" + "7" * 64


def test_a_missing_context_root_names_the_context_and_its_path(
    tmp_path: Path,
) -> None:
    from piceli.infra import CompositionError

    sources = _linked_sources(tmp_path)
    target = (sources / "worker").resolve()
    (sources / "worker").unlink()
    (sources / "worker").symlink_to(tmp_path / "gone")  # a dangling link
    with pytest.raises(CompositionError) as failed:
        job_run_spec(
            sources=sources,
            spec="infra/host-build.toml",
            images=[
                {"image": "api", "repository": "two/api", "key": "sha256:" + "7" * 64}
            ],
            platforms=("linux/arm64",),
            cache=tmp_path / "cache",
            out=tmp_path / "out",
            registry_url="oci://registry.example:5000",
            node_registry="registry.example:5000",
            deliver=lambda *a, **k: {},
        )
    message = str(failed.value)
    assert "host build failed (context-missing)" in message
    assert "context 'worker' (source 'worker')" in message
    assert str(sources / "worker") in message
    assert target.exists()


def test_a_pipeline_environment_renders_into_its_namespace_with_given_images(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import sys

    from piceli.envs.ops import env_pipeline
    from piceli.infra.composition import load_composition
    from piceli.infra.pipelines import environment_pipeline
    from piceli.pipeline.compose import offline_composition

    monkeypatch.setattr(sys, "dont_write_bytecode", True)
    composition = load_composition(EXAMPLE / "infra" / "infra.py")
    registry = "piceli-registry.piceli-system.svc:5000"
    refs = {
        "api": f"{registry}/example/api@sha256:" + "1" * 64,
        "worker": f"{registry}/example/worker@sha256:" + "2" * 64,
    }

    def rendered(env: Any, name: str) -> dict[tuple[str, str], Any]:
        declared = environment_pipeline(
            composition,
            env,
            kubeconfig=tmp_path / "kubeconfig",
            context="in-cluster",
            state_dir=tmp_path / "state",
        )
        derived = env_pipeline(declared, name, digests=refs)
        _, objects = offline_composition(derived)
        return {
            (item.manifest["kind"], item.manifest["metadata"]["name"]): item.manifest
            for component in objects.components
            for item in component.resources
        }

    main = rendered(composition.environment("main"), "main")
    images = {
        name: manifest["spec"]["template"]["spec"]["containers"][0]["image"]
        for (kind, name), manifest in main.items()
        if kind == "Deployment"
    }
    assert images == {
        **refs,
        # The third-party image is pulled from the in-cluster registry's copy.
        "cache": f"{registry}/example/mirror/docker.io/library/busybox@sha256:"
        "bdf57e528e45e4433820e045b29b4597825a1c9e38353532d90a01445013f82e",
    }
    assert {m["metadata"]["namespace"] for m in main.values()} == {"example-main"}
    branch = rendered(composition.branch_rule, "wp-login")
    assert ("Deployment", "worker") not in branch  # the small stack
    assert ("NetworkPolicy", "piceli-env-isolation") in branch
    assert branch[("Deployment", "api")]["metadata"]["namespace"] == "example-wp-login"
    assert not (tmp_path / "state").exists()  # rendering writes nothing


def test_pipeline_environments_refuse_contract_components() -> None:
    from piceli.envs import EnvError, Environment, Stack
    from piceli.infra import Component, Source

    source = Source("https://example.com/shop.git")
    module: dict[str, Any] = {}
    exec(
        (EXAMPLE / "infra" / "example_app.py").read_text(),
        module,
    )
    with pytest.raises(EnvError) as raised:
        Environment(
            "main",
            namespace="shop",
            pipeline=module["pipeline"],
            stack=Stack("mixed", [Component("web", source=source)]),
            follow={source: "main"},
        )
    assert raised.value.code == "env-config-invalid"
    with pytest.raises(EnvError):
        Environment(
            "main",
            namespace="shop",
            pipeline=module["pipeline"],
            settings={"web": {"a": "b"}},
            follow={source: "main"},
        )
    with pytest.raises(EnvError):
        Environment("main", namespace="shop", pipeline="app.py:pipeline")


FAILING_SPEC = SPEC.replace(
    'tools = ["true"]\ncommands = [["true"]]',
    'tools = ["sh"]\ncommands = [["sh", "-c", "echo compiling; '
    'echo \\"error: expected item token=s3cr3t-not-printed\\" >&2; exit 1"]]',
)


def _failing_sources(tmp_path: Path) -> Path:
    sources = tmp_path / "sources"
    sources.mkdir()
    files = {
        "infra": {"host-build.toml": FAILING_SPEC, "config/api.json": "{}\n"},
        "api": {"site/index.html": "<h1>hi</h1>\n"},
        "worker": {"jobs/run.sh": "echo hi\n"},
    }
    for name, content in files.items():
        repo = Repo(tmp_path / "remotes", name, content)
        repo.work.rename(sources / name)
    return sources


def test_a_failed_composition_build_keeps_the_commands_output(tmp_path: Path) -> None:
    from piceli.infra import CompositionError

    with pytest.raises(CompositionError) as failed:
        job_run_spec(
            sources=_failing_sources(tmp_path),
            spec="infra/host-build.toml",
            images=[
                {
                    "image": "worker",
                    "repository": "x/worker",
                    "key": "sha256:" + "7" * 64,
                }
            ],
            platforms=("linux/arm64",),
            cache=tmp_path / "cache",
            out=tmp_path / "out",
            registry_url="oci://registry.example:5000",
            node_registry="registry.example:5000",
        )
    assert failed.value.code == "component-build-failed"
    # 0.75.0: the steps that ran, the failing command last.
    assert failed.value.steps[-1]["kind"] == "command-1"  # type: ignore[attr-defined]
    assert failed.value.steps[-1]["state"] == "failed"  # type: ignore[attr-defined]
    tail = failed.value.output_tail
    assert "compiling" in tail and "error: expected item" in tail
    assert "s3cr3t-not-printed" not in tail
    # What `gitops status` shows (failure.log_tail) for a local build.
    from piceli.gitops.controller import failure_detail

    detail = failure_detail(failed.value)
    assert detail is not None and "error: expected item" in detail["log_tail"]


def test_the_composition_build_job_prints_the_failing_commands_tail(
    tmp_path: Path,
) -> None:
    from typer.testing import CliRunner

    from piceli.k8s.cli import app

    image = {"image": "worker", "repository": "x/worker", "key": "sha256:" + "7" * 64}
    result = CliRunner().invoke(
        app,
        [
            "build", "job-run",
            "--sources", str(_failing_sources(tmp_path)),
            "--spec", "infra/host-build.toml",
            "--image", json.dumps(image),
            "--platform", "linux/arm64",
            "--cache", str(tmp_path / "cache"),
            "--out", str(tmp_path / "out"),
            "--registry-url", "oci://registry.example:5000",
        ],
    )  # fmt: skip
    assert result.exit_code != 0, result.output
    # The pod log (the Job's output) holds what the command printed last.
    assert "error: expected item" in result.stderr
    assert "s3cr3t-not-printed" not in result.output + result.stderr
    # 0.75.0: its last line, a receipt of the steps that ran.
    from piceli.artifacts.cluster_build import RECEIPT_MARKER, decode_receipt

    last = result.stdout.strip().splitlines()[-1]
    assert last.startswith(RECEIPT_MARKER)
    receipt = decode_receipt(last[len(RECEIPT_MARKER) :])
    assert receipt["state"] == "failed"
    assert receipt["steps"][-1]["kind"] == "command-1"
    assert receipt["steps"][-1]["state"] == "failed"


#: Two contexts of the one ``api`` source, each with its own ``include``: the
#: ``api`` image reads ``site/``, the ``worker`` image reads ``jobs/`` of the
#: same repository (and its own ``worker`` source).
ONE_SOURCE_SPEC = """
revision = "piceli.host-build.v1"
name = "example"

[build]
tools = ["true"]
commands = [["true"]]

[context.site]
source = "api"
include = ["site/**"]

[context.api_jobs]
source = "api"
include = ["jobs/**"]

[context.worker]
source = "worker"
include = ["jobs/**"]

[[output.image]]
name = "api"
repository = "example/api"
contexts = ["site"]
files = { "site/site" = "/srv/site" }

[[output.image]]
name = "worker"
repository = "example/worker"
contexts = ["api_jobs", "worker"]
files = { "api_jobs/jobs" = "/opt/api-jobs", "worker/jobs" = "/opt/worker" }
"""


def test_contexts_of_one_source_scope_each_image_to_its_own_paths(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from piceli.artifacts.host_build import HostBuildSpec

    remotes = tmp_path / "remotes"
    files = example_files(EXAMPLE / "infra")
    files["host-build.toml"] = ONE_SOURCE_SPEC
    infra = Repo(remotes, "infra", files)
    api = Repo(
        remotes,
        "api",
        {**example_files(EXAMPLE / "api"), "jobs/nightly.sh": "#!/bin/sh\n"},
    )
    worker = Repo(remotes, "worker", example_files(EXAMPLE / "worker"))
    api.tag("v0.1.0")
    monkeypatch.setenv("EXAMPLE_INFRA_URL", infra.url)
    monkeypatch.setenv("EXAMPLE_API_URL", api.url)
    monkeypatch.setenv("EXAMPLE_WORKER_URL", worker.url)
    # The spec is valid as a host build too: one checkout serves both contexts.
    spec = HostBuildSpec.from_toml(infra.work / "host-build.toml")
    assert [c.source for c in spec.contexts] == ["api", "api", "worker"]
    ports = FakePorts()
    controller = _controller(tmp_path, infra, ports, {"now": 1_000_000.0})
    first = _digests(controller.poll_once(), "main")
    assert ports.builder.built == [["api", "worker"]]

    # A change under the worker image's include of `api`: only worker rebuilds.
    api.commit({"jobs/nightly.sh": "#!/bin/sh\necho v2\n"})
    status = controller.poll_once()
    assert ports.builder.built[-1] == ["worker"]
    assert _states(status, "main") == {"api": "unchanged", "worker": "synced"}
    second = _digests(status, "main")
    assert second["api"] == first["api"] and second["worker"] != first["worker"]

    # A change under the api image's include of the same source: only api.
    api.commit({"site/index.html": "<h1>v2</h1>\n"})
    status = controller.poll_once()
    assert ports.builder.built[-1] == ["api"]
    assert _states(status, "main") == {"api": "synced", "worker": "unchanged"}
    third = _digests(status, "main")
    assert third["worker"] == second["worker"] and third["api"] != second["api"]

    # A path neither include covers: nothing builds.
    api.commit({"README.md": "docs\n"})
    controller.poll_once()
    assert len(ports.builder.built) == 3


def test_the_job_builds_two_contexts_of_one_source_from_one_checkout(
    tmp_path: Path,
) -> None:
    sources = tmp_path / "sources"
    sources.mkdir()
    files = {
        "infra": {"host-build.toml": ONE_SOURCE_SPEC},
        "api": {"site/index.html": "<h1>hi</h1>\n", "jobs/nightly.sh": "echo n\n"},
        "worker": {"jobs/run.sh": "echo hi\n"},
    }
    for name, content in files.items():
        repo = Repo(tmp_path / "remotes", name, content)
        repo.work.rename(sources / name)
    pushed: list[str] = []

    def deliver(
        archive: Any, target: Any, grant: Any, *, node_registry: Any
    ) -> dict[str, Any]:
        pushed.append(target.repository)
        return {
            "state": "succeeded",
            "pull_ref": f"{node_registry}/{target.repository}@sha256:" + "8" * 64,
        }

    receipt = job_run_spec(
        sources=sources,
        spec="infra/host-build.toml",
        images=[
            {"image": name, "repository": f"example/{name}", "key": "sha256:" + k * 64}
            for name, k in (("api", "6"), ("worker", "7"))
        ],
        platforms=("linux/arm64",),
        cache=tmp_path / "cache",
        out=tmp_path / "out",
        registry_url="oci://registry.example:5000",
        node_registry="registry.example:5000",
        deliver=deliver,
    )
    assert sorted(pushed) == ["example/api", "example/worker"]
    assert set(receipt["images"]) == {"api", "worker"}


def test_the_job_run_reports_each_images_build_times(tmp_path: Path) -> None:
    sources = tmp_path / "sources"
    files = {
        "infra": {"host-build.toml": SPEC, "config/api.json": "{}\n"},
        "api": {"site/index.html": "<h1>hi</h1>\n"},
        "worker": {"jobs/run.sh": "echo hi\n"},
    }
    sources.mkdir()
    for name, content in files.items():
        repo = Repo(tmp_path / "remotes", name, content)
        repo.work.rename(sources / name)

    def deliver(
        archive: Any, target: Any, grant: Any, *, node_registry: Any
    ) -> dict[str, Any]:
        return {
            "state": "succeeded",
            "pull_ref": f"{node_registry}/{target.repository}@sha256:" + "8" * 64,
        }

    receipt = job_run_spec(
        sources=sources,
        spec="infra/host-build.toml",
        images=[
            {"image": name, "repository": f"example/{name}", "key": "sha256:" + c * 64}
            for name, c in (("api", "6"), ("worker", "7"))
        ],
        platforms=("linux/arm64",),
        cache=tmp_path / "cache",
        out=tmp_path / "out",
        registry_url="oci://registry.example:5000",
        node_registry="registry.example:5000",
        deliver=deliver,
    )
    commands = receipt["commands"]
    assert commands and all(
        set(item) == {"index", "tool", "seconds", "state"} for item in commands
    )
    # 0.75.0: every platform's steps, as a host build's receipt lists them.
    (step,) = [item for item in receipt["steps"] if item["kind"] == "command-1"]
    assert step["platform"] == "linux/arm64" and step["state"] == "succeeded"
    assert step["seconds"] == commands[0]["seconds"]
    for name in ("api", "worker"):
        timings = receipt["images"][name]["timings"]
        assert set(timings) == {"commands_seconds", "assemble_seconds", "push_seconds"}
        assert all(value >= 0 for value in timings.values())
        # The commands build every image of the spec: their time is shared.
        assert timings["commands_seconds"] == round(
            sum(item["seconds"] for item in commands), 3
        )


def test_the_history_shows_each_images_build_times(world: dict[str, Any]) -> None:
    controller, ports = world["controller"], world["ports"]
    timings = {
        "api": {"commands_seconds": 30.0, "assemble_seconds": 2.0, "push_seconds": 1.5},
        "worker": {
            "commands_seconds": 30.0,
            "assemble_seconds": 4.0,
            "push_seconds": 0.5,
        },
    }
    ports.builder.timings = timings
    lines: list[str] = []
    controller.log = lines.append
    controller.poll_once()
    from piceli.gitops import history as history_module

    controller._runs = history_module.RunReader()
    history = controller._history_document()
    (run,) = [r for r in history["envs"]["main"]["runs"] if r.get("builds")]
    assert run["builds"]["api"]["timings"] == timings["api"]
    assert run["builds"]["worker"]["shared_with"] == ["api"]
    assert any(
        "built worker in 34.5s (commands 30.0s, shared with api; assembly 4.0s, "
        "push 0.5s)" in line
        for line in lines
    )


def test_a_build_jobs_time_is_what_a_takeover_compares_with(
    world: dict[str, Any],
) -> None:
    from piceli.infra import build_turns

    parts = {"commands_seconds": 800.0, "assemble_seconds": 2.0, "push_seconds": 1.5}
    world["ports"].builder.timings = {
        name: {**parts, "job_seconds": 900.0} for name in ("api", "worker")
    }
    controller = world["controller"]
    controller.poll_once()
    found = build_turns.usual_seconds(controller.state, ["worker", "api"])
    assert found == {"host": None, "cluster": 900.0}


STEPS = [
    {"platform": "any", "kind": "shared-1", "tool": "sh", "state": "succeeded",
     "exit_code": 0, "seconds": 2.5},
    {"platform": "linux/amd64", "kind": "command-1", "tool": "cargo",
     "state": "succeeded", "exit_code": 0, "seconds": 30.0},
    {"platform": "linux/amd64", "kind": "image-api", "state": "succeeded",
     "seconds": 1.25},
]  # fmt: skip


def _shown_builds(world: dict[str, Any]) -> list[dict[str, Any]]:
    from typer.testing import CliRunner

    from piceli.k8s.cli import app

    shown = CliRunner().invoke(
        app, ["gitops", "builds", "--json", "--state-dir", str(world["state"])]
    )
    assert shown.exit_code == 0, shown.output
    world["shown"] = shown.stderr
    return [b for b in json.loads(shown.stdout)["builds"] if b["kind"] == "images"]


def test_gitops_builds_shows_an_in_cluster_builds_step_times(
    world: dict[str, Any],
) -> None:
    """0.75.0: an in-cluster build's command seconds, as a host build's."""
    ports = world["ports"]
    ports.builder.steps = {"api": [dict(step) for step in STEPS]}
    world["controller"].poll_once()
    (record,) = _shown_builds(world)
    assert record["stage"] == "published" and record["steps"] == STEPS
    assert "; 2 command(s) in 32s" in world["shown"]
    assert ports.builder.steps == {}  # taken once, by the build that made them


def test_a_failed_in_cluster_build_keeps_the_times_of_the_steps_that_ran(
    world: dict[str, Any],
) -> None:
    from piceli.infra import CompositionError

    ran = [*STEPS[:1], {**STEPS[1], "state": "failed", "exit_code": 101}]

    def fail(request: SpecBuildRequest, checkout: Any) -> Any:
        error = CompositionError(
            "component-build-failed",
            "the image build Job ended failed",
            details={"outcome": {"log_tail": "error[E0308]: mismatched types"}},
        )
        error.steps = ran  # type: ignore[attr-defined]
        raise error

    world["ports"].builder.build_spec = fail
    world["controller"].poll_once()
    # Each environment's step tried it (main and rc).
    (record,) = [b for b in _shown_builds(world) if b["target"] == "main"]
    assert record["stage"] == "failed" and record["steps"] == ran
    assert record["images"] == ["api", "worker"]
    assert "error[E0308]" in (record["log_tail"] or "")


def test_the_build_job_keeps_cargos_downloads_on_its_cache_claim() -> None:
    from piceli.infra.builders import JobSettings, spec_job

    request = SpecBuildRequest(
        "host-build.toml",
        "infra",
        {"infra": "a" * 40},
        {"api": {"repository": "example/api", "key": "sha256:" + "1" * 64}},
        None,
        {"infra": "https://example.com/infra.git"},
    )
    job = spec_job(
        JobSettings(
            image="example/builder@sha256:" + "2" * 64,
            namespace="piceli-system",
            registry_url="oci://registry:5000",
            node_registry="registry:5000",
        ),
        request,
        {},
    )
    script = job["spec"]["template"]["spec"]["containers"][0]["command"][2]
    assert 'export CARGO_HOME="${CARGO_HOME:-/cache/cargo-home}"' in script


# ------------------------------------------- a restart after a failed import (0.27.1)


def _restarted(world: dict[str, Any]) -> CompositionController:
    """A new controller process over the same state (an upgrade, a restart)."""
    controller = _controller(
        world["state"].parent, world["infra"], world["ports"], {"now": 1_000_100.0}
    )
    world["controller"] = controller
    return controller


def test_a_new_version_retries_the_commit_an_older_one_failed_to_import(
    world: dict[str, Any],
) -> None:
    """An older controller could not import the head (it used a newer API)
    and recorded it failed; the upgraded controller imports it and deploys."""
    controller, infra, ports = world["controller"], world["infra"], world["ports"]
    controller.poll_once()
    head = infra.commit({"config/api.json": '{"greeting": "hello"}\n'})
    entry = controller.state["composition"]
    entry.update(failed=head, error="composition-invalid",
                 error_detail="importing the composition failed: TypeError")  # fmt: skip
    entry.pop("failed_version", None)  # written by a version before 0.27.1
    from piceli.infra.controller import save_state

    save_state(world["state"], controller.state)
    built = len(ports.builder.built)
    status = _restarted(world).poll_once()
    repo = status["controller"]["composition_repo"]
    assert repo["commit"] == head and repo["failed"] is None, repo
    assert status["envs"]["main"]["state"] == "deployed"
    assert len(ports.builder.built) > built  # the step ran


def test_after_a_restart_the_last_good_composition_keeps_deploying(
    world: dict[str, Any],
) -> None:
    controller, infra, api = world["controller"], world["infra"], world["api"]
    ports = world["ports"]
    good = controller.poll_once()["controller"]["composition_repo"]["commit"]
    broken = infra.commit({"infra.py": "raise TypeError('roots_dir is unknown')\n"})
    status = controller.poll_once()
    assert status["controller"]["composition_repo"]["failed"] == broken
    restarted = _restarted(world)
    status = restarted.poll_once()
    repo = status["controller"]["composition_repo"]
    assert repo["commit"] == good and repo["failed"] == broken
    assert "TypeError: roots_dir is unknown" in repo["error_detail"]
    problem = status["controller"]["composition_problem"]
    assert problem.startswith(f"composition at {broken[:12]} failed to import")
    assert f"deploying the last good commit {good[:12]}" in problem
    built = len(ports.builder.built)
    api.commit({"site/index.html": "<h1>v2</h1>\n"})
    status = restarted.poll_once()
    assert len(ports.builder.built) > built  # steps run on the last good one
    assert status["envs"]["main"]["state"] == "deployed"


def test_with_no_composition_loaded_the_status_says_nothing_deploys(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    remotes = tmp_path / "remotes"
    files = example_files(EXAMPLE / "infra")
    files["infra.py"] = "raise TypeError('roots_dir is unknown')\n"
    infra = Repo(remotes, "infra", files)
    monkeypatch.setenv("EXAMPLE_INFRA_URL", infra.url)
    controller = _controller(tmp_path, infra, FakePorts(), {"now": 1_000_000.0})
    status = controller.poll_once()
    assert status["controller"]["state"] == "degraded"
    problem = status["controller"]["composition_problem"]
    assert problem.endswith("nothing deploys")
    assert "TypeError: roots_dir is unknown" in problem


def test_an_environment_on_arm64_nodes_builds_only_arm64(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """0.68.0: ``main`` runs on its ``on_nodes`` (one arm64 node): its build
    compiles linux/arm64 only; ``rc`` may run anywhere: both platforms."""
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
            "    controller=Controller(on=REGISTRY_NODE),",
        )
        .replace(
            '        namespace="example-main",',
            '        namespace="example-main",\n        on_nodes=["arm-1"],',
        )
    )
    remotes = tmp_path / "remotes"
    infra = Repo(remotes, "infra", files)
    for name in ("api", "worker"):
        repo = Repo(remotes, name, example_files(EXAMPLE / name))
        repo.tag("v0.1.0")  # rc follows api's tags
        monkeypatch.setenv(f"EXAMPLE_{name.upper()}_URL", repo.url)
    monkeypatch.setenv("EXAMPLE_INFRA_URL", infra.url)
    ports = FakePorts()
    controller = _controller(tmp_path, infra, ports, {"now": 1_000_000.0})
    controller.config = CompositionConfig(
        composition=SUMMARY,
        repo=controller.config.repo,
        poll_seconds=10,
        platforms=("linux/amd64", "linux/arm64"),
    )
    controller.poll_once()
    found = {(tuple(item.platforms), item.nodes) for item in ports.builder.requests}
    assert (("linux/arm64",), ("arm-1",)) in found
    assert (("linux/amd64", "linux/arm64"), None) in found


# ------------------------- a refusal judged by another Piceli version (0.101.2)

FUTURE = "future_key = true\n"  # a spec key only a newer version knows


def _running(monkeypatch: pytest.MonkeyPatch, version: str) -> None:
    monkeypatch.setattr("piceli.infra.controller._version", lambda: version)


def _knows_the_key(monkeypatch: pytest.MonkeyPatch) -> None:
    """The newer version reads the key (the test drops it before parsing)."""
    from piceli.infra import pipelines

    load = pipelines.load_spec

    def newer(text: bytes, path: str, **kwargs: Any) -> Any:
        return load(text.replace(FUTURE.encode(), b""), path, **kwargs)

    monkeypatch.setattr(pipelines, "load_spec", newer)


def _refused(world: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """Piceli 0.99.2 deploys main, then refuses a spec with a newer key."""
    controller, infra = world["controller"], world["infra"]
    _running(monkeypatch, "0.99.2")
    controller.poll_once()
    spec = (EXAMPLE / "infra" / "host-build.toml").read_text()
    infra.commit({"host-build.toml": FUTURE + spec})
    controller.poll_once()
    record: dict[str, Any] = controller.state["envs"]["main"]
    assert record["state"] == "failed", record
    assert record["reason"] == "composition-invalid"
    assert record["judged_by"] == "0.99.2"
    return record


def _retries(lines: list[str], env: str) -> int:
    return sum(x.startswith(f"{env}: ") and "retried by" in x for x in lines)


def _upgraded(
    world: dict[str, Any], monkeypatch: pytest.MonkeyPatch, lines: list[str]
) -> CompositionController:
    from piceli.infra.controller import save_state

    save_state(world["state"], world["controller"].state)
    _running(monkeypatch, "0.101.2")
    controller = _restarted(world)
    controller.log = lines.append
    return controller


def test_a_newer_version_retries_once_what_an_older_one_refused(
    world: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    _refused(world, monkeypatch)
    lines: list[str] = []
    controller = _upgraded(world, monkeypatch, lines)
    _knows_the_key(monkeypatch)
    status = controller.poll_once()
    assert status["envs"]["main"]["state"] == "deployed"
    assert (
        "main: failed (composition-invalid) under Piceli 0.99.2; retried by 0.101.2"
        in lines
    )
    assert "judged_by" not in controller.state["envs"]["main"]


def test_a_refusal_of_the_same_version_is_not_retried(
    world: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    record = _refused(world, monkeypatch)
    _knows_the_key(monkeypatch)  # a retry would deploy
    world["controller"].poll_once()
    assert record["state"] == "failed" and record["attempts"] == 1


def test_a_retry_that_fails_again_stays_failed_under_the_new_version(
    world: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    _refused(world, monkeypatch)
    lines: list[str] = []
    controller = _upgraded(world, monkeypatch, lines)
    controller.poll_once()  # 0.101.2 does not know the key either
    record = controller.state["envs"]["main"]
    assert record["state"] == "failed" and record["reason"] == "composition-invalid"
    assert record["judged_by"] == "0.101.2" and record["attempts"] == 1
    controller.poll_once()
    assert record["state"] == "failed" and record["attempts"] == 1
    assert _retries(lines, "main") == 1


def test_a_refusal_without_a_stamp_is_retried_once(
    world: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A record failed by a controller before 0.101.2 has no judged_by."""
    _refused(world, monkeypatch).pop("judged_by")
    lines: list[str] = []
    controller = _upgraded(world, monkeypatch, lines)
    controller.poll_once()
    record = controller.state["envs"]["main"]
    assert record["state"] == "failed" and record["judged_by"] == "0.101.2"
    assert (
        "main: failed (composition-invalid) under an earlier Piceli; "
        "retried by 0.101.2" in lines
    )
    controller.poll_once()
    assert _retries(lines, "main") == 1


def test_a_rolled_back_record_is_not_retried_by_a_newer_version(
    world: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    from piceli.gitops.controller import ROLLED_BACK

    _running(monkeypatch, "0.99.2")
    world["controller"].poll_once()
    record = world["controller"].state["envs"]["main"]
    record.update(state="failed", reason=ROLLED_BACK, attempts=1)
    lines: list[str] = []
    controller = _upgraded(world, monkeypatch, lines)
    controller.poll_once()
    record = controller.state["envs"]["main"]
    assert record["state"] == "failed" and record["reason"] == ROLLED_BACK
    assert not any("retried by" in line for line in lines)
