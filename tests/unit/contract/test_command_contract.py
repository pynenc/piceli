"""Every command marked ``conforms`` refuses with the documented contract.

For each command, one rejection path runs without a cluster and checks the
machine contract (``docs/agents.md``):

- stdout is exactly one JSON object: ``{"state": "rejected", "reason": <code>,
  "message": <text>, …}``, and ``reason`` is a registered error code;
- the exit status is ``2``;
- stderr is human text only (no JSON object) and names the code.

A command whose contract is ``conforms`` in :data:`piceli.cli_contract.COMMANDS`
must have a case here, so a new command cannot silently skip the contract.
"""

from __future__ import annotations

import io
import json
from collections.abc import Callable
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

from piceli.artifacts import cli as artifacts_cli
from piceli.cli_contract import COMMANDS
from piceli.errors import ERRORS
from piceli.k8s.cli import app

DIGEST = "sha256:" + "a" * 64
Argv = Callable[[Path], list[str]]


@pytest.fixture
def files(tmp_path: Path) -> Path:
    """Inputs that are present but invalid; nothing here reaches a cluster."""
    (tmp_path / "junk").write_text("not { valid ] in any format\n")
    (tmp_path / "bad-release.toml").write_text("surprise = 1\n")
    (tmp_path / "inputs.toml").write_text('[[source]]\nname = "app"\npath = "app"\n')
    (tmp_path / "kubeconfig").write_text("{}\n")
    (tmp_path / "profile.toml").write_text("")
    (tmp_path / "state").mkdir()
    (tmp_path / "state" / "approvals.json").write_text("[]\n")
    return tmp_path


def _release(command: str) -> Argv:
    extra = {
        "rollback": ["previous"],
        "secret show": ["password"],
    }.get(command, [])
    return lambda p: [
        "release",
        *command.split(),
        *extra,
        "--spec",
        str(p / "bad-release.toml"),
    ]


_OBSERVE_FORWARD = ["--user", "me", "--name", "db"]

