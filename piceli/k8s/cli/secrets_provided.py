"""``piceli secrets provide|rewrap REF``: secrets a person provides, as sops files (0.109.0).

- ``secrets provide REF NAME [--yes] [--json]`` asks each key of the
  ``Provided`` named ``NAME`` with a hidden prompt (without a terminal: one
  value per line on stdin, in key order) and writes its sops file,
  encrypted to every consumer and recipient from their public keys only
  (:func:`piceli.infra.machines.provided.write`). It refuses when a
  consumer's age identity is not stored here (the file would miss it), and
  replaces an existing file only after ``[y/N]`` or with ``--yes``.
- ``secrets rewrap REF [NAME] [--via HOST] [--json]`` adds each consumer a
  file lacks (a new host or cluster). The file's data key is opened with an
  age identity this machine holds (sops' own key files, then Piceli's
  stored identities), or with ``--via HOST`` by that host's agent with the
  host's own key. Only public material is added; the values do not change
  and nobody types anything.

A value is never echoed, printed, logged, or put in an argument or the
environment. Machine output goes to stdout with ``--json``; human text to
stderr. Importing this module is side-effect free.
"""

from __future__ import annotations

import os
import sys
from typing import TYPE_CHECKING, Annotated, Any

import typer

from piceli.cli_contract import EXIT_FAILED, emit_json, reject, say

if TYPE_CHECKING:
    from piceli.infra.machines.provided import Provided

RefArgument = Annotated[
    str,
    typer.Argument(
        help="MODULE (or file.py), or MODULE:ATTR, that declares the Provided",
        show_default=False,
    ),
]
JsonOption = Annotated[
    bool, typer.Option("--json", help="Print one JSON object on stdout")
]
#: The longest value one line may hold.
MAX_VALUE = 65536


def _module_name(ref: str) -> str:
    from piceli.k8s.cli.host import _is_ref

    return ref.rpartition(":")[0] if _is_ref(ref) else ref


def _values(ref: str) -> list[Any]:
    """The declarations of ``ref``'s module (``ATTR``'s first, when given)."""
    from piceli.infra.machines.secrets_status import declarations
    from piceli.k8s.cli.host import _is_ref, load_module_of

    namespace = vars(load_module_of(ref))
    public = [v for k, v in namespace.items() if not k.startswith("_")]
    if _is_ref(ref):
        attr = ref.rpartition(":")[2]
        if attr not in namespace:
            reject("infra-not-found", f"{_module_name(ref)} has no attribute {attr}")
        public.insert(0, namespace[attr])
    return declarations(public)


def all_provided(ref: str) -> list[Provided]:
    """Every ``Provided`` the module declares (only ``ATTR`` when it is one)."""
    from piceli.infra.machines.provided import Provided
    from piceli.k8s.cli.host import _is_ref, load_module_of

    if _is_ref(ref):
        attr = ref.rpartition(":")[2]
        value = vars(load_module_of(ref)).get(attr)
        if isinstance(value, Provided):
            return [value]
    return [v for v in _values(ref) if isinstance(v, Provided)]


def find_provided(ref: str, name: str) -> Provided:
    """The ``Provided`` named ``name`` (``provided-not-found`` otherwise)."""
    from piceli.infra.machines.provided import Provided

    every = [v for v in _values(ref) if isinstance(v, Provided)]
    named = [v for v in every if v.name == name]
    if len(named) > 1:
        reject(
            "provided-not-found",
            f"{_module_name(ref)} declares several Provided named {name}",
        )
    if not named:
        known = ", ".join(sorted(v.name for v in every)) or "none"
        reject(
            "provided-not-found",
            f"{_module_name(ref)} declares no Provided named {name} (declared: "
            f"{known})",
        )
    return named[0]


def _check_value(provided: Provided, key: str, value: str) -> None:
    from piceli.infra.machines.model import InfraError

    if (
        not value
        or len(value) > MAX_VALUE
        or any(ord(c) < 32 or ord(c) == 127 for c in value)
    ):
        raise InfraError(
            "infra-credential-invalid",
            f"{provided.name}.{key} is empty, too long or has control "
            "characters; nothing was written",
        )


