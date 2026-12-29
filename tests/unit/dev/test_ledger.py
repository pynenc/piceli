"""0.145.0: one ledger of a machine's cores and memory for every job on it:
the shadow queue, the use expected of a command, and each kind of job's entry
(a run, a hold, ``piceli dev exec``), with the real program."""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

from piceli.dev import command, ledger, ledger_agent, measure
from piceli.dev.client import RunRequest, _beat, run
from piceli.dev.hosts import NativePort, hold_record, host_queue
from piceli.dev.model import BuildHost, DevBuilds, DevProfile
from piceli.dev.pack import SourceRequest
from piceli.dev.scheduler import Scheduler
from piceli.infra import Cluster, Node
from piceli.k8s.cli import app
from tests.unit.dev.test_dev_telemetry import (
    IMAGE,
    Collector,
    _dev,
    _joined,
    collector,
    native,
)
from tests.unit.dev.test_pack import repo
from tests.unit.dev.test_scheduler import FakePort, job
from tests.unit.dev.test_scheduler import _dev as cluster_dev

__all__ = ["collector"]  # the fixture

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="POSIX shell")

GIB = 2.0**30
ROOM = {"cores": 16.0, "memory_bytes": 64 * GIB}


def _job(
    name: str,
    came: float,
    ended: float | None,
    cores: float,
    gib: float = 1,
    **more: Any,
) -> dict[str, Any]:
    return {
        "id": name, "kind": "run", "class": "agent", "requester": "ann",
        "arrived": came, "ended": ended,
        "expected": {"cores": cores, "memory_bytes": gib * GIB, "source": "learned"},
        **more,
    }  # fmt: skip


def _turns(*jobs: dict[str, Any]) -> dict[str, tuple[Any, list[str]]]:
    return {
        name: (item["start"], [i["id"] for i in item["behind"]])
        for name, item in ledger_agent.replay(list(jobs), ROOM).items()
    }


# ---------------------------------------------------------- the shadow queue
def test_jobs_that_fit_together_start_at_once() -> None:
    found = _turns(_job("a", 0, 100, 8), _job("b", 10, 50, 8))
    assert found == {"a": (0, []), "b": (10, [])}


def test_a_job_waits_until_enough_of_those_before_it_ended() -> None:
    found = _turns(
        _job("a", 0, 100, 8), _job("b", 0, 60, 8), _job("c", 10, 40, 8),
        # c starts 50 s later in the shadow, so it still runs at 90.
        _job("d", 20, 30, 8),
    )  # fmt: skip
    assert found["c"] == (60, ["b"])
    assert found["d"] == (90, ["b", "c"])


def test_memory_alone_can_make_it_wait() -> None:
    assert _turns(_job("a", 0, 30, 1, 60), _job("b", 5, 9, 1, 8))["b"] == (30, ["a"])


def test_nobody_overtakes_and_a_job_over_the_machine_has_it_alone() -> None:
    found = _turns(_job("a", 0, 50, 10), _job("big", 1, 11, 40), _job("small", 2, 3, 1))
    assert found["big"] == (50, ["a"])
    assert found["small"] == (60, ["a", "big"])


def test_a_hold_takes_the_whole_machine() -> None:
    held = _job("h", 5, 25, 0, **{"class": "hold"})
    found = _turns(_job("a", 0, 20, 1), held, _job("b", 6, 8, 1))
    assert found["h"] == (20, ["a"]) and found["b"] == (40, ["a", "h"])


def test_behind_a_job_that_still_runs_the_wait_is_open() -> None:
    jobs = [_job("a", 0, None, 16), _job("b", 10, None, 4), _job("c", 20, 30, 1)]
    found = _turns(*jobs)
    assert found["b"] == (None, ["a"]) and found["c"] == (None, ["a", "b"])
    facts = ledger_agent.facts_of(jobs[1], jobs, ROOM, 70.0)
    assert facts["wait"] == {"seconds": 60.0, "open": True, "for": ["a run agent ann"]}


