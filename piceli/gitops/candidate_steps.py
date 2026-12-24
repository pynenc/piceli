"""Steps of a release candidate (0.99.0): commands that commit release records.

``Candidate(steps=(Step("sign", command=[...], builder="builder-1",
records=["config/release-signatures/**"], push="git-write"),))`` makes a
candidate of commit ``c`` run each step, in order, once its image copies are
done and before its releases are prebuilt
(:mod:`piceli.gitops.candidate_releases`):

1. the controller asks for a wanted build of kind ``candidate-step``
   (:func:`wanted_step`): the step's name, its build host, the source at the
   head ``H`` of the branch, and the candidate's record (its commit and each
   copy's component, target and digest);
2. the build host named by ``builder`` claims it, but only when its *own*
   composition declares the step: the command, the secrets and the record
   paths come from there, never from the controller
   (:mod:`piceli.infra.candidate_step_runner`). It runs the command in a
   checkout of ``H``, commits the changed files (each must match the step's
   ``records`` and the source's ``Source(records=)``, so the commit starts
   no run) and pushes them to the branch with its own Git write credential;
3. it answers ``candidate-step-done`` (:func:`apply_answer`): the step is
   ``done`` (with the commit it pushed, or none when nothing changed) or
   ``failed`` (with a reason and a short log tail).

The record of each step is ``state["candidates"][c]["steps"][name]``:
``state`` (``waiting``, ``running``, ``done``, ``failed``), ``commit``,
``files``, ``reason``, ``detail``, ``at``, ``build`` (the wanted build's id)
and, for a failed one, ``log_tail``. A failed step stops the later ones and
fails the candidate (``candidate-step-failed``, its detail ``"<step>:
<reason>: <text>"``); ``piceli gitops candidate request`` runs it again
(:func:`retry`).

0.135.0: a release run (:mod:`piceli.gitops.release_runs`) runs its steps and
checks with the same wanted build and the same runner. Its entries carry
``run`` and are named ``<Release>/<step>``; a build host may take one only
once (:func:`check_claim`).

Importing this module is side-effect free.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

#: The kind of a step's wanted build.
KIND = "candidate-step"
#: The request a build host answers a step with.
DONE = "candidate-step-done"
#: The schema of the candidate record a step's command reads.
CANDIDATE_SCHEMA = "piceli.candidate.v1"
#: Step states.
STATES = ("waiting", "running", "done", "failed")
#: Outcomes of a ``candidate-step-done`` answer.
OUTCOMES = ("passed", "failed")
#: Reasons of a failed step.
FAILED = "candidate-step-failed"
UNRECORDED = "candidate-step-unrecorded-change"
PUSH_REJECTED = "candidate-step-push-rejected"
TIMEOUT = "candidate-step-timeout"
CODES = (FAILED, UNRECORDED, PUSH_REJECTED, TIMEOUT)
#: The default timeout of a step's command.
DEFAULT_TIMEOUT = "30m"
#: How long past its timeout the controller waits for a running step's
#: answer before it fails it (``candidate-step-timeout``).
ANSWER_GRACE_SECONDS = 900
#: Bounds of what a step's record keeps.
MAX_FILES = 100
TEXT_CHARS = 300
TAIL_CHARS = 2000
COMMIT_LENGTH = 12
_LABEL = re.compile(r"[a-z0-9](?:[-a-z0-9]{0,61}[a-z0-9])?")
_SECRET = re.compile(r"[a-z0-9][a-z0-9._-]{0,62}")
_BRANCH = re.compile(r"[A-Za-z0-9._][A-Za-z0-9._/-]{0,199}")
_REV = re.compile(r"[0-9a-f]{40}")


_NO_RECORDS = "records= names at least one path pattern"


def _invalid(message: str) -> Exception:
    from piceli.infra.cluster import ClusterError

    return ClusterError("cluster-invalid", message)


def _iso(seconds: float) -> str:
    return datetime.fromtimestamp(seconds, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _epoch(text: Any) -> float | None:
    if not isinstance(text, str) or not text:
        return None
    try:
        return datetime.fromisoformat(text.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def _text(value: Any, size: int = TEXT_CHARS) -> str | None:
    return None if value is None else str(value)[:size]


def secret_variable(name: str) -> str:
    """The environment variable a step's command reads secret ``name`` from:
    ``PICELI_SECRET_`` and the name in upper case, ``-`` and ``.`` as ``_``."""
    return "PICELI_SECRET_" + re.sub(r"[^A-Z0-9]", "_", name.upper())


def _branch_ok(value: str) -> bool:
    return (
        bool(_BRANCH.fullmatch(value))
        and ".." not in value
        and "//" not in value
        and not value.endswith(("/", ".", ".lock"))
        and "@{" not in value
    )


# ---------------------------------------------------------------- declaration


@dataclass(frozen=True)
class Step:
    """One step of a release candidate (0.99.0): a command run on a build
    host whose changed files Piceli commits and pushes.

    0.135.0: also a phase of a :class:`~piceli.infra.Release` or the check
    of a :class:`~piceli.infra.Publish`. There ``records`` and ``push`` may
    both be left out: the step then commits nothing, and what it changes in
    its checkout is thrown away.

    :param name: The step's name (a DNS label), unique in the candidate.
    :param command: The command and its arguments (no shell), run in a
        checkout of the release branch's head.
    :param builder: The build host that runs it (a declared build host).
    :param secrets: Names of Piceli secrets on that build host, passed to
        the command as ``PICELI_SECRET_<NAME>`` (:func:`secret_variable`);
        their values are scrubbed from the log tail.
    :param records: Glob patterns of the paths the step may change
        (:mod:`piceli.infra.records`); at least one. Any other change fails
        the step and nothing is pushed.
    :param timeout: How long the command may run (``30m``, ``1h``).
    :param source: The source (a :class:`~piceli.infra.Source` or its name)
        whose branch the step commits to; ``None``: the source of the
        candidate's releases.
    :param branch: The branch it commits to; ``None``: the candidate's
        ``release_branch``.
    :param push: The name of the build host's Git write credential (a
        ``git-token`` in its Piceli secrets: ``piceli secrets git-token
        NAME --host github.com --prompt``).
    """

    name: str
    command: Sequence[str]
    builder: str
    secrets: Sequence[str] = ()
    records: Sequence[str] = ()
    timeout: str = DEFAULT_TIMEOUT
    source: Any = None
    branch: str | None = None
    push: str = ""

    def __post_init__(self) -> None:
        from piceli.gitops import GitOpsError
        from piceli.gitops.config import parse_duration
        from piceli.infra.records import check_pattern

        if not isinstance(self.name, str) or not _LABEL.fullmatch(self.name):
            raise _invalid("Step(name=) is a DNS label")
        what = f"Step {self.name!r}"
        if isinstance(self.command, str) or not isinstance(self.command, Sequence):
            raise _invalid(f"{what}: command= is a list of arguments (no shell)")
        command = tuple(self.command)
        if (
            not command
            or not all(isinstance(item, str) and "\0" not in item for item in command)
            or not command[0].strip()
        ):
            raise _invalid(f"{what}: command= is a non-empty list of strings")
        object.__setattr__(self, "command", command)
        if not isinstance(self.builder, str) or not _LABEL.fullmatch(self.builder):
            raise _invalid(f"{what}: builder= is a build host's name")
        if isinstance(self.secrets, str) or not isinstance(self.secrets, Sequence):
            raise _invalid(f"{what}: secrets= is a list of Piceli secret names")
        secrets = tuple(self.secrets)
        if not all(
            isinstance(item, str) and _SECRET.fullmatch(item) for item in secrets
        ):
            raise _invalid(f"{what}: secrets= names Piceli secrets")
        variables = [secret_variable(item) for item in secrets]
        if len(set(variables)) != len(variables):
            raise _invalid(f"{what}: secrets= names a secret twice")
        object.__setattr__(self, "secrets", secrets)
        if isinstance(self.records, str) or not isinstance(self.records, Sequence):
            raise _invalid(f"{what}: records= is a list of path patterns")
        try:
            records = tuple(dict.fromkeys(check_pattern(item) for item in self.records))
        except ValueError as error:
            raise _invalid(f"{what}: {error}") from None
        if not records and self.push:
            raise _invalid(f"{what}: {_NO_RECORDS}")
        object.__setattr__(self, "records", records)
        try:
            seconds = parse_duration(self.timeout)
        except (GitOpsError, TypeError):
            raise _invalid(f"{what}: timeout= must be like 30s, 30m or 1h") from None
        if seconds <= 0:
            raise _invalid(f"{what}: timeout= must be positive")
        source = self.source
        if source is not None and not isinstance(source, str):
            key = getattr(source, "key", None)
            if not isinstance(key, str):
                raise _invalid(f"{what}: source= is a Source or its name")
            source = key
        if source is not None and not _LABEL.fullmatch(source):
            raise _invalid(f"{what}: source= is a Source or its name")
        object.__setattr__(self, "source", source)
        if self.branch is not None and (
            not isinstance(self.branch, str) or not _branch_ok(self.branch)
        ):
            raise _invalid(f"{what}: branch= is a branch name")
        if records and (
            not isinstance(self.push, str) or not _SECRET.fullmatch(self.push)
        ):
            raise _invalid(
                f"{what}: push= names the build host's Git write credential "
                "(a git-token in its Piceli secrets)"
            )

    @property
    def timeout_seconds(self) -> int:
        from piceli.gitops.config import parse_duration

        return parse_duration(self.timeout)

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "command": list(self.command),
            "builder": self.builder,
            "records": list(self.records),
            "timeout": self.timeout,
            "push": self.push,
            # Optional fields only when set.
            **({"secrets": list(self.secrets)} if self.secrets else {}),
            **({"source": self.source} if self.source is not None else {}),
            **({"branch": self.branch} if self.branch is not None else {}),
        }

    @classmethod
    def from_dict(cls, value: Mapping[str, Any]) -> Step:
        if not isinstance(value, Mapping):
            raise _invalid("a candidate step is Step(...)")
        return cls(
            name=str(value.get("name") or ""),
            command=tuple(value.get("command") or ()),
            builder=str(value.get("builder") or ""),
            secrets=tuple(value.get("secrets") or ()),
            records=tuple(value.get("records") or ()),
            timeout=str(value.get("timeout") or DEFAULT_TIMEOUT),
            source=value.get("source") or None,
            branch=value.get("branch") or None,
            push=str(value.get("push") or ""),
        )


def check_steps(steps: Any) -> tuple[Step, ...]:
    """``Candidate(steps=)`` as a tuple of :class:`Step` with unique names.

    :raises ClusterError: ``cluster-invalid``."""
    if isinstance(steps, Step) or not isinstance(steps, Sequence):
        raise _invalid("Candidate(steps=) is a list of Step")
    found = tuple(steps)
    if not all(isinstance(item, Step) for item in found):
        raise _invalid("Candidate(steps=) is a list of Step")
    names = [item.name for item in found]
    if len(set(names)) != len(names):
        raise _invalid("Candidate(steps=) names a step twice")
    for item in found:
        if not item.records:  # 0.135.0: only a Release's steps may have none
            raise _invalid(f"Step {item.name!r}: {_NO_RECORDS}")
    return found


def step_source(step: Step, release_sources: Sequence[str]) -> str | None:
    """The key of the source ``step`` commits to: its own ``source``, else
    the one source of the candidate's releases (``None``: none or several)."""
    if step.source is not None:
        return str(step.source)
    found = sorted(set(release_sources))
    return found[0] if len(found) == 1 else None


