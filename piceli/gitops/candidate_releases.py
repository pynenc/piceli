"""Prebuilt and rehearsed releases of a release candidate (0.99.0).

``Candidate(releases=(web_release,), rehearse=(canary_release,))`` makes a
candidate of commit ``c`` also prepare the declared
:class:`~piceli.infra.NixRelease` s, once its image copies are done:

- **prebuild**: for each release, the head ``H`` of the candidate's
  ``release_branch`` in the release's source. When ``H``'s ``flake.lock``
  pins the gate's input to ``c``, the controller asks for a commit-only
  publish of ``H`` (a wanted build of kind ``nix-publish``, no tag, no
  pointer, the entry names ``candidate``). The build host builds, signs and
  pushes the closure and uploads its manifest, as for any publish. A later
  tag (or branch) publish of ``H`` then names the prebuild in its plan
  (``prebuilt``, :func:`prebuilt_for`): the build host only moves pointers.
- **rehearse**: a ``rehearse`` release is prebuilt too, then the controller
  asks for a wanted build of kind ``nix-rehearse``: the build host moves the
  rehearsal host's branch pointer to the prebuilt closure and waits until
  the host deployed it and ran its checks; it answers ``nix-rehearsed``.

The record of each release is ``state["candidates"][c]["releases"][name]``:
``state`` (``waiting``, ``building``, ``built``, ``failed``), ``commit``
(``H``), ``build`` (the wanted build's id), ``store_path``, ``nar_hash``,
``manifest_sha256``, ``reason``, ``detail`` and, for a ``rehearse``
release, ``rehearsal`` (``state``: ``waiting``, ``running``, ``passed``,
``failed``; ``reason``, ``detail``, ``checks``, ``at``, ``host``).

The candidate is ``ready`` once its copies are done, every release is
``built`` and every rehearsal ``passed``. It fails with
``candidate-release-failed`` or ``candidate-rehearsal-failed``; it keeps
building with ``candidate-release-not-pinned`` while a head pins another
commit.

Importing this module is side-effect free.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from piceli.infra.nix_releases import REHEARSE_KIND

#: A prebuild failed (the build host answered ``build-failed``).
RELEASE_FAILED = "candidate-release-failed"
#: The head of the release branch pins another commit (the candidate waits).
NOT_PINNED = "candidate-release-not-pinned"
#: A rehearsal failed or timed out.
REHEARSAL_FAILED = "candidate-rehearsal-failed"
#: Seconds the build host waits for the rehearsal host.
REHEARSE_TIMEOUT = 1800
#: A release's states, and a rehearsal's.
RELEASE_STATES = ("waiting", "building", "built", "failed")
REHEARSAL_STATES = ("waiting", "running", "passed", "failed")
#: What a ``nix-rehearsed`` answer may say.
OUTCOMES = ("passed", "failed", "timeout")
#: Checks of a rehearsal kept, and the longest text kept.
MAX_CHECKS = 32
TEXT_CHARS = 300
_REV = re.compile(r"[0-9a-f]{40}")
#: A manifest's digest, as ``manifest_digest`` gives it.
_DIGEST = re.compile(r"sha256:[0-9a-f]{64}")


def _iso(seconds: float) -> str:
    return datetime.fromtimestamp(seconds, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _text(value: Any, size: int = TEXT_CHARS) -> str | None:
    return None if value is None else str(value)[:size]


@dataclass(frozen=True)
class ReleaseView:
    """What the controller knows of its releases this poll.

    :param targets: ``{name: ReleaseTarget}`` of the composition.
    :param refs: ``{source key: refs}`` (each with ``branches``).
    :param lock: ``lock(target, commit)``: the commit's ``flake.lock``
        (``None``: none or unreadable).
    :param gate: ``gate(target, commit)``: ``pinned`` of the commit, or
        :class:`~piceli.infra.promotion.PromotionError`.
    :param sources: The composition's ``(key, url)`` (private inputs).
    """

    targets: Mapping[str, Any]
    refs: Mapping[str, Any]
    lock: Callable[[Any, str], bytes | None]
    gate: Callable[[Any, str], Mapping[str, Any]]
    sources: Sequence[tuple[str, str]] = field(default=())


# ---------------------------------------------------------------- composition


def check_declared(candidate: Any, composition: Any) -> str | None:
    """Why the composition cannot hold ``candidate``'s releases, or ``None``.

    Each name is a declared ``NixRelease`` with a gate whose environment is
    the candidate's and whose source is the candidate's source; a
    ``rehearse`` release's host follows ``Branch(...)``."""
    names = (*candidate.releases, *candidate.rehearse)
    if not names:
        return None
    env = composition.environment(candidate.environment)
    followed = [source.key for source, _ in getattr(env, "sources", ())]
    source = candidate.source or (followed[0] if followed else None)
    targets = {item.name: item for item in composition.nix_releases}
    for name in names:
        target = targets.get(name)
        if target is None:
            return f"Candidate names {name!r}, which is no NixRelease"
        gate = target.gate
        if gate is None:
            return (
                f"Candidate names NixRelease {name!r}, which has no gate: "
                f"declare gate=Promotion(..., environment={candidate.environment!r})"
            )
        if gate.environment != candidate.environment or gate.source_key != source:
            return (
                f"Candidate names NixRelease {name!r}, whose gate checks "
                f"{gate.source_key!r} in {gate.environment!r}, not the "
                f"candidate's {source!r} in {candidate.environment!r}"
            )
        if name in candidate.rehearse and target.branch is None:
            return (
                f"Candidate(rehearse=) names NixRelease {name!r}, whose host "
                "does not follow Branch(...)"
            )
    return None


