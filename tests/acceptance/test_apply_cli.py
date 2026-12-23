"""Acceptance: ``piceli apply`` plans, approves and applies plain manifests."""

from __future__ import annotations

import base64
import json
import textwrap
from pathlib import Path

import pytest
from typer.testing import CliRunner

from piceli.k8s.cli import app
from tests.acceptance.fake_api import TARGET, manifest, serve

PASSWORD = "hunter2-do-not-print"

SHOP = f"""
apiVersion: v1
kind: ConfigMap
metadata:
  name: settings
data:
  mode: "on"
  opens: 12:30
  since: 2026-01-01
---
apiVersion: v1
kind: Secret
metadata:
  name: db
stringData:
  password: {PASSWORD}
---
apiVersion: apps/v1
kind: Deployment
metadata:
  name: web
spec:
  replicas: 1
  selector: {{matchLabels: {{app: web}}}}
  template:
    metadata:
      labels: {{app: web}}
      annotations:
    spec:
      containers:
        - name: web
          image: example.org/web:1
          env:
            - {{name: DB_PASSWORD, value: {PASSWORD}}}
            - name: OTHER
              valueFrom: {{secretKeyRef: {{name: db, key: password}}}}
"""


class Shop:
    """One input file and one fake cluster."""

    def __init__(self, api, folder: Path) -> None:
        self.api = api
        self.folder = folder
        self.file = folder / "shop.yaml"
        self.output = ""

    def write(self, text: str) -> None:
        self.file.write_text(text)

    def run(self, *args: str, source: str | None = None, stdin: str | None = None):
        result = CliRunner().invoke(
            app,
            [
                "apply",
                source or str(self.file),
                "--name=shop",
                f"--namespace={TARGET.namespace}",
                f"--kubeconfig={self.folder / 'kubeconfig'}",
                "--context=fake",
                "--transport=loopback-http",
                f"--state-dir={self.folder / 'state'}",
                *args,
            ],
            input=stdin,
        )
        self.output = result.output + result.stderr
        assert PASSWORD not in self.output
        assert base64.b64encode(PASSWORD.encode()).decode() not in self.output
        assert result.stdout.strip(), (self.output, result.exception)
        return result.exit_code, json.loads(result.stdout)

    def release(self, *args: str):
        result = CliRunner().invoke(
            app,
            ["release", *args, "--spec", str(self.folder / "state" / "apply.json")],
        )
        self.output = result.output + result.stderr
        return result.exit_code, json.loads(result.stdout)

    def deploy(self, *flags: str) -> dict:
        code, planned = self.run("--plan", *flags)
        assert code == 0, self.output
        code, done = self.run("--approve", planned["plan_hash"])
        assert code == 0, self.output
        return planned

    def live(self, kind: str, name: str) -> dict:
        return self.api.objects[(kind, name)]

    def changes(self) -> list[dict]:
        return [
            request
            for request in self.api.requests
            if request["method"] in {"POST", "PATCH", "DELETE"}
            and request["query"].get("dryRun") != ["All"]
        ]


@pytest.fixture
def shop(tmp_path):
    with serve() as (api, url):
        (tmp_path / "kubeconfig").write_text(
            textwrap.dedent(
                f"""
                apiVersion: v1
                kind: Config
                current-context: must-not-be-used
                clusters:
                - name: fake
                  cluster: {{server: "{url}"}}
                users:
                - name: nobody
                  user: {{}}
                contexts:
                - name: fake
                  context: {{cluster: fake, user: nobody}}
                """
            )
        )
        shop = Shop(api, tmp_path)
        shop.write(SHOP)
        yield shop


