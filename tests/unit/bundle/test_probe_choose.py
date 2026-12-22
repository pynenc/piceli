"""0.117.0: the storage probe picks a class, and the eviction protection."""

from __future__ import annotations

import json
import signal
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
import yaml

from piceli.bundle.build import BundleError
from piceli.bundle.helm import HelmChart, StorageProbe, build_helm, write_helm
from piceli.bundle.probe import CHOOSE_SCRIPT, adopted_claims
from tests.unit.bundle import helm_app
from tests.unit.bundle.test_storage_probe import (
    TEMPLATE,
    _bundle,
    helm,  # noqa: F401
)

CHOOSE = StorageProbe(timeout_seconds=30, choose=True)
SAFE = "cluster-autoscaler.kubernetes.io/safe-to-evict"


def _chart(**fields: Any) -> Any:
    return build_helm(_bundle(), declaration=HelmChart(helm_app.pipeline, **fields))


def _render(helm: str, chart: Any, tmp_path: Path, *sets: str) -> list[dict[str, Any]]:  # noqa: F811
    if not (tmp_path / "chart").exists():
        write_helm(tmp_path / "chart", chart)
    arguments = [helm, "template", "agent", str(tmp_path / "chart"), "-n", "edge"]
    for item in sets:
        arguments += ["--set", item]
    for name in ("apiToken", *chart.required):
        arguments += ["--set", f"{name}=x"]
    done = subprocess.run(arguments, capture_output=True, text=True)
    assert done.returncode == 0, done.stderr
    return [doc for doc in yaml.safe_load_all(done.stdout) if doc]


def _annotations(docs: list[dict[str, Any]]) -> dict[str, Any]:
    return {
        doc["metadata"]["name"]: doc["spec"]["template"]["metadata"].get("annotations")
        or {}
        for doc in docs
        if doc["kind"] in ("StatefulSet", "Deployment")
    }


def test_the_single_replica_claim_pod_is_protected_until_turned_off(
    helm: str,  # noqa: F811
    tmp_path: Path,
) -> None:
    chart = _chart(protect_from_eviction=True)
    (name,) = chart.protected
    assert yaml.safe_load(chart.files["values.yaml"])["protectFromEviction"] == {
        "enabled": True
    }
    on = _annotations(_render(helm, chart, tmp_path))
    assert on[name][SAFE] == "false"
    assert [key for key, value in on.items() if SAFE in value] == [name]
    off = _annotations(
        _render(helm, chart, tmp_path, "protectFromEviction.enabled=false")
    )
    assert not any(SAFE in value for value in off.values())


def test_without_the_argument_the_chart_is_unchanged() -> None:
    chart = _chart()
    assert not chart.protected
    assert "protectFromEviction" not in chart.files["values.yaml"].decode()
    assert not any(SAFE.encode() in body for body in chart.files.values())


def test_the_value_texts_say_the_probe_picks_the_class() -> None:
    for probe, said in ((CHOOSE, True), (StorageProbe(), False)):
        chart = _chart(storage_probe=probe)
        schema = json.loads(chart.files["values.schema.json"])["properties"]
        texts = [
            schema["storageClass"]["description"],
            schema["storageProbe"]["properties"]["enabled"]["description"],
        ]
        assert ["picks a class" in text for text in texts] == [said, said]
        values = chart.files["values.yaml"].decode()
        assert ("picks a class" in values) is said


def test_choose_refuses_an_own_image() -> None:
    with pytest.raises(BundleError, match="leave image empty"):
        StorageProbe(image=helm_app.AGENT_IMAGE, choose=True).checked()


