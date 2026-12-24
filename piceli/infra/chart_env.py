"""One deploy of a chart environment, around the Helm runner (0.134.0).

``Environment(..., chart=ChartInstall(...))`` builds its images like any
pipeline environment. Then this module builds the client's chart with those
digests, refuses what cannot work before Helm starts (a plain value in a
secret input, a check of an object the chart does not render, a missing
cluster-wide right) and hands :func:`piceli.envs.chart.chart_up` a
:class:`~piceli.envs.chart.ChartRequest` and the pipeline's checks.

Importing this module is side-effect free.
"""

from __future__ import annotations

import os
import time
from collections.abc import Callable, Iterator, Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from piceli.envs.chart import ChartInstall, ChartRequest
from piceli.envs.chart_rules import TMPDIR_ENV
from piceli.envs.model import EnvError

#: Changed objects a chart run keeps for the history.
MAX_CHANGES = 100


# ------------------------------------------------------------------ the chart


def build(
    install: ChartInstall, images: Mapping[str, str], mirrors: Mapping[str, str]
) -> Any:
    """The :class:`~piceli.bundle.chart_build.ChartBuild` of this deploy: the
    chart ``piceli bundle --helm`` writes, with ``images`` by digest.

    :raises EnvError: ``env-config-invalid`` for a plain value in a secret
        input; a ``bundle-*`` code when the app cannot be a client chart.
    """
    from piceli.bundle.build import BundleError
    from piceli.bundle.chart_build import chart_with_images
    from piceli.envs.chart_rules import refuse_plain_secrets

    try:
        built = chart_with_images(install.chart, images, mirrors)
    except BundleError as error:
        raise EnvError(error.code, f"the chart cannot be built: {error}") from None
    refuse_plain_secrets(install.values, built.chart.inputs.values())
    return built


# ----------------------------------------------------------------- the checks


def _at(values: Mapping[str, Any], path: str, default: Any) -> Any:
    found: Any = values
    for part in path.split("."):
        if not isinstance(found, Mapping) or part not in found:
            return default
        found = found[part]
    return found


def left_out(install: ChartInstall, built: Any) -> dict[str, str]:
    """``"Kind/name"`` of each object the values leave out → the value that
    renders it."""
    declared = install.chart
    secret = {path for item in install.secret_values for path in item.keys.values()}
    booleans = {name: item.default for name, item in declared.toggles.items()}
    booleans |= {name: item.default for name, item in declared.optional.items()}

    def holds(path: str, default: Any) -> bool:
        # A value read from a Secret is not known here: taken as set.
        return path in secret or bool(_at(install.values, path, default))

    found: dict[str, str] = {}
    for name, item in declared.optional.items():
        off = [
            path
            for path in (name, *item.conditions())
            if not holds(path, booleans.get(path, False))
        ]
        if off:
            found.update(dict.fromkeys(item.keys(), off[0]))
    for name, value in declared.values.items():
        if value.objects and not holds(name, value.default):
            found.update(dict.fromkeys(value.keys(), name))
    if declared.setting_objects:
        from piceli.bundle.helm import _object_key

        for name, objects in declared.setting_objects.items():
            if not holds(name, _setting_default(built, name)):
                found.update({_object_key(item): name for item in objects})
    return found


def _setting_default(built: Any, name: str) -> Any:
    config, key = built.chart.settings.get(name, (None, None))
    for item in built.base.objects:
        manifest = item.manifest
        if manifest.get("kind") == "ConfigMap" and (
            manifest["metadata"]["name"] == config
        ):
            return (manifest.get("data") or {}).get(key)
    return None


def refuse_absent_checks(
    checks: Sequence[Any], install: ChartInstall, built: Any
) -> None:
    """Refuse a check of a Service or workload this release does not have.

    A chart names its namespaced objects as the app does (only cluster-wide
    names are made per release), so a check by name works on both. One that
    names an object the chart lacks, or renders only with a value that is
    off, would test nothing.

    :raises EnvError: ``chart-check-unknown``.
    """
    from piceli.pipeline.compose import _CHECK_KINDS, _check_label

    rendered = {
        (item.manifest.get("kind"), item.manifest["metadata"]["name"])
        for item in built.base.objects
    }
    absent = left_out(install, built)
    for check in checks:
        target = getattr(check, "target", None)
        kind, _, name = (
            target.partition("/") if isinstance(target, str) else ("", "", "")
        )
        wanted = _CHECK_KINDS.get(kind.lower())
        if wanted is None or not name:
            continue
        label = f"check {_check_label(check)!r}: {wanted}/{name}"
        if (wanted, name) not in rendered:
            raise EnvError("chart-check-unknown", f"{label} is not in the chart")
        value = absent.get(f"{wanted}/{name}")
        if value is not None:
            raise EnvError(
                "chart-check-unknown",
                f"{label} is only in the chart when the value {value!r} is set",
            )


