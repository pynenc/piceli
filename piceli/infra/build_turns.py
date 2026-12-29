"""Which waiting image build goes next, and where it is best left (0.146.0).

Three rules the GitOps controller applies to the builds it wants
(:mod:`piceli.infra.remote_builds`), so a build host, whatever its state,
only sees and only gets what they allow:

- **Order.** ``Controller(build_order=("main", "*", "landing"))``: each wanted
  build has the place (:func:`rank`) of the first environment that waits for
  it. Hosts are offered them in that order, and neither a host nor the
  in-cluster fallback starts one while a build of an environment before it
  waits (:func:`ahead`). A build that runs is never stopped for another.
- **Takeover.** A host may take a build over from its running in-cluster Job;
  the Job's work is then lost. :func:`kept` says when the Job is likely to end
  first, from what builds of the same images took in both places (the
  environments' history): the host then leaves it. Without a time for both
  places the host takes it over, as before.
- **Time limit.** A step that was stopped at its limit (:func:`timed_out`) says
  as often "the machine was full" as "it hangs": the build is offered once
  more, in its old place; the second time it fails with ``build-timed-out``.

Importing this module is side-effect free.
"""

from __future__ import annotations

import fnmatch
import statistics
from collections.abc import Iterable, Mapping, Sequence
from typing import Any

#: The code of a build whose step reached its time limit, twice.
TIMED_OUT = "build-timed-out"
#: The codes an environment fails with when an image build failed.
BUILD_FAILED_CODES = frozenset({"component-build-failed", TIMED_OUT})
#: How many of the newest builds of the same images make their usual time.
USUAL_RUNS = 5
#: A wanted build that no step asked about for this long holds no other back.
ASKED_SECONDS = 600.0
#: A host that claims a build within this time of a build before it being
#: asked for has not seen that one yet: its claim is refused. Later it has,
#: and has its own reasons not to take it.
UNSEEN_SECONDS = 120.0
_IMAGE_KINDS = frozenset({"spec", "components"})


def _dict(value: Any) -> dict[str, Any]:
    return dict(value) if isinstance(value, Mapping) else {}


def _minutes(seconds: float) -> str:
    return f"{seconds:.0f} s" if seconds < 90 else f"{seconds / 60:.0f} min"


# ------------------------------------------------------------------- order


def check_order(order: Any, builds: Sequence[str]) -> tuple[str, ...]:
    """The valid ``Controller(build_order=)``.

    :raises ValueError: what is wrong with it.
    """
    what = "Controller(build_order=)"
    if isinstance(order, str) or not isinstance(order, Sequence):
        raise ValueError(
            f'{what} lists environments, first to last: ("main", "*", "landing")'
        )
    found = tuple(order)
    if not all(isinstance(item, str) and item.strip() == item != "" for item in found):
        raise ValueError(f"{what} names environments or patterns of them")
    if len(set(found)) != len(found):
        raise ValueError(f"{what} names one twice")
    if found and "hosts" not in builds:
        raise ValueError(
            f"{what} orders the builds that wait for a build host: it needs "
            'builds=("hosts",) or ("hosts", "cluster")'
        )
    return found


def rank(order: Sequence[str], names: Iterable[str]) -> int:
    """The place of an environment (its ``names``: its own, its group's) in
    ``order``: below 0 before the environments nobody names, which have 0
    (``"*"``), above 0 after them. Its own name counts before a pattern."""
    known = [name for name in names if name]
    middle = order.index("*") if "*" in order else len(order)
    for name in known:
        if name in order:
            return order.index(name) - middle
    for index, pattern in enumerate(order):
        if any(fnmatch.fnmatchcase(name, pattern) for name in known):
            return index - middle
    return 0


def place(entry: Mapping[str, Any]) -> int:
    """The kept :func:`rank` of a wanted build."""
    value = entry.get("rank")
    return value if isinstance(value, int) and not isinstance(value, bool) else 0


def _later(entry: Mapping[str, Any]) -> bool:
    from piceli.infra.remote_builds import LATER_OWNER

    return str(entry.get("owner")).endswith(LATER_OWNER)


def ahead(
    state: Mapping[str, Any], entry: Mapping[str, Any], now: float
) -> dict[str, Any] | None:
    """The build that waits and goes before ``entry`` by the declared order,
    or ``None``. One that runs, on a host or in the cluster, or that no deploy
    waits for, holds nothing back."""
    from piceli.infra.remote_builds import STATE_KEY, live_claim

    found = [
        dict(other)
        for other in (state.get(STATE_KEY) or {}).values()
        if other.get("id") != entry.get("id")
        and place(other) < place(entry)
        and other.get("kind") in _IMAGE_KINDS
        and not other.get("failed")
        and not other.get("fallback")
        and not (_later(other) and not _later(entry))
        and live_claim(other, now) is None
        and now - float(other.get("asked_epoch") or 0) < ASKED_SECONDS
    ]
    if entry.get("kind") not in _IMAGE_KINDS or not found:
        return None
    return min(found, key=lambda i: (place(i), float(i.get("requested_epoch") or 0)))


def described(entry: Mapping[str, Any]) -> str:
    """``the build of main (web, api)``."""
    from piceli.infra.remote_builds import LATER_OWNER

    owner = str(entry.get("owner") or "another environment").removesuffix(LATER_OWNER)
    return f"the build of {owner} ({', '.join(entry.get('images') or ())})"


def _waits_since(entry: Mapping[str, Any]) -> float:
    return max(
        float(entry.get("requested_epoch") or 0),
        float(entry.get("handed_epoch") or 0),
        float(_dict(entry.get("timed_out")).get("epoch") or 0),
    )


