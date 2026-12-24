"""Plan, approve and apply (or destroy) an :class:`~piceli.infra.Infrastructure`.

One command holds the state directory's lock from start to end
(:func:`workspace`): it renders ``main.tf.json`` and the lock file, runs
``tofu init -lockfile=readonly`` (pinned providers, verified hashes), then
``tofu plan -json -out=FILE`` and ``tofu show -json FILE``.

The plan hash is ``sha256`` of the rendered configuration (with its lock
file), the operation (``apply`` or ``destroy``) and the plan JSON without
its timestamp. Approving runs a fresh plan and applies that plan file only
when its hash is the approved one (``infra-plan-changed`` otherwise), so
what runs is exactly what was reviewed, also after drift at the provider.

Ownership: Piceli only changes or deletes a resource it created. Before an
apply, the addresses the plan creates are added to the ledger
(``inventory.json`` ``created``); a plan that would update, replace or
delete a resource that is not in the ledger, or whose labels are not
``piceli.io/managed-by=piceli`` and ``piceli.io/infra=<name>``, is refused
(``infra-foreign-resource``) before anything runs. A resource type that
carries no labels (``Provider.ledger_owned``: Porkbun records) is owned by
the ledger alone.

Adopted DNS records (0.131.0): a record declared with ``DnsRecord(adopt=)``
that already exists is imported instead of created. The plan runs once
without it; for the records the provider finds
(:meth:`Provider.find_adoptions`) it runs again with an OpenTofu ``import``
block each, so importing and changing them is part of the plan that is
approved and applied. The plan's ``adopt`` lists each with its current and
new value, and the plan hash covers it. The ledger owns them only after the
apply: until then ``inventory.json`` names them under ``adopting`` with
their ids, so an apply that died half way leaves records the next plan still
recognises (same address, same id), and nothing else.

Checks: after ``tofu plan``, each provider may check what the plan needs and
OpenTofu cannot see (:meth:`Provider.plan_check`: Porkbun's API access for
each domain the plan changes). A check that fails fails the plan; whether
each one ran is in the plan's ``checks``, outside the hash.

User data: a server's :class:`~piceli.infra.machines.model.UserData` is
loaded only when the plan creates (or replaces) that server. The plan runs
once without it; if it creates such a server, the secret goes into
``TF_VAR_user_data_<server>`` and the plan runs again (a missing secret is
``infra-user-data-missing``). The plan shows the secret's name and a short
digest, which the plan hash covers; the value is redacted from every output.

S3 keys (0.25.0): a bucket's ``S3Key`` pairs are listed in the plan's
``s3_keys`` (name, bucket, access, action, what limits them; never a
value). A declaration with key pairs needs an encrypted, enforced state
(``infra-state-unencrypted``). After an apply, also a partial one, each pair
is stored as its local credential and a removed one deleted; a plan stores
again a pair the state holds and the store does not
(:mod:`piceli.infra.machines.keys`); their ids (access key ids) are never
reported.

A server whose image changes (0.26.2): with ``Server(on_image_change=
"replace")`` the plan replaces it (``-replace=ADDRESS``, planned again),
destroyed first, then created on its persistent port with the current user
data. With the default ``"rebuild"`` the provider updates the image in
place; for a server with user data the plan carries a warning (the rebuilt
server boots with its original user data), which never blocks it.
``plan(ws, replace=[SERVER])`` (``piceli infra replace``) replaces a server
on request. The servers replaced either way are the plan's ``replaced``,
which the plan hash covers.

Partial applies: ``tofu apply -json`` prints an ``apply_complete`` line per
finished change. When the apply fails after one of them, the error carries
``partially_applied``, what was applied (address, action, the provider's id)
and what was not; the next plan shows what remains.

Importing this module is side-effect free.
"""

from __future__ import annotations

import hashlib
import json
import time
from collections.abc import Callable, Collection, Iterator, Mapping, Sequence
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, field
from dataclasses import replace as with_fields
from pathlib import Path
from typing import Any

from piceli.infra.machines.images import unstage_images
from piceli.infra.machines.model import (
    INFRA_LABEL,
    MANAGED_BY,
    InfraError,
    Infrastructure,
)
from piceli.infra.machines.provider import Prices, Provider
from piceli.infra.machines.render import Rendered, render, user_data_variable
from piceli.infra.machines.state import (
    encryption_env,
    locked,
    read_record,
    state_dir,
    write_record,
)
from piceli.infra.machines.tofu import Tofu, TofuResult, locate

__all__ = ["InfraPlan", "Workspace", "apply", "plan", "workspace"]

INVENTORY = "inventory.json"
#: ``inventory.json``: the records an apply is taking over, address -> id.
ADOPTING = "adopting"
BACKEND = "backend.json"
CONFIG = "main.tf.json"
LOCK = ".terraform.lock.hcl"
#: The redacted output of the last failed ``tofu <command>``.
TOFU_LOG = "tofu-{}.log"
INVENTORY_SCHEMA = "piceli.infra.inventory.v1"
PLAN_SCHEMA = "piceli.infra.plan.v1"
#: Plan JSON keys that change between two identical plans.
VOLATILE = ("timestamp",)
#: Plan JSON lists whose order changes between two identical plans.
UNORDERED = ("relevant_attributes",)


