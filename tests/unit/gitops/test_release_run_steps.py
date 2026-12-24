"""Steps, checks and going back in a release run (0.135.0).

The controller's part on the rig of ``test_release_runs.py``: a fake clock,
the real publishes, and a build host that claims and answers. What the build
host does is in ``tests/unit/infra/test_release_run_build_host.py``.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from piceli.gitops import GitOpsError
from piceli.gitops.candidate_steps import KIND as STEP_KIND
from piceli.gitops.candidate_steps import check_claim, check_steps
from piceli.gitops.candidates import STATE_KEY as CANDIDATES
from piceli.gitops.candidates import Candidate
from piceli.gitops.release_runs import (
    AWAIT_KIND,
    BACK_KIND,
    Publish,
    Release,
    check_declared,
    describe,
)
from piceli.gitops.releases import logs
from piceli.gitops.state import candidate_step_done_request, nix_awaited_request
from piceli.infra import CompositionError, Source, Step
from piceli.infra.cluster import ClusterError
from piceli.infra.nix_releases import HISTORY_KEY, KIND, digest
from piceli.infra.remote_builds import STATE_KEY as WANTED
from piceli.infra.remote_builds import claim, failed, public
from tests.unit.gitops.test_release_runs import (
    APP,
    HEAD,
    NEWER,
    Rig,
    shop,
    store,
    target,
)

OLD = "0" * 40
PUSHED = "7" * 40
CLIENT = Step("client", command=["./publish-client.sh", "--all"], builder="builder-2",
              secrets=["store-token"], records=["config/client/**"], timeout="10m",
              push="git-write")  # fmt: skip
PAGES = Step("pages", command=["./check-pages.sh"], builder="builder-1", timeout="5m")


def release(
    *, check: Step | None = PAGES, then: str = "rollback", step: Step = CLIENT
) -> Release:
    """``worker-1``, a step, then ``web-1`` with its check."""
    web = Publish("web-1", check=check, on_failed_check=then if check else "stop")
    return Release("shop", "staging", [Publish("worker-1"), step, web])


class StepRig(Rig):
    """The rig with a system published before, and a build host for steps."""

    def __init__(self, *releases: Release, earlier: bool = True) -> None:
        super().__init__(*(releases or (release(),)))
        if earlier:
            self.state[HISTORY_KEY] = {
                "web-1": [{
                    "state": "published", "tag": "web-1-v1.0.0", "commit": OLD,
                    "store_path": store("web-old"),
                    "finished_at": "2033-01-01T00:00:00Z",
                }],
            }  # fmt: skip
            self.poll()

    def take(self, kind: str = STEP_KIND) -> dict[str, Any]:
        """The build host claims what is wanted of it."""
        entry = self.wanted(kind)
        assert entry is not None, f"no {kind} is wanted"
        body = {"id": entry["id"], "host": entry["builder"]}
        check_claim(entry, body)
        claim(self.state, body, self.now)
        return entry

    def answer(self, outcome: str = "passed", **fields: Any) -> str:
        """The build host runs the wanted step or check and answers."""
        entry = self.wanted(STEP_KIND)
        assert entry is not None, "no step is wanted"
        if not entry.get("claimed"):
            self.take()
        if outcome == "failed":
            fields = {"reason": "candidate-step-failed", "ran": True,
                      "message": "the command exited 1", "log_tail": "said no"} | fields  # fmt: skip
        body = candidate_step_done_request(
            entry["id"], entry["builder"], {"outcome": outcome, "seconds": 3} | fields
        )[1]
        assert self.runs.stepped(body)
        self.poll()
        return str(entry["step"])

    def back(self, outcome: str = "passed", **fields: Any) -> None:
        """The build host answers how going back went."""
        entry = self.take(BACK_KIND)
        if outcome == "passed":
            fields = {"store_path": entry["plan"]["back"]["to"]} | fields
        _, body = nix_awaited_request(entry["id"], "builder-1", outcome, **fields)
        self.runs.reported(body)
        self.poll()

    def host(self) -> None:
        """The phase's host is published and reports that it runs it."""
        if self.wanted(KIND):
            self.publish()
            self.poll()
        self.report()
        self.poll()

    def to_step(self) -> None:
        self.send()
        self.host()

    def to_check(self) -> None:
        self.to_step()
        self.answer()
        self.host()