def declared(
    step: Step, source: str, branch: str, url: str, records: Sequence[str]
) -> dict[str, Any]:
    """All that a release run's approval covers of ``step`` besides its
    commit (0.135.0): its declaration, and the source, branch, URL and
    ``Source(records=)`` it comes down to. The controller sends its digest,
    and a build host whose own composition says otherwise refuses."""
    return {
        "kind": "step",
        **step.to_dict(),
        "source": source,
        "branch": branch,
        "url": url,
        "source_records": list(records),
    }


def step_branch(step: Step, release_branch: str) -> str:
    """The branch ``step`` commits to: its own, else the release branch."""
    return step.branch or release_branch


def check_declared(candidate: Any, composition: Any) -> str | None:
    """Why the composition cannot hold ``candidate``'s steps, or ``None``.

    Each step's source is a source of the composition that declares
    ``records`` (its commits must start no run); a step without ``source``
    needs the candidate's releases to share one source; its builder is a
    declared build host when the composition declares any."""
    steps = tuple(getattr(candidate, "steps", ()) or ())
    if not steps:
        return None
    sources = {item.key: item for item in getattr(composition, "sources", ())}
    targets = {item.name: item for item in getattr(composition, "nix_releases", ())}
    names = (*getattr(candidate, "releases", ()), *getattr(candidate, "rehearse", ()))
    release_sources = [targets[name].source.key for name in names if name in targets]
    dev = getattr(getattr(composition, "cluster", None), "dev", None)
    hosts = {
        str(getattr(host, "name", ""))
        for host in (getattr(dev, "hosts", ()) or ())
        if getattr(host, "kind", None) in ("docker", "native")
    }
    for step in steps:
        key = step_source(step, release_sources)
        if key is None:
            return (
                f"Step {step.name!r} names no source= and the candidate's releases "
                "do not share one source: name the source"
            )
        source = sources.get(key)
        if source is None:
            return f"Step {step.name!r} commits to {key!r}, which is no source"
        if step.records and not tuple(getattr(source, "records", ()) or ()):
            return (
                f"Step {step.name!r} commits to source {key!r}, which declares no "
                "Source(records=): its commit would start a run"
            )
        if hosts and step.builder not in hosts:
            return (
                f"Step {step.name!r} runs on {step.builder!r}, which is no declared "
                f"build host ({', '.join(sorted(hosts))})"
            )
    return None


