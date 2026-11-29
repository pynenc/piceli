"""A release candidate's prebuilt releases on the build host (0.99.0).

A tag publish whose plan names the candidate's prebuild (``prebuilt``) is a
pointer move: the prebuild's manifest and narinfo are checked in a
``file://`` cache and nothing is fetched, built or pushed. A ``nix-rehearse``
build writes the rehearsal host's branch pointer to the prebuild and waits for
that host (its status reader and clock faked), then answers
``nix-rehearsed``. The cache key is real, in a credentials directory in
``tmp_path``. Nothing reaches a network, a host or a cluster.
"""

from __future__ import annotations

import contextlib
import json
from collections.abc import Callable, Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from piceli.dev import nix
from piceli.dev.model import DevError
from piceli.dev.nix_verify import manifest_digest, verify_manifest, verify_pointer
from piceli.gitops import GitOpsError
from piceli.gitops.state import nix_rehearsed_request
from piceli.hosts.model import Branch, HostError, NixHost, Tag
from piceli.infra import NixCache, NixRelease, Source
from piceli.infra.builder_serve import BuilderServe, rehearsal_hosts
from piceli.infra.nix_releases import (
    Publisher,
    check_plan,
    prebuilt_manifest,
    release_plan,
)

SECRET = nix.generate_key("cache-1")
PUBLIC = nix.public_key(SECRET)
OTHER = nix.generate_key("cache-1")
STORE = "/nix/store/" + "a" * 32 + "-nixos-system-canary-1"
NAR = "sha256:" + nix.nix32(b"\x01" * 32)
CANDIDATE = "c" * 40
BUILD_ID = "ab" * 10
PINNED = {"input": "app", "commit": CANDIDATE, "environment": "staging",
          "verified_run": "run-1", "verified_at": "2026-11-01T00:00:00Z"}  # fmt: skip


@pytest.fixture
def cache(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> NixCache:
    from piceli.infra.machines.credentials import save_credential

    monkeypatch.setenv("PICELI_CREDENTIALS_DIR", str(tmp_path / "credentials"))
    save_credential("cache-1", "nix-signing-key", SECRET)
    return NixCache(PUBLIC, url=f"file://{tmp_path / 'cache'}")


def _root(cache: NixCache) -> Path:
    return Path(str(cache.url).removeprefix("file://"))


def _source() -> Source:
    return Source("https://example.org/hosts.git", name="hosts")


def _canary(cache: NixCache) -> NixHost:
    return NixHost("canary-1", server="ssh://root@canary-1.example.org",
                   flake=".#canary-1", follow=Branch("main"), cache=cache)  # fmt: skip


def _web(cache: NixCache) -> NixHost:
    return NixHost("web-1", server="ssh://root@web-1.example.org",
                   flake=".#web-1", follow=Tag("web-v*"), cache=cache)  # fmt: skip


def _prebuild(
    cache: NixCache,
    host: NixHost,
    *,
    secret: str = SECRET,
    narinfo: bool = True,
    narinfo_secret: str = SECRET,
) -> dict[str, Any]:
    """Put a prebuild of ``host`` at :data:`CANDIDATE` into the cache, as a
    commit-only publish leaves it: its signed manifest and narinfo."""
    body = nix.sign_manifest(
        nix.manifest(
            name=str(host.build), commit=CANDIDATE, tag=None,
            target=host.attribute,
            published={"store_path": STORE, "nar_hash": NAR, "nar_size": 7,
                       "system": "x86_64-linux", "closure_size": 4096},
            host="builder-1", key="cache-1", pinned=PINNED,
        ),
        secret,
    )  # fmt: skip
    root = _root(cache)
    target = root / nix.manifest_key(str(host.build), CANDIDATE)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps(body, sort_keys=True))
    if narinfo:
        fingerprint = f"1;{STORE};{NAR};7;".encode()
        (root / f"{'a' * 32}.narinfo").write_text(
            f"StorePath: {STORE}\nURL: nar/a.nar\nCompression: none\n"
            f"NarHash: {NAR}\nNarSize: 7\nReferences: \n"
            f"Sig: {nix.sign(narinfo_secret, fingerprint)}\n"
        )
    return body