def test_plan_approve_and_a_second_run_that_changes_nothing(shop):
    code, planned = shop.run("--plan")
    assert code == 0, shop.output
    assert planned["state"] == "planned"
    assert planned["summary"] == {"create": 3}
    assert "Secret/db /data/password" in shop.output
    assert shop.changes() == []

    code, done = shop.run("--approve", planned["plan_hash"])
    assert code == 0, shop.output
    assert done["state"] == "succeeded"
    # Read as kubectl reads it: text stays text.
    assert shop.live("ConfigMap", "settings")["data"] == {
        "mode": "on",
        "opens": "12:30",
        "since": "2026-01-01",
    }
    stored = shop.live("Secret", "db")["data"]["password"]
    assert base64.b64decode(stored).decode() == PASSWORD
    env = shop.live("Deployment", "web")["spec"]["template"]["spec"]["containers"][0]
    assert env["env"][0]["value"] == PASSWORD

    before = len(shop.changes())
    code, again = shop.run()
    assert code == 0, shop.output
    assert again["changed"] is False
    assert again["summary"] == {"no-op": 3}
    assert len(shop.changes()) == before


def test_without_a_flag_it_asks_and_changes_nothing(shop):
    code, answer = shop.run()
    assert code == 3
    assert answer["state"] == "approval-required"
    assert shop.changes() == []


def test_an_input_that_changed_after_the_plan_is_refused(shop):
    _, planned = shop.run("--plan")
    other = SHOP.replace("web:1", "web:2").replace(PASSWORD, "another-password")
    shop.write(other)
    code, refused = shop.run("--approve", planned["plan_hash"])
    assert code == 2
    assert refused["reason"] == "manifests-changed"
    assert "Deployment/web /spec/template/spec/containers/0/image" in refused["changed"]
    assert "Secret/db /data/password" in refused["changed"]
    assert "another-password" not in shop.output
    assert shop.changes() == []

    shop.write(SHOP)
    code, _ = shop.run("--approve", planned["plan_hash"])
    assert code == 0, shop.output


def test_an_object_that_changed_after_the_plan_stops_every_write(shop):
    shop.deploy()
    shop.write(SHOP.replace('"on"', '"off"').replace("web:1", "web:2"))
    _, planned = shop.run("--plan")
    before = len(shop.changes())
    live = json.loads(json.dumps(shop.live("Deployment", "web")))
    live["spec"]["replicas"] = 5
    shop.api.put(live)
    code, refused = shop.run("--approve", planned["plan_hash"])
    assert code != 0, shop.output
    assert len(shop.changes()) == before, refused
    assert "/web changed in the cluster after the plan; nothing was written" in (
        shop.output
    )

    # Nor does a resume write what the approval refused.
    code, _ = shop.release("resume")
    assert code != 0
    assert len(shop.changes()) == before

    # A new plan shows the change, and goes through.
    shop.deploy()
    assert shop.live("Deployment", "web")["spec"]["replicas"] == 1


def test_standard_input(shop):
    code, planned = shop.run("--plan", source="-", stdin=SHOP)
    assert code == 0, shop.output
    code, _ = shop.run("--approve", planned["plan_hash"], source="-", stdin=SHOP)
    assert code == 0, shop.output


def test_an_empty_input_is_refused(shop):
    shop.deploy()
    before = len(shop.changes())
    code, refused = shop.run("--plan", "--prune", source="-", stdin="")
    assert code == 2
    assert refused["reason"] == "manifests-empty"
    assert len(shop.changes()) == before


def test_approve_takes_no_planning_flags(shop):
    _, planned = shop.run("--plan")
    code, refused = shop.run("--approve", planned["plan_hash"], "--prune")
    assert code == 2
    assert refused["reason"] == "approve-with-planning-flags"


HOOK = """
---
apiVersion: batch/v1
kind: Job
metadata:
  name: migrate
  annotations: {helm.sh/hook: "%s"}
spec:
  template: {spec: {restartPolicy: Never, containers: [{name: m, image: example.org/m:1}]}}
"""


