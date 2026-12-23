"""Commands the next version removes: they still work, warn and say what to use."""

from __future__ import annotations

import json
import re
import shlex
from pathlib import Path

import pytest
from typer.testing import CliRunner

from piceli import retiring
from piceli.cli_contract import COMMANDS, CORE_COMMANDS, help_tree
from piceli.k8s.cli import app
from piceli.maintenance import heavy

RETIRED_COMMANDS = [
    name for name in retiring.RETIRING if not name.isupper() and "--" not in name
]


def test_every_command_of_the_two_groups_is_listed() -> None:
    groups = {name for name in COMMANDS if name.split()[0] in {"operator", "heavy"}}
    assert groups <= set(RETIRED_COMMANDS)
    assert set(RETIRED_COMMANDS) <= set(COMMANDS)


def test_no_core_command_is_removed() -> None:
    assert not set(RETIRED_COMMANDS) & set(CORE_COMMANDS)


def test_a_retiring_command_still_works_and_keeps_stdout_as_json(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(heavy.DIR_ENV, str(tmp_path))
    result = CliRunner().invoke(app, ["heavy", "status", "--json"])
    assert result.exit_code == 0
    assert json.loads(result.stdout)["state"] == "free"
    assert retiring.warning("heavy status") in result.stderr


@pytest.mark.parametrize("name", RETIRED_COMMANDS)
def test_help_json_says_when_and_what_instead(name: str) -> None:
    text = json.dumps(help_tree())
    assert json.dumps(retiring.notice(name))[1:-1] in text


def test_operator_warns_before_a_refusal(tmp_path: Path) -> None:
    command = f"operator restore --archive-file {tmp_path / 'junk'} --destination d"
    (tmp_path / "junk").write_text("no archive")
    result = CliRunner().invoke(app, shlex.split(command))
    assert result.exit_code == 2
    assert retiring.warning("operator restore") in result.stderr


def test_the_lock_of_piceli_s_own_builds_warns_only_when_enabled(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.delenv(heavy.ENABLE_ENV, raising=False)
    monkeypatch.delenv(heavy.HELD_ENV, raising=False)
    with heavy.section("build x", state_dir=tmp_path):
        pass
    assert capsys.readouterr().err == ""
    monkeypatch.setenv(heavy.ENABLE_ENV, "1")
    with heavy.section("build x", state_dir=tmp_path):
        pass
    assert "`PICELI_HEAVY_LOCK` will be removed" in capsys.readouterr().err


def test_every_command_named_as_a_replacement_exists() -> None:
    named = {
        match
        for text in retiring.RETIRING.values()
        for match in re.findall(r"`piceli ([a-z]+(?: [a-z]+)?)", text)
    }
    missing = {
        name
        for name in named
        if name not in COMMANDS and not any(c.startswith(f"{name} ") for c in COMMANDS)
    }
    assert named and not missing
