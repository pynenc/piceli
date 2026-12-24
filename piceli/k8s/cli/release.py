"""``piceli release``: plan, apply, rollback, resume, stop and status from a spec.

``--spec`` names the release either way ``piceli status``/``access`` name a
target: a ``release.toml`` path, or ``MODULE:ATTR`` (``path/to/file.py:ATTR``)
naming a :class:`~piceli.pipeline.Pipeline`. For a pipeline the commands
operate on the release ``piceli deploy`` manages, with the same state
directory, release name, target and composition
(:mod:`piceli.pipeline.operate`); nothing is built.

JSON goes to stdout; a short human summary goes to stderr. Exit codes:
``0`` success, ``1`` the execution did not become ready
(``{"state": "failed", "reason": "<code>", …}``), ``2`` rejected
(``{"state": "rejected", "reason": "<code>", "message": …}``; invalid spec,
identity mismatch, unknown plan), ``3`` approval required. Every ``reason`` is
a registered error code (``piceli explain <code>``).
"""

from __future__ import annotations

import json
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Annotated, Any, NoReturn

import typer

from piceli.bounds import printable

app = typer.Typer(
    rich_markup_mode=None,
    help=(
        "Plan, apply and roll back releases described by a release.toml spec "
        "or deployed by a pipeline (--spec MODULE:ATTR)."
    ),
    no_args_is_help=True,
)

SpecOption = Annotated[
    str,
    typer.Option(
        "--spec",
        help=(
            "path/to/release.toml, or MODULE:ATTR (path/to/file.py:ATTR) naming "
            "a piceli Pipeline: the release `piceli deploy` manages"
        ),
        show_default=False,
    ),
]
ApproveOption = Annotated[
    str | None,
    typer.Option(
        "--approve",
        help="Plan hash to execute (from a previous `plan`/`rollback` output)",
    ),
]
AutoApproveOption = Annotated[
    bool,
    typer.Option("--auto-approve", help="Plan and execute without confirmation (CI)"),
]
RotateOption = Annotated[
    list[str] | None,
    typer.Option(
        "--rotate",
        help="Regenerate this secret generator's values in the new release (repeatable)",
    ),
]
AdoptOption = Annotated[
    list[str] | None,
    typer.Option(
        "--adopt",
        help=(
            "Authorize adopting this existing object, as Kind/name or "
            "apiVersion/Kind/name (repeatable; adds to [release] adopt)"
        ),
    ),
]
ReplaceOption = Annotated[
    list[str] | None,
    typer.Option(
        "--replace",
        help=(
            "Authorize deleting this existing unmanaged object (or a managed "
            "Job or StatefulSet whose immutable fields change) and creating it "
            "from the release, after writing a restorable backup (repeatable; "
            "adds to [release] replace; never retained objects)"
        ),
    ),
]
AdoptAllOption = Annotated[
    bool,
    typer.Option(
        "--adopt-all-desired",
        help=(
            "Authorize adopting every existing unmanaged object the composition "
            "declares (each is listed in the plan and bound to its hash)"
        ),
    ),
]
ApproveIfPolicyOption = Annotated[
    bool,
    typer.Option(
        "--approve-if-policy",
        help=(
            "Plan and execute only when every action is inside the spec's "
            "[release] auto_approve policy (declared by the owner); otherwise "
            "print the plan hash to approve and exit 3"
        ),
    ),
]
SkipChecksOption = Annotated[
    bool,
    typer.Option(
        "--skip-checks",
        help=(
            "Do not run the spec's [[checks]] after readiness (emergencies only; "
            "recorded in the release history)"
        ),
    ),
]
EnvOption = Annotated[
    str | None,
    typer.Option(
        "--env",
        help=(
            "Environment of a pipeline (--spec MODULE:ATTR): its app overrides, "
            "target and state (required when the pipeline has one target per "
            "environment)"
        ),
        show_default=False,
    ),
]
ReleaseOption = Annotated[
    str | None,
    typer.Option("--release", help="Release name (default: the latest execution)"),
]

EXIT_NOT_READY = 1
EXIT_REFUSED = 2
EXIT_APPROVAL = 3


OtlpOption = Annotated[
    str | None,
    typer.Option(
        "--otlp-endpoint",
        help="Send this run's events (a trace and a result log record) to an "
        "OTLP/HTTP endpoint; the standard OTEL_EXPORTER_OTLP_* variables also "
        "enable it. Never fails the command",
    ),
]


def _emit(value: dict[str, Any]) -> None:
    typer.echo(json.dumps(value, sort_keys=True, indent=2))


def _say(message: str) -> None:
    # Names and fields come from an input or a cluster: never let them rewrite
    # the lines of a plan.
    typer.echo("\n".join(map(printable, message.split("\n"))), err=True)


def is_pipeline_target(spec: str) -> bool:
    """``MODULE:ATTR`` names a pipeline; anything else is a release.toml path."""
    return not spec.endswith(".toml") and ":" in spec


