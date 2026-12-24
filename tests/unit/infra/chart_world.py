"""The example composition with an environment that installs the client's chart.

``client`` replaces ``rc``: it follows ``main`` of every source and installs
the example app's Helm chart as release ``shop``. Git, the import of the
composition, the chart and the controller's own ports are real; the builder,
the namespace preparation, the check runner and :func:`chart_up` are fakes.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from piceli.checks import CheckResult
from piceli.envs.model import EnvError
from piceli.gitops.state import DirectoryChannel
from piceli.infra.controller import DefaultCompositionPorts
from tests.unit.infra.git_support import Repo, example_files
from tests.unit.infra.test_pipeline_composition import EXAMPLE, FakeBuilder, _controller

INSTALL = """ChartInstall(
            chart=chart,
            release="shop",
            values={"mode": "client"},
            secret_values=SecretValues("shop-values", {"token": "smtpPassword"}),
        )"""
DIGEST = "sha256:" + "9" * 64


def files(install: str = INSTALL, extra: str = "", app: str = "") -> dict[str, Any]:
    """The composition repository with the chart environment ``client``."""
    found = example_files(EXAMPLE / "infra")
    module = found["example_app.py"]
    module = module.replace(
        "from piceli import App, Build, Checks, Pipeline, Registry, Resources, Target",
        "from piceli import App, Build, Checks, HelmChart, HelmOptional, Pipeline, "
        "PodDefaults, Registry, Resources, Secrets, Security, Target\n"
        "from piceli.k8s.release_secret_spec import ImportSecretSpec",
    ).replace(
        'app = App("example")',
        'app = App("example", labels={"app.kubernetes.io/part-of": "example"}, '
        "pod_defaults=PodDefaults(security=Security.restricted(user=1000, "
        "group=1000, read_only_root_filesystem=True)))\n"
        "secrets = Secrets(smtp_password=ImportSecretSpec.model_validate("
        '{"type": "import", "env": "SMTP_PASSWORD"}))\n'
        'private = app.secret("example-private", '
        '{"password": secrets.ref("smtp_password")})\n'
        'settings = app.config("example-settings", {"mode": "lab"})',
    )
    module = module.replace(
        'cpu="10m", memory="16Mi", memory_limit',
        'cpu="10m", memory="16Mi", cpu_limit="100m", memory_limit',
    )
    module = module.replace(
        "    build=images,", "    build=images,\n    secrets=secrets,"
    )
    module += (
        "\nchart = HelmChart(pipeline, optional={"
        '"cacheEnabled": HelmOptional("The cache", '
        'objects=["Service/cache", "Deployment/cache"], default=True)})\n' + app
    )
    found["example_app.py"] = module
    infra = found["infra.py"]
    infra = infra.replace(
        "from example_app import REGISTRY_NODE, pipeline, registry",
        "from example_app import REGISTRY_NODE, chart, pipeline, registry",
    ).replace(
        "from piceli.envs import Branches, Environment, Stack, Tag",
        "from piceli.envs import Branches, ChartInstall, Environment, SecretValues, Stack",
    )
    start = infra.index('    Environment(\n        "rc",')
    end = infra.index("    Environment.per_branch(")
    found["infra.py"] = (
        infra[:start]
        + f"""    Environment(
        "client",
        namespace="shop-client",
        pipeline=pipeline,
        cluster=cluster,
        follow={{infra: "main", api: "main", worker: "main"}},
        chart={install},{extra}
    ),