def _prebuilt(body: dict[str, Any]) -> dict[str, str]:
    return {"store_path": STORE, "nar_hash": NAR,
            "manifest_sha256": manifest_digest(body), "candidate": CANDIDATE}  # fmt: skip


def _tag_plan(cache: NixCache, body: dict[str, Any]) -> dict[str, Any]:
    target = NixRelease(_web(cache), source=_source(), builder="builder-1").target()
    plan = release_plan(target, CANDIDATE, "web-v1.0.0", PINNED)
    return plan | {"prebuilt": _prebuilt(body)}


def _rehearse_plan(
    cache: NixCache, body: dict[str, Any], timeout: float = 60
) -> dict[str, Any]:
    host = _canary(cache)
    target = NixRelease(host, source=_source(), builder="builder-1").target()
    plan = release_plan(target, CANDIDATE, None, PINNED)
    return plan | {
        "prebuilt": _prebuilt(body),
        "rehearse": {
            "branch": "main",
            "pointer": nix.pointer_key(str(host.build), "branch", "main"),
            "timeout": timeout,
            "host": "canary-1",
        },
    }


def _never(*_args: Any, **_kwargs: Any) -> Any:
    raise AssertionError("a pointer-only publish fetches, builds and pushes nothing")


def _publisher(cache: NixCache) -> Publisher:
    return Publisher([cache], build=_never, push=_never, host="builder-1",
                     fetch=_never)  # fmt: skip


@contextlib.contextmanager
def _stage(_name: str) -> Iterator[None]:
    yield


# ------------------------------------------------------------------ check_plan


def test_check_plan_accepts_a_prebuild_and_a_rehearsal(cache: NixCache) -> None:
    body = _prebuild(cache, _canary(cache))
    assert check_plan(_tag_plan(cache, body))["prebuilt"]["candidate"] == CANDIDATE
    plan = _rehearse_plan(cache, body)
    assert check_plan(plan)["rehearse"]["host"] == "canary-1"
    # The digest without its "sha256:" prefix is the same digest.
    plain = plan | {"prebuilt": plan["prebuilt"] | {
        "manifest_sha256": manifest_digest(body).removeprefix("sha256:")}}  # fmt: skip
    check_plan(plain)


@pytest.mark.parametrize(
    "change",
    [
        {"prebuilt": "yes"},
        {"prebuilt": {"store_path": STORE}},
        {"prebuilt_extra": {"more": "x"}},
        {"prebuilt_store": "/tmp/not-a-store-path"},
        {"prebuilt_nar": "sha256:short"},
        {"prebuilt_candidate": "c" * 12},
        {"rehearse": {"branch": "main"}},
        {"rehearse_pointer": "piceli/web-1/refs/heads/main.json"},
        {"rehearse_timeout": 0},
        {"rehearse_timeout": True},
        {"rehearse_host": "Canary_1"},
        {"rehearse_branch": "a..b"},
        {"branch": "main", "pointers": ["piceli/canary-1/refs/heads/main.json"]},
        {"tag": "canary-v1", "pointers": ["piceli/canary-1/refs/tags/canary-v1.json"]},
        {"prebuilt": None},
    ],
    ids=[
        "prebuilt-not-a-mapping", "prebuilt-missing-fields", "prebuilt-extra-field",
        "prebuilt-store-path", "prebuilt-nar-hash", "prebuilt-candidate",
        "rehearse-missing-fields", "rehearse-other-build-pointer",
        "rehearse-timeout-zero", "rehearse-timeout-bool", "rehearse-host",
        "rehearse-branch", "rehearse-with-a-branch", "rehearse-with-a-tag",
        "rehearse-without-prebuild",
    ],
)  # fmt: skip
def test_check_plan_refuses_malformed_prebuilt_and_rehearse(
    cache: NixCache, change: dict[str, Any]
) -> None:
    plan = _rehearse_plan(cache, _prebuild(cache, _canary(cache)))
    for key, value in change.items():
        group, _, field = key.partition("_")
        if group in ("prebuilt", "rehearse") and field:
            names = {"store": "store_path", "nar": "nar_hash"}
            if field == "extra":
                plan[group] = dict(plan[group]) | value
            else:
                plan[group] = dict(plan[group]) | {names.get(field, field): value}
        else:
            plan[key] = value
    with pytest.raises(ValueError):
        check_plan(plan)


