"""A release as one run of the controller: hosts published in order (0.133.0).

A composition module names the last part of a release, the hosts to publish
and their order::

    from piceli.infra import Publish, Release

    Release("web", candidate="main",
            phases=[Publish(worker_release), Publish(web_release)])

``piceli gitops release plan web`` shows, for a ready release candidate
(:mod:`piceli.gitops.candidates`), each phase's host, commit and prebuilt
system, and one hash. ``start web --approve HASH`` hands the run to the
controller. For each phase the controller asks for the publish, waits until
the host itself reports that it runs that system with its checks passed, and
goes on. The caller may be gone.

**One approval, exact plans only.** The hash covers the candidate's commit,
the order of the phases and the digest of each host's whole publish plan
(its commit, tag, pointers, cache, inputs and prebuilt system). When a
phase's turn comes, :meth:`~piceli.infra.nix_releases.Releases.publish_approved`
makes that host's publish plan again; it is asked for only when it is that
very plan. Anything else (another commit, tag or system, a changed
candidate or declaration, a plan that cannot be made) stops the run in
``waiting`` for a person. A run starts through the same request inbox as
``piceli gitops approve``: who may not write there can neither approve a
publish nor start a run.

**State** (``state["release_runs"][NAME]``, in the controller's state file
beside the records of the publishes, written in one piece): ``state`` is

- ``running``;
- ``waiting``: for a ``signature`` (a host with ``NixHost(second_key=)``;
  the run goes on by itself once the host takes the release) or an
  ``approval`` (it stopped: ``piceli gitops release resume``);
- ``failed``: a publish or a host failed, or a phase passed its time limit;
- ``done``.

A phase is ``pending``, ``publishing``, ``waiting-host``,
``waiting-signature``, ``stopped``, ``failed`` or ``done``, and has a
``kind`` (``publish``): a controller stops at a kind it does not know.

**The host's report.** The controller reaches no host. The release's build
host reads the host's own status over SSH (a wanted build of kind
``nix-await``, a couple of minutes at a time, so it stays free for other
work) and answers ``nix-awaited``.

Importing this module is side-effect free.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from typing import Any

from piceli.gitops import GitOpsError

PLAN_SCHEMA = "piceli.gitops-release-plan.v1"
#: Where the controller's state keeps each Release's current run, the ones
#: before it, and the requests not served yet.
STATE_KEY = "release_runs"
HISTORY_KEY = "release_run_history"
QUEUE_KEY = "release_run_requests"
#: Runs kept per Release (the current one not counted).
MAX_RUNS = 20
#: The first version whose controller runs releases.
SINCE = "0.133.0"
#: The kind of a wanted build that reads a host's report, and how long the
#: build host watches the host before it answers.
AWAIT_KIND = "nix-await"
AWAIT_SECONDS = 120.0
#: Seconds before the host is read again when it waits for a signature or
#: could not be read.
AWAIT_PAUSE = 60.0
#: What a ``nix-awaited`` answer may say.
OUTCOMES = ("passed", "failed", "timeout", "unsigned")
RUN_STATES = ("running", "waiting", "failed", "done")
#: A poll counts at most this much towards a time limit (seconds): time the
#: controller was down or busy, when nobody could see the host, is no wait.
GAP_SECONDS = 300.0

UNKNOWN = "gitops-release-unknown"
UNSUPPORTED = "gitops-release-unsupported"
NOT_READY = "gitops-release-not-ready"
PLAN_CHANGED = "gitops-release-plan-changed"
RUNNING = "gitops-release-running"
NOT_RESUMABLE = "gitops-release-not-resumable"
SUPERSEDED = "gitops-release-superseded"
TIMED_OUT = "gitops-release-timed-out"
#: The gate could not be read this poll: looked at again on the next one,
#: until the phase's time limit.
_UNREADABLE = frozenset({"promotion-history-unreachable", "promotion-input-missing"})
#: A host that failed one publication takes only a newer one: resuming
#: publishes the same plan again.
_PUBLISH_AGAIN = frozenset({"host-rolled-back", "host-deploy-failed"})
TEXT_CHARS = 300
_LABEL = re.compile(r"[a-z0-9](?:[-a-z0-9]{0,61}[a-z0-9])?")
_HASH = re.compile(r"sha256:[0-9a-f]{64}")
_COMMIT = re.compile(r"[0-9a-f]{40}")


def _iso(seconds: float) -> str:
    return datetime.fromtimestamp(seconds, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _epoch(text: Any) -> float | None:
    try:
        return datetime.fromisoformat(str(text).replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def _invalid(message: str) -> Exception:
    from piceli.infra import CompositionError

    return CompositionError("composition-invalid", message)


def _limit(value: Any, what: str) -> int:
    from piceli.gitops.config import parse_duration

    try:
        seconds = parse_duration(value)
    except (GitOpsError, TypeError, AttributeError):
        raise _invalid(f"Publish({what}=) must be like 45m or 2h") from None
    if seconds < 60:
        raise _invalid(f"Publish({what}=) must be at least 1m")
    return seconds


# ---------------------------------------------------------------- declaration


@dataclass(frozen=True)
class Publish:
    """A phase of a :class:`Release`: publish one host, then wait until the
    host reports that it runs the release with its checks passed.

    :param release: The :class:`~piceli.infra.NixRelease` (or its name). The
        candidate prebuilds it (``Candidate(releases=)``).
    :param time_limit: How long the phase may take, from asking for the
        publish to the host's report (``45m``, ``2h``); then the run fails.
        Time spent waiting for a second signature does not count.
    :param signature_limit: How long the run waits for the second signature
        of a host with ``NixHost(second_key=)``; then it fails.
    """

    release: Any
    time_limit: str = "1h"
    signature_limit: str = "24h"
    #: Set by the composition: the host demands a second signature.
    second_key: bool = field(default=False, repr=False, kw_only=True)

    def __post_init__(self) -> None:
        from piceli.infra.nix_releases import NixRelease

        name = (
            self.release.name if isinstance(self.release, NixRelease) else self.release
        )
        if not isinstance(name, str) or not _LABEL.fullmatch(name):
            raise _invalid("Publish(release=) is a NixRelease or its name")
        object.__setattr__(self, "release", name)
        _limit(self.time_limit, "time_limit")
        _limit(self.signature_limit, "signature_limit")

    def to_dict(self) -> dict[str, Any]:
        return {
            "kind": "publish",
            "release": self.release,
            "time_limit": self.time_limit,
            "signature_limit": self.signature_limit,
            **({"second_key": True} if self.second_key else {}),
        }

    @classmethod
    def from_dict(cls, value: Mapping[str, Any]) -> Publish:
        if not isinstance(value, Mapping) or value.get("kind") != "publish":
            raise _invalid("a release's phase is Publish(...)")
        return cls(
            value.get("release"),
            time_limit=str(value.get("time_limit") or "1h"),
            signature_limit=str(value.get("signature_limit") or "24h"),
            second_key=value.get("second_key") is True,
        )


@dataclass(frozen=True)
class Release:
    """The hosts one release publishes, in order (0.133.0).

    :param name: Its name for ``piceli gitops release`` (a DNS label).
    :param candidate: The environment of ``Controller(candidate=)``: a run
        publishes what a ready candidate of it prebuilt.
    :param phases: :class:`Publish` steps, run one after the other.
    """

    name: str
    candidate: str
    phases: Sequence[Publish] = ()
    #: Set by the composition: its module's file, for the commands shown.
    module: str | None = field(default=None, repr=False, kw_only=True)

    def __post_init__(self) -> None:
        if not isinstance(self.name, str) or not _LABEL.fullmatch(self.name):
            raise _invalid("Release(name=) is a DNS label")
        if not isinstance(self.candidate, str) or not _LABEL.fullmatch(self.candidate):
            raise _invalid(
                f"Release {self.name!r}: candidate= is the environment of "
                "Controller(candidate=Candidate(...))"
            )
        phases = (
            tuple(self.phases) if isinstance(self.phases, list | tuple) else (None,)
        )
        if not phases or not all(isinstance(item, Publish) for item in phases):
            raise _invalid(f"Release {self.name!r}: phases= is a list of Publish(...)")
        names = [item.release for item in phases]
        if len(set(names)) != len(names):
            raise _invalid(f"Release {self.name!r} publishes a host twice")
        object.__setattr__(self, "phases", phases)

    def resolved(self, releases: Sequence[Any], module: str | None) -> Release:
        """With what its :class:`~piceli.infra.NixRelease` s say (a second
        key), and the module's file name."""
        keyed = {item.name for item in releases if item.host.second_key is not None}
        phases = [
            replace(item, second_key=item.release in keyed) for item in self.phases
        ]
        return replace(self, phases=phases, module=module)

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "candidate": self.candidate,
            "phases": [item.to_dict() for item in self.phases],
            **({"module": self.module} if self.module else {}),
        }

    @classmethod
    def from_dict(cls, value: Mapping[str, Any]) -> Release:
        if not isinstance(value, Mapping):
            raise _invalid("a release is Release(...)")
        return cls(
            name=str(value.get("name") or ""),
            candidate=str(value.get("candidate") or ""),
            phases=[Publish.from_dict(item) for item in value.get("phases") or ()],
            module=value.get("module") or None,
        )


