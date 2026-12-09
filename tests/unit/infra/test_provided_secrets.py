"""Secrets a person provides, as sops files (0.109.0).

A ``Provided`` declares a value only a person can make (a provider's SMTP
token). ``piceli secrets provide`` writes its sops file from public keys,
``secrets status`` shows one row per declaration (present, missing,
incomplete, rewrap), ``secrets rewrap`` adds a new consumer without anyone
typing a value, and ``setup`` walks them after the generated keys. The
status reads the file without decrypting, so most tests write plain YAML
fixtures with a ``sops.age`` list; one test does the real round trip when
the ``sops`` binary is on PATH.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest
import yaml
from typer.testing import CliRunner

from piceli.dev.nix import generate_key, public_key
from piceli.hosts.age import generate_identity, recipient
from piceli.infra import Branch, Cluster, NixCache, NixHost
from piceli.infra.machines import credentials, sops_files
from piceli.infra.machines.keys import needed_secrets
from piceli.infra.machines.model import InfraError
from piceli.infra.machines.provided import (
    Provided,
    check,
    gitops_age_identity,
    holders,
    resolve,
)
from piceli.infra.machines.sops_files import SopsFileError
from piceli.k8s.cli import app

needs_sops = pytest.mark.skipif(shutil.which("sops") is None, reason="needs sops")

#: Fixed test identities (never real keys): the owner's, a host's, a cluster's.
OWNER = generate_identity()
HOST_ID = generate_identity()
CLUSTER_ID = generate_identity()
USER = "relay-user@example.org"
TOKEN = "smtp-token-" + "t" * 24

MODULE = """
from piceli.infra import Branch, Cluster, NixCache, NixHost, Provided

cache = NixCache({public!r}, url="file:///srv/nix-cache")
host = NixHost(
    "web-1", server="ssh://root@web-1.example.org", flake=".#web-1",
    follow=Branch("main"), cache=cache, age_identity="web-1-age",
)
cluster = Cluster("a-cluster", api="https://a-cluster.example.org:6443",
                  credentials="a-cluster")
