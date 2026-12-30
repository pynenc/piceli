"""The GitOps controller's state, its published status and its request inbox.

Three documents, none of them holding a secret:

- **state** (``<state_dir>/state.json``, private to the controller, on its
  volume): per branch the wanted and deployed commit, the step state, the
  pending plan hash, attempts and the next retry; the tags already seen.
- **status** (``piceli.gitops-status.v1``): the part of the state others
  read. In the cluster it is the ConfigMap ``piceli-gitops-status`` (key
  ``status.json``) in the controller's namespace; ``piceli gitops status``
  and ``piceli envs`` read it (:func:`read_status`).
- **history** (``piceli.gitops-history.v1``, :mod:`piceli.gitops.history`):
  each environment's recent deploy runs, bounded, for the in-cluster UI.
  In the cluster it is the ConfigMap ``piceli-gitops-history`` (key
  ``history.json``); locally ``history.json`` in the state directory.
- **requests**: what people ask the controller to do: approve a plan hash
  (``piceli gitops approve``) or promote a commit to main (``piceli
  promote``). In the cluster it is the
  ConfigMap ``piceli-gitops-requests``, one key per request; the controller
  removes a request once it handled it.

Locally (``piceli gitops run --once --state-dir DIR`` without a namespace)
both live as files in the state directory (:class:`DirectoryChannel`).

Importing this module is side-effect free.
"""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
import re
import shutil
import tempfile
import time
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Protocol

from piceli.gitops import GitOpsError

STATE_SCHEMA = "piceli.gitops-state.v1"
STATUS_SCHEMA = "piceli.gitops-status.v1"
REQUEST_SCHEMA = "piceli.gitops-request.v1"
STATUS_CONFIGMAP = "piceli-gitops-status"
REQUESTS_CONFIGMAP = "piceli-gitops-requests"
STATUS_KEY = "status.json"
HISTORY_CONFIGMAP = "piceli-gitops-history"
HISTORY_KEY = "history.json"
#: Who sent an approval (``via`` of an approve request; recorded as its approver).
APPROVAL_VIA = ("cli", "ui")
#: Request kinds (the prefix of their key).
REQUEST_KINDS = (
    "approve", "promote", "sync", "stop", "start", "cache-clear",
    # 0.21.0: build hosts (piceli builder serve)
    "build-claim", "built", "build-failed",
    # 0.22.0: rebuild what a host built; release a quarantined host
    "rebuild", "host-release",
    # 0.25.0: a build host published a NixRelease
    "nix-published",
    # 0.26.0: a merge train offers images built before they were asked for
    "prebuilt",
    # 0.26.0: start a build by hand, cancel one, a build host's progress
    "build", "build-cancel", "build-progress",
    # 0.28.0: piceli env up|down BRANCH (a preview, now)
    "preview",
    # 0.29.0: a build host waits to take the next build (--take-next)
    "build-standby",
    # 0.33.0: a build host says its Piceli version (it differs from the
    # controller's, or from the one the controller last saw)
    "build-host-version",
    # 0.83.0: piceli gitops candidate request|release COMMIT
    "candidate",
    # 0.89.0: an idle build host renews its lease (it is live, not dead)
    "build-host-lease",
    # 0.99.0: a build host rehearsed a candidate's prebuild on its host
    "nix-rehearsed",
    # 0.99.0: a build host ran a candidate's step (committed its records)
    "candidate-step-done",
    # 0.114.0: one platform of a wanted build is pushed (early apply)
    "build-platform",
    # 0.132.0: piceli gitops alarms test
    "alarm-test",
    # 0.133.0: piceli gitops release start|resume; a build host read a
    # host's report for a release run
    "release-start", "release-resume", "nix-awaited",
    # 0.142.0: a build host stopped an image build nobody wants any more
    "build-stopped",
    # 0.148.0: what a docker or native build host's client did (piceli.dev.reports)
    "dev-report",
)  # fmt: skip
#: Requests build hosts send, some every few seconds: no wait of a person
#: reads the status for them, so they do not publish it on their own.
HOST_KINDS = frozenset(
    {
        "build-claim", "built", "build-failed", "build-platform", "build-progress",
        "build-standby", "build-host-version", "build-host-lease", "nix-published",
        "nix-rehearsed", "nix-awaited", "candidate-step-done", "build-stopped",
        "dev-report",
    }
)  # fmt: skip
#: State key: requests served, but not removed from the channel yet (0.141.0).
SERVED_KEY = "served_requests"
#: Env states a status may carry.
ENV_STATES = (
    "pending",
    "retrying",
    "approval-required",
    "deployed",
    "failed",
    "deleting",
    "stopped",
)
_KEEP_REJECTED = 20

#: 0.147.0: in a record that waits for an approval, what its plan has outside
#: the approval policy (``EnvOutcome.violations``).
VIOLATIONS_KEY = "approval_violations"


def outside(record: Mapping[str, Any]) -> str:
    """`` (outside the policy: ...)`` of a record that waits, else nothing."""
    found = ", ".join(str(item) for item in record.get(VIOLATIONS_KEY) or ())
    return f" (outside the policy: {found})" if found else ""


def write_json(path: Path, value: Any) -> None:
    """Write JSON atomically with mode 0600."""
    path.parent.mkdir(parents=True, exist_ok=True)
    handle, temporary = tempfile.mkstemp(prefix=".tmp-", dir=path.parent)
    try:
        with os.fdopen(handle, "w") as stream:
            json.dump(value, stream, sort_keys=True, indent=2)
        os.chmod(temporary, 0o600)
        os.replace(temporary, path)
    except BaseException:
        Path(temporary).unlink(missing_ok=True)
        raise


def read_json(path: Path) -> Any:
    try:
        return json.loads(path.read_text())
    except FileNotFoundError:
        return None
    except (OSError, ValueError):
        raise GitOpsError(
            "gitops-state-invalid", f"cannot read {path.name} in the state directory"
        ) from None


def new_state() -> dict[str, Any]:
    return {
        "schema": STATE_SCHEMA,
        "envs": {},
        "tags": {},
        "baseline": False,
        "rejected": [],
        "last_poll": None,
        "last_error": None,
        "poll_failures": 0,
    }


def load_state(state_dir: Path) -> dict[str, Any]:
    document = read_json(state_dir / "state.json")
    if document is None:
        return new_state()
    if document.get("schema") != STATE_SCHEMA:
        raise GitOpsError("gitops-state-invalid", "unknown controller state schema")
    merged = new_state()
    merged.update(document)
    return merged


def save_state(state_dir: Path, state: Mapping[str, Any]) -> None:
    write_json(state_dir / "state.json", state)


@contextmanager
def controller_lock(state_dir: Path) -> Iterator[None]:
    """One controller per state directory (an OS lock the kernel releases)."""
    state_dir.mkdir(parents=True, exist_ok=True)
    with open(state_dir / "controller.lock", "a+") as stream:
        try:
            fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            raise GitOpsError(
                "gitops-controller-locked",
                "another controller process holds this state directory",
            ) from None
        try:
            yield
        finally:
            fcntl.flock(stream.fileno(), fcntl.LOCK_UN)


