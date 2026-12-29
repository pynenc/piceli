"""Development runs and holds as OpenTelemetry (0.142.0).

:func:`describe_run` and :func:`describe_hold` turn a finished run's or an
ended hold's record into one :class:`Trace`: plain spans and an event, no
SDK. Two senders use the same description:

- the GitOps controller, for runs and holds of the cluster's builder node
  (:meth:`piceli.gitops.otel.ControllerTelemetry.dev_run`);
- the client (``piceli dev run``, ``piceli dev hold``, ``piceli builder
  serve``), for a docker or native host declared with
  ``BuildHost(report=HostReport(...))``: :func:`send`, OTLP/HTTP with the
  JSON encoding. 0.148.0: with ``report="controller"`` it leaves the record
  for the controller instead (:mod:`piceli.dev.reports`).

The client's sender never fails a run and never holds it for longer than
:data:`REPORT_TIMEOUT` seconds in all. What an endpoint did not take is
dropped, after one line on stderr: a client keeps no spool.

Every id is derived from what it names (host, run, hold), so the parts of
one hold sent by two processes are one trace, and a part sent twice is the
same span.

Importing this module is side-effect free.
"""

from __future__ import annotations

import os
import threading
import time
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from piceli.dev.ledger import ledger_attributes, measured_of
from piceli.dev.measure import cpu_attributes, load_attributes, memory_attributes
from piceli.gitops.otel import (
    SCHEMA_URL,
    _attrs,
    _dict,
    _iso_ns,
    _text,
    span_id_of,
    trace_id_of,
)

SERVICE_NAME = "piceli-dev"
SCOPE = "piceli.dev"
#: Seconds the client spends on telemetry in all, whatever the endpoints do.
REPORT_TIMEOUT = 2.0
#: The same when a signal ends the client: it leaves soon after.
SIGNAL_TIMEOUT = 1.0
#: Runs a hold's span names in ``piceli.dev.hold.waited`` (the longest waits).
MAX_WAITED = 50

#: Reasons that are the machine's fault, whatever state the run ended in.
MACHINE_REASONS = frozenset(
    {
        "dev-cache-no-room",
        "dev-cache-over-cap",
        "dev-host-unavailable",
        "dev-registry-src-damaged",
        "dev-run-out-of-memory",
        "dev-run-unschedulable",
    }
)
TIMEOUT_REASONS = frozenset({"dev-run-timed-out", "dev-queue-timeout"})


@dataclass(frozen=True)
class Span:
    """One span; ``path`` is its place in the trace (its id comes from it)."""

    path: str
    name: str
    start: int
    end: int
    attributes: Mapping[str, Any] = field(default_factory=dict)
    ok: bool | None = None
    message: str | None = None
    #: The parent's path; ``None``: the root, or the caller's span.
    parent: str | None = None


@dataclass(frozen=True)
class Event:
    name: str
    event_id: str
    at: int
    body: str
    attributes: Mapping[str, Any]
    error: bool
    #: The path of the span it belongs to.
    span: str


@dataclass(frozen=True)
class Trace:
    trace_id: int
    #: The caller's span (``TRACEPARENT``), the root's parent.
    remote_parent: int | None
    spans: tuple[Span, ...]
    event: Event | None = None


def _count(value: Any) -> int | None:
    return value if type(value) is int and 0 <= value < 2**63 else None