# ------------------------------------------------------------- the whole run


def test_a_run_with_a_step_and_a_check_from_start_to_end() -> None:
    rig = StepRig()
    rig.to_step()
    assert rig.phases == ["done", "waiting-build", "pending"]
    entry = rig.take()
    assert (entry["step"], entry["builder"]) == ("shop/client", "builder-2")
    assert entry["commits"] == {"hosts": HEAD} and entry["branch"] == "main"
    assert "command" not in entry and "secrets" not in entry
    rig.poll()
    assert rig.phases[1] == "running" and rig.run["phases"][1]["work"]["host"] == (
        "builder-2"
    )
    rig.answer(commit=PUSHED, files=["config/client/a"], parent=HEAD)
    assert rig.phases == ["done", "done", "publishing"]
    assert rig.run["phases"][1]["work"]["commit"] == PUSHED
    rig.host()
    assert rig.phases[2] == "checking" and rig.run["state"] == "running"
    assert rig.answer() == "shop/pages"
    assert rig.run["state"] == "done" and rig.phases == ["done"] * 3
    assert rig.state[WANTED] == {} and rig.alarms() == []
    text = "\n".join(describe(rig.run))
    assert "2. step client on builder-2 hosts@111111111111: done" in text
    assert "check pages on builder-1: done" in text and "pushed 777777777777" in text
    assert json.loads(json.dumps(rig.runs.history()))["shop"]["runs"][0] == rig.run


def test_the_plan_says_each_step_check_and_way_back() -> None:
    _, step, web = StepRig().offer["plan"]["phases"]
    assert step == {
        "index": 2, "kind": "step", "name": "client", "builder": "builder-2",
        "command": ["./publish-client.sh", "--all"], "secrets": ["store-token"],
        "records": ["config/client/**"], "push": "git-write", "timeout": "10m",
        "source": "hosts", "branch": "main", "commit": HEAD,
        "url": "https://git.example.org/hosts.git", "source_records": ["config/**"],
    }  # fmt: skip
    assert web["kind"] == "checked-publish" and web["check"]["commit"] == HEAD
    assert web["back"] == {"possible": True, "reason": None, "tag": "web-1-v1.0.0",
                           "commit": OLD, "store_path": store("web-old")}  # fmt: skip


@pytest.mark.parametrize(
    "change",
    [
        {"command": ["./other.sh"]}, {"builder": "builder-3"},
        {"secrets": ["other-token"]}, {"secrets": []},
        {"records": ["config/other/**"]}, {"timeout": "11m"}, {"push": "other"},
        {"branch": "other"},
    ],
    ids=lambda value: "-".join(value),
)  # fmt: skip
@pytest.mark.parametrize("part", ["step", "check"])
def test_the_whole_declaration_is_in_the_hash_and_stops_the_run(
    change: dict[str, Any], part: str
) -> None:
    if part == "check":  # a check commits nothing, and this one reads no secret
        change = {k: v for k, v in change.items() if k not in ("records", "push")}
        change = {"timeout": "12m"} if change in ({}, {"secrets": []}) else change
    own = (CLIENT if part == "step" else PAGES).to_dict()
    other = Step(**(own | change))
    changed = release(step=other) if part == "step" else release(check=other)
    rig = StepRig()
    rig.branches["other"] = NEWER
    before = rig.offer["hash"]
    rig.send()
    if part == "step":
        rig.publish()
        rig.poll()
        rig.releases = [changed]
        rig.report()
    else:
        rig.host()
        rig.answer()
        rig.publish()
        rig.poll()
        rig.releases = [changed]
        rig.report()
    rig.poll()
    assert rig.offer["hash"] != before
    assert (rig.run["state"], rig.run["reason"]) == ("waiting",
                                                     "gitops-release-plan-changed")  # fmt: skip
    assert rig.wanted(STEP_KIND) is None  # it did not act


