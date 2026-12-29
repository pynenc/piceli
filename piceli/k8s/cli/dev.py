"""``piceli dev …``: development builds on a cluster builder (0.18.0).

Human text (the run's log, progress) goes to stderr; with ``--json`` one
``piceli.dev-run.v1`` object goes to stdout. Exit codes: 0 the command
passed, 1 it failed, timed out, was cancelled or the run broke, 2 refused.

0.103.0: ``piceli dev hold --host H --for 10m --reason R`` holds a docker or
native build host (:mod:`piceli.dev.hosts`): no new run starts there, nor a
``builder serve`` build; it waits up to ``--drain-timeout`` for what runs to
end and says what still runs. With ``-- CMD`` it runs CMD while holding and
ends the hold when CMD exits (its exit code is CMD's); without, the hold
stays until ``--for`` passes or ``--release``. ``piceli dev hosts`` shows
the hold.

0.103.0: ``dev run --publish NAME=PATH --reads PATH`` keeps a passing run's
output on its build host for host builds to reuse
(:mod:`piceli.dev.outputs`); only docker and native build hosts keep them,
so the cluster's builder node is never chosen for such a run
(``dev-run-invalid`` when no other host can take it).

0.105.0: ``--reads SOURCE:PATH`` reads a source the run ships (an unknown one
is ``dev-reads-source-unknown``); the run's ``--env`` variables are in the
key, and with ``--key-toolchain`` the toolchain version. A host that declares
``ssh`` is reached through it from every machine but its own
(:meth:`piceli.dev.model.BuildHost.transport`); ``dev hosts`` shows which.
"""

from __future__ import annotations

import getpass
import os
import re
import socket
import threading
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from pathlib import Path
from typing import Annotated, Any

import typer

from piceli.cli_contract import EXIT_FAILED, emit_json, reject, say
from piceli.k8s.cli.cluster import (
    JsonOption,
    TransportOption,
    connect,
    load_cluster,
    report_through,
)
from piceli.k8s.cli.cluster import (
    _guard as _cluster_guard,
)

app = typer.Typer(
    rich_markup_mode=None,
    help="Development builds: your build and test commands on the cluster's builder.",
)

ClusterOption = Annotated[
    str,
    typer.Option(
        "--cluster",
        envvar="PICELI_DEV_CLUSTER",
        help="MODULE:ATTR of the piceli.infra.Cluster with dev=DevBuilds(...) "
        "(or PICELI_DEV_CLUSTER)",
        show_default=False,
    ),
]
AllowExecOption = Annotated[
    bool,
    typer.Option("--allow-exec", help="Allow the profile's exec credential plugin"),
]
ExecSha256Option = Annotated[
    str | None,
    typer.Option("--exec-sha256", help="Pin the exec credential plugin's sha256"),
]
_LABEL_CHARS = re.compile(r"[^a-z0-9._-]+")


def requester_label(value: str | None) -> str:
    """The requester as a label value (``PICELI_DEV_REQUESTER``, else user@host)."""
    text = (
        value
        or os.environ.get("PICELI_DEV_REQUESTER")
        or (f"{getpass.getuser()}-{socket.gethostname().split('.')[0]}")
    )
    slug = _LABEL_CHARS.sub("-", text.lower()).strip("-._")[:63].strip("-._")
    return slug or "anonymous"


def run_summary(result: dict[str, Any]) -> str:
    durations = result.get("durations") or {}
    parts = [
        f"{name} {durations[name]:.0f}s"
        for name in ("queue", "transfer", "sync", "fetch", "build", "test")
        if name in durations
    ]
    cache = result.get("cache") or {}
    tests = result.get("tests") or {}
    line = (
        f"run {result.get('run')}: {result.get('state')}"
        + (
            f" (exit {result['exit_code']})"
            if result.get("exit_code") not in (None, 0)
            else ""
        )
        + f" in {durations.get('total', 0):.0f}s"
        + (f" [{', '.join(parts)}]" if parts else "")
    )
    if tests:
        line += f"; tests {tests.get('passed')} passed, {tests.get('failed')} failed"
    if cache.get("lineage"):
        warmth = (
            "warm"
            if cache.get("warm")
            else "cold for this command"
            if cache.get("tree_warm")
            else "cold"
        )
        line += f"; lineage {cache['lineage']} ({warmth}"
        if cache.get("warm_wait_seconds"):
            line += f", waited {cache['warm_wait_seconds']:.0f} s for it"
        if cache.get("crates_compiled") is not None:
            line += f", {cache['crates_compiled']} crates compiled"
        line += ")"
    repaired = cache.get("repaired") or {}
    if repaired:
        line += f"; corrupted cache ({repaired.get('kind')}) repaired: " + (
            ", ".join(repaired.get("crates") or ())
            # 0.69.0: a damaged lineage loses its whole target/.
            or ("target/ removed" if repaired.get("kind") == "lineage" else "")
        )
        if cache.get("damaged"):
            line += "; the lineage was still damaged and is removed"
    elif (cache.get("suspect") or {}).get("kind") == "registry-src":
        # 0.77.0: a damaged extracted crate the run could not remove.
        line += (
            "; a crate's extracted source looks damaged: piceli dev cache clear "
            "--registry-src "
            + " ".join(
                f"--crate {name}" for name in cache["suspect"].get("crates") or ()
            )
        )
    elif (cache.get("suspect") or {}).get("kind"):
        line += (
            f"; the cache looks corrupted ({cache['suspect']['kind']}): "
            "piceli dev cache clear --lineage NAME"
        )
    if result.get("reason") and result.get("state") != "passed":
        line += f" ({result['reason']})"
    ended_by = result.get("signal") or {}
    if ended_by and result.get("state") != "passed":
        line += f"; killed by {ended_by.get('name')}" + (
            f" ({result['cause']})" if result.get("cause") else ""
        )
    return line


def _publish(items: Sequence[str]) -> dict[str, str]:
    """0.103.0: ``--publish NAME=PATH`` (repeat), each name once."""
    from piceli.dev.model import DevError

    found: dict[str, str] = {}
    for item in items:
        name, sep, path = item.partition("=")
        if not sep or not name or not path:
            raise DevError("dev-run-invalid", f"--publish {item!r}: use NAME=PATH")
        if name in found:
            raise DevError("dev-run-invalid", f"--publish {name}: given twice")
        found[name] = path
    return found


def _run_env(items: Sequence[str]) -> dict[str, str]:
    """``--env NAME=VALUE`` or ``--env NAME`` (its value in this shell)."""
    from piceli.dev.model import DevError

    env: dict[str, str] = {}
    for item in items:
        name, sep, value = item.partition("=")
        if not sep:
            if name not in os.environ:
                raise DevError("dev-run-invalid", f"--env {name}: not set here")
            value = os.environ[name]
        env[name] = value
    return env


def _artifact_max(value: str) -> int:
    """0.129.0: ``--artifact-max`` (``4Gi``) in bytes."""
    from piceli.dev.model import DevError, bytes_of

    size = bytes_of(value)
    if size <= 0:
        raise DevError(
            "dev-run-invalid", f"--artifact-max {value}: give a size such as 4Gi"
        )
    return size


