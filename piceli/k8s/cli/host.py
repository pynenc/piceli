"""``piceli host``: Nix host releases (0.24.0).

``piceli host module MODULE:ATTR`` renders the NixOS module of a
:class:`~piceli.hosts.NixHost` (the agent, its configuration, a service and
a timer); ``piceli host status`` and ``piceli host wait`` read the agent's
status over SSH, with no cluster involved. ``piceli host pin|unpin|rollback``
run the agent once over SSH; ``piceli host secrets`` puts the host's age
identity (``piceli secrets age``) where sops-nix reads it, and (0.25.0) the
cache's read keys ``piceli infra apply`` created where the agent reads them,
after approval. ``piceli host countersign`` (0.131.0) adds the owner's second
signature to a published release (``NixHost(second_key=)``).
"""

from __future__ import annotations

import time
from pathlib import Path
from typing import Annotated, Any

import typer

from piceli.cli_contract import emit_json, fail, reject, say
from piceli.k8s.cli.cluster import JsonOption

host_app = typer.Typer(
    rich_markup_mode=None,
    help="Nix host releases: the agent's module, status, wait, pins, rollback "
    "and bootstrap secret (0.24.0).",
    no_args_is_help=True,
)

TargetArgument = Annotated[
    str,
    typer.Argument(
        help="MODULE:ATTR of a piceli.infra.NixHost, its name with --infra, or "
        "an SSH target (ssh://user@host:port, user@host, host)",
        show_default=False,
    ),
]
InfraOption = Annotated[
    str | None,
    typer.Option(
        "--infra",
        help="MODULE (or MODULE:ATTR of its Infrastructure): the NixHosts it "
        "declares by name, its servers' applied addresses and pinned host keys",
    ),
]


def load_host(ref: str) -> Any:
    """The ``NixHost`` that ``ref`` (``MODULE:ATTR``) names."""
    from piceli.app.render import load_target
    from piceli.cli_contract import describe_user_error, error_code
    from piceli.hosts.model import HostError, NixHost

    try:
        value = load_target(ref, Path.cwd())
    except HostError as error:
        reject(error.code, str(error))
    except Exception as error:  # a declaration refused: its own code
        reject(
            error_code(error, "host-not-found"),
            f"loading {ref} failed: {describe_user_error(error)}",
        )
    if not isinstance(value, NixHost):
        reject("host-not-found", f"{ref} is not a piceli.infra.NixHost")
    return value


def _is_ref(text: str) -> bool:
    head, sep, attr = text.rpartition(":")
    return (
        bool(sep and head)
        and not text.startswith("ssh://")
        and attr.replace(".", "_").isidentifier()
    )


def load_module_of(ref: str) -> Any:
    """The module that ``ref`` (``MODULE`` or ``MODULE:ATTR``) names.

    A module that is not found refuses ``infra-not-found``; one that raises
    while importing (a declaration refused) refuses with the error's own
    registered code (``dev-nix-cache-invalid``, ``infra-invalid``...), else
    ``infra-load-failed``."""
    from piceli.app.render import RenderError, load_module
    from piceli.cli_contract import describe_user_error, error_code

    module = ref.rpartition(":")[0] if _is_ref(ref) else ref
    try:
        return load_module(module, Path.cwd())
    except RenderError as error:
        reject("infra-not-found", f"loading {module} failed: {error}")
    except Exception as error:  # the module raised while importing
        reject(
            error_code(error, "infra-load-failed"),
            f"importing {module} failed: {describe_user_error(error)}",
        )


def _module_values(ref: str) -> list[Any]:
    """The values of the module that ``ref`` (``MODULE`` or ``MODULE:ATTR``) names."""
    return list(vars(load_module_of(ref)).values())


def _declared(name: str, infra_ref: str) -> Any:
    """The ``NixHost`` named ``name`` that the ``--infra`` module declares."""
    from piceli.hosts.model import NixHost

    found = [v for v in _module_values(infra_ref) if isinstance(v, NixHost)]
    named = {id(v): v for v in found if v.name == name}
    if len(named) > 1:
        reject("host-not-found", f"{infra_ref} declares several NixHosts named {name}")
    return next(iter(named.values()), None)