@pytest.mark.parametrize("what", ["command", "hash", "back"])
def test_a_tampered_state_runs_no_step_and_takes_nothing_back(what: str) -> None:
    rig = StepRig()
    rig.send()
    run = rig.state["release_runs"]["shop"]
    if what == "command":
        run["plan"]["phases"][1]["command"] = ["./other.sh"]
    elif what == "hash":
        run["plan"]["phases"][1]["command"] = ["./other.sh"]
        run["hash"] = digest(run["plan"])
    else:
        rig.host()
        rig.answer()
        rig.host()
        run["plan"]["phases"][2]["back"]["store_path"] = store("other")
        rig.answer("failed")
        assert rig.run["reason"] == "gitops-release-plan-changed"
        assert rig.wanted(BACK_KIND) is None
        return
    rig.publish()
    rig.poll()
    rig.report()
    rig.poll()
    assert rig.run["reason"] == "gitops-release-plan-changed"
    assert rig.wanted(STEP_KIND) is None


def test_what_follows_a_failed_check_is_compared_before_it_happens() -> None:
    rig = StepRig()
    rig.to_check()
    rig.releases = [release(then="stop")]
    rig.answer("failed")
    assert rig.run["reason"] == "gitops-release-plan-changed"
    assert rig.wanted(BACK_KIND) is None and rig.phases[2] == "stopped"


def test_a_step_runs_at_the_approved_commit_although_the_branch_moved() -> None:
    rig = StepRig()
    rig.send()
    rig.branches["main"] = NEWER
    rig.host()
    assert rig.take()["commits"] == {"hosts": HEAD}


def test_a_step_of_another_branch_runs_at_its_head_and_resume_keeps_it() -> None:
    other = Step(**(CLIENT.to_dict() | {"branch": "clients"}))
    rig = StepRig(release(step=other))
    assert rig.offer["state"] == "not-ready" and "clients" in rig.offer["detail"]
    rig.branches["clients"] = PUSHED
    rig.poll()
    rig.to_step()
    rig.branches["clients"] = NEWER
    rig.answer("failed")
    assert not rig.run["resume"]["approval_required"]
    rig.send("resume")
    assert rig.take()["commits"] == {"hosts": PUSHED}


def test_a_host_on_the_branch_a_step_pushed_to_is_published_as_approved() -> None:
    rig = StepRig(release(check=None))
    rig.targets = {name: target(name, branch="main", pattern="")
                   for name in rig.targets}  # fmt: skip
    rig.state[CANDIDATES] = {APP: rig.candidate()}
    rig.poll()
    rig.to_step()
    rig.branches["main"] = PUSHED
    rig.answer(commit=PUSHED, files=["config/client/a"], parent=HEAD)
    assert rig.phases == ["done", "done", "publishing"], rig.run
    assert rig.wanted(KIND)["plan"]["commit"] == HEAD  # type: ignore[index]


def test_a_commit_of_somebody_else_under_the_records_stops_the_run() -> None:
    rig = StepRig(release(check=None))
    rig.targets = {name: target(name, branch="main", pattern="")
                   for name in rig.targets}  # fmt: skip
    rig.state[CANDIDATES] = {APP: rig.candidate()}
    rig.poll()
    rig.to_step()
    rig.branches["main"] = PUSHED
    rig.answer(commit=PUSHED, files=["config/client/a"], parent=NEWER)
    assert rig.run["reason"] == "gitops-release-not-ready"
    assert rig.wanted(KIND) is None


# ------------------------------------------------------------- failures, resume


