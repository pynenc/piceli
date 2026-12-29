"""One development run from the client's side (``piceli dev run``, 0.18.0).

Pack the sources, create the run's Job, wait until its pod runs, upload the
archive, follow the log, read the wrapper's result, copy artifacts back,
and remove the Job (also when interrupted). The result is
``piceli.dev-run.v1``: the wrapper's result with the client's phases
(``pack``, ``queue``, ``transfer``) added.

0.103.0: ``publish`` (``--publish NAME=PATH --reads PATH``) is computed
here, before anything ships (:func:`publishing`): each output's key over the
tracked files under the reads paths, or why nothing may be published; the
wrapper stores the outputs of a run that passed (:mod:`piceli.dev.outputs`).

Importing this module is side-effect free.
"""

from __future__ import annotations

import json
import secrets
import tarfile
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from piceli.dev.jobs import (
    CLIENT_AT_ANNOTATION,
    CLIENT_BEATS_ANNOTATION,
    LEDGER_ANNOTATION,
    QUEUE_TIMEOUT_ANNOTATION,
    TRACEPARENT_ANNOTATION,
)
from piceli.dev.ledger import LedgerJob, measured_of
from piceli.dev.ledger import run_job as run_job_entry
from piceli.dev.model import DevBuilds, DevError
from piceli.dev.pack import SourceRequest, pack
from piceli.dev.pod import RESULT_MARKER

RESULT_SCHEMA = "piceli.dev-run.v1"
PRIORITIES = ("round", "agent", "normal")
#: 0.101.0: how often a client under a scheduler says it is still there,
#: for the whole run (the scheduler ends a run whose client is gone).
RUN_BEAT_SECONDS = 30.0


def _beat(port: Any, run: str, ledger: Any) -> None:
    """0.145.0: the beat carries what the machine's ledger says of the run:
    the scheduler, which sends the run's trace, cannot read the machine."""
    if not (ledger and ledger[0].facts):
        port.heartbeat(run)
        return
    text = json.dumps(ledger[0].facts, sort_keys=True, separators=(",", ":"))
    port.heartbeat(run, {LEDGER_ANNOTATION: text})


def _beating(
    port: Any, run: str, every: float = RUN_BEAT_SECONDS, ledger: Any = ()
) -> Callable[[], None]:
    """Call ``port.heartbeat(run)`` every ``every`` seconds on a thread
    until the returned stop is called. ``ledger``: the run's entry, once it
    has one."""
    import threading

    stopping = threading.Event()

    def loop() -> None:
        while not stopping.wait(every):
            try:
                _beat(port, run, ledger)
            except Exception:  # the next beat tries again
                pass

    thread = threading.Thread(target=loop, name=f"piceli-beat-{run}", daemon=True)
    thread.start()

    def stop() -> None:
        stopping.set()
        thread.join(5)

    return stop


@dataclass
class RunRequest:
    """What ``piceli dev run`` was asked to do."""

    root: SourceRequest
    command: list[str]
    extras: list[SourceRequest] = field(default_factory=list)
    cwd: str = "."
    profile: str | None = None
    requester: str = "anonymous"
    priority: str = "agent"
    artifacts: list[str] = field(default_factory=list)
    artifacts_dir: Path = Path("piceli-dev-artifacts")
    queue_timeout: float = 3600.0
    keep: bool = False
    #: 0.24: the artifacts' size limit (default the wrapper's, 512 MiB).
    artifact_max_bytes: int | None = None
    #: 0.35.0: how long the run's pod may stay unschedulable before the run
    #: fails with the scheduler's reason (``None``: the port's default, 60 s).
    unschedulable_timeout: float | None = None
    #: 0.64.0: variables over the profile's ``env`` for this run only
    #: (``--env``), such as ``CARGO_INCREMENTAL=0``.
    env: dict[str, str] = field(default_factory=dict)
    #: 0.103.0: ``--publish NAME=PATH``: the outputs a passing run stores on
    #: its build host (PATH relative to the root source, or ``target/...``).
    publish: dict[str, str] = field(default_factory=dict)
    #: 0.103.0: ``--reads PATH``: what those outputs are made from, relative
    #: to the root source's repository. 0.105.0: ``SOURCE:PATH`` reads a
    #: source the run ships (``--source``).
    reads: list[str] = field(default_factory=list)
    #: 0.105.0: ``--key-toolchain``: the toolchain version the profile's
    #: ``toolchain`` probe reads on the host is part of the outputs' keys.
    key_toolchain: bool = False
    #: 0.142.0: the caller's W3C ``traceparent``: the run's trace is under it.
    traceparent: str | None = None