def check_declared(releases: Sequence[Release], composition: Any) -> str | None:
    """Why the composition cannot hold these releases, or ``None``."""
    if not releases:
        return None
    names = [item.name for item in releases]
    if len(set(names)) != len(names):
        return "two Releases share a name"
    controller = getattr(composition.cluster, "controller", None)
    candidate = getattr(controller, "candidate", None)
    targets = {item.name: item for item in composition.nix_releases}
    environments = {item.name for item in composition.environments}
    for release in releases:
        where = f"Release {release.name!r}"
        if release.name in environments:
            return f"{where} has an environment's name: gitops history names either"
        if candidate is None or candidate.environment != release.candidate:
            return (
                f"{where}: the controller prepares no candidate of "
                f"{release.candidate!r}: declare Controller(candidate="
                f"Candidate({release.candidate!r}, releases=[...]))"
            )
        for phase in release.phases:
            target = targets.get(phase.release)
            if target is None:
                return f"{where} names {phase.release!r}, which is no NixRelease"
            if phase.release not in candidate.releases:
                return (
                    f"{where} publishes {phase.release!r}, which the candidate does "
                    "not prebuild: name it in Candidate(releases=)"
                )
            if target.auto_approve:
                return (
                    f"{where} publishes {phase.release!r}, which has "
                    "auto_approve=True: it would publish before its turn"
                )
    return None


def report_hosts(values: Sequence[Any]) -> dict[str, Any]:
    """``{release: NixHost}`` of the hosts the ``Release`` s among a
    module's ``values`` publish: the only ones a build host reads for a run."""
    from piceli.infra.nix_releases import NixRelease

    named = {
        phase.release
        for item in values
        if isinstance(item, Release)
        for phase in item.phases
    }
    return {
        item.name: item.host
        for item in values
        if isinstance(item, NixRelease) and item.name in named
    }


# ---------------------------------------------------------------- state


def active(run: Any) -> bool:
    """Whether ``run`` goes on by itself (also while it waits for a signature)."""
    return isinstance(run, Mapping) and (
        run.get("state") == "running"
        or (run.get("state") == "waiting" and run.get("waiting_for") == "signature")
    )


def held_candidates(state: Mapping[str, Any]) -> frozenset[str]:
    """The candidates of runs that are not done: neither prebuilt again for
    a newer head nor dropped, or the approved systems would be gone."""
    return frozenset(
        str(run.get("candidate"))
        for run in (state.get(STATE_KEY) or {}).values()
        if isinstance(run, Mapping) and run.get("state") != "done"
    )