# ---------------------------------------------------------------- tag plans


def prebuilt_for(
    state: Mapping[str, Any], target: Any, plan: Mapping[str, Any]
) -> dict[str, Any] | None:
    """The ``prebuilt`` field of a tag (or branch) ``plan`` of ``target``:
    a candidate's built prebuild of the same release at the plan's commit,
    with the same attribute, cache, inputs and pinned commit; ``None``
    without one."""
    from piceli.gitops.candidates import STATE_KEY

    records = state.get(STATE_KEY) or {}
    for commit in sorted(records):
        record = records[commit]
        found = (record.get("releases") if isinstance(record, Mapping) else None) or {}
        release = found.get(target.name) if isinstance(found, Mapping) else None
        if not isinstance(release, Mapping) or release.get("state") != "built":
            continue
        before = release.get("plan") or {}
        if release.get("commit") != plan.get("commit") or any(
            before.get(key) != plan.get(key)
            for key in (
                "name",
                "attribute",
                "cache",
                "inputs",
                "credentials",
                "git_hosts",
            )
        ):
            continue
        if (before.get("pinned") or {}).get("commit") != (plan.get("pinned") or {}).get(
            "commit"
        ):
            continue
        prebuilt = _prebuilt(release, commit)
        if prebuilt is not None:
            return prebuilt
    return None


def _prebuilt(release: Mapping[str, Any], candidate: str) -> dict[str, Any] | None:
    store, nar, sha = (
        release.get(key) for key in ("store_path", "nar_hash", "manifest_sha256")
    )
    if not (
        isinstance(store, str)
        and store.startswith("/nix/store/")
        and isinstance(nar, str)
        and nar.startswith("sha256:")
        and isinstance(sha, str)
        and _DIGEST.fullmatch(sha)
        and _REV.fullmatch(candidate)
    ):
        return None
    return {
        "store_path": store,
        "nar_hash": nar,
        "manifest_sha256": sha,
        "candidate": candidate,
    }


# ---------------------------------------------------------------- controller


