"""``piceli cycle report``: how long push to running-and-checked takes (0.28.0).

Per target (an environment, a Nix release, a Nix host, a train): the
p50 and p90 of the cycles that ended running and checked, their count, the
slowest phase and the slowest single cycle (:mod:`piceli.cycle.report`).

Sources: the GitOps controller's history (with ``--kubeconfig`` and
``--context``, or a local ``--state-dir``; nothing from a cluster without
them), the local train run records and the host switches ``piceli host
wait`` kept. Read-only. Importing this module is side-effect free.

0.103.0: with ``--cluster`` (or ``PICELI_DEV_CLUSTER``, as for ``piceli
dev``), also the queue wait of development runs (kind ``dev-run``, per
build host and priority): the cluster scheduler's ``queue_history`` (its
status, through the cluster's credential profile) and each declared docker
or native host's queue history. A source that cannot be read is noted in
``sources``, never a failure.
"""

from __future__ import annotations

import time
from pathlib import Path
from typing import Annotated, Any

import typer

from piceli.cli_contract import emit_json, reject, say
from piceli.k8s.cli.cluster import load_cluster
from piceli.k8s.cli.dev import AllowExecOption, ExecSha256Option
from piceli.k8s.cli.gitops import (
    ContextOption,
    KubeconfigOption,
    NamespaceOption,
    StateDirOption,
    TransportOption,
)

app = typer.Typer(
    rich_markup_mode=None,
    help="Cycle metrics: push to running and checked, per target.",
    no_args_is_help=True,
)

#: Train runs read per train (the newest).
MAX_TRAIN_RUNS = 200


def _trains(root: Path | None) -> list[dict[str, Any]]:
    from piceli.train.state import TrainState, default_root, train_names

    base = root or default_root()
    found: list[dict[str, Any]] = []
    for name in train_names(base):
        found.extend(TrainState(base / name).history(limit=MAX_TRAIN_RUNS))
    return found


def _controller(
    state_dir: Path | None,
    kubeconfig: Path | None,
    context: str | None,
    namespace: str,
    transport: str,
) -> tuple[dict[str, Any] | None, dict[str, Any] | None, str | bool]:
    """The controller's status and history, and what the sources say."""
    if state_dir is None and kubeconfig is None and not context:
        return (
            None,
            None,
            (
                "not read (pass --kubeconfig and --context, or --state-dir, to "
                "include environments and Nix releases)"
            ),
        )
    from piceli.gitops import GitOpsError
    from piceli.k8s.cli.gitops import open_channel

    try:
        with open_channel(state_dir, kubeconfig, context, namespace, transport) as ch:
            status = ch.read_status()
            read = getattr(ch, "read_history", None)
            history = read() if callable(read) else None
    except GitOpsError as error:
        reject(error.code, str(error))
    return status, history, True


def _dev_status(declared: Any, transport: str, policy: Any) -> dict[str, Any] | None:
    """0.103.0: the cluster scheduler's published status (``None``: none),
    through the cluster's credential profile."""
    from piceli.dev.cluster import DevCluster
    from piceli.gitops.install import Api
    from piceli.k8s.ops.provider_factory import api_client_from_kubeconfig
    from piceli.profiles import override, resolve

    found = resolve(override() or declared.credentials)
    client = api_client_from_kubeconfig(
        found.kubeconfig.absolute(), found.context, transport=transport,  # type: ignore[arg-type]
        exec_policy=policy,
    )  # fmt: skip
    return DevCluster(Api(client)).status()


