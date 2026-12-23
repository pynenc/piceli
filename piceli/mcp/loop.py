"""What the tools of ``piceli mcp`` do: plan, wait for a signature, apply.

**The agent controls every argument here.** So the target, the name, the state
folder and the approvers are fixed when the server starts, no argument is a
file path, and :meth:`AgentLoop.apply` runs a plan only with a valid signature
of the request this server stored for it. The engine checks that too: it marks
these plans, and refuses to run one without an approval
(:meth:`piceli.k8s.release_runner.ReleaseRunner.apply`).

A request is used once. The history entry of its run, written before the first
change to the cluster, names the request; that entry is what "used" means.

Importing this module is side-effect free.
"""

from __future__ import annotations

import json
import threading
import uuid
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

from piceli.approval.keys import ApprovalError, Approver, approver_of
from piceli.approval.request import _ID, build, decode, encode, expired

if TYPE_CHECKING:
    from piceli.k8s.manifests import Manifests

MAX_INPUT_BYTES = 1_000_000
MAX_WAITING = 20
#: Private values in one input. Each is stored and bound on its own, and the time
#: grows faster than their number.
MAX_PRIVATE = 500
#: How long ``apply`` waits for a run before it answers "running".
WAIT_SECONDS = 45.0


@dataclass
class _Run:
    thread: threading.Thread
    answer: dict[str, Any] | None = None
    error: BaseException | None = None