def read_values(provided: Provided, *, interactive: bool) -> dict[str, str] | None:
    """Each key's value: a hidden prompt on a terminal, else one line of
    stdin per key in order. ``None`` when stdin ended before the first one
    (nothing to read). :raises InfraError: an empty or bad value, or stdin
    ending part way."""
    from piceli.infra.machines.model import InfraError
    from piceli.k8s.cli.infra import _read_secret

    values: dict[str, str] = {}
    for step, key in enumerate(provided.keys):
        if interactive:
            value = _read_secret(f"  {provided.name}.{key} (not echoed): ")
        else:
            line = sys.stdin.readline() if sys.stdin is not None else ""
            if not line and step == 0:
                return None
            if not line:
                raise InfraError(
                    "infra-credential-invalid",
                    f"stdin ended before {provided.name}.{key}: one value per "
                    f"line, in the order {', '.join(provided.keys)}; nothing was "
                    "written",
                )
            value = line.rstrip("\r\n")
            del line
        _check_value(provided, key, value)
        values[key] = value
        del value
    return values


def written_line(done: dict[str, Any]) -> str:
    count = len(done["keys"])
    return (
        f"wrote {done['file']}: {count} key{'s' if count != 1 else ''}, encrypted "
        f"to {done['audience']}; no value was printed"
    )


# ------------------------------------------------------------- provide


def secrets_provide(
    context: typer.Context,
    ref: RefArgument,
    name: Annotated[
        str, typer.Argument(help="The Provided's name, e.g. mail", show_default=False)
    ],
    yes: Annotated[
        bool, typer.Option("--yes", help="Replace an existing file without asking")
    ] = False,
    as_json: JsonOption = False,
) -> None:
    """Type a provided secret's values and write its sops file, encrypted to its consumers.

    Each key is asked with a hidden prompt (without a terminal: one value per
    line on stdin, in key order). The file is written from public keys only:
    each consumer's age recipient (a host's age identity, a cluster
    controller's) and the declared recipients. Refuses when a consumer's
    identity is not stored here (piceli secrets setup REF generates it).
    Replaces an existing file only after [y/N] or with --yes. Never prints
    a value. Exit 0: written (or kept, when you answer no); 2: refused.
    """
    from piceli.infra.machines.model import InfraError
    from piceli.infra.machines.provided import recipients_of, write
    from piceli.infra.machines.sops_files import SopsFileError
    from piceli.k8s.cli.infra import _no_secret_arguments
    from piceli.k8s.cli.secrets_status import _interactive, _Walk

    _no_secret_arguments(context, from_env=True)
    provided = find_provided(ref, name)
    interactive = _interactive()
    try:
        recipients_of(provided)
    except InfraError as error:
        reject(
            error.code, str(error),
            hints=[f"then: piceli secrets provide {ref} {name}"],
            **error.fields,
        )  # fmt: skip
    if provided.path.exists() and not yes:
        if not interactive:
            reject(
                "provided-exists",
                f"{provided.file} exists; pass --yes to replace its values",
            )
        asked = _Walk(yes=False, as_json=as_json, interactive=True)
        if not asked.confirm(
            f"{provided.file} exists. Replace its values with new ones?",
            default=False,
        ):
            say(f"kept {provided.file}; nothing was written")
            if as_json:
                emit_json({"state": "kept", "name": name, "file": provided.file})
            return
    if interactive:
        say(
            f"{name}: {provided.purpose or 'provided secret'}; "
            f"{len(provided.keys)} value(s), not echoed"
        )
    try:
        values = read_values(provided, interactive=interactive)
        if values is None:
            reject(
                "infra-prompt-required",
                f"no input: type the values of {name} on a terminal, or pipe "
                f"one per line ({', '.join(provided.keys)})",
            )
        try:
            done = write(provided, values)
        finally:
            del values
    except (InfraError, SopsFileError) as error:
        reject(error.code, str(error))
    say(written_line(done))
    if as_json:
        emit_json({"state": "written", **done})


# ------------------------------------------------------------- rewrap


def _via(ref: str, host_name: str) -> tuple[Any, Any]:
    """``(SshTarget, known_hosts)`` of the NixHost ``host_name`` the module
    declares (``host-not-found`` otherwise)."""
    from piceli.hosts.model import HostError, NixHost
    from piceli.infra import Infrastructure
    from piceli.infra.machines.model import InfraError
    from piceli.infra.nix_releases import NixRelease
    from piceli.k8s.cli.host import ssh_for

    values = _values(ref)
    hosts: dict[int, Any] = {}
    for value in values:
        host = value.host if isinstance(value, NixRelease) else value
        if isinstance(host, NixHost) and host.name == host_name:
            hosts.setdefault(id(host), host)
    if len(hosts) != 1:
        reject(
            "host-not-found",
            f"{_module_name(ref)} declares {len(hosts)} NixHost(s) named {host_name}",
        )
    host = next(iter(hosts.values()))
    infra = None
    if not isinstance(host.server, str):
        infra = next(
            (
                v
                for v in values
                if isinstance(v, Infrastructure) and host.server in v.servers
            ),
            None,
        )
    try:
        return ssh_for(host, infra)
    except (HostError, InfraError) as error:
        reject(error.code, str(error))