@contextmanager
def _runner(
    spec: str,
    *,
    current: bool = False,
    write: bool = False,
    env: str | None = None,
) -> Iterator[Any]:
    """A runner whose state is open for the command.

    ``write``: the command changes state or the cluster. For a pipeline it
    holds the pipeline's run lock, so it never races a ``piceli deploy`` of
    the same state (``pipeline-locked``). With shared state (``state =
    "cluster"``) the working copy is refreshed from the cluster first; a
    writing command holds the release lock and writes the state back at every
    apply step and when it ends. Local ``release.toml`` state is used as is.
    """
    from piceli.k8s.release_runner import ReleaseRunner
    from piceli.k8s.release_spec import ReleaseSpec, ReleaseSpecError
    from piceli.state import session
    from piceli.state.scopes import pipeline_scope, release_scope

    pipeline = None
    loaded: Any = None
    if is_pipeline_target(spec):
        from piceli.k8s.cli.deploy_pipeline import load_pipeline

        pipeline = load_pipeline(spec, env)
        scope = pipeline_scope(pipeline)
    else:
        if env is not None:
            raise ReleaseSpecError(
                "--env selects an environment of a pipeline (--spec MODULE:ATTR); "
                "a release.toml describes one release",
                code="environment-unsupported",
            )
        path = Path(spec).expanduser()
        if not path.is_file():
            raise ReleaseSpecError(f"release spec not found: {spec}")
        from piceli.k8s.manifest_spec import is_apply_file, read_apply_file

        loaded = (
            read_apply_file(path)
            if is_apply_file(path)
            else ReleaseSpec.from_toml(path)
        )
        scope = release_scope(loaded)
    local = scope.settings.backend == "local"
    if local and (pipeline is None or not write):
        if pipeline is not None:
            from piceli.pipeline.operate import operations_spec

            loaded = operations_spec(pipeline, current=current)
        yield ReleaseRunner(loaded, progress=_progress)
        return
    with session(scope, write=write, say=_say) as held:
        if pipeline is not None:
            from piceli.pipeline.operate import operations_spec

            loaded = operations_spec(pipeline, current=current)

        def progress(text: str) -> None:
            _progress(text)
            held.checkpoint()

        runner = ReleaseRunner(loaded, progress=progress)
        runner.checkpoint = lambda: held.checkpoint(force=True)
        yield runner


def _locked_runner(spec: str, *, current: bool, env: str | None = None) -> Any:
    """A runner for a command that changes the cluster (see :func:`_runner`)."""
    return _runner(spec, current=current, write=True, env=env)


def _progress(text: str) -> None:
    _say(f"  {text}")


def _refusals() -> tuple[type[BaseException], ...]:
    from piceli.k8s.ops.kubernetes_provider import ProviderError

    return (ValueError, OSError, ProviderError)


def _refuse(error: BaseException) -> NoReturn:
    """Print ``{"state": "rejected", "reason": <code>, …}`` and exit 2.

    ``code`` repeats ``reason`` for one release (0.3.0 printed ``code`` next to
    a free-text ``reason``); ``details`` (such as ``blocking``) are kept.
    """
    from piceli.cli_contract import error_code, reject

    default = (
        "release-state-unavailable" if isinstance(error, OSError) else "release-refused"
    )
    reason = error_code(error, default)
    details = dict(getattr(error, "details", None) or {})
    hints = [
        f"blocking {item['kind']}/{item['name']}: {item['message']}"
        + (f" -> {' or '.join(item['suggest'])}" if item["suggest"] else "")
        for item in details.get("blocking", ())
    ]
    reject(
        reason,
        str(error) or type(error).__name__,
        hints=hints,
        **details,
        code=reason,
    )


#: Field changes printed per object in the human plan summary.
MAX_CHANGE_LINES = 12


def _say_changes(diff: dict[str, Any] | None, limit: int | None) -> None:
    from piceli.k8s.ops.field_diff import describe_change

    if diff is None:
        return
    changes = diff["changes"]
    shown = changes if limit is None else changes[:limit]
    for change in shown:
        _say(f"            {describe_change(change, indent=' ' * 12)}")
    if len(changes) > len(shown):
        _say(
            f"            ... {len(changes) - len(shown)} more "
            "(`piceli release diff` prints them all)"
        )
    if diff["not_compared"]:
        _say(
            "            secret-bound values not shown: "
            + ", ".join(map(printable, diff["not_compared"]))
        )


def _diff_index(report: dict[str, Any]) -> dict[tuple[str, str], dict[str, Any]]:
    return {
        (item["resource"]["kind"], item["resource"]["name"]): item
        for item in report.get("diffs", ())
    }


def _object_key(resource: dict[str, Any]) -> tuple[str, str, str]:
    return resource["api_version"], resource["kind"], resource["name"]


