"""0.103.0: build once, promote. A host build step takes the output a
development run published (``piceli dev run --publish``) when the key over
its staged context matches, instead of running its command."""

from __future__ import annotations

import hashlib
import time
import tomllib
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from piceli.artifacts.build_spec import BuildSpecError
from piceli.artifacts.host_build import HostBuildGrant, HostBuildSpec
from piceli.dev import outputs
from tests.unit.host_build_support import (
    FACTS_16K,
    HOST_TOML,
    SHARED_COMMANDS,
    add_shared_commands,
    publish_base,
    write_project,
)
from tests.unit.test_host_build import Recorder
from tests.unit.test_registry_delivery import FakeRegistry

#: The reuse keys of the shared command (it writes site/app.wasm).
REUSE: dict[str, Any] = {
    "reuse": "site",
    "reads": ["main.txt"],
    "reuse_command": ["cargo", "build", "--target", "wasm32-unknown-unknown"],
    "reuse_profile": "wasm",
    "reuse_into": "$CARGO_TARGET_DIR/site",
}


def document(**reuse: Any) -> dict[str, Any]:
    """`HOST_TOML` with the shared command, reusing with ``REUSE | reuse``."""
    text = HOST_TOML.replace(
        'tools = ["sh"]\n', 'tools = ["sh"]\n' + SHARED_COMMANDS, 1
    ).replace("@PORT@", "5000")
    value = tomllib.loads(text.replace("@BASE@", "sha256:" + "0" * 64))
    run = value["build"]["shared_commands"][0]
    value["build"]["shared_commands"][0] = {
        "run": run,
        **{k: v for k, v in {**REUSE, **reuse}.items() if v is not None},
    }
    return value


def refused(value: dict[str, Any]) -> str:
    with pytest.raises(BuildSpecError) as error:
        HostBuildSpec.from_dict(value, Path("/nonexistent"))
    assert error.value.code == "invalid-spec"
    return str(error.value)


def test_a_command_declares_the_output_it_may_reuse() -> None:
    spec = HostBuildSpec.from_dict(document(), Path("/x"))
    (item,) = spec.shared_command_reuse
    assert item is not None and item.name == "site" and item.reads == ("main.txt",)
    assert spec.command_reuse == ()
    listed = spec.to_dict()["shared_commands"][0]
    assert listed["reuse"] == "site" and listed["reuse_profile"] == "wasm"
    # The table form reads back to the same spec.
    value = document()
    value["build"]["shared_commands"] = [listed]
    assert HostBuildSpec.from_dict(value, Path("/x")).spec_sha256 == spec.spec_sha256


@pytest.mark.parametrize(
    ("change", "reason"),
    [
        ({"reads": None}, "reads missing"),
        ({"reuse_command": None}, "reuse_command missing"),
        ({"reuse_into": None}, "reuse_into missing"),
        ({"reuse_profile": None}, "reuse_profile missing"),
        ({"reuse": None}, "needs reuse"),
        ({"reads": []}, "1-64 paths"),
        ({"reads": ["../up"]}, "relative path"),
        ({"reads": ["a", "a/"]}, "twice"),
        ({"reuse": "Site"}, "reuse name"),
        ({"reuse_profile": "Wasm_1"}, "reuse_profile"),
        ({"reuse_into": "/srv/site"}, "reuse_into"),
        ({"reuse_into": "$HOME/site"}, "reuse_into"),
        ({"reuse_into": "site/{rust_arch}"}, "cannot use the node's facts"),
        ({"reads_context": "web"}, "unknown context 'web'"),
        ({"reuse_command": []}, "non-empty list of strings"),
    ],
)
def test_an_invalid_reuse_is_refused(change: dict[str, Any], reason: str) -> None:
    assert reason in refused(document(**change))


def test_reads_context_is_needed_with_more_than_one_context() -> None:
    value = document()
    value["context"]["assets"] = {"path": "assets", "include": ["*"]}
    assert "needs reads_context" in refused(value)
    value["build"]["shared_commands"][0]["reads_context"] = "src"
    spec = HostBuildSpec.from_dict(value, Path("/x"))
    assert spec.shared_command_reuse[0] is not None
    assert spec.shared_command_reuse[0].context == "src"