@dataclass
class Workspace:
    """A locked state directory with a located ``tofu`` and its environment."""

    infra: Infrastructure
    directory: Path
    tofu: Tofu
    rendered: Rendered
    env: dict[str, str]
    tokens: dict[str, str] = field(default_factory=dict)
    #: Server address -> its user data, once a plan that creates it loaded it.
    user_data: dict[str, str] = field(default_factory=dict, repr=False)

    def run(
        self, *args: str, timeout: float = 1800, redacted: bool = True
    ) -> TofuResult:
        extra: dict[str, Any] = {} if redacted else {"redacted": False}
        return self.tofu.run(
            list(args), cwd=self.directory, env=self.env, timeout=timeout, **extra
        )

    def ledger(self) -> set[str]:
        return set(read_record(self.directory, INVENTORY).get("created") or ())


def _check(
    result: TofuResult, code: str, what: str, ws: Workspace, *, known: bool = True
) -> TofuResult:
    if result.code != 0:
        raise tofu_failure(result, code, what, ws, known=known)
    (ws.directory / TOFU_LOG.format(what)).unlink(missing_ok=True)
    return result


def tofu_failure(
    result: TofuResult,
    code: str,
    what: str,
    ws: Workspace,
    *,
    known: bool = True,
    secrets: Sequence[str] = (),
) -> InfraError:
    """The error of a failed ``tofu`` run: it names the resources or data
    sources it failed on (``failed_on``) and keeps the whole output, redacted,
    in ``tofu-<what>.log`` in the state directory (``tofu_log``)."""
    from piceli.infra.machines.tofu import redact

    diagnostics = [redact(line, secrets) for line in result.diagnostics()]
    failed_on: list[str] = []
    for error in result.errors():
        address = error.get("address")
        if address and address not in failed_on:
            failed_on.append(address)
    log = ws.directory / TOFU_LOG.format(what)
    _write(log, redact(result.log_text(), secrets))
    fields: dict[str, Any] = {"failed_on": failed_on, "tofu_log": str(log)}
    error = (_known(ws, diagnostics) if known else None) or InfraError(
        code,
        f"tofu {what} failed"
        + (f" on {', '.join(failed_on)}" if failed_on else "")
        + f" (its full output: {log})",
        diagnostics,
    )
    error.fields.update(fields)
    return error


def _known(ws: Workspace | None, diagnostics: list[str]) -> InfraError | None:
    """The registered code a provider gives a refusal it knows (Porkbun's API access)."""
    for provider in ws.infra.providers() if ws is not None else ():
        known = provider.known_error(diagnostics)
        if known is not None:
            return known
    return None


@contextmanager
def workspace(infra: Infrastructure, *, tofu: str | None = None) -> Iterator[Workspace]:
    """Lock the state directory, render the configuration and ``tofu init``.

    A provider credential that lacks a part (one part of a key pair) is
    refused first (``infra-credential-incomplete``), before any API call."""
    from piceli.infra.machines.credential_parts import load_parts, require_complete
    from piceli.infra.machines.credentials import load_credential

    for provider in infra.providers():
        if provider.token_env() is not None and provider.credentials is not None:
            require_complete(provider.credentials, provider.name)
    directory = state_dir(infra.name, infra.state_dir)
    with locked(directory):
        binary = locate(tofu)
        assert infra.state_key is not None and infra.backend is not None
        passphrase = load_credential(infra.state_key, "state-key")
        env = encryption_env(passphrase)
        tokens: dict[str, str] = {}
        parts: list[str] = []
        for provider in infra.providers():
            variable = provider.token_env()
            if variable is not None and provider.credentials is not None:
                tokens[provider.name] = load_credential(
                    provider.credentials, "provider-token"
                )
                provided = provider.credential_env(
                    load_parts(provider.credentials, provider.name)
                )
                env.update(provided)
                parts.extend(provided.values())
        env.update(infra.backend.env())
        binary.secrets = [
            passphrase,
            *tokens.values(),
            *parts,
            *infra.backend.secrets(),
        ]
        backend = infra.backend.describe()
        recorded = read_record(directory, BACKEND)
        if recorded and recorded != backend:
            raise InfraError(
                "infra-backend-changed",
                "the state backend changed since the last command; move the state "
                "first (tofu init -migrate-state) or restore the declaration",
            )
        stray = sorted(
            item.name
            for pattern in (
                "*.tf",
                "*.tf.json",
                "*.tofu",
                "*.tofu.json",
                "*.tfvars",
                "*.tfvars.json",
            )
            for item in directory.glob(pattern)
            if item.name != CONFIG
        )
        if stray:
            # OpenTofu would load them with Piceli's configuration.
            raise InfraError(
                "infra-state-unexpected",
                "the state directory holds configuration Piceli did not write: "
                + ", ".join(stray),
            )
        rendered = render(infra)
        from piceli.infra.machines import keys

        if rendered.s3_keys or read_record(directory, keys.KEYS_RECORD):
            keys.require_encrypted(env)
            binary.secrets.extend(keys.known_values(infra, directory))
        _write(directory / CONFIG, rendered.config_text)
        _write(directory / LOCK, rendered.lock)
        ws = Workspace(infra, directory, binary, rendered, env, tokens)
        _check(
            ws.run("init", "-input=false", "-no-color", "-lockfile=readonly"),
            "infra-tofu-failed",
            "init",
            ws,
            known=False,
        )
        if not recorded:
            write_record(directory, BACKEND, backend)
        yield ws


def _write(path: Path, text: str) -> None:
    try:
        if path.read_text() == text:
            return
    except OSError:
        pass
    path.write_text(text)
    path.chmod(0o600)