def test_install_hooks_stop_the_plan_until_they_are_skipped(shop):
    shop.write(SHOP + HOOK % "pre-install,pre-upgrade")
    code, refused = shop.run("--plan")
    assert code == 2
    assert refused["reason"] == "manifests-hooks"
    assert refused["hooks"] == ["Job/migrate (pre-install, pre-upgrade)"]

    code, planned = shop.run("--plan", "--skip-hooks")
    assert code == 0, shop.output
    assert "left out: Job/migrate" in shop.output
    code, _ = shop.run("--approve", planned["plan_hash"])
    assert code == 0, shop.output
    assert ("Job", "migrate") not in shop.api.objects


def test_skipped_hooks_are_part_of_the_hash(shop):
    shop.write(SHOP + HOOK % "pre-install")
    _, planned = shop.run("--plan", "--skip-hooks")
    shop.write(SHOP)
    code, refused = shop.run("--approve", planned["plan_hash"])
    assert code == 2
    assert refused["reason"] == "manifests-changed"


def test_test_hooks_are_left_out_and_listed(shop):
    shop.write(SHOP + HOOK % "test")
    code, planned = shop.run("--plan")
    assert code == 0, shop.output
    assert planned["summary"] == {"create": 3}
    assert "left out: Job/migrate (test)" in shop.output
    # Charts name test pods at random: another render is still the same plan.
    shop.write(SHOP + (HOOK % "test").replace("migrate", "migrate-x7f2q"))
    code, _ = shop.run("--approve", planned["plan_hash"])
    assert code == 0, shop.output


@pytest.mark.parametrize(
    ("marks", "tool"),
    [
        ({"annotations": {"argocd.argoproj.io/tracking-id": "shop:v1"}}, "Argo CD"),
        ({"labels": {"kustomize.toolkit.fluxcd.io/name": "apps"}}, "Flux"),
        ({"labels": {"helm.toolkit.fluxcd.io/name": "shop"}}, "Flux"),
    ],
)
def test_an_object_a_gitops_tool_owns_is_refused_with_no_override(shop, marks, tool):
    live = manifest("ConfigMap", "settings", value="blue")
    live["metadata"].update(marks)
    shop.api.put(live)
    for flags in (
        (),
        ("--adopt=ConfigMap/settings",),
        ("--replace=ConfigMap/settings",),
    ):
        code, refused = shop.run("--plan", *flags)
        assert code == 2
        assert refused["reason"] == "owned-by-gitops", shop.output
        assert tool in refused["message"]
        assert "--adopt" not in refused["message"]
    assert shop.changes() == []


def test_an_object_helm_owns_needs_adopt_and_warns(shop):
    shop.api.field_ownership = True
    live = manifest("ConfigMap", "settings", value="blue")
    live["metadata"]["annotations"] = {"meta.helm.sh/release-name": "old-shop"}
    shop.api.put(live, managers=[("helm", "Update", live)])
    code, refused = shop.run("--plan")
    assert code == 2
    assert refused["reason"] == "owned-by-helm"
    assert "old-shop" in refused["message"]
    assert "--adopt ConfigMap/settings" in refused["message"]

    shop.deploy("--adopt=ConfigMap/settings")
    assert shop.live("ConfigMap", "settings")["data"]["mode"] == "on"
    assert "value" not in shop.live("ConfigMap", "settings")["data"]


def test_an_unowned_object_needs_adopt(shop):
    shop.api.put(manifest("ConfigMap", "settings", value="blue"))
    code, refused = shop.run("--plan")
    assert code == 2
    assert refused["reason"] == "resource-requires-adoption"


def test_a_changed_secret_needs_its_name(shop):
    shop.deploy()
    before = len(shop.changes())
    shop.write(SHOP.replace(PASSWORD, "another-password"))
    code, refused = shop.run("--plan")
    assert code == 2
    assert refused["reason"] == "secret-update-required"
    assert refused["secret"] == "db"
    assert "--update-secret db" in refused["message"]
    assert "another-password" not in shop.output
    assert len(shop.changes()) == before

    code, planned = shop.run("--plan", "--update-secret=db")
    assert code == 0, shop.output
    assert "writes new values into this Secret" in shop.output
    assert "another-password" not in shop.output
    code, _ = shop.run("--approve", planned["plan_hash"])
    assert code == 0, shop.output
    stored = shop.live("Secret", "db")["data"]["password"]
    assert base64.b64decode(stored) == b"another-password"

    code, again = shop.run()
    assert again["changed"] is False, shop.output


