"""``piceli access`` and ``piceli status``: reach the app, and say whether it is up.

Both take one TARGET: a ``release.toml`` path, or ``module:attr`` of an
object with ``.app`` and ``.target`` (see :mod:`piceli.k8s.access`).

Contract (see ``docs/access.md``):

- ``status`` is read-only: it reads the local release state, reads workloads
  and pods through the target's explicit kubeconfig and context, and probes
  the declared forwards on ``127.0.0.1``. ``--json`` prints one
  ``piceli.status.v1`` object. Exit ``0`` when every workload is ready, ``1``
  otherwise, ``2`` when TARGET is rejected.
- ``access`` starts one ``kubectl port-forward`` per declared forward and
  supervises it (health probes, bounded restarts) until interrupted. ``--json``
  prints JSON lines (``started``, ``status``, ``stopped`` events). Every
  ``kubectl`` it started stops with it: on Ctrl-C, SIGTERM or SIGHUP it stops
  them itself, and a watchdog process stops them when ``piceli`` dies
  otherwise (``SIGKILL``, a crash; :mod:`piceli.k8s.forward_watchdog`).
  ``access ENV --cluster infra.py:CLUSTER --ui`` also forwards the cluster's
  in-cluster UI and prints its launch URL. A required
  forward whose local port is taken is refused with ``access-port-conflict``
  and the owner's pid (its command only when it is Piceli's own process for
  this app, with the hint ``piceli access stop --stale TARGET``); nothing is
  started.
- ``access stop --stale`` stops Piceli's own processes for the app that hold
  its declared ports (a forward's supervisor or orphaned ``kubectl``, an
  ``access``, ``observe serve`` or ``operator serve``); never another process.

Importing this module is side-effect free.
"""

from __future__ import annotations

import shutil
import threading
from datetime import datetime
from pathlib import Path
from typing import Annotated, Any

import typer
from typer.core import TyperCommand, TyperGroup

from piceli.cli_contract import EXIT_FAILED, emit_json, fail, reject, say
from piceli.k8s.access import (
    AccessTarget,
    AccessTargetError,
    KubernetesWorkloadReader,
    LivePodResolver,
    access_ui_config,
    collect_status,
    holder_check,
    port_conflicts,
    resolve_target,
    select_shortcuts,
    stale_hint,
    stop_stale,
)
from piceli.k8s.cli import ui_forward
from piceli.k8s.cli.ui_forward import access_ui
from piceli.k8s.env_access import composition_env_target
from piceli.k8s.ui_config import UI_CONFIG_ENV, load_ui_config

TARGET_HELP = (
    "path/to/release.toml, or module:attr (file.py:attr) of an object with "
    ".app (a piceli App) and .target (kubeconfig, context, namespace), or a "
    "branch environment with --pipeline"
)
ENV_PIPELINE_HELP = (
    "With a branch name as TARGET: the pipeline declaring envs=EnvConfig(...) "
    "(MODULE:ATTR; default $PICELI_PIPELINE). A branch's forwards get free "
    "local ports"
)

#: Builds the live workload reader; replaced in tests (never a real cluster).
_workload_reader: Any = KubernetesWorkloadReader


def _names(target: str) -> tuple[str, ...]:
    """The TARGET as typed and with an absolute file part (``piceli access`` argv)."""
    names = [target]
    if target.endswith(".toml"):
        names.append(str(Path(target).absolute()))
    else:
        file, sep, attr = target.rpartition(":")
        if sep and file:
            names.append(f"{Path(file).absolute()}:{attr}")
    return tuple(dict.fromkeys(names))


def _is_env(target: str) -> bool:
    """Whether TARGET names a branch environment rather than a spec or module."""
    return ":" not in target and not target.endswith((".toml", ".py"))