@dataclass(frozen=True)
class Change:
    address: str
    actions: tuple[str, ...]
    provider: str | None
    kind: str
    name: str
    #: An existing DNS record this plan takes over (0.131.0).
    adopt: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "address": self.address,
            "actions": list(self.actions),
            "provider": self.provider,
            "kind": self.kind,
            "name": self.name,
            **({"adopt": True} if self.adopt else {}),
        }

    @property
    def action(self) -> str:
        if self.adopt:
            return "adopt"
        if self.actions in (("delete", "create"), ("create", "delete")):
            return "replace"
        return self.actions[0] if len(self.actions) == 1 else "+".join(self.actions)


@dataclass(frozen=True)
class InfraPlan:
    """A reviewed plan: its hash, its changes and the monthly estimate."""

    infra: str
    operation: str
    plan_hash: str
    config_digest: str
    changes: tuple[Change, ...]
    foreign: tuple[str, ...]
    estimate: dict[str, Any] | None
    tofu: str
    file: Path | None = None
    checks: tuple[dict[str, Any], ...] = ()
    #: The user data the plan passes: server, secret name, short digest.
    user_data: tuple[dict[str, str], ...] = ()
    #: The S3 key pairs: name, bucket, access, action, enforcement (0.25.0).
    s3_keys: tuple[dict[str, Any], ...] = ()
    #: The images Piceli uploads: name, action, from where, size, sha256 (0.25.3).
    images: tuple[dict[str, Any], ...] = ()
    #: Uploads an earlier run left at the cloud, deleted by the apply (not hashed).
    stale_images: tuple[dict[str, Any], ...] = ()
    #: Servers replaced on request or for a new image: server, why (0.26.2).
    replaced: tuple[dict[str, str], ...] = ()
    #: Existing DNS records the plan takes over: address, zone, name, type,
    #: id, current and new (content, ttl) (0.131.0).
    adopt: tuple[dict[str, Any], ...] = ()
    #: What the owner should know and that does not block the plan (not hashed).
    warnings: tuple[dict[str, str], ...] = ()
    #: The ``tofu show -json`` of a kept ``file`` (0.26.2; apply reads it
    #: once, never shown).
    document: dict[str, Any] | None = field(default=None, repr=False, compare=False)

    def to_dict(self) -> dict[str, Any]:
        body = {
            "schema": PLAN_SCHEMA,
            "infra": self.infra,
            "operation": self.operation,
            "plan_hash": self.plan_hash,
            "config_digest": self.config_digest,
            "changes": [change.to_dict() for change in self.changes],
            "summary": _summary(self.changes),
            "foreign": list(self.foreign),
            "estimate": self.estimate,
            "tofu": self.tofu,
            "checks": [dict(check) for check in self.checks],
            "user_data": [dict(item) for item in self.user_data],
        }
        if self.s3_keys:
            body["s3_keys"] = [dict(item) for item in self.s3_keys]
        if self.images:
            body["images"] = [dict(item) for item in self.images]
        if self.stale_images:
            body["stale_images"] = [dict(item) for item in self.stale_images]
        if self.replaced:
            body["replaced"] = [dict(item) for item in self.replaced]
        if self.adopt:
            body["adopt"] = [dict(item) for item in self.adopt]
        if self.warnings:
            body["warnings"] = [dict(item) for item in self.warnings]
        return body


def _summary(changes: tuple[Change, ...]) -> dict[str, int]:
    counts = {"create": 0, "update": 0, "replace": 0, "delete": 0}
    for change in changes:
        counts[change.action] = counts.get(change.action, 0) + 1
    return counts


def plan_hash(
    operation: str,
    rendered: Rendered,
    document: Mapping[str, Any],
    user_data: Sequence[Mapping[str, str]] = (),
    images: Sequence[Mapping[str, Any]] = (),
    replaced: Sequence[Mapping[str, str]] = (),
    adopt: Sequence[Mapping[str, Any]] = (),
) -> str:
    """The approval hash: configuration, operation, plan JSON (no timestamp),
    the digests of the user data it passes and the image uploads (0.25.3:
    where each is sent from, its size and sha256)."""
    stable = {k: v for k, v in document.items() if k not in VOLATILE}
    # OpenTofu lists these in map order, which changes from run to run.
    for key in UNORDERED:
        if isinstance(stable.get(key), list):
            stable[key] = sorted(
                stable[key], key=lambda item: json.dumps(item, sort_keys=True)
            )
    hashed: dict[str, Any] = {
        "operation": operation,
        "config": rendered.digest,
        "plan": stable,
    }
    if user_data:
        hashed["user_data"] = [dict(item) for item in user_data]
    if images:
        hashed["images"] = [dict(item) for item in images]
    if replaced:
        hashed["replaced"] = [dict(item) for item in replaced]
    if adopt:
        hashed["adopt"] = [dict(item) for item in adopt]
    body = json.dumps(
        hashed,
        sort_keys=True,
        separators=(",", ":"),
    )
    return "sha256:" + hashlib.sha256(body.encode()).hexdigest()


def _provider_of(ws: Workspace, address: str) -> Provider | None:
    owner = ws.rendered.resources.get(address)
    if owner is not None:
        return next((p for p in ws.infra.providers() if p.name == owner[0]), None)
    recorded = {
        item.get("address"): item.get("provider")
        for item in read_record(ws.directory, INVENTORY).get("resources") or ()
        if isinstance(item, dict)
    }
    name = recorded.get(address)
    return next((p for p in ws.infra.providers() if p.name == name), None)