def test_update_secret_drops_a_key_that_left_the_input(shop):
    shop.write(SHOP.replace("stringData:", "stringData:\n  extra: gone-soon"))
    shop.deploy()
    assert "extra" in shop.live("Secret", "db")["data"]
    shop.write(SHOP)
    shop.deploy("--update-secret=db")
    assert set(shop.live("Secret", "db")["data"]) == {"password"}


def test_update_secret_must_name_a_secret_in_the_input(shop):
    code, refused = shop.run("--plan", "--update-secret=typo")
    assert code == 2
    assert refused["reason"] == "update-secret-entry-not-declared"


def without(kind: str) -> str:
    return "\n---\n".join(
        part for part in SHOP.split("\n---\n") if f"kind: {kind}" not in part
    )


def test_what_left_the_input_is_kept_and_listed_unless_pruned(shop):
    shop.deploy()
    shop.write(without("ConfigMap"))
    code, planned = shop.run("--plan")
    assert code == 0, shop.output
    assert [item["name"] for item in planned["dropped"]] == ["settings"]
    assert "no longer in the input, kept: ConfigMap/settings" in shop.output
    shop.run("--approve", planned["plan_hash"])
    assert ("ConfigMap", "settings") in shop.api.objects

    planned = shop.deploy("--prune")
    assert planned["summary"]["delete"] == 1
    assert ("ConfigMap", "settings") not in shop.api.objects


def test_prune_never_deletes_a_secret_or_a_kept_object(shop):
    kept = SHOP.replace(
        "  name: settings",
        "  name: settings\n  annotations: {helm.sh/resource-policy: keep}",
    )
    shop.write(kept)
    shop.deploy()
    shop.write("\n---\n".join(p for p in SHOP.split("\n---\n") if "Deployment" in p))
    planned = shop.deploy("--prune")
    assert "delete" not in planned["summary"]
    assert ("ConfigMap", "settings") in shop.api.objects
    assert ("Secret", "db") in shop.api.objects


@pytest.mark.parametrize(
    ("annotation", "tool"),
    [
        ("argocd.argoproj.io/tracking-id", "Argo CD (application other)"),
        ("meta.helm.sh/release-name", "Helm (release other)"),
    ],
)
def test_prune_keeps_what_another_tool_manages_by_now(shop, annotation, tool):
    shop.deploy()
    live = json.loads(json.dumps(shop.live("ConfigMap", "settings")))
    live["metadata"]["annotations"][annotation] = "other"
    shop.api.put(live)
    shop.write(without("ConfigMap"))
    planned = shop.deploy("--prune")
    assert "delete" not in planned["summary"]
    assert planned["kept_orphaned"] == []
    assert f"kept: ConfigMap/settings ({tool} manages it now)" in shop.output or (
        planned["dropped"][0]["managed_by"] == tool
    )
    assert ("ConfigMap", "settings") in shop.api.objects


def test_adopting_never_prints_the_copy_kubectl_keeps(shop):
    """``kubectl apply`` stores the whole object, values included, in an
    annotation of the live object."""
    shop.deploy()
    for kind, name in (("Secret", "db"), ("Deployment", "web")):
        live = json.loads(json.dumps(shop.live(kind, name)))
        live["metadata"]["annotations"] = {
            "kubectl.kubernetes.io/last-applied-configuration": json.dumps(live)
        }
        live["metadata"]["labels"] = {}
        shop.api.put(live)
    shop.write(SHOP.replace("  name: ", "  labels: {team: a}\n  name: "))
    code, _ = shop.run("--plan", "--adopt=Secret/db", "--adopt=Deployment/web")
    assert code == 0, shop.output  # run() checks that no value was printed
    assert "last-applied" not in shop.output


