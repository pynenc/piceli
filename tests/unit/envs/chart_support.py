"""The shop chart, a fake cluster and one environment for the chart runner's tests.

Run as a program (``python -m tests.unit.envs.chart_support ROOT APPROVE``) it
deploys the environment prepared in ROOT once: the tests that kill a whole run
start it.
"""

from __future__ import annotations

import base64
import dataclasses
import json
import sys
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from piceli.approval_policy import ApprovalPolicy
from piceli.bundle.helm import HelmBundle, HelmChart
from piceli.envs import chart_run
from piceli.envs.chart import ChartInstall, ChartRequest, SecretValues
from tests.unit.envs import fake_helm

TOKEN = "s3cr3t-t0ken/with+chars"
DEFAULT_POLICY = ApprovalPolicy()


def encoded(text: str) -> str:
    return base64.b64encode(text.encode()).decode()


def config_map(name: str = "settings", **data: str) -> dict[str, Any]:
    return {
        "apiVersion": "v1",
        "kind": "ConfigMap",
        "metadata": {"name": name},
        "data": data or {"mode": "$values.mode"},
    }


def deployment(name: str = "web", image: str = "web@sha256:1") -> dict[str, Any]:
    return {
        "apiVersion": "apps/v1",
        "kind": "Deployment",
        "metadata": {"name": name},
        "spec": {"template": {"spec": {"containers": [{"image": image}]}}},
    }


def secret(name: str = "generated", value: str = "$keep") -> dict[str, Any]:
    return {
        "apiVersion": "v1",
        "kind": "Secret",
        "metadata": {"name": name},
        "data": {"key": value},
    }


def claim(name: str = "data") -> dict[str, Any]:
    return {
        "apiVersion": "v1",
        "kind": "PersistentVolumeClaim",
        "metadata": {"name": name},
        "spec": {},
    }


def hook(events: str = "post-upgrade,post-install") -> dict[str, Any]:
    return {
        "apiVersion": "batch/v1",
        "kind": "Job",
        "metadata": {"name": "migrate", "annotations": {"helm.sh/hook": events}},
        "spec": {},
    }


def priority_class() -> dict[str, Any]:
    return {
        "apiVersion": "scheduling.k8s.io/v1",
        "kind": "PriorityClass",
        "metadata": {"name": "shop-high"},
        "value": 10,
    }


def bundle(
    *objects: dict[str, Any],
    version: str = "1.0.0",
    expected_not_ready: tuple[str, ...] = (),
) -> HelmBundle:
    return HelmBundle(
        name="shop",
        version=version,
        app_version=version,
        files={
            "objects.json": json.dumps(objects).encode(),
            "meta.json": json.dumps({"name": "shop", "version": version}).encode(),
        },
        settings={},
        inputs={},
        toggles=(),
        required=(),
        cluster_objects=(),
        claims=False,
        expected_not_ready=expected_not_ready,
    )


OBJECTS = (config_map(), deployment(), secret())


class FakeCluster:
    """The live objects of the fake helm's state file."""

    def __init__(self, shop: Shop) -> None:
        self.shop = shop
        self.known: tuple[str, ...] = ()

    def secret(self, name: str) -> chart_run.SecretObject | None:
        found = self.shop.state["secrets"].get(name)
        return None if found is None else chart_run.SecretObject(**found)

    def cluster_scoped(self, api_version: str, kind: str) -> bool | None:
        return None if kind == "Unknown" else kind.startswith("Cluster")

    def get(
        self, api_version: str, kind: str, name: str, *, cluster: bool
    ) -> dict[str, Any] | None:
        live = self.shop.state["live"].get(self.shop.namespace, {})
        found: dict[str, Any] | None = live.get(f"{kind}/{name}")
        return found

    def ready(self, manifest: Mapping[str, Any]) -> bool:
        name = f"{manifest['kind']}/{manifest['metadata']['name']}"
        return name not in self.shop.state["broken"]

    def diagnose(
        self, manifest: Mapping[str, Any], known: Any, *, final: bool
    ) -> dict[str, Any] | None:
        self.known = tuple(known)
        name = manifest["metadata"]["name"]
        fatal = self.shop.state["broken"].get(f"{manifest['kind']}/{name}") == "crash"
        if not fatal and not final:
            return None
        cause = {"pod": f"{name}-1", "container": name, "reason": "CrashLoopBackOff",
                 "exit_code": 1, "restarts": 3, "logs": ["no database"]}  # fmt: skip
        return {
            "kind": manifest["kind"],
            "name": name,
            "fatal": fatal,
            "causes": [cause] if fatal else [],
        }

    def close(self) -> None:
        raise AssertionError("the runner closes only the client it made")


