"""A release as one run of the controller (0.133.0, ``Release``).

No network, no Git and no threads: a fake clock and refs, the controller's
real :class:`~piceli.infra.nix_releases.Releases` on one state, and a fake
build host that claims, signs manifests with a real cache key and answers
what a host reports. ``crash()`` goes on from the state as the volume has it.
"""

from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any

import pytest

from piceli.dev import nix
from piceli.gitops import GitOpsError
from piceli.gitops.alarms import changes, observe
from piceli.gitops.candidates import STATE_KEY as CANDIDATES
from piceli.gitops.candidates import Candidate
from piceli.gitops.release_runs import (
    AWAIT_KIND,
    Publish,
    Release,
    ReleaseRuns,
    RunView,
    check_declared,
    describe,
    held_candidates,
    run_id,
)
from piceli.gitops.state import nix_awaited_request, release_run_request
from piceli.infra import CompositionError, Source
from piceli.infra.nix_releases import (
    KIND,
    Releases,
    ReleaseTarget,
    digest,
    plan_refs,
    release_plan,
)
from piceli.infra.promotion import Promotion, PromotionError
from piceli.infra.remote_builds import STATE_KEY as WANTED
from piceli.infra.remote_builds import claim, failed

NOW = 2_000_000_000.0
APP, HEAD, NEWER = "c" * 40, "1" * 40, "2" * 40
SECRET = nix.generate_key("cache-1")
PUBLIC = nix.public_key(SECRET)
NAR = "sha256:" + nix.nix32(b"\x01" * 32)
HOSTS = Source("https://git.example.org/hosts.git", name="hosts", records=["config/**"])
PINNED = {"input": "app", "commit": APP, "environment": "staging",
          "verified_run": "run-1", "verified_at": "2033-05-18T03:00:00Z"}  # fmt: skip


def store(name: str) -> str:
    return "/nix/store/" + "a" * 32 + f"-nixos-system-{name}"


def target(name: str, **changes: Any) -> ReleaseTarget:
    fields: dict[str, Any] = {
        "name": name, "build": name, "pattern": f"{name}-v*", "prereleases": False,
        "attribute": f".#nixosConfigurations.{name}.config.system.build.toplevel",
        "source": HOSTS, "builder": "builder-1", "auto_approve": False,
        "store_url": "https://cache.example.org", "public_key": PUBLIC,
        "gate": Promotion("app", "staging", "app"), "branch": None,
    }  # fmt: skip
    return ReleaseTarget(**(fields | changes))


def shop(**limits: Any) -> Release:
    """``worker-1``, then ``web-1``."""
    return Release("shop", candidate="staging",
                   phases=[Publish("worker-1", **limits), Publish("web-1", **limits)])  # fmt: skip