@dataclass(frozen=True)
class StepView:
    """What the steps need from the controller this poll (0.99.0).

    :param sources: ``{key: Source}`` of the composition (url, records).
    :param refs: ``{source key: refs}`` (each with ``branches``).
    :param release_sources: The source keys of the candidate's releases.
    """

    sources: Mapping[str, Any]
    refs: Mapping[str, Any]
    release_sources: Sequence[str] = ()


def step_view(composition: Any, refs: Mapping[str, Any], candidate: Any) -> StepView:
    """The :class:`StepView` of ``composition`` (its sources, its releases)
    and the controller's ``refs``."""
    targets = {item.name: item for item in getattr(composition, "nix_releases", ())}
    names = (*getattr(candidate, "releases", ()), *getattr(candidate, "rehearse", ()))
    return StepView(
        sources={item.key: item for item in getattr(composition, "sources", ())},
        refs=refs,
        release_sources=tuple(
            targets[name].source.key for name in names if name in targets
        ),
    )


# ---------------------------------------------------------------- the record


def _steps(record: dict[str, Any]) -> dict[str, dict[str, Any]]:
    found = record.setdefault("steps", {})
    for name in [key for key, item in found.items() if not isinstance(item, dict)]:
        del found[name]
    return found


def step_record(record: dict[str, Any], name: str) -> dict[str, Any]:
    """The record of step ``name`` in the candidate ``record`` (made
    ``waiting`` when there is none)."""
    return _steps(record).setdefault(name, {"state": "waiting"})


