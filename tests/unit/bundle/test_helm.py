"""``piceli bundle --helm``: the client bundle as a Helm chart.

The fixture (``helm_app.py``) is a client app: a StatefulSet with a sidecar,
a settings ConfigMap, a Secret with an imported and two generated values,
cluster RBAC and a toggle. ``helm lint`` and ``helm template`` run when helm
is on PATH (the CI job ``comparisons`` installs it and sets
``PICELI_COMPARISONS=require``, which turns a missing helm into a failure).
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest
import yaml
from typer.testing import CliRunner

from piceli.bundle.build import BundleError, build_bundle
from piceli.bundle.helm import (
    HelmChart,
    HelmToggle,
    apply_toggle,
    build_helm,
    json_patch,
    value_name,
)
from piceli.chart import HELM_CONFIG, HELM_CONTENT
from piceli.k8s.cli import app as cli
from tests.oci_registry import oci_registry

ROOT = Path(__file__).resolve().parents[3]
TARGET = "tests/unit/bundle/helm_app.py:chart"
HELM = shutil.which("helm")
REQUIRE = os.environ.get("PICELI_COMPARISONS") == "require"
VALUES = ("--set", "team=t1", "--set", "clusterId=42", "--set", "apiToken=token-1")


@pytest.fixture
def helm() -> str:
    if HELM is None:
        if REQUIRE:
            pytest.fail("PICELI_COMPARISONS=require but helm is not on PATH")
        pytest.skip("needs helm on PATH")
    return HELM


def _run(*args: str) -> Any:
    cwd = Path.cwd()
    os.chdir(ROOT)
    try:
        return CliRunner().invoke(cli, ["bundle", *args])
    finally:
        os.chdir(cwd)


def _write(tmp_path: Path, *extra: str) -> tuple[Path, dict[str, Any]]:
    out = tmp_path / "chart"
    result = _run(TARGET, "--helm", "--out", str(out), "--version", "1.2.3", *extra)
    assert result.exit_code == 0, result.output
    return out, json.loads(result.stdout)


def _template(helm: str, chart: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [helm, "template", "agent", str(chart), "-n", "edge", *args],
        capture_output=True,
        text=True,
        timeout=120,
        env={"PATH": os.environ["PATH"], "HOME": str(chart.parent)},
    )


def _objects(text: str) -> dict[tuple[str, str], dict[str, Any]]:
    return {
        (item["kind"], item["metadata"]["name"]): item
        for item in yaml.safe_load_all(text)
        if item
    }


def _pod(objects: dict[tuple[str, str], dict[str, Any]]) -> dict[str, Any]:
    return objects[("StatefulSet", "agent")]["spec"]["template"]["spec"]


# ------------------------------------------------------------------ files


def test_the_chart_has_metadata_values_and_templates(tmp_path: Path) -> None:
    out, body = _write(tmp_path, "--app-version", "2026.10")
    chart = yaml.safe_load((out / "Chart.yaml").read_text())
    assert chart == {
        "apiVersion": "v2",
        "name": "agent",
        "version": "1.2.3",
        "appVersion": "2026.10",
        "type": "application",
        "description": "agent, packaged by piceli bundle for a client's cluster",
    }
    values = yaml.safe_load((out / "values.yaml").read_text())
    assert values == {
        "apiToken": "",
        "clusterId": "",
        "deleteDataOnUninstall": False,
        "existingSecret": "",
        "image": {"pullSecrets": [], "registry": ""},
        "relayOnly": False,
        "siteName": "lab",
        "storage": {"size": ""},
        "storageClass": "",
        "team": "",
    }
    schema = json.loads((out / "values.schema.json").read_text())
    assert schema["additionalProperties"] is False
    assert schema["properties"]["relayOnly"]["type"] == "boolean"
    assert body["state"] == "written"
    assert body["settings"] == ["clusterId", "siteName", "team"]
    assert body["inputs"] == ["apiToken"]
    assert body["required_values"] == ["clusterId", "team"]
    assert body["toggles"] == ["relayOnly"]
    assert body["cluster_objects"] == [
        "ClusterRole/agent:agent:agent-reader",
        "ClusterRoleBinding/agent:agent:agent-reader",
    ]
    assert (out / "templates" / "piceli-secrets.yaml").is_file()
    assert not (out / "prepare.sh").exists()
    readme = (out / "README.md").read_text()
    assert "helm uninstall agent -n agent" in readme
    assert "--set-file apiToken=FILE" in readme


def test_the_chart_holds_no_secret_value(tmp_path: Path) -> None:
    out, _ = _write(tmp_path)
    text = "".join(path.read_text() for path in out.rglob("*") if path.is_file())
    assert "randBytes 32" in text
    assert "lookup" in text
    assert "API_TOKEN" not in text  # the release engine's import source


def test_the_archive_is_deterministic(tmp_path: Path) -> None:
    first = _write(tmp_path / "a")[1]["archive_digest"]
    second = _write(tmp_path / "b")[1]["archive_digest"]
    assert first == second


def test_value_names_are_camel_case() -> None:
    assert value_name("site-cluster-id") == "siteClusterId"
    assert value_name("api_token") == "apiToken"
    assert value_name("organisation") == "organisation"


def test_out_must_be_empty(tmp_path: Path) -> None:
    out = tmp_path / "chart"
    out.mkdir()
    (out / "keep").write_text("x")
    result = _run(TARGET, "--helm", "--out", str(out))
    assert result.exit_code == 2
    assert json.loads(result.stdout)["reason"] == "bundle-out-refused"


def test_push_flags_need_helm(tmp_path: Path) -> None:
    result = _run(TARGET, "--out", str(tmp_path / "b"), "--push", "oci://r.example/c")
    assert json.loads(result.stdout)["reason"] == "bundle-invalid"


def test_a_build_receipt_is_refused_with_helm(tmp_path: Path) -> None:
    receipt = tmp_path / "receipt.json"
    receipt.write_text("{}")
    result = _run(
        TARGET, "--helm", "--out", str(tmp_path / "c"), "--receipt", str(receipt)
    )
    assert json.loads(result.stdout)["reason"] == "bundle-invalid"


# -------------------------------------------------------------- toggles


def test_json_patch_applies_and_tests() -> None:
    document = {"a": [{"b": 1}, {"b": 2}]}
    patched = json_patch(
        document,
        [
            {"op": "test", "path": "/a/1/b", "value": 2},
            {"op": "replace", "path": "/a/1/b", "value": 3},
            {"op": "add", "path": "/a/-", "value": {"b": 4}},
            {"op": "remove", "path": "/a/0"},
        ],
    )
    assert patched == {"a": [{"b": 3}, {"b": 4}]}
    assert document == {"a": [{"b": 1}, {"b": 2}]}
    with pytest.raises(ValueError, match="test failed"):
        json_patch(document, [{"op": "test", "path": "/a/0/b", "value": 9}])
    with pytest.raises(ValueError, match="does not apply"):
        json_patch(document, [{"op": "replace", "path": "/a/9/b", "value": 9}])


def _bundle(components: list[dict[str, Any]]) -> Any:
    from tests.unit.bundle import helm_app

    return build_bundle(
        components,
        name="agent",
        version="1.0.0",
        namespace="agent",
        generators=helm_app.secrets.generators,
    )


def _components() -> list[dict[str, Any]]:
    from piceli.k8s.cli.render import _render_pipeline
    from tests.unit.bundle import helm_app

    def refuse(code: str, message: str) -> Any:
        raise AssertionError(f"{code}: {message}")

    return _render_pipeline(helm_app.pipeline, None, None, refuse)[1]


def test_a_toggle_naming_no_object_is_refused() -> None:
    toggle = HelmToggle("x", patches={"NetworkPolicy/missing": {"spec": {}}})
    with pytest.raises(BundleError, match="lacks") as error:
        apply_toggle(_components(), "x", toggle)
    assert error.value.code == "bundle-invalid"


def test_a_toggle_whose_test_fails_is_refused() -> None:
    toggle = HelmToggle(
        "x",
        patches={
            "NetworkPolicy/agent-egress": [
                {"op": "test", "path": "/spec/egress/0/ports/0/port", "value": 1}
            ]
        },
    )
    with pytest.raises(BundleError, match="test failed"):
        apply_toggle(_components(), "x", toggle)


def test_two_toggles_on_one_object_are_refused() -> None:
    components = _components()
    patch = {"NetworkPolicy/agent-egress": {"metadata": {"annotations": {"a": "b"}}}}
    other = {"NetworkPolicy/agent-egress": {"metadata": {"annotations": {"c": "d"}}}}
    toggles = {
        "one": HelmToggle("one", patches=patch),
        "two": HelmToggle("two", patches=other),
    }
    variants = {
        name: _bundle(apply_toggle(components, name, toggle))
        for name, toggle in toggles.items()
    }
    with pytest.raises(BundleError, match="same object"):
        build_helm(
            _bundle(components),
            variants=variants,
            declaration=HelmChart("agent", toggles=toggles),
        )


def _shop_helm(tmp_path: Path, **tls: Any) -> Path:
    from piceli import TlsCa
    from piceli.app.render import rendered
    from tests.unit.bundle.fixtures import app

    shop, generators = app()
    inputs = {name: generators.ref(name) for name in generators.inputs()}
    components = rendered(shop.render("shop"), inputs)
    spec = TlsCa({"cache": ["cache", "cache.shop.svc"]}, common_name="shop CA")
    bundle = build_bundle(
        components,
        name="shop",
        version="1.0.0",
        namespace="shop",
        generators={
            **generators.generators,
            "tls": spec.model_copy(update=tls) if tls else spec,
        },
    )
    out = tmp_path / "shop"
    for path, data in build_helm(bundle).files.items():
        (out / path).parent.mkdir(parents=True, exist_ok=True)
        (out / path).write_bytes(data)
    return out


def test_a_tls_ca_is_made_at_install(helm: str, tmp_path: Path) -> None:
    """0.63.0: the chart makes the private CA and its leaves (Sprig), with
    the bundle's namespace replaced by the release's in the DNS names."""
    from cryptography import x509
    from cryptography.hazmat.primitives.asymmetric import padding

    out = _shop_helm(tmp_path)
    result = subprocess.run(
        [helm, "template", "shop", str(out), "-n", "store"],
        capture_output=True, text=True, timeout=120,
        env={"PATH": os.environ["PATH"], "HOME": str(tmp_path)},
    )  # fmt: skip
    assert result.returncode == 0, result.stderr
    data = _objects(result.stdout)[("Secret", "shop-private")]["data"]
    pem = {key: base64.b64decode(data[key]) for key in ("ca.crt", "tls.crt", "tls.key")}
    ca = x509.load_pem_x509_certificate(pem["ca.crt"])
    leaf = x509.load_pem_x509_certificate(pem["tls.crt"])
    assert ca.extensions.get_extension_for_class(x509.BasicConstraints).value.ca
    assert ca.subject.rfc4514_string() == "CN=shop CA"
    assert leaf.issuer == ca.subject
    ca.public_key().verify(  # type: ignore[union-attr, call-arg]
        leaf.signature, leaf.tbs_certificate_bytes, padding.PKCS1v15(),
        leaf.signature_hash_algorithm,
    )  # fmt: skip
    names = leaf.extensions.get_extension_for_class(x509.SubjectAlternativeName)
    assert names.value.get_values_for_type(x509.DNSName) == ["cache", "cache.store.svc"]
    assert b"PRIVATE KEY" in pem["tls.key"]
    helper = (out / "templates" / "_helpers.tpl").read_text()
    assert 'lookup "v1" "Secret"' in helper and "$keep_tls" in helper


def test_tls_the_chart_cannot_make_is_refused(tmp_path: Path) -> None:
    with pytest.raises(BundleError) as error:
        _shop_helm(tmp_path, rsa_bits=4096)
    assert error.value.code == "bundle-secret-unsupported"
    assert "2048-bit" in str(error.value)


def test_required_must_name_a_setting() -> None:
    components = _components()
    with pytest.raises(BundleError, match="not settings"):
        build_helm(
            _bundle(components),
            declaration=HelmChart("agent", required=("nope",)),
        )


# ------------------------------------------------------------------ helm


def test_helm_lint_passes(tmp_path: Path, helm: str) -> None:
    out, _ = _write(tmp_path)
    result = subprocess.run(
        [helm, "lint", str(out), "--strict", *VALUES],
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert result.returncode == 0, result.stdout + result.stderr


def test_required_values_fail_the_install_clearly(tmp_path: Path, helm: str) -> None:
    out, _ = _write(tmp_path)
    missing = _template(helm, out, "--set", "clusterId=42", "--set", "apiToken=x")
    assert missing.returncode != 0
    assert "team is required: --set team=..." in missing.stderr
    no_token = _template(helm, out, "--set", "team=t", "--set", "clusterId=1")
    assert no_token.returncode != 0
    assert "apiToken is required on the first install" in no_token.stderr
    typo = _template(helm, out, *VALUES, "--set", "teem=t")
    assert typo.returncode != 0  # values.schema.json: no unknown value


def test_default_template_is_the_bundle(tmp_path: Path, helm: str) -> None:
    """With the defaults, helm renders the kustomize bundle's objects."""
    out, _ = _write(tmp_path)
    result = _template(helm, out, *VALUES)
    assert result.returncode == 0, result.stderr
    rendered = _objects(result.stdout)
    base = {
        (item.kind, item.name.replace("agent:", "edge:", 1)): item.manifest
        for item in _bundle_at("1.2.3").objects
    }
    assert set(rendered) == set(base) | {("Secret", "agent-private")}
    for key, manifest in base.items():
        got = json.loads(json.dumps(rendered[key]))
        labels = got["metadata"]["labels"]
        assert labels.pop("app.kubernetes.io/managed-by") == "Helm"
        assert labels.pop("helm.sh/chart") == "agent-1.2.3"
        want = json.loads(json.dumps(manifest))
        if key[0] == "ConfigMap":
            want["data"].update({"team": "t1", "cluster-id": "42"})
        if key[0] == "StatefulSet":
            for path in ("configmaps-digest", "secrets-digest"):
                annotation = f"piceli.io/{path}"
                assert (
                    got["spec"]["template"]["metadata"]["annotations"]
                    .pop(annotation)
                    .startswith("sha256:")
                )
                want["spec"]["template"]["metadata"]["annotations"].pop(annotation)
            # 0.46.0: only the chart names the release (HelmRelease.name).
            notes = got["spec"]["template"]["metadata"]["annotations"]
            assert notes.pop("piceli.io/helm-release") == "agent"
        if key[0] in {"ClusterRole", "ClusterRoleBinding"}:
            # The cluster-scoped names follow the release namespace (edge).
            want["metadata"]["name"] = want["metadata"]["name"].replace(
                "agent:", "edge:", 1
            )
            want["metadata"]["annotations"]["piceli.io/namespace"] = "edge"
            if key[0] == "ClusterRoleBinding":
                want["roleRef"]["name"] = want["metadata"]["name"]
                want["subjects"][0]["namespace"] = "edge"
        assert got == want, key