class Rig:
    """The controller's part of a run, with a build host at hand."""

    def __init__(self, *releases: Release) -> None:
        self.now = NOW
        self.logs: list[str] = []
        self.releases = list(releases or (shop(),))
        self.targets = {name: target(name) for name in ("worker-1", "web-1")}
        self.tags = {"worker-1-v1.0.0": "0" * 40, "web-1-v1.0.0": "0" * 40}
        self.gate_error: PromotionError | None = None
        self.pinned = dict(PINNED)
        self.readable = True
        self.branches: dict[str, str] = {"main": HEAD}
        self.setting = Candidate("staging", releases=("worker-1", "web-1"))
        #: every publish a build host was asked for: ``(release, build id)``
        self.asked: list[tuple[str, str]] = []
        self._load({})
        self.poll()  # the tags there are the baseline
        self.tags |= {"worker-1-v1.1.0": HEAD, "web-1-v1.1.0": HEAD}
        self.state[CANDIDATES] = {APP: self.candidate()}
        self.poll()

    def _load(self, state: dict[str, Any]) -> None:
        self.state = state
        self.nix = Releases(state, clock=lambda: self.now, log=self.logs.append)
        self.runs = ReleaseRuns(
            state, self.nix, clock=lambda: self.now, log=self.logs.append
        )

    def crash(self) -> None:
        """A new controller on the state file."""
        self._load(json.loads(json.dumps(self.state)))

    def candidate(self) -> dict[str, Any]:
        found = {}
        for name, item in self.targets.items():
            found[name] = {
                "state": "built", "commit": HEAD,
                "plan": release_plan(item, HEAD, None, PINNED),
                "store_path": store(name), "nar_hash": NAR,
                "manifest_sha256": "sha256:" + "5" * 64,
            }  # fmt: skip
        return {"state": "ready", "passed_at": "2033-05-18T03:00:00Z",
                "releases": found}  # fmt: skip

    def gate(self, _target: Any, _commit: str) -> dict[str, Any]:
        if self.gate_error is not None:
            raise self.gate_error
        return dict(self.pinned)

    def poll(self, seconds: float = 10) -> None:
        self.now += seconds
        refs = SimpleNamespace(tags=dict(self.tags), branches=dict(self.branches))
        found = {"hosts": refs} if self.readable else {}
        self.nix.poll(list(self.targets.values()), found, gate=self.gate)
        self.runs.poll(RunView(
            self.releases, self.targets, found, "infra.py",
            sources={"hosts": HOSTS}, candidate=self.setting,
        ))  # fmt: skip
        for key, entry in self.state.get(WANTED, {}).items():
            if entry["kind"] == KIND and (entry["release"], key) not in self.asked:
                self.asked.append((entry["release"], key))

    # ------------------------------------------------------------ the person
    @property
    def offer(self) -> dict[str, Any]:
        found: dict[str, Any] = self.runs.status()["shop"]["plans"][0]
        return found

    def send(self, action: str = "start", name: str = "shop", **fields: Any) -> str:
        """The request a command writes, taken by the controller."""
        if action == "start":
            fields = {"commit": APP, "approve": self.offer["hash"]} | fields
        key, body = release_run_request(action, name, by="ana", **fields)
        self.runs.request(key, body)
        self.poll()
        return key

    @property
    def rejected(self) -> str | None:
        found = self.state.get("rejected") or []
        return found[-1]["reason"] if found else None

    # ------------------------------------------------------------ build host
    def wanted(self, kind: str) -> dict[str, Any] | None:
        found = [e for e in self.state.get(WANTED, {}).values() if e["kind"] == kind]
        assert len(found) <= 1, found
        return found[0] if found else None

    def publish(self, *, nar: str = NAR, path: str | None = None) -> str:
        """The build host claims the wanted publish and answers it."""
        entry = self.wanted(KIND)
        assert entry is not None, "no publish is wanted"
        plan = entry["plan"]
        claim(self.state, {"id": entry["id"], "host": "builder-1"}, self.now)
        body = nix.manifest(
            name=plan["name"], commit=plan["commit"], tag=plan["tag"],
            target=plan["attribute"], host="builder-1", key="cache-1",
            published={"store_path": path or store(plan["name"]), "nar_hash": nar,
                       "nar_size": 7, "system": "x86_64-linux", "closure_size": 9},
            pinned=plan.get("pinned"),
        )  # fmt: skip
        self.nix.published({
            "id": entry["id"], "host": "builder-1",
            "manifest": nix.sign_manifest(body, SECRET),
            "pointers": [{"ref": ref, "commit": commit, "published_at": "2033-05-18"}
                         for ref, commit in plan_refs(plan)],
        })  # fmt: skip
        return str(entry["release"])

    def report(self, outcome: str = "passed", **fields: Any) -> str:
        """The build host answers what the host of the current phase says."""
        entry = self.wanted(AWAIT_KIND)
        assert entry is not None, "no report is wanted"
        claim(self.state, {"id": entry["id"], "host": "builder-1"}, self.now)
        if outcome == "passed":
            fields = {"store_path": store(entry["release"])} | fields
        _, body = nix_awaited_request(entry["id"], "builder-1", outcome, **fields)
        self.runs.reported(body)
        return str(entry["release"])

    # ------------------------------------------------------------ the run
    @property
    def run(self) -> dict[str, Any]:
        found: dict[str, Any] = self.runs.status()["shop"]["run"]
        return found

    @property
    def phases(self) -> list[str]:
        return [item["state"] for item in self.run["phases"]]

    def finish(self) -> None:
        """Every phase that is left succeeds."""
        for _ in range(8):
            if self.run["state"] == "done":
                return
            if self.wanted(KIND):
                self.publish()
            elif self.wanted(AWAIT_KIND):
                self.report()
            self.poll()
        raise AssertionError(describe(self.run))

    def alarms(self) -> list[tuple[str, str]]:
        """What the status raises about release runs and publishes."""
        status = {"release_runs": self.runs.status(), "nix_releases": self.nix.status()}
        return [
            (item.event, item.subject)
            for item in observe(status, self.now, 1800).values()
        ]


# ------------------------------------------------------------- the plan