def _infrastructure(infra_ref: str, server: Any) -> Any:
    """The ``Infrastructure`` of ``--infra``: its ``ATTR``, else the module's
    one that declares ``server``."""
    from piceli.infra import Infrastructure
    from piceli.k8s.cli.infra import load_infra

    if _is_ref(infra_ref):
        return load_infra(infra_ref)
    found = {
        id(v): v
        for v in _module_values(infra_ref)
        if isinstance(v, Infrastructure) and server in v.servers
    }
    if len(found) != 1:
        reject(
            "infra-not-found",
            f"{infra_ref} declares {len(found)} Infrastructure(s) with server "
            f"{server.name}: give MODULE:ATTR",
        )
    return next(iter(found.values()))


def _target(text: str, infra_ref: str | None) -> tuple[Any, Any, Path | None]:
    """``(NixHost or None, SshTarget, known_hosts)`` of the argument: a
    ``MODULE:ATTR``, a host name the ``--infra`` module declares, or an SSH
    target."""
    from piceli.hosts.model import HostError, SshTarget

    host = None
    if _is_ref(text):
        host = load_host(text)
    elif infra_ref is not None:
        host = _declared(text, infra_ref)
    if host is None:
        try:
            return None, SshTarget.parse(text), None
        except HostError as error:
            reject(error.code, str(error))
    from piceli.infra.machines.model import InfraError

    infra = None
    if infra_ref is not None and not isinstance(host.server, str):
        infra = _infrastructure(infra_ref, host.server)
    try:
        return host, *ssh_for(host, infra)
    except (HostError, InfraError) as error:
        reject(error.code, str(error))


def ssh_for(host: Any, infra: Any) -> tuple[Any, Path | None]:
    """``(SshTarget, known_hosts)`` of a declared host; with ``infra`` (the
    ``Infrastructure`` of its server), the server's applied address and
    pinned host keys. :raises HostError, InfraError:"""
    address, known = None, None
    if infra is not None and not isinstance(host.server, str):
        from piceli.infra.machines.install import server_values
        from piceli.infra.machines.register import KNOWN_HOSTS
        from piceli.infra.machines.state import state_dir

        directory = state_dir(infra.name, infra.state_dir, create=False)
        if host.server.ssh.address is None:
            address = server_values(infra, directory, host.server).get("address")
        if (directory / KNOWN_HOSTS).is_file():
            known = directory / KNOWN_HOSTS
    return host.ssh_target(address), known


@host_app.command("module")
def module(
    ref: Annotated[
        str,
        typer.Argument(
            help="MODULE:ATTR of a piceli.infra.NixHost", show_default=False
        ),
    ],
    output: Annotated[
        Path | None,
        typer.Option(
            "--output",
            help="Write the module to this file (default: print it on stdout)",
        ),
    ] = None,
) -> None:
    """Render the NixOS module that installs the host agent (commit it, import it)."""
    import hashlib

    from piceli.dev.model import DevError
    from piceli.hosts.module import render_module

    host = load_host(ref)
    try:
        text = render_module(host, ref)
    except DevError as error:  # the cache's public key is not declared yet
        reject(error.code, str(error))
    if output is None:
        typer.echo(text, nl=False)
        return
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(text, encoding="utf-8")
    digest = "sha256:" + hashlib.sha256(text.encode()).hexdigest()
    say(f"wrote {output}: import it from {host.name}'s NixOS configuration")
    emit_json(
        {
            "state": "written",
            "host": host.name,
            "build": host.build,
            "path": str(output),
            "sha256": digest,
        }
    )


def _describe(entry: Any) -> str:
    if not isinstance(entry, dict):
        return "unknown"
    commit = str(entry.get("commit") or "")[:12] or "not a published build"
    tag = f" ({entry['tag']})" if entry.get("tag") else ""
    return f"{commit}{tag} {entry.get('store_path') or ''}".strip()


