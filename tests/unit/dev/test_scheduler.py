"""The development-run queue: slots, priorities, fair share, records."""

from __future__ import annotations

from typing import Any

import pytest

from piceli.dev.model import DevBuilds
from piceli.dev.scheduler import Scheduler, auto_slots, order

IMAGE = "ghcr.io/example/builder@sha256:" + "a" * 64


def job(
    run: str,
    *,
    requester: str = "a",
    priority: str = "agent",
    created: str = "2026-10-08T07:00:00Z",
    suspend: bool = True,
    done: str | None = None,
) -> dict[str, Any]:
    conditions = [{"type": done, "status": "True"}] if done else []
    return {
        "metadata": {
            "name": f"piceli-dev-{run}",
            "creationTimestamp": created,
            "labels": {
                "piceli.io/dev-run": run,
                "piceli.io/dev-requester": requester,
                "piceli.io/dev-priority": priority,
                "piceli.io/dev-profile": "rust",
            },
        },
        "spec": {"suspend": suspend},
        "status": {
            "conditions": conditions,
            **({"active": 1} if not suspend and not done else {}),
        },
    }


def test_rounds_go_first_then_fair_share_then_age() -> None:
    queued = [
        job("a1", requester="alice", created="2026-10-08T07:00:01Z"),
        job("a2", requester="alice", created="2026-10-08T07:00:02Z"),
        job("b1", requester="bob", created="2026-10-08T07:00:03Z"),
        job(
            "r1",
            requester="coordinator",
            priority="round",
            created="2026-10-08T07:00:09Z",
        ),
        job("n1", requester="carol", priority="normal", created="2026-10-08T07:00:00Z"),
    ]
    running = [job("x", requester="alice", suspend=False)]
    picked = [
        j["metadata"]["labels"]["piceli.io/dev-run"] for j in order(queued, running)
    ]
    # The round first; bob before alice (alice already runs one); then alice
    # in age order; normal last.
    assert picked == ["r1", "b1", "a1", "a2", "n1"]


def test_auto_slots_fit_the_node() -> None:
    dev = DevBuilds(node="n", image=IMAGE, run_cpu="6", run_memory="12Gi")
    node = {"status": {"allocatable": {"cpu": "32", "memory": "64Gi"}}}
    assert auto_slots(dev, node) == 5  # memory: 64/12 = 5, cpu: 32/6 = 5
    small = {"status": {"allocatable": {"cpu": "2", "memory": "4Gi"}}}
    assert auto_slots(dev, small) == 1  # at least one
    assert auto_slots(DevBuilds(node="n", image=IMAGE, slots=3), node) == 3


class FakePort:
    def __init__(
        self,
        jobs: list[dict[str, Any]],
        results: dict[str, dict[str, Any]] | None = None,
    ) -> None:
        self.items = jobs
        self.results = results or {}
        self.unsuspended: list[str] = []
        self.deleted: list[str] = []
        self.published: list[dict[str, Any]] = []

    def jobs(self, selector: str | None = None) -> list[dict[str, Any]]:
        return [j for j in self.items if j["metadata"]["name"] not in self.deleted]

    def unsuspend(self, run: str) -> None:
        self.unsuspended.append(run)
        for j in self.items:
            if j["metadata"]["labels"]["piceli.io/dev-run"] == run:
                j["spec"]["suspend"] = False
                j["status"]["active"] = 1

    def delete(self, run: str) -> None:
        self.deleted.append(f"piceli-dev-{run}")

    def result(self, run: str) -> dict[str, Any] | None:
        return self.results.get(run)

    def failure(self, run: str) -> dict[str, Any] | None:
        return None

    def node(self, name: str) -> dict[str, Any]:
        return {"status": {"allocatable": {"cpu": "8", "memory": "16Gi"}}}

    def publish(self, document: dict[str, Any]) -> None:
        self.published.append(document)


def _dev(slots: int | str = 2) -> DevBuilds:
    return DevBuilds(node="n", image=IMAGE, slots=slots)  # type: ignore[arg-type]


