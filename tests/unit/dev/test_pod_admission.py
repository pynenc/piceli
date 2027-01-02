"""0.131.0: room for a run's build is made before its command starts, or the
run is refused; and a copied lineage compiles the tree's own crates once more.

Everything runs on plain directories; the disk is simulated: what the cache
holds is what is used of it.
"""

from __future__ import annotations

import os
import shutil
import sys
import threading
import time
from pathlib import Path
from typing import Any

import pytest

from piceli.dev import pod
from tests.unit.dev.test_pod import _archive, _run, _spec

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="POSIX only")

MB = 10**6
DATA = _archive({"app/a.txt": "x"})
COMMAND = ["sh", "-c", 'echo built; touch "$CARGO_TARGET_DIR/ran"']


@pytest.fixture
def disk(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> list[int]:
    """``[total]`` bytes of a disk that holds only the cache; 15% is 1.5 MB."""
    size = [10 * MB]

    def filesystem(_path: Path) -> tuple[int, int]:
        return max(0, size[0] - pod.du(tmp_path / "cache")), size[0]

    monkeypatch.setattr(pod, "filesystem", filesystem)
    return size


def _floor(command: list[str] = COMMAND, **extra: Any) -> dict[str, Any]:
    return _spec(
        DATA,
        command,
        cache_min_free_ratio=0.15,
        cache_growth_slack_bytes=MB // 2,
        **extra,
    )


def _idle(cache: Path, name: str, size: int, used: float, **meta: Any) -> Path:
    path = cache / "lineages" / name
    (path / "target").mkdir(parents=True)
    (path / "target" / "blob").write_bytes(b"1" * size)
    pod._write_meta(path, {"last_used": used, "bytes": size, "runs": 1, **meta})
    return path


def _known(cache: Path, spec: dict[str, Any], kind: str, end: int, **extra: Any) -> str:
    """A run of ``spec``'s command that ended with a lineage of ``end`` bytes."""
    cache.mkdir(parents=True, exist_ok=True)
    name = f"{spec['lineage_key']}/{pod.command_key(spec)}/{kind}"
    record = {"end": end, "grew": end, "complete": True, "alone": True}
    record.update(extra, at=extra.get("at", time.time()))
    pod._write_sizes(cache, {**pod._read_sizes(cache), name: record})
    return name


def test_the_oldest_idle_lineage_goes_before_the_command_starts(
    tmp_path: Path, disk: list[int]
) -> None:
    cache = tmp_path / "cache"
    old = _idle(cache, "other/0", 3 * MB, 1.0)
    recent = _idle(cache, "other/1", 3 * MB, 2.0)
    spec = _floor()
    _known(cache, spec, "new", 4 * MB)
    result, lines = _run(tmp_path, DATA, spec)
    assert result["state"] == "passed", result
    assert not old.exists() and recent.exists()  # only what was needed
    admission = result["cache"]["admission"]
    assert admission["kind"] == "new"
    assert admission["expected_growth_bytes"] == 4 * MB
    assert result["cache"]["evicted"] == ["other/0"]
    made = next(i for i, line in enumerate(lines) if "cache room: evicted 1" in line)
    assert made < lines.index("built")


def test_a_run_without_room_is_refused_before_its_command(
    tmp_path: Path, disk: list[int]
) -> None:
    cache = tmp_path / "cache"
    idle = _idle(cache, "other/0", 3 * MB, 1.0)
    spec = _floor()
    _known(cache, spec, "new", 9 * MB)  # 10 less the 1.5 kept free is not enough
    result, lines = _run(tmp_path, DATA, spec)
    assert result["state"] == "error" and result["reason"] == "dev-cache-no-room"
    assert result["exit_code"] is None and "built" not in lines
    assert "must stay free" in result["message"]
    assert any("run refused before it started" in line for line in lines)
    assert result["admission"]["expected_growth_bytes"] == 9 * MB
    assert idle.exists()  # evicting it would not have been enough
    assert not (cache / "lineages/app-rust/0").exists()  # nothing half made
    assert result["cache"]["trim"]["fs_low"] is False


def test_a_run_the_disk_stopped_is_refused_the_next_time(
    tmp_path: Path, disk: list[int]
) -> None:
    disk[0] = 5 * MB
    grow = 'head -c 4700000 /dev/zero > "$CARGO_TARGET_DIR/blob"; sleep 30'
    spec = _floor(
        ["sh", "-c", grow], cache_watch_seconds=0.05, cache_measure_seconds=0.05
    )
    first, _ = _run(tmp_path, DATA, spec, "w1")  # nothing known: the last guard
    assert first["reason"] == "dev-cache-over-cap"
    assert first["cache"]["stopped_for"] == "filesystem-low"
    began = time.monotonic()
    again, _ = _run(tmp_path, DATA, {**spec, "run": "r2"}, "w2")
    assert again["reason"] == "dev-cache-no-room" and time.monotonic() - began < 10
    # A cleared cache starts unknown again, also with no lineage left.
    cache = tmp_path / "cache"
    pod.clear_cache(cache, crates=["geometry"])
    pod.clear_cache(cache, "other")
    assert len(pod._read_sizes(cache)) == 1
    pod.clear_cache(cache, "app")
    assert pod._read_sizes(cache) == {}


def test_what_running_runs_will_still_write_is_counted(
    tmp_path: Path, disk: list[int]
) -> None:
    cache = tmp_path / "cache"
    spec = _floor()
    _known(cache, spec, "new", 4 * MB)
    # Admitted for 6 MB, 0.1 written so far: 4 more fit once it ended.
    running = _idle(
        cache, "other/0", 100_000, 1.0, taken_at=5.0, expects=6 * MB, run="r7"
    )
    idle = _idle(cache, "other/1", 100_000, 1.0)
    held = pod._try_lock(running)
    assert held is not None
    try:
        shares, lines = _run(tmp_path, DATA, spec, "w1")
        assert shares["state"] == "passed", shares
        admission = shares["cache"]["admission"]
        assert admission["shares_with"] == ["r7"]
        assert admission["running_growth_bytes"] > 5 * MB
        assert idle.exists()  # evicting it would not have made it fit
        (said,) = [line for line in lines if "shares the disk with r7" in line]
        assert "may pause until they end" in said and "10 min" in said
        shutil.rmtree(cache / "lineages/app-rust")
        # Not even with that run gone: it would be stopped in the end.
        _known(cache, spec, "new", 9 * MB)
        refused, _ = _run(tmp_path, DATA, {**spec, "run": "r3"}, "w3")
        assert refused["reason"] == "dev-cache-no-room"
        assert "those of the 1 running run(s) too" in refused["message"]
        assert "shares_with" not in refused["admission"] and idle.exists()
        _known(cache, spec, "new", 4 * MB)
        # It ended up smaller, or wrote it already: measured, not assumed.
        disk[0] = 14 * MB
        (running / "target" / "more").write_bytes(b"1" * (6 * MB))
        fits, _ = _run(tmp_path, DATA, {**spec, "run": "r2"}, "w2")
        assert fits["state"] == "passed", fits
        assert fits["cache"]["admission"]["running_growth_bytes"] == 0
        assert "shares_with" not in fits["cache"]["admission"]
    finally:
        os.close(held)
    # A run that was killed holds nothing back.
    assert pod.running_growth(cache, cache, measure=False) == (0, 0)


def test_a_run_that_shares_the_disk_pauses_and_finishes(
    tmp_path: Path, disk: list[int]
) -> None:
    """Two real runs whose builds do not fit together: the older goes on, the
    younger pauses, resumes once the older ended, and both pass."""
    cache = tmp_path / "cache"
    ended, resumed = tmp_path / "ended", tmp_path / "resumed"
    fast = {"cache_watch_seconds": 0.05, "cache_measure_seconds": 0.05}

    def build(size: int, until: Path, **extra: Any) -> dict[str, Any]:
        write = f'head -c {size} /dev/zero > "$CARGO_TARGET_DIR/blob"'
        wait = f'while [ ! -e "{until}" ]; do sleep 0.05; done'
        return _floor(["sh", "-c", f"{write}; {wait}"], **fast, **extra)

    older = build(5 * MB, ended, run="r1", lineage_key="shop-rust")
    younger = build(4_500_000, resumed, run="r2")
    _known(cache, older, "new", 5 * MB)
    _known(cache, younger, "new", 4_500_000)
    results: dict[str, dict[str, Any]] = {}
    said: dict[str, list[str]] = {"r1": [], "r2": []}

    def run(spec: dict[str, Any]) -> threading.Thread:
        name = spec["run"]
        (tmp_path / name / "upload").mkdir(parents=True)
        (tmp_path / name / "upload" / "tree.tar.gz").write_bytes(DATA)
        (tmp_path / name / "upload" / "ready").touch()

        def main() -> None:
            emit = said[name].append
            results[name] = pod.main(spec, tmp_path / name, cache, emit=emit)

        thread = threading.Thread(target=main, daemon=True)
        thread.start()
        return thread

    def heard(name: str, text: str) -> None:
        deadline = time.monotonic() + 30
        while not any(text in line for line in list(said[name])):
            assert time.monotonic() < deadline, said
            time.sleep(0.02)

    try:
        first = run(older)
        heard("r1", "running sh")
        second = run(younger)
        heard("r2", "shares the disk with r1")
        heard("r2", "run paused (filesystem-low)")
        assert first.is_alive()
        ended.touch()
        heard("r2", "run resumed")
    finally:
        ended.touch()
        resumed.touch()
    first.join(20)
    second.join(20)
    assert results["r1"]["state"] == "passed", said["r1"]
    assert results["r2"]["state"] == "passed", said["r2"]
    assert not any("run paused" in line for line in said["r1"])
    assert results["r2"]["cache"]["paused"][0]["reason"] == "filesystem-low"


def test_of_two_low_runs_only_the_youngest_pauses(
    tmp_path: Path, disk: list[int]
) -> None:
    """Age decides, so two runs never wait for each other."""
    now = [0.0]
    metas: dict[str, dict[str, Any]] = {
        name: {"name": name, "busy": True} for name in ("shop/0", "shop/1")
    }
    watches = {}
    for name, taken_at in (("shop/0", 1.0), ("shop/1", 2.0)):
        path = _idle(tmp_path / "cache", name, 4_500_000, 1.0)
        metas[name]["taken_at"] = taken_at
        watches[name] = pod.CacheWatch(
            path,
            10**9,
            0,
            min_free_ratio=0.15,
            slack=MB,
            clock=lambda: now[0],
            make_room=lambda _bytes: 10**9,
            lineages=lambda: list(metas.values()),
            taken_at=taken_at,
        )
    old, young = watches["shop/0"], watches["shop/1"]

    def tick() -> None:
        now[0] += pod.MEASURE_SECONDS + 1
        for name in ("shop/1", "shop/0"):
            assert watches[name]() is False
            metas[name]["paused"] = watches[name].paused

    tick()
    tick()
    assert young.paused is not None and old.paused is None
    # The older one gone with the disk still low by other data: it goes on
    # alone, and only then can it be stopped.
    metas["shop/0"]["busy"] = False
    now[0] += pod.WATCH_SECONDS + 1
    assert young() is True and young.stopped == "filesystem-low"


def test_a_running_run_says_what_it_may_reach(tmp_path: Path, disk: list[int]) -> None:
    cache = tmp_path / "cache"
    spec = {**_floor(), "lineage_key": "app-rust"}
    _known(cache, spec, "new", 4 * MB)
    lineage = pod.take_lineage(cache, spec, time.monotonic)
    admission = pod.Admission(
        cache,
        lineage,
        spec,
        limit=10**9,
        cap=10**9,
        other_bytes=0,
        min_free_ratio=0.15,
        slack=MB,
        emit=lambda _line: None,
    )
    admission.decide()
    (listed,) = pod.evict(cache, 10**9)["lineages"]
    assert listed["busy"] is True and listed["expected_bytes"] == 4 * MB
    lineage.release(None, "r1")
    (listed,) = pod.evict(cache, 10**9)["lineages"]
    assert "expected_bytes" not in listed


def test_a_warm_lineage_is_kept_and_used_on_a_low_disk(
    tmp_path: Path, disk: list[int]
) -> None:
    """The run's own lineage never goes for the disk: a cold build needs more."""
    cache = tmp_path / "cache"
    target = "$CARGO_TARGET_DIR"
    command = ["sh", "-c", f'[ ! -e "{target}/ran" ] || [ -f "{target}/blob" ]']
    first, _ = _run(tmp_path, DATA, _floor(command), "w1")
    own = Path(first["cache"]["lineage_dir"])
    (own / "target" / "ran").touch()
    (own / "target" / "blob").write_bytes(b"1" * (9 * MB))
    pod._write_meta(own, {**pod._read_meta(own), "bytes": 9 * MB, "last_used": 1.0})
    _idle(cache, "other/0", 100_000, 2.0)  # used after it, and still first to go
    again, _ = _run(tmp_path, DATA, _floor(command, run="r2"), "w2")
    assert again["state"] == "passed" and again["cache"]["warm"] is True
    assert "other/0" in again["cache"]["evicted"]
    assert "app-rust/0" not in again["cache"]["evicted"]


def test_a_size_other_commands_share_never_refuses(
    tmp_path: Path, disk: list[int]
) -> None:
    """A lineage's size with other commands in it says at most, not at least."""
    cache = tmp_path / "cache"
    spec = _floor()
    _known(cache, spec, "warm", 9 * MB, alone=False)
    result, lines = _run(tmp_path, DATA, spec, "w1")
    assert result["state"] == "passed", result
    assert any("it may be stopped while it builds" in line for line in lines)
    # With only this command in it, it is this command's size.
    shutil.rmtree(cache)
    _known(cache, spec, "warm", 9 * MB)
    result, _ = _run(tmp_path, DATA, spec, "w2")
    assert result["reason"] == "dev-cache-no-room"


def test_a_lineage_larger_than_the_budget_is_refused_when_alone(
    tmp_path: Path, disk: list[int]
) -> None:
    spec = _floor(cache_max_bytes=3 * MB)
    _known(tmp_path / "cache", spec, "new", 4 * MB)
    result, _ = _run(tmp_path, DATA, spec)
    assert result["reason"] == "dev-cache-no-room"
    assert "the cache's budget leaves one lineage" in result["message"]


def test_a_copy_without_room_waits_for_the_run_it_copies(
    tmp_path: Path, disk: list[int], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(pod, "_reflinks", lambda _folder: False)
    cache = tmp_path / "cache"
    spec = _floor()
    key = pod.command_key(spec)
    for name, commands in (("w1", {}), ("w2", {key: 1.0})):
        shutil.rmtree(cache, ignore_errors=True)
        sibling = _idle(
            cache, "app-rust/0", 5 * MB, 1.0, commands=commands, taken_at=5.0, run="r7"
        )
        busy = pod._try_lock(sibling)
        assert busy is not None
        try:
            result, _ = _run(tmp_path, DATA, spec, name)
        finally:
            os.close(busy)
        assert result["state"] == "passed", result
        if commands:  # it will need that much, and has it once r7 ended
            assert result["cache"]["warm"] == "seeded"
            assert result["cache"]["admission"]["shares_with"] == ["r7"]
        else:  # built by other commands only: a cold build may be far smaller
            assert result["cache"]["warm"] is False
            assert "seed" not in result["cache"]


def test_a_copy_the_disk_has_no_room_for_leaves_the_free_sibling(
    tmp_path: Path, disk: list[int], monkeypatch: pytest.MonkeyPatch
) -> None:
    """0.151.2: the disk refuses the copy after the lineage was chosen."""
    monkeypatch.setattr(pod, "_reflinks", lambda _folder: False)
    cache = tmp_path / "cache"
    spec = _floor(max_lineages=3, warm_wait_seconds=0)
    done = {pod.command_key(spec): 1.0}
    warm = _idle(cache, "app-rust/0", 5 * MB, 1.0, commands=done, runs=1)
    _idle(cache, "app-rust/1", 100_000, 2.0, commands={"other": 1.0}, runs=1)
    _known(cache, spec, "new", 100_000)  # a build of its own is small
    busy = pod._try_lock(warm)
    assert busy is not None
    try:
        result, lines = _run(tmp_path, DATA, spec)
    finally:
        os.close(busy)
    assert result["state"] == "passed", result
    assert result["cache"]["lineage"] == "app-rust/1", lines
    assert result["cache"]["no_copy"]["lineage"] == "app-rust/0"
    assert result["cache"]["no_copy"]["limited_by"] == "disk"
    assert any("the cache's disk can spare" in line for line in lines)
    assert not (cache / "lineages/app-rust/2").exists()


def test_a_copy_that_shares_its_blocks_needs_no_room(
    tmp_path: Path, disk: list[int], monkeypatch: pytest.MonkeyPatch
) -> None:
    disk[0] = 20 * MB  # real copies here; only the decision is under test
    monkeypatch.setattr(pod, "_reflinks", lambda _folder: True)
    sibling = _idle(tmp_path / "cache", "app-rust/0", 5 * MB, 1.0)
    busy = pod._try_lock(sibling)
    assert busy is not None
    try:
        result, _ = _run(tmp_path, DATA, _floor())
    finally:
        os.close(busy)
    assert result["cache"]["warm"] == "seeded"
    assert result["cache"]["admission"]["expected_growth_bytes"] == 0


def test_a_build_host_without_a_floor_is_as_before(tmp_path: Path) -> None:
    result, lines = _run(tmp_path, DATA, _spec(DATA, COMMAND))
    assert result["state"] == "passed" and "admission" not in result["cache"]
    assert not (tmp_path / "cache" / pod.SIZES_FILE).exists()
    assert not any("cache room" in line for line in lines)


def test_a_refused_run_gives_a_warm_lineage_back_as_it_was(tmp_path: Path) -> None:
    cache = tmp_path / "cache"
    meta = {"last_used": 7.0, "bytes": 1000, "runs": 2, "commands": {"k": 1.0}}
    path = _idle(cache, "app-rust/0", 1000, 7.0, **{"runs": 2, "commands": {"k": 1.0}})
    lineage = pod.take_lineage(cache, _floor(), time.monotonic)
    lineage.give_back()
    assert pod._read_meta(path) == meta
    assert pod._busy(path) is False


def test_growth_comes_from_the_same_kind_of_run(tmp_path: Path) -> None:
    cache = tmp_path / "cache"
    cache.mkdir()
    spec = _floor()
    expected = pod.expected_growth
    assert expected(cache, spec, "new", 0) == (0, 0)  # nothing known
    pod.record_size(cache, spec, "other", 30, 31, complete=True, alone=False)
    assert expected(cache, spec, "other", 10) == (1, 1)  # not 21: others built them
    pod.record_size(cache, spec, "new", 0, 50, complete=False, alone=True)
    pod.record_size(cache, spec, "new", 0, 20, complete=False, alone=True)
    assert expected(cache, spec, "new", 0) == (50, 50)  # a failed run only raises it
    pod.record_size(cache, spec, "new", 0, 20, complete=True, alone=True)
    assert expected(cache, spec, "new", 0) == (20, 20)
    pod.record_size(cache, spec, "warm", 20, 60, complete=True, alone=True)
    assert expected(cache, spec, "warm", 60) == (0, 0)  # it holds that already
    old = time.time() - pod.SIZE_TTL_SECONDS - 1
    _known(cache, spec, "new", 50, at=old)
    assert expected(cache, spec, "new", 0) == (60, 60)  # too old: the warm size


def test_the_status_says_what_a_running_lineage_may_reach() -> None:
    from piceli.k8s.cli.dev import lineage_lines

    item = {"name": "shop-rust/0", "bytes": 2**30, "busy": True, "run": "r1"}
    (line,) = lineage_lines({"lineages": [{**item, "expected_bytes": 5 * 2**30}]}, 0)
    assert "running r1" in line and line.endswith(", may reach 5.0 GiB")
    (line,) = lineage_lines({"lineages": [{**item, "expected_bytes": 2**30}]}, 0)
    assert "may reach" not in line


# ------------------------------------------------------- a seeded lineage


def test_only_the_trees_own_crates_are_aged(tmp_path: Path) -> None:
    tree, target = tmp_path / "tree", tmp_path / "target"
    (tree / "target").mkdir(parents=True)
    (tree / "target" / "Cargo.lock").write_text('[[package]]\nname = "no"\n')
    (tree / "Cargo.lock").write_text(
        'version = 4\n\n[[package]]\nname = "shop-cli"\nversion = "0.1.0"\n\n'
        '[[package]]\nname = "serde"\nversion = "1.0.0"\n'
        'source = "registry+https://github.com/rust-lang/crates.io-index"\n'
    )
    kept = [
        target / "debug/.fingerprint/serde-1a",
        target / "debug/build/serde/3c/fingerprint",
        target / "debug/.fingerprint/shop-cli-extra-9f",
        target / "debug/deps",
    ]
    gone = [
        target / "debug/.fingerprint/shop-cli-2b",
        target / "x86_64-unknown-linux-gnu/release/.fingerprint/shop-cli-4d",
        target / "debug/build/shop-cli/5e/fingerprint",
    ]
    for path in (*kept, *gone):
        path.mkdir(parents=True)
    assert pod.own_crates(tree) == {"shop-cli"}
    assert pod.age_crates(target, {"shop-cli"}) == ["shop-cli"]
    assert all(path.exists() for path in kept)
    assert not any(path.exists() for path in gone)


def test_without_a_lock_file_the_manifests_name_the_crates(tmp_path: Path) -> None:
    (tmp_path / "a").mkdir()
    (tmp_path / "a/Cargo.toml").write_text(
        '[package]\nversion = "1.0.0"\nname = "shop"\n\n[[bin]]\nname = "tool"\n'
    )
    (tmp_path / "Cargo.toml").write_text('[workspace]\nmembers = ["a"]\n')
    assert pod.own_crates(tmp_path) == {"shop"}


@pytest.mark.skipif(shutil.which("cargo") is None, reason="needs cargo")
def test_a_seeded_lineage_starts_its_own_programs(tmp_path: Path) -> None:
    """A test that starts a program built in the tree (``CARGO_BIN_EXE_*``)
    ran the copied lineage's program, or found none once that was gone."""
    vendor = tmp_path / "vendor" / "geometry"
    (vendor / "src").mkdir(parents=True)
    (vendor / "Cargo.toml").write_text('[package]\nname="geometry"\nversion="1.0.0"\n')
    (vendor / "src/lib.rs").write_text("pub fn one() -> u32 { 1 }\n")
    (vendor / ".cargo-checksum.json").write_text('{"files":{},"package":null}')
    data = _archive(
        {
            "app/.cargo/config.toml": '[source.crates-io]\nreplace-with = "v"\n'
            f'[source.v]\ndirectory = "{vendor.parent}"\n',
            "app/Cargo.toml": '[package]\nname = "my-shop"\nversion = "0.1.0"\n'
            'edition = "2021"\n[dependencies]\ngeometry = "1"\n',
            "app/Cargo.lock": 'version = 3\n\n[[package]]\nname = "geometry"\n'
            'version = "1.0.0"\n'
            'source = "registry+https://github.com/rust-lang/crates.io-index"\n\n'
            '[[package]]\nname = "my-shop"\nversion = "0.1.0"\n'
            'dependencies = [\n "geometry",\n]\n',
            "app/src/main.rs": "fn main() { println!("
            '"{} {}", geometry::one(), env!("CARGO_MANIFEST_DIR")); }\n',
            "app/tests/starts.rs": "#[test]\nfn starts() {\n"
            '    let program = env!("CARGO_BIN_EXE_my-shop");\n'
            "    let done = std::process::Command::new(program).output();\n"
            '    println!("program {program}");\n'
            '    println!("says {}", String::from_utf8_lossy(&done.unwrap().stdout));\n'
            "}\n",
        }
    )
    command = ["cargo", "test", "--offline", "--locked", "--", "--nocapture"]

    def run(name: str) -> tuple[dict[str, Any], str]:
        spec = _spec(data, command, run=name, log_tail_lines=60)
        result, lines = _run(tmp_path, data, spec, name)
        assert result["state"] == "passed", lines
        return result, "\n".join(lines[:-1])

    first, _ = run("w1")
    source = Path(first["cache"]["lineage_dir"])
    busy = pod._try_lock(source)
    assert busy is not None
    try:
        seeded, log = run("w2")
        own = seeded["cache"]["lineage_dir"]
        assert seeded["cache"]["warm"] == "seeded" and own.endswith("/1")
        assert f"program {own}/target/debug/my-shop" in log
        assert f"says 1 {own}/tree/app" in log
        assert "Compiling my-shop" in log and "Compiling geometry" not in log
        assert "seeded from app-rust/0: the tree's own 1 crate(s)" in log
        assert seeded["cache"]["own_crates_aged"] == 1
        again, log = run("w3")  # once: the next run is warm, and says its origin
        assert again["cache"]["lineage_dir"] == own
        assert "Compiling" not in log and "own_crates_aged" not in again["cache"]
        assert "(warm; seeded from app-rust/0 at 20" in log
    finally:
        os.close(busy)