def machine_attributes(record: Mapping[str, Any]) -> dict[str, Any]:
    """0.143.0: what the machine did to a run: its ``memory``, the machine's
    ``host_load`` at both ends, why its cache was cold (``cache.cold``) and
    who was ahead of it in the ``queue``. 0.145.0: the cores it used
    (``cpu``) and what the machine's ``ledger`` says of it. What is not known
    is left out."""
    cold = _dict(_dict(record.get("cache")).get("cold"))
    queue = _dict(record.get("queue"))
    behind = _dict(queue.get("waited_for"))
    ahead = [_dict(item) for item in queue.get("ahead") or ()][:10]
    running, waiting = _count(queue.get("running")), _count(queue.get("waiting"))
    prefix, hold = "piceli.dev.queue", behind.get("hold")
    return {
        **memory_attributes("piceli.dev.memory", record.get("memory")),
        **cpu_attributes("piceli.dev.cpu", record.get("cpu")),  # 0.145.0
        # Facts of a run of the cluster are from before it ended.
        **ledger_attributes(
            record.get("ledger"), None if record.get("host") else measured_of(record)
        ),
        **load_attributes("piceli.dev.host.load", record.get("host_load")),
        "piceli.dev.cache.cold.cause": _text(cold.get("cause"), 32),
        "piceli.dev.cache.cold.lineage": _text(cold.get("lineage"), 128),
        "piceli.dev.cache.cold.evicted_for": _text(cold.get("evicted_for"), 32),
        "piceli.dev.cache.cold.evicted_run": _text(cold.get("evicted_run"), 64),
        "piceli.dev.cache.cold.evicted_at": _text(cold.get("evicted_at"), 40),
        f"{prefix}.ahead.count": None
        if running is None or waiting is None
        else running + waiting,
        f"{prefix}.ahead.running": running,
        f"{prefix}.ahead.waiting": waiting,
        f"{prefix}.ahead.runs": [
            f"{_text(i.get('run'), 64)} {_text(i.get('requester'), 64)} "
            f"{_text(i.get('priority'), 16)}"
            for i in ahead
        ]
        or None,
        f"{prefix}.waited_for.kind": None if not behind else "hold" if hold else "run",
        f"{prefix}.waited_for.run": _text(behind.get("run"), 64),
        f"{prefix}.waited_for.hold": _text(hold, 200),
        f"{prefix}.waited_for.requester": _text(behind.get("requester"), 64),
        f"{prefix}.waited_for.priority": _text(behind.get("priority"), 16),
    }


def pipeline_result(record: Mapping[str, Any]) -> str:
    """A finished run as a ``cicd.pipeline.result``: ``success``;
    ``failure``, the change's own red; ``error``, the machine's (memory,
    disk, a lost host, a machine-health signal); ``timeout`` (the run's or
    the queue's limit); ``cancellation``."""
    state, reason = str(record.get("state") or "error"), record.get("reason")
    if state == "passed":
        return "success"
    if state == "cancelled":
        return "cancellation"
    if state == "timed-out" or reason in TIMEOUT_REASONS:
        return "timeout"
    if state != "failed" or reason in MACHINE_REASONS or record.get("health"):
        return "error"
    return "failure"


