"""The MCP server: the five tools of :class:`~piceli.mcp.loop.AgentLoop`.

Needs ``piceli[mcp]``. Standard output belongs to the protocol, so everything
for people goes to standard error. Importing this module starts nothing.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import TYPE_CHECKING, Annotated, Any

from mcp.server.mcpserver import MCPServer
from mcp.types import ToolAnnotations
from pydantic import Field

if TYPE_CHECKING:
    from piceli.mcp.loop import AgentLoop

INSTRUCTIONS = """\
Plan changes to one Kubernetes namespace, let a person approve them, apply them.

1. Call `plan` with the manifests (the output of `helm template`, `kustomize
   build` or `piceli render`).
2. Tell the person what changes and give them the request_file. They run
   `piceli approve REQUEST_FILE --key KEY` in their own terminal.
3. When they say it is signed, call `apply` with the request.

You cannot approve a plan: a plan hash approves nothing here, and only a
signature from a person on this server's list counts. Never ask for the
person's key or passphrase. Ask for adopt, replace, prune, update_secret or
skip_hooks only when the person asked for exactly that.
"""

_READS = ToolAnnotations(read_only_hint=True, open_world_hint=False)
_PLANS = ToolAnnotations(
    read_only_hint=False, destructive_hint=False, open_world_hint=False
)
_APPLIES = ToolAnnotations(
    read_only_hint=False, destructive_hint=True, open_world_hint=False
)


def _answered(call: Callable[[], dict[str, Any]]) -> dict[str, Any]:
    """The answer, or the refusal every Piceli command prints."""
    from piceli.cli_contract import error_code
    from piceli.k8s.ops.kubernetes_provider import ProviderError

    try:
        return call()
    except (ValueError, OSError, ProviderError) as error:
        default = (
            "release-state-unavailable"
            if isinstance(error, OSError)
            else "release-refused"
        )
        return {
            "state": "rejected",
            "reason": error_code(error, default),
            "message": str(error) or type(error).__name__,
            **dict(getattr(error, "details", None) or {}),
        }


def make_server(loop: AgentLoop) -> MCPServer[Any]:
    """The server for one loop; without approvers it offers no ``apply``."""
    server: MCPServer[Any] = MCPServer(
        "piceli", instructions=INSTRUCTIONS, log_level="WARNING"
    )

    @server.tool(annotations=_PLANS)
    def plan(
        manifests: Annotated[
            str, Field(description="Kubernetes manifests, YAML or JSON (not a path)")
        ],
        adopt: Annotated[
            list[str] | None,
            Field(description="Existing objects to take over, as Kind/name"),
        ] = None,
        replace: Annotated[
            list[str] | None,
            Field(description="Existing objects to delete and recreate, as Kind/name"),
        ] = None,
        update_secret: Annotated[
            list[str] | None,
            Field(description="Names of existing Secrets to write the values into"),
        ] = None,
        prune: Annotated[
            bool, Field(description="Delete objects that left the manifests")
        ] = False,
        skip_hooks: Annotated[
            bool, Field(description="Leave out Helm install and upgrade hooks")
        ] = False,
        include_request: Annotated[
            bool,
            Field(
                description="Also return the request itself, for a person who signs "
                "on another machine"
            ),
        ] = False,
    ) -> dict[str, Any]:
        """Plan manifests and prepare the request a person can approve.

        Changes nothing in the cluster.
        """
        return _answered(
            lambda: _with_request(
                loop,
                loop.plan(
                    manifests,
                    adopt=adopt or (),
                    replace=replace or (),
                    update_secret=update_secret or (),
                    prune=prune,
                    skip_hooks=skip_hooks,
                ),
                include_request,
            )
        )

    @server.tool(annotations=_PLANS)
    def plan_rollback(
        release: Annotated[
            str, Field(description="A release `status` lists as ready, or previous")
        ] = "previous",
        include_request: Annotated[
            bool, Field(description="Also return the request itself")
        ] = False,
    ) -> dict[str, Any]:
        """Plan the return to an earlier release. Changes nothing in the cluster."""
        return _answered(
            lambda: _with_request(loop, loop.plan_rollback(release), include_request)
        )

    @server.tool(annotations=_READS)
    def status() -> dict[str, Any]:
        """What is deployed, what each run did and which requests wait."""
        return _answered(loop.status)

    @server.tool(annotations=_READS)
    def explain(
        code: Annotated[str, Field(description="The `reason` of a refusal")],
    ) -> dict[str, Any]:
        """What an error code means and what to do."""
        return _answered(lambda: loop.explain(code))

    if loop.approvers:

        @server.tool(annotations=_APPLIES)
        def apply(
            request: Annotated[str, Field(description="The request `plan` returned")],
            signature: Annotated[
                str | None,
                Field(
                    description="What `piceli approve` printed, when the person "
                    "signed on another machine"
                ),
            ] = None,
        ) -> dict[str, Any]:
            """Apply a request that a person signed, or go on with its interrupted run."""
            return _answered(lambda: loop.apply(request, signature))

    return server


def _with_request(
    loop: AgentLoop, answer: dict[str, Any], include: bool
) -> dict[str, Any]:
    if include:
        answer["request_text"] = loop.request_text(answer["request"])
    return answer