def _bundle_at(version: str) -> Any:
    from tests.unit.bundle import helm_app

    return build_bundle(
        _components(),
        name="agent",
        version=version,
        namespace="agent",
        generators=helm_app.secrets.generators,
    )


def test_secrets_are_generated_and_the_input_is_passed(
    tmp_path: Path, helm: str
) -> None:
    out, _ = _write(tmp_path)
    token = tmp_path / "token"
    token.write_bytes(b"token-from-file \r\n")
    result = _template(
        helm, out, "--set", "team=t", "--set", "clusterId=1",
        "--set-file", f"apiToken={token}",
    )  # fmt: skip
    assert result.returncode == 0, result.stderr
    secret = _objects(result.stdout)[("Secret", "agent-private")]
    data = {
        key: base64.b64decode(value).decode() for key, value in secret["data"].items()
    }
    assert data["api-token"] == "token-from-file"  # trailing whitespace trimmed
    for key in ("intake-token", "cluster-key"):
        # 32 random bytes, URL-safe base64 without padding (as prepare.sh).
        assert len(data[key]) == 43 and set(data[key]) <= set(
            "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_"
        )
    assert data["intake-token"] != data["cluster-key"]
    assert secret["metadata"]["labels"]["app.kubernetes.io/part-of"] == "agent"