def describe_run(
    record: Mapping[str, Any], *, cluster: str, now: int
) -> tuple[Trace, float | None]:
    """A finished run's trace (its phases, the event
    ``piceli.dev.run.finished``) and the seconds it waited for a slot
    (``None``: it never got one).

    ``record``: ``run``, ``requester``, ``priority``, ``profile``,
    ``created_at``, ``started_at``, ``finished_at``, ``state``,
    ``exit_code``, ``reason``, ``durations``, ``timeline``, ``tests``,
    ``cache``, ``health``, 0.143.0: ``memory``, ``host_load``, ``queue``
    (:func:`machine_attributes`); and ``host`` (a build host's description) or
    ``node``, and ``traceparent`` (checked here; an invalid one is ignored).
    ``cluster`` scopes the ids."""
    from piceli.dev.nix_verify import traceparent_ids

    run_id = str(record.get("run") or "run")
    end = _iso_ns(record.get("finished_at")) or now
    started = _iso_ns(record.get("started_at"))
    created = _iso_ns(record.get("created_at")) or started or end
    cache, tests = _dict(record.get("cache")), _dict(record.get("tests"))
    host = _dict(record.get("host"))
    state = str(record.get("state") or "error")
    # A cancelled run is neither a success nor an error.
    ok = None if state == "cancelled" else state == "passed"
    caller = traceparent_ids(record.get("traceparent"))
    trace_id = int(caller[0], 16) if caller else trace_id_of(cluster, "dev", run_id)
    # A caller's trace may hold several runs: their spans need ids of their own.
    at = f"{cluster}/dev/{run_id}/" if caller else ""
    waited = (started - created) / 1e9 if started is not None else None
    result = pipeline_result(record)
    common = {
        "cicd.pipeline.name": f"dev/{_text(record.get('profile'), 64) or 'run'}",
        "cicd.pipeline.run.id": run_id,
        "cicd.worker.name": _text(host.get("name") or record.get("node"), 64),
    }
    attributes = {
        "piceli.dev.run": run_id,
        "piceli.dev.requester": _text(record.get("requester"), 64),
        "piceli.dev.priority": _text(record.get("priority"), 16),
        "piceli.dev.profile": _text(record.get("profile"), 64),
        "piceli.dev.state": state,
        "piceli.dev.exit_code": record.get("exit_code"),
        "error.type": _text(record.get("reason"), 64) if state != "passed" else None,
        "piceli.dev.queue.wait": round(waited, 3) if waited is not None else None,
        "piceli.dev.cache.lineage": _text(cache.get("lineage"), 128),
        "piceli.dev.cache.warm": cache.get("warm"),
        "piceli.dev.cache.crates_compiled": cache.get("crates_compiled"),
        "piceli.dev.cache.hit_ratio": cache.get("hit_ratio"),
        "piceli.dev.tests.passed": tests.get("passed"),
        "piceli.dev.tests.failed": tests.get("failed"),
        # 0.20: which tests failed, not only how many.
        "piceli.dev.tests.failed_names": _text(
            ", ".join(str(n) for n in tests.get("failed_names") or ()), 1000
        )
        or None,
        "piceli.dev.host": _text(host.get("name"), 64),
        "piceli.dev.host.kind": _text(host.get("kind"), 16),
        "piceli.dev.host.machine": _text(host.get("machine"), 64),
        "cicd.pipeline.result": result,
        **machine_attributes(record),
        **common,
    }
    name = f"DEV {record.get('profile') or 'run'} {record.get('requester') or ''}"
    root = f"{at}root"
    spans = [
        Span(
            root, name.strip(), created, end, attributes, ok,
            _text(record.get("reason"), 64),
        )
    ]  # fmt: skip

    def phase(path: str, title: str, first: int, last: int) -> None:
        spans.append(
            Span(
                f"{at}{path}", title, first, last,
                {"cicd.pipeline.task.name": title, **common}, parent=root,
            )
        )  # fmt: skip

    def ns(value: Any) -> int:  # millisecond-precise wall times
        return round(float(value) * 1000) * 1_000_000

    timeline = [
        item
        for item in record.get("timeline") or ()
        if isinstance(item, Mapping)
        and isinstance(item.get("start"), int | float)
        and isinstance(item.get("end"), int | float)
        # A client's own queue phase: the span below says it.
        and item.get("phase") != "queue"
    ]
    if timeline:
        # 0.20: measured phases with millisecond times, contiguous:
        # the queue up to the first phase, then each phase.
        phase("queue", "queue", created, max(created, ns(timeline[0]["start"])))
        for index, item in enumerate(timeline):
            title = _text(item.get("phase"), 32) or "phase"
            phase(
                f"{title}-{index}", title, ns(item["start"]), min(ns(item["end"]), end)
            )
    elif started is not None:
        phase("queue", "queue", created, started)
        first = started
        for title in ("sync", "fetch", "build", "test"):
            seconds = _dict(record.get("durations")).get(title)
            if not isinstance(seconds, int | float):
                continue
            later = first + int(seconds * 1e9)
            phase(title, title, first, min(later, end))
            first = later
    elif end > created:  # it ended in the queue
        phase("queue", "queue", created, end)
    event = Event(
        "piceli.dev.run.finished",
        f"{cluster}:dev/{run_id}:finished",
        end,
        f"dev run {run_id} ({record.get('requester')}): {state}",
        attributes,
        ok is False,
        root,
    )
    remote = int(caller[1], 16) if caller else None
    return Trace(trace_id, remote, tuple(spans), event), waited


def waited_for(
    record: Mapping[str, Any], waiting: Iterable[Mapping[str, Any]], end: float
) -> list[dict[str, Any]]:
    """The runs of ``waiting`` (``run``, ``requester``, ``priority``,
    ``created_at``) that were queued while the hold ``record`` lasted (to
    ``end``, epoch seconds), each with the ``seconds`` it waited behind it."""
    began = (_iso_ns(record.get("at")) or 0) / 1e9
    found = []
    for item in waiting:
        created = _iso_ns(item.get("created_at"))
        since = max(began, created / 1e9) if created is not None else began
        if since < end:
            found.append(
                {
                    **{k: item.get(k) for k in ("run", "requester", "priority")},
                    "seconds": round(end - since, 1),
                }
            )
    return found


