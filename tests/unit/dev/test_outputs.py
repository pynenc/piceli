"""0.103.0: the outputs a development run publishes (:mod:`piceli.dev.outputs`).

One key formula for both sides: the run's client over the repository's
tracked files, the host build over its staged context. The store is atomic
and keeps the newest keys of a name.
"""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from piceli.artifacts.build_context import ContextSelection
from piceli.dev import outputs
from tests.unit.dev.test_pack import commit, git, repo

FILES = {
    "crates/web/src/lib.rs": "pub fn web() {}\n",
    "crates/web/Cargo.toml": "[package]\nname = 'web'\n",
    "Cargo.toml": "[workspace]\n",
    "README.md": "not read\n",
}
READS = ["crates", "Cargo.toml"]
COMMAND = ["cargo", "build", "--release", "--target", "wasm32-unknown-unknown"]


def _context_digest(root: Path, reads: list[str]) -> str:
    """The builder's side: the digest over a staged context's manifest."""
    manifest = ContextSelection(("**",)).scan(root)
    return outputs.reads_digest(
        (item.path, item.sha256.removeprefix("sha256:"), item.executable)
        for item in manifest.files
        if outputs.under(item.path, reads)
    )


def test_both_sides_compute_the_same_digest_for_the_same_content(
    tmp_path: Path,
) -> None:
    app = repo(tmp_path / "shop", FILES)
    (app / "build.sh").write_text("#!/bin/sh\n")
    os.chmod(app / "build.sh", 0o755)
    commit(app, {})
    reads = ["build.sh", *READS]
    worktree, why = outputs.tree_entries(app, reads)
    assert why is None
    head = git(app, "rev-parse", "HEAD")
    at_commit, why = outputs.tree_entries(app, reads, head)
    assert why is None and sorted(at_commit) == sorted(worktree)
    assert ("build.sh", True) in {(path, x) for path, _sha, x in worktree}
    # A context of the same checkout (the builder's stage), README included.
    checkout = tmp_path / "checkout"
    git(tmp_path, "clone", "-q", str(app), str(checkout))
    digest = outputs.reads_digest(worktree)
    assert _context_digest(checkout, reads) == digest
    assert outputs.reads_digest(at_commit) == digest


def test_the_key_changes_with_content_command_and_profile(tmp_path: Path) -> None:
    app = repo(tmp_path / "shop", FILES)
    entries, _ = outputs.tree_entries(app, READS)
    digest = outputs.reads_digest(entries)
    key = outputs.key("site", digest, COMMAND, "wasm")
    assert len(key) == 64 and key == outputs.key("site", digest, COMMAND, "wasm")
    assert outputs.key("site", digest, [*COMMAND, "-p", "web"], "wasm") != key
    assert outputs.key("site", digest, COMMAND, "rust") != key
    assert outputs.key("docs", digest, COMMAND, "wasm") != key
    # A file outside the reads paths changes nothing; one inside does.
    (app / "README.md").write_text("changed\n")
    assert outputs.reads_digest(outputs.tree_entries(app, READS)[0]) == digest
    (app / "Cargo.toml").write_text("[workspace]\nmembers = []\n")
    assert outputs.reads_digest(outputs.tree_entries(app, READS)[0]) != digest


def test_untracked_files_or_no_tracked_file_publish_nothing(tmp_path: Path) -> None:
    app = repo(tmp_path / "shop", {**FILES, ".gitignore": "*.log\n"})
    (app / "crates" / "web" / "debug.log").write_text("ignored\n")
    assert outputs.tree_entries(app, READS)[1] is None  # ignored: fine
    (app / "crates" / "web" / "new.rs").write_text("// not committed\n")
    _, why = outputs.tree_entries(app, READS)
    assert why is not None and "untracked" in why and "crates/web/new.rs" in why
    # At a commit, the working tree's untracked files do not count.
    head = git(app, "rev-parse", "HEAD")
    assert outputs.tree_entries(app, READS, head)[1] is None
    _, why = outputs.tree_entries(app, ["assets"], head)
    assert why == "no tracked file under assets"


