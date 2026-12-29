"""The GitOps controller loop behind ``piceli gitops run``.

One poll (:meth:`Controller.poll_once`):

1. ``git ls-remote`` the repository (no webhook; a failure is recorded and
   the next poll tries again).
2. Handle requests: an approval of a pending plan hash, a promotion
   ``branch@sha`` to main or to a named environment.
3. Work out what should run: every branch matching the globs (except main
   and named environments) at its head; main only at the commit of a
   **new** tag matching ``v*`` or of a promotion (an untagged push to main
   does nothing); each named environment by its own rule (every push to a
   followed branch, a new matching tag, a promotion); a branch that
   disappeared is torn down. Tags present at the first poll are the baseline
   and deploy nothing. A branch environment without a push for
   ``idle_stop_seconds`` is scaled to zero (``stopped``) until its next push.
4. Work the queue **one item at a time**: tear-downs first, then deploys
   oldest push first. A deploy checks out the commit, loads its pipeline,
   builds (or uses pushed images), then ``env_up``: with the pipeline's
   ``auto_approve`` policy a branch applies when its plan is inside it;
   otherwise (and always for main unless the owner enabled
   ``main_auto_approve``) the step stops at ``approval-required`` with the
   plan hash, until ``piceli gitops approve ENV HASH``.
5. A failing step is retried with exponential backoff up to
   ``max_attempts``, then left ``failed`` until the next push. No exception
   escapes a step: one bad branch never stops the others.

Everything recorded is a commit id, a hash, a state or a registered error
code, never Git output or secret values; a failed step adds ``failure``
(:func:`failure_detail`): a failed build's scrubbed, bounded log tail and
kept Job, or the request the Kubernetes API refused.

Importing this module is side-effect free.
"""

from __future__ import annotations

import fnmatch
import importlib.metadata
import re
import threading
import time
from collections.abc import Callable, Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Protocol

from piceli.gitops import GitOpsError
from piceli.gitops.config import ControllerConfig, backoff
from piceli.gitops.heartbeat import HEARTBEAT_SECONDS
from piceli.gitops.ports import APPROVE_POLICY, EnvOutcome, Ports
from piceli.gitops.repo import RemoteRefs
from piceli.gitops.state import (
    SERVED_KEY,
    STATUS_SCHEMA,
    VIOLATIONS_KEY,
    Channel,
    load_state,
    outside,
    refusal,
    remember_rejected,
    remove_env_dir,
    retire_requests,
    save_state,
    sweep_env_dirs,
    write_json,
)

_SLUG = re.compile(r"[^a-z0-9]+")
_CODE = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)+")


class Source(Protocol):
    """The Git side (:class:`piceli.gitops.repo.GitRemote`)."""

    def ls_remote(self) -> RemoteRefs: ...

    def fetch(self) -> None: ...

    def checkout(self, commit: str, parent: Path) -> Any: ...


