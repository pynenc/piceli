"""``piceli mcp``: the server through which an agent plans and applies.

The person who starts it fixes everything an agent must not choose: the
cluster, the namespace, the name, the state folder and who may approve. See
:mod:`piceli.mcp.loop`. Importing this module is side-effect free.
"""

from __future__ import annotations

from pathlib import Path
from typing import Annotated

import typer

from piceli.k8s.cli.cluster_access import AllowExecOption, ExecSha256Option
from piceli.k8s.cli.env import TransportOption
from piceli.k8s.cli.release import _refusals, _refuse, _say


def register(app: typer.Typer) -> None:
    app.command("mcp")(serve)


def serve(
    name: Annotated[
        str,
        typer.Option(
            "--name",
            help="What to call the set of objects this server manages",
            show_default=False,
        ),
    ],
    namespace: Annotated[
        str,
        typer.Option(
            "--namespace", help="The only namespace it changes", show_default=False
        ),
    ],
    kubeconfig: Annotated[
        Path | None,
        typer.Option("--kubeconfig", help="Kubeconfig file", show_default=False),
    ] = None,
    context: Annotated[
        str | None,
        typer.Option(
            "--context",
            help="Context in that kubeconfig (never the current one)",
            show_default=False,
        ),
    ] = None,
    profile: Annotated[
        str | None,
        typer.Option(
            "--profile",
            help="A profile made by `piceli login`, instead of --kubeconfig and "
            "--context",
            show_default=False,
        ),
    ] = None,
    approvers: Annotated[
        Path | None,
        typer.Option(
            "--approvers",
            help="Who may approve: a file with one `NAME KEY-TYPE KEY` line per "
            "person. Without it the server only plans",
            show_default=False,
        ),
    ] = None,
    hardware_keys_only: Annotated[
        bool,
        typer.Option(
            "--hardware-keys-only",
            help="Refuse an approver whose key is not a hardware key",
        ),
    ] = False,
    valid_for: Annotated[
        int,
        typer.Option(
            "--valid-for",
            min=1,
            max=1440,
            help="Minutes a plan can be approved and applied",
        ),
    ] = 15,
    state_dir: Annotated[
        Path | None,
        typer.Option(
            "--state-dir",
            help="Folder of the history and the requests (default: "
            ".piceli/<name>); it holds Secret values",
            show_default=False,
        ),
    ] = None,
    allow_exec: AllowExecOption = False,
    exec_sha256: ExecSha256Option = None,
    transport: TransportOption = "https",
) -> None:
    """Let an agent plan, and apply only what a person signed (MCP, stdio)."""
    from importlib.util import find_spec

    from piceli.cli_contract import reject
    from piceli.k8s.cli.apply import _ignore_in_git, _target

    if find_spec("mcp") is None:
        reject(
            "mcp-extra-missing",
            "the server needs the MCP package: pip install 'piceli[mcp]'",
        )
    try:
        from piceli.approval.keys import read_approvers
        from piceli.mcp.loop import AgentLoop
        from piceli.mcp.server import make_server

        people = (
            read_approvers(approvers, hardware_only=hardware_keys_only)
            if approvers is not None
            else ()
        )
        folder = state_dir or Path(".piceli") / name
        loop = AgentLoop(
            name=name,
            target=_target(
                namespace=namespace,
                kubeconfig=kubeconfig,
                context=context,
                profile=profile,
                allow_exec=allow_exec,
                exec_sha256=exec_sha256,
                transport=transport,
            ),
            state_dir=folder.expanduser().resolve(),
            approvers=people,
            window_seconds=valid_for * 60,
            say=_say,
        )
        loop.check()
        if state_dir is None:
            _ignore_in_git(folder.parent)
    except _refusals() as error:
        _refuse(error)
        return
    _say(
        f"piceli mcp: {name} in namespace {namespace}; "
        + (
            "approvers: " + ", ".join(sorted({item.who for item in people}))
            if people
            else "no --approvers, so it only plans"
        )
    )
    make_server(loop).run("stdio")
