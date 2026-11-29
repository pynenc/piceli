"""The promotion gate of a NixHost release (0.25.0).

A :class:`~piceli.infra.NixRelease` with ``gate=Promotion(input="app",
environment="main")`` publishes only a commit of its flake whose
``flake.lock`` pins the input ``app`` to a commit the GitOps environment
``main`` of the same composition ran with its release checks passed::

    from piceli.infra import NixRelease, Promotion

    web_release = NixRelease(
        web, source=hosts, builder="mini",
        gate=Promotion(input="app", environment="main"),
    )

The gate runs where a release is planned: the controller's release plan
(it reads ``flake.lock`` from its mirror of the source and its own history)
and a hand-run ``piceli dev nix build --publish ... --release HOST
--composition MODULE`` (``flake.lock`` of the local commit, the history the
composition's controller publishes, reached as ``piceli gitops status``
reaches it). Its result, :func:`verify`'s ``pinned``, goes into the plan
(the approval covers it), the signed build manifest and ``piceli gitops
status``. :func:`newest` is what ``piceli promote`` pins.

A run qualifies when it is a deploy run (``kind`` ``run``) of the
environment in ``state`` ``deployed`` (not degraded, failed or rolled back),
whose checks ran (at least one) and all passed, without a rollback, and
whose ``sources`` name the gated source's commit. An environment without
checks never qualifies.

Importing this module is side-effect free.
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

#: The file whose input the gate reads, at the root of the flake's source.
LOCK_FILE = "flake.lock"
_INPUT = re.compile(r"[A-Za-z_][A-Za-z0-9_'-]{0,99}")
_ENV = re.compile(r"[a-z0-9](?:[-a-z0-9]{0,61}[a-z0-9])?")
_REV = re.compile(r"[0-9a-f]{40}")


class PromotionError(Exception):
    """A refused gate: ``code`` is registered, ``detail`` is plain data."""

    def __init__(
        self, code: str, message: str, detail: Mapping[str, Any] | None = None
    ) -> None:
        super().__init__(message)
        self.code = code
        self.detail = dict(detail or {})


def _invalid(message: str) -> Exception:
    from piceli.infra import CompositionError

    return CompositionError("composition-invalid", message)


@dataclass(frozen=True)
class Promotion:
    """Publish only what a GitOps environment verified.

    :param input: The flake input (its name in ``flake.lock``, e.g. ``app``)
        whose locked commit must be verified.
    :param environment: The environment of the same composition whose
        deploy runs with passed release checks qualify a commit.
    :param source: The :class:`~piceli.infra.Source` (or its name) the
        environment follows for that input (default: the source named like
        the input); kept as its name.
    """

    input: str
    environment: str
    source: Any = None

    def __post_init__(self) -> None:
        from piceli.infra import Source

        if not isinstance(self.input, str) or not _INPUT.fullmatch(self.input):
            raise _invalid("Promotion(input=) is a flake input's name")
        if not isinstance(self.environment, str) or not _ENV.fullmatch(
            self.environment
        ):
            raise _invalid("Promotion(environment=) is an environment's name")
        if self.source is not None and not isinstance(self.source, Source | str):
            raise _invalid("Promotion(source=) is a piceli.infra.Source or its name")
        object.__setattr__(self, "source", self.source_key)

    @property
    def source_key(self) -> str:
        """The name of the source in the environment's runs."""
        if self.source is None:
            return self.input
        return self.source if isinstance(self.source, str) else str(self.source.key)

    def to_dict(self) -> dict[str, Any]:
        return {
            "input": self.input,
            "environment": self.environment,
            "source": self.source_key,
        }

    @classmethod
    def from_dict(cls, value: Mapping[str, Any]) -> Promotion:
        return cls(
            str(value["input"]),
            str(value["environment"]),
            str(value.get("source") or value["input"]),
        )


# ---------------------------------------------------------------- flake.lock