def not_yet(
    state: Mapping[str, Any], entry: Mapping[str, Any], host: str, now: float
) -> str | None:
    """Why ``host`` may not claim ``entry`` now, or ``None``: its in-cluster
    Job is likely to end first, or a build before it was just asked for."""
    from piceli.infra.remote_builds import refused

    stays = kept(state, entry, now)
    if stays is not None:
        return stays_text(entry, stays)
    first = ahead(state, entry, now)
    if (
        first is not None
        and now - _waits_since(first) < UNSEEN_SECONDS
        and refused(state, host, first, now) is None
    ):
        return f"{described(first)} goes first (Controller(build_order=))"
    return None


# ---------------------------------------------------------------- takeover


def _samples(state: Mapping[str, Any]) -> list[tuple[str, str, frozenset[str], float]]:
    """``(when, where, images, seconds)`` of the image builds the
    environments' history has a time for: from its start to its end, or a
    build Job's whole time when the builder measured it."""
    from piceli.infra.builds import _epoch

    found = {}
    for runs in _dict(state.get("history")).values():
        for run in runs if isinstance(runs, list) else ():
            # One build gives all its images the same times.
            built: dict[tuple[str, str, str], dict[str, Any]] = {}
            for name, value in _dict(_dict(run).get("builds")).items():
                item = _dict(value)
                if item.get("state") != "done" or name == "mirror":
                    continue
                where = "host" if item.get("via") == "host" else "cluster"
                key = (str(item.get("finished_at")), where, str(item.get("started_at")))
                built.setdefault(key, {})[str(name)] = item
            for (end, where, start), items in built.items():
                measured = [
                    float(time)
                    for item in items.values()
                    if isinstance(
                        time := _dict(item.get("timings")).get("job_seconds"),
                        int | float,
                    )
                ]
                begin, finish = _epoch(start), _epoch(end)
                seconds = 0.0
                if measured:
                    seconds = max(measured)
                elif begin is not None and finish is not None:
                    seconds = finish - begin
                if seconds > 0:
                    found[(end, where, frozenset(items))] = seconds
    return sorted((*key, seconds) for key, seconds in found.items())


def usual_seconds(
    state: Mapping[str, Any], images: Iterable[str]
) -> dict[str, float | None]:
    """What builds of ``images`` usually take on a ``host`` and in the
    ``cluster``: the median of the newest :data:`USUAL_RUNS` of exactly these
    images, else of builds that share one with them; ``None``: not known."""
    wanted = frozenset(images)
    samples = _samples(state)
    found: dict[str, float | None] = {}
    for where in ("host", "cluster"):
        there = [(which, s) for _, place_, which, s in samples if place_ == where]
        same = [s for which, s in there if which == wanted]
        near = [s for which, s in there if which & wanted]
        newest = (same or near)[-USUAL_RUNS:]
        found[where] = statistics.median(newest) if newest else None
    return found


def kept(
    state: Mapping[str, Any], entry: Mapping[str, Any], now: float
) -> dict[str, float] | None:
    """Why ``entry`` stays with its running in-cluster Job, or ``None`` (a
    host may take it over): ``cluster_seconds`` and ``host_seconds`` it
    usually takes there and on a host, and ``left_seconds`` of the Job.

    A Job past its usual time is expected to need as long again as it is late,
    so one that never ends is taken over in the end. One whose pod has not
    started yet has no work to lose."""
    from piceli.infra.cluster_builds import STATE_KEY as JOBS_KEY

    since = _dict(entry.get("fallback")).get("epoch")
    if since is None or entry.get("kind") not in _IMAGE_KINDS:
        return None
    job = _dict((state.get(JOBS_KEY) or {}).get(str(entry.get("id"))))
    if job.get("phase") == "pending":
        return None
    usual = usual_seconds(state, entry.get("images") or ())
    host, cluster = usual["host"], usual["cluster"]
    if host is None or cluster is None:
        return None
    left = abs(cluster - (now - float(since)))
    if left > host:
        return None
    return {
        "cluster_seconds": round(cluster, 1),
        "host_seconds": round(host, 1),
        "left_seconds": round(left, 1),
    }


def stays_text(entry: Mapping[str, Any], stays: Mapping[str, Any]) -> str:
    """Why a host leaves ``entry`` to its Job (the same text at every look)."""
    return (
        f"its Job in the cluster, started at "
        f"{_dict(entry.get('fallback')).get('at')}, is likely to end first: such "
        f"a build takes about {_minutes(float(stays['cluster_seconds']))} there and "
        f"{_minutes(float(stays['host_seconds']))} on a host"
    )


# -------------------------------------------------------------- time limit


def timed_out(steps: Any) -> dict[str, Any] | None:
    """The step that reached its time limit among a failed build's ``steps``:
    ``{"step", "seconds"}``, or ``None``."""
    for item in steps if isinstance(steps, list | tuple) else ():
        step = _dict(item)
        if step.get("state") != "timed-out":
            continue
        name = str(step.get("kind") or "a step")
        if step.get("tool"):
            name += f" ({step['tool']})"
        if step.get("platform") and step["platform"] != "any":
            name += f" for {step['platform']}"
        return {"step": name[:140], "seconds": round(float(step.get("seconds") or 0))}
    return None


def limit_text(found: Mapping[str, Any]) -> str:
    """``command-2 (bash) for linux/amd64 was stopped at its time limit
    (3600 s)``."""
    return f"{found['step']} was stopped at its time limit ({found['seconds']} s)"


__all__ = [
    "BUILD_FAILED_CODES",
    "TIMED_OUT",
    "ahead",
    "check_order",
    "described",
    "kept",
    "limit_text",
    "not_yet",
    "place",
    "rank",
    "stays_text",
    "timed_out",
    "usual_seconds",
]
