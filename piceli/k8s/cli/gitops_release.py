"""A release as one run of the controller, on the command line (0.133.0).

- ``piceli gitops release plan NAME [--commit C]``: what a run of the
  ``Release`` would publish, phase by phase, and one hash; changes nothing;
- ``piceli gitops release start NAME [--commit C] --approve HASH``: hands the
  run to the controller and returns; everything after goes on without you;
- ``piceli gitops release status NAME``, ``wait NAME``: the phase it is in,
  how long each took and what it waits for;
- ``piceli gitops release resume NAME [--approve HASH]``: goes on at the
  phase that failed; an approval only when what is left changed.

The controller plans (:mod:`piceli.gitops.release_runs`): these commands read
its published status, and ``start`` and ``resume`` write to the request inbox
``gitops approve`` writes to, so they need the same rights. Importing this
module is side-effect free.
"""

from __future__ import annotations

import shlex
from collections.abc import Mapping
from pathlib import Path
from typing import Annotated, Any

import typer

from piceli.cli_contract import EXIT_APPROVAL, emit_json, reject, say
from piceli.k8s.cli.gitops import (
    ContextOption,
    JsonOption,
    KubeconfigOption,
    NamespaceOption,
    StateDirOption,
    TransportOption,
    _channel,
    _guard,
    _requester,
    app,
)

SCHEMA = "piceli.gitops-release.v1"

release_app = typer.Typer(
    help="A Release's hosts published in order, as one run of the controller.",
    no_args_is_help=True,
)
app.add_typer(release_app, name="release")

NameArgument = Annotated[str, typer.Argument(help="The Release of the composition")]
CommitOption = Annotated[
    str | None,
    typer.Option(
        "--commit",
        help="The release candidate's commit, or its start (default: the newest "
        "candidate that is ready)",
    ),
]


def _document(channel: Any) -> dict[str, Any]:
    with _guard():
        return dict(channel.read_status() or {})


def _release(document: Mapping[str, Any], name: str) -> dict[str, Any]:
    """``release_runs.NAME`` of the status; refused when this controller runs
    no releases or its composition declares no such one."""
    from piceli.gitops.release_runs import SINCE, STEPS_SINCE, UNKNOWN, UNSUPPORTED

    controller = document.get("controller") or {}
    version = str(controller.get("version") or "unknown")
    # 0.135.0: it goes on with the last composition it could read.
    unread = (controller.get("composition_repo") or {}).get("failed")
    found = (document.get("release_runs") or {}).get(name)
    if isinstance(found, dict):
        if unread:
            say(
                f"note: the controller (piceli {version}) cannot read its composition "
                f"at {str(unread)[:12]}; this is the Release as it was before"
            )
        return found
    if unread and _older(version, STEPS_SINCE) and not _older(version, SINCE):
        reject(
            UNSUPPORTED,
            f"the controller runs piceli {version} and cannot read its "
            f"composition; a Release with Step(...) or Publish(check=) needs "
            f"{STEPS_SINCE}: upgrade it with piceli gitops enable",
            version=version,
        )
    if not document:
        reject("gitops-not-installed", "the controller has published no status yet")
    if "release_runs" not in document and _older(version, SINCE):
        reject(
            UNSUPPORTED,
            f"the controller runs piceli {version}; release runs need {SINCE}: "
            "upgrade it with piceli gitops enable",
            version=version,
        )
    known = sorted(document.get("release_runs") or ())
    reject(
        UNKNOWN,
        f"the controller's composition declares no Release {name!r}"
        + (f" (it has {', '.join(known)})" if known else ""),
    )


def _older(version: str, than: str) -> bool:
    def parts(text: str) -> tuple[int, ...]:
        return tuple(int(item) for item in text.split(".")[:3])

    try:
        return parts(version) < parts(than)
    except ValueError:
        return False


def _pick(found: Mapping[str, Any], name: str, commit: str | None) -> dict[str, Any]:
    """The candidate to release: ``commit``'s, else the newest ready one."""
    from piceli.gitops.release_runs import NOT_READY

    plans = list(found.get("plans") or ())
    if commit is not None:
        plans = [item for item in plans if str(item["commit"]).startswith(commit)]
        if len(plans) != 1 or len(commit) < 7:
            reject(NOT_READY, f"no candidate {commit} with prebuilt releases")
    chosen = next((item for item in plans if item["state"] == "ready"), None)
    if chosen is None:
        first = plans[0] if plans else {}
        reject(
            NOT_READY,
            f"release {name}: "
            + str(first.get("detail") or "no candidate has prebuilt its hosts yet"),
        )
    return dict(chosen)


