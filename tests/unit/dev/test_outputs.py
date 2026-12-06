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
