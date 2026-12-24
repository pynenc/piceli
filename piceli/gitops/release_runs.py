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

**Steps** (0.135.0). A phase may also be a
:class:`~piceli.gitops.candidate_steps.Step`: a command on a build host, run by
the runner of the release candidate's steps
(:mod:`piceli.infra.candidate_step_runner`). ``Publish(check=Step(...))`` runs
one once the host reported that it runs the release. The hash covers the whole
declaration of each and the commit it runs at. A step is asked for once: when
its build host took it and never said how it ended, the run stops, and only a
person's ``resume`` runs it again.

**Going back** (0.135.0). After a check that failed the run fails and the host
stays as it is, unless ``Publish(on_failed_check="rollback")``: then the build
host runs the host agent's own ``rollback`` (``piceli host rollback``), only to
the system the plan names (:meth:`ReleaseRuns._back_to`). The run fails all the
same. A host without an earlier published system, or with a second signature
key, is never taken back: the run stops for a person.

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
0.135.0: a ``checked-publish`` is also ``checking``, ``going-back`` or
``rollback-failed``; a ``step`` is ``waiting-build`` or ``running`` between
``pending`` and its end. ``work`` is what the step or the check did, and
``went_back`` how going back went.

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
from piceli.gitops.candidate_steps import Step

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
#: 0.135.0: the kind of a wanted build that takes a host back, and how long
#: that may take in all.
BACK_KIND = "nix-back"
BACK_SECONDS = 1800
#: 0.135.0: the first version whose runs have steps and checks; the kinds of
#: a phase; what follows a check that failed.
STEPS_SINCE = "0.135.0"
PUBLISH, CHECKED, STEP = "publish", "checked-publish", "step"
ON_FAILED_CHECK = ("stop", "rollback")
#: 0.135.0: how long a step waits for its build host to take it, how long
#: past its own timeout its answer may take, and how long its host must be
#: silent (after its claim lapsed) before its outcome is called unknown.
QUEUE_SECONDS = 3600
ANSWER_GRACE_SECONDS = 900
LOST_SECONDS = 120.0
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
STEP_FAILED = "gitops-release-step-failed"
STEP_UNKNOWN = "gitops-release-step-unknown"
CHECK_FAILED = "gitops-release-check-failed"
NO_WAY_BACK = "gitops-release-rollback-unavailable"
BACK_FAILED = "gitops-release-rollback-failed"
#: The gate could not be read this poll: looked at again on the next one,
#: until the phase's time limit.
_UNREADABLE = frozenset({"promotion-history-unreachable", "promotion-input-missing"})
#: A host that failed one publication takes only a newer one: resuming
#: publishes the same plan again.
_PUBLISH_AGAIN = frozenset({"host-rolled-back", "host-deploy-failed"})
#: 0.135.0: a host that ended a phase so does not run its release: that one is
#: no system to go back to.
_NOT_KEPT = _PUBLISH_AGAIN | {"host-pinned"}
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
    :param check: (0.135.0) A :class:`~piceli.infra.Step` run once the host
        reports that it runs the release; its command says with its exit code
        whether the release is good. It has no ``records``.
    :param on_failed_check: (0.135.0) What follows a check that failed:
        ``stop`` (the run fails, the host stays on the release) or
        ``rollback`` (the host also goes back to the system before).
    """

    release: Any
    time_limit: str = "1h"
    signature_limit: str = "24h"
    check: Step | None = None
    on_failed_check: str = "stop"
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
        if self.check is not None and not isinstance(self.check, Step):
            raise _invalid("Publish(check=) is a Step(...)")
        if self.check is not None and self.check.records:
            raise _invalid(
                f"Publish(check={self.check.name!r}) only looks: it has no records="
            )
        if self.on_failed_check not in ON_FAILED_CHECK:
            raise _invalid("Publish(on_failed_check=) is 'stop' or 'rollback'")
        if self.check is None and self.on_failed_check != "stop":
            raise _invalid("Publish(on_failed_check=) needs a check=")

    @property
    def key(self) -> str:
        return str(self.release)

    def to_dict(self) -> dict[str, Any]:
        # Another kind with a check: an older controller refuses it, and never
        # takes the host for released without the check.
        checked = {} if self.check is None else {
            "check": self.check.to_dict(),
            "on_failed_check": self.on_failed_check,
        }  # fmt: skip
        return {
            "kind": CHECKED if checked else PUBLISH,
            "release": self.release,
            "time_limit": self.time_limit,
            "signature_limit": self.signature_limit,
            **({"second_key": True} if self.second_key else {}),
            **checked,
        }

    @classmethod
    def from_dict(cls, value: Mapping[str, Any]) -> Publish:
        kind = value.get("kind") if isinstance(value, Mapping) else None
        if kind not in (PUBLISH, CHECKED):
            raise _invalid("a release's phase is Publish(...) or Step(...)")
        checked: dict[str, Any] = {}
        if kind == CHECKED:
            checked = {
                "check": Step.from_dict(value.get("check") or {}),
                "on_failed_check": str(value.get("on_failed_check") or "stop"),
            }
        return cls(
            value.get("release"),
            time_limit=str(value.get("time_limit") or "1h"),
            signature_limit=str(value.get("signature_limit") or "24h"),
            second_key=value.get("second_key") is True,
            **checked,
        )


def _key(phase: Any) -> str:
    """What names a phase in its Release: its host, or ``step:NAME``.
    ``phase``: a declared one, or one of a plan."""
    if isinstance(phase, Mapping):
        step = phase.get("kind") == STEP
        return f"step:{phase.get('name')}" if step else str(phase.get("release"))
    return f"step:{phase.name}" if isinstance(phase, Step) else str(phase.key)


def steps_of(phases: Sequence[Any]) -> list[Step]:
    """The steps and the checks among ``phases``, in order (0.135.0)."""
    found = [item if isinstance(item, Step) else item.check for item in phases]
    return [item for item in found if item is not None]


@dataclass(frozen=True)
class Release:
    """The hosts one release publishes, in order (0.133.0), with steps
    between them (0.135.0).

    :param name: Its name for ``piceli gitops release`` (a DNS label).
    :param candidate: The environment of ``Controller(candidate=)``: a run
        publishes what a ready candidate of it prebuilt.
    :param phases: :class:`Publish` and (0.135.0) :class:`~piceli.infra.Step`
        items, run one after the other; at least one ``Publish``.
    """

    name: str
    candidate: str
    phases: Sequence[Publish | Step] = ()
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
        if not all(isinstance(item, Publish | Step) for item in phases) or not any(
            isinstance(item, Publish) for item in phases
        ):
            raise _invalid(
                f"Release {self.name!r}: phases= is a list of Publish(...) and "
                "Step(...), with at least one Publish(...)"
            )
        names = [item.release for item in phases if isinstance(item, Publish)]
        if len(set(names)) != len(names):
            raise _invalid(f"Release {self.name!r} publishes a host twice")
        steps = [item.name for item in steps_of(phases)]
        if len(set(steps)) != len(steps):
            raise _invalid(f"Release {self.name!r} names a step or a check twice")
        object.__setattr__(self, "phases", phases)

    def resolved(self, releases: Sequence[Any], module: str | None) -> Release:
        """With what its :class:`~piceli.infra.NixRelease` s say (a second
        key), and the module's file name."""
        keyed = {item.name for item in releases if item.host.second_key is not None}
        phases = [
            replace(item, second_key=item.release in keyed)
            if isinstance(item, Publish)
            else item
            for item in self.phases
        ]
        return replace(self, phases=phases, module=module)

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "candidate": self.candidate,
            "phases": [
                item.to_dict()
                if isinstance(item, Publish)
                else {"kind": STEP, **item.to_dict()}
                for item in self.phases
            ],
            **({"module": self.module} if self.module else {}),
        }

    @classmethod
    def from_dict(cls, value: Mapping[str, Any]) -> Release:
        from piceli.infra.cluster import ClusterError

        if not isinstance(value, Mapping):
            raise _invalid("a release is Release(...)")

        def phase(item: Any) -> Publish | Step:
            if isinstance(item, Mapping) and item.get("kind") == STEP:
                return Step.from_dict(item)
            return Publish.from_dict(item)

        try:
            return cls(
                name=str(value.get("name") or ""),
                candidate=str(value.get("candidate") or ""),
                phases=[phase(item) for item in value.get("phases") or ()],
                module=value.get("module") or None,
            )
        except ClusterError as error:  # a Step's own refusal
            raise _invalid(str(error)) from None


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
        why = _check_steps(steps_of(release.phases), candidate, composition)
        if why is not None:
            return f"{where}: {why}"
        for phase in release.phases:
            if isinstance(phase, Step):
                continue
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