# ------------------------------------------------------------------ pointer-only publish


def test_a_pointer_only_publish_uploads_one_manifest_and_its_pointers(
    cache: NixCache, tmp_path: Path
) -> None:
    web = _web(cache)
    body = _prebuild(cache, web)
    plan = _tag_plan(cache, body)
    entry = {"id": BUILD_ID, "kind": "nix-publish", "plan": plan}
    said: list[str] = []
    done = _publisher(cache).publish(entry, tmp_path / "unused", said.append, _stage)
    root = _root(cache)
    manifests = sorted(p.name for p in (root / "piceli" / "web-1").glob("*.json"))
    assert manifests == [f"{CANDIDATE}.json"]
    stored = json.loads((root / plan["manifest"]).read_text())
    assert stored == done["manifest"]
    assert verify_manifest(stored, PUBLIC)
    assert stored["tag"] == "web-v1.0.0" and stored["pinned"] == PINNED
    for field in ("store_path", "nar_hash", "nar_size", "system", "closure_size",
                  "built_at", "host", "attribute"):  # fmt: skip
        assert stored[field] == body[field], field
    pointer = json.loads((root / plan["pointers"][0]).read_text())
    assert verify_pointer(pointer, PUBLIC)
    assert pointer["manifest_sha256"] == manifest_digest(stored)
    assert done["pointers"] == [{"ref": "refs/tags/web-v1.0.0", "commit": CANDIDATE,
                                 "published_at": pointer["published_at"]}]  # fmt: skip
    assert any("nothing to build" in line for line in said)
    # A retry of the same plan finds the manifest the first one rewrote.
    again = _publisher(cache).publish(entry, tmp_path / "unused", said.append, _stage)
    assert again["manifest"]["tag"] == "web-v1.0.0"


def _break(cache: NixCache, how: str) -> dict[str, Any]:
    web = _web(cache)
    if how == "no-manifest":
        body = _prebuild(cache, _canary(cache))  # another build's prebuild
        return _tag_plan(cache, body)
    if how == "no-narinfo":
        return _tag_plan(cache, _prebuild(cache, web, narinfo=False))
    if how == "manifest-other-key":
        return _tag_plan(cache, _prebuild(cache, web, secret=OTHER))
    if how == "narinfo-other-key":
        return _tag_plan(cache, _prebuild(cache, web, narinfo_secret=OTHER))
    plan = _tag_plan(cache, _prebuild(cache, web))
    if how == "other-nar-hash":
        plan["prebuilt"]["nar_hash"] = "sha256:" + nix.nix32(b"\x02" * 32)
    elif how == "other-store-path":
        plan["prebuilt"]["store_path"] = "/nix/store/" + "b" * 32 + "-other"
    elif how == "other-digest":
        plan["prebuilt"]["manifest_sha256"] = "sha256:" + "0" * 64
    return plan


@pytest.mark.parametrize(
    "how",
    ["no-manifest", "no-narinfo", "manifest-other-key", "narinfo-other-key",
     "other-nar-hash", "other-store-path", "other-digest"],
)  # fmt: skip
def test_a_missing_or_mismatched_prebuild_is_nix_prebuilt_missing(
    cache: NixCache, tmp_path: Path, how: str
) -> None:
    plan = _break(cache, how)
    entry = {"id": BUILD_ID, "kind": "nix-publish", "plan": plan}
    with pytest.raises(DevError) as raised:
        _publisher(cache).publish(entry, tmp_path, lambda _l: None, _stage)
    assert raised.value.code == "nix-prebuilt-missing"
    assert not (_root(cache) / plan["pointers"][0]).exists()


