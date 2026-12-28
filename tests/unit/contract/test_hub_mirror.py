"""CI pulls Docker Hub images through a cache first (``scripts/hub_mirror.sh``).

``docker``, ``sudo`` and ``systemctl`` are stand-ins that write down their calls.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import tomllib
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]
SCRIPT = ROOT / "scripts" / "hub_mirror.sh"
MIRROR = "https://mirror.gcr.io"

DOCKER = """#!/bin/sh
echo "docker $*" >> "$CALLS"
case "$1" in
  info) cat "$DOCKER_DAEMON_JSON" ;;
  exec) cat > "$STDIN_COPY" ;;
  pull) [ "$(grep -c "^docker pull" "$CALLS")" -gt "$FAILURES" ] ;;
esac
"""


def _run(tmp_path: Path, *args: str, failures: int = 0) -> tuple[int, list[str]]:
    tools = tmp_path / "bin"
    tools.mkdir()
    for name, text in {
        "docker": DOCKER,
        "sudo": '#!/bin/sh\nexec "$@"\n',
        "systemctl": '#!/bin/sh\necho "systemctl $*" >> "$CALLS"\n',
        "sleep": "#!/bin/sh\n",
    }.items():
        (tools / name).write_text(text)
        (tools / name).chmod(0o755)
    calls = tmp_path / "calls"
    done = subprocess.run(
        ["sh", str(SCRIPT), *args],
        env={
            "PATH": f"{tools}:{os.environ['PATH']}",
            "CALLS": str(calls),
            "STDIN_COPY": str(tmp_path / "stdin"),
            "DOCKER_DAEMON_JSON": str(tmp_path / "daemon.json"),
            "FAILURES": str(failures),
        },
        capture_output=True,
        text=True,
        check=False,
    )
    return done.returncode, calls.read_text().splitlines() if calls.exists() else []


@pytest.mark.skipif(shutil.which("jq") is None, reason="needs jq")
@pytest.mark.parametrize("current", [None, {"cgroup-parent": "/jobs"}])
def test_the_engine_gets_the_mirror_and_keeps_its_settings(
    tmp_path: Path, current: dict[str, str] | None
) -> None:
    config = tmp_path / "daemon.json"
    if current is not None:
        config.write_text(json.dumps(current))
    code, calls = _run(tmp_path, "engine")
    assert code == 0
    assert json.loads(config.read_text()) == {
        **(current or {}),
        "registry-mirrors": [MIRROR],
    }
    assert calls[0] == "systemctl restart docker"


def test_the_node_asks_the_mirror_then_docker_hub(tmp_path: Path) -> None:
    code, calls = _run(tmp_path, "node", "ci-control-plane")
    assert code == 0
    assert calls[0].startswith("docker exec -i ci-control-plane ")
    assert "/etc/containerd/certs.d/docker.io/hosts.toml" in calls[0]
    assert tomllib.loads((tmp_path / "stdin").read_text()) == {
        "server": "https://registry-1.docker.io",
        "host": {MIRROR: {"capabilities": ["pull", "resolve"]}},
    }


def test_a_pull_is_retried(tmp_path: Path) -> None:
    code, calls = _run(tmp_path, "pull", "a:1", "b:1", failures=2)
    assert code == 0
    assert calls == ["docker pull a:1"] * 3 + ["docker pull b:1"]


def test_a_pull_that_never_works_fails(tmp_path: Path) -> None:
    code, calls = _run(tmp_path, "pull", "a:1", "b:1", failures=99)
    assert code == 1
    assert calls == ["docker pull a:1"] * 5


def test_ci_sets_the_engine_before_the_cluster_and_the_node_after() -> None:
    workflow = (ROOT / ".github" / "workflows" / "ci.yml").read_text()
    job = workflow.split("\n  integration:\n")[1].split("\n  kubernetes-client-floor:")[
        0
    ]
    engine, create, node = (
        job.index(text)
        for text in (
            "hub_mirror.sh engine",
            "kind create cluster",
            "hub_mirror.sh node piceli-ci-control-plane",
        )
    )
    assert engine < create < node