def owned(
    ws: Workspace, address: str, before: Mapping[str, Any] | None, ledger: set[str]
) -> bool:
    """Whether Piceli created ``address`` and it carries this infrastructure's labels."""
    if address not in ledger or not isinstance(before, Mapping):
        return False
    provider = _provider_of(ws, address)
    if provider is None:
        return False
    type_ = address.split(".", 1)[0]
    if provider.ledger_owned(type_):
        # No labels to read (Porkbun records): the ledger alone owns it.
        return True
    found = provider.resource_labels(type_, before)
    return found.get(MANAGED_BY) == "piceli" and found.get(INFRA_LABEL) == ws.infra.name


def _ledger(ws: Workspace, document: Mapping[str, Any]) -> set[str]:
    """What Piceli owns: the ledger, and the adopted records an apply that
    died left in the state (``adopting``: same address and same id)."""
    ledger = ws.ledger()
    pending = read_record(ws.directory, INVENTORY).get(ADOPTING) or {}
    for item in document.get("resource_changes") or () if pending else ():
        change = item.get("change") or {}
        before = change.get("before")
        if (
            isinstance(before, Mapping)
            and "importing" not in change
            and str(before.get("id")) == pending.get(item.get("address"))
        ):
            ledger.add(str(item["address"]))
    return ledger


def _find_adoptions(
    ws: Workspace, document: Mapping[str, Any]
) -> dict[str, dict[str, str]]:
    """The existing records this plan takes over, by address."""
    found: dict[str, dict[str, str]] = {}
    for provider in ws.infra.providers():
        wanted = {
            address: current
            for address, current in ws.rendered.adopt.items()
            if ws.rendered.resources[address][0] == provider.name
        }
        if wanted:
            found.update(
                provider.find_adoptions(document, wanted, ws.tokens.get(provider.name))
            )
    return found


def _adopt_entries(
    ws: Workspace, document: Mapping[str, Any], found: Mapping[str, Mapping[str, str]]
) -> tuple[dict[str, Any], ...]:
    """The plan's ``adopt``: each record as OpenTofu read it, and as it will be.

    Refuses (``infra-dns-adopt-mismatch``) when OpenTofu read another content
    than the zone's list showed: the record changed in between."""
    changes = {
        str(item.get("address")): item.get("change") or {}
        for item in document.get("resource_changes") or ()
        if isinstance(item, dict)
    }
    entries: list[dict[str, Any]] = []
    for address, record in sorted(found.items()):
        provider = _provider_of(ws, address)
        assert provider is not None
        change = changes.get(address, {})
        before, after = change.get("before"), change.get("after")
        if (
            (change.get("importing") or {}).get("id") != record["import_id"]
            or not isinstance(before, Mapping)
            or not isinstance(after, Mapping)
            or provider.record_content(before) != record["content"]
        ):
            raise InfraError(
                "infra-dns-adopt-mismatch",
                f"the {record['type']} record to adopt at {record['name']} "
                f"({record['zone']}) changed while it was planned; plan again",
            )
        entries.append(
            {
                "address": address,
                **{key: record[key] for key in ("zone", "name", "type", "id")},
                "current": {"content": record["content"], "ttl": before.get("ttl")},
                # ``None``: an address known after the apply.
                "new": {
                    "content": provider.record_content(after),
                    "ttl": after.get("ttl"),
                },
            }
        )
    return tuple(entries)


def changes_of(
    ws: Workspace, document: Mapping[str, Any], adopting: Collection[str] = ()
) -> tuple[tuple[Change, ...], tuple[str, ...]]:
    """The plan's changes (no-ops left out) and the foreign resources it
    touches. ``adopting``: the addresses this plan adopts as declared."""
    ledger = _ledger(ws, document)
    changes: list[Change] = []
    foreign: list[str] = []
    for item in document.get("resource_changes") or ():
        if not isinstance(item, dict) or item.get("mode") != "managed":
            continue
        change = item.get("change") or {}
        actions = tuple(change.get("actions") or ())
        address = str(item.get("address"))
        # Only ever kept or changed in place: anything else stays foreign.
        adopted = address in adopting and actions in (("no-op",), ("update",))
        if not adopted and actions in ((), ("no-op",), ("read",)):
            continue
        owner = ws.rendered.resources.get(address)
        provider = _provider_of(ws, address)
        changes.append(
            Change(
                address,
                actions,
                provider.name if provider else None,
                owner[1] if owner else "unknown",
                owner[2] if owner else address,
                adopt=adopted,
            )
        )
        if (
            actions != ("create",)
            and not adopted
            and not owned(ws, address, change.get("before"), ledger)
        ):
            foreign.append(address)
    changes.sort(key=lambda c: c.address)
    return tuple(changes), tuple(sorted(foreign))


def estimate(ws: Workspace) -> dict[str, Any] | None:
    """Monthly net prices of the declared servers and primary IPs, where known."""
    cache: dict[str, Prices | None] = {}
    items: list[dict[str, Any]] = []
    total = 0.0
    currency: str | None = None
    complete = True
    for server in ws.infra.servers:
        provider = server.provider
        if provider.name not in cache:
            cache[provider.name] = provider.prices(ws.tokens.get(provider.name))
        prices = cache[provider.name]
        assert server.location is not None
        value = prices.server(server.type, server.location) if prices else None
        lines = [("server", server.name, value)]
        for ip in server.primary_ips():
            lines.append(
                (
                    "ip",
                    ip.name,
                    prices.primary_ip(ip.kind, server.location) if prices else None,
                )
            )
        for kind, name, price in lines:
            items.append(
                {
                    "kind": kind,
                    "name": name,
                    "server": server.name,
                    "monthly_net": price,
                }
            )
            if price is None:
                complete = False
            else:
                total += price
                currency = currency or (prices.currency if prices else None)
    if not items or currency is None:
        return None
    return {
        "currency": currency,
        "monthly_net": round(total, 4),
        "complete": complete,
        "items": items,
    }