def test_the_plan_names_each_host_in_order_with_one_hash() -> None:
    rig = Rig()
    before = json.dumps(rig.state.get(WANTED, {}))
    offer = rig.offer
    assert (offer["state"], offer["commit"]) == ("ready", APP)
    assert offer["hash"] == digest(offer["plan"])
    first, second = offer["plan"]["phases"]
    assert (first["host"], second["host"]) == ("worker-1", "web-1")
    assert (second["commit"], second["tag"]) == (HEAD, "web-1-v1.1.0")
    assert second["store_path"] == store("web-1") and second["kind"] == "publish"
    # What the hash covers of a host is what `gitops approve` would approve.
    assert first["publish_digest"] == rig.nix.records()["worker-1"]["plan_digest"]
    assert json.dumps(rig.state.get(WANTED, {})) == before == "{}"
    assert rig.run is None


def test_the_order_and_each_system_are_in_the_hash() -> None:
    rig = Rig()
    found = rig.offer["hash"]
    rig.releases = [Release("shop", "staging", [Publish("web-1"), Publish("worker-1")])]
    rig.poll()
    assert rig.offer["hash"] != found
    rig.releases = [shop()]
    rig.state[CANDIDATES][APP]["releases"]["web-1"]["store_path"] = store("other")
    rig.poll()
    assert rig.offer["hash"] != found


# ------------------------------------------------------------- a run


def test_a_run_publishes_the_hosts_in_order_without_its_caller() -> None:
    rig = Rig()
    key = rig.send()
    run = rig.run
    assert run["id"] == run_id("shop", key) and run["state"] == "running"
    assert run["approval"] == {"via": "cli", "by": "ana", "at": run["approval"]["at"],
                               "hash": run["hash"]}  # fmt: skip
    assert rig.phases == ["publishing", "pending"]
    # The second host waits for its turn, and asks nobody.
    assert rig.nix.records()["web-1"]["state"] == "approval-required"
    assert rig.alarms() == []
    assert rig.publish() == "worker-1"
    rig.poll()
    assert rig.phases == ["waiting-host", "pending"]
    assert [name for name, _ in rig.asked] == ["worker-1"]
    assert rig.report() == "worker-1"
    rig.poll()
    assert rig.phases == ["done", "publishing"]
    approval = rig.nix.records()["web-1"]["approval"]
    assert (approval["via"], approval["run"]) == ("release", run["id"])
    assert approval["hash"] == run["hash"] and approval["approved_via"] == "cli"
    rig.finish()
    assert rig.phases == ["done", "done"]
    assert [name for name, _ in rig.asked] == ["worker-1", "web-1"]
    assert rig.run["seconds"] > 0 and rig.alarms() == []
    assert rig.state[CANDIDATES][APP]["released"] is True
    assert rig.wanted(KIND) is None and rig.wanted(AWAIT_KIND) is None
    assert json.loads(json.dumps(rig.runs.history()))["shop"]["runs"][0] == rig.run


def test_a_controller_restarted_at_any_poll_publishes_each_host_once() -> None:
    rig = Rig()
    key = rig.send()
    for _ in range(12):
        rig.crash()
        rig.poll()
        rig.crash()
        if rig.wanted(KIND):
            rig.publish()
        elif rig.wanted(AWAIT_KIND):
            rig.report()
        rig.crash()
    assert rig.run is not None and rig.run["state"] == "done"
    assert [name for name, _ in rig.asked] == ["worker-1", "web-1"]
    # The start request read again after a crash starts nothing.
    rig.runs.request(key, release_run_request("start", "shop", commit=APP,
                                              approve=rig.run["hash"])[1])  # fmt: skip
    rig.poll()
    assert rig.run["state"] == "done" and rig.rejected is None
    assert len(rig.runs.history()["shop"]["runs"]) == 1


def test_a_crash_between_approved_and_published_asks_for_the_same_build() -> None:
    rig = Rig()
    rig.send()
    build = rig.wanted(KIND)["id"]  # type: ignore[index]
    rig.crash()
    rig.poll()
    assert rig.wanted(KIND)["id"] == build  # type: ignore[index]
    rig.publish()
    rig.crash()  # published; the run had not seen it yet
    rig.poll()
    assert rig.phases == ["waiting-host", "pending"]
    assert rig.asked == [("worker-1", build)]


def test_a_publish_approved_by_hand_is_taken_not_repeated() -> None:
    rig = Rig()
    rig.nix.approve({"env": "worker-1", "branch": "worker-1",
                     "plan_hash": rig.nix.records()["worker-1"]["plan_digest"]})  # fmt: skip
    rig.poll()
    rig.send()
    assert rig.phases[0] == "publishing"
    rig.finish()
    assert [name for name, _ in rig.asked] == ["worker-1", "web-1"]