def steps_done(record: Mapping[str, Any], steps: Sequence[Step]) -> bool:
    """Whether every step of ``steps`` is ``done`` in ``record``."""
    found = record.get("steps") or {}
    return all(
        isinstance(found.get(step.name), Mapping)
        and found[step.name].get("state") == "done"
        for step in steps
    )


def failed_step(record: Mapping[str, Any], steps: Sequence[Step]) -> Step | None:
    """The first failed step, in order (``None``: none failed before the
    first step that is not done)."""
    found = record.get("steps") or {}
    for step in steps:
        state = (found.get(step.name) or {}).get("state")
        if state == "failed":
            return step
        if state != "done":
            return None
    return None


def next_step(record: Mapping[str, Any], steps: Sequence[Step]) -> Step | None:
    """The step to run now, in order: the first one not ``done``; ``None``
    when all are done or that one failed (a failed step stops the later
    ones)."""
    found = record.get("steps") or {}
    for step in steps:
        state = (found.get(step.name) or {}).get("state")
        if state == "done":
            continue
        return None if state == "failed" else step
    return None


def candidate_record(
    commit: str, environment: str, copies: Sequence[Mapping[str, Any]]
) -> dict[str, Any]:
    """The JSON document a step's command reads (``PICELI_CANDIDATE_FILE``)."""
    return {
        "schema": CANDIDATE_SCHEMA,
        "commit": commit,
        "environment": environment,
        "copies": [
            {
                "component": str(item.get("component") or ""),
                "target": str(item.get("target") or ""),
                "digest": str(item.get("digest") or ""),
            }
            for item in copies
            if isinstance(item, Mapping)
        ],
    }


