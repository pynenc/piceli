"""``piceli secrets backup|restore|protect|unprotect``: the secret store at rest.

- ``secrets backup --to PATH [--recipient R]... [--recipients-file F]
  [--force] [--single-recipient]`` streams every file of the store and the
  profiles into ``age``; the recipients are remembered for the next backup.
  At least two recipients, unless ``--single-recipient`` (recorded).
- ``secrets backup-key --out PATH [--add] [--force]`` creates the offline
  age key of the recommended pair, writes it to PATH (``0600``) and prints
  only its ``age1…`` recipient.
- ``secrets restore PATH [--identity FILE] [--approve DIGEST]`` decrypts,
  validates and restores; a store that is not empty gets a plan first (exit
  3).
- ``secrets protect NAME`` and ``secrets unprotect NAME`` (0.131.0) move one
  credential's value into the macOS Keychain and back
  (:mod:`piceli.infra.machines.credential_protection`).

Values are never printed. Machine output is one JSON object on stdout; human
text on stderr. Importing this module is side-effect free.
"""

from __future__ import annotations

from pathlib import Path
from typing import Annotated

import typer

from piceli.cli_contract import EXIT_APPROVAL, emit_json, reject, say


def backup_secrets(
    to: Annotated[
        Path | None,
        typer.Option(
            "--to",
            help="The encrypted archive to write (age format); required",
            show_default=False,
        ),
    ] = None,
    recipient: Annotated[
        list[str] | None,
        typer.Option(
            "--recipient",
            help="An age (age1...), plugin (age1yubikey1...) or SSH public key; "
            "repeatable; remembered for later backups",
        ),
    ] = None,
    recipients_file: Annotated[
        Path | None,
        typer.Option(
            "--recipients-file", help="A file of recipients, one per line (age -R)"
        ),
    ] = None,
    force: Annotated[
        bool, typer.Option("--force", help="Replace an existing backup file")
    ] = False,
    single_recipient: Annotated[
        bool,
        typer.Option(
            "--single-recipient",
            help="Allow one recipient (losing it loses the store and the backup "
            "together); recorded in the backup and its marker",
        ),
    ] = False,
    only: Annotated[
        list[str] | None,
        typer.Option(
            "--only",
            help="Only this credential (repeatable): a transfer to another "
            "machine, such as a build host; needs --recipient, allows one, and "
            "is not a backup of this store",
        ),
    ] = None,
    json_output: Annotated[
        bool, typer.Option("--json", help="Print one JSON object on stdout")
    ] = False,
) -> None:
    """Write the whole secret store, encrypted with age, to one file (never printed).

    It needs at least two recipients, kept apart: an age key whose identity
    lives in your password manager, plus an offline age key (piceli secrets
    backup-key --out PATH --add: paper or USB) or an age-plugin-yubikey
    identity. With one, losing that key loses the store and its backup
    together: it is refused unless --single-recipient.

    --only NAME (repeatable) writes just those credentials for another
    machine (a build host's signing key and S3 write pair), encrypted to its
    --recipient; one recipient is enough, the manifest says only: true, and
    the last backup's marker and the remembered recipients do not change.
    On that machine: piceli secrets restore PATH --identity KEY.
    """
    from piceli.infra.machines import secrets_backup as sb
    from piceli.k8s.cli.infra import _guard

    if to is None:
        reject("secrets-backup-destination-missing", _needs_destination(only or []))
    with _guard():
        chosen = sb.parse_recipients(recipient or [], recipients_file)
        result = sb.backup(
            to, chosen, force=force, single_recipient=single_recipient,
            only=only or (),
        )  # fmt: skip
    if result["only"]:
        names = ", ".join(e["name"] for e in result["entries"])
        say(
            f"wrote {names} to {result['path']} for {len(result['recipients'])} "
            f"recipient(s); {result['sha256']}; no value was printed"
        )
        say(
            "  not a backup of this store (the last backup is unchanged); on the "
            "receiving machine: piceli secrets restore PATH --identity KEY, then "
            "delete the file on both machines"
        )
        emit_json(result)
        return
    say(
        f"backed up {result['count']} files to {result['path']} for "
        f"{len(result['recipients'])} recipient(s); {result['sha256']}; no value "
        "was printed"
    )
    for item in result["skipped"]:
        say(f"  skipped {item['area']}/{item['path']}: {item['why']}")
    for report in result["incomplete"]:
        say(f"  incomplete: {report['message']}")
    if result["single_recipient"]:
        say(
            "  single recipient (--single-recipient, recorded): losing that key loses "
            "the store and this backup; add an offline key with piceli secrets "
            "backup-key --out PATH --add"
        )
    emit_json(result)


def _needs_destination(only: list[str]) -> str:
    """What to type instead: the full form, shorter once recipients are
    remembered."""
    from piceli.infra.machines.secrets_backup import load_config

    if only:
        names = " ".join(f"--only {name}" for name in only)
        return (
            f"say which file to write: piceli secrets backup {names} --to FILE "
            "--recipient age1... (the age recipient of the machine that receives them)"
        )
    full = (
        "piceli secrets backup --to FILE --recipient age1... --recipient age1... "
        "(two keys kept apart; piceli secrets backup-key --out PATH --add makes "
        "the offline one)"
    )
    if len(load_config().get("recipients") or ()) >= 2:
        return (
            "say which file to write: piceli secrets backup --to FILE [--force] "
            f"uses the remembered recipients; to name others: {full}"
        )
    return f"say which file to write, outside the store: {full}"


