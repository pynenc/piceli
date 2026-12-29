"""Each environment's deploy history, as the composition controller publishes it.

The controller keeps two records of a deploy:

- its own **event** per deploy step (in its state, bounded per environment):
  the trigger, the revision and followed refs, the environment's plan hash,
  who approved it (``via``: ``cli``, ``ui`` or ``policy``), which components
  were built, rolled or unchanged with their digests, the verification and
  the failure (a registered code and the scrubbed, bounded build log tail);
- the deploy **run journal** of every run (``piceli.deploy-run.v1``, under
  ``<state_dir>/pipelines/…/runs/``), with its stages, plan, checks and
  failure; ``deleted`` (the objects its prune removed) and
  ``kept_orphaned`` (the claims, Secrets and retained objects it kept, each
  with the ``kubectl`` command deleting it) come from its plan.

:func:`history` joins both into ``piceli.gitops-history.v1``: per
environment, its runs newest first, with each stage's and build's
``started_at`` and ``finished_at`` (0.16.0), and its stops, starts and
teardown as entries of their own ``kind`` (``stop``, ``start``,
``teardown``; a run's ``kind`` is ``run``). The schema changes only
additively within v1: fields are added, never removed or renamed. A run journal without an event (a run
recorded before 0.14.6) is still listed; an event without a run (a build
that failed before the deploy) is listed too. The document holds commit ids,
hashes, digests, object kinds and names, registered codes, check names with
their short detail line and timings: never a field value, a Secret, a
kubeconfig or process output beyond the build log tail the status already
publishes. It is bounded (:data:`MAX_RUNS` per environment and
:data:`MAX_BYTES` in all) so it fits one ConfigMap, which the in-cluster UI
reads (``piceli-gitops-history``; see :mod:`piceli.gitops.state`).

Importing this module is side-effect free.
"""

from __future__ import annotations

import json
from collections.abc import Iterable, Mapping
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

SCHEMA = "piceli.gitops-history.v1"
#: Runs listed per environment (the newest).
MAX_RUNS = 20
#: Controller events kept per environment in its state.
MAX_EVENTS = 30
#: Upper bound of the serialized document (a ConfigMap holds at most 1 MiB).
MAX_BYTES = 600_000
#: Changed objects listed per run (``changes_total`` is always complete).
MAX_CHANGES = 50
#: Characters of a failure's log tail kept in the history.
MAX_TAIL = 2000
#: Characters of a check's detail line kept.
MAX_DETAIL = 300

_SUCCEEDED = {"ready", "verified"}


def _dict(value: Any) -> dict[str, Any]:
    return dict(value) if isinstance(value, Mapping) else {}


def _text(value: Any, limit: int = 256) -> str | None:
    return value[:limit] if isinstance(value, str) and value else None


def _provenance(value: Any) -> dict[str, Any] | None:
    """A component's provenance in a history entry (0.22.0): bounded."""
    item = _dict(value)
    if not item.get("host"):
        return None
    found: dict[str, Any] = {
        key: _text(item.get(key), 300)
        for key in (
            "builder",
            "host",
            "node",
            "builder_image",
            "started_at",
            "finished_at",
        )
        if _text(item.get(key), 300)
    }
    commits = _dict(item.get("commits"))
    if commits:
        found["commits"] = {
            str(k)[:64]: str(v)[:64] for k, v in sorted(commits.items())[:20]
        }
    toolchains = _dict(item.get("toolchains"))
    if toolchains:
        found["toolchains"] = {
            str(k)[:64]: str(v)[:200] for k, v in sorted(toolchains.items())[:20]
        }
    # 0.89.0: a derived image's base, the files it added and its layer.
    base = _dict(item.get("derived_from"))
    if base.get("digest"):
        found["derived_from"] = {
            "image": str(base.get("image") or "")[:64],
            "digest": str(base["digest"])[:80],
        }
    files = _dict(item.get("files"))
    if files:
        found["files"] = {
            str(k)[:300]: str(v)[:80] for k, v in sorted(files.items())[:50]
        }
    if _text(item.get("layer"), 80):
        found["layer"] = _text(item.get("layer"), 80)
    return found


def _current_for(item: Mapping[str, Any]) -> dict[str, str]:
    """The source commits a component's image stands for in this run (0.86.0):
    ``{source: commit}`` of every source the image reads, at the run's commit.

    The image is the one whose inputs (its change key) match those commits, so
    an image built at an older commit that did not change since still stands
    for the run's. ``commit`` and ``provenance.commits`` stay where it was
    built. Empty while the component has no image yet."""
    if not item.get("digest"):
        return {}
    sources = _dict(item.get("sources"))
    return {str(k)[:64]: str(v)[:64] for k, v in sorted(sources.items())[:20] if v}


#: File-mapping layers kept per component (0.83.0).
MAX_LAYERS = 16


def _image_of(value: Any) -> dict[str, str] | None:
    """A component's image (0.83.0): ``{"repository", "reference"}`` from a
    pull reference pinned by digest (``host/repository@sha256:...``); none
    when it is not one (never invented)."""
    reference = _text(value, 300)
    if not reference or "@sha256:" not in reference:
        return None
    where = reference.rsplit("@", 1)[0]
    path = where.partition("/")[2] or where
    head, _, last = path.rpartition("/")
    repository = f"{head}/{last.split(':')[0]}" if head else last.split(":")[0]
    return {"repository": repository[:200], "reference": reference}