def _say_status(status: dict[str, Any]) -> None:
    say(f"{status.get('host')}: current {_describe(status.get('current'))}")
    hold = status.get("hold")
    if isinstance(hold, dict):
        what = "pinned to" if hold.get("kind") == "pin" else "rolled back to"
        say(f"  {what} {_describe(hold)} at {hold.get('at')}: no newer build "
            "until `piceli host unpin`")  # fmt: skip
    poll = status.get("poll") or {}
    say(f"  last poll {poll.get('at')}: {poll.get('state')} {poll.get('reason') or ''}")
    attempt = status.get("last_attempt")
    if isinstance(attempt, dict):
        stages = ", ".join(
            f"{s.get('name')} {s.get('state')} {s.get('seconds')}s"
            for s in attempt.get("stages") or ()
        )
        say(f"  last attempt {_describe(attempt)}: {attempt.get('state')}")
        say(f"    {stages}")
        for check in attempt.get("checks") or ():
            say(f"    check {check.get('name')}: {check.get('state')}")
        if attempt.get("rollback"):
            say(f"    rolled back: {attempt['rollback'].get('state')}")
    report = status.get("report")
    for one in (report or {}).get("endpoints") or [report]:
        if isinstance(one, dict) and one.get("state") == "down":
            say(f"  report to {one.get('endpoint')}: not accepted "
                f"({one.get('last_error_detail') or one.get('reason')}), "
                f"{one.get('queued')} records wait")  # fmt: skip
    prune = status.get("prune")
    if isinstance(prune, dict):
        gc = prune.get("gc") or {}
        freed = f", {gc['freed']} freed" if gc.get("freed") else ""
        say(f"  last prune: {prune.get('state')} {prune.get('reason') or ''}".rstrip()
            + f" (kept {len(prune.get('kept') or ())} of {prune.get('keep')} "
            f"generations, deleted {len(prune.get('deleted') or ())}; "
            f"gc {gc.get('state')}{freed})")  # fmt: skip


def _report_endpoint(host: Any) -> str | None:
    """Where the host reports: its endpoint, or several separated by ``, ``."""
    reports = host.reports if host is not None else ()
    return ", ".join(str(report.endpoint) for report in reports) or None


def _unread(error: Any, host: Any) -> tuple[str, dict[str, Any]]:
    """The message of a failed status read, and its fields: with the
    ``HostReport`` endpoint, where the agent's own reports go (0.26.2)."""
    endpoint = _report_endpoint(host)
    message = str(error)
    if endpoint and error.code in ("host-unreachable", "host-ssh-failed"):
        message += (
            f"; the agent reports each deploy to its HostReport, {endpoint} "
            "(OTLP logs): read its state there"
        )
    return message, {"report": endpoint}


@host_app.command("status")
def status(
    target: TargetArgument,
    infra: InfraOption = None,
    as_json: JsonOption = False,
) -> None:
    """Read the host agent's status over SSH (current build, last attempt, checks)."""
    from piceli.hosts.model import HostError
    from piceli.hosts.remote import read_status

    host, ssh, known = _target(target, infra)
    try:
        body = read_status(ssh, known_hosts=known)
    except HostError as error:
        message, fields = _unread(error, host)
        reject(error.code, message, target=ssh.address, **fields)
    _say_status(body)
    if as_json:
        emit_json({**body, "target": ssh.address})


def _remember_switch(status: dict[str, Any], rev: str, address: str) -> None:
    """0.28.0: keep the attempt that switched to ``rev`` for ``piceli cycle
    report`` (:mod:`piceli.cycle.local`); never fails the command."""
    from piceli.cycle.local import remember_host
    from piceli.hosts.remote import matches

    attempt = status.get("last_attempt")
    if isinstance(attempt, dict) and matches(attempt, rev):
        remember_host(str(status.get("host") or address), attempt)