def test_variables_with_other_usual_names_stay_private(shop):
    shop.write(SHOP.replace("DB_PASSWORD", "PGPASSWORD"))
    shop.deploy()
    shop.write(
        SHOP.replace("DB_PASSWORD", "PGPASSWORD").replace(
            f"value: {PASSWORD}", "value: another-password"
        )
    )
    shop.deploy()
    assert "another-password" not in shop.output
    # A variable that left the input was private too.
    shop.write(SHOP.replace(f"- {{name: DB_PASSWORD, value: {PASSWORD}}}\n", ""))
    shop.run("--plan")
    assert "another-password" not in shop.output


def test_the_folder_with_the_history_can_be_the_input(shop, monkeypatch):
    monkeypatch.chdir(shop.folder)
    code, planned = shop.run("--plan", source=".")
    assert code == 0, shop.output
    code, _ = shop.run("--approve", planned["plan_hash"], source=".")
    assert code == 0, shop.output


def test_a_rollback_keeps_the_values_a_secret_has_now(shop):
    shop.deploy()
    shop.write(
        SHOP.replace(f"password: {PASSWORD}", "password: another-password").replace(
            "web:1", "web:2"
        )
    )
    shop.deploy("--update-secret=db")
    code, planned = shop.release("rollback", "previous")
    assert code == 3, shop.output
    assert planned["kept_secrets"] == ["db"]
    assert "secret db: keeps the values it has now" in shop.output
    code, _ = shop.release("rollback", "previous", "--approve", planned["plan_hash"])
    assert code == 0, shop.output
    pod = shop.live("Deployment", "web")["spec"]["template"]["spec"]
    assert pod["containers"][0]["image"] == "example.org/web:1"
    stored = shop.live("Secret", "db")["data"]["password"]
    assert base64.b64decode(stored) == b"another-password"
    code, _ = shop.release("status")
    assert code == 0, shop.output


def test_prune_leaves_other_names_alone(shop):
    shop.api.put(manifest("ConfigMap", "someone-elses", value="blue"))
    shop.deploy("--prune")
    assert ("ConfigMap", "someone-elses") in shop.api.objects


def test_an_object_in_another_namespace_is_refused(shop):
    shop.write(SHOP.replace("  name: settings", "  name: settings\n  namespace: other"))
    code, refused = shop.run("--plan")
    assert code == 2
    assert refused["reason"] == "manifests-namespace"
    assert refused["objects"] == ["ConfigMap/settings in other"]


@pytest.mark.parametrize("kind", ["Namespace", "CustomResourceDefinition"])
def test_cluster_wide_kinds_are_refused(shop, kind):
    extra = f"\n---\napiVersion: v1\nkind: {kind}\nmetadata: {{name: extra}}\n"
    shop.write(SHOP + extra)
    code, refused = shop.run("--plan")
    assert code == 2
    assert refused["reason"] == "manifests-cluster-kind"


@pytest.mark.parametrize("reached", [False, True])
def test_an_interrupted_run_resumes(shop, monkeypatch, reached):
    """Killed before the Deployment's write, or before its answer came back."""
    from piceli.k8s.ops.kubernetes_provider import KubernetesProvider

    _, planned = shop.run("--plan")
    write = KubernetesProvider.write

    def dies(self, identity, *args, **kwargs):
        if identity.kind == "Deployment" and bool(kwargs.get("dry_run")) != reached:
            if reached:
                write(self, identity, *args, **kwargs)
            raise KeyboardInterrupt
        return write(self, identity, *args, **kwargs)

    monkeypatch.setattr(KubernetesProvider, "write", dies)
    with pytest.raises(AssertionError):  # nothing was printed: the run died
        shop.run("--approve", planned["plan_hash"])
    assert ("Secret", "db") in shop.api.objects
    assert (("Deployment", "web") in shop.api.objects) is reached
    monkeypatch.undo()

    code, done = shop.release("resume")
    assert code == 0, shop.output
    assert done["state"] == "succeeded"
    assert ("Deployment", "web") in shop.api.objects
    _, again = shop.run()
    assert again["changed"] is False