#: Platforms whose layers one component keeps (0.84.0).
MAX_LAYER_PLATFORMS = 4


def _layers(value: Any, platform: str = "") -> list[dict[str, str]]:
    """The layer of each file mapping (0.83.0): bounded, text clipped.

    0.84.0: each also names its ``platform`` (``platform`` here, else the
    item's own) when there is one; a single-platform image has none.
    """
    found = []
    for item in value if isinstance(value, list) else ():
        item = _dict(item)
        mapping, digest = _text(item.get("mapping"), 200), _text(item.get("digest"), 80)
        where = platform or _text(item.get("platform"), 32)
        if mapping and digest:
            found.append(
                {
                    **({"platform": where} if where else {}),
                    "mapping": mapping,
                    "digest": digest,
                }
            )
    return found[:MAX_LAYERS]


def _platform_layers(name: str, images: Mapping[str, Any]) -> list[dict[str, str]]:
    """The layers of component ``name`` (0.84.0): its own image's, and each
    platform image's (``name/linux-amd64``, ...) of a multi-platform build;
    at most :data:`MAX_LAYER_PLATFORMS` platforms, :data:`MAX_LAYERS` each."""
    from piceli.pipeline.summary import split_image_key

    by_platform: dict[str, list[dict[str, str]]] = {
        "": _layers(_dict(images.get(name)).get("layers"))
    }
    for key, value in sorted(images.items()):
        image, platform = split_image_key(str(key))
        if platform and image == name:
            by_platform[platform] = _layers(_dict(value).get("layers"), platform)
    found: list[dict[str, str]] = list(by_platform.pop(""))
    for platform in sorted(by_platform)[:MAX_LAYER_PLATFORMS]:
        found.extend(by_platform[platform])
    return found


_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)


def _when(value: Any) -> datetime:
    """An ISO timestamp (``Z`` or offset, any precision); the epoch when unreadable."""
    if not isinstance(value, str) or not value:
        return _EPOCH
    try:
        found = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return _EPOCH
    return found if found.tzinfo else found.replace(tzinfo=UTC)


def _span(started: Any, finished: Any) -> dict[str, Any]:
    """``{started_at, finished_at, seconds}`` of two ISO timestamps."""
    begin, end = _when(started), _when(finished)
    seconds = (
        round(max(0.0, (end - begin).total_seconds()), 3)
        if begin != _EPOCH and end != _EPOCH
        else None
    )
    return {
        "started_at": _text(started, 40),
        "finished_at": _text(finished, 40),
        "seconds": seconds,
    }


_BUILD_STATES = {"done", "failed", "cached", "running"}


#: 0.125.0: the state of an image that no workload uses, while it builds after
#: the deploy (``Environment(early_apply=True)``).
LATER = "building-later"


def _builds(value: Any) -> dict[str, dict[str, Any]]:
    """Per-build ``started_at``, ``finished_at`` and ``state`` (0.16.0)."""
    found: dict[str, dict[str, Any]] = {}
    for name, item in _dict(value).items():
        entry = _dict(item)
        if not isinstance(name, str) or not _text(entry.get("started_at"), 40):
            continue
        state = entry.get("state")
        found[name] = {
            "started_at": _text(entry.get("started_at"), 40),
            "finished_at": _text(entry.get("finished_at"), 40),
            "state": state if state in _BUILD_STATES else None,
        }
        if _text(entry.get("host"), 64):  # 0.31.0: the machine that built it
            found[name]["host"] = _text(entry.get("host"), 64)
        if entry.get("via") == "host":  # 0.31.0: delivered by a build host
            found[name]["via"] = "host"
        timings = _dict(entry.get("timings"))
        if timings:  # 0.17.0: only when the builder reported them
            found[name]["timings"] = {
                key: float(value)
                for key, value in timings.items()
                if key in _TIMINGS and isinstance(value, int | float)
            }
            found[name]["shared_with"] = [
                str(item) for item in entry.get("shared_with") or () if _text(item, 80)
            ][:20]
        steps = _steps(entry.get("steps"))
        if steps:  # 0.75.0: each step's seconds (a spec build's first image)
            found[name]["steps"] = steps
    return found


#: Steps kept per build (0.75.0).
MAX_STEPS = 64


def _steps(value: Any) -> list[dict[str, Any]]:
    """A build's steps (0.75.0), bounded: ``platform``, ``kind``, ``tool``,
    ``state``, ``exit_code``, ``seconds`` and (0.78.0) ``start_seconds``,
    as a host build's receipt."""
    found = []
    for item in value if isinstance(value, list | tuple) else ():
        if not isinstance(item, Mapping) or not _text(item.get("kind"), 64):
            continue
        seconds = item.get("seconds")
        step: dict[str, Any] = {
            "platform": _text(item.get("platform"), 32),
            "kind": _text(item.get("kind"), 64),
            "state": _text(item.get("state"), 32),
            "seconds": round(float(seconds), 3)
            if isinstance(seconds, int | float) and not isinstance(seconds, bool)
            else None,
        }
        if _text(item.get("tool"), 64):
            step["tool"] = _text(item.get("tool"), 64)
        code = item.get("exit_code")
        if isinstance(code, int) and not isinstance(code, bool):
            step["exit_code"] = code
        start = item.get("start_seconds")
        if isinstance(start, int | float) and not isinstance(start, bool):
            step["start_seconds"] = round(float(start), 3)
        found.append(step)
    return found[:MAX_STEPS]