@host_app.command("wait")
def wait(
    target: TargetArgument,
    rev: Annotated[
        str,
        typer.Argument(help="A commit (7+ hex digits) or a tag", show_default=False),
    ],
    infra: InfraOption = None,
    timeout: Annotated[
        int, typer.Option("--timeout", help="Seconds to wait", min=1)
    ] = 1800,
    interval: Annotated[
        int, typer.Option("--interval", help="Seconds between reads", min=1)
    ] = 10,
    published_after: Annotated[
        str | None,
        typer.Option(
            "--published-after",
            help="Judge only attempts of a publication at or after this "
            "published_at (from dev nix build --publish --json): an earlier "
            "failure of the same commit is not reported",
        ),
    ] = None,
    as_json: JsonOption = False,
) -> None:
    """Wait until the host runs REV with its checks passed (exit 1: failed or timeout)."""
    from piceli.hosts.model import HostError
    from piceli.hosts.remote import matches, outcome, read_status

    host, ssh, known = _target(target, infra)
    started = time.monotonic()
    body: dict[str, Any] = {"schema": "piceli.host-wait.v1", "rev": rev,
                            "target": ssh.address,
                            "published_after": published_after}  # fmt: skip
    last_error: str | None = None
    last_message: str | None = None
    unsigned = False
    while True:
        try:
            current = read_status(ssh, known_hosts=known)
            last_error = None
        except HostError as error:
            message, _ = _unread(error, host)
            if error.code != last_error:  # each new failure once, then retry
                say(f"  cannot read the status: {message} [{error.code}]; "
                    "retrying")  # fmt: skip
            current, last_error, last_message = {}, error.code, message
        state, reason = (
            outcome(current, rev, published_after) if current else ("waiting", None)
        )
        attempt = current.get("last_attempt")
        body.update(
            host=current.get("host"),
            current=current.get("current"),
            attempt=attempt if isinstance(attempt, dict) else None,
            waited_seconds=round(time.monotonic() - started, 1),
        )
        if state == "deployed":
            say(f"{rev} runs on {ssh.address}: {_describe(current.get('current'))}")
            _remember_switch(current, rev, ssh.address)
            emit_json({**body, "state": "deployed"})
            return
        if state == "failed":
            _say_status(current)
            fail(str(reason), f"{rev} did not deploy on {ssh.address}", **body)
        poll = current.get("poll")
        if (
            not unsigned
            and isinstance(poll, dict)
            and poll.get("reason") == "host-second-signature-missing"
            and matches(poll, rev)
        ):
            unsigned = True
            say(f"  {rev} waits for its second signature: "
                f"piceli host countersign {target} {rev}")  # fmt: skip
        if time.monotonic() - started >= timeout:
            fail(
                "host-wait-timeout",
                f"{rev} was not running on {ssh.address} after {timeout}s"
                + (f" (last read: {last_message})" if last_error else ""),
                **body,
                last_error=last_error,
                report=_report_endpoint(host),
            )
        time.sleep(interval)


# ------------------------------------------------------------- pin, rollback

_DONE = {"pinned": "pinned", "unpinned": "unpinned", "rolled-back": "rolled back"}


def _control(
    target: str, infra: str | None, action: str, tag: str | None, as_json: bool
) -> None:
    from piceli.hosts.model import HostError
    from piceli.hosts.remote import control

    host, ssh, known = _target(target, infra)
    try:
        result = control(ssh, action, tag, known_hosts=known)
    except HostError as error:
        reject(error.code, str(error))
    body = {
        "schema": "piceli.host-control.v1",
        "target": ssh.address,
        "host": host.name if host is not None else None,
        **{k: result.get(k) for k in ("action", "state", "reason", "hold",
                                      "current", "attempt")},
    }  # fmt: skip
    state, reason = str(result.get("state")), str(result.get("reason") or "")
    if state not in _DONE:
        if result.get("attempt"):
            _say_status({"host": body["host"] or ssh.address,
                         "current": result.get("current"),
                         "last_attempt": result.get("attempt")})  # fmt: skip
        from piceli.errors import ERRORS

        code = reason if reason in ERRORS else "host-control-unsupported"
        message = f"{action} on {ssh.address}: {state}"
        fields = {k: v for k, v in body.items() if k not in ("state", "reason")}
        if state == "failed":
            fail(code, message + " (the host runs what it ran before)", **fields)
        reject(code, message, **fields)
    say(f"{ssh.address}: {_DONE[state]}; current {_describe(result.get('current'))}")
    if as_json:
        emit_json(body)


@host_app.command("pin")
def pin(
    target: TargetArgument,
    tag: Annotated[
        str,
        typer.Argument(
            help="The tag whose published build the host holds", show_default=False
        ),
    ],
    infra: InfraOption = None,
    as_json: JsonOption = False,
) -> None:
    """Deploy a tag's build (an older one too) and hold it: no newer build until unpin."""
    _control(target, infra, "pin", tag, as_json)


@host_app.command("unpin")
def unpin(
    target: TargetArgument, infra: InfraOption = None, as_json: JsonOption = False
) -> None:
    """Drop a pin or rollback hold: the host follows its declared ref again."""
    _control(target, infra, "unpin", None, as_json)