class Shop:
    """One chart environment (``client``) and its fake cluster under ``root``."""

    def __init__(self, root: Path, *, release: str = "shop") -> None:
        self.root = root
        self.namespace = "shop-client"
        self.release = release
        self.state_dir = root / f"state-{release}"
        self.cluster_file = root / "cluster" / "state.json"
        self.log_file = root / "cluster" / "log.jsonl"
        self.kubeconfig = root / "cluster" / "kubeconfig"
        self.lines: list[str] = []
        self.events: list[dict[str, Any]] = []
        self.bundle = bundle(*OBJECTS)
        self.install = ChartInstall(
            HelmChart("shop"), release, values={"mode": "on"}, timeout="60s"
        )
        self.policy: ApprovalPolicy | None = None
        self.checks: Any = None
        self.reader = FakeCluster(self)
        if not self.cluster_file.exists():
            fake_helm.install(root / "bin")
            self.cluster_file.parent.mkdir()
            self.log_file.touch()
            self.kubeconfig.write_text(
                json.dumps({"state": str(self.cluster_file), "log": str(self.log_file)})
            )
            self.state = {
                "releases": {}, "live": {}, "secrets": {}, "faults": [], "broken": {},
            }  # fmt: skip

    # ------------------------------------------------------------- cluster
    @property
    def state(self) -> dict[str, Any]:
        found: dict[str, Any] = json.loads(self.cluster_file.read_text())
        return found

    @state.setter
    def state(self, value: Mapping[str, Any]) -> None:
        self.cluster_file.write_text(json.dumps(value))

    def set(self, **values: Any) -> None:
        self.state = {**self.state, **values}

    def fault(self, command: str, at: str, do: str, **more: Any) -> None:
        self.set(faults=[{"command": command, "at": at, "do": do, **more}])

    def give_token(self, version: str = "7", token: str = TOKEN) -> None:
        """The values Secret, and the chart that puts it into an object."""
        self.set(
            secrets={
                "shop-values": {
                    "uid": "uid-1",
                    "resource_version": version,
                    "data": {"smtp-password": encoded(token)},
                }
            }
        )
        self.install = dataclasses.replace(
            self.install,
            secret_values=(
                SecretValues("shop-values", {"smtp-password": "smtp.pass"}),
            ),
        )
        self.bundle = bundle(*OBJECTS, secret("mail", "$values.smtp.pass"))

    @property
    def revisions(self) -> list[tuple[int, str]]:
        key = f"{self.namespace}/{self.release}"
        return [
            (item["revision"], item["status"])
            for item in self.state["releases"].get(key, [])
        ]

    @property
    def live(self) -> dict[str, Any]:
        found: dict[str, Any] = self.state["live"].get(self.namespace, {})
        return found

    @property
    def calls(self) -> list[dict[str, Any]]:
        return [json.loads(line) for line in self.log_file.read_text().splitlines()]

    @property
    def writes(self) -> list[str]:
        """The commands that changed something, in order."""
        return [
            call["argv"][0]
            for call in self.calls
            if call["argv"][0] in {"upgrade", "rollback", "uninstall"}
            and "--dry-run=server" not in call["argv"]
        ]

    @property
    def record(self) -> dict[str, Any]:
        found: dict[str, Any] = json.loads((self.state_dir / "chart.json").read_text())
        return found

    # -------------------------------------------------------------- deploys
    def request(self) -> ChartRequest:
        return ChartRequest(
            app="shop",
            env="client",
            namespace=self.namespace,
            install=self.install,
            bundle=self.bundle,
            images={"web": "registry.example/web@sha256:" + "1" * 64},
            kubeconfig=self.kubeconfig,
            context="fake",
            state_dir=self.state_dir,
            commit="c" * 40,
            policy=self.policy,
        )

    def run(self, **options: Any) -> dict[str, Any]:
        return chart_run.run_chart(
            self.request(),
            cluster=self.reader,
            on_event=self.events.append,
            say=self.lines.append,
            checks=self.checks,
            **options,
        )

    def deploy(self) -> dict[str, Any]:
        """Plan, approve, deploy."""
        return self.run(approve=self.run()["plan_hash"])


if __name__ == "__main__":
    shop = Shop(Path(sys.argv[1]))
    shop.give_token()
    print(json.dumps(shop.run(approve=sys.argv[2])))