def queue_lines(status: dict[str, Any] | None) -> list[str]:
    """0.35.0: what a new run waits behind, said at once: the queue, the
    cache against its budget, and a node under disk pressure."""
    if not status:
        return []
    gib = 2**30
    lines = [
        f"queue: {len(status.get('running') or ())} running of "
        f"{status.get('slots', '?')} slot(s), {len(status.get('queued') or ())} queued"
    ]
    cache = status.get("cache") or {}
    if isinstance(cache.get("used_bytes"), int) and cache.get("max_bytes"):
        lines.append(
            f"cache: {cache['used_bytes'] / gib:.1f} GiB of a "
            f"{cache['max_bytes'] / gib:.1f} GiB budget"
            + (" (over budget)" if cache.get("over_budget") else "")
            + (" (its disk is nearly full)" if cache.get("fs_low") else "")
        )
    pressure = status.get("node_disk_pressure")
    if pressure:
        lines.append(
            f"node {pressure.get('node')} is under disk pressure since "
            f"{pressure.get('since')}: runs cannot start there; "
            "piceli dev cache clear frees the cache"
        )
    held = status.get("held")
    if held and held.get("cause") != "node-disk-pressure":
        lines.append(f"runs held: {held.get('message')}")  # 0.38.1
    return lines


def _where(host: Any) -> str:
    """0.105.0: ``HOST`` and, when it names a machine, ``(machine M, via
    ssh)``: where an output is kept."""
    from piceli.dev.hosts import machine_text

    text = machine_text(host)
    return host.name + (f" ({text})" if text else "")


def publishing(request: RunRequest, profile: str, host: Any) -> list[dict[str, Any]]:
    """0.103.0: what the run publishes, for the wrapper's spec: per
    ``--publish`` its ``name``, ``path`` (in the run's tree), ``key``,
    ``reads_digest``, ``command``, ``profile`` and, when nothing may be
    published, ``refused`` (untracked files under the reads paths, a reads
    path without a tracked file). See :mod:`piceli.dev.outputs`.

    :raises DevError: ``dev-run-invalid`` (``--publish`` without ``--reads``
        or the other way round, an invalid name or path, the cluster's
        builder node), ``dev-reads-source-unknown`` (0.105.0: ``--reads
        SOURCE:PATH`` of a source the run does not ship),
        ``dev-source-invalid``, ``dev-ref-unknown``.
    """
    if not request.publish and not request.reads:
        return []
    if not request.publish or not request.reads:
        raise DevError(
            "dev-run-invalid", "--publish NAME=PATH and --reads PATH go together"
        )
    if host is None or host.kind == "cluster":
        raise DevError(
            "dev-run-invalid",
            "--publish: outputs live on build hosts (docker or native), "
            "not on the cluster's builder node",
        )
    from piceli.dev import outputs
    from piceli.dev.pack import resolve, toplevel

    try:
        named = {
            outputs.check_name(name): outputs.check_path(path, "--publish")
            for name, path in request.publish.items()
        }
        wanted: dict[str | None, set[str]] = {}
        for item in request.reads:
            source, path = outputs.split_read(item, "--reads")
            wanted.setdefault(
                None if source == request.root.name else source, set()
            ).add(path)
    except ValueError as error:
        raise DevError("dev-run-invalid", str(error)) from None
    # 0.105.0: a read of another source is checked before anything runs.
    shipped = {extra.name: extra for extra in request.extras}
    for source in wanted:
        if source is not None and source not in shipped:
            raise DevError(
                "dev-reads-source-unknown",
                f"--reads {source}:...: the run ships no source named {source!r} "
                f"(sources: {', '.join([request.root.name, *shipped])})",
            )
    entries: list[tuple[str, str, bool]] = []
    refused: str | None = None
    reads: list[str] = []
    for source, paths in wanted.items():
        item = request.root if source is None else shipped[source]
        repo = toplevel(item.path)
        commit = None if item.ref is None else resolve(repo, item.ref)
        try:
            found, why = outputs.tree_entries(repo, sorted(paths), commit)
        except ValueError as error:
            raise DevError("dev-source-invalid", str(error)) from None
        entries += outputs.prefixed(found, source)
        if why is not None and refused is None:
            refused = why if source is None else f"{source}: {why}"
        reads += [path if source is None else f"{source}:{path}" for path in paths]
    reads.sort()
    digest = outputs.reads_digest(entries)
    env = dict(request.env)
    found_outputs: list[dict[str, Any]] = []
    for name, path in named.items():
        if not (path == "target" or path.startswith("target/")):
            path = f"{request.root.name}/{path}".rstrip("/")
        found_outputs.append(
            {
                "name": name,
                "path": path,
                # 0.105.0: without a toolchain this is the final key; with
                # --key-toolchain the host reads the version and finishes it.
                "key": outputs.key(name, digest, request.command, profile, env),
                "reads_digest": digest,
                "reads": reads,
                "command": list(request.command),
                "profile": profile,
                **({"env": env} if env else {}),
                **({"key_toolchain": True} if request.key_toolchain else {}),
                **({"refused": refused} if refused else {}),
            }
        )
    return found_outputs