def test_a_tick_fills_free_slots_only() -> None:
    port = FakePort([
        job("running", suspend=False),
        job("q1", requester="b", created="2026-10-08T07:00:01Z"),
        job("q2", requester="c", created="2026-10-08T07:00:02Z"),
    ])  # fmt: skip
    events: list[Any] = []
    Scheduler(port, _dev(2), clock=lambda: 1000.0, on_finished=events.append).tick()
    assert port.unsuspended == ["q1"]
    status = port.published[-1]
    assert status["slots"] == 2 and status["scheduler_at"]
    assert [r["run"] for r in status["running"]] == ["running", "q1"]
    assert [(r["run"], r["position"]) for r in status["queued"]] == [("q2", 1)]


def test_finished_runs_are_recorded_then_removed() -> None:
    result = {
        "state": "passed",
        "exit_code": 0,
        "durations": {"command": 3.0},
        "cache": {"used_bytes": 10},
    }
    port = FakePort(
        [
            job("done", suspend=False, done="Complete"),
            job("gone", suspend=False, done="Failed"),
        ],
        {"done": result},
    )
    finished: list[dict[str, Any]] = []
    scheduler = Scheduler(
        port, _dev(), clock=lambda: 1000.0, on_finished=finished.append
    )
    scheduler.tick()
    assert sorted(port.deleted) == ["piceli-dev-done", "piceli-dev-gone"]
    recent = {r["run"]: r for r in port.published[-1]["recent"]}
    assert recent["done"]["state"] == "passed" and recent["done"]["exit_code"] == 0
    assert (
        recent["gone"]["state"] == "error"
        and recent["gone"]["reason"] == "dev-run-failed"
    )
    assert port.published[-1]["cache"]["used_bytes"] == 10
    assert {f["run"] for f in finished} == {"done", "gone"}
    # Recorded once: the next tick does not record them again.
    scheduler.tick()
    assert len(finished) == 2


def test_a_failed_run_keeps_its_signal_cause_and_last_lines() -> None:
    """0.67.0: ``dev status`` (and ``dev logs`` after the pod is gone) keeps
    what ended a failed run and its last 30 lines."""
    result = {
        "state": "failed",
        "exit_code": 1,
        "reason": "dev-command-failed",
        "cache": {},
        "log_tail": [f"line {n}" for n in range(80)],
        "signal": {"number": 9, "name": "SIGKILL", "from": "output", "cause": "out-of-memory"},
        "cause": "out-of-memory",
    }  # fmt: skip
    port = FakePort([job("oom", suspend=False, done="Failed")], {"oom": result})
    Scheduler(port, _dev(), clock=lambda: 1000.0).tick()
    recent = port.published[-1]["recent"][0]
    assert recent["cause"] == "out-of-memory" and recent["signal"]["name"] == "SIGKILL"
    assert recent["log_tail"] == [f"line {n}" for n in range(50, 80)]
    assert "health" not in recent


def test_failed_runs_stay_seven_days_after_they_leave_recent() -> None:
    """0.68.0: a failed run that leaves the last 50 stays in ``failed`` for
    7 days (passed and cancelled runs do not), also across a restart."""
    from piceli.dev import scheduler as module

    now = [1_000_000.0]
    port = FakePort([])
    scheduler = Scheduler(port, _dev(), clock=lambda: now[0])
    at = module._iso(now[0])
    scheduler.record({"run": "bad", "state": "failed", "finished_at": at})
    scheduler.record({"run": "stop", "state": "cancelled", "finished_at": at})
    for n in range(module.MAX_RECENT):
        scheduler.record({"run": f"ok{n}", "state": "passed", "finished_at": at})
    assert [r["run"] for r in scheduler.failed] == ["bad"]
    scheduler.tick()
    assert [r["run"] for r in port.published[-1]["failed"]] == ["bad"]
    published = port.published[-1]

    class Restarted(FakePort):
        def status(self) -> dict[str, Any]:
            return published

    restarted = Scheduler(Restarted([]), _dev(), clock=lambda: now[0])
    restarted.tick()
    assert [r["run"] for r in restarted.failed] == ["bad"]
    now[0] += module.FAILED_SECONDS + 1
    scheduler.tick()
    assert "failed" not in port.published[-1]


def test_a_cancelled_run_is_recorded_as_cancelled() -> None:
    port = FakePort([job("q1")])
    finished: list[dict[str, Any]] = []
    scheduler = Scheduler(
        port, _dev(0 + 1), clock=lambda: 1000.0, on_finished=finished.append
    )
    port.items[0]["spec"]["suspend"] = True
    scheduler.tick()  # q1 starts (one slot)
    port.items.clear()  # deleted by piceli dev cancel
    scheduler.tick()
    assert finished[-1]["run"] == "q1" and finished[-1]["state"] == "cancelled"