_TIMINGS = (
    "commands_seconds",
    "assemble_seconds",
    "push_seconds",
    # 0.23.0: a build Job's whole time, its wait to start, its source fetch.
    "job_seconds",
    "start_seconds",
    "fetch_seconds",
)


# ------------------------------------------------------------------ events


def component_entry(item: Mapping[str, Any], built: bool) -> dict[str, Any]:
    """An event's entry of one component (its status entry after the step)."""
    entry: dict[str, Any] = {
        "source": _text(item.get("source")),
        "commit": _text(item.get("commit"), 64),
        "digest": _text(item.get("digest"), 80),
        "state": _text(item.get("state"), 32),
        "built": built,
    }
    image = _image_of(item.get("image"))
    if image:
        # Added in 0.83.0: the image's repository and pinned reference.
        entry["image"] = image
    current = _current_for(item)
    if current:
        # Added in 0.86.0: the commits this run's image stands for.
        entry["current_for"] = current
    platforms = _dict(item.get("platforms"))
    if platforms:
        # Added in 0.74.0: an image built for several platforms is one
        # OCI index; each platform's manifest.
        entry["media_type"] = _text(item.get("media_type"), 80)
        entry["platforms"] = {
            str(k)[:32]: str(v)[:80] for k, v in sorted(platforms.items())[:8]
        }
    built_on = _provenance(item.get("provenance"))
    if built_on:
        # Added in 0.22.0: where the image was built.
        entry["provenance"] = built_on
    base = _dict(item.get("derived_from"))
    if base.get("digest"):
        # Added in 0.89.0: a derived image's base, pinned by digest.
        entry["derived_from"] = {
            "image": _text(base.get("image"), 64),
            "digest": _text(base.get("digest"), 80),
        }
    return entry


def complete(
    state: Mapping[str, Any],
    env: str,
    revision: Mapping[str, str],
    items: Mapping[str, Mapping[str, Any]],
    builds: Mapping[str, Any] | None = None,
) -> None:
    """0.125.0: the images that the deploys of ``revision`` did not wait for:
    put them (or that they failed) in the events of those deploys, where a
    release looks for them."""
    for entry in _dict(state.get("history")).get(env) or ():
        if not isinstance(entry, dict) or entry.get("revision") != dict(revision):
            continue
        components = _dict(entry.get("components"))
        for name, item in items.items():
            old = components.get(name)
            if not isinstance(old, dict) or old.get("state") != LATER:
                continue
            found = component_entry(item, bool(item.get("digest")))
            old.update({k: v for k, v in found.items() if v is not None})
            kind = "built" if item.get("digest") else item.get("state")
            if kind in {"built", "failed"}:  # given up (superseded) is neither
                entry[kind] = sorted({*(entry.get(kind) or ()), name})
            if (builds or {}).get(name):
                entry["builds"] = {
                    **_dict(entry.get("builds")),
                    **_builds({name: _dict(builds).get(name)}),
                }