def _hold_trace(record: Mapping[str, Any], cluster: str) -> int:
    return trace_id_of(
        cluster, "hold", f"{record.get('host')}/{record.get('by')}/{record.get('at')}"
    )


def _hold_attributes(record: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "piceli.dev.hold.host": _text(record.get("host"), 64),
        "piceli.dev.hold.reason": _text(record.get("reason"), 200),
        "piceli.dev.hold.by": _text(record.get("by"), 64),
        "piceli.dev.hold.until": _text(record.get("until"), 40),
        "piceli.dev.hold.machine": _text(record.get("machine"), 64),
        "cicd.worker.name": _text(record.get("host"), 64),
    }


def describe_hold(
    record: Mapping[str, Any],
    *,
    cluster: str,
    ended: float,
    how: str,
    waited: Sequence[Mapping[str, Any]] = (),
    drained_at: float | None = None,
    ledger: Mapping[str, Any] | None = None,
) -> Trace:
    """An ended hold's trace: the span ``HOLD <host>`` (who, why, how it
    ended, who waited for how long) and, when this process saw it, a child
    ``drain``. ``ended`` and ``drained_at`` are epoch seconds; ``how`` is
    ``released`` or ``expired``. 0.145.0: ``ledger``, what the machine's
    ledger says of it."""
    start = _iso_ns(record.get("at")) or int(ended * 1e9)
    longest = sorted(waited, key=lambda i: -float(i.get("seconds") or 0))
    root = Span(
        "root",
        f"HOLD {record.get('host') or 'host'}",
        start,
        max(start, int(ended * 1e9)),
        {
            **_hold_attributes(record),
            "piceli.dev.hold.ended": how,
            "piceli.dev.hold.waited.count": len(longest),
            "piceli.dev.hold.waited.seconds": round(
                sum(float(i.get("seconds") or 0) for i in longest), 1
            ),
            "piceli.dev.hold.waited": [
                f"{i.get('run')} {i.get('requester')} {i.get('seconds')}s"
                for i in longest[:MAX_WAITED]
            ],
            **ledger_attributes(ledger),  # 0.145.0
        },
    )
    spans = [root]
    if drained_at is not None:
        spans += describe_drain(record, cluster=cluster, end=drained_at).spans
    return Trace(_hold_trace(record, cluster), None, tuple(spans))


def describe_drain(
    record: Mapping[str, Any], *, cluster: str, end: float, still_running: int = 0
) -> Trace:
    """The ``drain`` span of a hold: from its start until nothing ran on the
    host, or until the command stopped waiting (``still_running``). A child of
    the hold's span, which is sent when the hold ends."""
    start = _iso_ns(record.get("at")) or int(end * 1e9)
    last = max(start, int(end * 1e9))
    return Trace(
        _hold_trace(record, cluster),
        None,
        (
            Span(
                "drain",
                "drain",
                start,
                last,
                {
                    **_hold_attributes(record),
                    "piceli.dev.hold.drained": not still_running,
                    "piceli.dev.hold.still_running": still_running,
                    "piceli.dev.hold.drain.seconds": round((last - start) / 1e9, 1),
                },
                parent="root",
            ),
        ),
    )


def describe_command(record: Mapping[str, Any], *, cluster: str) -> Trace:
    """0.145.0: a command of ``piceli dev exec`` as a trace of one span.

    ``record``: ``id``, ``name`` (never the command's words: they may hold a
    secret), ``class``, ``requester``, ``host``, ``machine``, ``exit_code``,
    ``interrupted``, ``started`` and ``ended`` (epoch seconds), ``measured``,
    ``host_load``, ``ledger`` and ``traceparent``."""
    from piceli.dev.nix_verify import traceparent_ids

    run, code = str(record["id"]), record.get("exit_code")
    caller = traceparent_ids(record.get("traceparent"))
    name = _text(record.get("name"), 64) or "command"
    stopped = bool(record.get("interrupted"))
    result = "cancellation" if stopped else "failure" if code else "success"
    measured = _dict(record.get("measured"))
    attributes = {
        "cicd.pipeline.name": f"exec/{name}",
        "cicd.pipeline.run.id": run,
        "cicd.pipeline.result": result,
        "cicd.worker.name": _text(record.get("host"), 64),
        "error.type": "command-failed" if result == "failure" else None,
        "piceli.dev.exec": run,
        "piceli.dev.exec.name": name,
        "piceli.dev.exit_code": code,
        "piceli.dev.requester": _text(record.get("requester"), 64),
        "piceli.dev.priority": _text(record.get("class"), 16),
        "piceli.dev.host": _text(record.get("host"), 64),
        "piceli.dev.host.machine": _text(record.get("machine"), 64),
        **memory_attributes("piceli.dev.memory", measured),
        **cpu_attributes("piceli.dev.cpu", measured),
        **load_attributes("piceli.dev.host.load", record.get("host_load")),
        **ledger_attributes(record.get("ledger"), measured),
    }
    start, end = (int(float(record[key]) * 1e9) for key in ("started", "ended"))
    span = Span(
        f"{cluster}/exec/{run}/root" if caller else "root",
        f"EXEC {name}", start, max(start, end), attributes,
        None if stopped else not code, attributes["error.type"],
    )  # fmt: skip
    return Trace(
        int(caller[0], 16) if caller else trace_id_of(cluster, "exec", run),
        int(caller[1], 16) if caller else None,
        (span,),
    )


