"""The GitOps controller's age identity (0.109.0): a composition's ``Sops(...)``
sources decrypt in the cluster.

The Deployment always mounts the Secret ``piceli-sops-age`` (optional) and
sets ``SOPS_AGE_KEY_FILE``; ``gitops enable`` writes that Secret from the
local credential ``<cluster>-gitops-age`` when it is stored. Its value never
appears in a plan, its hash input, the JSON output or a message.
"""

from __future__ import annotations

import base64
import json
from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from typer.testing import CliRunner

from piceli.gitops.config import ControllerConfig
from piceli.gitops.install import (
    NAME,
    SOPS_AGE_DIR,
    SOPS_AGE_KEY,
    SOPS_AGE_KEY_FILE,
    SOPS_AGE_SECRET,
    InstallPlan,
    InstallSettings,
    ObjectPlan,
    redacted,
    render_controller,
    render_sops_age_secret,
)
from piceli.infra.machines.credentials import save_credential
from piceli.k8s.cli import app
from piceli.k8s.cli.gitops import declares_sops, sops_age_secret
from piceli.pipeline import Sops
from piceli.testing import FakeAPI, fake_cluster, write_kubeconfig

IMAGE = "registry.example.com/piceli@sha256:" + "a" * 64
ROOT = Path(__file__).resolve().parents[2]
#: Not a real key: the shape of one, so a leak is easy to spot.
IDENTITY = "AGE-SECRET-KEY-1" + "Q" * 58
OTHER = "AGE-SECRET-KEY-1" + "Z" * 58
#: The example composition's home cluster.
CLUSTER = "my-cluster"


def _encoded(identity: str) -> str:
    return base64.b64encode((identity + "\n").encode()).decode()


def _leaks(text: str, identity: str = IDENTITY) -> bool:
    return identity in text or _encoded(identity) in text


