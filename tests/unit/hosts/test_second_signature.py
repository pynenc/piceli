"""The owner's second signature of a release (0.131.0): the host refuses what
only the cache's key signed, and ``piceli host countersign`` adds the other.

The cache and the host are ``test_agent``'s fakes; the owner's key is a real
ed25519 key, in the local store, in a fake SSH agent, or behind
``ssh-keygen`` (skipped without it).
"""

from __future__ import annotations

import base64
import hashlib
import json
import shutil
import struct
import subprocess
import tempfile
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from typer.testing import CliRunner

from piceli.artifacts.file_signing import (
    agent_sign_message,
    generate_private_key,
    private_key_of,
    public_key_line,
    save_signing_key,
    sign,
)
from piceli.dev import nix, nix_verify
from piceli.hosts import second_signature as second
from piceli.hosts.model import Branch, HostError, HostReport, agent_config
from piceli.k8s.cli import app
from tests.unit.hosts.test_agent import (
    OLD,
    PUBLIC,
    SECRET,
    T0,
    FakeHost,
    cache_dir,
    commit_of,
    host,
    make_agent,
    nar_hash_of,
    publish,
    status,
    store_path,
)
from tests.unit.hosts.test_host_reports import FAR, Collectors, collectors
from tests.unit.test_file_signing import FakeAgent

__all__ = ["cache_dir", "collectors"]

SSH_KEYGEN = shutil.which("ssh-keygen")
needs_ssh_keygen = pytest.mark.skipif(SSH_KEYGEN is None, reason="no ssh-keygen")
OWNER = generate_private_key()
OWNER_PUBLIC = public_key_line(private_key_of(OWNER), "owner@example.org")
SPACE = nix_verify.SECOND_NAMESPACE
LIBRARY = "/nix/store/" + "1" * 32 + "-shop-lib"


class ClosureHost(FakeHost):
    """Its store: what ``nix copy`` fetched from the cache's narinfos."""

    def __init__(self, current: Path, cache: Path) -> None:
        super().__init__(current)
        self.cache = cache
        self.store: dict[str, dict[str, Any]] = {}
        #: Called before a copy: what someone does to the cache meanwhile.
        self.before_copy: Any = None

    def _fetch(self, path: str) -> None:
        if path in self.store:
            return
        text = (self.cache / f"{Path(path).name.split('-', 1)[0]}.narinfo").read_text()
        fields = nix_verify.narinfo_fields(text)
        references = [f"/nix/store/{r}" for r in fields["References"].split()]
        self.store[path] = {"narHash": fields["NarHash"], "references": references}
        for reference in references:
            self._fetch(reference)

    def __call__(self, argv: Any, **kwargs: Any) -> Any:
        done = super().__call__(argv, **kwargs)
        if argv[0] == "fake-nix" and "copy" in argv and done.returncode == 0:
            if self.before_copy:
                self.before_copy()
            self._fetch(argv[-1])
        if "--recursive" in argv:
            found: dict[str, Any] = {}
            waiting = [argv[-1]]
            while waiting:
                path = waiting.pop()
                if path not in found:
                    found[path] = self.store[path]
                    waiting += self.store[path]["references"]
            done.stdout = json.dumps(found).encode()
        return done


@pytest.fixture
def fake(tmp_path: Path, cache_dir: Path) -> ClosureHost:
    link = tmp_path / "current-system"
    link.symlink_to(OLD)
    return ClosureHost(link, cache_dir)


def put_narinfo(
    root: Path, path: str, references: list[str], nar: str | None = None
) -> None:
    nar = nar or nar_hash_of(path)
    names = " ".join(Path(r).name for r in references)
    prints = f"1;{path};{nar};1234;{','.join(references)}".encode()
    (root / f"{Path(path).name.split('-', 1)[0]}.narinfo").write_text(
        f"StorePath: {path}\nURL: nar/x.nar\nNarHash: {nar}\nNarSize: 1234\n"
        f"References: {names}\nSig: {nix.sign(SECRET, prints)}\n"
    )


def release(root: Path, n: int, tag: str | None = None, **kwargs: Any) -> None:
    """A published release whose system needs one more store path."""
    publish(root, commit_of(n), tag=tag, **kwargs)
    put_narinfo(root, LIBRARY, [])
    put_narinfo(root, store_path(commit_of(n)), [store_path(commit_of(n)), LIBRARY])