def test_a_short_job_behind_a_long_one_says_how_long_it_may_have_been() -> None:
    past = [
        _job(f"p{n}", -9000 + n, -9000 + n + lasted, 0, key="landing", state=state)
        for n, (lasted, state) in enumerate(
            ((2400, "passed"), (2000, "failed"), (2600, "passed"), (5, "cancelled"))
        )
    ]
    ahead = _job("a", 0, None, 16, key="landing")
    short = _job("b", 100, 160, 4)
    wait = ledger_agent.facts_of(short, [*past, ahead, short], ROOM, 160.0)["wait"]
    assert (wait["seconds"], wait["open"]) == (60.0, True)
    assert wait["estimate_seconds"] == 2300.0  # the middle one, less 100 s
    # It already lasts longer than it ever did: it cannot have ended before now.
    late = ledger_agent.facts_of(short, [*past, ahead, short], ROOM, 9000.0)["wait"]
    assert late["estimate_seconds"] == 8900.0
    # A command never seen before: no estimate, but for a hold's end.
    ahead["key"] = "new"
    alone = ledger_agent.facts_of(short, [*past, ahead, short], ROOM, 160.0)["wait"]
    assert "estimate_seconds" not in alone
    held = _job("h", 0, None, 0, until=600.0, **{"class": "hold"})
    behind = ledger_agent.facts_of(short, [held, short], ROOM, 160.0)["wait"]
    assert behind["estimate_seconds"] == 500.0


def test_what_was_committed_and_for_how_long_it_was_too_much() -> None:
    jobs = [
        _job("a", 0, 100, 10), _job("gone", 0, 5, 10),
        _job("h", 0, 100, 0, **{"class": "hold"}),
        _job("mine", 10, 80, 4), _job("later", 50, 60, 6),
    ]  # fmt: skip
    facts = ledger_agent.facts_of(jobs[3], jobs, ROOM, 100.0)
    before = facts["committed"]
    assert (before["jobs"], before["cores"], before["held"]) == (1, 10.0, True)
    assert facts["peak"]["cores"] == 20.0 and facts["over_seconds"] == 10.0


# ------------------------------------------------------- what to expect
def test_the_highest_of_the_last_runs_is_expected_until_then_the_declared() -> None:
    mine = {"key": "k", "declared": {"cores": 4, "memory_bytes": GIB}}
    assert ledger_agent.expected(mine, [])["source"] == "declared"
    assert ledger_agent.expected({"key": "k"}, []) == {"source": "none", "runs": 0}

    def past(cores: float, state: str = "passed", key: str = "k") -> dict[str, Any]:
        return {"key": key, "state": state, "measured": {
            "average_cores": 1, "peak_cores": cores, "peak_bytes": 9 * GIB,
            "anon_peak_bytes": 2 * GIB}}  # fmt: skip

    runs = [past(15), *(past(n) for n in (3, 7, 5, 2, 4)), past(12, "cancelled"),
            past(13, "gone"), past(14, key="other")]  # fmt: skip
    found = ledger_agent.expected(mine, runs)
    # 15 is older than the last five; a run cut short says nothing.
    assert found == {
        "cores": 7, "memory_bytes": 2 * GIB, "source": "learned", "runs": 5,
    }  # fmt: skip
    # Only the cores were measured: the declared memory still counts.
    half = ledger_agent.expected(mine, [{"key": "k", "measured": {"average_cores": 2}}])
    assert half["cores"] == 2 and half["memory_bytes"] == GIB


# ------------------------------------------------------- the real program
def _home(directory: Path) -> ledger.Home:
    return ledger.Home(
        "mini", (sys.executable, "-I", "-c", ledger.agent_source(), str(directory))
    )


def _until(true: Any, what: str, seconds: float = 20.0) -> None:
    deadline = time.monotonic() + seconds
    while not true():
        assert time.monotonic() < deadline, what
        time.sleep(0.02)


def _enter(home: ledger.Home, name: str, said: list[str], **more: Any) -> Any:
    entry = ledger.LedgerJob(
        home, {"id": name, "kind": "run", "class": "agent", "requester": "ann", **more},
        said.append,
    ).enter()  # fmt: skip
    _until(lambda: entry.facts or said, "the ledger did not answer")
    return entry