def test_the_prebuild_is_read_through_the_given_reader(cache: NixCache) -> None:
    body = _prebuild(cache, _web(cache))
    plan = check_plan(_tag_plan(cache, body))
    asked: list[str] = []

    def read(found: Any, keys: Any, key: str) -> bytes | None:
        asked.append(key)
        path = _root(found) / key
        return path.read_bytes() if path.is_file() else None

    assert prebuilt_manifest(cache, plan, None, read) == body
    assert asked == [plan["manifest"], f"{'a' * 32}.narinfo"]


# ------------------------------------------------------------------ builder serve


class _Channel:
    """A controller status with ``builds_wanted``; the requests sent."""

    def __init__(self, entries: list[dict[str, Any]]) -> None:
        self.entries = entries
        self.requests: list[dict[str, Any]] = []

    def read_status(self) -> dict[str, Any]:
        return {"controller": {"builds_wanted": self.entries}}

    def add_request(self, _key: str, body: dict[str, Any]) -> None:
        self.requests.append(body)

    def answers(self, kind: str) -> list[dict[str, Any]]:
        return [body for body in self.requests if body["kind"] == kind]


def _entry(plan: dict[str, Any], builder: str = "builder-1") -> dict[str, Any]:
    return {"id": BUILD_ID, "kind": "nix-rehearse", "release": "canary-1",
            "builder": builder, "candidate": CANDIDATE,
            "commits": {"hosts": CANDIDATE},
            "urls": {"hosts": "https://example.org/hosts.git"},
            "plan": plan, "claimed": {}}  # fmt: skip


def _serve(
    cache: NixCache,
    tmp_path: Path,
    entry: dict[str, Any],
    *,
    status: Callable[[Any], dict[str, Any]] | None = None,
    rehearsals: dict[str, Any] | None = None,
    said: list[str] | None = None,
) -> tuple[BuilderServe, _Channel]:
    clock = {"now": 1_000_000.0}
    channel = _Channel([entry])
    worker = BuilderServe(
        host="builder-1",
        image="",
        channel=channel,
        container=lambda *_a: 1,
        push=None,
        index=None,
        root=tmp_path / "builder",
        say=said.append if said is not None else lambda _l: None,
        clock=lambda: clock["now"],
        sleep=lambda seconds: clock.update(now=clock["now"] + seconds),
        publisher=_publisher(cache),
        images=False,
        rehearsals={"canary-1": _canary(cache)} if rehearsals is None else rehearsals,
        host_status=status,
    )
    return worker, channel


def _pointer(cache: NixCache) -> dict[str, Any]:
    key = nix.pointer_key("canary-1", "branch", "main")
    return dict(json.loads((_root(cache) / key).read_text()))


def test_a_rehearsal_is_claimed_only_by_its_builder_and_when_declared(
    cache: NixCache, tmp_path: Path
) -> None:
    plan = _rehearse_plan(cache, _prebuild(cache, _canary(cache)))
    said: list[str] = []
    other, _ = _serve(cache, tmp_path, _entry(plan, builder="builder-2"))
    assert other.pick() is None
    undeclared, _ = _serve(cache, tmp_path, _entry(plan), rehearsals={}, said=said)
    assert undeclared.pick() is None
    assert any("declares no Candidate(rehearse=...)" in line for line in said)
    elsewhere = {"canary-1": _web(cache)}  # a host that is not the plan's
    moved, _ = _serve(cache, tmp_path, _entry(plan), rehearsals=elsewhere, said=said)
    assert moved.pick() is None
    assert any("names another host, branch or build" in line for line in said)
    worker, _ = _serve(cache, tmp_path, _entry(plan))
    assert worker.pick() == _entry(plan)
    # Its claim carries the cache key's proof, as a publish's does.
    assert worker.publisher.proof(_entry(plan), "builder-1")


