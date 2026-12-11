"""0.113.0: the network-policy probe a client chart runs after install.

The chart side (values, schema, README, notes, the hook objects and the
safety gate) is checked on the files ``build_helm`` writes, and with ``helm
template`` when helm is on PATH. The Job's decision is checked by executing
its script under another ``__name__`` (no cluster); whole runs go against a
local HTTP server standing in for the API server, and every run exits 0.
"""

from __future__ import annotations

import contextlib
import json
import os
import shutil
import socket
import subprocess
import sys
import threading
from collections.abc import Callable, Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest
import yaml

from piceli.bundle.build import BundleError, build_bundle, default_deny
from piceli.bundle.helm import HelmChart, PolicyProbe, build_helm, write_helm
from piceli.bundle.policy_probe import (
    CLIENT_SCRIPT,
    POLICY_SCRIPT,
    client_manifest,
    hook_objects,
    literal_names,
    result_manifest,
)
from piceli.bundle.probe import DEFAULT_IMAGE, as_json
from piceli.bundle.safety import check
from tests.unit.bundle import helm_app

HELM = shutil.which("helm")
REQUIRE = os.environ.get("PICELI_COMPARISONS") == "require"
TEMPLATE = "templates/piceli-policy-probe.yaml"
PROBE = PolicyProbe(image=helm_app.AGENT_IMAGE, timeout_seconds=120)
NAME = "agent-policy-probe"
CLIENT = f"{NAME}-client"
HOOK = "post-install,post-upgrade"


@pytest.fixture
def helm() -> str:
    if HELM is None:
        if REQUIRE:
            pytest.fail("PICELI_COMPARISONS=require but helm is not on PATH")
        pytest.skip("needs helm on PATH")
    return HELM


def _components() -> list[dict[str, Any]]:
    from piceli.k8s.cli.render import _render_pipeline

    def refuse(code: str, message: str) -> Any:
        raise AssertionError(f"{code}: {message}")

    return _render_pipeline(helm_app.pipeline, None, None, refuse)[1]


def _bundle() -> Any:
    return build_bundle(
        _components(),
        name="agent",
        version="1.0.0",
        namespace="agent",
        generators=helm_app.secrets.generators,
    )


def _chart(probe: Any = PROBE) -> Any:
    return build_helm(
        _bundle(), declaration=HelmChart(helm_app.pipeline, policy_probe=probe)
    )


# ------------------------------------------------------------------ chart


def test_the_values_schema_readme_and_notes_offer_the_probe() -> None:
    chart = _chart()
    values = yaml.safe_load(chart.files["values.yaml"])
    assert values["policyProbe"] == {"enabled": True, "timeoutSeconds": 120}
    schema = json.loads(chart.files["values.schema.json"])["properties"]
    node = schema["policyProbe"]
    assert node["additionalProperties"] is False
    assert node["properties"]["enabled"]["type"] == "boolean"
    assert node["properties"]["timeoutSeconds"]["type"] == "integer"
    assert node["properties"]["timeoutSeconds"]["minimum"] == 10
    assert node["properties"]["timeoutSeconds"]["maximum"] == 3600
    text = chart.files["values.yaml"].decode()
    assert "# policyProbe.enabled:" in text
    readme = chart.files["README.md"].decode()
    assert "- `policyProbe.enabled` (true or false, default true)" in readme
    assert "- `policyProbe.timeoutSeconds` (default 120)" in readme
    assert "never fails the install" in readme
    assert chart.public()["policy_probe"] == {"timeout_seconds": 120}
    helpers = chart.files["templates/_helpers.tpl"].decode()
    assert 'define "agent.policyProbe"' in helpers
    assert '"%s-policy-probe" .Release.Name | trunc 63' in helpers
    notes = chart.files["templates/NOTES.txt"].decode()
    assert '{{ include "agent.policyProbe" . }}' in notes
    assert "-o jsonpath='{.data.result}" in notes
    assert "($.Values.policyProbe | default dict).enabled" in notes