def event(
    record: Mapping[str, Any],
    *,
    started_at: str,
    finished_at: str,
    trigger: str | None,
    approval: Mapping[str, Any] | None,
    outcome: Any,
    built: Iterable[str],
    builds: Mapping[str, Mapping[str, Any]] | None = None,
    cycle: Mapping[str, Any] | None = None,
    chart_run: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """The controller's event of one deploy step of ``record`` (its env record
    after the step). ``outcome`` is the step's
    :class:`~piceli.gitops.ports.EnvOutcome` (``None`` when the step raised).
    ``builds`` (0.16.0): each image or component the step built or mirrored,
    with its ``started_at``, ``finished_at`` and ``state``. ``cycle``
    (0.28.0): the step's cycle record (:mod:`piceli.cycle.record`, bounded).
    ``chart_run`` (0.134.0): the run of a chart environment
    (:func:`piceli.infra.chart_env.deploy`), which has no run journal: its
    ``chart``, ``plan`` and ``checks`` are kept in the event.
    """
    components = _dict(record.get("components"))
    built_set = set(built)
    entries: dict[str, dict[str, Any]] = {}
    for name, value in sorted(components.items()):
        entries[str(name)] = component_entry(_dict(value), name in built_set)
    state = str(record.get("state") or "unknown")
    if state == "deployed" and record.get("health") == "degraded":
        state = "degraded"
    via = _dict(approval).get("via") if approval else None
    found: dict[str, Any] = {
        "kind": "run",
        "started_at": started_at,
        "finished_at": finished_at,
        "trigger": _text(trigger),
        "state": state,
        "action": _text(record.get("last_action"), 32)
        if state in {"deployed", "degraded"}
        else None,
        "reason": _text(record.get("reason"), 64),
        "revision": {str(k): str(v) for k, v in _dict(record.get("revision")).items()},
        "refs": {str(k): str(v) for k, v in _dict(record.get("refs")).items()},
        "namespace": _text(record.get("namespace"), 63),
        "plan_hash": _text(getattr(outcome, "plan_hash", None), 80),
        "combined_hash": _text(getattr(outcome, "combined_hash", None), 80),
        "run_id": _text(getattr(outcome, "run_id", None), 64),
        "approved_by": {
            "via": via if via in {"cli", "ui", "policy"} else "request",
            "at": _text(_dict(approval).get("at"), 32),
        }
        if approval
        else None,
        "components": entries,
        "built": sorted(built_set & set(entries)),
        "rolled": sorted(
            k for k, v in entries.items() if v["state"] in {"synced", "rolling"}
        )
        if state == "deployed"
        else [],
        "unchanged": sorted(k for k, v in entries.items() if v["state"] == "unchanged"),
        "failed": sorted(k for k, v in entries.items() if v["state"] == "failed"),
        "builds": _builds(builds),
    }
    if cycle:
        found["cycle"] = dict(cycle)
    if chart_run:
        found.update(_chart_run(chart_run, applied=found["action"] == "deployed"))
    waited = _dict(approval).get("requested_at") if approval else None
    if isinstance(waited, str) and _dict(approval).get("at"):
        # 0.16.0: from the plan waiting for approval to the owner's approval.
        found["approval_wait"] = _span(waited, str(_dict(approval)["at"]))
        if _dict(approval).get("approval_violations"):  # 0.147.0: why it waited
            found["approval_wait"]["violations"] = list(
                _dict(approval)["approval_violations"]
            )
    if state == "approval-required" and record.get("approval_violations"):
        found["approval_violations"] = list(record["approval_violations"])
    verification = _dict(record.get("verification"))
    if verification and str(verification.get("at") or "") >= started_at:
        found["verification"] = verification
    attempts = _attempts(record.get("failed_attempts"))
    if attempts and state not in {"failed", "retrying"}:
        # Failed attempts of this revision before this step (0.14.7): a retry
        # that succeeded keeps the earlier build's log tail.
        found["failed_attempts"] = attempts
    elif state == "failed" and len(attempts) > 1:
        # 0.41.0: the step that failed for good also keeps the attempts
        # before it (the last one is this step's ``failure``).
        found["failed_attempts"] = attempts[:-1]
    failure = _dict(record.get("failure"))
    if state in {"failed", "retrying"} and (failure or record.get("failed_stage")):
        found["failure"] = {
            key: failure[key]
            for key in ("kept_job", "denied", "refused", "host")
            if key in failure
        }
        # 0.41.0: the stage it failed in: a build host's (fetch, build,
        # push), else the step's (gitops show printed "stage None").
        stage = failure.get("stage") or record.get("failed_stage")
        if isinstance(stage, str) and stage:
            found["failure"]["stage"] = _text(stage, 32)
        tail = failure.get("log_tail")
        if isinstance(tail, str) and tail:
            found["failure"]["log_tail"] = tail[-MAX_TAIL:]
    if state == "failed" and record.get("stopped"):
        # 0.41.0: why it was not retried (``same-failure``).
        found["stopped"] = _text(record.get("stopped"), 32)
    return found


def _chart_run(run: Mapping[str, Any], *, applied: bool) -> dict[str, Any]:
    """``chart`` and ``run`` (plan, checks, deleted) of a chart step's event."""
    from piceli.gitops.ports import chart_fields

    chart = chart_fields(run.get("chart"))
    kept = _from_summary({"plan": run.get("plan"), "checks": run.get("checks")})
    found = {key: kept[key] for key in ("plan", "checks") if kept[key]}
    if applied and kept["plan"]:
        # The changes are bounded, so they may be fewer than the total.
        found["deleted"] = [
            {"kind": item["kind"], "name": item["name"]}
            for item in kept["plan"]["changes"]
            if item["operation"] == "delete"
        ]
    if found.get("plan"):
        total = _dict(run.get("plan")).get("changes_total")
        if type(total) is int:
            found["plan"]["changes_total"] = total
    return {
        **({"chart": chart} if chart is not None else {}),
        **({"run": found} if found else {}),
    }


#: Failed attempts listed per run, and the characters of each log tail.
MAX_ATTEMPTS = 3


def _attempts(value: Any) -> list[dict[str, Any]]:
    """A record's ``failed_attempts``, bounded (code, time, log tail, kept Job)."""
    found = []
    for item in value if isinstance(value, list) else []:
        if not isinstance(item, Mapping):
            continue
        entry: dict[str, Any] = {
            "attempt": item.get("attempt")
            if isinstance(item.get("attempt"), int)
            else None,
            "at": _text(item.get("at"), 32),
            "reason": _text(item.get("reason"), 64),
        }
        tail = item.get("log_tail")
        if isinstance(tail, str) and tail:
            entry["log_tail"] = tail[-MAX_TAIL:]
        if isinstance(item.get("kept_job"), str):
            entry["kept_job"] = _text(item["kept_job"], 253)
        if isinstance(item.get("stage"), str):
            entry["stage"] = _text(item["stage"], 32)  # 0.41.0
        found.append(entry)
    return found[-MAX_ATTEMPTS:]


#: Kinds of lifecycle entries (0.16.0), listed next to the runs.
LIFECYCLE = ("stop", "start", "teardown")
#: Torn-down environments whose entries the history keeps.
MAX_REMOVED = 20


def lifecycle(
    kind: str,
    *,
    at: str,
    started_at: str | None = None,
    state: str,
    by: str | None = None,
    via: str | None = None,
    reason: str | None = None,
    namespace: Any = None,
    cluster: Any = None,
) -> dict[str, Any]:
    """The controller's event of a stop, start or teardown of an environment.

    ``state``: ``stopped``, ``started``, ``removed`` or ``failed``; ``by``
    (``declared``, ``requested``, ``idle``, ``removed``) and ``via``
    (``cli``, ``ui``, ``declaration``, ``controller``) say who asked.
    """
    if kind not in LIFECYCLE:
        raise ValueError(f"unknown lifecycle kind {kind!r}")
    return {
        "kind": kind,
        "at": at,
        "started_at": started_at or at,
        "finished_at": at,
        "state": state,
        "by": _text(by, 32),
        "via": _text(via, 32),
        "reason": _text(reason, 64),
        "namespace": _text(namespace, 63),
        **({"cluster": _text(cluster, 63)} if cluster else {}),
    }


def remember(state: dict[str, Any], env: str, entry: Mapping[str, Any]) -> None:
    """Append ``entry`` to ``env``'s events in the controller state (bounded)."""
    events = state.setdefault("history", {})
    kept = [item for item in events.get(env) or [] if isinstance(item, Mapping)]
    kept.append(dict(entry))
    events[env] = kept[-MAX_EVENTS:]


def forget_gone(state: dict[str, Any], envs: Iterable[str]) -> None:
    """Drop the events of environments that are gone from the state.

    An environment whose last event is its teardown keeps its events (0.16.0;
    the newest :data:`MAX_REMOVED` of them), so the history shows it removed.
    """
    events = state.get("history")
    if not isinstance(events, dict):
        return
    keep = set(envs)
    removed = []
    for name in [name for name in events if name not in keep]:
        last = (events[name] or [{}])[-1]
        if isinstance(last, Mapping) and last.get("kind") == "teardown":
            removed.append((str(last.get("at") or ""), name))
        else:
            del events[name]
    for _, name in sorted(removed, reverse=True)[MAX_REMOVED:]:
        del events[name]


def removed_envs(state: Mapping[str, Any], envs: Iterable[str]) -> list[str]:
    """Environments not in ``envs`` whose events end with their teardown."""
    events = state.get("history")
    if not isinstance(events, Mapping):
        return []
    keep = set(envs)
    return sorted(
        name
        for name, items in events.items()
        if name not in keep
        and isinstance(items, list)
        and items
        and isinstance(items[-1], Mapping)
        and items[-1].get("kind") == "teardown"
    )


# -------------------------------------------------------------------- runs


def run_dirs(state_dir: Path, env: str, namespace: str | None) -> list[Path]:
    """The run journal directories of ``env`` under the controller's state.

    A named environment's pipeline state is ``pipelines/<env>/…``; a branch
    environment's is ``pipelines/<rule>/branches/<namespace>/``.
    """
    root = state_dir / "pipelines"
    found: list[Path] = []
    named = root / env
    if named.is_dir():
        found += [
            path
            for path in sorted(named.rglob("runs"))
            if path.is_dir() and "branches" not in path.relative_to(named).parts
        ]
    if namespace and root.is_dir():
        for rule in sorted(root.iterdir()):
            candidate = rule / "branches" / namespace / "runs"
            if candidate.is_dir():
                found.append(candidate)
    return found


class RunReader:
    """Reads run journals into history entries, cached by file identity."""

    def __init__(self) -> None:
        self._cache: dict[Path, tuple[tuple[int, int], dict[str, Any] | None]] = {}

    def runs(self, directories: Iterable[Path]) -> list[dict[str, Any]]:
        """Every readable run of ``directories``, newest first."""
        found: list[dict[str, Any]] = []
        seen: set[Path] = set()
        for directory in directories:
            for path in sorted(directory.glob("*.json")):
                seen.add(path)
                entry = self._read(path)
                if entry is not None:
                    found.append(entry)
        for stale in [path for path in self._cache if path not in seen]:
            del self._cache[stale]
        found.sort(key=lambda item: _when(item.get("started_at")), reverse=True)
        return found

    def _read(self, path: Path) -> dict[str, Any] | None:
        try:
            stat = path.stat()
        except OSError:
            return None
        key = (stat.st_mtime_ns, stat.st_size)
        cached = self._cache.get(path)
        if cached is not None and cached[0] == key:
            return cached[1]
        entry = run_entry(path)
        self._cache[path] = (key, entry)
        return entry


def run_entry(path: Path) -> dict[str, Any] | None:
    """One run journal as a history entry, or ``None`` when unreadable."""
    from piceli.pipeline.journal import RUN_SCHEMA, Run
    from piceli.pipeline.summary import build

    try:
        data = json.loads(path.read_text())
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict) or data.get("schema") != RUN_SCHEMA:
        return None
    try:
        summary = build(Run(path, data), path.parent.parent)
    except Exception:  # a malformed journal never breaks the history
        return None
    return _from_summary(summary)


