"""``piceli secrets protect|unprotect``: a credential's value in the macOS Keychain.

``security`` is a fake (``tests/fake_security.py``) and the store a scratch
directory. What matters: the value leaves the file, never shows in an
argument list or an output, every reader gets it back, and a Keychain that
does not answer is a refusal, never a fallback.
"""

from __future__ import annotations

import base64
import json
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

from piceli.artifacts.file_signing import load_signing_key, signing_principal
from piceli.dev.nix_inputs import load_git_token, save_git_token
from piceli.infra.machines import credentials
from piceli.infra.machines import secrets_backup as sb
from piceli.infra.machines.credential_parts import credential_report, load_parts
from piceli.infra.machines.credential_protection import protect, unprotect
from piceli.infra.machines.keys import NeededSecret
from piceli.infra.machines.model import InfraError
from piceli.infra.machines.provided import _stored_recipient, holders
from piceli.infra.machines.secrets_status import _Index, _state
from piceli.k8s.cli import app
from tests.fake_security import FakeSecurity, write_security

STATE_KEY = "state-passphrase-0123456789abcdef"
PAIR = {"access_key_id": "AKIDEXAMPLE", "secret_access_key": "s3-secret-0123456789"}

needs_age = pytest.mark.skipif(
    not (shutil.which("age") and shutil.which("age-keygen")), reason="age not on PATH"
)