def test_the_hooks_run_after_install_and_upgrade() -> None:
    text = _chart().files[TEMPLATE].decode()
    assert text.count(f"helm.sh/hook: {HOOK}") == 6
    assert "pre-install" not in text
    assert (
        text.count("helm.sh/hook-delete-policy: before-hook-creation,hook-succeeded")
        == 6
    )
    assert text.count("helm.sh/hook-output-log-policy: hook-succeeded,hook-failed") == 1
    assert "terminationMessagePolicy: FallbackToLogsOnError" in text
    assert "backoffLimit: 0" in text
    assert "($.Values.policyProbe | default dict).enabled" in text
    assert text.rstrip().endswith("{{- end }}")
    for weight in ("'-30'", "'-25'", "'-20'", "'-15'", "'-10'"):
        assert f"helm.sh/hook-weight: {weight}" in text


def test_without_a_probe_the_chart_has_none() -> None:
    chart = _chart(None)
    assert TEMPLATE not in chart.files
    assert "policyProbe" not in yaml.safe_load(chart.files["values.yaml"])
    assert "policy_probe" not in chart.public()
    assert "policyProbe" not in chart.files["templates/NOTES.txt"].decode()
    assert "policyProbe" not in chart.files["README.md"].decode()


def test_the_hook_objects_and_the_test_pod_pass_the_safety_gate() -> None:
    objects = hook_objects("agent", {}, PROBE, literal_names("agent", "agent", PROBE))
    assert [item["kind"] for item in objects] == [
        "ServiceAccount",
        "Role",
        "RoleBinding",
        "NetworkPolicy",
        "NetworkPolicy",
        "Job",
    ]
    client = client_manifest("agent", {})
    assert check([*objects, client]) == []
    role = objects[1]
    assert role["rules"] == [
        {
            "apiGroups": [""],
            "resources": ["pods"],
            "verbs": ["create", "delete", "get"],
        },
        {"apiGroups": [""], "resources": ["configmaps"], "verbs": ["create", "update"]},
        {
            "apiGroups": ["networking.k8s.io"],
            "resources": ["networkpolicies"],
            "verbs": ["list"],
        },
    ]
    job = objects[-1]
    assert job["spec"]["backoffLimit"] == 0
    assert job["spec"]["activeDeadlineSeconds"] == 180
    container = job["spec"]["template"]["spec"]["containers"][0]
    assert container["securityContext"]["readOnlyRootFilesystem"] is True
    env = {entry["name"]: entry["value"] for entry in container["env"]}
    assert env["PROBE_NAME"] == NAME
    assert env["PROBE_TIMEOUT"] == "120"
    assert json.loads(env["PROBE_RESULT"])["kind"] == "ConfigMap"
    assert json.loads(env["PROBE_POD"])["metadata"]["name"] == "@NAME@"


def test_only_the_probe_s_deny_policy_selects_the_test_pod() -> None:
    """The Job's egress policy leaves the test pod alone, the test pod's
    policy admits no egress, and the bundle's default-deny (which admits the
    namespace's own pods) does not let it reach the API server."""
    objects = hook_objects("agent", {}, PROBE, literal_names("agent", "agent", PROBE))
    job_policy, client_policy = [o for o in objects if o["kind"] == "NetworkPolicy"]
    labels = client_manifest("agent", {})["metadata"]["labels"]
    selected = job_policy["spec"]["podSelector"]["matchLabels"]
    assert not set(selected.items()) <= set(labels.items())
    assert client_policy["metadata"]["name"] == CLIENT
    assert client_policy["spec"] == {
        "podSelector": {"matchLabels": labels},
        "policyTypes": ["Egress"],
    }
    script = _script()
    policies = {"items": [default_deny("agent"), client_policy, job_policy]}
    assert script["admitting"](policies, labels, (443, 443, 6443), (NAME, CLIENT)) == []


def test_the_test_pod_asks_for_no_mesh_sidecar() -> None:
    annotations = client_manifest("agent", {})["metadata"]["annotations"]
    assert annotations["sidecar.istio.io/inject"] == "false"
    assert annotations["linkerd.io/inject"] == "disabled"


def test_a_probe_without_an_image_runs_piceli_s_own() -> None:
    assert PolicyProbe().pinned == DEFAULT_IMAGE
    text = _chart(PolicyProbe()).files[TEMPLATE].decode()
    assert DEFAULT_IMAGE.split("@", 1)[1] in text
    assert "python3" in text


@pytest.mark.parametrize(
    ("probe", "match"),
    [
        (PolicyProbe(image="registry.example/acme/agent:1.0"), "pinned by digest"),
        (PolicyProbe(timeout_seconds=5), "10 to 3600"),
        (PolicyProbe(timeout_seconds=True), "10 to 3600"),
        ("on", "must be a PolicyProbe"),
    ],
)
def test_a_bad_probe_is_refused(probe: Any, match: str) -> None:
    with pytest.raises(BundleError, match=match) as error:
        _chart(probe)
    assert error.value.code == "bundle-invalid"