def _from_summary(summary: Mapping[str, Any]) -> dict[str, Any]:
    plan = _dict(summary.get("plan"))
    changes = [_dict(item) for item in plan.get("changes") or ()]
    checks = _dict(summary.get("checks"))
    failure = _dict(summary.get("failure"))
    stages = {
        str(name): {
            key: value
            for key, value in _dict(stage).items()
            if key in {"state", "seconds", "reason", "started_at", "finished_at"}
        }
        for name, stage in _dict(summary.get("stages")).items()
    }
    applied = _dict(stages.get("apply")).get("state") == "done"
    # 0.16.0: the apply's deletes and the automatic rollback as stages.
    prune = _dict(summary.get("prune"))
    if prune.get("started_at"):
        stages["prune"] = {
            "state": "done" if applied else "failed",
            **_span(prune.get("started_at"), prune.get("finished_at")),
        }
    rolled = _dict(checks.get("rollback"))
    if rolled.get("started_at"):
        stages["rollback"] = {
            "state": "done"
            if rolled.get("state") == "ready"
            else str(rolled.get("state") or "failed"),
            **_span(rolled.get("started_at"), rolled.get("finished_at")),
            **({"reason": rolled["reason"]} if rolled.get("reason") else {}),
        }
    return {
        "run_id": summary.get("run_id"),
        "run_state": summary.get("state"),
        # What the run's prune deleted (once applied) and kept, with the
        # command deleting each kept object.
        "deleted": [
            {"kind": item.get("kind"), "name": item.get("name")}
            for item in changes
            if item.get("operation") == "delete"
        ][:MAX_CHANGES]
        if applied
        else [],
        "kept_orphaned": [
            {
                key: _dict(item).get(key)
                for key in ("kind", "name", "namespace", "why", "command")
            }
            for item in plan.get("kept_orphaned") or ()
        ][:MAX_CHANGES],
        **(
            {"expected_not_ready": summary["expected_not_ready"]}
            if summary.get("expected_not_ready")
            else {}
        ),
        "started_at": summary.get("created_at"),
        "finished_at": summary.get("finished_at") or summary.get("updated_at"),
        "combined_hash": summary.get("combined_hash"),
        "release": summary.get("release"),
        "sources": {
            str(name): {
                "commit": _dict(value).get("commit"),
                **({"ref": _dict(value)["ref"]} if _dict(value).get("ref") else {}),
            }
            for name, value in _dict(summary.get("sources")).items()
        },
        "images": {
            str(name): {
                key: value
                for key, value in _dict(item).items()
                if key in {"reference", "config_digest", "size_bytes", "layers"}
            }
            for name, item in _dict(summary.get("images")).items()
        },
        "plan": {
            "counts": _dict(plan.get("counts")),
            "changes": [
                {
                    "operation": item.get("operation"),
                    "kind": item.get("kind"),
                    "name": item.get("name"),
                }
                for item in changes[:MAX_CHANGES]
            ],
            "changes_total": len(changes),
        }
        if plan
        else None,
        "checks": {
            "passed": checks.get("passed"),
            "results": [
                {
                    key: (
                        value[:MAX_DETAIL]
                        if key == "detail" and isinstance(value, str)
                        else value
                    )
                    for key, value in _dict(item).items()
                    if key in {"name", "type", "passed", "code", "detail", "duration"}
                }
                for item in checks.get("results") or ()
            ],
            **(
                {"rollback": _dict(checks.get("rollback"))}
                if checks.get("rollback")
                else {}
            ),
        }
        if checks
        else None,
        "failure": {
            key: failure[key]
            for key in (
                "stage",
                "state",
                "reason",
                "message",
                "category",
                "failed_checks",
            )
            if key in failure
        }
        if failure
        else None,
        "stages": stages,
        "seconds": summary.get("seconds"),
        "policy": summary.get("approved_by") == "policy",
        "approved_at": summary.get("approved_at") or summary.get("created_at"),
        "builds": {
            str(name): {
                "started_at": _dict(item).get("started_at"),
                "finished_at": _dict(item).get("finished_at"),
                "state": "cached" if _dict(item).get("cached") else "done",
            }
            for name, item in _dict(summary.get("builds")).items()
        },
        "reason": summary.get("reason"),
    }