@app.command("run")
def run(
    command: Annotated[
        list[str],
        typer.Argument(help="The command, after --", show_default=False),
    ],
    cluster: ClusterOption,
    ref: Annotated[
        str | None,
        typer.Option(
            "--ref", help="Build this commit (branch, tag or sha) of the repository"
        ),
    ] = None,
    worktree: Annotated[
        Path | None,
        typer.Option(
            "--worktree",
            help="Build this working tree as it is on disk (uncommitted and new files; "
            "not Git's ignored ones). The default without --ref: here",
        ),
    ] = None,
    repo: Annotated[
        Path,
        typer.Option(
            "--repo", help="The root source's repository with --ref (default: here)"
        ),
    ] = Path("."),
    name: Annotated[
        str | None,
        typer.Option(
            "--name",
            help="The root source's name and lineage (default: the repository's main checkout directory, shared by its worktrees)",
        ),
    ] = None,
    cwd: Annotated[
        str | None,
        typer.Option(
            "--cwd",
            help="Where the command runs, inside the root source (default: your directory's place in it)",
        ),
    ] = None,
    source: Annotated[
        list[str] | None,
        typer.Option(
            "--source",
            help="A sibling source NAME=PATH@REF (repeat); it sits next to the root, as ../NAME",
        ),
    ] = None,
    profile: Annotated[
        str | None,
        typer.Option("--profile", help="A DevProfile name (default: the first)"),
    ] = None,
    node: Annotated[
        str | None,
        typer.Option("--node", help="The builder node (must be the declared one)"),
    ] = None,
    host: Annotated[
        str | None,
        typer.Option(
            "--host",
            envvar="PICELI_DEV_HOST",
            help="Run on this declared build host only (default: the first that is "
            "up, with a free slot first; the next one if it turns out down)",
        ),
    ] = None,
    platform: Annotated[
        str | None,
        typer.Option(
            "--platform",
            help="linux/amd64 or linux/arm64 (default: the host's own; a docker "
            "host runs another one emulated, slower)",
        ),
    ] = None,
    priority: Annotated[
        str,
        typer.Option("--priority", help="round (integration rounds), agent or normal"),
    ] = "agent",
    requester: Annotated[
        str | None,
        typer.Option(
            "--requester",
            help="Who asks (fair share; default PICELI_DEV_REQUESTER or user-host)",
        ),
    ] = None,
    artifact: Annotated[
        list[str] | None,
        typer.Option(
            "--artifact",
            help="Copy back files matching this glob (target/... is the target dir; repeat)",
        ),
    ] = None,
    artifacts_dir: Annotated[
        Path, typer.Option("--artifacts-dir", help="Where artifacts land (under RUN/)")
    ] = Path("piceli-dev-artifacts"),
    artifact_max: Annotated[
        str,
        typer.Option(
            "--artifact-max",
            help="The most all artifacts may hold together; a run with a file "
            "over it fails (0.129.0)",
        ),
    ] = "512Mi",
    env: Annotated[
        list[str] | None,
        typer.Option(
            "--env",
            help="NAME=VALUE, or NAME for its value here, over the profile's env "
            "for this run (repeat; not for secrets: the run's Job shows it)",
        ),
    ] = None,
    publish: Annotated[
        list[str] | None,
        typer.Option(
            "--publish",
            help="NAME=PATH: when the run passes, keep PATH (in the repository, "
            "or target/... in the target dir) on the build host for host builds "
            "to reuse (repeat; needs --reads; 0.103.0)",
        ),
    ] = None,
    reads: Annotated[
        list[str] | None,
        typer.Option(
            "--reads",
            help="A path the published outputs are made from: PATH of the root "
            "source, or SOURCE:PATH of a source the run ships with --source "
            "(repeat; their tracked files make the outputs' key; 0.103.0, "
            "SOURCE: 0.105.0)",
        ),
    ] = None,
    key_toolchain: Annotated[
        bool,
        typer.Option(
            "--key-toolchain",
            help="Put the toolchain version (the profile's toolchain probe, "
            "read on the host) in the published outputs' keys; the host "
            "build's reuse_toolchain must read the same (0.105.0)",
        ),
    ] = False,
    queue_timeout: Annotated[
        int, typer.Option("--queue-timeout", help="Seconds to wait for a slot", min=1)
    ] = 3600,
    unschedulable_seconds: Annotated[
        int,
        typer.Option(
            "--unschedulable-seconds",
            help="Fail when the run's pod finds no node for this long, with the "
            "scheduler's reason (0.35.0)",
            min=1,
        ),
    ] = 60,
    quiet: Annotated[
        bool,
        typer.Option(
            "--quiet",
            help="Do not stream the run's log (the tail is still in the result)",
        ),
    ] = False,
    keep: Annotated[
        bool, typer.Option("--keep", help="Keep the run's Job (debugging)")
    ] = False,
    allow_exec: AllowExecOption = False,
    exec_sha256: ExecSha256Option = None,
    transport: TransportOption = "https",
    as_json: JsonOption = False,
) -> None:
    """Run COMMAND on the builder for a commit (--ref) or a working tree (default: here)."""
    from piceli.dev.client import RunRequest
    from piceli.dev.client import run as run_on
    from piceli.dev.cluster import DevCluster
    from piceli.dev.model import DevError
    from piceli.dev.pack import parse_source, repository_name, toplevel

    declared = load_cluster(cluster)
    report_through(declared, transport, allow_exec, exec_sha256)
    try:
        if ref is not None and worktree is not None:
            raise DevError("dev-run-invalid", "give --ref or --worktree, not both")
        root_dir = toplevel(repo if ref is not None else (worktree or Path(".")))
        here = Path.cwd().resolve()
        where = cwd
        if where is None:
            where = (
                str(here.relative_to(root_dir.resolve()))
                if here.is_relative_to(root_dir.resolve())
                else "."
            )
        from piceli.dev.pack import SourceRequest

        request = RunRequest(
            root=SourceRequest(name or repository_name(root_dir), root_dir, ref),
            command=list(command),
            extras=[parse_source(text) for text in source or ()],
            cwd=where,
            profile=profile,
            requester=requester_label(requester),
            priority=priority,
            artifacts=list(artifact or ()),
            artifacts_dir=artifacts_dir,
            artifact_max_bytes=_artifact_max(artifact_max),
            queue_timeout=float(queue_timeout),
            unschedulable_timeout=float(unschedulable_seconds),
            keep=keep,
            env=_run_env(env or ()),
            publish=_publish(publish or ()),
            reads=list(reads or ()),
            key_toolchain=key_toolchain,
            traceparent=_caller_trace(),
        )
    except DevError as error:
        reject(error.code, str(error))
    dev = declared.dev
    hosts_keep = dev is not None and any(h.kind != "cluster" for h in dev.hosts)
    if request.publish and not hosts_keep:
        # 0.103.0: outputs live on build hosts, never on the cluster's node.
        reject(
            "dev-run-invalid",
            "--publish: outputs live on docker or native build hosts; "
            "this cluster declares none",
        )
    if dev is None:
        # No local declaration: the cluster's installed one, on its builder
        # node only (as before 0.20).
        with (
            connect(declared, transport, allow_exec, exec_sha256) as api,
            _cluster_guard(),
        ):
            port = DevCluster(api)
            installed = port.config()
            if installed is None:
                reject(
                    "dev-not-enabled",
                    f"development builds are not installed on {declared.name}: "
                    "declare Cluster(dev=DevBuilds(...)) and run piceli cluster init",
                )
            if node is not None and node != installed.node:
                reject(
                    "dev-run-invalid",
                    f"--node {node}: runs go to the builder {installed.node}",
                )
            try:
                result: dict[str, Any] = run_on(
                    port, installed, request, say=say, log=None if quiet else say
                )
            except DevError as error:
                reject(error.code, str(error))
        _finish_run(result, quiet, as_json)
        return
    if node is not None and node != dev.node:
        reject("dev-run-invalid", f"--node {node}: runs go to the builder {dev.node}")
    from piceli.dev.hosts import UNAVAILABLE, HostState, candidates, probe
    from piceli.dev.ledger import home_of

    probed: list[HostState] = []

    def probe_one(item: Any) -> HostState:
        state = probe(
            item,
            cluster_up=lambda: _cluster_up(
                declared, item.node, transport, allow_exec, exec_sha256
            ),
        )
        probed.append(state)
        return state

    try:
        states = candidates(
            dev,
            requested=host
            or (
                node and next((h.name for h in dev.hosts if h.kind == "cluster"), None)
            ),
            platform=platform,
            probe=probe_one,
        )
    except DevError as error:
        reject(error.code, str(error))
    if request.publish:
        # 0.103.0: only build hosts keep published outputs.
        states = [state for state in states if state.host.kind != "cluster"]
        if not states:
            reject(
                "dev-run-invalid",
                "--publish: outputs live on docker or native build hosts; "
                "none of them can take this run",
            )
    for skipped in probed:
        if skipped.up and skipped.quarantined is not None:
            say(
                f"piceli: skipping build host {skipped.host.name}: quarantined: "
                f"{skipped.quarantined} (piceli dev release-host {skipped.host.name})"
            )
    result = {}
    for index, state in enumerate(states):
        chosen = state.host
        try:
            if chosen.kind == "cluster":
                with (
                    connect(declared, transport, allow_exec, exec_sha256) as api,
                    _cluster_guard(),
                ):
                    port = DevCluster(api)
                    installed = port.config()
                    if installed is None:
                        reject(
                            "dev-not-enabled",
                            f"development builds are not installed on "
                            f"{declared.name}: run piceli cluster init",
                        )
                    if dev is not None:
                        from piceli.dev.model import config_drift

                        drift = config_drift(installed, dev)
                        if drift:
                            # 0.90.0: the runs use the installed config.
                            say(
                                "piceli: the installed development config "
                                "differs from the declared one ("
                                + "; ".join(drift)
                                + "); piceli cluster init applies it"
                            )
                    # 0.145.0: the machine's ledger is kept by the docker
                    # host declared on the same machine (none: no ledger).
                    result = run_on(
                        port, installed, request, say=say,
                        log=None if quiet else say, host=chosen,
                        ledger=home_of(chosen, dev),
                    )  # fmt: skip
            else:
                from piceli.dev.hosts import DockerPort, NativePort

                host_port: Any = (
                    DockerPort(chosen, dev, platform=platform)
                    if chosen.kind == "docker"
                    else NativePort(chosen, dev)
                )
                result = run_on(
                    host_port, dev, request, say=say,
                    log=None if quiet else say, host=chosen,
                    ledger=home_of(chosen, dev),
                )  # fmt: skip
        except DevError as error:
            reject(error.code, str(error))
        _record_health(chosen, result)
        if result.get("reason") == UNAVAILABLE and index + 1 < len(states):
            # 0.20: the host went down between the check and the run.
            say(
                f"piceli: {result.get('message')}; trying {states[index + 1].host.name}"
            )
            continue
        break
    _finish_run(result, quiet, as_json)


