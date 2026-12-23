"""Signed approvals: which signatures count."""

from __future__ import annotations

import shutil
import subprocess

import pytest

from piceli.approval.keys import (
    PURPOSE,
    ApprovalError,
    approver_of,
    parse_approvers,
    read_approvers,
)
from tests.approval_keys import hardware, hardware_ecdsa, plain

DATA = b"a request\n"
KINDS = {"plain": plain, "hardware": hardware, "hardware-ecdsa": hardware_ecdsa}


@pytest.fixture(params=sorted(KINDS))
def key(request):
    return KINDS[request.param]()


def refused(code: str, armored: str, key, data: bytes = DATA) -> None:
    with pytest.raises(ApprovalError) as error:
        approver_of(armored, data, parse_approvers(key.line()))
    assert error.value.code == code


def test_an_approvers_signature_counts(key):
    approvers = parse_approvers(f"{plain().line('bob')}\n\n# x\n{key.line('alice')}\n")
    assert approver_of(key.sign(DATA), DATA, approvers).who == "alice"


def test_openssh_agrees(key, tmp_path):
    """Our test signatures are real ones: OpenSSH accepts them too."""
    ssh_keygen = shutil.which("ssh-keygen")
    if ssh_keygen is None:
        pytest.skip("needs ssh-keygen")
    (tmp_path / "list").write_text(key.line("alice") + "\n")
    (tmp_path / "sig").write_text(key.sign(DATA))
    done = subprocess.run(
        [ssh_keygen, "-Y", "verify", "-f", str(tmp_path / "list"), "-I", "alice"]
        + ["-n", PURPOSE, "-s", str(tmp_path / "sig")],
        input=DATA,
        capture_output=True,
        check=False,
        timeout=60,
    )
    assert done.returncode == 0, done.stderr
    assert parse_approvers(key.line())[0].fingerprint.encode() in done.stdout


def test_other_data_another_key_and_another_purpose_do_not_count(key):
    refused("approval-invalid", key.sign(DATA), key, b"another request\n")
    refused("approval-invalid", type(key).sign(plain(), DATA), key)
    refused("approval-invalid", key.sign(DATA, purpose="file"), key)
    refused("approval-invalid", key.sign(DATA, purpose="git"), key)


def test_bytes_after_the_end_and_nonsense_do_not_count(key):
    refused("approval-invalid", key.sign(DATA, tail=b"x"), key)
    for text in (
        "",
        "yes",
        "-----BEGIN SSH SIGNATURE-----\n-----END SSH SIGNATURE-----",
    ):
        refused("approval-invalid", text, key)


@pytest.mark.parametrize("make", [hardware, hardware_ecdsa])
def test_a_hardware_key_that_nobody_touched_does_not_count(make):
    key = make()
    refused("approval-not-touched", key.sign(DATA, flags=0), key)


@pytest.mark.parametrize(
    "line",
    [
        "",
        "# nobody",
        "alice",
        "alice ssh-ed25519",
        "alice ssh-ed25519 AAAA",
        "alice ssh-rsa AAAAB3NzaC1yc2E=",
        "*  {key}",
        "alice,bob {key}",
        "alice cert-authority {key}",
        'alice valid-before="20300101" {key}',
        'alice namespaces="file" {key}',
    ],
)
def test_a_list_that_cannot_be_honoured_is_refused(line):
    text = line.replace("{key}", plain().line("x").removeprefix("x "))
    with pytest.raises(ApprovalError) as error:
        parse_approvers(text)
    assert error.value.code == "approvers-invalid"


def test_the_purpose_option_is_understood():
    key = plain()
    line = key.line("alice", f'namespaces="{PURPOSE}"')
    assert approver_of(key.sign(DATA), DATA, parse_approvers(line)).who == "alice"


def test_hardware_keys_only(tmp_path):
    path = tmp_path / "approvers"
    path.write_text(f"{hardware().line('alice')}\n")
    assert read_approvers(path, hardware_only=True)[0].hardware
    path.write_text(f"{hardware().line('alice')}\n{plain().line('bob')}\n")
    with pytest.raises(ApprovalError, match="bob"):
        read_approvers(path, hardware_only=True)