@pytest.fixture
def keychain(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> FakeSecurity:
    monkeypatch.setenv("PICELI_CREDENTIALS_DIR", str(tmp_path / "credentials"))
    monkeypatch.setenv("PICELI_PROFILES_DIR", str(tmp_path / "profiles"))
    fake = write_security(tmp_path / "keychain")
    monkeypatch.setenv("PICELI_SECURITY", str(fake.path))
    return fake


def _run(*args: str) -> Any:
    return CliRunner().invoke(app, ["secrets", *args])


def _file(name: str) -> Path:
    return credentials.credentials_dir() / f"{name}.json"


def _refused(code: str, call: Any, *args: Any) -> InfraError:
    with pytest.raises(InfraError) as raised:
        call(*args)
    assert raised.value.code == code
    return raised.value


def test_protect_and_back_leaves_the_same_file(keychain: FakeSecurity) -> None:
    credentials.save_credential("edge", "state-key", STATE_KEY)
    before = (_file("edge").read_bytes(), _file("edge").stat().st_mtime)
    done = _run("protect", "edge")
    assert done.exit_code == 0, done.output
    assert json.loads(done.stdout)["state"] == "protected"

    encoded = base64.b64encode(json.dumps({"value": STATE_KEY}).encode()).decode()
    stored = _file("edge").read_text()
    for text in (stored, done.output, keychain.argv):
        assert STATE_KEY not in text and encoded not in text
    assert list(keychain.items.values()) == [encoded]
    assert _file("edge").stat().st_mode & 0o777 == 0o600
    assert _file("edge").stat().st_mtime == before[1]
    assert credentials.load_credential("edge", "state-key") == STATE_KEY
    # Another kind is refused without asking the Keychain.
    asked = keychain.argv
    _refused("infra-credential-invalid", credentials.load_credential, "edge", "s3-keys")
    assert keychain.argv == asked

    again = _run("protect", "edge")
    assert json.loads(again.stdout)["state"] == "already-protected"
    back = _run("unprotect", "edge")
    assert back.exit_code == 0 and STATE_KEY not in back.output
    assert json.loads(back.stdout)["keychain_item_removed"] is True
    assert (_file("edge").read_bytes(), _file("edge").stat().st_mtime) == before
    assert keychain.items == {}
    plain = _run("unprotect", "edge")
    assert json.loads(plain.stdout)["state"] == "not-protected"


def test_a_locked_or_missing_item_is_a_refusal(
    keychain: FakeSecurity, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    credentials.save_credential("edge", "state-key", STATE_KEY)
    protect("edge")
    pointer = _file("edge").read_bytes()
    keychain.mode("locked")
    load = credentials.load_credential
    _refused("infra-credential-locked", load, "edge", "state-key")
    _refused("infra-credential-locked", unprotect, "edge")
    _refused("infra-credential-locked", credentials.delete_credential, "edge")
    _refused(
        "infra-credential-locked",
        credentials.save_credential, "edge", "state-key", STATE_KEY + "2",
    )  # fmt: skip
    assert _file("edge").read_bytes() == pointer
    # A machine without a Keychain (a Linux build host).
    monkeypatch.setenv("PICELI_SECURITY", str(tmp_path / "absent"))
    _refused("infra-credential-locked", load, "edge", "state-key")
    monkeypatch.setenv("PICELI_SECURITY", str(keychain.path))
    keychain.clear()
    _refused("infra-credential-protected-missing", load, "edge", "state-key")
    shown = _run("delete", "edge", "--yes")
    assert shown.exit_code == 0 and not _file("edge").exists()


@pytest.mark.parametrize("mode", ["locked", "lossy"])
def test_a_failed_migration_keeps_the_plain_file(
    keychain: FakeSecurity, mode: str
) -> None:
    credentials.save_credential("edge", "state-key", STATE_KEY)
    before = _file("edge").read_bytes()
    keychain.mode(mode)
    done = _run("protect", "edge")
    assert done.exit_code == 2
    assert json.loads(done.stdout)["reason"] == "infra-credential-locked"
    assert STATE_KEY not in done.output
    assert _file("edge").read_bytes() == before
    assert keychain.items == {}


def test_what_cannot_be_protected_is_refused_unchanged(
    keychain: FakeSecurity, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    credentials.save_credential("boot", "user-data", "#!/bin/sh\n" + "x" * 5000)
    credentials.save_credential("cache", "s3-keys", "AKIDEXAMPLE:s3-secret-0123456789")
    credentials.save_credential("edge", "state-key", STATE_KEY)
    before = {p: p.read_bytes() for p in credentials.credentials_dir().iterdir()}
    for name in ("boot", "cache"):
        _refused("infra-credential-protect-refused", protect, name)
    _refused("infra-credential-missing", protect, "nope")
    monkeypatch.setenv("PICELI_SECURITY", str(tmp_path / "absent"))
    _refused("infra-credential-protect-refused", protect, "edge")
    assert before == {
        p: p.read_bytes() for p in credentials.credentials_dir().iterdir()
    }
    assert keychain.items == {}


def test_every_write_stays_protected_and_delete_removes_the_item(
    keychain: FakeSecurity,
) -> None:
    credentials.save_parts("cache", "s3", PAIR)
    protect("cache")
    asked = keychain.argv
    report = credential_report("cache")
    assert report["complete"] and report["stored"] == 2
    assert keychain.argv == asked  # told from the pointer, not unlocked
    assert load_parts("cache") == PAIR
    credentials.save_parts("cache", "s3", {**PAIR, "secret_access_key": "rotated-1"})
    assert "rotated-1" not in _file("cache").read_text()
    assert len(keychain.items) == 1
    assert credentials.load_credential("cache", "s3-keys") == "AKIDEXAMPLE:rotated-1"
    credentials.delete_credential("cache")
    assert keychain.items == {} and not _file("cache").exists()


def test_public_fields_stay_readable(keychain: FakeSecurity) -> None:
    save_git_token("git", "github.com", "builder", "git-token-0123456789")
    protect("git")
    assert load_git_token("git") == {
        "host": "github.com", "username": "builder", "token": "git-token-0123456789",
    }  # fmt: skip
    made = _run(
        "signing-key", "release", "--generate", "--principal", "rel@example.org"
    )
    protect("release")
    assert signing_principal("release") == ("rel@example.org", True)
    assert load_signing_key("release")[1] == json.loads(made.stdout)["public_key"]


def test_a_locked_identity_is_not_taken_for_a_damaged_one(
    keychain: FakeSecurity,
) -> None:
    made = _run("age", "web-1-age", "--generate")
    assert made.exit_code == 0, made.output
    credentials.save_credential("edge", "state-key", STATE_KEY)
    protect("web-1-age")
    protect("edge")
    assert _stored_recipient("web-1-age")[1] is None
    secret = NeededSecret("edge", "state-key", "piceli", "", "")
    assert _state(secret, _Index()) == ("present", None)
    keychain.mode("locked")
    _refused("infra-credential-locked", _stored_recipient, "web-1-age")
    _refused("infra-credential-locked", holders, {})
    # Status never calls it damaged: setup would offer to replace the key.
    state, detail = _state(secret, _Index())
    assert state == "present" and "locked" in str(detail)


@needs_age
def test_a_backup_holds_the_value_and_a_restore_says_it_is_plain(
    keychain: FakeSecurity, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    credentials.save_credential("edge", "state-key", STATE_KEY)
    plain = _file("edge").read_bytes()
    protect("edge")
    key = tmp_path / "backup.key"
    subprocess.run(["age-keygen", "-o", str(key)], check=True, capture_output=True)
    public = subprocess.run(
        ["age-keygen", "-y", str(key)], check=True, capture_output=True, text=True
    ).stdout.strip()
    target = tmp_path / "store.age"
    options = ("--to", str(target), "--recipient", public, "--single-recipient")

    keychain.mode("locked")
    locked = _run("backup", *options)
    assert json.loads(locked.stdout)["reason"] == "infra-credential-locked"
    assert not target.exists()
    keychain.mode("")
    done = _run("backup", *options)
    assert done.exit_code == 0 and STATE_KEY not in done.output
    _, files = sb.parse_archive(sb.decrypt(target, key)[0])
    assert files["credentials/edge.json"][0] == plain

    # Here: identical, though the file is a pointer. Changed: it stays protected.
    same = json.loads(_run("restore", str(target), "--identity", str(key)).stdout)
    assert [e["name"] for e in same["identical"]] == ["edge"]
    credentials.save_credential("edge", "state-key", STATE_KEY + "-new")
    plan = json.loads(_run("restore", str(target), "--identity", str(key)).stdout)
    assert [e["name"] for e in plan["differ"]] == ["edge"]
    back = _run("restore", str(target), "--identity", str(key),
                "--approve", plan["digest"])  # fmt: skip
    assert back.exit_code == 0, back.output
    assert json.loads(back.stdout)["unprotected"] == []
    assert STATE_KEY not in _file("edge").read_text()
    assert credentials.load_credential("edge", "state-key") == STATE_KEY

    # Another machine, without a Keychain.
    monkeypatch.setenv("PICELI_CREDENTIALS_DIR", str(tmp_path / "other"))
    monkeypatch.setenv("PICELI_SECURITY", str(tmp_path / "absent"))
    moved = _run("restore", str(target), "--identity", str(key))
    assert moved.exit_code == 0, moved.output
    assert json.loads(moved.stdout)["unprotected"] == ["edge"]
    assert _file("edge").read_bytes() == plain


@needs_age
def test_an_archived_pointer_replaces_nothing(
    keychain: FakeSecurity, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An older Piceli backs a protected credential up as its pointer."""
    credentials.save_credential("edge", "state-key", STATE_KEY)
    protect("edge")
    monkeypatch.setattr(sb, "_whole", lambda entry, data: data)
    key = tmp_path / "backup.key"
    subprocess.run(["age-keygen", "-o", str(key)], check=True, capture_output=True)
    public = subprocess.run(
        ["age-keygen", "-y", str(key)], check=True, capture_output=True, text=True
    ).stdout.strip()
    target = tmp_path / "store.age"
    sb.backup(target, [public], single_recipient=True)
    monkeypatch.undo()
    monkeypatch.setenv("PICELI_CREDENTIALS_DIR", str(tmp_path / "credentials"))
    monkeypatch.setenv("PICELI_PROFILES_DIR", str(tmp_path / "profiles"))
    monkeypatch.setenv("PICELI_SECURITY", str(keychain.path))
    credentials.save_credential("edge", "state-key", STATE_KEY + "-new")
    plan = sb.restore(target, key)
    assert plan["without_value"] == ["edge"] and plan["differ"] == []
    done = sb.restore(target, key, plan["digest"])
    assert done["without_value"] == ["edge"]
    assert credentials.load_credential("edge", "state-key") == STATE_KEY + "-new"