def _caller_trace() -> str | None:
    """0.142.0: ``TRACEPARENT`` of the environment, the W3C trace context of
    whoever started this run; an invalid one is ignored, said once."""
    from piceli.dev.nix_verify import traceparent_ids

    value = os.environ.get("TRACEPARENT", "").strip()
    if not value:
        return None
    if traceparent_ids(value) is None:
        say(
            "piceli: TRACEPARENT ignored: it is not "
            "00-<32 hex>-<16 hex>-<2 hex>, ids not all zeros"
        )
        return None
    return value


def _record_health(chosen: Any, result: dict[str, Any]) -> None:
    """0.22: a run that showed a machine-health signature records an event on
    its docker or native host; the host may now be quarantined."""
    signal = result.get("health")
    if not isinstance(signal, dict) or chosen.kind == "cluster":
        return
    from piceli.dev.health import Health, describe_quarantine
    from piceli.dev.model import DevError

    try:
        health = Health.of(chosen)
        found = None if health is None else health.record(signal, "dev-run")
    except (DevError, OSError) as error:
        say(f"piceli: the health event of {chosen.name} was not recorded ({error})")
        return
    say(
        f"piceli: health event on build host {chosen.name}: {signal.get('kind')}"
        + (f" ({signal.get('line')})" if signal.get("line") else "")
    )
    if found is not None:
        result["host_quarantined"] = found
        say(f"piceli: {describe_quarantine(chosen.name, found)}")


def _finish_run(result: dict[str, Any], quiet: bool, as_json: bool) -> None:
    say(run_summary(result))
    if result.get("reason") in (
        "dev-api-unreachable",
        "dev-artifacts-too-large",
        "dev-cache-no-room",
        "dev-run-out-of-memory",
    ) or (result.get("reason") == "dev-run-failed" and result.get("message")):
        say(str(result.get("message")))
    if result.get("artifacts_unmatched"):  # 0.143.0: said, not a failure
        from piceli.dev.pod import unmatched_message

        say(unmatched_message([str(i) for i in result["artifacts_unmatched"]]))
    if result.get("state") != "passed" and result.get("first_error"):
        say("first error:")
        for line in result["first_error"]:
            say(f"  | {line}")
    if result.get("state") != "passed" and quiet:
        say("last lines:")
        for line in result.get("log_tail") or ():
            say(f"  | {line}")
    if as_json:
        emit_json(result)
    if result.get("state") != "passed":
        raise typer.Exit(1)