def _describe_plan(
    result: Any,
    spec: str,
    command: str,
    env: str | None = None,
    *,
    approve_with: str | None = None,
) -> None:
    """The plan for people; ``approve_with`` replaces the printed command."""
    counts = ", ".join(f"{n} {op}" for op, n in result.counts.items()) or "no actions"
    _say(f"release {result.release} ({result.mode}, {result.intent}): {counts}")
    report = result.to_dict()
    diffs = {_object_key(item["resource"]): item for item in report["diffs"]}
    for action, planned in zip(report["actions"], result.plan["actions"], strict=True):
        if action["operation"] != "no-op":
            _say(
                f"  {action['operation']:>7} {action['kind']}/{action['name']}"
                + _adoption_note(action.get("adoption"))
                + _write_note(action)
                + ("  [cluster-scoped]" if action.get("cluster_scoped") else "")
            )
            _say_changes(diffs.get(_object_key(planned["resource"])), MAX_CHANGE_LINES)
    for action in report["actions"]:
        # No-ops too: nothing of the object says that it is not waited for.
        if action.get("expected_not_ready"):
            _say(
                f"  {action['kind']}/{action['name']}: declared expected not ready "
                "(applied, not waited for, never a failure)"
            )
    for item in report.get("versioned_secrets", ()):
        if item["operation"] == "create":
            _say(f"  secret {item['secret']} → {item['name']} ({item['why']})")
        else:
            _say(f"  delete {item['name']} ({item['why']})")
    for name in report.get("kept_secrets", ()):
        _say(
            f"  secret {name}: keeps the values it has now (a rollback never "
            "changes them)"
        )
    for item in report["drift"]:
        resource = item["resource"]
        _say(
            f"  drift   {resource['kind']}/{resource['name']}: desired fields "
            f"also managed by {', '.join(map(printable, item['managers']))}"
        )
    for item in report.get("autoscaled", ()):
        if item["mode"] == "initial":
            continue
        resource = item["resource"]
        _say(
            f"  replicas {resource['kind']}/{resource['name']}: "
            + (
                "left to "
                if item["mode"] == "yielded"
                else "kept at the live value for "
            )
            + ", ".join(item["autoscalers"])
        )
    for entry in report["adopt_not_needed"]:
        _say(f"  adopt {entry}: not needed (absent or already managed)")
    for entry in report["authorized"].get("replace_not_needed", ()):
        _say(f"  replace {entry}: not needed (absent, or managed and unchanged)")
    adopted = {item["secret"]: item["from"] for item in result.secret_adoptions}
    for name, origin in result.secrets.items():
        if name in adopted:
            # Read back from the cluster: the state had no record of it.
            origin += (
                " from Secret " + ", ".join(adopted[name]) + " (kept, not rotated)"
            )
        _say(f"  secret {name}: {origin}")
    checks = report.get("checks") or {}
    if checks.get("names"):
        _say(
            f"  checks after readiness: {', '.join(checks['names'])}"
            + (
                "; on failure the previous ready release is re-applied automatically"
                if checks.get("rollback_on_failed_checks")
                else ""
            )
        )
    _say(f"plan hash: {result.plan_hash} (valid until {result.expires_at})")
    _say(
        "approve with: "
        + (
            approve_with
            or f"piceli release {command} --spec {spec}"
            + (f" --env {env}" if env else "")
        )
        + f" --approve {result.plan_hash}"
    )


def _adoption_note(adoption: dict[str, Any] | None) -> str:
    if not adoption:
        return ""
    owner = adoption.get("previous_owner") or "none"
    if adoption["mode"] == "takeover":
        moved = ", ".join(adoption["transferred_managers"]) or "none"
        return (
            f"  [takeover: transfers field managers: {moved}; fields they own "
            f"that the release does not declare will be REMOVED; previous owner: "
            f"{owner}]"
        )
    changes = adoption.get("metadata_changes")
    return (
        "  [metadata-only: owner annotation"
        + (f" and {', '.join(changes)}" if changes else " only")
        + f"; previous owner: {owner}]"
    )


def _write_note(action: dict[str, Any]) -> str:
    if action.get("metadata_only"):
        return (
            "  [retained, metadata-only: sets "
            + ", ".join(map(printable, action["metadata_only"]))
            + "; spec and data untouched]"
        )
    replace = action.get("replace")
    if replace:
        return (
            f"  [DELETES uid {replace['deletes_uid']} and recreates it from the "
            f"release; backup written first; dependents: "
            f"{'deleted' if replace['propagation'] == 'Background' else 'orphaned'}]"
        )
    removes = action.get("removes")
    if action.get("updates_secret"):
        return "  [writes new values into this Secret" + (
            "; removes " + ", ".join(map(printable, removes)) + "]" if removes else "]"
        )
    if removes:
        return (
            "  [removes fields an earlier release declared: "
            + ", ".join(map(printable, removes))
            + "]"
        )
    return ""


def _confirm(result: Any) -> bool:
    if not sys.stdin.isatty():
        return False
    answer = typer.prompt(
        "Type the first 12 characters of the plan hash to execute", default=""
    )
    return bool(answer) and len(answer) >= 12 and result.plan_hash.startswith(answer)


def _describe_checks(checks: dict[str, Any] | None, indent: str = "  ") -> None:
    if not checks:
        return
    if checks.get("skipped"):
        _say(f"{indent}checks skipped ({checks.get('flag')})")
        return
    for item in checks["results"]:
        _say(
            f"{indent}check {item['name']}: {'passed' if item['passed'] else 'FAILED'}"
            + (f" [{item['code']}]" if item.get("code") else "")
            + f" {item['detail']}"
        )


def _describe_rollback(rollback: dict[str, Any] | None) -> None:
    if not rollback:
        return
    if rollback["state"] == "rolled-back":
        _say(f"  rolled back automatically to {rollback['target']}: ready")
    else:
        _say(
            f"  automatic rollback {rollback['state']}"
            + (f" ({rollback['reason']})" if rollback.get("reason") else "")
            + (f": {rollback['detail']}" if rollback.get("detail") else "")
        )
    _describe_checks(rollback.get("checks"), "    ")


def describe_diagnosis(diagnosis: dict[str, Any] | None, reason: str) -> None:
    """``failed: 2 workloads not starting (<reason>)`` and one line per cause."""
    from piceli.k8s.ops.diagnosis import headline, human_lines

    title = headline(diagnosis)
    if title is None:
        return
    _say(f"failed: {title} ({reason})")
    for line in human_lines(diagnosis):
        _say(line)