def backup_key(
    out: Annotated[
        Path,
        typer.Option(
            "--out",
            help="Where to write the private key (outside the store; offline: a "
            "USB drive, or print it and delete the file)",
        ),
    ],
    add: Annotated[
        bool,
        typer.Option("--add", help="Add its recipient to the remembered recipients"),
    ] = False,
    force: Annotated[
        bool, typer.Option("--force", help="Replace an existing file at --out")
    ] = False,
    json_output: Annotated[
        bool, typer.Option("--json", help="Print one JSON object on stdout")
    ] = False,
) -> None:
    """Create the offline age key for backups: prints only its age1... recipient.

    The private key is written to --out (mode 0600; refused inside the store,
    and over an existing file without --force) and never printed. It is the
    only copy: keep it offline (paper or USB), away from this machine and the
    password manager that holds the other recipient's identity. --add puts
    its recipient among those the next piceli secrets backup uses.
    """
    from piceli.infra.machines import secrets_backup as sb
    from piceli.k8s.cli.infra import _guard

    with _guard():
        result = sb.generate_backup_key(out, force=force, add=add)
    say(f"wrote the private key to {result['path']} (0600); it was not printed")
    say(
        "  it is the only copy: keep it offline (print it, or move it to a USB "
        "drive) and delete it from this machine"
    )
    say(f"recipient: {result['recipient']}")
    if add:
        say(f"  remembered recipients: {len(result['recipients'])}")
    else:
        say("  add it to backups: --recipient with it, or run again with --add")
    emit_json(result)


def restore_secrets(
    path: Annotated[
        Path, typer.Argument(help="The encrypted archive", show_default=False)
    ],
    identity: Annotated[
        Path | None,
        typer.Option(
            "--identity",
            help="An age identity file (age -i); without it age asks for a "
            "passphrase or uses its plugins",
        ),
    ] = None,
    approve: Annotated[
        str | None,
        typer.Option("--approve", help="The plan digest, to restore into a used store"),
    ] = None,
    json_output: Annotated[
        bool, typer.Option("--json", help="Print one JSON object on stdout")
    ] = False,
) -> None:
    """Restore the secret store from an encrypted backup (plans first when not empty)."""
    from piceli.infra.machines import secrets_backup as sb
    from piceli.k8s.cli.infra import _guard

    with _guard():
        result = sb.restore(path, identity, approve)
    for name in result["without_value"]:
        say(
            f"  skipped {name}: the backup holds no value for it (it was in a "
            "Keychain, and a Piceli before 0.131.0 made the backup)"
        )
    groups = (("add", "add"), ("identical", "identical"), ("differ", "replace"))
    if result["state"] == "approval-required":
        for key, verb in groups:
            for entry in result[key]:
                say(f"  {verb:9} {entry['area']}/{entry['name']} ({entry['kind']})")
        command = f"piceli secrets restore {path}"
        if identity is not None:
            command += f" --identity {identity}"
        command += f" --approve {result['digest']}"
        say(f"the store is not empty; nothing was written; to restore: {command}")
        emit_json({**result, "approve_command": command})
        raise typer.Exit(EXIT_APPROVAL)
    say(
        f"restored {len(result['added'])} new and {len(result['replaced'])} replaced "
        f"files ({len(result['identical'])} identical) into {result['credentials_dir']}; "
        "no value was printed"
    )
    for name in result["unprotected"]:
        say(
            f"  {name} was in the Keychain of the machine that made the backup and "
            f"is a plain 0600 file here; on a Mac: piceli secrets protect {name}"
        )
    emit_json(result)


def protect_secret(
    name: Annotated[
        str, typer.Argument(help="The stored credential", show_default=False)
    ],
) -> None:
    """Move one stored credential's value into the macOS Keychain (never printed).

    The new Keychain item is read back and compared before the plain copy is
    removed. Commands read it as before while the login Keychain is unlocked
    (you are logged in). Where it is locked, over SSH or in a job without a
    session, they stop with infra-credential-locked: do not protect what a
    build host or an unattended job reads.
    """
    from piceli.infra.machines.credential_protection import protect
    from piceli.k8s.cli.infra import _guard

    with _guard():
        result = protect(name)
    if result["state"] == "already-protected":
        say(f"credential {name} is in the Keychain already, and it reads")
    else:
        say(
            f"moved the value of {name} into the macOS Keychain (read back and "
            f"compared) and out of {result['path']}; it was not printed"
        )
        say(f"  to undo it: piceli secrets unprotect {name}")
    emit_json(result)


def unprotect_secret(
    name: Annotated[
        str, typer.Argument(help="The stored credential", show_default=False)
    ],
) -> None:
    """Bring a protected credential back into its 0600 file (never printed)."""
    from piceli.infra.machines.credential_protection import unprotect
    from piceli.k8s.cli.infra import _guard

    with _guard():
        result = unprotect(name)
    if result["state"] == "not-protected":
        say(f"credential {name} is a plain 0600 file already")
    else:
        say(
            f"credential {name} is a plain 0600 file again ({result['path']}); "
            "it was not printed"
        )
        if not result["keychain_item_removed"]:
            say(
                "  its Keychain item could not be deleted: remove the one named "
                f"piceli-{name} in Keychain Access"
            )
    emit_json(result)


def register(secrets_app: typer.Typer) -> None:
    secrets_app.command("backup")(backup_secrets)
    secrets_app.command("backup-key")(backup_key)
    secrets_app.command("restore")(restore_secrets)
    secrets_app.command("protect")(protect_secret)
    secrets_app.command("unprotect")(unprotect_secret)