def guarded(root: Path, **overrides: Any) -> Any:
    return host(root, **{"second_key": OWNER_PUBLIC, **overrides})


def countersign(
    declared: Any,
    ref: str | None,
    private: str = OWNER,
    *,
    named: str | None = None,
    space: str = SPACE,
) -> Path:
    """The owner's signature put in the cache without any of the checks
    ``piceli host countersign`` makes; its file."""
    found = second.read_release(declared, ref)
    said = nix_verify.second_statement(
        named or found.host, found.pointer, found.closure
    )
    body = {
        "schema": nix_verify.SECOND_SCHEMA,
        "closure": dict(found.closure),
        "signature": sign(private_key_of(private), [said], space),
    }
    second.upload(declared, found, body, None)
    root = Path(agent_config(declared)["cache"]["objects"]["root"])
    return root / found.key


# ------------------------------------------------------------------ the host


def test_a_release_only_the_cache_key_signed_is_refused_and_reported_once(
    tmp_path: Path, cache_dir: Path, fake: ClosureHost, collectors: Collectors
) -> None:
    declared = guarded(cache_dir, report=HostReport(FAR))
    agent = lambda: make_agent(tmp_path, declared, fake, opener=collectors)  # noqa: E731
    release(cache_dir, 1, "v1.0.0")
    for _ in range(3):
        poll = agent().run_once()
        assert poll["state"] == "rejected"
        assert poll["reason"] == "host-second-signature-missing"
        assert poll["tag"] == "v1.0.0" and poll["commit"] == commit_of(1)
    assert fake.calls == []  # nothing fetched, nothing switched
    (seen,) = collectors.pointers()
    assert seen["state"] == "rejected" and seen["severity"] == "ERROR"
    assert seen["reason"] == "host-second-signature-missing"
    assert collectors.events(FAR) == ["piceli.host.pointer"]
    assert agent().control("pin", "v1.0.0")["reason"] == (
        "host-second-signature-missing"
    )
    # Signed by the owner, the same pointer is deployed and reported again.
    countersign(declared, "v1.0.0")
    assert agent().run_once()["state"] == "deployed"
    assert agent().run_once()["state"] == "current"
    assert [p["state"] for p in collectors.pointers()] == ["rejected", "accepted"]


def test_the_first_signature_is_still_required(
    tmp_path: Path, cache_dir: Path, fake: ClosureHost
) -> None:
    declared = guarded(cache_dir)
    release(cache_dir, 1, "v1.0.0")
    countersign(declared, "v1.0.0")
    path = cache_dir / "piceli/web-1/refs/tags/v1.0.0.json"
    body = json.loads(path.read_text())
    other = nix.generate_key("cache-1")
    path.write_text(json.dumps(nix.sign_manifest(body, other)))
    poll = make_agent(tmp_path, declared, fake).run_once()
    assert poll["reason"] == "host-signature-invalid" and fake.calls == []


@pytest.mark.parametrize(
    "wrong",
    ["another-key", "another-host", "another-namespace", "another-release", "garbage",
     "empty", "no-closure", "another-closure", "cache-key"],
)  # fmt: skip
def test_a_second_signature_that_is_not_for_this_release_is_refused(
    tmp_path: Path, cache_dir: Path, fake: ClosureHost, wrong: str
) -> None:
    declared = guarded(cache_dir)
    release(cache_dir, 1, "v1.0.0")
    path = countersign(declared, "v1.0.0")
    good = json.loads(path.read_text())
    if wrong == "another-key":
        countersign(declared, "v1.0.0", generate_private_key())
    elif wrong == "another-host":  # it follows the same build
        countersign(declared, "v1.0.0", named="web-2")
    elif wrong == "another-namespace":  # piceli sign-file's
        countersign(declared, "v1.0.0", space="file")
    elif wrong == "another-release":
        release(cache_dir, 2, "v1.1.0")
        path.with_name("v1.1.0.json").write_bytes(path.read_bytes())
    elif wrong == "garbage":
        path.write_text("[" * 100_000)
    elif wrong == "empty":
        path.write_text("")
    elif wrong == "no-closure":
        path.write_text(json.dumps({**good, "closure": None}))
    elif wrong == "another-closure":
        closure = {"sha256": "sha256:" + "0" * 64, "paths": 2}
        path.write_text(json.dumps({**good, "closure": closure}))
    else:
        path.write_text(json.dumps({**good, "signature": nix.sign(SECRET, b"x")}))
    poll = make_agent(tmp_path, declared, fake).run_once()
    assert poll["state"] == "rejected"
    assert poll["reason"] == "host-second-signature-invalid" and fake.calls == []