def _iso(seconds: float) -> str:
    return datetime.fromtimestamp(seconds, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _at(record: Mapping[str, Any]) -> str:
    """`` at 610572993f71``: the commit a step deploys, if known (ops#98)."""
    commit = record.get("commit")
    return f" at {str(commit)[:12]}" if commit else ""


def slug(branch: str) -> str:
    """A cache key / file name for a branch (not the namespace: WP envs own that)."""
    return _SLUG.sub("-", branch.lower()).strip("-")[:48] or "branch"


def error_code(error: BaseException) -> str:
    """The error's registered code, else ``gitops-step-failed``."""
    code = getattr(error, "code", None)
    if isinstance(code, str) and _CODE.fullmatch(code):
        return code
    return "gitops-step-failed"


#: Codes of an approved hash that no longer matches the plan (a partial
#: apply, a drift): the controller plans again instead of retrying it.
STALE_APPROVAL_CODES = frozenset({"env-plan-changed", "pipeline-plan-changed"})

#: The record key with the owner-approved plan hash of the running release:
#: set when a step deploys with an explicit approval, cleared by any other
#: deploy (policy, plan without approval), a degraded verification or a
#: failed step. A plan with exactly this hash is not asked for again.
DEPLOYED_PLAN_KEY = "deployed_plan_hash"


#: The longest build log tail a status keeps (characters; 4000 before 0.17.0).
FAILURE_TAIL_CHARS = 8000
#: How many lines of a failed build's log a status keeps (0.17.0).
FAILURE_TAIL_LINES = 80


def failure_detail(error: BaseException) -> dict[str, Any] | None:
    """What a status shows of a failed step besides its code, or ``None``.

    ``log_tail``: the scrubbed end of a failed build Job's log (bounded);
    ``kept_job``: the failed build Job kept for diagnosis until the next
    build; ``denied`` / ``refused``: the request the Kubernetes API refused
    (verb, resource, namespace, HTTP status), as Piceli asked for it;
    ``writers_started`` (0.17.0): the workloads a failed restore point
    stopped and started again on the running release before any retry.
    0.41.0: ``stage`` and ``host``, where a build host failed (``fetch``,
    ``build``, ``push``); ``change_key``, the hash of the build's inputs.
    0.100.0: ``reason``, what a build host said beyond "the build exited N"
    (a failed image scan: the scanner's last error line, redacted).
    """
    details = getattr(error, "details", None)
    if not isinstance(details, Mapping):
        return None
    found: dict[str, Any] = {}
    outcome = details.get("outcome")
    tail = outcome.get("log_tail") if isinstance(outcome, Mapping) else None
    if isinstance(tail, str) and tail:
        lines = tail.rstrip("\n").splitlines()[-FAILURE_TAIL_LINES:]
        found["log_tail"] = "\n".join(lines)[-FAILURE_TAIL_CHARS:]
    stage = outcome.get("stage") if isinstance(outcome, Mapping) else None
    if isinstance(stage, str) and stage:
        found["stage"] = stage[:16]
    why = outcome.get("reason") if isinstance(outcome, Mapping) else None
    if isinstance(why, str) and why:
        found["reason"] = why[:300]  # 0.100.0: e.g. why an image scan failed
    for key, size in (("host", 64), ("change_key", 80)):
        if isinstance(details.get(key), str) and details[key]:
            found[key] = details[key][:size]
    if isinstance(details.get("kept_job"), str):
        found["kept_job"] = details["kept_job"]
    started = details.get("writers_started")
    if isinstance(started, list):
        found["writers_started"] = [str(item) for item in started]
    for key in ("denied", "refused"):
        value = details.get(key)
        if isinstance(value, Mapping):
            found[key] = {
                k: value.get(k) for k in ("verb", "resource", "namespace", "status")
            }
    return found or None


#: 0.41.0: codes whose failure may pass on its own (a host or network that
#: comes back, a timeout, disk freed): always retried, never fingerprinted.
TRANSIENT_CODES = frozenset(
    {
        "build-waiting",
        "build-host-quarantined",
        "gitops-git-failed",
        "gitops-cluster-failed",
        "registry-unreachable",
        "base-image-unavailable",
        "grant-expired",
        "build-timed-out",
        "docker-unavailable",
    }
)
_TRANSIENT_CODE = re.compile(
    r"unreachable|unavailable|timed-out|timeout|network|quarantin|disk|pressure"
    r"|evicted|interrupted|conflict|throttl"
)
#: Output that says the failure came from outside the build's inputs.
_TRANSIENT_OUTPUT = re.compile(
    r"(?i)connection (?:refused|reset|timed out)|timed? ?out\b|temporary failure"
    r"|could not resolve|name resolution|network is unreachable|no route to host"
    r"|tls handshake|no space left|disk (?:quota|full)|out of memory|oom|killed"
    r"|\b(?:429|5\d\d) (?:too many|internal|bad gateway|service unavailable"
    r"|gateway timeout)|rate limit|too many requests"
)
_NORMALIZE = (
    # ISO times and dates, clock times, durations, temporary paths, hex ids.
    re.compile(
        r"\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:?\d{2})?"
    ),
    re.compile(r"\b\d{1,2}:\d{2}:\d{2}(?:\.\d+)?\b"),
    re.compile(r"\b\d+(?:\.\d+)?\s?(?:ms|us|µs|ns|s|sec|secs|seconds|m|min|h)\b"),
    re.compile(r"(?:/tmp|/var/folders|/private/var|/run/user)/\S*|\btmp[\w.-]*"),
    re.compile(r"\b(?:sha256:)?[0-9a-f]{12,}\b"),
)


def transient_failure(reason: str, failure: Mapping[str, Any] | None) -> bool:
    """Whether a failed step may pass on a retry with the same inputs (0.41.0):
    an unreachable host or network, a timeout, a quarantined host, disk or
    memory pressure; by its code or by its output."""
    if reason in TRANSIENT_CODES or _TRANSIENT_CODE.search(reason):
        return True
    tail = (failure or {}).get("log_tail")
    if not isinstance(tail, str) or not tail.strip():
        return True  # nothing to compare: never stopped on a guess
    from piceli.dev.pod import health_signal

    lines = tail.splitlines()
    return bool(_TRANSIENT_OUTPUT.search(tail)) or health_signal(lines) is not None


def failure_fingerprint(
    reason: str, failure: Mapping[str, Any] | None, inputs: str
) -> str | None:
    """A hash of a failure (0.41.0): its code, its output's tail with times,
    durations, temporary paths and hex ids taken out, and ``inputs`` (the
    revision plus the build's change key or plan hash). ``None`` without an
    output tail."""
    import hashlib

    tail = (failure or {}).get("log_tail")
    if not isinstance(tail, str) or not tail.strip():
        return None
    text = tail
    for pattern in _NORMALIZE:
        text = pattern.sub("#", text)
    lines = [" ".join(line.split()) for line in text.splitlines() if line.strip()]
    body = "\n".join([reason, inputs, *lines])
    return "sha256:" + hashlib.sha256(body.encode()).hexdigest()


#: How much of a failing check's detail line a status keeps (characters).
CHECK_DETAIL_CHARS = 300


def verified(outcome: EnvOutcome, at: str) -> dict[str, Any] | None:
    """A status' ``verification`` for a deploy that only re-ran the checks.

    ``None`` unless the deploy applied nothing and ran a changed check set
    against the running release (``outcome.action == "verified"``).
    """
    found = outcome.verification
    if outcome.action != "verified" or found is None:
        return None
    return {
        "state": "verified",
        "trigger": found.get("trigger"),
        "checks_hash": found.get("checks_hash"),
        "rolled": [],
        "at": at,
    }


def failed_verification(error: BaseException, at: str) -> dict[str, Any] | None:
    """The ``verification`` of failing checks on a release that was not changed.

    ``None`` unless ``error`` is ``pipeline-checks-failed`` from a checks
    stage that ran as a verification (nothing applied, so nothing was rolled
    back): the environment keeps running and is marked degraded.
    """
    if error_code(error) != "pipeline-checks-failed":
        return None
    details = getattr(error, "details", None)
    output = details.get("output") if isinstance(details, Mapping) else None
    if not isinstance(output, Mapping):
        return None
    found = output.get("verification")
    if not isinstance(found, Mapping):
        return None
    failed = []
    for item in output.get("results") or ():
        if not isinstance(item, Mapping) or item.get("passed"):
            continue
        failed.append(
            {
                "check": str(item.get("name") or item.get("check") or "check"),
                "code": str(item.get("code") or "check-failed"),
                "detail": str(item.get("detail") or "")[:CHECK_DETAIL_CHARS],
            }
        )
    return {
        "state": "failed",
        "trigger": found.get("trigger"),
        "checks_hash": output.get("checks_hash"),
        "rolled": [],
        "failed": failed,
        "at": at,
    }


#: The reason of a step whose checks failed and whose release was rolled
#: back: final, never retried until a new revision or ``piceli gitops sync``.
ROLLED_BACK = "checks-failed-rolled-back"


def step_reason(error: BaseException) -> str:
    """The reason a failed step records: :data:`ROLLED_BACK` for checks that
    failed after an apply that was rolled back, else :func:`error_code`."""
    code = error_code(error)
    details = getattr(error, "details", None)
    if (
        code == "pipeline-checks-failed"
        and isinstance(details, Mapping)
        and details.get("run_state") == "rolled-back"
    ):
        return ROLLED_BACK
    return code


#: Objects a status lists per prune field (deleted, kept orphaned).
MAX_PRUNED = 50


def pruned_fields(outcome: EnvOutcome) -> dict[str, list[dict[str, Any]]]:
    """A deployed record's ``deleted`` and ``kept_orphaned`` (additive).

    ``deleted``: the objects this deploy removed because the app no longer
    declares them (kind and name); ``kept_orphaned``: the ones it kept
    (claims, Secrets, retained objects) with ``why`` and the ``kubectl``
    command that deletes each. Both empty when the deploy pruned nothing.
    """
    pruned = outcome.pruned or {}
    deleted = [
        {"kind": str(item.get("kind")), "name": str(item.get("name"))}
        for item in pruned.get("deleted") or ()
        if isinstance(item, Mapping)
    ]
    kept = [
        {key: item.get(key) for key in ("kind", "name", "namespace", "why", "command")}
        for item in pruned.get("kept_orphaned") or ()
        if isinstance(item, Mapping)
    ]
    return {"deleted": deleted[:MAX_PRUNED], "kept_orphaned": kept[:MAX_PRUNED]}


def expected_fields(
    record: Mapping[str, Any], outcome: EnvOutcome
) -> dict[str, list[dict[str, Any]]]:
    """A deployed record's ``expected_not_ready`` (0.131.0, additive).

    The workloads declared with ``expect_ready=False`` (kind and name) with
    whether each was ready when the deploy ended (``ready``, ``at``). The
    environment's health is that of its other workloads. Left out for an
    environment that never declared one.
    """
    found = [
        {key: item[key] for key in ("kind", "name", "ready", "at") if key in item}
        for item in outcome.expected_not_ready
    ][:MAX_PRUNED]
    return (
        {"expected_not_ready": found} if found or "expected_not_ready" in record else {}
    )


def pruned_line(name: str, fields: Mapping[str, list[dict[str, Any]]]) -> str | None:
    """A log line of what a deploy pruned and kept, or ``None``."""
    parts = []
    if fields["deleted"]:
        parts.append(
            "deleted "
            + ", ".join(f"{item['kind']}/{item['name']}" for item in fields["deleted"])
            + " (no longer declared)"
        )
    if fields["kept_orphaned"]:
        parts.append(
            "kept, orphaned "
            + ", ".join(
                f"{item['kind']}/{item['name']}" for item in fields["kept_orphaned"]
            )
            + " (delete with the command in status)"
        )
    return f"{name}: " + "; ".join(parts) if parts else None


def replan_stale(
    record: dict[str, Any],
    env_up: Callable[[str | None], Any],
    *,
    policy: bool,
    log: Callable[[str], None] = lambda _: None,
) -> Any:
    """``env_up`` with the record's approval; a stale approval is planned again.

    The approval is the record's ``approved_hash``, else :data:`APPROVE_POLICY`
    when ``policy`` covers the environment, else ``None`` (plan only). When an
    approved hash no longer matches the plan (:data:`STALE_APPROVAL_CODES`,
    after a partial apply), the approval is dropped and the environment is
    planned again: the policy applies it when it covers the new plan, or the
    result asks for a new approval with the new hash.
    """
    fallback = APPROVE_POLICY if policy else None
    approved: str | None = record.get("approved_hash")
    if approved is None:
        return _approved_before(record, env_up, env_up(fallback), log)
    try:
        return env_up(approved)
    except Exception as error:
        if error_code(error) not in STALE_APPROVAL_CODES:
            raise
        record["approved_hash"] = None
        log(
            f"{record['branch']}: the approved plan changed ({error_code(error)}); "
            "planning again"
        )
        return _approved_before(record, env_up, env_up(fallback), log)


def owner_approved(record: Mapping[str, Any]) -> str | None:
    """The hash an owner approved for the step that just deployed, else ``None``.

    ``approved_hash`` holds only explicit approvals (``piceli gitops
    approve``, or a plan re-applied by :func:`replan_stale` because the owner
    approved it for the running release); a policy apply never sets it.
    """
    approved = record.get("approved_hash")
    if isinstance(approved, str) and approved.startswith("sha256:"):
        return approved
    return None


def _approved_before(
    record: dict[str, Any],
    env_up: Callable[[str | None], Any],
    result: Any,
    log: Callable[[str], None],
) -> Any:
    """Apply a plan the owner already approved for the running release.

    The rule (:data:`DEPLOYED_PLAN_KEY`): when a plan asks for approval and
    its hash is exactly the owner-approved plan hash of the release that is
    running now (a reverted change plans it again), it is applied with that
    hash instead of asking twice. Any other hash, an older approved plan
    included, still asks. A stale hash (the plan moved between the two
    calls) returns the original ``approval-required`` result.
    """
    outcome = EnvOutcome.from_result(result)
    running = record.get(DEPLOYED_PLAN_KEY)
    if (
        outcome.state != "approval-required"
        or not isinstance(running, str)
        or not running.startswith("sha256:")
        or outcome.plan_hash != running
    ):
        return result
    log(
        f"{record['branch']}: plan {running} already approved and running; "
        "applying it without asking again"
    )
    try:
        applied = env_up(running)
    except Exception as error:
        if error_code(error) not in STALE_APPROVAL_CODES:
            raise
        return result
    record["approved_hash"] = running
    return applied


def _version() -> str:
    try:
        return importlib.metadata.version("piceli")
    except importlib.metadata.PackageNotFoundError:  # pragma: no cover
        return "unknown"


class Controller:
    """Poll a repository and keep branch environments at their commits.

    :param config: What to watch (:class:`ControllerConfig`).
    :param state_dir: The controller's private state (its volume).
    :param source: The Git remote.
    :param ports: Pipeline loading, builds and environments.
    :param channel: Where status is published and requests arrive.
    :param clock: Seconds since the epoch (tests pass a fake).
    :param log: Human progress lines (stderr in the CLI).
    """

    def __init__(
        self,
        config: ControllerConfig,
        *,
        state_dir: Path,
        source: Source,
        ports: Ports,
        channel: Channel,
        clock: Callable[[], float] = time.time,
        log: Callable[[str], None] = lambda _: None,
    ) -> None:
        self.config = config
        self.state_dir = state_dir
        self.source = source
        self.ports = ports
        self.channel = channel
        self.clock = clock
        self.log = log
        self.state = load_state(state_dir)
        self.busy = False  # one step at a time (asserted by the tests)
        self.swept = False  # stale state is swept once, at the first poll
        # 0.16.0: the heartbeat (beat) and the step's publish never interleave.
        self.publish_lock = threading.RLock()
        self.status_current = False  # whether the last publish arrived
        self.heartbeat_at: str | None = None
        self.recovered = False  # interrupted steps and runs marked once, at start

    # ------------------------------------------------------------ helpers
    def _envs(self) -> dict[str, dict[str, Any]]:
        envs: dict[str, dict[str, Any]] = self.state["envs"]
        return envs

    def _want(self, branch: str, commit: str, trigger: str) -> None:
        """Ask for ``branch`` at ``commit`` (a new push, tag or promotion)."""
        now = self.clock()
        record = self._envs().get(branch)
        if (
            record is not None
            and record.get("commit") == commit
            and (record.get("state") != "deleting")
        ):
            return
        self._envs()[branch] = {
            "branch": branch,
            "commit": commit,
            "deployed_commit": (record or {}).get("deployed_commit"),
            "deployed_plan_hash": (record or {}).get("deployed_plan_hash"),
            "namespace": (record or {}).get("namespace"),
            "state": "pending",
            "trigger": trigger,
            "attempts": 0,
            "next_attempt_at": None,
            "plan_hash": None,
            "approved_hash": None,
            "reason": None,
            "pushed_at": _iso(now),
            "updated_at": _iso(now),
        }
        self.log(f"{branch}: {trigger} -> {commit[:12]}")

    def _set(self, record: dict[str, Any], **values: Any) -> None:
        if values.get("state", "approval-required") != "approval-required":
            record.pop(VIOLATIONS_KEY, None)
        record.update(values)
        record["updated_at"] = _iso(self.clock())

    def _fail(
        self,
        record: dict[str, Any],
        reason: str,
        error: BaseException | None = None,
    ) -> None:
        attempts = int(record.get("attempts") or 0) + 1
        deleting = record.get("state") == "deleting"
        record["failure"] = None if error is None else failure_detail(error)
        # What runs after a failed step is uncertain: the next plan asks.
        record["deployed_plan_hash"] = None
        if not deleting and (
            reason == ROLLED_BACK or attempts >= self.config.max_attempts
        ):
            self._set(
                record,
                state="failed",
                attempts=attempts,
                reason=reason,
                next_attempt_at=None,
            )
            self.log(
                f"{record['branch']}: failed ({reason}){_at(record)}; "
                "waiting for a new push"
            )
            return
        # A teardown is never given up: it backs off (capped) and retries.
        delay = backoff(self.config, attempts)
        self._set(
            record,
            state="deleting" if deleting else "retrying",
            attempts=attempts,
            reason=reason,
            next_attempt_at=self.clock() + delay,
        )
        self.log(f"{record['branch']}: {reason}; retry in {delay}s")

    # ------------------------------------------------------------ requests
    def _requests(self, refs: RemoteRefs) -> None:
        try:
            pending = self.channel.requests()
        except GitOpsError as error:
            self.state["last_error"] = error.code
            return
        served = set(self.state.get(SERVED_KEY) or ())
        for key, body in sorted(pending.items()):
            if key in served:
                continue  # 0.141.0: served by an earlier poll, only not removed
            kind = body.get("kind")
            if kind == "approve":
                self._approve(key, body)
            elif kind == "promote":
                self._promote(key, body, refs)
            elif kind == "sync":
                self._sync(key, body)
            else:
                self._reject(
                    key,
                    body,
                    GitOpsError("gitops-request-invalid", "unknown request kind"),
                )
        # 0.118.0: publish what the requests changed first, so a wait never
        # finds an approval neither queued nor in the status.
        try:
            retire_requests(
                self.state, self.state_dir, self.channel, pending, self._published
            )
        except GitOpsError as error:
            self.state["last_error"] = error.code

    def _reject(self, key: str, body: Mapping[str, Any], error: GitOpsError) -> None:
        remember_rejected(self.state, refusal(key, body, error, _iso(self.clock())))
        self.log(f"request {key}: {error} ({error.code})")

    def _approve(self, key: str, body: Mapping[str, Any]) -> None:
        record = self._envs().get(str(body.get("env")))
        if (
            record is None
            or record.get("state") != "approval-required"
            or record.get("plan_hash") != body.get("plan_hash")
        ):
            # The plan moved on (new push, re-plan) or the env is not waiting.
            self._reject(
                key,
                body,
                GitOpsError(
                    "gitops-approval-stale",
                    "the environment is not waiting for that plan hash",
                ),
            )
            return
        self._set(
            record,
            state="pending",
            approved_hash=body["plan_hash"],
            attempts=0,
            next_attempt_at=None,
            reason=None,
        )

    def _sync(self, key: str, body: Mapping[str, Any]) -> None:
        """Deploy an environment again at its commit (``piceli gitops sync``)."""
        if body.get("component") is not None:
            self._reject(
                key,
                body,
                GitOpsError(
                    "gitops-request-invalid",
                    "--component needs a composition controller (gitops enable infra.py)",
                ),
            )
            return
        env = body.get("env")
        records = self._envs()
        names = sorted(records) if env is None else [str(env)]
        if env is not None and str(env) not in records:
            self._reject(
                key,
                body,
                GitOpsError(
                    "gitops-request-invalid", "sync names no known environment"
                ),
            )
            return
        for name in names:
            record = records[name]
            if record.get("state") == "deleting" or not record.get("commit"):
                continue
            self._set(
                record,
                state="pending",
                trigger="sync",
                attempts=0,
                next_attempt_at=None,
                reason=None,
            )

    def _promote(self, key: str, body: Mapping[str, Any], refs: RemoteRefs) -> None:
        branch, commit = str(body.get("branch")), str(body.get("commit"))
        target = str(body.get("env") or self.config.main_branch)
        rule = self.config.rule(target)
        if body.get("env") and (rule is None or not rule.promote):
            self._reject(
                key,
                body,
                GitOpsError(
                    "gitops-promote-not-allowed",
                    "the environment is unknown or does not follow Promote()",
                ),
            )
            return
        known = {refs.branches.get(branch)}
        record = self._envs().get(branch)
        if record is not None:
            known |= {record.get("commit"), record.get("deployed_commit")}
        full = next(
            (sha for sha in known if isinstance(sha, str) and sha.startswith(commit)),
            None,
        )
        if rule is None or not rule.promote or full is None:
            # Only a commit the controller saw on that branch can be promoted.
            self._reject(
                key,
                body,
                GitOpsError(
                    "gitops-promote-unknown",
                    "the commit is not the branch's head or deployed commit, or "
                    "the main branch is not watched",
                ),
            )
            return
        self._want(target, full, f"promote {branch}@{full[:12]}")

    # ------------------------------------------------------------ desired
    def _desired(self, refs: RemoteRefs) -> None:
        main = self.config.main_branch
        fixed = self.config.fixed
        for branch, commit in sorted(refs.branches.items()):
            if not fixed(branch) and self.config.watches(branch):
                self._want(branch, commit, "push")
        tags = {
            name: sha
            for name, sha in refs.tags.items()
            if fnmatch.fnmatchcase(name, self.config.tags)
        }
        seen: dict[str, str] = self.state["tags"]
        new = sorted(
            (name for name in tags if seen.get(name) != tags[name]),
            key=_version_key,
        )
        implicit = self.config.rule(main)
        if (
            self.state.get("baseline")
            and new
            and implicit is not None
            and implicit not in self.config.environments
        ):
            latest = new[-1]
            self._want(main, tags[latest], f"tag {latest}")
        self.state["tags"] = dict(sorted(tags.items()))
        self.state["baseline"] = True
        for rule in self.config.environments:
            self._follow(rule, refs)
        for branch, record in self._envs().items():
            if fixed(branch) or record.get("state") == "deleting":
                continue
            if branch not in refs.branches or not self.config.watches(branch):
                self._set(
                    record,
                    state="deleting",
                    attempts=0,
                    next_attempt_at=None,
                    reason=None,
                )
                self.log(f"{branch}: branch gone; tearing its environment down")

    def _follow(self, rule: Any, refs: RemoteRefs) -> None:
        """A named environment's own trigger: followed branches, then new tags."""
        heads: dict[str, dict[str, str]] = self.state.setdefault("env_heads", {})
        known = heads.setdefault(rule.name, {})
        for branch in rule.branches:
            commit = refs.branches.get(branch)
            if commit is not None and known.get(branch) != commit:
                # Every push to a followed branch (the first one seen too).
                self._want(rule.name, commit, f"push {branch}")
                known[branch] = commit
        if not rule.tags:
            return
        all_tags: dict[str, dict[str, str]] = self.state.setdefault("env_tags", {})
        tags = {
            name: sha
            for name, sha in refs.tags.items()
            if any(fnmatch.fnmatchcase(name, glob) for glob in rule.tags)
        }
        seen = all_tags.get(rule.name)
        if seen is not None:  # the first poll of an environment is its baseline
            new = sorted(
                (name for name in tags if seen.get(name) != tags[name]),
                key=_version_key,
            )
            if new:
                self._want(rule.name, tags[new[-1]], f"tag {new[-1]}")
        all_tags[rule.name] = dict(sorted(tags.items()))

    def _idle(self) -> list[dict[str, Any]]:
        """Branch environments without a push for ``idle_stop_seconds``."""
        limit = self.config.idle_stop_seconds
        if limit is None:
            return []
        now = self.clock()
        found = []
        for branch, record in self._envs().items():
            if self.config.fixed(branch) or record.get("state") != "deployed":
                continue
            pushed = _seconds(record.get("pushed_at"))
            at = record.get("next_attempt_at")
            if pushed is None or now - pushed < limit or (at is not None and at > now):
                continue
            found.append(record)
        return sorted(found, key=lambda r: r["branch"])

    def _due(self) -> list[dict[str, Any]]:
        now = self.clock()

        def ready(record: dict[str, Any]) -> bool:
            if record.get("state") not in {"pending", "retrying", "deleting"}:
                return False
            at = record.get("next_attempt_at")
            return at is None or at <= now

        records = [r for r in self._envs().values() if ready(r)]
        return sorted(
            records,
            key=lambda r: (
                r["state"] != "deleting",
                r.get("pushed_at") or "",
                r["branch"],
            ),
        )

    # ------------------------------------------------------------ steps
    def _deploy(self, record: dict[str, Any]) -> None:
        branch, commit = record["branch"], record["commit"]
        rule = self.config.rule(branch)
        fixed = self.config.fixed(branch)
        work = self.state_dir / "work"
        with self.source.checkout(commit, work) as tree:
            pipeline = self.ports.load_pipeline(
                tree, self.config.pipeline, self.config.env
            )
            namespace = self.ports.prepare_env(pipeline, branch)
            if namespace:
                record["namespace"] = namespace
            # A digest pushed from a laptop (`piceli env push`) for exactly
            # this commit wins over a build.
            pushed = (
                self.ports.pushed_images(pipeline, branch, namespace)
                if namespace
                else None
            )
            digests: Mapping[str, Any] | None = None
            receipt: Mapping[str, Any] | None = None
            if pushed and pushed.get("commit") == commit and pushed.get("images"):
                digests = dict(pushed["images"])
            else:
                receipt = self._receipt(pipeline, branch, commit, tree)
            policy = getattr(pipeline, "auto_approve", None) is not None and (
                not fixed or (rule is not None and rule.auto_approve)
            )
            outcome = EnvOutcome.from_result(
                replan_stale(
                    record,
                    lambda approve: self.ports.env_up(
                        pipeline,
                        branch,
                        commit=commit,
                        receipt=receipt,
                        digests=digests,
                        approve=approve,
                    ),
                    policy=policy,
                    log=self.log,
                )
            )
        self._outcome(record, outcome)

    def _receipt(
        self, pipeline: Any, branch: str, commit: str, tree: Path
    ) -> Mapping[str, Any]:
        """The build receipt of ``commit``: kept on the volume, built once."""
        path = self.state_dir / "receipts" / f"{slug(branch)}-{commit}.json"
        from piceli.gitops.state import read_json

        kept = read_json(path)
        if isinstance(kept, dict):
            return kept
        # The same commit built for another environment (main and rc).
        for other in sorted(path.parent.glob(f"*-{commit}.json")):
            kept = read_json(other)
            if isinstance(kept, dict):
                return kept
        receipt = dict(
            self.ports.build(
                pipeline,
                commit,
                cache_key=branch,
                platforms=self.config.platforms,
                checkout=tree,
            )
        )
        write_json(path, receipt)
        return receipt

    def _outcome(self, record: dict[str, Any], outcome: EnvOutcome) -> None:
        if outcome.namespace:
            record["namespace"] = outcome.namespace
        if outcome.state == "deployed":
            action = outcome.action or "deployed"
            pruned = pruned_fields(outcome)
            self._set(
                record,
                **pruned,
                **expected_fields(record, outcome),
                state="deployed",
                deployed_commit=record["commit"],
                attempts=0,
                next_attempt_at=None,
                plan_hash=None,
                approved_hash=None,
                deployed_plan_hash=owner_approved(record),
                reason=None,
                failure=None,
                health="healthy",
                last_action=action,
                verification=(
                    verified(outcome, _iso(self.clock()))
                    if action != "unchanged"
                    else record.get("verification")
                ),
            )
            if action == "verified":
                self.log(
                    f"{record['branch']}: verified {record['commit'][:12]} "
                    "(checks changed); rolled nothing"
                )
            else:
                self.log(f"{record['branch']}: deployed {record['commit'][:12]}")
            line = pruned_line(record["branch"], pruned)
            if line:
                self.log(line)
        elif outcome.state == "approval-required":
            self._set(
                record,
                state="approval-required",
                plan_hash=outcome.plan_hash,
                approved_hash=None,
                next_attempt_at=None,
                reason=outcome.reason,
                failure=None,
                **{VIOLATIONS_KEY: list(outcome.violations)},
            )
            self.log(
                f"{record['branch']}: approval required{_at(record)}"
                f"{outside(record)}; "
                "piceli gitops approve "
                f"{record['branch']} {outcome.plan_hash}"
            )
        else:
            self._fail(record, outcome.reason or "gitops-step-failed")

    def _degraded(self, record: dict[str, Any], verification: dict[str, Any]) -> None:
        """Failing checks on an unchanged release: keep it running, mark it degraded.

        Nothing was applied, so nothing is rolled back and no retry runs:
        the environment waits for a new push or ``piceli gitops sync``, whose
        passing verification clears it.
        """
        self._set(
            record,
            state="deployed",
            deployed_commit=record["commit"],
            attempts=0,
            next_attempt_at=None,
            plan_hash=None,
            approved_hash=None,
            deployed_plan_hash=None,
            reason="pipeline-checks-failed",
            failure=None,
            health="degraded",
            last_action="verified",
            verification=verification,
        )
        names = ", ".join(item["check"] for item in verification["failed"]) or "checks"
        self.log(
            f"{record['branch']}: verification failed ({names}){_at(record)}; the "
            "release keeps running (not rolled back: its manifests did not change)"
        )

    def _teardown(self, record: dict[str, Any], refs: RemoteRefs) -> None:
        branch = record["branch"]
        # The environment settings live in the pipeline: load it from main's
        # head (the deleted branch's commit may be gone from the remote).
        commit = refs.branches.get(self.config.main_branch) or record.get(
            "deployed_commit"
        )
        if not commit:
            raise GitOpsError(
                "gitops-step-failed", "no commit to load the pipeline from"
            )
        with self.source.checkout(commit, self.state_dir / "work") as tree:
            pipeline = self.ports.load_pipeline(
                tree, self.config.pipeline, self.config.env
            )
            self.ports.env_down(pipeline, branch)
        self._forget(branch, record.get("namespace"))
        del self._envs()[branch]
        self.log(f"{branch}: environment removed")

    def _branch_dirs(self) -> Path:
        """Where branch environments keep their pipeline state (``env_pipeline``)."""
        return self.state_dir / "pipelines" / "branches"

    def _forget(self, branch: str, namespace: Any) -> None:
        """Drop a removed environment's local state: pipeline state, receipts."""
        remove_env_dir(self._branch_dirs(), namespace)
        for path in self._receipts():
            if path.name.rpartition("-")[0] == slug(branch):
                path.unlink(missing_ok=True)

    def _receipts(self) -> list[Path]:
        """Kept build receipts (``<branch slug>-<commit>.json``)."""
        found = []
        for path in sorted((self.state_dir / "receipts").glob("*.json")):
            commit = path.stem.rpartition("-")[2]
            if 40 <= len(commit) <= 64 and all(c in "0123456789abcdef" for c in commit):
                found.append(path)
        return found

    def _sweep(self) -> None:
        """Once per start: drop the state of environments that no longer exist.

        Pipeline state of a branch namespace no environment record names is
        removed only when the namespace is gone (``Ports.namespace_live``
        answers ``False``); build receipts of branches without a record, and
        the trigger memory of named environments no longer configured, go
        too. A live environment's state is never deleted.
        """
        records = self._envs()
        keep = {str(r.get("namespace")) for r in records.values() if r.get("namespace")}
        removed = sweep_env_dirs(
            self._branch_dirs(), keep, getattr(self.ports, "namespace_live", None)
        )
        slugs = {slug(branch) for branch in records}
        receipts = [
            p for p in self._receipts() if p.stem.rpartition("-")[0] not in slugs
        ]
        for path in receipts:
            path.unlink(missing_ok=True)
        names = {rule.name for rule in self.config.environments}
        for key in ("env_heads", "env_tags"):
            known = self.state.get(key)
            if isinstance(known, dict):
                for name in [n for n in known if n not in names]:
                    del known[name]
        if removed or receipts:
            self.log(
                f"removed the state of {len(removed)} environment(s) that no "
                f"longer exist and {len(receipts)} build receipt(s) of removed "
                "branches"
            )

    def _stop(self, record: dict[str, Any], refs: RemoteRefs) -> None:
        """Scale an idle branch environment to zero (the next push starts it)."""
        branch = record["branch"]
        commit = str(refs.branches.get(branch) or record.get("deployed_commit"))
        try:
            with self.source.checkout(commit, self.state_dir / "work") as tree:
                pipeline = self.ports.load_pipeline(
                    tree, self.config.pipeline, self.config.env
                )
                self.ports.env_stop(pipeline, branch)
        except Exception as error:  # retried on a later poll
            delay = backoff(self.config, int(record.get("attempts") or 0) + 1)
            self._set(
                record,
                reason=error_code(error),
                attempts=int(record.get("attempts") or 0) + 1,
                next_attempt_at=self.clock() + delay,
            )
            self.log(f"{branch}: idle stop failed ({record['reason']})")
            return
        self._set(
            record,
            state="stopped",
            deployed_plan_hash=None,
            reason="idle-stop",
            attempts=0,
            next_attempt_at=None,
            stopped_at=_iso(self.clock()),
        )
        self.log(f"{branch}: no push for a while; scaled to zero")

    def _step(self, record: dict[str, Any], refs: RemoteRefs) -> None:
        if self.busy:  # pragma: no cover - guarded by the tests
            raise RuntimeError("controller steps must not overlap")
        self.busy = True
        # Added in 0.15.0: the step shows in the status while it runs.
        record["in_progress"] = {
            "action": "teardown" if record["state"] == "deleting" else "deploy",
            "since": _iso(self.clock()),
        }
        record.pop("interrupted", None)  # a new step of it runs
        self._publish()
        try:
            if record["state"] == "deleting":
                self._teardown(record, refs)
            else:
                self._deploy(record)
        except Exception as error:  # one bad branch never stops the loop
            if isinstance(error, GitOpsError) or hasattr(error, "failed"):
                # Registered errors carry printable messages (no secret).
                self.log(f"{record['branch']}: {error}")
            failed = failed_verification(error, _iso(self.clock()))
            if failed is not None and record["state"] != "deleting":
                self._degraded(record, failed)
            else:
                self._fail(record, step_reason(error), error)
        finally:
            self.busy = False
            record.pop("in_progress", None)
            save_state(self.state_dir, self.state)
            self._publish()

    # ------------------------------------------------------------ poll
    def poll_once(self) -> dict[str, Any]:
        """One poll and the work it found; returns the published status."""
        now = self.clock()
        self.state["last_poll"] = _iso(now)
        if not self.recovered:
            self.recovered = True
            self._recover()
        try:
            refs = self.source.ls_remote()
        except GitOpsError as error:
            self.state["last_error"] = error.code
            self.state["poll_failures"] = int(self.state.get("poll_failures") or 0) + 1
            self.log(
                f"poll failed ({error.code}); next poll in {self.config.poll_seconds}s"
            )
            return self._publish()
        self.state["last_error"] = None
        self.state["poll_failures"] = 0
        self._requests(refs)
        self._desired(refs)
        if not self.swept:
            self.swept = True
            try:
                self._sweep()
            except OSError as error:  # never fail a poll on it
                self.log(f"stale state not swept ({type(error).__name__})")
        save_state(self.state_dir, self.state)
        due = self._due()
        idle = self._idle()
        if due or idle:
            try:
                self.source.fetch()
            except GitOpsError as error:
                self.state["last_error"] = error.code
                return self._publish()
            for record in due:
                self._step(record, refs)
            for record in idle:
                self._step_stop(record, refs)
        return self._publish()

    def _step_stop(self, record: dict[str, Any], refs: RemoteRefs) -> None:
        if self.busy:  # pragma: no cover - guarded by the tests
            raise RuntimeError("controller steps must not overlap")
        self.busy = True
        try:
            self._stop(record, refs)
        finally:
            self.busy = False
            save_state(self.state_dir, self.state)

    def status(self) -> dict[str, Any]:
        """The published status document (``piceli.gitops-status.v1``)."""
        envs = {
            branch: {
                key: value for key, value in record.items() if key != "approved_hash"
            }
            for branch, record in sorted(self._envs().items())
        }
        failures = int(self.state.get("poll_failures") or 0)
        return {
            "schema": STATUS_SCHEMA,
            "controller": {
                "state": "degraded" if self.state.get("last_error") else "running",
                "version": _version(),
                "repo": self.config.repo,
                "branches": list(self.config.branches),
                "main_branch": self.config.main_branch,
                "tags": self.config.tags,
                "pipeline": self.config.pipeline,
                "poll_seconds": self.config.poll_seconds,
                "last_poll": self.state.get("last_poll"),
                # Added in 0.16.0 (see piceli.gitops.heartbeat).
                "heartbeat_at": self.heartbeat_at,
                "heartbeat_seconds": HEARTBEAT_SECONDS,
                "last_error": self.state.get("last_error"),
                "poll_failures": failures,
                **(
                    {
                        "environments": [
                            rule.to_dict() for rule in self.config.environments
                        ]
                    }
                    if self.config.environments
                    else {}
                ),
                **(
                    {"idle_stop_seconds": self.config.idle_stop_seconds}
                    if self.config.idle_stop_seconds is not None
                    else {}
                ),
            },
            "envs": envs,
            "rejected_requests": list(self.state.get("rejected") or []),
        }

    def _publish(self) -> dict[str, Any]:
        save_state(self.state_dir, self.state)
        with self.publish_lock:
            self.heartbeat_at = _iso(self.clock())
            status = self.status()
            try:
                self.channel.publish(status)
                self.status_current = True
            except GitOpsError as error:
                self.status_current = False
                self.log(f"status not published ({error.code})")
        return status

    def _published(self) -> bool:
        """Publish the status; ``False`` when the API server did not take it."""
        self._publish()
        return self.status_current

    def beat(self) -> None:
        """Publish ``controller.heartbeat_at`` only (the heartbeat thread)."""
        publish = getattr(self.channel, "publish_heartbeat", None)
        with self.publish_lock:
            self.heartbeat_at = _iso(self.clock())
            if callable(publish):
                publish(self.heartbeat_at)

    def _recover(self) -> None:
        """At start: mark the steps and runs the previous process died under."""
        from piceli.gitops.recovery import interrupt_runs, interrupted_steps

        for name, step in interrupted_steps(self._envs(), _iso(self.clock())):
            action = step.get("action")
            commit = self._envs()[name].get("commit") if action == "deploy" else None
            of = f" of {str(commit)[:12]}" if commit else ""
            self.log(f"{name}: its {action}{of} was interrupted (restart)")
        try:
            marked = interrupt_runs(self.state_dir)
        except OSError as error:  # never fail a start on it
            self.log(f"interrupted runs not marked ({type(error).__name__})")
            return
        if marked:
            self.log(f"{len(marked)} run(s) interrupted by the restart marked")

    def run_forever(
        self,
        *,
        stop: Callable[[], bool] = lambda: False,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        """Poll every ``poll_seconds`` until ``stop()``; never raises on a step."""
        while not stop():
            started = self.clock()
            self.poll_once()
            sleep(max(1.0, self.config.poll_seconds - (self.clock() - started)))


def _version_key(tag: str) -> tuple[Any, ...]:
    """``v1.10.0`` after ``v1.9.0``: numbers compare as numbers."""
    return tuple(
        (0, int(part)) if part.isdigit() else (1, part)
        for part in re.split(r"(\d+)", tag)
        if part
    )


def _seconds(value: Any) -> float | None:
    """Seconds since the epoch of an ``_iso`` time, or ``None``."""
    if not isinstance(value, str):
        return None
    try:
        return (
            datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ")
            .replace(tzinfo=UTC)
            .timestamp()
        )
    except ValueError:
        return None