mail = Provided(
    "mail", keys=["smtp_user", "smtp_token"], purpose="mail relay login",
    consumers={consumers}, recipients=[{owner!r}],
)
"""


def _module(
    homes: Path, consumers: str = "[host, cluster]", name: str = "shop.py"
) -> str:
    key = generate_key("example-cache-1")
    credentials.save_credential("example-cache-1", "nix-signing-key", key)
    path = homes / name
    path.write_text(
        MODULE.format(
            public=public_key(key), consumers=consumers, owner=recipient(OWNER)
        )
    )
    return str(path)


def _store_identities(*, cluster: bool = True) -> None:
    credentials.save_credential("web-1-age", "age-identity", HOST_ID)
    if cluster:
        credentials.save_credential(
            gitops_age_identity("a-cluster"), "age-identity", CLUSTER_ID
        )


def _sops_fixture(path: Path, keys: list[str], identities: list[str]) -> None:
    """A sops-shaped file (no real encryption): what the status reads."""
    body: dict[str, Any] = dict.fromkeys(
        keys, "ENC[AES256_GCM,data:eA==,iv:aQ==,tag:dA==,type:str]"
    )
    body["sops"] = {
        "age": [
            {
                "recipient": recipient(identity),
                "enc": "-----BEGIN AGE ENCRYPTED FILE-----\nZml4dHVyZQ==\n"
                "-----END AGE ENCRYPTED FILE-----\n",
            }
            for identity in identities
        ],
        "mac": "ENC[AES256_GCM,data:bQ==,iv:aQ==,tag:dA==,type:str]",
        "version": "3.9.0",
    }
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(yaml.safe_dump(body, sort_keys=False))


def _mail_file(homes: Path) -> Path:
    return homes / "secrets" / "mail.yaml"


def _run(*args: str, input: str | None = None) -> Any:
    return CliRunner().invoke(app, ["secrets", *args], input=input)


def _rows(body: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {(row["name"], row["kind"]): row for row in body["secrets"]}


def _lines(stdout: str) -> list[dict[str, Any]]:
    return [json.loads(line) for line in stdout.splitlines()]


def _host(**overrides: Any) -> NixHost:
    values: dict[str, Any] = {
        "server": "ssh://root@web-1.example.org",
        "flake": ".#web-1",
        "follow": Branch("main"),
        "cache": NixCache(public_key(generate_key("c-1")), url="file:///srv/c"),
        "age_identity": "web-1-age",
    }
    return NixHost("web-1", **{**values, **overrides})


def _cluster() -> Cluster:
    return Cluster("a-cluster", api="https://a-cluster.example.org:6443",
                   credentials="a-cluster")  # fmt: skip


# ------------------------------------------------------------- declaration


def test_a_provided_secret_defaults_next_to_its_module() -> None:
    owner = recipient(OWNER)
    mail = Provided("mail", recipients=[owner])
    assert mail.keys == ("value",)
    assert mail.file == "secrets/mail.yaml"
    assert mail.base == Path(__file__).resolve().parent
    assert mail.path == Path(__file__).resolve().parent / "secrets" / "mail.yaml"
    assert mail.describe() == {
        "kind": "provided", "name": "mail", "keys": ["value"], "purpose": "",
        "file": "secrets/mail.yaml", "consumers": [], "recipients": [owner],
    }  # fmt: skip


def test_piceli_infra_exports_provided() -> None:
    import piceli.infra

    assert piceli.infra.Provided is Provided
    assert "Provided" in piceli.infra.__all__


def test_consumers_describe_their_identities() -> None:
    owner = recipient(OWNER)
    mail = Provided(
        "mail", consumers=[_host(), _cluster(), owner], file="conf/mail.yml"
    )
    assert mail.file == "conf/mail.yml"
    assert mail.describe()["consumers"] == [
        {"label": "web-1", "kind": "host", "identity": "web-1-age"},
        {"label": "a-cluster", "kind": "cluster", "identity": "a-cluster-gitops-age"},
        {"label": f"{owner[:10]}...{owner[-4:]}", "kind": "recipient",
         "identity": None},
    ]  # fmt: skip


@pytest.mark.parametrize(
    "overrides",
    [
        pytest.param({"name": "Mail!"}, id="name"),
        pytest.param({"keys": []}, id="no-keys"),
        pytest.param({"keys": "token"}, id="keys-text"),
        pytest.param({"keys": ["a", "a"]}, id="repeated-key"),
        pytest.param({"keys": ["sops"]}, id="sops-key"),
        pytest.param({"keys": ["db.password"]}, id="dotted-key"),
        pytest.param({"recipients": []}, id="nobody"),
        pytest.param({"recipients": ["age1notarecipient"]}, id="bad-recipient"),
        pytest.param({"consumers": [object()]}, id="bad-consumer"),
        pytest.param({"consumers": ["AGE1QQQQ"]}, id="bad-consumer-text"),
        pytest.param({"file": "/etc/mail.yaml"}, id="absolute-file"),
        pytest.param({"file": "../mail.yaml"}, id="parent-file"),
        pytest.param({"file": "secrets/mail.json"}, id="not-yaml"),
        pytest.param({"purpose": 3}, id="purpose"),
    ],
)
def test_a_malformed_declaration_is_refused(overrides: dict[str, Any]) -> None:
    values: dict[str, Any] = {"name": "mail", "recipients": [recipient(OWNER)]}
    with pytest.raises(InfraError) as caught:
        Provided(**{**values, **overrides})
    assert caught.value.code == "provided-invalid"


def test_a_host_without_an_age_identity_cannot_consume() -> None:
    with pytest.raises(InfraError, match="age_identity") as caught:
        Provided("mail", consumers=[_host(age_identity=None)])
    assert caught.value.code == "provided-invalid"


def test_sops_binds_one_key_like_a_hand_written_source() -> None:
    mail = Provided("mail", keys=["smtp_user", "smtp_token"],
                    recipients=[recipient(OWNER)])  # fmt: skip
    spec = mail.sops("smtp_token", timeout_seconds=10)
    assert spec.type == "sops"
    assert spec.file == Path("secrets/mail.yaml")
    assert spec.key == ("smtp_token",)
    assert spec.timeout_seconds == 10
    with pytest.raises(InfraError, match="name one"):
        mail.sops()
    with pytest.raises(InfraError, match="no key"):
        mail.sops("password")
    single = Provided("token", recipients=[recipient(OWNER)])
    assert single.sops().key == ("value",)


def test_needed_secrets_add_the_consumers_identities_once() -> None:
    host = _host()
    mail = Provided("mail", consumers=[host, _cluster()])
    found = needed_secrets(host, mail)
    ages = [s for s in found if s.kind == "age-identity"]
    assert [s.name for s in ages] == ["web-1-age", "a-cluster-gitops-age"]
    controller = ages[1]
    assert controller.setup == "piceli secrets age a-cluster-gitops-age --generate"
    assert "piceli-sops-age" in (controller.where or "")
    assert not [s for s in found if s.name == "mail"]


def test_resolve_reads_recipients_from_the_store(homes: Path) -> None:
    credentials.save_credential("web-1-age", "age-identity", HOST_ID)
    mail = Provided("mail", consumers=[_host(), _cluster()],
                    recipients=[recipient(OWNER)])  # fmt: skip
    found = resolve(mail)
    assert [(c.label, c.kind, c.identity, c.recipient, c.problem) for c in found] == [
        ("web-1", "host", "web-1-age", recipient(HOST_ID), None),
        ("a-cluster", "cluster", "a-cluster-gitops-age", None, "missing"),
        (found[2].label, "recipient", None, recipient(OWNER), None),
    ]


def test_holders_are_the_stored_age_identities(
    homes: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(sops_files, "local_identities", lambda environ: [OWNER])
    _store_identities()
    credentials.save_credential("web-1-state", "state-key", "p" * 32)
    assert holders({}) == [OWNER, CLUSTER_ID, HOST_ID]


# ------------------------------------------------------------- status


def test_status_without_a_file_says_missing_and_names_provide(homes: Path) -> None:
    ref = _module(homes)
    _store_identities()
    result = _run("status", ref, "--json")
    assert result.exit_code == 1, result.output
    rows = _rows(json.loads(result.stdout))
    row = rows[("mail", "provided")]
    assert row["state"] == "missing"
    assert row["created_by"] == "owner"
    assert row["next"] == f"piceli secrets provide {ref} mail"
    assert row["purpose"] == "mail relay login"
    assert row["where"] == "secrets/mail.yaml, for web-1, a-cluster and 1 recipient"
    controller = rows[("a-cluster-gitops-age", "age-identity")]
    assert controller["state"] == "present"
    assert controller["created_by"] == "piceli"
    assert len([k for k in rows if k[0] == "web-1-age"]) == 1
    assert "mail relay login; secrets/mail.yaml, for web-1" in result.stderr


def test_status_names_the_identity_a_consumer_waits_for(homes: Path) -> None:
    ref = _module(homes)
    body = json.loads(_run("status", ref, "--json").stdout)
    rows = _rows(body)
    assert rows[("a-cluster-gitops-age", "age-identity")]["state"] == "missing"
    assert rows[("a-cluster-gitops-age", "age-identity")]["next"] == (
        "piceli secrets age a-cluster-gitops-age --generate"
    )
    assert "a-cluster-gitops-age (a-cluster)" in rows[("mail", "provided")]["detail"]


def test_status_of_a_file_without_a_key_is_incomplete(homes: Path) -> None:
    ref = _module(homes)
    _store_identities()
    _sops_fixture(_mail_file(homes), ["smtp_user"], [HOST_ID, CLUSTER_ID, OWNER])
    row = _rows(json.loads(_run("status", ref, "--json").stdout))[("mail", "provided")]
    assert row["state"] == "incomplete"
    assert row["detail"] == "lacks the key smtp_token"
    assert row["next"] == f"piceli secrets provide {ref} mail"


def test_status_of_a_file_without_a_consumer_says_rewrap(homes: Path) -> None:
    ref = _module(homes)
    _store_identities()
    keys = ["smtp_user", "smtp_token"]
    _sops_fixture(_mail_file(homes), keys, [HOST_ID, OWNER])
    result = _run("status", ref, "--json")
    assert result.exit_code == 1
    body = json.loads(result.stdout)
    row = _rows(body)[("mail", "provided")]
    assert row["state"] == "rewrap"
    assert row["detail"] == "encrypted to 2 of 3 consumers; not to a-cluster"
    assert row["next"] == f"piceli secrets rewrap {ref} mail"
    assert body["counts"]["rewrap"] == 1
    assert "rewrap" in result.stderr


def test_status_of_a_complete_file_is_present(homes: Path) -> None:
    ref = _module(homes)
    _store_identities()
    keys = ["smtp_user", "smtp_token"]
    _sops_fixture(_mail_file(homes), keys, [HOST_ID, CLUSTER_ID, OWNER])
    body = json.loads(_run("status", f"{ref}:mail", "--json").stdout)
    row = _rows(body)[("mail", "provided")]
    assert row["state"] == "present" and row["next"] is None
    assert body["warnings"] == []


def test_status_warns_of_a_recipient_nothing_declares(homes: Path) -> None:
    ref = _module(homes)
    _store_identities()
    retired = generate_identity()
    keys = ["smtp_user", "smtp_token"]
    _sops_fixture(_mail_file(homes), keys, [HOST_ID, CLUSTER_ID, OWNER, retired])
    body = json.loads(_run("status", ref, "--json").stdout)
    assert _rows(body)[("mail", "provided")]["state"] == "present"
    assert [w["kind"] for w in body["warnings"]] == ["provided-recipient-undeclared"]
    assert "1 recipient no consumer" in body["warnings"][0]["message"]


def test_status_of_an_unreadable_file_is_damaged(homes: Path) -> None:
    ref = _module(homes)
    _store_identities()
    _mail_file(homes).parent.mkdir()
    _mail_file(homes).write_text("smtp_user: [not a sops file\n")
    row = _rows(json.loads(_run("status", ref, "--json").stdout))[("mail", "provided")]
    assert row["state"] == "damaged"
    assert "sops-file-invalid" in row["detail"]


def test_check_reads_the_file_without_decrypting(homes: Path) -> None:
    _store_identities()
    mail = Provided("mail", keys=["smtp_token"], consumers=[_host(), _cluster()],
                    base=homes)  # fmt: skip
    _sops_fixture(homes / "secrets" / "mail.yaml", ["smtp_token"], [CLUSTER_ID])
    found = check(mail)
    assert found.state == "rewrap"
    assert [c.label for c in found.absent] == ["web-1"]
    assert found.extra == ()


# ------------------------------------------------------------- provide


class _Encrypt:
    """A fake ``encrypt_file``: records the call, writes a fixture."""

    def __init__(self) -> None:
        self.calls: list[tuple[Path, dict[str, str], list[str]]] = []

    def __call__(
        self, path: Path, values: Any, recipients: Any, **options: Any
    ) -> None:
        self.calls.append((Path(path), dict(values), list(recipients)))
        body: dict[str, Any] = dict.fromkeys(values, "ENC[...]")
        body["sops"] = {
            "age": [{"recipient": r, "enc": "x"} for r in recipients],
            "version": "3.9.0",
        }
        Path(path).write_text(yaml.safe_dump(body))


@pytest.fixture
def encrypt(monkeypatch: pytest.MonkeyPatch) -> _Encrypt:
    fake = _Encrypt()
    monkeypatch.setattr(sops_files, "encrypt_file", fake)
    return fake


def test_provide_reads_piped_values_and_encrypts_to_every_consumer(
    homes: Path, encrypt: _Encrypt
) -> None:
    ref = _module(homes)
    _store_identities()
    result = _run("provide", ref, "mail", "--json", input=f"{USER}\n{TOKEN}\n")
    assert result.exit_code == 0, result.output
    assert TOKEN not in result.output and USER not in result.output
    [(path, values, recipients)] = encrypt.calls
    assert path == _mail_file(homes)
    assert values == {"smtp_user": USER, "smtp_token": TOKEN}
    assert recipients == [recipient(HOST_ID), recipient(CLUSTER_ID), recipient(OWNER)]
    body = json.loads(result.stdout)
    assert body["state"] == "written"
    assert body["keys"] == ["smtp_user", "smtp_token"]
    assert body["consumers"] == ["web-1", "a-cluster"]
    assert body["recipients"] == 3
    assert (
        "wrote secrets/mail.yaml: 2 keys, encrypted to web-1, a-cluster and 1 "
        "recipient; no value was printed"
    ) in result.stderr
    row = _rows(json.loads(_run("status", ref, "--json").stdout))[("mail", "provided")]
    assert row["state"] == "present"


def test_provide_refuses_a_consumer_without_a_stored_identity(
    homes: Path, encrypt: _Encrypt
) -> None:
    ref = _module(homes)
    _store_identities(cluster=False)
    result = _run("provide", ref, "mail", input=f"{USER}\n{TOKEN}\n")
    assert result.exit_code == 2
    body = json.loads(result.stdout)
    assert body["reason"] == "provided-recipient-unknown"
    assert body["identities"] == ["a-cluster-gitops-age"]
    assert encrypt.calls == []
    assert not _mail_file(homes).exists()


def test_provide_never_replaces_a_file_unasked(homes: Path, encrypt: _Encrypt) -> None:
    ref = _module(homes)
    _store_identities()
    _sops_fixture(_mail_file(homes), ["smtp_user"], [HOST_ID])
    refused = _run("provide", ref, "mail", input=f"{USER}\n{TOKEN}\n")
    assert refused.exit_code == 2
    assert json.loads(refused.stdout)["reason"] == "provided-exists"
    assert encrypt.calls == []
    replaced = _run("provide", ref, "mail", "--yes", input=f"{USER}\n{TOKEN}\n")
    assert replaced.exit_code == 0, replaced.output
    assert len(encrypt.calls) == 1


@pytest.mark.parametrize(
    ("args", "piped", "reason"),
    [
        pytest.param(["a-token-value"], "", "infra-credential-refused", id="argv"),
        pytest.param([], "", "infra-prompt-required", id="no-input"),
        pytest.param([], f"{USER}\n", "infra-credential-invalid", id="short-input"),
        pytest.param([], "\n\n", "infra-credential-invalid", id="empty-value"),
    ],
)
def test_provide_refuses_a_value_it_cannot_take(
    homes: Path, encrypt: _Encrypt, args: list[str], piped: str, reason: str
) -> None:
    ref = _module(homes)
    _store_identities()
    result = _run("provide", ref, "mail", *args, input=piped)
    assert result.exit_code == 2, result.output
    assert json.loads(result.stdout)["reason"] == reason
    assert "a-token-value" not in result.output
    assert encrypt.calls == []


def test_provide_names_an_unknown_provided(homes: Path) -> None:
    ref = _module(homes)
    result = _run("provide", ref, "smtp")
    assert result.exit_code == 2
    body = json.loads(result.stdout)
    assert body["reason"] == "provided-not-found"
    assert "declared: mail" in body["message"]


# ------------------------------------------------------------- rewrap


def test_rewrap_adds_the_missing_consumer_with_a_local_holder(
    homes: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ref = _module(homes)
    _store_identities()
    _sops_fixture(_mail_file(homes), ["smtp_user", "smtp_token"], [HOST_ID, OWNER])
    calls: list[tuple[Path, list[str], list[str]]] = []

    def add(path: Path, recipients: Any, identities: Any) -> list[str]:
        calls.append((Path(path), list(recipients), list(identities)))
        return list(recipients)

    monkeypatch.setattr(sops_files, "add_recipients", add)
    monkeypatch.setattr(sops_files, "local_identities", lambda environ: [])
    result = _run("rewrap", ref, "--json")
    assert result.exit_code == 0, result.output
    [(path, recipients, identities)] = calls
    assert path == _mail_file(homes)
    assert recipients == [recipient(CLUSTER_ID)]
    assert sorted(identities) == sorted([HOST_ID, CLUSTER_ID])
    body = json.loads(result.stdout)
    assert body["state"] == "rewrapped" and body["complete"] is True
    assert body["files"][0]["added"] == ["a-cluster"]
    assert "secrets/mail.yaml: added a-cluster" in result.stderr
    for identity in (HOST_ID, CLUSTER_ID, OWNER):
        assert identity not in result.output


def test_rewrap_with_nothing_to_add_says_so(homes: Path) -> None:
    ref = _module(homes)
    _store_identities()
    keys = ["smtp_user", "smtp_token"]
    _sops_fixture(_mail_file(homes), keys, [HOST_ID, CLUSTER_ID, OWNER])
    result = _run("rewrap", ref, "mail", "--json")
    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout)["state"] == "nothing-to-do"
    assert "nothing to add" in result.stderr


def test_rewrap_of_a_missing_file_points_to_provide(homes: Path) -> None:
    ref = _module(homes)
    _store_identities()
    result = _run("rewrap", ref, "--json")
    assert result.exit_code == 1
    [row] = json.loads(result.stdout)["files"]
    assert row["state"] == "missing"
    assert row["next"] == f"piceli secrets provide {ref} mail"


def test_rewrap_without_a_holder_is_refused_with_the_next_step(
    homes: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ref = _module(homes)
    _store_identities()
    _sops_fixture(_mail_file(homes), ["smtp_user", "smtp_token"], [HOST_ID, OWNER])

    def add(path: Path, recipients: Any, identities: Any) -> list[str]:
        raise SopsFileError("sops-rewrap-failed", f"no local age identity opens {path}")

    monkeypatch.setattr(sops_files, "add_recipients", add)
    monkeypatch.setattr(sops_files, "local_identities", lambda environ: [])
    result = _run("rewrap", ref, "mail")
    assert result.exit_code == 2
    assert json.loads(result.stdout)["reason"] == "sops-rewrap-failed"
    assert "--via HOST" in result.stderr


# ------------------------------------------------------------- setup


def test_setup_generates_identities_then_writes_the_provided_file(
    homes: Path, encrypt: _Encrypt
) -> None:
    ref = _module(homes)
    result = _run("setup", ref, "--yes", "--json", input=f"{USER}\n{TOKEN}\n")
    assert TOKEN not in result.output
    steps = {(s.get("name"), s.get("kind")): s for s in _lines(result.stdout)}
    assert steps[("web-1-age", "age-identity")]["state"] == "generated"
    assert steps[("a-cluster-gitops-age", "age-identity")]["state"] == "generated"
    written = steps[("mail", "provided")]
    assert written["state"] == "stored" and written["group"] == "provided"
    [(_, values, recipients)] = encrypt.calls
    assert values == {"smtp_user": USER, "smtp_token": TOKEN}
    assert len(recipients) == 3
    assert "provided secrets get it with piceli secrets rewrap" in result.stderr


def test_setup_rewraps_a_new_consumer_without_asking(
    homes: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ref = _module(homes)
    _store_identities()
    _sops_fixture(_mail_file(homes), ["smtp_user", "smtp_token"], [HOST_ID, OWNER])
    added: list[list[str]] = []

    def add(path: Path, recipients: Any, identities: Any) -> list[str]:
        added.append(list(recipients))
        _sops_fixture(path, ["smtp_user", "smtp_token"], [HOST_ID, OWNER, CLUSTER_ID])
        return list(recipients)

    monkeypatch.setattr(sops_files, "add_recipients", add)
    monkeypatch.setattr(sops_files, "local_identities", lambda environ: [])
    result = _run("setup", ref, "--json", input="")
    steps = {(s.get("name"), s.get("kind")): s for s in _lines(result.stdout)}
    assert steps[("mail", "provided")]["state"] == "rewrapped"
    assert steps[("mail", "provided")]["added"] == ["a-cluster"]
    assert added == [[recipient(CLUSTER_ID)]]
    assert all(r["name"] != "mail" for r in steps[(None, None)]["remaining"])


def test_setup_leaves_a_provided_file_for_later_without_input(
    homes: Path, encrypt: _Encrypt
) -> None:
    ref = _module(homes)
    _store_identities()
    result = _run("setup", ref, "--json", input="")
    assert result.exit_code == 1
    steps = {(s.get("name"), s.get("kind")): s for s in _lines(result.stdout)}
    step = steps[("mail", "provided")]
    assert step["state"] == "skipped" and step["why"] == "no-input"
    assert step["next"] == f"piceli secrets provide {ref} mail"
    assert {"name": "mail", "kind": "provided", "state": "missing",
            "next": step["next"]} in steps[(None, None)]["remaining"]  # fmt: skip
    assert encrypt.calls == []


# ------------------------------------------------------------- real sops


def _decrypt(path: Path, identity: str, home: Path) -> dict[str, Any]:
    done = subprocess.run(
        ["sops", "decrypt", "--output-type", "yaml", str(path)],
        env={"PATH": os.environ.get("PATH", ""), "HOME": str(home),
             "SOPS_AGE_KEY": identity},
        capture_output=True, check=True, timeout=60,
    )  # fmt: skip
    return yaml.safe_load(done.stdout)


@needs_sops
def test_provide_and_rewrap_round_trip_with_sops(
    homes: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HOME", str(homes))
    for name in ("SOPS_AGE_KEY", "SOPS_AGE_KEY_FILE", "XDG_CONFIG_HOME"):
        monkeypatch.delenv(name, raising=False)
    _store_identities(cluster=False)
    first = _module(homes, consumers="[host]")
    result = _run("provide", first, "mail", input=f"{USER}\n{TOKEN}\n")
    assert result.exit_code == 0, result.output
    path = _mail_file(homes)
    assert TOKEN not in path.read_text()
    wanted = {"smtp_user": USER, "smtp_token": TOKEN}
    assert {k: v for k, v in _decrypt(path, HOST_ID, homes).items()
            if k in wanted} == wanted  # fmt: skip
    # A new consumer: the cluster. Its identity is generated; rewrap adds it.
    credentials.save_credential(
        gitops_age_identity("a-cluster"), "age-identity", CLUSTER_ID
    )
    second = _module(homes, consumers="[host, cluster]", name="shop_2.py")
    status = _rows(json.loads(_run("status", second, "--json").stdout))
    assert status[("mail", "provided")]["state"] == "rewrap"
    rewrapped = _run("rewrap", second, "mail")
    assert rewrapped.exit_code == 0, rewrapped.output
    assert {k: v for k, v in _decrypt(path, CLUSTER_ID, homes).items()
            if k in wanted} == wanted  # fmt: skip
    assert {k: v for k, v in _decrypt(path, HOST_ID, homes).items()
            if k in wanted} == wanted  # fmt: skip
    status = _rows(json.loads(_run("status", second, "--json").stdout))
    assert status[("mail", "provided")]["state"] == "present"
