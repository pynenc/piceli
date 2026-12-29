"""0.143.0: what a machine did to a run, for its trace: peak memory, the
machine's load, why the cache was cold and who was ahead in the queue; an
``--artifact`` pattern that names no file; a report per machine."""

from __future__ import annotations

import os
import sys
import threading
import time
from pathlib import Path
from typing import Any

import pytest

from piceli.dev import measure, pod, telemetry
from piceli.dev.hosts import FileQueue, acquire, hold_record
from piceli.dev.model import BuildHost
from piceli.dev.scheduler import Scheduler
from piceli.hosts.model import HostError, HostReport
from tests.unit.dev.test_dev_telemetry import Collector, collector, go, native
from tests.unit.dev.test_hosts import _entry
from tests.unit.dev.test_pod import _archive, _run, _spec
from tests.unit.dev.test_scheduler import FakePort, _dev, job

__all__ = ["collector"]  # the fixture

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="POSIX shell")


# ------------------------------------------------------------------ memory
def _cgroup(folder: Path, **files: str) -> Path:
    folder.mkdir(exist_ok=True)
    for name, text in files.items():
        (folder / name.replace("_", ".", 1)).write_text(text)
    return folder


def test_a_step_reads_the_kernels_peak_when_it_raised_it(tmp_path: Path) -> None:
    group = _cgroup(
        tmp_path / "cg", memory_peak="500\n", memory_current="300\n",
        memory_stat="file 100\nanon 200\n", memory_max="max\n",
    )  # fmt: skip
    watch = measure.MemoryWatch(cgroup=group, every=0.01).start()
    _cgroup(group, memory_peak="900\n", memory_stat="anon 250\n", memory_max="1000\n")
    assert watch.stop() == {
        "peak_bytes": 900,
        "source": "kernel",
        "anon_peak_bytes": 250,
        "limit_bytes": 1000,
    }


def test_a_step_under_an_earlier_peak_has_the_samples_only(tmp_path: Path) -> None:
    """The kernel keeps one peak for the container: it is an earlier step's."""
    group = _cgroup(tmp_path / "cg", memory_peak="900\n", memory_current="300\n")
    found = measure.MemoryWatch(cgroup=group, every=0.01).start().stop()
    assert found == {"peak_bytes": 300, "source": "sampled"}
    whole = measure.MemoryWatch(whole=True, cgroup=group).start().stop()
    assert whole == {"peak_bytes": 900, "source": "kernel"}


def test_outside_a_container_nothing_is_measured(tmp_path: Path) -> None:
    before = threading.active_count()
    assert measure.MemoryWatch(whole=True, cgroup=tmp_path).start().stop() == {}
    assert threading.active_count() == before


def test_the_machines_load_is_read_from_proc(tmp_path: Path) -> None:
    (tmp_path / "pressure").mkdir()
    (tmp_path / "meminfo").write_text("MemTotal: 2048 kB\nMemAvailable: 1024 kB\n")
    (tmp_path / "pressure" / "memory").write_text(
        "some avg10=12.50 avg60=1.00 total=9\nfull avg10=3.00 avg60=0.10 total=4\n"
    )
    found = measure.host_load(tmp_path)
    assert found["memory_total_bytes"] == 2 << 20
    assert found["memory_available_bytes"] == 1 << 20
    assert (found["memory_pressure_some"], found["memory_pressure_full"]) == (12.5, 3.0)
    assert found["cpus"] >= 1 and found["load1"] >= 0
    # A machine that says nothing is left out, not zero.
    assert "memory_total_bytes" not in measure.host_load(tmp_path / "none")


def test_this_machine_says_its_load_and_memory() -> None:
    found = measure.host_load()
    assert found["memory_total_bytes"] > found["memory_available_bytes"] > 0


def test_attributes_keep_only_sane_numbers() -> None:
    bad = {"load1": float("nan"), "load5": "9", "cpus": -1, "memory_total_bytes": 2**70}
    assert measure.load_attributes("x", {"start": bad, "end": "no"}) == {}
    assert measure.load_attributes("x", {"end": {"load1": 1.5}}) == {"x.end.load1": 1.5}
    assert measure.memory_attributes("m", {"peak_bytes": True, "source": "me"}) == {}