CASES: dict[str, tuple[Argv, str]] = {
    **{
        f"release {command}": (_release(command), "invalid-release-spec")
        for command in (
            "plan",
            "preview",
            "apply",
            "rollback",
            "resume",
            "stop",
            "status",
            "secret show",
            "diff",
            "check",
            "orphans",
            "retention",
        )
    },
    "apply": (
        lambda p: [
            "apply",
            str(p / "missing.yaml"),
            *("--name", "shop", "--namespace", "shop", "--plan"),
            *("--kubeconfig", str(p / "kubeconfig"), "--context", "none"),
            *("--state-dir", str(p / "state")),
        ],
        "manifests-unreadable",
    ),
    "approve": (
        lambda p: ["approve", str(p / "missing.json"), "--key", str(p / "key")],
        "approval-request-invalid",
    ),
    "mcp": (
        lambda p: [
            *("mcp", "--name", "shop", "--namespace", "shop"),
            *("--kubeconfig", str(p / "kubeconfig"), "--context", "none"),
            *("--approvers", str(p / "missing"), "--state-dir", str(p / "state")),
        ],
        "approvers-invalid",
    ),
    "heavy run": (lambda p: ["heavy", "run"], "heavy-command-empty"),
    "login": (
        lambda p: ["login", "my-cluster", "--kubeconfig", str(p / "missing.yaml")],
        "profile-invalid",
    ),
    "logout": (lambda p: ["logout", "Bad Name"], "profile-invalid"),
    "render": (
        lambda p: ["render", str(p / "missing.py") + ":app"],
        "render-target-invalid",
    ),
    "publish": (
        lambda p: ["publish", str(p / "missing.py") + ":app", "--to", "http://x"],
        "gitops-target-invalid",
    ),
    **{
        f"chart {command}": (
            lambda p, command=command: [
                "chart",
                command,
                str(p / "missing.py") + ":app",
                "--out",
                str(p / "o"),
            ],
            "render-target-invalid",
        )
        for command in ("render", "package", "manifests")
    },
    "chart publish": (
        lambda p: [
            "chart",
            "publish",
            str(p / "missing.py") + ":app",
            "--to",
            "http://x",
        ],
        "chart-target-invalid",
    ),
    **{
        f"state {command}": (
            lambda p, command=command, extra=extra: [
                "state",
                command,
                "--spec",
                str(p / "bad-release.toml"),
                *[str(p / item) if item.endswith(".json") else item for item in extra],
            ],
            "invalid-release-spec",
        )
        for command, extra in (
            ("show", []),
            ("pull", []),
            ("export", ["--out", "export.json"]),
            ("import", ["--in", "export.json"]),
        )
    },
    "status": (
        lambda p: ["status", str(p / "missing-release.toml")],
        "access-target-invalid",
    ),
    "access": (
        lambda p: ["access", str(p / "missing-release.toml")],
        "access-target-invalid",
    ),
    "access ui": (lambda p: ["access", "ui"], "access-ui-target-required"),
    "access stop": (
        lambda p: ["access", "stop", "--stale", str(p / "missing-release.toml")],
        "access-target-invalid",
    ),
    "import yaml": (
        lambda p: ["import", "yaml", str(p / "no-such-dir")],
        "import-manifests-invalid",
    ),
    "import live": (
        lambda p: (
            ["import", "live", "--kubeconfig", str(p / "missing-kubeconfig")]
            + ["--context", "test", "--namespace", "shop"]
        ),
        "import-target-invalid",
    ),
    "deploy": (
        lambda p: ["deploy", str(p / "missing.py") + ":pipeline"],
        "pipeline-not-found",
    ),
    "cache status": (
        lambda p: ["cache", "status", str(p / "missing.py") + ":pipeline"],
        "pipeline-not-found",
    ),
    "cache prune": (
        lambda p: ["cache", "prune", "--state-dir", str(p), "--budget", "lots"],
        "cache-budget-invalid",
    ),
    "doctor": (
        lambda p: ["doctor", str(p / "missing.py") + ":pipeline"],
        "pipeline-not-found",
    ),
    "runs": (
        lambda p: ["runs", "--env", "prod", "--state-dir", str(p)],
        "cache-arguments-conflict",
    ),
    "watch": (
        lambda p: ["watch", "--state-dir", str(p / "no-such-state")],
        "watch-no-run",
    ),
    "restore-points": (
        lambda p: ["restore-points", f"{p / 'missing.py'}:pipeline"],
        "pipeline-not-found",
    ),
    "restore": (
        lambda p: ["restore", f"{p / 'missing.py'}:pipeline", "--point", "rp-x"],
        "pipeline-not-found",
    ),
    "build job": (
        lambda p: (
            ["build", "job", f"{p / 'missing.py'}:pipeline", "--commit", "a" * 40]
            + ["--image", "x@sha256:" + "b" * 64, "--repo", "https://git.example/x.git"]
        ),
        "pipeline-not-found",
    ),
    "build job-run": (
        lambda p: (
            ["build", "job-run", "--source", str(p), "--cache", str(p / "c")]
            + ["--out", str(p / "o"), "--commit", "a" * 40, "--spec", "x.toml"]
            + ["--registry-url", "oci://127.0.0.1:5000/x"]
        ),
        "node-facts-unavailable",
    ),
    "env push": (
        lambda p: ["env", "push", "wp", f"{p / 'missing.py'}:pipeline"],
        "env-push-invalid",
    ),
    "env up": (
        lambda p: ["env", "up", "wp", "--pipeline", f"{p / 'missing.py'}:pipeline"],
        "pipeline-not-found",
    ),
    "env down": (
        lambda p: ["env", "down", "wp", "--pipeline", f"{p / 'missing.py'}:pipeline"],
        "pipeline-not-found",
    ),
    "env seed": (
        lambda p: ["env", "seed", "wp", "--pipeline", f"{p / 'missing.py'}:pipeline"],
        "pipeline-not-found",
    ),
    "envs": (
        lambda p: ["envs", "--pipeline", f"{p / 'missing.py'}:pipeline"],
        "pipeline-not-found",
    ),
    "logs": (
        lambda p: ["logs", "wp", "api", "--pipeline", f"{p / 'missing.py'}:pipeline"],
        "pipeline-not-found",
    ),
    "inputs record": (
        lambda p: ["inputs", "record", "--spec", str(p / "junk")],
        "invalid-inputs-spec",
    ),
    "inputs verify": (
        lambda p: (
            ["inputs", "verify", "--spec", str(p / "inputs.toml")]
            + ["--lock", str(p / "junk")]
        ),
        "inputs-lock-invalid",
    ),
    "artifacts preview": (
        lambda p: ["artifacts", "preview", "--plan", str(p / "junk")],
        "invalid-or-unavailable-artifact-input",
    ),
    "artifacts build": (
        lambda p: (
            ["artifacts", "build", "--plan", str(p / "junk")]
            + ["--source-root", str(p), "--output", str(p / "layout")]
        ),
        "invalid-or-unavailable-artifact-input",
    ),
    "artifacts pin": (
        lambda p: (
            ["artifacts", "pin", "--source-root", str(p / "missing")]
            + ["--public-file", "a.txt"]
        ),
        "invalid-or-unavailable-artifact-input",
    ),
    "artifacts inspect": (
        lambda p: ["artifacts", "inspect", "--layout", str(p / "missing")],
        "invalid-or-unavailable-artifact-input",
    ),
    "artifacts import-local": (
        lambda p: (
            ["artifacts", "import-local", "--layout", str(p / "missing")]
            + ["--docker", str(p / "missing-docker"), "--docker-sha256", DIGEST]
            + ["--socket", str(p / "sock"), "--approve-digest", DIGEST]
        ),
        "invalid-or-unavailable-artifact-input",
    ),
    "artifacts preview-command": (
        lambda p: ["artifacts", "preview-command", "--spec", str(p / "junk")],
        "invalid-or-unavailable-artifact-input",
    ),
    "artifacts execute-command": (
        lambda p: (
            ["artifacts", "execute-command", "--spec", str(p / "junk")]
            + ["--source-root", str(p), "--approve-plan", "0" * 64]
        ),
        "invalid-or-unavailable-artifact-input",
    ),
    "artifacts deliver": (
        lambda p: (
            ["artifacts", "deliver", "--archive", str(p / "junk")]
            + ["--to", "docker://node", "--approve-digest", "sha256:short"]
        ),
        "invalid-approved-digest",
    ),
    "artifacts build-spec preview": (
        lambda p: ["artifacts", "build-spec", "preview", "--spec", str(p / "no.toml")],
        "spec-unreadable",
    ),
    "artifacts publish": (
        lambda p: (
            ["artifacts", "publish", "--receipt", str(p / "no.json")]
            + ["--to", "oci://127.0.0.1:9/x", "--tag", "1.0.0"]
        ),
        "publish-invalid",
    ),
    "artifacts copy": (
        lambda p: (
            ["artifacts", "copy", "--from", "oci://127.0.0.1:9/x:latest"]
            + ["--to", "oci://127.0.0.1:9/y:1.0.0"]
        ),
        "copy-invalid",
    ),
    "artifacts copy-job-run": (
        lambda p: (
            ["artifacts", "copy-job-run", "--dir", str(p / "absent")]
            + ["--ledger", "set"]
        ),
        "copy-invalid",
    ),
    "artifacts publish-files": (
        lambda p: (
            ["artifacts", "publish-files", str(p / "absent.tar.gz")]
            + ["--to", "oci://127.0.0.1:9/x", "--tag", "1.0.0"]
            + ["--artifact-type", "application/vnd.example.v1"]
        ),
        "publish-invalid",
    ),
    "artifacts fetch-file": (
        lambda p: (
            ["artifacts", "fetch-file", "--from", "oci://127.0.0.1:9/x"]
            + ["--digest", "sha256:short", "--out", str(p / "out")]
        ),
        "publish-invalid",
    ),
    "artifacts retention": (
        lambda p: (
            ["artifacts", "retention", "--to", "oci://127.0.0.1:9/x", "--keep", "0"]
        ),
        "retention-invalid",
    ),
    "artifacts build-spec run": (
        lambda p: (
            ["artifacts", "build-spec", "run", "--spec", str(p / "no.toml")]
            + ["--approve-builder", DIGEST, "--out", str(p / "receipt.json")]
        ),
        "spec-unreadable",
    ),
    "observe status": (
        lambda p: (
            ["observe", "status", "--archive", str(p / "junk")]
            + ["--kubeconfig", str(p / "kubeconfig"), "--context", "test"]
        ),
        "invalid-session-archive",
    ),
    "observe forward-save": (
        lambda p: (
            ["observe", "forward-save", *_OBSERVE_FORWARD]
            + ["--namespace", "default", "--target", "service/db"]
            + ["--local-port", "0", "--remote-port", "5432"]
            + ["--preferences", str(p / "prefs.json")]
        ),
        "invalid-forward-preference",
    ),
    "observe forward-list": (
        lambda p: (
            ["observe", "forward-list", "--user", "me"]
            + ["--preferences", str(p / "junk")]
        ),
        "invalid-preference-store",
    ),
    "observe forward-command": (
        lambda p: (
            ["observe", "forward-command", *_OBSERVE_FORWARD]
            + ["--kubeconfig", str(p / "kubeconfig"), "--context", "test"]
            + ["--preferences", str(p / "prefs.json")]
        ),
        "no-saved-forwards",
    ),
    "observe forward-run": (
        lambda p: (
            ["observe", "forward-run", *_OBSERVE_FORWARD]
            + ["--kubeconfig", str(p / "kubeconfig"), "--context", "test"]
            + ["--preferences", str(p / "prefs.json")]
        ),
        "target-refused",
    ),
    "observe logs-command": (
        lambda p: (
            ["observe", "logs-command", "--namespace", "Not_A_Name"]
            + ["--target", "pod/web", "--kubeconfig", str(p / "kubeconfig")]
            + ["--context", "test"]
        ),
        "invalid-log-request",
    ),
    "observe logs-run": (
        lambda p: (
            ["observe", "logs-run", "--namespace", "Not_A_Name"]
            + ["--target", "pod/web", "--kubeconfig", str(p / "kubeconfig")]
            + ["--context", "test"]
        ),
        "target-refused",
    ),
    "observe serve": (
        lambda p: (
            ["observe", "serve", "--archive", str(p / "junk")]
            + ["--kubeconfig", str(p / "kubeconfig"), "--context", "test"]
            + ["--ui-config", str(p / "junk")]
        ),
        "invalid-access-profile",
    ),
    "observe forwards apply": (
        lambda p: (
            ["observe", "forwards", "apply", "--profile", str(p / "junk")]
            + ["--kubeconfig", str(p / "kubeconfig"), "--context", "test"]
        ),
        "target-refused",
    ),
    "observe forwards status": (
        lambda p: (
            ["observe", "forwards", "status"]
            + ["--profile", str(p / "profile.toml"), "--only", "nope"]
        ),
        "unknown-shortcut",
    ),
    "operator status": (
        lambda p: [
            "operator",
            "status",
            "--kubeconfig",
            str(p / "kubeconfig"),
            "--context",
            "test",
        ],
        "target-refused",
    ),
    "operator promote": (
        lambda p: (
            ["operator", "promote", "--catalog", str(p / "junk")]
            + ["--source", "a", "--target", "b"]
        ),
        "invalid-release-catalog",
    ),
    "operator approve": (
        lambda p: (
            ["operator", "approve", "--state-dir", str(p / "state")]
            + ["--pr-id", "1", "--commit", "0" * 40, "--namespace", "default"]
            + ["--approved-by", "owner"]
        ),
        "operator-state-unavailable",
    ),
    "operator backup": (
        lambda p: (
            ["operator", "backup", "--state-dir", str(p / "state")]
            + ["--output", str(p / "junk" / "backup.tar.gz")]
        ),
        "backup-refused",
    ),
    "operator restore": (
        lambda p: (
            ["operator", "restore", "--archive-file", str(p / "junk")]
            + ["--destination", str(p / "restored")]
        ),
        "restore-refused",
    ),
    "ui forward-serve": (
        lambda p: ["ui", "forward-serve", "--launch-secret", "other"],
        "ui-invalid-request",
    ),
    "ui serve": (
        lambda p: ["ui", "serve", "--host", "0.0.0.0"],
        "ui-request-rejected",
    ),
    "ui backup": (
        lambda p: [
            "ui",
            "backup",
            "--control-dir",
            str(p / "state"),
            "--output",
            str(p / "backup.tar.gz"),
        ],
        "ui-state-invalid",
    ),
    "ui restore": (
        lambda p: [
            "ui",
            "restore",
            "--archive",
            str(p / "junk"),
            "--destination",
            str(p / "recovered"),
        ],
        "ui-state-invalid",
    ),
    "ui connect": (
        lambda p: [
            "ui",
            "connect",
            "--server",
            "https://piceli.example.test",
            "--ticket",
            "0" * 32,
            "--kubeconfig",
            str(p / "missing-config"),
            "--context",
            "explicit",
            "--local-port",
            "49152",
            "--kubectl",
            str(p / "missing-kubectl"),
            "--experimental",
        ],
        "ui-invalid-request",
    ),
    "ui cluster-observe": (
        lambda p: [
            "ui",
            "cluster-observe",
            "--api-server",
            "https://kubernetes.example",
            "--ca-file",
            str(p / "junk"),
            "--token-file",
            str(p / "junk"),
            "--namespace",
            "default",
            "--control-dir",
            str(p / "state"),
            "--origin",
            "https://piceli.example",
            "--oidc-issuer",
            "https://identity.example",
            "--oidc-metadata-url",
            "https://identity.example/.well-known/openid-configuration",
            "--oidc-client-id",
            "piceli",
            "--authorized-sub",
            "tester",
            "--host",
            "0.0.0.0",
        ],
        "ui-invalid-request",
    ),
    "ui cluster-serve": (
        lambda p: [
            "ui",
            "cluster-serve",
            "--api-server",
            "https://kubernetes.example",
            "--ca-file",
            str(p / "junk"),
            "--token-file",
            str(p / "junk"),
            "--namespace",
            "default",
            "--control-dir",
            str(p / "state"),
            "--origin",
            "https://piceli.example",
            "--oidc-issuer",
            "https://identity.example",
            "--oidc-metadata-url",
            "https://identity.example/.well-known/openid-configuration",
            "--oidc-client-id",
            "piceli",
            "--authorized-sub",
            "tester",
            "--host",
            "0.0.0.0",
        ],
        "ui-invalid-request",
    ),
    "operator serve": (
        lambda p: (
            [
                "operator",
                "serve",
                "--kubeconfig",
                str(p / "kubeconfig"),
                "--context",
                "test",
            ]
            + ["--ui-config", str(p / "junk")]
        ),
        "invalid-access-profile",
    ),
    "explain": (lambda p: ["explain", "no-such-code"], "unknown-error-code"),
    "gitops enable": (
        lambda p: [
            "gitops",
            "enable",
            "deploy/app.py:pipeline",
            "--repo",
            "https://user:secret@example.com/app.git",
            "--image",
            "example.com/piceli@sha256:" + "a" * 64,
        ],
        "gitops-repo-invalid",
    ),
    "gitops disable": (lambda p: ["gitops", "disable"], "gitops-target-required"),
    "gitops status": (lambda p: ["gitops", "status"], "gitops-target-required"),
    "dev run": (
        lambda p: [
            "dev",
            "run",
            "--cluster",
            "no_such_module:c",
            "--ref",
            "HEAD",
            "--",
            "true",
        ],
        "cluster-not-found",
    ),
    "dev status": (
        lambda p: ["dev", "status", "--cluster", "no_such_module:c"],
        "cluster-not-found",
    ),
    "dev logs": (
        lambda p: ["dev", "logs", "r1", "--cluster", "no_such_module:c"],
        "cluster-not-found",
    ),
    "builder serve": (
        lambda p: ["builder", "serve", "--cluster", "no_such_module:c"],
        "cluster-not-found",
    ),
    "builder symbols list": (
        lambda p: ["builder", "symbols", "list", "--state-dir", str(p / "junk")],
        "symbols-invalid",
    ),
    "builder symbols pin": (
        lambda p: ["builder", "symbols", "pin", "not-an-id"],
        "symbols-invalid",
    ),
    "builder symbols prune": (
        lambda p: ["builder", "symbols", "prune", "--state-dir", str(p / "junk")],
        "symbols-invalid",
    ),
    "builder symbols index": (
        lambda p: [
            "builder",
            "symbols",
            "index",
            str(p / "no-such-directory"),
            "--state-dir",
            str(p / "state"),
        ],
        "symbols-invalid",
    ),
    "builder install": (
        lambda p: [
            "builder",
            "install",
            "--cluster",
            "no_such_module:c",
            "--host",
            "b-1",
        ],
        "cluster-not-found",
    ),
    "builder uninstall": (
        lambda p: ["builder", "uninstall", "--host", "Not_A_Name"],
        "builder-service-invalid",
    ),
    "builder status": (
        lambda p: ["builder", "status", "--cluster", "no_such_module:c"],
        "cluster-not-found",
    ),
    "dev hosts": (
        lambda p: ["dev", "hosts", "--cluster", "no_such_module:c"],
        "cluster-not-found",
    ),
    "dev cache clear": (
        lambda p: ["dev", "cache", "clear", "--cluster", "no_such_module:c"],
        "cluster-not-found",
    ),
    "gitops cache clear": (
        lambda p: [
            "gitops",
            "cache",
            "clear",
            "--crate",
            "../x",
            "--state-dir",
            str(p),
        ],
        "gitops-request-invalid",
    ),
    "dev cancel": (
        lambda p: ["dev", "cancel", "r1", "--cluster", "no_such_module:c"],
        "cluster-not-found",
    ),
    "dev schedule": (
        lambda p: ["dev", "schedule", "--cluster", "no_such_module:c"],
        "cluster-not-found",
    ),
    "gitops wait": (
        lambda p: ["gitops", "wait", "main", "not-a-commit"],
        "gitops-request-invalid",
    ),
    "registry install": (
        lambda p: ["registry", "install", "--on", "node-a"],
        "cluster-registry-target-required",
    ),
    "registry uninstall": (
        lambda p: ["registry", "uninstall"],
        "cluster-registry-target-required",
    ),
    "registry status": (
        lambda p: ["registry", "status"],
        "cluster-registry-target-required",
    ),
    "registry forward": (
        lambda p: ["registry", "forward"],
        "cluster-registry-target-required",
    ),
    "cluster init": (
        lambda p: ["cluster", "init", "no_such_composition:cluster"],
        "cluster-not-found",
    ),
    "cluster status": (
        lambda p: ["cluster", "status", "no_such_composition:cluster"],
        "cluster-not-found",
    ),
    "secrets git": (
        lambda p: ["secrets", "git", "--cluster", "infra.py:c", "a-token-value"],
        "secrets-token-refused",
    ),
    "secrets cluster": (
        lambda p: ["secrets", "cluster", "--cluster", "infra.py:c", "a-token-value"],
        "secrets-token-refused",
    ),
    "gitops approve": (
        lambda p: ["gitops", "approve", "wp-1", "not-a-hash", "--state-dir", str(p)],
        "gitops-request-invalid",
    ),
    "gitops sync": (
        lambda p: ["gitops", "sync", "Not_A_Label", "--state-dir", str(p)],
        "gitops-request-invalid",
    ),
    "gitops build": (
        lambda p: [
            "gitops",
            "build",
            "web-1",
            "--approve",
            "nope",
            "--state-dir",
            str(p),
        ],
        "gitops-request-invalid",
    ),
    "gitops cancel": (
        lambda p: ["gitops", "cancel", "Not_A_Label", "--state-dir", str(p)],
        "gitops-request-invalid",
    ),
    "gitops builds": (
        lambda p: ["gitops", "builds", "--state", "nope", "--state-dir", str(p)],
        "gitops-request-invalid",
    ),
    "cycle report": (
        lambda p: ["cycle", "report", "--since", "yesterday"],
        "cycle-options-invalid",
    ),
    "gitops suspects": (
        lambda p: ["gitops", "suspects", "--host", "mini", "--since", "yesterday"],
        "gitops-request-invalid",
    ),
    "gitops rebuild": (
        lambda p: ["gitops", "rebuild", "--host", "Not_A_Host", "--state-dir", str(p)],
        "gitops-request-invalid",
    ),
    "gitops history": (
        lambda p: ["gitops", "history", "--state-dir", str(p)],
        "gitops-history-unavailable",
    ),
    "gitops show": (lambda p: ["gitops", "show", "r-1"], "gitops-target-required"),
    "gitops compare": (
        lambda p: ["gitops", "compare", "main", "--state-dir", str(p)],
        "gitops-history-unavailable",
    ),
    "gitops candidate request": (
        lambda p: ["gitops", "candidate", "request", "nope", "--state-dir", str(p)],
        "gitops-request-invalid",
    ),
    "gitops candidate release": (
        lambda p: ["gitops", "candidate", "release", "nope", "--state-dir", str(p)],
        "gitops-request-invalid",
    ),
    "gitops candidate list": (
        lambda p: ["gitops", "candidate", "list"],
        "gitops-target-required",
    ),
    "gitops hosts": (lambda p: ["gitops", "hosts"], "gitops-target-required"),
    "gitops alarms": (lambda p: ["gitops", "alarms"], "gitops-target-required"),
    "gitops release-host": (
        lambda p: ["gitops", "release-host", "Not_A_Host", "--state-dir", str(p)],
        "gitops-request-invalid",
    ),
    "dev release-host": (
        lambda p: ["dev", "release-host", "mini", "--cluster", "no_such_module:c"],
        "cluster-not-found",
    ),
    "dev hold": (
        lambda p: ["dev", "hold", "--host", "mini", "--cluster", "no_such_module:c"],
        "cluster-not-found",
    ),
    "env stop": (
        lambda p: ["env", "stop", "Not_A_Label", "--state-dir", str(p)],
        "gitops-request-invalid",
    ),
    "env start": (
        lambda p: ["env", "start", "rc"],
        "gitops-target-required",
    ),
    "gitops run": (
        lambda p: [
            "gitops",
            "run",
            "--config",
            str(p / "junk"),
            "--state-dir",
            str(p / "state"),
        ],
        "gitops-config-invalid",
    ),
    "promote": (
        lambda p: ["promote", "no-commit", "--state-dir", str(p)],
        "gitops-request-invalid",
    ),
    "codegen crd": (lambda p: ["codegen", "crd", str(p / "junk")], "crd-invalid"),
    "bundle": (
        lambda p: ["bundle", f"{p}/missing.py:app", "--out", str(p / "bundle")],
        "render-target-invalid",
    ),
    "support-bundle": (
        lambda p: [
            "support-bundle",
            "--namespace",
            "shop",
            "--out",
            str(p / "s.tar.gz"),
            "--kubeconfig",
            str(p / "missing-kubeconfig"),
            "--context",
            "ctx",
        ],
        "target-refused",
    ),
    "infra plan": (
        lambda p: ["infra", "plan", "no_such_machines:infra"],
        "infra-not-found",
    ),
    "infra apply": (
        lambda p: ["infra", "apply", "no_such_machines:infra", "--approve", "sha256:0"],
        "infra-not-found",
    ),
    "infra destroy": (
        lambda p: ["infra", "destroy", "no_such_machines:infra"],
        "infra-not-found",
    ),
    "infra replace": (
        lambda p: ["infra", "replace", "no_such_machines:infra", "web-1"],
        "infra-not-found",
    ),
    "infra status": (
        lambda p: ["infra", "status", "no_such_machines:infra"],
        "infra-not-found",
    ),
    "infra install": (
        lambda p: ["infra", "install", "no_such_machines:infra", "edge-1"],
        "infra-not-found",
    ),
    "infra register": (
        lambda p: ["infra", "register", "no_such_machines:infra", "edge-1"],
        "infra-not-found",
    ),
    "secrets provider": (
        lambda p: ["secrets", "provider", "hcloud", "a-token-value"],
        "infra-credential-refused",
    ),
    "secrets state-key": (
        lambda p: ["secrets", "state-key", "edge-state"],
        "infra-prompt-required",
    ),
    "secrets nix-cache": (
        lambda p: ["secrets", "nix-cache", "cache-1", "a-key-value"],
        "infra-credential-refused",
    ),
    "secrets signing-key": (
        lambda p: ["secrets", "signing-key", "release", "a-key-value"],
        "infra-credential-refused",
    ),
    "sign-file": (
        lambda p: ["sign-file", str(p / "absent.txt")],
        "sign-file-invalid",
    ),
    "secrets s3": (
        lambda p: ["secrets", "s3", "cache-s3"],
        "infra-prompt-required",
    ),
    "secrets git-ssh-key": (
        lambda p: ["secrets", "git-ssh-key", "git", "--host", "github.com"],
        "infra-prompt-required",
    ),
    "secrets git-token": (
        lambda p: ["secrets", "git-token", "git", "--host", "github.com"],
        "infra-prompt-required",
    ),
    "secrets backup": (
        lambda p: [
            "secrets",
            "backup",
            "--to",
            str(p / "junk"),
            "--recipient",
            "AGE-SECRET-KEY-1",
        ],
        "secrets-backup-recipient-invalid",
    ),
    "secrets backup-key": (
        lambda p: ["secrets", "backup-key", "--out", str(p / "no" / "dir" / "k")],
        "secrets-backup-key-invalid",
    ),
    "secrets status": (
        lambda p: ["secrets", "status", "no_such_module:infra"],
        "infra-not-found",
    ),
    "secrets setup": (
        lambda p: ["secrets", "setup", "no_such_module"],
        "infra-not-found",
    ),
    "secrets provide": (
        lambda p: ["secrets", "provide", "no_such_module", "mail"],
        "infra-not-found",
    ),
    "secrets rewrap": (
        lambda p: ["secrets", "rewrap", "no_such_module"],
        "infra-not-found",
    ),
    "secrets restore": (
        lambda p: ["secrets", "restore", str(p / "missing.age")],
        "secrets-restore-archive-invalid",
    ),
    "secrets delete": (
        lambda p: ["secrets", "delete", "../web-1-boot", "--yes"],
        "infra-credential-invalid",
    ),
    "secrets user-data": (
        lambda p: ["secrets", "user-data", "web-1-boot", "a-key-value"],
        "infra-credential-refused",
    ),
    "dev nix gc": (
        lambda p: ["dev", "nix", "gc", "--cache", "no_such_module:cache"],
        "dev-nix-cache-invalid",
    ),
    "host module": (
        lambda p: ["host", "module", "no_such_module:web"],
        "host-not-found",
    ),
    "host status": (
        lambda p: ["host", "status", "ssh://bad user@host"],
        "host-invalid",
    ),
    "targets": (lambda p: ["targets"], "targets-input-required"),
    "trains": (
        lambda p: ["trains", "no-such-train", "--state-dir", str(p / "state")],
        "train-unknown",
    ),
    "train-queue": (
        lambda p: ["train-queue", "no-such-train", "--state-dir", str(p / "state")],
        "train-unknown",
    ),
    "train-wait": (
        lambda p: ["train-wait", "no-such-run", "--state-dir", str(p / "state")],
        "train-run-not-found",
    ),
    "train": (
        lambda p: ["train", "no_such_module:train", "--branches", "feature"],
        "train-not-found",
    ),
    "train-prune": (lambda p: ["train-prune", "Not A Name"], "train-not-found"),
    "train-init": (
        lambda p: ["train-init", str(p / "spec.py"), "--images", "/abs/infra.py"],
        "train-init-invalid",
    ),
    "host wait": (
        lambda p: ["host", "wait", "no_such_module:web", "v1.0.0"],
        "host-not-found",
    ),
    "host pin": (
        lambda p: ["host", "pin", "no_such_module:web", "v1.0.0"],
        "host-not-found",
    ),
    "host unpin": (
        lambda p: ["host", "unpin", "ssh://bad user@host"],
        "host-invalid",
    ),
    "host rollback": (
        lambda p: ["host", "rollback", "no_such_module:web"],
        "host-not-found",
    ),
    "host secrets": (
        lambda p: ["host", "secrets", "ssh://root@host"],
        "host-secret-undeclared",
    ),
    "secrets age": (
        lambda p: ["secrets", "age", "web-1-age", "AGE-SECRET-KEY-1X"],
        "infra-credential-refused",
    ),
    "dev nix build": (
        lambda p: ["dev", "nix", "build", "x", "--cluster", "no_such_module:c"],
        "cluster-not-found",
    ),
}