def test_a_failed_step_fails_the_run_and_resume_runs_only_it_again() -> None:
    rig = StepRig()
    rig.to_step()
    first = rig.wanted(STEP_KIND)["id"]  # type: ignore[index]
    rig.answer("failed", log_tail="line 1\nno such file")
    run = rig.run
    assert (run["state"], run["reason"]) == ("failed", "gitops-release-step-failed")
    assert "client" in run["detail"] and "exited 1" in run["detail"]
    assert "     no such file" in describe(run)
    assert logs(run)[0] | {"at": None} == {
        "source": "step", "name": "client", "at": None, "host": "builder-2",
        "reason": "candidate-step-failed", "text": "line 1\nno such file",
    }  # fmt: skip
    assert ("release-failed", "shop") in rig.alarms()
    assert not run["resume"]["approval_required"]
    rig.send("resume")
    assert rig.phases == ["done", "waiting-build", "pending"]
    assert rig.wanted(STEP_KIND)["id"] != first  # type: ignore[index]
    rig.answer()
    rig.host()
    rig.answer()
    assert rig.run["state"] == "done"
    assert [name for name, _ in rig.asked] == ["worker-1", "web-1"]


def test_a_finished_step_runs_again_only_when_it_changed() -> None:
    rig = StepRig()
    rig.to_step()
    rig.answer()
    rig.nix.cancel("web-1", "ana")
    rig.poll()
    assert rig.run["state"] == "failed"
    rig.releases = [release(step=Step(**(CLIENT.to_dict() | {"timeout": "20m"})))]
    rig.poll()
    left = rig.run["resume"]
    assert left["possible"] and left["approval_required"]
    rig.send("resume")
    assert rig.rejected == "gitops-release-plan-changed"
    rig.send("resume", approve=left["hash"])
    assert rig.phases == ["done", "waiting-build", "pending"]


@pytest.mark.parametrize("part", ["step", "check"])
def test_a_step_that_never_answered_is_not_run_twice(part: str) -> None:
    rig = StepRig()
    (rig.to_step if part == "step" else rig.to_check)()
    entry = rig.take()
    rig.poll()
    rig.crash()  # the controller restarts, the build host is gone
    rig.poll(700)
    assert rig.run["state"] == "running"  # it gets a moment to report
    with pytest.raises(GitOpsError, match="taken before"):
        rig.take()
    rig.poll(200)
    run = rig.run
    assert (run["state"], run["reason"]) == ("waiting", "gitops-release-step-unknown")
    assert "did not say how it ended" in run["detail"]
    assert rig.wanted(STEP_KIND) is None and rig.wanted(BACK_KIND) is None
    assert ("release-waiting", "shop") in rig.alarms()
    late = candidate_step_done_request(
        entry["id"], entry["builder"], {"outcome": "passed"}
    )[1]
    assert not rig.runs.stepped(late)  # too late: a person decides now
    rig.send("resume")
    if part == "check":
        rig.host()
    rig.answer()


def test_an_answer_that_waited_for_the_controller_counts() -> None:
    rig = StepRig()
    rig.to_step()
    rig.take()
    rig.poll()
    rig.crash()
    rig.now += 6 * 3600  # it was away; the answer lies in the inbox
    rig.answer()
    assert rig.phases == ["done", "done", "publishing"]


def test_a_controller_restarted_at_any_poll_runs_each_step_once() -> None:
    rig = StepRig()
    rig.send()
    ran = []
    for _ in range(16):
        rig.crash()
        rig.poll()
        rig.crash()
        if rig.wanted(STEP_KIND):
            ran.append(rig.answer())
        elif rig.wanted(KIND):
            rig.publish()
        elif rig.wanted(AWAIT_KIND):
            rig.report()
    assert rig.run["state"] == "done" and ran == ["shop/client", "shop/pages"]


def test_a_step_nobody_takes_fails_after_an_hour() -> None:
    rig = StepRig()
    rig.to_step()
    for _ in range(14):
        rig.poll(300)
    assert rig.run["reason"] == "gitops-release-step-failed"
    assert "builder-2" in rig.run["detail"] and rig.wanted(STEP_KIND) is None