@host_app.command("rollback")
def rollback(
    target: TargetArgument, infra: InfraOption = None, as_json: JsonOption = False
) -> None:
    """Switch back to the previous system (in the store) and hold it until unpin."""
    _control(target, infra, "rollback", None, as_json)


# ------------------------------------------------------------- secrets


@host_app.command("secrets")
def host_secrets(
    target: Annotated[
        str,
        typer.Argument(
            help="MODULE:ATTR of a piceli.infra.NixHost with age_identity= or a "
            "cache with a read pair (the bucket's S3Key(access='read') or "
            "NixCache(read_credentials=))",
            show_default=False,
        ),
    ],
    infra: InfraOption = None,
    replace: Annotated[
        bool,
        typer.Option(
            "--replace",
            help="Replace a different age key the host has "
            "(what it decrypts with it changes)",
        ),
    ] = False,
    approve: Annotated[
        str | None, typer.Option("--approve", help="The plan's digest")
    ] = None,
    as_json: JsonOption = False,
) -> None:
    """Put the host's age identity where sops-nix reads it, and the cache's
    read keys (Piceli's or yours) where the agent reads them: plan, then --approve."""
    import hashlib
    import json

    from piceli.cli_contract import EXIT_APPROVAL
    from piceli.hosts import remote
    from piceli.hosts.age import AgeError, check_identity, recipient
    from piceli.hosts.model import HostError
    from piceli.infra.machines.credentials import credential_present, load_credential
    from piceli.infra.machines.keys import value_digest
    from piceli.infra.machines.model import InfraError

    host, ssh, known = _target(target, infra)
    if host is None or (host.age_identity is None and host.cache_credentials is None):
        reject(
            "host-secret-undeclared",
            "give a NixHost with age_identity= (piceli secrets age NAME --generate) "
            "or a cache with a read pair (the bucket's S3Key(access='read') or "
            "NixCache(read_credentials=))",
        )
    plan: dict[str, Any] = {
        "host": host.name, "target": ssh.address, "port": ssh.port,
        "user": ssh.user,
    }  # fmt: skip
    identity = public = existing = None
    cache_content: bytes | None = None
    cache_plan: dict[str, Any] | None = None
    try:
        if host.age_identity is not None:
            identity = check_identity(
                load_credential(host.age_identity, "age-identity")
            )
            public = recipient(identity)
            existing = remote.age_key_state(
                ssh, host.age_key_file, identity, known_hosts=known
            )
            plan.update({
                "path": host.age_key_file, "mode": "0600", "owner": "root",
                "credential": host.age_identity, "public_key": public,
                "existing": existing,
            })  # fmt: skip
        if host.cache_credentials is not None:
            name = host.cache_credentials
            if not credential_present(name):
                from piceli.infra.machines.keys import _by_hand

                raise InfraError(
                    "infra-credential-missing",
                    f"no credential {name!r}: piceli infra apply creates it "
                    f"(the S3Key of bucket {host.cache.bucket_name})"
                    if host.cache.creates(name)
                    # Owner-made (0.25.3): Piceli cannot create it.
                    else f"no credential {name!r}: the read pair of "
                    f"{host.cache.bucket_name}, {_by_hand(host.cache)}; store "
                    f"it with piceli secrets s3 {name} --prompt",
                )
            pair = load_credential(name, "s3-keys")
            access, _, secret = pair.partition(":")
            cache_content = (
                f"# read keys of bucket {host.cache.bucket_name} (credential "
                f"{name}), written by piceli host secrets\n"
                f"AWS_ACCESS_KEY_ID={access}\nAWS_SECRET_ACCESS_KEY={secret}\n"
            ).encode()
            cache_plan = {
                "path": host.read_credentials_file, "mode": "0600", "owner": "root",
                "credential": name, "bucket": host.cache.bucket_name,
                "digest": value_digest(pair),
                "existing": remote.file_state(
                    ssh, str(host.read_credentials_file), cache_content,
                    known_hosts=known,
                ),
                # The agent reads the file on each poll: no activation.
                "activation": False,
            }  # fmt: skip
            del pair, access, secret
            plan["cache"] = cache_plan
    except (InfraError, AgeError, HostError) as error:
        reject(error.code, str(error))
    plan["replace"] = replace
    digest = (
        "sha256:"
        + hashlib.sha256(json.dumps(plan, sort_keys=True).encode()).hexdigest()
    )
    body = {"schema": "piceli.host-secrets.v1", **plan, "digest": digest}
    write_age = identity is not None and existing != "same"
    write_cache = cache_plan is not None and cache_plan["existing"] != "same"
    if identity is not None:
        say(f"{host.name}: age identity {host.age_identity} -> {ssh.address}:"
            f"{host.age_key_file} (0600 root), public key {public}")  # fmt: skip
        say(f"  the host has: {existing} key")
    if cache_plan is not None:
        say(f"{host.name}: cache read keys {cache_plan['credential']} "
            f"({cache_plan['digest']}) -> {ssh.address}:{cache_plan['path']} "
            f"(0600 root, read on each poll)")  # fmt: skip
        say(f"  the host has: {cache_plan['existing']} file")
    if not write_age and not write_cache:
        emit_json({**body, "state": "current"})
        return
    if existing == "different" and not replace:
        reject(
            "host-secret-exists",
            f"{host.age_key_file} on {ssh.address} holds another key; what sops-nix "
            "decrypts with it changes (--replace if you mean it)",
            **body,
        )
    if approve is None:
        command = f"piceli host secrets {target}"
        command += f" --infra {infra}" if infra else ""
        command += " --replace" if replace else ""
        say("approve with:")
        say(f"  {command} --approve {digest}")
        emit_json({**body, "state": "approval-required",
                   "approve_command": f"{command} --approve {digest}"})  # fmt: skip
        raise typer.Exit(EXIT_APPROVAL)
    if approve != digest:
        reject(
            "host-secret-plan-changed",
            "what host secrets would do changed since it was approved; review it again",
        )
    written: list[str] = []
    try:
        if write_cache:
            assert cache_content is not None and cache_plan is not None
            remote.write_age_key(
                ssh, str(cache_plan["path"]), cache_content, known_hosts=known
            )
            written.append(str(cache_plan["path"]))
        del cache_content
        if write_age:
            content = f"# public key: {public}\n{identity}\n".encode()
            del identity
            remote.write_age_key(ssh, host.age_key_file, content, known_hosts=known)
            del content
            written.append(host.age_key_file)
    except HostError as error:
        fail(error.code, str(error), **body, written=written)
    if not write_age:
        say(f"written: {', '.join(written)} (the agent reads it on its next poll)")
        emit_json({**body, "state": "written", "written": written,
                   "activated": False})  # fmt: skip
        return
    try:
        activated = remote.activate(ssh, known_hosts=known)
    except HostError as error:
        fail(error.code, str(error), **body, written=written)
    if not activated:
        fail(
            "host-secret-activation-failed",
            "the key was written; re-running the activation failed",
            **body,
            written=written,
        )
    say(f"written; {ssh.address} re-ran its activation (sops-nix decrypts with it)")
    emit_json({**body, "state": "written", "written": written, "activated": True})


