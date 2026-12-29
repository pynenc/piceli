"""0.128.0: the same Rust source gives the same bytes on every build route
(:mod:`piceli.dev.rust_paths`)."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from piceli.dev import rust_paths

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="POSIX shell")

#: A crate whose panic message names a generated file.
CRATE = {
    "Cargo.toml": '[package]\nname = "shop"\nversion = "0.1.0"\nedition = "2021"\n',
    "Cargo.lock": 'version = 3\n\n[[package]]\nname = "shop"\nversion = "0.1.0"\n',
    "build.rs": """fn main() {
    let out = std::env::var("OUT_DIR").unwrap();
    let code = "pub fn pick(v: &[u32], i: usize) -> u32 { v[i] }";
    std::fs::write(format!("{out}/generated.rs"), code).unwrap();
}
""",
    "src/main.rs": """include!(concat!(env!("OUT_DIR"), "/generated.rs"));
fn main() {
    println!("{}", pick(&[1, 2], std::env::args().count()));
}
""",
}


def write_crate(folder: Path) -> Path:
    for name, text in CRATE.items():
        (folder / name).parent.mkdir(parents=True, exist_ok=True)
        (folder / name).write_text(text)
    return folder


def _rustc(env: dict[str, str], *arguments: str) -> list[str]:
    """What the wrapper in ``env`` runs for ``arguments``, one per item."""
    done = subprocess.run(
        [env["RUSTC_WRAPPER"], *arguments],
        env={"PATH": os.defpath, **env},
        capture_output=True,
        text=True,
        check=True,
    )
    return done.stdout.splitlines()


@pytest.fixture
def show(tmp_path: Path) -> str:
    """A program that prints its name and arguments, one per line."""
    path = tmp_path / "bin" / "show"
    path.parent.mkdir()
    path.write_text('#!/bin/sh\nprintf "%s\\n" "${0##*/}" "$@"\n')
    path.chmod(0o755)
    return str(path)


def test_the_wrapper_adds_the_names_before_rustcs_own_arguments(
    tmp_path: Path, show: str
) -> None:
    env = {"CARGO_HOME": "/c/my home", "CARGO_TARGET_DIR": "/t"}
    assert rust_paths.select(env, tmp_path / "cache", [tmp_path])
    names = [
        "--remap-path-prefix=/c/my home=/cargo/home",
        "--remap-path-prefix=/t=/cargo/target",
    ]
    assert _rustc(env, show, "--cfg", "a b", "x") == [
        "show",
        *names,
        "--cfg",
        "a b",
        "x",
    ]
    # `cargo clippy` runs `clippy-driver rustc ...`; long commands use a file.
    assert _rustc(env, show, "rustc", "-vV") == ["show", "rustc", *names, "-vV"]
    assert _rustc(env, show, "@args") == ["show", *names, "@args"]


def test_without_the_variables_cargos_default_home_is_named(
    tmp_path: Path, show: str
) -> None:
    env = {"HOME": "/home/me"}
    rust_paths.select(env, tmp_path / "cache", [])
    expected = "--remap-path-prefix=/home/me/.cargo=/cargo/home"
    assert _rustc(env, show, "-vV") == ["show", expected, "-vV"]


def test_every_variable_reaches_rustc(tmp_path: Path) -> None:
    """0.146.1: dash, often /bin/sh, drops a name that is no shell name."""
    show = tmp_path / "show"
    show.write_text(
        f"#!{sys.executable}\nimport json, os\nprint(json.dumps(dict(os.environ)))\n"
    )
    show.chmod(0o755)
    startup = tmp_path / "startup"
    startup.write_text("echo from a startup file\n")
    given = {
        "CARGO_HOME": "/c",
        "CARGO_BIN_EXE_my-tool": "/t/debug/my-tool",
        "CARGO_PKG_DESCRIPTION": "two words\nand a line ",
        "BASH_ENV": str(startup),
        "ENV": str(startup),
    }
    env = dict(given)
    rust_paths.select(env, tmp_path / "cache", [])
    [line] = _rustc(env, str(show), "-vV")
    seen = json.loads(line)
    assert {name: seen.get(name) for name in given} == given


def test_a_machine_without_bash_uses_sh(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The two texts have their own paths: machines may share the cache."""
    monkeypatch.setattr(os, "access", lambda path, mode: True)
    with_bash = rust_paths.script()
    monkeypatch.setattr(os, "access", lambda path, mode: path != "/bin/bash")
    without = rust_paths.script()
    assert with_bash.splitlines()[0] == "#!/bin/bash --posix"
    assert without.splitlines()[0] == "#!/bin/sh"
    assert with_bash.splitlines()[1:] == without.splitlines()[1:]