# ------------------------------------------------------------------ helm


def _render(helm: str, tmp_path: Path, *args: str) -> dict[tuple[str, str], Any]:
    out = tmp_path / "chart"
    if not out.exists():
        write_helm(out, _chart())
    result = subprocess.run(
        [helm, "template", "agent", str(out), "-n", "edge",
         "--set", "apiToken=token-1", *args],
        capture_output=True, text=True, timeout=120,
        env={"PATH": os.environ["PATH"], "HOME": str(tmp_path)},
    )  # fmt: skip
    assert result.returncode == 0, result.stderr
    return {
        (item["kind"], item["metadata"]["name"]): item
        for item in yaml.safe_load_all(result.stdout)
        if item
    }


def test_helm_renders_the_hooks(helm: str, tmp_path: Path) -> None:
    objects = _render(helm, tmp_path, "--set", "policyProbe.timeoutSeconds=30")
    for kind in ("ServiceAccount", "Role", "RoleBinding", "NetworkPolicy", "Job"):
        assert objects[(kind, NAME)]["metadata"]["annotations"]["helm.sh/hook"] == HOOK
    assert ("NetworkPolicy", CLIENT) in objects
    binding = objects[("RoleBinding", NAME)]
    assert binding["subjects"] == [
        {"kind": "ServiceAccount", "name": NAME, "namespace": "edge"}
    ]
    job = objects[("Job", NAME)]
    assert job["spec"]["activeDeadlineSeconds"] == 90
    container = job["spec"]["template"]["spec"]["containers"][0]
    env = {entry["name"]: entry["value"] for entry in container["env"]}
    assert env["PROBE_NAME"] == NAME
    assert env["PROBE_TIMEOUT"] == "30"
    assert env["PROBE_IMAGE"] == helm_app.AGENT_IMAGE


def test_helm_with_the_probe_disabled_renders_none(helm: str, tmp_path: Path) -> None:
    objects = _render(helm, tmp_path, "--set", "policyProbe.enabled=false")
    assert not [key for key in objects if "policy-probe" in key[1]]


# ------------------------------------------------------- the decision


def _script() -> dict[str, Any]:
    """The Job script's functions, without running it."""
    namespace: dict[str, Any] = {"__name__": "policy_probe_script"}
    exec(compile(POLICY_SCRIPT, "policy-probe", "exec"), namespace)
    return namespace


@pytest.mark.parametrize(
    ("outcome", "result"),
    [
        ("connected", "not enforced"),
        ("refused", "enforced"),
        ("timeout", "enforced"),
        ("unreachable", "enforced"),
        ("error: Name or service not known", "unknown"),
        ("", "unknown"),
    ],
)
def test_the_test_pod_s_outcome_decides(outcome: str, result: str) -> None:
    found, detail = _script()["decide"]("connected", outcome)
    assert found == result
    assert detail


def test_a_failed_control_or_another_policy_is_unknown() -> None:
    decide = _script()["decide"]
    result, detail = decide("timeout", "connected")
    assert result == "unknown"
    assert "cannot reach the API server either (timeout)" in detail
    result, detail = decide("connected", "connected", ["web-egress"])
    assert result == "unknown"
    assert "web-egress" in detail
    assert decide("connected", "error: the test pod did not start")[1] == (
        "the test pod did not start"
    )


def test_the_result_line_warns_only_when_not_enforced() -> None:
    line = _script()["line"]
    assert line("enforced", "x") == "policy probe: NetworkPolicies are enforced: x"
    assert line("not enforced", "x").startswith("policy probe: WARNING:")
    assert line("unknown", "x").startswith("policy probe: cannot tell")