def _iso_now() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def new_run_id(now: datetime | None = None) -> str:
    """``<UTC time>-<4 hex>``: sortable, a valid part of a Job name."""
    moment = (now or datetime.now(UTC)).strftime("%Y%m%dt%H%M%S")
    return f"{moment}-{secrets.token_hex(2)}"


def _safe_extract(archive: Path, into: Path) -> list[str]:
    into.mkdir(parents=True, exist_ok=True)
    names = []
    with tarfile.open(archive, "r:gz") as tar:
        for member in tar.getmembers():
            if (
                not member.isfile()
                or member.name.startswith("/")
                or ".." in Path(member.name).parts
            ):
                continue
            tar.extract(member, into, filter="data")
            names.append(str(into / member.name))
    return names


def _size(count: int) -> str:
    if count >= 1 << 20:
        return f"{count / (1 << 20):.1f} MB"
    if count >= 1 << 10:
        return f"{count / (1 << 10):.0f} KB"
    return f"{count} B"


def run(
    port: Any,
    dev: DevBuilds,
    request: RunRequest,
    *,
    say: Callable[[str], None] = lambda _line: None,
    log: Callable[[str], None] | None = None,
    clock: Callable[[], float] = time.monotonic,
    run_id: str | None = None,
    suspend: bool | None = None,
    host: Any = None,
    ledger: Any = None,
) -> dict[str, Any]:
    """Run ``request`` on the builder; the ``piceli.dev-run.v1`` result.

    :param ledger: 0.145.0: where the machine's ledger is
        (:func:`piceli.dev.ledger.home_of`; ``None``: the run is in none).

    :param host: The :class:`~piceli.dev.model.BuildHost` ``port`` runs on
        (0.20.0; ``None``: the in-cluster builder node).

    :param log: Receives each line of the run's output (``None``: dropped).
    0.142.0: a run on a docker or native host with ``BuildHost(report=)`` is
    sent to its endpoints when it ends (:class:`~piceli.dev.telemetry.RunReport`);
    a run of the cluster is sent by the GitOps controller.

    :raises DevError: refusals before anything runs (``dev-profile-unknown``,
        ``dev-source-invalid``, ``dev-ref-unknown``, ``dev-run-invalid``).
    """
    if not getattr(host, "report", None):
        return _run(
            port, dev, request, say, log, clock, run_id, suspend, host, ledger=ledger
        )
    from piceli.dev.telemetry import RunReport

    run_id = run_id or new_run_id()
    report = RunReport(
        host,
        run=run_id,
        requester=request.requester,
        priority=request.priority,
        profile=dev.profile(request.profile).name,
        traceparent=request.traceparent,
        say=say,
    )
    result: dict[str, Any] = {"state": "error", "reason": "dev-run-failed"}
    try:
        result = _run(
            port, dev, request, say, log, clock, run_id, suspend, host,
            report.created, ledger, report.entered,
        )  # fmt: skip
        return result
    except KeyboardInterrupt:
        result = {"state": "cancelled", "reason": "dev-run-cancelled"}
        raise
    except DevError as error:
        result = {"state": "error", "reason": error.code}
        raise
    finally:
        report.finish(result)