@pytest.mark.parametrize("key", ["", "ssh-ed25519 AAAA", 7])
def test_a_damaged_second_key_on_the_host_lets_nothing_in(
    tmp_path: Path, cache_dir: Path, fake: ClosureHost, key: Any
) -> None:
    declared = guarded(cache_dir)
    release(cache_dir, 1, "v1.0.0")
    countersign(declared, "v1.0.0")
    agent = make_agent(tmp_path, declared, fake)
    agent.second_key = key
    assert agent.run_once()["reason"] == "host-second-signature-invalid"
    assert fake.calls == []


def test_published_again_a_release_needs_a_new_second_signature(
    tmp_path: Path, cache_dir: Path, fake: ClosureHost
) -> None:
    declared = guarded(cache_dir)
    release(cache_dir, 1, "v1.0.0")
    countersign(declared, "v1.0.0")
    release(cache_dir, 2, "v1.0.0")  # another commit under the same tag
    agent = lambda: make_agent(tmp_path, declared, fake)  # noqa: E731
    assert agent().run_once()["reason"] == "host-second-signature-invalid"
    countersign(declared, "v1.0.0")
    assert agent().run_once()["commit"] == commit_of(2)


def test_a_dependency_swapped_after_the_owner_signed_is_not_switched_to(
    tmp_path: Path, cache_dir: Path, fake: ClosureHost, collectors: Collectors
) -> None:
    declared = guarded(cache_dir, report=HostReport(FAR))
    release(cache_dir, 1, "v1.0.0")
    countersign(declared, "v1.0.0")
    # Signed by the cache's key, as whoever stole it would.
    fake.before_copy = lambda: put_narinfo(cache_dir, LIBRARY, [], nar_hash_of("evil"))
    agent = lambda: make_agent(tmp_path, declared, fake, opener=collectors)  # noqa: E731
    poll = agent().run_once()
    assert poll["state"] == "rejected" and poll["reason"] == "host-closure-mismatch"
    assert not fake.commands("switch-to-configuration")
    assert status(tmp_path)["current"]["store_path"] == OLD
    assert collectors.pointers()[-1]["reason"] == "host-closure-mismatch"
    # The swapped path is in the store now: later polls do not take it either.
    fake.before_copy = None
    assert agent().run_once()["reason"] == "host-build-bad"
    assert not fake.commands("switch-to-configuration")


def test_an_unreadable_closure_stops_the_deploy(
    tmp_path: Path, cache_dir: Path, fake: ClosureHost
) -> None:
    declared = guarded(cache_dir)
    release(cache_dir, 1, "v1.0.0")
    countersign(declared, "v1.0.0")
    fake.hang = "--recursive"
    poll = make_agent(tmp_path, declared, fake).run_once()
    assert poll["reason"] == "host-realise-failed"
    assert not fake.commands("switch-to-configuration")


def test_an_old_signed_release_put_back_is_refused(
    tmp_path: Path, cache_dir: Path, fake: ClosureHost
) -> None:
    declared = guarded(cache_dir)
    release(cache_dir, 1, "v1.0.0")
    countersign(declared, "v1.0.0")
    refs = cache_dir / "piceli/web-1/refs/tags"
    old = (refs / "v1.0.0.json").read_bytes()
    release(cache_dir, 2, "v1.1.0", when=T0.replace(hour=12))
    countersign(declared, "v1.1.0")
    agent = lambda: make_agent(tmp_path, declared, fake)  # noqa: E731
    assert agent().run_once()["commit"] == commit_of(2)
    # Someone switched the host by hand: the agent no longer knows its tag,
    # and an attacker leaves only the old release in the cache.
    fake.current.unlink()
    fake.current.symlink_to(OLD)
    (refs / "v1.1.0.json").unlink()
    (refs / "v1.0.0.json").write_bytes(old)
    calls = len(fake.commands("copy"))
    assert agent().run_once()["reason"] == "older"
    assert len(fake.commands("copy")) == calls
    # The owner can still go back on purpose.
    assert agent().control("pin", "v1.0.0")["state"] == "pinned"


