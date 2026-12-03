"""0.101.0: symbol files are moved once kept, and kept while deployed."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from typer.testing import CliRunner

from piceli.artifacts.symbol_store import SymbolStore, collect, index_declared
from piceli.infra import provenance
from piceli.infra.builder_serve import BuilderServe
from piceli.infra.controller import _deployed_symbols
from piceli.k8s.cli import app
from tests.unit.symbols_support import elf, hex_id


def write(path: Path, body: bytes) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(body)
    return path


def body(seed: int) -> bytes:
    return elf(bytes.fromhex(hex_id(seed)))


def symbol_folder(root: Path) -> Path:
    """Two symbol files, a duplicate of the first, a text file and a symlink."""
    folder = root / "debug"
    write(folder / "a.debug", body(1))
    write(folder / "deep" / "b.debug", body(2))
    write(folder / "copy-of-a.debug", body(1))
    write(folder / "notes.txt", b"not elf")
    (folder / "link.debug").symlink_to(folder / "a.debug")
    return folder


# ------------------------------------------------------------------ moving
def test_collect_with_remove_moves_only_the_copied_files(tmp_path: Path) -> None:
    folder = symbol_folder(tmp_path)
    found = collect(folder, tmp_path / "out", remove=True)
    assert sorted(found["ids"]) == [hex_id(1), hex_id(2)]
    assert found["removed"] == 3  # both copies of id 1, and id 2
    assert "not_removed" not in found
    left = sorted(p.name for p in folder.rglob("*") if p.is_file() or p.is_symlink())
    assert left == ["link.debug", "notes.txt"]  # the symlink and the text stay
    assert (tmp_path / "out" / f"{hex_id(1)}.debug").read_bytes() == body(1)


def test_collect_without_remove_leaves_the_folder(tmp_path: Path) -> None:
    folder = symbol_folder(tmp_path)
    found = collect(folder, tmp_path / "out")
    assert "removed" not in found
    assert (folder / "a.debug").is_file() and (folder / "deep" / "b.debug").is_file()


def test_collect_says_a_file_it_cannot_remove(tmp_path: Path) -> None:
    folder = tmp_path / "debug"
    write(folder / "locked" / "a.debug", body(1))
    (folder / "locked").chmod(0o555)  # its entries cannot be removed
    try:
        found = collect(folder, tmp_path / "out", remove=True)
    finally:
        (folder / "locked").chmod(0o755)
    assert found["ids"] == {hex_id(1): len(body(1))}
    assert found["removed"] == 0 and found["not_removed"] == 1
    assert (folder / "locked" / "a.debug").is_file()


def test_index_with_move_removes_a_source_once_the_store_holds_it(
    tmp_path: Path,
) -> None:
    store = SymbolStore(tmp_path / "store")
    folder = symbol_folder(tmp_path)
    scan = store.index_directory(folder, move=True)
    assert sorted(scan.added) == [hex_id(1), hex_id(2)]
    assert scan.removed == 3 and scan.not_removed == 0
    assert scan.to_dict()["removed"] == 3
    assert (folder / "notes.txt").is_file() and (folder / "link.debug").is_symlink()
    assert store.path(hex_id(1)).read_bytes() == body(1)


def test_index_with_move_leaves_a_source_whose_size_differs(tmp_path: Path) -> None:
    store = SymbolStore(tmp_path / "store")
    store.add(write(tmp_path / "first.debug", body(1)))
    folder = tmp_path / "debug"
    # The same build id with more bytes: not the copy the store holds.
    write(folder / "a.debug", body(1) + b"\x00" * 16)
    scan = store.index_directory(folder, move=True)
    assert scan.existing == [hex_id(1)] and scan.removed == 0
    assert (folder / "a.debug").is_file()


def test_index_without_move_removes_nothing(tmp_path: Path) -> None:
    store = SymbolStore(tmp_path / "store")
    folder = symbol_folder(tmp_path)
    scan = store.index_directory(folder)
    assert scan.removed == 0
    assert (folder / "a.debug").is_file()


SPEC = """
revision = "piceli.host-build.v1"
name = "tools"

