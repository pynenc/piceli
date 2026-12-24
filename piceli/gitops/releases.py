"""The controller's deployment history for the command line (0.38.0).

``piceli gitops history``, ``gitops show`` and ``gitops compare`` read the
same document the UI's Deployment history reads: the controller's
``piceli.gitops-history.v1`` (:mod:`piceli.gitops.history`, the ConfigMap
``piceli-gitops-history`` or ``history.json`` of a local ``--state-dir``).
These functions only select and compare its runs; every run is the
history's own entry, unchanged, with two windows added:

- ``window``: the run, from its first step to its end;
- ``release_window``: from the start of its apply (the run's start when it
  applied nothing) to its end, its checks settled. The controller's release
  marker (``piceli.release``, see ``docs/deploy_events.md``) carries the
  same ``piceli.release.started_at`` and ``finished_at``.

Schemas (additive within v1): ``piceli.gitops-runs.v1`` (history),
``piceli.gitops-run.v1`` (one run), ``piceli.gitops-compare.v1`` and
``piceli.gitops-artifacts.v1`` (0.83.0: what one run built).

Importing this module is side-effect free.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from piceli.gitops import GitOpsError
from piceli.gitops.history import SCHEMA as HISTORY_SCHEMA
from piceli.gitops.history import _span, _when

RUNS_SCHEMA = "piceli.gitops-runs.v1"
RUN_SCHEMA = "piceli.gitops-run.v1"
COMPARE_SCHEMA = "piceli.gitops-compare.v1"
ARTIFACTS_SCHEMA = "piceli.gitops-artifacts.v1"
#: Plan operations that add or remove an object; the others change it.
_ADDED, _REMOVED, _UNCHANGED = {"create"}, {"delete"}, {"no-op"}


def _dict(value: Any) -> dict[str, Any]:
    return dict(value) if isinstance(value, Mapping) else {}


def check(document: Any) -> dict[str, Any]:
    """``document`` when it is a published history.
    :raises GitOpsError: ``gitops-history-unavailable``."""
    if not isinstance(document, Mapping) or document.get("schema") != HISTORY_SCHEMA:
        raise GitOpsError(
            "gitops-history-unavailable",
            "the controller has published no deployment history yet",
        )
    return dict(document)


def release_window(entry: Mapping[str, Any]) -> dict[str, Any]:
    """From the start of the run's apply (else the run's) to its end."""
    apply = _dict(_dict(entry.get("stages")).get("apply"))
    started = apply.get("started_at") or entry.get("started_at")
    return _span(started, entry.get("finished_at"))


def view(entry: Mapping[str, Any]) -> dict[str, Any]:
    """A history entry with its ``window`` and ``release_window``."""
    return {
        **entry,
        "window": _span(entry.get("started_at"), entry.get("finished_at")),
        "release_window": release_window(entry),
    }


def released(entry: Mapping[str, Any]) -> bool:
    """A run that applied a release (deployed or degraded, not a
    verification of an unchanged release, not a lifecycle entry)."""
    return (
        entry.get("kind", "run") == "run"
        and entry.get("state") in {"deployed", "degraded"}
        # A run recorded only by its journal (before 0.14.6) has no action.
        and entry.get("action") in {"deployed", None}
    )


def _runs(
    document: Mapping[str, Any], env: str, key: str = "envs"
) -> list[dict[str, Any]]:
    entry = _dict(_dict(document.get(key)).get(env))
    found = [
        _dict(item) for item in entry.get("runs") or () if isinstance(item, Mapping)
    ]
    found.sort(
        key=lambda item: (
            _when(item.get("started_at")),
            _when(item.get("finished_at")),
        ),
        reverse=True,
    )
    return found


def _envs(document: Mapping[str, Any], env: str | None) -> list[str]:
    names = sorted(str(name) for name in _dict(document.get("envs")))
    if env is None:
        return names
    if env not in names:
        raise GitOpsError(
            "gitops-run-unknown",
            f"no environment {env!r} in the history"
            + (f" (it has {', '.join(names)})" if names else ""),
        )
    return [env]


def _release_names(document: Mapping[str, Any], env: str | None) -> list[str]:
    """The Releases with runs (0.133.0): all, or the one named ``env``."""
    names = sorted(str(name) for name in _dict(document.get("release_runs")))
    return names if env is None else [name for name in names if name == env]


def history(
    document: Any, env: str | None = None, limit: int | None = None
) -> dict[str, Any]:
    """``gitops history --json``: each environment's runs, newest first;
    0.133.0: ``releases``, the same of each Release, when there are some.
    :raises GitOpsError:"""
    document = check(document)
    releases = _release_names(document, env)
    return {
        "schema": RUNS_SCHEMA,
        "history_schema": HISTORY_SCHEMA,
        "generated_at": document.get("generated_at"),
        "truncated": document.get("truncated") is True,
        "environments": [
            {
                "name": name,
                "runs": [view(item) for item in _runs(document, name)[:limit]],
            }
            for name in ([] if env in releases else _envs(document, env))
        ],
        **(
            {
                "releases": [
                    {
                        "name": name,
                        "runs": [
                            view(item)
                            for item in _runs(document, name, "release_runs")[:limit]
                        ],
                    }
                    for name in releases
                ]
            }
            if releases
            else {}
        ),
    }


def find(document: Any, run: str, env: str | None = None) -> tuple[str, dict[str, Any]]:
    """The environment and entry of ``run``: its ``id`` or ``run_id``, or a
    unique prefix of one. :raises GitOpsError:"""
    document = check(document)
    exact, prefixed = [], []
    releases = _release_names(document, env)  # 0.133.0
    groups = [(name, "release_runs") for name in releases]
    if env not in releases:
        groups += [(name, "envs") for name in _envs(document, env)]
    for name, key in groups:
        for item in _runs(document, name, key):
            ids = [str(item[k]) for k in ("id", "run_id") if item.get(k)]
            if run in ids:
                exact.append((name, item))
            elif any(value.startswith(run) for value in ids):
                prefixed.append((name, item))
    found = exact or prefixed
    if len(found) == 1:
        return found[0]
    raise GitOpsError(
        "gitops-run-unknown",
        f"run {run!r} is in the history {len(found)} times; pass more of its id or ENV"
        if found
        else f"no run {run!r} in the history",
    )


def logs(entry: Mapping[str, Any]) -> list[dict[str, Any]]:
    """What the history keeps of a run's output: the failed build's log tail
    and those of the revision's earlier failed attempts (bounded, redacted);
    0.135.0: of a release run, those of its failed steps and checks."""
    found = []
    for item in entry.get("failed_attempts") or ():
        item = _dict(item)
        if item.get("log_tail"):
            found.append(
                {
                    "source": "failed-attempt",
                    "attempt": item.get("attempt"),
                    "at": item.get("at"),
                    "reason": item.get("reason"),
                    **({"stage": item["stage"]} if item.get("stage") else {}),
                    "text": item["log_tail"],
                }
            )
    for phase in entry.get("phases") or ():  # 0.135.0: a release run's steps
        work = _dict(_dict(phase).get("work"))
        if work.get("log_tail"):
            check = _dict(_dict(phase).get("check"))
            found.append(
                {
                    "source": "check" if check else "step",
                    "name": check.get("name") or phase.get("name"),
                    "at": work.get("finished_at") or work.get("at"),
                    "reason": work.get("reason"),
                    **({"host": work["host"]} if work.get("host") else {}),
                    "text": work["log_tail"],
                }
            )
    failure = _dict(entry.get("failure"))
    if failure.get("log_tail"):
        found.append(
            {
                "source": "failure",
                "at": entry.get("finished_at"),
                "reason": failure.get("reason"),
                # 0.41.0: where it failed (a build host's stage) and on which host.
                **{k: failure[k] for k in ("stage", "host") if failure.get(k)},
                "text": failure["log_tail"],
            }
        )
    return found


LOGS_NOTE = (
    "The controller keeps only the redacted log tail of a failed build "
    "(and of the revision's earlier failed attempts). For the output of the "
    "running workloads use `piceli logs`; the run's stages, checks and "
    "failure are in `run`."
)


def run(
    document: Any, run_id: str, env: str | None = None, with_logs: bool = False
) -> dict[str, Any]:
    """``gitops show --json``: one run, with its captured log on ``--logs``.
    :raises GitOpsError:"""
    name, entry = find(document, run_id, env)
    body: dict[str, Any] = {"schema": RUN_SCHEMA, "env": name, "run": view(entry)}
    if with_logs:
        body["logs"] = logs(entry)
        body["logs_note"] = LOGS_NOTE
    return body


def artifacts(
    document: Any, run_id: str, env: str | None = None
) -> dict[str, Any] | None:
    """What one run built (0.83.0, ``gitops show RUN --artifacts --json``):
    its commits and, per component, the digest, the image (repository and
    pinned reference), each platform's digest, each file mapping's layer and
    where it was built. Any run is shown, with its ``state``. ``None`` when
    the history has no such run (none yet, unknown, or a prefix matching
    several; :func:`find` raises for those). The controller serves this
    same body.
    """
    try:
        name, entry = find(document, run_id, env)
    except GitOpsError:
        return None
    return {
        "schema": ARTIFACTS_SCHEMA,
        "env": name,
        "run": entry.get("id") or entry.get("run_id"),
        "state": entry.get("state"),
        "commits": {
            str(source): _dict(value).get("commit")
            for source, value in sorted(_dict(entry.get("sources")).items())
        },
        "components": [
            {
                "name": item.get("name"),
                "source": item.get("source"),
                "commit": item.get("commit"),
                "current_for": _dict(item.get("current_for")),
                "digest": item.get("digest"),
                "image": item.get("image"),
                "platforms": _dict(item.get("platforms")),
                "layers": list(item.get("layers") or ()),
                "provenance": item.get("provenance"),
            }
            for item in (_dict(i) for i in entry.get("components") or ())
        ],
    }


# ----------------------------------------------------------------- compare


def _side(entry: Mapping[str, Any]) -> dict[str, Any]:
    return {
        key: entry.get(key)
        for key in (
            "id",
            "run_id",
            "state",
            "action",
            "trigger",
            "release",
            "plan_hash",
            "combined_hash",
            "started_at",
            "finished_at",
        )
    } | {
        "window": _span(entry.get("started_at"), entry.get("finished_at")),
        "release_window": release_window(entry),
        "checks_passed": _dict(entry.get("checks")).get("passed"),
    }


def _defaults(runs: Sequence[dict[str, Any]]) -> list[dict[str, Any]]:
    """The running release and the one before it (the newest two runs that
    applied a release; else the newest two runs)."""
    releases = [item for item in runs if released(item)]
    if len(releases) < 2:
        releases = [item for item in runs if item.get("kind", "run") == "run"]
    return list(reversed(releases[:2]))


def _sources(
    before: Mapping[str, Any], after: Mapping[str, Any]
) -> list[dict[str, Any]]:
    old, new = _dict(before.get("sources")), _dict(after.get("sources"))
    found = []
    for name in sorted(set(old) | set(new)):
        a, b = _dict(old.get(name)), _dict(new.get(name))
        found.append(
            {
                "name": name,
                "before": {"commit": a.get("commit"), "ref": a.get("ref")}
                if a
                else None,
                "after": {"commit": b.get("commit"), "ref": b.get("ref")}
                if b
                else None,
                "changed": a.get("commit") != b.get("commit"),
            }
        )
    return found


def _components(
    before: Mapping[str, Any], after: Mapping[str, Any]
) -> list[dict[str, Any]]:
    def index(entry: Mapping[str, Any]) -> dict[str, dict[str, Any]]:
        return {
            str(item.get("name")): item
            for item in (_dict(i) for i in entry.get("components") or ())
            if item.get("name")
        }

    old, new = index(before), index(after)
    found = []
    for name in sorted(set(old) | set(new)):
        a, b = old.get(name) or {}, new.get(name) or {}
        found.append(
            {
                "name": name,
                "before": {"digest": a.get("digest"), "commit": a.get("commit")}
                if a
                else None,
                "after": {"digest": b.get("digest"), "commit": b.get("commit")}
                if b
                else None,
                "image_changed": a.get("digest") != b.get("digest"),
            }
        )
    return found


def _resources(
    runs: Sequence[dict[str, Any]], before: Mapping[str, Any], after: Mapping[str, Any]
) -> dict[str, Any]:
    """The objects the runs after ``before`` up to ``after`` added, removed
    and changed (their plans, oldest first; an object added then removed is
    in neither list)."""
    oldest_first = list(reversed(runs))
    ids = [item.get("id") for item in oldest_first]
    start = ids.index(before.get("id")) + 1 if before.get("id") in ids else 0
    end = ids.index(after.get("id")) + 1 if after.get("id") in ids else len(ids)
    net: dict[tuple[str, str], str] = {}
    partial = False
    for item in oldest_first[start:end]:
        if item.get("kind", "run") != "run" or item.get("state") not in {
            "deployed",
            "degraded",
        }:
            continue
        plan = _dict(item.get("plan"))
        changes = [_dict(c) for c in plan.get("changes") or ()]
        if plan.get("changes_total", len(changes)) > len(changes):
            partial = True
        for change in changes:
            key = (str(change.get("kind")), str(change.get("name")))
            operation = str(change.get("operation"))
            if operation in _UNCHANGED:
                continue
            earlier = net.get(key)
            if operation in _REMOVED and earlier == "added":
                del net[key]
            elif operation in _ADDED or earlier == "added":
                net[key] = "added"
            elif operation in _REMOVED:
                net[key] = "removed"
            else:
                net[key] = "changed" if earlier != "removed" else "added"

    def listed(state: str) -> list[dict[str, str]]:
        return [
            {"kind": kind, "name": name}
            for (kind, name), value in sorted(net.items())
            if value == state
        ]

    return {
        "added": listed("added"),
        "removed": listed("removed"),
        "changed": listed("changed"),
        "partial": partial,
    }


FIELDS_NOTE = (
    "The controller's history holds object kinds and names, never field "
    "values. For before/after field values, use the UI's Compare revisions "
    "(plans saved by the UI) or `piceli diff` against the cluster."
)


def compare(
    document: Any, env: str, a: str | None = None, b: str | None = None
) -> dict[str, Any]:
    """``gitops compare --json``: run ``a`` (before) against ``b`` (after);
    by default the release before the running one, and the running one.
    :raises GitOpsError:"""
    document = check(document)
    _envs(document, env)
    runs = _runs(document, env)
    if a is None and b is None:
        chosen = _defaults(runs)
        if len(chosen) < 2:
            raise GitOpsError(
                "gitops-run-unknown", f"{env} has fewer than two runs to compare"
            )
        before, after = chosen
    else:
        before = find(document, str(a), env)[1]
        if b is None:
            running = [item for item in runs if released(item)]
            if not running:
                raise GitOpsError(
                    "gitops-run-unknown",
                    f"{env} has no running release to compare with",
                )
            after = running[0]
        else:
            after = find(document, b, env)[1]
    if _when(before.get("started_at")) > _when(after.get("started_at")):
        before, after = after, before
    components = _components(before, after)
    return {
        "schema": COMPARE_SCHEMA,
        "env": env,
        "before": _side(before),
        "after": _side(after),
        "sources": _sources(before, after),
        "components": components,
        "images_changed": [c["name"] for c in components if c["image_changed"]],
        "resources": _resources(runs, before, after),
        "fields": {"available": False, "note": FIELDS_NOTE},
    }
