"""Trimming old build units inside a cargo target (0.121.0)."""

from __future__ import annotations

import fcntl
import os
import shutil
import subprocess
import time
from collections.abc import Callable
from pathlib import Path

import pytest

from piceli.artifacts import cache_budget, cargo_trim
from piceli.artifacts.cargo_trim import CARGO_LOCKS, profiles, trim
from piceli.dev import pod

HOUR = 3600.0


def always(_freed: int) -> bool:
    return True


def _unit(profile: Path, name: str, digest: str, age: float, read: float = 0) -> None:
    """One unit written ``age`` hours ago and read again ``read`` hours ago."""
    now = time.time()
    lib = name.replace("-", "_")
    profile.mkdir(parents=True, exist_ok=True)
    (profile / CARGO_LOCKS[0]).touch()
    paths = [
        profile / ".fingerprint" / f"{name}-{digest}" / f"lib-{lib}",
        profile / "deps" / f"lib{lib}-{digest}.rlib",
        profile / "deps" / f"{lib}-{digest}.d",
        profile / "build" / f"{name}-{digest}" / "out" / "gen.rs",
    ]
    for path in paths:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"x" * 8192)
        written = now - age * HOUR
        os.utime(path, (now - read * HOUR if read else written, written))
        for folder in list(path.parents)[: len(path.relative_to(profile).parts) - 1]:
            os.utime(folder, (written, written))


def _left(profile: Path) -> set[str]:
    return {item.name for item in (profile / ".fingerprint").iterdir()}


def test_the_oldest_units_go_first_and_only_as_many_as_needed(tmp_path: Path) -> None:
    arm = tmp_path / "arm64" / "aarch64-unknown-linux-gnu" / "release"
    amd = tmp_path / "amd64" / "release"
    _unit(arm, "my-app", "a" * 16, age=90)
    _unit(amd, "my-app", "b" * 16, age=80)
    _unit(arm, "my-app", "c" * 16, age=70)
    (arm / "my-app").write_text("the program")
    targets = [tmp_path / "arm64", tmp_path / "amd64"]
    assert profiles(targets[0]) == [arm] and profiles(targets[1]) == [amd]
    report = trim(targets, lambda freed: freed < 40_000)
    assert report["units"] == 2 and report["busy"] == []
    assert all(report["freed"][target] >= 4 * 8192 for target in targets)
    assert _left(arm) == {f"my-app-{'c' * 16}"} and _left(amd) == set()
    # The whole unit went, and nothing else.
    assert not [p for p in arm.rglob("*") if "a" * 16 in p.name]
    assert (arm / "deps" / f"libmy_app-{'c' * 16}.rlib").exists()
    assert (arm / "my-app").read_text() == "the program"


def test_a_unit_still_read_outlives_newer_ones_and_recent_ones_stay(
    tmp_path: Path,
) -> None:
    release = tmp_path / "t" / "release"
    _unit(release, "serde", "a" * 16, age=900, read=30)  # a dependency in use
    _unit(release, "app", "b" * 16, age=20)  # yesterday's build of the app
    _unit(release, "app", "c" * 16, age=0.5)  # the build before this one
    assert trim([tmp_path / "t"], lambda freed: freed == 0)["units"] == 1
    assert _left(release) == {f"serde-{'a' * 16}", f"app-{'c' * 16}"}
    assert trim([tmp_path / "t"], always)["units"] == 1
    assert _left(release) == {f"app-{'c' * 16}"}


def test_the_layout_of_cargo_1_100_is_trimmed_too(tmp_path: Path) -> None:
    """``build/<name>/<hash>`` holds a unit's fingerprint and output."""
    release = tmp_path / "t" / "release"
    now = time.time()
    release.mkdir(parents=True)
    (release / CARGO_LOCKS[0]).touch()
    for digest, age, read in (("a", 90, 0), ("b", 80, 2), ("c", 20, 0)):
        unit = release / "build" / "app" / (digest * 16)
        for path in (unit / "fingerprint" / "bin-app", unit / "out" / "app"):
            path.parent.mkdir(parents=True)
            path.write_bytes(b"x" * 8192)
            os.utime(path, (now - (read or age) * HOUR, now - age * HOUR))
        for folder in (unit, unit / "fingerprint", unit / "out"):
            os.utime(folder, (now - age * HOUR, now - age * HOUR))
    left = release / "build" / "app"
    for gone in ("a", "c", "b"):  # "b" is old, but was read two hours ago
        report = trim([tmp_path / "t"], lambda freed: freed == 0)
        assert report["units"] == 1 and report["freed"][tmp_path / "t"] == 2 * 8192
        assert gone * 16 not in {item.name for item in left.iterdir()}