@pytest.mark.parametrize("value", ["/etc", "../up", "a/../b", "a//b", "a\\b"])
def test_a_path_outside_the_tree_is_refused(value: str) -> None:
    with pytest.raises(ValueError):
        outputs.check_path(value)


def test_paths_and_names_are_normalised_or_refused() -> None:
    assert outputs.check_path("./crates/") == "crates"
    assert outputs.check_path(".") == ""
    assert outputs.under("crates/web/a.rs", ["crates"])
    assert not outputs.under("crates-old/a.rs", ["crates"])
    assert outputs.under("anything", [""])
    assert outputs.check_name("site") == "site"
    with pytest.raises(ValueError):
        outputs.check_name("Site/../x")


def _source(tmp_path: Path, text: str) -> Path:
    source = tmp_path / "dist"
    (source / "assets").mkdir(parents=True, exist_ok=True)
    (source / "index.html").write_text(text)
    (source / "assets" / "app.wasm").write_bytes(b"\0asm")
    os.chmod(source / "index.html", 0o600)
    return source


def test_the_store_is_atomic_readable_and_keeps_the_newest_three(
    tmp_path: Path,
) -> None:
    root = tmp_path / "cache" / "outputs"
    keys = [str(index) * 64 for index in range(1, 5)]
    for index, key in enumerate(keys):
        meta = outputs.store(
            root,
            "site",
            key,
            _source(tmp_path, f"v{index}"),
            {"run": f"r{index}", "profile": "wasm"},
            now=1000.0 + index,
        )
        assert meta["key"] == key and meta["bytes"] == len(f"v{index}") + 4
    kept = sorted(item.name for item in (root / "site").iterdir())
    assert kept == keys[1:]  # the oldest went
    entry = outputs.lookup(root, "site", keys[-1])
    assert entry is not None
    assert (entry / "out" / "index.html").read_text() == "v3"
    # World-readable: the builder reads it as another user.
    assert (entry / "out" / "index.html").stat().st_mode & 0o777 == 0o644
    assert (entry / "out" / "assets").stat().st_mode & 0o777 == 0o755
    assert json.loads((entry / "meta.json").read_text())["run"] == "r3"
    assert outputs.lookup(root, "site", keys[0]) is None
    assert outputs.lookup(root, "docs", keys[-1]) is None
    # No partial entry is ever left, and a half-written one is no hit.
    assert not [p for p in (root / "site").iterdir() if p.name.startswith(".")]
    (root / "site" / ("e" * 64) / "out").mkdir(parents=True)
    assert outputs.lookup(root, "site", "e" * 64) is None  # no meta.json


def test_a_failed_copy_leaves_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "outputs"

    def broken(*_args: object) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(outputs.shutil, "copyfile", broken)
    with pytest.raises(OSError):
        outputs.store(root, "site", "a" * 64, _source(tmp_path, "x"), {})
    assert list((root / "site").iterdir()) == []


def test_a_file_is_stored_by_its_name_and_copied_in(tmp_path: Path) -> None:
    wasm = tmp_path / "web.wasm"
    wasm.write_bytes(b"\0asm-1")
    root = tmp_path / "outputs"
    outputs.store(root, "site", "b" * 64, wasm, {})
    entry = outputs.lookup(root, "site", "b" * 64)
    assert entry is not None
    into = tmp_path / "target" / "wasm32-unknown-unknown" / "release"
    assert outputs.copy_into(entry, into) == 6
    assert (into / "web.wasm").read_bytes() == b"\0asm-1"


def test_stored_outputs_are_budget_units_oldest_first(tmp_path: Path) -> None:
    cache = tmp_path / "cache"
    root = cache / "outputs"
    outputs.store(root, "site", "c" * 64, _source(tmp_path, "a"), {}, now=5)
    outputs.store(root, "docs", "d" * 64, _source(tmp_path, "b"), {}, now=3)
    found = outputs.units(cache)
    assert sorted((at, name) for at, _size, name, _remove in found) == [
        (3.0, f"outputs/docs/{'d' * 64}"),
        (5.0, f"outputs/site/{'c' * 64}"),
    ]
    remove = next(item[3] for item in found if "docs" in item[2])
    assert remove() is True
    assert not (cache / "outputs" / "docs" / ("d" * 64)).exists()