def _dev_runs(
    cluster: str | None, transport: str, allow_exec: bool, exec_sha256: str | None
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """0.103.0: the queue history records of the declared cluster's dev
    runs, and what the sources say (nothing without ``--cluster``)."""
    if not cluster:
        return [], {}
    from piceli.dev.hosts import read_history
    from piceli.dev.model import DevError
    from piceli.k8s.cli.cluster import exec_policy

    declared = load_cluster(cluster)
    dev = declared.dev
    if dev is None:
        return [], {"dev_runs": f"not read ({declared.name} declares no DevBuilds)"}
    found: list[dict[str, Any]] = []
    sources: dict[str, Any] = {}
    if dev.node is not None:
        policy = exec_policy(allow_exec, exec_sha256)  # a bad pin is refused
        try:
            status = _dev_status(declared, transport, policy) or {}
        except Exception as error:  # a read, never a reason to fail the report
            sources["dev_scheduler"] = f"unreachable ({type(error).__name__})"
        else:
            kept = [
                item
                for item in status.get("queue_history") or ()
                if isinstance(item, dict)
            ]
            found.extend(kept)
            sources["dev_scheduler"] = len(kept)
    hosts: dict[str, Any] = {}
    for host in dev.hosts:
        if host.kind not in {"docker", "native"}:
            continue
        try:
            records = read_history(host, dev)
        except (DevError, OSError) as error:
            hosts[host.name] = f"unreachable: {error}"
            continue
        found.extend(records)
        hosts[host.name] = len(records)
    if hosts:
        sources["dev_hosts"] = hosts
    return found, sources


@app.command("report")
def report(
    since: Annotated[
        str | None,
        typer.Option(
            "--since",
            help="Only cycles that ended in this window (24h, 30m, 7d) or "
            "after this ISO time; default: all that are kept",
        ),
    ] = None,
    target: Annotated[
        str | None,
        typer.Option("--target", help="Only this target (environment, host, train)"),
    ] = None,
    as_json: Annotated[
        bool, typer.Option("--json", help="Print one JSON object on stdout")
    ] = False,
    as_markdown: Annotated[
        bool,
        typer.Option(
            "--markdown",
            help="Print a Markdown table on stdout (to paste into docs)",
        ),
    ] = False,
    train_state: Annotated[
        Path | None,
        typer.Option(
            "--train-state-dir",
            help="Train state root (default $XDG_STATE_HOME/piceli/train)",
        ),
    ] = None,
    kubeconfig: KubeconfigOption = None,
    context: ContextOption = None,
    namespace: NamespaceOption = "piceli-system",
    state_dir: StateDirOption = None,
    transport: TransportOption = "https",
    cluster: Annotated[
        str | None,
        typer.Option(
            "--cluster",
            envvar="PICELI_DEV_CLUSTER",
            help="MODULE:ATTR of the piceli.infra.Cluster with dev=DevBuilds(...) "
            "(or PICELI_DEV_CLUSTER): also the queue wait of its dev runs",
            show_default=False,
        ),
    ] = None,
    allow_exec: AllowExecOption = False,
    exec_sha256: ExecSha256Option = None,
) -> None:
    """Push to running and checked per target: p50, p90, count, slowest phase
    and slowest cycle, from the controller's history and local records; with
    --cluster, the queue wait of its dev runs per build host and priority."""
    from piceli.cycle import local
    from piceli.cycle import report as cycles

    now = time.time()
    if as_json and as_markdown:
        reject("cycle-options-invalid", "pass one of --json or --markdown")
    cutoff = None
    if since is not None:
        try:
            cutoff = cycles.parse_since(since, now)
        except ValueError as error:
            reject("cycle-options-invalid", str(error))
    status, history, controller = _controller(
        state_dir, kubeconfig, context, namespace, transport
    )
    trains = _trains(train_state)
    hosts = local.read_hosts()
    dev_runs, dev_sources = _dev_runs(cluster, transport, allow_exec, exec_sha256)
    document = cycles.report(
        cycles.collect(
            history=history,
            status=status,
            trains=trains,
            hosts=hosts,
            dev_runs=dev_runs,
        ),
        now=now,
        since=cutoff,
        target=target,
        sources={
            "controller": controller,
            "train_runs": len(trains),
            "host_switches": len(hosts),
            **dev_sources,
        },
    )
    if as_markdown:
        import sys

        sys.stdout.write(cycles.markdown(document))
        sys.stdout.flush()
        return
    for line in cycles.text(document):
        say(line)
    if as_json:
        emit_json(document)


def register(root: typer.Typer) -> None:
    root.add_typer(app, name="cycle")