_NAMESPACE = re.compile(r"[a-z0-9](?:[-a-z0-9]{0,61}[a-z0-9])?")


def remove_env_dir(directory: Path, namespace: Any) -> bool:
    """Remove ``directory/<namespace>`` (a branch environment's local state).

    Only a DNS-label ``namespace`` names a child (never a path); ``True``
    when something was removed.
    """
    if not isinstance(namespace, str) or not _NAMESPACE.fullmatch(namespace):
        return False
    target = directory / namespace
    if not target.is_dir() or target.is_symlink():
        return False
    shutil.rmtree(target, ignore_errors=True)
    return True


def sweep_env_dirs(
    directory: Path,
    keep: set[str],
    live: Callable[[str], bool | None] | None,
) -> list[str]:
    """Remove the local state of branch environments nobody knows any more.

    A child ``directory/<namespace>`` stays when ``namespace`` is in ``keep``
    (an environment the controller still has), or unless ``live`` answers
    ``False`` for it: a live environment's state, or one whose namespace
    cannot be looked up, is never deleted. Returns the removed namespaces.
    """
    if live is None or not directory.is_dir():
        return []
    removed = []
    for child in sorted(directory.iterdir()):
        name = child.name
        if name in keep or not child.is_dir() or not _NAMESPACE.fullmatch(name):
            continue
        try:
            answer = live(name)
        except Exception:  # unknown: keep it
            answer = None
        if answer is False and remove_env_dir(directory, name):
            removed.append(name)
    return removed


def remember_rejected(state: dict[str, Any], entry: Mapping[str, Any]) -> None:
    rejected = list(state.get("rejected") or [])
    rejected.append(dict(entry))
    state["rejected"] = rejected[-_KEEP_REJECTED:]


def refusal(
    key: str, body: Mapping[str, Any], error: GitOpsError, at: str | None
) -> dict[str, Any]:
    """The ``rejected_requests`` entry of a refused request. An approval's
    names its ``env`` and ``plan_hash`` (0.141.0), so ``gitops wait`` can say
    that it was refused and why."""
    approval = (
        {name: str(body.get(name))[:120] for name in ("env", "plan_hash")}
        if body.get("kind") == "approve"
        else {}
    )
    return {
        "request": key,
        "kind": str(body.get("kind")),
        "reason": error.code,
        "message": str(error),
        "at": at,
        **approval,
    }


def retire_requests(
    state: dict[str, Any],
    state_dir: Path,
    channel: Channel,
    served: Mapping[str, Mapping[str, Any]],
    publish: Callable[[], bool],
) -> None:
    """Remove the ``served`` requests from ``channel``, in the one safe order
    (0.141.0): state on the volume, then the status, then the removal.

    So a reader always finds an approval queued or in the status, and a crash
    loses none. When the status could not be published, or the removal fails,
    the requests stay queued and :data:`SERVED_KEY` remembers that they are
    served: the next poll does not serve them again, it only retires them.

    :param publish: Publishes the status; ``False`` when it could not.
    :raises GitOpsError: The removal failed."""
    if not served:
        state.pop(SERVED_KEY, None)  # gone from the channel: nothing to remember
        return
    state[SERVED_KEY] = sorted(served)
    save_state(state_dir, state)
    if {str(body.get("kind")) for body in served.values()} - HOST_KINDS:
        if not publish():
            return
    channel.remove_requests(sorted(served))
    state.pop(SERVED_KEY, None)


# ---------------------------------------------------------------- requests


def request(kind: str, **fields: Any) -> tuple[str, dict[str, Any]]:
    """A request document and its key (``<kind>.<digest>``).

    ``approve``: ``env``, ``plan_hash``. ``promote``: ``branch``, ``commit``
    and, for a named environment, ``env``. ``sync``: optional ``env`` and
    ``component``. ``stop`` / ``start``: ``env``, ``via`` and ``at``.
    """
    if kind not in REQUEST_KINDS:
        raise GitOpsError("gitops-request-invalid", f"unknown request kind {kind!r}")
    body = {"schema": REQUEST_SCHEMA, "kind": kind, **fields}
    digest = hashlib.sha256(json.dumps(body, sort_keys=True).encode()).hexdigest()[:20]
    return f"{kind}.{digest}", body


def _traceparent(value: str | None) -> dict[str, str]:
    """0.52.0: ``{"traceparent": value}`` (none without one).

    :raises GitOpsError: ``gitops-traceparent-invalid``."""
    from piceli.dev.nix_verify import traceparent_ids

    if value is None:
        return {}
    if traceparent_ids(value) is None:
        raise GitOpsError(
            "gitops-traceparent-invalid",
            "--traceparent is 00-<32 hex>-<16 hex>-<2 hex>, ids not all zeros",
        )
    return {"traceparent": value}


def approve_request(
    env: str,
    plan_hash: str,
    via: str | None = None,
    *,
    traceparent: str | None = None,
) -> tuple[str, dict[str, Any]]:
    """Approve ``plan_hash`` for ``env``; ``via`` (``cli`` or ``ui``) is recorded
    by the controller as the approval's origin in the environment's history.
    ``traceparent`` (0.52.0, a NixRelease): the trace its publish joins."""
    if not plan_hash.startswith("sha256:") or len(plan_hash) != 71:
        raise GitOpsError(
            "gitops-request-invalid", "the plan hash must be sha256:<64 hex>"
        )
    traced = _traceparent(traceparent)
    if via is None:
        return request("approve", env=env, plan_hash=plan_hash, **traced)
    if via not in APPROVAL_VIA:
        raise GitOpsError("gitops-request-invalid", "unknown approval origin")
    return request("approve", env=env, plan_hash=plan_hash, via=via, **traced)


def promote_request(target: str, env: str | None = None) -> tuple[str, dict[str, Any]]:
    """``branch@sha`` → a promotion request (to main, or to the environment ``env``)."""
    branch, sep, commit = target.rpartition("@")
    if (
        not sep
        or not branch
        or not 7 <= len(commit) <= 40
        or any(ch not in "0123456789abcdef" for ch in commit)
    ):
        raise GitOpsError(
            "gitops-request-invalid",
            "promote takes BRANCH@SHA (a hex commit id of 7 to 40 characters)",
        )
    if env is None:
        return request("promote", branch=branch, commit=commit)
    if (
        not env
        or len(env) > 63
        or any(ch not in "abcdefghijklmnopqrstuvwxyz0123456789-" for ch in env)
    ):
        raise GitOpsError(
            "gitops-request-invalid", "the environment name is not a DNS label"
        )
    return request("promote", branch=branch, commit=commit, env=env)


