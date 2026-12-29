"""One trace per image build: where it ran, how long it waited, its steps (0.142.0).

A build often makes several images (one compile, five images), so it is
described once, on its own: :func:`describe` turns what the controller knows
of an ended build into a plain root span and its children, and
:class:`piceli.gitops.otel.ControllerTelemetry` sends them. Each
``build <image>`` span of a deploy links to the build that made the image.

Times are the recorded ones. Times that come from the build host are kept
inside the time the controller saw the build (asked for, answered), so a
host whose clock is off cannot place a span outside of it.

Importing this module is side-effect free.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

#: A step's state (a receipt's) as a CI/CD task result.
STEP_RESULTS = {
    "succeeded": "success",
    "failed": "failure",
    "timed-out": "timeout",
    "cancelled": "cancellation",
}
#: The exit code of a process killed with SIGKILL: what a memory limit does.
KILLED = 137
_SECOND = 1_000_000_000


@dataclass(frozen=True)
class SpanSpec:
    """One span to send: its ``path`` gives it its id."""

    path: str
    name: str
    start: int
    end: int
    attributes: dict[str, Any] = field(default_factory=dict)
    ok: bool | None = None
    message: str | None = None


def _load(value: Any) -> dict[str, Any]:
    """The machine's load as attributes (none: an older builder image)."""
    from piceli.dev.measure import load_attributes

    return load_attributes("piceli.build.host.load", value)


def _ledger(build: Mapping[str, Any]) -> dict[str, Any]:
    """0.145.0: the cores the build used, and what its machine's ledger says."""
    from piceli.dev.ledger import ledger_attributes, measured_of
    from piceli.dev.measure import cpu_attributes

    return {
        **cpu_attributes("piceli.build.cpu", build.get("cpu")),
        **ledger_attributes(build.get("ledger"), measured_of(build)),
    }


def _memory(prefix: str, value: Any) -> dict[str, Any]:
    from piceli.dev.measure import memory_attributes

    memory = _mapping(value)
    found = memory_attributes(prefix, memory)
    if found and memory.get("shared") is True:
        found[f"{prefix}.shared"] = True
    return found


