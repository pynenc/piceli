"""Prebuilt and rehearsed releases of a release candidate (0.99.0).

No network, no threads, no Git: a fake clock, fake heads and ``flake.lock``
files, a real cache key that signs the manifests the fake build host
answers with, and the wanted-build store of the controller's state.
"""

from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any

import pytest

from piceli.dev import nix
from piceli.gitops import GitOpsError
from piceli.gitops.candidate_releases import (
    NOT_PINNED,
    REHEARSAL_FAILED,
    REHEARSE_KIND,
    REHEARSE_TIMEOUT,
    RELEASE_FAILED,
    ReleaseView,
    check_declared,
    prebuilt_for,
)
from piceli.gitops.candidates import (
    STATE_KEY,
    Candidate,
    Candidates,
    describe,
    describe_releases,
    describe_steps,
    status_view,
)
from piceli.infra import Source
from piceli.infra.cluster import ClusterError
from piceli.infra.nix_releases import KIND, Releases, ReleaseTarget, digest
from piceli.infra.promotion import Promotion
from piceli.infra.remote_builds import STATE_KEY as WANTED
from piceli.infra.remote_builds import claim, failed

NOW = 2_000_000_000.0
C, D = "c" * 40, "d" * 40
H1, H2, H3 = "1" * 40, "2" * 40, "3" * 40
SECRET = nix.generate_key("cache-1")
PUBLIC = nix.public_key(SECRET)
STORE = "/nix/store/" + "a" * 32 + "-nixos-system-web-1"
NAR = "sha256:" + nix.nix32(b"\x01" * 32)
HOSTS = Source("https://git.example.org/hosts.git", name="hosts")
GATE = Promotion("app", "staging", "app")