def _invoke(argv: list[str]) -> tuple[int, str, str]:
    if argv[0] == "artifacts":
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            status = artifacts_cli.main(argv[1:])
        return status, out.getvalue(), err.getvalue()
    result = CliRunner().invoke(app, argv)
    return result.exit_code, result.stdout, result.stderr


def test_every_conforming_command_has_a_rejection_case() -> None:
    conforming = {
        path for path, item in COMMANDS.items() if item.contract == "conforms"
    }
    # help-json, heavy status and profiles have no rejection path: they take no
    # input (profiles only lists).
    assert conforming - {"help-json", "heavy status", "profiles"} == set(CASES)


def test_no_command_is_partial() -> None:
    assert [
        path for path, item in COMMANDS.items() if item.contract != "conforms"
    ] == []


@pytest.mark.parametrize(
    "argv",
    [
        ["render", "--spec", "{p}/missing-release.toml"],
        ["render", "--spec", "{p}/junk"],
        ["render"],
    ],
)
def test_render_refuses_with_json_in_any_format(argv: list[str], files: Path) -> None:
    for extra in ([], ["--format", "yaml"], ["--format", "json"]):
        status, stdout, stderr = _invoke([arg.format(p=files) for arg in argv] + extra)
        assert status == 2, (stdout, stderr)
        body = json.loads(stdout)
        assert body["state"] == "rejected"
        assert body["reason"] == "render-target-invalid"
        assert "[render-target-invalid]" in stderr