def _describe_expected(execution: dict[str, Any]) -> None:
    """The workloads declared with ``expect_ready=False``, as last seen."""
    from piceli.k8s.ops.expect_ready import describe

    for item in execution.get("expected_not_ready", ()):
        _say(f"  {describe(item)}")


def _finish(outcome: dict[str, Any]) -> None:
    from piceli.errors import ERRORS

    execution = outcome["execution"]
    # A ready execution whose post-deploy checks failed is still a failure.
    state = outcome.get("release_state", execution["state"])
    failed = state != "ready" and outcome["intent"] != "stop"
    if failed:
        category = execution.get("failure_category")
        if state == "checks-failed":
            reason = "check-failed"
        else:
            reason = category if category in ERRORS else "execution-not-ready"
        _emit({**outcome, "state": "failed", "reason": reason})
    else:
        _emit({**outcome, "state": "succeeded"})
    for item in outcome.get("adopted", ()):
        if item["mode"] == "replace":
            _say(
                f"  replaced {item['kind']}/{item['name']} (deleted uid "
                f"{item['deleted_uid']}; backup: {item['backup']}; to restore the "
                f"previous object: kubectl delete {item['kind']}/{item['name']}, "
                f"then kubectl create -f {item['backup']})"
            )
            continue
        moved = item.get("completed_transfer")
        _say(
            f"  adopted {item['kind']}/{item['name']} ({item['mode']}"
            + (f"; transferred field managers: {', '.join(moved)}" if moved else "")
            + ")"
        )
    _describe_expected(execution)
    _describe_checks(outcome.get("checks"))
    if failed and outcome.get("diagnosis"):
        from piceli.k8s.ops.executor import precondition_text

        describe_diagnosis(outcome["diagnosis"], reason)
        if refused := precondition_text(outcome["diagnosis"].get("precondition")):
            _say(f"failed: {refused}")
    _say(
        f"{outcome['intent']} {outcome['release']}: {state}"
        + (
            f" ({execution['failure_category']})"
            if "failure_category" in execution
            else ""
        )
    )
    _describe_rollback(outcome.get("rollback"))
    if failed:
        raise typer.Exit(EXIT_NOT_READY)


def _timed_apply(
    events: Any,
    runner: Any,
    plan_hash: str,
    skip_checks: bool,
    **kwargs: Any,
) -> dict[str, Any]:
    """``runner.apply`` recording the apply stage's bounds for the events."""
    import time

    start = time.time_ns()
    try:
        outcome: dict[str, Any] = runner.apply(
            plan_hash, skip_checks=skip_checks, **kwargs
        )
    except BaseException:
        if events is not None:
            events.add_stage("apply", "failed", start, time.time_ns())
        raise
    if events is not None:
        ok = (outcome.get("execution") or {}).get("state") == "ready"
        events.add_stage("apply", "done" if ok else "failed", start, time.time_ns())
    return outcome


def _export_release(
    events: Any, outcome: dict[str, Any], plan_hash: str | None
) -> None:
    """Send a release apply/rollback's events (never raises)."""
    import time

    execution = outcome.get("execution") or {}
    state = outcome.get("release_state", execution.get("state"))
    failed = state != "ready" and outcome.get("intent") != "stop"
    checks = outcome.get("checks")
    if isinstance(checks, dict):
        now = time.time_ns()
        passed = bool(checks.get("passed"))
        events.add_stage("checks", "done" if passed else "failed", now, now)
    category = execution.get("failure_category")
    reason = "check-failed" if state == "checks-failed" else category
    events.attributes["piceli.plan.hash"] = plan_hash
    events.attributes["piceli.release.intent"] = outcome.get("intent")
    rollback = outcome.get("rollback")
    rolled_back = isinstance(rollback, dict) and rollback.get("state") == "rolled-back"
    events.finish(
        {
            "state": "rolled-back" if rolled_back else "failed" if failed else "ready",
            "release": outcome.get("release"),
            "reason": reason if failed and isinstance(reason, str) else None,
        },
        rollback=rollback if isinstance(rollback, dict) else None,
    )