def test_the_job_carries_the_claims_the_statefulset_will_adopt(
    helm: str,  # noqa: F811
    tmp_path: Path,
) -> None:
    chart = _chart(storage_probe=CHOOSE)
    assert chart.public()["storage_probe"]["choose"] is True
    assert "add" in chart.files[TEMPLATE].decode()
    docs = _render(helm, chart, tmp_path, "storage.size=3Gi")
    (job,) = [doc for doc in docs if doc["kind"] == "Job"]
    assert job["spec"]["activeDeadlineSeconds"] == 30 * 5 + 60
    container = job["spec"]["template"]["spec"]["containers"][0]
    env = {item["name"]: item["value"] for item in container["env"]}
    assert env["PROBE_SIZE"] == "3Gi"
    assert env["PROBE_SKIP"] == "[]"
    assert env["PROBE_NOTE"].endswith("/storage-class-choice")
    claims = json.loads(env["PROBE_ADOPT"])
    (sts,) = [doc for doc in docs if doc["kind"] == "StatefulSet"]
    template = sts["spec"]["volumeClaimTemplates"][0]["metadata"]["name"]
    assert [c["claim"]["metadata"]["name"] for c in claims] == [
        f"{template}-{sts['metadata']['name']}-0"
    ]


def _sts(replicas: int = 1, **template: Any) -> dict[str, Any]:
    return {
        "kind": "StatefulSet",
        "metadata": {"name": "db"},
        "spec": {
            "replicas": replicas,
            "selector": {"matchLabels": {"app": "db"}},
            "volumeClaimTemplates": [
                {
                    "metadata": {"name": "data"},
                    "spec": {
                        "accessModes": ["ReadWriteOnce"],
                        "resources": {"requests": {"storage": "1Gi"}},
                        **template,
                    },
                }
            ],
        },
    }


def test_adopted_claims_are_one_per_replica_and_skip_an_own_class() -> None:
    claims = adopted_claims({}, [_sts(replicas=2)])
    assert [c["claim"]["metadata"]["name"] for c in claims] == [
        "data-db-0",
        "data-db-1",
    ]
    assert claims[0]["claim"]["metadata"]["labels"] == {"app": "db"}
    assert adopted_claims({}, [_sts(storageClassName="fast")]) == []


class _Cluster:
    """The API calls of the choosing script, answered in process: the classes
    ``bad`` never attach; ``claims`` holds what exists."""

    def __init__(self, bad: set[str]) -> None:
        self.bad, self.claims, self.probe = bad, {}, ""

    def api(self, method: str, path: str, body: str | None = None) -> Any:
        name = path.split("?")[0].rsplit("/", 1)[-1]
        if path.endswith("/storageclasses"):
            default = {"storageclass.kubernetes.io/is-default-class": "true"}
            return 200, {
                "items": [
                    {"metadata": {"name": "ssd"}},
                    {"metadata": {"name": "standard", "annotations": default}},
                ]
            }
        if "/events" in path:
            return 200, {
                "items": [
                    {"type": "Warning", "reason": "FailedAttachVolume", "message": "no"}
                ]
            }
        if "persistentvolumeclaims" in path:
            if method == "POST":
                claim = json.loads(body or "{}")
                made = claim["metadata"]["name"]
                if made == "agent-storage-probe":
                    self.probe = claim["spec"]["storageClassName"]
                else:
                    self.claims[made] = claim
                return 201, claim
            if method == "DELETE":
                self.claims.pop(name, None)
                return 200, {}
            return (200, self.claims[name]) if name in self.claims else (404, {})
        if method == "POST":
            return 201, {}
        phase = "Pending" if self.probe in self.bad else "Running"
        return 200, {"status": {"phase": phase}}


def _choose(
    cluster: Any,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    klass: str = "",
    **more: str,
) -> tuple[int, str]:
    (tmp_path / "token").write_text("t")
    (tmp_path / "namespace").write_text("edge")
    said: list[str] = []
    environment = {
        "SERVICE_ACCOUNT_DIR": str(tmp_path),
        "PROBE_API": "http://cluster.invalid",
        "KUBERNETES_SERVICE_HOST": "cluster.invalid",
        "PROBE_NAME": "agent-storage-probe",
        "PROBE_CLASS": klass,
        "PROBE_TIMEOUT": "0",
        "PROBE_POLL": "0",
        "PROBE_CLAIM": '{"metadata":{"name":"@NAME@"},"spec":{"storageClassName":"@CLASS@"}}',
        "PROBE_POD": '{"metadata":{"name":"@NAME@"}}',
        "PROBE_ADOPT": json.dumps(adopted_claims({}, [_sts()])),
        **more,
    }
    for key, value in environment.items():
        monkeypatch.setenv(key, value)
    # The script's own ``api`` is replaced after its definitions.
    head, _, tail = CHOOSE_SCRIPT.rpartition("signal.signal(signal.SIGTERM, stop)")
    script = head + "api, say = CLUSTER.api, SAID.append\n" + tail
    handlers = {
        name: signal.getsignal(name) for name in (signal.SIGTERM, signal.SIGHUP)
    }
    try:
        exec(compile(script, "choose", "exec"), {"CLUSTER": cluster, "SAID": said})
    except SystemExit as done:
        return int(done.code or 0), "\n".join(said)
    finally:
        for name, handler in handlers.items():
            signal.signal(name, handler)
    raise AssertionError("the script did not exit")