def test_a_run_measures_its_memory_also_when_it_was_killed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    group = _cgroup(
        tmp_path / "cg", memory_peak="900\n", memory_current="800\n",
        memory_stat="anon 700\n", memory_max="1000\n", memory_events="oom_kill 0\n",
    )  # fmt: skip
    monkeypatch.setattr(pod, "CGROUP", group)
    data = _archive({"app/a.txt": "a"})
    result, _ = _run(tmp_path, data, _spec(data, ["true"]))
    measured = {
        "peak_bytes": 900, "source": "kernel",
        "anon_peak_bytes": 700, "limit_bytes": 1000,
    }  # fmt: skip
    assert result["state"] == "passed" and result["memory"] == measured
    assert set(result["host_load"]) == {"start", "end"}
    killed = f"echo oom_kill 1 > {group}/memory.events; kill -9 $$"
    result, _ = _run(tmp_path, data, _spec(data, ["sh", "-c", killed]), "w2")
    assert result["reason"] == "dev-run-out-of-memory"
    assert result["memory"] == measured  # what it held, not only its limit


# --------------------------------------------------------------- artifacts
def test_a_pattern_that_names_no_file_is_said_and_fails_nothing(tmp_path: Path) -> None:
    data = _archive({"app/a.txt": "a", "app/sub/b.txt": "b"})
    patterns = ["a.txt", "b.txt", "/etc/hosts", "../x", "target", "sub"]
    spec = _spec(data, ["true"], artifacts=patterns)
    (tmp_path / "w" / "out").mkdir(parents=True)
    (tmp_path / "w" / "out" / "collected").touch()
    result, lines = _run(tmp_path, data, spec)
    assert result["state"] == "passed" and result["artifacts"] == ["a.txt"]
    assert result["artifacts_unmatched"] == patterns[1:]
    (line,) = [i for i in lines if "matched no file" in i]
    assert "'b.txt'" in line and "'a.txt'" not in line


def test_the_client_says_it_on_stderr(tmp_path: Path, capsys: Any) -> None:
    from piceli.k8s.cli.dev import _finish_run

    body = {"state": "passed", "run": "r1", "artifacts_unmatched": ["rep/*.xml"]}
    _finish_run({**body, "durations": {}, "cache": {}}, quiet=True, as_json=False)
    assert "--artifact matched no file: 'rep/*.xml'" in capsys.readouterr().err


# --------------------------------------------------------- why it was cold
def _cold(tmp_path: Path, name: str, **extra: Any) -> dict[str, Any] | None:
    data = _archive({"app/a.txt": "a"})
    spec = _spec(data, extra.pop("command", ["true"]), **{"run": name, **extra})
    result, _ = _run(tmp_path, data, spec, name)
    cache: dict[str, Any] = result["cache"]
    assert (cache["warm"] is True) == ("cold" not in cache)
    return cache.get("cold")


def test_a_cold_run_says_why(tmp_path: Path) -> None:
    cache = tmp_path / "cache"
    assert _cold(tmp_path, "r1") == {"cause": "new"}
    assert _cold(tmp_path, "r2") is None  # warm
    assert _cold(tmp_path, "r3", command=["echo"]) == {"cause": "command"}
    pod.clear_cache(cache)
    assert _cold(tmp_path, "r4") == {"cause": "cleared"}
    # Another run's room: both the lineage's reason and that run are known.
    report = pod.evict(cache, 1, run="r5")
    assert report["evicted"] == ["app-rust/0"]
    found = _cold(tmp_path, "r6")
    assert found is not None and found.pop("evicted_at")
    assert found == {
        "cause": "evicted", "lineage": "app-rust/0",
        "evicted_for": "over-budget", "evicted_run": "r5",
    }  # fmt: skip
    # A killed run's lineage was never finished.
    lineage = cache / "lineages" / "app-rust" / "0"
    pod._write_meta(lineage, {"taken_at": 1.0, "run": "r7"})
    assert _cold(tmp_path, "r8") == {"cause": "unfinished"}


def test_a_new_toolchain_is_told_from_a_first_build(tmp_path: Path) -> None:
    old = tmp_path / "cache" / "lineages" / "app-rust-0123456789" / "0"
    (old / "target").mkdir(parents=True)
    pod._write_meta(old, {"runs": 1, "last_used": time.time()})
    found = _cold(tmp_path, "r1", toolchain=["sh", "-c", "echo rustc 2"])
    assert found == {"cause": "toolchain", "lineage": "app-rust-0123456789"}


def test_a_lineage_another_run_holds_is_named(tmp_path: Path) -> None:
    cache = tmp_path / "cache"
    assert _cold(tmp_path, "r1") == {"cause": "new"}
    descriptor = pod._try_lock(cache / "lineages" / "app-rust" / "0")
    assert descriptor is not None
    try:
        found = _cold(tmp_path, "r2")
    finally:
        os.close(descriptor)
    assert found == {"cause": "other-lineage", "lineage": "app-rust/0"}