def _biggest(steps: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """The step that held the most memory, for the root."""

    def peak(step: Mapping[str, Any]) -> int:
        value = _mapping(step.get("memory")).get("peak_bytes")
        return value if isinstance(value, int) else 0

    step = max(steps, key=peak, default=None)
    if step is None or not peak(step):
        return {}
    prefix = "piceli.build.memory"
    return {
        **_memory(prefix, step["memory"]),
        f"{prefix}.step": str(step.get("kind") or "step"),
    }


def _cache(value: Any) -> dict[str, Any]:
    """The cache's check before the build
    (:func:`piceli.infra.remote_builds.build_facts`)."""
    cache = _mapping(value)
    found = {
        f"piceli.build.cache.{key}": cache.get(key)
        for key in (
            "evicted_for", "trimmed_units", "trimmed_bytes", "freed_bytes",
            "used_bytes", "max_bytes", "fs_free_bytes", "fs_low", "over_budget",
        )
    }  # fmt: skip
    found["piceli.build.cache.evicted"] = cache.get("evicted_count")
    found["piceli.build.cache.evicted_units"] = list(cache.get("evicted") or ()) or None
    return found


def _queue(build: Mapping[str, Any]) -> dict[str, Any]:
    """Who was ahead when the build was asked for, and what its host did last
    before it took it (:func:`piceli.infra.remote_builds.queue_ahead`,
    :func:`~piceli.infra.remote_builds.waited_for`)."""
    queue, waited = _mapping(build.get("queue")), _mapping(build.get("waited_for"))
    ahead = [_mapping(item) for item in queue.get("builds") or ()]
    prefix = "piceli.build.queue"
    held = waited.get("hold")
    return {
        f"{prefix}.class": queue.get("class"),
        f"{prefix}.ahead.count": queue.get("count"),
        f"{prefix}.ahead.running": queue.get("running"),
        f"{prefix}.ahead.builds": [
            " ".join(str(i[k]) for k in ("id", "kind", "state", "host") if i.get(k))
            for i in ahead
        ]
        or None,
        f"{prefix}.waited_for.kind": "hold"
        if held
        else "build"
        if waited.get("id")
        else None,
        f"{prefix}.waited_for.build": None if held else waited.get("id"),
        f"{prefix}.waited_for.hold": waited.get("reason") if held else None,
        f"{prefix}.waited_for.requester": held,
        f"{prefix}.waited_for.ended_at": waited.get("at"),
    }


def _mapping(value: Any) -> dict[str, Any]:
    return dict(value) if isinstance(value, Mapping) else {}


def step_result(step: Mapping[str, Any]) -> str:
    """``success``, ``failure`` (the command's own), ``error`` (the machine
    killed it), ``timeout`` or ``cancellation``."""
    found = STEP_RESULTS.get(str(step.get("state") or ""), "error")
    if found == "failure" and step.get("exit_code") == KILLED:
        return "error"
    return found


def build_result(build: Mapping[str, Any]) -> str:
    """The build's ``cicd.pipeline.result``: ``failure`` only when one of its
    own commands failed; anything else that stopped it is an ``error``
    (the engine, a fetch, the disk, a push), a ``timeout`` or a
    ``cancellation``."""
    state = build.get("state")
    if state == "built":
        return "success"
    if state == "cancelled":
        return "cancellation"
    if build.get("early"):
        return "error"  # handed over before its first command
    results = [step_result(step) for step in build.get("steps") or ()]
    for result in ("failure", "timeout", "error"):
        if result in results:
            return result
    return "error"


def describe(
    build: Mapping[str, Any],
    *,
    pipeline: str,
    at: Callable[[Any], int | None],
    now: int,
) -> tuple[SpanSpec, list[SpanSpec]]:
    """The root span and the children of an ended ``build``.

    ``build``: ``id``, ``state`` (``built``, ``failed``, ``cancelled``),
    ``builder`` (``host``, ``cluster-job``), ``host``, ``images`` (name to
    digest, or ``None``), ``platforms``, ``environments``, ``commits``, the
    times ``requested_at``, ``claimed_at``, ``started_at``,
    ``steps_started_at`` and ``finished_at``, the ``steps`` of its receipt,
    for one that failed ``early``, ``cause`` and ``stage``, and for one
    nobody wanted any more ``dropped_at`` and ``dropped_why``. 0.143.0:
    ``host_load`` and ``cache`` (:func:`piceli.infra.remote_builds.build_facts`),
    ``queue`` and ``waited_for`` (what it found before it). 0.146.0:
    ``taken_over``, when a host took it over from its in-cluster Job.
    ``at`` reads a time (nanoseconds, or ``None``).
    """
    finished = min(at(build.get("finished_at")) or now, now)
    requested = at(build.get("requested_at"))
    known = [at(build.get(key)) for key in ("claimed_at", "started_at")]
    first = min([requested or finished, finished])
    if requested is None:
        first = min([finished, *(value for value in known if value is not None)])

    def within(value: int | None, low: int) -> int | None:
        return None if value is None else max(low, min(value, finished))

    claimed = within(known[0], first)
    started = within(known[1], claimed if claimed is not None else first)
    taken = claimed if claimed is not None else started
    result = build_result(build)
    steps = [
        dict(item) for item in build.get("steps") or () if isinstance(item, Mapping)
    ]
    dropped = at(build.get("dropped_at"))
    reused = [s for s in steps if _mapping(s.get("reuse")).get("outcome") == "reused"]
    images = _mapping(build.get("images"))
    commits = _mapping(build.get("commits"))
    run_id = str(build.get("id") or "build")
    host = build.get("host")
    common = {
        "cicd.pipeline.name": pipeline,
        "cicd.pipeline.run.id": run_id,
        "cicd.worker.name": host,
        "piceli.build.id": run_id,
        "piceli.build.host": host,
    }
    failing = (
        next((s for s in reversed(steps) if step_result(s) != "success"), None)
        if result not in ("success", "cancellation")
        else None
    )
    error = None
    if result not in ("success", "cancellation"):
        cause = build.get("cause")
        error = (
            f"build-{cause}"
            if build.get("early") and cause
            else "killed"
            if failing is not None and failing.get("exit_code") == KILLED
            else "timeout"
            if result == "timeout"
            else "command-failed"
            if result == "failure"
            else "build-failed"
        )
    root = SpanSpec(
        "root",
        f"BUILD {pipeline.partition('/')[0]}",
        first,
        finished,
        {
            **common,
            "cicd.pipeline.action.name": "BUILD",
            "cicd.pipeline.result": result,
            "error.type": error,
            "piceli.build.builder": build.get("builder"),
            "piceli.build.platforms": [str(p) for p in build.get("platforms") or ()],
            "piceli.build.images": sorted(images),
            "piceli.image.digests": [
                f"{name}={digest}" for name, digest in sorted(images.items()) if digest
            ],
            "piceli.build.environments": [
                str(name) for name in build.get("environments") or ()
            ],
            "piceli.build.queue.wait": round((taken - first) / _SECOND, 3)
            if requested is not None and taken is not None
            else None,
            "piceli.build.steps": len(steps),
            "piceli.build.steps.reused": len(reused),
            "piceli.build.failed_step": failing.get("kind") if failing else None,
            "piceli.build.stopped_step": next(
                (
                    s.get("kind")
                    for s in reversed(steps)
                    if s.get("state") == "cancelled"
                ),
                None,
            )
            if result == "cancellation"
            else None,
            **_biggest(steps),
            **_load(build.get("host_load")),
            **_ledger(build),
            **_cache(build.get("cache")),
            **_queue(build),
            "piceli.build.takeover.job_seconds": _mapping(build.get("taken_over")).get(
                "job_seconds"
            ),
            "piceli.build.stage": build.get("stage") if result != "success" else None,
            "piceli.build.dropped": build.get("dropped_why"),
            "piceli.build.dropped_at": build.get("dropped_at"),
            "piceli.build.stop.seconds": None
            if dropped is None
            else round(max(0, finished - dropped) / _SECOND, 3),
            "piceli.sources": sorted(commits),
            "piceli.source.revisions": [str(commits[n]) for n in sorted(commits)],
        },
        ok=None if result == "cancellation" else result == "success",
        message=error,
    )
    children: list[SpanSpec] = []

    def child(path: str, name: str, start: int, end: int, **more: Any) -> None:
        outcome = more.pop("result", "success")
        attributes = {
            **common,
            "cicd.pipeline.task.name": name,
            "cicd.pipeline.task.run.id": f"{run_id}/{path}",
            "cicd.pipeline.task.run.result": outcome,
            **more.pop("attributes", {}),
        }
        ok = None if outcome in ("cancellation", "skip") else outcome == "success"
        children.append(
            SpanSpec(
                path, name, start, max(start, end), attributes, ok,
                attributes.get("error.type"),
            )
        )  # fmt: skip

    if requested is not None and taken is not None:
        child("queue", "queue", first, taken)
    base = within(at(build.get("steps_started_at")), started or taken or first)
    measured = base is not None and all("start_seconds" in step for step in steps)
    if base is not None and started is not None and base > started:
        child("fetch", "fetch", started, base)
    last = _step_spans(
        steps, base or started or taken or first, measured, finished, child
    )
    if result == "success" and measured and steps and finished > last:
        child("deliver", "deliver", last, finished)
    return root, children


_WAITED = "piceli.build.step.waited"


def _waited(reuse: Mapping[str, Any]) -> dict[str, Any]:
    """0.149.0: the run whose output the step waited for, how long, and what
    that gave (:data:`piceli.infra.remote_builds.WAITED`)."""
    run, seconds = reuse.get("waited_for"), reuse.get("waited_seconds")
    if not run or not isinstance(seconds, int | float):
        return {}
    return {
        f"{_WAITED}.for": run,
        f"{_WAITED}.seconds": seconds,
        f"{_WAITED}.outcome": reuse.get("waited_outcome"),
    }


def _step_spans(
    steps: Sequence[Mapping[str, Any]],
    base: int,
    measured: bool,
    finished: int,
    child: Callable[..., None],
) -> int:
    """A child per step; when the last one ended.

    A step without its start (an older builder image) follows the one before
    it on the same platform, and says so (``piceli.build.step.start_estimated``).
    """
    ends: dict[str, int] = {}
    last = base
    for index, step in enumerate(steps):
        kind = str(step.get("kind") or "step")
        platform = str(step.get("platform") or "any")
        offset = step.get("start_seconds")
        begin = (
            base + round(float(offset) * _SECOND)
            if isinstance(offset, int | float)
            else ends.get(platform, ends.get("any", base))
        )
        begin = min(begin, finished)
        end = min(begin + round(float(step.get("seconds") or 0) * _SECOND), finished)
        ends[platform] = max(end, ends.get(platform, base))
        last = max(last, end)
        reuse = _mapping(step.get("reuse"))
        cold = _mapping(step.get("cache"))
        result = step_result(step)
        waited = _waited(reuse)
        if waited:
            # 0.149.0: the wait for a run that made the step's output. A step
            # that took it started with the wait; one that built, after it.
            pause = round(float(waited[f"{_WAITED}.seconds"]) * _SECOND)
            before = begin if reuse.get("outcome") == "reused" else begin - pause
            child(
                f"step/{index}/wait",
                "wait",
                max(base, before),
                min(before + pause, finished),
                attributes={
                    "piceli.build.platform": platform,
                    "piceli.build.wait.step": kind,
                    **waited,
                },
            )
        child(
            f"step/{index}",
            kind,
            begin,
            end,
            result=result,
            attributes={
                "cicd.pipeline.task.type": "build",
                "piceli.build.platform": platform,
                "piceli.build.step.kind": kind.rpartition("-")[0]
                if kind.rpartition("-")[2].isdigit()
                else kind.partition("-")[0],
                "piceli.build.step.tool": step.get("tool"),
                "piceli.build.step.seconds": step.get("seconds"),
                "piceli.build.step.exit_code": step.get("exit_code"),
                "piceli.build.step.reuse": reuse.get("outcome"),
                "piceli.build.step.reuse.name": reuse.get("name"),
                **waited,
                "piceli.build.step.start_estimated": None if measured else True,
                "piceli.build.step.cache.cold.cause": cold.get("cold"),
                "piceli.build.step.cache.cold.evicted_for": cold.get("evicted_for"),
                "piceli.build.step.cache.cold.evicted_at": cold.get("evicted_at"),
                **_memory("piceli.build.step.memory", step.get("memory")),
                "error.type": None
                if result in ("success", "cancellation")
                else "killed"
                if step.get("exit_code") == KILLED
                else str(step.get("state") or "error"),
            },
        )
    return last


__all__ = ["SpanSpec", "build_result", "describe", "step_result"]