def test_only_policies_that_may_open_the_api_server_count() -> None:
    admitting = _script()["admitting"]
    labels = {"app.kubernetes.io/component": "policy-probe-client"}

    def policy(name: str, selector: dict[str, Any], *rules: Any) -> dict[str, Any]:
        return {
            "metadata": {"name": name},
            "spec": {
                "podSelector": selector,
                "policyTypes": ["Egress"],
                "egress": list(rules),
            },
        }

    anywhere = {"to": [{"ipBlock": {"cidr": "0.0.0.0/0"}}], "ports": [{"port": 443}]}
    policies = {
        "items": [
            policy("all-https", {}, anywhere),
            policy("web-only", {"matchLabels": {"app": "web"}}, anywhere),
            policy(
                "dns", {}, {"to": [{"namespaceSelector": {}}], "ports": [{"port": 53}]}
            ),
            policy("pods", {}, {"to": [{"podSelector": {}}]}),
            policy("named", {}, {"ports": [{"port": "https"}]}),
            policy("range", {}, {"ports": [{"port": 6000, "endPort": 7000}]}),
            {"metadata": {"name": "ingress"}, "spec": {"podSelector": {}}},
            policy(CLIENT, {}, anywhere),
        ]
    }
    assert admitting(policies, labels, (443, 443, 6443), (NAME, CLIENT)) == [
        "all-https",
        "named",
        "range",
    ]


def test_the_test_pod_s_state_gives_its_outcome() -> None:
    outcome_of = _script()["outcome_of"]

    def ended(message: str) -> dict[str, Any]:
        state = {"terminated": {"exitCode": 0, "message": message}}
        return {
            "status": {"phase": "Succeeded", "containerStatuses": [{"state": state}]}
        }

    assert outcome_of(ended("timeout\n")) == (True, "timeout")
    assert outcome_of(ended(""))[0] is True
    assert "without an outcome" in outcome_of(ended(""))[1]
    waiting = {"waiting": {"reason": "ImagePullBackOff"}}
    pending = {
        "status": {"phase": "Pending", "containerStatuses": [{"state": waiting}]}
    }
    assert outcome_of(pending) == (False, "Pending: ImagePullBackOff")
    assert outcome_of({}) == (False, "Pending")


def test_connect_tells_connected_from_refused() -> None:
    connect = _script()["connect"]
    with socket.socket() as server:
        server.bind(("127.0.0.1", 0))
        server.listen()
        assert connect("127.0.0.1", server.getsockname()[1], 3) == "connected"
    assert connect("127.0.0.1", _closed_port(), 3) == "refused"


# ------------------------------------------------------------- whole runs


def _closed_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return int(probe.getsockname()[1])


Answer = Callable[[str, str], tuple[int, dict[str, Any]]]


@contextlib.contextmanager
def _api_server(answer: Answer, calls: list[tuple[str, str, str]]) -> Iterator[int]:
    """A local HTTP server standing in for the API server; yields its port."""

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args: object) -> None:
            pass

        def _any(self) -> None:
            size = int(self.headers.get("Content-Length") or 0)
            data = self.rfile.read(size).decode() if size else ""
            calls.append((self.command, self.path, data))
            code, body = answer(self.command, self.path)
            raw = json.dumps(body).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        do_GET = do_POST = do_PUT = do_DELETE = _any

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield int(server.server_address[1])
    finally:
        server.shutdown()
        server.server_close()


def _env(tmp_path: Path, port: int, **extra: str) -> dict[str, str]:
    account = tmp_path / "sa"
    account.mkdir(exist_ok=True)
    (account / "token").write_text("token-1")
    (account / "ca.crt").write_text("ca")
    (account / "namespace").write_text("edge")
    return {
        "PATH": os.environ["PATH"],
        "SERVICE_ACCOUNT_DIR": str(account),
        "KUBERNETES_SERVICE_HOST": "127.0.0.1",
        "KUBERNETES_SERVICE_PORT": str(port),
        "PROBE_API": f"http://127.0.0.1:{port}",
        "PROBE_NAME": NAME,
        "PROBE_IMAGE": helm_app.AGENT_IMAGE,
        "PROBE_TIMEOUT": "10",
        "PROBE_POLL": "0",
        "PROBE_PULL_SECRETS": "[]",
        "PROBE_POD": as_json(client_manifest("agent", {})),
        "PROBE_RESULT": as_json(result_manifest("agent", {})),
        **extra,
    }