@pytest.mark.parametrize("path", sorted(CASES))
def test_rejection_follows_the_contract(path: str, files: Path) -> None:
    argv, reason = CASES[path]
    status, stdout, stderr = _invoke(argv(files))
    assert status == 2, (stdout, stderr)
    assert 2 in COMMANDS[path].exit_codes
    lines = stdout.splitlines()
    assert len(lines) == 1, stdout  # exactly one JSON object on stdout
    body = json.loads(lines[0])
    assert body["state"] == "rejected"
    assert body["reason"] == reason and reason in ERRORS
    assert isinstance(body["message"], str) and body["message"]
    if path.startswith("release "):
        assert body["code"] == reason  # 0.3.0 alias, kept for one release
    assert f"[{reason}]" in stderr
    for line in stderr.splitlines():
        assert not line.lstrip().startswith(("{", "[")), line  # human text only


_PARTIAL_MODULE = """
from pathlib import Path

from piceli.infra import DnsRecord, Infrastructure, Porkbun, PrimaryIp, Server
from piceli.testing.infra import FakeProvider

edge = Server("edge-1", provider=FakeProvider(), type="t1", image="img",
              ipv4=PrimaryIp("edge-1-v4"))
infra = Infrastructure(
    "edge", servers=[edge], state_dir=Path(__file__).parent / "state",
    records=[DnsRecord("example.com", "www", "A", server=edge,
                       provider=Porkbun(credentials="porkbun"))],
)
"""