def _creates_with_user_data(ws: Workspace, document: Mapping[str, Any]) -> list[str]:
    """Server addresses with user data that the plan creates (or replaces)."""
    found: list[str] = []
    for item in document.get("resource_changes") or ():
        if not isinstance(item, dict):
            continue
        actions = (item.get("change") or {}).get("actions") or ()
        address = item.get("address")
        if address in ws.rendered.user_data and "create" in actions:
            found.append(str(address))
    return sorted(found)


#: The warning of a server rebuilt in place with its original user data.
REBUILD_WARNING = (
    "server {server} is rebuilt in place with its original user data (a spent "
    'bootstrap key?): use Server(on_image_change="replace") or piceli infra replace'
)


def _server_addresses(ws: Workspace) -> dict[str, str]:
    """Server name -> its OpenTofu address."""
    return {
        name: address
        for address, (_, kind, name) in ws.rendered.resources.items()
        if kind == "server"
    }


def _image_updates(ws: Workspace, document: Mapping[str, Any]) -> list[str]:
    """Servers the plan updates in place with another image (a rebuild)."""
    by_address = {v: k for k, v in _server_addresses(ws).items()}
    servers = {server.name: server for server in ws.infra.servers}
    found: list[str] = []
    for item in document.get("resource_changes") or ():
        if not isinstance(item, dict) or item.get("mode") != "managed":
            continue
        name = by_address.get(str(item.get("address")))
        change = item.get("change") or {}
        if name is None or tuple(change.get("actions") or ()) != ("update",):
            continue
        if servers[name].provider.server_image_changed(change):
            found.append(name)
    return sorted(found)


def _replace_args(ws: Workspace, names: Sequence[str]) -> list[str]:
    addresses = _server_addresses(ws)
    unknown = sorted(set(names) - set(addresses))
    if unknown:
        raise InfraError(
            "infra-server-unknown",
            f"{ws.infra.name} declares no server {', '.join(unknown)}",
        )
    return [f"-replace={addresses[name]}" for name in sorted(set(names))]


def _load_user_data(ws: Workspace, addresses: list[str]) -> bool:
    """Put each server's user data into OpenTofu's environment (``True``: new ones)."""
    from piceli.infra.machines.credentials import credential_present, load_credential

    loaded = False
    for address in addresses:
        if address in ws.user_data:
            continue
        server, secret = ws.rendered.user_data[address]
        if not credential_present(secret):
            raise InfraError(
                "infra-user-data-missing",
                f"this plan creates server {server}, which needs its user data; "
                f"store it first: piceli secrets user-data {secret} --file PATH",
            )
        value = load_credential(secret, "user-data")
        ws.user_data[address] = value
        ws.env["TF_VAR_" + user_data_variable(server)] = value
        loaded = True
    return loaded


def user_data_digest(value: str) -> str:
    """A short digest of user data: names it in a plan, never reveals it."""
    return "sha256:" + hashlib.sha256(value.encode()).hexdigest()[:16]


def _plan_document(ws: Workspace, args: list[str], file: Path) -> dict[str, Any]:
    _check(ws.run(*args), "infra-tofu-failed", "plan", ws)
    shown = _check(
        ws.run("show", "-json", str(file)), "infra-tofu-failed", "show", ws, known=False
    )
    try:
        document = json.loads(shown.stdout)
    except ValueError:
        raise InfraError(
            "infra-tofu-failed", "tofu show -json did not print a plan"
        ) from None
    if not isinstance(document, dict):
        raise InfraError("infra-tofu-failed", "tofu show -json did not print a plan")
    return document