def test_an_older_branch_pointer_with_both_signatures_is_a_replay(
    tmp_path: Path, cache_dir: Path, fake: ClosureHost
) -> None:
    declared = guarded(cache_dir, follow=Branch("main"))
    release(cache_dir, 1, branch="main")
    signature = countersign(declared, None)
    pointer = cache_dir / "piceli/web-1/refs/heads/main.json"
    old = pointer.read_bytes(), signature.read_bytes()
    agent = lambda: make_agent(tmp_path, declared, fake)  # noqa: E731
    assert agent().run_once()["state"] == "deployed"
    release(cache_dir, 2, branch="main", when=T0.replace(hour=12))
    # The signature there is of the build before.
    assert agent().run_once()["reason"] == "host-second-signature-invalid"
    countersign(declared, None)
    assert agent().run_once()["commit"] == commit_of(2)
    pointer.write_bytes(old[0])
    signature.write_bytes(old[1])
    assert agent().run_once()["reason"] == "host-pointer-replayed"


def test_an_unsigned_pointer_from_the_future_does_not_block_signed_ones(
    tmp_path: Path, cache_dir: Path, fake: ClosureHost
) -> None:
    declared = guarded(cache_dir, follow=Branch("main"))
    release(cache_dir, 9, branch="main", when=T0.replace(year=2999))
    agent = lambda: make_agent(tmp_path, declared, fake)  # noqa: E731
    assert agent().run_once()["reason"] == "host-second-signature-missing"
    (cache_dir / "piceli/web-1/refs/heads/main.json").unlink()
    release(cache_dir, 1, branch="main")
    countersign(declared, None)
    assert agent().run_once()["state"] == "deployed"


# ------------------------------------------------------------------ old and new


def test_without_the_option_nothing_changes_for_the_host(
    tmp_path: Path, cache_dir: Path, fake: ClosureHost
) -> None:
    release(cache_dir, 1, "v1.0.0")
    refs = cache_dir / "piceli/web-1/refs"
    before = {p: p.read_bytes() for p in refs.rglob("*") if p.is_file()}
    countersign(guarded(cache_dir), "v1.0.0")
    # What an agent without the option (an older one too) lists and reads is
    # byte for byte what it was: the signature lives outside ``refs/``.
    assert before == {p: p.read_bytes() for p in refs.rglob("*") if p.is_file()}
    poll = make_agent(tmp_path, host(cache_dir), fake).run_once()
    assert poll["state"] == "deployed"
    assert not fake.commands("--recursive")
    state = json.loads((tmp_path / "state" / "state.json").read_text())
    assert "newest" not in state and status(tmp_path)["ignored_tags"] == []


def test_state_from_an_older_agent_is_read(
    tmp_path: Path, cache_dir: Path, fake: ClosureHost
) -> None:
    release(cache_dir, 1, "v1.0.0")
    make_agent(tmp_path, host(cache_dir), fake).run_once()
    for name in ("state.json", "status.json"):
        path = tmp_path / "state" / name
        body = json.loads(path.read_text())
        body.pop("pointers", None)
        path.write_text(json.dumps(body))
    declared = guarded(cache_dir)
    agent = lambda: make_agent(tmp_path, declared, fake)  # noqa: E731
    # A release published before the owner had a key: refused, still running.
    assert agent().run_once()["reason"] == "host-second-signature-missing"
    assert status(tmp_path)["current"]["tag"] == "v1.0.0"
    countersign(declared, "v1.0.0")
    assert agent().run_once()["state"] == "current"


def test_the_declaration_takes_only_another_ed25519_key(cache_dir: Path) -> None:
    assert guarded(cache_dir).second_key == " ".join(OWNER_PUBLIC.split()[:2])
    assert agent_config(guarded(cache_dir))["second_key"].startswith("ssh-ed25519 ")
    raw = base64.b64decode(PUBLIC.split(":")[1])
    own = struct.pack(">I", 11) + b"ssh-ed25519" + struct.pack(">I", 32) + raw
    cache_key = "ssh-ed25519 " + base64.b64encode(own).decode()
    for bad in ("ssh-rsa AAAA", PUBLIC, OWNER, "", cache_key):
        with pytest.raises(HostError) as raised:
            guarded(cache_dir, second_key=bad)
        assert raised.value.code == "host-invalid"
        assert "PRIVATE" not in str(raised.value)