def _ended(directory: Path) -> dict[str, dict[str, Any]]:
    lines = (directory / "jobs.jsonl").read_text().splitlines()
    return {item["id"]: item for item in map(json.loads, lines)}


def test_two_jobs_know_of_each_other_and_the_next_run_knows_the_use(
    tmp_path: Path,
) -> None:
    home, said = _home(tmp_path), list[str]()
    cores = os.cpu_count() or 1
    first = _enter(home, "a", said, key="k", declared={"cores": cores})
    second = _enter(home, "b", said, declared={"cores": 1})
    assert second.facts["committed"]["by"] == ["a run agent ann"]
    assert second.facts["wait"]["open"] is True
    seen = ledger.view(home)
    assert seen["up"] and [i["id"] for i in seen["jobs"]] == ["a", "b"]
    assert [i["would_wait"] for i in seen["jobs"]] == [False, True]
    assert seen["free"]["cores"] == 0.0
    text = "\n".join(ledger.view_lines(seen))
    assert "holds nobody back" in text and "would still be waiting" in text
    time.sleep(0.2)
    facts = first.leave({"peak_cores": 0.5, "anon_peak_bytes": GIB}, "passed")
    assert facts["measured"]["peak_cores"] == 0.5 and facts["wait"]["seconds"] == 0
    facts = second.leave({}, "passed")
    assert facts["wait"]["open"] is False and facts["wait"]["seconds"] >= 0.2
    assert facts["wait"]["for"] == ["a run agent ann"]
    third = _enter(home, "c", said, key="k", declared={"cores": cores})
    assert third.facts["expected"]["cores"] == 0.5
    assert third.facts["expected"]["source"] == "learned"
    third.leave()
    assert third.leave() == third.facts  # once
    assert said == [] and not list((tmp_path / "live").iterdir())


def test_a_job_whose_client_died_leaves(tmp_path: Path) -> None:
    code = (
        "import json,sys,time\nfrom piceli.dev import ledger\n"
        "home=ledger.Home('mini',tuple(json.loads(sys.argv[1])))\n"
        "job=ledger.LedgerJob(home,{'id':'a','kind':'run'}).enter()\n"
        "while not job.facts: time.sleep(.02)\n"
        "print('in',flush=True); time.sleep(60)\n"
    )
    home = _home(tmp_path)
    client = subprocess.Popen(
        [sys.executable, "-c", code, json.dumps(home.prefix)], stdout=subprocess.PIPE
    )
    assert client.stdout is not None and client.stdout.readline() == b"in\n"
    assert (tmp_path / "live" / "a.json").exists()
    client.kill()
    client.communicate()
    _until(lambda: not list((tmp_path / "live").iterdir()), "it is still there")
    assert _ended(tmp_path)["a"]["state"] == "gone"


def test_an_end_that_was_written_is_not_written_again(tmp_path: Path) -> None:
    home = _home(tmp_path)
    entry = _enter(home, "a", [])
    left = (tmp_path / "live" / "a.json").read_text()
    entry.leave({"average_cores": 2.0}, "passed")
    _until(lambda: not list((tmp_path / "live").iterdir()), "it is still there")
    # As if its program was killed between the two writes of its end.
    (tmp_path / "live" / "a.json").write_text(left)
    assert ledger.view(home)["jobs"] == []
    assert not list((tmp_path / "live").iterdir())
    assert _ended(tmp_path)["a"]["state"] == "passed"


def test_a_job_whose_program_was_killed_is_ended_by_the_next(tmp_path: Path) -> None:
    home, said = _home(tmp_path), list[str]()
    entry = _enter(home, "a", said)
    entry._process.kill()
    _until(lambda: bool(said), "nothing said")
    assert "does not have this job" in said[0] and "nothing else" in said[0]
    (tmp_path / "live" / "damaged.json").write_text("{")
    with (tmp_path / "jobs.jsonl").open("a") as stream:
        stream.write('not json\n{"id": 7}\n')
    assert ledger.view(home)["jobs"] == []
    found = _ended(tmp_path)
    assert found["a"]["state"] == "gone" and found["a"]["ended"] <= time.time()
    assert not list((tmp_path / "live").iterdir())