def _web_first(entries: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Web pages first (0.31.0), each group in its declared order."""
    return sorted(entries, key=lambda item: not item.get("web", True))


def _entry_line(entry: dict[str, Any], via: str | None) -> str:
    """One human line of ``piceli access`` (0.31.0): a web page with its
    declared label, any other service marked "not a web page"."""
    ident = str(entry["id"])
    label = str(entry.get("label") or "")
    named = label and label != ident and ":" not in label
    head = f"{label} ({ident}):" if named else f"{ident:<12}"
    notes = [via] if via and via != "tailnet" else []
    if via == "tailnet":
        notes.append("tailnet")
    if not entry.get("web", True):
        scheme = str(entry.get("scheme") or "tcp").upper()
        notes.append(f"{scheme}, not a web page")
    tail = ""
    if notes:
        arrow = [n for n in notes if n.startswith("->")]
        rest = [n for n in notes if not n.startswith("->")]
        tail = "".join(f"  {n}" for n in arrow) + (
            f"  ({', '.join(rest)})" if rest else ""
        )
    return f"  {head} {entry.get('url')}{tail}"


def _resolve(
    target: str,
    pipeline: str | None = None,
    cluster: str | None = None,
    all_ports: bool = False,
) -> AccessTarget:
    if cluster is not None:
        if not _is_env(target):
            reject("access-target-invalid", "with --cluster, TARGET is an environment")
        try:
            return composition_env_target(
                cluster, target, Path.cwd(), all_ports=all_ports
            )
        except AccessTargetError as error:
            reject(error.code, str(error))
    if pipeline and _is_env(target):
        return _resolve_env(target, pipeline)
    try:
        return resolve_target(target, Path.cwd())
    except AccessTargetError as error:
        reject(error.code, str(error))


def _resolve_env(branch: str, pipeline: str) -> AccessTarget:
    """One environment of ``--pipeline`` (see :mod:`piceli.envs`); free local ports."""
    from piceli.envs import EnvError
    from piceli.envs.ops import env_access_target
    from piceli.k8s.cli.env import load

    declared = load(pipeline)
    try:
        resolved: AccessTarget = env_access_target(declared, branch)
    except EnvError as error:
        reject(error.code, str(error))
    except AccessTargetError as error:
        reject(error.code, str(error))
    return resolved


# ------------------------------------------------------------------- status


def _short(digest: str | None) -> str:
    return digest.split(":", 1)[-1][:12] if digest else "-"


def _seconds(timestamp: str) -> str:
    """An ISO timestamp without microseconds (human output; JSON keeps it)."""
    try:
        return datetime.fromisoformat(timestamp).replace(microsecond=0).isoformat()
    except ValueError:
        return timestamp


def _human_status(document: dict[str, Any], target: str) -> str:
    lines = [
        f"{document['app']} is {document['state'].upper()}  "
        f"(namespace {document['namespace']}, context {document['context']})"
    ]
    release = document.get("release")
    if release:
        latest = release.get("latest") or {}
        at = _seconds(str(latest.get("at") or ""))
        when = f", {latest['intent']} at {at}" if at else ""
        lines.append(
            f"release    {release.get('current') or release['name']}  "
            f"{release['state']}{when}"
        )
    lines.append("workloads")
    rows = []
    for item in document["workloads"]:
        replicas = item.get("replicas") or {}
        count = (
            f"{replicas.get('ready', 0)}/{replicas.get('desired', 0)}"
            if replicas
            else "-"
        )
        images = " ".join(
            f"{image['container']}={_short(image['digest'])}"
            for image in item["images"]
        )
        rows.append((item, f"{item['kind']}/{item['name']}", count, images))
    name_width = max((len(row[1]) for row in rows), default=0)
    count_width = max((len(row[2]) for row in rows), default=0)
    for item, name, count, images in rows:
        lines.append(
            f"  {item['health']:<12} {name:<{name_width}}  "
            f"{count:>{count_width}}  {images}".rstrip()
        )
        lines.extend(f"      {problem}" for problem in item["problems"][:5])
    access = document["access"]
    lines.append(f"access     {access['state']}")
    down = False
    for forward in access["forwards"]:
        lines.append(
            f"  {forward['forward']:<9} {forward['id']:<12} {forward['url']}  "
            f"-> {forward['target']}:{forward['remote_port']}"
            + (
                ""
                if forward.get("web", True)
                else f"  ({str(forward.get('scheme')).upper()}, not a web page)"
            )
        )
        owner = forward.get("owner")
        if forward["forward"] == "occupied":
            # Never print another process's command line; the pid is enough.
            holder = f"pid {owner['pid']}" if owner else "another process"
            lines.append(
                f"      port {forward['local_port']} is held by {holder}, not by "
                "piceli (status-port-occupied)"
            )
        elif forward["forward"] != "up":
            down = True
            if owner:
                lines.append(
                    f"      port {forward['local_port']} held by piceli's forward "
                    f"(pid {owner['pid']})"
                )
    if down:
        lines.append(f"Start the forwards with: piceli access {target}")
    checks = document.get("checks")
    if isinstance(checks, dict) and checks.get("state"):
        lines.append(f"checks     {checks['state']}")
    for code in document["errors"]:
        lines.append(f"error      {code} (piceli explain {code})")
    return "\n".join(lines)


def status(
    target: Annotated[str, typer.Argument(help=TARGET_HELP, show_default=False)],
    as_json: Annotated[
        bool, typer.Option("--json", help="Print one piceli.status.v1 JSON object")
    ] = False,
    timeout: Annotated[
        float, typer.Option(min=1, max=60, help="Per-request API timeout (seconds)")
    ] = 10.0,
) -> None:
    """Say whether the app is up and how to reach it. Read-only.

    Reports the release (name, state), each workload's readiness, health and
    image digests, and every declared URL with whether its forward is up
    right now. Exit 0 when every workload is ready, 1 otherwise.
    """
    resolved = _resolve(target)
    reader: Any = None
    reader_error: str | None = None
    if resolved.workloads:
        from piceli.k8s.ops.provider_factory import (
            ExecAuthError,
            ProviderFactoryError,
        )

        try:
            reader = _workload_reader(
                kubeconfig=resolved.kubeconfig,
                context=resolved.context,
                transport=resolved.transport,
                timeout=timeout,
                exec_policy=resolved.exec_policy,
            )
        except ExecAuthError as error:
            reader_error = error.code  # exec plugin refused, never its output
        except ProviderFactoryError:
            reader_error = "access-kubeconfig-invalid"
        except Exception:  # detail may contain credentials
            reader_error = "status-cluster-unreadable"
    try:
        document = collect_status(
            resolved, reader, reader_error=reader_error, names=_names(target)
        )
    finally:
        close = getattr(reader, "close", None)
        if close is not None:
            close()
    if as_json:
        emit_json(document)
    else:
        typer.echo(_human_status(document, target))
    if document["state"] != "up":
        raise typer.Exit(EXIT_FAILED)


# ------------------------------------------------------------------- access


def _check_kubeconfig(resolved: AccessTarget) -> None:
    """The kubeconfig file exists and names the context; never the ambient one.

    A context whose user runs an exec credential plugin is refused unless the
    target allows it (``allow_exec``); an allowed plugin is resolved and
    pinned here (``kubectl`` then runs it itself, as for ``piceli observe``).
    """
    from piceli.k8s.ops.provider_factory import (
        ExecAuthError,
        ProviderFactoryError,
        _named,
        _read_kubeconfig,
        verify_exec_user,
    )

    try:
        _named(_read_kubeconfig(resolved.kubeconfig), "contexts", resolved.context)
        verify_exec_user(
            resolved.kubeconfig, resolved.context, exec_policy=resolved.exec_policy
        )
    except ExecAuthError as error:
        say(f"piceli: {error}")
        reject(error.code)
    except (ProviderFactoryError, OSError) as error:
        say(f"piceli: {error}")
        reject("access-kubeconfig-invalid")


def _dashboard_shortcut(port: int) -> Any:
    from piceli.k8s.ui_config import UiShortcut

    return UiShortcut(
        id="dashboard",
        label="dashboard",
        target="service/dashboard",
        local_port=port,
        remote_port=port,
    )


def _status_key(item: dict[str, Any]) -> tuple[Any, ...]:
    return (
        item["state"],
        item["health"],
        item["restarts"],
        item["error"],
        item.get("pod"),
    )


def _live_reader(resolved: AccessTarget) -> Any:
    """The read-only reader that resolves each forward's live pod (``None``
    when the kubeconfig cannot be used: kubectl's own choice stays)."""
    try:
        return _workload_reader(
            kubeconfig=resolved.kubeconfig,
            context=resolved.context,
            transport=resolved.transport,
            timeout=5.0,
            exec_policy=resolved.exec_policy,
        )
    except Exception:
        return None


def _serve_dashboard(
    resolved: AccessTarget, supervisor: Any, port: int, ui_config: Path | None
) -> Any:
    from piceli.k8s.observe import KubernetesDynamicInventoryReader, PreferenceStore
    from piceli.k8s.observe_server import LocalObserveServer
    from piceli.k8s.operator import build_operator_report
    from piceli.k8s.release import ReleaseCatalog

    config = access_ui_config(load_ui_config(ui_config), resolved)
    readers: list[Any] = []  # built on first use: the dynamic client calls the API
    catalog = None
    if resolved.spec is not None and resolved.spec.catalog_path.exists():
        catalog = ReleaseCatalog(resolved.spec.catalog_path)

    def report() -> Any:
        if not readers:
            readers.append(
                KubernetesDynamicInventoryReader(
                    kubeconfig=resolved.kubeconfig,
                    context=resolved.context,
                    exec_policy=resolved.exec_policy,
                )
            )
        return build_operator_report(
            readers[0],
            resolved.namespace,
            catalog=catalog,
            managed_labels=config.inventory.managed_labels,
            revision_label=config.inventory.revision_label,
        )

    server = LocalObserveServer(
        ("127.0.0.1", port),
        report,
        PreferenceStore(),
        supervisor,
        None,
        catalog=catalog,
        namespace=resolved.namespace,
        kubeconfig=resolved.kubeconfig,
        context=resolved.context,
        ui_config=config,
    )
    threading.Thread(
        target=server.serve_forever, name="piceli-access-dashboard", daemon=True
    ).start()
    return server


def access(
    target: Annotated[str, typer.Argument(help=TARGET_HELP, show_default=False)],
    only: Annotated[
        list[str] | None,
        typer.Option("--only", help="Supervise only this forward id (repeatable)"),
    ] = None,
    as_json: Annotated[
        bool,
        typer.Option("--json", help="Print JSON lines: started, status, stopped"),
    ] = False,
    kubectl: Annotated[str, typer.Option(help="kubectl executable")] = "kubectl",
    poll: Annotated[
        float, typer.Option(min=0.1, max=60, help="Status report cadence (seconds)")
    ] = 1.0,
    dashboard: Annotated[
        int | None,
        typer.Option(
            min=1,
            max=65535,
            help="Removed in 0.127.0. Also serve the local dashboard on this "
            "loopback port, with these forwards as its shortcuts",
        ),
    ] = None,
    ui_config: Annotated[
        Path | None,
        typer.Option(
            exists=True,
            readable=True,
            envvar=UI_CONFIG_ENV,
            help="Optional dashboard TOML (badges, tiers, extra shortcuts)",
        ),
    ] = None,
    pipeline: Annotated[
        str | None,
        typer.Option(
            "--pipeline",
            envvar="PICELI_PIPELINE",
            help=ENV_PIPELINE_HELP,
            show_default=False,
        ),
    ] = None,
    cluster: Annotated[
        str | None,
        typer.Option(
            "--cluster",
            help="With an environment name as TARGET: the composition's Cluster "
            "(infra.py:ATTR). Forwards the environment's declared forwards and "
            "every other Service port of it on free local ports, with the "
            "cluster's credentials profile",
            show_default=False,
        ),
    ] = None,
    ui: Annotated[
        bool,
        typer.Option(
            "--ui",
            help="With --cluster: also forward the in-cluster UI (127.0.0.1:8790) "
            "and print its launch URL, as `piceli access ui` does",
        ),
    ] = False,
    forward: Annotated[
        bool,
        typer.Option(
            "--forward",
            help="Port-forward every service, also those the environment exposes "
            "on the tailnet (Access(tailnet=True))",
        ),
    ] = False,
    all_ports: Annotated[
        bool,
        typer.Option(
            "--all-ports",
            help="With --cluster: also forward the Service ports the app declares "
            "no forward for (internal ports: OTLP, databases); by default only the "
            "declared forwards, when the app declares any",
        ),
    ] = False,
) -> None:
    """Forward the app's declared ports to 127.0.0.1 and keep them healthy.

    Supervises exactly the forwards the model declares (``app.access.forward``)
    with health probes and bounded restarts until Ctrl-C, SIGTERM or SIGHUP,
    then stops every forward it started (a watchdog stops them when piceli
    is killed). With --cluster and --ui it also forwards the in-cluster UI
    and prints its launch URL. Refuses before starting anything when
    a required local port is held by another process, naming its pid (and,
    when it is Piceli's own stale process for this app, how to stop it).
    """
    from piceli.k8s.cli.observe import interrupts_as_keyboard_interrupt
    from piceli.k8s.forward_watchdog import ParentWatchdog
    from piceli.k8s.observe import ForwardSupervisor

    if dashboard is not None:
        from piceli import retiring

        retiring.warn("access --dashboard")
    if ui and cluster is None:
        say(
            "piceli: --ui takes the composition's cluster: add --cluster infra.py:CLUSTER"
        )
        reject("access-ui-target-required")
    resolved = _resolve(target, pipeline, cluster, all_ports)
    selected, unknown = select_shortcuts(resolved.shortcuts, only)
    if unknown:
        say(f"piceli: unknown forward id(s): {', '.join(unknown)}")
        reject("access-unknown-forward", unknown=unknown)
    # 0.19: services the environment exposes on the tailnet are reached there
    # (no forward through the API server); one not ready yet is forwarded.
    wanted = {item.id for item in selected}
    tailnet = [] if forward else [t for t in resolved.tailnet if t["id"] in wanted]
    on_tailnet = [t for t in tailnet if t["ready"]]
    notes = [] if forward else list(resolved.tailnet_notes)
    for item in tailnet:
        if not item["ready"]:
            say(f"piceli: {item['id']} has no tailnet name yet; forwarding it instead")
    for note in notes:
        # 0.19: why it is not on the tailnet (see `piceli explain CODE`).
        say(f"piceli: {note['code']}: {note['detail']}")
    direct = {t["id"] for t in on_tailnet}
    selected = tuple(item for item in selected if item.id not in direct)
    if not selected and on_tailnet and not ui:
        if as_json:
            emit_json(
                {
                    "event": "started",
                    "app": resolved.name,
                    "namespace": resolved.namespace,
                    "forwards": [],
                    "tailnet": on_tailnet,
                    **({"tailnet_notes": notes} if notes else {}),
                }
            )
        else:
            typer.echo(f"{resolved.name} on the tailnet (no forward needed):")
            for item in _web_first(on_tailnet):
                typer.echo(_entry_line(item, None))
        return
    if not selected and not ui:
        reject("access-none-declared")
    executable = shutil.which(kubectl)
    if executable is None:
        reject("access-kubectl-missing")
    _check_kubeconfig(resolved)
    check = holder_check(resolved, _names(target))
    conflicts = port_conflicts(selected, recognise_owner=check)
    blocking = [item for item in conflicts if item.required]
    if blocking:
        for item in blocking:
            say(f"piceli: {item.describe()}")
        hint = stale_hint(blocking, target)
        reject(
            "access-port-conflict",
            conflicts=[item.to_dict() for item in blocking],
            hints=(hint,) if hint else (),
        )
    if dashboard is not None:
        taken = port_conflicts([_dashboard_shortcut(dashboard)], recognise_owner=check)
        if taken:
            say(f"piceli: dashboard {taken[0].describe()}")
            hint = stale_hint(taken, target)
            reject(
                "access-port-conflict",
                conflicts=[item.to_dict() for item in taken],
                hints=(f"{hint} --port {dashboard}",) if hint else (),
            )
    skipped = {item.id for item in conflicts}
    start = [item for item in selected if item.id not in skipped]
    launch: str | None = None
    registry = None
    if ui:
        assert cluster is not None
        launch, registry, ui_item = _ui_forward(cluster)
        selected = (*selected, ui_item)
        start.append(ui_item)
    reader = _live_reader(resolved)
    supervisor = ForwardSupervisor(
        kubeconfig=resolved.kubeconfig,
        context=resolved.context,
        kubectl=executable,
        shortcuts=selected,
        namespace=resolved.namespace,
        owner_resolver=LivePodResolver(reader) if reader is not None else None,
        registry=registry,
        watchdog=ParentWatchdog(),
        # 0.19: a forward moving bytes is healthy (piceli.k8s.forward_relay).
        relay=True,
    )
    server = None
    failed = False
    try:
        for item in start:
            supervisor.quick_start(item.id, resolved.namespace)
        if dashboard is not None:
            server = _serve_dashboard(resolved, supervisor, dashboard, ui_config)
        started = {
            "event": "started",
            "app": resolved.name,
            "namespace": resolved.namespace,
            "forwards": [
                {
                    "id": item.id,
                    "url": item.url,
                    # 0.31.0: what it speaks; only a web page is a link.
                    "scheme": item.scheme,
                    "web": item.web,
                    "target": item.target,
                    "local_port": item.local_port,
                    "remote_port": item.remote_port,
                }
                for item in start
            ],
            "skipped": [item.to_dict() for item in conflicts],
            "dashboard": f"http://127.0.0.1:{dashboard}" if dashboard else None,
            # Added in 0.14.7 (--ui): the in-cluster UI's launch URL.
            **({"ui": launch} if launch else {}),
            # Added in 0.19.0: services reached on the tailnet, not forwarded.
            **({"tailnet": on_tailnet} if on_tailnet else {}),
            **({"tailnet_notes": notes} if notes else {}),
        }
        if as_json:
            emit_json(started)
        else:
            typer.echo(
                f"Forwarding {len(start)} port(s) of {resolved.name} "
                f"(namespace {resolved.namespace}); Ctrl-C stops them."
            )
            entries = [
                {"id": item.id, "label": item.label, "url": item.url,
                 "scheme": item.scheme, "web": item.web,
                 "via": f"-> {item.target}:{item.remote_port}"}
                for item in start
            ] + [{**item, "via": "tailnet"} for item in on_tailnet]  # fmt: skip
            for entry in _web_first(entries):
                typer.echo(_entry_line(entry, entry["via"]))
            for conflict in conflicts:
                typer.echo(f"  skipped: {conflict.describe()}")
            if dashboard:
                typer.echo(f"  dashboard    http://127.0.0.1:{dashboard}")
            if launch:
                typer.echo(f"Piceli UI: {launch}")
        ids = {item.id for item in start}
        seen: dict[str, tuple[Any, ...]] = {}
        wake = threading.Event()
        with interrupts_as_keyboard_interrupt():
            while True:
                items = [
                    item
                    for item in supervisor.shortcuts_status(resolved.namespace)
                    if item["id"] in ids
                ]
                for item in items:
                    key = _status_key(item)
                    if seen.get(item["id"]) == key:
                        continue
                    seen[item["id"]] = key
                    if as_json:
                        emit_json({"event": "status", **item})
                    else:
                        detail = f" ({item['error']})" if item["error"] else ""
                        typer.echo(f"{item['id']}: {item['health']}{detail}")
                if items and all(item["state"] == "failed" for item in items):
                    failed = True
                    break
                wake.wait(poll)
    finally:
        if server is not None:
            server.shutdown()
            server.server_close()
        supervisor.close()
        close = getattr(reader, "close", None)
        if callable(close):
            close()
        if failed:
            say("piceli: every forward gave up (access-forwards-failed)")
            stopped = {
                "event": "stopped",
                "state": "failed",
                "reason": "access-forwards-failed",
            }
        else:
            stopped = {"event": "stopped", "state": "stopped"}
        if as_json:
            emit_json(stopped)
        else:
            typer.echo("stopped")
    if failed:
        raise typer.Exit(EXIT_FAILED)


def _ui_forward(cluster: str) -> tuple[str, Any, Any]:
    """``--ui``: the UI's launch URL, the forward registry and its forward.

    The same forward as ``piceli access ui`` (127.0.0.1:8790, recorded in
    piceli's forward registry so ``access stop --stale --cluster`` knows it),
    reached with the cluster's credentials profile.
    """
    from piceli.k8s.access import port_conflicts

    kubeconfig, context = ui_forward._credentials(cluster, None)
    try:
        token = ui_forward._launch_reader(kubeconfig, context)
    except ui_forward.LaunchError as error:
        reject(error.code)
    registry = ui_forward.ui_registry()
    if registry is not None:
        registry.reap_orphans()  # forwards of a piceli that crashed
    item = ui_forward.ui_shortcut()
    taken = port_conflicts(
        [item],
        recognise_owner=ui_forward.ui_holder_check(
            kubeconfig, context, registry=registry
        ),
    )
    if taken:
        say(f"piceli: ui {taken[0].describe()}")
        if any(getattr(getattr(c, "holder", None), "piceli", False) for c in taken):
            say(
                "piceli: stop piceli's stale processes with: "
                + ui_forward.stale_ui_command(cluster, None)
            )
        reject(
            "access-port-conflict",
            conflicts=[conflict.to_dict() for conflict in taken],
        )
    return ui_forward.launch_url(token), registry, item


def stop(
    target: Annotated[
        str | None,
        typer.Argument(
            help=TARGET_HELP + "; omit it with --cluster/--profile (the UI forward)",
            show_default=False,
        ),
    ] = None,
    stale: Annotated[
        bool,
        typer.Option(
            "--stale",
            help="Stop Piceli's own processes for this app that hold its ports "
            "(required: the only mode)",
        ),
    ] = False,
    port: Annotated[
        list[int] | None,
        typer.Option(
            "--port",
            min=1,
            max=65535,
            help="Also check this loopback port (a dashboard, observe serve or "
            "operator serve port); repeatable",
        ),
    ] = None,
    cluster: Annotated[
        str | None,
        typer.Option(
            "--cluster",
            help="Instead of TARGET: the Cluster (MODULE:ATTR) whose `piceli access "
            "ui` forward to stop",
            show_default=False,
        ),
    ] = None,
    profile: Annotated[
        str | None,
        typer.Option(
            "--profile",
            help="Instead of TARGET: the credential profile whose `piceli access "
            "ui` forward to stop",
            show_default=False,
        ),
    ] = None,
) -> None:
    """Stop Piceli's stale forwards and servers for the app; never another process.

    Checks every declared forward's local port (and each --port). A port held
    by Piceli's own process for this app (the ``kubectl port-forward`` it
    started, orphaned or still supervised, or ``piceli access``, ``observe
    serve`` or ``operator serve`` for the same target) is freed with SIGTERM
    to that process (a forward's supervisor rather than its ``kubectl``).
    Any other holder is left alone and named by its pid only. Prints one JSON
    object; exit 1 when a Piceli process still holds its port afterwards.

    With ``--cluster MODULE:ATTR`` or ``--profile NAME`` instead of TARGET it
    checks the port of `piceli access ui` (8790): a stale `piceli access ui`
    for that cluster's credentials (its supervised forward, or the orphaned
    one) is stopped the same way.
    """
    if target is None or cluster is not None or profile is not None:
        _stop_ui(target, stale, cluster, profile, port)
        return
    resolved = _resolve(target)
    if not stale:
        say("piceli: access stop only stops stale piceli processes: add --stale")
        reject("access-stop-needs-stale")
    ports = [item.local_port for item in resolved.shortcuts] + list(port or ())
    if not ports:
        reject("access-none-declared")
    result = stop_stale(ports, holder_check(resolved, _names(target)))
    _report_stopped(result, {"app": resolved.name, "namespace": resolved.namespace})


def _stop_ui(
    target: str | None,
    stale: bool,
    cluster: str | None,
    profile: str | None,
    port: list[int] | None,
) -> None:
    """``access stop --stale --cluster/--profile``: the UI forward's port."""
    from piceli.infra.ui_install import NAMESPACE as UI_NAMESPACE
    from piceli.infra.ui_install import PORT as UI_PORT
    from piceli.k8s.cli.ui_forward import _credentials, ui_holder_check, ui_registry

    if target is not None:
        say("piceli: name either TARGET or --cluster/--profile (the UI), not both")
        reject("access-ui-target-required")
    if cluster is None and profile is None:
        say("piceli: name TARGET, or --cluster/--profile for the UI forward")
        reject("access-target-invalid")
    kubeconfig, context = _credentials(cluster, profile)
    if not stale:
        say("piceli: access stop only stops stale piceli processes: add --stale")
        reject("access-stop-needs-stale")
    check = ui_holder_check(kubeconfig, context, registry=ui_registry())
    result = stop_stale([UI_PORT, *(port or ())], check)
    _report_stopped(result, {"app": "ui", "namespace": UI_NAMESPACE})


def _report_stopped(result: dict[str, Any], identity: dict[str, Any]) -> None:
    for item in result["stopped"]:
        what = "forward" if item["holder"] == "piceli-forward" else "process"
        say(
            f"piceli: stopped piceli's {what} holding port {item['port']} "
            f"(pid {item['pid']})"
        )
    for item in result["left"]:
        owner = item.get("owner")
        holder = f"pid {owner['pid']}" if owner else "an unidentified process"
        say(
            f"piceli: port {item['port']} is held by {holder}, not by piceli for "
            "this app: left alone"
        )
    body = {**identity, **result}
    if result["failed"]:
        for item in result["failed"]:
            say(
                f"piceli: port {item['port']} is still held after stopping pid "
                f"{item['pid']}; run the command again"
            )
        fail("access-stop-incomplete", **body)
    if not result["stopped"]:
        say("piceli: no stale piceli process holds this app's ports")
    emit_json({"state": "succeeded", **body})


class _AccessGroup(TyperGroup):
    """``piceli access TARGET …`` runs the forwards; ``access stop …`` stops.

    Any first argument that is not a subcommand (a TARGET, an option,
    ``--help``) goes to the hidden default command, so ``piceli access
    TARGET`` works as before.
    """

    default_command = "run"

    def parse_args(self, ctx: Any, args: list[str]) -> list[str]:
        if not args or args[0] not in self.commands:
            args = [self.default_command, *args]
        return super().parse_args(ctx, args)

    def resolve_command(self, ctx: Any, args: list[str]) -> Any:
        name, command, rest = super().resolve_command(ctx, args)
        # Usage and errors read ``piceli access TARGET``, not ``access run``.
        return ("" if name == self.default_command else name), command, rest


class _DefaultContext(typer.Context):
    @property
    def command_path(self) -> str:
        return str(super().command_path).rstrip()


class _DefaultCommand(TyperCommand):
    context_class = _DefaultContext


access_app = typer.Typer(cls=_AccessGroup, rich_markup_mode=None)
access_app.command("run", hidden=True, cls=_DefaultCommand)(access)
access_app.command("stop")(stop)
access_app.command("ui")(access_ui)


def register(app: typer.Typer) -> None:
    """Add ``access`` (with ``access stop``) and ``status`` to the root application."""
    app.add_typer(access_app, name="access", help=access.__doc__)
    app.command("status")(status)
