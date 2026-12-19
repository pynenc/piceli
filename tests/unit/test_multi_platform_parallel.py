"""Platforms of one build at once (0.114.0): `run_together`, host builds,
spec builds of a build host, and how the build host picks how many.

Overlap is proved with barriers and events that only open when two
platforms run at the same time, never with sleeps; every wait gives up
after 30 s, so a broken ordering fails instead of hanging.
"""

from __future__ import annotations

import threading
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from piceli.artifacts.build_spec import (
    BuildSpecError,
    _default_runner,
    run_build_spec_command,
)
from piceli.artifacts.host_build import HostBuildGrant, HostBuildSpec
from piceli.artifacts.multi_platform import (
    MultiPlatformHostBuild,
    PlatformGroup,
    run_together,
)
from tests.unit.host_build_support import (
    add_shared_commands,
    publish_base,
    write_project,
)
from tests.unit.test_host_build import Recorder
from tests.unit.test_host_build_shared_alongside import toml, wait_for
from tests.unit.test_multi_platform import _args
from tests.unit.test_registry_delivery import FakeRegistry

WAIT = 30.0
#: The two platforms, the first one first (it runs the shared commands).
FIRST, SECOND = "linux/arm64", "linux/amd64"
TIMING = {
    "started_at",
    "finished_at",
    "seconds",
    "start_seconds",
    "commands_seconds",
    "assemble_seconds",
    "push_seconds",
}


# ------------------------------------------------------------ run_together
def test_parallel_positions_run_at_the_same_time() -> None:
    barrier = threading.Barrier(2, timeout=WAIT)
    groups: list[PlatformGroup | None] = []

    def one(position: int, group: PlatformGroup | None) -> str:
        groups.append(group)
        barrier.wait()  # one at a time, the first would wait forever
        return f"built-{position}"

    assert run_together(2, one, parallel=2) == ["built-0", "built-1"]
    assert groups[0] is not None and groups[0] is groups[1]


def test_one_at_a_time_keeps_the_order_and_has_no_group() -> None:
    calls: list[tuple[int, PlatformGroup | None]] = []

    def one(position: int, group: PlatformGroup | None) -> int:
        calls.append((position, group))
        return position * 10

    assert run_together(3, one) == [0, 10, 20]
    assert calls == [(0, None), (1, None), (2, None)]
    calls.clear()
    # One position never needs a group, whatever `parallel` says.
    assert run_together(1, one, parallel=4) == [0]
    assert calls == [(0, None)]


def test_results_keep_the_position_order_whatever_finishes_first() -> None:
    second_done = threading.Event()
    finished: list[int] = []

    def one(position: int, group: PlatformGroup | None) -> int:
        if position == 0:
            assert second_done.wait(WAIT)
        finished.append(position)
        if position == 1:
            second_done.set()
        return position

    assert run_together(2, one, parallel=2) == [0, 1]
    assert finished == [1, 0]


def test_the_first_failure_stops_the_others_and_is_raised() -> None:
    started: list[int] = []
    first_running = threading.Event()

    def one(position: int, group: PlatformGroup | None) -> int:
        assert group is not None
        started.append(position)
        if position == 0:
            first_running.set()
            assert group.stop.wait(WAIT)  # stopped by the other's failure
            raise BuildSpecError("cancelled", "build cancelled")
        if position == 1:
            assert first_running.wait(WAIT)
            raise ValueError("platform 1 failed")
        return position

    with pytest.raises(ValueError, match="platform 1 failed"):
        run_together(3, one, parallel=2)
    # The third position was queued behind the two: it never started.
    assert sorted(started) == [0, 1]


def test_an_error_the_stop_caused_is_never_the_one_raised() -> None:
    # A platform may set the stop itself before its error arrives (a shared
    # command alongside does): the other's `cancelled` is not the cause.
    other_done = threading.Event()
    # Both start first: a position not started when the stop is set never runs.
    started = threading.Barrier(2, timeout=WAIT)

    def one(position: int, group: PlatformGroup | None) -> int:
        assert group is not None
        started.wait()
        if position == 0:
            group.stop.set()
            assert other_done.wait(WAIT)
            raise ValueError("the real failure")
        assert group.stop.wait(WAIT)
        other_done.set()
        raise BuildSpecError("cancelled", "build cancelled")

    with pytest.raises(ValueError, match="the real failure"):
        run_together(2, one, parallel=2)


