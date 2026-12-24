"""The Piceli host agent: follow a Git ref from a Nix binary cache (0.24.0).

Standard library only. ``piceli host module`` renders a NixOS module that
puts this file and a copy of :mod:`piceli.dev.nix_verify` into the system,
with the host's configuration (:func:`piceli.hosts.model.agent_config`) as
JSON, and runs it as a systemd oneshot on a timer. Each run:

1. **resolve**: read the signed ref pointer of the followed branch, or list
   the tag pointers and take the highest version that matches; refuse a
   pointer whose signature fails or whose ``published_at`` is older than
   one already seen (a replay), and never move to an older version; with
   ``second_key`` (0.131.0) also refuse one the owner's key did not sign
   for this host;
2. **verify**: fetch the build manifest, check its sha256 against the
   pointer, its signature, its attribute and its system, then the store
   path's ``.narinfo``: its signature and its ``NarHash``;
3. **realise**: ``nix copy --from`` the cache, with ``builders`` empty and
   ``max-jobs 0`` (the host never builds), trusting only the cache's key;
4. **activate** (0.26.2): record the attempt as ``pending`` in the state,
   then ``switch-to-configuration test``: the new system runs, the profile
   and the boot entry stay on the previous one;
5. **checks**: each until it passes or its timeout (a hung check fails);
6. **boot**: only then ``nix-env -p /nix/var/nix/profiles/system --set``
   and ``switch-to-configuration boot``, and the pending mark goes;
   on a failed activation, check or boot step, **rollback**: the previous
   system with ``test`` (and its profile and boot entry, when the boot step
   had started), and mark the build bad: it is not tried again until a
   newer pointer. A run that died with an attempt pending (its own switch
   stopped it, a hang, a reboot) is rolled back by the next run before
   anything else (``host-deploy-interrupted``); a reboot comes up on the
   previous system, since the boot default had not moved;
7. after a deploy that passed its checks, **prune**: delete the system
   profile's generations beyond ``generations`` (``nix-env
   --delete-generations``; never the current, the previous or a held
   system), then collect the store (``nix-store --gc``). A failure there
   is reported (``host-prune-failed``) and never fails the deploy.

``piceli host pin``, ``unpin`` and ``rollback`` run it once over SSH as
``piceli-host-agent pin TAG`` (and so on), under the same lock as a poll: a
pin deploys a tag's build (verified like any other, even an older version)
and holds it; a rollback switches back to the previous system, already in
the store, and holds it too, so the next poll does not deploy again what was
rolled away from; ``unpin`` drops the hold. A hold lives in ``state.json``
and survives reboots and switches; while it holds, polls do not deploy.

``piceli-host-agent rewrap`` (0.109.0) gives a sops file a new age
recipient through the host: it reads ``{"stanzas", "recipients"}`` as JSON
on stdin, opens the sops data key from a stanza with the host's age key
(``age_key_file``, sops-nix's ``sops.age.keyFile``) and prints
``{"entries": [{"recipient", "enc"}]}``; neither the key nor a value leaves
the host. It needs no lock and no state.

The status (``status.json`` in the state directory, readable by anyone,
no secret) carries the current and previous builds, the last attempt with
its stages, timings and check results, and a bounded history. Events go to
an OTLP/HTTP endpoint as logs when one is configured; a collector that is
down never blocks or fails a deploy (2 s timeout, bounded queue kept for
the next run).

Importing this module is side-effect free.
"""

from __future__ import annotations

import argparse
import datetime as _dt
import fnmatch
import hashlib
import json
import os
import re
import secrets
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Mapping
from typing import Any

try:
    from piceli.dev import nix_verify as _v
except ImportError:  # pragma: no cover - on the host: the copy next to this file
    import nix_verify as _v  # type: ignore[import-not-found,no-redef]

STATUS_SCHEMA = "piceli.nix-host-status.v1"
STATUS_FILE = "status.json"
STATE_FILE = "state.json"
QUEUE_FILE = "otlp-queue.json"
#: 0.51.0: the last send and the last send error, kept across runs.
REPORT_STATE_FILE = "otlp-state.json"
FEATURES = ("--extra-experimental-features", "nix-command flakes")
DEFAULT_TOOLS = {
    "nix": "/run/current-system/sw/bin/nix",
    "nix_env": "/run/current-system/sw/bin/nix-env",
    "nix_store": "/run/current-system/sw/bin/nix-store",
    "systemctl": "/run/current-system/sw/bin/systemctl",
}
PROFILE = "/nix/var/nix/profiles/system"
CURRENT = "/run/current-system"
CHECK_PATH = "/run/wrappers/bin:/run/current-system/sw/bin"
REALISE_SECONDS = 2 * 3600
#: How long a pin, unpin or rollback waits for a poll in progress.
LOCK_WAIT = 600
ACTIONS = ("poll", "pin", "unpin", "rollback")
_TAG = re.compile(r"[A-Za-z0-9_+-][A-Za-z0-9._+-]{0,199}")
SWITCH_SECONDS = 1800
#: System generations kept (``NixHost(generations=)``), and the time limits
#: of deleting the others and of the store's garbage collection.
GENERATIONS = 5
DELETE_SECONDS = 600
GC_SECONDS = 3600
_FREED = re.compile(r"(\d+) store paths deleted, ([0-9.]+ [KMGT]?i?B) freed")
QUEUE_MAX = 500
OTLP_TIMEOUT = 2.0
#: 0.131.0: with several endpoints, how long the end of a run waits for the
#: sends still in progress (all of them together).
REPORT_WAIT = 5.0
#: 0.131.0: how many release pointers the state remembers as reported, and
#: how many of them the status shows.
POINTERS_KEPT = 200
POINTERS_SHOWN = 20
#: Why a pointer is not deployed though nothing is wrong with it: reported
#: only when the pointer itself is new.
_QUIET = ("older", "host-build-bad")
_COMMIT = re.compile(r"[0-9a-f]{40,64}")
_PUBLISHED = re.compile(r"[0-9TZ:.+-]{1,40}")
_STORE_PATH = re.compile(r"/nix/store/([0-9a-df-np-sv-z]{32})-[A-Za-z0-9+._?=-]+")
_SEMVER = re.compile(
    r"v?(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)"
    r"(?:-([0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*))?(?:\+[0-9A-Za-z.-]+)?"
)

Runner = Callable[..., "subprocess.CompletedProcess[bytes]"]
Opener = Callable[..., Any]


#: 0.58.0: how much of a failed command's output a failure keeps.
OUTPUT_LINES = 20
OUTPUT_CHARS = 2000


def _count(number: int, noun: str) -> str:
    """``1 generation``, ``3 generations``: the noun agrees with its count
    (0.99.1, ops#120)."""
    return f"{number} {noun}" + ("" if number == 1 else "s")


class Failure(Exception):
    """A refused or failed step; ``code`` is a registered ``host-*`` code."""

    def __init__(self, code: str, detail: str = "") -> None:
        super().__init__(detail or code)
        self.code = code
        self.detail = detail