def test_a_step_far_past_its_timeout_has_an_unknown_end() -> None:
    rig = StepRig()
    rig.to_step()
    entry = rig.take()
    for _ in range(8):  # its host keeps reporting: 10 min and 15 more
        entry["progress"] = {"epoch": rig.now + 300}
        rig.poll(300)
    assert rig.run["reason"] == "gitops-release-step-unknown"


def test_only_the_holder_of_the_claim_answers_a_step() -> None:
    rig = StepRig()
    rig.to_step()
    entry = rig.take()
    body = candidate_step_done_request(entry["id"], "builder-9", {"outcome": "passed"})
    with pytest.raises(GitOpsError, match="holds no claim"):
        rig.runs.stepped(body[1])
    rig.poll()
    assert rig.phases[1] == "running"


# ------------------------------------------------------------- the check


def test_a_failed_check_stops_by_default_and_the_host_keeps_the_release() -> None:
    rig = StepRig(release(then="stop"))
    assert "back" not in rig.offer["plan"]["phases"][2]
    rig.to_check()
    rig.answer("failed")
    run = rig.run
    assert (run["state"], run["reason"]) == ("failed", "gitops-release-check-failed")
    assert "web-1 keeps the release" in run["detail"]
    assert rig.wanted(BACK_KIND) is None
    assert ("release-failed", "shop") in rig.alarms()
    rig.send("resume")
    assert rig.phases[2] == "waiting-host"  # it is there: checked again
    rig.report()
    rig.poll()
    rig.answer()
    assert rig.run["state"] == "done" and len(rig.asked) == 2


@pytest.mark.parametrize("how", ["refused", "failed"])
def test_a_check_that_could_not_run_takes_nothing_back(how: str) -> None:
    rig = StepRig()
    rig.to_check()
    if how == "refused":
        rig.answer("failed", ran=False, message="this host lacks secret(s) x")
    else:
        entry = rig.take()
        failed(rig.state, {"id": entry["id"], "host": "builder-1",
                           "reason": "no source", "log_tail": ""}, rig.now)  # fmt: skip
        rig.poll()
    assert (rig.run["state"], rig.run["reason"]) == ("failed",
                                                     "gitops-release-step-failed")  # fmt: skip
    assert "could not run" in rig.run["detail"] and rig.wanted(BACK_KIND) is None


# ------------------------------------------------------------- going back


def test_a_failed_check_takes_the_host_back_and_the_run_fails() -> None:
    rig = StepRig()
    rig.to_check()
    rig.answer("failed")
    assert rig.phases == ["done", "done", "going-back"]
    assert rig.run["state"] == "running"
    assert rig.alarms() == [("release-failed", "shop")]  # told at once
    entry = rig.wanted(BACK_KIND)
    assert entry is not None and entry["plan"]["back"] == {
        "host": "web-1", "store_path": store("web-1"), "to": store("web-old"),
    }  # fmt: skip
    rig.crash()
    rig.poll()
    rig.back("timeout", reason="nix-rehearsal-unreachable", message="no route")
    assert rig.phases[2] == "going-back" and rig.wanted(BACK_KIND) is None
    rig.poll(90)
    rig.back()
    run = rig.run
    assert (run["state"], run["reason"]) == ("failed", "gitops-release-check-failed")
    assert rig.phases == ["done", "done", "failed"]
    assert run["detail"].startswith("web-1 is back on web-1-v1.0.0@000000000000")
    assert "piceli host unpin web-1 --infra infra.py" in run["detail"]
    assert run["phases"][2]["went_back"]["state"] == "done"
    assert "   back to web-1-v1.0.0@000000000000: done" in describe(run)
    # resume does not skip it: it waits for the host, then checks again.
    rig.send("resume")
    assert rig.phases == ["done", "done", "waiting-host"]
    rig.report("failed", reason="host-pinned")
    rig.poll()
    assert "held" in rig.run["detail"] and "unpin web-1" in rig.run["detail"]
    rig.send("resume")
    rig.host()
    rig.answer()
    assert rig.run["state"] == "done" and len(rig.asked) == 2