def turns(status: Mapping[str, Any]) -> frozenset[str]:
    """The releases of a ``status`` that wait for their turn in an active
    run: their plan's approval is the run's, nobody else is asked for it."""
    found = set()
    for item in (status.get(STATE_KEY) or {}).values():
        run = item.get("run") if isinstance(item, Mapping) else None
        if active(run):
            found |= {
                str(phase.get("release"))
                for phase in (run or {}).get("phases") or ()
                if phase.get("state") != "done"
            }
    return frozenset(found)


@dataclass(frozen=True)
class RunView:
    """What the controller knows this poll.

    :param releases: The declared :class:`Release` s.
    :param targets: ``{name: ReleaseTarget}`` of the composition.
    :param refs: ``{source key: refs}``; a source not read is left out.
    :param module: The composition's file in its repository, if any.
    :param gap: See :data:`GAP_SECONDS`.
    """

    releases: Sequence[Release]
    targets: Mapping[str, Any]
    refs: Mapping[str, Any]
    module: str | None = None
    gap: float = GAP_SECONDS


class _Stop(Exception):
    """The run stops and waits for a person."""

    def __init__(self, code: str, detail: str) -> None:
        super().__init__(detail)
        self.code = code


class _Later(Exception):
    """Nothing can be said this poll; the next one looks again."""