class CandidateReleases:
    """The releases of the candidates of one declaration: the wanted builds
    they ask for, the answers, the verdict.

    :param state: The controller's state (the candidates and the wanted
        builds).
    :param candidate: The :class:`~piceli.gitops.candidates.Candidate`.
    """

    def __init__(
        self,
        state: dict[str, Any],
        candidate: Any,
        *,
        clock: Callable[[], float],
        log: Callable[[str], None] = lambda _m: None,
    ) -> None:
        self.state = state
        self.candidate = candidate
        self.clock = clock
        self.log = log
        self.view: ReleaseView | None = None

    @property
    def names(self) -> tuple[str, ...]:
        return (*self.candidate.releases, *self.candidate.rehearse)

    def _wanted(self) -> dict[str, Any]:
        from piceli.infra.remote_builds import STATE_KEY as WANTED

        found: dict[str, Any] = self.state.setdefault(WANTED, {})
        return found

    def _records(self) -> dict[str, Any]:
        from piceli.gitops.candidates import STATE_KEY

        found: dict[str, Any] = self.state.setdefault(STATE_KEY, {})
        return found

    # ------------------------------------------------------------ the verdict
    def advance(
        self, commit: str, record: dict[str, Any], now: float
    ) -> tuple[str, str | None, str | None]:
        """Move each release of the candidate ``commit`` on (one poll):
        ``("ready" | "building" | "failed", reason, detail)``."""
        releases = record.setdefault("releases", {})
        for gone in [name for name in releases if name not in self.names]:
            self._drop_release(releases.pop(gone))
        for name in self.names:
            release = releases.setdefault(name, {"state": "waiting"})
            if name in self.candidate.rehearse:
                release.setdefault("rehearsal", {"state": "waiting"})
            if self.view is None:
                continue
            self._prebuild(commit, name, release, now)
            if name in self.candidate.rehearse and release.get("state") == "built":
                self._rehearse(commit, name, release, now)
        return self.verdict(record)

    def verdict(self, record: Mapping[str, Any]) -> tuple[str, str | None, str | None]:
        """The candidate's state its releases give (see :meth:`advance`)."""
        releases = record.get("releases") or {}
        waiting: tuple[str | None, str | None] = (None, None)
        ready = True
        for name in self.names:
            release = releases.get(name) or {}
            rehearsal = release.get("rehearsal") or {}
            if release.get("state") == "failed":
                return "failed", RELEASE_FAILED, release.get("detail")
            if rehearsal.get("state") == "failed":
                return "failed", REHEARSAL_FAILED, rehearsal.get("detail")
            if release.get("state") != "built" or (
                name in self.candidate.rehearse and rehearsal.get("state") != "passed"
            ):
                ready = False
            if release.get("reason") and waiting == (None, None):
                waiting = (release.get("reason"), release.get("detail"))
        if ready:
            return "ready", None, None
        return "building", *waiting

    # ------------------------------------------------------------ prebuild
    def _head(self, target: Any, commit: str | None = None) -> str | None:
        """The head of the release branch. 0.99.0: while the controller's
        view still shows the base a step of the candidate started from, the
        commit that step pushed (the view lags behind a push by up to a
        poll), so a prebuild never builds the head without the records."""
        assert self.view is not None
        refs = self.view.refs.get(target.source.key)
        head = (getattr(refs, "branches", None) or {}).get(
            self.candidate.release_branch
        )
        if head is None:
            return None
        record = self._records().get(commit) if commit else None
        steps = (record or {}).get("steps") or {}
        for step in reversed(list(steps.values())):
            if isinstance(step, dict) and step.get("commit"):
                if step.get("base") == head:
                    return str(step["commit"])
                break
        return str(head)

    def _wait(self, release: dict[str, Any], reason: str, detail: str) -> None:
        self._drop_release(release)
        release.update(state="waiting", reason=reason, detail=detail[:TEXT_CHARS])

    def _prebuild(
        self, commit: str, name: str, release: dict[str, Any], now: float
    ) -> None:
        """Ask for the prebuild of the head of the release branch when it
        pins ``commit``; follow the asked one."""
        from piceli.infra.promotion import PromotionError, locked_rev

        assert self.view is not None
        target = self.view.targets.get(name)
        state = release.get("state")
        if state == "failed":
            return  # until piceli gitops candidate request
        if target is None or target.gate is None:
            self._drop_release(release)
            release.update(
                state="failed",
                reason=RELEASE_FAILED,
                detail=f"{name}: {RELEASE_FAILED}: no gated NixRelease {name} "
                "in the composition",
            )
            return
        branch = self.candidate.release_branch
        head = self._head(target, commit)
        if head is None:
            if state != "built":
                self._wait(
                    release,
                    NOT_PINNED,
                    f"{name}: {target.source.key} has no branch {branch}",
                )
            return
        if state in ("building", "built") and release.get("commit") == head:
            if state == "building":
                self._follow(commit, name, release, target, now)
            return
        if release.get("head") == head and release.get("pins") not in (None, commit):
            return  # this head was read: it pins another commit
        lock = self.view.lock(target, head)
        try:
            pins = locked_rev(lock, target.gate.input)
        except PromotionError as error:
            if state != "built":
                self._wait(release, NOT_PINNED, f"{name}: {error.code}: {error}")
            return
        release.update(head=head, pins=pins)
        if pins != commit:
            if state != "built":  # a built prebuild of an older head stays
                self._wait(
                    release,
                    NOT_PINNED,
                    f"{name}: head {head[:12]} of {branch} pins "
                    f"{target.gate.input} to {pins[:12]}, not {commit[:12]}",
                )
            return
        try:
            pinned = dict(self.view.gate(target, head))
        except PromotionError as error:
            if state != "built":
                self._wait(release, error.code, f"{name}: {error.code}: {error}")
            return
        self._ask(commit, name, release, target, head, lock, pinned, now)

    def _ask(
        self,
        commit: str,
        name: str,
        release: dict[str, Any],
        target: Any,
        head: str,
        lock: bytes | None,
        pinned: Mapping[str, Any],
        now: float,
    ) -> None:
        from piceli.dev.nix_inputs import covered
        from piceli.infra.nix_releases import KIND, digest, release_plan
        from piceli.infra.remote_builds import build_id

        self._drop_release(release)
        inputs = covered(
            lock,
            gate=target.gate.input,
            sources=self.view.sources if self.view else (),
            declared=dict(target.inputs),
        )
        hosts = None
        if target.credentials == "controller":
            from piceli.dev.nix_inputs import CONTROLLER, git_hosts

            hosts = git_hosts(self.view.sources if self.view else ())
            inputs = [item | {"credential": CONTROLLER} for item in inputs]
        plan = release_plan(target, head, None, pinned, inputs, hosts, branch=None)
        attempt = int(release.get("attempt") or 0) + 1
        found = build_id(
            KIND,
            {
                "candidate": commit,
                "release": name,
                "attempt": attempt,
                "digest": digest(plan),
            },
        )
        self._wanted()[found] = self._entry(KIND, found, target, plan, commit, now)
        for key in ("reason", "detail", "store_path", "nar_hash", "manifest_sha256",
                    "manifest", "built_at", "host", "claimed", "failure"):  # fmt: skip
            release.pop(key, None)
        release.update(
            state="building",
            commit=head,
            build=found,
            attempt=attempt,
            plan=plan,
            since=_iso(now),
        )
        rehearsal = release.get("rehearsal")
        if isinstance(rehearsal, dict):
            self._reset_rehearsal(rehearsal)
        self.log(
            f"candidate {commit[:7]}: prebuilding {name} at {head[:12]} "
            f"of {self.candidate.release_branch}"
        )

    def _entry(
        self,
        kind: str,
        found: str,
        target: Any,
        plan: Mapping[str, Any],
        commit: str,
        now: float,
    ) -> dict[str, Any]:
        """A wanted build as :class:`~piceli.infra.nix_releases.Releases`
        asks for one, with the candidate it belongs to."""
        from piceli.dev.nix import new_traceparent
        from piceli.infra.nix_releases import digest

        label = "rehearse" if kind == REHEARSE_KIND else "candidate"
        return {
            "id": found,
            "kind": kind,
            "release": target.name,
            "builder": target.builder,
            "candidate": commit,
            "label": f"{label}-{commit[:12]}-{target.name}",
            "plan": dict(plan),
            "digest": digest(plan),
            "traceparent": new_traceparent(),
            "commits": {target.source.key: plan["commit"]},
            "urls": {target.source.key: target.source.url},
            "images": [],
            "platforms": [],
            "requested_at": _iso(now),
            "requested_epoch": now,
            "asked_epoch": now,
            "owner": f"candidate:{commit[:12]}",
        }

    def _live(
        self,
        commit: str,
        part: dict[str, Any],
        kind: str,
        target: Any,
        now: float,
    ) -> dict[str, Any] | None:
        """The wanted build ``part`` asked for, asked again (a pruned one
        comes back); its failure, if any, is returned and the entry goes."""
        from piceli.infra.remote_builds import live_claim

        wanted = self._wanted()
        found = str(part.get("build") or "")
        entry = wanted.get(found)
        if entry is None and isinstance(part.get("plan"), Mapping):
            entry = wanted[found] = self._entry(
                kind, found, target, part["plan"], commit, now
            )
        if entry is None:
            return None
        entry["asked_epoch"] = now
        if entry.get("failed"):
            failure = dict(entry["failed"])
            del wanted[found]
            return failure
        claimed = live_claim(entry, now)
        if claimed:
            part["claimed"] = {"host": claimed.get("host"), "at": claimed.get("at")}
        else:
            part.pop("claimed", None)
        return None

    def _follow(
        self,
        commit: str,
        name: str,
        release: dict[str, Any],
        target: Any,
        now: float,
    ) -> None:
        from piceli.infra.nix_releases import KIND

        failure = self._live(commit, release, KIND, target, now)
        if failure is None:
            return
        release.pop("claimed", None)
        release.update(
            state="failed",
            reason=RELEASE_FAILED,
            detail=_detail(name, failure),
            failure=_failure(failure),
            since=_iso(now),
        )
        self.log(f"candidate {commit[:7]}: prebuild of {name} failed")

    # ------------------------------------------------------------ rehearsal
    def _rehearse(
        self, commit: str, name: str, release: dict[str, Any], now: float
    ) -> None:
        """Ask for the rehearsal of a built prebuild; follow the asked one."""
        assert self.view is not None
        target = self.view.targets.get(name)
        rehearsal = release.setdefault("rehearsal", {"state": "waiting"})
        state = rehearsal.get("state")
        if target is None or state in ("passed", "failed"):
            return
        if state == "running":
            failure = self._live(commit, rehearsal, REHEARSE_KIND, target, now)
            if failure is not None:
                rehearsal.pop("claimed", None)
                rehearsal.update(
                    state="failed",
                    reason=REHEARSAL_FAILED,
                    detail=_detail(name, failure),
                    failure=_failure(failure),
                    at=_iso(now),
                )
                self.log(f"candidate {commit[:7]}: rehearsal of {name} failed")
            return
        prebuilt = _prebuilt(release, commit)
        if prebuilt is None or target.branch is None:
            return
        from piceli.dev.nix import pointer_key
        from piceli.infra.remote_builds import build_id

        plan = dict(release.get("plan") or {}) | {
            "rehearse": {
                "branch": target.branch,
                "pointer": pointer_key(target.build, "branch", target.branch),
                "timeout": REHEARSE_TIMEOUT,
                "host": target.name,
            },
            "prebuilt": prebuilt,
        }
        attempt = int(rehearsal.get("attempt") or 0) + 1
        found = build_id(
            REHEARSE_KIND,
            {
                "candidate": commit,
                "release": name,
                "attempt": attempt,
                "build": release.get("build"),
            },
        )
        self._wanted()[found] = self._entry(
            REHEARSE_KIND, found, target, plan, commit, now
        )
        for key in ("reason", "detail", "checks", "failure", "claimed", "outcome",
                    "published_at", "waited_seconds", "builder"):  # fmt: skip
            rehearsal.pop(key, None)
        rehearsal.update(
            state="running",
            build=found,
            attempt=attempt,
            plan=plan,
            host=target.name,
            at=_iso(now),
        )
        self.log(f"candidate {commit[:7]}: rehearsing {name} on {target.name}")

    # ------------------------------------------------------------ answers
    def _part(
        self, entry: Mapping[str, Any]
    ) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
        """The release record (and the candidate's) an answered entry
        belongs to, ``None`` when it is gone."""
        record = self._records().get(str(entry.get("candidate")))
        if not isinstance(record, dict):
            return None, None
        release = (record.get("releases") or {}).get(str(entry.get("release")))
        return (release if isinstance(release, dict) else None), record

    def published(self, body: Mapping[str, Any]) -> None:
        """A build host's ``nix-published`` answer of a prebuild: checked as
        a release's (:func:`~piceli.infra.nix_releases.check_published`);
        the release is ``built``.

        :raises GitOpsError: ``gitops-request-invalid``."""
        from piceli.dev.nix_verify import manifest_digest
        from piceli.gitops import GitOpsError
        from piceli.infra.nix_releases import KIND, check_published

        entry = self._wanted().get(str(body.get("id")))
        if (
            not isinstance(entry, dict)
            or entry.get("kind") != KIND
            or not (entry.get("candidate"))
        ):
            raise GitOpsError("gitops-request-invalid", "no such wanted prebuild")
        host, manifest, _ = check_published(entry, body)
        del self._wanted()[entry["id"]]
        release, _ = self._part(entry)
        commit = str(entry.get("candidate"))
        name = str(entry.get("release"))
        if release is None or release.get("build") != entry["id"]:
            self.log(f"candidate {commit[:7]}: a superseded prebuild of {name} ended")
            return
        release.pop("claimed", None)
        release.update(
            state="built",
            reason=None,
            detail=None,
            store_path=_text(manifest.get("store_path"), 200),
            nar_hash=_text(manifest.get("nar_hash"), 100),
            manifest_sha256=manifest_digest(manifest),
            manifest=_text((entry.get("plan") or {}).get("manifest"), 200),
            built_at=_text(manifest.get("built_at"), 40),
            host=host[:64],
            since=_iso(self.clock()),
        )
        self.log(f"candidate {commit[:7]}: {name} prebuilt")

    def rehearsed(self, body: Mapping[str, Any]) -> None:
        """A build host's ``nix-rehearsed`` answer: only from the holder of
        the claim of a live rehearsal; ``passed``, ``failed`` or ``timeout``.

        :raises GitOpsError: ``gitops-request-invalid``."""
        from piceli.gitops import GitOpsError

        entry = self._wanted().get(str(body.get("id")))
        if not isinstance(entry, dict) or entry.get("kind") != REHEARSE_KIND:
            raise GitOpsError("gitops-request-invalid", "no such wanted rehearsal")
        host = str(body.get("host") or "")
        if (entry.get("claimed") or {}).get("host") != host:
            raise GitOpsError(
                "gitops-request-invalid", f"build host {host} holds no claim of it"
            )
        outcome = body.get("outcome")
        if outcome not in OUTCOMES:
            raise GitOpsError(
                "gitops-request-invalid",
                "a rehearsal's outcome is passed, failed or timeout",
            )
        del self._wanted()[entry["id"]]
        release, _ = self._part(entry)
        rehearsal = (release or {}).get("rehearsal")
        commit = str(entry.get("candidate"))
        name = str(entry.get("release"))
        if not isinstance(rehearsal, dict) or rehearsal.get("build") != entry["id"]:
            self.log(f"candidate {commit[:7]}: a superseded rehearsal of {name} ended")
            return
        attempt = (
            body.get("attempt") if isinstance(body.get("attempt"), Mapping) else {}
        )
        assert isinstance(attempt, Mapping)
        waited = body.get("waited_seconds")
        rehearsal.pop("claimed", None)
        rehearsal.update(
            state="passed" if outcome == "passed" else "failed",
            outcome=outcome,
            reason=None if outcome == "passed" else REHEARSAL_FAILED,
            detail=None
            if outcome == "passed"
            else (
                f"{name}: {_text(body.get('reason'), 64) or outcome}: "
                f"{_text(body.get('message')) or 'the rehearsal ' + str(outcome)}"
            )[:TEXT_CHARS],
            checks=_checks(attempt.get("checks")),
            stages=_stages(attempt.get("stages")),
            at=_iso(self.clock()),
            builder=host[:64],
            published_at=_text(body.get("published_at"), 40),
            waited_seconds=round(float(waited), 3)
            if isinstance(waited, int | float) and not isinstance(waited, bool)
            else None,
        )
        self.log(f"candidate {commit[:7]}: rehearsal of {name} {outcome}")

    # ------------------------------------------------------------ cleanup
    def _reset_rehearsal(self, rehearsal: dict[str, Any]) -> None:
        build = rehearsal.get("build")
        if isinstance(build, str) and rehearsal.get("state") == "running":
            self._wanted().pop(build, None)
        for key in ("reason", "detail", "checks", "failure", "claimed", "outcome",
                    "published_at", "waited_seconds", "builder", "stages"):  # fmt: skip
            rehearsal.pop(key, None)
        rehearsal["state"] = "waiting"

    def _drop_release(self, release: Mapping[str, Any]) -> None:
        """Drop the wanted builds a release asked for (its prebuild while
        building, its rehearsal while running)."""
        wanted = self._wanted()
        if release.get("state") == "building" and isinstance(release.get("build"), str):
            wanted.pop(release["build"], None)
        rehearsal = release.get("rehearsal")
        if isinstance(rehearsal, Mapping) and rehearsal.get("state") == "running":
            if isinstance(rehearsal.get("build"), str):
                wanted.pop(rehearsal["build"], None)

    def drop(self, record: dict[str, Any]) -> None:
        """A candidate superseded, cancelled, failed or forgotten: its
        wanted builds go; what was asked for waits again (a request asks
        anew)."""
        for release in (record.get("releases") or {}).values():
            if not isinstance(release, dict):
                continue
            self._drop_release(release)
            if release.get("state") == "building":
                release["state"] = "waiting"
                release.pop("claimed", None)
            rehearsal = release.get("rehearsal")
            if isinstance(rehearsal, dict) and rehearsal.get("state") == "running":
                rehearsal["state"] = "waiting"
                rehearsal.pop("claimed", None)

    def retry(self, record: dict[str, Any]) -> None:
        """``piceli gitops candidate request``: the failed parts start again."""
        for release in (record.get("releases") or {}).values():
            if not isinstance(release, dict):
                continue
            if release.get("state") == "failed":
                for key in ("reason", "detail", "failure", "head", "pins"):
                    release.pop(key, None)
                release["state"] = "waiting"
            rehearsal = release.get("rehearsal")
            if isinstance(rehearsal, dict) and rehearsal.get("state") == "failed":
                self._reset_rehearsal(rehearsal)


