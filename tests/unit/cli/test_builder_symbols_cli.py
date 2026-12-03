"""0.100.0: ``piceli builder symbols list|pin|prune|index`` and the serve flags."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from typer.testing import CliRunner

from piceli.k8s.cli import app
from tests.unit.symbols_support import elf, hex_id


def run(*argv: str) -> tuple[int, Any]:
    result = CliRunner().invoke(app, ["builder", "symbols", *argv, "--json"])
    lines = result.stdout.strip().splitlines()
    return result.exit_code, json.loads(lines[0]) if lines else None


def folder_with(root: Path, seeds: range) -> Path:
    folder = root / "debug"
    folder.mkdir(parents=True)
    for seed in seeds:
        (folder / f"{seed}.debug").write_bytes(elf(bytes.fromhex(hex_id(seed))))
    (folder / "notes.txt").write_text("not elf")
    return folder


def test_index_list_pin_and_prune(tmp_path: Path) -> None:
    state = str(tmp_path / "state")
    folder = folder_with(tmp_path, range(1, 5))
    code, body = run("index", str(folder), "--state-dir", state)
    assert code == 0
    assert body["added"] == [hex_id(n) for n in range(1, 5)]
    assert body["skipped"] == 1
    code, body = run("index", str(folder), "--state-dir", state)
    assert body["added"] == [] and len(body["existing"]) == 4  # a no-op

    code, body = run("list", "--state-dir", state)
    assert code == 0
    assert sorted(row["id"] for row in body["symbols"]) == [
        hex_id(n) for n in range(1, 5)
    ]

    assert run("pin", hex_id(1), "--ref", "release:1.0", "--state-dir", state)[0] == 0
    code, body = run("prune", "--keep", "1", "--dry-run", "--state-dir", state)
    assert code == 0 and len(body["removed"]) == 2 and body["dry_run"] is True
    assert hex_id(1) not in body["removed"]
    code, body = run("prune", "--keep", "1", "--state-dir", state)
    assert len(body["removed"]) == 2
    code, body = run("list", "--state-dir", state)
    kept = {row["id"]: row for row in body["symbols"]}
    assert len(kept) == 2 and kept[hex_id(1)]["pinned"] is True
    assert kept[hex_id(1)]["refs"] == ["release:1.0"]


def test_pin_refuses_a_bad_or_unknown_id(tmp_path: Path) -> None:
    state = str(tmp_path / "state")
    code, body = run("pin", "nope", "--state-dir", state)
    assert code == 2 and body["reason"] == "symbols-invalid"
    code, body = run("pin", hex_id(1), "--state-dir", state)
    assert code == 2 and body["reason"] == "symbols-invalid"


def test_serve_refuses_a_bad_symbols_port_before_anything_else() -> None:
    for argv in (
        ["--symbols-port", "http"],
        ["--symbols-port", "70000"],
        ["--symbols-port", "10.0.0.1:8002", "--symbols-bind", "10.0.0.2"],
        ["--symbols-bind", "10.0.0.2"],
    ):
        result = CliRunner().invoke(
            app, ["builder", "serve", "--cluster", "no_such_module:c", *argv]
        )
        assert result.exit_code == 2, argv
        assert json.loads(result.stdout.strip().splitlines()[0])["reason"] == (
            "symbols-invalid"
        ), argv