def _run(
    port: Any,
    dev: DevBuilds,
    request: RunRequest,
    say: Callable[[str], None],
    log: Callable[[str], None] | None,
    clock: Callable[[], float],
    run_id: str | None,
    suspend: bool | None,
    host: Any,
    created: Callable[[], None] = lambda: None,
    ledger: Any = None,
    entered: Callable[[Any], None] = lambda _entry: None,
) -> dict[str, Any]:
    """:func:`run`; ``created`` is called once the run is in the queue,
    ``entered`` with its entry in the machine's ledger."""
    from piceli.dev.jobs import run_job

    profile = dev.profile(request.profile)
    if not request.command:
        raise DevError("dev-run-invalid", "give the command after --")
    if request.priority not in PRIORITIES:
        raise DevError("dev-run-invalid", f"priority is one of {', '.join(PRIORITIES)}")
    from piceli.dev.model import run_env_error

    problem = run_env_error(request.env)
    if problem:
        raise DevError("dev-run-invalid", problem)
    cwd = Path(request.cwd)
    if cwd.is_absolute() or ".." in cwd.parts:
        raise DevError("dev-run-invalid", "--cwd is a path inside the root source")
    # 0.103.0: the outputs' keys, over what is about to ship.
    publish = publishing(request, profile.name, host)
    run_id = run_id or new_run_id()
    status = None
    if suspend is None:
        # A live scheduler queues the run and records it; without one the
        # run starts at once and this client removes its Job.
        from piceli.dev.scheduler import alive

        status = getattr(port, "status", lambda: None)()
        suspend = alive(status, time.time())
    # 0.101.0: under a scheduler, the client beats for the whole run.
    beats = bool(suspend) and callable(getattr(port, "heartbeat", None))
    began = clock()
    durations: dict[str, float] = {}
    body: dict[str, Any] = {
        "schema": RESULT_SCHEMA,
        "run": run_id,
        "command": list(request.command),
        "cwd": str(Path(request.root.name) / cwd),
        "profile": profile.name,
        "node": dev.node if host is None or host.kind == "cluster" else None,
        # 0.20: where it ran (a build host's name, kind and platform).
        # 0.105.0: and how this client reached it, when it declares ssh.
        **(
            {
                "host": {
                    **host.describe(),
                    **({"transport": t} if (t := host.transport()) else {}),
                }
            }
            if host is not None
            else {}
        ),
        "requester": request.requester,
        "priority": request.priority,
    }
    from piceli.dev.delta import pack_delta, plan_source
    from piceli.tempfiles import temporary_directory

    plans = [plan_source(request.root)]
    notes: list[str] = []
    extras = []
    for extra in request.extras:
        from piceli.dev.pack import toplevel

        if toplevel(extra.path).resolve() == toplevel(request.root.path).resolve():
            notes.append(f"--source {extra.name}: it is the tree being run; skipped")
            continue
        extras.append(extra)
        plans.append(plan_source(extra))
    if notes:
        body["notes"] = notes
        for note in notes:
            say(f"run {run_id}: {note}")
    if publish:
        body["publish"] = [
            {
                key: item[key]
                for key in ("name", "key", "reads_digest", "refused")
                if key in item
            }
            for item in publish
        ]
        for item in publish:
            say(
                f"run {run_id}: "
                + (
                    f"will publish nothing ({item['name']}): {item['refused']}"
                    if item.get("refused")
                    else f"publishes {item['name']} if it passes on {_where(host)} "
                    + (
                        "(the host reads the toolchain and sets the key)"
                        if item.get("key_toolchain")
                        else f"(key {item['key'][:16]})"
                    )
                )
            )
    # Removed on every exit, SIGTERM and SIGHUP included (piceli.tempfiles).
    with temporary_directory("dev") as scratch:
        hint = request.root.ref or f"worktree:{request.root.path.resolve()}"
        spec = {
            "command": list(request.command),
            "cwd": body["cwd"],
            "lineage_key": f"{request.root.name}-{profile.name}",
            "lineage_hint": hint,
            "artifacts": list(request.artifacts),
            **({"env": {**profile.env, **request.env}} if request.env else {}),
            # 0.138.0: chosen for this run: a cold build does not lower it.
            **({"build_jobs_set": True} if "CARGO_BUILD_JOBS" in request.env else {}),
            **(
                {"artifact_max_bytes": request.artifact_max_bytes}
                if request.artifact_max_bytes
                else {}
            ),
            # 0.19: the fetch init container reports which of these commits
            # the builder's mirrors have; the upload is only the rest.
            "sources": [plan.describe() for plan in plans],
            **({"publish": publish} if publish else {}),
        }
        job = run_job(
            dev,
            profile,
            run=run_id,
            spec=spec,
            requester=request.requester,
            priority=request.priority,
            suspend=suspend,
            annotations={
                "piceli.io/dev-command": json.dumps(request.command)[:1000],
                "piceli.io/dev-sources": json.dumps(
                    {plan.name: plan.head for plan in plans}
                ),
                # 0.54.0: the scheduler expires a queued run whose client left.
                CLIENT_AT_ANNOTATION: _iso_now(),
                QUEUE_TIMEOUT_ANNOTATION: str(int(request.queue_timeout)),
                **({CLIENT_BEATS_ANNOTATION: "running"} if beats else {}),
                # 0.142.0: an older scheduler ignores it.
                **(
                    {TRACEPARENT_ANNOTATION: request.traceparent}
                    if request.traceparent
                    else {}
                ),
            },
        )
        port.create(job)
        created()
        say(
            f"run {run_id}: {profile.name} on "
            + (host.name if host is not None else str(dev.node))
        )
        for text in queue_lines(status if suspend else None):
            say(f"run {run_id}: {text}")
        result: dict[str, Any] | None = None
        # With a scheduler the Job stays until it records the run; a run that
        # never got its result (interrupted, failed to start) goes now.
        remove = not suspend
        phases: list[dict[str, Any]] = []

        def phase(name: str, start: float) -> None:
            phases.append(
                {"phase": name, "start": round(start, 3), "end": round(time.time(), 3)}
            )

        started = False
        in_ledger: list[LedgerJob] = []  # 0.145.0: once it has a slot
        stop_beating = _beating(port, run_id, ledger=in_ledger) if beats else None

        def settle(value: dict[str, Any]) -> None:
            """0.145.0: the command ended: so does the run's ledger entry."""
            if not in_ledger or "ledger" in body:
                return
            # A Nix build's work is done by the host's daemon, outside of the
            # run: what the run used says nothing of it.
            used = {} if profile.nix else measured_of(value)
            facts = in_ledger[0].leave(used, str(value.get("state") or "ended"))
            body["ledger"] = facts
            if facts and beats:
                try:
                    _beat(port, run_id, in_ledger)
                except Exception:  # the last beat's facts are a little older
                    pass

        try:
            step = clock()
            wall = time.time()
            pod = port.wait_started(
                run_id,
                request.queue_timeout,
                lambda state: say(f"run {run_id}: {state}"),
                **(
                    {"unschedulable_timeout": request.unschedulable_timeout}
                    if request.unschedulable_timeout is not None
                    else {}
                ),
            )
            started = True
            if ledger is not None:
                in_ledger.append(
                    LedgerJob(
                        ledger, run_job_entry(host, dev, request, run_id, spec), say
                    ).enter()
                )
                entered(in_ledger[0])
            durations["queue"] = round(clock() - step, 3)
            phase("queue", wall)
            step = clock()
            wall = time.time()
            have = port.have(pod)
            if have is None or not have.get("git", True):
                # An image without git: the whole tree, as 0.18 did.
                packed = pack(request.root, extras, scratch)
                mode = "tree"
            else:
                present = {
                    name: set(entry.get("present") or ())
                    for name, entry in (have.get("sources") or {}).items()
                }
                packed = pack_delta(plans, present, scratch)
                mode = "delta"
                for name, entry in (have.get("sources") or {}).items():
                    if name in packed.sources:
                        packed.sources[name]["fetch"] = {
                            key: entry.get(key) for key in ("fetched", "error", "note")
                        }
            durations["pack"] = round(clock() - step, 3)
            phase("pack", wall)
            body["sources"] = packed.sources
            body["upload_bytes"] = packed.bytes
            say(f"run {run_id}: uploading {_size(packed.bytes)} ({mode})")
            step = clock()
            wall = time.time()
            shown = {"at": 0.0}

            def progress(sent: int, total: int, elapsed: float) -> None:
                if sent < total and elapsed - shown["at"] < 2:
                    return
                shown["at"] = elapsed
                rate = sent / elapsed if elapsed > 0 else 0.0
                say(
                    f"run {run_id}: upload {_size(sent)} of {_size(total)}"
                    f" ({_size(int(rate))}/s)"
                )

            report = port.upload(pod, packed.path, packed.sha256, progress)
            durations["transfer"] = round(clock() - step, 3)
            phase("transfer", wall)
            body["upload"] = {"mode": mode, **(report or {"bytes": packed.bytes})}
            found: list[dict[str, Any]] = []

            def line(text: str) -> None:
                if not text.startswith(RESULT_MARKER):
                    if log is not None:
                        log(text)
                    return
                try:
                    value = json.loads(text[len(RESULT_MARKER) :])
                except ValueError:
                    return
                settle(value)
                if value.get("artifacts"):
                    # Now: the pod waits for them before it ends (and its log).
                    archive = Path(scratch) / "artifacts.tar.gz"
                    port.download(pod, archive)
                    value["artifacts"] = _safe_extract(
                        archive, request.artifacts_dir / run_id
                    )
                found.append(value)

            port.follow(pod, line)
            result = found[-1] if found else None
            if result is None:
                why = port.ended(run_id)
                result = {
                    "state": "cancelled"
                    if why["reason"] == "dev-run-cancelled"
                    else "error",
                    **why,
                    "exit_code": None,
                    "durations": {},
                }
        except KeyboardInterrupt:
            remove = True
            result = {
                "state": "cancelled",
                "reason": "dev-run-cancelled",
                "exit_code": None,
                "durations": {},
            }
        except DevError as error:
            remove = True
            result = {
                "state": "cancelled" if error.code == "dev-run-cancelled" else "error",
                "reason": error.code,
                "message": str(error),
                "exit_code": None,
                "durations": {},
            }
        finally:
            settle(result or {"state": "cancelled"})
            if stop_beating is not None:
                stop_beating()
            # 0.54.0: a client that leaves before its run started (a signal,
            # any exit) takes its queued Job with it.
            if (remove or not started) and not request.keep:
                try:
                    port.delete(run_id)
                except Exception:  # the TTL removes it
                    pass
    pod_durations = dict(result.get("durations") or {})
    pod_durations.pop("total", None)
    durations.update(pod_durations)
    durations["total"] = round(clock() - began, 3)
    body.update(
        {k: v for k, v in result.items() if k not in {"schema", "run", "durations"}}
    )
    body["durations"] = durations
    if not body.get("ledger"):  # 0.145.0: the machine has none, or it was silent
        body.pop("ledger", None)
    # 0.20: one timeline, millisecond wall times: this client's queue, pack
    # and transfer, then the run's own phases (its wait for the upload is the
    # pack and transfer above).
    body["timeline"] = phases + [
        item for item in result.get("timeline") or () if item.get("phase") != "upload"
    ]
    ahead = getattr(port, "queued", {}).get(run_id)
    if ahead:  # 0.143.0: a docker or native host's queue, as this client saw it
        body["queue"] = ahead
    body.setdefault("log_tail", [])
    return body