def test_a_cancel_stops_every_position() -> None:
    cancel = threading.Event()
    barrier = threading.Barrier(2, timeout=WAIT)

    def one(position: int, group: PlatformGroup | None) -> int:
        assert group is not None
        barrier.wait()
        if position == 0:
            cancel.set()
        assert group.stop.wait(WAIT)
        raise BuildSpecError("cancelled", "build cancelled")

    with pytest.raises(BuildSpecError) as error:
        run_together(2, one, parallel=2, cancel=cancel)
    assert error.value.code == "cancelled"


def test_a_group_prefixes_whole_lines() -> None:
    group = PlatformGroup()
    lines: list[str] = []
    blocks: list[bytes] = []
    progress = group.progress(FIRST, lines.append)
    raw = group.raw(FIRST, blocks.append)
    assert progress is not None and raw is not None
    progress("[piceli] stage: 0 file(s) changed")
    raw(b"Compiling a\nCompil")
    raw(b"ing b\npartial")
    raw.flush()
    assert lines == [f"[{FIRST}] [piceli] stage: 0 file(s) changed"]
    assert b"".join(blocks) == (
        b"[linux/arm64] Compiling a\n[linux/arm64] Compiling b\n[linux/arm64] partial\n"
    )
    assert group.progress(FIRST, None) is None
    assert group.raw(FIRST, None) is None


# ------------------------------------------------------------- host builds
@pytest.fixture
def registry() -> Iterator[FakeRegistry]:
    fake = FakeRegistry()
    yield fake
    fake.close()


@pytest.fixture
def base(registry: FakeRegistry) -> str:
    return publish_base(registry, architectures=("amd64", "arm64"))


@pytest.fixture
def project(tmp_path: Path, registry: FakeRegistry, base: str) -> Path:
    path = write_project(tmp_path / "project", registry.port, base)
    path.write_text(
        path.read_text().replace(
            'tools = ["sh"]',
            f'tools = ["sh"]\nplatforms = ["{FIRST}", "{SECOND}"]',
        )
    )
    return path


def target_of(environment: dict[str, str]) -> str:
    """``shared`` or the platform's target directory (``arm64-4096``)."""
    return Path(environment["CARGO_TARGET_DIR"]).name


class Together:
    """The real runner; each platform's first command waits at a barrier
    until the other platform's first command runs too. Records the order in
    which commands started and ended."""

    def __init__(self, parties: int = 2) -> None:
        self.barrier = threading.Barrier(parties, timeout=WAIT)
        self.lock = threading.Lock()
        self.seen: set[str] = set()
        self.events: list[tuple[str, str]] = []

    def __call__(  # type: ignore[no-untyped-def]
        self,
        argv,
        cwd,
        limits,
        environment,
        expires_at,
        /,
        *,
        on_output=None,
        cancel=None,
    ):
        target = target_of(environment)
        with self.lock:
            first = target != "shared" and target not in self.seen
            self.seen.add(target)
            self.events.append(("start", target))
        if first:
            self.barrier.wait()  # both platforms run their commands now
        result = _default_runner(
            argv,
            cwd,
            limits,
            environment,
            expires_at,
            on_output=on_output,
            cancel=cancel,
        )
        with self.lock:
            self.events.append(("end", target))
        return result


def multi(spec: HostBuildSpec, out: Path, **options: Any) -> dict[str, Any]:
    item = MultiPlatformHostBuild(spec)
    grant = HostBuildGrant(item.plan().plan_hash, time.time() + 600)
    return item.run(grant, out, **options).to_dict()


def timeless(value: Any) -> Any:
    if isinstance(value, dict):
        return {k: timeless(v) for k, v in value.items() if k not in TIMING}
    if isinstance(value, list):
        return [timeless(item) for item in value]
    return value


def shape(receipt: dict[str, Any]) -> dict[str, Any]:
    """What a receipt says, without times (and the provenance, which holds
    them and so has another digest each run)."""
    images = receipt["outputs"]["images"]
    return {
        "platforms": receipt["platforms"],
        "builds": list(receipt["builds"]),
        "node_facts": receipt["node_facts"],
        "steps": [(step["platform"], step["kind"]) for step in receipt["steps"]],
        "images": {name: images[name]["digest"] for name in images},
        "image_order": list(images),
        "indexes": {
            name: entry["digest"]
            for name, entry in receipt["outputs"]["indexes"].items()
        },
        "files": receipt["outputs"]["files"],
        "shared": timeless(receipt.get("shared_commands")),
    }