[build]
tools = ["sh"]
commands = [["sh", "-c", "true"]]

[context.src]
path = "src"
include = ["*.txt"]

[output]
symbols = "debug-files/{arch}"
"""


def test_startup_indexing_moves_the_files_of_the_declared_folders(
    tmp_path: Path,
) -> None:
    checkouts = tmp_path / "checkouts"
    write(checkouts / "app-x" / "host-build.toml", SPEC.encode())
    cache = tmp_path / "cache"
    folder = cache / "target" / "amd64-4096" / "debug-files" / "amd64"
    write(folder / "a.debug", body(4))
    write(folder / "readme.txt", b"stays")
    store = SymbolStore(tmp_path / "store")
    lines: list[str] = []
    scan = index_declared(store, checkouts, [cache], lines.append, move=True)
    assert scan.added == [hex_id(4)] and scan.removed == 1
    assert any("1 moved" in line for line in lines)
    assert not (folder / "a.debug").exists()
    assert (folder / "readme.txt").is_file()
    assert store.has(hex_id(4))


def test_index_move_on_the_command_line(tmp_path: Path) -> None:
    folder = symbol_folder(tmp_path)
    state = str(tmp_path / "state")
    result = CliRunner().invoke(
        app,
        ["builder", "symbols", "index", str(folder), "--move"]
        + ["--state-dir", state, "--json"],
    )
    assert result.exit_code == 0, result.output
    found = json.loads(result.stdout.strip().splitlines()[0])
    assert found["added"] == [hex_id(1), hex_id(2)]
    assert found["removed"] == 3 and found["not_removed"] == 0
    assert not (folder / "a.debug").exists()


# ---------------------------------------------------------------- deployed
def store_of(tmp_path: Path, count: int, keep: int = 1) -> SymbolStore:
    now = [0.0]
    store = SymbolStore(tmp_path / "store", keep=keep, clock=lambda: now[0])
    for seed in range(1, count + 1):
        now[0] += 1
        store.add(write(tmp_path / "in" / f"{seed}", body(seed)))
    return store


def test_deployed_ids_are_kept_like_pinned_ones_until_let_go(tmp_path: Path) -> None:
    store = store_of(tmp_path, 4)
    store.pin(hex_id(2), "release:1.0")
    kept, let_go = store.keep_deployed([hex_id(1), hex_id(9), "not-an-id"])
    assert kept == [hex_id(1)] and let_go == []  # unknown and bad ids ignored
    assert store.keep_deployed([hex_id(1)]) == ([], [])  # nothing changes
    assert store.prune() == [hex_id(3)]  # 1 deployed, 2 pinned, 4 the newest
    assert store.entries()[hex_id(1)]["deployed"] is True

    kept, let_go = store.keep_deployed([hex_id(2)])
    assert kept == [hex_id(2)] and let_go == [hex_id(1)]
    assert "deployed" not in store.entries()[hex_id(1)]
    assert store.prune() == [hex_id(1)]  # let go: older than the newest one
    # A pin by hand survives being deployed and let go.
    assert store.keep_deployed([]) == ([], [hex_id(2)])
    assert store.entries()[hex_id(2)]["pinned"] is True
    assert sorted(store.entries()) == [hex_id(2), hex_id(4)]


class FakeChannel:
    """The controller's status, as ``builder serve`` reads it."""

    def __init__(self) -> None:
        self.status: dict[str, Any] = {"controller": {"builds_wanted": []}}

    def read_status(self) -> dict[str, Any]:
        return self.status

    def deployed(self, ids: list[str] | None) -> None:
        controller = self.status["controller"]
        controller.pop("symbols_deployed", None)
        if ids is not None:
            controller["symbols_deployed"] = ids