class Checks:
    """The pipeline's checks against the installed release, run once.

    Calling it runs them like the pipeline's checks stage (same runner, same
    context) in the release's namespace and returns the ``verification`` of
    :func:`~piceli.envs.chart.chart_up`; ``report`` keeps the results.
    """

    def __init__(
        self,
        pipeline: Any,
        install: ChartInstall,
        images: Mapping[str, str],
        *,
        trigger: str = "unverified",
        runner: Any = None,
        say: Callable[[str], None] = lambda _: None,
    ) -> None:
        self.pipeline = pipeline
        self.install = install
        self.images = dict(images)
        self.trigger = trigger
        self.runner = runner
        self.say = say
        self.report: dict[str, Any] | None = None

    def __call__(self) -> dict[str, Any]:
        from piceli.pipeline.backend import Backend
        from piceli.pipeline.checks import CheckContext, checks_digest, describe_result

        pipeline = self.pipeline
        checks = tuple(pipeline.checks)
        target = pipeline.target
        runner = self.runner or Backend().check_runner()
        release = self.install.release
        report = runner(
            checks,
            CheckContext(
                target=target,
                kubeconfig=target.kubeconfig.absolute(),
                context=target.context,
                namespace=target.namespace,
                release=release,
                images=self.images,
                app=pipeline.app,
                state_dir=pipeline.state_dir,
                base=pipeline.base,
            ),
        )
        passed = bool(report.passed)
        self.say(f"[checks] {release}: {'passed' if passed else 'FAILED'}")
        self.report = {
            "passed": passed,
            "results": [describe_result(item) for item in report.results],
            "checks_hash": checks_digest(checks),
        }
        return {
            "passed": passed,
            "trigger": self.trigger,
            "checks_hash": self.report["checks_hash"],
        }


# ----------------------------------------------------------------- the rights


def rights(kinds: Sequence[str]) -> Iterator[tuple[str, dict[str, str]]]:
    """``(kind, resourceAttributes)`` of each right the runner needs."""
    from piceli.envs.chart_rules import CLUSTER_KIND_VERBS, CLUSTER_KINDS

    for kind in kinds:
        group, resource = CLUSTER_KINDS[kind]
        extra = {"ClusterRole": ("escalate", "bind")}.get(kind, ())
        for verb in (*CLUSTER_KIND_VERBS, *extra):
            yield kind, {"group": group, "resource": resource, "verb": verb}


def require_rights(
    api: Any,
    kinds: Sequence[str],
    *,
    attempts: int = 5,
    sleep: Callable[[float], None] = time.sleep,
) -> None:
    """Ask the API (``SelfSubjectAccessReview``) for the cluster-wide rights
    of ``kinds``, before Helm starts. It asks again for a few seconds: a role
    the owner just widened takes a moment to count.

    :raises EnvError: ``chart-right-missing``, naming each kind and verb.
    """
    path = "/apis/authorization.k8s.io/v1/selfsubjectaccessreviews"
    wanted = list(rights(kinds))
    for attempt in range(attempts):
        missing = []
        for kind, attributes in wanted:
            answer = api.call(
                path,
                "POST",
                {
                    "apiVersion": "authorization.k8s.io/v1",
                    "kind": "SelfSubjectAccessReview",
                    "spec": {"resourceAttributes": attributes},
                },
            )
            if ((answer or {}).get("status") or {}).get("allowed") is not True:
                missing.append((kind, attributes))
        if not missing:
            return
        wanted = missing
        if attempt + 1 < attempts:
            sleep(1.0)
    verbs: dict[str, list[str]] = {}
    for kind, attributes in wanted:
        verbs.setdefault(kind, []).append(attributes["verb"])
    raise EnvError(
        "chart-right-missing",
        "the controller may not install "
        + "; ".join(f"{kind} ({', '.join(verbs[kind])})" for kind in sorted(verbs))
        + ": run piceli gitops enable with "
        + _options(verbs),
    )


def _options(kinds: Any) -> str:
    from piceli.gitops.install import CHART_KINDS_BY_CLUSTER_RBAC as rbac

    options = [
        option
        for option, needed in (
            ("--cluster-rbac", any(kind in rbac for kind in kinds)),
            ("--chart-cluster-kinds", any(kind not in rbac for kind in kinds)),
        )
        if needed
    ]
    return " and ".join(options)


# ------------------------------------------------------------------ the deploy