# ------------------------------------------------------------- fail closed


def test_a_start_with_another_hash_or_commit_is_rejected() -> None:
    rig = Rig()
    rig.send(approve="sha256:" + "0" * 64)
    assert rig.rejected == "gitops-release-plan-changed" and rig.run is None
    rig.send(commit="e" * 40)
    assert rig.rejected == "gitops-release-not-ready" and rig.run is None
    rig.runs.request(*release_run_request("start", "other", commit=APP,
                                          approve=rig.offer["hash"]))  # fmt: skip
    rig.poll()
    assert rig.rejected == "gitops-release-unknown"
    rig.readable = False  # nothing can be compared: nothing starts
    rig.runs.request(*release_run_request("start", "shop", commit=APP,
                                          approve="sha256:" + "0" * 64))  # fmt: skip
    rig.poll()
    assert rig.rejected == "gitops-release-not-ready"
    assert rig.asked == []


def _set_release(key: str, value: Any) -> Any:
    def change(rig: Rig) -> None:
        rig.state[CANDIDATES][APP]["releases"]["web-1"][key] = value

    return change


def _candidate_failed(rig: Rig) -> None:
    rig.state[CANDIDATES][APP]["state"] = "failed"


def _candidate_gone(rig: Rig) -> None:
    del rig.state[CANDIDATES][APP]


def _other_builder(rig: Rig) -> None:
    rig.targets["web-1"] = target("web-1", builder="builder-2")


def _other_attribute(rig: Rig) -> None:
    rig.targets["web-1"] = target("web-1", attribute=".#other")


def _other_order(rig: Rig) -> None:
    rig.releases = [Release("shop", "staging", [Publish("web-1"), Publish("worker-1")])]


def _undeclared(rig: Rig) -> None:
    rig.releases = []


def _other_limit(rig: Rig) -> None:
    rig.releases = [shop(time_limit="2h")]


def _newer_tag(rig: Rig) -> None:
    rig.tags["web-1-v1.2.0"] = NEWER


def _moved_tag(rig: Rig) -> None:
    rig.tags["web-1-v1.1.0"] = NEWER


def _same_commit_tag(rig: Rig) -> None:
    rig.tags["web-1-v1.2.0"] = HEAD


def _gate_refuses(rig: Rig) -> None:
    rig.gate_error = PromotionError("promotion-not-verified", "not verified any more")


def _gate_pins_another(rig: Rig) -> None:
    rig.pinned["commit"] = "d" * 40


def _tampered_plan(rig: Rig) -> None:
    rig.state["release_runs"]["shop"]["publishes"][1]["attribute"] = ".#other"


def _tampered_hash(rig: Rig) -> None:
    run = rig.state["release_runs"]["shop"]
    run["plan"]["phases"][1]["publish_digest"] = digest(run["publishes"][0])


def _tampered_run(rig: Rig) -> None:
    """The plan and its hash replaced together: the approval names another."""
    run = rig.state["release_runs"]["shop"]
    run["plan"]["phases"][1]["commit"] = NEWER
    run["hash"] = digest(run["plan"])


@pytest.mark.parametrize(
    "change, reason",
    [
        (_set_release("store_path", store("other")), "gitops-release-plan-changed"),
        (_set_release("nar_hash", "sha256:other"), "gitops-release-plan-changed"),
        (_set_release("commit", NEWER), "gitops-release-not-ready"),
        (_set_release("state", "building"), "gitops-release-not-ready"),
        (_candidate_failed, "gitops-release-not-ready"),
        (_candidate_gone, "gitops-release-not-ready"),
        (_other_builder, "gitops-release-plan-changed"),
        (_other_attribute, "gitops-release-not-ready"),
        (_other_order, "gitops-release-plan-changed"),
        (_undeclared, "gitops-release-unknown"),
        (_other_limit, "gitops-release-plan-changed"),
        (_newer_tag, "gitops-release-not-ready"),
        (_moved_tag, "gitops-release-not-ready"),
        (_same_commit_tag, "gitops-release-plan-changed"),
        (_gate_refuses, "promotion-not-verified"),
        (_gate_pins_another, "gitops-release-plan-changed"),
        (_tampered_plan, "gitops-release-plan-changed"),
        (_tampered_hash, "gitops-release-plan-changed"),
        (_tampered_run, "gitops-release-plan-changed"),
    ],
)
def test_a_host_whose_plan_is_not_the_approved_one_stops_the_run(
    change: Any, reason: str
) -> None:
    rig = Rig()
    rig.send()
    rig.publish()
    change(rig)  # while the first host is at work
    rig.poll()
    if rig.wanted(AWAIT_KIND):
        rig.report()
    rig.poll()
    run = rig.run
    assert (run["state"], run["waiting_for"]) == ("waiting", "approval")
    assert run["reason"] == reason
    assert run["phases"][1]["state"] == "stopped"
    assert [name for name, _ in rig.asked] == ["worker-1"]
    assert rig.nix.records()["web-1"]["state"] != "waiting-build"
    assert ("release-waiting", "shop") in rig.alarms()
    for _ in range(3):  # and it stays stopped
        rig.poll()
    assert [name for name, _ in rig.asked] == ["worker-1"]


