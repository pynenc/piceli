"""Stored credentials whose value is in the macOS Keychain (0.131.0, opt-in).

``piceli secrets protect NAME`` moves the value of one credential out of
``NAME.json`` into the login Keychain, where macOS encrypts it. The file
stays, as a pointer without a secret: the kind, what is public (the
provider, a Git host, a signing key's public key) and where the value is::

    {"schema": "piceli.credential.v1", "kind": "signing-key",
     "public_key": "ssh-ed25519 …",
     "protected": {"by": "keychain", "account": "release-signing.1f…",
                   "holds": ["value"]}}

``piceli secrets unprotect NAME`` brings it back. A credential nobody
protects is the ``0600`` file it always was.

- **Every reader** goes through :func:`resolve` (``load_credential`` does).
  A value the Keychain does not give up (locked, no session, a machine that
  is not a Mac) is refused with ``infra-credential-locked``; one that is
  gone with ``infra-credential-protected-missing``. Nothing falls back to
  another copy.
- **Every write** to a protected name stays protected (:func:`rewrite`).
- **A new value never overwrites the old one.** Each write makes an item
  with a new account name, reads it back and compares it, then replaces the
  file in one step, and only then removes the item before it.
- **The value is never in an argument list.** macOS' ``security`` program
  gets the command that holds it on its standard input (``security -i``).

``$PICELI_SECURITY`` names another ``security`` program (tests use a fake).
Importing this module is side-effect free.
"""

from __future__ import annotations

import base64
import hmac
import json
import os
import re
import secrets
import subprocess
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from piceli.infra.machines.model import InfraError

__all__ = [
    "LOCKED",
    "MISSING",
    "marker",
    "protect",
    "resolve",
    "unavailable",
    "unprotect",
]

SECURITY_ENV = "PICELI_SECURITY"
SECURITY = "/usr/bin/security"
SERVICE = "piceli-credential"
LOCKED = "infra-credential-locked"
MISSING = "infra-credential-protected-missing"
#: The fields a pointer keeps readable. Everything else goes to the Keychain,
#: so a field a later version adds is hidden until it is listed here.
PUBLIC = frozenset(
    {
        "schema",
        "kind",
        "provider",
        "host",
        "username",
        "known_hosts",
        "public_key",
        "principal",
    }
)
_ACCOUNT = re.compile(r"[a-z0-9._-]{1,100}")
#: ``security -i`` reads lines of at most 4096 bytes and cuts longer ones.
_MAX_LINE = 4000
#: ``security``'s exit code for errSecItemNotFound (-25300, modulo 256).
_NOT_FOUND = 44
#: Long enough for a person to answer macOS' own dialog.
_TIMEOUT = 60.0


def unavailable(error: InfraError) -> bool:
    """Whether ``error`` says a protected value could not be read here (never
    to be taken for a missing or damaged credential)."""
    return error.code in (LOCKED, MISSING)


def marker(name: str, body: object) -> dict[str, Any] | None:
    """The ``protected`` field of a stored credential (``None``: a plain
    one); ``infra-credential-invalid`` when it is malformed."""
    if not isinstance(body, Mapping) or "protected" not in body:
        return None
    found = body["protected"]
    if (
        isinstance(found, dict)
        and found.get("by") == "keychain"
        and isinstance(found.get("account"), str)
        and _ACCOUNT.fullmatch(found["account"])
        and isinstance(found.get("holds"), list)
        and all(isinstance(item, str) for item in found["holds"])
    ):
        return found
    raise InfraError(
        "infra-credential-invalid",
        f"credential {name!r} is protected in a way this Piceli does not know",
    )


# ------------------------------------------------------------- the Keychain


def _program() -> str | None:
    found = os.environ.get(SECURITY_ENV) or SECURITY
    return found if Path(found).is_file() else None


def _locked(name: str, why: str) -> InfraError:
    return InfraError(
        "infra-credential-locked",
        f"credential {name!r} is in the macOS Keychain, and {why}",
    )


def _security(name: str, *args: str, line: str | None = None) -> tuple[int, str]:
    """``security``'s exit code and output. ``line`` (it may hold a value)
    goes to standard input; ``args`` never holds one."""
    program = _program()
    if program is None:
        raise _locked(name, f"this machine has no {SECURITY}")
    try:
        done = subprocess.run(
            [program, *args],
            input=line or "",
            capture_output=True,
            text=True,
            timeout=_TIMEOUT,
            check=False,
        )
    except subprocess.TimeoutExpired:
        raise _locked(
            name, f"it did not answer in {_TIMEOUT:.0f} seconds (a dialog is waiting?)"
        ) from None
    except (OSError, UnicodeDecodeError):
        raise _locked(name, "the security program did not run") from None
    return done.returncode, done.stdout


def _get(name: str, account: str) -> str:
    code, out = _security(
        name, "find-generic-password", "-a", account, "-s", SERVICE, "-w"
    )
    if code == _NOT_FOUND:
        raise InfraError(
            "infra-credential-protected-missing",
            f"the value of credential {name!r} is no longer in this machine's Keychain",
        )
    if code != 0:
        raise _locked(
            name,
            f"it could not be read here (security exit {code}): the Keychain is "
            "locked or this session may not use it",
        )
    return out.rstrip("\n")


def _forget(name: str, account: str) -> None:
    """Remove an item (one already gone is fine)."""
    code, _ = _security(name, "delete-generic-password", "-a", account, "-s", SERVICE)
    if code not in (0, _NOT_FOUND):
        raise _locked(name, f"its item could not be deleted (security exit {code})")


def _forget_quietly(name: str, account: str) -> bool:
    try:
        _forget(name, account)
    except InfraError:
        return False
    return True