@pytest.mark.parametrize("command", ["apply", "destroy"])
def test_a_partially_applied_infra_change_fails_with_exit_1(
    command: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A refusal after some changes is a failure that ran (1), not a rejection (2)."""
    from contextlib import contextmanager

    from piceli.infra.machines import plan as infra_plan
    from piceli.infra.machines import porkbun
    from piceli.infra.machines.render import render
    from tests.unit.infra.machines_support import (
        ScriptedTofu,
        hook,
        planned,
        tofu_error,
    )

    (tmp_path / "machines.py").write_text(_PARTIAL_MODULE)
    (tmp_path / "state").mkdir()
    ref = f"{tmp_path / 'machines.py'}:infra"
    action = "delete" if command == "destroy" else "create"
    server = "terraform_data.server-edge-1"
    scripted: dict[str, Any] = {}

    @contextmanager
    def workspace(infra: Any, *, tofu: str | None = None) -> Any:
        rendered = render(infra)
        record = next(a for a in rendered.resources if a.startswith("porkbun_"))
        document = planned(
            (server, action, {}), (record, action, {"domain": "example.com"})
        )
        from piceli.infra.machines.state import write_record

        write_record(tmp_path / "state", infra_plan.INVENTORY,
                     {"created": [server, record]})  # fmt: skip
        scripted["tofu"] = ScriptedTofu(document, apply_code=1, apply_lines=[
            hook("apply_complete", server, action, "srv-1"),
            hook("apply_errored", record, action),
            tofu_error("Error DNS Record", "Domain is not opted in to API access."),
        ])  # fmt: skip
        scripted["record"] = record
        yield infra_plan.Workspace(
            infra,
            tmp_path / "state",
            scripted["tofu"],
            rendered,
            {},  # type: ignore[arg-type]
            {"porkbun": "pk1_key:sk1_secret"},
        )

    monkeypatch.setattr(infra_plan, "workspace", workspace)
    monkeypatch.setattr(
        porkbun, "_post", lambda url, body, timeout: (200, b'{"status": "SUCCESS"}')
    )
    # The plan (exit 3) gives the hash to approve.
    status, stdout, _ = _invoke(["infra", command, ref])
    assert status == 3, stdout
    approved = json.loads(stdout)["plan_hash"]
    status, stdout, stderr = _invoke(["infra", command, ref, "--approve", approved])
    assert status == 1, (stdout, stderr)
    assert 1 in COMMANDS[f"infra {command}"].exit_codes
    lines = stdout.splitlines()
    assert len(lines) == 1, stdout
    body = json.loads(lines[0])
    assert body["state"] == "failed"
    assert body["reason"] == "infra-dns-api-disabled" and body["reason"] in ERRORS
    assert body["partially_applied"] is True
    assert body["applied"] == [{"address": server, "action": action, "id": "srv-1"}]
    assert body["not_applied"] == [
        {"address": scripted["record"], "action": action, "failed": True}
    ]
    assert "applied before the failure" in stderr
    assert f"{action:8} {server} (id srv-1)" in stderr
    assert "the next plan shows what remains" in stderr
    assert "sk1_secret" not in stdout + stderr
    for line in stderr.splitlines():
        assert not line.lstrip().startswith(("{", "[")), line


@pytest.mark.parametrize(
    ("argv", "lines", "part"),
    [
        (["provider", "porkbun"], "pk1_" + "0a" * 32 + "\n", "secret_api_key"),
        (["provider", "infomaniak"], "id:secret\n", "application_credential_id"),
        (["s3", "cache-s3"], "AKIDEXAMPLE\n", "secret_access_key"),
    ],
    ids=["porkbun-one-part", "openstack-joined", "s3-one-part"],
)
def test_a_wrong_credential_part_follows_the_contract(
    argv: list[str], lines: str, part: str, tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:  # fmt: skip
    monkeypatch.setenv("PICELI_CREDENTIALS_DIR", str(tmp_path / "credentials"))
    result = CliRunner().invoke(app, ["secrets", *argv, "--prompt"], input=lines)
    assert result.exit_code == 2, result.output
    body = json.loads(result.stdout)
    assert body["state"] == "rejected"
    assert body["reason"] == "infra-credential-part-invalid" and body["part"] == part
    assert "[infra-credential-part-invalid]" in result.stderr
    assert not (tmp_path / "credentials").exists() or not any(
        (tmp_path / "credentials").iterdir()
    )
