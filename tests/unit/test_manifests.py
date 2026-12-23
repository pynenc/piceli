"""Reading plain manifests: what is taken, what is refused, what stays private."""

from __future__ import annotations

import base64

import pytest

from piceli.k8s.manifests import ManifestError, read_manifests
from piceli.k8s.ops.discovery import public_manifest


def read(tmp_path, text: str, **options):
    path = tmp_path / "input.yaml"
    path.write_text(text)
    return read_manifests(str(path), "shop", **options)


def refused(tmp_path, text: str, **options) -> ManifestError:
    with pytest.raises(ManifestError) as caught:
        read(tmp_path, text, **options)
    return caught.value


def config(name: str, body: str = "") -> str:
    return f"apiVersion: v1\nkind: ConfigMap\nmetadata:\n  name: {name}\n{body}"


@pytest.mark.parametrize(
    ("text", "value"),
    [
        ("on", "on"),
        ("yes", "yes"),
        ("true", True),
        ("2026-01-01", "2026-01-01"),
        ("12:30:45", "12:30:45"),
        ("1_000", "1_000"),
        ("0644", 420),
        ("0x1f", 31),
        ("1e3", 1000),
        ("1.0", 1),
        ("1.5", 1.5),
        ("1.2.3", "1.2.3"),
        ("08", "08"),
        ('"5"', "5"),
        ("-7", -7),
    ],
)
def test_scalars_are_read_as_kubectl_reads_them(tmp_path, text, value):
    found = read(tmp_path, config("a", f"data: {{x: {text}}}\n")).objects[0]
    assert found["data"]["x"] == value
    assert type(found["data"]["x"]) is type(value)


def test_a_null_field_is_an_absent_field(tmp_path):
    found = read(tmp_path, config("a", "  labels:\ndata: {x: null, y: v}\n"))
    assert found.objects[0]["metadata"] == {"name": "a", "namespace": "shop"}
    assert found.objects[0]["data"] == {"y": "v"}


def test_a_folder_is_read_in_order_and_lists_are_expanded(tmp_path):
    (tmp_path / "sub").mkdir()
    (tmp_path / "b.yml").write_text(config("b"))
    (tmp_path / "sub" / "c.json").write_text(
        '{"apiVersion":"v1","kind":"List","items":['
        '{"apiVersion":"v1","kind":"ConfigMap","metadata":{"name":"c"}}]}'
    )
    (tmp_path / "notes.txt").write_text("not a manifest")
    (tmp_path / "a.yaml").write_text(config("a") + "---\n---\n" + config("a2"))
    names = [
        item["metadata"]["name"]
        for item in read_manifests(str(tmp_path), "shop").objects
    ]
    assert names == ["a", "a2", "b", "c"]


def test_a_chart_is_not_manifests(tmp_path):
    (tmp_path / "Chart.yaml").write_text("name: shop\n")
    with pytest.raises(ManifestError, match="helm template") as caught:
        read_manifests(str(tmp_path), "shop")
    assert caught.value.code == "manifests-unreadable"


def test_every_private_value_is_taken_out(tmp_path):
    text = """
apiVersion: v1
kind: Secret
metadata:
  name: db
  annotations:
    kubectl.kubernetes.io/last-applied-configuration: '{"data":"top-secret"}'
data: {user: YWRtaW4=}
stringData: {password: top-secret, "a/b": top-secret}
---
apiVersion: apps/v1
kind: Deployment
metadata: {name: web}
spec:
  template:
    spec:
      containers:
        - name: web
          env: [{name: API_TOKEN, value: top-secret}, {name: MODE, value: blue}]
---
apiVersion: v1
kind: ConfigMap
metadata: {name: app}
data: {smtp_password: top-secret, mode: blue}
"""
    found = read(tmp_path, text)
    assert "top-secret" not in repr(found)
    assert "YWRtaW4=" not in str(found.objects)
    assert [[item.pointer for item in fields] for fields in found.private] == [
        ["/data/a~1b", "/data/password", "/data/user"],
        ["/spec/template/spec/containers/0/env/0/value"],
        ["/data/smtp_password"],
    ]
    assert set(found.values.values()) == {
        "top-secret",
        "YWRtaW4=",
        base64.b64encode(b"top-secret").decode(),
    }
    # Nothing is left that the public view would hide.
    for manifest in found.objects:
        shown = str(public_manifest(manifest)[0])
        assert str(manifest).replace("<private>", "<redacted>") == shown


def test_the_digest_does_not_depend_on_private_values(tmp_path):
    text = "apiVersion: v1\nkind: Secret\nmetadata: {name: a}\nstringData: {k: %s}\n"
    assert read(tmp_path, text % "one").digest == read(tmp_path, text % "two").digest


@pytest.mark.parametrize(
    "text",
    [
        "a: [secret-word",
        "- just\n- a list\n",
        "kind: ConfigMap\nmetadata: {name: a}\n",
        "apiVersion: v1\nkind: Pod\nmetadata: {generateName: a-}\n",
        config("a") + "---\n" + config("a"),
        "apiVersion: v1\nkind: Secret\nmetadata: {name: a}\ndata: {k: 'secret-word!'}\n",
        "apiVersion: v1\nkind: Secret\nmetadata: {name: a}\nstringData: {k: 5}\n",
    ],
)
def test_invalid_input_is_refused_without_quoting_it(tmp_path, text):
    error = refused(tmp_path, text)
    assert error.code == "manifests-invalid"
    assert "secret-word" not in str(error)


@pytest.mark.parametrize("text", ["", "---\n---\n", "# only a comment\n"])
def test_an_empty_input_is_refused(tmp_path, text):
    assert refused(tmp_path, text).code == "manifests-empty"


def hook(value: str) -> str:
    return config("h", f"  annotations: {{helm.sh/hook: '{value}'}}\n")


@pytest.mark.parametrize("value", ["pre-install", "test,post-upgrade", "new-kind", ""])
def test_hooks_the_app_may_need_stop_the_plan(tmp_path, value):
    both = config("a") + "---\n" + hook(value)
    assert refused(tmp_path, both).code == "manifests-hooks"
    assert len(read(tmp_path, both, skip_hooks=True).objects) == 1


@pytest.mark.parametrize("value", ["test", "pre-delete, post-delete", "post-rollback"])
def test_other_hooks_are_left_out(tmp_path, value):
    found = read(tmp_path, config("a") + "---\n" + hook(value))
    assert len(found.objects) == len(found.never_run) == 1
    assert found.left_out == ()


def test_only_hooks_is_an_empty_input(tmp_path):
    assert refused(tmp_path, hook("test")).code == "manifests-empty"


def test_a_cluster_scoped_object_is_marked_with_the_namespace(tmp_path):
    text = """
apiVersion: scheduling.k8s.io/v1
kind: PriorityClass
metadata: {name: high, namespace: ignored}
value: 1
---
apiVersion: rbac.authorization.k8s.io/v1
kind: ClusterRole
metadata: {name: reader}
rules: []
"""
    high, reader = read(tmp_path, text).objects
    assert high["metadata"] == {
        "name": "high",
        "annotations": {"piceli.io/namespace": "shop"},
    }
    assert "namespace" not in reader["metadata"]