def lock_node(lock: Mapping[str, Any], name: str) -> tuple[str, dict[str, Any]]:
    """The node key and node of the root input ``name`` of a parsed lock.

    :raises PromotionError: ``promotion-input-missing``."""
    nodes = lock.get("nodes") if isinstance(lock, Mapping) else None
    root = (nodes or {}).get(str(lock.get("root") or "root")) if nodes else None
    inputs = (root or {}).get("inputs") or {}
    key = inputs.get(name) if isinstance(inputs, Mapping) else None
    node = (nodes or {}).get(key) if isinstance(key, str) else None
    if not isinstance(node, dict) or not isinstance(node.get("locked"), dict):
        raise PromotionError(
            "promotion-input-missing",
            f"{LOCK_FILE} has no locked root input {name!r}",
            {"input": name},
        )
    return key, node  # type: ignore[return-value]


def locked_rev(lock: bytes | str | None, name: str) -> str:
    """The commit ``flake.lock`` pins the input ``name`` to.

    :raises PromotionError: ``promotion-input-missing`` (no lock, no such
        input, or it pins no Git commit)."""
    if lock is None:
        raise PromotionError(
            "promotion-input-missing", f"the commit has no {LOCK_FILE}", {"input": name}
        )
    try:
        parsed = json.loads(lock)
    except ValueError:
        raise PromotionError(
            "promotion-input-missing", f"{LOCK_FILE} is not JSON", {"input": name}
        ) from None
    _, node = lock_node(parsed, name)
    rev = node["locked"].get("rev")
    if not isinstance(rev, str) or not _REV.fullmatch(rev):
        raise PromotionError(
            "promotion-input-missing",
            f"{LOCK_FILE} pins input {name!r} to no Git commit (locked.rev)",
            {"input": name},
        )
    return rev


# ---------------------------------------------------------------- history


def _passed(run: Mapping[str, Any], source: str) -> str | None:
    """The source's commit of a run that qualifies, else ``None``."""
    if run.get("kind", "run") != "run" or run.get("state") != "deployed":
        return None
    checks = run.get("checks")
    if not isinstance(checks, Mapping) or checks.get("passed") is not True:
        return None
    results = [
        item for item in checks.get("results") or () if isinstance(item, Mapping)
    ]
    if not results or not all(item.get("passed") is True for item in results):
        return None
    if checks.get("rollback") or run.get("failure"):
        return None
    found = ((run.get("sources") or {}).get(source) or {}).get("commit")
    return found if isinstance(found, str) and _REV.fullmatch(found) else None


def passed_runs(history: Any, gate: Promotion) -> list[dict[str, Any]]:
    """The environment's qualifying runs, newest first: ``commit``,
    ``run_id`` and ``verified_at`` (when the run finished).

    :raises PromotionError: ``promotion-history-unreachable`` when
        ``history`` is no ``piceli.gitops-history.v1`` document."""
    from piceli.gitops.history import SCHEMA

    if not isinstance(history, Mapping) or history.get("schema") != SCHEMA:
        raise PromotionError(
            "promotion-history-unreachable",
            "the controller's history could not be read",
            {"environment": gate.environment},
        )
    env = (history.get("envs") or {}).get(gate.environment) or {}
    found = []
    for run in env.get("runs") or ():
        if not isinstance(run, Mapping):
            continue
        commit = _passed(run, gate.source_key)
        if commit is not None:
            found.append(
                {
                    "commit": commit,
                    "run_id": str(run.get("run_id") or run.get("id") or ""),
                    "verified_at": run.get("finished_at") or run.get("started_at"),
                }
            )
    found.sort(key=lambda item: str(item["verified_at"] or ""), reverse=True)
    return found


# ---------------------------------------------------------------- the record

#: Commits kept per environment and source in the record of passed commits.
MAX_COMMITS = 200


