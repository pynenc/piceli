"""Reviewed requests for a named GitOps environment.

The controller owns the action and its policy. This adapter only offers refs
already published in status, checks the current status again before writing,
and never accepts a client-supplied target or channel.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Any

from piceli.gitops import GitOpsError
from piceli.gitops.state import approve_request, promote_request, stop_request
from piceli.services.composition_control import (
    CompositionControl,
    _pending_plan,
    sync_request,
)
from piceli.services.query import QueryError

_NAME = re.compile(r"[a-z0-9](?:[-a-z0-9]{0,61}[a-z0-9])?")
_REF = re.compile(r"[A-Za-z0-9][A-Za-z0-9._/-]{0,249}")
_SHA = re.compile(r"[0-9a-f]{7,40}")
_HASH = re.compile(r"sha256:[0-9a-f]{64}")


class NamedEnvironmentActions:
    def __init__(self, composition: CompositionControl) -> None:
        self.composition = composition

    def _read(
        self, env: str, action: str
    ) -> tuple[Mapping[str, Any], Mapping[str, Any]]:
        if not _NAME.fullmatch(env):
            raise QueryError("ui-invalid-request", 422)
        self.composition._authorize(action)
        try:
            with self.composition.channel_factory() as channel:
                document = channel.read_status()
        except GitOpsError:
            raise QueryError("ui-observation-unavailable", 503) from None
        if not isinstance(document, Mapping):
            raise QueryError("ui-controller-absent", 404)
        entry = (document.get("envs") or {}).get(env)
        if not isinstance(entry, Mapping):
            raise QueryError("ui-sync-target-unknown", 404)
        return document, entry

    @staticmethod
    def _refs(document: Mapping[str, Any]) -> list[dict[str, str]]:
        refs: list[dict[str, str]] = []
        sources = document.get("sources") or {}
        if not isinstance(sources, Mapping):
            return refs
        for source, value in sorted(sources.items()):
            if not isinstance(source, str) or not isinstance(value, Mapping):
                continue
            found = value.get("refs") or {}
            if not isinstance(found, Mapping):
                continue
            for ref, commit in sorted(found.items()):
                # Composition status uses full Git ref names. Promotion takes
                # a branch name and the controller refuses a tag.
                branch = ref.removeprefix("refs/heads/") if isinstance(ref, str) else ""
                if branch == ref and ref.startswith("refs/"):
                    continue
                if (
                    isinstance(branch, str)
                    and isinstance(commit, str)
                    and _REF.fullmatch(branch)
                    and _SHA.fullmatch(commit)
                ):
                    refs.append({"source": source, "branch": branch, "commit": commit})
        return refs

    @staticmethod
    def _promotable(document: Mapping[str, Any], env: str) -> bool | None:
        controller = document.get("controller") or {}
        if not isinstance(controller, Mapping):
            return None
        rules = controller.get("environments") or []
        for rule in rules:
            if isinstance(rule, Mapping) and rule.get("name") == env:
                return rule.get("promote") is True
            if rule == env:
                # Composition status currently lists names without policy.
                return None
        return False

    def options(self, env: str) -> dict[str, Any]:
        document, entry = self._read(env, "inspect")
        refs = self._refs(document)
        policy = self._promotable(document, env)
        promotable = policy is True and bool(refs)
        pending = entry.get("state") == "approval-required"
        plan_hash = entry.get("plan_hash")
        approval = (
            pending and isinstance(plan_hash, str) and bool(_HASH.fullmatch(plan_hash))
        )
        stopped = entry.get("state") == "stopped" and entry.get("reason") == "idle-stop"
        declared = self._declared_stop(document, env)
        owner_stopped = entry.get("state") == "stopped" and entry.get("reason") in (
            "declared",
            "requested",
        )
        chart = self._chart(document, env)  # 0.134.0: never scaled by Piceli
        can_stop = (
            self._named(document, env)
            and not owner_stopped
            and not declared
            and not chart
        )
        can_start = owner_stopped and not declared and not chart
        revision = entry.get("revision") or {}
        summary = {
            "namespace": entry.get("namespace")
            if isinstance(entry.get("namespace"), str)
            else None,
            "revision": {
                name: commit
                for name, commit in revision.items()
                if isinstance(name, str)
                and isinstance(commit, str)
                and _SHA.fullmatch(commit)
            }
            if isinstance(revision, Mapping)
            else {},
            "components": sorted(
                name
                for name in (entry.get("components") or {})
                if isinstance(name, str)
            )
            if isinstance(entry.get("components"), Mapping)
            else [],
        }
        return {
            "env": env,
            "promote": {
                "allowed": promotable,
                "reason": (
                    None
                    if promotable
                    else "gitops-promote-not-allowed"
                    if policy is False
                    else "ui-observation-unavailable"
                ),
            },
            "approve": {
                "allowed": approval,
                "reason": None if approval else "ui-plan-stale",
            },
            "wake": {
                "allowed": stopped,
                "reason": None if stopped else "ui-operation-unavailable",
            },
            # Added in 0.14.7: stop and start a named environment.
            "stop": {
                "allowed": can_stop,
                "reason": None
                if can_stop
                else "gitops-env-stop-unsupported"
                if chart
                else "gitops-env-stop-declared"
                if declared
                else "ui-operation-unavailable",
            },
            "start": {
                "allowed": can_start,
                "reason": None
                if can_start
                else "gitops-env-stop-unsupported"
                if chart
                else "gitops-env-stop-declared"
                if declared
                else "ui-operation-unavailable",
            },
            "refs": refs if promotable else [],
            "plan_hash": plan_hash if approval else None,
            # Added in 0.14.6: the pending plan's changes, for this hash only.
            "pending_plan": _pending_plan(entry.get("pending_plan"), plan_hash)
            if approval
            else None,
            "summary": summary,
            "stopped_since": entry.get("stopped_at")
            if stopped and isinstance(entry.get("stopped_at"), str)
            else None,
        }

    @staticmethod
    def _rule(document: Mapping[str, Any], env: str) -> Mapping[str, Any] | None:
        controller = document.get("controller") or {}
        rules = (
            controller.get("environments") if isinstance(controller, Mapping) else None
        )
        for rule in rules if isinstance(rules, list) else []:
            if isinstance(rule, Mapping) and rule.get("name") == env:
                return rule
        return None

    def _named(self, document: Mapping[str, Any], env: str) -> bool:
        """Whether ``env`` is a named environment of the composition (not a branch)."""
        return self._rule(document, env) is not None

    def _declared_stop(self, document: Mapping[str, Any], env: str) -> bool:
        rule = self._rule(document, env)
        return rule is not None and rule.get("stopped") is True

    def _chart(self, document: Mapping[str, Any], env: str) -> bool:
        """Whether ``env`` installs a Helm chart (0.134.0)."""
        rule = self._rule(document, env)
        return rule is not None and bool(rule.get("chart"))

    def stop(self, env: str) -> dict[str, str]:
        """Ask the controller to stop named environment ``env`` (``piceli env stop``)."""
        return self._stop_or_start(env, start=False)

    def start(self, env: str) -> dict[str, str]:
        """Ask the controller to start ``env`` again (``piceli env start``)."""
        return self._stop_or_start(env, start=True)

    def _stop_or_start(self, env: str, *, start: bool) -> dict[str, str]:
        if not _NAME.fullmatch(env):
            raise QueryError("ui-invalid-request", 422)
        self.composition._authorize("deploy")
        try:
            with self.composition.channel_factory() as channel:
                document = channel.read_status() or {}
                entry = (document.get("envs") or {}).get(env)
                if not isinstance(entry, Mapping) or not self._named(document, env):
                    raise QueryError("ui-sync-target-unknown", 404)
                if self._declared_stop(document, env):
                    raise QueryError("gitops-env-stop-declared", 409)
                if self._chart(document, env):
                    raise QueryError("gitops-env-stop-unsupported", 409)
                stopped = entry.get("state") == "stopped" and entry.get("reason") in (
                    "declared",
                    "requested",
                )
                if stopped != start:
                    raise QueryError("ui-plan-stale", 409)
                key, body = stop_request(env, start=start, via="ui")
                channel.add_request(key, body)
        except GitOpsError:
            raise QueryError("ui-operation-unavailable", 409) from None
        return {
            "state": "requested",
            "env": env,
            "action": "start" if start else "stop",
        }

    def promote(self, env: str, branch: str, commit: str) -> dict[str, str]:
        if not _REF.fullmatch(branch) or not _SHA.fullmatch(commit):
            raise QueryError("ui-invalid-request", 422)
        self.composition._authorize("deploy")
        try:
            with self.composition.channel_factory() as channel:
                document = channel.read_status()
                if not isinstance(document, Mapping) or not isinstance(
                    (document.get("envs") or {}).get(env), Mapping
                ):
                    raise QueryError("ui-plan-stale", 409)
                policy = self._promotable(document, env)
                if policy is False:
                    raise QueryError("gitops-promote-not-allowed", 409)
                if policy is None:
                    raise QueryError("ui-observation-unavailable", 503)
                if {"branch": branch, "commit": commit} not in [
                    {"branch": item["branch"], "commit": item["commit"]}
                    for item in self._refs(document)
                ]:
                    raise QueryError("ui-plan-stale", 409)
                key, body = promote_request(f"{branch}@{commit}", env)
                channel.add_request(key, body)
        except GitOpsError:
            raise QueryError("ui-operation-unavailable", 409) from None
        return {"state": "requested", "env": env, "branch": branch, "commit": commit}

    def approve(self, env: str, plan_hash: str) -> dict[str, str]:
        if not _HASH.fullmatch(plan_hash):
            raise QueryError("ui-invalid-request", 422)
        self.composition._authorize("deploy")
        try:
            with self.composition.channel_factory() as channel:
                document = channel.read_status() or {}
                entry = (document.get("envs") or {}).get(env)
                if (
                    not isinstance(entry, Mapping)
                    or entry.get("state") != "approval-required"
                    or entry.get("plan_hash") != plan_hash
                ):
                    raise QueryError("ui-plan-stale", 409)
                key, body = approve_request(env, plan_hash, via="ui")
                channel.add_request(key, body)
        except GitOpsError:
            raise QueryError("ui-operation-unavailable", 409) from None
        return {"state": "requested", "env": env, "plan_hash": plan_hash}

    def wake(self, env: str) -> dict[str, str]:
        self.composition._authorize("deploy")
        try:
            with self.composition.channel_factory() as channel:
                document = channel.read_status() or {}
                entry = (document.get("envs") or {}).get(env)
                if (
                    not isinstance(entry, Mapping)
                    or entry.get("state") != "stopped"
                    or entry.get("reason") != "idle-stop"
                ):
                    raise QueryError("ui-plan-stale", 409)
                key, body = sync_request(env)
                channel.add_request(key, body)
        except GitOpsError:
            raise QueryError("ui-sync-unavailable", 409) from None
        return {"state": "requested", "env": env}