def _plan_then_execute(
    spec: str,
    *,
    command: str,
    approve: str | None,
    auto_approve: bool,
    rotate: list[str] | None = None,
    rollback_to: str | None = None,
    adopt: list[str] | None = None,
    replace: list[str] | None = None,
    adopt_all_desired: bool = False,
    skip_checks: bool = False,
    env: str | None = None,
    approve_if_policy: bool = False,
    otlp_endpoint: str | None = None,
) -> None:
    if approve_if_policy and (
        approve is not None
        or auto_approve
        or rotate
        or adopt
        or replace
        or adopt_all_desired
    ):
        from piceli.cli_contract import reject

        # The owner's policy decides alone: no flag may add what it covers.
        reject(
            "approve-if-policy-flags-conflict",
            "--approve-if-policy cannot be combined with --approve, "
            "--auto-approve, --rotate, --adopt, --replace or --adopt-all-desired",
        )
    if approve is not None and (
        auto_approve or rotate or adopt or replace or adopt_all_desired
    ):
        from piceli.cli_contract import reject

        reject(
            "approve-with-planning-flags",
            "--approve cannot be combined with planning flags",
            code="approve-with-planning-flags",
        )
    events: Any = None
    plan_hash = approve
    try:
        # A rollback re-applies a catalogued release (its recorded images).
        with _locked_runner(spec, current=rollback_to is None, env=env) as runner:
            from piceli.deploy_events import recorder as events_recorder

            model = getattr(getattr(runner, "spec", None), "model", None)
            events = events_recorder(
                otlp_endpoint,
                kind="release",
                say=_say,
                attributes={
                    "piceli.app": getattr(
                        getattr(model, "release", None), "name", None
                    ),
                    "k8s.namespace.name": getattr(
                        getattr(model, "target", None), "namespace", None
                    ),
                    "piceli.environment": env,
                },
            )
            if approve is not None:
                expected = None
                if rollback_to is not None:
                    expected = runner.resolve_rollback_target(rollback_to)
                outcome = _timed_apply(
                    events,
                    runner,
                    approve,
                    skip_checks,
                    expected_intent="rollback" if rollback_to is not None else None,
                    expected_release=expected,
                )
            else:
                if approve_if_policy:
                    _declared_policy(runner)  # refuse before anything is planned
                result = runner.plan(
                    rotate=rotate or (),
                    rollback_to=rollback_to,
                    adopt=adopt or (),
                    replace=replace or (),
                    adopt_all_desired=adopt_all_desired,
                )
                _describe_plan(result, spec, command, env)
                if approve_if_policy:
                    decision = _policy_decision(runner, result)
                    if not decision.allowed:
                        _say(
                            "outside the owner's approval policy: "
                            + ", ".join(decision.violations)
                        )
                        _say("the owner must review this plan and approve its hash")
                        _emit(
                            {
                                "state": "approval-required",
                                "reason": "approval-policy-exceeded",
                                "policy": decision.to_dict(),
                                **result.to_dict(),
                            }
                        )
                        raise typer.Exit(EXIT_APPROVAL)
                    _say(
                        "inside the owner's approval policy "
                        f"({decision.changes} change(s)); applying"
                    )
                elif not auto_approve and not _confirm(result):
                    _emit({"state": "approval-required", **result.to_dict()})
                    raise typer.Exit(EXIT_APPROVAL)
                plan_hash = result.plan_hash
                outcome = _timed_apply(events, runner, result.plan_hash, skip_checks)
                if approve_if_policy:
                    outcome = {**outcome, "approved_by": "policy"}
    except _refusals() as error:
        if events is not None:
            events.attributes["piceli.plan.hash"] = plan_hash
            events.finish({"state": "rejected", "reason": getattr(error, "code", None)})
        _refuse(error)
        return
    if events is not None:
        _export_release(events, outcome, plan_hash)
    _finish(outcome)


def _declared_policy(runner: Any) -> Any:
    """The spec's ``[release] auto_approve`` policy; refuses without one."""
    from piceli.k8s.release_spec import ReleaseSpecError

    policy = runner.spec.model.release.approval_policy
    if policy is None:
        raise ReleaseSpecError(
            "the spec declares no [release] auto_approve policy; only the owner "
            "can add one. Approve the plan hash instead",
            code="approval-policy-missing",
        )
    return policy


def _policy_decision(runner: Any, result: Any) -> Any:
    """The spec's approval policy applied to every action of ``result``."""
    value = result.to_dict()
    return _declared_policy(runner).evaluate(value["actions"], drift=value["drift"])


@app.command("plan")
def plan(
    spec: SpecOption,
    rotate: RotateOption = None,
    adopt: AdoptOption = None,
    replace: ReplaceOption = None,
    adopt_all_desired: AdoptAllOption = False,
    out: Annotated[
        Path | None,
        typer.Option("--out", help="Also write the full redacted plan JSON here"),
    ] = None,
    env: EnvOption = None,
) -> None:
    """Capture live discovery and persist an approvable plan (prints its hash)."""
    try:
        with _runner(spec, current=True, write=True, env=env) as runner:
            result = runner.plan(
                rotate=rotate or (),
                adopt=adopt or (),
                replace=replace or (),
                adopt_all_desired=adopt_all_desired,
            )
        if out is not None:
            out.write_text(
                json.dumps(result.to_dict(full=True), sort_keys=True, indent=2)
            )
    except _refusals() as error:
        _refuse(error)
        return
    _describe_plan(result, spec, "apply", env)
    _emit({"state": "planned", **result.to_dict()})


app.command("preview", help="Alias of `plan`.")(plan)


@app.command("diff")
def diff(
    spec: SpecOption,
    adopt: AdoptOption = None,
    replace: ReplaceOption = None,
    adopt_all_desired: AdoptAllOption = False,
    exit_code: Annotated[
        bool,
        typer.Option(
            "--exit-code", help="Exit 1 when the release would change something"
        ),
    ] = False,
    env: EnvOption = None,
) -> None:
    """Show what `plan` would change, field by field (read-only, nothing stored)."""
    try:
        with _runner(spec, current=True, env=env) as runner:
            value = runner.diff(
                adopt=adopt or (),
                replace=replace or (),
                adopt_all_desired=adopt_all_desired,
            )
    except _refusals() as error:
        _refuse(error)
        return
    diffs = _diff_index(value)
    for action in value["actions"]:
        if action["operation"] == "no-op":
            continue
        item = diffs.get((action["kind"], action["name"]))
        _say(f"{action['operation']} {action['kind']}/{action['name']}")
        if item is None:
            continue
        if item["unified"]:
            _say(item["unified"].rstrip("\n"))
        if item["not_compared"]:
            _say("secret-bound values not shown: " + ", ".join(item["not_compared"]))
    counts = ", ".join(f"{n} {op}" for op, n in value["summary"].items())
    _say(f"release {value['release']}: {counts or 'no actions'}")
    if exit_code and value["changes"]:
        # Exit 1 names its code, as every "ran but did not succeed" result does.
        _emit({**value, "state": "diffed", "reason": "release-changes-pending"})
        _say("changes pending [release-changes-pending]")
        raise typer.Exit(EXIT_NOT_READY)
    _emit({**value, "state": "diffed"})