def deploy(
    pipeline: Any,
    name: str,
    *,
    install: ChartInstall,
    images: Mapping[str, str],
    commit: str,
    approve: str | None,
    kubeconfig: Path,
    context: str,
    on_stage: Callable[[Any], None] | None = None,
    trigger: str = "unverified",
    on_run: Callable[[dict[str, Any]], None] | None = None,
    plan_only: bool = False,
    connect: Callable[[], Any] | None = None,
    check_runner: Any = None,
    say: Callable[[str], None] = lambda _: None,
) -> dict[str, Any]:
    """Build, check and install the chart of one environment.

    ``pipeline`` is the environment's (its namespace, state directory and
    checks), ``approve`` what the controller passes to ``env_up`` and
    ``connect`` opens the :class:`~piceli.gitops.install.Api` the rights are
    asked with. ``on_run`` gets what the history keeps of the run (the
    chart, its plan and its check results), also when it fails.

    :raises EnvError: the ``chart-*`` codes; ``pipeline-checks-failed`` (a
        :class:`~piceli.pipeline.PipelineError`) when the checks fail.
    """
    from piceli.chart import archive_digest
    from piceli.envs import chart as runner
    from piceli.gitops.ports import APPROVE_POLICY
    from piceli.pipeline.compose import mirror_references
    from piceli.pipeline.errors import PipelineError

    built = build(install, images, mirror_references(pipeline))
    refuse_absent_checks(pipeline.checks, install, built)
    if install.allow_cluster and connect is not None:
        with connect() as api:
            require_rights(api, install.allow_cluster)
    if install.secret_values and not os.environ.get(TMPDIR_ENV):
        say(
            f"{name}: note: the chart's secret values pass through the temporary "
            "directory on disk; run piceli gitops enable again to keep them in memory"
        )
    state_dir = Path(pipeline.state_dir) / "chart"
    state_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    state_dir.chmod(0o700)
    checks = (
        Checks(pipeline, install, images, trigger=trigger, runner=check_runner, say=say)
        if pipeline.checks
        else None
    )
    applying = False

    def seen(event: Any) -> None:
        nonlocal applying
        if (
            isinstance(event, Mapping)
            and event.get("stage") == "apply"
            and event.get("state") == "running"
        ):
            applying = True
        if on_stage is not None:
            on_stage(event)

    by_policy = approve == APPROVE_POLICY
    run: dict[str, Any] = {
        "started_at": _now(),
        "chart": {
            "release": install.release,
            "revision": None,
            "version": built.chart.version,
            "digest": archive_digest(built.chart.archive()),
        },
    }
    try:
        result = runner.chart_up(
            ChartRequest(
                app=pipeline.name,
                env=name,
                namespace=pipeline.target.namespace,
                install=install,
                bundle=built.chart,
                images=dict(images),
                kubeconfig=Path(kubeconfig),
                context=context,
                state_dir=state_dir,
                commit=commit or None,
                policy=pipeline.auto_approve,
            ),
            approve=None if by_policy else approve,
            approve_if_policy=by_policy,
            plan_only=plan_only,
            on_event=seen,
            checks=checks,
            say=say,
        )
        stages = (result.get("result") or {}).get("stages") or {}
        applied = stages.get("apply") != "skipped"
        run["plan"] = plan_of(result)
        run["chart"] = dict(result.get("chart") or run["chart"])
        failed = (
            checks is not None
            and checks.report is not None
            and not checks.report["passed"]
        )
        if result.get("state") == "ready" and failed:
            assert checks is not None
            raise _failed(checks, install, applied)
        return result
    except PipelineError as error:
        # The runner may raise for failed checks itself: the controller tells
        # a failed deploy from a degraded release by the checks' output.
        if (
            error.code == "pipeline-checks-failed"
            and checks is not None
            and checks.report is not None
        ):
            error.details["output"] = _output(checks, applying)
        raise
    finally:
        run["finished_at"] = _now()
        if checks is not None and checks.report is not None:
            run["checks"] = checks.report
        if on_run is not None:
            on_run(run)


def _now() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _output(checks: Checks, applied: bool) -> dict[str, Any]:
    assert checks.report is not None
    return {
        **checks.report,
        # Nothing was applied: the running release fails its checks.
        **(
            {}
            if applied
            else {"verification": {"trigger": checks.trigger, "applied": False}}
        ),
    }


def _failed(checks: Checks, install: ChartInstall, applied: bool) -> Exception:
    from piceli.pipeline.errors import PipelineError

    return PipelineError(
        "pipeline-checks-failed",
        f"release {install.release} failed its checks",
        failed=True,
        details={"output": _output(checks, applied), "run_state": "failed"},
    )


def plan_of(result: Mapping[str, Any]) -> dict[str, Any] | None:
    """The plan of a chart run as the history keeps it: names and counts."""
    from piceli.gitops.ports import compact_plan

    plan = compact_plan(result)
    if plan is None:
        return None
    return {
        "counts": plan["counts"],
        "changes": plan["changes"][:MAX_CHANGES],
        "changes_total": plan["changes_total"],
    }
