"""0.100.0: ``[output] symbols``: parsing, the plan, and a build's symbol files."""

from __future__ import annotations

import time
from pathlib import Path
from typing import Any

import pytest

from piceli.artifacts.build_spec import BuildSpecError
from piceli.artifacts.host_build import HostBuildGrant, HostBuildSpec
from piceli.artifacts.host_execution import MOVE_SYMBOLS_ENV
from piceli.artifacts.symbol_store import SymbolStore
from piceli.infra.builder_serve import BuilderServe
from tests.unit.host_build_support import FACTS_AMD64
from tests.unit.symbols_support import elf, hex_id
from tests.unit.test_host_build import Recorder
from tests.unit.test_host_build_files import project as files_project

SPEC = """
revision = "piceli.host-build.v1"
name = "tools"

[build]
tools = ["sh"]
commands = [
  ["sh", "-c", "d=\\"$CARGO_TARGET_DIR/debug-files/{arch}\\" && mkdir -p \\"$d\\" && cp src/app.debug \\"$d/app.debug\\" && echo notes > \\"$d/readme.txt\\""],
]

[context.src]
path = "src"
include = ["*.txt", "*.debug"]

[output]
symbols = "SYMBOLS"
"""
ID = hex_id(9)


def project(root: Path, symbols: str = "debug-files/{arch}") -> Path:
    (root / "src").mkdir(parents=True)
    (root / "src" / "main.txt").write_text("v1\n")
    (root / "src" / "app.debug").write_bytes(elf(bytes.fromhex(ID)))
    path = root / "host-build.toml"
    path.write_text(SPEC.replace("SYMBOLS", symbols))
    return path


def planned(path: Path, cache: Path) -> Any:
    return HostBuildSpec.from_toml(path).for_node(FACTS_AMD64).with_cache_dir(cache)


def test_symbols_alone_is_a_valid_output_and_is_substituted_in_the_plan(
    tmp_path: Path,
) -> None:
    spec = planned(project(tmp_path / "p"), tmp_path / "cache")
    assert spec.symbols == "debug-files/{arch}"
    plan = spec.plan()
    assert plan.symbols == "debug-files/amd64"
    assert plan.preview()["symbols"] == "debug-files/amd64"
    assert spec.to_dict()["symbols"] == "debug-files/{arch}"


def test_the_target_dir_variable_in_front_is_the_same_path(tmp_path: Path) -> None:
    plain = planned(project(tmp_path / "a"), tmp_path / "cache")
    for number, prefix in enumerate(("$CARGO_TARGET_DIR/", "${CARGO_TARGET_DIR}/")):
        other = planned(
            project(tmp_path / f"p{number}", prefix + "debug-files/{arch}"),
            tmp_path / "cache",
        )
        assert other.symbols == "debug-files/{arch}"
        assert other.plan().symbols == plain.plan().symbols


def test_declaring_symbols_changes_the_digests_only_of_that_spec(
    tmp_path: Path,
) -> None:
    one = planned(project(tmp_path / "a"), tmp_path / "cache")
    two = planned(project(tmp_path / "b", "other/{arch}"), tmp_path / "cache")
    assert one.spec_sha256 != two.spec_sha256
    assert one.plan().plan_hash != two.plan().plan_hash
    plain = HostBuildSpec.from_toml(files_project(tmp_path / "f"))
    assert "symbols" not in plain.to_dict()


@pytest.mark.parametrize(
    "value",
    [
        "/etc",  # absolute
        "../outside",
        "a/../b",
        "$HOME/debug",  # only $CARGO_TARGET_DIR is known
        "$CARGO_TARGET_DIR",  # no path after it
        "debug/{nope}",
        "",
        "a b",
    ],
)
def test_a_bad_symbols_path_is_refused(tmp_path: Path, value: str) -> None:
    path = project(tmp_path / "p", value)
    with pytest.raises(BuildSpecError) as error:
        HostBuildSpec.from_toml(path)
    assert error.value.code == "invalid-spec"


def test_symbols_must_be_a_string(tmp_path: Path) -> None:
    path = project(tmp_path / "p")
    text = path.read_text().replace('symbols = "debug-files/{arch}"', "symbols = 3")
    path.write_text(text)
    with pytest.raises(BuildSpecError):
        HostBuildSpec.from_toml(path)


def build(spec: HostBuildSpec, out: Path) -> dict[str, Any]:
    grant = HostBuildGrant(spec.plan().plan_hash, time.time() + 600)
    return spec.run(grant, out, runner=Recorder()).to_dict()