def test_a_projects_own_wrapper_still_runs(tmp_path: Path, show: str) -> None:
    cache, project = tmp_path / "cache", tmp_path / "project"
    (project / ".cargo").mkdir(parents=True)
    config = project / ".cargo" / "config.toml"

    def inner(env: dict[str, str]) -> str | None:
        assert rust_paths.select(env, cache, [project / "crates"])
        return env.get(rust_paths.INNER_ENV)

    env = {"RUSTC_WRAPPER": show, "CARGO_HOME": "/c"}
    assert inner(env) == show
    name = "--remap-path-prefix=/c=/cargo/home"
    assert _rustc(env, "rustc", "-V") == ["show", "rustc", name, "-V"]
    assert inner(dict(env)) == show  # a build inside a build: not itself
    assert inner({"CARGO_BUILD_RUSTC_WRAPPER": "sccache"}) == "sccache"
    config.write_text('[build]\nrustc-wrapper = "sccache"\n')
    assert inner({}) == "sccache"
    config.write_text("build.rustc-wrapper = 'tools/wrap'\n")
    assert inner({}) == str(project / "tools" / "wrap")
    config.write_text('# rustc-wrapper = "a"\n[build]\nrustc-workspace-wrapper = "b"\n')
    assert inner({}) is None
    (tmp_path / "home").mkdir()
    (tmp_path / "home" / "config.toml").write_text('[build]\nrustc-wrapper = "c"\n')
    assert inner({"CARGO_HOME": str(tmp_path / "home")}) == "c"


def test_an_empty_wrapper_turns_it_off(tmp_path: Path) -> None:
    env = {"RUSTC_WRAPPER": ""}
    assert not rust_paths.select(env, tmp_path / "cache", [tmp_path])
    assert env == {"RUSTC_WRAPPER": ""}
    assert not (tmp_path / "cache").exists()


def test_a_target_from_before_is_compiled_once_more(tmp_path: Path) -> None:
    target = tmp_path / "target"
    said: list[str] = []
    old = [
        target / "release" / ".fingerprint" / "shop-1",
        target / "wasm32-unknown-unknown" / "release" / ".fingerprint" / "shop-1",
        target / "release" / "build" / "shop" / "0f" / "fingerprint",  # cargo 1.100
    ]
    kept = target / "release" / "build" / "shop" / "0f" / "out"
    for path in (*old, kept):
        path.mkdir(parents=True)
    assert rust_paths.refresh(target, fixed=True, say=said.append)
    assert not any(path.exists() for path in old) and kept.is_dir()
    assert len(said) == 1 and "once more" in said[0]
    old[0].mkdir(parents=True)
    assert not rust_paths.refresh(target, fixed=True, say=said.append)
    assert old[0].is_dir() and len(said) == 1
    # Built without the fixed names since: compiled once more after that.
    assert not rust_paths.refresh(target, fixed=False, say=said.append)
    assert old[0].is_dir()
    assert rust_paths.refresh(target, fixed=True, say=said.append)
    assert not old[0].exists()


def test_builds_that_start_at_once_share_one_wrapper(tmp_path: Path) -> None:
    start = threading.Barrier(8)

    def one(_: int) -> Path:
        start.wait()
        return rust_paths.install(tmp_path)

    with ThreadPoolExecutor(8) as pool:
        [path] = set(pool.map(one, range(8)))
    assert os.access(path, os.X_OK) and path.read_text() == rust_paths.script()
    assert list(path.parent.iterdir()) == [path]  # nothing left behind


def test_a_new_target_says_nothing(tmp_path: Path) -> None:
    said: list[str] = []
    assert not rust_paths.refresh(tmp_path / "t", fixed=True, say=said.append)
    assert said == []


def test_output_names_the_real_folders() -> None:
    home, target = Path("/c/home"), Path("/c/target")
    line = " --> /cargo/home/registry/src/i/a-1.0.0/src/lib.rs:1:2"
    assert rust_paths.real_names(line, home, target) == (
        " --> /c/home/registry/src/i/a-1.0.0/src/lib.rs:1:2"
    )
    line = "at /cargo/target/release/build/a/out/g.rs"
    assert rust_paths.real_names(line, None, target) == (
        "at /c/target/release/build/a/out/g.rs"
    )


@pytest.mark.skipif(shutil.which("cargo") is None, reason="needs cargo")
def test_two_places_give_the_same_bytes(tmp_path: Path) -> None:
    def build(place: str, **extra: str) -> str:
        root = tmp_path / place
        env = {**os.environ, "CARGO_INCREMENTAL": "0", **extra}
        env.pop("RUSTFLAGS", None)
        env["CARGO_TARGET_DIR"] = str(root / "target")
        tree = write_crate(root / "tree")
        rust_paths.select(env, tmp_path / "cache", [tree])
        command = ["cargo", "build", "--release", "--offline", "--locked"]
        subprocess.run(command, cwd=tree, env=env, check=True, capture_output=True)
        program = root / "target" / "release" / "shop"
        return hashlib.sha256(program.read_bytes()).hexdigest()

    assert build("one") == build("another/place")
    assert build("off", RUSTC_WRAPPER="") != build("off/too", RUSTC_WRAPPER="")