# ------------------------------------------------------------- second signature


def _s3_pair(name: str) -> tuple[str, str]:
    from piceli.infra.machines.credentials import load_credential

    access, _, secret = load_credential(name, "s3-keys").partition(":")
    return access, secret


def _reading_keys(cache: Any) -> tuple[str, str] | None:
    """S3 keys this machine has for the cache (the write pair, else the read
    pair); ``None``: read it without any."""
    from piceli.infra.machines.credentials import credential_present

    if cache.scheme == "s3":
        for name in (cache.write_credentials, cache.read_credentials):
            if name and credential_present(name):
                return _s3_pair(name)
    return None


def _write(path: Path, data: bytes) -> None:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
    except OSError:
        reject("host-countersign-invalid", f"cannot write {path}")


def _read(path: Path, what: str) -> str:
    try:
        return path.expanduser().read_text()
    except (OSError, UnicodeDecodeError):
        reject("host-countersign-invalid", f"the {what} file is unreadable")


@host_app.command("countersign")
def countersign(
    target: Annotated[
        str,
        typer.Argument(
            help="MODULE:ATTR of a piceli.infra.NixHost with second_key=, or its "
            "name with --infra",
            show_default=False,
        ),
    ],
    ref: Annotated[
        str | None,
        typer.Argument(
            help="The published release's tag (a host that follows a Branch: "
            "default that branch's current build)",
            show_default=False,
        ),
    ] = None,
    infra: InfraOption = None,
    key: Annotated[
        str | None,
        typer.Option(
            "--key",
            help="Sign with this stored key (piceli secrets signing-key NAME)",
        ),
    ] = None,
    agent: Annotated[
        bool,
        typer.Option(
            "--agent",
            help="Sign with the SSH agent that holds the declared second_key "
            "(a key with a passphrase, or a security key: touch it)",
        ),
    ] = False,
    agent_socket: Annotated[
        Path | None,
        typer.Option(
            "--agent-socket", help="The agent's socket (default: $SSH_AUTH_SOCK)"
        ),
    ] = None,
    signature: Annotated[
        Path | None,
        typer.Option(
            "--signature",
            help="Publish a signature made elsewhere (ssh-keygen -Y sign's FILE.sig, "
            "or what --output wrote); it is its own approval",
        ),
    ] = None,
    statement: Annotated[
        Path | None,
        typer.Option(
            "--statement",
            help="Write the exact bytes to sign to this file, for ssh-keygen -Y sign",
        ),
    ] = None,
    output: Annotated[
        Path | None,
        typer.Option(
            "--output",
            help="Write the signature to this file instead of the cache (this "
            "machine needs no write keys then)",
        ),
    ] = None,
    approve: Annotated[
        str | None, typer.Option("--approve", help="The release's digest")
    ] = None,
    as_json: JsonOption = False,
) -> None:
    """Sign a published release with the owner's second key: review, then --approve.

    A host with NixHost(second_key=) installs only what both the cache's key
    and this one signed."""
    from piceli.artifacts.file_signing import (
        SigningError,
        agent_sign_message,
        load_signing_key,
        sign,
    )
    from piceli.cli_contract import EXIT_APPROVAL
    from piceli.dev.model import DevError
    from piceli.dev.nix_verify import SECOND_NAMESPACE
    from piceli.hosts import second_signature as second
    from piceli.hosts.model import HostError
    from piceli.infra.machines.model import InfraError

    host = (
        load_host(target)
        if _is_ref(target)
        else _declared(target, infra)
        if infra
        else None
    )
    if host is None:
        reject("host-not-found", "give MODULE:ATTR of a NixHost, or its name "
               "with --infra MODULE")  # fmt: skip
    if host.second_key is None:
        reject("host-countersign-invalid", f"{host.name} declares no second_key=")
    signers = sum((key is not None, agent, signature is not None))
    if signers > 1:
        reject("host-countersign-invalid", "pass one of --key, --agent, --signature")
    if agent_socket is not None and not agent:
        reject("host-countersign-invalid", "--agent-socket needs --agent")
    if approve is not None and not signers:
        reject("host-countersign-invalid", "--approve needs --agent or --key NAME")
    cache = host.cache
    try:
        reading = _reading_keys(cache)
        writing: tuple[str, str] | None = None
        if signers and output is None and (approve or signature):
            # Before anyone touches a key: can this machine publish it?
            if cache.scheme == "https":
                reject(
                    "host-countersign-invalid",
                    "an https:// cache cannot be written to: pass --output FILE "
                    "and put the file where it says",
                )
            if cache.scheme == "s3":
                writing = _s3_pair(cache.write_credentials)
        say(f"{host.name}: reading the release and every store path it needs")
        release = second.read_release(host, ref, keys=reading)
        now = second.accepted(host, release, keys=reading)
    except (HostError, InfraError, DevError) as error:
        reject(error.code, str(error), host=host.name)
    body = {
        "schema": "piceli.host-countersign.v1",
        **release.describe(),
        "second_key": host.second_key,
        "namespace": SECOND_NAMESPACE,
        "digest": release.digest,
    }
    name = str(body["ref"]).split("/", 2)[-1]
    say(f"{host.name}: release {name} of {body['build']}")
    say(f"  commit {body['commit']}")
    say(f"  system {body['store_path']} ({release.closure['paths']} store paths)")
    say(f"  published {body['published_at']}, built on {body['built_on']}")
    if statement is not None:
        _write(statement, release.statement)
        say(f"wrote {statement}; sign it with:")
        say(f"  ssh-keygen -Y sign -f KEY -n {SECOND_NAMESPACE} {statement}")
        body["statement"] = str(statement)
    if now is None and output is None:
        say("already signed by the second key: the host accepts it")
        emit_json({**body, "state": "current"})
        return
    if approve is not None and approve != release.digest:
        reject(
            "host-countersign-plan-changed",
            "the release changed since it was reviewed; review it again",
            **body,
        )
    if approve is None and signature is None:
        command = f"piceli host countersign {target} {ref or ''}".rstrip()
        command += f" --infra {infra}" if infra else ""
        command += f" --key {key}" if key else " --agent"
        command += f" --output {output}" if output else ""
        say("sign it, if this is the release you want on that host, with:")
        say(f"  {command} --approve {release.digest}")
        emit_json({**body, "state": "approval-required",
                   "approve_command": f"{command} --approve {release.digest}"})  # fmt: skip
        raise typer.Exit(EXIT_APPROVAL)
    try:
        if signature is not None:
            text = second.signature_of(_read(signature, "signature"))
        elif key is not None:
            private, _ = load_signing_key(key)
            text = sign(private, [release.statement], SECOND_NAMESPACE)
            del private
        else:
            text = agent_sign_message(
                host.second_key, release.statement, SECOND_NAMESPACE,
                agent_socket=agent_socket,
            )  # fmt: skip
        signed = second.envelope(host, release, text)
        if output is not None:
            _write(output, second.encode(signed))
            say(f"signed; wrote {output}. Publish it from a machine that writes "
                f"the cache:\n  piceli host countersign {target} {name} "
                f"--signature {output}\nor put it at {release.key}")  # fmt: skip
            emit_json({**body, "state": "written", "output": str(output)})
            return
        url = second.upload(host, release, signed, writing)
        left = second.accepted(host, release, keys=reading)
    except (HostError, InfraError, SigningError, DevError) as error:
        reject(error.code, str(error), **body)
    if left is not None:
        fail(left, "the signature is in the cache and the host would still "
             "refuse the release", **body, url=url)  # fmt: skip
    say(f"signed: {host.name} accepts {name} from its next poll")
    emit_json({**body, "state": "signed", "url": url})