def test_values_change_the_objects(tmp_path: Path, helm: str) -> None:
    out, _ = _write(tmp_path)
    result = _template(
        helm, out, *VALUES,
        "--set", "relayOnly=true",
        "--set", "image.registry=mirror.example/cache",
        "--set", "image.pullSecrets={pull}",
        "--set", "storageClass=fast",
        "--set", "deleteDataOnUninstall=true",
    )  # fmt: skip
    assert result.returncode == 0, result.stderr
    objects = _objects(result.stdout)
    pod = _pod(objects)
    images = {item["image"] for item in pod["containers"] + pod["initContainers"]}
    assert images == {
        "mirror.example/cache/acme/agent@sha256:" + "a" * 64,
        "mirror.example/cache/acme/collector@sha256:" + "b" * 64,
    }
    assert pod["imagePullSecrets"] == [{"name": "pull"}]
    statefulset = objects[("StatefulSet", "agent")]["spec"]
    assert statefulset["volumeClaimTemplates"][0]["spec"]["storageClassName"] == "fast"
    assert (
        statefulset["persistentVolumeClaimRetentionPolicy"]["whenDeleted"] == "Delete"
    )
    egress = objects[("NetworkPolicy", "agent-egress")]["spec"]["egress"]
    assert egress[1]["ports"] == [
        {"port": 3478, "protocol": "UDP"},
        {"port": 49160, "endPort": 49999, "protocol": "UDP"},
    ]
    default = _objects(_template(helm, out, *VALUES).stdout)
    assert default[("NetworkPolicy", "agent-egress")]["spec"]["egress"][1]["ports"] == [
        {"port": 1, "endPort": 65535, "protocol": "UDP"}
    ]
    kept = default[("StatefulSet", "agent")]["spec"]
    assert kept["persistentVolumeClaimRetentionPolicy"]["whenDeleted"] == "Retain"
    assert "storageClassName" not in kept["volumeClaimTemplates"][0]["spec"]
    assert "imagePullSecrets" not in _pod(default)