def _check_steps(steps: Sequence[Step], candidate: Any, composition: Any) -> Any:
    """Why the composition cannot hold a Release's ``steps``, or ``None``:
    what holds for the candidate's own steps holds for them."""
    from types import SimpleNamespace

    from piceli.gitops.candidate_steps import check_declared as declared

    if not steps:
        return None
    own = SimpleNamespace(
        steps=steps, releases=candidate.releases, rehearse=candidate.rehearse
    )
    return declared(own, composition)


def back_hosts(values: Sequence[Any]) -> frozenset[str]:
    """The releases a module's ``Release`` s let a run take back after a
    failed check (0.135.0)."""
    return frozenset(
        phase.release
        for item in values
        if isinstance(item, Release)
        for phase in item.phases
        if isinstance(phase, Publish) and phase.on_failed_check == "rollback"
    )


def report_hosts(values: Sequence[Any]) -> dict[str, Any]:
    """``{release: NixHost}`` of the hosts the ``Release`` s among a
    module's ``values`` publish: the only ones a build host reads for a run."""
    from piceli.infra.nix_releases import NixRelease

    named = {
        phase.release
        for item in values
        if isinstance(item, Release)
        for phase in item.phases
        if isinstance(phase, Publish)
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
                if phase.get("state") != "done" and phase.get("release")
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
    :param sources: (0.135.0) ``{key: Source}`` of the composition.
    :param candidate: (0.135.0) Its ``Controller(candidate=)``.
    """

    releases: Sequence[Release]
    targets: Mapping[str, Any]
    refs: Mapping[str, Any]
    module: str | None = None
    gap: float = GAP_SECONDS
    sources: Mapping[str, Any] = field(default_factory=dict)
    candidate: Any = None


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
    def _latest(
        self, target: Any, commit: str, run: Mapping[str, Any] | None = None
    ) -> tuple[str | None, str]:
        """The ``(tag, commit)`` the host follows now, when it is ``commit``.
        A branch may also be at records the steps of ``run`` put on top of it.

        :raises _Later: the source was not read this poll.
        :raises _Stop: it follows another commit."""
        assert self.view is not None
        refs = self.view.refs.get(target.source.key)
        if refs is None:
            raise _Later
        found = target.head(refs)
        follows = target.branch or target.pattern
        if found is not None and target.branch is not None:
            pushed = dict((run or {}).get("pushed") or {})
            head = str(found[1])
            while head != commit and head in pushed:
                head = str(pushed.pop(head))
            found = (found[0], head)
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

    def _step_entry(
        self, step: Step, commit: str, before: Mapping[str, Any] | None = None
    ) -> dict[str, Any]:
        """What the hash covers of a step or a check (0.135.0): its whole
        declaration and the commit it runs at. That is the commit the
        candidate ``commit`` prebuilt from the step's source; for another
        source or branch, its head now. ``before``: the approved entry, whose
        commit stays.

        :raises _Stop, _Later: it cannot run."""
        from piceli.gitops.candidate_steps import declared, step_branch, step_source

        assert self.view is not None
        setting, targets = self.view.candidate, self.view.targets
        if setting is None:
            raise _Stop(NOT_READY, f"step {step.name}: no Controller(candidate=)")
        ours = {
            name: targets[name].source.key
            for name in (*setting.releases, *setting.rehearse)
            if name in targets
        }
        key = step_source(step, list(ours.values()))
        source = self.view.sources.get(key) if key is not None else None
        if key is None or source is None:
            raise _Stop(NOT_READY, f"step {step.name} names no source of its own")
        main = str(setting.release_branch or "main")
        branch = step_branch(step, main)
        entry = declared(step, key, branch, str(source.url), source.records)
        if before and (before.get("source"), before.get("branch")) == (key, branch):
            return {**entry, "commit": before["commit"]}
        built = (self._candidates().get(commit) or {}).get("releases") or {}
        found = {
            str(item.get("commit"))
            for name, item in built.items()
            if ours.get(name) == key and item.get("commit")
        }
        if branch == main and len(found) == 1:
            return {**entry, "commit": found.pop()}
        refs = self.view.refs.get(key)
        if refs is None:
            raise _Later
        head = (getattr(refs, "branches", None) or {}).get(branch)
        if not head:
            raise _Stop(NOT_READY, f"step {step.name}: {key} has no branch {branch}")
        return {**entry, "commit": str(head)}

    def _back_to(self, phase: Publish, store_path: str) -> dict[str, Any]:
        """Where ``phase``'s host goes back to when its check fails (0.135.0):
        the last system the controller published for it that is not
        ``store_path`` and that the host is not known to have left. The build
        host compares it with the host's own previous system before it acts."""
        from piceli.infra.nix_releases import HISTORY_KEY as EVENTS

        name = phase.release
        events = [
            item
            for item in (self.state.get(EVENTS) or {}).get(name) or ()
            if item.get("state") == "published"
        ]
        record = self.nix.records().get(name) or {}
        last = record.get("published") or {}
        if all(item.get("store_path") != last.get("store_path") for item in events):
            events.append({
                "store_path": last.get("store_path"),
                "commit": record.get("published_commit"),
                "tag": record.get("published_tag"),
            })  # fmt: skip
        left = self._left(name)
        found: dict[str, Any] = {"tag": None, "commit": None, "store_path": None}
        for item in reversed(events):
            path = item.get("store_path")
            if not path or path == store_path:
                continue
            if path in left and (_epoch(item.get("finished_at")) or 0) <= left[path]:
                continue
            found = {key: item.get(key) for key in found}
            break
        why = None
        if found["store_path"] is None:
            why = "no-earlier-system"
        elif phase.second_key:
            why = "second-signature"
        return {"possible": why is None, "reason": why, **found}

    def _left(self, name: str) -> dict[str, float]:
        """``{store path: when}`` of the systems runs published for ``name``
        that the host did not keep."""
        found: dict[str, float] = {}
        for release in {*self.runs(), *(self.state.get(HISTORY_KEY) or {})}:
            current = self.runs().get(release)
            for run in [*([current] if current else []), *self._past(release)]:
                for phase in run.get("phases") or ():
                    back = (phase.get("went_back") or {}).get("state") == "done"
                    if phase.get("release") != name or not (
                        back or phase.get("reason") in _NOT_KEPT
                    ):
                        continue
                    path = str(phase.get("store_path"))
                    at = _epoch(phase.get("finished_at")) or 0.0
                    found[path] = max(found.get(path, 0.0), at)
        return found

    def _entry(
        self,
        phase: Publish | Step,
        index: int,
        commit: str,
        run: Mapping[str, Any] | None = None,
        before: Mapping[str, Any] | None = None,
    ) -> tuple[Any, Any]:
        """``(what the hash covers, the publish plan)`` of one phase for the
        candidate ``commit``, from the candidate's own prebuild. ``run``: the
        run it belongs to, ``before``: its entry as approved there.

        :raises _Stop, _Later: it cannot be published as prebuilt."""
        from piceli.gitops.candidate_releases import prebuilt_for
        from piceli.infra.nix_releases import digest, release_plan

        assert self.view is not None
        before = before or {}
        candidate = self._candidates().get(commit) or {}
        if isinstance(phase, Step):
            if candidate.get("state") != "ready":
                raise _Stop(
                    NOT_READY,
                    f"candidate {commit[:7]} is {candidate.get('state') or 'gone'}",
                )
            return {"index": index, **self._step_entry(phase, commit, before)}, None
        target = self.view.targets.get(phase.release)
        built = (candidate.get("releases") or {}).get(phase.release) or {}
        if target is None or target.public_key is None:
            raise _Stop(NOT_READY, f"{phase.release} cannot publish")
        if candidate.get("state") != "ready" or built.get("state") != "built":
            raise _Stop(
                NOT_READY,
                f"candidate {commit[:7]} is {candidate.get('state') or 'gone'}, "
                f"its prebuild of {phase.release} {built.get('state') or 'missing'}",
            )
        tag, head = self._latest(target, str(built.get("commit")), run)
        made = built.get("plan") or {}
        plan = release_plan(
            target, head, tag, made.get("pinned"), made.get("inputs") or (),
            made.get("git_hosts"), branch=target.branch,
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
        if phase.check is not None:
            entry |= self._check_entry(phase, commit, prebuilt["store_path"], before)
        return entry, plan

    def _check_entry(
        self, phase: Publish, commit: str, store_path: str, before: Mapping[str, Any]
    ) -> dict[str, Any]:
        """The part of a host's entry that says what its check runs and what
        follows when it fails (0.135.0)."""
        assert phase.check is not None
        check = self._step_entry(phase.check, commit, before.get("check"))
        back = phase.on_failed_check == "rollback"
        return {
            "check": check,
            "on_failed_check": phase.on_failed_check,
            **({"back": self._back_to(phase, store_path)} if back else {}),
        }

    def _plan(
        self,
        release: Release,
        commit: str,
        kept: Mapping[int, Any] | None = None,
        run: Mapping[str, Any] | None = None,
    ) -> tuple[dict[str, Any], str, list[Any]]:
        """``(the run's plan, its hash, the publish plans)`` (``None`` for a
        step's); ``kept``: the finished phases of ``run``, a run that is
        resumed, as they were approved.

        :raises _Stop, _Later:"""
        from piceli.infra.nix_releases import digest

        entries, publishes = [], []
        for index, phase in enumerate(release.phases, start=1):
            if kept and index in kept:
                entry, plan = kept[index]
            else:
                before = run["plan"]["phases"][index - 1] if run else None
                entry, plan = self._entry(phase, index, commit, run, before)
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

    def _check(self, publishes: Sequence[Mapping[str, Any] | None]) -> None:
        """Each publish plan as the controller makes it now is the given one
        (``None``: a step's, which has none).

        :raises GitOpsError: it is not, or it cannot be made."""
        from piceli.infra.nix_releases import digest
        from piceli.infra.promotion import PromotionError

        assert self.view is not None
        for plan in publishes:
            if plan is None:
                continue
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
            mine = {p.release for p in release.phases if isinstance(p, Publish)}
            same = sorted(taken & mine)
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
        self._drop_wanted(run)
        self._revoke(run)
        if run.get("state") != "done":
            run["superseded_by"] = by
        run.pop("publishes", None)
        past = self.state.setdefault(HISTORY_KEY, {})
        past[name] = [run, *self._past(name)][:MAX_RUNS]

    def _again(
        self, run: Mapping[str, Any]
    ) -> tuple[dict[str, Any], str, list[Any], frozenset[int]]:
        """The plan ``run`` would go on with: its finished phases as they
        were approved, the others as they are now; and the finished ones
        (0.135.0: a finished step that is declared otherwise now is not).

        :raises GitOpsError: it cannot go on; start a new run."""
        name = str(run["release"])
        release = self._declared(name)
        planned = run["plan"]["phases"]
        if [_key(item) for item in release.phases] != [_key(p) for p in planned]:
            raise GitOpsError(
                NOT_RESUMABLE, f"Release {name} declares other phases now"
            )
        kept = {}
        for phase, entry, publish, declared in zip(
            run["phases"], planned, run["publishes"], release.phases, strict=True
        ):
            if phase.get("state") != "done":
                continue
            if isinstance(declared, Step):
                try:
                    now, _ = self._entry(
                        declared, entry["index"], str(run["candidate"]), run, entry
                    )
                except (_Stop, _Later):
                    now = None  # the plan below says why
                if now == entry:
                    kept[entry["index"]] = (entry, None)
                continue
            record = self.nix.records().get(entry["release"]) or {}
            if record.get("published_commit") != entry["commit"]:
                raise GitOpsError(
                    NOT_RESUMABLE,
                    f"{entry['release']} was published at another commit since",
                )
            kept[entry["index"]] = (entry, publish)
        try:
            plan, found, publishes = self._plan(
                release, str(run["candidate"]), kept, run
            )
            return plan, found, publishes, frozenset(kept)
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
        mine.discard(None)
        for other, item in self.runs().items():
            if other != name and active(item):
                if mine & {phase.get("release") for phase in item["phases"]}:
                    raise GitOpsError(
                        RUNNING, f"run {item['id']} of {other} publishes the same host"
                    )
        plan, found, publishes, kept = self._again(run)
        approved = body.get("approve")
        if approved is not None and approved != found:
            raise GitOpsError(PLAN_CHANGED, f"the plan of {name} changed again")
        if found != run["hash"] and approved != found:
            raise GitOpsError(
                PLAN_CHANGED,
                f"what is left of run {run['id']} changed since it was approved: "
                f"review it with piceli gitops release status {name}",
            )
        left = [p["index"] for p in plan["phases"] if p["index"] not in kept]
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
                self._revoke(run)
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
            except _Later:  # a step that names another source than approved
                self._end(run, phase, "stopped", PLAN_CHANGED,
                          f"{_title(phase)}: not the approved plan any more")  # fmt: skip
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
        clock = {
            "waiting-signature": "signature_seconds",
            "going-back": "back_seconds",
        }.get(phase["state"], "counted_seconds")
        work = phase.get("work")
        if clock == "counted_seconds" and isinstance(work, Mapping):
            clock = (
                "work_seconds" if work.get("state") == "running" else "queue_seconds"
            )
        phase[clock] = round(float(phase.get(clock) or 0) + spent, 3)
        phase["seen"] = now

    def _end(
        self, run: dict[str, Any], phase: dict[str, Any], state: str, reason: str,
        detail: str, *, then: str | None = None,
    ) -> None:  # fmt: skip
        """The phase, and with it the run, ``failed`` or ``stopped`` (0.135.0:
        or ``rollback-failed``). ``then``: the next command (``resume``)."""
        name = run["release"]
        self._drop_wanted(run)
        self._revoke(run)
        phase.update(state=state, reason=reason, detail=detail[:TEXT_CHARS])
        _finished(phase, self.clock())
        stopped = state == "stopped"
        self._set(
            run, "waiting" if stopped else "failed",
            waiting_for="approval" if stopped else None,
            reason=reason, detail=detail[:TEXT_CHARS],
            next=then or f"piceli gitops release resume {name}",
        )  # fmt: skip
        self.log(f"release {name}: {_title(phase)} {state} ({reason}): {detail}")

    def _revoke(self, run: Mapping[str, Any]) -> None:
        """The run's approval ends with it, whichever way: ``piceli gitops
        sync`` of the same plan asks a person. A resume compares the plan
        again."""
        for phase in run.get("phases") or ():
            record = self.nix.records().get(str(phase.get("release"))) or {}
            if (record.get("approval") or {}).get("run") == run.get("id"):
                record.pop("approved_digest", None)

    def _phase(self, run: dict[str, Any], phase: dict[str, Any]) -> None:
        if phase.get("kind") == STEP:
            self._step(run, phase)
            return
        if phase.get("kind") not in (PUBLISH, CHECKED):
            raise _Stop(
                PLAN_CHANGED, f"phase {phase.get('index')} is of a kind unknown here"
            )
        if phase["state"] in ("checking", "going-back"):
            self._replaced(phase)
            if phase["state"] == "checking":
                self._checking(run, phase)
            else:
                self._going_back(run, phase)
            return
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

    # ------------------------------------------------------------ steps, checks
    def _approved(self, run: Mapping[str, Any], phase: Mapping[str, Any]) -> Any:
        """The declared phase, once it and the run's plan are still what was
        approved; besides a step's own entry, which its caller compares.

        :raises _Stop: they are not."""
        from piceli.infra.nix_releases import digest

        planned = run["plan"]["phases"]
        # The hash is what was approved: whatever the state file says
        # besides, what it does not cover is not asked for.
        if (
            digest(run["plan"]) != run["hash"]
            or run["hash"] != run["approval"]["hash"]
            or _key(planned[phase["index"] - 1]) != _key(phase)
        ):
            raise _Stop(PLAN_CHANGED, "the run's plan is not the approved one")
        try:
            declared = self._declared(run["release"])
        except GitOpsError as error:
            raise _Stop(error.code, str(error)) from None
        if [_key(item) for item in declared.phases] != [_key(p) for p in planned]:
            raise _Stop(PLAN_CHANGED, f"Release {run['release']} declares other phases")
        return declared.phases[phase["index"] - 1]

    def _checked(self, run: Mapping[str, Any], phase: Mapping[str, Any]) -> None:
        """A host's check, and what follows it, are still the approved ones.
        Its tag may have moved on: the host is published already.

        :raises _Stop: they are not."""
        declared = self._approved(run, phase)
        entry = run["plan"]["phases"][phase["index"] - 1]
        if declared.check is None:
            raise _Stop(PLAN_CHANGED, f"{_title(phase)} is declared without its check")
        found = {
            **{key: value for key, value in entry.items() if key != "second_key"},
            **declared.to_dict(),
            **self._check_entry(
                declared, str(run["candidate"]), entry["store_path"], entry
            ),
        }
        if found != entry:
            raise _Stop(PLAN_CHANGED, _differs(_title(phase), entry, found))

    def _step(self, run: dict[str, Any], phase: dict[str, Any]) -> None:
        """One poll of a step between two hosts."""
        entry = run["plan"]["phases"][phase["index"] - 1]
        if phase["state"] == "pending":
            phase["started_at"] = phase.get("started_at") or _iso(self.clock())
            found, _ = self._entry(
                self._approved(run, phase), phase["index"], run["candidate"], run, entry
            )
            if found != entry:
                raise _Stop(PLAN_CHANGED, _differs(_title(phase), entry, found))
            self._ask_step(run, phase, entry)
            phase["state"] = "waiting-build"
            return
        work = self._work(run, phase, entry)
        if work["state"] == "failed":
            self._tell(run, phase, entry, "failed")
            self._end(
                run, phase, "failed", STEP_FAILED,
                f"{_title(phase)} failed on {entry['builder']}: {work.get('detail')}",
            )  # fmt: skip
        elif work["state"] == "done":
            phase["state"] = "done"
            _finished(phase, self.clock())
            if work.get("commit") and work.get("parent"):
                run.setdefault("pushed", {})[work["commit"]] = work["parent"]
            self._tell(run, phase, entry, "done")
            self.log(f"release {run['release']}: {_title(phase)} done")
        else:
            phase["state"] = (
                "running" if work["state"] == "running" else "waiting-build"
            )

    def _checking(self, run: dict[str, Any], phase: dict[str, Any]) -> None:
        """One poll of a host's check."""
        entry = run["plan"]["phases"][phase["index"] - 1]
        check = entry["check"]
        if phase.get("work") is None:
            self._checked(run, phase)
            self._ask_step(run, phase, check)
            return
        work = self._work(run, phase, check)
        what = f"check {check['name']} of {phase['release']}"
        if work["state"] == "done":
            phase["state"], phase["reason"] = "done", None
            _finished(phase, self.clock())
            self._tell(run, phase, check, "done")
            self.log(f"release {run['release']}: {what} passed")
            return
        if work["state"] != "failed":
            return
        self._tell(run, phase, check, "failed")
        said = f"on {check['builder']}: {work.get('detail')}"
        if not work.get("ran"):
            # It says nothing about the host: nothing is undone for it.
            self._end(
                run, phase, "failed", STEP_FAILED,
                f"{what} could not run {said}; {phase['host']} keeps the release",
            )  # fmt: skip
            return
        if phase["on_failed_check"] != "rollback":
            self._end(
                run, phase, "failed", CHECK_FAILED,
                f"{what} failed {said}; {phase['host']} keeps the release",
            )  # fmt: skip
            return
        self._checked(run, phase)
        back = entry["back"]
        if not back["possible"]:
            self._end(
                run, phase, "stopped", NO_WAY_BACK,
                f"{phase['host']} keeps the release that failed {check['name']}: "
                f"{_no_way(back)}; {what} failed {said}",
                then=self._host_command(run, phase, "rollback")
                if back["store_path"] else None,
            )  # fmt: skip
            return
        phase["state"] = "going-back"
        phase["went_back"] = {"state": "running", "to": dict(back), "reason": None,
                              "started_at": _iso(self.clock())}  # fmt: skip
        self._revoke(run)  # no sync puts the release there again meanwhile
        phase.pop("next_read", None)
        self.log(f"release {run['release']}: {what} failed; going back to {_ref(back)}")

    def _ask_step(
        self, run: Mapping[str, Any], phase: dict[str, Any], entry: Mapping[str, Any]
    ) -> None:
        """Ask the step's build host to run ``entry`` (a step's, a check's)."""
        from piceli.gitops.candidate_steps import KIND, declared, wanted_step
        from piceli.infra.nix_releases import digest
        from piceli.infra.remote_builds import build_id

        step, now = Step.from_dict(entry), self.clock()
        name = f"{run['release']}/{step.name}"
        wanted = wanted_step(
            run["candidate"], self._candidates().get(run["candidate"]) or {}, step,
            head=entry["commit"], url=entry["url"], now=now,
            attempt=int(run["resumed"]) + 1, source=entry["source"],
            environment=self._declared(run["release"]).candidate,
            branch=entry["branch"], source_records=entry["source_records"],
        )  # fmt: skip
        own = declared(
            step,
            entry["source"],
            entry["branch"],
            entry["url"],
            entry["source_records"],
        )
        wanted |= {
            "id": build_id(KIND, {"run": run["id"], "resumed": run["resumed"],
                                  "phase": phase["index"], "step": name}),
            "step": name,
            "run": run["release"],
            "declared": digest(own),
            "owner": f"release:{run['release']}",
        }  # fmt: skip
        self._wanted()[wanted["id"]] = wanted
        phase["work"] = {"state": "waiting", "build": wanted["id"],
                         "asked_at": _iso(now)}  # fmt: skip
        self.log(f"release {run['release']}: step {step.name} asked of {step.builder}")

    def _work(
        self, run: Mapping[str, Any], phase: dict[str, Any], entry: Mapping[str, Any]
    ) -> dict[str, Any]:
        """What the asked step did so far: ``waiting``, ``running``, ``done``
        or ``failed``. It is offered once: a build host that took it and does
        not say how it ended leaves its outcome unknown.

        :raises _Stop: it is unknown."""
        from piceli.gitops.candidate_steps import apply_failure
        from piceli.infra.remote_builds import live_claim

        work: dict[str, Any] = phase["work"]
        if work["state"] in ("done", "failed"):
            return work
        now, what = self.clock(), f"{entry['builder']} took step {entry['name']}"
        unknown = (
            f"{what} and did not say how it ended: it may have done its work. "
            "Look at what it did; resume runs it again"
        )
        wanted = self._wanted().get(work["build"])
        if wanted is None:
            raise _Stop(STEP_UNKNOWN, unknown)
        wanted["asked_epoch"] = now
        if wanted.get("failed"):
            del self._wanted()[work["build"]]
            work |= apply_failure({}, wanted, wanted["failed"], now=now)
            return work
        claimed = live_claim(wanted, now)
        if claimed:
            work.pop("lost", None)
            work.update(
                state="running", host=claimed.get("host"), started_at=claimed.get("at")
            )
            limit = Step.from_dict(entry).timeout_seconds + ANSWER_GRACE_SECONDS
            if float(phase.get("work_seconds") or 0) > limit:
                raise _Stop(STEP_UNKNOWN, unknown)
        elif wanted.get("claimed"):
            # Silent: the controller may have been the one that was away, so
            # the host gets a moment to report.
            if now - work.setdefault("lost", now) >= LOST_SECONDS:
                raise _Stop(STEP_UNKNOWN, unknown)
        elif float(phase.get("queue_seconds") or 0) >= QUEUE_SECONDS:
            work |= {"state": "failed", "detail": (
                f"no build host took it in {QUEUE_SECONDS // 60}m: {entry['builder']} "
                "must run piceli builder serve with this same Release"
            )}  # fmt: skip
            self._wanted().pop(work["build"], None)
        return work

    def stepped(self, body: Mapping[str, Any]) -> bool:
        """A build host's ``candidate-step-done`` (0.135.0); ``False``: it is
        no step of a release run.

        :raises GitOpsError: ``gitops-request-invalid``."""
        from piceli.gitops.candidate_steps import KIND, apply_answer

        entry = self._wanted().get(str(body.get("id")))
        if (
            not isinstance(entry, dict)
            or entry.get("kind") != KIND
            or not entry.get("run")
        ):
            return False
        found = apply_answer({}, entry, body, now=self.clock())  # raises first
        del self._wanted()[entry["id"]]
        run = self.runs().get(str(entry["run"])) or {}
        for phase in run.get("phases") or ():
            work = phase.get("work") or {}
            if work.get("build") == entry["id"] and active(run):
                parent = body.get("parent")
                work.pop("lost", None)
                work |= {
                    **found,
                    "finished_at": found["at"],
                    "ran": body.get("ran") is True,
                    "parent": parent if _COMMIT.fullmatch(str(parent)) else None,
                }
        return True

    def _tell(
        self, run: Mapping[str, Any], phase: Mapping[str, Any],
        entry: Mapping[str, Any] | None, state: str,
    ) -> None:  # fmt: skip
        """Send how a step, a check or (``entry`` ``None``) going back ended
        to the telemetry, as a publish sends its own end."""
        hook = getattr(getattr(self.nix, "telemetry", None), "release_step", None)
        if not callable(hook):
            return
        did = phase["work"] if entry is not None else phase["went_back"]
        part = "rollback" if entry is None else (
            "step" if phase.get("kind") == STEP else "check"
        )  # fmt: skip
        hook({
            "id": f"{run['id']}/{run['resumed']}/{phase['index']}/{part}",
            "release": run["release"],
            "run": run["id"],
            "part": part,
            "name": phase["host"] if entry is None else entry["name"],
            "commit": phase.get("commit"),
            "host": did.get("host"),
            "state": state,
            "reason": did.get("reason"),
            "requested_at": did.get("asked_at") or did.get("started_at"),
            "started_at": did.get("started_at"),
            "finished_at": _iso(self.clock()),
        })  # fmt: skip

    # ------------------------------------------------------------ going back
    def _going_back(self, run: dict[str, Any], phase: dict[str, Any]) -> None:
        """One poll while the build host takes the host back."""
        if float(phase.get("back_seconds") or 0) >= BACK_SECONDS:
            said = (phase.get("report") or {}).get("message") or "no answer"
            self._not_back(
                run, phase, TIMED_OUT, f"after {BACK_SECONDS // 60}m: {said}"
            )
            return
        self._host(run, phase)

    def _not_back(
        self, run: dict[str, Any], phase: dict[str, Any], reason: str, said: str
    ) -> None:
        phase["went_back"].update(
            state="failed", reason=reason, detail=said[:TEXT_CHARS],
            finished_at=_iso(self.clock()),
        )  # fmt: skip
        self._tell(run, phase, None, "failed")
        self._end(
            run, phase, "rollback-failed", BACK_FAILED,
            f"{phase['host']} failed its check {phase['check']['name']} and is NOT "
            f"known to be back on {_ref(phase['back'])}: {said}",
            then=self._host_command(run, phase, "status"),
        )  # fmt: skip

    def _went_back(self, run: dict[str, Any], phase: dict[str, Any]) -> None:
        phase["went_back"].update(state="done", finished_at=_iso(self.clock()))
        self._tell(run, phase, None, "done")
        check = phase["check"]
        self._end(
            run, phase, "failed", CHECK_FAILED,
            f"{phase['host']} is back on {_ref(phase['back'])} and held there until "
            f"{self._host_command(run, phase, 'unpin')}: check {check['name']} failed "
            f"on {check['builder']}: {(phase.get('work') or {}).get('detail')}",
        )  # fmt: skip

    def _replaced(self, phase: Mapping[str, Any]) -> None:
        """:raises _Stop: another publish of the host went past its approval,
        so the host may no longer run this one. A newer tag that only waits for
        its approval changes nothing."""
        record = self.nix.records().get(phase["release"]) or {}
        if record.get("plan_digest") != phase["publish_digest"] and record.get(
            "state"
        ) in ("waiting-build", "publishing", "published"):
            raise _Stop(
                SUPERSEDED, f"another plan of {phase['release']} took its place"
            )

    # ------------------------------------------------------------ publish
    def _begin(self, run: dict[str, Any], phase: dict[str, Any]) -> None:
        """Ask for the phase's publish, or take the one that is there."""
        from piceli.infra.nix_releases import digest
        from piceli.infra.promotion import PromotionError

        assert self.view is not None
        entry = run["plan"]["phases"][phase["index"] - 1]
        approved = run["publishes"][phase["index"] - 1]
        # As :meth:`_approved`, before a publish that is there is taken.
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
        # The candidate, the ref the host follows and the declaration again.
        found, _ = self._entry(
            self._approved(run, phase), phase["index"], run["candidate"], run, entry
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
        """Ask the build host to read the host's report (0.135.0: or to take
        the host back, while it goes back); keep asking."""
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
        kind = BACK_KIND if phase["state"] == "going-back" else AWAIT_KIND
        if kind == BACK_KIND:
            plan["back"] = {
                "host": phase["host"],
                "store_path": phase["store_path"],
                "to": phase["back"]["store_path"],
            }
        else:
            plan["await"] = {
                "host": phase["host"],
                "store_path": phase["store_path"],
                "published_at": phase["published_at"],
                "timeout": AWAIT_SECONDS,
            }
        phase["reads"] = int(phase.get("reads") or 0) + 1
        found = build_id(
            kind,
            {"run": run["id"], "resumed": run["resumed"], "phase": phase["index"],
             "read": phase["reads"], "digest": digest(plan)},
        )  # fmt: skip
        phase["await"] = found
        wanted[found] = {
            "id": found,
            "kind": kind,
            "release": phase["release"],
            "run": run["release"],
            "builder": target.builder,
            "label": f"{kind.removeprefix('nix-')}-{phase['commit'][:12]}-{phase['release']}",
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

    def _drop_wanted(self, run: Mapping[str, Any]) -> None:
        """What the run asked of build hosts goes with it."""
        for phase in run.get("phases") or ():
            self._wanted().pop(str(phase.get("await")), None)
            work = phase.get("work") or {}
            self._wanted().pop(str(work.get("build")), None)

    def reported(self, body: Mapping[str, Any]) -> None:
        """A build host's ``nix-awaited`` answer, only from the holder of
        the claim of a live read.

        :raises GitOpsError: ``gitops-request-invalid``."""
        entry = self._wanted().get(str(body.get("id")))
        if not isinstance(entry, dict) or entry.get("kind") not in (
            AWAIT_KIND,
            BACK_KIND,
        ):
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
        if entry["kind"] == BACK_KIND:
            phase["went_back"]["host"] = host[:64]
            if outcome == "passed" and (
                body.get("store_path") == phase["back"]["store_path"]
            ):
                self._went_back(run, phase)
            elif outcome == "failed":
                said = str((phase["report"] or {}).get("message") or reason)
                self._not_back(run, phase, reason or "host-rollback-failed", said)
            else:
                phase["next_read"] = now + AWAIT_PAUSE
            return
        if outcome == "passed" and body.get("store_path") != phase["store_path"]:
            phase["next_read"] = now + AWAIT_PAUSE  # it runs another system
        elif outcome == "passed":
            if phase.get("kind") == CHECKED:  # 0.135.0: not done yet
                phase["state"] = "checking"
            else:
                phase["state"] = "done"
                phase["reason"] = None
                _finished(phase, now)
            self._set(run, "running")
            self.log(f"release {name}: {phase['host']} runs {phase['commit'][:12]}")
        elif outcome == "failed":
            self._end(
                run, phase, "failed", reason or "host-deploy-failed",
                f"{phase['host']} did not deploy {phase['commit'][:12]}"
                + (
                    "; it is held where it is until "
                    + self._host_command(run, phase, "unpin")
                    if reason == "host-pinned" else ""
                ),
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
        ref = [phase["tag"]] if phase.get("tag") else []
        return ReleaseRuns._host_command(run, phase, "countersign", *ref)

    @staticmethod
    def _host_command(
        run: Mapping[str, Any], phase: Mapping[str, Any], action: str, *words: str
    ) -> str:
        """``piceli host ACTION`` of the phase's host, for a person to run."""
        import shlex

        module = run.get("module") or "MODULE"
        return shlex.join(
            ["piceli", "host", action, phase["host"], *words, "--infra", module]
        )

    # ------------------------------------------------------------ documents
    def _goes_on(self, run: Mapping[str, Any]) -> dict[str, Any]:
        """What ``resume`` needs: the hash of what is left, and whether it
        is another one than the approved."""
        try:
            plan, found, _, _ = self._again(run)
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
                "phases": [_key(item) for item in release.phases] if release else [],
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
            "published_at": None, "counted_seconds": 0.0,
            # None for a step: a 0.133.0 controller reads it, then stops there
            "release": item.get("release")}  # fmt: skip


def _finished(phase: dict[str, Any], now: float) -> None:
    began = _epoch(phase.get("started_at"))
    phase["finished_at"] = _iso(now)
    phase["seconds"] = None if began is None else round(max(0.0, now - began), 3)


def _differs(name: str, before: Mapping[str, Any], now: Mapping[str, Any]) -> str:
    """Which fields of a plan are not the approved ones (names, no values)."""
    fields = sorted(k for k in {*before, *now} if before.get(k) != now.get(k))
    return f"{name}: not the approved plan any more (another {', '.join(fields)})"


def _title(phase: Mapping[str, Any]) -> str:
    """A phase in a sentence: its release, or ``step NAME``."""
    if phase.get("kind") == STEP:
        return f"step {phase.get('name')}"
    return str(phase.get("release"))


def _ref(item: Mapping[str, Any]) -> str:
    """``web-v1.0.0@abc123456789`` of a system to go back to."""
    return f"{item.get('tag') or ''}@{str(item.get('commit'))[:12]}"


def _no_way(back: Mapping[str, Any]) -> str:
    """Why a run cannot take the host back."""
    if back.get("reason") == "second-signature":
        return "it demands a second signature, so a person takes it back"
    return "the controller published no earlier system for it"


def describe_step(entry: Mapping[str, Any]) -> list[str]:
    """What a step or a check of a plan runs, for ``gitops release plan``."""
    import shlex

    records = entry.get("records") or ()
    lines = [
        f"{entry['name']} on {entry['builder']}: {shlex.join(entry['command'])}",
        f"at {entry['source']}@{entry['commit'][:12]} (at most {entry['timeout']})",
    ]
    if entry.get("secrets"):
        lines.append(f"with the secrets {', '.join(entry['secrets'])}")
    if records:
        lines.append(f"pushes {', '.join(records)} to {entry['branch']}")
    return lines


def describe_back(phase: Mapping[str, Any]) -> str:
    """What follows a failed check, for ``gitops release plan``."""
    if phase.get("on_failed_check") != "rollback":
        return f"if it fails: stop; {phase['host']} keeps the release"
    back = phase["back"]
    if not back["possible"]:
        return f"if it fails: stop for a person; no way back: {_no_way(back)}"
    return f"if it fails: back to {_ref(back)} (system {back['store_path']})"


#: A phase's fields that only the controller uses.
_INTERNAL = ("await", "seen", "next_read", "reads", "again", "counted_seconds",
             "signature_seconds", "back_seconds", "work_seconds",
             "queue_seconds")  # fmt: skip


def entry(run: Mapping[str, Any]) -> dict[str, Any]:
    """A run as the status and the history show it."""
    hidden = ("plan", "publishes", "requests", "module", "pushed")
    body = {key: value for key, value in run.items() if key not in hidden}
    phases = [
        {key: value for key, value in phase.items() if key not in _INTERNAL}
        for phase in run.get("phases") or ()
    ]
    return {"kind": "release-run", **body, "phases": phases}


def _describe_work(phase: Mapping[str, Any], step: bool) -> list[str]:
    """What a step or a check did, and how going back went, as text."""
    work, back = phase.get("work") or {}, phase.get("went_back") or {}
    lines = []
    if work and not step:
        check = phase.get("check") or {}
        lines.append(
            f"   check {check.get('name')} on {check.get('builder')}: {work.get('state')}"
        )
    if work.get("commit"):
        lines.append(f"   pushed {str(work['commit'])[:12]} to {phase.get('branch')}")
    if work.get("state") == "failed":
        tail = [item for item in str(work.get("log_tail") or "").splitlines() if item]
        lines += [f"     {item}" for item in tail[-10:]]
    if back:
        lines.append(f"   back to {_ref(back.get('to') or {})}: {back.get('state')}")
    return lines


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
        step = phase.get("kind") == STEP
        what = (
            f"{_title(phase)} on {phase.get('builder')} {phase.get('source')}"
            if step
            else f"publish {phase.get('release')} {phase.get('tag') or ''}".rstrip()
        )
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
        lines += _describe_work(phase, step)
    if run.get("detail"):
        lines.append(str(run["detail"]))
    again = run.get("resume") or {}
    if again.get("possible") is False:
        lines.append(f"cannot be resumed: {again.get('detail')}")
    elif run.get("next"):
        lines.append(f"next: {run['next']}")
    return lines