# ------------------------------------------------------------------ signatures


def _security_key(flags: int = 1) -> tuple[str, Any]:
    """A FIDO key in software: its public line, and how it signs ``data``."""
    key = Ed25519PrivateKey.generate()
    raw = key.public_key().public_bytes_raw()
    application = b"ssh:"
    kind = b"sk-ssh-ed25519@openssh.com"

    def text(value: bytes) -> bytes:
        return struct.pack(">I", len(value)) + value

    def signs(data: bytes) -> bytes:
        rest = bytes([flags]) + struct.pack(">I", 7)
        said = (
            hashlib.sha256(application).digest() + rest + hashlib.sha256(data).digest()
        )
        return text(kind) + text(key.sign(said)) + rest

    blob = text(kind) + text(raw) + text(application)
    return f"{kind.decode()} {base64.b64encode(blob).decode()}", signs


def _armored(public: str, signs: Any, message: bytes) -> str:
    from piceli.artifacts.file_signing import _armor_blob, _signed_data

    data = _signed_data(SPACE, hashlib.sha512(message).digest())
    return _armor_blob(base64.b64decode(public.split()[1]), SPACE, signs(data))


def _openssh_accepts(tmp_path: Path, public: str, armored: str, data: bytes) -> bool:
    assert SSH_KEYGEN is not None
    (tmp_path / "signers").write_text(f"owner {public}\n")
    (tmp_path / "s.sig").write_text(armored)
    done = subprocess.run(
        [SSH_KEYGEN, "-Y", "verify", "-f", str(tmp_path / "signers"), "-I", "owner",
         "-n", SPACE, "-s", str(tmp_path / "s.sig")],
        input=data, capture_output=True, check=False,
    )  # fmt: skip
    return done.returncode == 0


@needs_ssh_keygen
def test_the_verifier_agrees_with_openssh(tmp_path: Path) -> None:
    plain = sign(private_key_of(OWNER), [b"release"], SPACE)
    public, signs = _security_key()
    touched = _armored(public, signs, b"release")
    for key, armored in ((OWNER_PUBLIC, plain), (public, touched)):
        assert nix_verify.verify_ssh_signature(armored, b"release", key, SPACE)
        assert _openssh_accepts(tmp_path, key, armored, b"release")
        for args in ((b"other", key, SPACE), (b"release", key, "file")):
            assert not nix_verify.verify_ssh_signature(armored, *args)
        assert not _openssh_accepts(tmp_path, key, armored, b"other")


def test_an_untouched_security_key_does_not_count() -> None:
    public, signs = _security_key(flags=0)
    armored = _armored(public, signs, b"release")
    assert not nix_verify.verify_ssh_signature(armored, b"release", public, SPACE)


@pytest.mark.parametrize("cut", range(0, 260, 13))
def test_a_cut_signature_is_refused_not_a_crash(cut: int) -> None:
    armored = sign(private_key_of(OWNER), [b"release"], SPACE)
    lines = armored.strip().split("\n")
    data = base64.b64decode("".join(lines[1:-1]))[:cut]
    text = "\n".join([lines[0], base64.b64encode(data).decode(), lines[-1]])
    whole = data == base64.b64decode("".join(lines[1:-1]))
    assert (
        nix_verify.verify_ssh_signature(text, b"release", OWNER_PUBLIC, SPACE) is whole
    )


# ------------------------------------------------------------------ the command


