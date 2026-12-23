"""Piceli Operator CLI: unified operations for status, releases, artifacts, automation, and backup.

Enforces identical authorization and operations across Library, CLI, versioned REST, and UI.

Machine JSON goes to stdout, human text to stderr. Refusals print
``{"state": "rejected", "reason": "<code>", "message": …}`` and exit 2
(see ``piceli explain <code>``).
"""

from __future__ import annotations

import json
import os
import tarfile
from pathlib import Path
from typing import Annotated, Any

import typer

from piceli import retiring
from piceli.cli_contract import rejecting
from piceli.k8s.automation import (
    ApprovalStore,
    PRApproval,
    promote_release,
)
from piceli.k8s.cli.cluster_access import (
    AllowExecOption,
    ContextOption,
    ExecSha256Option,
    exec_policy,
)
from piceli.k8s.cli.observe import (
    UI_CONFIG_HELP,
    RestoreForwardsOption,
    _archive,
    _profile,
    bind_local_server,
    restore_saved_forwards,
    serve_until_interrupted,
)
from piceli.k8s.observe import (
    ForwardSupervisor,
    KubernetesDynamicInventoryReader,
    PreferenceStore,
    forward_scope,
)
from piceli.k8s.observe_server import LocalObserveServer
from piceli.k8s.operator import build_operator_report
from piceli.k8s.operator_state import ConcurrentWriterError, FileStateStore
from piceli.k8s.ops.exec_credentials import ExecPolicy
from piceli.k8s.release import ReleaseCatalog
from piceli.k8s.ui_config import UI_CONFIG_ENV

app = typer.Typer(
    rich_markup_mode=None,
    help=(
        f"Removed in {retiring.REMOVED_IN}. Piceli Operator commands for reactive "
        "delivery, inventory, and artifacts."
    ),
)


@app.callback()
def _retiring(ctx: typer.Context) -> None:
    retiring.warn(f"operator {ctx.invoked_subcommand}")


MaybePath = Path | None
MaybeString = str | None


def _reader(
    kubeconfig: Path, context: str, policy: ExecPolicy | None = None
) -> KubernetesDynamicInventoryReader:
    with rejecting((Exception, "kubeconfig-rejected")):
        return KubernetesDynamicInventoryReader(
            kubeconfig=kubeconfig, context=context, exec_policy=policy
        )


def _catalog(path: Path) -> ReleaseCatalog:
    catalog = ReleaseCatalog(path)
    with rejecting(
        ((ValueError, OSError, KeyError, TypeError), "invalid-release-catalog")
    ):
        catalog.records()  # validate before any report or write
    return catalog


def _state(path: Path) -> FileStateStore:
    with rejecting((ConcurrentWriterError, "state-locked")):
        return FileStateStore(path)


def _access_startable(shortcuts: Any) -> tuple[str, ...]:
    """The declared forwards to start; refuse on a required port held elsewhere."""
    from piceli.cli_contract import reject, say
    from piceli.k8s.access import port_conflicts

    conflicts = port_conflicts(shortcuts)
    blocking = [item for item in conflicts if item.required]
    if blocking:
        for item in blocking:
            say(f"piceli: {item.describe()}")
        reject("access-port-conflict", conflicts=[item.to_dict() for item in blocking])
    for item in conflicts:
        say(f"piceli: skipped {item.describe()}")
    skipped = {item.id for item in conflicts}
    return tuple(item.id for item in shortcuts if item.id not in skipped)


@app.command("status")
def status(
    kubeconfig: Annotated[Path, typer.Option(exists=True, readable=True)],
    context: ContextOption,
    namespace: Annotated[str, typer.Option()] = "default",
    archive: Annotated[MaybePath, typer.Option(exists=True, readable=True)] = None,
    catalog: Annotated[MaybePath, typer.Option(exists=True, readable=True)] = None,
    include_common_types: Annotated[bool, typer.Option()] = True,
    allow_exec: AllowExecOption = False,
    exec_sha256: ExecSha256Option = None,
) -> None:
    """Print classified operator inventory: managed, unmanaged, unknown, and releases."""
    policy = exec_policy(allow_exec, exec_sha256)
    reader = _reader(kubeconfig, context, policy)
    cat = _catalog(catalog) if catalog else None
    arch = _archive(archive) if archive else None

    report = build_operator_report(
        reader,
        namespace,
        catalog=cat,
        session_archive=arch,
        include_common_types=include_common_types,
    )
    typer.echo(json.dumps(report.to_dict(), sort_keys=True, indent=2))


@app.command("promote")
def promote(
    catalog: Annotated[Path, typer.Option(exists=True, readable=True)],
    source: Annotated[str, typer.Option(help="Source release name to promote")],
    target: Annotated[str, typer.Option(help="Target tag/release name")],
) -> None:
    """Promote an existing built digest to a new tag without rebuilding."""
    cat = _catalog(catalog)
    with rejecting(((ValueError, KeyError, PermissionError), "promote-refused")):
        rec = promote_release(cat, source, target)
    typer.echo(
        json.dumps(
            {
                "promoted": rec.name,
                "artifact_digest": rec.source.artifact_digest,
                "namespace": rec.namespace,
            },
            sort_keys=True,
            indent=2,
        )
    )