def _cluster_up(
    declared: Any,
    node: str | None,
    transport: str,
    allow_exec: bool,
    exec_sha256: str | None,
) -> bool:
    """Whether the in-cluster host can take runs: the API answers and its
    node is Ready and schedulable (a cordoned builder is skipped)."""
    from piceli.gitops.install import Api
    from piceli.k8s.cli.cluster import exec_policy
    from piceli.k8s.ops.provider_factory import api_client_from_kubeconfig
    from piceli.profiles import override, resolve

    if node is None:
        return False
    try:
        found = resolve(override() or declared.credentials)
        client = api_client_from_kubeconfig(
            found.kubeconfig.absolute(), found.context, transport=transport,  # type: ignore[arg-type]
            exec_policy=exec_policy(allow_exec, exec_sha256),
        )  # fmt: skip
        raw = Api(client).call(f"/api/v1/nodes/{node}", "GET")
    except Exception:
        return False
    if not isinstance(raw, dict) or (raw.get("spec") or {}).get("unschedulable"):
        return False
    return any(
        item.get("type") == "Ready" and item.get("status") == "True"
        for item in (raw.get("status") or {}).get("conditions") or ()
    )


def register(root: typer.Typer) -> None:
    from piceli.k8s.cli.dev_nix import register as register_nix

    register_nix(app)
    root.add_typer(app, name="dev")


def _port(
    cluster: str, transport: str, allow_exec: bool, exec_sha256: str | None
) -> Any:
    """A context manager yielding ``(DevCluster, DevBuilds)`` (refusal when not installed)."""
    from contextlib import contextmanager

    from piceli.dev.cluster import DevCluster

    declared = load_cluster(cluster)

    @contextmanager
    def opened() -> Any:
        with (
            connect(declared, transport, allow_exec, exec_sha256) as api,
            _cluster_guard(),
        ):
            port = DevCluster(api)
            dev = port.config()
            if dev is None:
                reject(
                    "dev-not-enabled",
                    f"development builds are not installed on {declared.name}",
                )
            yield port, dev

    return opened()


def queue_view(port: Any, dev: Any, now: float) -> dict[str, Any]:
    """Runs, queue and cache use from the live Jobs and the scheduler's status."""
    from piceli.dev.scheduler import (
        STATUS_SCHEMA,
        alive,
        auto_slots,
        order,
        run_summary,
        state_of,
    )

    jobs = port.jobs()
    status = port.status() or {}
    running = [job for job in jobs if state_of(job) == "running"]
    queued = [job for job in jobs if state_of(job) == "queued"]
    finished = [job for job in jobs if state_of(job) in {"complete", "failed"}]
    why = {
        str(item.get("run")): str(item["waiting_for"])
        for item in status.get("queued") or ()
        if isinstance(item, dict) and item.get("waiting_for")
    }
    slots = status.get("slots") or auto_slots(
        dev, None if isinstance(dev.slots, int) else port.node(dev.node)
    )
    return {
        "schema": STATUS_SCHEMA,
        "node": dev.node,
        "slots": slots,
        "scheduler": {"alive": alive(status, now), "at": status.get("scheduler_at")},
        "running": [run_summary(job, now) for job in running],
        "queued": [
            {
                **summary,
                "position": index + 1,
                **(
                    {"waiting_for": why[summary["run"]]}
                    if summary["run"] in why
                    else {}
                ),
            }
            for index, summary in enumerate(
                run_summary(job, now) for job in order(queued, running)
            )
        ],
        "finishing": [run_summary(job, now) for job in finished],
        "recent": list(status.get("recent") or ()),
        "cache": dict(status.get("cache") or {}),
        # 0.54.0: why the scheduler starts no run (it published it, the view
        # dropped it), and the node's disk pressure.
        **{key: status[key] for key in ("held", "node_disk_pressure") if key in status},
    }


#: 0.53.0: the most lineages ``dev status`` prints (``--json`` has them all).
SHOWN_LINEAGES = 10


def _span(seconds: float) -> str:
    seconds = max(0.0, seconds)
    if seconds < 120:
        return f"{seconds:.0f} s"
    if seconds < 7200:
        return f"{seconds / 60:.0f} min"
    if seconds < 172800:
        return f"{seconds / 3600:.1f} h"
    return f"{seconds / 86400:.0f} d"


def lineage_lines(cache: dict[str, Any], now: float) -> list[str]:
    """0.53.0: one line per lineage of a cache report, largest first.

    0.71.0: a quarantined lineage comes first, with ``?`` bytes and how to
    remove it."""
    found = [item for item in cache.get("lineages") or () if isinstance(item, dict)]
    # 0.71.0: quarantined ones first (a person must act on them).
    found.sort(
        key=lambda item: (not item.get("quarantined"), -int(item.get("bytes") or 0))
    )
    lines = []
    for item in found[:SHOWN_LINEAGES]:
        if item.get("quarantined"):
            # 0.71.0: set aside, its files unreadable; a person removes it.
            lines.append(
                f"    {item.get('name')!s:<28} {'?':>6} GiB  quarantined "
                f"({item.get('error') or 'damaged'}); remove "
                f"{item.get('path') or 'it'} from the cache by hand"
            )
            continue
        if item.get("busy"):
            paused = item.get("paused") or {}
            since = paused.get("since") if paused else item.get("taken_at")
            state = (
                f"paused ({paused.get('reason')})" if paused else "running"
            ) + f" {item.get('run') or '?'}"
            if item.get("hint"):
                state += f" ({item['hint']})"
            if isinstance(since, int | float):
                state += f" for {_span(now - since)}"
            if int(item.get("expected_bytes") or 0) > int(item.get("bytes") or 0):
                # 0.131.0: the size is the last measured one; what is coming.
                state += f", may reach {item['expected_bytes'] / 2**30:.1f} GiB"
        else:
            state = "free"
            if isinstance(item.get("last_used"), int | float):
                state += f", used {_span(now - item['last_used'])} ago"
        lines.append(
            f"    {item.get('name')!s:<28} "
            f"{int(item.get('bytes') or 0) / 2**30:6.1f} GiB  {state}"
        )
    if len(found) > SHOWN_LINEAGES:
        lines.append(
            f"    ... {len(found) - SHOWN_LINEAGES} more lineage(s) (--json lists all)"
        )
    return lines


