"""Opt-in: an agent's program, ``piceli mcp`` and a person, on a kind cluster.

Runs only when the variables name a disposable cluster (see ``kind_support``).
The server is the real command over standard input and output, the person is
``piceli approve`` in a terminal with a real SSH key, and the input is podinfo
7.1.0 (``tests/fixtures/charts/podinfo.yaml``).
"""

from __future__ import annotations

import asyncio
import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
from kind_support import CONTEXT, KUBECONFIG, get, kubectl, requires_kind

from tests.approval_keys import plain
from tests.terminal import in_terminal

pytestmark = [
    pytest.mark.integration,
    pytest.mark.timeout(900),
    requires_kind,
    pytest.mark.skipif(shutil.which("ssh-keygen") is None, reason="needs ssh-keygen"),
]

CHART = Path(__file__).parent.parent / "fixtures" / "charts" / "podinfo.yaml"


def test_an_agent_applies_only_what_a_person_signed(
    tmp_path: Path, kind_namespace: str
) -> None:
    from mcp import Client, StdioServerParameters

    key = tmp_path / "key"
    subprocess.run(
        ["ssh-keygen", "-q", "-t", "ed25519", "-N", "a person", "-f", str(key)],
        check=True,
        timeout=60,
    )
    public = key.with_suffix(".pub").read_text()
    (tmp_path / "approvers").write_text(f"alice {public}")
    env = {k: v for k, v in os.environ.items() if k != "KUBECONFIG"}
    server = StdioServerParameters(
        command=sys.executable,
        args=[
            *("-m", "piceli", "mcp", "--name", "shop", "--namespace", kind_namespace),
            *("--kubeconfig", KUBECONFIG, "--context", CONTEXT),
            *("--approvers", str(tmp_path / "approvers")),
            *("--state-dir", str(tmp_path / "state")),
        ],
        env=env,
    )
    text = CHART.read_text().replace(
        'namespace: "default"', f'namespace: "{kind_namespace}"'
    )

    def person(request_file: str) -> str:
        command = [sys.executable, "-m", "piceli", "approve", request_file]
        code, shown = in_terminal(
            [*command, "--key", str(key)],
            [("to approve all of this", "shop"), ("passphrase", "a person")],
            env=env,
        )
        assert code == 0, shown
        return shown

    async def agent() -> None:
        async with Client(server) as client:

            async def call(tool: str, **arguments: Any) -> dict[str, Any]:
                result = await client.call_tool(tool, arguments)
                assert result.structured_content is not None, result
                return result.structured_content

            async def applied(request: str) -> dict[str, Any]:
                for _ in range(10):
                    answer = await call("apply", request=request)
                    if answer["state"] != "running":
                        return answer
                raise AssertionError(answer)

            planned = await call("plan", manifests=text)
            assert planned["state"] == "approval-required", planned

            # It knows the hash, and it can sign with a key of its own.
            request = planned["request"]
            refused = await call("apply", request=request)
            assert refused["reason"] == "approval-missing"
            data = Path(planned["request_file"]).read_bytes()
            for signature in (planned["plan_hash"], plain().sign(data)):
                refused = await call("apply", request=request, signature=signature)
                assert refused["reason"] == "approval-invalid"
            assert (
                kubectl("get", "deployment", "-o", "name", namespace=kind_namespace)
                == ""
            )

            shown = await asyncio.to_thread(person, planned["request_file"])
            assert "CREATE Deployment/shop-podinfo" in shown
            done = await applied(request)
            assert done["state"] == "succeeded", done
            assert done["approved_by"] == "alice"

            again = await call("apply", request=request)
            assert again["reason"] == "approval-used"
            same = await call("plan", manifests=text)
            assert same["state"] == "nothing-to-change", same

    asyncio.run(agent())
    live = get("deployment", "shop-podinfo", kind_namespace)
    assert live["status"]["readyReplicas"] >= 1