@pytest.fixture
def registry() -> Iterator[FakeRegistry]:
    fake = FakeRegistry()
    yield fake
    fake.close()


@pytest.fixture
def project(tmp_path: Path, registry: FakeRegistry) -> Path:
    base = publish_base(registry)
    path = write_project(tmp_path / "project", registry.port, base)
    return add_shared_commands(path)


def _spec(project: Path, cache: Path, **reuse: Any) -> HostBuildSpec:
    value = tomllib.loads(project.read_text())
    value["build"]["shared_commands"][0] = {
        "run": value["build"]["shared_commands"][0],
        **REUSE,
        **reuse,
    }
    spec = HostBuildSpec.from_dict(value, project.parent)
    return spec.for_node(FACTS_16K).with_cache_dir(cache)


def _key(content: str = "v1\n") -> str:
    """The key the builder computes: main.txt of the context ``src``."""
    sha = hashlib.sha256(content.encode()).hexdigest()
    digest = outputs.reads_digest([("main.txt", sha, False)])
    return outputs.key("site", digest, REUSE["reuse_command"], "wasm")


def _build(
    spec: HostBuildSpec, out: Path
) -> tuple[dict[str, Any], Recorder, list[str]]:
    runner, said = Recorder(), list[str]()
    grant = HostBuildGrant(spec.plan().plan_hash, time.time() + 600)
    receipt = spec.run(grant, out, runner=runner, progress=said.append).to_dict()
    return receipt, runner, said


def test_the_plan_hash_covers_the_reuse_fields(project: Path, tmp_path: Path) -> None:
    cache = tmp_path / "cache"
    plain = HostBuildSpec.from_toml(project).for_node(FACTS_16K).with_cache_dir(cache)
    hashes = {
        plain.plan().plan_hash,
        _spec(project, cache).plan().plan_hash,
        _spec(project, cache, reuse_profile="rust").plan().plan_hash,
        _spec(project, cache, reads=["main.txt", "static.txt"]).plan().plan_hash,
        _spec(project, cache, reuse_into="$CARGO_TARGET_DIR/web").plan().plan_hash,
    }
    assert len(hashes) == 5
    preview = _spec(project, cache).plan().preview()
    assert preview["shared_reuse"][0]["reuse"] == "site"
    assert "reuse" not in plain.plan().preview()