class ReleaseRuns:
    """The state machine: requests in, one phase after the other.

    :param state: The controller's state.
    :param nix: Its :class:`~piceli.infra.nix_releases.Releases`, which plans
        and asks for every publish.
    """

    def __init__(
        self,
        state: dict[str, Any],
        nix: Any,
        *,
        clock: Callable[[], float],
        log: Callable[[str], None] = lambda _m: None,
    ) -> None:
        self.state = state
        self.nix = nix
        self.clock = clock
        self.log = log
        self.view: RunView | None = None
        self.offers: dict[str, list[dict[str, Any]]] = {}

    # ------------------------------------------------------------ helpers
    def runs(self) -> dict[str, dict[str, Any]]:
        found: dict[str, dict[str, Any]] = self.state.setdefault(STATE_KEY, {})
        return found

    def _queue(self) -> list[dict[str, Any]]:
        found: list[dict[str, Any]] = self.state.setdefault(QUEUE_KEY, [])
        return found

    def _past(self, name: str) -> list[dict[str, Any]]:
        found = (self.state.get(HISTORY_KEY) or {}).get(name) or []
        return [item for item in found if isinstance(item, dict)]

    def _wanted(self) -> dict[str, Any]:
        from piceli.infra.remote_builds import STATE_KEY as WANTED

        found: dict[str, Any] = self.state.setdefault(WANTED, {})
        return found

    def _candidates(self) -> dict[str, Any]:
        from piceli.gitops.candidates import STATE_KEY as CANDIDATES

        found = self.state.get(CANDIDATES)
        return found if isinstance(found, dict) else {}

    def _declared(self, name: str) -> Release:
        assert self.view is not None
        for item in self.view.releases:
            if item.name == name:
                return item
        raise GitOpsError(UNKNOWN, f"the composition declares no Release {name!r}")

    # ------------------------------------------------------------ the plan
    def _latest(self, target: Any, commit: str) -> tuple[str | None, str]:
        """The ``(tag, commit)`` the host follows now, when it is ``commit``.

        :raises _Later: the source was not read this poll.
        :raises _Stop: it follows another commit."""
        assert self.view is not None
        refs = self.view.refs.get(target.source.key)
        if refs is None:
            raise _Later
        found = target.head(refs)
        follows = target.branch or target.pattern
        if found is None or found[1] != commit:
            now = (
                f"its newest is {found[0] or target.branch}@{found[1][:12]}"
                if found
                else "it has none"
            )
            raise _Stop(
                NOT_READY,
                f"{target.name} follows {follows}, which must be at "
                f"{commit[:12]}, the commit the candidate prebuilt; {now}",
            )
        return found[0], str(found[1])

    def _entry(self, phase: Publish, index: int, commit: str) -> tuple[Any, Any]:
        """``(what the hash covers, the publish plan)`` of one phase for the
        candidate ``commit``, from the candidate's own prebuild.

        :raises _Stop, _Later: it cannot be published as prebuilt."""
        from piceli.gitops.candidate_releases import prebuilt_for
        from piceli.infra.nix_releases import digest, release_plan

        assert self.view is not None
        target = self.view.targets.get(phase.release)
        candidate = self._candidates().get(commit) or {}
        built = (candidate.get("releases") or {}).get(phase.release) or {}
        if target is None or target.public_key is None:
            raise _Stop(NOT_READY, f"{phase.release} cannot publish")
        if candidate.get("state") != "ready" or built.get("state") != "built":
            raise _Stop(
                NOT_READY,
                f"candidate {commit[:7]} is {candidate.get('state') or 'gone'}, "
                f"its prebuild of {phase.release} {built.get('state') or 'missing'}",
            )
        tag, head = self._latest(target, str(built.get("commit")))
        before = built.get("plan") or {}
        plan = release_plan(
            target, head, tag, before.get("pinned"), before.get("inputs") or (),
            before.get("git_hosts"), branch=target.branch,
        )  # fmt: skip
        prebuilt = prebuilt_for(self.state, target, plan)
        if prebuilt is None or prebuilt["candidate"] != commit:
            raise _Stop(
                NOT_READY, f"{phase.release} is declared otherwise than it was prebuilt"
            )
        plan["prebuilt"] = prebuilt
        entry = {
            "index": index,
            **phase.to_dict(),
            "host": target.name,
            "commit": head,
            "tag": tag,
            "branch": target.branch,
            "store_path": prebuilt["store_path"],
            "nar_hash": prebuilt["nar_hash"],
            "publish_digest": digest(plan),
        }
        return entry, plan

    def _plan(
        self, release: Release, commit: str, kept: Mapping[int, Any] | None = None
    ) -> tuple[dict[str, Any], str, list[Any]]:
        """``(the run's plan, its hash, the publish plans)``; ``kept``: the
        finished phases of a run that is resumed, as they were approved.

        :raises _Stop, _Later:"""
        from piceli.infra.nix_releases import digest

        entries, publishes = [], []
        for index, phase in enumerate(release.phases, start=1):
            if kept and index in kept:
                entry, plan = kept[index]
            else:
                entry, plan = self._entry(phase, index, commit)
            entries.append(entry)
            publishes.append(plan)
        body = {
            "schema": PLAN_SCHEMA,
            "release": release.name,
            "candidate": commit,
            "phases": entries,
        }
        return body, digest(body), publishes

    def _offer(self, release: Release, commit: str) -> dict[str, Any]:
        """One candidate as ``gitops release plan`` shows it."""
        try:
            plan, found, _ = self._plan(release, commit)
        except (_Stop, _Later) as error:
            detail = str(error) or "a source could not be read"
            return {"commit": commit, "state": "not-ready", "reason": NOT_READY,
                    "detail": detail[:TEXT_CHARS], "hash": None, "plan": None}  # fmt: skip
        return {"commit": commit, "state": "ready", "reason": None, "detail": None,
                "hash": found, "plan": plan}  # fmt: skip

    def _check(self, publishes: Sequence[Mapping[str, Any]]) -> None:
        """Each publish plan as the controller makes it now is the given one.

        :raises GitOpsError: it is not, or it cannot be made."""
        from piceli.infra.nix_releases import digest
        from piceli.infra.promotion import PromotionError

        assert self.view is not None
        for plan in publishes:
            target = self.view.targets[str(plan["release"])]
            try:
                now = self.nix.plan(
                    target, (plan.get("tag"), plan["commit"]),
                    branch=plan.get("branch"),
                    before={"state": "pending", "pinned": plan.get("pinned")},
                )  # fmt: skip
            except PromotionError as error:
                raise GitOpsError(error.code, f"{target.name}: {error}") from None
            if digest(now) != digest(plan):
                raise GitOpsError(PLAN_CHANGED, _differs(target.name, plan, now))

    # ------------------------------------------------------------ requests
    def request(self, key: str, body: Mapping[str, Any]) -> None:
        """Queue ``release-start`` or ``release-resume``: served by
        :meth:`poll`, once the sources and the candidates are known."""
        name = str(body.get("name") or "")
        if not _LABEL.fullmatch(name):
            raise GitOpsError("gitops-request-invalid", "NAME is a Release's name")
        if all(item.get("key") != key for item in self._queue()):
            self._queue().append({"key": key, "body": dict(body)})

    def _serve(self) -> None:
        from piceli.gitops.state import remember_rejected

        queue = self._queue()
        while queue:
            key, body = str(queue[0]["key"]), queue[0]["body"]
            try:
                if body.get("kind") == "release-start":
                    self._start(key, body)
                else:
                    self._resume(key, body)
            except GitOpsError as error:
                entry = {
                    "request": key,
                    "kind": str(body.get("kind")),
                    "reason": error.code,
                    "message": str(error),
                    "at": _iso(self.clock()),
                }
                remember_rejected(self.state, entry)
                self.log(f"request {key}: {error} ({error.code})")
            del queue[0]

    def _served(self, name: str, key: str) -> bool:
        """A request read again after a restart is not served again."""
        found = [self.runs().get(name) or {}, *self._past(name)]
        return any(key in (run.get("requests") or ()) for run in found)

    def _start(self, key: str, body: Mapping[str, Any]) -> None:
        name, approved = str(body["name"]), body.get("approve")
        if self._served(name, key):
            return
        release = self._declared(name)
        for other, run in self.runs().items():
            taken = {item.get("release") for item in run.get("phases") or ()}
            same = sorted(taken & {item.release for item in release.phases})
            if active(run) and (other == name or same):
                raise GitOpsError(
                    RUNNING,
                    f"run {run['id']} of Release {other} is still going"
                    + ("" if other == name else f" and publishes {', '.join(same)}"),
                )
        commit = str(body.get("commit") or "")
        try:
            plan, found, publishes = self._plan(release, commit)
        except _Later:
            raise GitOpsError(NOT_READY, "a source could not be read") from None
        except _Stop as error:
            raise GitOpsError(error.code, str(error)) from None
        if not isinstance(approved, str) or approved != found:
            raise GitOpsError(
                PLAN_CHANGED,
                f"the plan of {name} at {commit[:12]} is not the approved one any more",
            )
        self._check(publishes)
        before = self.runs().get(name)
        if before is not None:
            self._close(name, before, str(run_id(name, key)))
        now = _iso(self.clock())
        approval = _approval(body, found, now)
        self.runs()[name] = {
            "id": run_id(name, key),
            "release": name,
            "state": "running",
            "waiting_for": None,
            "reason": None,
            "detail": None,
            "next": None,
            "candidate": commit,
            "hash": found,
            "plan": plan,
            "publishes": publishes,
            "phases": [_fresh(item) for item in plan["phases"]],
            "approval": approval,
            "approvals": [approval],
            "resumed": 0,
            "started_at": now,
            "finished_at": None,
            "seconds": None,
            "requests": [key],
            "module": self.view.module or release.module if self.view else None,
        }
        self.log(f"release {name}: run {run_id(name, key)} of {commit[:12]} started")

    def _close(self, name: str, run: dict[str, Any], by: str) -> None:
        """A newer run takes the place of ``run``."""
        self._drop_report(run)
        if run.get("state") != "done":
            run["superseded_by"] = by
        run.pop("publishes", None)
        past = self.state.setdefault(HISTORY_KEY, {})
        past[name] = [run, *self._past(name)][:MAX_RUNS]

    def _again(self, run: Mapping[str, Any]) -> tuple[dict[str, Any], str, list[Any]]:
        """The plan ``run`` would go on with: its finished phases as they
        were approved, the others as they are now.

        :raises GitOpsError: it cannot go on; start a new run."""
        name = str(run["release"])
        release = self._declared(name)
        planned = run["plan"]["phases"]
        if [item.release for item in release.phases] != [
            item.get("release") for item in planned
        ]:
            raise GitOpsError(
                NOT_RESUMABLE, f"Release {name} declares other phases now"
            )
        kept = {}
        for phase, entry, publish in zip(
            run["phases"], planned, run["publishes"], strict=True
        ):
            if phase.get("state") != "done":
                continue
            record = self.nix.records().get(entry["release"]) or {}
            if record.get("published_commit") != entry["commit"]:
                raise GitOpsError(
                    NOT_RESUMABLE,
                    f"{entry['release']} was published at another commit since",
                )
            kept[entry["index"]] = (entry, publish)
        try:
            return self._plan(release, str(run["candidate"]), kept)
        except _Later:
            raise GitOpsError(NOT_READY, "a source could not be read") from None
        except _Stop as error:
            raise GitOpsError(error.code, str(error)) from None

    def _resume(self, key: str, body: Mapping[str, Any]) -> None:
        name = str(body["name"])
        if self._served(name, key):
            return
        run = self.runs().get(name)
        if run is None or run.get("state") == "done":
            raise GitOpsError(NOT_RESUMABLE, f"Release {name} has no run to resume")
        if active(run):
            raise GitOpsError(RUNNING, f"run {run['id']} of {name} is still going")
        mine = {item["release"] for item in run["phases"] if item["state"] != "done"}
        for other, item in self.runs().items():
            if other != name and active(item):
                if mine & {phase.get("release") for phase in item["phases"]}:
                    raise GitOpsError(
                        RUNNING, f"run {item['id']} of {other} publishes the same host"
                    )
        plan, found, publishes = self._again(run)
        approved = body.get("approve")
        if approved is not None and approved != found:
            raise GitOpsError(PLAN_CHANGED, f"the plan of {name} changed again")
        if found != run["hash"] and approved != found:
            raise GitOpsError(
                PLAN_CHANGED,
                f"what is left of run {run['id']} changed since it was approved: "
                f"review it with piceli gitops release status {name}",
            )
        left = [item["index"] for item in plan["phases"]
                if run["phases"][item["index"] - 1]["state"] != "done"]  # fmt: skip
        self._check([publishes[index - 1] for index in left])
        if found != run["hash"]:
            run["approval"] = _approval(body, found, _iso(self.clock()))
            run["approvals"].append(run["approval"])
        for index in left:
            failed = run["phases"][index - 1]
            fresh = _fresh(plan["phases"][index - 1])
            if failed.get("reason") in _PUBLISH_AGAIN:
                fresh["again"] = True
            run["phases"][index - 1] = fresh
        run["requests"] = [*run["requests"], key][-MAX_RUNS:]
        run.update(plan=plan, hash=found, publishes=publishes,
                   resumed=int(run.get("resumed") or 0) + 1)  # fmt: skip
        self._set(run, "running")
        self.log(f"release {name}: run {run['id']} resumed")

    # ------------------------------------------------------------ the poll
    def poll(self, view: RunView) -> None:
        """One poll: serve the requests, move each run on, plan what may be
        started. Called after the publishes' own poll."""
        self.view = view
        self._serve()
        for name, run in self.runs().items():
            if active(run):
                self._run(name, run)
        self.offers = {
            release.name: [
                self._offer(release, commit) for commit in self._offered(release)
            ]
            for release in view.releases
        }

    def _offered(self, release: Release) -> list[str]:
        """The candidates that have prebuilt releases, newest first."""
        records = self._candidates()
        found = [
            commit
            for commit, item in records.items()
            if isinstance(item, Mapping) and item.get("releases")
        ]
        return sorted(
            found,
            key=lambda key: (str(records[key].get("passed_at") or ""), key),
            reverse=True,
        )

    def _set(self, run: dict[str, Any], state: str, **values: Any) -> None:
        run.update({"waiting_for": None, "reason": None, "detail": None, "next": None})
        run.update(state=state, **values)
        ended = state in ("failed", "done") or run["waiting_for"] == "approval"
        now = self.clock()
        run["finished_at"] = _iso(now) if ended else None
        began = _epoch(run.get("started_at"))
        run["seconds"] = round(now - began, 3) if ended and began else None

    def _run(self, name: str, run: dict[str, Any]) -> None:
        while active(run):
            phase = next((p for p in run["phases"] if p["state"] != "done"), None)
            if phase is None:
                self._set(run, "done")
                record = self._candidates().get(run["candidate"])
                if isinstance(record, dict):  # what runs on hosts stays
                    record["released"] = True
                self.log(f"release {name}: run {run['id']} done")
                return
            before = phase["state"]
            try:
                self._count(phase)
                self._phase(run, phase)
            except _Stop as error:
                self._end(run, phase, "stopped", error.code, str(error))
                return
            except Exception as error:  # a run never goes on past a fault
                self._end(run, phase, "stopped", "gitops-step-failed",
                          f"the controller failed: {type(error).__name__}")  # fmt: skip
                return
            if phase["state"] == before or run["state"] == "failed":
                return

    def _count(self, phase: dict[str, Any]) -> None:
        """Add the time since the last poll to the phase's clock."""
        assert self.view is not None
        now = self.clock()
        spent = min(max(0.0, now - float(phase.get("seen") or now)), self.view.gap)
        waits = phase["state"] == "waiting-signature"
        clock = "signature_seconds" if waits else "counted_seconds"
        phase[clock] = round(float(phase.get(clock) or 0) + spent, 3)
        phase["seen"] = now

    def _end(
        self, run: dict[str, Any], phase: dict[str, Any], state: str, reason: str,
        detail: str,
    ) -> None:  # fmt: skip
        """The phase, and with it the run, ``failed`` or ``stopped``."""
        name = run["release"]
        self._drop_report(run)
        record = self.nix.records().get(phase["release"]) or {}
        if (record.get("approval") or {}).get("run") == run["id"]:
            # The run's approval ends with it: ``piceli gitops sync`` of the
            # same plan asks a person. A resume compares the plan again.
            record.pop("approved_digest", None)
        phase.update(state=state, reason=reason, detail=detail[:TEXT_CHARS])
        _finished(phase, self.clock())
        self._set(
            run, "failed" if state == "failed" else "waiting",
            waiting_for=None if state == "failed" else "approval",
            reason=reason, detail=detail[:TEXT_CHARS],
            next=f"piceli gitops release resume {name}",
        )  # fmt: skip
        self.log(f"release {name}: {phase['release']} {state} ({reason}): {detail}")

    def _phase(self, run: dict[str, Any], phase: dict[str, Any]) -> None:
        if phase.get("kind") != "publish":
            raise _Stop(
                PLAN_CHANGED, f"phase {phase.get('index')} is of a kind unknown here"
            )
        if phase["state"] == "pending":
            phase["started_at"] = phase.get("started_at") or _iso(self.clock())
            try:
                self._begin(run, phase)
            except _Later:  # the source was not read: until the time limit
                phase["report"] = {"message": "the source could not be read"}
        elif phase["state"] == "publishing":
            self._publishing(run, phase)
        else:
            self._superseded(phase)
            self._host(run, phase)
        if phase["state"] in ("pending", "publishing", "waiting-host"):
            limit, spent = phase["time_limit"], phase["counted_seconds"]
            what = {"pending": "to be planned", "publishing": "to be published"}.get(
                phase["state"], f"for {phase['host']} to run it"
            )
        elif phase["state"] == "waiting-signature":
            limit, spent = phase["signature_limit"], phase.get("signature_seconds", 0)
            what = "for its second signature"
        else:
            return
        if spent >= _limit(limit, "time_limit"):
            said = (phase.get("report") or {}).get("message")
            if phase["state"] == "publishing":
                self._cancel(run, phase)
            self._end(
                run, phase, "failed", TIMED_OUT,
                f"{phase['release']} waited {what} longer than {limit}"
                + (f" ({said})" if said else ""),
            )  # fmt: skip

    # ------------------------------------------------------------ publish
    def _begin(self, run: dict[str, Any], phase: dict[str, Any]) -> None:
        """Ask for the phase's publish, or take the one that is there."""
        from piceli.infra.nix_releases import digest
        from piceli.infra.promotion import PromotionError

        assert self.view is not None
        entry = run["plan"]["phases"][phase["index"] - 1]
        approved = run["publishes"][phase["index"] - 1]
        # The hash is what was approved: whatever the state file says
        # besides, a publish it does not cover is not asked for.
        if (
            digest(run["plan"]) != run["hash"]
            or run["hash"] != run["approval"]["hash"]
            or digest(approved) != entry["publish_digest"]
            or entry["release"] != phase["release"]
        ):
            raise _Stop(PLAN_CHANGED, "the run's plan is not the approved one")
        record = self.nix.records().get(phase["release"]) or {}
        same = record.get("plan_digest") == entry["publish_digest"]
        if same and record.get("state") == "published" and not phase.get("again"):
            self._published(phase, record)
            return
        if record.get("state") in ("waiting-build", "publishing"):
            if not same:
                raise _Stop(
                    SUPERSEDED, f"another publish of {phase['release']} is running"
                )
            phase["state"] = "publishing"  # approved by hand meanwhile
            return
        try:
            declared = self._declared(run["release"])
        except GitOpsError as error:
            raise _Stop(error.code, str(error)) from None
        if [item.release for item in declared.phases] != [
            item["release"] for item in run["plan"]["phases"]
        ]:
            raise _Stop(PLAN_CHANGED, f"Release {run['release']} declares other phases")
        # The candidate, the ref the host follows and the declaration again.
        found, _ = self._entry(
            declared.phases[phase["index"] - 1], phase["index"], run["candidate"]
        )
        if found != entry:
            raise _Stop(PLAN_CHANGED, _differs(phase["release"], entry, found))
        try:
            other = self.nix.publish_approved(
                self.view.targets[phase["release"]],
                (entry["tag"], entry["commit"]),
                approved,
                approval={
                    "via": "release",
                    "release": run["release"],
                    "run": run["id"],
                    "hash": run["hash"],
                    "approved_via": run["approval"].get("via"),
                    "approved_at": run["approval"].get("at"),
                },
                by=run["approval"].get("by"),
            )
        except PromotionError as error:
            if error.code in _UNREADABLE:
                phase["report"] = {"message": str(error)[:TEXT_CHARS]}
                return
            raise _Stop(error.code, f"{phase['release']}: {error}") from None
        if other is not None:
            raise _Stop(PLAN_CHANGED, _differs(phase["release"], approved, other))
        phase.pop("report", None)
        phase.pop("again", None)
        phase["state"] = "publishing"
        self.log(f"release {run['release']}: publishing {phase['release']}")

    def _superseded(self, phase: Mapping[str, Any]) -> dict[str, Any]:
        """The host's publish record, while it is this phase's.

        :raises _Stop: another publish took its place."""
        record: dict[str, Any] = self.nix.records().get(phase["release"]) or {}
        if record.get("plan_digest") != phase["publish_digest"]:
            raise _Stop(
                SUPERSEDED,
                f"another plan of {phase['release']} took the place of this run's "
                f"({record.get('trigger') or 'unknown'})",
            )
        return record

    def _publishing(self, run: dict[str, Any], phase: dict[str, Any]) -> None:
        record = self._superseded(phase)
        state = record.get("state")
        if state == "published":
            self._published(phase, record)
        elif state in ("failed", "cancelled"):
            failure = record.get("failure") or {}
            self._end(
                run, phase, "failed", str(record.get("reason")),
                f"{phase['release']} was not published: {failure.get('reason')}",
            )  # fmt: skip
        elif state in ("waiting-build", "publishing"):
            phase["builder"] = (record.get("claimed") or {}).get("host")
        else:
            raise _Stop(SUPERSEDED, f"the publish of {phase['release']} is {state}")

    def _published(self, phase: dict[str, Any], record: Mapping[str, Any]) -> None:
        found = record.get("published") or {}
        for key in ("store_path", "nar_hash"):
            if found.get(key) != phase[key]:
                raise _Stop(
                    PLAN_CHANGED,
                    f"{phase['release']} was published with another "
                    f"{key.replace('_', ' ')} than the approved one",
                )
        pointers = found.get("pointers") or [{}]
        phase.update(
            state="waiting-host",
            published_at=pointers[0].get("published_at"),
            builder=found.get("host"),
        )

    def _cancel(self, run: Mapping[str, Any], phase: Mapping[str, Any]) -> None:
        """A publish the run gave up on must not happen hours later."""
        record = self.nix.records().get(phase["release"]) or {}
        if (record.get("approval") or {}).get("run") == run["id"]:
            self.nix.cancel(phase["release"], f"release run {run['id']}")

    # ------------------------------------------------------------ the host
    def _host(self, run: dict[str, Any], phase: dict[str, Any]) -> None:
        """Ask the build host to read the host's report; keep asking."""
        from piceli.infra.nix_releases import digest
        from piceli.infra.remote_builds import build_id

        assert self.view is not None
        target = self.view.targets.get(phase["release"])
        if target is None:
            raise _Stop(PLAN_CHANGED, f"{phase['release']} is no NixRelease any more")
        now, wanted = self.clock(), self._wanted()
        entry = wanted.get(str(phase.get("await")))
        if entry is not None and not entry.get("failed"):
            entry["asked_epoch"] = now
            return
        if entry is not None:  # the build host could not even start
            failed = wanted.pop(entry["id"])["failed"]
            phase["report"] = {"outcome": "timeout", "at": _iso(now),
                               "message": str(failed.get("reason"))[:TEXT_CHARS]}  # fmt: skip
            phase["next_read"] = now + AWAIT_PAUSE
        if now < float(phase.get("next_read") or 0):
            return
        publish = run["publishes"][phase["index"] - 1]
        # Only what names the release: no input, no credential to seal.
        plan = {key: publish[key] for key in (
            "schema", "release", "attribute", "name", "commit", "tag", "branch",
            "source", "builder", "cache", "manifest", "pointers", "pinned",
        ) if key in publish}  # fmt: skip
        plan["await"] = {
            "host": phase["host"],
            "store_path": phase["store_path"],
            "published_at": phase["published_at"],
            "timeout": AWAIT_SECONDS,
        }
        phase["reads"] = int(phase.get("reads") or 0) + 1
        found = build_id(
            AWAIT_KIND,
            {"run": run["id"], "resumed": run["resumed"], "phase": phase["index"],
             "read": phase["reads"], "digest": digest(plan)},
        )  # fmt: skip
        phase["await"] = found
        wanted[found] = {
            "id": found,
            "kind": AWAIT_KIND,
            "release": phase["release"],
            "run": run["release"],
            "builder": target.builder,
            "label": f"await-{phase['commit'][:12]}-{phase['release']}",
            "plan": plan,
            "digest": digest(plan),
            "commits": {target.source.key: phase["commit"]},
            "urls": {target.source.key: target.source.url},
            "images": [],
            "platforms": [],
            "requested_at": _iso(now),
            "requested_epoch": now,
            "asked_epoch": now,
            "owner": f"release:{run['release']}",
        }

    def _drop_report(self, run: Mapping[str, Any]) -> None:
        for phase in run.get("phases") or ():
            self._wanted().pop(str(phase.get("await")), None)

    def reported(self, body: Mapping[str, Any]) -> None:
        """A build host's ``nix-awaited`` answer, only from the holder of
        the claim of a live read.

        :raises GitOpsError: ``gitops-request-invalid``."""
        entry = self._wanted().get(str(body.get("id")))
        if not isinstance(entry, dict) or entry.get("kind") != AWAIT_KIND:
            raise GitOpsError("gitops-request-invalid", "no such wanted report")
        host = str(body.get("host") or "")
        if (entry.get("claimed") or {}).get("host") != host:
            raise GitOpsError(
                "gitops-request-invalid", f"build host {host} holds no claim of it"
            )
        outcome = body.get("outcome")
        if outcome not in OUTCOMES:
            raise GitOpsError("gitops-request-invalid", "unknown outcome of a report")
        del self._wanted()[entry["id"]]
        run = self.runs().get(str(entry.get("run")))
        phase = next(
            (p for p in (run or {}).get("phases") or ()
             if p.get("await") == entry["id"]), None,
        )  # fmt: skip
        if run is None or phase is None or not active(run):
            return
        now = self.clock()
        reason = str(body.get("reason") or "")[:64] or None
        phase.pop("await", None)
        phase["report"] = {
            "outcome": outcome,
            "reason": reason,
            "message": str(body["message"])[:TEXT_CHARS]
            if body.get("message")
            else None,
            "read_by": host[:64],
            "at": _iso(now),
            "checks": [
                {"name": str(item.get("name"))[:64], "passed": bool(item.get("passed"))}
                for item in (body.get("attempt") or {}).get("checks") or ()
                if isinstance(item, Mapping)
            ][:32],
        }
        name = run["release"]
        if outcome == "passed" and body.get("store_path") != phase["store_path"]:
            phase["next_read"] = now + AWAIT_PAUSE  # it runs another system
        elif outcome == "passed":
            phase["state"] = "done"
            phase["reason"] = None
            _finished(phase, now)
            self._set(run, "running")
            self.log(f"release {name}: {phase['host']} runs {phase['commit'][:12]}")
        elif outcome == "failed":
            self._end(
                run, phase, "failed", reason or "host-deploy-failed",
                f"{phase['host']} did not deploy {phase['commit'][:12]}",
            )  # fmt: skip
        elif outcome == "unsigned":
            phase["next_read"] = now + AWAIT_PAUSE
            if phase["state"] != "waiting-signature":
                phase["state"] = "waiting-signature"
                command = self._countersign(run, phase)
                self._set(
                    run, "waiting", waiting_for="signature",
                    reason="host-second-signature-missing",
                    detail=f"{phase['host']} waits for its second signature",
                    next=command,
                )  # fmt: skip
                self.log(f"release {name}: {phase['host']} waits for: {command}")
        else:
            # Unreadable for now is not "signed": a signature's wait stays.
            unread = reason == "nix-rehearsal-unreachable"
            if unread:
                phase["next_read"] = now + AWAIT_PAUSE
            elif phase["state"] == "waiting-signature":
                phase["state"] = "waiting-host"
                self._set(run, "running")

    @staticmethod
    def _countersign(run: Mapping[str, Any], phase: Mapping[str, Any]) -> str:
        import shlex

        module = run.get("module") or "MODULE"
        ref = [phase["tag"]] if phase.get("tag") else []
        return shlex.join(
            ["piceli", "host", "countersign", phase["host"], *ref, "--infra", module]
        )

    # ------------------------------------------------------------ documents
    def _goes_on(self, run: Mapping[str, Any]) -> dict[str, Any]:
        """What ``resume`` needs: the hash of what is left, and whether it
        is another one than the approved."""
        try:
            plan, found, _ = self._again(run)
        except GitOpsError as error:
            return {"possible": False, "reason": error.code, "detail": str(error),
                    "hash": None, "approval_required": None, "plan": None}  # fmt: skip
        return {"possible": True, "reason": None, "detail": None, "hash": found,
                "approval_required": found != run["hash"], "plan": plan}  # fmt: skip

    def status(self) -> dict[str, dict[str, Any]]:
        """``release_runs`` of the status: what each Release may start, its
        run, and the request that waits to be served."""
        if self.view is None:
            declared: dict[str, Release] = {}
        else:
            declared = {item.name: item for item in self.view.releases}
        waiting = {
            str(item["body"].get("name")): {
                "request": item["key"], "kind": item["body"].get("kind"),
            }
            for item in self._queue()
        }  # fmt: skip
        found = {}
        for name in sorted({*declared, *self.runs(), *waiting}):
            run = self.runs().get(name)
            view = entry(run) if run else None
            stopped = run and not active(run) and run.get("state") != "done"
            if view is not None and stopped and self.view is not None:
                assert run is not None
                view["resume"] = self._goes_on(run)
            release = declared.get(name)
            found[name] = {
                "candidate": release.candidate if release else None,
                "phases": [item.release for item in release.phases] if release else [],
                "plans": self.offers.get(name, []),
                "run": view,
                "requested": waiting.get(name),
            }
        return found

    def history(self) -> dict[str, dict[str, Any]]:
        """``release_runs`` of the history: each Release's runs, newest first."""
        found = {}
        for name in sorted({*self.runs(), *(self.state.get(HISTORY_KEY) or {})}):
            run = self.runs().get(name)
            runs = [*([run] if run else []), *self._past(name)]
            found[name] = {"runs": [entry(item) for item in runs]}
        return found