# ------------------------------------------------------------------ push


def test_push_needs_the_digest_and_helm_can_pull_it(tmp_path: Path) -> None:
    with oci_registry() as registry:
        to = f"oci://{registry.host}/charts"
        preview = _run(TARGET, "--helm", "--push", to, "--version", "1.2.3")
        assert preview.exit_code == 3, preview.output
        body = json.loads(preview.stdout)
        assert body["state"] == "approval-required" and registry.mutations() == []
        assert "/charts/agent:1.2.3" in body["target"]
        wrong = _run(
            TARGET, "--helm", "--push", to, "--version", "1.2.3",
            "--approve", "sha256:" + "0" * 64,
        )  # fmt: skip
        assert json.loads(wrong.stdout)["reason"] == "chart-artifact-changed"
        assert registry.mutations() == []
        pushed = _run(
            TARGET, "--helm", "--push", to, "--version", "1.2.3",
            "--approve", body["digest"],
        )  # fmt: skip
        assert pushed.exit_code == 0, pushed.output
        published = json.loads(pushed.stdout)
        assert published["url"] == f"oci://{registry.host}/charts/agent"
        manifest = json.loads(registry.manifests[("charts/agent", "1.2.3")][0])
        assert manifest["config"]["mediaType"] == HELM_CONFIG
        assert manifest["layers"][0]["mediaType"] == HELM_CONTENT
        layer = registry.blobs[("charts/agent", manifest["layers"][0]["digest"])]
        assert "sha256:" + hashlib.sha256(layer).hexdigest() == body["archive_digest"]
        if HELM is not None:
            (tmp_path / "pulled").mkdir()
            pulled = subprocess.run(
                [
                    HELM, "pull", f"{to}/agent", "--version", "1.2.3",
                    "--plain-http", "--destination", str(tmp_path / "pulled"),
                ],
                capture_output=True, text=True, timeout=120,
                env={"PATH": os.environ["PATH"], "HOME": str(tmp_path)},
            )  # fmt: skip
            assert pulled.returncode == 0, pulled.stderr
            data = (tmp_path / "pulled" / "agent-1.2.3.tgz").read_bytes()
            assert (
                "sha256:" + hashlib.sha256(data).hexdigest() == body["archive_digest"]
            )


# ------------------------------------- 0.31.0: optional objects, values, sizes

INTAKE = "tests/unit/bundle/helm_intake_app.py:chart"
BASE = ("--set", "team=t1", "--set", "clusterId=42")


def _intake(tmp_path: Path) -> tuple[Path, dict[str, Any]]:
    out = tmp_path / "intake"
    result = _run(INTAKE, "--helm", "--out", str(out), "--version", "1.0.0")
    assert result.exit_code == 0, result.output
    return out, json.loads(result.stdout)


def test_the_new_values_are_declared(tmp_path: Path) -> None:
    out, body = _intake(tmp_path)
    assert body["optional"] == ["intake.expose"]
    assert body["values"] == ["documents.configMap", "intake.allowNamespaces"]
    assert body["existing_secret_keys"] == [
        "api-token", "cluster-key", "intake-token", "private-ca",
    ]  # fmt: skip
    assert body["optional_inputs"] == ["privateCa"]
    values = yaml.safe_load((out / "values.yaml").read_text())
    assert values["intake"] == {"allowNamespaces": ["workers"], "expose": False}
    assert values["storage"] == {"size": ""} and values["existingSecret"] == ""
    schema = json.loads((out / "values.schema.json").read_text())["properties"]
    assert schema["intake"]["properties"]["allowNamespaces"]["type"] == "array"
    readme = (out / "README.md").read_text()
    assert "`existingSecret`" in readme and "Argo CD" in readme
    assert "`intake.expose`" in readme and "`storage.size`" in readme
    # 0.112.0: the texts state the claim's declared size, not a fixed one
    size = schema["storage"]["properties"]["size"]["description"]
    assert "(declared: 1Gi)" in size and "10Gi" not in size
    assert "(declared: 1Gi)" in readme.split("`storage.size`")[1].splitlines()[0]
    assert "# storage.size: " in (out / "values.yaml").read_text()
    assert "(declared: 1Gi)" in (out / "values.yaml").read_text()