@app.command("apply")
def apply(
    spec: SpecOption,
    approve: ApproveOption = None,
    auto_approve: AutoApproveOption = False,
    rotate: RotateOption = None,
    adopt: AdoptOption = None,
    replace: ReplaceOption = None,
    adopt_all_desired: AdoptAllOption = False,
    skip_checks: SkipChecksOption = False,
    env: EnvOption = None,
    approve_if_policy: ApproveIfPolicyOption = False,
    otlp_endpoint: OtlpOption = None,
) -> None:
    """Execute an approved plan (``--approve HASH``), or plan and confirm.

    ``--approve-if-policy`` plans and applies only when every action is
    inside the spec's ``[release] auto_approve`` policy, which only the owner
    declares; any other plan is stored and its hash printed (exit 3,
    ``approval-policy-exceeded``).

    When the execution is ready, the spec's ``[[checks]]`` run; the release
    is ready only when they pass (``release_state``: ``ready`` or
    ``checks-failed``). With ``[release] rollback_on_failed_checks = true`` the
    previous ready release is re-applied automatically (``rollback`` in the
    output).
    """
    _plan_then_execute(
        spec,
        command="apply",
        env=env,
        approve=approve,
        auto_approve=auto_approve,
        rotate=rotate,
        adopt=adopt,
        replace=replace,
        adopt_all_desired=adopt_all_desired,
        skip_checks=skip_checks,
        approve_if_policy=approve_if_policy,
        otlp_endpoint=otlp_endpoint,
    )


@app.command("rollback")
def rollback(
    target: Annotated[
        str, typer.Argument(help="Release name to re-apply, or `previous`")
    ],
    spec: SpecOption,
    approve: ApproveOption = None,
    auto_approve: AutoApproveOption = False,
    adopt: AdoptOption = None,
    replace: ReplaceOption = None,
    adopt_all_desired: AdoptAllOption = False,
    skip_checks: SkipChecksOption = False,
    env: EnvOption = None,
    otlp_endpoint: OtlpOption = None,
) -> None:
    """Re-plan and re-apply an earlier release against current cluster state.

    The spec's ``[[checks]]`` run after readiness, as for ``apply``.
    """
    _plan_then_execute(
        spec,
        command=f"rollback {target}",
        env=env,
        approve=approve,
        auto_approve=auto_approve,
        rollback_to=target,
        adopt=adopt,
        replace=replace,
        adopt_all_desired=adopt_all_desired,
        skip_checks=skip_checks,
        otlp_endpoint=otlp_endpoint,
    )


@app.command("resume")
def resume(
    spec: SpecOption,
    release: ReleaseOption = None,
    skip_checks: SkipChecksOption = False,
    env: EnvOption = None,
) -> None:
    """Resume an interrupted apply of a created release (same grant and ids)."""
    try:
        with _locked_runner(spec, current=False, env=env) as runner:
            outcome = runner.resume(release, skip_checks=skip_checks)
    except _refusals() as error:
        _refuse(error)
        return
    _finish(outcome)


@app.command("stop")
def stop(
    spec: SpecOption, release: ReleaseOption = None, env: EnvOption = None
) -> None:
    """Cancel the latest execution of a release (exact owner only)."""
    try:
        with _locked_runner(spec, current=False, env=env) as runner:
            outcome = runner.stop(release)
    except _refusals() as error:
        _refuse(error)
        return
    _finish(outcome)


@app.command("check")
def check(
    spec: SpecOption,
    release: Annotated[
        str | None,
        typer.Option("--release", help="Release to check (default: the selected one)"),
    ] = None,
    env: EnvOption = None,
) -> None:
    """Run the spec's [[checks]] now against a release; changes nothing.

    Exit code ``0`` when every check passed (``"state": "succeeded"``), ``1``
    when one failed (``"state": "failed", "reason": "check-failed"``).
    """
    try:
        with _runner(spec, write=True, env=env) as runner:
            outcome = runner.check(release)
    except _refusals() as error:
        _refuse(error)
        return
    passed = outcome["checks"]["passed"]
    if passed:
        _emit({**outcome, "state": "succeeded"})
    else:
        _emit({**outcome, "state": "failed", "reason": "check-failed"})
    _describe_checks(outcome["checks"])
    _say(
        f"check {outcome['release']}: "
        + ("passed" if passed else "checks-failed [check-failed]")
    )
    if not passed:
        raise typer.Exit(EXIT_NOT_READY)


_RUN_ID = r"[0-9]{8}T[0-9]{12}Z-[0-9a-f]{8}"


def _pipeline_execution(runner: Any, run_id: str) -> str | None:
    """The release execution a ``piceli deploy`` run applied (``--run RUN_ID``)."""
    import re

    if not re.fullmatch(_RUN_ID, run_id):
        return None
    path = Path(runner.state).parent / "runs" / f"{run_id}.json"
    try:
        value = json.loads(path.read_text())
    except (OSError, ValueError):
        return None
    apply = ((value.get("stages") or {}).get("apply") or {}).get("output") or {}
    execution = (apply.get("execution") or {}).get("execution_id")
    return str(execution) if execution else None