def test_going_back_that_fails_is_its_own_state_and_alarm() -> None:
    rig = StepRig()
    rig.to_check()
    rig.answer("failed")
    rig.back("failed", reason="host-rollback-unavailable", message="another system")
    run = rig.run
    assert (run["state"], run["reason"]) == ("failed", "gitops-release-rollback-failed")
    assert rig.phases[2] == "rollback-failed" and "NOT" in run["detail"]
    assert run["next"] == "piceli host status web-1 --infra infra.py"
    assert run["phases"][2]["went_back"]["reason"] == "host-rollback-unavailable"
    assert ("release-failed", "shop") in rig.alarms()


def test_a_host_never_reached_ends_going_back() -> None:
    rig = StepRig()
    rig.to_check()
    rig.answer("failed")
    for _ in range(8):
        rig.poll(300)
    assert rig.run["reason"] == "gitops-release-rollback-failed"
    assert rig.wanted(BACK_KIND) is None


def test_a_host_that_says_it_runs_another_system_is_not_back() -> None:
    rig = StepRig()
    rig.to_check()
    rig.answer("failed")
    rig.back(store_path=store("web-1"))
    assert rig.phases[2] == "going-back"


@pytest.mark.parametrize("why", ["first", "signature"])
def test_no_way_back_is_in_the_plan_and_stops_for_a_person(why: str) -> None:
    found = release()
    if why == "signature":
        phases = list(found.phases)
        phases[2] = Publish("web-1", check=PAGES, on_failed_check="rollback",
                            second_key=True)  # fmt: skip
        found = Release("shop", "staging", phases)
    rig = StepRig(found, earlier=why == "signature")
    back = rig.offer["plan"]["phases"][2]["back"]
    assert not back["possible"] and back["reason"] == (
        "no-earlier-system" if why == "first" else "second-signature"
    )
    rig.to_check()
    rig.answer("failed")
    run = rig.run
    assert (run["state"], run["waiting_for"]) == ("waiting", "approval")
    assert run["reason"] == "gitops-release-rollback-unavailable"
    assert rig.wanted(BACK_KIND) is None
    assert ("release-waiting", "shop") in rig.alarms()
    assert run["next"] == (
        "piceli gitops release resume shop" if why == "first"
        else "piceli host rollback web-1 --infra infra.py"
    )  # fmt: skip


def test_a_release_the_host_left_is_nothing_to_go_back_to() -> None:
    rig = StepRig()
    rig.to_check()
    rig.answer("failed")
    rig.back()
    rig.tags["web-1-v1.2.0"] = rig.tags["worker-1-v1.2.0"] = NEWER
    ready = rig.candidate()
    for name, item in ready["releases"].items():
        item["commit"], item["store_path"] = NEWER, store(f"{name}-2")
        item["plan"] = dict(item["plan"]) | {
            "commit": NEWER,
            "manifest": item["plan"]["manifest"].replace(HEAD, NEWER),
        }
    rig.state[CANDIDATES] = {"d" * 40: ready}
    rig.poll()
    back = rig.offer["plan"]["phases"][2]["back"]
    assert back["store_path"] == store("web-old"), back


def test_a_newer_tag_that_waits_for_approval_does_not_stop_going_back() -> None:
    rig = StepRig()
    rig.to_check()
    rig.tags["web-1-v1.2.0"] = NEWER
    rig.poll()
    assert rig.nix.records()["web-1"]["state"] == "approval-required"
    rig.answer("failed")
    rig.back()
    assert rig.run["reason"] == "gitops-release-check-failed"


def test_another_publish_of_the_host_stops_the_run_at_its_check() -> None:
    rig = StepRig()
    rig.to_check()
    rig.tags["web-1-v1.2.0"] = NEWER
    rig.poll()
    record = rig.nix.records()["web-1"]
    rig.nix.approve({"env": "web-1", "plan_hash": record["plan_digest"]})
    rig.poll()
    assert rig.run["reason"] == "gitops-release-superseded"


# ------------------------------------------------------------- the approval