def test_a_deployed_rehearsal_answers_passed_with_its_checks(
    cache: NixCache, tmp_path: Path
) -> None:
    body = _prebuild(cache, _canary(cache))
    entry = _entry(_rehearse_plan(cache, body))
    reads: list[int] = []

    def status(host: Any) -> dict[str, Any]:
        assert host.name == "canary-1"
        reads.append(1)
        if len(reads) < 3:  # the agent has not polled yet
            return {"current": {"commit": "d" * 40}}
        published = _pointer(cache)["published_at"]
        attempt = {"commit": CANDIDATE, "published_at": published,
                   "state": "deployed",
                   "stages": [{"name": "verify", "state": "passed", "seconds": 0.5},
                              {"name": "checks", "state": "passed", "seconds": 3}],
                   "checks": [{"name": "http", "kind": "http", "state": "passed",
                               "tries": 1, "seconds": 0.2}]}  # fmt: skip
        return {"current": {"commit": CANDIDATE, "published_at": published},
                "last_attempt": attempt}  # fmt: skip

    worker, channel = _serve(cache, tmp_path, entry, status=status)
    assert worker.run(entry) == BUILD_ID
    pointer = _pointer(cache)
    assert verify_pointer(pointer, PUBLIC)
    assert pointer["ref"] == "refs/heads/main" and pointer["commit"] == CANDIDATE
    # The pointer names the prebuild's own manifest: no new one was written.
    assert pointer["manifest_sha256"] == manifest_digest(body)
    stored = json.loads(
        (_root(cache) / nix.manifest_key("canary-1", CANDIDATE)).read_text()
    )
    assert stored == body
    (answer,) = channel.answers("nix-rehearsed")
    assert answer["outcome"] == "passed" and answer["reason"] is None
    assert answer["published_at"] == pointer["published_at"]
    assert answer["waited_seconds"] == 20.0
    assert answer["attempt"]["checks"] == [{"name": "http", "passed": True}]
    assert answer["attempt"]["stages"]["checks"]["state"] == "passed"
    assert not channel.answers("build-failed")


def test_a_failed_rehearsal_answers_failed_with_the_hosts_reason(
    cache: NixCache, tmp_path: Path
) -> None:
    entry = _entry(_rehearse_plan(cache, _prebuild(cache, _canary(cache))))

    def status(_host: Any) -> dict[str, Any]:
        attempt = {"commit": CANDIDATE, "published_at": _pointer(cache)["published_at"],
                   "state": "rolled-back",
                   "checks": [{"name": "http", "state": "failed"}]}  # fmt: skip
        return {"current": {"commit": "d" * 40}, "last_attempt": attempt}

    worker, channel = _serve(cache, tmp_path, entry, status=status)
    worker.run(entry)
    (answer,) = channel.answers("nix-rehearsed")
    assert answer["outcome"] == "failed"
    assert answer["reason"] == "host-rolled-back"
    assert answer["attempt"]["checks"] == [
        {"name": "http", "passed": False, "code": "host-check-failed"}
    ]


def test_a_rehearsal_that_never_deploys_times_out(
    cache: NixCache, tmp_path: Path
) -> None:
    entry = _entry(_rehearse_plan(cache, _prebuild(cache, _canary(cache)), 30))
    worker, channel = _serve(
        cache, tmp_path, entry, status=lambda _h: {"current": {"commit": "d" * 40}}
    )
    worker.run(entry)
    (answer,) = channel.answers("nix-rehearsed")
    assert answer["outcome"] == "timeout"
    assert answer["reason"] == "nix-rehearsal-timeout"
    assert answer["waited_seconds"] == 30.0


def test_an_unreachable_rehearsal_host_times_out_unreachable(
    cache: NixCache, tmp_path: Path
) -> None:
    entry = _entry(_rehearse_plan(cache, _prebuild(cache, _canary(cache)), 30))

    def status(_host: Any) -> dict[str, Any]:
        raise HostError("host-unreachable", "ssh to canary-1.example.org: no route")

    said: list[str] = []
    worker, channel = _serve(cache, tmp_path, entry, status=status, said=said)
    worker.run(entry)
    (answer,) = channel.answers("nix-rehearsed")
    assert answer["outcome"] == "timeout"
    assert answer["reason"] == "nix-rehearsal-unreachable"
    assert "no route" in answer["message"]
    # Each new failure is said once, not at every read.
    assert len([line for line in said if "cannot read the status" in line]) == 1