def _describe_run(value: dict[str, Any]) -> None:
    execution = value["execution"]
    category = execution.get("failure_category")
    _say(
        f"{value.get('intent')} {value.get('release')} "
        f"(execution {value['execution_id'][:12]}, {value.get('at')}): "
        f"{value.get('release_state')}" + (f" ({category})" if category else "")
    )
    _describe_expected(execution)
    diagnosis = value.get("diagnosis")
    if diagnosis:
        describe_diagnosis(diagnosis, category or str(diagnosis.get("code")))
        for workload in diagnosis.get("workloads", ()):
            for cause in workload.get("causes", ()):
                label = f"{workload['name']}/{cause.get('container') or '-'}"
                for line in cause.get("logs", ()):
                    _say(f"    {label} | {line}")
                for event in cause.get("events", ()):
                    _say(
                        f"    {label} event {event['reason']} x{event['count']}: "
                        f"{event['message']}"
                    )
    elif category:
        _say(f"  explain with: piceli explain {category}")


@app.command("status")
def status(
    spec: SpecOption,
    env: EnvOption = None,
    run: Annotated[
        str | None,
        typer.Option(
            "--run",
            help="Show one past execution (an execution id, a unique prefix of "
            "at least 8 characters, or a `piceli deploy` run id): its state and "
            "the recorded causes of a failure (redacted log tails, events)",
        ),
    ] = None,
) -> None:
    """Show catalogued releases, their executions and history (no cluster access)."""
    try:
        with _runner(spec, env=env) as runner:
            if run is not None:
                execution = (
                    _pipeline_execution(runner, run)
                    if is_pipeline_target(spec)
                    else None
                )
                found = runner.run(execution or run)
                _describe_run(found)
                _emit(found)
                return
            value = runner.status()
    except _refusals() as error:
        _refuse(error)
        return
    _say(
        f"deployed: {value.get('deployed')}  previous: {value.get('previous')}  "
        f"releases: {len(value['releases'])}"
    )
    for item in value["releases"]:
        checks = item.get("checks")
        if checks:
            outcome = (
                f"skipped ({checks.get('flag')})"
                if checks.get("skipped")
                else "passed"
                if checks["passed"]
                else f"FAILED: {', '.join(checks['failed'])}"
            )
            _say(f"  {item['name']}: checks {outcome}")
        if item["name"] == value.get("deployed"):
            _describe_expected(
                next(
                    (
                        entry
                        for entry in reversed(item["executions"])
                        if entry.get("expected_not_ready")
                    ),
                    {},
                )
            )
    _emit(value)


@app.command("retention")
def retention(
    spec: SpecOption,
    env: EnvOption = None,
    dry_run: Annotated[
        bool,
        typer.Option(
            "--dry-run",
            help="Only list what retention would retire (releases, sessions, "
            "files, executions, secret versions); change nothing",
        ),
    ] = False,
    keep: Annotated[
        int | None,
        typer.Option(
            "--keep",
            min=2,
            help="Releases to keep (default: [release] keep_releases of the spec)",
        ),
    ] = None,
) -> None:
    """Retire releases beyond keep_releases, with their secret versions.

    Keeps the newest releases, the selected one and any rollback target;
    never deletes replace backups. Never contacts the cluster.
    """
    from piceli.k8s.release_retention import summary

    try:
        with _runner(spec, write=not dry_run, env=env) as runner:
            value = runner.retention(keep=keep, dry_run=dry_run)
    except _refusals() as error:
        _refuse(error)
        return
    _say(summary(value))
    for name in value.get("retired", ()):
        _say(f"  {'would retire' if dry_run else 'retired'}: {name}")
    _emit(value)


def _age_text(seconds: int | None) -> str:
    if seconds is None:
        return "?"
    for size, unit in ((86400, "d"), (3600, "h"), (60, "m")):
        if seconds >= size:
            return f"{seconds // size}{unit}"
    return f"{seconds}s"


def _describe_orphans(report: dict[str, Any]) -> None:
    items = report["orphans"]
    _say(
        f"release {report['release']} ({report['namespace']}): "
        f"{report['summary']['total']} leftover object(s), "
        f"{report['summary']['prunable']} prunable, {report['summary']['kept']} kept"
    )
    for item in items:
        state = "prune" if item["prunable"] else "keep "
        _say(
            f"  {state} {item['kind']}/{item['name']}  age {_age_text(item['age_seconds'])}"
            f"  {item['reason']} (matched {', '.join(item['matched'])})"
            + (f"  [{'; '.join(item['blocked_by'])}]" if item["blocked_by"] else "")
        )