def test_publish_approved_changes_nothing_for_another_plan() -> None:
    rig = Rig()
    record = json.dumps(rig.nix.records()["web-1"], sort_keys=True)
    approved = dict(rig.nix.records()["web-1"]["plan"]) | {"builder": "builder-2"}
    found = rig.nix.publish_approved(
        rig.targets["web-1"], ("web-1-v1.1.0", HEAD), approved, approval={"via": "x"}
    )
    assert found is not None and found["builder"] == "builder-1"
    assert json.dumps(rig.nix.records()["web-1"], sort_keys=True) == record


def test_a_publish_with_another_system_than_approved_stops_the_run() -> None:
    rig = Rig()
    rig.send()
    rig.publish(path=store("other"))
    rig.poll()
    assert rig.run["reason"] == "gitops-release-plan-changed"
    assert rig.phases == ["stopped", "pending"] and rig.wanted(AWAIT_KIND) is None


@pytest.mark.parametrize("at", ["publishing", "waiting-host"])
def test_a_newer_tag_of_the_host_at_work_stops_the_run(at: str) -> None:
    rig = Rig()
    rig.send()
    if at == "waiting-host":
        rig.publish()
        rig.poll()
    assert rig.phases[0] == at
    rig.tags["worker-1-v1.2.0"] = NEWER
    rig.poll()
    assert rig.run["reason"] == "gitops-release-superseded"
    assert rig.wanted(AWAIT_KIND) is None
    # The newer tag waits for its own approval, as without a run.
    assert rig.nix.records()["worker-1"]["state"] == "approval-required"
    rig.poll(3600)
    assert ("nix-release-waiting", "worker-1") in rig.alarms()
    rig.send("resume")
    assert rig.rejected == "gitops-release-not-ready"