def _say_plan(plan: Mapping[str, Any]) -> None:
    from piceli.gitops.release_runs import describe_back, describe_step

    say(f"release {plan['release']} of candidate {str(plan['candidate'])[:12]}:")
    for phase in plan["phases"]:
        if phase["kind"] == "step":  # 0.135.0
            first, *more = describe_step(phase)
            say(f"  {phase['index']}. step {first}")
            for line in more:
                say(f"     {line}")
            continue
        ref = phase.get("tag") or phase.get("branch")
        say(f"  {phase['index']}. publish {phase['host']} {ref}@{phase['commit'][:12]}")
        say(f"     system {phase['store_path']}")
        say(
            f"     then wait for the host (at most {phase['time_limit']})"
            + (
                f"; it asks for a second signature (at most {phase['signature_limit']})"
                if phase.get("second_key")
                else ""
            )
        )
        if phase.get("check"):  # 0.135.0
            first, *more = describe_step(phase["check"])
            say(f"     then check {first}")
            for line in [*more, describe_back(phase)]:
                say(f"       {line}")


def _reach(
    kubeconfig: Path | None, context: str | None, namespace: str,
    state_dir: Path | None, transport: str,
) -> list[str]:  # fmt: skip
    """The options that reach the same controller again."""
    words: list[str] = []
    for option, value in (
        ("--state-dir", state_dir),
        ("--kubeconfig", kubeconfig),
        ("--context", context),
        ("--namespace", None if namespace == "piceli-system" else namespace),
        ("--transport", None if transport == "https" else transport),
    ):
        words += [option, str(value)] if value is not None else []
    return words


@release_app.command("plan")
def plan(
    name: NameArgument,
    commit: CommitOption = None,
    kubeconfig: KubeconfigOption = None,
    context: ContextOption = None,
    namespace: NamespaceOption = "piceli-system",
    state_dir: StateDirOption = None,
    transport: TransportOption = "https",
    as_json: JsonOption = False,
) -> None:
    """What a run of NAME would publish, and the hash to approve. Changes nothing."""
    with _channel(state_dir, kubeconfig, context, namespace, transport) as channel:
        found = _release(_document(channel), name)
    chosen = _pick(found, name, commit)
    reach = _reach(kubeconfig, context, namespace, state_dir, transport)
    command = _start_command(name, chosen, reach)
    _say_plan(chosen["plan"])
    say(f"plan hash: {chosen['hash']}")
    say(f"start it with:\n  {command}")
    if as_json:
        emit_json(
            {
                "schema": SCHEMA,
                "state": "planned",
                "release": name,
                "commit": chosen["commit"],
                "hash": chosen["hash"],
                "plan": chosen["plan"],
                "approve_command": command,
            }
        )


def _start_command(name: str, chosen: Mapping[str, Any], reach: list[str]) -> str:
    return shlex.join(
        ["piceli", "gitops", "release", "start", name, "--commit", chosen["commit"],
         "--approve", chosen["hash"], *reach]
    )  # fmt: skip


def _send(channel: Any, action: str, name: str, **fields: Any) -> str:
    from piceli.gitops.state import release_run_request

    with _guard():
        key, body = release_run_request(action, name, **fields)
        channel.add_request(key, body)
    return key


@release_app.command("start")
def start(
    name: NameArgument,
    commit: CommitOption = None,
    approve: Annotated[
        str | None,
        typer.Option("--approve", help="The plan hash `gitops release plan` shows"),
    ] = None,
    by: Annotated[
        str | None, typer.Option("--by", help="Who approves (default: your user name)")
    ] = None,
    kubeconfig: KubeconfigOption = None,
    context: ContextOption = None,
    namespace: NamespaceOption = "piceli-system",
    state_dir: StateDirOption = None,
    transport: TransportOption = "https",
) -> None:
    """Hand the run to the controller and return; it goes on without you."""
    from piceli.gitops.release_runs import PLAN_CHANGED, RUNNING, active, run_id

    reach = _reach(kubeconfig, context, namespace, state_dir, transport)
    with _channel(state_dir, kubeconfig, context, namespace, transport) as channel:
        found = _release(_document(channel), name)
        if active(found.get("run")):
            reject(RUNNING, f"run {found['run']['id']} of {name} is still going")
        chosen = _pick(found, name, commit)
        if approve is None:
            _say_plan(chosen["plan"])
            command = _start_command(name, chosen, reach)
            say(f"approve and start it with:\n  {command}")
            emit_json({"state": "approval-required", "release": name,
                       "commit": chosen["commit"], "hash": chosen["hash"],
                       "approve_command": command})  # fmt: skip
            raise typer.Exit(EXIT_APPROVAL)
        if approve != chosen["hash"]:
            reject(
                PLAN_CHANGED,
                "that is not the hash of this plan (any more): review it with "
                f"piceli gitops release plan {name}",
            )
        key = _send(channel, "start", name, commit=chosen["commit"], approve=approve,
                    by=_requester(by))  # fmt: skip
    run = run_id(name, key)
    follow = shlex.join(
        ["piceli", "gitops", "release", "wait", name, "--run", run, *reach]
    )
    say(f"run {run} handed to the controller; follow it with:\n  {follow}")
    emit_json({"state": "requested", "request": key, "release": name, "run": run,
               "commit": chosen["commit"], "hash": approve,
               "wait_command": follow})  # fmt: skip