def age_secret(
    context: typer.Context,
    name: Annotated[str, typer.Argument(help="Credential name, e.g. web-1-age")],
    generate: Annotated[
        bool, typer.Option("--generate", help="Generate a new identity")
    ] = False,
    prompt: Annotated[
        bool,
        typer.Option(
            "--prompt",
            help="Read an existing identity (AGE-SECRET-KEY-1...) from stdin",
        ),
    ] = False,
    replace: Annotated[
        bool,
        typer.Option(
            "--replace",
            help="Replace an existing identity (what was "
            "encrypted to the old one needs re-encrypting)",
        ),
    ] = False,
) -> None:
    """A host's age identity for sops-nix: generate or import it; print its public key."""
    from piceli.hosts.age import AgeError, check_identity, generate_identity, recipient
    from piceli.infra.machines.credentials import (
        credential_present,
        load_credential,
        save_credential,
    )
    from piceli.infra.machines.model import InfraError
    from piceli.k8s.cli.infra import _guard, _no_secret_arguments, _read_secret

    _no_secret_arguments(context)
    if generate and prompt:
        reject("infra-prompt-required", "pass one of --prompt or --generate")
    with _guard():
        try:
            if not generate and not prompt:
                public = recipient(load_credential(name, "age-identity"))
                state = "present"
            else:
                if credential_present(name) and not replace:
                    reject(
                        "infra-credential-exists",
                        f"credential {name!r} exists; .sops.yaml lists its public "
                        "key (--replace if you mean it)",
                    )
                value = check_identity(
                    generate_identity()
                    if generate
                    else _read_secret("age identity (not echoed): ")
                )
                public = recipient(value)
                save_credential(name, "age-identity", value)
                del value
                state = "stored"
        except (AgeError, InfraError) as error:
            reject(error.code, str(error))
    say(f"credential {name} (age-identity); the identity was not printed")
    say(f"public key: {public}")
    emit_json({"state": state, "name": name, "kind": "age-identity",
               "public_key": public})  # fmt: skip


def register(root: typer.Typer) -> None:
    from piceli.k8s.cli.cluster import secrets_app

    root.add_typer(host_app, name="host")
    settings: dict[str, Any] = {
        "allow_extra_args": True,
        "ignore_unknown_options": True,
    }
    secrets_app.command("age", context_settings=settings)(age_secret)