def test_a_damaged_lineage_is_named(tmp_path: Path) -> None:
    assert _cold(tmp_path, "r1") == {"cause": "new"}
    cache = tmp_path / "cache"
    pod.quarantine_lineage(cache, cache / "lineages/app-rust/0", "EUCLEAN", "r1")
    assert _cold(tmp_path, "r2") == {"cause": "damaged", "lineage": "app-rust/0"}


def test_notes_are_bounded_and_a_broken_one_is_ignored(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(pod, "MAX_GONE", 3)
    for index in range(6):
        pod.note_gone(tmp_path, f"k/{index}", "over-budget", "r")
    folder = tmp_path / pod.GONE
    assert len(list(folder.iterdir())) == 3
    (folder / "k--9.json").write_text("{")
    assert len(pod._gone(tmp_path, "k--*.json")) == 3


# ------------------------------------------------------------------- queue
def test_a_host_says_who_was_ahead_and_what_ended_the_wait(tmp_path: Path) -> None:
    queue = FileQueue(tmp_path / "q")
    assert queue.claim(0, _entry("r-001", "agent-1", "round"))
    first, late = _entry("r-002", "agent-2"), _entry("r-003", "agent-3")
    queue.register(first)
    queue.register(late)
    clock = {"now": 0.0}

    def tick(seconds: float) -> None:
        clock["now"] += seconds
        if clock["now"] == 2:
            queue.release(0)
            queue.unregister(first.run)
            assert queue.claim(0, first)
        if clock["now"] == 4:
            queue.release(0)

    def wait(entry: Any, found: dict[str, Any]) -> None:
        slot = acquire(
            queue, entry, 1, lambda n: queue.claim(n, entry), timeout=60,
            on_wait=lambda _s: None, clock=lambda: clock["now"], sleep=tick,
            queued=found,
        )  # fmt: skip
        assert slot == 0
        queue.release(0)

    found: dict[str, Any] = {}
    wait(late, found)
    assert (found["running"], found["waiting"]) == (1, 1)
    assert [i["run"] for i in found["ahead"]] == ["r-001", "r-002"]
    assert found["ahead"][0]["priority"] == "round"
    assert found["waited_for"]["run"] == "r-002"
    # Nobody there: it says so.
    queue.unregister(late.run)
    alone: dict[str, Any] = {}
    wait(_entry("r-004"), alone)
    assert alone == {"running": 0, "waiting": 0, "ahead": []}


def test_a_run_behind_a_hold_waited_for_the_hold(tmp_path: Path) -> None:
    queue = FileQueue(tmp_path / "q")
    assert queue.take_hold(hold_record("h", "deploy", "me", 600))
    found: dict[str, Any] = {}
    entry = _entry("r-001")
    acquire(
        queue, entry, 1, lambda n: queue.claim(n, entry), timeout=60,
        on_wait=lambda _s: None, sleep=lambda _s: void(queue.release_hold()),
        queued=found,
    )  # fmt: skip
    queue.release(0)
    assert found["waited_for"] == {"hold": "deploy", "requester": "me"}


def void(_value: Any) -> None:
    return None


def test_the_scheduler_tells_the_trace_who_was_ahead_not_the_status() -> None:
    results = {
        run: {
            "state": "passed", "memory": {"peak_bytes": 5, "source": "kernel"},
            "host_load": {"start": {"load1": 1.0}},
        }
        for run in ("r1", "r2")
    }  # fmt: skip
    port = FakePort(
        [job("r1"), job("r2", created="2026-10-08T07:00:05Z", requester="b")], results
    )
    told: list[dict[str, Any]] = []
    scheduler = Scheduler(port, _dev(1), clock=lambda: 1000.0, on_finished=told.append)
    scheduler.tick()
    for index in range(2):
        port.items[index]["status"]["conditions"] = [
            {"type": "Complete", "status": "True"}
        ]
        status = scheduler.tick()
    first, second = told
    assert first["queue"] == {"running": 0, "waiting": 0, "ahead": []}
    assert second["queue"]["running"] == 1 and second["queue"]["waiting"] == 0
    assert second["queue"]["waited_for"]["run"] == "r1"
    assert second["host_load"] == {"start": {"load1": 1.0}}
    assert status["recent"][0]["memory"]["peak_bytes"] == 5
    assert "queue" not in status["recent"][0] and "host_load" not in status["recent"][0]
    assert not scheduler._queued


# ------------------------------------------------------------------- trace
def test_the_facts_are_on_the_runs_span(tmp_path: Path, collector: Collector) -> None:
    result, _said_lines = go(tmp_path, native(tmp_path, collector.url), "exit 0\n")
    assert result["state"] == "passed"
    root = next(s for s in collector.spans() if s["name"].startswith("DEV "))
    found = root["attributes"]
    assert found["piceli.dev.cache.cold.cause"] == "new"
    assert found["piceli.dev.queue.ahead.count"] == 0
    assert "piceli.dev.queue.waited_for.kind" not in found
    assert found["piceli.dev.host.load.start.memory_total_bytes"] > 0
    assert "piceli.dev.host.load.end.load1" in found


def test_facts_from_a_run_are_bounded() -> None:
    facts = telemetry.machine_attributes(
        {
            "cache": {"cold": {"cause": "evicted" * 50, "evicted_run": "r1"}},
            "queue": {
                "running": 1, "waiting": "x",
                "ahead": [{"run": "r1", "requester": "a", "priority": "agent"}] * 30,
                "waited_for": {"run": "r1", "requester": "a", "priority": "round"},
            },
            "memory": {"peak_bytes": 7, "anon_peak_bytes": -1, "source": "limit"},
        }
    )  # fmt: skip
    known = {k.removeprefix("piceli.dev."): v for k, v in facts.items() if v}
    assert len(known["cache.cold.cause"]) <= 32
    assert known["queue.ahead.runs"] == ["r1 a agent"] * 10
    assert known["queue.waited_for.kind"] == "run" and known["memory.peak_bytes"] == 7
    assert "queue.ahead.count" not in known and "memory.anon_peak_bytes" not in known


# ----------------------------------------------------- a report per machine
def test_each_machine_sends_to_its_own_report(
    tmp_path: Path,
    collector: Collector,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    host = BuildHost.native(
        "shared",
        state_dir=str(tmp_path / "state"),
        report=[
            HostReport(collector.url, machine="Desk-1.example.org"),
            HostReport(
                "https://collector.example.org:4318",
                headers_file="/nowhere/headers", machine="server-1",
            ),
        ],
    )  # fmt: skip
    kept = BuildHost.from_dict(host.describe())
    assert [item.machine for item in kept.report] == ["Desk-1.example.org", "server-1"]
    monkeypatch.setenv("PICELI_MACHINE", "desk-1")
    said = _said(tmp_path, host)
    assert len([p for p, _h, _b in collector.requests if p == "/v1/traces"]) == 1
    assert not [line for line in said if "telemetry" in line]
    # A third machine sends nothing and says nothing.
    monkeypatch.setenv("PICELI_MACHINE", "other")
    assert telemetry.reports_of(host) == ()
    collector.requests.clear()
    said = _said(tmp_path / "b", host)
    assert not collector.requests and not [i for i in said if "telemetry" in i]


def _said(tmp_path: Path, host: BuildHost) -> list[str]:
    from piceli.dev.client import RunRequest, run
    from piceli.dev.hosts import NativePort
    from piceli.dev.pack import SourceRequest
    from tests.unit.dev.test_dev_telemetry import _dev as builds
    from tests.unit.dev.test_pack import repo

    tmp_path.mkdir(exist_ok=True)
    said: list[str] = []
    dev = builds(host)
    source = SourceRequest("shop", repo(tmp_path / "shop", {"t.sh": "exit 0"}), None)
    request = RunRequest(source, ["sh", "t.sh"], requester="agent-1")
    port = NativePort(host, dev, poll=0.05)
    assert run(port, dev, request, say=said.append, host=host)["state"] == "passed"
    return said


def test_reports_of_machines_that_cannot_work_are_refused() -> None:
    from piceli.hosts.model import _reports

    url = "https://c.example.org:4318"
    both = [HostReport(url, machine="a"), HostReport(url, machine="b")]
    assert _reports(both) == tuple(both)  # one endpoint, two headers files
    for pair in (
        [HostReport(url), HostReport(url, machine="a")],
        [HostReport(url, machine="a"), HostReport(url)],
        [HostReport(url, machine="a"), HostReport(url, machine="A.example.org")],
    ):
        with pytest.raises(HostError):
            _reports(pair)
    with pytest.raises(HostError):
        HostReport(url, machine="two words")
    assert "machine" not in HostReport(url, machine="a").describe()