def test_release_commands_reach_it_and_roll_back(shop):
    first = shop.deploy()
    shop.write(SHOP.replace("web:1", "web:2"))
    shop.deploy()
    code, status = shop.release("status")
    assert code == 0, shop.output
    code, planned = shop.release("rollback", "previous")
    assert code == 3, shop.output
    assert planned["release"] == first["release"]
    code, _ = shop.release("rollback", "previous", "--approve", planned["plan_hash"])
    assert code == 0, shop.output
    pod = shop.live("Deployment", "web")["spec"]["template"]["spec"]
    assert pod["containers"][0]["image"] == "example.org/web:1"

    code, refused = shop.release("plan")
    assert code == 2
    assert refused["reason"] == "manifests-required"


def test_a_local_run_is_refused_when_the_cluster_holds_the_history(shop):
    code, planned = shop.run("--plan", "--state=cluster")
    assert code == 0, shop.output
    code, _ = shop.run("--approve", planned["plan_hash"], "--state=cluster")
    assert code == 0, shop.output
    code, refused = shop.run("--plan", f"--state-dir={shop.folder / 'other'}")
    assert code == 2
    assert refused["reason"] == "apply-state-in-cluster"


def test_an_earlier_input_brings_its_secret_back_with_update_secret(shop):
    shop.deploy()
    newer = SHOP.replace(f"password: {PASSWORD}", "password: newer")
    shop.write(newer)
    shop.deploy("--update-secret=db")
    shop.write(SHOP)
    code, refused = shop.run("--plan")
    assert code == 2
    assert refused["reason"] == "secret-update-required"
    shop.deploy("--update-secret=db")
    stored = shop.live("Secret", "db")["data"]["password"]
    assert base64.b64decode(stored).decode() == PASSWORD


def test_a_field_name_cannot_rewrite_the_plan(shop):
    shop.deploy()
    shop.write(SHOP.replace('mode: "on"', '"mo\\e[1A\\nplan hash: x": "on"'))
    code, _ = shop.run("--plan")
    assert code == 0, shop.output
    assert "\x1b" not in shop.output
    assert "\nplan hash: x" not in shop.output


def test_two_objects_of_one_kind_and_name_show_their_own_changes(capsys):
    from types import SimpleNamespace

    from piceli.k8s.cli.release import _describe_plan

    actions, diffs = [], []
    for version in ("example.org/v1", "example.com/v1"):
        # Stored plans come back with their fields in another order.
        actions.append(
            {"resource": {"name": "a", "kind": "Shop", "api_version": version}}
        )
        diffs.append(
            {
                "resource": {"api_version": version, "kind": "Shop", "name": "a"},
                "changes": [
                    {"path": f"/{version[:11]}", "op": "add", "before": 0, "after": 1}
                ],
                "not_compared": [],
            }
        )
    shown = {"operation": "apply", "kind": "Shop", "name": "a"}
    report = {
        "actions": [shown, shown],
        "diffs": diffs,
        "drift": [],
        "adopt_not_needed": [],
        "authorized": {},
    }
    _describe_plan(
        SimpleNamespace(
            to_dict=lambda: report,
            plan={"actions": actions},
            counts={"apply": 2},
            release="shop",
            mode="create",
            intent="apply",
            secret_adoptions=[],
            secrets={},
            plan_hash="0" * 64,
            expires_at="soon",
        ),
        "spec",
        "apply",
    )
    text = capsys.readouterr().err
    assert text.index("/example.org") < text.index("/example.com")