def remember(
    store: dict[str, Any],
    history: Any,
    gates: Sequence[Promotion],
    *,
    limit: int = MAX_COMMITS,
    records_only: Mapping[str, Mapping[str, str]] | None = None,
) -> None:
    """Merge the qualifying runs of ``history`` into ``store``, the record
    of passed commits (``{environment: {source: {commit: {first_run,
    first_at, last_run, last_at}}}}``), for the environments and sources
    ``gates`` name; others are dropped. Each source keeps its ``limit``
    commits passed last, so a verified commit still qualifies after it
    rolled out of the history's runs.

    0.99.0: ``records_only`` (``{source: {commit: base}}``, the controller's
    records-only pushes, :mod:`piceli.infra.records`) adds each commit whose
    base passed, with the base's entry and ``"via": base``: it started no
    run and counts as verified as its base (:func:`verify` and
    :func:`passed` accept it with the base's run; :func:`newest` and the
    ``limit`` skip it). A chain of such commits resolves to its first base."""
    wanted = {(gate.environment, gate.source_key) for gate in gates}
    for env in list(store):
        sources = store[env] if isinstance(store[env], dict) else {}
        for source in [key for key in sources if (env, key) not in wanted]:
            del sources[source]
        if not sources:
            del store[env]
    for gate in gates:
        try:
            runs = passed_runs(history, gate)
        except PromotionError:
            runs = []
        commits = store.setdefault(gate.environment, {}).setdefault(gate.source_key, {})
        for run in reversed(runs):  # oldest first
            at, run_id = str(run["verified_at"] or ""), run["run_id"]
            entry = commits.setdefault(
                run["commit"],
                {"first_run": run_id, "first_at": at, "last_run": run_id,
                 "last_at": at},
            )  # fmt: skip
            if at < str(entry.get("first_at") or ""):
                entry.update(first_run=run_id, first_at=at)
            if at >= str(entry.get("last_at") or ""):
                entry.update(last_run=run_id, last_at=at)
        own = [key for key in commits if not _via(commits[key])]
        kept = set(
            sorted(own, key=lambda key: str(commits[key].get("last_at")), reverse=True)[
                : max(0, limit)
            ]
        )
        _records_only(commits, (records_only or {}).get(gate.source_key), kept)
        for commit in [
            key for key in commits if key not in kept and _via(commits[key]) not in kept
        ]:
            del commits[commit]
        if not commits:
            del store[gate.environment][gate.source_key]
            if not store[gate.environment]:
                del store[gate.environment]


def _via(entry: Any) -> str | None:
    """The base of a records-only entry (0.99.0), else ``None``."""
    via = entry.get("via") if isinstance(entry, Mapping) else None
    return via if isinstance(via, str) and _REV.fullmatch(via) else None


def _records_only(
    commits: dict[str, Any], moves: Mapping[str, str] | None, kept: set[str]
) -> None:
    """Add the records-only commits whose base is among ``kept`` (0.99.0)."""
    if not isinstance(moves, Mapping):
        return
    for child, base in moves.items():
        if not (_REV.fullmatch(str(child)) and isinstance(base, str)):
            continue
        seen = {child}
        while base not in kept and base in moves and base not in seen:
            seen.add(base)
            base = moves[base]  # a chain: c2 -> c1 -> p
        if base not in kept or base == child:
            continue
        if child in commits and not _via(commits[child]):
            continue  # a run of its own
        commits[child] = {**commits[base], "via": base}


def recorded_runs(record: Any, gate: Promotion) -> list[dict[str, Any]]:
    """The record's commits of the gate, as runs (their last passed run).

    0.99.0: a records-only commit's run is its base's, with ``via``."""
    commits = ((record or {}).get(gate.environment) or {}).get(gate.source_key) or {}
    return [
        {"commit": commit, "run_id": str(entry.get("last_run") or ""),
         "verified_at": entry.get("last_at"),
         **({"via": _via(entry)} if _via(entry) else {})}
        for commit, entry in commits.items()
        if isinstance(entry, Mapping) and _REV.fullmatch(str(commit))
    ]  # fmt: skip


def _runs(history: Any, gate: Promotion, record: Any) -> tuple[list[Any], bool]:
    """The qualifying runs of the history and the record, newest first, and
    whether the history was readable. :raises PromotionError: neither is."""
    if record is None and isinstance(history, Mapping):
        record = history.get("passed_commits")
    recorded = recorded_runs(record, gate)
    try:
        runs, readable = passed_runs(history, gate), True
    except PromotionError:
        if not recorded:
            raise
        runs, readable = [], False
    found = runs + recorded
    found.sort(key=lambda item: str(item["verified_at"] or ""), reverse=True)
    return found, readable