# ------------------------------------------------------------------ joined


def _components(
    components: Mapping[str, Any],
    images: Mapping[str, Any],
    revision: Mapping[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """The entry's components. 0.83.0: each gains ``image`` (the event's, else
    the run's reference) and ``layers`` (the run's, one per file mapping),
    joined by name (a multi-platform build's ``name/<platform>`` images too, each
    layer naming its platform); a key is left out when the run recorded none.

    0.86.0: a run recorded before 0.86.0 has no ``current_for``. Its image is
    still the one for the run's commits (the controller looks every image up by
    the change key of the run's revision), so it reads as
    ``{source: the run's commit of that source}``: the component's own source
    only, since older records do not list the other sources an image reads."""
    found = []
    revision = _dict(revision)
    for name, value in sorted(components.items()):
        item = {"name": name, **_dict(value)}
        source = item.get("source")
        commit = revision.get(source) if isinstance(source, str) else None
        if not item.get("current_for") and item.get("digest") and commit:
            item["current_for"] = {str(source)[:64]: str(commit)[:64]}
        built = _dict(images.get(name))
        if not item.get("image"):
            image = _image_of(built.get("reference"))
            if image:
                item["image"] = image
        layers = _platform_layers(str(name), images)
        if layers and not item.get("layers"):
            item["layers"] = layers
        found.append(item)
    return found


def _entry(
    env: str, event_: Mapping[str, Any] | None, run: Mapping[str, Any] | None
) -> dict[str, Any]:
    event_ = _dict(event_)
    run = _dict(run)
    journal = bool(run)
    if event_.get("chart"):  # 0.134.0: a chart step keeps its run itself
        run = _dict(event_.get("run"))
        journal = False
    components = _dict(event_.get("components"))
    run_images = _dict(run.get("images"))
    sources: dict[str, Any] = {}
    revision = _dict(event_.get("revision"))
    refs = _dict(event_.get("refs"))
    for name in sorted(set(revision) | set(refs)):
        sources[name] = {
            "commit": revision.get(name),
            **({"ref": refs[name]} if name in refs else {}),
        }
    for name, value in _dict(run.get("sources")).items():
        sources.setdefault(name, value)
    run_state = run.get("run_state")
    state = event_.get("state")
    if state is None:
        state = (
            "deployed"
            if run_state in _SUCCEEDED
            else "running"
            if run_state == "running"
            else "interrupted"
            if run_state == "interrupted"
            else "failed"
        )
    approved = event_.get("approved_by")
    if run.get("policy") and (
        not approved
        or (_dict(approved).get("via") == "policy" and not _dict(approved).get("at"))
    ):
        # 0.16.0: when the policy approved (the run's creation).
        approved = {"via": "policy", "at": _text(run.get("approved_at"), 32)}
    failure = dict(_dict(run.get("failure")))
    failure.update(_dict(event_.get("failure")))
    if state in {"failed", "retrying"} and event_.get("reason"):
        failure.setdefault("reason", event_.get("reason"))
    verification = _dict(event_.get("verification"))
    checks = run.get("checks")
    if isinstance(checks, Mapping):
        checks = {**checks, "verification": bool(verification)}
    started = event_.get("started_at") or run.get("started_at")
    builds = {**_dict(run.get("builds")), **_builds(event_.get("builds"))}
    reason = event_.get("reason")
    if reason is None and state == "interrupted":
        reason = run.get("reason")
    return {
        "id": run.get("run_id") or f"{env}@{started}",
        # Added in 0.16.0: ``run``, or a lifecycle entry (stop, start, teardown).
        "kind": "run",
        "env": env,
        "run_id": run.get("run_id"),
        "started_at": started,
        "finished_at": event_.get("finished_at") or run.get("finished_at"),
        "state": state,
        "run_state": run_state,
        "action": event_.get("action"),
        "reason": reason,
        # Added in 0.41.0: why a failed run was not retried (same-failure).
        **({"stopped": event_["stopped"]} if event_.get("stopped") else {}),
        "trigger": event_.get("trigger"),
        "sources": sources,
        "namespace": event_.get("namespace"),
        "plan_hash": event_.get("plan_hash"),
        "combined_hash": run.get("combined_hash") or event_.get("combined_hash"),
        "approved_by": approved,
        "release": run.get("release"),
        "components": _components(components, run_images, revision),
        "built": list(event_.get("built") or []),
        "rolled": list(event_.get("rolled") or []),
        "unchanged": list(event_.get("unchanged") or []),
        "deleted": list(run.get("deleted") or []),
        "kept_orphaned": list(run.get("kept_orphaned") or []),
        # Added in 0.131.0: workloads declared expected not ready, with
        # whether each was ready when the run ended.
        **(
            {"expected_not_ready": list(run["expected_not_ready"])}
            if run.get("expected_not_ready")
            else {}
        ),
        "images": {
            name: {k: v for k, v in _dict(item).items() if k != "layers"}
            for name, item in run_images.items()
        },
        "plan": run.get("plan"),
        "checks": checks,
        "verification": verification or None,
        "failure": failure or None,
        # Added in 0.14.7: failed attempts of the revision before this run.
        "failed_attempts": _attempts(event_.get("failed_attempts")),
        "stages": _dict(run.get("stages")),
        "seconds": run.get("seconds"),
        # Added in 0.16.0: each build's times and the wait for approval.
        "builds": builds,
        "approval_wait": event_.get("approval_wait"),
        # Added in 0.147.0: what the plan that waits has outside the policy.
        **(
            {"approval_violations": list(event_["approval_violations"])}
            if event_.get("approval_violations")
            else {}
        ),
        # Added in 0.28.0: the step's cycle (piceli.cycle), when recorded.
        **({"cycle": event_["cycle"]} if event_.get("cycle") else {}),
        # Added in 0.134.0: the Helm release a chart environment installed.
        **({"chart": dict(event_["chart"])} if event_.get("chart") else {}),
        "recorded_by": "controller+run"
        if event_ and journal
        else "controller"
        if event_
        else "run",
    }


def _lifecycle_entry(env: str, item: Mapping[str, Any]) -> dict[str, Any]:
    """A stop, start or teardown as a history entry (0.16.0)."""
    kind = str(item.get("kind"))
    at = item.get("at")
    return {
        "id": f"{env}@{at}-{kind}",
        "kind": kind,
        "env": env,
        "action": kind,
        "at": at,
        "by": item.get("by"),
        "via": item.get("via"),
        "run_id": None,
        "started_at": item.get("started_at") or at,
        "finished_at": item.get("finished_at") or at,
        "state": item.get("state"),
        "run_state": None,
        "reason": item.get("reason"),
        "trigger": kind if not item.get("by") else f"{kind} ({item['by']})",
        "namespace": item.get("namespace"),
        **({"cluster": item["cluster"]} if item.get("cluster") else {}),
        "requested_at": item.get("requested_at"),
        **(
            {
                "stop": {
                    "by": item.get("by"),
                    "via": item.get("via"),
                    "at": item.get("requested_at") or at,
                }
            }
            if kind == "stop"
            else {}
        ),
        "sources": {},
        "components": [],
        "built": [],
        "rolled": [],
        "unchanged": [],
        "deleted": [],
        "kept_orphaned": [],
        "failed_attempts": [],
        "stages": {},
        "builds": {},
        "recorded_by": "controller",
    }


def environment_runs(
    env: str,
    events: Iterable[Mapping[str, Any]],
    runs: Iterable[Mapping[str, Any]],
    limit: int = MAX_RUNS,
) -> list[dict[str, Any]]:
    """``env``'s runs newest first: each event joined to its run, plus the
    runs no event claims (recorded before 0.14.6).

    An event names its run when the deploy result did; a step that raised
    (a failed or degraded run) does not, and is joined to the run its
    environment's journal created during the step (the controller deploys
    one environment at a time).
    """
    by_id = {str(run["run_id"]): run for run in runs if run.get("run_id")}
    used: set[str] = set()
    entries: list[dict[str, Any]] = []
    slack = timedelta(seconds=1)
    events = list(events)
    named = {str(item.get("run_id")) for item in events if item.get("run_id")}
    for item in events:
        if item.get("kind") in LIFECYCLE:
            entries.append(_lifecycle_entry(env, item))
            continue
        run = None
        run_id = item.get("run_id")
        if isinstance(run_id, str) and run_id in by_id:
            run = by_id[run_id]
        else:
            start = _when(item.get("started_at")) - slack
            end = _when(item.get("finished_at")) + slack
            run = next(
                (
                    candidate
                    for candidate in by_id.values()  # newest first
                    if str(candidate["run_id"]) not in used | named
                    and start <= _when(candidate.get("started_at")) <= end
                ),
                None,
            )
        if run is not None:
            used.add(str(run["run_id"]))
        entries.append(_entry(env, item, run))
    for run_id, run in by_id.items():
        if run_id not in used:
            entries.append(_entry(env, None, run))
    # Newest first; the later of two steps that started in the same second
    # (events are in step order) comes first.
    order = {id(item): index for index, item in enumerate(entries)}
    entries.sort(
        key=lambda item: (
            _when(item.get("started_at")),
            _when(item.get("finished_at")),
            order[id(item)],
        ),
        reverse=True,
    )
    return entries[:limit]


def history(
    envs: Mapping[str, Mapping[str, Any]],
    events: Mapping[str, Any],
    state_dir: Path,
    *,
    reader: RunReader | None = None,
    at: str | None = None,
) -> dict[str, Any]:
    """The ``piceli.gitops-history.v1`` document of every environment in ``envs``.

    ``envs`` is the controller's environment records (by name), ``events``
    its remembered events (by name).
    """
    reader = reader or RunReader()
    result: dict[str, Any] = {}
    gone = {"history": events}
    envs = {**{name: {} for name in removed_envs(gone, envs)}, **envs}
    for name, record in sorted(envs.items()):
        namespace = record.get("namespace") if isinstance(record, Mapping) else None
        runs = reader.runs(
            run_dirs(state_dir, name, namespace if isinstance(namespace, str) else None)
        )
        own = [item for item in events.get(name) or () if isinstance(item, Mapping)]
        result[name] = {"runs": environment_runs(name, own, runs)}
    document = {
        "schema": SCHEMA,
        "generated_at": at,
        "limits": {"runs": MAX_RUNS, "bytes": MAX_BYTES},
        "envs": result,
        "truncated": False,
    }
    return bounded(document)


def bounded(document: dict[str, Any], limit: int = MAX_BYTES) -> dict[str, Any]:
    """``document`` within ``limit`` serialized bytes: the oldest runs go first."""

    def size() -> int:
        return len(json.dumps(document, sort_keys=True).encode())

    envs = document["envs"]
    while size() > limit:
        longest = max(envs.values(), key=lambda item: len(item["runs"]), default=None)
        if longest is None or not longest["runs"]:
            break
        longest["runs"].pop()
        document["truncated"] = True
    return document