@release_app.command("resume")
def resume(
    name: NameArgument,
    approve: Annotated[
        str | None,
        typer.Option(
            "--approve",
            help="The hash of what is left, when it changed since it was approved",
        ),
    ] = None,
    by: Annotated[
        str | None, typer.Option("--by", help="Who approves (default: your user name)")
    ] = None,
    kubeconfig: KubeconfigOption = None,
    context: ContextOption = None,
    namespace: NamespaceOption = "piceli-system",
    state_dir: StateDirOption = None,
    transport: TransportOption = "https",
) -> None:
    """Go on at the phase that failed; finished phases are not run again."""
    from piceli.gitops.release_runs import (
        NOT_RESUMABLE,
        PLAN_CHANGED,
        RUNNING,
        active,
    )

    reach = _reach(kubeconfig, context, namespace, state_dir, transport)
    with _channel(state_dir, kubeconfig, context, namespace, transport) as channel:
        found = _release(_document(channel), name)
        run = found.get("run") or {}
        if active(run):
            reject(RUNNING, f"run {run['id']} of {name} is still going")
        left = run.get("resume")
        if not left:
            reject(NOT_RESUMABLE, f"release {name} has no run to resume")
        if not left["possible"]:
            reject(str(left["reason"]), str(left["detail"]), run=run["id"])
        if left["approval_required"] and approve is None:
            command = shlex.join(
                ["piceli", "gitops", "release", "resume", name, "--approve",
                 left["hash"], *reach]
            )  # fmt: skip
            say("what is left changed since it was approved:")
            _say_plan(left["plan"])
            say(f"approve it and go on with:\n  {command}")
            emit_json({"state": "approval-required", "release": name,
                       "run": run["id"], "hash": left["hash"], "plan": left["plan"],
                       "approve_command": command})  # fmt: skip
            raise typer.Exit(EXIT_APPROVAL)
        if approve is not None and approve != left["hash"]:
            reject(PLAN_CHANGED, "that is not the hash of what is left (any more)")
        key = _send(channel, "resume", name, approve=approve, by=_requester(by))
    say(f"run {run['id']} goes on with the controller's next poll")
    emit_json({"state": "requested", "request": key, "release": name,
               "run": run["id"], "hash": left["hash"]})  # fmt: skip


@release_app.command("status")
def status(
    name: NameArgument,
    kubeconfig: KubeconfigOption = None,
    context: ContextOption = None,
    namespace: NamespaceOption = "piceli-system",
    state_dir: StateDirOption = None,
    transport: TransportOption = "https",
    as_json: JsonOption = False,
) -> None:
    """The run of NAME: its phase, how long each took, what it waits for."""
    from piceli.gitops.release_runs import describe

    with _channel(state_dir, kubeconfig, context, namespace, transport) as channel:
        found = _release(_document(channel), name)
    run = found.get("run")
    if run:
        for line in describe(run):
            say(line)
        if (run.get("resume") or {}).get("approval_required"):
            say("what is left changed: resuming it needs a new approval")
    else:
        say(f"release {name}: no run yet (piceli gitops release plan {name})")
    if found.get("requested"):
        say(f"a {found['requested']['kind']} request waits for the controller")
    if as_json:
        emit_json({"schema": SCHEMA, "release": name, "run": run,
                   "requested": found.get("requested")})  # fmt: skip