@app.command("approve")
def approve(
    state_dir: Annotated[Path, typer.Option()],
    pr_id: Annotated[int, typer.Option()],
    commit: Annotated[str, typer.Option()],
    namespace: Annotated[str, typer.Option()],
    approved_by: Annotated[str, typer.Option()],
) -> None:
    """Record an explicit operator approval for a pull request rollout."""
    with rejecting(
        (ConcurrentWriterError, "state-locked"),
        ((ValueError, OSError), "operator-state-unavailable"),
    ):
        store = FileStateStore(state_dir)
        approvals = ApprovalStore(store)
        approval = PRApproval(
            pr_id=pr_id,
            commit_hash=commit,
            approved_by=approved_by,
            target_namespace=namespace,
        )
        approvals.record_approval(approval)
    typer.echo(
        json.dumps(
            {
                "approved": True,
                "pr_id": pr_id,
                "commit": commit,
                "namespace": namespace,
                "approved_by": approved_by,
            },
            sort_keys=True,
            indent=2,
        )
    )


@app.command("backup")
def backup(
    state_dir: Annotated[Path, typer.Option()],
    output: Annotated[Path, typer.Option(help="Target .tar.gz archive path")],
) -> None:
    """Create a verified, mode-restricted backup archive of operator state."""
    with rejecting(
        (ConcurrentWriterError, "state-locked"),
        ((ValueError, OSError, RuntimeError), "backup-refused"),
    ):
        res = FileStateStore(state_dir).create_backup(output)
    typer.echo(json.dumps({"backup_created": str(res)}, sort_keys=True))


@app.command("restore")
def restore(
    archive_file: Annotated[Path, typer.Option(exists=True, readable=True)],
    destination: Annotated[Path, typer.Option(help="Target directory to restore into")],
) -> None:
    """Safely verify and restore operator state into empty destination."""
    with rejecting(
        (ConcurrentWriterError, "state-locked"),
        ((ValueError, OSError, RuntimeError, tarfile.TarError), "restore-refused"),
    ):
        store = FileStateStore(destination)
        store.restore_backup(archive_file, destination=destination)
    typer.echo(json.dumps({"restored_to": str(destination)}, sort_keys=True))


@app.command("serve")
def serve(
    kubeconfig: Annotated[Path, typer.Option(exists=True, readable=True)],
    context: ContextOption,
    namespace: Annotated[str, typer.Option()] = "default",
    archive: Annotated[MaybePath, typer.Option(exists=True, readable=True)] = None,
    catalog: Annotated[MaybePath, typer.Option(exists=True, readable=True)] = None,
    preferences: Annotated[MaybePath, typer.Option()] = None,
    state_dir: Annotated[MaybePath, typer.Option()] = None,
    user: Annotated[MaybeString, typer.Option()] = None,
    port: Annotated[int, typer.Option(min=1, max=65535)] = 9876,
    ui_config: Annotated[
        MaybePath,
        typer.Option(
            exists=True, readable=True, envvar=UI_CONFIG_ENV, help=UI_CONFIG_HELP
        ),
    ] = None,
    access: Annotated[
        MaybeString,
        typer.Option(
            help="release.toml or module:attr whose model access declarations "
            "become the dashboard shortcuts (--ui-config entries win by id)"
        ),
    ] = None,
    start_access: Annotated[
        bool,
        typer.Option(
            help="With --access: start the model's declared forwards at launch, "
            "like `piceli access TARGET --dashboard`"
        ),
    ] = True,
    restore_forwards: RestoreForwardsOption = False,
    allow_exec: AllowExecOption = False,
    exec_sha256: ExecSha256Option = None,
) -> None:
    """Launch the Piceli Operator dashboard and unified REST API.

    With ``--access TARGET`` the model's declared forwards become shortcuts
    and are started at launch (``--no-start-access`` leaves them stopped); a
    required forward whose port another process holds is refused with
    ``access-port-conflict`` before anything starts. Saved forwards are
    started only with ``--restore-forwards``, and only those saved for this
    cluster, context and namespace.
    """
    config = _profile(ui_config)
    access_start: tuple[str, ...] = ()
    if access is not None:
        from piceli.k8s.access import access_ui_config
        from piceli.k8s.cli.access import _resolve

        resolved = _resolve(access)
        config = access_ui_config(config, resolved)
        if start_access:
            access_start = _access_startable(resolved.shortcuts)
    policy = exec_policy(allow_exec, exec_sha256)
    reader = _reader(kubeconfig, context, policy)
    cat = _catalog(catalog) if catalog else None
    arch = _archive(archive) if archive else None
    pref_store = PreferenceStore(preferences)
    file_state = _state(state_dir) if state_dir else None

    effective_user = user or os.environ.get("USER") or "operator"
    supervisor = ForwardSupervisor(
        preferences=pref_store,
        user=effective_user,
        kubeconfig=kubeconfig,
        context=context,
        shortcuts=config.shortcuts,
        namespace=namespace,
        scope=forward_scope(kubeconfig, context),
    )
    if restore_forwards:
        restore_saved_forwards(supervisor)
    for shortcut_id in access_start:
        supervisor.quick_start(shortcut_id, namespace)

    def report_fn() -> Any:
        return build_operator_report(
            reader,
            namespace,
            catalog=cat,
            session_archive=arch,
            managed_labels=config.inventory.managed_labels,
            revision_label=config.inventory.revision_label,
        )

    server = bind_local_server(
        lambda: LocalObserveServer(
            ("127.0.0.1", port),
            report_fn,
            pref_store,
            supervisor=supervisor,
            user=effective_user,
            catalog=cat,
            state_store=file_state,
            namespace=namespace,
            kubeconfig=kubeconfig,
            context=context,
            ui_config=config,
            preference_scope=supervisor.scope,
        ),
        port,
        supervisor,
    )

    typer.echo(json.dumps({"address": f"http://127.0.0.1:{port}", "operator": True}))
    serve_until_interrupted(server, supervisor)