def _iso(seconds: float) -> str:
    from datetime import UTC, datetime

    return datetime.fromtimestamp(seconds, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def target(name: str, *, branch: str | None = None, gate: Any = GATE) -> Any:
    return ReleaseTarget(
        name=name,
        build=name,
        attribute=f".#nixosConfigurations.{name}.config.system.build.toplevel",
        pattern="" if branch else "web-v*",
        prereleases=False,
        source=HOSTS,
        builder="builder-1",
        auto_approve=True,
        store_url="https://cache.example.org",
        public_key=PUBLIC,
        gate=gate,
        branch=branch,
    )


def lock(rev: str) -> bytes:
    """A ``flake.lock`` that pins the input ``app`` to ``rev``."""
    return json.dumps({
        "nodes": {
            "root": {"inputs": {"app": "app"}},
            "app": {"locked": {"type": "github", "owner": "example",
                               "repo": "app", "rev": rev}},
        },
        "root": "root",
        "version": 7,
    }).encode()  # fmt: skip


def pinned(rev: str) -> dict[str, Any]:
    return {"input": "app", "commit": rev, "environment": "staging",
            "verified_run": "run-1", "verified_at": _iso(NOW - 60)}  # fmt: skip


def passed(*commits: tuple[str, float]) -> dict[str, Any]:
    return {
        "staging": {
            "app": {
                commit: {
                    "first_run": f"run-{i}",
                    "first_at": _iso(at),
                    "last_run": f"run-{i}",
                    "last_at": _iso(at),
                }
                for i, (commit, at) in enumerate(commits)
            }
        }
    }


class Rig:
    """Candidates with releases: a fake clock, heads and locks."""

    def __init__(self, *, releases: tuple[str, ...] = ("web-1",),
                 rehearse: tuple[str, ...] = (),
                 steps: tuple[Any, ...] = ()) -> None:  # fmt: skip
        self.now = NOW
        self.state: dict[str, Any] = {}
        self.logs: list[str] = []
        self.heads = {"main": H1}
        #: head commit -> the app commit its flake.lock pins
        self.pins = {H1: C, H2: C, H3: D}
        self.targets = {
            "web-1": target("web-1"),
            "canary-1": target("canary-1", branch="canary"),
        }
        self.setting = Candidate(
            environment="staging", quiet="0s", releases=releases, rehearse=rehearse,
            steps=steps,
        )  # fmt: skip
        self.candidates = Candidates(
            self.state,
            self.setting,
            clock=lambda: self.now,
            log=self.logs.append,
            artifacts=lambda _d, run, env=None: {"run": run, "components": []},
            spawn=lambda work: work(),
        )
        self.commits: list[tuple[str, float]] = [(C, NOW - 10)]

    def view(self) -> ReleaseView:
        return ReleaseView(
            targets=self.targets,
            refs={"hosts": SimpleNamespace(branches=dict(self.heads), tags={})},
            lock=lambda _t, commit: lock(self.pins[commit]),
            gate=lambda _t, commit: pinned(self.pins[commit]),
            sources=[("hosts", HOSTS.url)],
        )

    def steps_view(self) -> Any:
        """0.99.0: what the candidate steps see (the hosts source, its heads)."""
        from piceli.gitops.candidate_steps import StepView

        hosts = SimpleNamespace(key="hosts", url=HOSTS.url, records=("config/**",))
        return StepView(
            sources={"hosts": hosts},
            refs={"hosts": SimpleNamespace(branches=dict(self.heads), tags={})},
            release_sources=("hosts",),
        )

    def poll(self) -> None:
        self.candidates.poll(
            passed(*self.commits), {"schema": "history"}, sources=["app"],
            releases=self.view(), steps=self.steps_view(),
        )  # fmt: skip

    def step_done(self, name: str = "sign", *, host: str = "builder-1",
                  **answer: Any) -> str:  # fmt: skip
        """0.99.0: the build host claims the step and answers
        ``candidate-step-done`` through :meth:`Candidates.step_done`."""
        from piceli.gitops.state import candidate_step_done_request

        build = self.record()["steps"][name]["build"]
        self.claim(build, host)
        fields = {"outcome": "passed", "commit": None, "files": [], "seconds": 1.5}
        self.candidates.step_done(
            candidate_step_done_request(build, host, fields | answer)[1]
        )
        return build

    def record(self, commit: str = C) -> dict[str, Any]:
        return self.state[STATE_KEY][commit]

    def release(self, name: str = "web-1", commit: str = C) -> dict[str, Any]:
        return self.record(commit)["releases"][name]

    def wanted(self) -> dict[str, Any]:
        return self.state.setdefault(WANTED, {})

    def claim(self, build: str, host: str = "builder-1") -> None:
        claim(self.state, {"id": build, "host": host}, self.now)

    def publish(self, name: str = "web-1", *, host: str = "builder-1",
                tag: Any = None) -> str:  # fmt: skip
        """The build host claims the prebuild and answers ``nix-published``."""
        build = self.release(name)["build"]
        plan = self.wanted()[build]["plan"]
        self.claim(build, host)
        self.candidates.published(
            {
                "id": build,
                "host": host,
                "manifest": manifest(plan, tag=tag),
                "pointers": [],
                "receipt": {},
            }
        )
        return build

    def rehearsed(self, outcome: str, *, host: str = "builder-1",
                  claimed: bool = True, **extra: Any) -> str:  # fmt: skip
        build = self.release("canary-1")["rehearsal"]["build"]
        if claimed:
            self.claim(build, host)
        self.candidates.rehearsed(
            {
                "kind": "nix-rehearsed",
                "id": build,
                "host": host,
                "outcome": outcome,
                "reason": None,
                "message": None,
                "attempt": {
                    "stages": {"wait": {"seconds": 42.0}},
                    "checks": [{"name": "http", "passed": outcome == "passed"}],
                },
                "published_at": _iso(self.now),
                "waited_seconds": 42.0,
            }
            | extra
        )
        return build


def manifest(plan: dict[str, Any], *, tag: Any = None) -> dict[str, Any]:
    """The manifest a build host signs for ``plan``."""
    body = nix.manifest(
        name=plan["name"], commit=plan["commit"], tag=tag, target=plan["attribute"],
        published={"store_path": STORE, "nar_hash": NAR, "nar_size": 7,
                   "system": "x86_64-linux", "closure_size": 4096},
        host="builder-1", key="cache-1", pinned=plan.get("pinned"),
    )  # fmt: skip
    return nix.sign_manifest(body, SECRET)


# ------------------------------------------------------------- declaration


def test_a_declaration_without_releases_keeps_its_dictionary() -> None:
    setting = Candidate(environment="staging")
    assert setting.to_dict() == {
        "environment": "staging",
        "quiet": "30m",
        "keep": 5,
        "copies": [],
    }
    assert Candidate.from_dict(setting.to_dict()) == setting
    assert (setting.releases, setting.rehearse, setting.release_branch) == (
        (), (), "main",
    )  # fmt: skip


def test_a_declaration_with_releases_round_trips_as_names() -> None:
    from piceli.hosts.model import NixHost, Tag
    from piceli.infra import NixRelease

    cache = nix.NixCache(PUBLIC, url="file:///var/cache/nix-web")
    web = NixHost("web-1", server="ssh://root@web-1.example.org", flake=".#web-1",
                  follow=Tag("web-v*"), cache=cache)  # fmt: skip
    release = NixRelease(web, source=HOSTS, builder="builder-1")
    setting = Candidate(
        environment="staging",
        releases=(release,),
        rehearse=("canary-1",),
        release_branch="release",
    )
    assert setting.releases == ("web-1",)
    body = setting.to_dict()
    assert body["releases"] == ["web-1"]
    assert body["rehearse"] == ["canary-1"]
    assert body["release_branch"] == "release"
    assert Candidate.from_dict(json.loads(json.dumps(body))) == setting


@pytest.mark.parametrize(
    "kwargs, words",
    [
        ({"releases": "web-1"}, "list of NixRelease"),
        ({"releases": ("Web 1",)}, "list of NixRelease"),
        ({"releases": ("web-1", "web-1")}, "twice"),
        ({"releases": ("web-1",), "rehearse": ("web-1",)}, "twice"),
        ({"release_branch": "a..b"}, "branch"),
        ({"release_branch": ""}, "branch"),
    ],
)
def test_invalid_release_declarations_are_refused(
    kwargs: dict[str, Any], words: str
) -> None:
    with pytest.raises(ClusterError, match=words):
        Candidate(environment="staging", **kwargs)


def _composition(*targets: Any) -> Any:
    env = SimpleNamespace(sources=[(SimpleNamespace(key="app"), "main")])
    return SimpleNamespace(
        environment=lambda name: env if name == "staging" else None,
        nix_releases=targets,
    )


@pytest.mark.parametrize(
    "targets, kwargs, words",
    [
        ((), {"releases": ("web-1",)}, "no NixRelease"),
        ((target("web-1", gate=None),), {"releases": ("web-1",)}, "no gate"),
        (
            (target("web-1", gate=Promotion("app", "production", "app")),),
            {"releases": ("web-1",)},
            "gate checks",
        ),
        (
            (target("web-1", gate=Promotion("lib", "staging", "lib")),),
            {"releases": ("web-1",)},
            "gate checks",
        ),
        ((target("web-1"),), {"rehearse": ("web-1",)}, "Branch"),
    ],
)
def test_the_composition_checks_the_named_releases(
    targets: tuple[Any, ...], kwargs: dict[str, Any], words: str
) -> None:
    why = check_declared(
        Candidate(environment="staging", **kwargs), _composition(*targets)
    )
    assert why is not None and words in why


def test_the_composition_holds_gated_releases_and_a_branch_rehearsal() -> None:
    setting = Candidate(environment="staging", releases=("web-1",),
                        rehearse=("canary-1",))  # fmt: skip
    composition = _composition(target("web-1"), target("canary-1", branch="canary"))
    assert check_declared(setting, composition) is None
    assert check_declared(Candidate(environment="staging"), _composition()) is None


# ------------------------------------------------------------- prebuild


def test_a_head_that_pins_the_candidate_is_prebuilt() -> None:
    rig = Rig()
    rig.poll()
    record, release = rig.record(), rig.release()
    assert record["state"] == "building"
    assert release["state"] == "building"
    assert release["commit"] == H1
    entry = rig.wanted()[release["build"]]
    assert entry["kind"] == KIND
    assert entry["candidate"] == C
    assert entry["builder"] == "builder-1"
    assert entry["commits"] == {"hosts": H1}
    plan = entry["plan"]
    assert (plan["commit"], plan["tag"], plan["pointers"]) == (H1, None, [])
    assert "branch" not in plan
    assert plan["pinned"] == pinned(C)
    assert entry["digest"] == digest(plan)
    assert describe(status_view(rig.state)[0]).endswith("building (0/1 prebuilt)")


def test_a_head_that_pins_another_commit_waits() -> None:
    rig = Rig()
    rig.heads["main"] = H3  # pins D
    rig.poll()
    record, release = rig.record(), rig.release()
    assert record["state"] == "building"
    assert record["reason"] == NOT_PINNED
    assert H3[:12] in record["detail"] and D[:12] in record["detail"]
    assert release["state"] == "waiting"
    assert release["reason"] == NOT_PINNED
    assert not rig.wanted()
    rig.heads["main"] = H1  # the branch now pins the candidate
    rig.poll()
    assert rig.release()["state"] == "building"
    assert rig.record()["reason"] is None


def test_a_published_prebuild_is_built_and_the_candidate_ready() -> None:
    rig = Rig()
    rig.poll()
    build = rig.publish()
    assert build not in rig.wanted()
    release = rig.release()
    assert release["state"] == "built"
    assert release["store_path"] == STORE
    assert release["nar_hash"] == NAR
    assert release["manifest_sha256"].startswith("sha256:")
    assert len(release["manifest_sha256"]) == len("sha256:") + 64
    rig.poll()
    assert rig.record()["state"] == "ready"
    view = status_view(rig.state)[0]
    assert view["releases"]["web-1"]["state"] == "built"
    assert describe_releases(view) == [f"  web-1: built {H1[:12]} {STORE}"]


def test_an_answer_with_another_tag_or_from_another_host_is_refused() -> None:
    rig = Rig()
    rig.poll()
    with pytest.raises(GitOpsError, match="another tag"):
        rig.publish(tag="web-v1.0.0")
    build = rig.release()["build"]
    plan = rig.wanted()[build]["plan"]
    with pytest.raises(GitOpsError, match="holds no claim"):
        rig.candidates.published(
            {
                "id": build,
                "host": "builder-2",
                "manifest": manifest(plan),
                "pointers": [],
            }
        )
    assert rig.release()["state"] == "building"


def test_a_failed_prebuild_fails_the_candidate_until_a_request() -> None:
    rig = Rig()
    rig.poll()
    build = rig.release()["build"]
    rig.claim(build)
    failed(rig.state, {"id": build, "host": "builder-1",
                       "reason": "nix build failed", "log_tail": "x\nerror: y\n"})  # fmt: skip
    rig.poll()
    record = rig.record()
    assert record["state"] == "failed"
    assert record["reason"] == RELEASE_FAILED
    assert record["detail"] == "web-1: nix build failed: error: y"
    assert build not in rig.wanted()
    rig.candidates.request(C)
    rig.poll()
    release = rig.release()
    assert release["state"] == "building"
    assert release["attempt"] == 2
    assert release["build"] != build
    assert rig.record()["state"] == "building"


def test_a_newer_head_that_pins_the_candidate_prebuilds_again() -> None:
    rig = Rig()
    rig.poll()
    first = rig.release()["build"]
    rig.heads["main"] = H2  # still pins C: the building prebuild is replaced
    rig.poll()
    second = rig.release()["build"]
    assert second != first
    assert first not in rig.wanted() and second in rig.wanted()
    assert rig.release()["commit"] == H2
    rig.publish()
    rig.poll()
    assert rig.record()["state"] == "ready"
    rig.heads["main"] = H3  # pins D: the built prebuild of H2 stays
    rig.poll()
    assert rig.record()["state"] == "ready"
    assert rig.release()["commit"] == H2
    rig.heads["main"] = H1  # pins C again: a new prebuild
    rig.poll()
    assert rig.record()["state"] == "building"
    assert rig.release()["state"] == "building"
    assert rig.release()["commit"] == H1


def test_a_superseded_candidate_drops_its_wanted_builds() -> None:
    rig = Rig()
    rig.poll()
    build = rig.release()["build"]
    rig.commits.append((D, NOW - 5))
    rig.pins[H1] = D  # the branch moved on with the newer commit
    rig.poll()
    assert rig.record(C)["state"] == "cancelled"
    assert build not in rig.wanted()
    assert rig.release(commit=C)["state"] == "waiting"


# ------------------------------------------------------------- tag plans


def _built_state() -> dict[str, Any]:
    rig = Rig()
    rig.poll()
    rig.publish()
    rig.poll()
    return rig.state


def test_a_tag_plan_at_a_prebuilt_commit_names_the_prebuild() -> None:
    state = _built_state()
    release = state[STATE_KEY][C]["releases"]["web-1"]
    web = target("web-1")
    releases = Releases(state, clock=lambda: NOW)

    def poll(tags: dict[str, str]) -> None:
        releases.poll(
            [web], {"hosts": SimpleNamespace(tags=tags, branches={})},
            gate=lambda _t, commit: pinned({H1: C, H3: D}[commit]),
            lock=lambda _t, commit: lock({H1: C, H3: D}[commit]),
            sources=[("hosts", HOSTS.url)],
        )  # fmt: skip

    poll({"web-v1.0.0": H3})  # the baseline
    poll({"web-v1.0.0": H3, "web-v1.1.0": H1})
    plan = state["nix_releases"]["web-1"]["plan"]
    assert plan["tag"] == "web-v1.1.0"
    assert plan["prebuilt"] == {
        "store_path": STORE,
        "nar_hash": NAR,
        "manifest_sha256": release["manifest_sha256"],
        "candidate": C,
    }
    assert state["nix_releases"]["web-1"]["plan_digest"] == digest(plan)
    poll({"web-v1.0.0": H3, "web-v1.1.0": H1, "web-v1.2.0": H3})
    assert "prebuilt" not in state["nix_releases"]["web-1"]["plan"]


def test_a_prebuild_with_another_cache_or_pin_is_not_named() -> None:
    from piceli.infra.nix_releases import release_plan

    state = _built_state()
    plan = state[STATE_KEY][C]["releases"]["web-1"]["plan"]
    web = target("web-1")
    same = release_plan(web, H1, "web-v1.1.0", pinned(C), plan.get("inputs") or ())
    assert prebuilt_for(state, web, same) is not None
    assert prebuilt_for(state, web, same | {"commit": H3}) is None
    assert prebuilt_for(state, web, same | {"pinned": pinned(D)}) is None
    other = same | {"cache": {"store_url": "https://other.example.org",
                              "public_key": PUBLIC}}  # fmt: skip
    assert prebuilt_for(state, web, other) is None
    assert prebuilt_for(state, target("canary-1", branch="canary"), same) is None


# ------------------------------------------------------------- rehearsal


def _rehearsal_rig() -> Rig:
    rig = Rig(releases=(), rehearse=("canary-1",))
    rig.poll()
    rig.publish("canary-1")
    rig.poll()
    return rig


def test_a_built_rehearsal_release_is_rehearsed_then_ready() -> None:
    rig = _rehearsal_rig()
    release = rig.release("canary-1")
    rehearsal = release["rehearsal"]
    assert release["state"] == "built"
    assert rehearsal["state"] == "running"
    assert rehearsal["host"] == "canary-1"
    assert rig.record()["state"] == "building"
    entry = rig.wanted()[rehearsal["build"]]
    assert entry["kind"] == REHEARSE_KIND
    assert entry["candidate"] == C
    plan = entry["plan"]
    assert plan["pointers"] == []
    assert plan["commit"] == H1
    assert plan["rehearse"] == {
        "branch": "canary",
        "pointer": nix.pointer_key("canary-1", "branch", "canary"),
        "timeout": REHEARSE_TIMEOUT,
        "host": "canary-1",
    }
    assert plan["prebuilt"] == {
        "store_path": STORE,
        "nar_hash": NAR,
        "manifest_sha256": release["manifest_sha256"],
        "candidate": C,
    }
    build = rig.rehearsed("passed")
    assert build not in rig.wanted()
    rig.poll()
    record = rig.record()
    assert record["state"] == "ready"
    rehearsal = rig.release("canary-1")["rehearsal"]
    assert rehearsal["state"] == "passed"
    assert rehearsal["checks"] == [{"name": "http", "passed": True}]
    assert rehearsal["waited_seconds"] == 42.0
    lines = describe_releases(status_view(rig.state)[0])
    assert lines[1] == "    rehearsal on canary-1: passed, 1/1 checks passed"


@pytest.mark.parametrize("outcome", ["failed", "timeout"])
def test_a_failed_or_timed_out_rehearsal_fails_the_candidate(outcome: str) -> None:
    rig = _rehearsal_rig()
    rig.rehearsed(outcome, reason="nix-rehearsal-checks", message="http failed")
    rig.poll()
    record = rig.record()
    assert record["state"] == "failed"
    assert record["reason"] == REHEARSAL_FAILED
    assert record["detail"] == "canary-1: nix-rehearsal-checks: http failed"
    assert rig.release("canary-1")["rehearsal"]["outcome"] == outcome
    rig.candidates.request(C)  # the rehearsal only starts again
    rig.poll()
    release = rig.release("canary-1")
    assert release["state"] == "built"
    assert release["rehearsal"]["state"] == "running"
    assert release["rehearsal"]["attempt"] == 2


def test_a_rehearsal_answer_without_the_claim_is_refused() -> None:
    rig = _rehearsal_rig()
    with pytest.raises(GitOpsError, match="holds no claim"):
        rig.rehearsed("passed", claimed=False)
    build = rig.release("canary-1")["rehearsal"]["build"]
    rig.claim(build, "builder-1")
    with pytest.raises(GitOpsError, match="holds no claim"):
        rig.rehearsed("passed", host="builder-2", claimed=False)
    with pytest.raises(GitOpsError, match="outcome"):
        rig.rehearsed("maybe")
    assert rig.release("canary-1")["rehearsal"]["state"] == "running"
    assert build in rig.wanted()


def test_a_rehearsal_the_build_host_could_not_start_fails() -> None:
    rig = _rehearsal_rig()
    build = rig.release("canary-1")["rehearsal"]["build"]
    rig.claim(build)
    failed(rig.state, {"id": build, "host": "builder-1",
                       "reason": "nix-prebuilt-missing", "log_tail": "no narinfo"})  # fmt: skip
    rig.poll()
    record = rig.record()
    assert record["state"] == "failed"
    assert record["reason"] == REHEARSAL_FAILED
    assert record["detail"] == "canary-1: nix-prebuilt-missing: no narinfo"


def test_a_rehearsal_claim_is_checked_like_a_publish() -> None:
    rig = _rehearsal_rig()
    build = rig.release("canary-1")["rehearsal"]["build"]
    releases = Releases(rig.state, clock=lambda: NOW)
    entry = releases.claimable(build)
    assert entry is not None and entry["kind"] == REHEARSE_KIND
    assert releases.entry(build) is None  # never answered as a release's publish
    with pytest.raises(GitOpsError, match="no proof"):
        releases.check_claim(entry, {"id": build, "host": "builder-1", "proof": "x"})
    rig.wanted()["image"] = {"id": "image", "kind": "components"}
    assert releases.claimable("image") is None


# ------------------------------------------------------------- steps (0.99.0)


def _sign() -> Any:
    from piceli.infra import Step

    return Step(
        "sign", command=["./sign.sh"], builder="builder-1",
        records=["config/release-signatures/**"], push="git-write",
    )  # fmt: skip


def test_a_declaration_with_steps_round_trips() -> None:
    setting = Candidate(environment="staging", releases=("web-1",), steps=(_sign(),))
    body = setting.to_dict()
    assert body["steps"] == [_sign().to_dict()]
    assert Candidate.from_dict(json.loads(json.dumps(body))) == setting
    assert "steps" not in Candidate(environment="staging").to_dict()


def test_a_step_runs_first_and_the_prebuild_starts_once_it_is_done() -> None:
    rig = Rig(steps=(_sign(),))
    rig.poll()
    record = rig.record()
    assert record["state"] == "building" and not record.get("releases")
    entry = rig.wanted()[record["steps"]["sign"]["build"]]
    assert entry["kind"] == "candidate-step" and entry["commits"] == {"hosts": H1}
    assert [item["kind"] for item in rig.wanted().values()] == ["candidate-step"]
    rig.claim(entry["id"])
    rig.poll()  # still running: nothing prebuilt yet
    assert rig.record()["steps"]["sign"]["state"] == "running"
    assert not rig.record().get("releases")
    files = ["config/release-signatures/web.sig"]
    build = rig.step_done(commit=H2, files=files)
    assert build not in rig.wanted()
    assert rig.record()["steps"]["sign"]["state"] == "done"
    assert any("step sign done" in line for line in rig.logs)
    rig.heads["main"] = H2  # the signatures' commit, as the next fetch sees it
    rig.poll()
    assert rig.release()["state"] == "building"
    assert rig.release()["commit"] == H2
    view = status_view(rig.state)[0]
    assert view["steps"]["sign"]["state"] == "done"
    assert describe_steps(view) and describe_steps(view)[0].startswith("  ")
    rig.publish()
    rig.poll()
    assert rig.record()["state"] == "ready"


def test_the_prebuild_takes_the_pushed_commit_while_the_view_lags() -> None:
    rig = Rig(steps=(_sign(),))
    rig.poll()
    rig.claim(rig.record()["steps"]["sign"]["build"])
    rig.step_done(commit=H2, files=["config/release-signatures/web.sig"])
    assert rig.heads["main"] == H1  # the controller has not fetched the push yet
    rig.poll()
    assert rig.release()["commit"] == H2  # never the head without the records


def test_a_failed_step_fails_the_candidate_until_a_request() -> None:
    rig = Rig(steps=(_sign(),))
    rig.poll()
    first = rig.step_done(outcome="failed", reason="candidate-step-failed",
                          message="exit 1", log_tail="boom")  # fmt: skip
    rig.poll()
    record = rig.record()
    assert record["state"] == "failed"
    assert record["reason"] == "candidate-step-failed"
    assert not record.get("releases") and not rig.wanted()
    rig.candidates.request(C)
    rig.poll()
    step = rig.record()["steps"]["sign"]
    assert step["state"] == "waiting" and step["attempt"] == 2
    assert step["build"] != first and step["build"] in rig.wanted()


def test_a_superseded_step_answer_is_dropped_and_an_unknown_one_refused() -> None:
    rig = Rig(steps=(_sign(),))
    rig.poll()
    build = rig.record()["steps"]["sign"]["build"]
    rig.claim(build)
    rig.record()["steps"]["sign"]["build"] = "f" * 20  # another attempt asked since
    rig.candidates.step_done(
        {"id": build, "host": "builder-1", "outcome": "passed", "files": []}
    )
    assert build not in rig.wanted()
    assert rig.record()["steps"]["sign"]["state"] != "done"
    with pytest.raises(GitOpsError, match="no such wanted step"):
        rig.candidates.step_done({"id": build, "host": "builder-1"})


# ---------------------------------------------- overwritten records (0.110.0)


def _ready_with_step(rig: Rig) -> None:
    """Candidate C ready: its step pushed H2, its release prebuilt at H2."""
    rig.poll()
    rig.step_done(commit=H2, files=["config/release-signatures/web.sig"])
    rig.heads["main"] = H2
    rig.poll()
    rig.publish()
    rig.poll()
    assert rig.record()["state"] == "ready"


def test_a_request_runs_the_steps_again_once_a_newer_head_pins_another_commit() -> None:
    rig = Rig(steps=(_sign(),))
    _ready_with_step(rig)
    rig.heads["main"] = H3  # a newer candidate's records: H3 pins D
    rig.poll()
    assert rig.record()["state"] == "ready"  # nothing moves without a request
    assert rig.release()["pins"] == D
    rig.candidates.request(C)
    record = rig.record()
    assert record["state"] == "building"
    assert record["steps"]["sign"]["state"] == "waiting"
    assert "commit" not in record["steps"]["sign"]
    assert any("records again" in line for line in rig.logs)
    rig.poll()
    entry = rig.wanted()[rig.record()["steps"]["sign"]["build"]]
    assert entry["commits"] == {"hosts": H3}  # on the current head
    h4 = "4" * 40
    rig.pins[h4] = C
    rig.step_done(commit=h4, files=["config/release-signatures/web.sig"])
    rig.heads["main"] = h4
    rig.poll()
    assert rig.release()["state"] == "building" and rig.release()["commit"] == h4
    rig.publish()
    rig.poll()
    assert rig.record()["state"] == "ready"


def test_a_request_leaves_a_ready_candidate_whose_records_stand() -> None:
    rig = Rig(steps=(_sign(),))
    _ready_with_step(rig)
    before = json.loads(json.dumps(rig.record()))
    rig.candidates.request(C)
    assert rig.record()["steps"] == before["steps"]
    assert rig.record()["state"] == "ready"
    assert any("already ready" in line for line in rig.logs)


def test_overwritten_names_a_later_push_of_another_candidate() -> None:
    from piceli.gitops.candidate_steps import overwritten

    mine = {
        "steps": {"sign": {"state": "done", "commit": H2, "at": "2026-12-10T10:00:00Z"}}
    }
    newer = {
        "steps": {"sign": {"state": "done", "commit": H3, "at": "2026-12-10T11:00:00Z"}}
    }
    older = {
        "steps": {"sign": {"state": "done", "commit": H1, "at": "2026-12-10T09:00:00Z"}}
    }
    assert overwritten(C, mine, {C: mine, "e" * 40: older}) is None
    why = overwritten(C, mine, {C: mine, D: newer})
    assert why is not None and D[:12] in why