def secrets_rewrap(
    ref: RefArgument,
    name: Annotated[
        str | None,
        typer.Argument(
            help="One Provided's name (default: every one the module declares)",
            show_default=False,
        ),
    ] = None,
    via: Annotated[
        str | None,
        typer.Option(
            "--via",
            help="Open the file on this NixHost (declared in the module) with "
            "its own key, instead of an identity this machine holds",
        ),
    ] = None,
    as_json: JsonOption = False,
) -> None:
    """Add a new consumer's recipient to provided secrets' sops files; nobody types a value.

    For each Provided (or NAME) whose file lacks a consumer's recipient (a
    new host or cluster), the file's data key is opened with an age identity
    this machine holds (SOPS_AGE_KEY, SOPS_AGE_KEY_FILE, sops' key file,
    Piceli's stored age identities), or with --via HOST by that host's agent
    with the host's own key, and wrapped for the new recipients. The values
    and the sops MAC (message authentication code) do not change. Exit 0:
    done or nothing to add; 1: a file is missing, incomplete or damaged, or
    a consumer's identity is not stored here; 2: refused (no holder opens
    a file: sops-rewrap-failed).
    """
    from piceli.hosts.model import HostError
    from piceli.infra.machines.model import InfraError
    from piceli.infra.machines.provided import (
        audience,
        check,
        rewrap_local,
        rewrap_via,
        waiting_note,
    )
    from piceli.infra.machines.sops_files import SopsFileError

    target = _module_name(ref)
    chosen = [find_provided(ref, name)] if name is not None else all_provided(ref)
    if not chosen:
        reject("provided-not-found", f"{target} declares no Provided")
    ssh = _via(ref, via) if via is not None else None
    files: list[dict[str, Any]] = []
    unfinished = False
    for provided in chosen:
        try:
            found = check(provided)
        except InfraError as error:  # an age identity in a locked Keychain
            reject(error.code, str(error))
        row: dict[str, Any] = {
            "name": provided.name, "file": provided.file, "state": found.state,
        }  # fmt: skip
        if found.state != "rewrap":
            if found.state == "present":
                say(f"{provided.file}: encrypted to every consumer; nothing to add")
                row["state"] = "nothing-to-do"
            else:
                unfinished = True
                say(
                    f"{provided.file}: {found.state}"
                    + (f" ({found.detail})" if found.detail else "")
                    + f"; next: piceli secrets provide {target} {provided.name}"
                )
                row["next"] = f"piceli secrets provide {target} {provided.name}"
            if found.waiting:
                unfinished = True
                row["waiting"] = [c.identity for c in found.waiting]
            files.append(row)
            continue
        try:
            if ssh is not None:
                added = rewrap_via(provided, ssh[0], known_hosts=ssh[1])
            else:
                added = rewrap_local(provided, os.environ)
        except SopsFileError as error:
            hints = [
                f"with a consumer host that opens it: piceli secrets rewrap {ref} "
                f"{provided.name} --via HOST",
                "or with the owner's key: SOPS_AGE_KEY_FILE=PATH piceli secrets "
                f"rewrap {ref} {provided.name}",
            ]
            reject(error.code, str(error), hints=() if ssh else hints,
                   name=provided.name, file=provided.file)  # fmt: skip
        except HostError as error:
            reject(error.code, str(error), name=provided.name, file=provided.file)
        say(
            f"{provided.file}: added {audience(added)}"
            + (f" (opened on {via})" if via else "")
            + "; the values did not change"
        )
        row.update(state="rewrapped", added=[c.label for c in added])
        if found.waiting:
            unfinished = True
            row["waiting"] = [c.identity for c in found.waiting]
            say(f"  not added: {waiting_note(found.waiting)}")
        files.append(row)
    if as_json:
        done = any(r["state"] == "rewrapped" for r in files)
        emit_json({
            "state": "rewrapped" if done else "nothing-to-do",
            "files": files,
            "complete": not unfinished,
        })  # fmt: skip
    if unfinished:
        raise typer.Exit(EXIT_FAILED)


def register(secrets_app: typer.Typer) -> None:
    settings: dict[str, Any] = {
        "allow_extra_args": True,
        "ignore_unknown_options": True,
    }
    secrets_app.command("provide", context_settings=settings)(secrets_provide)
    secrets_app.command("rewrap")(secrets_rewrap)