def test_a_ledger_that_cannot_be_reached_costs_one_line(tmp_path: Path) -> None:
    said: list[str] = []
    home = ledger.Home("mini", (str(tmp_path / "missing"),))
    entry = ledger.LedgerJob(home, {"id": "a"}, said.append).enter()
    _until(lambda: bool(said), "nothing said")
    assert entry.leave() == {} and len(said) == 1
    assert ledger.view(home)["up"] is False
    assert ledger.LedgerJob(None, {"id": "a"}).enter().leave() == {}


def test_a_ledger_that_hangs_holds_a_job_for_a_moment_only() -> None:
    home = ledger.Home("mini", (sys.executable, "-c", "import time; time.sleep(30)"))
    entry = ledger.LedgerJob(home, {"id": "a"}).enter()
    _until(lambda: entry._process is not None, "it did not start")
    began = time.monotonic()
    assert entry.leave(timeout=0.3) == {}
    assert time.monotonic() - began < 3
    assert entry._process is not None
    entry._process.kill()
    entry._process.wait()


def test_where_the_ledger_of_a_machine_is(tmp_path: Path) -> None:
    linux = BuildHost.docker("linux", machine="web-1", context="ssh://ci@web-1")
    node = BuildHost.cluster("pi", node="web-1", machine="web-1")
    alone = BuildHost.cluster("other", node="web-2")
    mac = BuildHost.native("mac", state_dir=str(tmp_path))
    dev = DevBuilds(
        node="web-1", image=IMAGE, hosts=[linux, node, mac],
        profiles=[DevProfile("sh", tools=["sh"], toolchain=None)],
    )  # fmt: skip
    beside = ledger.home_of(node, dev)
    assert beside is not None and beside == ledger.home_of(linux, dev)
    text = " ".join(beside.prefix)
    assert "ssh://ci@web-1" in text and f"{ledger.VOLUME}:/ledger" in text
    assert "--cap-drop ALL" in text and "--network none" in text
    assert ledger.home_of(alone, dev) is None  # no docker host on its machine
    own = ledger.home_of(mac, dev)
    assert own is not None and own.prefix[-1] == str(tmp_path / "ledger")
    assert [home.name for home in ledger.homes(dev)] == ["linux", "mac"]
    assert "other@sha256" in " ".join(
        ledger._docker_home(linux, "other@sha256:1").prefix
    )
    assert len(ledger.agent_source()) < 100_000  # one argument