"""
        + infra[end:]
    )
    return found


class FakeHelm:
    """:func:`piceli.envs.chart.chart_up`: its contract, without Helm."""

    def __init__(self) -> None:
        self.requests: list[Any] = []
        self.calls: list[dict[str, Any]] = []
        self.revision = 0
        self.installed: tuple[str, ...] | None = None
        self.error: Exception | None = None

    def __call__(
        self,
        request: Any,
        *,
        approve: str | None = None,
        approve_if_policy: bool = False,
        plan_only: bool = False,
        on_event: Any = None,
        checks: Any = None,
        say: Any = None,
    ) -> dict[str, Any]:
        self.requests.append(request)
        self.calls.append(
            {
                "approve": approve,
                "policy": approve_if_policy,
                "plan_only": plan_only,
                "checks": checks is not None,
            }
        )
        wanted = tuple(sorted(request.images.items()))
        plan_hash = "sha256:" + f"{self.revision + 1:064x}"
        body: dict[str, Any] = {
            "schema": "piceli.env-result.v1",
            "plan_hash": plan_hash,
            "namespace": request.namespace,
            "deploy": {
                "counts": {"create": 1},
                "changes": [
                    {"operation": "create", "kind": "Deployment", "name": "api"}
                ],
            },
            "chart": {
                "release": request.install.release,
                "revision": self.revision or None,
                "version": request.bundle.version,
                "digest": DIGEST,
            },
        }
        if plan_only:
            return {**body, "state": "planned"}
        if approve is not None and approve != plan_hash:
            raise EnvError("env-plan-changed", "the plan changed since it was approved")
        unchanged = self.installed == wanted
        if approve is None and not approve_if_policy:
            return {**body, "state": "approval-required"}
        if self.error is not None:
            raise self.error
        if not unchanged:
            on_event({"event": "stage", "stage": "apply", "state": "running"})
            self.revision += 1
            self.installed = wanted
        verification = checks() if checks is not None else None
        if verification is not None and not verification["passed"]:
            raise EnvError(
                "pipeline-checks-failed",
                "release shop failed its checks",
                failed=True,
                details={"output": dict(verification), "run_state": "failed"},
            )
        body["chart"]["revision"] = self.revision
        return {
            **body,
            "state": "ready",
            "result": {
                "stages": {"apply": "skipped" if unchanged else "done"},
                "verification": verification,
                "expected_not_ready": [],
                "run_id": None,
            },
        }


class ChartPorts(DefaultCompositionPorts):
    """The controller's own ports; environments without a chart are faked."""

    def __init__(self, root: Path) -> None:
        kubeconfig = root / "kubeconfig"
        kubeconfig.write_text("{}")
        self.deployed: list[str] = []
        self.scaled: list[str] = []
        envs = SimpleNamespace(
            log=lambda _line: None,
            prepare_env=lambda pipeline, name: pipeline.target.namespace,
            env_up=self._env_up,
            env_stop=lambda *_a, **_k: self.scaled.append("stop"),
            env_start=lambda *_a, **_k: self.scaled.append("start"),
        )
        super().__init__(
            envs,
            FakeBuilder(),
            kubeconfig=kubeconfig,
            context="controller",
            state_dir=root / "state",
        )

    def _env_up(self, pipeline: Any, name: str, **_kwargs: Any) -> dict[str, Any]:
        self.deployed.append(name)
        return {"state": "ready", "namespace": pipeline.target.namespace}


class CheckRuns:
    """A check runner that records its contexts and answers ``passed``."""

    def __init__(self) -> None:
        self.passed = True
        self.contexts: list[Any] = []

    def __call__(self, checks: Sequence[Any], context: Any) -> Any:
        self.contexts.append(context)
        return SimpleNamespace(
            passed=self.passed,
            results=[
                CheckResult(
                    name=str(check.label),
                    type="http",
                    passed=self.passed,
                    code=None if self.passed else "check-http-status",
                    detail="",
                    duration=0.1,
                )
                for check in checks
            ],
        )


def world(
    root: Path, monkeypatch: pytest.MonkeyPatch, content: Mapping[str, Any]
) -> SimpleNamespace:
    remotes = root / "remotes"
    infra = Repo(remotes, "infra", dict(content))
    repos = {name: Repo(remotes, name, example_files(EXAMPLE / name)) for name in ("api", "worker")}  # fmt: skip
    monkeypatch.setenv("EXAMPLE_INFRA_URL", infra.url)
    for name, repo in repos.items():
        monkeypatch.setenv(f"EXAMPLE_{name.upper()}_URL", repo.url)
    helm, checks = FakeHelm(), CheckRuns()
    monkeypatch.setattr("piceli.envs.chart.chart_up", helm)
    monkeypatch.setattr("piceli.pipeline.checks.default_runner", lambda: checks)
    ports = ChartPorts(root)
    clock = {"now": 1_000_000.0}
    return SimpleNamespace(
        infra=infra,
        **repos,
        helm=helm,
        checks=checks,
        ports=ports,
        clock=clock,
        controller=_controller(root, infra, ports, clock),  # type: ignore[arg-type]
        channel=DirectoryChannel(root / "state"),
    )
