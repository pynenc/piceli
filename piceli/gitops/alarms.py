"""Alarms of a composition's GitOps controller (0.28.0).

Declared on the controller, with the train's notifiers
(:class:`~piceli.train.notify.Notify`)::

    from piceli.infra import Alarms, Controller, Notify

    Controller(
        on="node-1",
        alarms=Alarms(
            targets=[
                Notify.ntfy("https://ntfy.example.org/deploys"),
                Notify.webhook(url_env="ALARM_WEBHOOK_URL"),
                Notify.desktop(),
            ],
            secret="piceli-alarms",
            waiting_after="10m",
        ),
    )

After every poll the controller compares what its status says with the
alarms it already sent and sends what is new (:func:`observe`,
:func:`changes`):

- ``env-failed``: an environment failed (its step failed, or failed twice
  in a row and retries), or its checks fail on a running release
  (``degraded``);
- ``env-waiting``: an environment waits longer than ``waiting_after`` for a
  build host (``build-waiting``) or an approval (``approval-required``);
- ``nix-release-failed`` and ``nix-release-waiting``: a ``NixRelease``
  publish failed, or no build host took it within ``waiting_after``;
- ``composition-failed``: the composition's own repository did not import
  at its commit, so nothing deploys;
- ``controller-restarted``: the controller runs a new Piceli version;
- ``build-host-version`` (0.33.0): a build host runs another Piceli version
  than the controller (its last sighting, ``controller.build_hosts``), so it
  claims nothing until it is upgraded;
- ``node-disk-pressure`` (0.35.0): a node of the cluster reports
  ``DiskPressure`` (``controller.storage.nodes``): the kubelet evicts pods
  and nothing new starts there, builds and development runs included;
- ``cache-over-budget`` (0.35.0): a build cache (the development runs'
  ``piceli-dev-cache``, the build Jobs' component cache) is still over its
  budget after eviction, or its disk is nearly full
  (``controller.storage.caches``);
- ``build-host-blocked`` (0.75.0): a build host claims no image build until
  ``piceli gitops release-host``: its container engine failed to start
  builds :data:`~piceli.infra.remote_builds.ENGINE_BLOCK_AFTER` times in a
  row (``controller.engine_backoff``, reason ``build-host-engine-failed``),
  or it could not fetch a source (``controller.source_quarantine``, reason
  ``build-host-source-failed``);
- ``builds-fallback`` (0.75.0): ``fallback_after`` image builds in a row of
  an environment went to the in-cluster fallback, or at least two did over
  ``fallback_for`` (``controller.builds_fallback``, reason
  ``build-host-fallback-only``): no build host builds for it. 0.115.0: it
  says the cost (its last build times in the cluster and on a host, when
  both are known) and the cause (each build host blocked for a source or
  backed off, until when, and the ``release-host`` command);
- ``build-quiet`` (0.150.0): an image build on a build host has printed
  nothing and started or ended no step for ``quiet_after``: it may hang, or
  wait for something that never comes.

Each alarm is sent once: the alarms already sent are kept in the
controller's state (they survive a restart). When the condition ends, one
``resolved`` message is sent (``staging recovered``). ``ntfy`` and webhook
targets are sent by the controller in the cluster; a URL or token that is a
secret is named by environment variable (``url_env=``, ``token_env=``,
``headers_env=``) and comes from the Kubernetes Secret ``secret``, mounted
into the controller as those variables, never in its arguments, logs, state
or status. ``Notify.desktop()`` cannot come from the cluster:
``piceli gitops alarms --follow`` on your machine reads the controller's
status and raises the same alarms as desktop notifications.

0.132.0: a target may take only some alarms: ``only=`` names environments
(``*`` for any characters), ``events=`` names events. A target without them
gets every alarm. An alarm that is not about an environment (:data:`EVENTS`
says which are) goes only to targets without ``only=``. The composition is
refused when an alarm of it would reach no target (:func:`unreached`). The
``resolved`` message goes to the targets that got the alarm, also when the
declaration changed meanwhile. ``piceli gitops alarms test`` asks the
controller for one test message per target (:meth:`AlarmSender.test`).

A failed send never stops a poll: it is logged with ``gitops-alarm-failed``
and listed under ``controller.alarms.failures`` in the status.

Every function here but :class:`AlarmSender` is pure. Importing this module
is side-effect free.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from piceli.gitops.release_runs import turns

ALARM_SCHEMA = "piceli.alarm.v1"
#: What an event is about. ``ENVIRONMENT``: the alarm's subject is an
#: environment's name, and ``only=`` chooses it by that name. ``CONTROLLER``:
#: anything else; it goes only to targets without ``only=``.
ENVIRONMENT = "environment"
CONTROLLER = "controller"
#: Every event an alarm can be about, and what it is about. A new event is
#: one line here: ``events=``, ``only=`` and the declaration check read it.
EVENTS: Mapping[str, str] = {
    "env-failed": ENVIRONMENT,
    "env-waiting": ENVIRONMENT,
    "nix-release-failed": CONTROLLER,
    "nix-release-waiting": CONTROLLER,
    "composition-failed": CONTROLLER,
    "controller-restarted": CONTROLLER,
    "build-host-version": CONTROLLER,
    "node-disk-pressure": CONTROLLER,
    "cache-over-budget": CONTROLLER,
    "build-host-blocked": CONTROLLER,
    "builds-fallback": ENVIRONMENT,
    "build-quiet": ENVIRONMENT,
    "release-failed": CONTROLLER,  # 0.133.0: a release run (piceli gitops release)
    "release-waiting": CONTROLLER,
}
#: 0.133.0: the events only a composition with a ``Release`` can have.
RUN_EVENTS = frozenset({"release-failed", "release-waiting"})
#: 0.75.0: the defaults of ``Alarms(fallback_after=, fallback_for=)``.
FALLBACK_AFTER = 3
FALLBACK_FOR = "6h"
#: 0.150.0: the default of ``Alarms(quiet_after=)``.
QUIET_AFTER = "20m"
#: The reason code of a failed send.
FAILED_CODE = "gitops-alarm-failed"
#: Failed sends the status keeps.
MAX_FAILURES = 10
#: 0.132.0: answers to ``piceli gitops alarms test`` the status keeps.
MAX_TESTS = 5
#: 0.115.0: blocked build hosts a ``builds-fallback`` detail names at most.
FALLBACK_CAUSES = 3
#: Attempts in a row after which a retrying environment counts as failing.
FAILING_ATTEMPTS = 2
_SECRET = re.compile(r"[a-z0-9](?:[-a-z0-9.]{0,251}[a-z0-9])?")
_BUILD_WAITING = "build-waiting"
_RESERVED = frozenset({"HOME", "TMPDIR", "PATH"})


def AlarmsError(message: str) -> ValueError:
    """An ``Alarms(...)`` declaration refused: ``cluster-invalid``."""
    from piceli.infra.cluster import ClusterError

    return ClusterError("cluster-invalid", message)


@dataclass(frozen=True)
class Alarms:
    """Where the GitOps controller sends its alarms (0.28.0).

    :param targets: :meth:`Notify.ntfy <piceli.train.notify.Notify.ntfy>`,
        :meth:`Notify.webhook <piceli.train.notify.Notify.webhook>`,
        :meth:`Notify.slack <piceli.train.notify.Notify.slack>` (sent by
        the controller) and :meth:`Notify.desktop
        <piceli.train.notify.Notify.desktop>` (raised by ``piceli gitops
        alarms --follow`` on your machine). ``when="failure"`` skips the
        ``resolved`` and ``controller-restarted`` messages. ``only=`` and
        ``events=`` (0.132.0) choose the environments and events a target
        gets; without them it gets everything.
    :param waiting_after: How long an environment or a ``NixRelease`` may
        wait for a build host or an approval before it is an alarm
        (``10m``, ``1h``).
    :param secret: A Secret in the controller's namespace holding the
        environment variables the targets name (``url_env=``,
        ``token_env=``, ``headers_env=``): each is set from the Secret's key
        of the same name.
    :param fallback_after: How many image builds in a row of an environment
        may go to the in-cluster fallback before it is an alarm
        (``builds-fallback``, 0.75.0).
    :param fallback_for: How long (``6h``) an environment's image builds may
        all go to the in-cluster fallback (at least two) before it is an
        alarm (0.75.0).
    :param quiet_after: How long an image build on a build host may print
        nothing and start or end no step before it is an alarm
        (``build-quiet``, 0.150.0). Longer than your longest silent step.
    """

    targets: Sequence[Any] = ()
    waiting_after: str = "10m"
    secret: str | None = None
    fallback_after: int = FALLBACK_AFTER
    fallback_for: str = FALLBACK_FOR
    quiet_after: str = QUIET_AFTER
    _seconds: int = field(default=0, init=False, repr=False, compare=False)
    _fallback_seconds: int = field(default=0, init=False, repr=False, compare=False)
    _quiet_seconds: int = field(default=0, init=False, repr=False, compare=False)

    def __post_init__(self) -> None:
        from piceli.gitops import GitOpsError
        from piceli.gitops.config import parse_duration
        from piceli.train.notify import CommandNotify, Notify

        if isinstance(self.targets, Notify) or not isinstance(self.targets, Sequence):
            raise AlarmsError("Alarms(targets=) is a list of Notify objects")
        targets = tuple(self.targets)
        if not all(isinstance(item, Notify) for item in targets):
            raise AlarmsError("Alarms(targets=) is a list of Notify objects")
        if any(isinstance(item, CommandNotify) for item in targets):
            raise AlarmsError(
                "Alarms(targets=) takes Notify.ntfy, Notify.webhook, Notify.slack "
                "and Notify.desktop: the controller runs no command"
            )
        object.__setattr__(self, "targets", targets)
        try:
            seconds = parse_duration(self.waiting_after)
        except (GitOpsError, TypeError):
            raise AlarmsError("Alarms(waiting_after=) must be like 10m or 1h") from None
        if seconds < 60:
            raise AlarmsError("Alarms(waiting_after=) must be at least 1m")
        object.__setattr__(self, "_seconds", seconds)
        if (
            isinstance(self.fallback_after, bool)
            or not isinstance(self.fallback_after, int)
            or self.fallback_after < 1
        ):
            raise AlarmsError(
                "Alarms(fallback_after=) is a number of builds, 1 or more"
            )
        try:
            fallback = parse_duration(self.fallback_for)
        except (GitOpsError, TypeError):
            raise AlarmsError("Alarms(fallback_for=) must be like 30m or 6h") from None
        if fallback < 60:
            raise AlarmsError("Alarms(fallback_for=) must be at least 1m")
        object.__setattr__(self, "_fallback_seconds", fallback)
        try:
            quiet = parse_duration(self.quiet_after)
        except (GitOpsError, TypeError):
            raise AlarmsError("Alarms(quiet_after=) must be like 20m or 1h") from None
        if quiet < 60:
            raise AlarmsError("Alarms(quiet_after=) must be at least 1m")
        object.__setattr__(self, "_quiet_seconds", quiet)
        if self.secret is not None and not (
            isinstance(self.secret, str) and _SECRET.fullmatch(self.secret)
        ):
            raise AlarmsError("Alarms(secret=) must name a Secret")
        reserved = [
            name
            for name in self.variables
            if name in _RESERVED or name.startswith(("PICELI_", "KUBERNETES_"))
        ]
        if reserved:
            raise AlarmsError(
                "the controller sets " + ", ".join(reserved) + " itself: name the "
                "targets' variables otherwise (ALARM_WEBHOOK_URL)"
            )
        if self.variables and self.secret is None:
            raise AlarmsError(
                "the targets read " + ", ".join(self.variables) + ": name the "
                "Secret that holds them with Alarms(secret=)"
            )

    @property
    def waiting_seconds(self) -> int:
        return self._seconds

    @property
    def fallback(self) -> tuple[int, float]:
        """``(fallback_after, fallback_for in seconds)`` (0.75.0)."""
        return self.fallback_after, float(self._fallback_seconds)

    @property
    def quiet_seconds(self) -> int:
        """``quiet_after`` in seconds (0.150.0)."""
        return self._quiet_seconds

    @property
    def filtered(self) -> bool:
        """Whether a target takes only some alarms (0.132.0)."""
        return any(item.filtered for item in self.targets)

    @property
    def sent(self) -> tuple[Any, ...]:
        """The targets the controller sends to: all but the desktop."""
        from piceli.train.notify import DesktopNotify

        return tuple(i for i in self.targets if not isinstance(i, DesktopNotify))

    @property
    def variables(self) -> tuple[str, ...]:
        """The environment variables the targets read (the Secret's keys)."""
        found: dict[str, None] = {}
        for item in self.targets:
            found.update(dict.fromkeys(item.variables()))
        return tuple(found)

    def to_dict(self) -> dict[str, Any]:
        """The declaration as data: variable and Secret names, never values."""
        return {
            "targets": [item.to_dict() for item in self.targets],
            "waiting_after": self.waiting_after,
            "secret": self.secret,
            "fallback_after": self.fallback_after,
            "fallback_for": self.fallback_for,
            # Only when it is not the default: a controller before 0.150.0
            # does not know it.
            **(
                {"quiet_after": self.quiet_after}
                if self.quiet_after != QUIET_AFTER
                else {}
            ),
        }

    @classmethod
    def from_dict(cls, value: Mapping[str, Any]) -> Alarms:
        from piceli.train.model import TrainError
        from piceli.train.notify import notify_from_dict

        if not isinstance(value, Mapping):
            raise AlarmsError("alarms is Alarms(...)")
        try:
            targets = [notify_from_dict(item) for item in value.get("targets") or ()]
        except TrainError as error:
            raise AlarmsError(str(error)) from None
        return cls(
            targets=targets,
            waiting_after=str(value.get("waiting_after") or "10m"),
            secret=value.get("secret"),
            fallback_after=int(value.get("fallback_after") or FALLBACK_AFTER),
            fallback_for=str(value.get("fallback_for") or FALLBACK_FOR),
            quiet_after=str(value.get("quiet_after") or QUIET_AFTER),
        )


def unreached(
    alarms: Alarms, environments: Sequence[str], *, releases: bool = False
) -> str | None:
    """Why an alarm of these environments would reach no target (0.132.0);
    ``None``: each one reaches a target.

    Only a declaration that uses ``only=`` or ``events=`` is judged.
    ``when="failure"`` is no gap: that target was asked to skip the good
    news. ``Notify.desktop()`` counts only when there is no other target: it
    shows nothing unless someone runs ``piceli gitops alarms --follow``.

    :param environments: Environment names; for a branch rule its globs
        (``wp-*``), which ``only=["wp-*"]`` or ``only=["*"]`` covers.
    :param releases: Whether the composition declares a ``Release``: without
        one, :data:`RUN_EVENTS` cannot happen and need no target.
    """
    if not alarms.filtered:
        return None
    targets = alarms.sent or tuple(alarms.targets)
    missing: list[str] = []
    for event, about in EVENTS.items():
        if event in RUN_EVENTS and not releases:
            continue
        subjects: Sequence[str | None] = (
            environments if about == ENVIRONMENT else (None,)
        )
        for name in subjects:
            if not any(item.gets(event, name) for item in targets):
                missing.append(
                    event if name is None else f"{event} of environment {name!r}"
                )
    if not missing:
        return None
    more = f" (and {len(missing) - 3} more)" if len(missing) > 3 else ""
    return (
        f"Alarms(targets=): no target gets {', '.join(missing[:3])}{more}: add a "
        "target without only= and events=, or widen one (an alarm that is not "
        "about an environment goes only to targets without only=; Notify.desktop "
        "shows only while piceli gitops alarms --follow runs)"
    )


# ---------------------------------------------------------------- events


@dataclass(frozen=True)
class Alarm:
    """One alarm: an event about a subject, firing or resolved."""

    event: str
    subject: str
    reason: str
    next: str
    fingerprint: str = ""
    detail: str | None = None
    stage: str | None = None
    commit: str | None = None
    since: str | None = None
    state: str = "firing"

    @property
    def key(self) -> str:
        return f"{self.event}:{self.subject}"

    @property
    def environment(self) -> str | None:
        """The environment the alarm is about, if it is about one (0.132.0)."""
        return self.subject if EVENTS.get(self.event) == ENVIRONMENT else None

    @property
    def ok(self) -> bool:
        return self.state == "resolved" or self.event == "controller-restarted"

    @property
    def title(self) -> str:
        if self.state == "resolved":
            return f"piceli: {self.subject} " + (
                "recovered"
                if self.event.endswith("failed")
                else "upgraded"
                if self.event == "build-host-version"
                else "has disk space again"
                if self.event in ("node-disk-pressure", "cache-over-budget")
                else "released"
                if self.event == "build-host-blocked"
                else "builds on a host again"
                if self.event == "builds-fallback"
                else "build no longer silent"
                if self.event == "build-quiet"
                else "no longer waiting"
            )
        return {
            "env-failed": f"piceli: {self.subject} failed",
            "env-waiting": f"piceli: {self.subject} waiting",
            "nix-release-failed": f"piceli: nix release {self.subject} failed",
            "nix-release-waiting": f"piceli: nix release {self.subject} waiting",
            "composition-failed": "piceli: composition does not import",
            "controller-restarted": "piceli: controller restarted",
            "build-host-version": f"piceli: build host {self.subject} version",
            "node-disk-pressure": f"piceli: node {self.subject} disk pressure",
            "cache-over-budget": f"piceli: cache {self.subject} over budget",
            "build-host-blocked": f"piceli: build host {self.subject} blocked",
            "builds-fallback": f"piceli: {self.subject} builds only in the cluster",
            "build-quiet": f"piceli: {self.subject} build says nothing",
            "release-failed": f"piceli: release {self.subject} failed",
            "release-waiting": f"piceli: release {self.subject} waits for you",
        }.get(self.event, f"piceli: {self.subject}")

    @property
    def text(self) -> str:
        """The message: what, where, the reason code and the next command."""
        commit = f" at {self.commit[:12]}" if self.commit else ""
        if self.state == "resolved":
            what = "recovered" if self.event.endswith("failed") else "no longer waiting"
            if self.event == "build-host-version":
                what = "runs the controller's Piceli version"
            if self.event in ("node-disk-pressure", "cache-over-budget"):
                what = "has disk space again"
            if self.event == "build-host-blocked":
                what = "claims builds again"
            if self.event == "builds-fallback":
                what = "builds on a build host again"
            if self.event == "build-quiet":
                what = "has no silent build any more"
            return f"{self.subject} {what} (was {self.reason}). Next: {self.next}"
        detail = f": {self.detail}" if self.detail else ""
        if self.event == "env-failed":
            stage = f" in stage {self.stage}" if self.stage else ""
            return (
                f"{self.subject} failed{stage} ({self.reason}){commit}{detail}. "
                f"Next: {self.next}"
            )
        if self.event in ("env-waiting", "nix-release-waiting"):
            on = "a build host" if self.reason == _BUILD_WAITING else "an approval"
            what = "nix release " if self.event == "nix-release-waiting" else ""
            return (
                f"{what}{self.subject} waits for {on} since {self.since} "
                f"({self.reason}){commit}{detail}. Next: {self.next}"
            )
        if self.event == "nix-release-failed":
            return (
                f"nix release {self.subject} failed ({self.reason}){commit}{detail}. "
                f"Next: {self.next}"
            )
        if self.event == "composition-failed":
            return (
                f"the composition does not import ({self.reason}){commit}{detail}; "
                f"nothing deploys. Next: {self.next}"
            )
        return f"{self.detail} ({self.reason}). Next: {self.next}"

    def payload(self, composition: str | None, at: str | None) -> dict[str, Any]:
        """The JSON a webhook receives (``piceli.alarm.v1``)."""
        return {
            "schema": ALARM_SCHEMA,
            "event": self.event,
            "state": self.state,
            "ok": self.ok,
            "subject": self.subject,
            "reason": self.reason,
            "stage": self.stage,
            "commit": self.commit,
            "since": self.since,
            "detail": self.detail,
            "next": self.next,
            "title": self.title,
            "message": self.text,
            "composition": composition,
            "at": at,
        }


def _dict(value: Any) -> dict[str, Any]:
    return dict(value) if isinstance(value, Mapping) else {}


def _epoch(text: Any) -> float | None:
    if not isinstance(text, str) or not text:
        return None
    try:
        return (
            datetime.fromisoformat(text.replace("Z", "+00:00"))
            .astimezone(UTC)
            .timestamp()
        )
    except ValueError:
        return None


def _short(text: Any, limit: int = 160) -> str | None:
    if not isinstance(text, str) or not text.strip():
        return None
    line = " ".join(text.split())
    return line if len(line) <= limit else line[: limit - 3] + "..."


def _failing_checks(record: Mapping[str, Any]) -> str | None:
    from piceli.gitops.wait import failed_checks

    found = [
        f"{item['name']} ({item['detail']})"
        if item.get("detail")
        else str(item["name"])
        for item in failed_checks(record)
    ]
    return ("failing checks: " + ", ".join(found)) if found else None


def _env_alarms(
    name: str, record: Mapping[str, Any], now: float, waiting: float
) -> list[Alarm]:
    state, reason = record.get("state"), record.get("reason")
    commit = record.get("commit") if isinstance(record.get("commit"), str) else None
    status = "piceli gitops status"
    if record.get("health") == "degraded":
        return [
            Alarm(
                "env-failed", name, str(reason or "pipeline-checks-failed"), status,
                fingerprint=f"degraded:{commit}", detail=_failing_checks(record),
                commit=commit, stage="checks",
            )
        ]  # fmt: skip
    failing = state == "failed" or (
        state == "retrying"
        and reason not in (None, _BUILD_WAITING)
        and int(record.get("attempts") or 0) >= FAILING_ATTEMPTS
    )
    if failing:
        failure = _dict(record.get("failure"))
        lines = str(failure.get("log_tail") or "").strip().splitlines()
        detail = _failing_checks(record) or (_short(lines[-1]) if lines else None)
        if state == "retrying":
            detail = f"attempt {record.get('attempts')}, retrying" + (
                f"; {detail}" if detail else ""
            )
        return [
            Alarm(
                "env-failed", name, str(reason or "gitops-env-failed"), status,
                fingerprint=f"{reason}:{commit}", detail=detail, commit=commit,
                stage=record.get("failed_stage"),
            )
        ]  # fmt: skip
    if reason == _BUILD_WAITING and state == "retrying":
        since = record.get("waiting_since")
        began = _epoch(since)
        if began is not None and now - began >= waiting:
            return [
                Alarm(
                    "env-waiting", name, _BUILD_WAITING, "piceli gitops builds",
                    fingerprint=f"{_BUILD_WAITING}:{since}", since=since,
                    commit=commit,
                )
            ]  # fmt: skip
    if state == "approval-required":
        since = record.get("approval_required_since")
        began = _epoch(since)
        if began is not None and now - began >= waiting:
            return [
                Alarm(
                    "env-waiting", name, "approval-required",
                    f"piceli gitops approve {name} {record.get('plan_hash')}",
                    fingerprint=f"approval:{record.get('plan_hash')}", since=since,
                    detail=", ".join(
                        str(item) for item in record.get("approval_violations") or ()
                    ) or None,
                    commit=commit,
                )
            ]  # fmt: skip
    return []


def _release_alarms(
    name: str, record: Mapping[str, Any], now: float, waiting: float
) -> list[Alarm]:
    state = record.get("state")
    commit = record.get("commit") if isinstance(record.get("commit"), str) else None
    if state == "failed":
        failure = _dict(record.get("failure"))
        host = failure.get("host")
        lines = str(failure.get("log_tail") or "").strip().splitlines()
        tail = _short(lines[-1]) if lines else None
        detail = "; ".join(
            item
            for item in (
                f"build host {host}" if host else None,
                str(failure.get("reason")) if failure.get("reason") else None,
                tail,
            )
            if item
        )
        return [
            Alarm(
                "nix-release-failed", name, str(record.get("reason") or "gitops-nix-release-failed"),
                "piceli gitops builds --state failed",
                fingerprint=f"{record.get('tag')}:{commit}:{record.get('finished_at')}",
                detail=detail or None, commit=commit,
            )
        ]  # fmt: skip
    if state in ("waiting-build", "approval-required"):
        since = (
            record.get("approval_required_since")
            if state == "approval-required"
            else None
        ) or record.get("requested_at")
        began = _epoch(since)
        if began is not None and now - began >= waiting:
            approval = state == "approval-required"
            return [
                Alarm(
                    "nix-release-waiting", name,
                    "approval-required" if approval else _BUILD_WAITING,
                    str(record.get("approve_command") or f"piceli gitops approve {name}")
                    if approval else "piceli gitops builds",
                    fingerprint=f"{state}:{record.get('tag')}:{commit}", since=since,
                    commit=commit,
                )
            ]  # fmt: skip
    return []


def _run_alarms(status: Mapping[str, Any]) -> list[Alarm]:
    """0.133.0: a release run that failed, or that waits for a person (a
    second signature, or it stopped and wants a decision); 0.135.0: one whose
    host goes back after a failed check."""
    found = []
    for name, item in sorted(_dict(status.get("release_runs")).items()):
        run = _dict(_dict(item).get("run"))
        back = next(
            (p for p in run.get("phases") or () if p.get("state") == "going-back"), None
        )
        if back is not None:  # 0.135.0: told at once, and again how it went
            check = _dict(back.get("check")).get("name")
            to = _dict(back.get("back"))
            found.append(
                Alarm(
                    "release-failed", name, "gitops-release-check-failed",
                    f"piceli gitops release wait {name}",
                    fingerprint=f"{run.get('id')}:{run.get('resumed')}:going-back",
                    detail=f"release {name}: check {check} of {back.get('host')} failed; "
                    f"it goes back to {to.get('tag') or ''}@{str(to.get('commit'))[:12]}",
                    commit=run.get("candidate"),
                )
            )  # fmt: skip
            continue
        if run.get("state") not in ("failed", "waiting"):
            continue
        event = "release-failed" if run["state"] == "failed" else "release-waiting"
        reason = str(run.get("reason") or "")
        found.append(
            Alarm(
                event, name, reason, str(run.get("next") or "piceli gitops status"),
                fingerprint=f"{run.get('id')}:{run.get('resumed')}:{reason}:{run.get('next')}",
                detail=f"release {name}: {_short(run.get('detail'), 240) or event}",
                commit=run.get("candidate"),
            )
        )  # fmt: skip
    return found


def observe(
    status: Mapping[str, Any],
    now: float,
    waiting: float,
    fallback: tuple[int, float] | None = None,
    quiet: float | None = None,
) -> dict[str, Alarm]:
    """The alarms whose condition holds in ``status`` (a GitOps status
    document) at ``now``, by :attr:`Alarm.key`. ``fallback`` (0.75.0):
    ``(builds, seconds)`` of ``builds-fallback``; ``None``: the status's
    ``controller.alarms``, else :data:`FALLBACK_AFTER` and 6 hours. The limit
    of ``build-quiet`` (0.150.0) is the status's, else :data:`QUIET_AFTER`."""
    found: list[Alarm] = []
    controller = _dict(status.get("controller"))
    repo = _dict(controller.get("composition_repo"))
    if repo.get("failed"):
        found.append(
            Alarm(
                "composition-failed", str(repo.get("name") or "composition"),
                str(repo.get("error") or "composition-invalid"), "piceli gitops status",
                fingerprint=str(repo.get("failed")), detail=_short(repo.get("error_detail")),
                commit=str(repo.get("failed")),
            )
        )  # fmt: skip
    for name, record in sorted(_dict(status.get("envs")).items()):
        if isinstance(record, Mapping):
            found += _env_alarms(name, record, now, waiting)
    found += _run_alarms(status)
    held = turns(status)  # 0.133.0: a release run approves these in their turn
    for name, record in sorted(_dict(status.get("nix_releases")).items()):
        if isinstance(record, Mapping) and not (
            name in held and record.get("state") == "approval-required"
        ):
            found += _release_alarms(name, record, now, waiting)
    found += _host_version_alarms(controller)
    found += storage_alarms(_dict(controller.get("storage")))
    found += host_block_alarms(controller)
    found += fallback_alarms(controller, now, fallback or fallback_policy(controller))
    found += quiet_alarms(controller, now, quiet or quiet_policy(controller))
    return {item.key: item for item in found}


def host_block_alarms(controller: Mapping[str, Any]) -> list[Alarm]:
    """0.75.0: a build host that claims no image build until ``piceli gitops
    release-host``: its container engine is blocked
    (``controller.engine_backoff``; a backoff alone is no alarm), or it
    could not fetch a source (``controller.source_quarantine``)."""
    found: list[Alarm] = []
    engine = _dict(controller.get("engine_backoff"))
    sources = _dict(controller.get("source_quarantine"))
    for name in sorted({*engine, *sources}):
        record = _dict(engine.get(name))
        held = _dict(sources.get(name))
        release = f"piceli gitops release-host {name}"
        if record.get("state") == "blocked":
            found.append(
                Alarm(
                    "build-host-blocked", str(name), "build-host-engine-failed",
                    f"check the container engine on {name}, then {release}",
                    fingerprint=f"engine:{record.get('since')}",
                    since=record.get("since"),
                    detail=f"build host {name} is blocked: its container engine "
                    f"could not start {record.get('failures')} builds in a row "
                    f"({record.get('reason')}); its image builds go elsewhere",
                )
            )  # fmt: skip
        elif held:
            source, item = next(iter(sorted(held.items())))
            item = _dict(item)
            found.append(
                Alarm(
                    "build-host-blocked", str(name), "build-host-source-failed",
                    f"check that {name} can fetch {source}, then {release}",
                    fingerprint=f"source:{','.join(sorted(held))}:{item.get('at')}",
                    since=item.get("at"),
                    detail=f"build host {name} could not fetch source {source} "
                    f"({item.get('reason')}); it builds nothing that needs "
                    + ", ".join(sorted(held))
                    + (f" until {item.get('until')}" if item.get("until") else ""),
                )
            )  # fmt: skip
    return found


def fallback_policy(controller: Mapping[str, Any]) -> tuple[int, float]:
    """``(builds, seconds)`` of ``builds-fallback`` from the controller's
    status (``controller.alarms``, 0.75.0), else the defaults."""
    declared = _dict(controller.get("alarms"))
    after = declared.get("fallback_after")
    seconds = declared.get("fallback_for_seconds")
    return (
        int(after) if isinstance(after, int) and after > 0 else FALLBACK_AFTER,
        float(seconds) if isinstance(seconds, int | float) else 6 * 3600.0,
    )


def fallback_alarms(
    controller: Mapping[str, Any], now: float, policy: tuple[int, float]
) -> list[Alarm]:
    """0.75.0: an environment whose image builds all went to the in-cluster
    fallback: ``policy[0]`` in a row, or at least two over ``policy[1]``
    seconds (``controller.builds_fallback``)."""
    after, seconds = policy
    found: list[Alarm] = []
    for name, item in sorted(_dict(controller.get("builds_fallback")).items()):
        item = _dict(item)
        builds = int(item.get("builds") or 0)
        began = _epoch(item.get("since"))
        long = began is not None and builds >= 2 and now - began >= seconds
        if builds < after and not long:
            continue
        found.append(
            Alarm(
                "builds-fallback", str(name), "build-host-fallback-only",
                "piceli gitops hosts; piceli builder status",
                fingerprint=str(item.get("since") or ""),
                since=item.get("since"),
                detail=f"the last {builds} image build(s) of {name} went to the "
                f"in-cluster fallback since {item.get('since')}: no build host "
                f"built them; {fallback_cost(item)}"
                + "".join(f"; {cause}" for cause in fallback_causes(controller)),
            )
        )  # fmt: skip
    return found


def quiet_policy(controller: Mapping[str, Any]) -> float:
    """The seconds of ``build-quiet`` from the controller's status
    (``controller.alarms``, 0.150.0), else the default."""
    seconds = _dict(controller.get("alarms")).get("quiet_after_seconds")
    return float(seconds) if isinstance(seconds, int | float) else 20 * 60.0


def quiet_alarms(
    controller: Mapping[str, Any], now: float, limit: float
) -> list[Alarm]:
    """0.150.0: an environment whose image build, claimed by a build host,
    has said nothing for ``limit`` seconds (``controller.builds_wanted``)
    while its host reports."""
    from piceli.infra.remote_builds import quiet

    found: list[Alarm] = []
    for entry in controller.get("builds_wanted") or ():
        entry = _dict(entry)
        silent = quiet(entry, now)
        if silent is None or silent[1] < limit:
            continue
        since, seconds = silent
        host = _dict(entry.get("claimed")).get("host")
        lines = str(_dict(entry.get("progress")).get("log_tail") or "").splitlines()
        last = _short(lines[-1]) if lines else None
        name = str(entry.get("owner") or entry.get("id"))
        found.append(
            Alarm(
                "build-quiet", name, "build-quiet",
                f"look at the build's container on {host}, or stop it: "
                f"piceli gitops cancel {name}",
                fingerprint=f"{entry.get('id')}:{since}", since=since,
                detail=f"the image build {entry.get('id')} of {name} on {host} has "
                f"printed nothing and ended no step for {_minutes(seconds)} min"
                + (f"; its last line: {last}" if last else ""),
            )
        )  # fmt: skip
    return found


def _minutes(seconds: float) -> int:
    return max(round(seconds / 60), 1)


def fallback_cost(item: Mapping[str, Any]) -> str:
    """0.115.0: what the fallback costs an environment: its last build times
    in the cluster and on a host (``cluster_seconds``, ``host_seconds`` of
    ``controller.builds_fallback``) when both are known."""
    cluster, host = item.get("cluster_seconds"), item.get("host_seconds")
    if isinstance(cluster, int | float) and isinstance(host, int | float):
        return (
            f"builds take ~{_minutes(cluster)} min in the cluster instead of "
            f"~{_minutes(host)} on a host"
        )
    return "builds in the cluster are slower than on a build host"


def fallback_causes(controller: Mapping[str, Any]) -> list[str]:
    """0.115.0: why build hosts may not take builds: each one blocked for a
    source (``controller.source_quarantine``) or whose container engine is
    backed off or blocked (``controller.engine_backoff``), with the command
    that lets it try now. At most :data:`FALLBACK_CAUSES`, then how many
    more."""
    found: list[str] = []
    for host, held in sorted(_dict(controller.get("source_quarantine")).items()):
        for source, item in sorted(_dict(held).items()):
            item = _dict(item)
            until = f" until {item.get('until')}" if item.get("until") else ""
            found.append(
                f"build host {host} is blocked for source {source}{until} "
                f"({str(item.get('reason'))[:120]}); piceli gitops release-host "
                f"{host} lets it try now"
            )
    for host, item in sorted(_dict(controller.get("engine_backoff")).items()):
        item = _dict(item)
        blocked = item.get("state") == "blocked"
        until = f" until {item.get('until')}" if item.get("until") else ""
        found.append(
            f"build host {host}'s container engine is "
            + ("blocked" if blocked else f"backed off{until}")
            + f" ({str(item.get('reason'))[:120]}); piceli gitops release-host "
            f"{host} lets it try now"
        )
    if len(found) > FALLBACK_CAUSES:
        more = len(found) - FALLBACK_CAUSES
        found = [*found[:FALLBACK_CAUSES], f"{more} more (piceli gitops hosts)"]
    return found


def storage_alarms(storage: Mapping[str, Any]) -> list[Alarm]:
    """0.35.0: a node under disk pressure and a cache over its budget, from
    ``controller.storage`` (``{"nodes": {name: {...}}, "caches": {name: {...}}}``)."""
    found: list[Alarm] = []
    for name, entry in sorted(_dict(storage.get("nodes")).items()):
        entry = _dict(entry)
        if not entry.get("disk_pressure"):
            continue
        found.append(
            Alarm(
                "node-disk-pressure", str(name), "node-disk-pressure",
                "piceli dev cache clear; piceli gitops cache clear",
                fingerprint=str(entry.get("since") or ""),
                since=entry.get("since"),
                detail=f"node {name} reports DiskPressure since {entry.get('since')}: "
                "pods are evicted and nothing new starts there",
            )
        )  # fmt: skip
    for name, entry in sorted(_dict(storage.get("caches")).items()):
        entry = _dict(entry)
        if not (entry.get("over_budget") or entry.get("fs_low")):
            continue
        gib = 2**30
        used = int(entry.get("used_bytes") or 0) / gib
        limit = int(entry.get("max_bytes") or 0) / gib
        what = "its disk is nearly full" if entry.get("fs_low") else "over budget"
        found.append(
            Alarm(
                "cache-over-budget", str(name), "cache-over-budget",
                str(entry.get("clear") or "piceli dev cache clear"),
                fingerprint="fs-low" if entry.get("fs_low") else "over",
                since=entry.get("at"),
                detail=f"cache {name} holds {used:.1f} GiB of a {limit:.1f} GiB "
                f"budget after eviction ({what})",
            )
        )  # fmt: skip
    return found


def version_mismatches(controller: Mapping[str, Any]) -> dict[str, str]:
    """0.33.0: ``{host: its Piceli version}`` of the build hosts whose last
    sighting (``controller.build_hosts``) shows another version than the
    controller's; only the declared ones when the composition declares
    hosts (``build_hosts_declared``)."""
    version = controller.get("version")
    if not isinstance(version, str) or version in ("", "unknown"):
        return {}
    declared = set(controller.get("build_hosts_declared") or ())
    found: dict[str, str] = {}
    for name, entry in sorted(_dict(controller.get("build_hosts")).items()):
        seen = _dict(entry).get("version")
        if seen and seen != version and (not declared or name in declared):
            found[str(name)] = str(seen)
    return found


def _host_version_alarms(controller: Mapping[str, Any]) -> list[Alarm]:
    version = controller.get("version")
    return [
        Alarm(
            "build-host-version", name, "builder-version-mismatch",
            f"install piceli {version} on {name} and restart its builder serve",
            fingerprint=f"{seen}:{version}",
            detail=f"build host {name} runs piceli {seen}, the controller {version}; "
            "it claims nothing (the cluster builds)",
        )
        for name, seen in version_mismatches(controller).items()
    ]  # fmt: skip


def _subjects(status: Mapping[str, Any]) -> set[str]:
    return {
        *(f"env:{name}" for name in _dict(status.get("envs"))),
        *(f"nix:{name}" for name in _dict(status.get("nix_releases"))),
    }


def changes(
    memory: dict[str, Any],
    status: Mapping[str, Any],
    now: float,
    waiting: float,
    fallback: tuple[int, float] | None = None,
    quiet: float | None = None,
) -> list[Alarm]:
    """The alarms to send now, updating ``memory`` (``{"open": {...},
    "version": ...}``, kept between polls and restarts).

    A new alarm, or one whose occurrence changed (another commit, another
    reason), fires once; an open alarm whose condition ended is sent once
    as ``resolved``, unless its subject is gone (a branch torn down).
    A new controller version than the one remembered fires
    ``controller-restarted``.
    """
    current = observe(status, now, waiting, fallback, quiet)
    opened: dict[str, Any] = _dict(memory.get("open"))
    out: list[Alarm] = []
    for key, alarm in current.items():
        known = _dict(opened.get(key))
        if known.get("fingerprint") == alarm.fingerprint:
            continue
        out.append(alarm)
        opened[key] = {
            "event": alarm.event,
            "subject": alarm.subject,
            "reason": alarm.reason,
            "fingerprint": alarm.fingerprint,
            "since": alarm.since,
            "next": alarm.next,
        }
    present = _subjects(status)
    for key in sorted(set(opened) - set(current)):
        known = _dict(opened.pop(key))
        event, subject = str(known.get("event")), str(known.get("subject"))
        kind = "nix:" if event.startswith("nix-") else "env:"
        if event.startswith(("env-", "nix-")) and f"{kind}{subject}" not in present:
            continue  # the subject is gone: nothing recovered
        out.append(
            Alarm(
                event, subject, str(known.get("reason")), "piceli gitops status",
                state="resolved",
            )
        )  # fmt: skip
    memory["open"] = opened
    version = _dict(status.get("controller")).get("version")
    if isinstance(version, str) and version:
        before = memory.get("version")
        if isinstance(before, str) and before and before != version:
            out.append(
                Alarm(
                    "controller-restarted", "controller", "controller-upgraded",
                    "piceli gitops status", fingerprint=version,
                    detail=f"the controller runs piceli {version} (was {before})",
                )
            )  # fmt: skip
        memory["version"] = version
    return out


# ---------------------------------------------------------------- sending


def target_id(target: Any) -> str:
    """Names a target in the controller's state (0.132.0): the same
    destination has the same id whatever its filters. A digest, never a URL."""
    skip = {"when", "timeout", "only", "events"}
    fields = {k: v for k, v in target.to_dict().items() if k not in skip}
    digest = hashlib.sha256(json.dumps(fields, sort_keys=True).encode())
    return f"{target.kind}:{digest.hexdigest()[:16]}"


def _once(targets: Sequence[Any], ok: bool) -> list[Any]:
    """One target per destination: two entries with different filters for the
    same one send one message. ``when="failure"`` entries give way."""
    found: dict[str, Any] = {}
    for item in targets:
        if item.wanted({"ok": ok}):
            found.setdefault(target_id(item), item)
    return list(found.values())


@dataclass
class AlarmSender:
    """Sends a poll's alarms to the targets the controller sends itself
    (ntfy, webhooks, Slack); ``Notify.desktop()`` is left to ``piceli gitops
    alarms --follow``. Never raises: a failed send is logged and remembered."""

    alarms: Alarms
    log: Callable[[str], None] = lambda _m: None

    @property
    def targets(self) -> list[Any]:
        return list(self.alarms.sent)

    def _route(
        self,
        alarm: Alarm,
        before: Mapping[str, Any],
        opened: dict[str, Any] | None,
    ) -> list[Any]:
        """The targets of one alarm; remembers them in ``opened`` (its entry
        of the open alarms) for its ``resolved`` message.

        :param before: The entry this alarm had until this poll. An entry
            without ``targets`` went to every target.
        """
        everyone = bool(before) and "targets" not in before
        if alarm.state == "resolved":
            if everyone:
                return self.targets
            got = set(before.get("targets") or ())
            return _once([i for i in self.targets if target_id(i) in got], alarm.ok)
        if not self.alarms.filtered and "targets" not in before:
            return self.targets
        chosen = [
            item
            for item in self.targets
            if item.gets(alarm.event, alarm.environment)
        ]  # fmt: skip
        if opened is not None and not everyone:
            opened["targets"] = sorted(
                {*(before.get("targets") or ()), *map(target_id, chosen)}
            )
        return _once(chosen, alarm.ok)

    def run(
        self,
        memory: dict[str, Any],
        status: Mapping[str, Any],
        now: float,
        at: str,
    ) -> list[Alarm]:
        """Find and send this poll's alarms; returns them."""
        from piceli.train.notify import deliver_all

        before = _dict(memory.get("open"))
        found = changes(
            memory, status, now, float(self.alarms.waiting_seconds),
            self.alarms.fallback, float(self.alarms.quiet_seconds),
        )  # fmt: skip
        composition = _dict(status.get("controller")).get("composition")
        failures = list(memory.get("failures") or ())
        for alarm in found:
            self.log(f"alarm {alarm.key} {alarm.state} ({alarm.reason})")
            targets = self._route(
                alarm, _dict(before.get(alarm.key)), memory["open"].get(alarm.key)
            )
            if (
                self.targets
                and alarm.state == "firing"
                and not any(
                    i.gets(alarm.event, alarm.environment) for i in self.targets
                )
            ):
                # Declarations are checked (unreached), but the environments
                # can change after the controller was installed: never silent.
                self.log(f"warning: alarm {alarm.key} has no target [{FAILED_CODE}]")
                failures.append(
                    {
                        "target": "any target",
                        "alarm": alarm.key,
                        "state": alarm.state,
                        "reason": FAILED_CODE,
                        "why": "no-target",
                        "at": at,
                    }
                )
            outcomes = deliver_all(
                targets,
                alarm.payload(composition, at),
                self.log,
                message=(alarm.title, alarm.text),
                code=FAILED_CODE,
            )
            for outcome in outcomes:
                if outcome.get("state") == "failed":
                    failures.append(
                        {
                            "target": targets[outcome["notify"]].label(),
                            "alarm": alarm.key,
                            "state": alarm.state,
                            "reason": FAILED_CODE,
                            "why": outcome.get("why"),
                            "at": at,
                        }
                    )
                elif outcome.get("state") == "sent":
                    memory["sent"] = int(memory.get("sent") or 0) + 1
                    memory["last_sent_at"] = at
        memory["failures"] = failures[-MAX_FAILURES:]
        return found

    def test(
        self, composition: str | None, at: str, target: int | None = None
    ) -> list[dict[str, Any]]:
        """Send one test message to each target, whatever its filters
        (0.132.0); one result per target (``sent``, ``failed`` with ``why``,
        ``skipped`` for the desktop). It opens no alarm.

        :param target: Only this one, counted from 1 as declared.
        :raises GitOpsError: ``gitops-request-invalid``, no such target."""
        from piceli.gitops import GitOpsError
        from piceli.train.notify import failure_reason

        declared = list(self.alarms.targets)
        if target is not None and (
            isinstance(target, bool)
            or not isinstance(target, int)
            or not 1 <= target <= len(declared)
        ):
            raise GitOpsError(
                "gitops-request-invalid",
                f"no such alarm target: the controller has {len(declared)}",
            )
        payload = _test_payload(composition, at)
        results: list[dict[str, Any]] = []
        for number, item in enumerate(declared, start=1):
            if target is not None and number != target:
                continue
            result: dict[str, Any] = {
                "target": number,
                "kind": item.kind,
                "label": item.label(),
            }
            if item not in self.targets:
                results.append({**result, "state": "skipped", "why": "desktop"})
                continue
            try:
                state = item.send_message(payload, payload["title"], payload["message"])
                result["state"] = state
            except Exception as error:  # one target never hides the others
                result.update(state="failed", why=failure_reason(error))
            self.log(f"alarm test: {item.label()} {result['state']}")
            results.append(result)
        return results


def _test_payload(composition: str | None, at: str) -> dict[str, Any]:
    """The test message (``piceli.alarm.v1`` with the event and state
    ``test``, 0.132.0): clearly marked, and never an alarm."""
    where = f" of {composition}" if composition else ""
    body = Alarm(
        "test", "alarms", "test", "nothing to do", state="test"
    ).payload(composition, at)  # fmt: skip
    return {
        **body,
        "ok": True,
        "title": "piceli: TEST message",
        "message": f"TEST: the piceli controller{where} can reach this alarm "
        "target. Nothing is wrong and there is nothing to do.",
    }


def status_view(alarms: Alarms, memory: Mapping[str, Any]) -> dict[str, Any]:
    """``controller.alarms`` of the status: the targets (labels), the
    waiting limit, the open alarms, how many were sent and the failed sends."""
    desktop = [item for item in alarms.targets if item not in alarms.sent]
    return {
        "targets": [item.label() for item in alarms.targets],
        "waiting_after_seconds": alarms.waiting_seconds,
        "fallback_after": alarms.fallback_after,  # 0.75.0
        "fallback_for_seconds": alarms.fallback[1],
        "quiet_after_seconds": alarms.quiet_seconds,  # 0.150.0
        "open": [
            {
                "alarm": key,
                "event": entry.get("event"),
                "subject": entry.get("subject"),
                "reason": entry.get("reason"),
                "since": entry.get("since"),
            }
            for key, entry in sorted(_dict(memory.get("open")).items())
        ],
        "sent": int(memory.get("sent") or 0),
        "last_sent_at": memory.get("last_sent_at"),
        "failures": list(memory.get("failures") or ()),
        # 0.132.0: the last answers to `piceli gitops alarms test`. Always
        # there: its absence tells the command that this controller is older.
        "tests": list(memory.get("tests") or ()),
        # 0.132.0, only with filters on a desktop target: what `gitops alarms
        # --follow` raises.
        **(
            {
                "desktop": [
                    {
                        "only": None if item.only is None else list(item.only),
                        "events": None if item.events is None else list(item.events),
                    }
                    for item in desktop
                ]
            }
            if any(item.filtered for item in desktop)
            else {}
        ),
    }


def desktop_wants(view: Mapping[str, Any], alarm: Alarm) -> bool:
    """Whether ``--follow`` raises ``alarm`` on the desktop (0.132.0):
    ``view`` is ``controller.alarms`` of the status."""
    from piceli.train.notify import takes

    declared = view.get("desktop")
    if not isinstance(declared, list):
        return True
    return any(
        takes(item.get("only"), item.get("events"), alarm.event, alarm.environment)
        for item in declared
        if isinstance(item, Mapping)
    )