def worker(tmp_path: Path, store: SymbolStore | None, channel: Any) -> BuilderServe:
    return BuilderServe(
        host="build-1",
        image="example.org/builder:1",
        channel=channel,
        container=lambda *_args: 0,
        push=None,
        index=None,
        root=tmp_path / "state",
        say=lambda _line: None,
        symbols=store,
    )


def test_the_builder_keeps_what_the_controller_says_is_deployed(
    tmp_path: Path,
) -> None:
    store = store_of(tmp_path, 3)
    channel = FakeChannel()
    serve = worker(tmp_path, store, channel)

    channel.deployed(None)  # a controller before 0.101.0: nothing changes
    serve.wanted()
    assert not any(entry.get("deployed") for entry in store.entries().values())

    channel.deployed([hex_id(1)])
    serve.wanted()
    assert store.entries()[hex_id(1)]["deployed"] is True
    assert hex_id(1) in store.entries()  # kept although not among the newest
    assert store.prune() == [hex_id(2)]

    channel.deployed([])  # no environment runs it any more: let go, pruned
    serve.wanted()
    assert sorted(store.entries()) == [hex_id(3)]  # only the newest one stays


def test_the_builder_applies_the_list_again_after_keeping_new_symbols(
    tmp_path: Path,
) -> None:
    store = store_of(tmp_path, 1, keep=5)
    channel = FakeChannel()
    serve = worker(tmp_path, store, channel)
    channel.deployed([hex_id(1), hex_id(2)])  # id 2 is not kept yet
    serve.wanted()
    out = tmp_path / "out"
    write(out / "linux-amd64" / "tools" / "symbols" / f"{hex_id(2)}.debug", body(2))
    serve._keep_symbols({"id": "b-2"}, out)
    assert serve.symbol_ids == [hex_id(2)]
    serve.wanted()  # the same list: applied again since a build kept symbols
    assert store.entries()[hex_id(2)]["deployed"] is True


def test_the_builder_without_a_store_still_lists_the_symbol_ids(
    tmp_path: Path,
) -> None:
    channel = FakeChannel()
    channel.deployed([hex_id(1)])
    serve = worker(tmp_path, None, channel)
    serve.wanted()  # nothing to keep: no store
    out = tmp_path / "out"
    write(out / "linux-arm64" / "tools" / "symbols" / f"{hex_id(3)}.debug", body(3))
    write(out / "linux-arm64" / "tools" / "symbols" / "other.debug", body(4))
    serve._keep_symbols({"id": "b-3"}, out)
    assert serve.symbol_ids == [hex_id(3)]
    assert not (tmp_path / "state").exists()


# ---------------------------------------------- provenance and the status
def test_the_provenance_keeps_the_symbol_ids_of_the_answer() -> None:
    record = provenance.from_receipt(
        {"host": "build-1", "symbols": [hex_id(2), hex_id(1), "bad", hex_id(1)]},
        "build-1",
    )
    assert record["symbols"] == [hex_id(1), hex_id(2)]
    assert provenance.clean(record) == record
    assert "symbols" not in provenance.from_receipt({"host": "build-1"}, "build-1")
    assert "symbols" not in provenance.from_receipt(
        {"host": "build-1", "symbols": "not a list"}, "build-1"
    )


def test_the_controller_lists_the_symbol_ids_of_every_environment() -> None:
    envs = {
        "staging": {
            "components": {
                "api": {"provenance": {"host": "build-1", "symbols": [hex_id(1)]}},
                "web": {"provenance": {"host": "build-1"}},
                "cache": {"image": "example.org/cache:1"},
            }
        },
        "production@cluster-b": {
            "components": {
                "api": {
                    "provenance": {"host": "build-2", "symbols": [hex_id(2), hex_id(1)]}
                }
            }
        },
        "empty": {},
    }
    assert _deployed_symbols(envs) == [hex_id(1), hex_id(2)]
    assert _deployed_symbols({}) == []