def _failed_step(rig: StepRig) -> None:
    rig.to_step()
    rig.answer("failed")


def _unknown_step(rig: StepRig) -> None:
    rig.to_step()
    rig.take()
    rig.poll(700)
    rig.poll(200)


def _untaken_step(rig: StepRig) -> None:
    rig.to_step()
    for _ in range(14):
        rig.poll(300)


def _changed(rig: StepRig) -> None:
    rig.to_check()
    rig.releases = [release(then="stop")]
    rig.answer("failed")


def _unrun_check(rig: StepRig) -> None:
    rig.to_check()
    rig.answer("failed", ran=False)


def _back(rig: StepRig) -> None:
    rig.to_check()
    rig.answer("failed")
    rig.back()


def _not_back(rig: StepRig) -> None:
    rig.to_check()
    rig.answer("failed")
    rig.back("failed", reason="host-rollback-failed")


def _going_back(rig: StepRig) -> None:
    rig.to_check()
    rig.answer("failed")


def _done(rig: StepRig) -> None:
    rig.to_check()
    rig.answer()


@pytest.mark.parametrize(
    "ends",
    [_failed_step, _unknown_step, _untaken_step, _changed, _unrun_check, _back,
     _not_back, _going_back, _done],
)  # fmt: skip
def test_the_approval_ends_with_the_run_in_every_new_way(
    ends: Callable[[StepRig], None],
) -> None:
    """No ``gitops sync`` publishes one of its hosts again without asking."""
    rig = StepRig()
    ends(rig)
    assert rig.run["state"] in ("failed", "waiting", "done") or ends is _going_back
    asked = len(rig.asked)
    published = [name for name in ("worker-1", "web-1")
                 if rig.nix.records()[name]["state"] == "published"]  # fmt: skip
    for name in (None, *published):
        if name == "worker-1" and ends is _going_back:
            continue  # its approval ends with the run, which still goes on
        rig.nix.sync(name)
        rig.poll()
        assert rig.wanted(KIND) is None and len(rig.asked) == asked
        if name:
            assert rig.nix.records()[name]["state"] == "approval-required"


# ------------------------------------------------------------- compatibility


@pytest.fixture
def before() -> dict[str, Any]:
    """What a 0.133.0 controller left on its volume."""
    path = Path(__file__).with_name("data_release_run_0_133_0.json")
    found: dict[str, Any] = json.loads(path.read_text())
    return found


def _upgraded(before: dict[str, Any], which: str) -> Rig:
    rig = Rig(Release.from_dict(before["declared"]))
    key = before["public_key"]
    rig.targets = {name: target(name, public_key=key) for name in rig.targets}
    rig.tags, rig.asked = before["tags"], []
    rig.now = before["at" if which == "running" else "failed_at"]
    rig._load(before[which])
    return rig


def test_a_run_of_0_133_0_goes_on_with_the_same_hash(before: dict[str, Any]) -> None:
    run = json.loads(json.dumps(before["running"]["release_runs"]["shop"]))
    rig = _upgraded(before, "running")
    assert digest(run["plan"]) == run["hash"]
    rig.poll()
    offer = rig.offer
    assert (offer["hash"], offer["plan"]) == (run["hash"], run["plan"])
    assert rig.phases == ["done", "waiting-host"] and rig.run["hash"] == run["hash"]
    rig.report()
    rig.poll()
    assert rig.run["state"] == "done" and rig.asked == []
    assert set(rig.run) == set(run) - {"plan", "publishes", "requests", "module"} | {
        "kind"
    }


def test_a_failed_run_of_0_133_0_resumes_without_approval(
    before: dict[str, Any],
) -> None:
    rig = _upgraded(before, "failed")
    rig.poll()
    assert rig.run["reason"] == "host-rolled-back"
    assert rig.run["resume"]["possible"] and not rig.run["resume"]["approval_required"]
    rig.send("resume")
    assert rig.phases == ["done", "publishing"] and rig.run["resumed"] == 1


