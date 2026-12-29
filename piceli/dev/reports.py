"""What a build host's client tells the cluster's controller (0.148.0).

A docker or native host declared with ``BuildHost(report="controller")`` needs
no way of its own to an OpenTelemetry collector. When a run, a hold or a
command of ``piceli dev exec`` there ends, its client leaves the finished
record (:func:`pack`) as a request beside the approvals, in the controller's
``piceli-gitops-requests`` ConfigMap. The controller makes the trace from it
(:func:`trace_of`) and sends it with its own telemetry.

The ConfigMap is shared with approvals and build hosts, so reports have their
own limits there: :data:`MAX_REPORT`, :data:`MAX_WAITING` and
:data:`MAX_WAITING_BYTES`. A report that does not fit is dropped, never waited
for. A controller that takes reports says so on the ConfigMap
(:data:`ACCEPTS`); without that the client leaves nothing.

Whoever may write requests may write a report, so the controller takes only
known kinds of values within limits, and marks the trace with
``piceli.dev.reported_by``.

Importing this module is side-effect free.
"""

from __future__ import annotations

import json
import math
import re
from collections.abc import Callable, Mapping
from contextlib import AbstractContextManager
from dataclasses import replace
from typing import Any

#: The request's kind, and the annotation of a controller that takes it.
KIND = "dev-report"
ACCEPTS = "piceli.io/accepts-dev-reports"
WHAT = ("run", "hold", "drain", "command")
#: The most one report holds, and how many (with how much) may wait: a
#: ConfigMap holds 1 MiB in all, and approvals must always fit.
MAX_REPORT = 24_000
MAX_WAITING = 40
MAX_WAITING_BYTES = 400_000
#: Parts left out, first to last, until a report fits.
_SPARE = ("queue", "host_load", "ledger", "tests", "timeline", "waited")
_SCOPE = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")
_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,127}")
#: How old a report may be, and how far ahead a client's clock.
_OLDEST = 14 * 86_400
_AHEAD = 300

#: Opens the controller's channel (set by a command that knows the cluster).
Opener = Callable[[], AbstractContextManager[Any]]
_opener: Opener | None = None


class NotTaken(Exception):
    """The report was not left; the message says why, without a secret."""


def through(opener: Opener | None) -> None:
    """Reports of this process go through ``opener``'s channel."""
    global _opener
    _opener = opener


def _size(value: Any) -> int:
    return len(json.dumps(value, sort_keys=True).encode())


def pack(
    what: str, host: str, record: Mapping[str, Any], more: Mapping[str, Any]
) -> dict[str, Any]:
    """The request of an ended ``what`` of ``host``. ``more``: what its
    description needs beside the record."""
    record, more = clean(record), clean(more)
    tests = record.get("tests")
    if isinstance(tests, dict) and isinstance(tests.get("failed_names"), list):
        tests["failed_names"] = tests["failed_names"][:20]
    for name in _SPARE:
        if _size([record, more]) <= MAX_REPORT - 500:
            break
        record.pop(name, None)
        more.pop(name, None)
    return {"what": what, "host": host, "record": record, "more": more}


def leave(body: Mapping[str, Any], seconds: float) -> None:
    """Leave ``body`` for the controller.

    :raises NotTaken: it was not left.
    :raises Exception: the cluster did not answer."""
    from piceli.gitops.state import request

    if _opener is None:
        raise NotTaken("this command knows no cluster")
    key, document = request(KIND, **body)
    if _size(document) > MAX_REPORT:
        raise NotTaken("it is too large")
    with _opener() as channel:
        channel.request_seconds = max(0.1, seconds)
        channel.add_report(key, document)


def room(waiting: Mapping[str, str], text: str) -> None:
    """Whether a report ``text`` may join the requests ``waiting``.

    :raises NotTaken: too many or too much waits already."""
    reports = [v for k, v in waiting.items() if k.startswith(f"{KIND}.")]
    if (
        len(reports) >= MAX_WAITING
        or sum(len(item.encode()) for item in reports) + len(text.encode())
        > MAX_WAITING_BYTES
    ):
        raise NotTaken("too many reports wait for the controller")


# -------------------------------------------------------------- the controller


def clean(value: Any, depth: int = 0) -> Any:
    """``value`` with only what a trace can hold: bounded text, lists and
    tables, and numbers every encoder takes. The rest becomes ``None``."""
    if value is None or isinstance(value, bool):
        return value
    if isinstance(value, str):
        return value[:1000]
    if isinstance(value, int):
        return value if abs(value) < 2**53 else None
    if isinstance(value, float):
        return value if math.isfinite(value) and abs(value) < 2**53 else None
    if depth >= 6:
        return None
    if isinstance(value, Mapping):
        return {
            str(key)[:100]: clean(item, depth + 1)
            for key, item in list(value.items())[:100]
        }
    if isinstance(value, list | tuple):
        return [clean(item, depth + 1) for item in value[:100]]
    return None


def trace_of(body: Mapping[str, Any], *, now: float) -> Any:
    """The :class:`piceli.dev.telemetry.Trace` of a report: the same as the
    client's own sender makes, marked ``piceli.dev.reported_by = "client"``.
    ``now``: epoch seconds.

    :raises ValueError: it is no report."""
    what, host = body.get("what"), body.get("host")
    record, more = clean(body.get("record")), clean(body.get("more"))
    if (
        what not in WHAT
        or not isinstance(host, str)
        or not _SCOPE.fullmatch(host)
        or not isinstance(record, dict)
        or not isinstance(more, dict)
        or _size([record, more]) > MAX_REPORT
    ):
        raise ValueError("not a development report")
    try:
        trace = _described(str(what), host, record, more, now)
        first = min(item.start for item in trace.spans)
        last = max(item.end for item in trace.spans)
    except (LookupError, TypeError, ValueError, AttributeError, ArithmeticError):
        raise ValueError("a development report that cannot be read") from None
    if first < (now - _OLDEST) * 1e9 or last > (now + _AHEAD) * 1e9:
        raise ValueError("a development report whose times cannot be right")
    told = {"piceli.dev.reported_by": "client"}
    return replace(
        trace,
        spans=tuple(
            replace(item, attributes={**item.attributes, **told})
            for item in trace.spans
        ),
        event=None
        if trace.event is None
        else replace(trace.event, attributes={**trace.event.attributes, **told}),
    )


def _described(
    what: str, host: str, record: dict[str, Any], more: dict[str, Any], now: float
) -> Any:
    from piceli.dev import telemetry

    scope = telemetry.scope_of(host)
    if what in ("run", "command"):
        if not _ID.fullmatch(str(record["run" if what == "run" else "id"])):
            raise ValueError("no id")
        if what == "command":
            return telemetry.describe_command(record, cluster=scope)
        if not isinstance(record["host"], dict):
            raise ValueError("no host")
        return telemetry.describe_run(record, cluster=scope, now=int(now * 1e9))[0]
    if what == "drain":
        return telemetry.describe_drain(
            record, cluster=scope, end=float(more["end"]),
            still_running=int(more["still_running"]),
        )  # fmt: skip
    return telemetry.describe_hold(
        record, cluster=scope, ended=float(more["ended"]), how=str(more["how"]),
        waited=[item for item in more.get("waited") or () if isinstance(item, dict)],
        ledger=more.get("ledger"),
    )  # fmt: skip