# ------------------------------------------------------------------ the client


def reports_of(host: Any) -> tuple[Any, ...]:
    """The endpoints this machine sends a docker or native host's runs and
    holds to (none: ``()``); 0.143.0: not those of other machines
    (``HostReport(machine=)``)."""
    from piceli.dev.model import CONTROLLER, local_machine, short_name

    here = local_machine()
    return tuple(
        item
        for item in getattr(host, "report", None) or ()
        if item == CONTROLLER
        or item.machine is None
        or short_name(item.machine) == here
    )


def scope_of(host: str) -> str:
    """What scopes a host's ids (a controller's are scoped by its cluster)."""
    return f"host:{host}"


def _payloads(trace: Trace) -> tuple[dict[str, Any], dict[str, Any] | None]:
    """``trace`` as OTLP/HTTP JSON bodies: the spans' and the event's."""
    from piceli import __version__
    from piceli.deploy_events import _attrs as wire

    trace_id = f"{trace.trace_id:032x}"

    def span_id(path: str) -> str:
        return f"{span_id_of(trace.trace_id, path):016x}"

    spans = []
    for item in trace.spans:
        parent = (
            span_id(item.parent)
            if item.parent is not None
            else None
            if trace.remote_parent is None
            else f"{trace.remote_parent:016x}"
        )
        spans.append(
            {
                "traceId": trace_id,
                "spanId": span_id(item.path),
                **({"parentSpanId": parent} if parent else {}),
                "name": item.name,
                "kind": 1 if item.parent is not None else 2,
                "startTimeUnixNano": str(item.start),
                "endTimeUnixNano": str(max(item.start, item.end)),
                "attributes": wire(_attrs(item.attributes)),
                "status": {}
                if item.ok is None
                else {"code": 1}
                if item.ok
                else {"code": 2, "message": item.message or ""},
            }
        )
    resource = {
        "attributes": wire(
            {
                "service.name": SERVICE_NAME,
                "service.namespace": "piceli",
                "service.version": __version__,
                "telemetry.sdk.language": "python",
                "telemetry.sdk.name": "piceli",
            }
        )
    }
    scope = {"name": SCOPE, "version": __version__}
    traces = {
        "resourceSpans": [
            {
                "resource": resource,
                "scopeSpans": [
                    {"scope": scope, "spans": spans, "schemaUrl": SCHEMA_URL}
                ],
                "schemaUrl": SCHEMA_URL,
            }
        ]
    }
    if trace.event is None:
        return traces, None
    event = trace.event
    logged = {
        "timeUnixNano": str(event.at),
        "observedTimeUnixNano": str(time.time_ns()),
        "severityNumber": 17 if event.error else 9,
        "severityText": "ERROR" if event.error else "INFO",
        "eventName": event.name,
        "body": {"stringValue": event.body[:256]},
        "attributes": wire(
            _attrs(
                {
                    **event.attributes,
                    "event.name": event.name,
                    "piceli.event.id": event.event_id,
                }
            )
        ),
        "traceId": trace_id,
        "spanId": span_id(event.span),
        "flags": 1,
    }
    logs = {
        "resourceLogs": [
            {
                "resource": resource,
                "scopeLogs": [
                    {"scope": scope, "logRecords": [logged], "schemaUrl": SCHEMA_URL}
                ],
                "schemaUrl": SCHEMA_URL,
            }
        ]
    }
    return traces, logs