@app.command("hosts")
def hosts(
    cluster: ClusterOption,
    allow_exec: AllowExecOption = False,
    exec_sha256: ExecSha256Option = None,
    transport: TransportOption = "https",
    as_json: JsonOption = False,
) -> None:
    """Each declared build host: up or down (why), platforms, slots, runs and
    queue; a docker or native host's cache and lineages (0.103.0: its hold)."""
    import time

    from piceli.dev.hosts import host_cache, probe

    declared = load_cluster(cluster)
    dev = declared.dev
    if dev is None:
        reject(
            "dev-not-enabled",
            f"{declared.name} declares no development builds: add "
            "Cluster(dev=DevBuilds(...))",
        )

    def cluster_up(node: str | None) -> Callable[[], bool]:
        return lambda: _cluster_up(declared, node, transport, allow_exec, exec_sha256)

    states = [probe(item, cluster_up=cluster_up(item.node)) for item in dev.hosts]
    for state in states:
        if state.host.kind == "cluster" and state.up:
            # 0.104.0: the builder node's hold lives in the cluster.
            found = _cluster_hold(declared, transport, allow_exec, exec_sha256)
            if found is not None:
                state.queue = {**(state.queue or {}), "hold": found}
        if state.up and state.host.kind in {"docker", "native"}:
            # 0.53.0: the host's own lineages, from its last budget check.
            state.cache = host_cache(state.host, dev)
        say(
            f"{state.host.name:<12} {state.host.kind:<8} "
            + (
                f"up, {', '.join(state.platforms) or '?'}; "
                f"{state.running}/{state.host.slots} busy, {state.waiting} waiting"
                if state.up
                else f"down: {state.detail}"
            )
            # 0.25.0: a host declared runs=False only publishes.
            + ("" if state.host.runs else "; publishes Nix releases only (runs=False)")
        )
        health = state.health or {}
        if state.host.machine:  # 0.104.0; 0.105.0: and how it is reached
            from piceli.dev.hosts import machine_text

            say(f"{'':<12} {machine_text(state.host)}")
        held = state.hold
        if held is not None:  # 0.103.0
            until = _hold_epoch(held.get("until"))
            say(
                f"{'':<12} HELD by {held.get('by')} until {held.get('until')}"
                + (f" ({_span(until - time.time())} left)" if until else "")
                + f": {held.get('reason')} (piceli dev hold --host "
                f"{state.host.name} --release ends it)"
            )
        if state.quarantined is not None:
            say(
                f"{'':<12} QUARANTINED: {state.quarantined} "
                f"(piceli dev release-host {state.host.name})"
            )
        elif health.get("recent"):
            say(
                f"{'':<12} {health['recent']} health event(s) within the window "
                f"(quarantined at {(health.get('policy') or {}).get('after')})"
            )
        queue = state.queue or {}
        for item in queue.get("running") or ():  # 0.101.0
            say(
                f"{'':<12} running {item['run']} {item['requester']} "
                f"({item['priority']})"
            )
        for item in queue.get("waiting") or ():
            say(
                f"{'':<12} waiting #{item['position']} {item['run']} "
                f"{item['requester']} ({item['priority']}): {item['waiting_for']}"
            )
        for item in (queue.get("ended") or ())[:5]:
            say(
                f"{'':<12} ended   {item.get('run')}: {item.get('state')} "
                f"({item.get('reason')})"
                + (f" {item['message']}" if item.get("message") else "")
            )
        cache = state.cache or {}
        if isinstance(cache.get("used_bytes"), int):
            say(
                f"{'':<12} cache {cache['used_bytes'] / 2**30:.1f} GiB of "
                f"{int(cache.get('max_bytes') or 0) / 2**30:.1f} GiB"
            )
            for line in lineage_lines(cache, time.time()):
                say(line)
    if as_json:
        emit_json(
            {
                "schema": "piceli.dev-hosts.v1",
                "hosts": [state.describe() for state in states],
            }
        )


@app.command("release-host")
def release_host(
    name: Annotated[str, typer.Argument(help="The declared docker or native host")],
    cluster: ClusterOption,
    as_json: JsonOption = False,
) -> None:
    """Clear a build host's health events: it is no longer quarantined (0.22.0)."""
    from piceli.dev.health import Health
    from piceli.dev.model import DevError

    declared = load_cluster(cluster)
    dev = declared.dev
    chosen = dev.host(name) if dev is not None else None
    if chosen is None:
        reject("dev-host-unknown", f"no build host {name!r} is declared")
    if chosen.kind == "cluster":
        reject(
            "dev-host-unknown",
            f"{name} is the cluster's builder node: its health is the GitOps "
            f"controller's (piceli gitops release-host {chosen.node})",
        )
    try:
        health = Health.of(chosen)
        before = None if health is None else health.quarantined()
        cleared = 0 if health is None else health.release()
    except (DevError, OSError) as error:
        reject("dev-host-unavailable", f"build host {name}: {error}")
    say(
        f"build host {name}: {cleared} health event(s) cleared"
        + ("; no longer quarantined" if before is not None else "")
    )
    if as_json:
        emit_json(
            {
                "schema": "piceli.dev-host-release.v1",
                "host": name,
                "cleared": cleared,
                "was_quarantined": before is not None,
            }
        )


def _cluster_hold(
    declared: Any, transport: str, allow_exec: bool, exec_sha256: str | None
) -> dict[str, Any] | None:
    """0.104.0: the live hold of the cluster's builder node, or ``None``
    (also when the cluster cannot be read: ``dev hosts`` never fails on it)."""
    from piceli.dev.cluster import DevCluster
    from piceli.gitops.install import Api
    from piceli.k8s.cli.cluster import exec_policy
    from piceli.k8s.ops.provider_factory import api_client_from_kubeconfig
    from piceli.profiles import override, resolve

    try:
        found = resolve(override() or declared.credentials)
        client = api_client_from_kubeconfig(
            found.kubeconfig.absolute(), found.context, transport=transport,  # type: ignore[arg-type]
            exec_policy=exec_policy(allow_exec, exec_sha256),
        )  # fmt: skip
        return DevCluster(Api(client)).hold()
    except Exception:
        return None


def _hold_epoch(text: Any) -> float | None:
    from piceli.dev.hosts import _epoch

    return _epoch(text)


@contextmanager
def _held_queue(
    chosen: Any,
    dev: Any,
    cluster: str,
    transport: str,
    allow_exec: bool,
    exec_sha256: str | None,
) -> Iterator[Any]:
    """0.103.0: a docker or native host's queue. 0.104.0: the cluster's
    builder node's, held through the cluster (``piceli-dev-hold``) and, with
    ``machine``, with every docker and native host of that machine."""
    from piceli.dev.hosts import ClusterQueue, MachineQueue, host_queue, machine_mates

    if chosen.kind != "cluster":
        yield host_queue(chosen)
        return
    mates = machine_mates(dev, chosen)
    with _port(cluster, transport, allow_exec, exec_sha256) as (port, _installed):
        node = ClusterQueue(port)
        yield (
            MachineQueue(node, chosen, [(mate, host_queue(mate)) for mate in mates])
            if mates
            else node
        )


@contextmanager
def _ledger_left(
    queue: Any, home: Any, record: Any, entered: Any = None
) -> Iterator[None]:
    """0.145.0: around the release of the hold ``record``: its entry leaves
    the machine's ledger once it is released, and its facts go with its
    report. Without a report it leaves here."""
    from piceli.dev.ledger import leave_hold

    if home is None or record is None:
        yield
        return
    queues = [queue, *(mate for _host, mate in getattr(queue, "mates", ()))]
    reports = [r for q in queues if (r := getattr(q, "report", None)) is not None]
    lock = threading.Lock()
    facts: dict[str, dict[str, Any]] = {}

    def leave(_record: Any = None) -> dict[str, Any]:
        with lock:  # one entry a machine, however many of its hosts report
            if not facts:
                facts["said"] = leave_hold(home, record, entered)
            return facts["said"]

    for report in reports:
        report.ledger = leave
    yield
    if not reports:
        leave()


