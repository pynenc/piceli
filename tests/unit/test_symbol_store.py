"""0.100.0: GNU build ids read from ELF notes, and the symbol store."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from piceli.artifacts.symbol_store import (
    SymbolStore,
    build_id_of_notes,
    declared_directories,
    host_specs,
    index_declared,
    read_build_id,
)
from tests.unit.symbols_support import elf, hex_id, note


def write(path: Path, body: bytes) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(body)
    return path


@pytest.mark.parametrize("bits", [32, 64])
@pytest.mark.parametrize("order", ["<", ">"])
@pytest.mark.parametrize("where", ["section", "segment"])
def test_the_build_id_is_read_from_every_elf_layout(
    tmp_path: Path, bits: int, order: str, where: str
) -> None:
    wanted = bytes(range(1, 21))
    path = write(tmp_path / "x", elf(wanted, bits=bits, order=order, where=where))
    assert read_build_id(path) == wanted.hex()


def test_a_sha256_build_id_is_read(tmp_path: Path) -> None:
    wanted = bytes(range(32))
    assert read_build_id(write(tmp_path / "x", elf(wanted))) == wanted.hex()


def test_a_file_without_a_gnu_build_id_has_none(tmp_path: Path) -> None:
    good = elf(bytes(range(20)))
    cases = {
        "text": b"hello\n",
        "empty": b"",
        "truncated": good[:40],
        "other-note-name": elf(bytes(range(20)), name=b"XYZ\x00"),
        "other-note-type": elf(bytes(range(20)), kind=1),
        "md5-sized": elf(bytes(range(16))),
        "bad-class": b"\x7fELF\x09\x01\x01" + b"\x00" * 60,
    }
    for name, body in cases.items():
        assert read_build_id(write(tmp_path / name, body)) is None, name
    assert read_build_id(tmp_path / "missing") is None


def test_notes_are_walked_past_other_notes() -> None:
    other = note("<", b"\x01\x02\x03", name=b"ABC\x00", kind=9)
    wanted = bytes(range(20))
    assert build_id_of_notes(other + note("<", wanted)) == wanted.hex()
    assert build_id_of_notes(other[:-5]) is None  # a cut note ends the walk


def test_add_keeps_a_file_by_its_build_id(tmp_path: Path) -> None:
    store = SymbolStore(tmp_path / "store", clock=lambda: 100.0)
    body = elf(bytes.fromhex(hex_id(7)))
    source = write(tmp_path / "in" / "app.debug", body)
    assert store.add(source, "build:b-1") == hex_id(7)
    kept = tmp_path / "store" / "07" / f"{hex_id(7)}.debug"
    assert kept.read_bytes() == body
    assert store.entries()[hex_id(7)] == {
        "added": 100.0,
        "size": len(body),
        "refs": ["build:b-1"],
        "pinned": False,
    }
    assert store.add(write(tmp_path / "x.txt", b"no")) is None
    stream = store.open(hex_id(7))
    assert stream is not None
    with stream:
        assert stream.read() == body
    assert store.open(hex_id(8)) is None
    assert store.open("../../etc/passwd") is None


def test_adding_a_kept_file_again_copies_nothing(tmp_path: Path) -> None:
    store = SymbolStore(tmp_path / "store")
    source = write(tmp_path / "app.debug", elf(bytes.fromhex(hex_id(3))))
    store.add(source, "build:b-1")
    kept = store.path(hex_id(3))
    os.utime(kept, (1, 1))
    store.add(source, "build:b-1")
    store.add(source, "build:b-2")
    assert kept.stat().st_mtime == 1  # not written again
    assert store.entries()[hex_id(3)]["refs"] == ["build:b-1", "build:b-2"]


def test_a_store_leaves_no_temporary_file(tmp_path: Path) -> None:
    store = SymbolStore(tmp_path / "store")
    store.add(write(tmp_path / "a.debug", elf(bytes.fromhex(hex_id(1)))))
    store.pin(hex_id(1))
    store.prune(keep=0)
    names = sorted(
        path.name for path in (tmp_path / "store").rglob("*") if path.is_file()
    )
    assert not [name for name in names if name.startswith(".tmp-")]


def test_a_directory_is_indexed_and_counts_what_it_skips(tmp_path: Path) -> None:
    store = SymbolStore(tmp_path / "store")
    folder = tmp_path / "debug"
    write(folder / "a.debug", elf(bytes.fromhex(hex_id(1))))
    write(folder / "deep" / "b", elf(bytes.fromhex(hex_id(2)), bits=32, order=">"))
    write(folder / "notes.txt", b"not elf")
    write(folder / "no-id", elf(bytes(range(20)), name=b"XYZ\x00"))
    (folder / "link.debug").symlink_to(folder / "a.debug")
    first = store.index_directory(folder)
    assert sorted(first.added) == [hex_id(1), hex_id(2)]
    assert first.existing == []
    assert first.skipped == 3
    second = store.index_directory(folder)
    assert second.added == []
    assert sorted(second.existing) == [hex_id(1), hex_id(2)]


def make_store(tmp_path: Path, count: int) -> SymbolStore:
    """``count`` ids (1..count), each added one second after the one before."""
    now = [0.0]
    store = SymbolStore(tmp_path / "store", keep=2, clock=lambda: now[0])
    for seed in range(1, count + 1):
        now[0] += 1
        store.add(write(tmp_path / f"{seed}", elf(bytes.fromhex(hex_id(seed)))))
    return store


def test_prune_keeps_the_newest_and_everything_pinned(tmp_path: Path) -> None:
    store = make_store(tmp_path, 5)
    assert store.pin(hex_id(1), "release:1.0") is True
    removed = store.prune()
    assert removed == [hex_id(2), hex_id(3)]  # oldest first; 1 is pinned
    assert sorted(store.entries()) == [hex_id(1), hex_id(4), hex_id(5)]
    assert store.open(hex_id(2)) is None
    assert not store.path(hex_id(2)).parent.exists()
    assert store.entries()[hex_id(1)]["refs"] == ["release:1.0"]
    assert store.prune() == []
    assert store.prune(keep=0) == [hex_id(4), hex_id(5)]
    assert sorted(store.entries()) == [hex_id(1)]


def test_prune_dry_run_removes_nothing(tmp_path: Path) -> None:
    store = make_store(tmp_path, 4)
    assert store.prune(dry_run=True) == [hex_id(1), hex_id(2)]
    assert len(store.entries()) == 4
    assert store.path(hex_id(1)).is_file()


def test_pin_and_unpin(tmp_path: Path) -> None:
    store = make_store(tmp_path, 3)
    assert store.pin(hex_id(9)) is False  # not in the store
    with pytest.raises(ValueError):
        store.pin("not-an-id")
    assert store.pin(hex_id(1)) is True
    assert store.unpin(hex_id(1)) is True
    assert store.prune() == [hex_id(1)]


def test_the_index_survives_a_new_store_and_a_damaged_index(tmp_path: Path) -> None:
    make_store(tmp_path, 2)
    again = SymbolStore(tmp_path / "store")
    assert sorted(again.entries()) == [hex_id(1), hex_id(2)]
    again.index_path.write_text("{ not json")
    assert again.entries() == {}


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


def test_indexing_the_folders_that_specs_declare(tmp_path: Path) -> None:
    checkouts = tmp_path / "checkouts"
    write(checkouts / "app-x" / "deploy" / "host-build.toml", SPEC.encode())
    write(checkouts / "app-x" / "other.toml", b'name = "not a spec"\n')
    write(checkouts / "app-x" / ".git" / "host-build.toml", SPEC.encode())
    cache = tmp_path / "cache"
    folder = cache / "target" / "amd64-4096" / "debug-files" / "amd64"
    write(folder / "a.debug", elf(bytes.fromhex(hex_id(4))))
    write(cache / "target" / "arm64-16384" / "debug-files" / "amd64" / "x", b"no")
    (cache / "target" / "shared" / "debug-files" / "amd64").mkdir(parents=True)

    assert [path.name for path in host_specs(checkouts)] == ["host-build.toml"]
    found = declared_directories(host_specs(checkouts), [cache])
    assert folder in found
    assert all("shared" not in path.parts for path in found)

    store = SymbolStore(tmp_path / "store")
    lines: list[str] = []
    scan = index_declared(store, checkouts, [cache], lines.append)
    assert scan.added == [hex_id(4)]
    assert any("1 added" in line for line in lines)
    again = index_declared(store, checkouts, [cache])
    assert again.added == [] and again.existing == [hex_id(4)]
    # Nothing declared or nothing on disk: nothing happens.
    assert index_declared(store, tmp_path / "none", [cache]).added == []