class _HeadersError(Exception):
    """The headers file cannot be used; the message never holds its content."""


def _headers(path: str | None) -> dict[str, str]:
    """``Name: value`` lines of a private file on the machine that sends."""
    if path is None:
        return {}
    try:
        info = os.stat(path)
        lines = Path(path).read_text(encoding="utf-8").splitlines()
    except (OSError, ValueError):
        raise _HeadersError("its headers file cannot be read") from None
    if info.st_mode & 0o077 or info.st_uid not in (0, os.geteuid()):
        raise _HeadersError("its headers file is readable by others")
    found = {}
    for line in lines:
        key, sep, value = line.partition(":")
        if sep and key.strip():
            found[key.strip()] = value.strip()
    return found


def send(
    reports: Sequence[Any],
    trace: Trace,
    *,
    say: Callable[[str], None],
    what: str,
    left: Mapping[str, Any],
    timeout: float = REPORT_TIMEOUT,
) -> bool:
    """Send ``trace`` to every endpoint at once; whether all took it.

    ``left``: the same as a :func:`piceli.dev.reports.pack`, for the
    controller. Never raises and returns within ``timeout`` seconds. One line says which
    endpoints did not take it and why; it is not sent again."""
    from piceli.deploy_events import _post
    from piceli.dev.model import CONTROLLER
    from piceli.dev.reports import NotTaken, leave

    failed: dict[int, str] = {}
    try:
        traces, logs = _payloads(trace)
    except Exception as error:
        say(f"piceli: telemetry of {what} not sent ({type(error).__name__})")
        return False
    deadline = time.monotonic() + timeout

    def one(index: int, report: Any) -> None:
        try:
            if report == CONTROLLER:
                leave(left, deadline - time.monotonic())
                failed.pop(index, None)
                return
            base = report.describe()["endpoint"].removesuffix("/v1/logs")
            headers = _headers(report.headers_file)
            _post(f"{base}/v1/traces", traces, headers, deadline)
            if logs is not None:
                _post(f"{base}/v1/logs", logs, headers, deadline)
        except (_HeadersError, NotTaken) as error:
            failed[index] = str(error)
        except Exception:  # its text may hold a URL or a header: never shown
            failed[index] = "it did not take it in time"
        else:
            failed.pop(index, None)

    workers = []
    for index, report in enumerate(reports):
        failed[index] = "it did not take it in time"
        worker = threading.Thread(
            target=one, args=(index, report), name=f"piceli-dev-otlp-{index}",
            daemon=True,
        )  # fmt: skip
        worker.start()
        workers.append(worker)
    for worker in workers:
        worker.join(max(0.0, deadline - time.monotonic()))
    lost = dict(failed)
    if lost:
        say(
            f"piceli: telemetry of {what} not sent to "
            + "; ".join(
                (
                    "the controller"
                    if reports[index] == CONTROLLER
                    else str(urlsplit(reports[index].endpoint).hostname)
                )
                + f": {why}"
                for index, why in sorted(lost.items())
            )
            + " (dropped; nothing else is affected)"
        )
    return not lost