def test_the_history_is_bounded() -> None:
    port = FakePort([])
    scheduler = Scheduler(port, _dev(), clock=lambda: 1000.0)
    for index in range(80):
        scheduler.record({"run": f"r{index}", "state": "passed"})
    scheduler.tick()
    assert len(port.published[-1]["recent"]) == 50
    assert port.published[-1]["recent"][0]["run"] == "r79"


def test_the_loop_idles_until_installed_and_rebuilds_after_a_failed_tick(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from piceli.dev.scheduler import loop

    calls: list[str] = []
    made = {"n": 0}

    class Flaky:
        def tick(self) -> None:
            calls.append("tick")
            if len(calls) == 1:
                raise OSError("token rotated")

    def scheduler_for() -> Any:
        made["n"] += 1
        return None if made["n"] == 1 else Flaky()

    ticks = {"n": 0}

    def stop() -> bool:
        ticks["n"] += 1
        return ticks["n"] > 6

    import piceli.dev.scheduler as module

    clock = {"now": 0.0}

    def monotonic() -> float:
        clock["now"] += 61  # every check is a minute apart
        return clock["now"]

    monkeypatch.setattr(module.time, "monotonic", monotonic)
    loop(scheduler_for, stop=stop, sleep=lambda _s: None)
    # Not installed at first; then a scheduler; its failed tick rebuilds it.
    assert made["n"] >= 3 and calls.count("tick") >= 2


def test_the_runs_git_credentials_follow_the_controllers(tmp_path: Any) -> None:
    from piceli.dev.scheduler import git_credentials_of

    secret = tmp_path / "git"
    secret.mkdir()
    (secret / "username").write_text("x-access-token\n")
    (secret / "password").write_text("token-1\n")
    read = git_credentials_of(
        secret,
        ["https://github.com/Org/Shop.git", "git@github.com:org/lib.git", "/local"],
    )
    assert read() == (
        "x-access-token",
        "token-1",
        ["https://github.com/org/lib", "https://github.com/org/shop"],
    )
    port = FakePort([])
    pushed: list[tuple[str, str, list[str]]] = []
    port.put_git_secret = lambda *args: pushed.append(args) or True  # type: ignore[attr-defined]
    clock = {"now": 1000.0}
    scheduler = Scheduler(
        port, _dev(), clock=lambda: clock["now"], git_credentials=read
    )
    scheduler.tick()
    scheduler.tick()  # within a minute: not read again
    (secret / "password").write_text("token-2\n")  # rotated
    clock["now"] += 61
    scheduler.tick()
    assert [args[1] for args in pushed] == ["token-1", "token-2"]
    assert git_credentials_of(None, [])() is None


def _noted(item: dict[str, Any], **notes: str) -> dict[str, Any]:
    item["metadata"]["annotations"] = notes
    return item


def test_a_queued_run_whose_client_left_is_removed() -> None:
    """0.54.0: no beat for 5 minutes, or past its queue timeout: abandoned."""
    from piceli.dev.scheduler import _seconds

    now = _seconds("2026-10-08T08:00:00Z")
    assert now is not None
    port = FakePort([
        job("running", suspend=False),
        _noted(job("silent", created="2026-10-08T07:50:00Z"),
               **{"piceli.io/dev-client-at": "2026-10-08T07:54:00Z"}),
        _noted(job("waiting", created="2026-10-08T07:50:00Z"),
               **{"piceli.io/dev-client-at": "2026-10-08T07:59:40Z",
                  "piceli.io/dev-queue-timeout": "3600"}),
        _noted(job("patient", created="2026-10-08T07:00:00Z"),
               **{"piceli.io/dev-client-at": "2026-10-08T07:59:50Z",
                  "piceli.io/dev-queue-timeout": "1200"}),
        job("old-client", created="2026-10-08T05:00:00Z"),
        job("young-old-client", created="2026-10-08T07:00:00Z"),
    ])  # fmt: skip
    finished: list[dict[str, Any]] = []
    Scheduler(port, _dev(1), clock=lambda: now, on_finished=finished.append).tick()
    gone = {"piceli-dev-silent", "piceli-dev-patient", "piceli-dev-old-client"}
    assert set(port.deleted) == gone
    assert {f["run"]: f["reason"] for f in finished} == {
        "silent": "dev-run-abandoned",
        "patient": "dev-run-abandoned",
        "old-client": "dev-run-abandoned",
    }
    queued = [q["run"] for q in port.published[-1]["queued"]]
    assert queued == ["young-old-client", "waiting"]


def test_each_queued_run_says_why_it_waits() -> None:
    port = FakePort([
        job("running", suspend=False),
        job("q1", created="2026-10-08T07:00:01Z"),
    ])  # fmt: skip
    scheduler = Scheduler(port, _dev(1), clock=lambda: 1000.0)
    scheduler.tick()
    assert port.published[-1]["queued"][0]["waiting_for"] == "all 1 slot(s) busy"
    scheduler.node_pressure = {"node": "n"}
    scheduler._slots = (1000.0, 1)  # keep the pressure (no node read)
    port.items[0]["status"]["conditions"] = [{"type": "Complete", "status": "True"}]
    scheduler.tick()
    status = port.published[-1]
    assert status["held"]["cause"] == "node-disk-pressure"
    assert "disk pressure" in status["queued"][0]["waiting_for"]
    assert port.unsuspended == []


def test_a_restarted_scheduler_keeps_the_last_cache_and_recent_runs() -> None:
    class Restarted(FakePort):
        def status(self) -> dict[str, Any]:
            return {
                "cache": {"used_bytes": 7, "max_bytes": 10, "fs_low": True},
                "recent": [{"run": "r2"}, {"run": "r1"}],
            }

    port = Restarted([])
    Scheduler(port, _dev(1), clock=lambda: 1000.0).tick()
    status = port.published[-1]
    assert status["cache"]["used_bytes"] == 7 and status["cache"]["fs_low"] is True
    assert [r["run"] for r in status["recent"]] == ["r2", "r1"]


def test_a_running_round_run_holds_back_agent_and_normal_runs() -> None:
    """0.101.0: a normal run waits while a round run runs, says why, and
    starts once the round run ends; another round run still starts."""
    from piceli.dev.scheduler import ROUND_WAIT

    port = FakePort([
        job("round-1", requester="coordinator", priority="round", suspend=False),
        job("n1", requester="b", priority="normal", created="2026-10-08T07:00:01Z"),
        job("a1", requester="c", created="2026-10-08T07:00:02Z"),
    ])  # fmt: skip
    scheduler = Scheduler(port, _dev(3), clock=lambda: 1000.0)
    scheduler.tick()
    assert port.unsuspended == []
    queued = {q["run"]: q["waiting_for"] for q in port.published[-1]["queued"]}
    assert queued == {"a1": ROUND_WAIT, "n1": ROUND_WAIT}
    # A second round run shares the slots with the first.
    port.items.append(
        job("round-2", requester="coordinator", priority="round",
            created="2026-10-08T07:00:03Z")
    )  # fmt: skip
    scheduler.tick()
    assert port.unsuspended == ["round-2"]
    for item in port.items[:1] + port.items[3:]:
        item["status"]["conditions"] = [{"type": "Complete", "status": "True"}]
    scheduler.tick()
    assert port.unsuspended == ["round-2", "a1", "n1"]
    assert port.published[-1]["queued"] == []


def test_a_round_run_started_in_a_tick_holds_back_the_rest_of_it() -> None:
    from piceli.dev.scheduler import admit

    queued = [
        job("a1", created="2026-10-08T07:00:01Z"),
        job("r1", priority="round", created="2026-10-08T07:00:02Z"),
        job("r2", priority="round", created="2026-10-08T07:00:03Z"),
    ]
    picked = admit(order(queued, []), [], 3)
    assert [j["metadata"]["labels"]["piceli.io/dev-run"] for j in picked] == [
        "r1",
        "r2",
    ]
    # Without a round run nothing is held back.
    plain = admit(order(queued[:1], []), [], 3)
    assert [j["metadata"]["labels"]["piceli.io/dev-run"] for j in plain] == ["a1"]


def test_a_running_run_whose_client_is_gone_is_ended() -> None:
    """0.101.0: a client that beats while its run runs, then stops for
    150 s: the run's Job is deleted and recorded as cancelled. A Job from an
    older client (no beats while running) is left alone."""
    from piceli.dev.scheduler import _seconds

    now = _seconds("2026-10-08T08:00:00Z")
    assert now is not None
    beats = {"piceli.io/dev-client-beats": "running"}
    port = FakePort([
        _noted(job("gone", suspend=False),
               **{"piceli.io/dev-client-at": "2026-10-08T07:57:00Z", **beats}),
        _noted(job("here", suspend=False),
               **{"piceli.io/dev-client-at": "2026-10-08T07:59:40Z", **beats}),
        _noted(job("older-client", suspend=False),
               **{"piceli.io/dev-client-at": "2026-10-08T07:00:00Z"}),
    ])  # fmt: skip
    finished: list[dict[str, Any]] = []
    Scheduler(port, _dev(3), clock=lambda: now, on_finished=finished.append).tick()
    assert port.deleted == ["piceli-dev-gone"]
    assert [(f["run"], f["state"], f["reason"]) for f in finished] == [
        ("gone", "cancelled", "dev-run-client-gone")
    ]
    running = [r["run"] for r in port.published[-1]["running"]]
    assert running == ["here", "older-client"]


def test_a_held_build_host_admits_no_run_and_says_who_holds_it() -> None:
    """0.103.0: a build host's hold (piceli dev hold) starts nothing, round
    runs included; running runs are not touched."""
    from piceli.dev.scheduler import admit, waiting_for

    queued = [
        job("r1", priority="round", created="2026-10-08T07:00:01Z"),
        job("a1", created="2026-10-08T07:00:02Z"),
    ]
    held = {"cause": "dev-host-held", "message": "held by agent-1 until T: bench"}
    assert admit(order(queued, []), [], 3, held=held) == []
    assert waiting_for(held, 3, 0, priority="round") == held["message"]
    assert len(admit(order(queued, []), [], 3, held=None)) == 1  # the round run


# ------------------------------------------------------------------ 0.103.0


def test_a_started_run_gets_a_queue_history_record() -> None:
    from datetime import UTC, datetime

    port = FakePort([job("q1", requester="b", created="2026-10-08T07:00:01Z")])
    now = datetime(2026, 10, 8, 7, 1, 1, tzinfo=UTC).timestamp()
    Scheduler(port, _dev(1), clock=lambda: now).tick()
    assert port.published[-1]["queue_history"] == [
        {
            "run": "q1",
            "host": "n",
            "requester": "b",
            "priority": "agent",
            "profile": "rust",
            "queued_at": "2026-10-08T07:00:01Z",
            "started_at": "2026-10-08T07:01:01Z",
            "queue_wait_seconds": 60.0,
        }
    ]
    # No run started yet: the status is as before.
    idle = FakePort([])
    Scheduler(idle, _dev(1), clock=lambda: now).tick()
    assert "queue_history" not in idle.published[-1]


def test_the_queue_history_is_bounded() -> None:
    from piceli.dev.scheduler import MAX_QUEUE_HISTORY

    assert MAX_QUEUE_HISTORY == 500
    port = FakePort([])
    scheduler = Scheduler(port, _dev(), clock=lambda: 1000.0)
    for index in range(MAX_QUEUE_HISTORY + 10):
        scheduler._record_start(job(f"r{index}"), 1000.0)
    scheduler.tick()
    kept = port.published[-1]["queue_history"]
    assert len(kept) == MAX_QUEUE_HISTORY
    assert kept[0]["run"] == f"r{MAX_QUEUE_HISTORY + 9}" and kept[-1]["run"] == "r10"


def test_a_restarted_scheduler_keeps_its_queue_history() -> None:
    class Restarted(FakePort):
        def status(self) -> dict[str, Any]:
            return {"queue_history": [{"run": "r2"}, {"run": "r1"}, "junk"]}

    from datetime import UTC, datetime

    port = Restarted([job("r3", created="2026-10-08T07:00:01Z")])
    now = datetime(2026, 10, 8, 7, 1, 1, tzinfo=UTC).timestamp()
    Scheduler(port, _dev(1), clock=lambda: now).tick()
    assert [r["run"] for r in port.published[-1]["queue_history"]] == [
        "r3",
        "r2",
        "r1",
    ]