def _let_go(
    queue: Any, record: Any, host: str, home: Any = None, entered: Any = None
) -> bool:
    """0.103.0: end this command's own hold (one taken since by someone else
    stays); said, also when the host cannot be reached (it then ends at
    its ``until``)."""
    from piceli.dev.model import DevError

    try:
        with _ledger_left(queue, home, record, entered):
            released = bool(queue.release_hold(only=record))
    except DevError as error:
        say(
            f"build host {host}: the hold could not be removed ({error}); it ends "
            f"at {record['until']}"
        )
        return False
    if released:
        say(f"build host {host}: the hold is released")
    return released


@contextmanager
def _terminate_as_interrupt() -> Iterator[None]:
    """0.103.0: SIGTERM stops ``dev hold`` as Ctrl-C does (its hold is
    removed); signals are left alone outside the main thread."""
    import signal

    def interrupt(*_args: Any) -> None:
        raise KeyboardInterrupt

    try:
        previous = signal.signal(signal.SIGTERM, interrupt)
    except ValueError:  # not the main thread
        yield
        return
    try:
        yield
    finally:
        signal.signal(signal.SIGTERM, previous)


@app.command("hold")
def hold(
    cluster: ClusterOption,
    host: Annotated[
        str,
        typer.Option(
            "--host",
            help="The declared build host: docker, native or the cluster's "
            "builder node",
        ),
    ],
    command: Annotated[
        list[str] | None,
        typer.Argument(
            help="A command to run while holding, after --; the hold ends when "
            "it exits (with --json its stdout goes to stderr)",
            show_default=False,
        ),
    ] = None,
    for_: Annotated[
        str | None,
        typer.Option(
            "--for",
            help="How long the hold lasts at most (60, 30s, 10m, 1h); it ends by "
            "itself then, also when this command was killed",
        ),
    ] = None,
    reason: Annotated[
        str | None,
        typer.Option("--reason", help="Why (shown to everyone who waits)"),
    ] = None,
    drain_timeout: Annotated[
        str,
        typer.Option(
            "--drain-timeout",
            help="Wait at most this long for the runs and builds already "
            "running to end (0: do not wait)",
        ),
    ] = "5m",
    requester: Annotated[
        str | None,
        typer.Option(
            "--requester",
            help="Who holds it (default PICELI_DEV_REQUESTER or user-host)",
        ),
    ] = None,
    release: Annotated[
        bool,
        typer.Option("--release", help="End the host's hold now, whoever took it"),
    ] = False,
    allow_exec: AllowExecOption = False,
    exec_sha256: ExecSha256Option = None,
    transport: TransportOption = "https",
    as_json: JsonOption = False,
) -> None:
    """Hold a build host (0.103.0): no new dev run or builder build starts
    there; wait for the running ones to end; with -- CMD run it while holding.
    0.104.0: also the cluster's builder node, which holds every docker or
    native host that declares the same machine."""
    declared = load_cluster(cluster)
    report_through(declared, transport, allow_exec, exec_sha256)
    dev = declared.dev
    chosen = dev.host(host) if dev is not None else None
    if dev is None or chosen is None:
        reject("dev-host-unknown", f"no build host {host!r} is declared")
    with _held_queue(chosen, dev, cluster, transport, allow_exec, exec_sha256) as queue:
        _hold(
            queue, chosen, dev, host, command, for_, reason, drain_timeout,
            requester, release, as_json,
        )  # fmt: skip


def _hold(
    queue: Any,
    chosen: Any,
    dev: Any,
    host: str,
    command: list[str] | None,
    for_: str | None,
    reason: str | None,
    drain_timeout: str,
    requester: str | None,
    release: bool,
    as_json: bool,
) -> None:
    """``piceli dev hold`` on ``queue`` (the host's, or the node's and its
    machine's)."""
    import shlex
    import subprocess

    from piceli.dev import hosts as dev_hosts
    from piceli.dev.ledger import LedgerJob, enter_hold, home_of
    from piceli.dev.model import DevError, parse_seconds

    home = home_of(chosen, dev)  # 0.145.0: the machine's ledger
    entered: LedgerJob | None = None

    if release:
        if command:
            reject("dev-hold-invalid", "--release runs no command")
        try:
            found = queue.hold()
            with _ledger_left(queue, home, found):
                released = queue.release_hold()
        except DevError as error:
            reject(error.code, str(error))
        say(
            f"build host {host}: hold released ({dev_hosts.hold_text(found)})"
            if released and found is not None
            else f"build host {host}: not held"
        )
        if as_json:
            emit_json(
                {
                    "schema": dev_hosts.HOLD_SCHEMA,
                    "host": host,
                    "released": released and found is not None,
                    "hold": found,
                }
            )
        return
    if not for_ or not reason or not reason.strip():
        reject("dev-hold-invalid", "a hold needs --for DURATION and --reason TEXT")
    try:
        seconds = parse_seconds(for_)
        drain_seconds = parse_seconds(drain_timeout)
    except Exception as error:
        reject("dev-hold-invalid", str(error))
    if seconds <= 0:
        reject("dev-hold-invalid", "--for must be longer than 0 seconds")
    record = dev_hosts.hold_record(
        chosen.name,
        reason,
        requester_label(requester),
        seconds,
        machine=chosen.machine if chosen.kind == "cluster" else None,
    )
    try:
        taken = queue.take_hold(record, chosen.image or dev.image)
        current = None if taken else queue.hold()
    except DevError as error:
        reject(error.code, str(error))
    if not taken:
        reject(
            "dev-host-held",
            f"build host {host} is "
            + (dev_hosts.hold_text(current) if current else "held by someone else"),
            hold=current,
        )
    entered = enter_hold(home, record)  # returns at once
    where = dev_hosts.machine_text(chosen)  # 0.105.0
    say(
        f"build host {host}: {dev_hosts.hold_text(record)}"
        + (f" [{where}]" if where else "")
    )
    code: int | None = None
    try:
        with _terminate_as_interrupt():
            still = dev_hosts.drain(
                queue,
                timeout=float(drain_seconds),
                on_wait=lambda line: say(f"build host {host}: {line}"),
            )
            if getattr(queue, "report", None) is not None:  # 0.142.0
                queue.report.drained(record, len(still))
            say(
                f"build host {host}: drained: nothing runs"
                if not still
                else f"build host {host}: not drained after {drain_seconds}s; "
                f"still running: {dev_hosts.describe_running(still)}"
            )
            result: dict[str, Any] = {
                "schema": dev_hosts.HOLD_SCHEMA,
                **{key: record[key] for key in ("host", "reason", "by", "at", "until")},
                # 0.105.0: the machine the hold is on and how it was reached.
                **({"machine": chosen.machine} if chosen.machine else {}),
                **({"transport": tr} if (tr := chosen.transport()) else {}),
                "drained": not still,
                "still_running": still,
            }
            if command:
                say(f"build host {host}: running {shlex.join(command)} while held")
                try:
                    # With --json, stdout is the result's: CMD's goes to stderr.
                    done = subprocess.run(
                        command, check=False, stdout=2 if as_json else None
                    )
                    code = done.returncode
                except OSError as error:
                    say(f"build host {host}: {command[0]} did not start ({error})")
                    code = 127
    except KeyboardInterrupt:
        _let_go(queue, record, host, home, entered)
        say(f"build host {host}: interrupted")
        raise typer.Exit(EXIT_FAILED) from None
    except DevError as error:  # the host stopped answering: no hold left behind
        _let_go(queue, record, host, home, entered)
        reject(error.code, str(error))
    if command:
        say(f"build host {host}: {command[0]} exited {code}")
        result |= {
            "exit_code": code,
            "released": _let_go(queue, record, host, home, entered),
        }
    else:
        entered.wait()  # the entry is on its way: it outlives this command
        say(
            f"build host {host}: held until {record['until']} (piceli dev hold "
            f"--host {host} --release ends it sooner)"
        )
    if as_json:
        emit_json(result)
    if code:
        raise typer.Exit(code)