def now_text(moment: float | None = None) -> str:
    stamp = time.time() if moment is None else moment
    return _dt.datetime.fromtimestamp(stamp, _dt.UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def semver(tag: str) -> tuple[Any, ...] | None:
    """A sort key of a semantic version tag (``v1.2.3``, ``1.2.3-rc.1``),
    ``None`` for another tag. A release sorts above its pre-releases."""
    match = _SEMVER.fullmatch(tag)
    if match is None:
        return None
    core = tuple(int(match.group(i)) for i in (1, 2, 3))
    pre = match.group(4)
    if pre is None:
        return (*core, 1, ())
    parts = tuple(
        (0, int(part), "") if part.isdigit() else (1, 0, part)
        for part in pre.split(".")
    )
    return (*core, 0, parts)


_GLOB = re.compile(r"[*?\[]")


def tag_prefix(pattern: str) -> str:
    """The literal prefix of a ``Tag`` pattern: what comes before its first
    wildcard (``*``, ``?``, ``[``), without the version digits and dots it
    may pin (``web-v1.*`` is ``web-v``). ``v*`` is ``v``, ``*`` is ``""``."""
    return _GLOB.split(pattern, 1)[0].rstrip("0123456789.")


def tag_version(pattern: str, tag: str) -> tuple[Any, ...] | None:
    """The sort key of ``tag`` under ``pattern``: the tag matches the glob and
    what follows the pattern's :func:`tag_prefix` is a semantic version
    (:func:`semver`); ``None`` otherwise. ``Tag("v*")`` never matches
    ``web-v1.2.3``, and ``Tag("web-*")`` never takes ``web-api-1.2.3``.
    A tag with build metadata (``v1.2.3+test``) is a test tag, never a
    release: it is ``None`` too, so no follower, plan or bump counts it."""
    if not fnmatch.fnmatchcase(tag, pattern):
        return None
    prefix = tag_prefix(pattern)
    if not tag.startswith(prefix) or "+" in tag[len(prefix) :]:
        return None
    return semver(tag[len(prefix) :])


def read_env_file(path: str) -> dict[str, str]:
    """``KEY=VALUE`` lines of a root-only file (``host-credentials-exposed``
    when others may read it, ``host-credentials-missing`` when absent)."""
    try:
        info = os.stat(path)
        with open(path, encoding="utf-8") as handle:
            text = handle.read()
    except OSError:
        raise Failure(
            "host-credentials-missing", "a credentials file is missing"
        ) from None
    if info.st_mode & 0o077 or info.st_uid not in (0, os.geteuid()):
        # 0600 or 0400 (sops-nix's default), owned by root (the agent's user).
        raise Failure("host-credentials-exposed", "a credentials file is not 0600")
    values = {}
    for line in text.splitlines():
        key, sep, value = line.strip().partition("=")
        if sep and key and not key.startswith("#"):
            values[key.strip()] = value.strip().strip("'\"")
    return values


# ------------------------------------------------------------------ cache


class Cache:
    """Read-only access to the cache's objects: a directory, an S3 bucket
    (anonymous, or SigV4 with read-only keys) or an ``https://`` cache."""

    def __init__(
        self,
        objects: Mapping[str, Any],
        keys: tuple[str, str] | None = None,
        *,
        opener: Opener | None = None,
    ) -> None:
        self.objects = dict(objects)
        self.keys = keys
        self.opener = opener or urllib.request.urlopen

    def _url(self, key: str, query: str = "") -> str:
        kind = self.objects["kind"]
        quoted = urllib.parse.quote(key, safe="/-_.~")
        if kind == "s3":
            base = f"https://{self.objects['endpoint']}/{self.objects['bucket']}"
            return f"{base}/{quoted}" if key else f"{base}?{query}"
        return f"{self.objects['base']}/{quoted}"

    def _http(self, url: str) -> bytes | None:
        headers: dict[str, str] = {}
        if self.objects["kind"] == "s3" and self.keys is not None:
            headers = _v.sigv4_headers(
                "GET", url, b"", region=str(self.objects.get("region") or "us-east-1"),
                access_key=self.keys[0], secret_key=self.keys[1],
                now=_dt.datetime.now(_dt.UTC),
            )  # fmt: skip
            headers.pop("host")
        request = urllib.request.Request(url, headers=headers)
        try:
            with self.opener(request, timeout=60) as response:
                return bytes(response.read(64 << 20))
        except urllib.error.HTTPError as error:
            if error.code in (403, 404) and self.keys is None:
                return None  # a public bucket answers 403 for a missing key
            if error.code == 404:
                return None
            raise Failure("host-cache-unreachable", f"HTTP {error.code}") from None
        except (OSError, ValueError):
            raise Failure(
                "host-cache-unreachable", "the cache did not answer"
            ) from None

    def get(self, key: str) -> bytes | None:
        if self.objects["kind"] == "file":
            path = os.path.join(self.objects["root"], key)
            try:
                with open(path, "rb") as handle:
                    return handle.read()
            except FileNotFoundError:
                return None
            except OSError:
                raise Failure(
                    "host-cache-unreachable", "the cache is unreadable"
                ) from None
        return self._http(self._url(key))

    def list(self, prefix: str) -> list[str]:
        """The keys under ``prefix`` (a directory walk, or S3 ListObjectsV2)."""
        if self.objects["kind"] == "file":
            root = os.path.join(self.objects["root"], prefix)
            found = []
            for folder, _, files in os.walk(root):
                for name in files:
                    full = os.path.join(folder, name)
                    found.append(os.path.relpath(full, self.objects["root"]))
            return sorted(key.replace(os.sep, "/") for key in found)
        if self.objects["kind"] != "s3":
            raise Failure("host-cache-unreachable", "an https cache cannot be listed")
        import xml.etree.ElementTree as ElementTree

        keys: list[str] = []
        token = ""
        while True:
            query = {"list-type": "2", "prefix": prefix}
            if token:
                query["continuation-token"] = token
            body = self._http(self._url("", urllib.parse.urlencode(query)))
            try:
                root = ElementTree.fromstring(body or b"")
            except ElementTree.ParseError:
                raise Failure("host-cache-unreachable", "a bad listing") from None
            token, truncated = "", False
            for node in root:
                tag = node.tag.rsplit("}", 1)[-1]
                if tag == "Contents":
                    for child in node:
                        if child.tag.rsplit("}", 1)[-1] == "Key" and child.text:
                            keys.append(child.text)
                elif tag == "NextContinuationToken":
                    token = node.text or ""
                elif tag == "IsTruncated":
                    truncated = node.text == "true"
            if not truncated or not token:
                return sorted(keys)


# ------------------------------------------------------------------ OTLP


#: The event name of a release marker (0.38.0), from the host agent and the
#: controller alike.
MARKER_EVENT = "piceli.release"
#: ``deployment.status`` of a marker: the conventions' ``succeeded`` and
#: ``failed``, and ``rolled_back`` when a rollback ended the release.
MARKER_STATUSES = ("succeeded", "failed", "rolled_back")


def _seconds_between(started: Any, finished: Any) -> float | None:
    try:
        begin = _dt.datetime.fromisoformat(str(started).replace("Z", "+00:00"))
        end = _dt.datetime.fromisoformat(str(finished).replace("Z", "+00:00"))
    except ValueError:
        return None
    return round(max(0.0, (end - begin).total_seconds()), 3)


def release_marker(
    *,
    environment: str,
    deployment_id: str,
    status: str,
    version: str | None,
    revision: str | None,
    started_at: str | None,
    finished_at: str | None,
    components: list[str] | tuple[str, ...] = (),
    previous: Mapping[str, Any] | None = None,
    repository_url: str | None = None,
    release_id: str | None = None,
    run_id: str | None = None,
) -> dict[str, Any]:
    """The attributes of a release marker (0.38.0): one per finished release.

    OpenTelemetry semantic-convention names where they exist
    (``deployment.*``, ``service.version``, ``vcs.*``); the time window, the
    components and the previous release under ``piceli.release.*``, so a
    backend can compare the hour before with the hour after. ``previous``
    is ``{"id", "version", "revision", "finished_at"}`` of the release that
    ran before (``None`` for the first one). Standard library only: the host
    agent and the controller share it. ``None`` values are left out."""
    if status not in MARKER_STATUSES:
        raise ValueError(f"unknown release status {status!r}")
    before = dict(previous or {})
    found: dict[str, Any] = {
        "deployment.environment.name": environment,
        "deployment.id": deployment_id,
        "deployment.status": status,
        "service.version": version,
        "vcs.ref.head.revision": revision,
        "vcs.repository.url.full": repository_url,
        "piceli.release.id": release_id,
        "piceli.run.id": run_id,
        "piceli.release.components": sorted({str(c) for c in components if c}),
        "piceli.release.started_at": started_at,
        "piceli.release.finished_at": finished_at,
        "piceli.release.seconds": _seconds_between(started_at, finished_at)
        if started_at and finished_at
        else None,
        "piceli.release.previous.id": before.get("id"),
        "piceli.release.previous.version": before.get("version"),
        "piceli.release.previous.revision": before.get("revision"),
        "piceli.release.previous.finished_at": before.get("finished_at"),
    }
    return {k: v for k, v in found.items() if v is not None and v != "" and v != []}


def _attribute(key: str, value: Any) -> dict[str, Any]:
    if isinstance(value, list | tuple):  # 0.38.0: list attributes
        return {
            "key": key,
            "value": {
                "arrayValue": {"values": [_attribute(key, v)["value"] for v in value]}
            },
        }
    if isinstance(value, bool):
        return {"key": key, "value": {"boolValue": value}}
    if isinstance(value, int):
        return {"key": key, "value": {"intValue": str(value)}}
    if isinstance(value, float):
        return {"key": key, "value": {"doubleValue": value}}
    return {"key": key, "value": {"stringValue": str(value)}}


class Reporter:
    """OTLP/HTTP JSON logs, one record per event. Never raises: a collector
    that is down costs one 2 s attempt per run (a deploy tries once more
    after its checks pass); the records wait in a bounded queue for the next
    run, and the last error stays in ``otlp-state.json`` until a send
    succeeds (0.51.0)."""

    def __init__(
        self,
        report: Mapping[str, Any] | None,
        host: str,
        queue_file: str,
        *,
        opener: Opener | None = None,
        state_file: str = REPORT_STATE_FILE,
    ) -> None:
        self.report = dict(report or {})
        self.host = host
        self.queue_file = queue_file
        self.opener = opener or urllib.request.urlopen
        self.down = False
        self.error: str | None = None
        self.sent = 0
        self.queue: list[dict[str, Any]] = []
        #: 0.52.0: trace id -> the parent span id its records carry (``spanId``).
        self.spans: dict[str, str] = {}
        self.state_file = os.path.join(os.path.dirname(queue_file), state_file)
        self.last: dict[str, Any] = {}
        if self.report:
            try:
                with open(queue_file, encoding="utf-8") as handle:
                    loaded = json.load(handle)
                self.queue = [r for r in loaded if isinstance(r, dict)][-QUEUE_MAX:]
            except (OSError, ValueError, TypeError):
                self.queue = []
            self.last = _read_json(self.state_file)

    def event(
        self, name: str, body: str, trace: str, error: bool = False, **attrs: Any
    ) -> None:
        self._queue(name, body, trace, error, attrs)

    def marker(
        self, body: str, trace: str, error: bool, attrs: Mapping[str, Any]
    ) -> None:
        """A release marker (0.38.0): also sets the record's OTLP
        ``eventName`` field."""
        self._queue(MARKER_EVENT, body, trace, error, attrs, event_name=True)

    def _queue(
        self,
        name: str,
        body: str,
        trace: str,
        error: bool,
        attrs: Mapping[str, Any],
        *,
        event_name: bool = False,
    ) -> None:
        if not self.report:
            return
        record: dict[str, Any] = {
            "timeUnixNano": str(time.time_ns()),
            "severityNumber": 17 if error else 9,
            "severityText": "ERROR" if error else "INFO",
            "body": {"stringValue": body},
            "traceId": trace,
            **({"spanId": self.spans[trace]} if trace in self.spans else {}),
            "attributes": [_attribute("event.name", name)]
            + [_attribute(k, v) for k, v in sorted(attrs.items()) if v is not None],
        }
        if event_name:
            record["eventName"] = name
        self.queue = (self.queue + [record])[-QUEUE_MAX:]
        self.flush()

    def _headers(self) -> dict[str, str]:
        headers = {"Content-Type": "application/json"}
        path = self.report.get("headers_file")
        if path:
            try:
                info = os.stat(path)
                with open(path, encoding="utf-8") as handle:
                    lines = handle.read().splitlines()
            except OSError:
                raise Failure("host-credentials-missing") from None
            if info.st_mode & 0o077 or info.st_uid not in (0, os.geteuid()):
                raise Failure("host-credentials-exposed")
            for line in lines:
                key, sep, value = line.partition(":")
                if sep and key.strip():
                    headers[key.strip()] = value.strip()
        return headers

    def flush(self) -> None:
        if not self.report or self.down or not self.queue:
            return
        batch = list(self.queue)
        self._settle(batch, self._send(batch))

    def _send(self, batch: list[dict[str, Any]]) -> tuple[str, str] | None:
        """One POST of ``batch``: ``None``, or the error's code and detail."""
        payload = {
            "resourceLogs": [
                {
                    "resource": {
                        "attributes": [
                            _attribute("service.name", "piceli-host-agent"),
                            _attribute("host.name", self.host),
                            # 0.38.0: the host is the environment of its releases.
                            _attribute("deployment.environment.name", self.host),
                        ]
                    },
                    "scopeLogs": [
                        {
                            "scope": {"name": "piceli.hosts.agent"},
                            "logRecords": batch,
                        }
                    ],
                }
            ]
        }
        try:
            request = urllib.request.Request(
                self.report["endpoint"],
                data=json.dumps(payload).encode(),
                headers=self._headers(),
                method="POST",
            )
            with self.opener(request, timeout=OTLP_TIMEOUT) as response:
                status = int(getattr(response, "status", 200))
            if not 200 <= status < 300:
                raise Failure("host-report-failed", f"HTTP {status}")
        except Failure as failed:
            return failed.code, failed.detail
        except urllib.error.HTTPError as refused:  # the collector said no
            return "host-report-failed", f"HTTP {refused.code}"
        except Exception as error:  # a collector that is down never fails a deploy
            return "host-report-failed", type(error).__name__
        return None

    def _settle(
        self, batch: list[dict[str, Any]], failed: tuple[str, str] | None
    ) -> None:
        """Record how the send of ``batch`` ended."""
        if failed is not None:
            self._failed(*failed)
            return
        self.sent += len(batch)
        self.last.update(
            last_sent_at=now_text(),
            sent_total=int(self.last.get("sent_total") or 0) + len(batch),
            last_error=None, last_error_detail=None,
        )  # fmt: skip
        gone = {id(record) for record in batch}
        self.queue = [record for record in self.queue if id(record) not in gone]

    def _failed(self, code: str, detail: str) -> None:
        """0.51.0: the error stays in the state file until a send succeeds."""
        self.down, self.error = True, code
        self.last.update(
            last_error=code, last_error_detail=detail or None, last_error_at=now_text()
        )

    def retry(self) -> None:
        """Send again after a failed try in this run (0.51.0: once a
        release's checks pass, the collector it may have restarted is up)."""
        if self.down:
            self.down = False
            self.flush()

    def save(self) -> None:
        if not self.report:
            return
        _write_json(self.queue_file, self.queue[-QUEUE_MAX:], 0o600)
        _write_json(self.state_file, self.last, 0o600)

    def describe(self) -> dict[str, Any] | None:
        if not self.report:
            return None
        # 0.51.0: records waiting behind an error from an earlier run are
        # not "ok" (a run with nothing to send never tried).
        failing = self.down or bool(self.queue and self.last.get("last_error"))
        return {
            "endpoint": self.report["endpoint"],
            "state": "down" if failing else "ok",
            "reason": self.error or (self.last.get("last_error") if failing else None),
            "queued": len(self.queue),
            "sent": self.sent,
            **{
                key: self.last.get(key)
                for key in (
                    "last_error",
                    "last_error_detail",
                    "last_error_at",
                    "last_sent_at",
                    "sent_total",
                )
            },
        }


class _Endpoint(Reporter):
    """One of several endpoints (0.131.0): it sends in a thread of its own,
    so one that hangs delays neither the deploy nor the others."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.lock = threading.RLock()
        self.worker: threading.Thread | None = None
        self.again = False

    def _queue(self, *args: Any, **kwargs: Any) -> None:
        with self.lock:
            super()._queue(*args, **kwargs)

    def flush(self) -> None:
        with self.lock:
            if self.down or not self.queue or self.worker is not None:
                return
            self.worker = threading.Thread(target=self._work, daemon=True)
            try:
                self.worker.start()
            except RuntimeError:  # no thread to be had
                self.worker = None
                self._failed("host-report-failed", "RuntimeError")

    def _work(self) -> None:
        me = threading.current_thread()
        while True:
            with self.lock:
                if self.worker is not me:
                    return
                if self.down or not self.queue:
                    self.worker = None
                    return
                batch = list(self.queue)
            failed = self._send(batch)
            with self.lock:
                if self.worker is not me:  # given up: the records are kept
                    return
                self._settle(batch, failed)
                if failed is not None and self.again:
                    self.down = False
                self.again = False

    def retry(self) -> None:
        with self.lock:
            self.again = self.worker is not None
            super().retry()

    def wait(self, until: float) -> None:
        """Wait for the send in progress, at most to ``until`` (monotonic)."""
        with self.lock:
            worker = self.worker
        if worker is None:
            return
        worker.join(max(0.0, until - time.monotonic()))
        with self.lock:
            if self.worker is worker:
                self.worker = None
                self._failed("host-report-failed", "TimeoutError")

    def save(self) -> None:
        with self.lock:
            super().save()

    def describe(self) -> dict[str, Any] | None:
        with self.lock:
            return super().describe()


class Reporters:
    """Several endpoints behind :class:`Reporter`'s interface (0.131.0):
    each has its own queue, headers file and send state. The first keeps
    the files a single report has, so what waited there is not lost."""

    def __init__(
        self,
        reports: list[Mapping[str, Any]],
        host: str,
        directory: str,
        *,
        opener: Opener | None = None,
    ) -> None:
        self.all: list[_Endpoint] = []
        for index, report in enumerate(reports):
            name = hashlib.sha256(str(report["endpoint"]).encode()).hexdigest()[:12]
            queue, state = (
                (QUEUE_FILE, REPORT_STATE_FILE)
                if index == 0
                else (f"otlp-queue-{name}.json", f"otlp-state-{name}.json")
            )
            self.all.append(
                _Endpoint(report, host, os.path.join(directory, queue),
                          opener=opener, state_file=state)
            )  # fmt: skip
        self.spans = self.all[0].spans
        for one in self.all:
            one.spans = self.spans

    def event(
        self, name: str, body: str, trace: str, error: bool = False, **attrs: Any
    ) -> None:
        for one in self.all:
            one.event(name, body, trace, error, **attrs)

    def marker(
        self, body: str, trace: str, error: bool, attrs: Mapping[str, Any]
    ) -> None:
        for one in self.all:
            one.marker(body, trace, error, attrs)

    def flush(self) -> None:
        for one in self.all:
            one.flush()

    def retry(self) -> None:
        for one in self.all:
            one.retry()

    def wait(self) -> None:
        until = time.monotonic() + REPORT_WAIT
        for one in self.all:
            one.wait(until)

    def save(self) -> None:
        for one in self.all:
            one.save()

    def describe(self) -> dict[str, Any] | None:
        """The first endpoint's state, as with one, and every endpoint's."""
        every = [one.describe() for one in self.all]
        return {**(every[0] or {}), "endpoints": every}


def _write_json(path: str, value: Any, mode: int) -> None:
    staged = f"{path}.tmp"
    descriptor = os.open(staged, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, mode)
    with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
        handle.write(json.dumps(value, sort_keys=True, indent=2) + "\n")
    os.chmod(staged, mode)
    os.replace(staged, path)


def _read_json(path: str) -> dict[str, Any]:
    try:
        with open(path, encoding="utf-8") as handle:
            value = json.load(handle)
    except (OSError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


# ------------------------------------------------------------------ agent


#: The fields of a promotion gate's pin the status keeps.
PINNED_KEYS = ("input", "commit", "environment", "verified_run", "verified_at")


def _pinned(value: Any) -> dict[str, Any] | None:
    """A manifest's ``pinned`` (its known fields), or ``None``."""
    if not isinstance(value, Mapping) or not value.get("commit"):
        return None
    return {key: value.get(key) for key in PINNED_KEYS}


class Agent:
    """One host's agent; :meth:`run_once` is one poll."""

    def __init__(
        self,
        config: Mapping[str, Any],
        *,
        runner: Runner = subprocess.run,
        opener: Opener | None = None,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.time,
        monotonic: Callable[[], float] = time.monotonic,
        check_interval: float = 2.0,
    ) -> None:
        self.config = dict(config)
        self.runner = runner
        self.opener = opener or urllib.request.urlopen
        self.sleep = sleep
        self.clock = clock
        self.monotonic = monotonic
        self.check_interval = check_interval
        self.dir = str(config.get("state_dir") or "/var/lib/piceli-host")
        self.tools = {**DEFAULT_TOOLS, **(config.get("tools") or {})}
        scope = config.get("scope") or {}
        # 0.45.0: in service mode a Nix profile and its units stand in for
        # the system; the system and its boot entry are never touched.
        self.services: dict[str, Any] | None = (
            dict(scope) if scope.get("kind") == "services" else None
        )
        own = self.services["profile"] if self.services else None
        self.profile = str(config.get("profile") or own or PROFILE)
        self.current_link = str(config.get("current_system") or own or CURRENT)
        self.public = str(config["cache"]["public_key"])
        self.build = str(config["build"])
        self.env: dict[str, str] = {}
        self.status: dict[str, Any] = {}
        self.state: dict[str, Any] = {}
        reports = config.get("reports")
        self.reporter: Reporter | Reporters = (
            Reporters(reports, str(config["host"]), self.dir, opener=self.opener)
            if reports
            else Reporter(
                config.get("report"), str(config["host"]),
                os.path.join(self.dir, QUEUE_FILE), opener=self.opener,
            )
        )  # fmt: skip
        #: 0.131.0: the owner's public key that must also sign a release.
        self.second_key: str | None = config.get("second_key")
        #: The pointer the second key signed and its closure, once checked.
        self.second: tuple[bytes, dict[str, Any]] | None = None
        #: The pointer last read: its ref, sha256 and content.
        self.looked: tuple[str, str, Any] | None = None

    # ---------------------------------------------------------- helpers

    def _cache(self) -> Cache:
        keys = None
        path = self.config.get("read_credentials_file")
        if path:
            values = read_env_file(str(path))
            access = values.get("AWS_ACCESS_KEY_ID", "")
            secret = values.get("AWS_SECRET_ACCESS_KEY", "")
            if not access or not secret:
                raise Failure("host-credentials-missing", "no AWS_* keys in the file")
            keys = (access, secret)
            self.env = {
                "AWS_ACCESS_KEY_ID": access,
                "AWS_SECRET_ACCESS_KEY": secret,
                "AWS_EC2_METADATA_DISABLED": "true",
            }
        return Cache(self.config["cache"]["objects"], keys, opener=self.opener)

    def _run(
        self, argv: list[str], timeout: float, env: Mapping[str, str] | None = None
    ) -> int:
        base = {
            "PATH": CHECK_PATH,
            "LANG": "C.UTF-8",
            **({k: v for k, v in os.environ.items() if k in ("HOME", "TZ")}),
        }
        try:
            done = self.runner(
                argv,
                env={**base, **(env or {})},
                stdin=subprocess.DEVNULL,
                capture_output=True,
                timeout=timeout,
            )
        except subprocess.TimeoutExpired:
            self.last_output = ""
            return 124
        except OSError:
            self.last_output = ""
            return 127
        # 0.58.0: the end of what the command said, for a failure's detail
        text = ((done.stdout or b"") + (done.stderr or b"")).decode("utf-8", "replace")
        self.last_output = "\n".join(text.strip().splitlines()[-OUTPUT_LINES:])[
            -OUTPUT_CHARS:
        ]
        return int(done.returncode)

    def _said(self, what: str) -> str:
        """``what`` and the end of the last command's output (0.58.0: a
        failed switch said why, and the agent dropped it)."""
        tail = getattr(self, "last_output", "")
        if tail:
            sys.stderr.write(f"piceli-host: {what} failed:\n{tail}\n")
            sys.stderr.flush()
        return f"{what}: {tail}" if tail else what

    def _output(
        self, argv: list[str], timeout: float, *, stderr: bool = False
    ) -> tuple[int, str]:
        """Exit code and stdout (and stderr after it with ``stderr=True``)."""
        try:
            done = self.runner(
                argv,
                env={"PATH": CHECK_PATH},
                stdin=subprocess.DEVNULL,
                capture_output=True,
                timeout=timeout,
            )
        except (OSError, subprocess.TimeoutExpired):
            return 1, ""
        out = (done.stdout or b"") + ((done.stderr or b"") if stderr else b"")
        return int(done.returncode), out.decode("utf-8", "replace")

    def running(self) -> str | None:
        """The store path that runs: ``/run/current-system``'s, or in service
        mode the profile's (through its generation link)."""
        try:
            target = os.readlink(self.current_link)
            if self.services and not target.startswith("/nix/store/"):
                link = os.path.join(os.path.dirname(self.current_link), target)
                target = os.readlink(link)
        except OSError:
            return None
        return target if _STORE_PATH.fullmatch(target) else None

    def _save(self) -> None:
        self.status["updated_at"] = now_text(self.clock())
        self.status["report"] = self.reporter.describe()
        _write_json(os.path.join(self.dir, STATUS_FILE), self.status, 0o644)
        _write_json(os.path.join(self.dir, STATE_FILE), self.state, 0o600)

    # ---------------------------------------------------------- resolve

    def resolve(self, cache: Cache) -> tuple[dict[str, Any] | None, str | None]:
        """The pointer to deploy (signature checked, not a replay), or
        ``None`` and why not."""
        follow = self.config["follow"]
        base = f"piceli/{self.build}/refs/"
        version: tuple[Any, ...] | None = None
        if follow["kind"] == "branch":
            key = f"{base}heads/{follow['name']}.json"
        else:
            prefix = f"{base}tags/"
            ranked: list[tuple[tuple[Any, ...], str]] = []
            ignored: list[str] = []
            for found in cache.list(prefix):
                if not found.endswith(".json"):
                    continue
                tag = found[len(prefix) : -len(".json")]
                pattern = str(follow["pattern"])
                if not fnmatch.fnmatchcase(tag, pattern):
                    continue
                order = tag_version(pattern, tag)
                if order is None or (order[3] == 0 and not follow.get("prereleases")):
                    ignored.append(tag)
                    continue
                ranked.append((order, tag))
            self.status["ignored_tags"] = sorted(ignored)[:50]
            if not ranked:
                return None, "no-build"
            version, tag = max(ranked)
            key = f"{prefix}{tag}.json"
        body = self.pointer(cache, key)
        if body is None:
            return None, "no-build"
        current = self.state.get("current") or {}
        if version is not None and isinstance(current.get("tag"), str):
            running = tag_version(str(follow["pattern"]), str(current["tag"]))
            if running is not None and version < running:
                return self._older()
        if current.get("ref") == body["ref"] and str(
            current.get("published_at") or ""
        ) > str(body["published_at"]):
            return self._older()
        if self.second_key is not None:
            # 0.131.0: an old release the owner did sign, put back under a
            # ref this host has no memory of, is still older than the newest
            # one it accepted (``published_at`` is covered by the signature).
            newest = self._newest()
            if str(body["published_at"]) < newest and (
                body["store_path"] != self.running()
            ):
                return self._older()
        return body, None

    def _older(self) -> tuple[None, str]:
        self._saw("older")
        return None, "older"

    def _newest(self) -> str:
        """``published_at`` of the newest release a poll accepted for this
        build and ref to follow (0.131.0, with a second key)."""
        found = self.state.get("newest")
        if (
            isinstance(found, dict)
            and found.get("build") == self.build
            and found.get("follow") == self.config["follow"]
        ):
            return str(found.get("published_at") or "")
        return ""

    def _accepted(self, pointer: Mapping[str, Any]) -> None:
        if self.second_key is not None:
            self.state["newest"] = {
                "build": self.build, "follow": self.config["follow"],
                "published_at": max(self._newest(), str(pointer["published_at"])),
            }  # fmt: skip

    def _saw(self, reason: str | None = None, trace: str | None = None) -> None:
        """Report the pointer last read, once: accepted, or refused with
        ``reason`` (0.131.0). Told again only when the verdict changes (the
        owner signed it since, or its signature went away)."""
        if self.looked is None:
            return
        ref, digest, body = self.looked
        log = [e for e in self.state.get("pointers") or () if isinstance(e, dict)]
        same = [e for e in log if e.get("ref") == ref and e.get("sha256") == digest]
        if same and (reason in _QUIET or same[0].get("reason") == reason):
            return
        entry: dict[str, Any] = {
            "ref": ref, "sha256": digest, "at": now_text(self.clock()),
            "state": "rejected" if reason else "accepted", "reason": reason,
        }  # fmt: skip
        # A refused pointer may hold anything: only what looks right is kept.
        fields = body if isinstance(body, dict) else {}
        for name, shape in (
            ("commit", _COMMIT), ("published_at", _PUBLISHED),
            ("store_path", _STORE_PATH),
        ):  # fmt: skip
            value = fields.get(name)
            entry[name] = (
                value if isinstance(value, str) and shape.fullmatch(value) else None
            )
        log = [entry, *(e for e in log if e not in same)][:POINTERS_KEPT]
        self.state["pointers"] = log
        self.status["pointers"] = log[:POINTERS_SHOWN]
        self.reporter.event(
            "piceli.host.pointer",
            f"{ref}: {entry['state']}" + (f" ({reason})" if reason else ""),
            trace or secrets.token_hex(16),
            error=bool(reason) and reason not in _QUIET, **{
                "piceli.ref": ref, "piceli.tag": _tag({"ref": ref}),
                "piceli.state": entry["state"], "piceli.reason": reason,
                "piceli.commit": entry["commit"],
                "piceli.store_path": entry["store_path"],
                "piceli.published_at": entry["published_at"],
                "piceli.pointer_sha256": digest,
            },
        )  # fmt: skip

    def pointer(self, cache: Cache, key: str) -> dict[str, Any] | None:
        """The ref pointer at ``key``, signature checked (with a second key,
        both) and not a replay (``None`` when there is none)."""
        raw = cache.get(key)
        if raw is None:
            return None
        try:
            body = json.loads(raw)
        except (ValueError, RecursionError):
            body = None
        ref = key[len(f"piceli/{self.build}/") : -len(".json")]
        self.looked = (ref, "sha256:" + hashlib.sha256(raw).hexdigest(), body)
        try:
            return self._trusted(cache, key, body)
        except Failure as failed:
            if _refusal(failed.code):
                self._saw(failed.code)
            raise

    def _trusted(self, cache: Cache, key: str, body: Any) -> dict[str, Any]:
        if not isinstance(body, dict) or not _v.verify_pointer(body, self.public):
            raise Failure("host-signature-invalid", "the ref pointer's signature")
        expected = key[len(f"piceli/{self.build}/") : -len(".json")]
        if (
            body.get("name") != self.build
            or body.get("ref") != expected
            or not isinstance(body.get("store_path"), str)
            or not _STORE_PATH.fullmatch(str(body["store_path"]))
            or not isinstance(body.get("published_at"), str)
        ):
            raise Failure("host-manifest-mismatch", "the pointer names another build")
        if self.second_key is not None:
            self._second_signature(cache, body)
        seen = self.state.setdefault("seen", {})
        last = seen.get(body["ref"])
        if isinstance(last, str) and str(body["published_at"]) < last:
            raise Failure("host-pointer-replayed", "an older pointer than one seen")
        seen[body["ref"]] = max(str(body["published_at"]), last or "")
        return body

    def _second_signature(self, cache: Cache, pointer: Mapping[str, Any]) -> None:
        """Check the owner's signature of ``pointer`` for this host (0.131.0)
        and keep the closure it covers."""
        self.second = None
        host = str(self.config["host"])
        raw = cache.get(_v.second_signature_key(self.build, host, str(pointer["ref"])))
        if raw is None:
            raise Failure(
                "host-second-signature-missing", "the owner did not sign the release"
            )
        try:
            found = json.loads(raw)
        except (ValueError, RecursionError):
            found = None
        closure = _v.verify_second_signature(
            found, host, pointer, str(self.second_key)
        )  # fmt: skip
        if closure is None:
            raise Failure(
                "host-second-signature-invalid",
                "the second signature is not the owner's of this pointer",
            )
        self.second = (_v.canonical(pointer), closure)

    def _signed_closure(self, pointer: Mapping[str, Any]) -> dict[str, Any]:
        """The closure the second key signed with exactly ``pointer``."""
        if self.second is None or self.second[0] != _v.canonical(pointer):
            raise Failure(
                "host-second-signature-missing", "the owner did not sign the release"
            )
        return self.second[1]

    # ---------------------------------------------------------- verify

    def verify(self, cache: Cache, pointer: Mapping[str, Any]) -> dict[str, Any]:
        """The manifest, once it and the narinfo check out; nothing is realised."""
        raw = cache.get(str(pointer.get("manifest")))
        if raw is None:
            raise Failure("host-cache-unreachable", "the manifest is missing")
        try:
            manifest = json.loads(raw)
        except ValueError:
            manifest = None
        if not isinstance(manifest, dict):
            raise Failure("host-manifest-mismatch", "the manifest is not JSON")
        if _v.manifest_digest(manifest) != pointer.get("manifest_sha256"):
            raise Failure("host-manifest-mismatch", "the manifest's sha256")
        if not _v.verify_manifest(manifest, self.public):
            raise Failure("host-signature-invalid", "the manifest's signature")
        for field in ("name", "commit", "store_path"):
            if manifest.get(field) != pointer.get(field):
                raise Failure("host-manifest-mismatch", f"the manifest's {field}")
        attribute = self.config.get("attribute")
        if attribute and manifest.get("attribute") != attribute:
            raise Failure("host-manifest-mismatch", "a build of another attribute")
        gate = self.config.get("gate")
        if gate:  # 0.25.0: the publish passed the promotion gate
            pinned = manifest.get("pinned")
            if not (
                isinstance(pinned, dict)
                and pinned.get("input") == gate.get("input")
                and pinned.get("environment") == gate.get("environment")
                and re.fullmatch(r"[0-9a-f]{40}", str(pinned.get("commit")))
                and pinned.get("verified_run")
            ):
                raise Failure(
                    "host-promotion-missing", "a build without its verified pin"
                )
        system = self.config.get("system")
        if system and manifest.get("system") != system:
            raise Failure("host-system-mismatch", "a build for another system")
        store_path = str(manifest["store_path"])
        digest = _STORE_PATH.fullmatch(store_path)
        assert digest is not None
        narinfo = cache.get(f"{digest.group(1)}.narinfo")
        if narinfo is None:
            raise Failure("host-cache-unreachable", "the narinfo is missing")
        text = narinfo.decode("utf-8", "replace")
        if not _v.verify_narinfo(text, self.public):
            raise Failure("host-signature-invalid", "the narinfo's signature")
        fields = _v.narinfo_fields(text)
        if fields.get("StorePath") != store_path or fields.get(
            "NarHash"
        ) != manifest.get("nar_hash"):
            raise Failure("host-narinfo-mismatch", "the narinfo is another path's")
        return manifest

    # ---------------------------------------------------------- realise, switch

    def realise_argv(self, store_path: str) -> list[str]:
        """``nix copy`` from the cache only: no builder, no local build, only
        the cache's key trusted, signatures required."""
        cache = self.config["cache"]
        return [
            self.tools["nix"], *FEATURES, "copy",
            "--from", str(cache["store_url"]),
            "--option", "builders", "",
            "--option", "max-jobs", "0",
            "--option", "substituters", "",
            "--option", "trusted-public-keys", self.public,
            "--option", "require-sigs", "true",
            store_path,
        ]  # fmt: skip

    def realise(self, manifest: Mapping[str, Any]) -> None:
        store_path = str(manifest["store_path"])
        if self._run(self.realise_argv(store_path), REALISE_SECONDS, self.env) != 0:
            raise Failure("host-realise-failed", "nix copy from the cache failed")
        code, text = self._output(
            [self.tools["nix"], *FEATURES, "path-info", "--json", store_path], 600
        )
        info: Any = None
        try:
            info = json.loads(text) if code == 0 else None
        except ValueError:
            info = None
        entry: Any = None
        if isinstance(info, dict):
            # Keyed by the path, by its base name (newer formats), or one entry.
            entry = info.get(store_path, info.get(os.path.basename(store_path)))
            if entry is None and len(info) == 1:
                entry = next(iter(info.values()))
        elif isinstance(info, list):
            entry = next((e for e in info if isinstance(e, dict)), None)
        if not isinstance(entry, dict) or _v.nar_hash(
            str(entry.get("narHash"))
        ) != manifest.get("nar_hash"):
            raise Failure("host-narinfo-mismatch", "the realised path's NarHash")

    def check_closure(self, pointer: Mapping[str, Any]) -> None:
        """With a second key (0.131.0): every path of the realised closure
        has the contents the owner signed. The cache's key signs each path
        on its own, so whoever holds it could swap a dependency of a release
        the owner did sign; the top path's hash would not show it."""
        signed = self._signed_closure(pointer)
        store_path = str(pointer["store_path"])
        code, text = self._output(
            [self.tools["nix"], *FEATURES, "path-info", "--json", "--recursive",
             store_path], 600,
        )  # fmt: skip
        entries = _path_entries(text) if code == 0 else {}
        if store_path not in entries:
            raise Failure("host-realise-failed", "the closure could not be read")
        paths = {
            path: _v.nar_hash(str(entry.get("narHash")))
            for path, entry in entries.items()
        }
        if (
            len(paths) != signed["paths"]
            or _v.closure_digest(paths) != (signed["sha256"])
        ):
            own = sorted(p for p, entry in entries.items() if entry.get("ultimate"))
            raise Failure(
                "host-closure-mismatch",
                "the closure is not the one the owner signed"
                + (f"; built on this host: {', '.join(own[:5])}" if own else ""),
            )

    def _configure(self, store_path: str, verb: str) -> None:
        argv = [f"{store_path}/bin/switch-to-configuration", verb]
        if self._run(argv, SWITCH_SECONDS) != 0:  # a hang is 124: failed
            raise Failure(
                "host-switch-failed", self._said(f"switch-to-configuration {verb}")
            )

    def activate(self, store_path: str) -> None:
        """Run ``store_path`` now (``switch-to-configuration test``): the
        profile and the boot entry stay, so a reboot comes up on the system
        the host booted before (0.26.2). In service mode: set the profile to
        it and restart only the declared units."""
        if self.services:
            self._set_profile(store_path)
            units = [str(unit) for unit in self.services["units"]]
            argv = [self.tools["systemctl"], "restart", *units]
            if self._run(argv, SWITCH_SECONDS) != 0:
                raise Failure(
                    "host-switch-failed", self._said(f"restart of {' '.join(units)}")
                )
            return
        self._configure(store_path, "test")

    def _set_profile(self, store_path: str) -> None:
        argv = [self.tools["nix_env"], "-p", self.profile, "--set", store_path]
        if self._run(argv, 600) != 0:
            raise Failure("host-switch-failed", "nix-env --set failed")

    def make_default(self, store_path: str) -> None:
        """Make ``store_path`` the system profile and the boot default
        (``nix-env --set``, ``switch-to-configuration boot``): only after its
        checks passed (0.26.2). In service mode the profile moved when it was
        activated, and there is no boot entry: nothing to do."""
        if self.services:
            return
        self._set_profile(store_path)
        self._configure(store_path, "boot")

    # ---------------------------------------------------------- checks

    def _check_once(self, check: Mapping[str, Any], left: float) -> bool:
        kind, target = check["kind"], list(check["target"])
        if kind == "unit":
            argv = [self.tools["systemctl"], "is-active", "--quiet", target[0]]
            return self._run(argv, max(1.0, min(left, 30))) == 0
        if kind == "http":
            try:
                with self.opener(
                    urllib.request.Request(target[0]), timeout=max(1.0, min(left, 10))
                ) as response:
                    return 200 <= int(getattr(response, "status", 200)) < 300
            except Exception:
                return False
        return self._run(target, max(1.0, left)) == 0

    def checks(self) -> list[dict[str, Any]]:
        results = []
        for check in self.config.get("checks") or ():
            start = self.monotonic()
            deadline = start + float(check["timeout"])
            stable = float(check.get("stable") or 0)
            tries, passed, since = 0, False, None
            while True:
                tries += 1
                ok = self._check_once(check, deadline - self.monotonic())
                now = self.monotonic()
                since = (now if since is None else since) if ok else None
                passed = since is not None and now - since >= stable
                if passed or now >= deadline:
                    break
                self.sleep(self.check_interval)
            results.append(
                {
                    "name": check["name"],
                    "kind": check["kind"],
                    "state": "passed" if passed else "failed",
                    "tries": tries,
                    "seconds": round(self.monotonic() - start, 3),
                }
            )
            if not passed:
                break  # the rest would run against a system being rolled back
        return results

    # ---------------------------------------------------------- one poll

    def _stage(
        self, attempt: dict[str, Any], name: str, step: Callable[[], Any]
    ) -> Any:
        started = self.monotonic()
        record: dict[str, Any] = {
            "name": name, "state": "running", "started_at": now_text(self.clock()),
        }  # fmt: skip
        attempt["stages"].append(record)
        self.status["in_progress"] = attempt
        self._save()
        try:
            value = step()
        except Failure as failed:
            record.update(state="failed", reason=failed.code)
            if failed.detail:  # 0.58.0: what failed, with its output's end
                record["detail"] = failed.detail
            raise
        finally:
            record["seconds"] = round(self.monotonic() - started, 3)
            self.reporter.event(
                "piceli.host.stage", f"{name}: {record['state']}", attempt["trace_id"],
                error=record["state"] == "failed", **{
                    "piceli.stage": name, "piceli.state": record["state"],
                    "piceli.seconds": record["seconds"],
                    "piceli.commit": attempt.get("commit"),
                    "piceli.reason": record.get("reason"),
                },
            )  # fmt: skip
        record["state"] = "passed"
        return value

    def _bad(self, pointer: Mapping[str, Any]) -> bool:
        mark = (self.state.get("bad") or {}).get(str(pointer["commit"]))
        return isinstance(mark, dict) and str(pointer["published_at"]) <= str(
            mark.get("published_at") or ""
        )

    def _load(self) -> tuple[str | None, dict[str, Any]]:
        """Read the state and status; ``(running system, current entry)``."""
        os.makedirs(self.dir, mode=0o755, exist_ok=True)
        self.state = _read_json(os.path.join(self.dir, STATE_FILE))
        self.status = _read_json(os.path.join(self.dir, STATUS_FILE))
        self.status.update(
            schema=STATUS_SCHEMA, host=self.config["host"], build=self.build,
            follow=self.config["follow"],
        )  # fmt: skip
        self.status.setdefault("history", [])
        self.status.pop("in_progress", None)
        self.status.pop("pending", None)
        # 0.45.0: what was recorded under another scope (the system before a
        # move to service mode, or another profile) is not this one's: its
        # current, previous, hold, pending attempt and bad builds are dropped.
        scope = self.services["profile"] if self.services else "system"
        if self.state.get("scope", "system") != scope:
            for key in ("current", "previous", "hold", "pending", "bad"):
                self.state.pop(key, None)
            self.status.pop("previous", None)
            self.status.pop("hold", None)
            self.status.pop("current", None)
        self.state["scope"] = scope
        pending = self.state.get("pending")
        if isinstance(pending, dict):
            self._recover(pending)
        running = self.running()
        current = self.state.get("current") or {}
        if current.get("store_path") != running:
            # Switched outside the agent: the first boot, a nixos-rebuild.
            current = {"store_path": running, "commit": None, "since": now_text()}
            self.state["current"] = current
        self.status.setdefault("current", current)
        return running, current

    def _finish(self) -> None:
        self.reporter.flush()  # 0.51.0: every run retries what waits
        for key in ("current", "previous", "hold"):
            self.status[key] = self.state.get(key)
        self.status.pop("in_progress", None)
        if isinstance(self.reporter, Reporters):
            self._save()  # the outcome first: a slow endpoint delays nobody
            self.reporter.wait()
        self._save()
        self.reporter.save()

    def run_once(self) -> dict[str, Any]:
        """One poll; the poll's summary (also in the status file)."""
        running, current = self._load()
        poll: dict[str, Any] = {"at": now_text(self.clock()), "state": "idle"}
        hold = self.state.get("hold")
        if isinstance(hold, dict):
            # Pinned or rolled back: no newer build until ``piceli host unpin``.
            poll.update(state="held", reason="host-pinned", hold=hold.get("kind"))
            self.status["poll"] = poll
            self._finish()
            return poll
        try:
            cache = self._cache()
            started = self.monotonic()
            pointer, why = self.resolve(cache)
            resolved = round(self.monotonic() - started, 3)
            if pointer is not None:  # ``piceli host wait`` judges the newest seen
                poll.update(commit=pointer["commit"], tag=_tag(pointer),
                            published_at=pointer["published_at"])  # fmt: skip
            if pointer is None:
                poll["reason"] = why
            elif pointer["store_path"] == running:
                current.update(
                    {k: pointer.get(k) for k in ("commit", "ref", "published_at")},
                    tag=_tag(pointer), store_path=running,
                )  # fmt: skip
                poll["state"] = "current"
                self._saw()
                self._accepted(pointer)
            elif self._bad(pointer):
                self._saw("host-build-bad")
                poll.update(state="skipped", reason="host-build-bad",
                            commit=pointer["commit"])  # fmt: skip
            else:
                attempt = self.deploy(cache, pointer, current, resolved)
                poll.update(state=attempt["state"], reason=attempt.get("reason"),
                            commit=attempt["commit"])  # fmt: skip
        except Failure as failed:
            poll.update(state="rejected" if _refusal(failed.code) else "error",
                        reason=failed.code)  # fmt: skip
            if failed.code in _SECOND and self.looked is not None:
                # The cache's key did sign it: name what waits for the owner.
                body = self.looked[2]
                poll.update(commit=body.get("commit"), tag=_tag(body),
                            published_at=body["published_at"])  # fmt: skip
            elif _refusal(failed.code):
                self.reporter.event(
                    "piceli.host.rejected", failed.detail or failed.code,
                    secrets.token_hex(16), error=True, **{"piceli.reason": failed.code},
                )  # fmt: skip
        self.status["poll"] = poll
        self._finish()
        return poll

    # ---------------------------------------------------------- pin, unpin, rollback

    def control(self, action: str, tag: str | None = None) -> dict[str, Any]:
        """``pin TAG``, ``unpin`` or ``rollback``: what ``piceli host`` runs
        over SSH. ``state`` is ``pinned``, ``unpinned`` or ``rolled-back``;
        ``failed`` (the host is back on the system it ran) or ``rejected``
        (nothing changed), with a ``reason``."""
        running, current = self._load()
        trace = secrets.token_hex(16)
        asked: dict[str, Any] = {"piceli.action": action, "piceli.tag": tag}
        self.reporter.event(
            f"piceli.host.{action}", f"{action} {tag or ''}".strip(), trace, **asked
        )
        result: dict[str, Any] = {"action": action, "state": "rejected",
                                  "reason": None, "attempt": None}  # fmt: skip
        try:
            if action == "unpin":
                result.update(state="unpinned", was=self.state.pop("hold", None))
                # The next poll follows the declared ref now, not in poll_seconds.
                self._run([self.tools["systemctl"], "start", "--no-block",
                           "piceli-host-agent.service"], 30)  # fmt: skip
            elif action == "pin":
                result.update(self._pin(str(tag or ""), current, running, trace))
            elif action == "rollback":
                result.update(self._back(current, running, trace))
            else:
                raise Failure("host-control-unsupported", f"unknown action {action}")
        except Failure as failed:
            result.update(state="rejected", reason=failed.code)
        self.reporter.event(
            f"piceli.host.{action}", f"{action}: {result['state']}", trace,
            error=result["state"] in ("failed", "rejected"),
            **{"piceli.action": action, "piceli.state": result["state"],
               "piceli.reason": result["reason"], "piceli.tag": tag},
        )  # fmt: skip
        self._finish()
        return {**result, **{k: self.state.get(k) for k in ("hold", "current")}}

    def _hold(self, kind: str, entry: Mapping[str, Any]) -> None:
        self.state["hold"] = {
            "kind": kind, "at": now_text(self.clock()),
            **{k: entry.get(k) for k in ("tag", "commit", "ref", "store_path",
                                         "published_at")},
        }  # fmt: skip

    def _outcome(self, attempt: Mapping[str, Any], done: str) -> dict[str, Any]:
        if attempt["state"] == "deployed":
            return {"state": done, "attempt": attempt}
        state = "rejected" if attempt["state"] == "rejected" else "failed"
        return {"state": state, "reason": attempt.get("reason"), "attempt": attempt}

    def _pin(
        self, tag: str, current: dict[str, Any], running: str | None, trace: str
    ) -> dict[str, Any]:
        """Deploy the build of ``tag`` (an older one too) and hold it."""
        if not _TAG.fullmatch(tag) or ".." in tag:
            raise Failure("host-pin-not-found", "a pin names a tag")
        cache = self._cache()
        started = self.monotonic()
        pointer = self.pointer(cache, f"piceli/{self.build}/refs/tags/{tag}.json")
        if pointer is None:
            raise Failure("host-pin-not-found", f"no published build of {tag}")
        if pointer["store_path"] == running:
            current.update(
                {k: pointer.get(k) for k in ("commit", "ref", "published_at")},
                tag=tag, store_path=running,
            )  # fmt: skip
            self._saw(trace=trace)
            self._hold("pin", current)
            return {"state": "pinned"}
        attempt = self.deploy(
            cache, pointer, current, round(self.monotonic() - started, 3),
            trigger="pin", trace=trace,
        )  # fmt: skip
        if attempt["state"] == "deployed":
            self._hold("pin", self.state["current"])
        return self._outcome(attempt, "pinned")

    def _back(
        self, current: dict[str, Any], running: str | None, trace: str
    ) -> dict[str, Any]:
        """Switch to the previous system (in the store) and hold it."""
        previous = self.state.get("previous") or {}
        path = str(previous.get("store_path") or "")
        if not _STORE_PATH.fullmatch(path) or path == running:
            raise Failure("host-rollback-unavailable", "no previous system recorded")
        code, _ = self._output(
            [self.tools["nix"], *FEATURES, "path-info", "--json", path], 600
        )
        if code != 0:
            raise Failure("host-rollback-unavailable", "the previous system is gone")
        attempt = self.deploy(None, previous, current, trigger="rollback", trace=trace)
        if attempt["state"] == "deployed":
            self._hold("rollback", self.state["current"])
        return self._outcome(attempt, "rolled-back")

    def deploy(
        self,
        cache: Cache | None,
        pointer: Mapping[str, Any],
        current: Mapping[str, Any],
        resolved: float = 0.0,
        *,
        trigger: str = "poll",
        trace: str | None = None,
    ) -> dict[str, Any]:
        """Verify, realise, switch, check; switch back on a failure.

        ``trigger`` is ``poll``, ``pin`` or ``rollback``; a rollback goes to
        a system already in the store, verified when it was deployed: it
        only switches and checks, and never marks a build bad. 0.52.0: a
        poll joins the trace of the verified pointer's valid ``traceparent``
        (its records carry the parent span id); else a new trace id."""
        local = trigger == "rollback"
        parent = (
            None if trace or local else _v.traceparent_ids(pointer.get("traceparent"))
        )
        attempt: dict[str, Any] = {
            "id": secrets.token_hex(8),
            "trace_id": trace or (parent[0] if parent else secrets.token_hex(16)),
            "trigger": trigger,
            "commit": pointer.get("commit"),
            "tag": _tag(pointer),
            "ref": pointer.get("ref"),
            "store_path": pointer["store_path"],
            "published_at": pointer.get("published_at"),
            "from": current.get("store_path"),
            "started_at": now_text(self.clock()),
            "state": "running",
            "stages": []
            if local
            else [
                {
                    "name": "resolve",
                    "state": "passed",
                    "seconds": resolved,
                    "started_at": now_text(self.clock()),
                }
            ],
            "checks": [],
            "rollback": None,
            "prune": None,
            # 0.25.0: the promotion gate's pin of the build (a rollback's: the
            # one recorded when it was deployed; else the verified manifest's).
            "pinned": _pinned(pointer.get("pinned")) if local else None,
        }
        if parent:
            attempt["parent_span_id"] = self.reporter.spans[parent[0]] = parent[1]
        started = self.monotonic()
        trace = attempt["trace_id"]
        self.reporter.event(
            "piceli.host.deploy.start", f"deploy {str(pointer.get('commit'))[:12]}",
            trace, **{"piceli.commit": pointer.get("commit"),
                      "piceli.ref": pointer.get("ref"), "piceli.trigger": trigger,
                      "piceli.store_path": pointer["store_path"]},
        )  # fmt: skip
        switched = booting = False
        try:
            if not local:
                assert cache is not None
                if self.second_key is not None:
                    self._signed_closure(pointer)
                manifest = self._stage(
                    attempt, "verify", lambda: self.verify(cache, pointer)
                )
                attempt["pinned"] = _pinned(manifest.get("pinned"))
                self._saw(trace=trace)
                if trigger == "poll":
                    self._accepted(pointer)

                def fetch() -> None:
                    self.realise(manifest)
                    if self.second_key is not None:
                        self.check_closure(pointer)

                self._stage(attempt, "realise", fetch)
            # 0.26.2: the pending attempt is on disk before the activation:
            # if this process dies (its own switch, a hang, a reboot), the
            # next run rolls it back before anything else.
            attempt["phase"] = "activate"
            self.state["pending"] = self.status["pending"] = attempt
            self.reporter.save()  # 0.131.0: what waits outlives that too
            switched = True
            self._stage(
                attempt, "activate", lambda: self.activate(str(pointer["store_path"]))
            )

            def run_checks() -> None:
                attempt["checks"] = self.checks()
                for result in attempt["checks"]:
                    self.reporter.event(
                        "piceli.host.check", f"{result['name']}: {result['state']}",
                        trace, error=result["state"] != "passed", **{
                            "piceli.check": result["name"],
                            "piceli.state": result["state"],
                            "piceli.seconds": result["seconds"],
                        },
                    )  # fmt: skip
                if any(r["state"] != "passed" for r in attempt["checks"]):
                    raise Failure("host-check-failed", "a check did not pass")

            self._stage(attempt, "checks", run_checks)
            self.reporter.retry()  # 0.51.0: the release may restart the collector
            booting = True
            attempt["phase"] = "boot"
            self._stage(
                attempt, "boot", lambda: self.make_default(str(pointer["store_path"]))
            )
        except Failure as failed:
            attempt.update(state="failed", reason=failed.code)
            if _refusal(failed.code):
                attempt["state"] = "rejected"
            if not local and (
                _refusal(failed.code) or failed.code == "host-promotion-missing"
            ):
                self._saw(failed.code, trace)
            if switched and current.get("store_path"):
                attempt["rollback"] = self._rollback(
                    attempt, str(current["store_path"]), profile=booting
                )
                attempt["state"] = "rolled-back"
            if not local and (
                _refusal(failed.code)
                or failed.code in ("host-switch-failed", "host-check-failed")
            ):
                self.state.setdefault("bad", {})[str(pointer["commit"])] = {
                    "published_at": pointer["published_at"], "reason": failed.code,
                }  # fmt: skip
        else:
            attempt["state"] = "deployed"
            self.state["previous"] = dict(current)
            self.state["current"] = {
                "store_path": pointer["store_path"], "commit": pointer.get("commit"),
                "tag": attempt["tag"], "ref": pointer.get("ref"),
                "published_at": pointer.get("published_at"),
                "since": now_text(self.clock()), "pinned": attempt["pinned"],
                # 0.38.0: the release marker's id, the next one's previous.
                "deployment_id": f"{self.config['host']}/{attempt['id']}",
            }  # fmt: skip
        attempt.pop("phase", None)
        self.state.pop("pending", None)
        self.status.pop("pending", None)
        attempt["ended_at"] = now_text(self.clock())
        attempt["seconds"] = round(self.monotonic() - started, 3)
        self.reporter.event(
            "piceli.host.deploy.result", f"{attempt['state']}", trace,
            error=attempt["state"] != "deployed", **{
                "piceli.commit": pointer.get("commit"), "piceli.state": attempt["state"],
                "piceli.trigger": trigger,
                "piceli.reason": attempt.get("reason"),
                "piceli.seconds": attempt["seconds"],
            },
        )  # fmt: skip
        self._marker(attempt, current)
        if attempt["state"] == "deployed":
            attempt["prune"] = self.status["prune"] = self.prune(trace)
        self._record(attempt)
        return attempt

    def _marker(self, attempt: Mapping[str, Any], before: Mapping[str, Any]) -> None:
        """The release marker of a finished attempt (0.38.0): ``succeeded``
        when it runs, ``rolled_back`` when a rollback ended it (a failed
        switch or check, an interrupted run, or ``piceli host rollback``).
        An attempt refused or failed before its switch released nothing."""
        state = attempt.get("state")
        if state == "deployed":
            status = (
                "rolled_back" if attempt.get("trigger") == "rollback" else "succeeded"
            )
        elif state == "rolled-back":
            status = "rolled_back"
        else:
            return
        host = str(self.config["host"])
        previous = {
            "id": before.get("deployment_id"),
            "version": before.get("tag") or before.get("commit"),
            "revision": before.get("commit"),
            "finished_at": before.get("since"),
        }
        attributes = release_marker(
            environment=host,
            deployment_id=f"{host}/{attempt.get('id')}",
            status=status,
            version=attempt.get("tag") or attempt.get("commit"),
            revision=attempt.get("commit"),
            started_at=attempt.get("started_at"),
            finished_at=attempt.get("ended_at"),
            components=[self.build],
            previous=previous if any(previous.values()) else None,
        )
        self.reporter.marker(
            f"release {attributes.get('service.version', '?')}: {status}",
            str(attempt.get("trace_id")),
            status != "succeeded",
            {
                "piceli.trigger": attempt.get("trigger"),
                "host.name": host,
                "piceli.state": state,
                "piceli.reason": attempt.get("reason"),
                **attributes,
            },
        )

    # ---------------------------------------------------------- prune

    def generations(self) -> tuple[dict[int, str], int | None]:
        """The system profile's generations (number -> store path) and the
        current one (``None`` when the profile is not a generation link)."""
        folder, base = os.path.split(self.profile)
        link = re.compile(re.escape(base) + r"-([0-9]+)-link")
        found: dict[int, str] = {}
        try:
            names = os.listdir(folder or ".")
        except OSError:
            return {}, None
        for name in names:
            match = link.fullmatch(name)
            if match is None:
                continue
            try:
                found[int(match.group(1))] = os.readlink(os.path.join(folder, name))
            except OSError:
                continue
        try:
            match = link.fullmatch(os.path.basename(os.readlink(self.profile)))
        except OSError:
            match = None
        current = int(match.group(1)) if match else None
        return found, current if current in found else None

    def _plan_prune(
        self, keep: int
    ) -> tuple[list[int], list[int], list[int], int | None, str | None]:
        """``(delete, kept, protected, current, argument)``: what ``nix-env
        --delete-generations +KEEP`` would delete, minus the newest
        generation of each protected system (current, previous, held) it
        would take; ``argument`` is ``+KEEP`` when nothing had to be
        spared, else ``None`` (the numbers are named)."""
        found, current = self.generations()
        if current is None:
            return [], sorted(found), [], None, None
        ordered = sorted(found, reverse=True)
        # Nix keeps the generations newer than the current one, the
        # current one and KEEP - 1 older ones.
        newest = set(ordered[: ordered.index(current) + keep])
        systems = {
            str(entry.get("store_path"))
            for entry in (self.state.get(k) for k in ("current", "previous", "hold"))
            if isinstance(entry, dict) and entry.get("store_path")
        }
        covered = {found[n] for n in newest}
        protected = sorted(
            max(n for n in ordered if found[n] == path)
            for path in systems - covered
            if path in found.values()
        )
        kept = newest | set(protected)
        delete = sorted(n for n in ordered if n not in kept)
        return (
            delete,
            sorted(kept),
            protected,
            current,
            (None if protected else f"+{keep}"),
        )

    def prune(self, trace: str) -> dict[str, Any]:
        """Delete the generations beyond ``generations`` and collect the
        store; a failure is in the record (``host-prune-failed``), never
        raised."""
        started = self.monotonic()
        keep = max(2, int(self.config.get("generations") or GENERATIONS))
        delete, kept, protected, current, argument = self._plan_prune(keep)
        record: dict[str, Any] = {
            "state": "done", "reason": None, "keep": keep, "current": current,
            "deleted": [], "kept": kept, "protected": protected, "gc": None,
        }  # fmt: skip
        if current is None:
            record.update(state="skipped", reason="host-prune-failed", kept=[])
        elif delete:
            spec = [argument] if argument else [str(n) for n in delete]
            argv = [self.tools["nix_env"], "-p", self.profile,
                    "--delete-generations", *spec]  # fmt: skip
            if self._run(argv, DELETE_SECONDS) == 0:
                record["deleted"] = delete
            else:
                record.update(state="failed", reason="host-prune-failed")
                record["kept"] = sorted(set(kept) | set(delete))
        gc_started = self.monotonic()
        code, text = self._output(
            [self.tools["nix_store"], "--gc"], GC_SECONDS, stderr=True
        )
        freed = _FREED.search(text) if code == 0 else None
        record["gc"] = {
            "state": "done" if code == 0 else "failed",
            "reason": None if code == 0 else "host-prune-failed",
            "paths": int(freed.group(1)) if freed else None,
            "freed": freed.group(2) if freed else None,
            "seconds": round(self.monotonic() - gc_started, 3),
        }
        if code != 0:
            record.update(state="failed", reason="host-prune-failed")
        record["seconds"] = round(self.monotonic() - started, 3)
        self.reporter.event(
            "piceli.host.prune",
            f"prune {record['state']}: {_count(len(record['deleted']), 'generation')} deleted",
            trace, error=record["state"] == "failed", **{
                "piceli.state": record["state"], "piceli.reason": record["reason"],
                "piceli.keep": keep, "piceli.deleted": len(record["deleted"]),
                "piceli.generations_deleted": ",".join(map(str, record["deleted"])),
                "piceli.gc": record["gc"]["state"],
                "piceli.gc_paths": record["gc"]["paths"],
                "piceli.gc_freed": record["gc"]["freed"],
                "piceli.seconds": record["seconds"],
            },
        )  # fmt: skip
        return record

    def _record(self, attempt: dict[str, Any]) -> None:
        self.status["previous"] = self.state.get("previous")
        self.status["last_attempt"] = attempt
        history = [attempt, *self.status.get("history", [])]
        self.status["history"] = history[: int(self.config.get("history") or 20)]

    def _recover(self, pending: dict[str, Any]) -> None:
        """Roll back an attempt a previous run left pending (0.26.2).

        The run died between the activation and the boot step: its own
        switch stopped it, it hung, or the host rebooted. While the new
        system still runs, activate the previous one again (and its boot
        entry, when the boot step had started); after a reboot it already
        runs. The build is marked bad (``host-deploy-interrupted``)."""
        attempt = dict(pending)
        phase = attempt.pop("phase", None)
        back, new = str(attempt.get("from") or ""), str(attempt.get("store_path"))
        if self.running() == new and _STORE_PATH.fullmatch(back):
            record = self._rollback(attempt, back, profile=phase == "boot")
        else:
            record = {"to": back or None, "state": "not-needed", "seconds": 0.0,
                      "reason": None}  # fmt: skip
        for stage in attempt.get("stages") or ():
            if isinstance(stage, dict) and stage.get("state") == "running":
                stage["state"] = "interrupted"
        attempt.update(
            state="rolled-back", reason="host-deploy-interrupted", rollback=record,
            ended_at=now_text(self.clock()),
        )  # fmt: skip
        if attempt.get("trigger") != "rollback" and attempt.get("commit"):
            self.state.setdefault("bad", {})[str(attempt["commit"])] = {
                "published_at": attempt.get("published_at"),
                "reason": "host-deploy-interrupted",
            }  # fmt: skip
        parent = attempt.get("parent_span_id")
        if isinstance(parent, str):  # 0.52.0: still under the release's span
            self.reporter.spans[str(attempt.get("trace_id"))] = parent
        self.reporter.event(
            "piceli.host.deploy.result", "interrupted", str(attempt.get("trace_id")),
            error=True, **{"piceli.commit": attempt.get("commit"),
                           "piceli.state": "rolled-back",
                           "piceli.reason": "host-deploy-interrupted",
                           "piceli.rollback": record["state"]},
        )  # fmt: skip
        self.state.pop("pending", None)
        current = self.state.get("current") or {}
        self._marker(attempt, current)
        self._record(attempt)
        self._save()

    def _rollback(
        self, attempt: dict[str, Any], previous: str, *, profile: bool = False
    ) -> dict[str, Any]:
        """Activate ``previous`` again (``test``); with ``profile`` (the
        boot step had started), make it the profile and boot default too."""
        started = self.monotonic()
        try:
            self.activate(previous)
            if profile:
                self.make_default(previous)
            state = "done"
        except Failure:
            state = "failed"
        record = {
            "to": previous,
            "state": state,
            "seconds": round(self.monotonic() - started, 3),
            "reason": None if state == "done" else "host-rollback-failed",
        }
        self.reporter.event(
            "piceli.host.rollback", f"rollback {state}", attempt["trace_id"],
            error=True, **{"piceli.store_path": previous, "piceli.state": state},
        )  # fmt: skip
        return record


def _tag(pointer: Mapping[str, Any]) -> str | None:
    ref = str(pointer.get("ref") or "")
    return ref[len("refs/tags/") :] if ref.startswith("refs/tags/") else None


def _path_entries(text: str) -> dict[str, dict[str, Any]]:
    """``nix path-info --json --recursive`` as store path -> its entry, in
    any of Nix's formats (keyed by path or base name, under ``info``, or a
    list); empty when an entry is not one."""
    try:
        value = json.loads(text)
    except ValueError:
        return {}
    if isinstance(value, dict) and isinstance(value.get("info"), dict):
        value = value["info"]
    if isinstance(value, list):
        value = {e.get("path"): e for e in value if isinstance(e, dict)}
    if not isinstance(value, dict):
        return {}
    found = {}
    for key, entry in value.items():
        path = str(key) if "/" in str(key) else f"/nix/store/{key}"
        if not _STORE_PATH.fullmatch(path) or not isinstance(entry, dict):
            return {}
        found[path] = entry
    return found


#: What a missing or wrong second signature is refused with (0.131.0).
_SECOND = ("host-second-signature-missing", "host-second-signature-invalid")


def _refusal(code: str) -> bool:
    return code in (
        *_SECOND,
        "host-closure-mismatch",
        "host-signature-invalid",
        "host-pointer-replayed",
        "host-manifest-mismatch",
        "host-narinfo-mismatch",
        "host-system-mismatch",
    )


# ------------------------------------------------------------------ rewrap

#: sops-nix's ``sops.age.keyFile`` default (``NixHost(age_key_file=)``); the
#: configuration's ``age_key_file`` overrides it.
AGE_KEY_FILE = "/var/lib/sops-nix/key.txt"
#: The most a rewrap request may hold.
REWRAP_LIMIT = 1 << 20
_AGE_VERSION = b"age-encryption.org/v1"
_AGE_LABEL = b"age-encryption.org/v1/X25519"
_AGE_BEGIN = "-----BEGIN AGE ENCRYPTED FILE-----"
_AGE_END = "-----END AGE ENCRYPTED FILE-----"
_AGE_CHUNK = 64 * 1024
_AGE_B64 = re.compile(rb"[A-Za-z0-9+/]*")
_BECH32 = "qpzry9x8gf2tvdw0s3jn54khce6mua7l"
_P25519 = 2**255 - 19
_M32 = 0xFFFFFFFF
#: ChaCha20's column then diagonal quarter rounds (RFC 8439, section 2.3).
_CHACHA_ROUNDS = (
    (0, 4, 8, 12), (1, 5, 9, 13), (2, 6, 10, 14), (3, 7, 11, 15),
    (0, 5, 10, 15), (1, 6, 11, 12), (2, 7, 8, 13), (3, 4, 9, 14),
)  # fmt: skip


class RewrapError(Exception):
    """A rewrap that failed: its code only, never a secret."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


def _x25519(scalar: bytes, point: bytes) -> bytes:
    """X25519 (RFC 7748, section 5). Python integers are not constant
    time: it runs once per command, on the host, with its own key."""
    k = bytearray(scalar)
    k[0] &= 248
    k[31] = (k[31] & 127) | 64
    n = int.from_bytes(k, "little")
    p = _P25519
    x1 = int.from_bytes(point, "little") & ((1 << 255) - 1)
    x2, z2, x3, z3, swap = 1, 0, x1, 1, 0
    for t in range(254, -1, -1):
        bit = (n >> t) & 1
        if swap ^ bit:
            x2, x3, z2, z3 = x3, x2, z3, z2
        swap = bit
        a, b, c, d = x2 + z2, x2 - z2, x3 + z3, x3 - z3
        aa, bb = a * a % p, b * b % p
        e = aa - bb
        da, cb = d * a % p, c * b % p
        x3, z3 = (da + cb) ** 2 % p, x1 * (da - cb) ** 2 % p
        x2, z2 = aa * bb % p, e * (aa + 121665 * e) % p
    if swap:
        x2, z2 = x3, z3
    return (x2 * pow(z2, p - 2, p) % p).to_bytes(32, "little")


def _chacha_block(key: bytes, counter: int, nonce: bytes) -> bytes:
    import struct

    state = [
        0x61707865, 0x3320646E, 0x79622D32, 0x6B206574,
        *struct.unpack("<8I", key), counter, *struct.unpack("<3I", nonce),
    ]  # fmt: skip
    w = list(state)

    def quarter(a: int, b: int, c: int, d: int) -> None:
        for x, y, z, r in ((a, b, d, 16), (c, d, b, 12), (a, b, d, 8), (c, d, b, 7)):
            w[x] = (w[x] + w[y]) & _M32
            v = w[z] ^ w[x]
            w[z] = ((v << r) | (v >> (32 - r))) & _M32

    for _ in range(10):
        for a, b, c, d in _CHACHA_ROUNDS:
            quarter(a, b, c, d)
    return struct.pack("<16I", *((w[i] + state[i]) & _M32 for i in range(16)))


def _chacha20(key: bytes, nonce: bytes, data: bytes) -> bytes:
    out = bytearray()
    for i in range(0, len(data), 64):
        piece = data[i : i + 64]
        stream = _chacha_block(key, 1 + i // 64, nonce)[: len(piece)]
        out += (
            int.from_bytes(piece, "little") ^ int.from_bytes(stream, "little")
        ).to_bytes(len(piece), "little")
    return bytes(out)


def _poly1305_tag(key: bytes, nonce: bytes, sealed: bytes) -> bytes:
    """ChaCha20-Poly1305's tag (RFC 8439) of ``sealed``, without associated data."""
    one = _chacha_block(key, 0, nonce)
    r = int.from_bytes(one[:16], "little") & 0x0FFFFFFC0FFFFFFC0FFFFFFC0FFFFFFF
    s = int.from_bytes(one[16:32], "little")
    data = (
        sealed
        + b"\0" * (-len(sealed) % 16)
        + bytes(8)
        + len(sealed).to_bytes(8, "little")
    )
    acc, p = 0, (1 << 130) - 5
    for i in range(0, len(data), 16):
        acc = (acc + int.from_bytes(data[i : i + 16] + b"\1", "little")) * r % p
    return ((acc + s) & ((1 << 128) - 1)).to_bytes(16, "little")


def _seal(key: bytes, nonce: bytes, plain: bytes) -> bytes:
    sealed = _chacha20(key, nonce, plain)
    return sealed + _poly1305_tag(key, nonce, sealed)


def _unseal(key: bytes, nonce: bytes, data: bytes) -> bytes | None:
    import hmac

    if len(data) < 16:
        return None
    sealed, tag = data[:-16], data[-16:]
    if not hmac.compare_digest(_poly1305_tag(key, nonce, sealed), tag):
        return None
    return _chacha20(key, nonce, sealed)


def _hkdf(ikm: bytes, salt: bytes, info: bytes) -> bytes:
    import hmac

    prk = hmac.new(salt or bytes(32), ikm, hashlib.sha256).digest()
    return hmac.new(prk, info + b"\1", hashlib.sha256).digest()


def _b64(raw: bytes) -> bytes:
    import base64

    return base64.b64encode(raw).rstrip(b"=")


def _unb64(text: bytes) -> bytes:
    import base64

    if not _AGE_B64.fullmatch(text) or len(text) % 4 == 1:
        raise RewrapError("host-rewrap-invalid")
    raw = base64.b64decode(text + b"=" * (-len(text) % 4))
    if _b64(raw) != text:
        raise RewrapError("host-rewrap-invalid")
    return raw


def _bech32(text: str, hrp: str) -> bytes | None:
    """The 32 bytes of a Bech32 string under ``hrp``; ``None`` otherwise."""
    lowered = text.strip().lower()
    if text.strip() not in (lowered, lowered.upper()):
        return None
    head, sep, rest = lowered.rpartition("1")
    if head != hrp or not sep or len(rest) < 6 or any(c not in _BECH32 for c in rest):
        return None
    words = [_BECH32.index(c) for c in rest]
    check = 1
    for value in (
        [ord(c) >> 5 for c in head] + [0] + [ord(c) & 31 for c in head] + words
    ):
        top = check >> 25
        check = (check & 0x1FFFFFF) << 5 ^ value
        for i, g in enumerate(
            (0x3B6A57B2, 0x26508E6D, 0x1EA119FA, 0x3D4233DD, 0x2A1462B3)
        ):
            if (top >> i) & 1:
                check ^= g
    if check != 1:
        return None
    acc = bits = 0
    out = bytearray()
    for w in words[:-6]:
        acc, bits = (acc << 5) | w, bits + 5
        if bits >= 8:
            bits -= 8
            out.append((acc >> bits) & 255)
    if bits >= 5 or acc & ((1 << bits) - 1):
        return None
    return bytes(out) if len(out) == 32 else None


def _age_open(armored: str, scalars: list[bytes]) -> bytes | None:
    """The payload of an armored age file one of ``scalars`` opens (X25519
    stanzas only; others are skipped); ``None`` when none does."""
    import base64
    import hmac

    lines = armored.strip().replace("\r\n", "\n").split("\n")
    if len(lines) < 2 or lines[0] != _AGE_BEGIN or lines[-1] != _AGE_END:
        raise RewrapError("host-rewrap-invalid")
    try:
        raw = base64.b64decode("".join(lines[1:-1]).encode("ascii"), validate=True)
    except ValueError:
        raise RewrapError("host-rewrap-invalid") from None
    end = raw.find(b"\n--- ")
    newline = raw.find(b"\n", end + 1) if end >= 0 else -1
    if not raw.startswith(_AGE_VERSION + b"\n") or newline < 0:
        raise RewrapError("host-rewrap-invalid")
    header, mac, rest = (
        raw[: end + 4],
        _unb64(raw[end + 5 : newline]),
        raw[newline + 1 :],
    )
    rows = raw[len(_AGE_VERSION) + 1 : end + 1].split(b"\n")[:-1]
    stanzas: list[tuple[list[bytes], bytes]] = []
    i = 0
    while i < len(rows):
        args, body, i = rows[i].split(b" "), b"", i + 1
        if args[0] != b"->" or len(args) < 2:
            raise RewrapError("host-rewrap-invalid")
        while True:
            if i >= len(rows):
                raise RewrapError("host-rewrap-invalid")
            body, i = body + rows[i], i + 1
            if len(rows[i - 1]) < 64:
                break
        stanzas.append((args[1:], _unb64(body)))
    file_key = None
    for scalar in scalars:
        own = _x25519(scalar, (9).to_bytes(32, "little"))
        for args, body in stanzas:
            if args[0] != b"X25519" or len(args) != 2 or len(body) != 32:
                continue
            share = _unb64(args[1])
            shared = _x25519(scalar, share) if len(share) == 32 else bytes(32)
            if shared == bytes(32):
                continue
            file_key = _unseal(_hkdf(shared, share + own, _AGE_LABEL), bytes(12), body)
            if file_key is not None:
                break
        if file_key is not None:
            break
    if file_key is None:
        return None
    expected = hmac.new(
        _hkdf(file_key, b"", b"header"), header, hashlib.sha256
    ).digest()
    if not hmac.compare_digest(expected, mac) or len(rest) <= 16:
        raise RewrapError("host-rewrap-invalid")
    key, body = _hkdf(file_key, rest[:16], b"payload"), rest[16:]
    pieces = [
        body[j : j + _AGE_CHUNK + 16] for j in range(0, len(body), _AGE_CHUNK + 16)
    ]
    out = []
    for j, piece in enumerate(pieces):
        last = j == len(pieces) - 1
        chunk = _unseal(key, j.to_bytes(11, "big") + (b"\1" if last else b"\0"), piece)
        if chunk is None or (last and not chunk and j > 0):
            raise RewrapError("host-rewrap-invalid")
        out.append(chunk)
    return b"".join(out)


def _age_seal(payload: bytes, recipient: bytes) -> str:
    """``payload`` as an armored age file to one X25519 recipient."""
    import base64
    import hmac

    file_key = secrets.token_bytes(16)
    ephemeral = secrets.token_bytes(32)
    share = _x25519(ephemeral, (9).to_bytes(32, "little"))
    shared = _x25519(ephemeral, recipient)
    wrap = _hkdf(shared, share + recipient, _AGE_LABEL)
    stanza = (
        b"-> X25519 " + _b64(share) + b"\n" + _b64(_seal(wrap, bytes(12), file_key))
    )
    header = _AGE_VERSION + b"\n" + stanza + b"\n---"
    mac = hmac.new(_hkdf(file_key, b"", b"header"), header, hashlib.sha256).digest()
    nonce = secrets.token_bytes(16)
    key = _hkdf(file_key, nonce, b"payload")
    chunks = [
        payload[j : j + _AGE_CHUNK] for j in range(0, len(payload), _AGE_CHUNK)
    ] or [b""]
    body = b"".join(
        _seal(
            key, j.to_bytes(11, "big") + (b"\1" if j == len(chunks) - 1 else b"\0"), c
        )
        for j, c in enumerate(chunks)
    )
    text = base64.b64encode(header + b" " + _b64(mac) + b"\n" + nonce + body).decode()
    rows = [text[j : j + 64] for j in range(0, len(text), 64)]
    return "\n".join([_AGE_BEGIN, *rows, _AGE_END]) + "\n"


def rewrap(request: Mapping[str, Any], key_text: str) -> dict[str, Any]:
    """``{"entries": [{"recipient", "enc"}]}``: the sops data key of the
    first stanza the host's key opens, encrypted again to each recipient.

    ``request`` is ``{"stanzas": [...], "recipients": [...]}``; ``key_text``
    is the host's age key file. Standard library only (the host has no
    ``cryptography``); the data key never leaves this process."""
    stanzas, recipients = request.get("stanzas"), request.get("recipients")
    if (
        not isinstance(stanzas, list)
        or not isinstance(recipients, list)
        or not all(isinstance(s, str) for s in stanzas)
        or not all(isinstance(r, str) for r in recipients)
    ):
        raise RewrapError("host-rewrap-invalid")
    keys = [_bech32(r, "age") for r in recipients]
    if any(
        k is None or r.strip() != r.strip().lower()
        for k, r in zip(keys, recipients, strict=True)
    ):
        raise RewrapError("host-rewrap-invalid")
    scalars = [
        s
        for line in key_text.splitlines()
        if line.strip().startswith("AGE-SECRET-KEY-1")
        and (s := _bech32(line.strip(), "age-secret-key-")) is not None
    ]
    if not scalars:
        raise RewrapError("host-age-key-missing")
    for stanza in stanzas:
        data_key = _age_open(stanza, scalars)
        if data_key is not None:
            return {
                "entries": [
                    {"recipient": r.strip(), "enc": _age_seal(data_key, k)}
                    for r, k in zip(recipients, keys, strict=True)
                    if k is not None
                ]
            }
    raise RewrapError("host-rewrap-failed")


def _rewrap_main(config: Mapping[str, Any]) -> int:  # pragma: no cover - on the host
    """``piceli-host-agent rewrap``: the request on stdin, the entries (or
    ``{"error": code}``) on stdout."""
    try:
        raw = sys.stdin.buffer.read(REWRAP_LIMIT + 1)
        if len(raw) > REWRAP_LIMIT:
            raise RewrapError("host-rewrap-invalid")
        try:
            request = json.loads(raw)
        except ValueError:
            raise RewrapError("host-rewrap-invalid") from None
        if not isinstance(request, dict):
            raise RewrapError("host-rewrap-invalid")
        try:
            with open(
                config.get("age_key_file") or AGE_KEY_FILE, encoding="utf-8"
            ) as handle:
                key_text = handle.read()
        except (OSError, UnicodeDecodeError):
            raise RewrapError("host-age-key-missing") from None
        result = rewrap(request, key_text)
    except RewrapError as error:
        print(json.dumps({"error": error.code}))
        return 1
    print(json.dumps(result))
    return 0


def main(argv: list[str] | None = None) -> int:  # pragma: no cover - on the host
    import fcntl

    parser = argparse.ArgumentParser(prog="piceli-host-agent")
    parser.add_argument("--config", required=True)
    parser.add_argument(
        "action", nargs="?", default="poll", choices=(*ACTIONS, "rewrap")
    )
    parser.add_argument("tag", nargs="?")
    args = parser.parse_args(argv)
    with open(args.config, encoding="utf-8") as handle:
        config = json.load(handle)
    if args.action == "rewrap":  # 0.109.0: no state, no lock
        return _rewrap_main(config)
    os.makedirs(config.get("state_dir") or "/var/lib/piceli-host", exist_ok=True)
    lock = os.path.join(config.get("state_dir") or "/var/lib/piceli-host", "lock")
    with open(lock, "w") as held:
        # A poll skips a busy run; a command waits for the poll in progress.
        deadline = time.monotonic() + (0 if args.action == "poll" else LOCK_WAIT)
        while True:
            try:
                fcntl.flock(held.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    busy = {"state": "busy"} if args.action == "poll" else {
                        "action": args.action, "state": "rejected",
                        "reason": "host-busy",
                    }  # fmt: skip
                    print(json.dumps(busy))
                    return 0
                time.sleep(2)
        agent = Agent(config)
        if args.action == "poll":
            result = agent.run_once()
        else:
            result = agent.control(args.action, args.tag)
    print(json.dumps(result, sort_keys=True))
    return 0


if __name__ == "__main__":  # pragma: no cover - runs on the host
    sys.exit(main())