def test_a_build_copies_the_elf_files_with_a_build_id(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(MOVE_SYMBOLS_ENV, "1")  # a builder that keeps them
    spec = planned(project(tmp_path / "p"), tmp_path / "cache")
    out = tmp_path / "out"
    receipt = build(spec, out)
    found = receipt["outputs"]["symbols"]
    assert found["dir"] == "symbols"
    assert list(found["ids"]) == [ID]
    assert found["skipped"] == 1  # readme.txt
    assert (out / "symbols" / f"{ID}.debug").read_bytes() == elf(bytes.fromhex(ID))
    assert sorted(path.name for path in (out / "symbols").iterdir()) == [f"{ID}.debug"]
    assert any(step["kind"] == "symbols" for step in receipt["steps"])
    # 0.101.0: the copied file is moved out of the declared folder (only for
    # a builder that keeps it, 0.101.1); the text file stays.
    assert found["removed"] == 1
    declared = tmp_path / "cache" / "target"
    assert not list(declared.rglob("app.debug"))
    assert list(declared.rglob("readme.txt"))


def test_a_missing_symbols_directory_fails_the_build(tmp_path: Path) -> None:
    path = project(tmp_path / "p", "no-such-dir")
    spec = planned(path, tmp_path / "cache")
    with pytest.raises(BuildSpecError) as error:
        build(spec, tmp_path / "out")
    assert error.value.code == "host-output-missing"


def test_the_builder_keeps_the_symbols_of_a_build_and_prunes_the_old(
    tmp_path: Path,
) -> None:
    said: list[str] = []
    store = SymbolStore(tmp_path / "state" / "symbols", keep=1)
    worker = BuilderServe(
        host="build-1",
        image="example.org/builder:1",
        channel=None,
        container=lambda *_args: 0,
        push=None,
        index=None,
        root=tmp_path / "state",
        say=said.append,
        symbols=store,
    )
    out = tmp_path / "out"
    for seed in (1, 2):
        folder = out / "linux-amd64" / "tools" / "symbols"
        folder.mkdir(parents=True, exist_ok=True)
        body = elf(bytes.fromhex(hex_id(seed)))
        (folder / f"{hex_id(seed)}.debug").write_bytes(body)
        worker._keep_symbols({"id": f"b-{seed}"}, out)
        for path in folder.iterdir():
            path.unlink()
    assert list(store.entries()) == [hex_id(2)]  # keep=1: the older one is pruned
    assert store.entries()[hex_id(2)]["refs"] == ["build:b-2"]
    assert any("symbols kept: 1 new" in line for line in said)


def test_without_a_store_the_builder_keeps_nothing(tmp_path: Path) -> None:
    worker = BuilderServe(
        host="build-1",
        image="example.org/builder:1",
        channel=None,
        container=lambda *_args: 0,
        push=None,
        index=None,
        root=tmp_path / "state",
    )
    folder = tmp_path / "out" / "linux-amd64" / "tools" / "symbols"
    folder.mkdir(parents=True)
    (folder / f"{ID}.debug").write_bytes(elf(bytes.fromhex(ID)))
    worker._keep_symbols({"id": "b-1"}, tmp_path / "out")
    assert not (tmp_path / "state").exists()


def test_a_build_for_no_builder_store_leaves_the_declared_folder(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """0.101.1: without a builder that keeps symbols (no MOVE_SYMBOLS_ENV) the
    build output is their only other copy, so the folder keeps its files."""
    monkeypatch.delenv(MOVE_SYMBOLS_ENV, raising=False)
    spec = planned(project(tmp_path / "p"), tmp_path / "cache")
    found = build(spec, tmp_path / "out")["outputs"]["symbols"]
    assert list(found["ids"]) == [ID] and found["removed"] == 0
    assert list((tmp_path / "cache" / "target").rglob("app.debug"))


def test_the_builder_container_moves_symbols_only_with_a_store() -> None:
    from piceli.infra.builder_serve import docker_container

    calls: list[list[str]] = []

    class Cli:
        def argv(self, *args: str) -> list[str]:
            calls.append(list(args))
            return ["true"]

    for move in (False, True):
        docker_container(Cli(), "builder:1", move_symbols=move)(
            ["build"], {}, Path("/tmp/out"), lambda _line: None
        )
    assert f"{MOVE_SYMBOLS_ENV}=1" not in calls[0]
    assert f"{MOVE_SYMBOLS_ENV}=1" in calls[1]
