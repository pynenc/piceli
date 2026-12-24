"""The build host's side of a release run's steps, checks and going back
(0.135.0): a real ``BuilderServe`` and controller, real Git repositories, and
a fake host agent. Nothing reaches a network, a host or a cluster."""

from __future__ import annotations

import subprocess
import sys
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from piceli.gitops.candidate_steps import Step
from piceli.gitops.release_runs import Publish, Release, back_hosts
from piceli.hosts.model import HostError
from piceli.infra import Source
from piceli.infra.builder_serve import BuilderServe, host_back_runner
from piceli.infra.candidate_step_runner import host_steps, refusal, run_step
from piceli.infra.nix_releases import HISTORY_KEY
from tests.unit.infra.git_support import Repo, git
from tests.unit.infra.test_candidate_step_runner import checkout_of, entry_for, python
from tests.unit.infra.test_nix_releases import STORE
from tests.unit.infra.test_release_run_controller import APP, Shop

EARLIER = "/nix/store/" + "e" * 32 + "-nixos-system-web-1"
NOTE = python("open('notes.txt', 'w').write('x'); print('published the client')")
CLIENT = Step("client", command=NOTE, builder="mini", timeout="5m")


def check(code: str) -> Step:
    return Step("pages", command=python(code), builder="mini", timeout="5m")


class StepShop(Shop):
    """The shop with a step before its host and a check after it."""

    def __init__(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, code: str = "pass",
        then: str = "rollback",
    ) -> None:  # fmt: skip
        super().__init__(tmp_path, monkeypatch)
        web = Publish("web-1", check=check(code), on_failed_check=then)
        self.release = Release("shop", "staging", [CLIENT, web], module="infra.py")
        object.__setattr__(self.controller.composition, "releases", (self.release,))
        self.controller.state[HISTORY_KEY] = {
            "web-1": [{"state": "published", "tag": "web-v1.0.0", "commit": "0" * 40,
                       "store_path": EARLIER, "finished_at": "1970-01-01T00:00:00Z"}],
        }  # fmt: skip
        self.rolled: list[str] = []
        # Only what a run asks of it: the candidate itself has its own tests.
        setting = SimpleNamespace(
            steps=(), releases=("web-1",), rehearse=(), release_branch="main",
            environment="staging",
        )  # fmt: skip
        self.cluster = SimpleNamespace(controller=SimpleNamespace(candidate=setting))
        runs, poll = self.controller.release_runs, self.controller.release_runs.poll
        monkeypatch.setattr(
            runs, "poll", lambda view: poll(replace(view, candidate=setting))
        )
        self.poll()

    def worker(self, *, declared: bool = True) -> BuilderServe:
        found = super().worker(declared=declared)
        found.candidate_steps = host_steps(self.cluster, [self.target, self.release])
        found.run_backs = back_hosts([self.release])
        found.host_back = self.agent
        return found

    def agent(self, host: Any) -> dict[str, Any]:
        """``piceli-host-agent rollback``: the host runs what it ran before."""
        self.rolled.append(host.name)
        self.status = {"current": {"store_path": EARLIER, "state": "rolled-back"},
                       "previous": {"store_path": STORE}, "held": True}  # fmt: skip
        return {"action": "rollback", "state": "rolled-back",
                "current": {"store_path": EARLIER}}  # fmt: skip

    def deployed(self) -> None:
        super().deployed()
        self.status["previous"] = {"store_path": EARLIER}

    @property
    def run(self) -> dict[str, Any]:
        found: dict[str, Any] = self.poll()["release_runs"]["shop"]["run"]
        return found

    def to_check(self, worker: BuilderServe) -> dict[str, Any]:
        """Start, run the step, publish and report the host."""
        self.start()
        self.poll()
        assert worker.once()
        assert self.run["phases"][0]["state"] == "done"
        assert worker.once()
        self.poll()
        self.deployed()
        assert worker.once()
        return self.run


# ------------------------------------------------- controller and build host