def newest(history: Any, gate: Promotion, record: Any = None) -> dict[str, Any] | None:
    """The newest qualifying run (what ``piceli promote`` pins), or ``None``.
    ``record``: the record of passed commits (default: the history's
    ``passed_commits``). 0.99.0: never a records-only commit (``via``):
    it made no run, its base is newest."""
    runs, _ = _runs(history, gate, record)
    runs = [run for run in runs if not run.get("via")]
    return runs[0] if runs else None


def pinned(gate: Promotion, run: Mapping[str, Any]) -> dict[str, Any]:
    """The ``pinned`` field of a plan, a manifest and the status."""
    return {
        "input": gate.input,
        "commit": run["commit"],
        "environment": gate.environment,
        "verified_run": run["run_id"],
        "verified_at": run["verified_at"],
    }


def verify(
    gate: Promotion,
    rev: str,
    history: Any,
    *,
    host: str | None = None,
    record: Any = None,
) -> dict[str, Any]:
    """``pinned`` of ``rev`` (the newest qualifying run of it, in the
    history's runs or the record of passed commits, :func:`remember`).

    :raises PromotionError: ``promotion-not-verified`` with the newest
        qualifying commit as a hint; ``promotion-history-unreachable``
        (an unreadable history and no record of ``rev``)."""
    runs, readable = _runs(history, gate, record)
    for run in runs:
        if run["commit"] == rev:
            return pinned(gate, run)
    if not readable:
        raise PromotionError(
            "promotion-history-unreachable",
            "the controller's history could not be read",
            {"environment": gate.environment},
        )
    best = next((run for run in runs if not run.get("via")), None)  # 0.99.0
    hint = (
        f"; the newest it passed is {best['commit'][:12]} (run {best['run_id']})"
        + (f": piceli promote {host} --from {gate.environment} pins it" if host else "")
        if best
        else "; it has no run with passed release checks"
    )
    raise PromotionError(
        "promotion-not-verified",
        f"input {gate.input} pins {rev[:12]}, which environment "
        f"{gate.environment} has not run with its release checks passed{hint}",
        {
            "input": gate.input,
            "commit": rev,
            "environment": gate.environment,
            "newest_passed": dict(best) if best else None,
        },
    )


def passed(
    gate: Promotion,
    commit: str,
    history: Any,
    *,
    host: str | None = None,
    record: Any = None,
) -> dict[str, Any]:
    """The newest qualifying run (as :func:`newest`) of a commit the
    environment passed, not only of the newest commit (0.83.0,
    ``piceli promote --commit``). ``commit`` is a full commit or a
    prefix of at least 7 characters that names one passed commit.

    :raises PromotionError: ``promotion-not-verified`` when the environment
        did not pass it (the newest passed is the hint), or when a prefix names
        several; ``promotion-history-unreachable`` as :func:`verify`."""
    wanted = commit.strip().lower()
    if not re.fullmatch(r"[0-9a-f]{7,40}", wanted):
        raise PromotionError(
            "promote-invalid", "--commit is a commit hash (7 to 40 hex characters)"
        )
    runs, _ = _runs(history, gate, record)
    found = [run for run in runs if run["commit"].startswith(wanted)]
    if len({run["commit"] for run in found}) > 1:
        raise PromotionError(
            "promotion-not-verified",
            f"{wanted} names several commits environment {gate.environment} "
            "passed; give more characters",
            {"input": gate.input, "commit": wanted, "environment": gate.environment},
        )
    if found:
        return found[0]  # the newest qualifying run of that commit
    verify(gate, wanted, history, host=host, record=record)  # raises
    raise AssertionError("unreachable")  # pragma: no cover


def check_pinned(value: Any) -> dict[str, Any] | None:
    """A plan's ``pinned`` as a build host receives it (``None``: ungated).

    :raises ValueError: a malformed one."""
    if value is None:
        return None
    keys = {"input", "commit", "environment", "verified_run", "verified_at"}
    if (
        not isinstance(value, Mapping)
        or set(value) != keys
        or not _REV.fullmatch(str(value.get("commit")))
    ):
        raise ValueError("the plan's pinned field is malformed")
    return dict(value)