def label(commit: str, name: str, attempt: int) -> str:
    """The readable name of a step's wanted build: ``step-<c[:12]>-<name>-<n>``."""
    return f"step-{commit[:COMMIT_LENGTH]}-{name}-{attempt}"


def wanted_step(
    candidate_commit: str,
    record: Mapping[str, Any],
    step: Step,
    *,
    head: str,
    url: str,
    copies: Sequence[Mapping[str, Any]] | None = None,
    now: float,
    attempt: int,
    source: str,
    environment: str,
    branch: str,
    source_records: Sequence[str] = (),
) -> dict[str, Any]:
    """The wanted build of kind ``candidate-step`` of ``step`` of the
    candidate ``candidate_commit``, at ``head`` of ``branch`` of ``source``.

    Its ``id`` is a wanted build's id (20 hex characters, as every request
    of a build host names one); ``label`` is ``step-<c[:12]>-<name>-<n>``.
    ``copies`` defaults to the candidate's copy plan (``record["plan"]``).
    The entry names the step, never its command, secrets or paths: the build
    host takes those from its own composition."""
    from piceli.infra.remote_builds import build_id

    plan = record.get("plan") if copies is None else copies
    items = [item for item in plan or () if isinstance(item, Mapping)]
    found = build_id(
        KIND,
        {
            "candidate": candidate_commit,
            "step": step.name,
            "attempt": attempt,
            "head": head,
        },
    )
    return {
        "id": found,
        "kind": KIND,
        "label": label(candidate_commit, step.name, attempt),
        "candidate": candidate_commit,
        "step": step.name,
        "builder": step.builder,
        "source": source,
        "branch": branch,
        "commits": {source: head},
        "urls": {source: url},
        "source_records": list(source_records),
        "candidate_record": candidate_record(candidate_commit, environment, items),
        "timeout": step.timeout_seconds,
        "images": [],
        "platforms": [],
        "requested_at": _iso(now),
        "requested_epoch": now,
        "asked_epoch": now,
        "owner": f"candidate:{candidate_commit[:COMMIT_LENGTH]}",
    }


def check_claim(entry: Mapping[str, Any], body: Mapping[str, Any]) -> None:
    """Only the step's own build host may claim a ``candidate-step`` entry.

    :raises GitOpsError: ``gitops-request-invalid``."""
    from piceli.gitops import GitOpsError

    host = str(body.get("host") or "")
    if entry.get("kind") == KIND and host != entry.get("builder"):
        raise GitOpsError(
            "gitops-request-invalid",
            f"step {entry.get('step')} runs on {entry.get('builder')}, not {host}",
        )
    if entry.get("kind") == KIND and entry.get("run") and entry.get("claimed"):
        raise GitOpsError(  # 0.135.0: how the first time ended is not known
            "gitops-request-invalid",
            f"step {entry.get('step')} was taken before: a release run's step "
            "runs again only when a person resumes the run",
        )


def _files(value: Any) -> list[str]:
    if not isinstance(value, list) or not all(
        isinstance(item, str) and 0 < len(item) <= 4096 for item in value
    ):
        raise ValueError("files is a list of paths")
    return [str(item) for item in value][:MAX_FILES]