def test_a_stored_output_is_copied_in_and_the_command_skipped(
    project: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "dev-cache" / "outputs"
    stored = tmp_path / "published"
    stored.mkdir()
    (stored / "app.wasm").write_text("from the dev run\n")
    outputs.store(root, "site", _key(), stored, {"run": "r1"})
    monkeypatch.setenv(outputs.OUTPUTS_ENV, str(root))
    cache = tmp_path / "cache"
    receipt, runner, said = _build(_spec(project, cache), tmp_path / "out")
    # Only the platform commands ran; the shared one was reused.
    assert len(runner.argv) == 2
    assert not any("/runs" in argv[-1] for argv in runner.argv)
    shared = cache / "target" / "shared"
    assert (shared / "site" / "app.wasm").read_text() == "from the dev run\n"
    assert not (shared / "runs").exists()
    step = next(item for item in receipt["steps"] if item["kind"] == "shared-1")
    assert step["state"] == "succeeded" and step["exit_code"] is None
    assert step["reuse"] == {"name": "site", "key": _key(), "outcome": "reused"}
    assert any(f"reused site (key {_key()[:16]})" in line for line in said)


def test_a_miss_runs_the_command_and_says_built(
    project: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "dev-cache" / "outputs"
    stored = tmp_path / "published"
    stored.mkdir()
    (stored / "app.wasm").write_text("old\n")
    outputs.store(root, "site", _key("v0\n"), stored, {})  # another content
    monkeypatch.setenv(outputs.OUTPUTS_ENV, str(root))
    cache = tmp_path / "cache"
    receipt, runner, said = _build(_spec(project, cache), tmp_path / "out")
    assert len(runner.argv) == 3  # the shared command ran
    assert sum("/runs" in argv[-1] for argv in runner.argv) == 1
    assert (cache / "target" / "shared" / "site" / "app.wasm").read_text() == "v1\n"
    step = next(item for item in receipt["steps"] if item["kind"] == "shared-1")
    assert step["state"] == "succeeded" and step["exit_code"] == 0
    assert step["reuse"] == {"name": "site", "key": _key(), "outcome": "built"}
    assert any(
        f"built site (no stored output for key {_key()[:16]})" in line for line in said
    )
    # Without a development cache at all (an in-cluster build): built too.
    monkeypatch.delenv(outputs.OUTPUTS_ENV)
    receipt, runner, _ = _build(_spec(project, cache), tmp_path / "out2")
    assert len(runner.argv) == 3
    step = next(item for item in receipt["steps"] if item["kind"] == "shared-1")
    assert step["reuse"]["outcome"] == "built"


def test_the_builder_container_mounts_the_dev_cache_read_only() -> None:
    from piceli.infra.builder_serve import docker_container

    calls: list[list[str]] = []

    class Cli:
        def argv(self, *args: str) -> list[str]:
            calls.append(list(args))
            return ["true"]

    docker_container(Cli(), "builder:1")(
        ["build"], {}, Path("/tmp/out"), lambda _line: None
    )
    (argv,) = calls
    assert "piceli-dev-cache:/dev-cache:ro" in argv
    assert f"{outputs.OUTPUTS_ENV}=/dev-cache/outputs" in argv


# ------------------------------------------------------------------ 0.105.0


def _lib_spec(project: Path, cache: Path, **reuse: Any) -> HostBuildSpec:
    """The project with a second context ``lib`` (``util.txt``)."""
    lib = project.parent / "lib"
    lib.mkdir(exist_ok=True)
    if not (lib / "util.txt").exists():
        (lib / "util.txt").write_text("util 1\n")
    value = tomllib.loads(project.read_text())
    value["context"]["lib"] = {"path": "lib", "include": ["*.txt"]}
    value["build"]["shared_commands"][0] = {
        "run": value["build"]["shared_commands"][0],
        **REUSE,
        "reads_context": "src",
        **reuse,
    }
    spec = HostBuildSpec.from_dict(value, project.parent)
    return spec.for_node(FACTS_16K).with_cache_dir(cache)


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def _store_dir(tmp_path: Path, key: str, text: str = "from the dev run\n") -> Path:
    root = tmp_path / "dev-cache" / "outputs"
    stored = tmp_path / "published"
    stored.mkdir(exist_ok=True)
    (stored / "app.wasm").write_text(text)
    outputs.store(root, "site", key, stored, {"run": "r1"})
    return root


def test_reads_may_name_another_context(
    project: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``reads = ["CONTEXT:PATH"]``: every path of every context is in the key,
    the same one the run computes with ``--reads SOURCE:PATH``."""
    digest = outputs.reads_digest(
        [("main.txt", _sha("v1\n"), False)]
        + outputs.prefixed([("util.txt", _sha("util 1\n"), False)], "lib")
    )
    both = outputs.key("site", digest, REUSE["reuse_command"], "wasm")
    monkeypatch.setenv(outputs.OUTPUTS_ENV, str(_store_dir(tmp_path, both)))
    cache = tmp_path / "cache"
    spec = _lib_spec(project, cache, reads=["main.txt", "lib:util.txt"])
    assert spec.shared_command_reuse[0].reads == ("lib:util.txt", "main.txt")  # type: ignore[union-attr]
    receipt, runner, _ = _build(spec, tmp_path / "out")
    step = next(item for item in receipt["steps"] if item["kind"] == "shared-1")
    assert step["reuse"]["outcome"] == "reused" and step["reuse"]["key"] == both
    # The default context's own name in front is the bare path.
    same = _lib_spec(project, cache, reads=["src:main.txt", "lib:util.txt"])
    assert same.shared_command_reuse[0].reads == ("lib:util.txt", "main.txt")  # type: ignore[union-attr]
    # Every path counts: a file of the other context changes the key.
    (project.parent / "lib" / "util.txt").write_text("util changed\n")
    receipt, _, _ = _build(
        _lib_spec(project, cache, reads=["main.txt", "lib:util.txt"]),
        tmp_path / "out2",
    )
    step = next(item for item in receipt["steps"] if item["kind"] == "shared-1")
    assert step["reuse"]["outcome"] == "built" and step["reuse"]["key"] != both


def test_an_unknown_context_in_reads_is_refused_when_the_spec_is_read(
    project: Path, tmp_path: Path
) -> None:
    with pytest.raises(BuildSpecError, match="no context named 'web'") as error:
        _lib_spec(project, tmp_path / "cache", reads=["main.txt", "web:app"])
    assert error.value.code == "reuse-reads-unknown"
    from piceli.errors import ERRORS

    assert "reuse-reads-unknown" in ERRORS
    # A malformed one is the spec's ordinary refusal.
    assert "relative path" in refused(document(reads=["lib:../up"]))


def test_the_runs_env_and_a_declared_toolchain_are_in_the_key(
    project: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cache = tmp_path / "cache"
    digest = outputs.reads_digest([("main.txt", _sha("v1\n"), False)])
    env = {"CARGO_INCREMENTAL": "0"}
    with_env = outputs.key("site", digest, REUSE["reuse_command"], "wasm", env)
    assert with_env != _key()
    monkeypatch.setenv(outputs.OUTPUTS_ENV, str(_store_dir(tmp_path, with_env)))
    spec = _spec(project, cache, reuse_env=env)
    receipt, _, _ = _build(spec, tmp_path / "out")
    step = next(item for item in receipt["steps"] if item["kind"] == "shared-1")
    assert step["reuse"] == {"name": "site", "key": with_env, "outcome": "reused"}
    # The plan hash covers it; without env nothing is added to the entry.
    assert spec.plan().plan_hash != _spec(project, cache).plan().plan_hash
    assert "reuse_env" not in _spec(project, cache).to_dict()["shared_commands"][0]
    # The toolchain version: a declared tool's output, in the key.
    version = outputs.toolchain_digest(b"rustc 1.91.0\n")
    with_tool = outputs.key(
        "site", digest, REUSE["reuse_command"], "wasm", None, version
    )
    monkeypatch.setenv(outputs.OUTPUTS_ENV, str(_store_dir(tmp_path, with_tool)))
    probe = ["sh", "-c", "echo rustc 1.91.0"]
    receipt, _, said = _build(
        _spec(project, cache, reuse_toolchain=probe), tmp_path / "o2"
    )
    step = next(item for item in receipt["steps"] if item["kind"] == "shared-1")
    assert step["reuse"]["key"] == with_tool and step["reuse"]["outcome"] == "reused"
    assert not any("toolchain version not read" in line for line in said)


def test_a_toolchain_that_cannot_be_read_is_said_and_left_out(
    project: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(outputs.OUTPUTS_ENV, str(_store_dir(tmp_path, _key())))
    cache = tmp_path / "cache"
    # `rustc` is not a declared tool of this build: it is never run.
    spec = _spec(project, cache, reuse_toolchain=["rustc", "--version"])
    receipt, _, said = _build(spec, tmp_path / "out")
    step = next(item for item in receipt["steps"] if item["kind"] == "shared-1")
    assert step["reuse"] == {"name": "site", "key": _key(), "outcome": "reused"}
    assert any(
        "toolchain version not read (rustc)" in line and "reuse_command" in line
        for line in said
    )
    # A probe that fails reads nothing either.
    failing = ["sh", "-c", "exit 3"]
    _, _, said = _build(_spec(project, cache, reuse_toolchain=failing), tmp_path / "o2")
    assert any("toolchain version not read (sh)" in line for line in said)


def test_a_reused_directory_replaces_the_target_whole(
    project: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(outputs.OUTPUTS_ENV, str(_store_dir(tmp_path, _key())))
    cache = tmp_path / "cache"
    old = cache / "target" / "shared" / "site"
    old.mkdir(parents=True)
    (old / "from-an-earlier-build.txt").write_text("stale\n")
    receipt, _, _ = _build(_spec(project, cache), tmp_path / "out")
    step = next(item for item in receipt["steps"] if item["kind"] == "shared-1")
    assert step["reuse"]["outcome"] == "reused"
    assert (old / "app.wasm").read_text() == "from the dev run\n"
    assert not (old / "from-an-earlier-build.txt").exists()