def _failure(failure: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "host": _text(failure.get("host"), 64),
        "reason": _text(failure.get("reason")),
        "stage": _text(failure.get("stage"), 16),
    }


def _detail(name: str, failure: Mapping[str, Any]) -> str:
    """``"<release>: <reason>: <text>"`` of a build host's failure: its
    reason and the last line of its output."""
    reason = str(failure.get("reason") or "the build failed")
    lines = [
        line.strip()
        for line in str(failure.get("log_tail") or "").splitlines()
        if line.strip()
    ]
    text = lines[-1] if lines else f"on {failure.get('host') or '?'}"
    return f"{name}: {reason}: {text}"[:TEXT_CHARS]


def _checks(value: Any) -> list[dict[str, Any]]:
    """A rehearsal's checks, bounded: ``{name, passed, code?}``."""
    found = []
    for item in (value if isinstance(value, list) else [])[:MAX_CHECKS]:
        if not isinstance(item, Mapping):
            continue
        check: dict[str, Any] = {
            "name": str(item.get("name") or "?")[:64],
            "passed": item.get("passed") is True,
        }
        if item.get("code"):
            check["code"] = str(item["code"])[:64]
        found.append(check)
    return found


def _stages(value: Any) -> dict[str, Any]:
    """A rehearsal's stages, bounded: ``{name: {started_at, finished_at,
    seconds}}``."""
    if not isinstance(value, Mapping):
        return {}
    return {
        str(name)[:32]: {
            key: item.get(key) for key in ("started_at", "finished_at", "seconds")
        }
        for name, item in list(value.items())[:8]
        if isinstance(item, Mapping)
    }
