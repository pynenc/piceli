"""age encryption, sops files and the re-wrap of a provided secret (0.109.0)."""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

from piceli.hosts import agent
from piceli.hosts.age import (
    AgeError,
    decrypt,
    encrypt,
    generate_identity,
    recipient,
    rewrap_stanzas,
)
from piceli.infra.machines import sops_files
from piceli.infra.machines.sops_files import SopsFileError

needs_age = pytest.mark.skipif(shutil.which("age") is None, reason="needs age")
needs_sops = pytest.mark.skipif(shutil.which("sops") is None, reason="needs sops")


@pytest.mark.parametrize("size", [0, 1, 32, 65536, 65537, 140000])
def test_encrypt_decrypt_round_trip(size: int) -> None:
    identities = [generate_identity(), generate_identity()]
    payload = os.urandom(size)
    armored = encrypt(payload, [recipient(i) for i in identities])
    assert armored.startswith("-----BEGIN AGE ENCRYPTED FILE-----")
    for identity in identities:
        assert decrypt(armored, [identity]) == payload


def test_decrypt_refuses_other_identity_and_tampering() -> None:
    identity = generate_identity()
    armored = encrypt(b"data key", [recipient(identity)])
    with pytest.raises(AgeError, match="no identity opens it"):
        decrypt(armored, [generate_identity()])
    lines = armored.splitlines()
    body = lines[1]
    lines[1] = ("A" if body[0] != "A" else "B") + body[1:]
    with pytest.raises(AgeError):
        decrypt("\n".join(lines), [identity])


def test_rewrap_stanzas_opens_with_any_identity() -> None:
    old, new = generate_identity(), generate_identity()
    stanzas = [encrypt(b"k" * 32, [recipient(generate_identity())])]
    stanzas.append(encrypt(b"k" * 32, [recipient(old)]))
    entries = rewrap_stanzas(stanzas, [old], [recipient(new)])
    assert [e["recipient"] for e in entries] == [recipient(new)]
    assert decrypt(entries[0]["enc"], [new]) == b"k" * 32
    with pytest.raises(AgeError):
        rewrap_stanzas(stanzas, [generate_identity()], [recipient(new)])


def test_host_agent_rewrap_matches_the_library() -> None:
    host, new = generate_identity(), generate_identity()
    stanza = encrypt(b"d" * 32, [recipient(host)])
    key_text = f"# created by piceli\n# public key: {recipient(host)}\n{host}\n"
    result = agent.rewrap(
        {"stanzas": [stanza], "recipients": [recipient(new)]}, key_text
    )
    (entry,) = result["entries"]
    assert entry["recipient"] == recipient(new)
    assert decrypt(entry["enc"], [new]) == b"d" * 32
    with pytest.raises(agent.RewrapError):
        agent.rewrap(
            {"stanzas": [stanza], "recipients": [recipient(new)]},
            f"{generate_identity()}\n",
        )
    with pytest.raises(agent.RewrapError):
        agent.rewrap({"stanzas": "x"}, key_text)


@needs_age
def test_interoperates_with_the_age_binary(tmp_path: Path) -> None:
    identity = generate_identity()
    keys = tmp_path / "keys.txt"
    keys.write_text(identity + "\n")
    armored = encrypt(b"from piceli", [recipient(identity)])
    out = subprocess.run(
        ["age", "-d", "-i", str(keys)],
        input=armored.encode(),
        capture_output=True,
        check=True,
    )
    assert out.stdout == b"from piceli"
    made = subprocess.run(
        ["age", "-a", "-r", recipient(identity)],
        input=b"from age",
        capture_output=True,
        check=True,
    )
    assert decrypt(made.stdout.decode(), [identity]) == b"from age"