def test_a_parallel_build_runs_both_platforms_at_once_and_gives_the_same_receipt(
    project: Path, tmp_path: Path
) -> None:
    one_by_one = multi(
        HostBuildSpec.from_toml(project).with_cache_dir(tmp_path / "cache-1"),
        tmp_path / "out-1",
        runner=Recorder(),
    )
    runner = Together()
    together = multi(
        HostBuildSpec.from_toml(project).with_cache_dir(tmp_path / "cache-2"),
        tmp_path / "out-2",
        runner=runner,
        parallel=2,
    )
    # The barrier opened: both platforms' commands ran at the same time.
    assert runner.seen == {"arm64-4096", "amd64-4096"}
    assert shape(together) == shape(one_by_one)
    assert together["platforms"] == [FIRST, SECOND]


def test_nothing_running_at_once_shares_a_cargo_zigbuild_cache(
    project: Path, tmp_path: Path
) -> None:
    """cargo-zigbuild links its wrappers in that cache when it starts, and two
    starting together fail with "File exists"."""
    add_shared_commands(project)
    runner = Together()
    caches: set[tuple[str, str]] = set()

    def record(argv, cwd, limits, environment, expires_at, /, **options):  # type: ignore[no-untyped-def]
        cache = environment["CARGO_ZIGBUILD_CACHE_DIR"]
        assert Path(cache).parent == Path(environment["CARGO_TARGET_DIR"])
        caches.add((target_of(environment), cache))
        return runner(argv, cwd, limits, environment, expires_at, **options)

    multi(
        HostBuildSpec.from_toml(project).with_cache_dir(tmp_path / "cache"),
        tmp_path / "out",
        runner=record,
        parallel=2,
    )
    assert {target for target, _ in caches} == {"shared", "arm64-4096", "amd64-4096"}
    assert len({cache for _, cache in caches}) == 3


def test_parallel_one_keeps_the_platforms_one_after_another(
    project: Path, tmp_path: Path
) -> None:
    runner = Together(parties=1)  # a barrier of one never waits
    multi(
        HostBuildSpec.from_toml(project).with_cache_dir(tmp_path / "cache"),
        tmp_path / "out",
        runner=runner,
        parallel=1,
    )
    assert runner.events == [
        ("start", "arm64-4096"),
        ("end", "arm64-4096"),
        ("start", "amd64-4096"),
        ("end", "amd64-4096"),
    ]


def test_the_shared_commands_end_before_the_other_platform_starts(
    project: Path, tmp_path: Path
) -> None:
    add_shared_commands(project)
    runner = Together()
    receipt = multi(
        HostBuildSpec.from_toml(project).with_cache_dir(tmp_path / "cache"),
        tmp_path / "out",
        runner=runner,
        parallel=2,
    )
    events = runner.events
    # The second platform's first command (it reads the shared output) only
    # starts once the shared command ended; the first platform's own
    # commands then run beside it (the barrier opened).
    assert events.index(("end", "shared")) < events.index(("start", "amd64-4096"))
    runs = tmp_path / "cache" / "target" / "shared" / "runs"
    assert runs.read_text() == "run\n"  # once, for every platform
    assert receipt["shared_commands"]["ran_with"] == FIRST
    for slug in ("linux-arm64", "linux-amd64"):
        files = receipt["outputs"]["images"][f"web/{slug}"]["files"]
        assert "/srv/site/app.wasm" in {item["path"] for item in files}


def test_alongside_the_other_platform_builds_during_the_shared_commands(
    tmp_path: Path, registry: FakeRegistry, base: str
) -> None:
    marks = "$PICELI_SHARED_TARGET_DIR/../marks"
    platform = (
        f'mkdir -p "{marks}" && touch "{marks}/{{arch}}" && '
        'mkdir -p "$CARGO_TARGET_DIR/{rust_arch}/release" && '
        'cat src/main.txt > "$CARGO_TARGET_DIR/{rust_arch}/release/web"'
    )
    # The shared command ends only after the *second* platform's command
    # ran: that platform must not wait for it before its commands.
    shared = (
        wait_for(f"{marks}/amd64") + ' && mkdir -p "$CARGO_TARGET_DIR/site" && '
        'cat src/main.txt > "$CARGO_TARGET_DIR/site/app.wasm"'
    )
    root = tmp_path / "project"
    (root / "src").mkdir(parents=True)
    (root / "src" / "main.txt").write_text("v1\n")
    path = root / "host-build.toml"
    path.write_text(
        toml([platform], [shared], platforms=True, port=registry.port, base=base)
    )
    receipt = multi(
        HostBuildSpec.from_toml(path).with_cache_dir(tmp_path / "cache"),
        tmp_path / "out",
        parallel=2,
    )
    # ... and its image was still assembled after them, with their output.
    for slug in ("linux-arm64", "linux-amd64"):
        files = receipt["outputs"]["images"][f"web/{slug}"]["files"]
        assert "/srv/site/app.wasm" in {item["path"] for item in files}