def plan(
    ws: Workspace,
    *,
    destroy: bool = False,
    keep: Path | None = None,
    prices: bool = True,
    replace: Sequence[str] = (),
) -> InfraPlan:
    """Run ``tofu plan`` and return the reviewed plan (its file under ``keep``).

    ``replace`` names servers to replace on request (``-replace``)."""
    operation = "destroy" if destroy else "apply"
    if destroy and replace:
        raise InfraError("infra-invalid", "a destroy plan replaces nothing")
    requested = _replace_args(ws, replace)
    from piceli import tempfiles

    with (
        tempfiles.temporary_directory(
            "infra-plan", dir=ws.directory, hidden=True
        ) as work,
        ExitStack() as cleanup,
    ):
        file = work / "plan.tfplan"
        args = ["plan", "-input=false", "-json", "-out=" + str(file)]
        if destroy:
            args.append("-destroy")
        args += requested
        document = _plan_document(ws, args, file)
        from piceli.infra.machines import image_upload

        found = {} if destroy else _find_adoptions(ws, document)
        if found:
            # Existing records declared adopt=: imported, not created. Every
            # later plan below reads this configuration too.
            cleanup.callback(_write, ws.directory / CONFIG, ws.rendered.config_text)
            _write(
                ws.directory / CONFIG,
                ws.rendered.importing({a: r["import_id"] for a, r in found.items()}),
            )
            document = _plan_document(ws, args, file)
        if not destroy:
            # A half-made upload or a new sha256: the image is uploaded again.
            again = image_upload.replacements(ws, document)
            if again:
                args += [f"-replace={address}" for address in again]
                document = _plan_document(ws, args, file)
        replaced = [
            {"server": name, "why": "requested"} for name in sorted(set(replace))
        ]
        if not destroy:
            # A new image of a server declared on_image_change="replace":
            # replaced (destroyed first) rather than rebuilt in place.
            swap = [
                name
                for name in _image_updates(ws, document)
                if next(s for s in ws.infra.servers if s.name == name).on_image_change
                == "replace"
            ]
            if swap:
                args += _replace_args(ws, swap)
                document = _plan_document(ws, args, file)
                replaced += [{"server": n, "why": "its image changed"} for n in swap]
        replaced.sort(key=lambda item: item["server"])
        creates: list[str] = []
        if not destroy and ws.rendered.user_data:
            # Without the user data first: only a plan that creates the
            # server loads it, then plans again with it.
            creates = _creates_with_user_data(ws, document)
            if _load_user_data(ws, creates):
                document = _plan_document(ws, args, file)
                creates = _creates_with_user_data(ws, document)
                _load_user_data(ws, creates)
        user_data = tuple(
            {
                "server": ws.rendered.user_data[address][0],
                "secret": ws.rendered.user_data[address][1],
                "digest": user_data_digest(ws.user_data[address]),
            }
            for address in creates
        )
        adopt = _adopt_entries(ws, document, found)
        changes, foreign = changes_of(ws, document, found)
        images = () if destroy else image_upload.image_entries(ws, document)
        from piceli.infra.machines.keys import plan_entries

        s3_keys = plan_entries(ws, changes)
        if any(e["action"] == "keep" and not e["stored"] for e in s3_keys):
            # In the state but not stored (a failed store, a deleted file):
            # stored again from the state, nothing at the provider changes.
            from piceli.infra.machines.keys import store_keys
            from piceli.infra.machines.tofu import redact

            fresh_values = store_keys(ws)
            # Hashed as the approving run will see it: with them redacted.
            document = json.loads(redact(json.dumps(document), fresh_values))
            s3_keys = plan_entries(ws, changes)
        ledger = frozenset(_ledger(ws, document))
        checks: list[dict[str, Any]] = []
        for provider in ws.infra.providers():
            check_ = provider.plan_check(
                document, ws.tokens.get(provider.name), ledger=ledger
            )
            checks += [check_] if isinstance(check_, dict) else list(check_ or ())
        warnings = [
            {
                "server": name,
                "kind": "rebuild-reuses-user-data",
                "message": REBUILD_WARNING.format(server=name),
            }
            for name in _image_updates(ws, document)
            if any(s.name == name and s.user_data for s in ws.infra.servers)
        ]
        stale: list[dict[str, Any]] = []
        if images:
            check, stale = image_upload.stale_images(ws, document, images)
            checks.append(check)
        result = InfraPlan(
            ws.infra.name,
            operation,
            plan_hash(
                operation, ws.rendered, document, user_data, images, replaced, adopt
            ),
            ws.rendered.digest,
            changes,
            foreign,
            estimate(ws) if prices and not destroy else None,
            ws.tofu.version_text,
            checks=tuple(checks),
            user_data=user_data,
            s3_keys=s3_keys,
            images=images,
            stale_images=tuple(stale),
            replaced=tuple(replaced),
            adopt=adopt,
            warnings=tuple(warnings),
        )
        if keep is not None:
            target = keep / "plan.tfplan"
            file.replace(target)
            return with_fields(result, file=target, document=document)
        return result