def test_a_fault_of_the_controller_stops_the_run(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rig = Rig()

    def broken(*_args: Any, **_kwargs: Any) -> Any:
        raise RuntimeError("token abc")

    monkeypatch.setattr(rig.nix, "publish_approved", broken)
    rig.send()
    assert rig.run["reason"] == "gitops-step-failed"
    assert "RuntimeError" in rig.run["detail"] and "abc" not in rig.run["detail"]


def test_a_phase_of_an_unknown_kind_stops_the_run() -> None:
    rig = Rig()
    rig.send()
    rig.state["release_runs"]["shop"]["phases"][0]["kind"] = "later"
    rig.poll()
    assert rig.run["reason"] == "gitops-release-plan-changed"


# ------------------------------------------------------------- one at a time


def test_one_run_at_a_time_publishes_a_host() -> None:
    only = Release("web-only", candidate="staging", phases=[Publish("web-1")])
    rig = Rig(shop(), only)
    rig.send()
    first = rig.run["id"]
    rig.send()
    assert rig.rejected == "gitops-release-running" and rig.run["id"] == first
    offer = rig.runs.status()["web-only"]["plans"][0]
    rig.send(name="web-only", approve=offer["hash"])
    assert rig.runs.status()["web-only"]["run"] is None
    assert "web-1" in rig.state["rejected"][-1]["message"]
    rig.finish()
    rig.send(name="web-only", approve=offer["hash"])
    # The host has the release: nothing is published, its report is read.
    assert rig.runs.status()["web-only"]["run"]["phases"][0]["state"] == "waiting-host"
    assert len(rig.asked) == 2


def test_a_new_run_takes_the_place_of_a_stopped_one() -> None:
    rig = Rig()
    rig.send()
    first = rig.run["id"]
    rig.publish(path=store("other"))
    rig.poll()
    rig.send()
    runs = rig.runs.history()["shop"]["runs"]
    assert [item["id"] for item in runs] == [rig.run["id"], first]
    assert runs[1]["superseded_by"] == rig.run["id"] != first


def test_the_candidate_of_an_unfinished_run_is_held() -> None:
    rig = Rig()
    assert held_candidates(rig.state) == frozenset()
    rig.send()
    assert held_candidates(rig.state) == {APP}
    rig.finish()
    assert held_candidates(rig.state) == frozenset()


# ------------------------------------------------------------- failures, resume


def test_a_failed_publish_fails_the_run_and_resume_goes_on_there() -> None:
    rig = Rig()
    rig.send()
    rig.publish()
    rig.poll()
    rig.report()
    rig.poll()
    entry = rig.wanted(KIND)
    assert entry is not None
    claim(rig.state, {"id": entry["id"], "host": "builder-1"}, rig.now)
    failed(rig.state, {"id": entry["id"], "host": "builder-1",
                       "reason": "nix-prebuilt-missing", "log_tail": "x"}, rig.now)  # fmt: skip
    rig.poll()
    run = rig.run
    assert run["state"] == "failed" and rig.phases == ["done", "failed"]
    assert "nix-prebuilt-missing" in run["detail"]
    assert run["next"] == "piceli gitops release resume shop"
    assert ("release-failed", "shop") in rig.alarms()
    assert run["resume"]["possible"] and not run["resume"]["approval_required"]
    rig.send("resume")  # nothing the hash covers changed: no new approval
    assert rig.phases == ["done", "publishing"] and rig.run["resumed"] == 1
    assert [name for name, _ in rig.alarms()] == []
    rig.finish()
    assert [name for name, _ in rig.asked].count("worker-1") == 1
    assert len(rig.run["approvals"]) == 1


def test_a_host_that_rolled_back_is_published_again_on_resume() -> None:
    rig = Rig()
    rig.send()
    rig.publish()
    rig.poll()
    rig.report("failed", reason="host-rolled-back")
    rig.poll()
    assert (rig.run["state"], rig.run["reason"]) == ("failed", "host-rolled-back")
    rig.send("resume")
    assert rig.phases[0] == "publishing" and rig.wanted(KIND) is not None
    rig.finish()


@pytest.mark.parametrize("how", ["publish", "host", "limit"])
@pytest.mark.parametrize("name", [None, "worker-1"])
def test_the_approval_of_a_run_ends_with_the_run(how: str, name: str | None) -> None:
    """A later ``gitops sync`` of the same plan asks a person again."""
    rig = Rig(shop(time_limit="1m"))
    rig.send()
    if how == "publish":
        entry = rig.wanted(KIND)
        assert entry is not None
        claim(rig.state, {"id": entry["id"], "host": "builder-1"}, rig.now)
        failed(rig.state, {"id": entry["id"], "host": "builder-1",
                           "reason": "nix-prebuilt-missing", "log_tail": "x"}, rig.now)  # fmt: skip
    elif how == "host":
        rig.publish()
        rig.poll()
        rig.report("failed", reason="host-rolled-back")
    rig.poll(10 if how != "limit" else 120)
    assert rig.run["state"] == "failed"
    asked = len(rig.asked)
    rig.nix.sync(name)
    rig.poll()
    assert rig.wanted(KIND) is None and len(rig.asked) == asked
    if how != "host" or name:  # a sync without a name retries failed ones only
        found = rig.nix.records()["worker-1"]["state"]
        assert found == ("cancelled" if how == "limit" and not name
                         else "approval-required")  # fmt: skip
    rig.send("resume")  # the run's own approval still covers its resume
    assert rig.phases[0] == "publishing"


def test_resume_needs_the_new_hash_when_what_is_left_changed() -> None:
    rig = Rig()
    rig.send()
    before = rig.run["hash"]
    rig.publish()
    rig.poll()
    rig.report()
    rig.tags["web-1-v1.1.1"] = HEAD  # the same commit, another tag
    rig.poll()
    left = rig.run["resume"]
    assert left["possible"] and left["approval_required"] and left["hash"] != before
    rig.send("resume")
    assert rig.rejected == "gitops-release-plan-changed"
    rig.send("resume", approve=before)
    assert rig.run["state"] == "waiting" and rig.phases[1] == "stopped"
    rig.send("resume", approve=left["hash"])
    assert rig.phases == ["done", "publishing"] and rig.run["hash"] == left["hash"]
    assert rig.run["approval"]["hash"] == left["hash"]
    rig.finish()
    assert [name for name, _ in rig.asked] == ["worker-1", "web-1"]


def test_resume_is_rejected_when_there_is_nothing_to_go_on_with() -> None:
    rig = Rig()
    rig.send("resume")
    assert rig.rejected == "gitops-release-not-resumable"
    rig.send()
    rig.send("resume")
    assert rig.rejected == "gitops-release-running"
    rig.finish()
    rig.send("resume")
    assert rig.rejected == "gitops-release-not-resumable"


def test_a_finished_host_published_otherwise_since_ends_the_run_for_good() -> None:
    rig = Rig()
    rig.send()
    rig.publish()
    rig.poll()
    rig.report()
    rig.poll()
    rig.nix.cancel("web-1", "ana")
    rig.poll()
    assert rig.run["state"] == "failed"
    rig.nix.records()["worker-1"]["published_commit"] = NEWER
    rig.poll()
    assert rig.run["resume"]["reason"] == "gitops-release-not-resumable"
    rig.send("resume")
    assert rig.rejected == "gitops-release-not-resumable"


# ------------------------------------------------------------- time


def test_a_host_that_never_reports_fails_at_the_time_limit() -> None:
    rig = Rig(shop(time_limit="10m"))
    rig.send()
    rig.publish()
    rig.poll()
    for _ in range(12):
        rig.poll(60)
    run = rig.run
    assert (run["state"], run["reason"]) == ("failed", "gitops-release-timed-out")
    assert "worker-1" in run["detail"] and "10m" in run["detail"]
    assert rig.wanted(AWAIT_KIND) is None
    assert ("release-failed", "shop") in rig.alarms()


def test_a_publish_nobody_takes_is_dropped_at_the_time_limit() -> None:
    rig = Rig(shop(time_limit="10m"))
    rig.send()
    for _ in range(12):
        rig.poll(60)
    assert rig.run["reason"] == "gitops-release-timed-out"
    assert rig.wanted(KIND) is None  # it does not happen hours later
    assert rig.nix.records()["worker-1"]["state"] == "cancelled"
    rig.send("resume")
    rig.finish()


def test_a_source_that_cannot_be_read_waits_until_the_time_limit() -> None:
    rig = Rig(shop(time_limit="10m"))
    rig.send()
    rig.publish()
    rig.poll()
    rig.report()
    rig.readable = False
    rig.poll()
    assert rig.phases == ["done", "pending"] and rig.run["state"] == "running"
    rig.readable = True
    rig.poll()
    assert rig.phases == ["done", "publishing"]


def test_the_time_a_controller_was_down_hardly_counts() -> None:
    rig = Rig(shop(time_limit="10m"))
    rig.send()
    rig.publish()
    rig.crash()
    rig.poll(6 * 3600)
    assert rig.phases[0] == "waiting-host"
    rig.report()
    rig.poll()
    assert rig.phases[0] == "done"


# ------------------------------------------------------------- the host


def test_an_answer_counts_only_from_the_holder_of_its_claim() -> None:
    rig = Rig()
    rig.send()
    rig.publish()
    rig.poll()
    entry = rig.wanted(AWAIT_KIND)
    assert entry is not None and entry["builder"] == "builder-1"
    assert "inputs" not in entry["plan"]
    _, body = nix_awaited_request(
        entry["id"], "builder-2", "passed", store_path=store("worker-1")
    )
    with pytest.raises(GitOpsError, match="holds no claim"):
        rig.runs.reported(body)
    with pytest.raises(GitOpsError, match="no such"):
        rig.runs.reported(body | {"id": "0" * 64})
    assert rig.phases[0] == "waiting-host"
    # A host that runs another system has not deployed the release.
    rig.report(store_path=store("other"))
    rig.poll()
    assert rig.phases[0] == "waiting-host"
    rig.poll(120)
    assert rig.report() == "worker-1"
    rig.poll()
    assert rig.phases[0] == "done"


def test_an_unreadable_host_is_read_again() -> None:
    rig = Rig()
    rig.send()
    rig.publish()
    rig.poll()
    rig.report("timeout", reason="nix-rehearsal-unreachable", message="no route")
    rig.poll()
    assert rig.wanted(AWAIT_KIND) is None and "no route" in "\n".join(describe(rig.run))
    rig.poll(90)
    rig.report()
    rig.poll()
    assert rig.phases[0] == "done"


def test_a_second_signature_is_waited_for_and_the_run_goes_on() -> None:
    rig = Rig(shop(time_limit="10m", signature_limit="2h"))
    rig.send()
    rig.publish()
    rig.poll()
    rig.report("unsigned", reason="host-second-signature-missing")
    run = rig.run
    assert (run["state"], run["waiting_for"]) == ("waiting", "signature")
    command = "piceli host countersign worker-1 worker-1-v1.1.0 --infra infra.py"
    assert run["next"] == command and f"next: {command}" in describe(run)
    assert rig.phases == ["waiting-signature", "pending"]
    alarms = rig.alarms()
    assert alarms == [("release-waiting", "shop")]
    for _ in range(20):  # longer than the phase's own limit, and than the
        rig.poll(100)  # time after which web-1's own approval would alarm
        if rig.wanted(AWAIT_KIND):
            rig.report("unsigned", reason="host-second-signature-missing")
        assert rig.alarms() == alarms and rig.run["waiting_for"] == "signature"
    rig.poll(60)
    rig.report()
    rig.poll()
    assert rig.phases == ["done", "publishing"] and rig.alarms() == []


def test_a_signature_that_never_comes_fails_at_its_own_limit() -> None:
    rig = Rig(shop(signature_limit="10m"))
    rig.send()
    rig.publish()
    rig.poll()
    rig.report("unsigned")
    for _ in range(12):
        rig.poll(60)
    assert rig.run["reason"] == "gitops-release-timed-out"
    assert "second signature" in rig.run["detail"]


def test_each_alarm_is_sent_once_and_ended_once() -> None:
    rig = Rig()
    sent: list[tuple[str, str]] = []
    memory: dict[str, Any] = {}

    def tick() -> None:
        rig.poll()
        status = {"release_runs": rig.runs.status()}
        found = changes(memory, status, rig.now, 0)
        sent.extend((alarm.event, alarm.state) for alarm in found)

    rig.send()
    rig.publish()
    tick()
    rig.report("failed", reason="host-rolled-back")
    for _ in range(3):
        tick()
    assert sent == [("release-failed", "firing")]
    rig.send("resume")
    for _ in range(3):
        tick()
    assert sent == [("release-failed", "firing"), ("release-failed", "resolved")]


# ------------------------------------------------------------- declaration


def test_a_declaration_round_trips_and_refuses_what_comes_later() -> None:
    release = shop(time_limit="30m")
    body = json.loads(json.dumps(release.to_dict()))
    assert body["phases"][0] == {"kind": "publish", "release": "worker-1",
                                 "time_limit": "30m", "signature_limit": "24h"}  # fmt: skip
    assert Release.from_dict(body) == release
    body["phases"][0]["kind"] = "later"
    with pytest.raises(CompositionError, match="Publish"):
        Release.from_dict(body)
    for extra in ("on_failure", "steps"):
        with pytest.raises(TypeError):
            Publish("web-1", **{extra: "x"})  # type: ignore[arg-type]


@pytest.mark.parametrize(
    "make, words",
    [
        (lambda: Release("Shop 1", "staging", [Publish("web-1")]), "DNS label"),
        (lambda: Release("shop", "staging", []), "list of Publish"),
        (lambda: Release("shop", "staging", ["web-1"]), "list of Publish"),  # type: ignore[list-item]
        (lambda: Release("shop", "staging", [Publish("web-1")] * 2), "twice"),
        (lambda: Release("shop", None, [Publish("web-1")]), "candidate="),  # type: ignore[arg-type]
        (lambda: Publish("web-1", time_limit="soon"), "time_limit"),
        (lambda: Publish("web-1", signature_limit="5s"), "at least 1m"),
        (lambda: Publish(7), "NixRelease"),
    ],
)
def test_invalid_declarations_are_refused(make: Any, words: str) -> None:
    with pytest.raises(CompositionError, match=words):
        make()


def test_the_composition_holds_only_releases_a_candidate_prebuilds() -> None:
    def why(*releases: Release, names: tuple[str, ...] = ("worker-1", "web-1"),
            auto: bool = False, env: str = "staging") -> str | None:  # fmt: skip
        controller = SimpleNamespace(candidate=Candidate(env, releases=names))
        return check_declared(releases, SimpleNamespace(
            cluster=SimpleNamespace(controller=controller),
            environments=(SimpleNamespace(name="staging"),),
            nix_releases=(target("worker-1"), target("web-1", auto_approve=auto)),
        ))  # fmt: skip

    assert why(shop()) is None
    for found, words in (
        (why(shop(), shop()), "share a name"),
        (why(Release("staging", "staging", [Publish("web-1")])), "environment's name"),
        (why(shop(), env="production"), "prepares no candidate"),
        (why(Release("shop", "staging", [Publish("api-1")])), "no NixRelease"),
        (why(shop(), names=("web-1",)), "not prebuild"),
        (why(shop(), auto=True), "auto_approve"),
    ):
        assert found is not None and words in found