def test_optional_objects_values_size_and_disk_env(helm: str, tmp_path: Path) -> None:
    out, _body = _intake(tmp_path)
    off = _template(helm, out, *BASE, "--set", "apiToken=x")
    assert off.returncode == 0, off.stderr
    assert ("Service", "agent-intake") not in _objects(off.stdout)
    on = _template(
        helm, out, *BASE, "--set", "apiToken=x", "--set", "intake.expose=true",
        "--set", "intake.allowNamespaces={w1,w2}", "--set", "storage.size=20Gi",
    )  # fmt: skip
    assert on.returncode == 0, on.stderr
    objects = _objects(on.stdout)
    assert ("Service", "agent-intake") in objects
    peer = objects[("NetworkPolicy", "agent-intake")]["spec"]["ingress"][0]["from"][0]
    assert peer["namespaceSelector"]["matchExpressions"][0]["values"] == ["w1", "w2"]
    statefulset = objects[("StatefulSet", "agent")]
    claim = statefulset["spec"]["volumeClaimTemplates"][0]
    assert claim["spec"]["resources"]["requests"]["storage"] == "20Gi"
    env = {e["name"]: e.get("value") for e in _pod(objects)["containers"][0]["env"]}
    assert env["DISK_LIMIT"] == str(20 * 2**30 * 90 // 100)
    plain = _objects(_template(helm, out, *BASE, "--set", "apiToken=x").stdout)
    env = {e["name"]: e.get("value") for e in _pod(plain)["containers"][0]["env"]}
    assert env["DISK_LIMIT"] == "900M"
    bad = _template(
        helm, out, *BASE, "--set", "apiToken=x", "--set", "storage.size=1.5Gi"
    )
    assert bad.returncode != 0


def test_values_of_an_older_chart_render_with_the_defaults(
    helm: str, tmp_path: Path
) -> None:
    """0.62.0: ``helm upgrade --reuse-values`` keeps an older chart's values,
    which lack the maps a newer chart reads (``intake``, ``storage``,
    ``image``). Every nested value then falls back to its default."""
    out, _body = _intake(tmp_path)
    values = yaml.safe_load((out / "values.yaml").read_text())
    current = _stable(_template(helm, out, *BASE, "--set", "apiToken=x").stdout)
    older = {k: v for k, v in values.items() if not isinstance(v, dict)}
    assert {"intake", "storage", "image"} <= set(values) - set(older)
    (out / "values.yaml").write_text(yaml.safe_dump(older))
    (out / "values.schema.json").unlink(missing_ok=True)
    reused = _template(helm, out, *BASE, "--set", "apiToken=x")
    assert reused.returncode == 0, reused.stderr
    after = _stable(reused.stdout)
    for key in sorted(set(current) | set(after)):
        assert after.get(key) == current.get(key), key


def _stable(text: str) -> dict[tuple[str, str], dict[str, Any]]:
    """The objects without generated Secrets and digests: the Secrets are
    random on each render, and the digests hash them and the values the
    workload's ConfigMaps read."""
    objects = {key: item for key, item in _objects(text).items() if key[0] != "Secret"}
    template = objects[("StatefulSet", "agent")]["spec"]["template"]["metadata"]
    for digest in ("piceli.io/secrets-digest", "piceli.io/configmaps-digest"):
        template["annotations"].pop(digest)
    return objects


def test_an_existing_secret_replaces_every_secret_and_renders_stably(
    helm: str, tmp_path: Path
) -> None:
    out, _body = _intake(tmp_path)
    first = _template(helm, out, *BASE, "--set", "existingSecret=client-made")
    second = _template(helm, out, *BASE, "--set", "existingSecret=client-made")
    assert first.returncode == 0, first.stderr
    assert first.stdout == second.stdout  # nothing generated: Argo CD is stable
    objects = _objects(first.stdout)
    assert not [key for key in objects if key[0] == "Secret"]
    volumes = [v for v in _pod(objects)["volumes"] if "secret" in v]
    # an app Secret reads existingSecret; one the user makes keeps its name
    assert {v["secret"]["secretName"] for v in volumes} == {
        "client-made", "agent-alerts",
    }  # fmt: skip
    generated = _template(helm, out, *BASE, "--set", "apiToken=x")
    assert ("Secret", "agent-private") in _objects(generated.stdout)


def test_an_optional_secret_volume_mounts_with_every_patch(
    helm: str, tmp_path: Path
) -> None:
    out, _body = _intake(tmp_path)
    for extra in ((), ("--set", "intake.expose=true")):
        result = _template(helm, out, *BASE, "--set", "apiToken=x", *extra)
        assert result.returncode == 0, result.stderr
        objects = _objects(result.stdout)
        pod = _pod(objects)
        volume = next(v for v in pod["volumes"] if v["name"] == "agent-alerts")
        assert volume["secret"] == {"secretName": "agent-alerts", "optional": True}
        mount = next(
            m
            for m in pod["containers"][0]["volumeMounts"]
            if m["name"] == "agent-alerts"
        )
        assert mount == {"name": "agent-alerts", "mountPath": "/run/alerts"}
        assert ("Secret", "agent-alerts") not in objects


def test_an_optional_config_volume_takes_its_name_from_a_value(
    helm: str, tmp_path: Path
) -> None:
    """0.66.0: ``ConfigVolume(optional=True)`` renders ``optional: true``, and
    a value names its ConfigMap, also when ``intake.expose`` patches the
    same StatefulSet."""
    out, _body = _intake(tmp_path)
    values = yaml.safe_load((out / "values.yaml").read_text())
    assert values["documents"] == {"configMap": "agent-documents"}
    for extra, name in (
        ((), "agent-documents"),
        (("--set", "documents.configMap=client-docs"), "client-docs"),
        (("--set", "intake.expose=true", "--set", "documents.configMap=d2"), "d2"),
    ):
        result = _template(helm, out, *BASE, "--set", "apiToken=x", *extra)
        assert result.returncode == 0, result.stderr
        objects = _objects(result.stdout)
        volume = next(
            v for v in _pod(objects)["volumes"] if v["name"] == "agent-documents"
        )
        assert volume["configMap"] == {"name": name, "optional": True}
        assert ("ConfigMap", name) not in objects


def test_new_declarations_are_checked() -> None:
    from piceli.bundle.helm import HelmOptional, HelmValue, _check_path

    with pytest.raises(BundleError, match="up to three camelCase"):
        _check_path("storage.size", "value")
    with pytest.raises(ValueError, match="at least one object"):
        HelmOptional("x", objects=[]).keys()
    with pytest.raises(ValueError, match="non-empty path"):
        HelmValue("x", targets=[("Service/a", "")]).resolved()


def test_storage_env_and_value_targets_must_exist(tmp_path: Path) -> None:
    module = tmp_path / "broken.py"
    for name, change in (
        ("env", "storage_env={'NOPE': 90}"),
        ("value", "values={'x': HelmValue('x', targets=[('Service/agent-intake', '/spec/nope')])}"),
    ):  # fmt: skip
        module.write_text(
            "import dataclasses\n"
            "from piceli import HelmValue\n"
            "from tests.unit.bundle.helm_intake_app import chart as base\n"
            f"chart = dataclasses.replace(base, {change})\n"
        )
        result = _run(f"{module}:chart", "--helm", "--out", str(tmp_path / name))
        assert result.exit_code == 2, result.output
        assert json.loads(result.stdout)["reason"] == "bundle-invalid"


def test_two_values_under_one_map_on_one_object(helm: str, tmp_path: Path) -> None:
    """0.63.0: several values may target one object (and share a parent
    map); each renders its own place, set or defaulted."""
    module = tmp_path / "two_values.py"
    module.write_text(
        "import dataclasses\n"
        "from piceli import HelmValue\n"
        "from tests.unit.bundle.helm_intake_app import chart as base\n"
        "chart = dataclasses.replace(base, values={**base.values,\n"
        "    'intake.port': HelmValue('port', targets=[\n"
        "        ('Service/agent-intake', '/spec/ports/0/port')]),\n"
        "    'intake.targetPort': HelmValue('target port', targets=[\n"
        "        ('Service/agent-intake', '/spec/ports/0/targetPort')]),\n"
        "})\n"
    )
    out = tmp_path / "chart"
    result = _run(f"{module}:chart", "--helm", "--out", str(out))
    assert result.exit_code == 0, result.output
    values = yaml.safe_load((out / "values.yaml").read_text())["intake"]
    assert values["port"] == 4318 and values["targetPort"] == 4318
    on = ("--set", "apiToken=x", "--set", "intake.expose=true")
    default = _template(helm, out, *BASE, *on)
    assert default.returncode == 0, default.stderr
    port = _objects(default.stdout)[("Service", "agent-intake")]["spec"]["ports"][0]
    assert (port["port"], port["targetPort"]) == (4318, 4318)
    both = _template(
        helm, out, *BASE, *on,
        "--set", "intake.port=80", "--set", "intake.targetPort=8080",
    )  # fmt: skip
    assert both.returncode == 0, both.stderr
    port = _objects(both.stdout)[("Service", "agent-intake")]["spec"]["ports"][0]
    assert (port["port"], port["targetPort"]) == (80, 8080)


SCRAPE_APP = """
from piceli import (App, HelmChart, HelmValue, Pipeline, PodDefaults, Resources,
                    Security, Target)

app = App("scraper", pod_defaults=PodDefaults(security=Security.restricted(
    user=10001, read_only_root_filesystem=True)))
config = app.config("scraper-settings", {"scrape": "false", "interval": "30"})
worker = app.deployment(
    "scraper", image="registry.example/scraper@sha256:" + "d" * 64,
    env={"SCRAPE": "false"},
    resources=Resources(cpu="10m", memory="16Mi", cpu_limit="100m", memory_limit="32Mi"),
)
pipeline = Pipeline(app, Target.profile("client", namespace="scraper"))
chart = HelmChart(
    pipeline,
    settings={},
    values={
        "scrape.enabled": HelmValue("Scrape metrics", default=False, targets=[
            ("ConfigMap/scraper-settings", "/data/scrape"),
            ("Deployment/scraper", "/spec/template/spec/containers/0/env/0/value"),
        ]),
        "scrape.intervalSeconds": HelmValue("Seconds between scrapes", default=30,
            targets=[("ConfigMap/scraper-settings", "/data/interval")]),
    },
    retired={"intakeTlsCert": "a TlsCa makes the certificate now",
             "old.key": "use existingSecret"},
)
"""


def _scraper(tmp_path: Path) -> Path:
    module = tmp_path / "scraper_app.py"
    module.write_text(SCRAPE_APP)
    out = tmp_path / "scraper"
    result = _run(f"{module}:chart", "--helm", "--out", str(out))
    assert result.exit_code == 0, result.output
    return out


def _scrape(objects: dict[tuple[str, str], dict[str, Any]]) -> tuple[Any, Any, Any]:
    data = objects[("ConfigMap", "scraper-settings")]["data"]
    pod = objects[("Deployment", "scraper")]["spec"]["template"]["spec"]
    return data["scrape"], data["interval"], pod["containers"][0]["env"][0]["value"]


def test_a_boolean_value_is_written_as_a_string_where_one_is_needed(
    helm: str, tmp_path: Path
) -> None:
    """0.65.0: a ConfigMap key and an environment variable hold strings."""
    out = _scraper(tmp_path)
    values = yaml.safe_load((out / "values.yaml").read_text())
    assert values["scrape"] == {"enabled": False, "intervalSeconds": 30}
    default = _template(helm, out)
    assert default.returncode == 0, default.stderr
    assert _scrape(_objects(default.stdout)) == ("false", "30", "false")
    on = _template(
        helm, out, "--set", "scrape.enabled=true", "--set", "scrape.intervalSeconds=15"
    )
    assert on.returncode == 0, on.stderr
    assert _scrape(_objects(on.stdout)) == ("true", "15", "true")


def test_a_retired_value_is_accepted_ignored_and_warned(
    helm: str, tmp_path: Path
) -> None:
    """0.65.0: ``helm upgrade --reuse-values`` from an older chart keeps a
    value this chart dropped; the schema accepts it and the notes warn."""
    out = _scraper(tmp_path)
    plain = _template(helm, out)
    old = tmp_path / "old-values.yaml"
    old.write_text("intakeTlsCert: PEM\nold:\n  key: k\n")
    reused = _template(helm, out, "-f", str(old))
    assert reused.returncode == 0, reused.stderr
    assert _objects(reused.stdout) == _objects(plain.stdout)
    install = subprocess.run(
        [helm, "install", "scraper", str(out), "-n", "edge", "--dry-run=client",
         "-f", str(old)],
        capture_output=True, text=True, timeout=120,
        env={"PATH": os.environ["PATH"], "HOME": str(tmp_path)},
    )  # fmt: skip
    assert install.returncode == 0, install.stderr
    assert "WARNING: intakeTlsCert is retired and ignored" in install.stdout
    assert "WARNING: old.key is retired and ignored" in install.stdout
    quiet = subprocess.run(
        [helm, "install", "scraper", str(out), "-n", "edge", "--dry-run=client"],
        capture_output=True, text=True, timeout=120,
        env={"PATH": os.environ["PATH"], "HOME": str(tmp_path)},
    )  # fmt: skip
    assert quiet.returncode == 0 and "retired" not in quiet.stdout


def test_a_retired_value_the_chart_still_uses_is_refused(tmp_path: Path) -> None:
    module = tmp_path / "clash.py"
    module.write_text(
        SCRAPE_APP.replace('"old.key": "use existingSecret"', '"scrape.enabled": "x"')
    )
    result = _run(f"{module}:chart", "--helm", "--out", str(tmp_path / "c"))
    assert result.exit_code == 2, result.output
    assert "still a value" in json.loads(result.stdout)["message"]


# ------------------------- 0.34.0: one value adds and patches; optional inputs


def _listen(objects: dict[tuple[str, str], dict[str, Any]]) -> str:
    env = {e["name"]: e.get("value") for e in _pod(objects)["containers"][0]["env"]}
    return env["INTAKE_LISTEN"]


def test_an_optional_value_also_patches_and_an_input_may_be_left_out(
    tmp_path: Path,
) -> None:
    out, body = _intake(tmp_path)
    assert body["toggles"] == ["relayOnly"] and body["optional"] == ["intake.expose"]
    template = next(
        path.read_text()
        for path in (out / "templates").iterdir()
        if path.name.startswith("agent_statefulset")
    )
    assert template.count("{{- if (($.Values.intake | default dict).expose) }}") == 1
    assert "0.0.0.0:4318" in template and "127.0.0.1:4318" in template
    helpers = (out / "templates" / "_helpers.tpl").read_text()
    assert "apiToken is required on the first install" in helpers
    assert "privateCa is required" not in helpers
    values = (out / "values.yaml").read_text()
    assert "(true installs its objects and patches others)" in values
    assert "# privateCa: secret input private_ca (optional:" in values
    readme = (out / "README.md").read_text()
    assert "and patches StatefulSet/agent" in readme
    assert "`privateCa` (optional" in readme
    assert "--set-file privateCa" not in readme.split("```")[1]  # install command


def test_both_values_of_a_patching_optional_render(helm: str, tmp_path: Path) -> None:
    out, _body = _intake(tmp_path)
    off = _template(helm, out, *BASE, "--set", "apiToken=x")
    assert off.returncode == 0, off.stderr
    objects = _objects(off.stdout)
    assert ("Service", "agent-intake") not in objects
    assert ("NetworkPolicy", "agent-intake") not in objects
    assert _listen(objects) == "127.0.0.1:4318"
    assert "private-ca" not in objects[("Secret", "agent-private")]["data"]
    on = _template(
        helm, out, *BASE, "--set", "apiToken=x", "--set", "intake.expose=true",
        "--set", "privateCa=ca-pem",
    )  # fmt: skip
    assert on.returncode == 0, on.stderr
    objects = _objects(on.stdout)
    assert ("Service", "agent-intake") in objects
    assert ("NetworkPolicy", "agent-intake") in objects
    assert _listen(objects) == "0.0.0.0:4318"
    data = objects[("Secret", "agent-private")]["data"]
    assert base64.b64decode(data["private-ca"]) == b"ca-pem"
    missing = _template(helm, out, *BASE)  # the required input still fails
    assert missing.returncode != 0 and "apiToken is required" in missing.stderr


def _refused(tmp_path: Path, name: str, change: str) -> str:
    module = tmp_path / f"{name}.py"
    module.write_text(
        "import dataclasses\n"
        "from piceli import HelmOptional, HelmToggle\n"
        "from tests.unit.bundle.helm_intake_app import (\n"
        "    LISTEN_EVERYWHERE, agent, chart as base, intake, intake_policy,\n"
        ")\n"
        f"chart = dataclasses.replace(base, {change})\n"
    )
    result = _run(f"{module}:chart", "--helm", "--out", str(tmp_path / name))
    assert result.exit_code == 2, result.output
    body = json.loads(result.stdout)
    assert body["reason"] == "bundle-invalid"
    return result.output


def test_a_value_never_patches_its_own_optional_object(tmp_path: Path) -> None:
    gated = (
        "optional={'intake.expose': HelmOptional('x', objects=[intake, intake_policy], "
        "patches=[(intake_policy, {'metadata': {'labels': {'a': 'b'}}})])}"
    )
    assert "also patched" in _refused(tmp_path, "gated", gated)
    twice = "toggles={'listen': HelmToggle('z', patches=[(agent, LISTEN_EVERYWHERE)])}"
    assert "two values patch the same" in _refused(tmp_path, "twice", twice)
    unknown = "optional_inputs=('nope',)"
    assert "not secret inputs" in _refused(tmp_path, "unknown", unknown)


def test_an_optional_value_without_objects_or_patches_is_refused() -> None:
    from piceli.bundle.helm import HelmOptional

    with pytest.raises(ValueError, match="at least one object"):
        HelmOptional("x").keys()
    assert HelmOptional("x", patches=[("Service/a", {})]).keys() == []
    with pytest.raises(ValueError, match="patched twice"):
        HelmOptional("x", patches=[("Service/a", {}), ("Service/a", [])]).resolved()


# ------------------------------------------------------------------ release env


def test_the_release_name_and_namespace_reach_the_env(tmp_path: Path) -> None:
    out, _ = _write(tmp_path)
    text = "\n".join(path.read_text() for path in (out / "templates").glob("*.yaml"))
    assert "piceli.io/helm-release: {{ $.Release.Name | toJson }}" in text
    assert "fieldPath: metadata.annotations['piceli.io/helm-release']" in text
    assert "fieldPath: metadata.namespace" in text
    # Outside Helm the annotation is absent: the variable is empty.
    plain = tmp_path / "plain"
    result = _run(TARGET, "--out", str(plain), "--version", "1.2.3")
    assert result.exit_code == 0, result.output
    files = "\n".join(p.read_text() for p in plain.rglob("*.yaml"))
    assert "fieldPath: metadata.annotations['piceli.io/helm-release']" in files
    assert "piceli.io/helm-release:" not in files


# ------------------------------------------------------------------ digests

TWO_APP = """
from piceli import (App, HelmChart, Pipeline, PodDefaults, Random, Resources,
                    Secrets, Security, Target)

app = App("shop", pod_defaults=PodDefaults(security=Security.restricted(
    user=10001, read_only_root_filesystem=True)))
secrets = Secrets(web_token=Random(32), collector_key=Random(32))
web_secret = app.secret("web-secret", {"token": secrets.ref("web_token")})
collector_secret = app.secret("collector-secret", {"key": secrets.ref("collector_key")})
web_config = app.config("web-settings", {"greeting": "hello"})
collector_config = app.config("collector-settings", {"endpoint": "otel:4317"})
resources = Resources(cpu="10m", memory="16Mi", cpu_limit="100m", memory_limit="32Mi")
app.deployment(
    "web", image="registry.example/shop/web@sha256:" + "d" * 64,
    env={"GREETING": web_config.key("greeting"), "TOKEN": web_secret.key("token")},
    resources=resources,
)
app.deployment(
    "collector", image="registry.example/shop/collector@sha256:" + "e" * 64,
    env={"ENDPOINT": collector_config.key("endpoint"),
         "KEY": collector_secret.key("key")},
    resources=resources,
)
pipeline = Pipeline(app, Target.profile("client", namespace="shop"), secrets=secrets)
chart = HelmChart(pipeline)
"""
WORKLOADS = ("web", "collector")


def _two(tmp_path: Path) -> Path:
    module = tmp_path / "two_app.py"
    module.write_text(TWO_APP)
    out = tmp_path / "two"
    result = _run(f"{module}:chart", "--helm", "--out", str(out))
    assert result.exit_code == 0, result.output
    return out


def _deployment_text(out: Path, name: str) -> str:
    return (out / "templates" / f"{name}_deployment.apps_shop_{name}.yaml").read_text()


def _annotation(
    objects: dict[tuple[str, str], dict[str, Any]], name: str, key: str
) -> str:
    template = objects[("Deployment", name)]["spec"]["template"]["metadata"]
    return str(template["annotations"][f"piceli.io/{key}"])


def test_each_digest_reads_only_its_own_values_and_secrets(tmp_path: Path) -> None:
    """0.99.2: no digest hashes every value; the Secrets are made once."""
    out = _two(tmp_path)
    helpers = (out / "templates" / "_helpers.tpl").read_text()
    assert 'define "shop.config"' not in helpers
    assert '{{- if not (hasKey . "_shop.secrets") -}}' in helpers
    assert (
        '{{- $_ := set . "_shop.secrets" (include "shop.secretsMade" .) -}}' in helpers
    )
    for name, mine, theirs in (
        ("web", ("greeting", "web_token"), ("endpoint", "collector_key")),
        ("collector", ("endpoint", "collector_key"), ("greeting", "web_token")),
    ):
        text = _deployment_text(out, name)
        assert "shop.config" not in text
        config = next(line for line in text.splitlines() if "configmaps-digest" in line)
        secret = next(line for line in text.splitlines() if "secrets-digest" in line)
        assert f"$.Values.{mine[0]}" in config
        assert f"$.Values.{theirs[0]}" not in config
        assert f'"{mine[1]}"' in secret and f'"{theirs[1]}"' not in secret


def test_a_value_rolls_only_the_workloads_that_read_it(
    helm: str, tmp_path: Path
) -> None:
    """0.99.2: a value one workload's ConfigMap reads changes only that
    workload's ``configmaps-digest``; a value no ConfigMap reads changes none."""
    out = _two(tmp_path)

    def digests(*args: str) -> dict[str, str]:
        result = _template(helm, out, *args)
        assert result.returncode == 0, result.stderr
        objects = _objects(result.stdout)
        return {
            name: _annotation(objects, name, "configmaps-digest") for name in WORKLOADS
        }

    default = digests()
    assert all(value.startswith("sha256:") for value in default.values())
    assert digests() == default  # stable across renders
    greeting = digests("--set", "greeting=hi")
    assert greeting["web"] != default["web"]
    assert greeting["collector"] == default["collector"]
    endpoint = digests("--set", "endpoint=otel:4318")
    assert endpoint["collector"] != default["collector"]
    assert endpoint["web"] == default["web"]
    neither = digests(
        "--set", "storageClass=fast", "--set", "image.registry=mirror.example/cache"
    )
    assert neither == default


def _go_json(value: Any) -> str:
    """``value`` as Sprig's ``toJson`` writes it (sorted keys, HTML escaped)."""
    text = json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return text.replace("<", "\\u003c").replace(">", "\\u003e").replace("&", "\\u0026")


def test_the_secrets_digest_hashes_the_stored_values(helm: str, tmp_path: Path) -> None:
    """0.99.2: in one render (an install: ``lookup`` finds nothing) each
    workload's ``secrets-digest`` hashes the very values its Secret stores,
    so the first ``helm upgrade`` without a change rolls nothing."""
    out = _two(tmp_path)
    result = _template(helm, out)
    assert result.returncode == 0, result.stderr
    objects = _objects(result.stdout)
    for name, secret, output in (
        ("web", "web-secret", "web_token"),
        ("collector", "collector-secret", "collector_key"),
    ):
        data = objects[("Secret", secret)]["data"]
        stored = base64.b64decode(next(iter(data.values()))).decode()
        line = next(
            line for line in _deployment_text(out, name).splitlines()
            if "secrets-digest" in line
        )  # fmt: skip
        own = line.split('(cat "', 1)[1].split('"', 1)[0]
        content = f"{own} {_go_json({output: stored})}"
        want = "sha256:" + hashlib.sha256(content.encode()).hexdigest()
        assert _annotation(objects, name, "secrets-digest") == want, name


def test_storage_texts_name_each_claim_when_sizes_differ() -> None:
    from piceli.bundle.helm import _declared_sizes

    assert _declared_sizes({}) == ""
    assert _declared_sizes({"a": "5Gi", "b": "5Gi"}) == " (declared: 5Gi)"
    assert (
        _declared_sizes({"state of db": "20Gi", "cache": "5Gi"})
        == " (declared: cache 5Gi, state of db 20Gi)"
    )


def test_workloads_expected_not_ready_are_named_and_not_written() -> None:
    """A chart environment reads them from the bundle; the client's files are
    the same with and without the mark."""
    components = _components()
    plain = build_helm(_bundle(_components()))
    assert plain.expected_not_ready == ()
    for component in components:
        for resource in component["resources"]:
            if resource["manifest"]["kind"] == "StatefulSet":
                resource["expected_not_ready"] = True
    marked = build_helm(_bundle(components))
    assert marked.expected_not_ready == ("StatefulSet/agent",)
    assert marked.files == plain.files
