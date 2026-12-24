"""An environment that installs the client's Helm chart (0.134.0).

``Environment(..., chart=ChartInstall(...))`` installs the chart ``piceli
bundle --helm`` makes, with the command a client runs (``helm upgrade
--install``), on every deploy. Piceli keeps the plan, the approval and the
history. :class:`ChartInstall` and :class:`SecretValues` are the declaration;
:class:`ChartRequest` is one deploy of it; :func:`chart_up` runs it and
returns the shape of :func:`piceli.envs.ops.env_up`.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from piceli.approval_policy import ApprovalPolicy
    from piceli.bundle.helm import HelmBundle, HelmChart


@dataclass(frozen=True)
class SecretValues:
    """Chart values read from a Secret that exists in the target namespace.

    :param secret: Its name.
    :param keys: Secret key → dotted value path (``{"token": "poll.token"}``).
    """

    secret: str
    keys: Mapping[str, str]

    def __post_init__(self) -> None:
        from piceli.envs.chart_rules import check_secret

        object.__setattr__(self, "keys", check_secret(self.secret, self.keys))


@dataclass(frozen=True)
class ChartInstall:
    """The Helm release an environment installs.

    :param chart: The :class:`~piceli.bundle.helm.HelmChart` ``piceli bundle
        --helm`` takes.
    :param release: The Helm release's name.
    :param values: Plain values, as in a ``values.yaml``. A value that fills
        a secret input of the chart is refused.
    :param secret_values: Values read from existing Secrets (one
        :class:`SecretValues` or a tuple). Helm itself keeps the values it
        installs with in its release Secret, in the same namespace; the
        chart's ``existing_secrets`` avoid that.
    :param timeout: The longest wait for one deploy (``"10m"``).
    :param allow_cluster: Cluster-wide kinds the chart may create
        (``("PriorityClass",)``).
    :param rollback_on_failure: Go back to the revision deployed before when
        the upgrade, the wait or the checks fail.
    """

    chart: HelmChart
    release: str
    values: Mapping[str, Any] = field(default_factory=dict)
    secret_values: tuple[SecretValues, ...] = ()
    timeout: str = "10m"
    allow_cluster: tuple[str, ...] = ()
    rollback_on_failure: bool = False

    def __post_init__(self) -> None:
        from piceli.bundle.helm import HelmChart
        from piceli.envs import chart_rules as rules
        from piceli.envs.model import EnvError

        if not isinstance(self.chart, HelmChart):
            raise EnvError(
                "env-config-invalid", "chart: chart is the app's HelmChart(...)"
            )
        rules.check_release(self.release)
        rules.timeout_seconds(self.timeout)
        values = rules.checked_values(self.values)
        rules.refuse_plain_secrets(values, rules.secret_inputs(self.chart.target))
        object.__setattr__(self, "values", values)
        object.__setattr__(
            self,
            "secret_values",
            rules.checked_secret_values(self.secret_values, values),
        )
        object.__setattr__(
            self, "allow_cluster", rules.cluster_kinds(self.allow_cluster)
        )
        if not isinstance(self.rollback_on_failure, bool):
            raise EnvError(
                "env-config-invalid", "chart: rollback_on_failure is True or False"
            )

    def describe(self) -> dict[str, Any]:
        """The declaration as plain data (no value, plain or secret)."""
        from piceli.envs.chart_rules import describe

        return describe(self)


@dataclass(frozen=True)
class ChartRequest:
    """One deploy of a :class:`ChartInstall`: what :func:`chart_up` needs.

    :param app: The app's name.
    :param env: The environment's name.
    :param namespace: The release's namespace (it exists; the controller
        prepared it and its access).
    :param install: The declaration.
    :param bundle: The chart, built with this deploy's image digests.
    :param images: Image name → reference by digest, for the record.
    :param kubeconfig: Kubeconfig Helm and the readiness wait use, always
        passed explicitly.
    :param context: Its context.
    :param state_dir: Private directory of this environment; the runner keeps
        its own record there (which Helm revision it is writing).
    :param commit: The commit deployed, for the record.
    :param policy: ``Pipeline.auto_approve``, when declared.
    """

    app: str
    env: str
    namespace: str
    install: ChartInstall
    bundle: HelmBundle
    images: Mapping[str, str]
    kubeconfig: Path
    context: str
    state_dir: Path
    commit: str | None = None
    policy: ApprovalPolicy | None = None


def chart_up(
    request: ChartRequest,
    *,
    approve: str | None = None,
    approve_if_policy: bool = False,
    plan_only: bool = False,
    on_event: Callable[[Any], None] | None = None,
    checks: Callable[[], Mapping[str, Any]] | None = None,
    say: Callable[[str], None] = lambda _: None,
) -> dict[str, Any]:
    """Plan, and when approved install or upgrade, the chart of ``request``.

    ``approve``, ``approve_if_policy`` and ``plan_only`` mean what they mean
    for ``env_up``; ``on_event`` gets the same stage events as the pipeline
    runner's. ``checks`` runs the pipeline's checks against the release after
    it is ready and returns their ``verification`` mapping (``passed`` is a
    bool); ``None`` when none are declared.

    Returns ``{"schema": "piceli.env-result.v1", "state": "planned" |
    "approval-required" | "ready", "plan_hash": ..., "namespace": ...,
    "deploy": <plan with counts and changes>, "chart": {"release",
    "revision", "version", "digest"}, "result": {"stages": {"apply": "done" |
    "skipped"}, "verification", "expected_not_ready", "run_id"}}``.

    :raises EnvError: ``env-plan-changed`` and the ``chart-*`` codes.
    """
    from piceli.envs.chart_run import run_chart

    return run_chart(
        request,
        approve=approve,
        approve_if_policy=approve_if_policy,
        plan_only=plan_only,
        on_event=on_event,
        checks=checks,
        say=say,
    )