@app.command("exec")
def exec_(
    cluster: ClusterOption,
    host: Annotated[
        str,
        typer.Option("--host", help="A declared build host of the machine it runs on"),
    ],
    command: Annotated[
        list[str] | None,
        typer.Argument(
            help="The command, after --; it runs here, at once, with this "
            "terminal (with --json its stdout goes to stderr)",
            show_default=False,
        ),
    ] = None,
    class_: Annotated[
        str, typer.Option("--class", help="round, agent or normal")
    ] = "normal",
    name: Annotated[
        str | None,
        typer.Option(
            "--name",
            help="What it is called; commands of one name share what they are "
            "expected to use (default: the program's name, and only the same "
            "words share it)",
        ),
    ] = None,
    cores: Annotated[
        str | None,
        typer.Option("--cores", help="Cores expected until it ran once (8, 500m)"),
    ] = None,
    memory: Annotated[
        str | None,
        typer.Option("--memory", help="Memory expected until it ran once (16Gi)"),
    ] = None,
    measure_unit: Annotated[
        str | None,
        typer.Option(
            "--measure-unit",
            help="A systemd service that does the work for it (nix-daemon.service): "
            "what it uses is counted too",
        ),
    ] = None,
    requester: Annotated[
        str | None,
        typer.Option(
            "--requester",
            help="Who runs it (default PICELI_DEV_REQUESTER or user-host)",
        ),
    ] = None,
    as_json: JsonOption = False,
) -> None:
    """Run a command that Piceli does not start itself (a nix build, host
    tests) with an entry in its machine's ledger (0.145.0). It never waits;
    its exit code is this command's."""
    from piceli.dev.command import CLASSES, UNIT, run_command
    from piceli.dev.model import bytes_of, cpu_of

    if not command:
        reject("dev-exec-invalid", "give the command after --")
    if class_ not in CLASSES:
        reject("dev-exec-invalid", f"--class is one of {', '.join(CLASSES)}")
    if cores is not None and cpu_of(cores) <= 0:
        reject("dev-exec-invalid", "--cores is a CPU quantity (8, 500m)")
    if memory is not None and bytes_of(memory) <= 0:
        reject("dev-exec-invalid", "--memory is a size (16Gi)")
    if measure_unit is not None and not UNIT.fullmatch(measure_unit):
        reject("dev-exec-invalid", "--measure-unit is a service (nix-daemon.service)")
    dev = load_cluster(cluster).dev
    chosen = dev.host(host) if dev is not None else None
    if chosen is None:
        reject("dev-host-unknown", f"no build host {host!r} is declared")
    result = run_command(
        chosen,
        dev,
        command,
        class_=class_,
        name=name,
        cores=cpu_of(cores) if cores else None,
        memory=bytes_of(memory) if memory else None,
        unit=measure_unit,
        requester=requester_label(requester),
        traceparent=_caller_trace(),
        say=say,
        stdout=2 if as_json else None,
    )
    if as_json:
        emit_json(result)
    if result["exit_code"]:
        raise typer.Exit(result["exit_code"])


@app.command("status")
def status(
    cluster: ClusterOption,
    allow_exec: AllowExecOption = False,
    exec_sha256: ExecSha256Option = None,
    transport: TransportOption = "https",
    as_json: JsonOption = False,
) -> None:
    """Slots, running and queued runs (with their position), recent runs and cache use."""
    import time

    with _port(cluster, transport, allow_exec, exec_sha256) as (port, dev):
        view = queue_view(port, dev, time.time())
    from piceli.dev.ledger import homes, view_lines, views

    # 0.145.0: every job on each machine, what it holds and what is free.
    view["ledger"] = views(homes(dev))
    scheduler = view["scheduler"]
    say(
        f"dev builds on {view['node']}: {len(view['running'])}/{view['slots']} slots busy, "
        f"{len(view['queued'])} queued; scheduler "
        + ("alive" if scheduler["alive"] else "not running (runs start at once)")
    )
    for item in view["running"]:
        say(
            f"  running {item['run']} {item['requester']} ({item['priority']}, {item['profile']})"
        )
    if view.get("held"):  # 0.54.0
        say(f"  held    {view['held'].get('message') or view['held'].get('cause')}")
    for item in view["queued"]:
        say(
            f"  queued  #{item['position']} {item['run']} {item['requester']} ({item['priority']})"
            + (f": {item['waiting_for']}" if item.get("waiting_for") else "")
        )
    for item in view["recent"][:10]:
        say(
            f"  done    {item.get('run')} {item.get('requester')}: {item.get('state')}"
            + (f" ({item['reason']})" if item.get("reason") else "")
        )
        if item.get("reason") in ("dev-run-out-of-memory", "dev-run-failed"):
            if item.get("message"):  # 0.138.0
                say(f"          {item['message']}")
    cache = view["cache"]
    if cache.get("used_bytes") is not None:
        say(
            f"  cache   {cache['used_bytes'] / 2**30:.1f} GiB of "
            f"{(cache.get('max_bytes') or 0) / 2**30:.1f} GiB in lineages"
            + (f" (after the run that ended {cache['at']})" if cache.get("at") else "")
        )
        # 0.53.0: what each lineage held at that time, and which run held it.
        for line in lineage_lines(cache, time.time()):
            say(line)
    for machine in view["ledger"]:
        for line in view_lines(machine):
            say(line)
    if as_json:
        emit_json(view)


cache_app = typer.Typer(
    help="The development builds' cargo cache on the builder node.",
    no_args_is_help=True,
)
app.add_typer(cache_app, name="cache")