@release_app.command("wait")
def wait(
    name: NameArgument,
    run: Annotated[
        str | None,
        typer.Option(
            "--run", help="The run `start` printed (default: the current one)"
        ),
    ] = None,
    timeout: Annotated[
        int,
        typer.Option(
            "--timeout",
            help="Give up after this many seconds (0: no limit). The run goes on",
            min=0,
        ),
    ] = 0,
    stall: Annotated[
        int,
        typer.Option(
            "--stall",
            help="Give up when the controller reports nothing for this many "
            "seconds (0: off)",
            min=0,
        ),
    ] = 600,
    interval: Annotated[
        float,
        typer.Option("--interval", help="Seconds between two status reads", min=1),
    ] = 10.0,
    kubeconfig: KubeconfigOption = None,
    context: ContextOption = None,
    namespace: NamespaceOption = "piceli-system",
    state_dir: StateDirOption = None,
    transport: TransportOption = "https",
    as_json: JsonOption = False,
) -> None:
    """Follow the run of NAME to its end. Stopping this stops nothing."""
    import time

    from piceli.gitops.release_runs import UNKNOWN, describe
    from piceli.gitops.state import ClusterUnreachable
    from piceli.gitops.wait import Stall
    from piceli.k8s.cli.gitops import _TRANSIENT

    unreadable: tuple[type[BaseException], ...] = (ClusterUnreachable, *_TRANSIENT)
    started = answered = time.monotonic()
    silent = Stall(stall)
    said: list[str] = []
    gone = 0
    seen: dict[str, Any] | None = None
    state, reason = "timed-out", None
    with _channel(state_dir, kubeconfig, context, namespace, transport) as channel:
        while True:
            document: dict[str, Any] | None = None
            try:
                queued = _queued(channel, name)
                read = dict(channel.read_status() or {})
                found = _release(read, name)
                seen = _find(channel, found, name, run)
                document = read
            except unreadable as error:
                say(f"status read failed ({type(error).__name__}); retrying")
            if document is None:
                if stall and time.monotonic() - answered >= stall:
                    state, reason = "stalled", "api-unreachable"
                    break
            else:
                answered = time.monotonic()
                rejection = _rejected(document, name, run)
                if rejection is not None:
                    reject(str(rejection["reason"]), str(rejection.get("message")))
                if seen is not None:
                    lines = describe(seen)
                    for line in lines:
                        if line not in said:
                            say(line)
                    said = lines
                served = not queued and not found.get("requested")
                if seen is None and served and run is None:
                    reject(UNKNOWN, f"release {name} has no run")
                if seen is None and served and (gone := gone + 1) > 2:
                    reject(UNKNOWN, f"the controller knows no run {run} of {name}")
                if seen is not None and served and _ended(seen):
                    state = "needs-approval" if seen["state"] == "waiting" else str(
                        seen["state"]
                    )  # fmt: skip
                    reason = seen.get("reason")
                    break
                stalled = silent.observe(document, f"release:{name}", time.monotonic())
                if stalled and stalled["cause"] == "controller-not-live":
                    state, reason = "stalled", stalled["cause"]
                    break
            waited = time.monotonic() - started
            if timeout and waited >= timeout:
                break
            time.sleep(
                min(interval, max(0.0, timeout - waited)) if timeout else interval
            )
    say(f"release {name}: {state}" + (f" ({reason})" if reason else ""))
    if as_json:
        emit_json({"schema": SCHEMA, "release": name, "state": state,
                   "reason": reason, "run": seen,
                   "waited_seconds": round(time.monotonic() - started, 1)})  # fmt: skip
    if state == "needs-approval":
        raise typer.Exit(EXIT_APPROVAL)
    if state != "done":
        raise typer.Exit(1)


def _ended(run: Mapping[str, Any]) -> bool:
    from piceli.gitops.release_runs import active

    return not active(run)


def _queued(channel: Any, name: str) -> bool:
    """Whether a start or resume of ``name`` waits in the inbox."""
    from piceli.gitops import GitOpsError
    from piceli.gitops.state import ClusterUnreachable

    try:
        pending = channel.requests()
    except ClusterUnreachable:
        raise
    except GitOpsError:  # no right to read the requests
        return False
    return any(
        isinstance(body, Mapping)
        and body.get("kind") in ("release-start", "release-resume")
        and body.get("name") == name
        for body in pending.values()
    )


def _rejected(
    document: Mapping[str, Any], name: str, run: str | None
) -> Mapping[str, Any] | None:
    """The controller's refusal of the start of ``run``, if it refused it."""
    from piceli.gitops.release_runs import run_id

    for item in document.get("rejected_requests") or ():
        key = str(item.get("request"))
        if run and key.startswith("release-start.") and run_id(name, key) == run:
            return dict(item)
    return None


def _find(
    channel: Any, found: Mapping[str, Any], name: str, run: str | None
) -> dict[str, Any] | None:
    """The run to follow: the current one, or ``run``, also when a newer one
    took its place. ``None``: the controller has not started it yet."""
    current = found.get("run")
    if run is None or (current and current.get("id") == run):
        return dict(current) if current else None
    past = (channel.read_history() or {}).get("release_runs") or {}
    for item in (past.get(name) or {}).get("runs") or ():
        if item.get("id") == run:
            return dict(item)
    return None