# ---------------------------------------------------------------- plain data


def run_id(name: str, key: str) -> str:
    """The id of the run the request ``key`` starts."""
    return f"{name}-{key.rpartition('.')[2][:12]}"


def _approval(body: Mapping[str, Any], found: str, at: str) -> dict[str, Any]:
    via = body.get("via") if body.get("via") in ("cli", "ui") else None
    by = str(body["by"])[:120] if body.get("by") else None
    return {"via": via, "by": by, "at": at, "hash": found}


def _fresh(item: Mapping[str, Any]) -> dict[str, Any]:
    return {**item, "state": "pending", "reason": None, "detail": None,
            "started_at": None, "finished_at": None, "seconds": None,
            "published_at": None, "counted_seconds": 0.0}  # fmt: skip


def _finished(phase: dict[str, Any], now: float) -> None:
    began = _epoch(phase.get("started_at"))
    phase["finished_at"] = _iso(now)
    phase["seconds"] = None if began is None else round(max(0.0, now - began), 3)


def _differs(name: str, before: Mapping[str, Any], now: Mapping[str, Any]) -> str:
    """Which fields of a plan are not the approved ones (names, no values)."""
    fields = sorted(k for k in {*before, *now} if before.get(k) != now.get(k))
    return f"{name}: not the approved plan any more (another {', '.join(fields)})"