@pytest.fixture
def owner(
    tmp_path: Path, cache_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> Iterator[Path]:
    """A directory with the declaration and the owner's key in the store."""
    monkeypatch.setenv("PICELI_CREDENTIALS_DIR", str(tmp_path / "credentials"))
    monkeypatch.delenv("SSH_AUTH_SOCK", raising=False)
    save_signing_key("owner", OWNER, "owner@example.org")
    (tmp_path / "second_hosts.py").write_text(
        "from piceli.infra import NixCache, NixHost, Tag\n"
        f"cache = NixCache({PUBLIC!r}, url='file://{cache_dir}')\n"
        "web = NixHost('web-1', server='ssh://root@web-1.example.net',\n"
        "              flake='.#web-1', follow=Tag('v*'), cache=cache,\n"
        f"              second_key={OWNER_PUBLIC!r})\n"
        "plain = NixHost('web-2', server='ssh://root@web-2.example.net',\n"
        "                flake='.#web-1', follow=Tag('v*'), cache=cache)\n"
    )
    monkeypatch.chdir(tmp_path)
    monkeypatch.syspath_prepend(str(tmp_path))
    release(cache_dir, 1, "v1.0.0")
    yield tmp_path


def run(*args: str) -> tuple[int, dict[str, Any], str]:
    result = CliRunner().invoke(
        app, ["host", "countersign", "second_hosts.py:web", *args]
    )
    return result.exit_code, json.loads(result.stdout), result.stderr


def test_countersign_plans_then_signs_what_was_approved(
    owner: Path, tmp_path: Path, cache_dir: Path, fake: ClosureHost
) -> None:
    code, plan, said = run("v1.0.0", "--key", "owner")
    assert code == 3 and plan["state"] == "approval-required"
    assert plan["commit"] == commit_of(1) and plan["host"] == "web-1"
    assert plan["closure"]["paths"] == 2 and commit_of(1) in said
    assert not (cache_dir / plan["key"]).exists()
    # Published again meanwhile: what was reviewed is not what is there.
    release(cache_dir, 2, "v1.0.0")
    code, body, _ = run("v1.0.0", "--key", "owner", "--approve", plan["digest"])
    assert code == 2 and body["reason"] == "host-countersign-plan-changed"
    _, plan, _ = run("v1.0.0")
    code, body, _ = run("v1.0.0", "--key", "owner", "--approve", plan["digest"])
    assert code == 0 and body["state"] == "signed"
    code, body, _ = run("v1.0.0")
    assert code == 0 and body["state"] == "current"
    poll = make_agent(tmp_path, guarded(cache_dir), fake).run_once()
    assert poll["state"] == "deployed" and poll["commit"] == commit_of(2)


def test_countersign_refuses_a_swapped_or_unsigned_dependency(
    owner: Path, cache_dir: Path
) -> None:
    _, plan, _ = run("v1.0.0")
    put_narinfo(cache_dir, LIBRARY, [], nar_hash_of("evil"))
    code, body, _ = run("v1.0.0", "--key", "owner", "--approve", plan["digest"])
    assert code == 2 and body["reason"] == "host-countersign-plan-changed"
    narinfo = next(cache_dir.glob("1111*.narinfo"))
    narinfo.write_text(narinfo.read_text().replace("NarSize: 1234", "NarSize: 1"))
    code, body, _ = run("v1.0.0")
    assert code == 2 and body["reason"] == "host-signature-invalid"
    narinfo.unlink()
    code, body, _ = run("v1.0.0")
    assert code == 2 and body["reason"] == "host-cache-unreachable"


@needs_ssh_keygen
def test_a_key_with_a_passphrase_signs_on_a_machine_without_write_keys(
    owner: Path, tmp_path: Path, cache_dir: Path, fake: ClosureHost
) -> None:
    """ssh-keygen signs the statement; another machine publishes it."""
    key = tmp_path / "owner_key"
    key.write_text(OWNER)
    key.chmod(0o600)
    keygen = [str(SSH_KEYGEN), "-q"]
    subprocess.run(
        [*keygen, "-p", "-P", "", "-N", "a passphrase", "-f", str(key)],
        check=True, capture_output=True,
    )  # fmt: skip
    statement = tmp_path / "web-1.release"
    code, plan, said = run("v1.0.0", "--statement", str(statement))
    assert code == 3 and f"-n {SPACE}" in said
    assert plan["digest"] == (
        "sha256:" + hashlib.sha256(statement.read_bytes()).hexdigest()
    )
    askpass = tmp_path / "askpass"
    askpass.write_text("#!/bin/sh\necho 'a passphrase'\n")
    askpass.chmod(0o700)
    subprocess.run(
        [*keygen, "-Y", "sign", "-f", str(key), "-n", SPACE, str(statement)],
        check=True, capture_output=True, stdin=subprocess.DEVNULL,
        env={"SSH_ASKPASS": str(askpass), "SSH_ASKPASS_REQUIRE": "force",
             "DISPLAY": ":0", "PATH": "/usr/bin:/bin"},
    )  # fmt: skip
    code, body, _ = run("v1.0.0", "--signature", f"{statement}.sig")
    assert code == 0 and body["state"] == "signed"
    poll = make_agent(tmp_path, guarded(cache_dir), fake).run_once()
    assert poll["state"] == "deployed"


@pytest.fixture
def short_dir() -> Iterator[Path]:
    """A short directory: a unix socket path has at most 104 bytes on macOS."""
    with tempfile.TemporaryDirectory(dir="/tmp", prefix="pcl-") as name:
        yield Path(name)


def test_an_ssh_agent_signs_and_the_file_is_published_later(
    owner: Path, short_dir: Path, tmp_path: Path, cache_dir: Path
) -> None:
    agent = FakeAgent(short_dir, OWNER)
    out = tmp_path / "web-1.second.json"
    try:
        _, plan, _ = run("v1.0.0")
        code, body, _ = run(
            "v1.0.0", "--agent", "--agent-socket", str(agent.path),
            "--approve", plan["digest"], "--output", str(out),
        )  # fmt: skip
        assert code == 0 and body["state"] == "written" and agent.requests == 1
        assert not (cache_dir / plan["key"]).exists()
    finally:
        agent.close()
    code, body, _ = run("v1.0.0", "--signature", str(out))
    assert code == 0 and body["state"] == "signed"
    assert (cache_dir / plan["key"]).read_bytes() == out.read_bytes()


def test_an_agent_with_a_security_key_signs(
    short_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from piceli.artifacts import file_signing

    public, signs = _security_key()
    monkeypatch.setattr(
        file_signing, "_ask_agent", lambda path, blob, data, timeout: signs(data)
    )
    armored = agent_sign_message(public, b"m", SPACE, agent_socket=short_dir / "s")
    assert nix_verify.verify_ssh_signature(armored, b"m", public, SPACE)
    _, untouched = _security_key(flags=0)
    monkeypatch.setattr(
        file_signing, "_ask_agent", lambda path, blob, data, timeout: untouched(data)
    )
    with pytest.raises(file_signing.SigningError) as raised:
        agent_sign_message(public, b"m", SPACE, agent_socket=short_dir / "s")
    assert raised.value.code == "signing-agent-failed"


def test_countersign_says_what_is_missing(owner: Path, cache_dir: Path) -> None:
    def reason(*args: str) -> str:
        code, body, _ = run(*args)
        assert code == 2
        return str(body["reason"])

    assert reason() == "host-countersign-invalid"  # no tag
    assert reason("v9.9.9") == "host-pin-not-found"
    assert reason("v1.0.0", "--approve", "sha256:x") == "host-countersign-invalid"
    assert reason("v1.0.0", "--key", "owner", "--agent") == "host-countersign-invalid"
    assert reason("v1.0.0", "--signature", "absent") == "host-countersign-invalid"
    save_signing_key("other", generate_private_key(), "other")
    digest = run("v1.0.0")[1]["digest"]
    assert reason("v1.0.0", "--key", "other", "--approve", digest) == (
        "host-second-signature-invalid"
    )
    assert reason("v1.0.0", "--agent", "--approve", digest) == "signing-agent-failed"
    assert not (cache_dir / "piceli/web-1/second").exists()
    result = CliRunner().invoke(
        app, ["host", "countersign", "second_hosts.py:plain", "v1.0.0"]
    )
    assert json.loads(result.stdout)["reason"] == "host-countersign-invalid"


def test_gc_drops_the_signature_with_its_pointer(cache_dir: Path) -> None:
    declared = guarded(cache_dir)
    keys = {}
    for n, tag in ((1, "v1.0.0"), (2, "v1.1.0")):
        release(cache_dir, n, tag)
        keys[tag] = countersign(declared, tag).relative_to(cache_dir).as_posix()
    plan = nix.gc_plan(
        nix.CacheObjects(declared.cache), {commit_of(2): ["v1.1.0"]},
        keep_tags=1, main="main", grace_seconds=0, now=4e9,
    )  # fmt: skip
    assert keys["v1.0.0"] in plan["delete"] and keys["v1.1.0"] not in plan["delete"]