# ------------------------------------------------------------------ 0.105.0


def test_a_key_without_env_or_toolchain_is_the_one_of_0_104_0() -> None:
    """Existing stored outputs still match: the document is unchanged."""
    import hashlib

    digest = "d" * 64
    document = (
        '{"command":["cargo","build"],"name":"site","profile":"wasm",'
        f'"reads_digest":"{digest}"}}'
    )
    expected = hashlib.sha256(document.encode()).hexdigest()
    assert outputs.key("site", digest, ["cargo", "build"], "wasm") == expected
    assert outputs.key("site", digest, ["cargo", "build"], "wasm", {}, None) == expected


def test_env_and_toolchain_are_in_the_key() -> None:
    base = outputs.key("site", "d" * 64, COMMAND, "wasm")
    flagged = outputs.key("site", "d" * 64, COMMAND, "wasm", {"CARGO_INCREMENTAL": "0"})
    other = outputs.key("site", "d" * 64, COMMAND, "wasm", {"CARGO_INCREMENTAL": "1"})
    assert len({base, flagged, other}) == 3
    # The order the variables are given in does not matter.
    one = outputs.key("site", "d" * 64, COMMAND, "wasm", {"A": "1", "B": "2"})
    two = outputs.key("site", "d" * 64, COMMAND, "wasm", {"B": "2", "A": "1"})
    assert one == two
    version = outputs.toolchain_digest(b"rustc 1.91.0 (abc 2026-10-01)\n")
    assert version == outputs.toolchain_digest(b"  rustc 1.91.0 (abc 2026-10-01)")
    newer = outputs.toolchain_digest(b"rustc 1.92.0 (def 2026-12-01)\n")
    assert outputs.key("site", "d" * 64, COMMAND, "wasm", None, version) not in {
        base,
        outputs.key("site", "d" * 64, COMMAND, "wasm", None, newer),
    }


def test_reads_may_name_a_source_and_both_sides_agree(tmp_path: Path) -> None:
    """``SOURCE:PATH``: the run's source and the build's context of that
    name give the same digest, and every path is in it."""
    app = repo(tmp_path / "shop", FILES)
    lib = repo(tmp_path / "lib", {"src/lib.rs": "pub fn lib() {}\n", "x.md": "no\n"})
    root, _ = outputs.tree_entries(app, ["crates"])
    other, why = outputs.tree_entries(lib, ["src"])
    assert why is None
    digest = outputs.reads_digest(root + outputs.prefixed(other, "lib"))
    # The builder's side: two staged contexts, the second one named "lib".
    checkout = tmp_path / "checkout"
    git(tmp_path, "clone", "-q", str(app), str(checkout))
    sibling = tmp_path / "sibling"
    git(tmp_path, "clone", "-q", str(lib), str(sibling))
    context = ContextSelection(("**",))
    entries = [
        (i.path, i.sha256.removeprefix("sha256:"), i.executable)
        for i in context.scan(checkout).files
        if outputs.under(i.path, ["crates"])
    ] + outputs.prefixed(
        [
            (i.path, i.sha256.removeprefix("sha256:"), i.executable)
            for i in context.scan(sibling).files
            if outputs.under(i.path, ["src"])
        ],
        "lib",
    )
    assert outputs.reads_digest(entries) == digest
    # Every path is in the key: the other source's file changes it.
    (lib / "src" / "lib.rs").write_text("pub fn lib() { /* changed */ }\n")
    changed, _ = outputs.tree_entries(lib, ["src"])
    assert outputs.reads_digest(root + outputs.prefixed(changed, "lib")) != digest
    # A bare PATH is the root's, exactly as in 0.104.0.
    assert outputs.reads_digest(root) == outputs.reads_digest(
        outputs.prefixed(root, None)
    )