def apply(
    ws: Workspace,
    approved: str,
    *,
    destroy: bool = False,
    say: Callable[[str], None] = lambda _: None,
    progress: Callable[[Mapping[str, Any]], None] = lambda _: None,
    replace: Sequence[str] = (),
) -> tuple[InfraPlan, dict[str, Any]]:
    """Plan again; apply that plan only if its hash is ``approved``.

    0.25.3: the images the plan uploads are uploaded first (``progress``
    gets each step: image, bytes sent, total, attempt) and adopted, then
    OpenTofu plans again and that plan, the approved one less the uploads,
    is applied (:mod:`piceli.infra.machines.image_upload`)."""
    from piceli import tempfiles
    from piceli.infra.machines import image_upload

    with tempfiles.temporary_directory(
        "infra-apply", dir=ws.directory, hidden=True
    ) as work:
        fresh = plan(ws, destroy=destroy, keep=work, replace=replace)
        if fresh.plan_hash != approved:
            raise InfraError(
                "infra-plan-changed",
                "the plan changed since it was approved (or the hash is wrong); "
                "review the new plan",
            )
        if fresh.foreign:
            raise InfraError(
                "infra-foreign-resource",
                "the plan would change or delete resources Piceli did not create: "
                + ", ".join(fresh.foreign),
            )
        record = read_record(ws.directory, INVENTORY)
        ledger = set(record.get("created") or ())
        creates = {c.address for c in fresh.changes if "create" in c.actions}
        record["created"] = sorted(ledger | creates)
        write_record(ws.directory, INVENTORY, record)
        assert fresh.file is not None
        file = fresh.file
        uploaded: list[dict[str, Any]] = []
        if fresh.images:
            assert fresh.document is not None
            try:
                image_upload.upload_images(
                    ws, fresh.document, fresh.images, say=say,
                    progress=progress, done=uploaded,
                )  # fmt: skip
            except InfraError as error:
                if uploaded:  # an earlier image is uploaded and adopted
                    error.fields.update(_adopted(uploaded, fresh.changes))
                raise
            finally:
                unstage_images(ws.directory)
            later = work / "after-upload"
            later.mkdir()
            second = plan(ws, keep=later, prices=False, replace=replace)
            image_upload.check_unchanged(
                fresh.changes,
                {item["address"] for item in fresh.images},
                second.changes,
            )
            if second.foreign:
                raise InfraError(
                    "infra-foreign-resource",
                    "the plan would change or delete resources Piceli did not "
                    "create: " + ", ".join(second.foreign),
                )
            if second.adopt != fresh.adopt:
                raise InfraError(
                    "infra-plan-changed",
                    "a DNS record to adopt changed during the image upload; "
                    "review the new plan",
                )
            assert second.file is not None
            file = second.file
        if fresh.adopt:
            # Not owned yet: what the state holds after the apply is.
            record = read_record(ws.directory, INVENTORY)
            record[ADOPTING] = {
                **(record.get(ADOPTING) or {}),
                **{item["address"]: item["id"] for item in fresh.adopt},
            }
            write_record(ws.directory, INVENTORY, record)
        say(f"applying {len(fresh.changes)} change(s) with tofu {ws.tofu.version_text}")
        result = ws.run("apply", "-input=false", "-json", str(file), timeout=3600)
        # 0.26.2: one read of the state for the S3 keys, the inventory and
        # the images in use (each read derives the state key: about 1 s).
        state, fresh_values, failed = _read_state(ws)
        if result.code == 0:
            (ws.directory / TOFU_LOG.format("apply")).unlink(missing_ok=True)
            if failed is not None:
                raise failed
            inventory = refresh_inventory(ws, prices=fresh.estimate, shown=state)
            if uploaded or image_upload.retired(ws):
                for image_id in image_upload.delete_retired(
                    ws, image_upload.in_use(_document_of(state))
                ):
                    say(f"deleted the replaced image {image_id}")
            if uploaded:
                inventory = {**inventory, "uploaded_images": uploaded}
            return fresh, inventory
        error = tofu_failure(
            result, "infra-apply-failed", "apply", ws, secrets=fresh_values
        )
        partial = progress_of(result, fresh.changes, hidden=lambda a: _hides_id(ws, a))
        _kept_adoptions(partial, fresh, _document_of(state))
        if uploaded:
            adopted = _adopted(uploaded, fresh.changes)
            if partial:
                partial["applied"] = adopted["applied"] + partial["applied"]
            else:
                partial = adopted
        error.fields.update(partial)
        try:
            refresh_inventory(ws, prices=fresh.estimate, shown=state)
        except InfraError:
            if not partial:
                raise
        raise error


def _kept_adoptions(
    partial: dict[str, Any], plan: InfraPlan, state: Mapping[str, Any]
) -> None:
    """Count a record adopted as it is as applied once the state holds it:
    OpenTofu prints no line for it (in place, for a partial apply)."""
    held = {
        item.get("address")
        for item in ((state.get("values") or {}).get("root_module") or {}).get(
            "resources"
        )
        or ()
    }
    ids = {item["address"]: item["id"] for item in plan.adopt}
    kept = [
        c.address
        for c in plan.changes
        if c.adopt and c.actions == ("no-op",) and c.address in held
    ]
    if not partial or not kept:
        return
    partial["applied"] += [
        {"address": a, "action": "adopt", "id": ids[a]} for a in kept
    ]
    partial["not_applied"] = [
        item for item in partial["not_applied"] if item["address"] not in kept
    ]


def _adopted(
    uploaded: Sequence[Mapping[str, Any]], changes: Sequence[Change]
) -> dict[str, Any]:
    """A partial apply whose applied part is the uploaded, adopted images."""
    addresses = {item["address"] for item in uploaded}
    return {
        "partially_applied": True,
        "applied": [
            {"address": item["address"], "action": "upload", "id": item["id"]}
            for item in uploaded
        ],
        "not_applied": [
            {"address": c.address, "action": c.action}
            for c in changes
            if c.address not in addresses
        ],
    }


def _read_state(ws: Workspace) -> tuple[TofuResult, list[str], InfraError | None]:
    """One ``tofu show -json`` of the state after an apply (0.26.2): the S3
    key pairs are stored from it unredacted, in memory only
    (:func:`~piceli.infra.machines.keys.store_keys`); the result, redacted
    as every other read (the new pairs too), serves the inventory and the
    images in use. Also the new values (for redaction) and the error the
    keys raised."""
    from piceli.infra.machines.keys import reads_keys, store_keys
    from piceli.infra.machines.tofu import redact

    if not reads_keys(ws):
        return ws.run("show", "-json"), [], None
    raw = ws.run("show", "-json", redacted=False)
    fresh: list[str] = []
    failed: InfraError | None = None
    try:
        fresh = store_keys(ws, shown=raw)
    except InfraError as error:
        failed = error
    shown = TofuResult(
        raw.code, redact(raw.stdout, ws.tofu.redaction(ws.env)), raw.stderr, raw.args
    )
    del raw
    return shown, fresh, failed


def _document_of(shown: TofuResult) -> dict[str, Any]:
    try:
        document = json.loads(shown.stdout) if shown.code == 0 else {}
    except ValueError:
        document = {}
    return document if isinstance(document, dict) else {}