@app.command("orphans")
def orphans(
    spec: SpecOption,
    env: EnvOption = None,
    prune: Annotated[
        bool,
        typer.Option(
            "--prune",
            help="Delete the prunable leftover objects after approval (exit 3 with "
            "the plan hash to approve; --approve HASH executes)",
        ),
    ] = False,
    approve: ApproveOption = None,
    include_claims: Annotated[
        bool,
        typer.Option(
            "--include-claims",
            help="Also prune PersistentVolumeClaims (their data is deleted) and "
            "StatefulSets whose retention policy deletes their claims",
        ),
    ] = False,
    include_secrets: Annotated[
        bool, typer.Option("--include-secrets", help="Also prune Secrets")
    ] = False,
    include_cluster_scoped: Annotated[
        bool,
        typer.Option(
            "--include-cluster-scoped",
            help="Also scan and prune this namespace's ClusterRole/ClusterRoleBinding",
        ),
    ] = False,
    include_other_owners: Annotated[
        bool,
        typer.Option(
            "--include-other-owners",
            help="Also prune objects of another owner that carry the app's labels "
            "(another environment of the app)",
        ),
    ] = False,
    json_only: Annotated[
        bool,
        typer.Option(
            "--json", help="Print only the JSON object (no human summary on stderr)"
        ),
    ] = False,
) -> None:
    """List the objects that carry the app's ownership labels but no current release owns.

    Read-only unless ``--prune``. Never listed as prunable: claims and Secrets
    (unless included), objects without Piceli's owner annotation, objects of
    another owner (unless included), cluster-scoped objects (unless included).
    ``--prune`` prints the plan hash over the exact set (UIDs and
    resourceVersions) and exits 3; ``--prune --approve HASH`` deletes exactly
    that set, or refuses when it changed (``orphans-plan-changed``).
    """
    from piceli.cli_contract import reject
    from piceli.k8s.orphans import OrphanOptions

    if approve is not None and not prune:
        reject(
            "orphans-approve-without-prune",
            "--approve executes a prune: pass --prune with it",
        )
    options = OrphanOptions(
        include_claims, include_secrets, include_cluster_scoped, include_other_owners
    )
    try:
        with _runner(spec, write=prune, env=env) as runner:
            report = runner.orphans(options, approve=approve if prune else None)
    except _refusals() as error:
        _refuse(error)
        return
    if not json_only:
        _describe_orphans(report)
    if "deleted" in report:
        failed = [item for item in report["deleted"] if item["outcome"] == "failed"]
        if not json_only:
            for item in report["deleted"]:
                held = ", ".join(item.get("finalizers") or ())
                _say(
                    f"  {item['outcome']} {item['kind']}/{item['name']}"
                    + (f" (held by {held})" if held else "")
                )
        if failed:
            _emit({**report, "state": "failed", "reason": "orphans-delete-failed"})
            raise typer.Exit(EXIT_NOT_READY)
        _emit({**report, "state": "succeeded"})
        return
    if prune and report["summary"]["prunable"]:
        if not json_only:
            _say(
                "to delete the prunable objects: piceli release orphans --spec "
                f"{spec} --prune --approve {report['plan_hash']}"
            )
        _emit({**report, "state": "approval-required"})
        raise typer.Exit(EXIT_APPROVAL)
    _emit({**report, "state": "succeeded" if prune else "listed"})


secret_app = typer.Typer(
    rich_markup_mode=None,
    help="Inspect the secret values of a release (owner only; values need --reveal).",
    no_args_is_help=True,
)
app.add_typer(secret_app, name="secret")


def _confirm_reveal(name: str) -> bool:
    if not (sys.stdin.isatty() and sys.stderr.isatty()):
        return False
    answer = typer.prompt(
        f"Type the secret name ({name}) to print its value to this terminal",
        default="",
        err=True,
    )
    return answer == name


@secret_app.command("show")
def secret_show(
    name: Annotated[str, typer.Argument(help="Secret generator name from [secrets]")],
    spec: SpecOption,
    key: Annotated[
        str | None,
        typer.Option("--key", help="One output, e.g. crt, key, ca.crt, cache.crt"),
    ] = None,
    release: ReleaseOption = None,
    reveal: Annotated[
        bool,
        typer.Option("--reveal", help="Print the value (otherwise asks on a terminal)"),
    ] = False,
    as_json: Annotated[
        bool,
        typer.Option("--json", help="Print JSON: metadata only unless --reveal"),
    ] = False,
    env: EnvOption = None,
) -> None:
    """Show a secret's metadata, and its value with --reveal (never logged).

    Reads the local state directory only; with shared state (``state =
    "cluster"``) it refreshes the working copy from the cluster first.
    """
    try:
        with _runner(spec, env=env) as runner:
            metadata = runner.secret_metadata(name, release=release)
            if as_json and not reveal:
                _emit(metadata)
                return
            values = _reveal(runner, name, key, release, reveal=reveal, as_json=as_json)
    except _refusals() as error:
        _refuse(error)
        return
    _print_values(metadata, values, as_json=as_json)


def _reveal(
    runner: Any,
    name: str,
    key: str | None,
    release: str | None,
    *,
    reveal: bool,
    as_json: bool,
) -> dict[str, bytes]:
    from piceli.k8s.release_secret_spec import SecretError

    if not reveal and not _confirm_reveal(name):
        raise SecretError(
            "secret-reveal-required",
            f"printing secret {name!r} needs --reveal (or confirmation on a "
            "terminal); use --json for metadata only",
        )
    values: dict[str, bytes] = runner.reveal_secret(name, key=key, release=release)
    if not as_json and len(values) != 1:
        raise SecretError(
            "secret-key-required",
            f"secret {name!r} has several values; choose one with --key "
            f"({', '.join(sorted(values))})",
        )
    return values


def _print_values(
    metadata: dict[str, Any], values: dict[str, bytes], *, as_json: bool
) -> None:
    if as_json:
        revealed: dict[str, Any] = {}
        for item, value in values.items():
            try:
                revealed[item] = value.decode("utf-8")
            except UnicodeDecodeError:
                import base64

                revealed[item] = {"base64": base64.b64encode(value).decode()}
        _emit({**metadata, "values": revealed})
        return
    value = next(iter(values.values()))
    stream = sys.stdout.buffer
    stream.write(value)
    if sys.stdout.isatty() and not value.endswith(b"\n"):
        stream.write(b"\n")
    stream.flush()