def test_a_release_without_steps_is_declared_as_before(before: dict[str, Any]) -> None:
    assert shop(time_limit="10m").to_dict() == before["declared"]


# ------------------------------------------------------------- declaration


def test_steps_and_checks_round_trip_as_kinds_older_controllers_refuse() -> None:
    found = release()
    body = json.loads(json.dumps(found.to_dict()))
    # 0.133.0 reads "publish" only, and would ignore a "check" beside it.
    assert [item["kind"] for item in body["phases"]] == [
        "publish", "step", "checked-publish",
    ]  # fmt: skip
    assert Release.from_dict(body) == found
    body["phases"][1]["name"] = "Not a label"
    with pytest.raises(CompositionError, match="DNS label"):
        Release.from_dict(body)


@pytest.mark.parametrize(
    "make, words",
    [
        (lambda: Release("shop", "staging", [CLIENT]), "at least one Publish"),
        (lambda: Release("shop", "staging", [CLIENT, CLIENT, Publish("web-1")]),
         "twice"),
        (lambda: Release("shop", "staging", [PAGES, Publish("web-1", check=PAGES)]),
         "twice"),
        (lambda: Publish("web-1", check="pages"), "Step"),  # type: ignore[arg-type]
        (lambda: Publish("web-1", check=CLIENT), "no records="),
        (lambda: Publish("web-1", check=PAGES, on_failed_check="undo"), "rollback"),
        (lambda: Publish("web-1", on_failed_check="rollback"), "needs a check="),
    ],
)  # fmt: skip
def test_invalid_steps_and_checks_are_refused(make: Any, words: str) -> None:
    with pytest.raises(CompositionError, match=words):
        make()


def test_a_candidates_own_step_still_needs_records() -> None:
    with pytest.raises(ClusterError, match="at least one path pattern"):
        check_steps([PAGES])
    with pytest.raises(ClusterError, match="push="):
        Step("sign", command=["x"], builder="builder-1", records=["config/**"])


def test_the_composition_checks_a_releases_steps() -> None:
    def why(found: Release, records: tuple[str, ...] = ("config/**",)) -> str | None:
        source = Source("https://git.example.org/hosts.git", name="hosts",
                        records=list(records))  # fmt: skip
        hosts = [SimpleNamespace(name=f"builder-{n}", kind="docker") for n in (1, 2)]
        setting = Candidate("staging", releases=("worker-1", "web-1"))
        controller = SimpleNamespace(candidate=setting)
        return check_declared([found], SimpleNamespace(
            cluster=SimpleNamespace(controller=controller,
                                    dev=SimpleNamespace(hosts=hosts)),
            environments=(SimpleNamespace(name="staging"),), sources=(source,),
            nix_releases=(target("worker-1"), target("web-1")),
        ))  # fmt: skip

    assert why(release()) is None
    assert "Source(records=)" in str(why(release(), records=()))
    elsewhere = Step("pages", command=["x"], builder="builder-9")
    assert "no declared build host" in str(why(release(check=elsewhere)))


# ------------------------------------------------------------- what others see


def test_builds_and_telemetry_show_steps_checks_and_going_back() -> None:
    from piceli.infra.builds import records

    rig = StepRig()
    sent: list[dict[str, Any]] = []
    rig.nix.telemetry = SimpleNamespace(release_step=sent.append)
    rig.to_step()
    rig.take()
    rig.poll()
    status = {"controller": {"builds_wanted": public(rig.state, rig.now)}}
    (item,) = records(status, {}, now=rig.now)["builds"]
    assert (item["kind"], item["target"]) == ("release-step", "shop/client")
    assert item["host"] == "builder-2" and not any(item["actions"].values())
    rig.answer()
    rig.host()
    rig.answer("failed")
    rig.back()
    assert [(event["part"], event["name"], event["state"]) for event in sent] == [
        ("step", "client", "done"), ("check", "pages", "failed"),
        ("rollback", "web-1", "done"),
    ]  # fmt: skip
    assert len({event["id"] for event in sent}) == 3