@cache_app.command("clear")
def cache_clear(
    cluster: ClusterOption,
    lineage: Annotated[
        str | None,
        typer.Option(
            "--lineage",
            help="KEY/N, KEY, or a root source name (every lineage of it); default: all",
        ),
    ] = None,
    crate: Annotated[
        list[str] | None,
        typer.Option(
            "--crate",
            help="Only this crate's artifacts and extracted sources (NAME: every "
            "version, or NAME-VERSION; repeat)",
        ),
    ] = None,
    registry_src: Annotated[
        bool,
        typer.Option(
            "--registry-src",
            help="Only the crates cargo extracted into the cache's cargo homes "
            "(registry/src; all, or --crate's), no lineage's target (0.77.0)",
        ),
    ] = False,
    host: Annotated[
        str | None,
        typer.Option(
            "--host",
            help="A declared docker or native build host's cache (0.20.0; "
            "default: the in-cluster builder's)",
        ),
    ] = None,
    allow_exec: AllowExecOption = False,
    exec_sha256: ExecSha256Option = None,
    transport: TransportOption = "https",
    as_json: JsonOption = False,
) -> None:
    """Empty free lineages' cargo targets (a corrupted cache); busy ones are skipped.

    0.77.0: --crate also removes that crate's extracted sources from the
    cache's cargo homes (cargo extracts them again from its checked .crate
    files); --registry-src removes only extracted sources. Never the .crate
    files nor the registry index."""
    import secrets

    from piceli.dev.jobs import cache_clear_job
    from piceli.dev.model import DevError

    declared = load_cluster(cluster)
    local = declared.dev
    chosen = local.host(host) if local is not None and host else None
    if host and chosen is None:
        reject("dev-host-unknown", f"no build host {host!r} is declared")
    if local is not None and chosen is not None and chosen.kind != "cluster":
        from piceli.dev.hosts import clear_host_cache

        try:
            result = clear_host_cache(
                chosen,
                local,
                lineage=lineage,
                crates=list(crate or ()),
                registry_src=registry_src,
            )
        except DevError as error:
            reject(error.code, str(error))
        _report_cleared(result, crate, as_json, registry_src=registry_src)
        return
    with _port(cluster, transport, allow_exec, exec_sha256) as (port, dev):
        job = cache_clear_job(
            dev,
            name=secrets.token_hex(4),
            lineage=lineage,
            crates=list(crate or ()),
            registry_src=registry_src,
        )
        try:
            result = port.clear_cache(job)
        except DevError as error:
            reject(error.code, str(error), exit_code=EXIT_FAILED)
    if result is None:
        reject("dev-cache-clear-failed", "the cache-clear Job printed no result")
    _report_cleared(result, crate, as_json, registry_src=registry_src)


def _report_cleared(
    result: dict[str, Any],
    crate: list[str] | None,
    as_json: bool,
    *,
    registry_src: bool = False,
) -> None:
    sources = result.get("sources") or []
    for item in sources:  # 0.77.0
        say(
            f"removed cargo-home/{item['cargo_home']}: {len(item['removed'])} "
            "extracted crate(s), "
            + ", ".join(path.rsplit("/", 1)[-1] for path in item["removed"][:5])
            + (" ..." if len(item["removed"]) > 5 else "")
        )
    for name in result.get("sources_busy") or ():
        say(f"busy    cargo-home/{name}: a build still uses it; not cleared")
    if (crate or registry_src) and not sources and not result.get("sources_busy"):
        say("no extracted crate source matched")
    if registry_src:
        if as_json:
            emit_json(result)
        return
    for item in result.get("cleared") or ():
        what = (
            f"{item['entries']} entries of {', '.join(crate or ())}"
            if "entries" in item
            else f"{(item.get('bytes') or 0) / 2**30:.2f} GiB"
        )
        say(f"cleared {item['lineage']}: {what}")
    for name in result.get("busy") or ():
        say(f"busy    {name}: a run holds it; not cleared")
    if not result.get("cleared") and not result.get("busy"):
        say("no lineage matched")
    if as_json:
        emit_json(result)


@app.command("logs")
def logs(
    run_id: Annotated[str, typer.Argument(help="The run (from dev run or dev status)")],
    cluster: ClusterOption,
    follow: Annotated[
        bool, typer.Option("--follow", help="Stream until the run ends")
    ] = False,
    tail: Annotated[
        int | None, typer.Option("--tail", help="Only the last N lines", min=1)
    ] = None,
    allow_exec: AllowExecOption = False,
    exec_sha256: ExecSha256Option = None,
    transport: TransportOption = "https",
) -> None:
    """A run's output (stdout): live, or the recorded tail of a finished run."""
    from piceli.dev.pod import RESULT_MARKER

    with _port(cluster, transport, allow_exec, exec_sha256) as (port, _dev):
        pod = port.pod(run_id)
        if pod is not None and follow:
            port.follow(
                pod["metadata"]["name"],
                lambda line: (
                    None if line.startswith(RESULT_MARKER) else typer.echo(line)
                ),
            )
            return
        text = port.logs(run_id, tail) if pod is not None else None
        if text is not None:
            for line in text.splitlines():
                if not line.startswith(RESULT_MARKER):
                    typer.echo(line)
            return
        status = port.status() or {}
        # 0.68.0: a failed run stays in ``failed`` for 7 days.
        recorded = next(
            (
                item
                for item in [
                    *(status.get("recent") or ()),
                    *(status.get("failed") or ()),
                ]
                if item.get("run") == run_id
            ),
            None,
        )
    if recorded is None:
        reject("dev-run-unknown", f"no run {run_id} (piceli dev status lists them)")
    say(
        f"run {run_id} finished ({recorded.get('state')}); its pod is gone, the recorded tail:"
    )
    if recorded.get("first_error"):
        typer.echo("first error:")
        for line in recorded["first_error"]:
            typer.echo(line)
        typer.echo("last lines:")
    for line in recorded.get("log_tail") or ():
        typer.echo(line)


@app.command("cancel")
def cancel(
    run_id: Annotated[str, typer.Argument(help="The run to cancel")],
    cluster: ClusterOption,
    allow_exec: AllowExecOption = False,
    exec_sha256: ExecSha256Option = None,
    transport: TransportOption = "https",
    as_json: JsonOption = False,
) -> None:
    """Cancel a queued or running run (its Job and pod are deleted)."""
    with _port(cluster, transport, allow_exec, exec_sha256) as (port, _dev):
        if port.job(run_id) is None:
            reject("dev-run-unknown", f"no run {run_id} is queued or running")
        port.delete(run_id)
    say(f"run {run_id}: cancelled")
    if as_json:
        emit_json({"run": run_id, "state": "cancelled"})


@app.command("schedule")
def schedule(
    cluster: ClusterOption,
    once: Annotated[
        bool, typer.Option("--once", help="One tick, print the status, exit")
    ] = False,
    allow_exec: AllowExecOption = False,
    exec_sha256: ExecSha256Option = None,
    transport: TransportOption = "https",
) -> None:
    """Run the queue yourself (a cluster without the GitOps controller, which runs it)."""
    import time

    from piceli.dev.scheduler import TICK_SECONDS, Scheduler

    with _port(cluster, transport, allow_exec, exec_sha256) as (port, dev):
        scheduler = Scheduler(port, dev, say=say)
        if once:
            emit_json(scheduler.tick())
            return
        say(f"dev scheduler: queueing development runs on {dev.node} (Ctrl-C stops)")
        try:
            while True:
                scheduler.tick()
                time.sleep(TICK_SECONDS)
        except KeyboardInterrupt:
            return