def _pointer(name: str, body: Mapping[str, Any]) -> dict[str, Any]:
    """Put the secret fields of ``body`` in a new Keychain item, read it back
    and compare; the pointer to store in its place."""
    hidden = {k: v for k, v in body.items() if k not in PUBLIC and k != "protected"}
    parts = hidden.get("parts")
    payload = base64.b64encode(json.dumps(hidden, sort_keys=True).encode()).decode()
    account = f"{name}.{secrets.token_hex(8)}"
    line = (
        f"add-generic-password -a {account} -s {SERVICE} -l piceli-{name} "
        f"-w {payload}\n"
    )
    if len(line) > _MAX_LINE:
        raise InfraError(
            "infra-credential-protect-refused",
            f"credential {name!r} is too long for a Keychain item (about 2800 "
            "bytes); nothing was changed",
        )
    # Its exit code is not enough: only a copy that reads back is trusted.
    try:
        _security(name, "-i", line=line)
        same = hmac.compare_digest(_get(name, account).encode(), payload.encode())
    except InfraError as error:
        _forget_quietly(name, account)
        raise _locked(
            name, "a new value could not be stored and read back; nothing was changed"
        ) from error
    if not same:
        _forget_quietly(name, account)
        raise _locked(name, "it returned another value; nothing was changed")
    public = {k: v for k, v in body.items() if k in PUBLIC}
    holds = sorted(parts) if isinstance(parts, dict) else ["value"]
    return {
        **public,
        "protected": {"by": "keychain", "account": account, "holds": holds},
    }


# ------------------------------------------------------------- the store


def resolve(name: str, body: Mapping[str, Any]) -> dict[str, Any]:
    """The whole credential: ``body`` itself when it is plain, else with the
    value the Keychain holds (``infra-credential-locked``,
    ``infra-credential-protected-missing``)."""
    held = marker(name, body)
    if held is None:
        return dict(body)
    payload = _get(name, held["account"])  # an InfraError is a ValueError too
    try:
        hidden = json.loads(base64.b64decode(payload, validate=True))
    except ValueError:
        hidden = None
    if not isinstance(hidden, dict):
        raise InfraError(
            "infra-credential-invalid",
            f"the Keychain item of credential {name!r} is not one Piceli wrote",
        )
    return {**hidden, **{k: v for k, v in body.items() if k != "protected"}}


def rewrite(name: str, content: Mapping[str, Any], held: Mapping[str, Any]) -> Path:
    """Store new ``content`` under a protected name: it stays protected."""
    from piceli.infra.machines.credentials import write_file

    pointer = _pointer(name, content)
    try:
        path = write_file(name, pointer)
    except OSError:
        _forget_quietly(name, pointer["protected"]["account"])
        raise
    # The old value is out of use; an item that stays behind is still
    # encrypted, and failing now would hide that the new one is stored.
    _forget_quietly(name, held["account"])
    return path


def forget(name: str, body: object) -> None:
    """Remove the Keychain item of a credential about to be deleted."""
    try:
        held = marker(name, body)
    except InfraError:
        return  # damaged: only its file is known
    if held is not None:
        _forget(name, held["account"])


def protect(name: str) -> dict[str, Any]:
    """Move the value of ``name`` into the Keychain: a new item, read back
    and compared, then the file replaced by a pointer."""
    from piceli.infra.machines.credential_parts import require_complete
    from piceli.infra.machines.credentials import KINDS, read_stored, write_file

    path, body = read_stored(name)
    kind = body.get("kind")
    if marker(name, body) is not None:
        resolve(name, body)
        return _result("already-protected", name, kind, path)
    if kind not in KINDS:
        raise InfraError(
            "infra-credential-invalid", f"credential {name!r} is of no known kind"
        )
    require_complete(name)
    if kind in ("provider-token", "s3-keys") and not isinstance(
        body.get("parts"), dict
    ):
        raise InfraError(
            "infra-credential-protect-refused",
            f"credential {name!r} was stored as one value by an old Piceli; store "
            "it again by part first (piceli secrets provider|s3 NAME --prompt)",
        )
    if _program() is None:
        raise InfraError(
            "infra-credential-protect-refused",
            f"this machine has no macOS Keychain ({SECURITY}); nothing was changed",
        )
    before = path.stat()
    pointer = _pointer(name, body)
    account = pointer["protected"]["account"]
    try:
        if read_stored(name)[1] != body:
            raise InfraError(
                "infra-credential-protect-refused",
                f"credential {name!r} changed meanwhile; run the command again",
            )
        write_file(name, pointer, mtime=before.st_mtime)
    except (InfraError, OSError):
        _forget_quietly(name, account)
        raise
    return _result("protected", name, kind, path)


def unprotect(name: str) -> dict[str, Any]:
    """Bring the value of ``name`` back into its ``0600`` file, read it back,
    then remove the Keychain item."""
    from piceli.infra.machines.credentials import read_stored, write_file

    path, body = read_stored(name)
    kind = body.get("kind")
    held = marker(name, body)
    if held is None:
        return _result("not-protected", name, kind, path)
    whole = resolve(name, body)
    write_file(name, whole, mtime=path.stat().st_mtime)
    if read_stored(name)[1] != whole:
        raise InfraError(
            "infra-credential-invalid",
            f"credential {name!r} did not read back; its Keychain item was kept",
        )
    removed = _forget_quietly(name, held["account"])
    return {
        **_result("unprotected", name, kind, path),
        "keychain_item_removed": removed,
    }


def _result(state: str, name: str, kind: object, path: Path) -> dict[str, Any]:
    return {"state": state, "name": name, "kind": kind, "path": str(path)}