def test_a_missing_prebuild_answers_build_failed_before_any_wait(
    cache: NixCache, tmp_path: Path
) -> None:
    body = _prebuild(cache, _canary(cache), narinfo=False)
    entry = _entry(_rehearse_plan(cache, body))

    def status(_host: Any) -> dict[str, Any]:
        raise AssertionError("no wait without the prebuild")

    worker, channel = _serve(cache, tmp_path, entry, status=status)
    worker.run(entry)
    (failed,) = channel.answers("build-failed")
    assert failed["reason"].startswith("nix-prebuilt-missing")
    assert not channel.answers("nix-rehearsed")
    key = nix.pointer_key("canary-1", "branch", "main")
    assert not (_root(cache) / key).exists()


def test_run_refuses_an_undeclared_rehearsal(cache: NixCache, tmp_path: Path) -> None:
    entry = _entry(_rehearse_plan(cache, _prebuild(cache, _canary(cache))))
    worker, channel = _serve(cache, tmp_path, entry, rehearsals={})
    worker.run(entry)
    (failed,) = channel.answers("build-failed")
    assert failed["reason"].startswith("nix-rehearsal-undeclared")
    key = nix.pointer_key("canary-1", "branch", "main")
    assert not (_root(cache) / key).exists()


def test_rehearsal_hosts_reads_the_candidate_declaration(cache: NixCache) -> None:
    canary = NixRelease(_canary(cache), source=_source(), builder="builder-1")
    web = NixRelease(_web(cache), source=_source(), builder="builder-1")

    def cluster(rehearse: Any) -> Any:
        candidate = SimpleNamespace(rehearse=rehearse)
        return SimpleNamespace(controller=SimpleNamespace(candidate=candidate))

    assert rehearsal_hosts(cluster(("canary-1",)), [canary, web]) == {
        "canary-1": canary.host
    }
    assert rehearsal_hosts(cluster((canary,)), []) == {"canary-1": canary.host}
    assert rehearsal_hosts(cluster(("gone-1",)), [canary]) == {}
    # A composition without the 0.99.0 field, or without a candidate.
    assert rehearsal_hosts(SimpleNamespace(controller=SimpleNamespace(
        candidate=SimpleNamespace())), [canary]) == {}  # fmt: skip
    assert rehearsal_hosts(SimpleNamespace(controller=None), [canary]) == {}


# ------------------------------------------------------------------ the request


def test_the_nix_rehearsed_request_body() -> None:
    attempt = {
        "commit": CANDIDATE,
        "stages": [{"name": f"s{n}", "state": "passed", "seconds": n}
                   for n in range(40)],
        "checks": [{"name": "http", "state": "passed"},
                   {"name": "unit", "state": "failed"}, "junk"],
        "secret": "never copied",
    }  # fmt: skip
    _key, body = nix_rehearsed_request(
        BUILD_ID, "builder-1", "failed", reason="host-deploy-failed",
        message="x" * 1000, attempt=attempt,
        published_at="2026-11-29T10:00:00.000001Z", waited_seconds=12.34,
    )  # fmt: skip
    assert body["kind"] == "nix-rehearsed"
    assert set(body) == {"schema", "kind", "id", "host", "outcome", "reason",
                         "message", "attempt", "published_at",
                         "waited_seconds"}  # fmt: skip
    assert body["id"] == BUILD_ID and body["host"] == "builder-1"
    assert body["outcome"] == "failed" and body["reason"] == "host-deploy-failed"
    assert len(body["message"]) == 300
    assert set(body["attempt"]) == {"stages", "checks"}
    assert len(body["attempt"]["stages"]) == 16
    assert body["attempt"]["stages"]["s3"] == {"state": "passed", "seconds": 3}
    assert body["attempt"]["checks"] == [
        {"name": "http", "passed": True},
        {"name": "unit", "passed": False, "code": "host-check-failed"},
    ]
    assert body["waited_seconds"] == 12.3
    _key, empty = nix_rehearsed_request(BUILD_ID, "builder-1", "timeout")
    assert empty["attempt"] is None and empty["reason"] is None
    with pytest.raises(GitOpsError):
        nix_rehearsed_request(BUILD_ID, "builder-1", "deployed")
    with pytest.raises(GitOpsError):
        nix_rehearsed_request("rehearse-1", "builder-1", "passed")
