"""Acceptance: ``piceli approve`` in a real terminal, with real SSH keys."""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from piceli.approval.keys import approver_of, parse_approvers
from piceli.approval.request import FIELDS, encode
from tests.terminal import in_terminal

pytestmark = pytest.mark.skipif(
    shutil.which("ssh-keygen") is None, reason="needs ssh-keygen"
)
PASSPHRASE = "correct horse"


class Person:
    def __init__(self, folder: Path) -> None:
        self.folder = folder
        self.request = folder / "request.json"
        self.write()

    def write(self, **changed) -> None:
        value = {
            **{key: kind() for key, kind in FIELDS.items()},
            "schema": "piceli.approval-request.v1",
            "id": "a" * 32,
            "server": "b" * 32,
            "plan_hash": "c" * 64,
            "name": "shop",
            "intent": "apply",
            "created_at": datetime.now(UTC).isoformat(),
            "expires_at": (datetime.now(UTC) + timedelta(minutes=15)).isoformat(),
            "changes": [
                {
                    "operation": "create",
                    "api_version": "v1",
                    "kind": "ConfigMap",
                    "name": "settings",
                    "object": {"kind": "ConfigMap", "data": {"mode": "blue"}},
                }
            ],
            **changed,
        }
        self.request.write_bytes(encode(value))

    def key(self, passphrase: str = PASSPHRASE, kind: str = "ed25519") -> Path:
        path = self.folder / "key"
        subprocess.run(
            ["ssh-keygen", "-q", "-t", kind, "-N", passphrase, "-f", str(path)],
            check=True,
            timeout=60,
        )
        return path

    def command(self, key: Path) -> list[str]:
        return [
            *(sys.executable, "-m", "piceli", "approve"),
            *(str(self.request), "--key", str(key)),
        ]

    def approve(self, key: Path, *answers: tuple[str, str]) -> tuple[int, str]:
        return in_terminal(self.command(key), answers, env=os.environ)

    @property
    def signature(self) -> Path:
        return self.request.with_suffix(".sig")


NAME = ("to approve all of this", "shop")
SECRET = ("passphrase", PASSPHRASE)


@pytest.fixture
def person(tmp_path):
    return Person(tmp_path)


def test_a_person_reads_types_the_name_and_signs(person):
    key = person.key()
    code, shown = person.approve(key, NAME, SECRET)
    assert code == 0, shown
    assert "CREATE ConfigMap/settings" in shown
    assert "mode: blue" in shown
    approvers = parse_approvers("alice " + key.with_suffix(".pub").read_text())
    data = person.request.read_bytes()
    assert approver_of(person.signature.read_text(), data, approvers).who == "alice"


def test_a_key_in_the_ssh_agent_still_asks(person):
    """An agent that holds the key would sign without asking anybody."""
    key = person.key()
    code, shown = person.approve(key, NAME, ("passphrase", "wrong"))
    assert code == 2, shown
    assert "approval-sign-failed" in shown
    assert not person.signature.exists()


@pytest.mark.parametrize("answer", ["", "y", "other"])
def test_anything_but_the_name_approves_nothing(person, answer):
    code, shown = person.approve(person.key(), (NAME[0], answer))
    assert code == 2
    assert "approval-declined" in shown
    assert not person.signature.exists()


def test_a_key_without_a_passphrase_is_refused(person):
    code, shown = person.approve(person.key(""))
    assert code == 2
    assert "approval-key-unprotected" in shown


def test_a_key_that_cannot_approve_is_refused(person):
    code, shown = person.approve(person.key("", kind="ecdsa"))
    assert code == 2
    assert "approval-sign-failed" in shown


def test_without_a_terminal_nothing_is_signed(person):
    done = subprocess.run(
        person.command(person.key()),
        input="shop\n",
        capture_output=True,
        text=True,
        timeout=90,
        check=False,
    )
    assert done.returncode == 2
    assert "approval-needs-terminal" in done.stdout
    assert not person.signature.exists()


def test_an_expired_request_an_empty_one_and_another_file_are_refused(person):
    key = person.key()
    person.write(expires_at="2026-01-01T00:00:00+00:00")
    assert "approval-expired" in person.approve(key)[1]
    person.write(changes=[])
    assert "approval-nothing" in person.approve(key)[1]
    person.request.write_text("{}\n")
    assert "approval-request-invalid" in person.approve(key)[1]
