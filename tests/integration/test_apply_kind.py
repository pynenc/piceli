"""Opt-in: ``piceli apply`` with a well-known public chart, on a kind cluster.

Runs only when the variables name a disposable cluster (see ``kind_support``).
The input is podinfo 7.1.0 as ``helm template`` prints it
(``tests/fixtures/charts/podinfo.yaml``; its first lines say how it was made),
read from standard input, as in ``helm template ... | piceli apply -``.
"""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
from kind_support import CONTEXT, KUBECONFIG, get, kubectl, requires_kind, wait_for

pytestmark = [pytest.mark.integration, pytest.mark.timeout(900), requires_kind]

CHART = Path(__file__).parent.parent / "fixtures" / "charts" / "podinfo.yaml"


class Apply:
    def __init__(self, namespace: str, state: Path) -> None:
        self.text = CHART.read_text().replace(
            'namespace: "default"', f'namespace: "{namespace}"'
        )
        self.namespace = namespace
        self.command = [
            *(sys.executable, "-m", "piceli", "apply", "-", "--name", "shop"),
            *("--namespace", namespace, "--kubeconfig", KUBECONFIG),
            *("--context", CONTEXT, "--state-dir", str(state)),
        ]
        self.env = {k: v for k, v in os.environ.items() if k != "KUBECONFIG"}

    def start(self, text: str, *args: str) -> subprocess.Popen[str]:
        process = subprocess.Popen(
            [*self.command, *args],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env=self.env,
        )
        assert process.stdin is not None
        process.stdin.write(text)
        process.stdin.close()
        process.stdin = None  # communicate() must not touch it again
        return process

    def run(self, text: str, *args: str) -> tuple[int, dict[str, Any], str]:
        process = self.start(text, *args)
        try:
            out, err = process.communicate(timeout=400)
        finally:
            process.kill()
        assert out.strip(), err[-2000:]
        return process.returncode, json.loads(out), err

    def deployment(self) -> dict[str, Any]:
        return get("deployment", "shop-podinfo", self.namespace)

    def versions(self) -> dict[str, str]:
        found = json.loads(
            kubectl("get", "deployment,service", "-o", "json", namespace=self.namespace)
        )
        return {
            item["kind"]: item["metadata"]["resourceVersion"] for item in found["items"]
        }


def test_a_public_chart_is_planned_approved_applied_and_resumed(
    tmp_path: Path, kind_namespace: str
) -> None:
    shop = Apply(kind_namespace, tmp_path / "state")

    # Plan: nothing is created, and the chart's test pods are left out.
    code, planned, said = shop.run(shop.text, "--plan")
    assert code == 0, said
    assert planned["summary"] == {"create": 2}
    assert "left out: Pod/shop-podinfo-grpc-test-73aex" in said
    assert shop.versions() == {}

    # An input that changed after the plan is refused, and names the field.
    other = shop.text.replace("replicas: 1", "replicas: 2")
    code, refused, _ = shop.run(other, "--approve", planned["plan_hash"])
    assert (code, refused["reason"]) == (2, "manifests-changed")
    assert refused["changed"] == ["Deployment/shop-podinfo /spec/replicas"]
    assert shop.versions() == {}

    # Another render of the same chart only renames its test pods.
    again = shop.text.replace("test-73aex", "test-k2v8p")
    code, done, said = shop.run(again, "--approve", planned["plan_hash"])
    assert code == 0, said
    assert done["state"] == "succeeded"
    assert shop.deployment()["status"]["readyReplicas"] == 1

    # A second run changes nothing.
    before = shop.versions()
    code, same, said = shop.run(shop.text)
    assert code == 0, said
    assert same["changed"] is False and same["summary"] == {"no-op": 2}
    assert shop.versions() == before

    # Killed while the new version rolls out, then finished.
    text = shop.text.replace("replicas: 1", "replicas: 3").replace(
        "--level=info", "--level=debug"
    )
    code, planned, said = shop.run(text, "--plan")
    assert code == 0, said
    process = shop.start(text, "--approve", planned["plan_hash"])
    try:
        wait_for(
            lambda: (
                process.poll() is not None or shop.deployment()["spec"]["replicas"] == 3
            ),
            message="the Deployment write",
        )
        assert process.poll() is None, "finished before it could be killed"
        process.send_signal(signal.SIGKILL)
        process.wait(timeout=30)
    finally:
        process.kill()
        process.communicate()
    resumed = subprocess.run(
        [
            *(sys.executable, "-m", "piceli", "release", "resume"),
            *("--spec", str(tmp_path / "state" / "apply.json")),
        ],
        capture_output=True,
        text=True,
        timeout=400,
        env=shop.env,
        check=False,
    )
    assert resumed.returncode == 0, resumed.stderr[-2000:]
    assert json.loads(resumed.stdout)["state"] == "succeeded"
    assert shop.deployment()["status"]["readyReplicas"] == 3
    code, same, said = shop.run(text)
    assert code == 0, said
    assert same["changed"] is False