class RunReport:
    """The telemetry of one run on a docker or native host, sent once: when
    the run ends, or when ``SIGTERM``/``SIGHUP`` ends its client."""

    def __init__(
        self,
        host: Any,
        *,
        run: str,
        requester: str,
        priority: str,
        profile: str | None,
        traceparent: str | None = None,
        say: Callable[[str], None],
    ) -> None:
        self.reports = reports_of(host)
        self.scope = scope_of(host.name)
        self.say = say
        self.record: dict[str, Any] = {
            "run": run,
            "requester": requester,
            "priority": priority,
            "profile": profile,
            "host": {
                "name": host.name,
                "kind": host.kind,
                "machine": host.machine,
            },
            "traceparent": traceparent,
        }
        self._key = f"piceli-dev-run-report:{run}"
        self._open = False
        self._entry: Any = None

    def entered(self, entry: Any) -> None:
        """0.145.0: the run's entry in its machine's ledger."""
        self._entry = entry

    def created(self) -> None:
        """The run is in the host's queue: from here on its end is sent."""
        from piceli.dev.hosts import _iso_ms
        from piceli.tempfiles import track

        self.record["created_at"] = _iso_ms(time.time())
        self._open = True
        track(self._key, self._interrupted)  # called before a signal ends us

    def _interrupted(self) -> None:
        self.finish(
            {"state": "cancelled", "reason": "dev-run-cancelled"},
            timeout=SIGNAL_TIMEOUT,
        )

    def finish(
        self, result: Mapping[str, Any], *, timeout: float = REPORT_TIMEOUT
    ) -> None:
        """Send the run with its ``piceli.dev-run.v1`` result (never raises)."""
        if not self._open:
            return
        self._open = False
        from piceli.dev.hosts import _iso_ms
        from piceli.dev.reports import pack
        from piceli.tempfiles import untrack

        untrack(self._key)
        try:
            timeline = [i for i in result.get("timeline") or () if _dict(i)]
            got_slot = next(
                (i.get("end") for i in timeline if i.get("phase") == "queue"), None
            )
            record = {
                **self.record,
                **{
                    key: result.get(key)
                    for key in (
                        "state", "exit_code", "reason", "durations", "tests",
                        "cache", "timeline", "health", "memory", "host_load",
                        "queue", "cpu",
                    )
                },
                "ledger": result.get("ledger") or getattr(self._entry, "facts", None),
                "started_at": None
                if not isinstance(got_slot, int | float)
                else _iso_ms(got_slot),
                "finished_at": _iso_ms(time.time()),
            }  # fmt: skip
            trace, _waited = describe_run(
                record, cluster=self.scope, now=time.time_ns()
            )
            left = pack("run", self.record["host"]["name"], record, {})
        except Exception as error:  # telemetry never fails a run
            self.say(
                f"piceli: telemetry of run {self.record['run']} not sent "
                f"({type(error).__name__})"
            )
            return
        send(
            self.reports, trace, say=self.say, what=f"run {self.record['run']}",
            left=left, timeout=timeout,
        )  # fmt: skip


class HoldReport:
    """The telemetry of a docker or native host's holds. The process that
    ends a hold sends it, on a thread of its own: a run waiting for the host
    starts at once, and a command that exits waits for the thread, at most
    :data:`REPORT_TIMEOUT` seconds and, 0.145.0, a few more for the machine's
    ledger when that does not answer."""

    def __init__(self, host: Any, say: Callable[[str], None] | None = None) -> None:
        self.reports = reports_of(host)
        self.host = str(host.name)
        self.say = say or _stderr
        self.threads: list[threading.Thread] = []
        #: 0.145.0: ends a hold's entry in the machine's ledger and gives its
        #: facts (set by the command that releases it).
        self.ledger: Callable[[Mapping[str, Any]], dict[str, Any]] | None = None

    def _send(
        self,
        describe: Callable[..., Trace],
        what: str,
        record: Mapping[str, Any],
        more: Callable[[], dict[str, Any]],
    ) -> None:
        def work() -> None:
            from piceli.dev.reports import pack

            told, known = {**record, "host": self.host}, more()
            send(
                self.reports, describe(told, cluster=scope_of(self.host), **known),
                say=self.say, what=f"the hold of {self.host}",
                left=pack(what, self.host, told, known),
            )  # fmt: skip

        thread = threading.Thread(target=work, name="piceli-dev-hold-report")
        thread.start()
        self.threads.append(thread)

    def drained(self, record: Mapping[str, Any], still_running: int) -> None:
        known = {"end": time.time(), "still_running": still_running}
        self._send(describe_drain, "drain", record, lambda: known)

    def ended(
        self, record: Mapping[str, Any], waiting: Iterable[Mapping[str, Any]]
    ) -> None:
        """``record`` is no longer there: released now, or it expired."""
        until = (_iso_ns(record.get("until")) or 0) / 1e9
        now = time.time()
        if not until or not record.get("by"):
            return  # unreadable: it was no hold
        end = min(now, until)
        waited = waited_for(record, waiting, end)
        ledger = self.ledger
        self._send(
            describe_hold,
            "hold",
            record,
            lambda: {
                "ended": end,
                "how": "expired" if until <= now else "released",
                "waited": waited,
                "ledger": None if ledger is None else ledger(record),
            },
        )


def _stderr(line: str) -> None:
    from piceli.cli_contract import say

    say(line)