class FailingSecond:
    """The first platform's command runs until it is cancelled; the second
    platform's command fails once the first one runs."""

    def __init__(self) -> None:
        self.running = threading.Event()
        self.cancelled = threading.Event()

    def __call__(  # type: ignore[no-untyped-def]
        self,
        argv,
        cwd,
        limits,
        environment,
        expires_at,
        /,
        *,
        on_output=None,
        cancel=None,
    ):
        if target_of(environment) == "arm64-4096":
            self.running.set()
            assert cancel is not None and cancel.wait(WAIT)
            self.cancelled.set()
            return {"state": "cancelled", "exit_code": None, "seconds": 0.0}, b"", b""
        assert self.running.wait(WAIT)
        return {"state": "failed", "exit_code": 3, "seconds": 0.0}, b"boom\n", b""


def test_one_failing_platform_cancels_the_other_and_its_error_is_raised(
    project: Path, tmp_path: Path
) -> None:
    runner = FailingSecond()
    with pytest.raises(BuildSpecError) as error:
        multi(
            HostBuildSpec.from_toml(project).with_cache_dir(tmp_path / "cache"),
            tmp_path / "out",
            runner=runner,
            parallel=2,
        )
    assert error.value.code == "build-failed"
    assert error.value.steps[-1]["platform"] == SECOND
    assert error.value.steps[-1]["state"] == "failed"
    assert runner.cancelled.is_set()


def test_parallel_log_lines_carry_their_platform(project: Path, tmp_path: Path) -> None:
    log = tmp_path / "build.log"
    said: list[str] = []
    raw: list[bytes] = []
    multi(
        HostBuildSpec.from_toml(project).with_cache_dir(tmp_path / "cache"),
        tmp_path / "out",
        runner=Together(),
        parallel=2,
        log=log,
        progress=said.append,
        raw_output=raw.append,
    )
    prefixes = (f"[{FIRST}] ", f"[{SECOND}] ")
    lines = log.read_text().splitlines()
    assert lines and all(line.startswith(prefixes) for line in lines)
    assert any(line.startswith(f"[{FIRST}] ### host run shop") for line in lines)
    assert any(line.startswith(f"[{SECOND}] ### host run shop") for line in lines)
    assert said and all(line.startswith(prefixes) for line in said)
    assert any("staged by another platform of this build" in line for line in said)
    text = b"".join(raw).decode()
    assert all(line.startswith(prefixes) for line in text.splitlines())