def _fake_sops_file(path: Path, recipients: list[str], key: bytes) -> None:
    body = {
        "password": "ENC[AES256_GCM,data:abc,iv:def,tag:ghi,type:str]",
        "sops": {
            "age": [{"recipient": r, "enc": encrypt(key, [r])} for r in recipients],
            "lastmodified": "2026-12-09T00:00:00Z",
            "mac": "ENC[AES256_GCM,data:mac,iv:x,tag:y,type:str]",
            "version": "3.13.3",
        },
    }
    path.write_text(yaml.safe_dump(body, sort_keys=False))


def test_inspect_and_add_recipients_keep_everything_else(tmp_path: Path) -> None:
    owner, new = generate_identity(), generate_identity()
    path = tmp_path / "secrets" / "mail.yaml"
    path.parent.mkdir()
    _fake_sops_file(path, [recipient(owner)], b"k" * 32)
    before = yaml.safe_load(path.read_text())
    found = sops_files.inspect(path)
    assert found.exists and found.keys == ("password",)
    assert found.recipients == (recipient(owner),)

    added = sops_files.add_recipients(path, [recipient(new)], [owner])
    assert added == [recipient(new)]
    after = yaml.safe_load(path.read_text())
    assert after["password"] == before["password"]
    assert after["sops"]["mac"] == before["sops"]["mac"]
    assert after["sops"]["lastmodified"] == before["sops"]["lastmodified"]
    assert sops_files.inspect(path).recipients == (recipient(owner), recipient(new))
    assert decrypt(sops_files.stanzas(path)[1], [new]) == b"k" * 32
    assert sops_files.add_recipients(path, [recipient(new)], [owner]) == []
    with pytest.raises(SopsFileError) as refused:
        sops_files.add_recipients(
            path, [recipient(generate_identity())], [generate_identity()]
        )
    assert refused.value.code == "sops-rewrap-failed"


def test_inspect_missing_and_invalid(tmp_path: Path) -> None:
    missing = sops_files.inspect(tmp_path / "none.yaml")
    assert not missing.exists and missing.keys == () and missing.recipients == ()
    plain = tmp_path / "plain.yaml"
    plain.write_text("password: clear\n")
    with pytest.raises(SopsFileError) as refused:
        sops_files.inspect(plain)
    assert refused.value.code == "sops-file-invalid"


def test_local_identities_reads_env_and_key_file(tmp_path: Path) -> None:
    one, two = generate_identity(), generate_identity()
    keys = tmp_path / "keys.txt"
    keys.write_text(f"# public key: {recipient(two)}\n{two}\nnot a key\n")
    found = sops_files.local_identities(
        {"SOPS_AGE_KEY": one, "SOPS_AGE_KEY_FILE": str(keys), "HOME": str(tmp_path)}
    )
    assert one in found and two in found
    assert sops_files.local_identities({"HOME": str(tmp_path / "nobody")}) == []


@needs_sops
def test_encrypt_file_then_rewrap_decrypts_with_sops(tmp_path: Path) -> None:
    host, owner, new = generate_identity(), generate_identity(), generate_identity()
    (tmp_path / ".sops.yaml").write_text(
        "creation_rules:\n  - encrypted_regex: '^nothing$'\n"
        f"    age: {recipient(generate_identity())}\n"
    )
    path = tmp_path / "secrets" / "mail.yaml"
    sops_files.encrypt_file(
        path, {"password": "s3cret-value"}, [recipient(host), recipient(owner)]
    )
    assert "s3cret-value" not in path.read_text()
    assert sops_files.inspect(path).recipients == (recipient(host), recipient(owner))
    sops_files.add_recipients(path, [recipient(new)], [owner])
    keys = tmp_path / "new.txt"
    keys.write_text(new + "\n")
    out = subprocess.run(
        ["sops", "decrypt", str(path)],
        env={"PATH": os.environ["PATH"], "SOPS_AGE_KEY_FILE": str(keys)},
        capture_output=True,
        check=True,
    )
    assert yaml.safe_load(out.stdout) == {"password": "s3cret-value"}