def test_a_step_and_a_check_run_on_the_build_host(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    shop = StepShop(tmp_path, monkeypatch, code="print('pages answer')")
    code, planned, text = shop.cli("release", "plan", "shop", "--json")
    assert code == 0, (planned, text)
    assert "1. step client" in text and "then check pages" in text
    assert "web-v1.0.0" in text and EARLIER in text  # what "back" means
    assert [phase["kind"] for phase in planned["plan"]["phases"]] == [
        "step",
        "checked-publish",
    ]
    before = git(shop.world["repo"].remote, "rev-parse", "refs/heads/main")
    worker = shop.worker()
    run = shop.to_check(worker)
    assert run["phases"][1]["state"] == "checking"
    assert worker.once()
    run = shop.run
    assert (run["state"], shop.rolled) == ("done", [])
    # The step has no records: what it wrote went away with its checkout.
    assert git(shop.world["repo"].remote, "rev-parse", "refs/heads/main") == before
    code, waited, _ = shop.cli("release", "wait", "shop", "--run", run["id"], "--json")
    assert (code, waited["state"]) == (0, "done")


def test_a_failed_check_takes_the_host_back(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    shop = StepShop(tmp_path, monkeypatch, code="raise SystemExit('no pages')")
    worker = shop.worker()
    shop.to_check(worker)
    assert worker.once()  # the check
    run = shop.run
    assert run["phases"][1]["state"] == "going-back" and run["state"] == "running"
    code, waited, _ = shop.cli("release", "wait", "shop", "--timeout", "1", "--json")
    assert (code, waited["state"]) == (1, "timed-out")  # not over before it is back
    assert worker.once()  # going back
    run = shop.run
    assert shop.rolled == ["web-1"]
    assert (run["state"], run["reason"]) == ("failed", "gitops-release-check-failed")
    assert run["phases"][1]["state"] == "failed"
    assert run["phases"][1]["went_back"]["state"] == "done"
    assert run["phases"][0]["state"] == "done"  # left as it is
    code, waited, _ = shop.cli("release", "wait", "shop", "--json")
    assert (code, waited["state"]) == (1, "failed")
    code, _, text = shop.cli("release", "status", "shop")
    assert code == 0 and "back to web-v1.0.0@000000000000: done" in text
    code, _, text = shop.cli("show", run["id"], "--logs")
    assert code == 0 and "no pages" in text


def test_the_default_after_a_failed_check_is_to_stop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    shop = StepShop(tmp_path, monkeypatch, code="raise SystemExit(3)", then="stop")
    worker = shop.worker()
    shop.to_check(worker)
    assert worker.once()
    assert (shop.run["state"], shop.rolled) == ("failed", [])
    assert worker.pick() is None  # nobody is asked to go back


def test_a_build_host_that_declares_the_step_otherwise_runs_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    shop = StepShop(tmp_path, monkeypatch)
    shop.start()
    shop.poll()
    said: list[str] = []
    worker = shop.worker()
    worker.say = said.append
    own = worker.candidate_steps["shop/client"]
    other = Step("client", command=python("print(1)"), builder="mini", timeout="5m")
    worker.candidate_steps = {
        "shop/client": type(own)(other, own.branch, own.source, own.url, own.records)
    }
    assert worker.pick() is None
    assert any("declared otherwise" in line for line in said)
    worker = shop.worker()
    worker.say, worker.candidate_steps = said.append, {}
    assert worker.pick() is None
    assert any("declares no Release with the step" in line for line in said)


def test_a_build_host_that_restarted_does_not_run_the_step_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    shop = StepShop(tmp_path, monkeypatch)
    shop.start()
    shop.poll()
    first = shop.worker()

    def killed(_entry: Any) -> str:
        raise SystemExit("killed")

    monkeypatch.setattr(first, "candidate_step", killed)
    with pytest.raises(SystemExit):
        first.once()
    shop.poll()
    said: list[str] = []
    second = shop.worker()
    second.say = said.append
    assert second.pick() is None and any("not run twice" in line for line in said)
    shop.clock["now"] += 700
    assert shop.run["state"] == "running"  # it gets a moment to report
    shop.clock["now"] += 200
    run = shop.run
    assert (run["state"], run["reason"]) == ("waiting", "gitops-release-step-unknown")
    assert second.pick() is None


@pytest.mark.parametrize("version", ["0.134.0", "0.135.0"])
def test_a_controller_that_cannot_read_the_new_declaration_is_named(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, version: str
) -> None:
    shop = StepShop(tmp_path, monkeypatch)

    def unread(status: dict[str, Any]) -> None:
        status["controller"]["version"] = version
        status["controller"]["composition_repo"] = {"failed": "f" * 40}

    shop.rewrite(unread)
    code, _, text = shop.cli("release", "status", "shop")
    assert code == 0 and "cannot read its composition" in text  # as it was before
    shop.rewrite(lambda status: status["release_runs"].pop("shop"))
    code, body, _ = shop.cli("release", "plan", "shop")
    older = version == "0.134.0"
    assert (code, body["reason"]) == (
        2, "gitops-release-unsupported" if older else "gitops-release-unknown",
    )  # fmt: skip
    assert not older or "0.135.0" in body["message"]


# ------------------------------------------------------------------ going back


class BackHost:
    """A build host asked to take ``web-1`` back, with a host to answer it."""

    def __init__(self, shop: StepShop) -> None:
        self.worker = shop.worker()
        self.status: Any = {"current": {"store_path": STORE},
                            "previous": {"store_path": EARLIER}}  # fmt: skip
        self.result: Any = {"action": "rollback", "state": "rolled-back",
                            "current": {"store_path": EARLIER}}  # fmt: skip
        self.calls = 0
        self.sent: list[dict[str, Any]] = []
        self.worker.host_status = lambda _host: self._give(self.status)
        self.worker.host_back = self._rollback
        self.worker.channel = SimpleNamespace(
            add_request=lambda _key, body: self.sent.append(body)
        )

    @staticmethod
    def _give(value: Any) -> Any:
        if isinstance(value, Exception):
            raise value
        return value

    def _rollback(self, _host: Any) -> Any:
        self.calls += 1
        return self._give(self.result)

    def back(self) -> dict[str, Any]:
        host = self.worker.run_hosts["web-1"]
        outcome, reason, message, runs = self.worker._back(host, STORE, EARLIER)
        return {"outcome": outcome, "reason": reason, "message": message,
                "runs": runs, "calls": self.calls}  # fmt: skip


@pytest.fixture
def back(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> BackHost:
    return BackHost(StepShop(tmp_path, monkeypatch))


def test_back_uses_the_agents_rollback_once(back: BackHost) -> None:
    assert back.back() == {"outcome": "passed", "reason": None, "message": None,
                           "runs": EARLIER, "calls": 1}  # fmt: skip
    back.status = {"current": {"store_path": EARLIER}}
    assert back.back()["outcome"] == "passed"  # an earlier try did it
    assert back.calls == 1


@pytest.mark.parametrize(
    ("status", "words"),
    [
        ({"current": {"store_path": "/nix/store/x"},
          "previous": {"store_path": EARLIER}}, "another system"),
        ({"current": {"store_path": STORE},
          "previous": {"store_path": "/nix/store/x"}}, "not " + EARLIER),
        ({"current": {"store_path": STORE}}, "not recorded"),
    ],
    ids=["other-current", "other-previous", "no-previous"],
)  # fmt: skip
def test_back_goes_nowhere_but_from_the_release_to_the_planned_system(
    back: BackHost, status: dict[str, Any], words: str
) -> None:
    back.status = status
    answer = back.back()
    assert (answer["outcome"], answer["calls"]) == ("failed", 0)
    assert answer["reason"] == "host-rollback-unavailable"
    assert words in answer["message"]


@pytest.mark.parametrize(
    ("result", "outcome", "reason"),
    [
        (HostError("host-unreachable", "ssh"), "timeout", "nix-rehearsal-unreachable"),
        (HostError("host-ssh-failed", "cut"), "timeout", "nix-rehearsal-unreachable"),
        (HostError("host-control-unsupported", "old"), "failed",
         "host-control-unsupported"),
        ({"state": "failed", "reason": "host-switch-failed",
          "current": {"store_path": STORE}}, "failed", "host-switch-failed"),
        ({"state": "rolled-back", "current": {"store_path": STORE}}, "failed",
         "host-rollback-failed"),
    ],
    ids=["unreachable", "cut", "old-agent", "switch-failed", "elsewhere"],
)  # fmt: skip
def test_a_rollback_that_did_not_work_is_never_passed(
    back: BackHost, result: Any, outcome: str, reason: str
) -> None:
    back.result = result
    answer = back.back()
    assert (answer["outcome"], answer["reason"]) == (outcome, reason)


def test_an_unreachable_host_is_asked_again_and_not_rolled_back(
    back: BackHost,
) -> None:
    back.status = HostError("host-unreachable", "ssh")
    assert back.back()["outcome"] == "timeout" and back.calls == 0


@pytest.mark.parametrize("why", ["not-declared", "second-key", "no-release"])
def test_a_build_host_takes_back_only_what_its_own_composition_lets_it(
    back: BackHost, why: str
) -> None:
    worker = back.worker
    host = worker.run_hosts["web-1"]
    entry = {"id": "b" * 20, "kind": "nix-back", "release": "web-1", "plan": {
        "name": str(host.build), "back": {"host": host.name, "server": host.server, "store_path": STORE,
                 "to": EARLIER}}}  # fmt: skip
    assert worker._undeclared_await(entry) is None
    if why == "not-declared":
        worker.run_backs = frozenset()
    elif why == "second-key":
        worker.run_hosts = {"web-1": SimpleNamespace(
            name=host.name, build=host.build, second_key="ssh-ed25519 A")}  # fmt: skip
    else:
        worker.run_hosts = {}
    assert worker._undeclared_await(entry) is not None
    worker.take_back(entry)
    assert back.calls == 0
    assert not any(body.get("outcome") == "passed" for body in back.sent)


def test_the_rollback_goes_over_ssh_as_piceli_host_rollback_does(
    back: BackHost, monkeypatch: pytest.MonkeyPatch
) -> None:
    import piceli.hosts.remote as remote

    seen: list[Any] = []

    def control(target: Any, action: str, **_kw: Any) -> dict[str, Any]:
        seen.append((target.user, target.address, action))
        return {"action": action}

    monkeypatch.setattr(remote, "control", control)
    host = back.worker.run_hosts["web-1"]
    assert host_back_runner(())(host) == {"action": "rollback"}
    assert seen == [("root", "web-1.example.org", "rollback")]


# --------------------------------------------------------------- running a step


def _run(repo: Repo, root: Path, step: Step, **entry: Any) -> dict[str, Any]:
    checkout, head = checkout_of(repo, root)
    return run_step(
        entry_for(repo, head) | {"step": "shop/sign", "run": "shop-1"} | entry,
        step, checkout=checkout, git=subprocess.run, secrets={},
        push_credential=None, clock=lambda: 1.0, say=lambda _line: None,
        branch="main", named="shop/sign",
    )  # fmt: skip


@pytest.fixture
def repo(tmp_path: Path) -> Repo:
    return Repo(tmp_path, "hosts", {"flake.nix": "{ }\n"})


def test_a_step_with_records_says_what_it_pushed_onto(
    repo: Repo, tmp_path: Path
) -> None:
    head = git(repo.remote, "rev-parse", "refs/heads/main")
    step = Step("sign", command=python("open('a.sig', 'w').write('x')"),
                builder="builder-1", records=["*.sig"], push="git-write")  # fmt: skip
    answer = _run(repo, tmp_path, step)
    assert (answer["outcome"], answer["ran"]) == ("passed", True)
    assert (answer["parent"], answer["files"]) == (head, ["a.sig"])
    assert git(repo.remote, "rev-parse", "refs/heads/main") == answer["commit"]
    message = git(repo.remote, "log", "-1", "--format=%s", "main")
    assert message == f"release {'c' * 12}: shop/sign"


@pytest.mark.parametrize(
    ("command", "ran"),
    [(python("raise SystemExit(1)"), True), (["./not-there.sh"], None)],
    ids=["said-no", "never-started"],
)
def test_only_a_command_that_ended_gives_a_verdict(
    repo: Repo, tmp_path: Path, command: list[str], ran: bool | None
) -> None:
    answer = _run(repo, tmp_path, Step("sign", command=command, builder="builder-1"))
    assert (answer["outcome"], answer.get("ran")) == ("failed", ran)


def test_a_check_past_its_time_limit_is_a_verdict(repo: Repo, tmp_path: Path) -> None:
    step = Step("sign", command=[sys.executable, "-c", "pass"], builder="builder-1")

    def slow(*_args: Any, **_kw: Any) -> Any:
        raise subprocess.TimeoutExpired("x", 1, output=b"still waiting")

    checkout, head = checkout_of(repo, tmp_path)
    answer = run_step(
        entry_for(repo, head) | {"step": "shop/sign"}, step, checkout=checkout,
        git=subprocess.run, secrets={}, push_credential=None, clock=lambda: 1.0,
        say=lambda _line: None, branch="main", named="shop/sign", run=slow,
    )  # fmt: skip
    assert answer["ran"] is True and answer["reason"] == "candidate-step-timeout"


def test_the_steps_of_another_environment_are_not_this_hosts() -> None:
    hosts = Source("https://git.example.org/hosts.git", name="hosts")
    step = Step("client", command=["true"], builder="mini", source="hosts")
    shop = Release("shop", "staging", [Publish("web-1"), step])
    candidate = SimpleNamespace(steps=(), releases=(), rehearse=(),
                                release_branch="main", environment="staging")  # fmt: skip
    cluster = SimpleNamespace(controller=SimpleNamespace(candidate=candidate))
    (name,) = found = host_steps(cluster, [hosts, shop])
    assert name == "shop/client"
    entry = {"step": name, "run": "shop-1", "builder": "mini", "branch": "main",
             "source": "hosts", "urls": {"hosts": hosts.url}}  # fmt: skip
    assert "declared otherwise" in str(refusal(entry, found[name], "mini"))
    candidate.environment = "production"
    assert host_steps(cluster, [hosts, shop]) == {}


# ---------------------------------------------------------------- telemetry


def test_a_step_of_a_run_is_a_trace_and_an_event(tmp_path: Path) -> None:
    pytest.importorskip("opentelemetry.sdk")
    from tests.unit.infra.test_controller_otel import Signals

    signals = Signals()
    telemetry = signals.telemetry(tmp_path, {"now": 1_790_000_000.0})
    event = {
        "id": "a" * 20, "release": "shop", "run": "shop-1", "name": "pages",
        "part": "check", "state": "failed", "commit": APP, "host": "mini",
        "reason": "gitops-release-check-failed",
        "requested_at": "2026-10-23T10:00:00Z", "started_at": "2026-10-23T10:01:00Z",
        "finished_at": "2026-10-23T10:05:00Z",
    }  # fmt: skip
    telemetry.release_step(event)
    spans = {s.name: s for s in signals.spans.get_finished_spans()}
    root = spans["CHECK shop pages"]
    assert root.attributes["error.type"] == "gitops-release-check-failed"
    assert {n for n, s in spans.items() if s.parent is not None} == {"queue", "check"}
    (sent,) = signals.events("piceli.release.step.finished")
    assert sent.trace_id == root.context.trace_id