def test_a_look_never_pulls_the_image(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """0.147.0: each ``piceli dev status`` began a pull of gigabytes and gave
    up on it, and said only that nothing answered."""
    engine = tmp_path / "docker"
    engine.write_text(
        '#!/bin/sh\ncase "$*" in *"--pull never"*) ;; *) exec sleep 30 ;; esac\n'
        'echo "docker: Error response from daemon: No such image: x:1." >&2\n'
        "echo \"See 'docker run --help'.\" >&2\nexit 125\n"
    )
    engine.chmod(0o755)
    monkeypatch.setenv("PATH", f"{tmp_path}:{os.environ['PATH']}")
    home = ledger._docker_home(BuildHost.docker("linux"), IMAGE)
    assert "--pull missing" in " ".join(home.prefix)  # a job does pull it
    seen = ledger.view(home)
    assert seen["up"] is False and "not on this engine yet" in seen["detail"]


# --------------------------------------------------------- facts from outside
def test_only_the_valid_part_of_facts_is_kept() -> None:
    assert ledger.clean("x") == {} and ledger.clean({"wait": 1}) == {}
    found = ledger.clean(
        {
            "id": "a" * 500, "class": "king", "secret": "x",
            "expected": {"cores": "9", "memory_bytes": -1, "source": "made up"},
            "capacity": {"cores": float("nan")},
            "committed": {"cores": 0, "by": ["b" * 900, 7] * 40, "jobs": 2},
            "wait": {"seconds": 3.5, "open": "yes", "for": "all", "estimate_seconds": "x"},
        }
    )  # fmt: skip
    assert len(found["id"]) == 128 and "class" not in found and "secret" not in found
    assert found["expected"] == {} and found["capacity"] == {}
    assert len(found["committed"]["by"]) <= 10
    assert max(map(len, found["committed"]["by"])) <= 260
    assert found["wait"] == {"seconds": 3.5, "open": False, "for": []}
    named = ledger.ledger_attributes(found, {"average_cores": 2})
    assert named["piceli.ledger.measured.cores"] == 2.0
    assert named["piceli.ledger.committed.cores"] == 0.0
    assert named["piceli.ledger.wait.open"] is False
    assert ledger.ledger_attributes(None) == {}


# ---------------------------------------------------------------- a run
def _quiet(tmp_path: Path) -> BuildHost:
    return BuildHost.native("laptop", state_dir=str(tmp_path / "state"))


def _go(tmp_path: Path, host: BuildHost, script: str) -> Any:
    source, dev = repo(tmp_path / "shop", {"t.sh": script}), _dev(host)
    return run(
        NativePort(host, dev, poll=0.05), dev,
        RunRequest(SourceRequest("shop", source, None), ["sh", "t.sh"],
                   requester="agent-1", priority="round"),
        host=host, ledger=ledger.home_of(host, dev),
    )  # fmt: skip


def test_a_run_has_its_entry_and_its_span_says_so(
    tmp_path: Path, collector: Collector
) -> None:
    host = native(tmp_path, collector.url)
    result = _go(tmp_path, host, "sleep 1\nexit 0\n")
    assert result["state"] == "passed"
    facts = result["ledger"]
    assert facts["class"] == "round" and facts["key"].startswith("shop-sh/")
    assert facts["expected"]["source"] == "declared"
    kept = _ended(tmp_path / "state" / "ledger")[result["run"]]
    assert kept["state"] == "passed" and kept["host"] == "laptop"
    root = next(s for s in collector.spans() if s["name"].startswith("DEV "))
    found = root["attributes"]
    assert found["piceli.ledger.id"] == result["run"]
    assert found["piceli.ledger.wait.seconds"] == 0
    assert found["piceli.ledger.expected.cores"] == 4
    assert found["piceli.ledger.capacity.cores"] >= 1


def test_a_nix_run_never_teaches_what_its_client_used(tmp_path: Path) -> None:
    """The host's daemon does the work: the run itself uses nearly nothing."""
    host = _quiet(tmp_path)
    source = repo(tmp_path / "shop", {"t.sh": "sleep 1\n"})
    dev = DevBuilds(
        node=None, image=IMAGE, hosts=[host],
        profiles=[DevProfile("sh", tools=["sh"], toolchain=None, nix=True, cpu="6")],
    )  # fmt: skip
    request = RunRequest(SourceRequest("shop", source, None), ["sh", "t.sh"])
    for _ in range(2):
        result = run(
            NativePort(host, dev, poll=0.05), dev, request, host=host,
            ledger=ledger.home_of(host, dev),
        )  # fmt: skip
        assert result["state"] == "passed", result
        expected = result["ledger"]["expected"]
        assert (expected["source"], expected["cores"]) == ("declared", 6.0)
        assert "measured" not in result["ledger"]


def test_a_run_whose_ledger_is_broken_is_the_same_run(tmp_path: Path) -> None:
    (tmp_path / "state").mkdir()
    (tmp_path / "state" / "ledger").write_text("a file, not a directory")
    result = _go(tmp_path, _quiet(tmp_path), "sleep 1\nexit 3\n")
    assert result["state"] == "failed" and result["exit_code"] == 3
    assert "ledger" not in result


def test_a_cluster_run_tells_the_scheduler_what_the_ledger_says() -> None:
    facts = {
        "id": "r1", "kind": "run", "class": "agent", "expected": {"cores": 4},
        "capacity": ROOM, "committed": {"jobs": 0, "cores": 0, "by": []},
        "peak": {"cores": 4}, "wait": {"seconds": 90.0, "open": True, "for": ["b"]},
    }  # fmt: skip
    beats: list[dict[str, str]] = []

    class Port:
        def heartbeat(self, run: str, notes: Any = None) -> None:
            beats.append(notes or {})

    entry = ledger.LedgerJob(None, {"id": "r1"})
    _beat(Port(), "r1", [])
    _beat(Port(), "r1", [entry])
    entry.facts = facts
    _beat(Port(), "r1", [entry])
    assert beats[:2] == [{}, {}]
    port = FakePort(
        [job("r1"), job("r2")],
        {
            name: {"state": "passed", "cpu": {"peak_cores": 3.5}}
            for name in ("r1", "r2")
        },
    )
    port.items[0]["metadata"].setdefault("annotations", {}).update(beats[2])
    port.items[1]["metadata"].setdefault("annotations", {}).update(
        {"piceli.io/dev-ledger-facts": "{" * 50}
    )
    told: list[dict[str, Any]] = []
    scheduler = Scheduler(
        port, cluster_dev(2), clock=lambda: 1000.0, on_finished=told.append
    )
    scheduler.tick()
    for item in port.items:
        item["status"]["conditions"] = [{"type": "Complete", "status": "True"}]
    status = scheduler.tick()
    by_run = {item["run"]: item for item in told}
    assert by_run["r1"]["ledger"]["wait"]["seconds"] == 90.0
    assert by_run["r1"]["cpu"] == {"peak_cores": 3.5}
    assert "ledger" not in by_run["r2"] and "ledger" not in status["recent"][0]
    assert not scheduler._ledger


# --------------------------------------------------------------- the commands
@pytest.fixture
def laptop(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> BuildHost:
    return _declared(tmp_path, monkeypatch)


def _declared(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *urls: str) -> BuildHost:
    import piceli.k8s.cli.dev as dev_cli

    host = native(tmp_path, *urls) if urls else _quiet(tmp_path)
    cluster = Cluster(
        "c", api="https://10.255.0.1:6443", credentials="c",
        nodes=[Node("pi00", arch="arm64", roles=["workloads"])], dev=_dev(host),
    )  # fmt: skip
    monkeypatch.setattr(dev_cli, "load_cluster", lambda ref: cluster)
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("PICELI_DEV_REQUESTER", "agent-1")
    monkeypatch.delenv("TRACEPARENT", raising=False)
    return host


def _invoke(name: str, *args: str) -> Any:
    return CliRunner().invoke(
        app, ["dev", name, "--cluster", "infra.py:c", "--host", "laptop", *args]
    )


def test_a_hold_is_in_the_ledger_until_its_command_ends(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, collector: Collector
) -> None:
    host = _declared(tmp_path, monkeypatch, collector.url)
    seen = tmp_path / "seen"
    script = f"sleep 1; cat {tmp_path}/state/ledger/live/*.json > {seen}"
    result = _invoke(
        "hold", "--for", "10m", "--reason", "timing", "--", "sh", "-c", script
    )
    assert result.exit_code == 0, result.stderr
    assert json.loads(seen.read_text())["class"] == "hold"
    _until(lambda: collector.spans() and len(collector.spans()) == 2, "no span")
    root = next(s for s in collector.spans() if s["name"] == "HOLD laptop")
    assert root["attributes"]["piceli.ledger.class"] == "hold"
    assert root["attributes"]["piceli.ledger.expected.source"] == "whole-machine"
    (ended,) = _ended(tmp_path / "state" / "ledger").values()
    assert ended["state"] == "released"
    assert host.name == ended["host"]


def test_a_hold_stays_in_the_ledger_after_its_command_and_expires(
    laptop: BuildHost, tmp_path: Path
) -> None:
    assert _invoke("hold", "--for", "10m", "--reason", "timing").exit_code == 0
    home = ledger.home_of(laptop, _dev(laptop))
    assert home is not None
    (held,) = ledger.view(home)["jobs"]
    assert held["kind"] == "hold" and ledger.view(home)["free"]["cores"] == 0
    assert _invoke("hold", "--release").exit_code == 0
    assert ledger.view(home)["jobs"] == []
    old = hold_record("laptop", "old", "me", 60, now=time.time() - 120)
    ledger.enter_hold(home, old).wait(20)
    assert ledger.view(home)["jobs"] == []
    states = {i["state"] for i in _ended(tmp_path / "state" / "ledger").values()}
    assert states == {"released", "expired"}


def test_a_hold_that_no_command_released_has_no_facts(
    tmp_path: Path, collector: Collector
) -> None:
    host = native(tmp_path, collector.url)
    queue = host_queue(host)
    record = hold_record("laptop", "x", "me", 600)
    assert queue.take_hold(record) and queue.release_hold(only=record)
    _joined(queue)
    (root,) = collector.spans()
    assert not [k for k in root["attributes"] if k.startswith("piceli.ledger.")]


def test_exec_runs_the_command_and_keeps_its_exit_code(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, collector: Collector
) -> None:
    _declared(tmp_path, monkeypatch, collector.url)
    busy = "import time; end=time.time()+1.5\nwhile time.time()<end: pass\nraise SystemExit(7)"
    result = _invoke(
        "exec", "--class", "round", "--cores", "2", "--memory", "1Gi", "--json",
        "--name", "site", "--", sys.executable, "-c", busy,
    )  # fmt: skip
    assert result.exit_code == 7, result.stderr
    body = json.loads(result.stdout)
    assert (body["schema"], body["exit_code"]) == ("piceli.dev-exec.v1", 7)
    assert 0.2 < body["measured"]["average_cores"] < 3
    assert body["ledger"]["key"] == "exec/site"
    assert body["ledger"]["expected"] == {
        "cores": 2.0, "memory_bytes": GIB, "runs": 0, "source": "declared",
    }  # fmt: skip
    (span,) = collector.spans()
    found = span["attributes"]
    assert span["name"] == "EXEC site"
    assert found["cicd.pipeline.result"] == "failure"
    assert found["piceli.dev.exit_code"] == 7
    assert found["piceli.ledger.measured.cores"] == pytest.approx(
        body["measured"].get("peak_cores", body["measured"]["average_cores"])
    )
    assert "SystemExit" not in json.dumps(found)  # never the command's words
    # The next one of that name is expected to use what this one did.
    again = _invoke("exec", "--json", "--name", "site", "--", "sleep", "1")
    assert json.loads(again.stdout)["ledger"]["expected"]["source"] == "learned"


def test_exec_refuses_before_it_runs_and_says_what_did_not_start(
    laptop: BuildHost, tmp_path: Path
) -> None:
    ran = tmp_path / "ran"
    for option in (
        ["--class", "hold"], ["--cores", "many"], ["--memory", "0"],
        ["--measure-unit", "../x"],
    ):  # fmt: skip
        result = _invoke("exec", *option, "--", "touch", str(ran))
        assert result.exit_code == 2, option
        assert json.loads(result.stdout)["reason"] == "dev-exec-invalid"
    assert not ran.exists()
    missing = _invoke("exec", "--", str(tmp_path / "none"))
    assert missing.exit_code == 127 and "did not start" in missing.stderr


def test_a_signal_ends_the_command_too(tmp_path: Path) -> None:
    code = (
        "import sys\nfrom piceli.dev.command import run_command\n"
        "from piceli.dev.model import BuildHost, DevBuilds, DevProfile\n"
        f"host=BuildHost.native('laptop',state_dir={str(tmp_path / 'state')!r})\n"
        f"dev=DevBuilds(node=None,image={IMAGE!r},hosts=[host],"
        "profiles=[DevProfile('sh',tools=['sh'],toolchain=None)])\n"
        "r=run_command(host,dev,['sh','-c','trap \"exit 9\" TERM; echo up; "
        "while :; do sleep .1; done'],class_='agent',name=None,cores=None,"
        "memory=None,unit=None,requester='a',traceparent=None,"
        "say=lambda l: print(l,file=sys.stderr))\n"
        "print(r['exit_code'],r['interrupted'],flush=True)\n"
    )
    process = subprocess.Popen([sys.executable, "-c", code], stdout=subprocess.PIPE)
    assert process.stdout is not None and process.stdout.readline() == b"up\n"
    live = tmp_path / "state" / "ledger" / "live"
    _until(lambda: live.is_dir() and list(live.glob("exec-*")), "no entry")
    process.send_signal(signal.SIGTERM)
    assert process.communicate(timeout=30)[0] == b"9 True\n"
    (ended,) = _ended(tmp_path / "state" / "ledger").values()
    assert ended["state"] == "cancelled"


def test_whether_a_command_runs_on_its_hosts_machine(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("PICELI_MACHINE", "web-1")
    assert command.on_machine(BuildHost.native("mac"))
    assert command.on_machine(BuildHost.docker("a", machine="web-1"))
    assert not command.on_machine(BuildHost.docker("a", machine="web-2"))
    assert command.on_machine(BuildHost.docker("a"))
    assert not command.on_machine(BuildHost.docker("a", context="ssh://ci@web-2"))
    assert command._together({"average_cores": 1.5}, {"average_cores": 2}) == {
        "average_cores": 3.5
    }


# ------------------------------------------------------------------ measuring
def test_the_busiest_minute_is_the_peak() -> None:
    now, spent = [0.0], [0.0]
    watch = measure.CpuWatch(read=lambda: spent[0], clock=lambda: now[0], every=99)
    watch.start()
    for cores, seconds in ((1, 120), (8, 60), (2, 60)):
        for _ in range(seconds // 5):
            now[0] += 5
            spent[0] += cores * 5
            watch.sample()
    assert watch.stop() == {"average_cores": 3.0, "peak_cores": 8.0}
    short = measure.CpuWatch(read=lambda: spent[0], clock=lambda: now[0], every=99)
    short.start()
    now[0] += 10
    spent[0] += 30
    assert short.stop() == {"average_cores": 3.0, "peak_cores": 3.0}


def test_a_containers_cores_are_read_and_the_machines_own_are_not(
    tmp_path: Path,
) -> None:
    (tmp_path / "cpu.stat").write_text("usage_usec 5000000\nuser_usec 1\n")
    assert measure._cpu_seconds(tmp_path) is None  # the machine's root group
    (tmp_path / "memory.current").write_text("1\n")
    assert measure._cpu_seconds(tmp_path) == 5.0


def test_a_commands_whole_tree_is_measured(tmp_path: Path) -> None:
    ticks = os.sysconf("SC_CLK_TCK")
    for pid, parent, cpu, kib in ((10, 1, 2, 100), (11, 10, 3, 200), (12, 11, 5, 50),
                                  (20, 1, 90, 9000)):  # fmt: skip
        folder = tmp_path / str(pid)
        folder.mkdir()
        fields = f"S {parent} 0 0 0 0 0 0 0 0 0 {cpu * ticks} 0 0 0 0 0 0"
        (folder / "stat").write_text(f"{pid} (a) b) {fields}\n")
        (folder / "status").write_text(f"Name:\ta\nRssAnon:\t{kib} kB\n")
    watch = measure.TreeWatch(10, proc=tmp_path)
    assert watch._look() == 10.0
    assert watch.memory == 350 * 1024


def test_a_command_shorter_than_two_looks_keeps_its_use(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    stat = tmp_path / "10" / "stat"
    stat.parent.mkdir()
    ticks = " ".join(["0"] * 4)
    stat.write_text(f"10 (busy) R 1 {' '.join(['0'] * 9)} {ticks} 0 0\n")
    children, now = [5.0], [100.0]
    monkeypatch.setattr(measure, "_children_seconds", lambda: children[0])
    watch = measure.TreeWatch(10, proc=tmp_path, every=60)
    watch.cpu.clock = lambda: now[0]
    watch.start()
    stat.unlink()  # it ended, and its parent waited for it
    children[0], now[0] = 8.0, 102.0
    assert watch.stop() == {"average_cores": 1.5, "peak_cores": 1.5}