def _hides_id(ws: Workspace, address: str) -> bool:
    provider = _provider_of(ws, address)
    return provider is not None and provider.hides_id(address.split(".", 1)[0])


def progress(
    result: TofuResult,
    changes: tuple[Change, ...],
    hidden: Callable[[str], bool] = lambda _: False,
) -> dict[str, Any]:
    """What a failed apply changed (``apply_complete`` lines); ``{}`` if nothing.

    ``applied``: address, action and the provider's id where OpenTofu
    reports one; ``not_applied``: the plan's other changes (``failed`` for
    the ones OpenTofu reported as errored). A replacement is applied when
    both its halves finished.
    """
    done: dict[str, list[str]] = {}
    ids: dict[str, str] = {}
    errored: set[str] = set()
    for line in result.stdout.splitlines():
        try:
            item = json.loads(line)
        except ValueError:
            continue
        if not isinstance(item, dict) or not isinstance(item.get("hook"), dict):
            continue
        hook = item["hook"]
        address = (hook.get("resource") or {}).get("addr")
        action = hook.get("action")
        if not isinstance(address, str) or action in (None, "read", "noop"):
            continue
        if item.get("type") == "apply_errored":
            errored.add(address)
        elif item.get("type") == "apply_complete":
            done.setdefault(address, []).append(str(action))
            if hook.get("id_value") and not hidden(address):
                ids[address] = str(hook["id_value"])
    if not done:
        return {}
    applied: list[dict[str, Any]] = []
    for address, actions in sorted(done.items()):
        entry: dict[str, Any] = {"address": address, "action": _finished(actions)}
        if address in ids:
            entry["id"] = ids[address]
        applied.append(entry)
    not_applied: list[dict[str, Any]] = []
    for change in changes:
        finished = _finished(done.get(change.address, []))
        if finished == change.action or (finished and change.action != "replace"):
            continue
        entry = {"address": change.address, "action": change.action}
        if change.address in errored:
            entry["failed"] = True
        not_applied.append(entry)
    return {"partially_applied": True, "applied": applied, "not_applied": not_applied}


#: :func:`progress` under a name :func:`apply`'s callback does not shadow.
progress_of = progress


def _finished(actions: list[str]) -> str:
    if "replace" in actions or {"create", "delete"} <= set(actions):
        return "replace"
    return actions[-1] if actions else ""


def refresh_inventory(
    ws: Workspace,
    *,
    prices: dict[str, Any] | None = None,
    shown: TofuResult | None = None,
) -> dict[str, Any]:
    """Rewrite ``inventory.json`` from the state (``tofu show -json``;
    ``shown``: 0.26.2, the caller's redacted read of it)."""
    shown = _check(
        shown if shown is not None else ws.run("show", "-json"),
        "infra-tofu-failed", "show", ws, known=False,
    )  # fmt: skip
    try:
        document = json.loads(shown.stdout) if shown.stdout.strip() else {}
    except ValueError:
        document = {}
    values = document.get("values") or {}
    previous = read_record(ws.directory, INVENTORY)
    pending = previous.get(ADOPTING) or {}
    owned_now = set(previous.get("created") or ())
    resources: list[dict[str, Any]] = []
    addresses: set[str] = set()
    for item in (values.get("root_module") or {}).get("resources") or ():
        if not isinstance(item, dict) or item.get("mode") != "managed":
            continue
        address = str(item.get("address"))
        addresses.add(address)
        if address in pending and pending[address] == str(
            (item.get("values") or {}).get("id")
        ):
            owned_now.add(address)  # adopted by this apply
        owner = ws.rendered.resources.get(address)
        provider = _provider_of(ws, address)
        resources.append(
            {
                "address": address,
                "type": item.get("type"),
                "provider": provider.name if provider else None,
                "kind": owner[1] if owner else "unknown",
                "name": owner[2] if owner else address,
                "labels": dict(
                    provider.resource_labels(
                        str(item.get("type")), item.get("values") or {}
                    )
                )
                if provider
                else {},
            }
        )
    servers: dict[str, Any] = {}
    for key, output in (values.get("outputs") or {}).items():
        if key.startswith("server-") and isinstance(output, dict):
            value = output.get("value")
            if isinstance(value, dict):
                servers[key.removeprefix("server-")] = {
                    k: value.get(k)
                    for k in ("id", "ipv4", "ipv6", "status")
                    if k in value
                }
    created = sorted(owned_now & addresses)
    inventory = {
        "schema": INVENTORY_SCHEMA,
        "infra": ws.infra.name,
        "updated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "tofu": ws.tofu.version_text,
        "config_digest": ws.rendered.digest,
        "created": created,
        "resources": sorted(resources, key=lambda r: r["address"]),
        "servers": servers,
        "estimate": prices if prices is not None else previous.get("estimate"),
    }
    if not servers and not resources:
        inventory["estimate"] = None
    write_record(ws.directory, INVENTORY, inventory)
    _forget_gone(ws.directory, set(servers))
    return inventory


def _forget_gone(directory: Path, servers: set[str]) -> None:
    """Drop install and registration records of servers that no longer exist."""
    from piceli.infra.machines.install import INSTALLS
    from piceli.infra.machines.register import REGISTRATIONS

    for name in (INSTALLS, REGISTRATIONS):
        record = read_record(directory, name)
        kept = {key: value for key, value in record.items() if key in servers}
        if kept != record:
            write_record(directory, name, kept)