def _job(env: dict[str, str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-I", "-B", "-c", POLICY_SCRIPT],
        env=env, capture_output=True, text=True, timeout=60,
    )  # fmt: skip


def _cluster(outcome: str, *, pod_code: int = 201) -> Answer:
    pods = "/api/v1/namespaces/edge/pods"

    def answer(method: str, path: str) -> tuple[int, dict[str, Any]]:
        if path.endswith("/networkpolicies"):
            return 200, {"items": [default_deny("agent")]}
        if method == "POST" and path == pods:
            return pod_code, {"message": "exceeded quota"}
        if method == "GET" and path == f"{pods}/{CLIENT}":
            state = {"terminated": {"exitCode": 0, "message": outcome}}
            return 200, {
                "status": {
                    "phase": "Succeeded",
                    "containerStatuses": [{"state": state}],
                }
            }
        if method == "POST" and path.endswith("/configmaps"):
            return 409, {"message": "already exists"}
        if method == "PUT" and path.endswith(f"/configmaps/{NAME}"):
            return 200, {}
        return 404, {}

    return answer


def _kept(calls: list[tuple[str, str, str]]) -> dict[str, str]:
    (body,) = [data for method, _path, data in calls if method == "PUT"]
    kept = json.loads(body)
    assert kept["metadata"]["name"] == NAME
    return dict(kept["data"])


@pytest.mark.parametrize(
    ("outcome", "result", "line"),
    [
        ("timeout", "enforced", "NetworkPolicies are enforced"),
        ("connected", "not enforced", "WARNING: NetworkPolicies are not enforced"),
    ],
)
def test_a_run_keeps_the_result_and_exits_0(
    tmp_path: Path, outcome: str, result: str, line: str
) -> None:
    calls: list[tuple[str, str, str]] = []
    with _api_server(_cluster(outcome), calls) as port:
        done = _job(_env(tmp_path, port))
    assert done.returncode == 0, done.stderr
    assert line in done.stdout
    assert _kept(calls)["result"] == result
    (posted,) = [
        data
        for method, path, data in calls
        if method == "POST" and path.endswith("/pods")
    ]
    assert json.loads(posted)["metadata"]["name"] == CLIENT
    deletes = [path for method, path, _d in calls if method == "DELETE"]
    assert (
        deletes == [f"/api/v1/namespaces/edge/pods/{CLIENT}?gracePeriodSeconds=0"] * 2
    )


def test_a_refused_test_pod_is_unknown_and_exits_0(tmp_path: Path) -> None:
    calls: list[tuple[str, str, str]] = []
    with _api_server(_cluster("timeout", pod_code=403), calls) as port:
        done = _job(_env(tmp_path, port))
    assert done.returncode == 0, done.stderr
    assert "cannot tell whether NetworkPolicies are enforced" in done.stdout
    kept = _kept(calls)
    assert kept["result"] == "unknown"
    assert "HTTP 403: exceeded quota" in kept["detail"]


def test_an_unreachable_api_server_is_unknown_and_exits_0(tmp_path: Path) -> None:
    done = _job(_env(tmp_path, _closed_port()))
    assert done.returncode == 0, done.stderr
    assert "cannot reach the API server either (refused)" in done.stdout
    assert "could not keep the result in ConfigMap" in done.stdout


def test_outside_a_pod_the_script_still_exits_0() -> None:
    done = _job({"PATH": os.environ["PATH"]})
    assert done.returncode == 0, done.stderr
    assert "not in a pod" in done.stdout


def test_the_test_pod_reports_its_outcome_and_exits_0(tmp_path: Path) -> None:
    message = tmp_path / "message"
    env = {
        "PATH": os.environ["PATH"],
        "KUBERNETES_SERVICE_HOST": "127.0.0.1",
        "PROBE_SETTLE": "0",
        "PROBE_TRIES": "1",
        "PROBE_MESSAGE": str(message),
    }
    with socket.socket() as server:
        server.bind(("127.0.0.1", 0))
        server.listen()
        env["KUBERNETES_SERVICE_PORT"] = str(server.getsockname()[1])
        done = subprocess.run(
            [sys.executable, "-I", "-B", "-c", CLIENT_SCRIPT],
            env=env, capture_output=True, text=True, timeout=60,
        )  # fmt: skip
    assert done.returncode == 0, done.stderr
    assert message.read_text() == "connected"
    env["KUBERNETES_SERVICE_PORT"] = str(_closed_port())
    done = subprocess.run(
        [sys.executable, "-I", "-B", "-c", CLIENT_SCRIPT],
        env=env, capture_output=True, text=True, timeout=60,
    )  # fmt: skip
    assert done.returncode == 0, done.stderr
    assert message.read_text() == "refused"