def sync_request(
    env: str | None = None, component: str | None = None
) -> tuple[str, dict[str, Any]]:
    """Deploy ``env`` (every environment when ``None``) at its revision now.

    ``component`` (a composition only) also rebuilds that component even
    when its source digest has an image already. The body is ``{schema,
    kind: "sync", env?, component?}`` under the key ``sync.<digest>`` (the
    same request twice is one request until the controller handles it); the
    in-cluster UI writes the same shape through this function.
    """
    for value, what in ((env, "environment"), (component, "component")):
        if value is not None and (
            not value
            or len(value) > 63
            or any(ch not in "abcdefghijklmnopqrstuvwxyz0123456789-" for ch in value)
        ):
            raise GitOpsError(
                "gitops-request-invalid", f"the {what} is not a DNS label"
            )
    fields: dict[str, Any] = {}
    if env is not None:
        fields["env"] = env
    if component is not None:
        fields["component"] = component
    return request("sync", **fields)


def cache_clear_request(
    crates: list[str] | tuple[str, ...] = (),
) -> tuple[str, dict[str, Any]]:
    """Empty the cluster build cache's cargo targets, or only ``crates``'
    artifacts (``piceli gitops cache clear``, 0.19.0)."""
    import re
    from datetime import UTC, datetime

    names = sorted(set(crates))
    if any(not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", name) for name in names):
        raise GitOpsError(
            "gitops-request-invalid", "a crate name is letters, digits, - and _"
        )
    at = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
    return request("cache-clear", crates=names, at=at)


def _build_id(value: str) -> str:
    import re

    if not re.fullmatch(r"[0-9a-f]{20}", value):
        raise GitOpsError("gitops-request-invalid", "not a wanted build's id")
    return value


def build_claim_request(
    build: str, host: str, proof: str | None = None, recipient: str | None = None
) -> tuple[str, dict[str, Any]]:
    """A build host takes the wanted build ``build`` (``piceli builder serve``).

    ``proof`` (0.25.0, a ``nix-publish``): the cache key's signature over
    the claim (:func:`piceli.infra.nix_releases.claim_message`), never a key.
    ``recipient`` (0.26.0): the one-claim public key the controller seals
    its Git credential to, for a ``credentials="controller"`` release.
    0.28.0: ``version``, the host's Piceli version (``piceli builder status``)."""
    if proof is None:
        return request(
            "build-claim", id=_build_id(build), host=str(host)[:64],
            version=_piceli_version(),
        )  # fmt: skip
    extra = {"recipient": str(recipient)[:64]} if recipient else {}
    return request(
        "build-claim", id=_build_id(build), host=str(host)[:64],
        proof=str(proof)[:200], version=_piceli_version(), **extra,
    )  # fmt: skip


def _piceli_version() -> str:
    from piceli import __version__

    return str(__version__)[:40]


def nix_published_request(
    build: str,
    host: str,
    manifest: Mapping[str, Any],
    pointers: Sequence[Mapping[str, Any]],
    receipt: Mapping[str, Any],
) -> tuple[str, dict[str, Any]]:
    """The wanted publish ``build`` is in the cache (0.25.0): the signed
    manifest, the pointers written (ref, commit, ``published_at``) and a
    receipt (host, stages with their times)."""
    return request(
        "nix-published",
        id=_build_id(build),
        host=str(host)[:64],
        manifest=dict(manifest),
        pointers=[dict(item) for item in pointers],
        receipt=dict(receipt),
    )


#: 0.99.0: the outcomes of a rehearsal (``nix-rehearsed``).
REHEARSAL_OUTCOMES = ("passed", "failed", "timeout")
#: 0.99.0: at most this many stages and checks of a rehearsal's attempt.
_REHEARSAL_ITEMS = 16


def _rehearsal_attempt(attempt: Mapping[str, Any] | None) -> dict[str, Any] | None:
    """0.99.0: a host attempt's stages and checks, bounded: ``{"stages":
    {name: {state, seconds, reason?}}, "checks": [{name, passed, code?}]}``."""
    if not isinstance(attempt, Mapping):
        return None
    stages: dict[str, Any] = {}
    found = attempt.get("stages")
    for item in (found if isinstance(found, list) else [])[:_REHEARSAL_ITEMS]:
        if not isinstance(item, Mapping) or not isinstance(item.get("name"), str):
            continue
        seconds = item.get("seconds")
        stage: dict[str, Any] = {
            "state": str(item.get("state") or "")[:16] or None,
            "seconds": seconds
            if isinstance(seconds, int | float) and not isinstance(seconds, bool)
            else None,
        }
        if item.get("reason"):
            stage["reason"] = str(item["reason"])[:64]
        stages[str(item["name"])[:32]] = stage
    checks: list[dict[str, Any]] = []
    found = attempt.get("checks")
    for item in (found if isinstance(found, list) else [])[:_REHEARSAL_ITEMS]:
        if not isinstance(item, Mapping) or not isinstance(item.get("name"), str):
            continue
        passed = item.get("passed", item.get("state") == "passed") is True
        check: dict[str, Any] = {"name": str(item["name"])[:64], "passed": passed}
        code = item.get("code") or (None if passed else "host-check-failed")
        if code:
            check["code"] = str(code)[:64]
        checks.append(check)
    return {"stages": stages, "checks": checks}


def nix_rehearsed_request(
    build: str,
    host: str,
    outcome: str,
    *,
    reason: str | None = None,
    message: str | None = None,
    attempt: Mapping[str, Any] | None = None,
    published_at: str | None = None,
    waited_seconds: float | None = None,
) -> tuple[str, dict[str, Any]]:
    """0.99.0: the build host rehearsed the wanted ``nix-rehearse`` build
    ``build``: it moved the rehearsal host's branch pointer to the
    candidate's prebuild and waited for that host. ``outcome`` is
    ``passed`` (the host runs it with its checks passed), ``failed`` (the
    host refused it, failed it or rolled it back) or ``timeout``;
    ``reason`` a registered code, ``message`` a short text, ``attempt`` the
    host's attempt (its stages and checks, bounded), ``published_at`` the
    pointer's, ``waited_seconds`` how long it waited."""
    if outcome not in REHEARSAL_OUTCOMES:
        raise GitOpsError("gitops-request-invalid", "not a rehearsal outcome")
    return _host_request(
        "nix-rehearsed", build, host, outcome, reason, message, attempt,
        published_at, waited_seconds,
    )  # fmt: skip


def nix_awaited_request(
    build: str,
    host: str,
    outcome: str,
    *,
    reason: str | None = None,
    message: str | None = None,
    attempt: Mapping[str, Any] | None = None,
    published_at: str | None = None,
    waited_seconds: float | None = None,
    store_path: str | None = None,
) -> tuple[str, dict[str, Any]]:
    """0.133.0: the build host read a host's report for a release run (the
    wanted ``nix-await`` build ``build``): the fields of
    :func:`nix_rehearsed_request`, the outcome ``unsigned`` too (the host
    waits for its second signature) and ``store_path``, what it runs."""
    from piceli.gitops.release_runs import OUTCOMES

    if outcome not in OUTCOMES:
        raise GitOpsError("gitops-request-invalid", "not an outcome of a report")
    return _host_request(
        "nix-awaited", build, host, outcome, reason, message, attempt,
        published_at, waited_seconds,
        store_path=str(store_path)[:300] if store_path else None,
    )  # fmt: skip


def _host_request(
    kind: str,
    build: str,
    host: str,
    outcome: str,
    reason: str | None,
    message: str | None,
    attempt: Mapping[str, Any] | None,
    published_at: str | None,
    waited_seconds: float | None,
    **more: Any,
) -> tuple[str, dict[str, Any]]:
    """What a build host read of a host, as a request."""
    return request(
        kind,
        id=_build_id(build),
        host=str(host)[:64],
        outcome=outcome,
        reason=str(reason)[:64] if reason else None,
        message=str(message)[:300] if message else None,
        attempt=_rehearsal_attempt(attempt),
        published_at=str(published_at)[:40] if published_at else None,
        waited_seconds=None
        if waited_seconds is None
        else round(max(0.0, float(waited_seconds)), 1),
        **more,
    )


def built_request(
    build: str,
    host: str,
    images: Mapping[str, Mapping[str, Any]],
    receipt: Mapping[str, Any],
    steps: Sequence[Mapping[str, Any]] = (),
) -> tuple[str, dict[str, Any]]:
    """The wanted build ``build`` is delivered: each image's key, pull
    reference, digest and platforms, and a short receipt (host, times,
    toolchain, commits). 0.76.0: ``steps``, each command's seconds as the
    build's receipt lists them, at most 64 (a controller before 0.76.0
    ignores them)."""
    return request(
        "built",
        id=_build_id(build),
        host=str(host)[:64],
        images={name: dict(item) for name, item in images.items()},
        receipt=dict(receipt),
        **_steps_field(steps),
    )


#: 0.114.0: a platform a ``build-platform`` request names (``linux/arm64``).
_PLATFORM = re.compile(r"[a-z0-9]+/[a-z0-9_]+(?:/[a-z0-9]+)?")
#: 0.114.0: a single-platform image reference: ``repository@sha256:<64 hex>``.
_PINNED = re.compile(r"[a-z0-9][a-z0-9._:/-]{0,254}@sha256:[0-9a-f]{64}")


def build_platform_request(
    *,
    build: str,
    host: str,
    platform: str,
    images: Mapping[str, str],
    at: float,
) -> tuple[str, dict[str, Any]]:
    """0.114.0: one platform of the wanted build ``build`` is pushed (early
    apply, see ``docs/gitops.md``): ``images`` maps each image name to that
    platform's manifest, ``repository@sha256:<digest>``; ``at`` is when
    (seconds since the epoch). The build goes on with its other platforms
    and still ends with ``built`` (or ``build-failed``).

    :raises GitOpsError: ``gitops-request-invalid``."""
    if not isinstance(platform, str) or not _PLATFORM.fullmatch(platform):
        raise GitOpsError("gitops-request-invalid", "not a platform (os/arch)")
    if not isinstance(images, Mapping) or not images or len(images) > 64:
        raise GitOpsError(
            "gitops-request-invalid", "images maps 1 to 64 image names to references"
        )
    found: dict[str, str] = {}
    for name, ref in images.items():
        if not isinstance(name, str) or not re.fullmatch(r"[a-z0-9][-a-z0-9_.]*", name):
            raise GitOpsError("gitops-request-invalid", "not an image name")
        if not isinstance(ref, str) or not _PINNED.fullmatch(ref):
            raise GitOpsError(
                "gitops-request-invalid",
                f"image {name[:64]}: not repository@sha256:<64 hex>",
            )
        found[name[:64]] = ref
    if isinstance(at, bool) or not isinstance(at, int | float):
        raise GitOpsError("gitops-request-invalid", "at is seconds since the epoch")
    return request(
        "build-platform",
        id=_build_id(build),
        host=str(host)[:64],
        platform=platform,
        images=dict(sorted(found.items())),
        at=round(float(at), 3),
    )


def _steps_field(steps: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """0.76.0: ``{"steps": [...]}`` of a host's answer, bounded as the
    controller keeps them; none without steps."""
    from piceli.infra.remote_builds import host_steps

    found = host_steps([dict(item) for item in steps])
    return {"steps": found} if found else {}


def prebuilt_request(
    host: str,
    images: Mapping[str, Mapping[str, Any]],
    receipt: Mapping[str, Any],
) -> tuple[str, dict[str, Any]]:
    """Images built and pushed before the controller asked (0.26.0, a merge
    train's ``Step.images``): each component's key (the controller's change
    key), source, commit, pull reference, digest and platforms, and a
    receipt (host, times, builder image, commits, the train run)."""
    return request(
        "prebuilt",
        host=str(host)[:64],
        images={name: dict(item) for name, item in images.items()},
        receipt=dict(receipt),
    )


def build_failed_request(
    build: str,
    host: str,
    reason: str,
    log_tail: str,
    *,
    early: bool = False,
    source: str | None = None,
    stage: str | None = None,
    cause: str | None = None,
    steps: Sequence[Mapping[str, Any]] = (),
    started_at: str | None = None,
    finished_at: str | None = None,
    steps_started_at: str | None = None,
    facts: Mapping[str, Any] | None = None,
) -> tuple[str, dict[str, Any]]:
    """The wanted build ``build`` failed on ``host`` (its output's tail).

    0.29.0: ``early``, it failed before the build's first command (a source
    it cannot fetch, named by ``source``, or an engine that cannot start the
    build): the controller hands the build to another host or its fallback.
    0.41.0: ``stage``, the host's stage when it failed (``fetch``, ``build``,
    ``push``). 0.75.0: ``cause`` of an early failure, ``engine`` or
    ``source`` (a controller before 0.75.0 ignores it). 0.76.0: ``steps``,
    those that ran when the build ran commands (a controller before 0.76.0
    ignores them). 0.142.0: when the host started it, ended it and started
    its first step, for the build's trace (an older controller ignores
    them). 0.143.0: ``facts``, the ``cache`` check and the ``host_load`` of
    its receipt (:func:`piceli.infra.remote_builds.build_facts`), likewise."""
    from piceli.infra.remote_builds import build_facts

    extra: dict[str, Any] = {**build_facts(facts), **_steps_field(steps)}
    for name, value in (
        ("started_at", started_at),
        ("finished_at", finished_at),
        ("steps_started_at", steps_started_at),
    ):
        if value:
            extra[name] = str(value)[:40]
    if early:
        extra["early"] = True
        if source:
            extra["source"] = str(source)[:100]
        if cause in ("engine", "source"):
            extra["cause"] = cause
    if stage:
        extra["stage"] = str(stage)[:16]
    return request(
        "build-failed",
        id=_build_id(build),
        host=str(host)[:64],
        reason=str(reason)[:300],
        log_tail=str(log_tail)[-8000:],
        **extra,
    )


def candidate_step_done_request(
    build: str, host: str, answer: Mapping[str, Any]
) -> tuple[str, dict[str, Any]]:
    """0.99.0: the candidate step ``build`` ran on ``host``: the fields of
    :func:`piceli.infra.candidate_step_runner.run_step` (``outcome``
    ``passed`` or ``failed``, the ``commit`` pushed or ``None``, the
    ``files``, the ``reason`` code, a short ``message``, the masked
    ``log_tail`` and the ``seconds``), bounded."""
    seconds = answer.get("seconds")
    files = answer.get("files")
    return request(
        "candidate-step-done",
        id=_build_id(build),
        host=str(host)[:64],
        outcome=str(answer.get("outcome") or "failed")[:16],
        commit=str(answer["commit"])[:40] if answer.get("commit") else None,
        files=[str(item)[:4096] for item in files[:100]]
        if isinstance(files, list)
        else [],
        reason=str(answer["reason"])[:64] if answer.get("reason") else None,
        message=str(answer["message"])[:300] if answer.get("message") else None,
        log_tail=str(answer.get("log_tail") or "")[-4000:],
        seconds=round(float(seconds), 3)
        if isinstance(seconds, int | float) and not isinstance(seconds, bool)
        else None,
        # 0.135.0, for a release run: the command ran to a verdict (its exit
        # or its timeout), and the commit the pushed one stands on.
        **({"ran": True} if answer.get("ran") is True else {}),
        **({"parent": str(answer["parent"])[:40]} if answer.get("parent") else {}),
    )


def build_stopped_request(
    build: str,
    host: str,
    *,
    started_at: str,
    stopped_at: str,
    stage: str | None = None,
    steps: Sequence[Mapping[str, Any]] = (),
    steps_started_at: str | None = None,
    facts: Mapping[str, Any] | None = None,
) -> tuple[str, dict[str, Any]]:
    """0.142.0: ``host`` stopped the image build ``build``, which the
    controller no longer wants: when it had started it and when it stopped.
    0.143.0: ``steps``, those that had ended and those it was stopped in
    (``cancelled``), what their ``start_seconds`` count from, and ``facts``
    as a failed build's (an older controller ignores them)."""
    from piceli.infra.remote_builds import build_facts

    return request(
        "build-stopped",
        id=_build_id(build),
        host=str(host)[:64],
        started_at=str(started_at)[:40],
        finished_at=str(stopped_at)[:40],
        **({"stage": str(stage)[:16]} if stage else {}),
        **(
            {"steps_started_at": str(steps_started_at)[:40]} if steps_started_at else {}
        ),
        **build_facts(facts),
        **_steps_field(steps),
    )


def build_standby_request(host: str, seconds: float) -> tuple[str, dict[str, Any]]:
    """``host`` waits to take the next wanted build for ``seconds`` (0.29.0,
    ``piceli builder serve --once --take-next``; ``0`` ends it)."""
    return request(
        "build-standby",
        host=str(host)[:64],
        seconds=float(seconds),
        version=_piceli_version(),
        at=_now(),
    )


def build_host_version_request(
    host: str, version: str | None = None
) -> tuple[str, dict[str, Any]]:
    """``host`` says which Piceli version it runs (0.33.0, ``piceli builder
    serve``): sent when it differs from the controller's (the host then
    claims nothing and exits 75) or from the one the controller last saw,
    so ``controller.build_hosts`` and the ``build-host-version`` alarm show
    the version it really runs. ``version``: the running one by default."""
    return request(
        "build-host-version",
        host=str(host)[:64],
        version=str(version)[:40] if version else _piceli_version(),
        at=_now(),
    )


def build_host_lease_request(
    host: str, version: str | None = None, *, hold: Mapping[str, Any] | None = None
) -> tuple[str, dict[str, Any]]:
    """An idle ``host`` renews its lease (0.89.0, ``piceli builder serve``,
    every ``LEASE_SECONDS`` while it has nothing to claim): a sighting, so
    the controller counts it live and its in-cluster fallback waits
    ``host_wait`` for it. ``version``: the running one by default.

    0.103.0: ``hold``, the host's hold (``piceli dev hold``: ``by``,
    ``reason``, ``at``, ``until``) while it is held; a lease without it ends
    the controller's record of one."""
    return request(
        "build-host-lease",
        host=str(host)[:64],
        version=str(version)[:40] if version else _piceli_version(),
        at=_now(),
        **({"hold": _hold_fields(hold)} if hold else {}),
    )


def _hold_fields(hold: Mapping[str, Any]) -> dict[str, str]:
    """0.103.0: a hold as a lease carries it (bounded plain text)."""
    limits = {"by": 64, "reason": 200, "at": 40, "until": 40}
    return {key: str(hold.get(key) or "")[:size] for key, size in limits.items()}


def _host_name(value: str) -> str:
    import re

    if not isinstance(value, str) or not re.fullmatch(
        r"[a-z0-9](?:[-a-z0-9.]{0,61}[a-z0-9])?", value
    ):
        raise GitOpsError(
            "gitops-request-invalid", "a build host or node name is a DNS name"
        )
    return value


def rebuild_request(host: str, since: str | None = None) -> tuple[str, dict[str, Any]]:
    """Rebuild every deployed image ``host`` (a build host or the builder
    node) built, since the ISO time ``since`` (0.22.0, ``piceli gitops
    rebuild``). The controller drops their cached build results and deploys
    each environment that runs one, with its usual approval."""
    from datetime import UTC, datetime

    from piceli.infra.provenance import parse_since

    fields: dict[str, Any] = {"host": _host_name(host)}
    if since is not None:
        try:
            parse_since(since)
        except ValueError as error:
            raise GitOpsError("gitops-request-invalid", str(error)) from None
        fields["since"] = since
    fields["at"] = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
    return request("rebuild", **fields)


def _label(value: Any, what: str) -> str:
    import re

    if not isinstance(value, str) or not re.fullmatch(
        r"[a-z0-9](?:[-a-z0-9]{0,61}[a-z0-9])?", value
    ):
        raise GitOpsError("gitops-request-invalid", f"the {what} is not a DNS label")
    return value


def _now() -> str:
    from datetime import UTC, datetime

    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def build_request(
    name: str,
    ref: str | None = None,
    *,
    via: str = "cli",
    by: str | None = None,
    approve: str | None = None,
    traceparent: str | None = None,
) -> tuple[str, dict[str, Any]]:
    """Start a build of ``name`` by hand (0.26.0, ``piceli gitops build``,
    the UI's "Build now"): a NixRelease plans ``ref`` (a tag of it, its
    branch or a full commit; the newest without one), an environment
    rebuilds its images. Either goes through the gate, plan and approval;
    ``approve`` approves the plan in one go when its digest is that one.
    ``traceparent`` (0.52.0, a NixRelease): the trace its publish joins."""
    from piceli.dev.nix import ref_name_ok

    if ref is not None and not (isinstance(ref, str) and ref_name_ok(ref)):
        raise GitOpsError(
            "gitops-request-invalid", "the ref is not a tag, branch or commit"
        )
    if approve is not None and (
        not approve.startswith("sha256:") or len(approve) != 71
    ):
        raise GitOpsError(
            "gitops-request-invalid", "the plan digest must be sha256:<64 hex>"
        )
    if via not in APPROVAL_VIA:
        raise GitOpsError("gitops-request-invalid", "unknown request origin")
    fields: dict[str, Any] = {"name": _label(name, "target"), "via": via, "at": _now()}
    fields |= {"ref": ref} if ref else {}
    fields |= {"by": str(by)[:120]} if by else {}
    fields |= {"approve": approve} if approve else {}
    fields |= _traceparent(traceparent)
    return request("build", **fields)


def build_cancel_request(
    name: str, *, via: str = "cli", by: str | None = None
) -> tuple[str, dict[str, Any]]:
    """Cancel ``name``'s queued or running build (0.26.0, ``piceli gitops
    cancel``): unclaimed, it is dropped; claimed, the build host stops at
    its next stage, or (0.142.0) within a minute in an image build, and its
    answer is refused."""
    if via not in APPROVAL_VIA:
        raise GitOpsError("gitops-request-invalid", "unknown request origin")
    fields: dict[str, Any] = {"name": _label(name, "target"), "via": via, "at": _now()}
    fields |= {"by": str(by)[:120]} if by else {}
    return request("build-cancel", **fields)


def build_progress_request(
    build: str,
    host: str,
    stage: str,
    log_tail: str,
    at: str,
    output_at: str | None = None,
) -> tuple[str, dict[str, Any]]:
    """A build host's stage and log tail while it builds (0.26.0),
    (0.28.0) its Piceli version and (0.150.0) when the build last said
    something: a report without a new line only says that the host lives."""
    import re

    if not re.fullmatch(r"[a-z]{1,16}", stage):
        raise GitOpsError("gitops-request-invalid", "not a build stage")
    return request(
        "build-progress",
        id=_build_id(build),
        host=str(host)[:64],
        stage=stage,
        log_tail=str(log_tail)[-4000:],
        at=str(at)[:40],
        version=_piceli_version(),
        **({"output_at": str(output_at)[:40]} if output_at else {}),
    )


def host_release_request(host: str) -> tuple[str, dict[str, Any]]:
    """Forget the health events the controller recorded for ``host`` (a build
    host or the builder node): it is no longer quarantined (0.22.0)."""
    from datetime import UTC, datetime

    at = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
    return request("host-release", host=_host_name(host), at=at)


def alarm_test_request(target: int | None = None) -> tuple[str, dict[str, Any]]:
    """Send a test message to every alarm target, or to the one numbered
    ``target`` (from 1, as declared): ``piceli gitops alarms test`` (0.132.0).

    The controller answers in ``controller.alarms.tests`` of its status."""
    from datetime import UTC, datetime

    at = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
    nonce = os.urandom(4).hex()  # two requests in one microsecond stay two
    fields = {} if target is None else {"target": target}
    return request("alarm-test", **fields, at=at, nonce=nonce)


def candidate_request(
    action: str, commit: str, env: str | None = None
) -> tuple[str, dict[str, Any]]:
    """Start the release candidate of ``commit`` at once (``request``), or
    mark it released (``release``): ``piceli gitops candidate`` (0.83.0).

    :raises GitOpsError: ``gitops-request-invalid``."""
    import re
    from datetime import UTC, datetime

    if action not in {"request", "release"}:
        raise GitOpsError("gitops-request-invalid", "unknown candidate action")
    text = str(commit or "").strip().lower()
    if not re.fullmatch(r"[0-9a-f]{7,40}", text):
        raise GitOpsError(
            "gitops-request-invalid", "a commit is 7 to 40 hexadecimal characters"
        )
    if env is not None and not re.fullmatch(
        r"[a-z0-9](?:[-a-z0-9]{0,61}[a-z0-9])?", env
    ):
        raise GitOpsError(
            "gitops-request-invalid", "the environment name is not a DNS label"
        )
    at = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
    return request(
        "candidate",
        action=action,
        commit=text,
        **({"env": env} if env else {}),
        at=at,
    )


def release_run_request(
    action: str,
    name: str,
    *,
    commit: str | None = None,
    approve: str | None = None,
    by: str | None = None,
    via: str = "cli",
) -> tuple[str, dict[str, Any]]:
    """Start (``start``) or go on with (``resume``) the run of the Release
    ``name`` (``piceli gitops release``, 0.133.0). ``approve`` is the hash of
    the run's plan: always for a start, for a resume only when what is left
    changed. Each request is its own (``at``, ``nonce``), and its key names
    the run it starts.

    :raises GitOpsError: ``gitops-request-invalid``."""
    import re
    from datetime import UTC, datetime

    if action not in ("start", "resume"):
        raise GitOpsError("gitops-request-invalid", "a release run starts or resumes")
    if not re.fullmatch(r"[a-z0-9](?:[-a-z0-9]{0,61}[a-z0-9])?", str(name)):
        raise GitOpsError("gitops-request-invalid", "NAME is a Release's name")
    if action == "start" and not re.fullmatch(r"[0-9a-f]{40}", str(commit)):
        raise GitOpsError("gitops-request-invalid", "a start names a full commit")
    if (approve is not None or action == "start") and not re.fullmatch(
        r"sha256:[0-9a-f]{64}", str(approve)
    ):
        raise GitOpsError(
            "gitops-request-invalid", "the plan hash must be sha256:<64 hex>"
        )
    if via not in APPROVAL_VIA:
        raise GitOpsError("gitops-request-invalid", "unknown approval origin")
    return request(
        f"release-{action}",
        name=name,
        **({"commit": commit} if action == "start" else {}),
        **({"approve": approve} if approve else {}),
        **({"by": str(by)[:120]} if by else {}),
        via=via,
        at=datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ"),
        nonce=os.urandom(4).hex(),
    )


def stop_request(
    env: str, *, start: bool = False, via: str = "cli", at: str | None = None
) -> tuple[str, dict[str, Any]]:
    """Stop (or start) the named environment ``env`` (``piceli env stop|start``).

    ``at`` (an ISO time with microseconds, now by default) orders a stop and
    a start that wait together: the controller handles them oldest first, so
    the later one wins.
    """
    if (
        not isinstance(env, str)
        or not env
        or len(env) > 63
        or any(ch not in "abcdefghijklmnopqrstuvwxyz0123456789-" for ch in env)
    ):
        raise GitOpsError(
            "gitops-request-invalid", "the environment name is not a DNS label"
        )
    if via not in APPROVAL_VIA:
        raise GitOpsError("gitops-request-invalid", "unknown request origin")
    if at is None:
        from datetime import UTC, datetime

        at = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
    return request("start" if start else "stop", env=env, via=via, at=at)


def preview_request(
    branch: str, *, action: str = "up", at: str | None = None
) -> tuple[str, dict[str, Any]]:
    """Deploy (``up``) or tear down (``down``) the preview of ``branch`` now
    (``piceli env up|down BRANCH``, 0.28.0).

    ``at`` (now by default, with microseconds) makes each request its own
    key: ``env up --wait`` follows that key in the controller's status.
    """
    from piceli.infra.previews import check_branch

    check_branch(branch)
    if action not in ("up", "down"):
        raise GitOpsError("gitops-request-invalid", "a preview is up or down")
    if at is None:
        from datetime import UTC, datetime

        at = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
    nonce = os.urandom(4).hex()  # two requests in one microsecond stay two
    return request("preview", branch=branch, action=action, at=at, nonce=nonce)


#: Why a development report is not left (0.148.0).
NO_REPORTS = "it takes no reports (it needs Piceli 0.148.0 and Otlp telemetry)"


class Channel(Protocol):
    """Where the status is published and requests arrive."""

    def requests(self) -> dict[str, dict[str, Any]]: ...

    def add_request(self, key: str, body: Mapping[str, Any]) -> None: ...

    def remove_requests(self, keys: list[str]) -> None: ...

    def publish(self, status: Mapping[str, Any]) -> None: ...

    def read_status(self) -> dict[str, Any] | None: ...


class DirectoryChannel:
    """Status and requests as files in a directory (local runs, tests)."""

    def __init__(self, directory: Path) -> None:
        self.directory = directory

    @contextmanager
    def _locked(self) -> Iterator[Path]:
        self.directory.mkdir(parents=True, exist_ok=True)
        with open(self.directory / "requests.lock", "a+") as stream:
            fcntl.flock(stream.fileno(), fcntl.LOCK_EX)
            try:
                yield self.directory / "requests.json"
            finally:
                fcntl.flock(stream.fileno(), fcntl.LOCK_UN)

    def requests(self) -> dict[str, dict[str, Any]]:
        with self._locked() as path:
            return dict(read_json(path) or {})

    def add_request(self, key: str, body: Mapping[str, Any]) -> None:
        with self._locked() as path:
            document = dict(read_json(path) or {})
            document[key] = dict(body)
            write_json(path, document)

    def remove_requests(self, keys: list[str]) -> None:
        with self._locked() as path:
            document = dict(read_json(path) or {})
            for key in keys:
                document.pop(key, None)
            write_json(path, document)

    def offer_reports(self, on: bool) -> None:
        """0.148.0: whether :meth:`add_report` leaves anything."""
        with self._locked():
            marker = self.directory / "accepts-dev-reports"
            if on:
                marker.touch()
            else:
                marker.unlink(missing_ok=True)

    def add_report(self, key: str, body: Mapping[str, Any]) -> None:
        from piceli.dev.reports import NotTaken, room

        with self._locked() as path:
            if not (self.directory / "accepts-dev-reports").exists():
                raise NotTaken(NO_REPORTS)
            document = dict(read_json(path) or {})
            text = json.dumps(dict(body), sort_keys=True)
            room({k: json.dumps(v, sort_keys=True) for k, v in document.items()}, text)
            write_json(path, {**document, key: dict(body)})

    def publish(self, status: Mapping[str, Any]) -> None:
        write_json(self.directory / "status.json", status)

    def read_status(self) -> dict[str, Any] | None:
        value = read_json(self.directory / "status.json")
        return dict(value) if isinstance(value, Mapping) else None

    def publish_heartbeat(self, at: str) -> None:
        """Set only ``controller.heartbeat_at`` of the published status."""
        status = self.read_status()
        if status is not None:
            write_json(self.directory / "status.json", with_heartbeat(status, at))

    def publish_history(self, history: Mapping[str, Any]) -> None:
        write_json(self.directory / HISTORY_KEY, history)

    def read_history(self) -> dict[str, Any] | None:
        value = read_json(self.directory / HISTORY_KEY)
        return dict(value) if isinstance(value, Mapping) else None


class ConfigMapChannel:
    """Status and requests as ConfigMaps in the controller's namespace.

    :param client: A Kubernetes ``ApiClient`` (explicit kubeconfig).
    :param namespace: The controller's namespace.
    """

    def __init__(
        self, client: Any, namespace: str, *, request_seconds: float = 10.0
    ) -> None:
        self.client = client
        self.namespace = namespace
        self.request_seconds = request_seconds

    def _path(self, name: str = "") -> str:
        base = f"/api/v1/namespaces/{self.namespace}/configmaps"
        return f"{base}/{name}" if name else base

    def _call(
        self,
        path: str,
        method: str,
        body: Any = None,
        content: str = "application/json",
    ) -> Any:
        from urllib3.exceptions import HTTPError as Urllib3Error

        # 0.101.1: a read retries a dropped connection (a pooled keep-alive
        # connection the API server closed while a wait slept); a write never
        # retries, since it may have been applied.
        attempts = 3 if method == "GET" else 1
        for attempt in range(attempts):
            try:
                return self._call_once(path, method, body, content)
            except (OSError, Urllib3Error) as error:
                if attempt + 1 < attempts:
                    time.sleep(0.5 * (attempt + 1))
                    continue
                raise ClusterUnreachable(
                    "gitops-cluster-failed",
                    f"the API server is unreachable or closed the connection "
                    f"({type(error).__name__})",
                ) from None
        raise AssertionError("unreachable")  # pragma: no cover

    def _call_once(
        self,
        path: str,
        method: str,
        body: Any,
        content: str,
    ) -> Any:
        from kubernetes.client.exceptions import ApiException

        try:
            response = self.client.call_api(
                path,
                method,
                query_params=(
                    [("fieldManager", "piceli-gitops")]
                    if method in {"POST", "PATCH"}
                    else []
                ),
                header_params={"Accept": "application/json", "Content-Type": content},
                body=body,
                auth_settings=["BearerToken"],
                _preload_content=False,
                _request_timeout=self.request_seconds,
            )
        except ApiException as error:
            if error.status == 404:
                return None
            if error.status == 409:
                raise _Conflict() from None
            # 0.118.0: no answer (0: TLS dropped) or a busy server is not a
            # refusal; a wait reads again.
            kind = ClusterUnreachable if error.status in NO_ANSWER else GitOpsError
            raise kind(
                "gitops-cluster-failed",
                f"the API refused a ConfigMap {method} (HTTP {error.status})",
            ) from None
        raw = response[0] if isinstance(response, tuple) else response
        return json.loads(raw.data or b"null")

    def read_hold(self) -> dict[str, Any] | None:
        """0.151.0: what ``piceli dev hold`` wrote for the cluster's builder
        node, live or not (``None``: nothing, or nothing readable)."""
        from piceli.dev.model import HOLD_CONFIG_MAP

        data = (self._read(HOLD_CONFIG_MAP) or {}).get("data") or {}
        try:
            value = json.loads(data.get("hold.json") or "null")
        except ValueError:
            return None
        return value if isinstance(value, dict) else None

    def _read(self, name: str) -> dict[str, Any] | None:
        value = self._call(self._path(name), "GET")
        return value if isinstance(value, dict) else None

    def _update(self, name: str, change: Any) -> None:
        """Read-modify-write one ConfigMap's ``data`` (retried on conflict)."""
        for _ in range(5):
            current = self._read(name)
            data = dict((current or {}).get("data") or {})
            new = change(data)
            if new == data and current is not None:
                return
            body = {
                "apiVersion": "v1",
                "kind": "ConfigMap",
                "metadata": {
                    "name": name,
                    "namespace": self.namespace,
                    "labels": {
                        "app.kubernetes.io/managed-by": "piceli",
                        "piceli.io/component": "gitops",
                    },
                },
                "data": new,
            }
            try:
                if current is None:
                    self._call(self._path(), "POST", body)
                else:
                    body["metadata"]["uid"] = current["metadata"]["uid"]
                    body["metadata"]["resourceVersion"] = current["metadata"][
                        "resourceVersion"
                    ]
                    removed = {key: None for key in data if key not in new}
                    body["data"] = {**removed, **new}
                    self._call(
                        self._path(name), "PATCH", body, "application/merge-patch+json"
                    )
                return
            except _Conflict:
                continue
        raise GitOpsError("gitops-cluster-failed", f"ConfigMap {name} kept changing")

    def requests(self) -> dict[str, dict[str, Any]]:
        current = self._read(REQUESTS_CONFIGMAP)
        found: dict[str, dict[str, Any]] = {}
        for key, text in ((current or {}).get("data") or {}).items():
            try:
                value = json.loads(text)
            except ValueError:
                value = None
            found[key] = value if isinstance(value, dict) else {"kind": "invalid"}
        return found

    def add_request(self, key: str, body: Mapping[str, Any]) -> None:
        text = json.dumps(dict(body), sort_keys=True)
        self._update(REQUESTS_CONFIGMAP, lambda data: {**data, key: text})

    def remove_requests(self, keys: list[str]) -> None:
        self._update(
            REQUESTS_CONFIGMAP,
            lambda data: {k: v for k, v in data.items() if k not in keys},
        )

    def offer_reports(self, on: bool) -> None:
        """0.148.0: say on the requests' ConfigMap whether this controller
        takes development reports (:mod:`piceli.dev.reports`)."""
        from piceli.dev.reports import ACCEPTS

        current = self._read(REQUESTS_CONFIGMAP)
        if current is None:
            if not on:
                return
            self._update(REQUESTS_CONFIGMAP, lambda data: data)
        noted = ((current or {}).get("metadata") or {}).get("annotations") or {}
        if (noted.get(ACCEPTS) == "v1") is on:
            return
        self._call(
            self._path(REQUESTS_CONFIGMAP),
            "PATCH",
            {"metadata": {"annotations": {ACCEPTS: "v1" if on else None}}},
            "application/merge-patch+json",
        )

    def add_report(self, key: str, body: Mapping[str, Any]) -> None:
        """Leave a development report: one read and one patch of its own key.

        :raises NotTaken: the controller takes none, or too many wait."""
        from piceli.dev.reports import ACCEPTS, NotTaken, room

        current = self._read(REQUESTS_CONFIGMAP) or {}
        noted = (current.get("metadata") or {}).get("annotations") or {}
        if noted.get(ACCEPTS) != "v1":
            raise NotTaken(NO_REPORTS)
        text = json.dumps(dict(body), sort_keys=True)
        room(current.get("data") or {}, text)
        self._call(
            self._path(REQUESTS_CONFIGMAP),
            "PATCH",
            {"data": {key: text}},
            "application/merge-patch+json",
        )

    def publish(self, status: Mapping[str, Any]) -> None:
        text = json.dumps(dict(status), sort_keys=True)
        self._update(STATUS_CONFIGMAP, lambda data: {STATUS_KEY: text})

    def read_status(self) -> dict[str, Any] | None:
        return self._document(STATUS_CONFIGMAP, STATUS_KEY)

    def publish_heartbeat(self, at: str) -> None:
        """Set only ``controller.heartbeat_at`` of the published status
        (a read-modify-write of the one key; nothing when there is none)."""

        def change(data: dict[str, Any]) -> dict[str, Any]:
            try:
                status = json.loads(data.get(STATUS_KEY) or "null")
            except ValueError:
                return data
            if not isinstance(status, dict):
                return data
            text = json.dumps(with_heartbeat(status, at), sort_keys=True)
            return {**data, STATUS_KEY: text}

        if self._read(STATUS_CONFIGMAP) is not None:
            self._update(STATUS_CONFIGMAP, change)

    def publish_history(self, history: Mapping[str, Any]) -> None:
        text = json.dumps(dict(history), sort_keys=True)
        self._update(HISTORY_CONFIGMAP, lambda data: {HISTORY_KEY: text})

    def read_history(self) -> dict[str, Any] | None:
        return self._document(HISTORY_CONFIGMAP, HISTORY_KEY)

    def _document(self, name: str, key: str) -> dict[str, Any] | None:
        current = self._read(name)
        text = ((current or {}).get("data") or {}).get(key)
        if not text:
            return None
        try:
            value = json.loads(text)
        except ValueError:
            return None
        return value if isinstance(value, dict) else None


class _Conflict(Exception):
    pass


#: HTTP statuses of an API server that did not answer the question.
NO_ANSWER = frozenset({0, 429, 500, 502, 503, 504})


class ClusterUnreachable(GitOpsError):
    """``gitops-cluster-failed`` worth another try (0.118.0): the API server
    could not be reached, dropped the connection or is busy. A refusal (401,
    403) stays a plain :class:`GitOpsError`."""


def with_heartbeat(status: Mapping[str, Any], at: str) -> dict[str, Any]:
    """``status`` with ``controller.heartbeat_at`` set to ``at`` (0.16.0)."""
    document = dict(status)
    controller = dict(document.get("controller") or {})
    controller["heartbeat_at"] = at
    document["controller"] = controller
    return document


def read_status(client: Any, namespace: str = "piceli-system") -> dict[str, Any] | None:
    """The controller's published status (``piceli.gitops-status.v1``) or ``None``.

    For ``piceli envs``: ``status["envs"][branch]`` holds ``branch``,
    ``commit`` (wanted), ``deployed_commit``, ``state`` (one of
    :data:`ENV_STATES`), ``plan_hash`` (when approval is required),
    ``reason``, ``attempts``, ``next_attempt_at``, ``pushed_at``,
    ``updated_at``, ``namespace`` and ``trigger``. ``status["controller"]``
    has ``heartbeat_at`` (0.16.0; see :mod:`piceli.gitops.heartbeat`).

    The schema changes only additively within v1: fields are added, never
    removed or renamed.
    """
    return ConfigMapChannel(client, namespace).read_status()


def env_status(status: Mapping[str, Any] | None, branch: str) -> dict[str, Any] | None:
    """One branch's entry of a status document, or ``None``."""
    if not status:
        return None
    value = (status.get("envs") or {}).get(branch)
    return dict(value) if isinstance(value, Mapping) else None