def test_the_first_class_that_attaches_gets_the_claims(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cluster = _Cluster(bad={"standard"})
    code, said = _choose(cluster, tmp_path, monkeypatch)
    assert code == 0, said
    claim = cluster.claims["data-db-0"]
    assert claim["spec"]["storageClassName"] == "ssd"
    note = claim["metadata"]["annotations"]["storage-class-choice"]
    assert note.startswith("chose ssd; standard: ")
    assert "FailedAttachVolume: no" in note


def test_no_class_attaching_fails_naming_each_and_makes_no_claim(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cluster = _Cluster(bad={"standard", "ssd"})
    code, said = _choose(cluster, tmp_path, monkeypatch)
    assert code == 1
    assert cluster.claims == {}
    last = said.splitlines()[-1]
    assert "no storage class attaches" in last
    assert "standard: " in last and "ssd: " in last


def test_an_existing_claim_is_kept(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cluster = _Cluster(bad={"standard", "ssd"})
    cluster.claims["data-db-0"] = {"spec": {"storageClassName": "old"}}
    code, said = _choose(cluster, tmp_path, monkeypatch)
    assert code == 0, said
    assert cluster.claims["data-db-0"] == {"spec": {"storageClassName": "old"}}


def test_the_script_is_python() -> None:
    subprocess.run(
        [sys.executable, "-c", f"compile({CHOOSE_SCRIPT!r}, 'x', 'exec')"], check=True
    )


# ------------------------------------------------------------ 0.119.0


class _Three:
    """``alpha`` gets a final event, ``beta`` refuses less than 4Gi, ``gamma``
    attaches. Every claim and pod has its own uid, and events outlive them."""

    def __init__(self) -> None:
        self.claims: dict[str, Any] = {}
        self.probed: list[tuple[str, str]] = []
        self.answers: dict[str, str] = {}
        self.events: list[dict[str, Any]] = []
        self.bad = False

    def api(self, method: str, path: str, body: str | None = None) -> Any:
        name = path.split("?")[0].rsplit("/", 1)[-1]
        if path.endswith("/storageclasses"):
            default = {"storageclass.kubernetes.io/is-default-class": "true"}
            return 200, {
                "items": [
                    {"metadata": {"name": "alpha", "annotations": default}},
                    {"metadata": {"name": "gamma"}},
                    {"metadata": {"name": "beta"}},
                ]
            }
        if "/configmaps/" in path:
            if method == "PATCH":
                self.answers.update(json.loads(body or "{}")["data"])
            return 200, {"data": dict(self.answers)}
        if "/events" in path:
            return 200, {"items": self.events}
        if "persistentvolumeclaims" in path:
            if method == "POST":
                claim = json.loads(body or "{}")
                if claim["metadata"]["name"] != "agent-storage-probe":
                    self.claims[claim["metadata"]["name"]] = claim
                    return 201, claim
                klass = claim["spec"]["storageClassName"]
                size = claim["spec"]["resources"]["requests"]["storage"]
                self.probed.append((klass, size))
                uid = f"claim-{len(self.probed)}"
                said = {
                    "alpha": "code = InvalidArgument desc = unknown disk type",
                    "beta": "code = OutOfRange desc = the minimum size is 4Gi",
                }.get(klass, "")
                if said and not (klass == "beta" and size == "4Gi"):
                    self.events.append(
                        {
                            "type": "Warning",
                            "reason": "ProvisioningFailed",
                            "message": said,
                            "involvedObject": {"uid": uid},
                        }
                    )
                self.bad = bool(said) and not (klass == "beta" and size == "4Gi")
                return 201, {**claim, "metadata": {"uid": uid}}
            return (200, self.claims[name]) if name in self.claims else (404, {})
        if method == "POST":
            return 201, {"metadata": {"uid": f"pod-{len(self.probed)}"}}
        return 200, {"status": {"phase": "Pending" if self.bad else "Running"}}


SIZED = '{"metadata":{"name":"@NAME@"},"spec":{"resources":{"requests":{"storage":"1Gi"}},"storageClassName":"@CLASS@"}}'


def _three(
    cluster: _Three, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, **more: str
) -> tuple[int, str]:
    more = {"PROBE_CLAIM": SIZED, "PROBE_TIMEOUT": "600", **more}
    return _choose(cluster, tmp_path, monkeypatch, **more)


def test_final_events_end_a_class_and_the_real_size_decides(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    small = _Three()
    code, said = _three(small, tmp_path, monkeypatch, PROBE_SIZES='["1Gi"]')
    assert code == 0, said
    assert small.probed == [("alpha", "1Gi"), ("beta", "1Gi"), ("gamma", "1Gi")]
    assert small.claims["data-db-0"]["spec"]["storageClassName"] == "gamma"
    note = small.claims["data-db-0"]["metadata"]["annotations"]["storage-class-choice"]
    # beta's own reason, not the event alpha left under the same name
    assert "minimum size is 4Gi" in note
    real = _Three()
    code, said = _three(real, tmp_path, monkeypatch, PROBE_SIZES='["4Gi"]')
    assert code == 0, said
    assert real.claims["data-db-0"]["spec"]["storageClassName"] == "beta"


def test_the_named_order_is_obeyed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cluster = _Three()
    code, said = _three(
        cluster, tmp_path, monkeypatch, PROBE_CLASSES='["gamma","alpha"]'
    )
    assert code == 0, said
    assert [klass for klass, _size in cluster.probed] == ["gamma"]
    assert "trying gamma, alpha (order: storageProbe.classes)" in said


def test_two_placements_alike_are_probed_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cluster = _Three()
    more = {"PROBE_ANSWERS": "agent-storage-probe"}
    assert _three(cluster, tmp_path, monkeypatch, **more)[0] == 0
    first = list(cluster.probed)
    cluster.claims.clear()
    code, said = _three(cluster, tmp_path, monkeypatch, **more)
    assert code == 0 and "as already checked" in said
    assert cluster.probed == first
    cluster.claims.clear()
    pod = '{"metadata":{"name":"@NAME@"},"spec":{"nodeSelector":{"pool":"x"}}}'
    assert _three(cluster, tmp_path, monkeypatch, PROBE_POD=pod, **more)[0] == 0
    assert len(cluster.probed) == 2 * len(first)


def test_the_cost_order_is_default_then_cheap_then_name(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    class Priced(_Cluster):
        def api(self, method: str, path: str, body: str | None = None) -> Any:
            if not path.endswith("/storageclasses"):
                return super().api(method, path, body)
            gke = "pd.csi.storage.gke.io"
            default = {"storageclass.kubernetes.io/is-default-class": "true"}
            return 200, {
                "items": [
                    {"metadata": {"name": "a-other"}, "provisioner": "x.example.org"},
                    {"metadata": {"name": "b-ssd"}, "provisioner": gke,
                     "parameters": {"type": "pd-ssd"}},
                    {"metadata": {"name": "c-plain"}, "provisioner": gke,
                     "parameters": {"type": "pd-standard"}},
                    {"metadata": {"name": "z", "annotations": default}},
                ]
            }  # fmt: skip

    _code, said = _choose(Priced(bad=set()), tmp_path, monkeypatch)
    assert "trying z, c-plain, b-ssd, a-other (order: the default class" in said