def apply_answer(
    record: dict[str, Any],
    entry: Mapping[str, Any],
    body: Mapping[str, Any],
    *,
    now: float | None = None,
) -> dict[str, Any]:
    """Take a build host's ``candidate-step-done`` answer of ``entry`` into
    the candidate ``record``; the step's record. The caller drops ``entry``.

    The answer must come from the claim holder and have the shape of
    :func:`piceli.gitops.state.candidate_step_done_request`. ``now``: when
    the controller took it (the step's ``at``; else the answer's own).

    :raises GitOpsError: ``gitops-request-invalid``."""
    from piceli.gitops import GitOpsError

    def refuse(message: str) -> GitOpsError:
        return GitOpsError("gitops-request-invalid", message)

    if entry.get("kind") != KIND or body.get("id") != entry.get("id"):
        raise refuse("no such wanted step")
    host = str(body.get("host") or "")
    if (entry.get("claimed") or {}).get("host") != host:
        raise refuse(f"build host {host} holds no claim of it")
    outcome = body.get("outcome")
    if outcome not in OUTCOMES:
        raise refuse("a step's outcome is passed or failed")
    commit = body.get("commit")
    if commit is not None and not (isinstance(commit, str) and _REV.fullmatch(commit)):
        raise refuse("a step's commit is 40 hexadecimal characters or none")
    try:
        files = _files(body.get("files") if "files" in body else [])
    except ValueError as error:
        raise refuse(str(error)) from None
    if outcome == "passed" and bool(commit) != bool(files):
        raise refuse("a passed step names a commit exactly when it changed files")
    if outcome == "failed" and commit is not None:
        raise refuse("a failed step pushed nothing")
    reason = body.get("reason")
    if outcome == "passed":
        reason = None
    elif reason not in CODES:
        reason = FAILED
    seconds = body.get("seconds")
    if isinstance(seconds, bool) or not isinstance(seconds, int | float):
        seconds = None
    name = str(entry.get("step") or "")
    found = step_record(record, name)
    for key in ("claimed", "log_tail", "reason", "detail"):
        found.pop(key, None)
    found.update(
        state="done" if outcome == "passed" else "failed",
        commit=commit,
        files=files,
        reason=reason,
        detail=_text(body.get("message")),
        at=_iso(now) if now is not None else _text(body.get("at"), 40),
        build=str(entry["id"]),
        host=host[:64],
        seconds=None if seconds is None else round(float(seconds), 3),
    )
    if outcome == "failed":
        found["log_tail"] = str(body.get("log_tail") or "")[-TAIL_CHARS:]
    return found


def apply_failure(
    record: dict[str, Any],
    entry: Mapping[str, Any],
    failure: Mapping[str, Any],
    *,
    now: float | None = None,
) -> dict[str, Any]:
    """A ``build-failed`` answer of ``entry`` (``entry["failed"]``, kept by
    :func:`piceli.infra.remote_builds.failed`): the step failed before its
    command ended (a source it could not fetch, a secret it lacks)."""
    found = step_record(record, str(entry.get("step") or ""))
    found.pop("claimed", None)
    found.update(
        state="failed",
        commit=None,
        files=[],
        reason=FAILED,
        detail=_text(failure.get("reason") or "the build host could not run it"),
        build=str(entry.get("id") or ""),
        host=_text(failure.get("host"), 64),
        log_tail=str(failure.get("log_tail") or "")[-TAIL_CHARS:],
        at=None if now is None else _iso(now),
    )
    return found


def failure_detail(name: str, step: Mapping[str, Any]) -> str:
    """``"<step>: <reason>: <text>"`` of a failed step."""
    text = step.get("detail") or f"on {step.get('host') or '?'}"
    return f"{name}: {step.get('reason') or FAILED}: {text}"[:TEXT_CHARS]


# ---------------------------------------------------------------- the poll