def test_the_cli_builds_platforms_at_once_and_refuses_zero(
    project: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    import json

    cache = tmp_path / "cache"
    preview = _args(build_spec_command="preview", spec=project, cache_dir=cache)
    assert run_build_spec_command(preview) == 0
    plan = json.loads(capsys.readouterr().out)["plan_hash"]
    out = tmp_path / "out" / "receipt.json"
    common = {
        "build_spec_command": "run",
        "spec": project,
        "cache_dir": cache,
        "approve_plan": plan,
        "out": out,
    }
    runner = Together()
    assert run_build_spec_command(_args(parallel=2, **common), runner=runner) == 0
    assert runner.seen == {"arm64-4096", "amd64-4096"}
    assert json.loads(out.read_text())["platforms"] == [FIRST, SECOND]
    capsys.readouterr()
    assert run_build_spec_command(_args(parallel=0, **common)) == 2
    assert json.loads(capsys.readouterr().out)["reason"] == "build-platforms-invalid"


# ------------------------------------------------------- build host builds
def spec_build(
    project: Path, tmp_path: Path, name: str, parallel: int
) -> tuple[dict[str, Any], list[tuple[str, str]]]:
    from piceli.infra.pipelines import SpecBuildRequest, run_spec_build

    delivered: list[tuple[str, str]] = []

    def deliver(image: str, archive: Path, image_id: str, repository: str) -> Any:
        delivered.append((image, archive.parent.parent.parent.name))
        return {"state": "succeeded", "pull_ref": f"reg/{repository}@{image_id}"}

    request = SpecBuildRequest(
        "host-build.toml",
        "infra",
        {"infra": "1" * 40},
        {"web": {"repository": "example/web", "key": "sha256:" + "2" * 64}},
    )
    built = run_spec_build(
        request,
        {"infra": project.parent},
        platforms=(FIRST, SECOND),
        cache=tmp_path / f"cache-{name}",
        out=tmp_path / f"out-{name}",
        deliver=deliver,
        parallel=parallel,
    )
    return built, delivered


def test_a_spec_build_builds_its_platforms_at_once_and_delivers_in_order(
    project: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    add_shared_commands(project)
    one_by_one, delivered_one = spec_build(project, tmp_path, "one", 1)
    original = HostBuildSpec.run
    barrier = threading.Barrier(2, timeout=WAIT)
    calls: list[tuple[str, bool, bool]] = []

    def run(self: HostBuildSpec, *args: Any, **options: Any) -> Any:
        assert self.facts is not None
        calls.append((self.facts.platform, options["shared"], "together" in options))
        barrier.wait()  # both platforms are in their build now
        return original(self, *args, **options)

    monkeypatch.setattr(HostBuildSpec, "run", run)
    together, delivered = spec_build(project, tmp_path, "two", 2)
    # Only the first platform runs the shared commands; both share a group.
    assert sorted(calls) == [(SECOND, False, True), (FIRST, True, True)]
    # Delivered in the order of `platforms`, as one after another does.
    assert (
        delivered == delivered_one == [("web", "linux-arm64"), ("web", "linux-amd64")]
    )
    assert timeless(together["images"]) == timeless(one_by_one["images"])
    assert timeless(together["commands"]) == timeless(one_by_one["commands"])
    assert timeless(together["shared_commands"]) == timeless(
        one_by_one["shared_commands"]
    )
    assert [(s["platform"], s["kind"]) for s in together["steps"]] == [
        (s["platform"], s["kind"]) for s in one_by_one["steps"]
    ]


def test_job_argv_asks_for_parallel_platforms_only_above_one() -> None:
    from piceli.infra.builder_serve import job_argv

    wanted = {
        "kind": "spec",
        "repo": "infra",
        "spec": "host-build.toml",
        "platforms": [FIRST, SECOND],
        "keys": {},
    }
    assert "--parallel" not in job_argv(wanted)
    assert "--parallel" not in job_argv(wanted, 1)
    argv = job_argv(wanted, 2)
    assert argv[argv.index("--parallel") + 1] == "2"
    components = {"kind": "components", "platforms": [FIRST, SECOND]}
    assert "--parallel" not in job_argv(components, 2)


def test_a_build_host_uses_only_its_free_slots(tmp_path: Path) -> None:
    from piceli.infra.builder_serve import BuilderServe

    said: list[str] = []
    free = [3]

    def read() -> int:
        if free[0] < 0:
            raise OSError("engine down")
        return free[0]

    worker = BuilderServe(
        host="builder-1",
        image="example.org/builder@sha256:" + "e" * 64,
        channel=None,
        container=lambda *_: 0,
        push=None,
        index=None,
        root=tmp_path,
        say=said.append,
        free_slots=read,
    )
    entry = {"kind": "spec", "platforms": [FIRST, SECOND]}
    assert worker.platform_slots(entry) == 2  # at most its platforms
    free[0] = 1
    assert worker.platform_slots(entry) == 1
    free[0] = 0  # every slot busy: still one platform at a time
    assert worker.platform_slots(entry) == 1
    free[0] = -1
    assert worker.platform_slots(entry) == 1
    assert "free slots unknown (OSError)" in said[-1]
    free[0] = 2
    assert worker.platform_slots({"kind": "spec", "platforms": [FIRST]}) == 1
    assert (
        worker.platform_slots({"kind": "components", "platforms": [FIRST, SECOND]}) == 1
    )
    worker.free_slots = None
    assert worker.platform_slots(entry) == 1


def test_free_slots_are_the_declared_ones_less_the_running_dev_runs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import piceli.dev.hosts as hosts
    from piceli.k8s.cli.builder import _free_slots

    running: list[Any] = ["run-1"]

    class Queue:
        def __init__(self, cli: Any) -> None:
            self.cli = cli

        def running(self) -> list[Any]:
            return running

    monkeypatch.setattr(hosts, "DockerQueue", Queue)

    class Host:
        slots = 3

    read = _free_slots(object(), Host())
    assert read is not None and read() == 2
    running.extend(["run-2", "run-3", "run-4"])
    assert read() == 0
    assert _free_slots(None, Host()) is None