@pytest.fixture(autouse=True)
def _credentials(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    store = tmp_path / "credentials"
    monkeypatch.setenv("PICELI_CREDENTIALS_DIR", str(store))
    return store


def _pod(objects: list[dict[str, Any]]) -> dict[str, Any]:
    (deployment,) = [item for item in objects if item["kind"] == "Deployment"]
    return deployment["spec"]["template"]["spec"]


# ----------------------------------------------------------------- render
def test_the_controller_mounts_the_identity_optionally_without_one() -> None:
    config = ControllerConfig(
        pipeline="deploy/app.py:pipeline",
        repo="https://example.com/app.git",
        branches=("main",),
    )
    objects = render_controller(
        config, InstallSettings(image=IMAGE, credentials_secret="git-creds")
    )
    # Nothing here holds the identity: only the Deployment refers to it.
    assert not [item for item in objects if item["kind"] == "Secret"]
    pod = _pod(objects)
    volumes = {item["name"]: item for item in pod["volumes"]}
    assert volumes["sops-age"]["secret"] == {
        "secretName": SOPS_AGE_SECRET,
        "defaultMode": 0o400,
        "optional": True,
    }
    # The Git credentials stay the first Secret volume.
    first = next(item for item in pod["volumes"] if "secret" in item)
    assert first["secret"]["secretName"] == "git-creds"
    (container,) = pod["containers"]
    mounts = {item["name"]: item for item in container["volumeMounts"]}
    assert mounts["sops-age"] == {
        "name": "sops-age",
        "mountPath": SOPS_AGE_DIR,
        "readOnly": True,
    }
    assert {"name": "SOPS_AGE_KEY_FILE", "value": SOPS_AGE_KEY_FILE} in container["env"]
    assert f"{SOPS_AGE_DIR}/{SOPS_AGE_KEY}" == SOPS_AGE_KEY_FILE
    assert "SOPS_AGE_KEY" not in {item["name"] for item in container["env"]}


def test_the_secret_holds_the_identity_and_plans_show_only_its_digest() -> None:
    secret = render_sops_age_secret("piceli-system", IDENTITY)
    assert secret["metadata"]["name"] == SOPS_AGE_SECRET
    assert secret["metadata"]["namespace"] == "piceli-system"
    keys = base64.b64decode(secret["data"][SOPS_AGE_KEY]).decode()
    assert keys == IDENTITY + "\n"

    shown = redacted(secret)
    assert not _leaks(json.dumps(shown))
    assert shown["data"][SOPS_AGE_KEY].startswith("sha256:")
    assert secret["data"][SOPS_AGE_KEY] == _encoded(IDENTITY)  # not changed
    config_map = {"kind": "ConfigMap", "metadata": {"name": "c"}, "data": {"a": "b"}}
    assert redacted(config_map) == config_map

    def plan(identity: str) -> InstallPlan:
        item = ObjectPlan("create", render_sops_age_secret("piceli-system", identity))
        return InstallPlan("enable", (item,), "uid-1", {})

    first, second = plan(IDENTITY), plan(OTHER)
    assert first.plan_hash != second.plan_hash  # a new identity is a new plan
    assert first.plan_hash == plan(IDENTITY).plan_hash
    assert not _leaks(json.dumps(first.to_dict()))
    assert not _leaks(repr(first)) and not _leaks(repr(first.objects[0]))


# ------------------------------------------------------- which composition
def _composition(*secrets: Any, cluster: str | None = "web-1") -> Any:
    pipeline = SimpleNamespace(secrets=dict(enumerate(secrets)))
    env = SimpleNamespace(pipeline=pipeline)
    return SimpleNamespace(
        cluster=None if cluster is None else SimpleNamespace(name=cluster),
        environments=(env,),
        placements_of=lambda _env: (),
    )


def test_a_sops_source_is_seen_in_a_pipeline() -> None:
    assert declares_sops(_composition(Sops("secrets/mail.yaml", "password")))
    assert declares_sops(_composition({"type": "sops", "file": "s.yaml"}))
    assert not declares_sops(_composition({"type": "random"}))
    assert not declares_sops(_composition())


def test_without_the_identity_no_secret_and_a_note_only_for_sops_sources(
    capsys: pytest.CaptureFixture[str],
) -> None:
    with_sops = _composition(Sops("secrets/mail.yaml", "password"))
    assert sops_age_secret(with_sops, "piceli-system") == (None, "absent")
    note = capsys.readouterr().err
    assert "note: no web-1-gitops-age identity stored" in note
    assert "piceli secrets age web-1-gitops-age --generate" in note
    assert sops_age_secret(_composition(), "piceli-system") == (None, "absent")
    assert capsys.readouterr().err == ""
    assert sops_age_secret(_composition(cluster=None), "piceli-system") == (
        None,
        "absent",
    )


def test_a_stored_identity_becomes_the_secret(
    capsys: pytest.CaptureFixture[str],
) -> None:
    save_credential("web-1-gitops-age", "age-identity", IDENTITY)
    secret, state = sops_age_secret(_composition(), "shop-system")
    assert state == "present" and secret is not None
    assert (
        secret["metadata"]
        == render_sops_age_secret("shop-system", IDENTITY)["metadata"]
    )
    assert not _leaks(capsys.readouterr().err)


# ------------------------------------------------------- gitops enable (CLI)
@pytest.fixture
def cluster(tmp_path: Path) -> Iterator[tuple[FakeAPI, Path]]:
    api = FakeAPI(namespace="piceli-system")
    with fake_cluster(api) as running:
        yield api, write_kubeconfig(running.url, tmp_path / "kubeconfig")


def _target(kubeconfig: Path) -> list[str]:
    return [
        "--kubeconfig", str(kubeconfig), "--context", "fake",
        "--transport", "loopback-http",
    ]  # fmt: skip


def _enable(kubeconfig: Path, *extra: str) -> Any:
    return CliRunner().invoke(
        app,
        [
            "gitops", "enable", "examples/composition/infra.py",
            "--root", str(ROOT), "--image", IMAGE,
            "--credentials-secret", "git-token", *_target(kubeconfig), *extra,
        ],
    )  # fmt: skip


def _changes(body: dict[str, Any]) -> list[tuple[str, str, str]]:
    return [(c["kind"], c["name"], c["operation"]) for c in body["changes"]]


def test_enable_writes_the_stored_identity_and_never_shows_it(
    cluster: tuple[FakeAPI, Path],
) -> None:
    api, kubeconfig = cluster
    save_credential(f"{CLUSTER}-gitops-age", "age-identity", IDENTITY)
    planned = _enable(kubeconfig)
    assert planned.exit_code == 3, planned.output
    assert not _leaks(planned.stdout) and not _leaks(planned.stderr)
    body = json.loads(planned.stdout)
    assert body["sops_age"] == "present"
    changes = _changes(body)
    assert ("Secret", SOPS_AGE_SECRET, "create") in changes
    kinds = [(kind, name) for kind, name, _ in changes]
    # Created before the Deployment that mounts it.
    assert kinds.index(("Secret", SOPS_AGE_SECRET)) < kinds.index(("Deployment", NAME))
    assert ("Secret", SOPS_AGE_SECRET) not in api.objects  # nothing ran

    done = _enable(kubeconfig, "--approve", body["plan_hash"])
    assert done.exit_code == 0, done.output
    assert not _leaks(done.stdout) and not _leaks(done.stderr)
    stored = api.objects[("Secret", SOPS_AGE_SECRET)]
    assert stored["data"][SOPS_AGE_KEY] == _encoded(IDENTITY)
    again = _enable(kubeconfig)
    assert json.loads(again.stdout)["state"] == "unchanged", again.output

    # A new identity is an `apply` of the Secret, under a new plan hash.
    save_credential(f"{CLUSTER}-gitops-age", "age-identity", OTHER)
    rotated = _enable(kubeconfig)
    assert rotated.exit_code == 3, rotated.output
    assert not _leaks(rotated.output, OTHER) and not _leaks(rotated.output)
    rotated_body = json.loads(rotated.stdout)
    assert ("Secret", SOPS_AGE_SECRET, "apply") in _changes(rotated_body)
    assert rotated_body["plan_hash"] != body["plan_hash"]

    # disable removes it (the local credential keeps it for the next enable).
    removed = CliRunner().invoke(app, ["gitops", "disable", *_target(kubeconfig)])
    assert removed.exit_code == 3, removed.output
    assert ("Secret", SOPS_AGE_SECRET, "delete") in _changes(json.loads(removed.stdout))


def test_enable_without_the_identity_writes_no_secret(
    cluster: tuple[FakeAPI, Path],
) -> None:
    api, kubeconfig = cluster
    planned = _enable(kubeconfig)
    assert planned.exit_code == 3, planned.output
    body = json.loads(planned.stdout)
    assert body["sops_age"] == "absent"
    assert not [c for c in body["changes"] if c["kind"] == "Secret"]
    # The example declares no Sops source: no note.
    assert "gitops-age" not in planned.stderr
    done = _enable(kubeconfig, "--approve", body["plan_hash"])
    assert done.exit_code == 0, done.output
    assert ("Secret", SOPS_AGE_SECRET) not in api.objects
    pod = api.objects[("Deployment", NAME)]["spec"]["template"]["spec"]
    assert any(item["name"] == "sops-age" for item in pod["volumes"])


def test_the_controller_image_pins_sops() -> None:
    """The controller stage installs sops by version and sha256 (the builder
    stage inherits it)."""
    dockerfile = (ROOT / "images" / "Dockerfile").read_text()
    controller = dockerfile.split("FROM controller AS builder")[0]
    assert "ARG SOPS_VERSION=3.13.3" in controller
    assert "ARG SOPS_SHA256_AMD64=" + "e5bec334" in controller
    assert "ARG SOPS_SHA256_ARM64=" + "53b0abac" in controller
    assert (
        "sha256sum -c -; \\\n    install -m 0755 /tmp/sops /usr/local/bin/sops"
        in controller
    )