#: A phase's fields that only the controller uses.
_INTERNAL = ("await", "seen", "next_read", "reads", "again", "counted_seconds",
             "signature_seconds")  # fmt: skip


def entry(run: Mapping[str, Any]) -> dict[str, Any]:
    """A run as the status and the history show it."""
    hidden = ("plan", "publishes", "requests", "module")
    body = {key: value for key, value in run.items() if key not in hidden}
    phases = [
        {key: value for key, value in phase.items() if key not in _INTERNAL}
        for phase in run.get("phases") or ()
    ]
    return {"kind": "release-run", **body, "phases": phases}


def describe(run: Mapping[str, Any]) -> list[str]:
    """A run as text: the run, each phase, what it waits for."""
    from piceli.gitops.wait import duration

    waits = f" for {run['waiting_for']}" if run.get("waiting_for") else ""
    why = f" ({run['reason']})" if run.get("reason") else ""
    lines = [
        f"run {run.get('id')} of {str(run.get('candidate'))[:12]}: "
        f"{run.get('state')}{waits}{why}"
    ]
    for phase in run.get("phases") or ():
        what = f"publish {phase.get('release')} {phase.get('tag') or ''}".rstrip()
        line = (
            f"{phase.get('index')}. {what}@{str(phase.get('commit'))[:12]}: "
            f"{phase.get('state')}"
        )
        if phase.get("seconds") is not None:
            line += f" after {duration(phase['seconds'])}"
        elif phase.get("started_at"):
            line += f" since {phase['started_at']}"
        if phase.get("state") not in ("done", "pending", "publishing"):
            said = (phase.get("report") or {}).get("message")
            line += f"; {said}" if said else ""
        lines.append(line)
    if run.get("detail"):
        lines.append(str(run["detail"]))
    again = run.get("resume") or {}
    if again.get("possible") is False:
        lines.append(f"cannot be resumed: {again.get('detail')}")
    elif run.get("next"):
        lines.append(f"next: {run['next']}")
    return lines