def advance(
    state: dict[str, Any],
    commit: str,
    record: dict[str, Any],
    steps: Sequence[Step],
    *,
    environment: str,
    sources: Mapping[str, Any],
    refs: Mapping[str, Any],
    release_sources: Sequence[str],
    release_branch: str,
    now: float,
    log: Callable[[str], None] = lambda _m: None,
) -> tuple[str, str | None, str | None]:
    """Move the steps of the candidate ``commit`` on (one poll, once its
    copies are done): ``("done" | "building" | "failed", reason, detail)``.

    :param sources: ``{key: Source}`` of the composition (its url, records).
    :param refs: ``{source key: refs}`` (each with ``branches``), as the
        controller read them this poll.
    :param release_sources: The source keys of the candidate's releases
        (the default source of a step).
    """
    from piceli.infra.remote_builds import STATE_KEY as WANTED
    from piceli.infra.remote_builds import live_claim

    found = _steps(record)
    for gone in [name for name in found if name not in {s.name for s in steps}]:
        _drop_entry(state, found.pop(gone))
    if steps_done(record, steps):
        return "done", None, None
    failed = failed_step(record, steps)
    if failed is not None:
        return "failed", FAILED, failure_detail(failed.name, found[failed.name])
    step = next_step(record, steps)
    assert step is not None
    mine = step_record(record, step.name)
    wanted = state.setdefault(WANTED, {})
    entry = wanted.get(str(mine.get("build") or ""))
    if entry is not None:
        entry["asked_epoch"] = now
        if entry.get("failed"):
            failure = dict(entry["failed"])
            del wanted[entry["id"]]
            apply_failure(record, entry, failure, now=now)
            log(f"candidate {commit[:7]}: step {step.name} failed")
            return "failed", FAILED, failure_detail(step.name, mine)
        claimed = live_claim(entry, now)
        if claimed:
            mine.update(
                state="running",
                claimed={"host": claimed.get("host"), "at": claimed.get("at")},
            )
            began = _epoch(claimed.get("at")) or now
            if now - began > step.timeout_seconds + ANSWER_GRACE_SECONDS:
                del wanted[entry["id"]]
                mine.pop("claimed", None)
                mine.update(
                    state="failed",
                    reason=TIMEOUT,
                    detail=f"no answer from {claimed.get('host')} within "
                    f"{step.timeout} and {ANSWER_GRACE_SECONDS // 60}m",
                    at=_iso(now),
                )
                log(f"candidate {commit[:7]}: step {step.name} timed out")
                return "failed", FAILED, failure_detail(step.name, mine)
        else:
            mine["state"] = "waiting"
            mine.pop("claimed", None)
        return "building", None, f"step {step.name}: {mine['state']}"
    key = step_source(step, release_sources)
    source = sources.get(key) if key is not None else None
    branch = step_branch(step, release_branch)
    head = None
    if key is not None and source is not None:
        heads = getattr(refs.get(key), "branches", None) or {}
        head = heads.get(branch)
    if source is None or not head:
        mine.update(state="waiting")
        return (
            "building",
            None,
            f"step {step.name}: waiting for the head of {branch} of {key or '?'}",
        )
    head = _after_previous(record, steps, step, str(head))
    attempt = int(mine.get("attempt") or 0) + 1
    entry = wanted_step(
        commit,
        record,
        step,
        head=head,
        url=str(source.url),
        now=now,
        attempt=attempt,
        source=str(key),
        environment=environment,
        branch=branch,
        source_records=tuple(getattr(source, "records", ()) or ()),
    )
    wanted[entry["id"]] = entry
    for name in ("claimed", "reason", "detail", "log_tail", "commit", "files"):
        mine.pop(name, None)
    mine.update(
        state="waiting",
        build=entry["id"],
        label=entry["label"],
        attempt=attempt,
        base=head,
        since=_iso(now),
    )
    log(f"candidate {commit[:7]}: step {step.name} asked of {step.builder}")
    return "building", None, f"step {step.name}: waiting"


def _after_previous(
    record: Mapping[str, Any], steps: Sequence[Step], step: Step, head: str
) -> str:
    """The head ``step`` starts from: the commit the previous step pushed,
    while the controller's view of the branch still shows that step's base
    (it lags behind a push by up to a poll)."""
    found = record.get("steps") or {}
    names = [item.name for item in steps]
    index = names.index(step.name)
    for earlier in reversed(names[:index]):
        previous = found.get(earlier) or {}
        if previous.get("commit"):
            return str(previous["commit"]) if previous.get("base") == head else head
    return head


def _drop_entry(state: dict[str, Any], step: Mapping[str, Any]) -> None:
    from piceli.infra.remote_builds import STATE_KEY as WANTED

    build = step.get("build")
    if isinstance(build, str):
        (state.get(WANTED) or {}).pop(build, None)


def drop(state: dict[str, Any], record: dict[str, Any]) -> None:
    """A candidate superseded, cancelled, failed or forgotten: its steps'
    wanted builds go; a running step waits again (a request asks anew)."""
    for step in (record.get("steps") or {}).values():
        if not isinstance(step, dict):
            continue
        _drop_entry(state, step)
        if step.get("state") in ("waiting", "running"):
            step["state"] = "waiting"
            step.pop("claimed", None)
            step.pop("build", None)