def test_split_read_takes_a_source_and_a_path() -> None:
    assert outputs.split_read("crates/") == (None, "crates")
    assert outputs.split_read("lib:./src/") == ("lib", "src")
    assert outputs.split_read("lib:") == ("lib", "")
    for bad in ("lib:../up", "lib:/etc", ":src", "li b:src"):
        with pytest.raises(ValueError):
            outputs.split_read(bad)


def _stored(tmp_path: Path, content: str, *, directory: bool = True) -> Path:
    root = tmp_path / "outputs"
    source = tmp_path / f"src-{content}"
    if directory:
        (source / "assets").mkdir(parents=True)
        (source / "index.html").write_text(content)
    else:
        source.write_text(content)
    outputs.store(root, "site", "a" * 64, source, {})
    entry = outputs.lookup(root, "site", "a" * 64)
    assert entry is not None
    return entry


def test_reuse_replaces_a_directory_whole(tmp_path: Path) -> None:
    entry = _stored(tmp_path, "new")
    into = tmp_path / "target" / "site"
    (into / "old").mkdir(parents=True)
    (into / "old" / "gone.txt").write_text("an earlier build\n")
    (into / "index.html").write_text("old")
    outputs.replace_into(entry, into)
    assert (into / "index.html").read_text() == "new"
    assert not (into / "old").exists()  # no file of the earlier build stays
    assert sorted(p.name for p in into.parent.iterdir()) == ["site"]  # no leftover
    # A missing target is made, and a file in its place is replaced.
    fresh = tmp_path / "deep" / "er" / "site"
    outputs.replace_into(entry, fresh)
    assert (fresh / "index.html").read_text() == "new"
    blocker = tmp_path / "blocker"
    blocker.write_text("a file")
    outputs.replace_into(entry, blocker)
    assert (blocker / "index.html").read_text() == "new"


def test_a_failed_replace_leaves_the_old_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    entry = _stored(tmp_path, "new")
    into = tmp_path / "site"
    into.mkdir()
    (into / "keep.txt").write_text("old build\n")

    def broken(*_args: object) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(outputs.shutil, "copyfile", broken)
    with pytest.raises(OSError):
        outputs.replace_into(entry, into)
    assert (into / "keep.txt").read_text() == "old build\n"
    assert sorted(p.name for p in tmp_path.iterdir() if p.name.startswith(".")) == []
    # The swap itself failing puts the old directory back.
    monkeypatch.undo()
    real = os.rename
    calls: list[str] = []

    def swap(source: object, target: object) -> None:
        calls.append(str(target))
        if len(calls) == 2:  # the new directory into place
            raise OSError("busy")
        real(str(source), str(target))

    monkeypatch.setattr(outputs.os, "rename", swap)
    with pytest.raises(OSError):
        outputs.replace_into(entry, into)
    monkeypatch.undo()
    assert (into / "keep.txt").read_text() == "old build\n"
    assert not (into / "index.html").exists()
    assert sorted(p.name for p in tmp_path.iterdir() if p.name.startswith(".")) == []


def test_a_file_output_is_replaced_as_before(tmp_path: Path) -> None:
    entry = _stored(tmp_path, "wasm-2", directory=False)
    into = tmp_path / "release"
    into.mkdir()
    (into / "other.wasm").write_text("kept: a file output lands in the directory")
    (into / "src-wasm-2").write_text("wasm-1")
    outputs.replace_into(entry, into)
    assert (into / "src-wasm-2").read_text() == "wasm-2"
    assert (into / "other.wasm").exists()


def test_an_entry_stored_before_0_105_0_is_merged_as_before(tmp_path: Path) -> None:
    entry = _stored(tmp_path, "new")
    meta = json.loads((entry / "meta.json").read_text())
    del meta["kind"]
    (entry / "meta.json").write_text(json.dumps(meta))
    into = tmp_path / "site"
    into.mkdir()
    (into / "keep.txt").write_text("merged, not replaced\n")
    outputs.replace_into(entry, into)
    assert (into / "keep.txt").exists() and (into / "index.html").exists()
