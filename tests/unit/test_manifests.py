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


THING = "apiVersion: example.org/v1\nkind: Thing\nmetadata: {name: a}\n"


def config(name: str, body: str = "") -> str:
    return f"apiVersion: v1\nkind: ConfigMap\nmetadata:\n  name: {name}\n{body}"


#: What ``kubectl annotate --local -o json`` (1.36.3) makes of each value.
KUBECTL = {
    **dict.fromkeys(("y", "Y", "yes", "Yes", "YES", "on", "On", "true", "True"), True),
    **dict.fromkeys(("n", "no", "off", "OFF", "false"), False),
    **{"08": 8, "010": 8, "0o644": 420, "0644": 420, "0777": 511, "0o9": "0o9"},
    **{"1_000": 1000, "1_0.5": 10.5, "0b11": 3, "0x1F": 31, "0x1_F": 31, "1_": 1},
    **{"-5": -5, "+5": 5, "-010": -8, "-0b11": -3, "-0x1F": -31, "-0o7": -7},
    **{"1e3": 1000, "1E+3": 1000, "1.e3": 1000, "1.0": 1, "5.": 5, "1.5": 1.5},
    **{".5": 0.5, "08.5": 8.5, "1e-7": 1e-07, "1e400": "1e400", "1e3.5": "1e3.5"},
    **{"0x": "0x", "0b": "0b", "_1": "_1", "NaN": "NaN", "inf": "inf", "=": "="},
    **{"12:30": "12:30", "190:20:30.15": "190:20:30.15", "1.2.3": "1.2.3"},
    **{"2026-01-01": "2026-01-01", "<<": "<<", '"5"': "5", '"yes"': "yes"},
    **{"2026-01-01T10:00:00Z": "2026-01-01T10:00:00Z", "!!str 5": "5", "!!float 5": 5},
}


@pytest.mark.parametrize(("text", "value"), KUBECTL.items())
def test_scalars_are_read_as_kubectl_reads_them(tmp_path, text, value):
    found = read(tmp_path, THING + f"spec: {{x: {text}}}\n").objects[0]
    assert found["spec"]["x"] == value
    assert type(found["spec"]["x"]) is type(value)


def test_keys_and_merges_are_read_as_kubectl_reads_them(tmp_path):
    text = "spec: {yes: 1, 2: a, 1.5: b, 0o7: c, b: &b {x: 1}, c: {<<: *b, k: 2}}\n"
    assert read(tmp_path, THING + text).objects[0]["spec"] == {
        **{"true": 1, "2": "a", "1.5": "b", "7": "c"},
        **{"b": {"x": 1}, "c": {"x": 1, "k": 2}},
    }


def test_json_may_be_indented_with_tabs(tmp_path):
    one = '{\n\t"apiVersion": "v1",\n\t"kind": "ConfigMap",\n\t"metadata": {"name": "%s"}}'
    assert len(read(tmp_path, one % "a" + "\n" + one % "b").objects) == 2


@pytest.mark.parametrize(
    ("body", "where"),
    [
        (
            "data: {mode: on}\n",
            "ConfigMap/a: must be text, so put it in quotes: /data/mode",
        ),
        ("  labels: {port: 80}\n", "/metadata/labels/port"),
        ("  annotations: secret-word\n", "/metadata/annotations"),
    ],
)
def test_what_must_be_text_is_refused_before_the_api_server_does(tmp_path, body, where):
    error = refused(tmp_path, config("a", body))
    assert error.code == "manifests-invalid"
    assert where in str(error)
    assert "secret-word" not in str(error)


def test_a_variable_must_be_text(tmp_path):
    env = "[{name: A, value: '1'}, {name: B, value: 5}, {name: C}]"
    text = f"""
apiVersion: v1
kind: Pod
metadata: {{name: a}}
spec: {{containers: [{{name: c, env: {env}}}]}}
"""
    error = refused(tmp_path, text)
    assert str(error).endswith("in quotes: /spec/containers/0/env/1/value")


def test_hidden_files_and_the_state_folder_are_not_input(tmp_path):
    (tmp_path / "a.yaml").write_text(config("a"))
    for folder in (".piceli/shop", "state"):
        (tmp_path / folder).mkdir(parents=True)
        (tmp_path / folder / "apply.json").write_text('{"schema": "x"}')
    found = read_manifests(str(tmp_path), "shop", state_dir=tmp_path / "state")
    assert len(found.objects) == 1


@pytest.mark.parametrize(
    ("name", "value", "private"),
    [
        ("PGPASSWORD", "x", True),
        ("DB_PASS", "x", True),
        ("MYSQL_PWD", "x", True),
        ("API_KEY", "x", True),
        ("apiKey", "x", True),
        ("REDISCLI_AUTH", "x", True),
        ("DB_PASSWORDS", "x", True),
        ("DB_PASSWORD", "/aB3xY9zz+Q", True),
        ("DATABASE_URL", "postgres://app:x@db/shop", True),
        ("DATABASE_URL", "postgres://app:$(DB_PASSWORD)@db/shop", False),
        ("DATABASE_URL", "postgres://db/shop", False),
        ("PGPASSWORD", "$(OTHER)", False),
        ("API_KEY", "/var/run/secrets/key", False),
        ("PASSWORD_FILE", "/secret", False),
        ("AUTH_URL", "https://example.org", False),
        ("COMPASS", "north", False),
        ("PARTITION_KEY", "id", False),
    ],
)
def test_usual_names_of_private_values(tmp_path, name, value, private):
    text = f"""
apiVersion: v1
kind: Pod
metadata: {{name: a}}
spec: {{containers: [{{name: c, env: [{{name: {name}, value: '{value}'}}]}}]}}
---
""" + config("b", f"data: {{{name}: '{value}'}}\n")
    found = read(tmp_path, text)
    assert [len(fields) for fields in found.private] == [private, private]


def test_a_null_field_is_an_absent_field(tmp_path):
    found = read(tmp_path, config("a", "  labels:\ndata: {gone: null, kept: v}\n"))
    assert found.objects[0]["metadata"] == {"name": "a", "namespace": "shop"}
    assert found.objects[0]["data"] == {"kept": "v"}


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
        THING + "spec: {k: !!int secret-word}\n",
        THING + "spec: {k: !!bool secret-word}\n",
        THING + "spec: {k: !!timestamp secret-word}\n",
        THING + "spec: {k: !!binary secret-word}\n",
        THING + "spec: {k: .inf}\n",
        THING + "spec: &a {b: *a}\n",
        '{"kind": "secret-word", }',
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
