"""The request: the one document a person reads and signs.

An agent chose everything in the input, so the request differs from the plan
text of ``piceli apply``:

* **What the agent sent is shown**, private-looking or not. Hiding a value by
  the name of its field would let the agent choose what nobody sees.
* **What the cluster holds stays hidden** where it is private, and the request
  never says whether a hidden value is the one the agent sent. The agent may
  carry the request, so it must not be able to test a guess.
* **Nothing is shortened or left out.**
* **What is shown is what is planned.** :func:`build` compares each object the
  agent sent with the one in the plan, and refuses any difference that is not
  one of the few that Piceli itself makes (:func:`_same`).

:func:`encode` gives the bytes to sign; :func:`decode` accepts only bytes that
:func:`encode` would write, with exactly the fields listed here. So everything
in a signed request is something ``piceli approve`` knows how to show.

This module is pure: no I/O.
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterator, Mapping, Sequence
from datetime import UTC, datetime
from typing import Any

from piceli.approval.keys import ApprovalError
from piceli.bounds import strict_json, timestamp
from piceli.k8s.manifests import Manifests, pointer_token
from piceli.k8s.ops.content_digest import (
    CONFIG_DIGEST_ANNOTATION,
    ROLL_ON_CHANGE_ANNOTATION,
    ROLLED_KINDS,
    SECRET_DIGEST_ANNOTATION,
)
from piceli.k8s.ops.discovery import shown_manifest
from piceli.k8s.ops.expect_ready import EXPECT_READY_ANNOTATION
from piceli.k8s.ops.secret_versions import (
    PRIVATE_VALUE,
    pointer_parts,
    replace_pointer,
)

SCHEMA = "piceli.approval-request.v1"
#: Instead of a private value the cluster holds.
HIDDEN = "<hidden>"
_REDACTED = "<redacted>"
_ID = re.compile(r"[0-9a-f]{32}")
_HASH = re.compile(r"[0-9a-f]{64}")

#: Every field of a request, and its type.
FIELDS: Mapping[str, type] = {
    "schema": str,
    "id": str,
    "server": str,
    "name": str,
    "context": str,
    "cluster_id": str,
    "namespace": str,
    "release": str,
    "intent": str,
    "plan_hash": str,
    "created_at": str,
    "expires_at": str,
    "options": dict,
    "changes": list,
    "unchanged": list,
    "left_out": list,
    "kept": list,
    "drift": list,
}
OPTIONS = ("adopt", "replace", "prune", "update_secret", "skip_hooks")
#: Every field of one entry of ``changes``.
ENTRY_FIELDS = frozenset(
    {"operation", "api_version", "kind", "name", "cluster_scoped", "object", "fields"}
    | {"hidden", "maybe_unchanged", "follows_secrets", "notes"}
)
FIELD_FIELDS = frozenset({"path", "op", "before", "after"})
NOTES = frozenset(
    {"adoption", "replace", "removes", "metadata_only", "updates_secret"}
    | {"expected_not_ready"}
)
_OURS = frozenset({CONFIG_DIGEST_ANNOTATION, SECRET_DIGEST_ANNOTATION})
_FOLLOWS = "/spec/template/metadata/annotations/" + pointer_token(
    SECRET_DIGEST_ANNOTATION
)
_OPERATIONS = frozenset({"create", "apply", "adopt", "replace", "delete"})


def _key(resource: Mapping[str, Any]) -> tuple[str, str, str]:
    return resource["api_version"], resource["kind"], resource["name"]


def build(
    result: Any,
    given: Manifests | None,
    *,
    request_id: str,
    server: str,
    name: str,
    context: str,
    options: Mapping[str, Any],
    created_at: datetime,
) -> dict[str, Any]:
    """The request for the plan ``result``; ``given`` is the agent's input
    (``None`` for a rollback, which sends nothing new)."""
    plan = result.plan
    report = result.to_dict()
    sent = (
        {
            (item["apiVersion"], item["kind"], item["metadata"]["name"]): (item, values)
            for item, values in given.complete()
        }
        if given is not None
        else {}
    )
    scaled = {_key(item["resource"]) for item in report["autoscaled"]}
    if given is not None:
        _check_planned(sent, plan["actions"], scaled)
    diffs = {_key(item["resource"]): item for item in report["diffs"]}
    changes: list[dict[str, Any]] = []
    unchanged: list[str] = []
    for action, planned in zip(report["actions"], plan["actions"], strict=True):
        key = _key(planned["resource"])
        entry = _entry(action, planned, sent.get(key), diffs.get(key), key in scaled)
        if entry is None:
            # In a rollback, a Secret left alone may be one whose value changed
            # since: saying which would tell the agent.
            if given is not None or action["kind"] != "Secret":
                unchanged.append(
                    f"{action['kind']}/{action['name']}"
                    + (
                        " (expected not ready)"
                        if action.get("expected_not_ready")
                        else ""
                    )
                )
        else:
            changes.append(entry)
    return {
        "schema": SCHEMA,
        "id": request_id,
        "server": server,
        "name": name,
        "context": context,
        "cluster_id": plan["target"]["cluster_id"],
        "namespace": plan["target"]["namespace"],
        "release": result.release,
        "intent": result.intent,
        "plan_hash": result.plan_hash,
        "created_at": created_at.astimezone(UTC).isoformat(),
        "expires_at": result.expires_at,
        "options": {key: options[key] for key in OPTIONS if options.get(key)},
        "changes": changes,
        "unchanged": sorted(unchanged),
        "left_out": sorted((*given.left_out, *given.never_run)) if given else [],
        "kept": sorted(
            f"{item['kind']}/{item['name']}"
            for item in (*report.get("dropped", ()), *report["kept_orphaned"])
        ),
        "drift": [
            {
                "object": f"{item['resource']['kind']}/{item['resource']['name']}",
                "managers": list(item["managers"]),
            }
            for item in report["drift"]
        ],
    }


def _check_planned(
    sent: Mapping[tuple[str, str, str], tuple[dict[str, Any], dict[str, Any]]],
    actions: Sequence[Mapping[str, Any]],
    autoscaled: set[tuple[str, str, str]],
) -> None:
    """Refuse a plan that holds anything but what the agent sent.

    :raises ApprovalError: ``approval-plan-differs``.
    """
    planned = {
        _key(action["resource"]): action["manifest"]
        for action in actions
        if action["operation"] != "delete"
    }
    different = [
        key
        for key in sorted({*sent, *planned})
        if key not in sent
        or key not in planned
        or not _same(*sent[key], planned[key], replicas=key not in autoscaled)
    ]
    if different:
        raise ApprovalError(
            "approval-plan-differs",
            "the plan does not hold exactly what was sent, so a person could not "
            "read what they approve: "
            + ", ".join(f"{kind}/{name}" for _, kind, name in different),
        )


def _same(
    sent: Mapping[str, Any],
    private: Mapping[str, Any],
    planned: Mapping[str, Any],
    *,
    replicas: bool,
) -> bool:
    """Whether ``planned`` is ``sent``, private values aside, but for what
    Piceli writes itself: the digests on a pod template, no mark that turns
    them off, and with ``replicas`` false the number an autoscaler decides."""
    sides = []
    for manifest, marks in (
        (sent, list(private.values())),
        (planned, [PRIVATE_VALUE, _REDACTED]),
    ):
        masked = json.loads(json.dumps(manifest))
        for pointer in private:
            if _at(masked, pointer) not in marks:
                return False
            replace_pointer(masked, pointer, _REDACTED)
        sides.append(shown_manifest(masked))
    for side in sides:
        for metadata, ours in (
            (
                side.get("metadata", {}),
                # Instructions the release takes off the object; the second is
                # shown as the change's ``expected_not_ready`` note.
                {ROLL_ON_CHANGE_ANNOTATION, EXPECT_READY_ANNOTATION},
            ),
            (
                _pod_template(side).get("metadata") or {},
                _OURS,
            ),
        ):
            left = {
                key: item
                for key, item in (metadata.get("annotations") or {}).items()
                if key not in ours
            }
            metadata.pop("annotations", None)
            if left:
                metadata["annotations"] = left
        if not replicas:
            side.get("spec", {}).pop("replicas", None)
    return bool(sides[0] == sides[1])


def _at(value: Any, pointer: str) -> Any:
    for part in pointer_parts(pointer):
        try:
            value = value[int(part)] if isinstance(value, list) else value[part]
        except (KeyError, IndexError, ValueError, TypeError):
            return None
    return value


def _seal(value: Any) -> Any:
    """``value`` without the digests Piceli writes on a pod template: one of a
    guessed Secret, next to the live one, would tell whether the guess is right.
    """
    if isinstance(value, Mapping):
        return {
            key: HIDDEN if key in _OURS else _seal(item) for key, item in value.items()
        }
    if isinstance(value, list):
        return [_seal(item) for item in value]
    return value


def _pod_template(manifest: Mapping[str, Any]) -> dict[str, Any]:
    """The pod template on which Piceli writes its digests, or ``{}``."""
    if manifest.get("apiVersion") != "apps/v1" or (
        manifest.get("kind") not in ROLLED_KINDS
    ):
        return {}
    found = (manifest.get("spec") or {}).get("template")
    return found if isinstance(found, dict) else {}


def _entry(
    action: Mapping[str, Any],
    planned: Mapping[str, Any],
    sent: tuple[dict[str, Any], dict[str, Any]] | None,
    diff: Mapping[str, Any] | None,
    autoscaled: bool,
) -> dict[str, Any] | None:
    """One change, or ``None`` for an object that certainly stays as it is."""
    operation = action["operation"]
    private = sent[1] if sent is not None else {}
    # Piceli's own digest of the Secrets the pods read: a change of it would
    # tell that a value differs. Only there; anywhere else it is just a field.
    template = _pod_template(planned["manifest"])
    follows_secrets = SECRET_DIGEST_ANNOTATION in (
        (template.get("metadata") or {}).get("annotations") or {}
    )
    fields = [
        dict(item)
        for item in (diff or {}).get("changes", ())
        if not (follows_secrets and item["path"] == _FOLLOWS)
    ]
    rolled = (
        planned["manifest"].get("apiVersion") == "apps/v1"
        and action["kind"] in ROLLED_KINDS
    )
    # The live side always: a Deployment's ReplicaSets and pods hold them too.
    for item in fields:
        ours = item["path"].rpartition("/")[2] in {pointer_token(key) for key in _OURS}
        for side in ("before", "after") if rolled else ("before",):
            if item[side] is not None:
                item[side] = HIDDEN if ours else _seal(item[side])
    hidden = sorted((diff or {}).get("not_compared", ())) if sent is None else []
    is_secret = action["kind"] == "Secret"
    # Whether these really change depends on a value only the cluster knows.
    unsure = operation in {"no-op", "apply"} and (
        (is_secret and sent is not None)
        or (not fields and (bool(private) or bool(hidden) or follows_secrets))
    )
    if operation == "no-op":
        if not unsure:
            return None
        operation = "apply"
    entry: dict[str, Any] = {
        "operation": operation,
        "api_version": planned["resource"]["api_version"],
        "kind": action["kind"],
        "name": action["name"],
    }
    if action.get("cluster_scoped"):
        entry["cluster_scoped"] = True
    notes = {key: action[key] for key in NOTES if action.get(key)}
    if is_secret and unsure:
        notes["updates_secret"] = True
    if notes:
        entry["notes"] = notes
    if unsure:
        entry["maybe_unchanged"] = True
    if follows_secrets and operation == "apply":
        entry["follows_secrets"] = True
    if operation == "delete":
        return entry
    whole = sent[0] if sent is not None else planned["manifest"]
    if rolled:
        whole = _seal(whole)
    if autoscaled and "replicas" in (whole.get("spec") or {}):
        # What is written is the number the autoscaler chose, not the one sent.
        spec = {k: v for k, v in whole["spec"].items() if k != "replicas"}
        if "replicas" in planned["manifest"]["spec"]:
            spec["replicas"] = planned["manifest"]["spec"]["replicas"]
        whole = {**whole, "spec": spec}
    if operation in {"create", "replace"}:
        entry["object"] = whole
        if sent is None and (found := sorted(_redacted(whole))):
            entry["hidden"] = found
        return entry
    entry["fields"] = [
        {
            "path": item["path"],
            "op": item["op"],
            "before": _hide(item["before"]),
            "after": item["after"] if sent is not None else _hide(item["after"]),
        }
        for item in fields
    ] + [
        {"path": pointer, "op": "replace", "before": HIDDEN, "after": value}
        for pointer, value in sorted(private.items())
    ]
    if hidden:
        entry["hidden"] = hidden
    if sent is not None and any(
        f"{item['path']}{inner}" not in private
        for item in fields
        for inner in _redacted(item["after"])
    ):
        # The difference hides something that is not listed above: show it all.
        entry["object"] = whole
    return entry


def _redacted(value: Any, pointer: str = "") -> Iterator[str]:
    """Where ``value`` holds the mark of a hidden value."""
    if isinstance(value, Mapping):
        for key, item in value.items():
            yield from _redacted(item, f"{pointer}/{pointer_token(str(key))}")
    elif isinstance(value, list):
        for index, item in enumerate(value):
            yield from _redacted(item, f"{pointer}/{index}")
    elif value == _REDACTED:
        yield pointer


def _hide(value: Any) -> Any:
    if isinstance(value, Mapping):
        return {key: _hide(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_hide(item) for item in value]
    return HIDDEN if value == _REDACTED else value


def encode(request: Mapping[str, Any]) -> bytes:
    """The exact bytes of a request: what is stored, shown and signed."""
    return (
        json.dumps(
            request, sort_keys=True, indent=1, ensure_ascii=True, allow_nan=False
        )
        + "\n"
    ).encode()


def decode(data: bytes) -> dict[str, Any]:
    """The request in ``data``; refuses anything :func:`encode` would not write.

    :raises ApprovalError: ``approval-request-invalid``.
    """
    try:
        value = strict_json(data.decode("ascii"))
        _check(value)
        if encode(value) != data:
            raise ValueError
    except (ValueError, KeyError, TypeError, AttributeError, RecursionError):
        raise ApprovalError(
            "approval-request-invalid",
            "this is not a request made by `piceli mcp` of this Piceli version",
        ) from None
    return dict(value)


def _strings(value: Sequence[Any]) -> bool:
    return all(isinstance(item, str) for item in value)


def _check(value: Any) -> None:
    if not isinstance(value, dict) or set(value) != set(FIELDS):
        raise ValueError
    if any(type(value[key]) is not kind for key, kind in FIELDS.items()):
        raise ValueError
    if (
        value["schema"] != SCHEMA
        or not _ID.fullmatch(value["id"])
        or not _ID.fullmatch(value["server"])
        or not _HASH.fullmatch(value["plan_hash"])
        or value["intent"] not in {"apply", "rollback"}
        or not set(value["options"]) <= set(OPTIONS)
        or not all(_strings(value[key]) for key in ("unchanged", "left_out", "kept"))
    ):
        raise ValueError
    timestamp(value["created_at"], allow_future=True)
    timestamp(value["expires_at"], allow_future=True)
    for item in value["drift"]:
        if set(item) != {"object", "managers"} or not _strings(item["managers"]):
            raise ValueError
    for entry in value["changes"]:
        if (
            not set(entry) <= ENTRY_FIELDS
            or entry["operation"] not in _OPERATIONS
            or not _strings([entry["api_version"], entry["kind"], entry["name"]])
            or not set(entry.get("notes", {})) <= NOTES
            or not _strings(entry.get("hidden", []))
            or any(set(item) != FIELD_FIELDS for item in entry.get("fields", []))
        ):
            raise ValueError


def expired(request: Mapping[str, Any], now: datetime) -> bool:
    return timestamp(request["expires_at"], allow_future=True) <= now