@dataclass
class AgentLoop:
    """One server: one name in one namespace of one cluster."""

    name: str
    #: The ``[target]`` table: kubeconfig and context (or a profile), namespace.
    target: Mapping[str, Any]
    state_dir: Path
    approvers: Sequence[Approver] = ()
    window_seconds: int = 900
    say: Callable[[str], None] = lambda _text: None
    now: Callable[[], datetime] = lambda: datetime.now(UTC)
    wait_seconds: float = WAIT_SECONDS
    _lock: threading.Lock = field(default_factory=threading.Lock, repr=False)
    _runs: dict[str, _Run] = field(default_factory=dict, repr=False)

    def check(self) -> None:
        """Refuse a name or target that cannot work, before an agent connects."""
        self._spec(None)

    # ----------------------------------------------------------------- tools
    def plan(
        self,
        manifests: str,
        *,
        adopt: Sequence[str] = (),
        replace: Sequence[str] = (),
        update_secret: Sequence[str] = (),
        prune: bool = False,
        skip_hooks: bool = False,
    ) -> dict[str, Any]:
        """Plan ``manifests`` and store the request a person can sign."""
        from piceli.k8s.manifests import ManifestError, manifests_from_text

        namespace = str(self.target["namespace"])
        found = manifests_from_text(
            manifests, namespace, skip_hooks=skip_hooks, max_bytes=MAX_INPUT_BYTES
        )
        for entry in (*adopt, *replace):
            if "Secret" in entry.split("/")[:-1]:
                # Adopting one tells whether its values are the ones sent.
                raise ManifestError(
                    "agent-secret-takeover",
                    f"an agent cannot take over an existing Secret ({entry}); a "
                    "person does that with `piceli apply --adopt`",
                )
        _as_applied(found, namespace)
        updated = {entry.removeprefix("Secret/") for entry in update_secret}
        _check_input(found, updated)
        options = {
            "adopt": sorted(set(adopt)),
            "replace": sorted(set(replace)),
            "prune": prune,
            "update_secret": sorted(updated),
            "skip_hooks": skip_hooks,
        }
        spec = self._spec(found, prune=prune, skip_hooks=skip_hooks)
        secrets = {
            str(item["metadata"]["name"])
            for item in found.objects
            if item["kind"] == "Secret"
        }

        def planned(runner: Any) -> Any:
            # Every Secret may change as far as the engine goes, so its answer
            # never depends on whether a value was guessed.
            result = runner.plan(
                adopt=tuple(adopt),
                replace=tuple(replace),
                update_secrets=sorted(secrets | updated),
            )
            existing = sorted(
                action["name"]
                for action in result.to_dict()["actions"]
                if action["kind"] == "Secret"
                and action["operation"] in {"no-op", "apply"}
                and action["name"] not in updated
            )
            if existing:
                runner._plan_path(result.plan_hash).unlink(missing_ok=True)
                raise ManifestError(
                    "secret-update-required",
                    f"these Secrets exist already: {', '.join(existing)}. Take "
                    "them out of the manifests to leave them as they are, or name "
                    "them in update_secret to write the values you sent (whether "
                    "those are the values they have now is not said)",
                    details={"secrets": existing},
                )
            return result

        return self._request(spec, planned, found, options)

    def plan_rollback(self, release: str = "previous") -> dict[str, Any]:
        """Plan the return to an earlier release that was ready."""
        return self._request(
            self._spec(None), lambda runner: runner.plan(rollback_to=release), None, {}
        )

    def apply(self, request: str, signature: str | None = None) -> dict[str, Any]:
        """Run the approved ``request``, or go on with its interrupted run.

        Answers ``running`` when the run takes longer than ``wait_seconds``; it
        goes on, and calling again waits for it.
        """
        with self._lock:
            run = self._runs.get(request)
            if run is None:
                self._approved(request, signature)  # refuse before any thread
                run = _Run(threading.Thread(target=lambda: None))
                run.thread = threading.Thread(
                    target=self._run, args=(run, request, signature), daemon=False
                )
                self._runs[request] = run
                run.thread.start()
        run.thread.join(self.wait_seconds)
        if run.thread.is_alive():
            return {
                "state": "running",
                "request": request,
                "next": "call apply again with the same request to wait for it",
            }
        with self._lock:
            self._runs.pop(request, None)
        if run.error is not None:
            raise run.error
        assert run.answer is not None
        return run.answer

    def status(self) -> dict[str, Any]:
        """What is deployed, what each run did and what waits for a person."""
        from piceli.k8s.release_runner import ReleaseRunner

        runner = ReleaseRunner(self._spec(None))
        entries = runner.history.entries()
        return {
            "name": self.name,
            "namespace": self.target["namespace"],
            "deployed": next(reversed(runner.history.deployed()), None),
            "previous": runner.history.previous(),
            "runs": [
                {
                    "at": entry["at"],
                    "release": entry["release"],
                    "intent": entry["intent"],
                    "state": entry["state"],
                    **(
                        {
                            "request": entry["approval"]["request"],
                            "approved_by": entry["approval"]["who"],
                        }
                        if "approval" in entry
                        else {}
                    ),
                }
                for entry in entries[-20:]
            ],
            "waiting_for_approval": [
                {
                    "request": request["id"],
                    "release": request["release"],
                    "intent": request["intent"],
                    "expires_at": request["expires_at"],
                    "signed": self._signature_path(request["id"]).exists(),
                }
                for request in self._waiting(_used(entries))
            ],
        }

    @staticmethod
    def explain(code: str) -> dict[str, Any]:
        from piceli.errors import ERRORS

        entry = ERRORS.get(code)
        if entry is None:
            raise ApprovalError(
                "unknown-error-code", "no error of Piceli has this code"
            )
        return {
            "code": entry.code,
            "title": entry.title,
            "cause": entry.cause,
            "fix": entry.fix,
            "retry_safe": entry.retry_safe,
        }

    # ------------------------------------------------------------- requests
    def request_text(self, request: str) -> str:
        """The stored request, for a person on another machine to sign."""
        return self._load(request)[1].decode()

    @property
    def _folder(self) -> Path:
        return self.state_dir / "requests"

    def request_path(self, request: str) -> Path:
        if not _ID.fullmatch(request):
            raise ApprovalError("approval-request-unknown", "no such request")
        return self._folder / f"{request}.json"

    def _signature_path(self, request: str) -> Path:
        return self.request_path(request).with_suffix(".sig")

    def _load(self, request: str) -> tuple[dict[str, Any], bytes]:
        try:
            data = self.request_path(request).read_bytes()
        except OSError:
            raise ApprovalError(
                "approval-request-unknown",
                "this server has no such request (it may have expired); plan again",
            ) from None
        value = decode(data)
        if value["id"] != request or value["server"] != self._server_id():
            raise ApprovalError("approval-request-unknown", "no such request")
        return value, data

    def _server_id(self) -> str:
        from piceli.k8s.release_runner import _write_private

        path = self.state_dir / "server.json"
        if not path.exists():
            _write_private(path, json.dumps({"id": uuid.uuid4().hex}) + "\n")
        return str(json.loads(path.read_text())["id"])

    def _waiting(self, used: set[str]) -> list[dict[str, Any]]:
        """Requests that can still be approved and applied, oldest first."""
        found = []
        for path in self._folder.glob("*.json"):
            try:
                request = decode(path.read_bytes())
            except (OSError, ApprovalError):
                continue
            if request["id"] not in used and not expired(request, self.now()):
                found.append(request)
        return sorted(found, key=lambda item: item["created_at"])

    def _spec(
        self,
        found: Manifests | None,
        *,
        prune: bool = False,
        skip_hooks: bool = False,
    ) -> Any:
        from piceli.k8s.manifest_spec import manifest_spec

        return manifest_spec(
            found,
            name=self.name,
            target=self.target,
            state_dir=self.state_dir,
            prune=prune,
            options={"skip_hooks": skip_hooks},
            signed=True,
            window_seconds=self.window_seconds,
        )

    def _open(self, spec: Any) -> Any:
        from piceli.k8s.manifest_session import open_state

        return open_state(spec, say=self.say, progress=self.say)

    def _request(
        self,
        spec: Any,
        plan: Callable[[Any], Any],
        found: Manifests | None,
        options: Mapping[str, Any],
    ) -> dict[str, Any]:
        from piceli.k8s.release_retention import forget_unapproved
        from piceli.k8s.release_runner import _write_private

        with self._lock, self._open(spec) as open_runner:
            runner = open_runner(spec)
            used = _used(runner.history.entries())
            waiting = self._waiting(used)
            self._forget_expired(used | {item["id"] for item in waiting})
            if len(waiting) >= MAX_WAITING:
                raise ApprovalError(
                    "approval-queue-full",
                    f"{MAX_WAITING} requests wait for a person already; have them "
                    "signed, or wait until they expire",
                )
            forget_unapproved(runner, now=self.now())
            result = plan(runner)
            request = build(
                result,
                found,
                request_id=uuid.uuid4().hex,
                server=self._server_id(),
                name=self.name,
                context=str(
                    self.target.get("context") or self.target.get("credentials") or ""
                ),
                options=options,
                created_at=self.now(),
            )
            data = encode(request)
            decode(data)  # what a person could not open is never stored
            path = self.request_path(request["id"])
            _write_private(path, data.decode())
        return self._summary(request, path)

    def _summary(self, request: Mapping[str, Any], path: Path) -> dict[str, Any]:
        """What the agent gets: only what the request itself says."""
        if not request["changes"]:
            state, following = "nothing-to-change", "there is nothing to approve"
        elif not self.approvers:
            state = "planned"
            following = (
                "this server only plans: it was started without --approvers, so "
                "nothing can be applied through it"
            )
        else:
            state = "approval-required"
            following = (
                "ask a person to run `piceli approve` on request_file in their own "
                "terminal, then call apply with the request"
            )
        return {
            "state": state,
            "request": request["id"],
            "request_file": str(path),
            "plan_hash": request["plan_hash"],
            "release": request["release"],
            "expires_at": request["expires_at"],
            "changes": [
                {
                    "operation": entry["operation"],
                    "object": f"{entry['kind']}/{entry['name']}",
                    **(
                        {"fields": [item["path"] for item in entry["fields"]]}
                        if "fields" in entry
                        else {}
                    ),
                    **(
                        {"maybe_unchanged": True}
                        if entry.get("maybe_unchanged")
                        else {}
                    ),
                }
                for entry in request["changes"]
            ],
            "unchanged": request["unchanged"],
            "left_out": request["left_out"],
            "no_longer_in_the_input": request["kept"],
            "next": following,
        }

    def _forget_expired(self, keep: set[str]) -> None:
        for path in self._folder.glob("*.json"):
            if path.stem not in keep:
                path.unlink(missing_ok=True)
                path.with_suffix(".sig").unlink(missing_ok=True)

    # ------------------------------------------------------------- applying
    def _approved(
        self, request_id: str, signature: str | None
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        """The request and its approval, or a refusal."""
        if not self.approvers:
            raise ApprovalError(
                "approvals-off",
                "this server was started without --approvers, so it only plans",
            )
        request, data = self._load(request_id)
        if signature is None:
            try:
                with self._signature_path(request_id).open("rb") as handle:
                    signature = handle.read(65536).decode()
            except (OSError, UnicodeDecodeError):
                raise ApprovalError(
                    "approval-missing",
                    "nobody has signed this request. A person runs `piceli approve "
                    f"{self.request_path(request_id)}`; the plan hash approves "
                    "nothing here",
                ) from None
        approver = approver_of(signature, data, self.approvers)
        return request, {
            "request": request_id,
            "who": approver.who,
            "key": approver.fingerprint,
        }

    def _run(self, run: _Run, request_id: str, signature: str | None) -> None:
        try:
            run.answer = self._execute(request_id, signature)
        except BaseException as error:  # handed to the tool call that waits
            run.error = error

    def _execute(self, request_id: str, signature: str | None) -> dict[str, Any]:
        spec = self._spec(None)
        with self._open(spec) as open_runner:
            # Checked again now that nobody else can change the state.
            request, approval = self._approved(request_id, signature)
            runner = open_runner(spec)
            earlier = [
                entry
                for entry in runner.history.entries()
                if entry.get("approval", {}).get("request") == request_id
            ]
            if earlier:
                if earlier[-1]["state"] == "ready":
                    raise ApprovalError(
                        "approval-used",
                        "this request was applied already; plan again to change "
                        "anything",
                    )
                outcome = runner.resume(request["release"], approval=approval)
            else:
                if expired(request, self.now()):
                    raise ApprovalError(
                        "approval-expired",
                        "this request expired before it was applied; plan again",
                    )
                outcome = runner.apply(
                    request["plan_hash"],
                    expected_intent=request["intent"],
                    expected_release=request["release"],
                    approval=approval,
                )
        return _answer(outcome, approval)


def _as_applied(found: Manifests, namespace: str) -> None:
    """Take out of the agent's objects what a write never holds (exported
    manifests have it), and put in what Piceli adds: the person reads these."""
    from piceli.k8s.ops.discovery import (
        RELEASE_CLUSTER_KINDS,
        RELEASE_NAMESPACE_ANNOTATION,
    )
    from piceli.k8s.ops.plan import _EXECUTION_ANNOTATIONS, _RUNTIME_METADATA

    for item in found.objects:
        item.pop("status", None)
        metadata = item["metadata"]
        for key in _RUNTIME_METADATA:
            metadata.pop(key, None)
        annotations = {
            key: value
            for key, value in (metadata.get("annotations") or {}).items()
            if key not in _EXECUTION_ANNOTATIONS
        }
        if (item["apiVersion"], item["kind"]) in RELEASE_CLUSTER_KINDS:
            annotations.setdefault(RELEASE_NAMESPACE_ANNOTATION, namespace)
        metadata.pop("annotations", None)
        if annotations:
            metadata["annotations"] = annotations


def _check_input(found: Manifests, updated: set[str]) -> None:
    """Refuse what would make Piceli treat an agent's object as its own work."""
    from piceli.k8s.manifests import ManifestError, label
    from piceli.k8s.ops.content_digest import (
        CONFIG_DIGEST_ANNOTATION,
        SECRET_DIGEST_ANNOTATION,
    )
    from piceli.k8s.ops.secret_names import VERSIONED_SECRET_ANNOTATION

    if len(found.values) > MAX_PRIVATE:
        raise ManifestError(
            "manifests-invalid",
            f"at most {MAX_PRIVATE} private values (entries of Secrets, and "
            f"variables with a private name) in one plan; these are "
            f"{len(found.values)}",
        )
    marks = {
        CONFIG_DIGEST_ANNOTATION,
        SECRET_DIGEST_ANNOTATION,
        VERSIONED_SECRET_ANNOTATION,
    }
    reserved = sorted(
        {
            f"{label(item)}: {key}"
            for item in found.objects
            for key in _keys(item)
            if key in marks
        }
    )
    if reserved:
        raise ManifestError(
            "manifests-reserved",
            "only Piceli writes these annotations; take them out: "
            + ", ".join(reserved),
            details={"objects": reserved},
        )
    odd = sorted(
        {label(item) for item in found.objects if "/" in item["metadata"]["name"]}
        | {f"Secret/{name}" for name in updated if "/" in name}
    )
    if odd:
        raise ManifestError(
            "manifests-invalid",
            f"no name in Kubernetes has a slash: {', '.join(odd)}",
        )


def _keys(value: Any) -> Iterator[str]:
    if isinstance(value, Mapping):
        for key, item in value.items():
            yield str(key)
            yield from _keys(item)
    elif isinstance(value, list):
        for item in value:
            yield from _keys(item)


def _used(entries: Sequence[Mapping[str, Any]]) -> set[str]:
    return {entry["approval"]["request"] for entry in entries if "approval" in entry}


def _answer(outcome: Mapping[str, Any], approval: Mapping[str, Any]) -> dict[str, Any]:
    """The outcome without pod logs, which may hold anything."""
    ready = outcome["release_state"] == "ready"
    return {
        "state": "succeeded" if ready else "failed",
        "release": outcome["release"],
        "release_state": outcome["release_state"],
        "approved_by": approval["who"],
        "execution": outcome["execution"],
        **(
            {}
            if ready
            else {
                "next": "tell the person; `piceli release status` in the state "
                "folder shows the pods' logs"
            }
        ),
    }