def retry(record: dict[str, Any]) -> None:
    """``piceli gitops candidate request``: a failed step runs again."""
    for step in (record.get("steps") or {}).values():
        if isinstance(step, dict) and step.get("state") == "failed":
            for key in ("reason", "detail", "log_tail", "claimed", "build"):
                step.pop(key, None)
            step["state"] = "waiting"


def overwritten(
    commit: str, record: Mapping[str, Any], records: Mapping[str, Any]
) -> str | None:
    """Why the release records of the ready candidate ``commit`` no longer
    stand on its branch (0.110.0), or ``None``.

    They are one slot every candidate's steps overwrite. They no longer
    stand when the last head read pins a release's gate input to another
    commit, or when another candidate's step of the same name pushed a
    commit after this one's step ran."""
    for name, release in sorted((record.get("releases") or {}).items()):
        if not isinstance(release, Mapping):
            continue
        pins, head = release.get("pins"), release.get("head")
        if pins and pins != commit and head:
            return f"head {str(head)[:COMMIT_LENGTH]} pins {str(pins)[:COMMIT_LENGTH]} ({name})"
    for name, mine in sorted((record.get("steps") or {}).items()):
        if not isinstance(mine, Mapping) or mine.get("state") != "done":
            continue
        ran = str(mine.get("at") or "")
        for other, theirs in records.items():
            if other == commit or not isinstance(theirs, Mapping):
                continue
            step = (theirs.get("steps") or {}).get(name)
            if (
                isinstance(step, Mapping)
                and step.get("state") == "done"
                and step.get("commit")
                and str(step.get("at") or "") > ran
            ):
                return (
                    f"candidate {other[:COMMIT_LENGTH]} pushed {name} records "
                    f"{str(step['commit'])[:COMMIT_LENGTH]} after it"
                )
    return None


def rerun(record: dict[str, Any]) -> None:
    """``piceli gitops candidate request`` on a candidate whose records were
    overwritten (0.110.0): its done steps run again on the current head."""
    for step in (record.get("steps") or {}).values():
        if isinstance(step, dict) and step.get("state") == "done":
            for key in ("commit", "files", "claimed", "build", "base", "at"):
                step.pop(key, None)
            step["state"] = "waiting"


# ---------------------------------------------------------------- status


def status(record: Mapping[str, Any]) -> dict[str, dict[str, Any]]:
    """``{name: {state, commit, files, reason, detail, at, log_tail?}}`` of
    the candidate's steps, for ``piceli gitops candidate list``."""
    found: dict[str, dict[str, Any]] = {}
    for name, step in (record.get("steps") or {}).items():
        if not isinstance(step, Mapping):
            continue
        found[str(name)] = {
            "state": step.get("state"),
            "commit": step.get("commit"),
            "files": list(step.get("files") or ()),
            "reason": step.get("reason"),
            "detail": step.get("detail"),
            "at": step.get("at"),
            **({"log_tail": step["log_tail"]} if step.get("log_tail") else {}),
        }
    return found


def describe(steps: Mapping[str, Mapping[str, Any]]) -> list[str]:
    """One line per step: ``step sign: done (pushed abc123456789, 2 files)``,
    ``step sign: done (no change)``, ``step sign: failed: <reason>
    (<detail>)`` followed by its log tail, indented, or ``step sign:
    running``."""
    lines = []
    for name, step in steps.items():
        state = step.get("state")
        if state == "done":
            commit = step.get("commit")
            files = step.get("files") or ()
            what = (
                f"pushed {str(commit)[:COMMIT_LENGTH]}, {len(files)} file(s)"
                if commit
                else "no change"
            )
            lines.append(f"step {name}: done ({what})")
        elif state == "failed":
            detail = step.get("detail")
            lines.append(
                f"step {name}: failed: {step.get('reason') or FAILED}"
                + (f" ({detail})" if detail else "")
            )
            tail = [
                line for line in str(step.get("log_tail") or "").splitlines() if line
            ][-10:]
            lines.extend(f"    {line}" for line in tail)
        else:
            lines.append(f"step {name}: {state or 'waiting'}")
    return lines