def _nested(profile: Path, name: str, digest: str, age: float) -> None:
    """One unit in the layout of cargo 1.100, written ``age`` hours ago."""
    unit = profile / "build" / name / digest
    written = time.time() - age * HOUR
    for path in (unit / "fingerprint" / "lib", unit / "out" / "lib.rlib"):
        path.parent.mkdir(parents=True)
        path.write_bytes(b"x" * 8192)
        os.utime(path, (written, written))
    for folder in (unit, unit / "fingerprint", unit / "out"):
        os.utime(folder, (written, written))
    (profile / CARGO_LOCKS[0]).touch()


def test_an_older_cargos_output_goes_without_waiting_for_the_disk(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cache = tmp_path / "cache"
    moved = cache / "target" / "amd64-4096" / "x86_64-unknown-linux-gnu" / "release"
    both = cache / "target" / "shared" / "release"
    old = cache / "target" / "arm64-16384" / "release"
    _nested(moved, "app", "d" * 16, age=400)
    _unit(moved, "app", "a" * 16, age=400)
    _nested(both, "app", "d" * 16, age=2)  # built with two toolchains
    _unit(both, "app", "a" * 16, age=400, read=3)
    _unit(old, "app", "a" * 16, age=400)  # only the older cargo builds here
    monkeypatch.setattr(pod, "filesystem", lambda _path: (900, 1000))
    said: list[str] = []
    env = cache_budget.container_env(None)
    assert cache_budget.from_environment(cache, env, say=said.append) is None
    assert said == [
        "[build] cache: removed 1 unit(s) of an older cargo's layout (0.0 GiB)"
    ]
    assert _left(moved) == set() and (moved / "build/app" / ("d" * 16)).is_dir()
    assert _left(both) == _left(old) == {f"app-{'a' * 16}"}


def test_every_target_of_the_cache_is_trimmed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cache = tmp_path / "cache"
    found = [
        cache / "target" / path
        for path in (
            "amd64-4096/x86_64-unknown-linux-gnu/release",
            "arm64-16384/aarch64-unknown-linux-musl/release",
            "arm64-16384/release",
            "shared/release",
            "shared/wasm32-unknown-unknown/wasm-release",
        )
    ]
    for age, profile in enumerate(found, start=50):
        _nested(profile, "app", "a" * 16, age=age)
        _nested(profile, "app", "b" * 16, age=0.1)
    monkeypatch.setattr(
        pod,
        "filesystem",
        lambda _path: (900 if not list(cache.rglob("a" * 16)) else 100, 1000),
    )
    report = cache_budget.from_environment(cache, cache_budget.container_env(None))
    assert report is not None and report["trimmed_units"] == len(found)
    assert report["evicted"] == [] and len(list(cache.rglob("b" * 16))) == len(found)


@pytest.mark.parametrize("name", CARGO_LOCKS)
def test_a_profile_cargo_works_in_is_left_until_it_is_free(
    tmp_path: Path, name: str
) -> None:
    release = tmp_path / "t" / "release"
    _unit(release, "app", "a" * 16, age=90)
    with (release / name).open("a") as cargo:
        fcntl.flock(cargo, fcntl.LOCK_EX)
        report = trim([tmp_path / "t"], always, wait=0)
        assert report["units"] == 0 and report["busy"] == [str(release)]
        assert _left(release) == {f"app-{'a' * 16}"}
    assert trim([tmp_path / "t"], always, wait=0)["units"] == 1


def test_a_target_every_build_uses_is_trimmed_not_evicted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cache = tmp_path / "cache"
    target = cache / "target" / "arm64-16384"
    release = target / "aarch64-unknown-linux-gnu" / "release"
    _unit(release, "app", "a" * 16, age=90)
    _unit(release, "app", "b" * 16, age=0.1)
    old = release / "deps" / f"libapp-{'a' * 16}.rlib"
    monkeypatch.setattr(
        pod, "filesystem", lambda _path: (50 if old.exists() else 200, 1000)
    )
    said: list[str] = []
    with cache_budget.in_use(cache, [target]):  # another build runs
        report = cache_budget.from_environment(
            cache, cache_budget.container_env(None), say=said.append
        )
    assert report is not None and report["evicted"] == []
    assert report["trimmed_units"] == 1 and report["trimmed_bytes"] >= 4 * 8192
    assert _left(release) == {f"app-{'b' * 16}"}
    assert said == ["[build] cache trimmed: 1 old cargo unit(s) (0.0 GiB)"]


@pytest.mark.parametrize(("free", "waits"), [(100, False), (40, True)])
def test_a_build_waits_for_a_busy_target_only_on_a_critical_disk(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, free: int, waits: bool
) -> None:
    cache = tmp_path / "cache"
    (cache / "target" / "amd64-4096").mkdir(parents=True)
    cache_budget.mark_used(cache, [cache / "target" / "amd64-4096"])
    monkeypatch.setattr(pod, "filesystem", lambda _path: (free, 1000))
    seen: list[float] = []

    def spy(targets: list[Path], _needed: object, *, wait: float) -> dict[str, object]:
        seen.append(wait)
        return {"units": 0, "freed": dict.fromkeys(targets, 0), "busy": []}

    monkeypatch.setattr(cargo_trim, "trim", spy)
    for budget in (cache_budget.UNLIMITED, 1 << 40):
        cache_budget.enforce(cache, budget, min_free_ratio=0.15)
    assert [wait > 0 for wait in seen] == [waits, waits]


# ------------------------------------------------------------- the real cargo


@pytest.fixture
def cargo(tmp_path: Path) -> Callable[..., subprocess.Popen[str]]:
    if shutil.which("cargo") is None:
        pytest.skip("cargo is not installed")
    dep, app = tmp_path / "dep", tmp_path / "app"
    for root, name, extra in (
        (dep, "dep", ""),
        (app, "app", '[dependencies]\ndep = { path = "../dep" }\n'),
    ):
        (root / "src").mkdir(parents=True)
        (root / "Cargo.toml").write_text(
            f'[package]\nname = "{name}"\nversion = "0.1.0"\nedition = "2021"\n{extra}'
        )
    (dep / "src/lib.rs").write_text("pub fn f() -> u32 { 1 }\n")
    (app / "src/main.rs").write_text('fn main() { println!("{}", dep::f()) }\n')

    def run() -> subprocess.Popen[str]:
        return subprocess.Popen(
            ["cargo", "build", "--release", "--offline", "--target-dir",
             str(tmp_path / "target")],
            cwd=app, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
        )  # fmt: skip

    return run


def test_cargo_rebuilds_what_a_trim_removed(
    tmp_path: Path, cargo: Callable[..., subprocess.Popen[str]]
) -> None:
    target = tmp_path / "target"
    first = cargo()
    out, _ = first.communicate()
    assert first.returncode == 0, out
    report = trim([target], always, min_idle=-1)
    assert report["units"] == 2 and report["busy"] == []
    program = target / "release" / "app"
    assert subprocess.check_output([program], text=True) == "1\n"
    second = cargo()
    out, _ = second.communicate()
    assert second.returncode == 0 and "Compiling dep" in out, out
    assert subprocess.check_output([program], text=True) == "1\n"


def test_a_running_cargo_holds_its_profile(
    tmp_path: Path, cargo: Callable[..., subprocess.Popen[str]]
) -> None:
    started, go = tmp_path / "started", tmp_path / "go"
    (tmp_path / "app/build.rs").write_text(
        f'fn main() {{ std::fs::write("{started}", "").unwrap(); '
        f'while !std::path::Path::new("{go}").exists() '
        "{ std::thread::sleep(std::time::Duration::from_millis(20)); } }"
    )
    running = cargo()
    try:
        limit = time.monotonic() + 60
        while not started.exists() and time.monotonic() < limit:
            time.sleep(0.05)
        assert started.exists()
        report = trim([tmp_path / "target"], always, min_idle=-1, wait=0)
        assert report["units"] == 0 and report["busy"]
    finally:
        go.touch()
        out, _ = running.communicate()
    assert running.returncode == 0, out
