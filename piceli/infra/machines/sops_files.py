"""sops files of provided secrets: write, inspect, add recipients (0.109.0).

A provided secret lives in ``secrets/<name>.yaml``: a sops YAML file
encrypted with age to several recipients. :func:`encrypt_file` writes it
with the ``sops`` binary from public keys only (the values go on its stdin,
never in an argument or a clear file). :func:`inspect` reads its keys and
recipients without decrypting. :func:`add_recipients` gives it a new
recipient as ``sops updatekeys`` does: it opens the sops data key from one
``sops.age`` stanza and appends a stanza for the new recipient; the values,
the ``mac`` and ``lastmodified`` stay as they are, so sops still decrypts
it. :func:`piceli.hosts.remote.rewrap` does the same on a host whose key
opens the file.

Importing this module is side-effect free.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
import tempfile
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

__all__ = [
    "SopsFile",
    "SopsFileError",
    "add_entries",
    "add_recipients",
    "encrypt_file",
    "inspect",
    "local_identities",
    "stanzas",
]

#: How long one ``sops encrypt`` may take.
SOPS_SECONDS = 60
_KEY_PREFIX = "AGE-SECRET-KEY-"


class SopsFileError(Exception):
    """A sops file that cannot be read, written or given a recipient.

    Codes: ``sops-file-invalid``, ``sops-file-missing``, ``sops-tool-missing``,
    ``sops-encrypt-failed``, ``sops-rewrap-failed``. A message never holds a
    value."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


@dataclass(frozen=True)
class SopsFile:
    """What a sops file shows without decrypting: its keys and recipients."""

    path: Path
    exists: bool
    keys: tuple[str, ...]
    recipients: tuple[str, ...]


def _check_recipients(recipients: Sequence[str], code: str) -> list[str]:
    from piceli.hosts.age import AgeError, bech32_decode

    out: list[str] = []
    for r in recipients:
        try:
            hrp, raw = bech32_decode(str(r).strip())
        except AgeError:
            hrp, raw = "", b""
        if hrp != "age" or len(raw) != 32 or str(r).strip() != str(r).strip().lower():
            raise SopsFileError(
                code, f"not an age recipient (age1...): {str(r)[:80]!r}"
            )
        if r.strip() not in out:
            out.append(r.strip())
    return out


def _load(path: Path) -> dict[str, Any] | None:
    """The parsed file, ``None`` when it does not exist."""
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None
    except (OSError, UnicodeDecodeError):
        raise SopsFileError("sops-file-invalid", f"{path} could not be read") from None
    return _parse(text, path)


def _parse(text: str, path: Path) -> dict[str, Any]:
    import yaml

    try:
        body = yaml.safe_load(text)
    except yaml.YAMLError:
        raise SopsFileError("sops-file-invalid", f"{path} is not YAML") from None
    if not isinstance(body, dict) or not isinstance(body.get("sops"), dict):
        raise SopsFileError(
            "sops-file-invalid", f"{path} is not a sops file (no sops:)"
        )
    age = body["sops"].get("age") or []
    if not isinstance(age, list) or not all(
        isinstance(e, dict) and isinstance(e.get("enc"), str) for e in age
    ):
        raise SopsFileError("sops-file-invalid", f"{path} has a malformed sops.age")
    return body


def inspect(path: Path) -> SopsFile:
    """The file's keys (all but ``sops``) and age recipients; a missing file
    gives ``exists=False``."""
    body = _load(path)
    if body is None:
        return SopsFile(path=path, exists=False, keys=(), recipients=())
    age = body["sops"].get("age") or []
    return SopsFile(
        path=path,
        exists=True,
        keys=tuple(str(k) for k in body if k != "sops"),
        recipients=tuple(str(e.get("recipient") or "") for e in age),
    )


def stanzas(path: Path) -> list[str]:
    """The ``enc`` texts (armored age files) of the file's ``sops.age``."""
    body = _load(path)
    if body is None:
        raise SopsFileError("sops-file-missing", f"{path} does not exist")
    return [str(e["enc"]) for e in body["sops"].get("age") or []]


def _write(path: Path, data: bytes) -> None:
    """``data`` to ``path``: a temporary file in its directory, ``0644``,
    renamed over it."""
    path.parent.mkdir(parents=True, exist_ok=True)
    handle, temp = tempfile.mkstemp(
        dir=path.parent, prefix=f".{path.name}.", suffix=".tmp"
    )
    try:
        with os.fdopen(handle, "wb") as out:
            out.write(data)
        os.chmod(temp, 0o644)
        os.replace(temp, path)
    finally:
        if os.path.exists(temp):
            os.unlink(temp)


def encrypt_file(
    path: Path,
    values: Mapping[str, str],
    recipients: Sequence[str],
    *,
    sops: str = "sops",
    environ: Mapping[str, str] | None = None,
) -> None:
    """Write ``values`` (keys in their order) to ``path`` as a sops YAML file
    encrypted to ``recipients``; an existing file is replaced.

    The plaintext goes on ``sops encrypt``'s stdin. ``--config`` points to an
    empty file, so no ``.sops.yaml`` above ``path`` changes the recipients
    or what is encrypted (its ``encrypted_regex`` would apply even with
    ``--age``)."""
    import yaml

    to = _check_recipients(recipients, "sops-encrypt-failed")
    if not to:
        raise SopsFileError("sops-encrypt-failed", "no recipient to encrypt to")
    if not values or not all(
        isinstance(k, str) and k and k != "sops" and isinstance(v, str)
        for k, v in values.items()
    ):
        raise SopsFileError(
            "sops-encrypt-failed", "values must be text under keys other than sops"
        )
    env = dict(os.environ if environ is None else environ)
    tool = sops if os.sep in sops else shutil.which(sops, path=env.get("PATH"))
    if not tool:
        raise SopsFileError("sops-tool-missing", f"{sops} was not found on PATH")
    plain = yaml.safe_dump(
        dict(values),
        sort_keys=False,
        default_flow_style=False,
        allow_unicode=True,
        width=1 << 20,
    ).encode("utf-8")
    with tempfile.TemporaryDirectory(prefix="piceli-sops-") as scratch:
        config = Path(scratch) / "sops.yaml"
        config.write_text("", encoding="utf-8")
        argv = [
            tool, "--config", str(config), "encrypt",
            "--age", ",".join(to),
            "--input-type", "yaml", "--output-type", "yaml",
            "--filename-override", str(path),
        ]  # fmt: skip
        try:
            done = subprocess.run(
                argv,
                input=plain,
                capture_output=True,
                timeout=SOPS_SECONDS,
                env={
                    "PATH": env.get("PATH", os.defpath),
                    "HOME": env.get("HOME", scratch),
                },
                cwd=scratch,
            )
        except FileNotFoundError:
            raise SopsFileError(
                "sops-tool-missing", f"{sops} could not be run"
            ) from None
        except (OSError, subprocess.TimeoutExpired):
            raise SopsFileError(
                "sops-encrypt-failed", f"sops encrypt did not finish in {SOPS_SECONDS}s"
            ) from None
    if done.returncode != 0 or not done.stdout:
        said = _said(done.stderr, values)
        raise SopsFileError(
            "sops-encrypt-failed", "sops encrypt failed" + (f": {said}" if said else "")
        )
    _parse(done.stdout.decode("utf-8", "replace"), path)
    _write(path, done.stdout)


def _said(stderr: bytes | None, values: Mapping[str, str]) -> str:
    """The last line sops printed, unless it holds a value."""
    lines = [
        line.strip() for line in (stderr or b"").decode("utf-8", "replace").splitlines()
    ]
    last = next((line for line in reversed(lines) if line), "")[:200]
    if any(v and v in last for v in values.values()):
        return ""
    return "".join(c for c in last if c.isprintable())


_TOP = re.compile(r"sops:\s*(#.*)?")
_AGE = re.compile(r"age:\s*(#.*)?")


def _indent(line: str) -> int:
    return len(line) - len(line.lstrip(" "))


def _entry_lines(entry: Mapping[str, str], indent: int) -> list[str]:
    pad = " " * indent
    enc = str(entry["enc"])
    body = [f"{pad}    {line}" if line else "" for line in enc.rstrip("\n").split("\n")]
    return [f"{pad}- enc: |", *body, f"{pad}  recipient: {entry['recipient']}"]


def _with_entries(text: str, entries: Sequence[Mapping[str, str]]) -> str:
    """``text`` with ``entries`` appended to ``sops.age``: a textual edit, so
    every other line (values, comments, the ``mac``) stays as it is."""
    lines = text.split("\n")
    top = next((i for i, line in enumerate(lines) if _TOP.fullmatch(line)), None)
    if top is None:
        raise ValueError("no top-level sops:")
    end = next(
        (
            i
            for i in range(top + 1, len(lines))
            if lines[i].strip() and not lines[i].startswith((" ", "#"))
        ),
        len(lines),
    )
    children = [i for i in range(top + 1, end) if lines[i].strip()]
    if not children:
        raise ValueError("empty sops:")
    child = _indent(lines[children[0]])
    age = next(
        (
            i
            for i in children
            if _indent(lines[i]) == child and _AGE.fullmatch(lines[i].strip())
        ),
        None,
    )
    if age is None:
        # No age recipient yet: a new sops.age as the first child.
        added = [" " * child + "age:"]
        for entry in entries:
            added += _entry_lines(entry, child + 4)
        return "\n".join(lines[: top + 1] + added + lines[top + 1 :])
    items = [i for i in range(age + 1, end) if lines[i].strip()]
    if not items or not lines[items[0]].lstrip().startswith("- "):
        raise ValueError("sops.age is not a block list")
    item = _indent(lines[items[0]])
    if item < child:
        raise ValueError("sops.age is not a block list")
    last = age
    for i in items:
        if _indent(lines[i]) < item or (
            _indent(lines[i]) == item and not lines[i].lstrip().startswith("- ")
        ):
            break
        last = i
    added = []
    for entry in entries:
        added += _entry_lines(entry, item)
    return "\n".join(lines[: last + 1] + added + lines[last + 1 :])


def add_entries(path: Path, entries: Sequence[Mapping[str, str]]) -> None:
    """Append ``{recipient, enc}`` entries to the file's ``sops.age`` (one
    for a recipient already there is skipped); everything else stays."""
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        raise SopsFileError("sops-file-missing", f"{path} does not exist") from None
    except (OSError, UnicodeDecodeError):
        raise SopsFileError("sops-file-invalid", f"{path} could not be read") from None
    before = _parse(text, path)
    have = {str(e.get("recipient") or "") for e in before["sops"].get("age") or []}
    new: list[dict[str, str]] = []
    for entry in entries:
        r = str(entry.get("recipient") or "").strip()
        enc = str(entry.get("enc") or "")
        _check_recipients([r], "sops-file-invalid")
        if "-----BEGIN AGE ENCRYPTED FILE-----" not in enc:
            raise SopsFileError(
                "sops-file-invalid", f"the entry for {r} is not an age file"
            )
        if r in have:
            continue
        have.add(r)
        new.append({"recipient": r, "enc": enc if enc.endswith("\n") else enc + "\n"})
    if not new:
        return
    try:
        changed = _with_entries(text, new)
    except ValueError as error:
        raise SopsFileError("sops-file-invalid", f"{path}: {error}") from None
    after = _parse(changed, path)
    # The edit must change sops.age only, by exactly the new entries.
    wanted = dict(before)
    wanted["sops"] = dict(before["sops"])
    wanted["sops"]["age"] = list(before["sops"].get("age") or []) + new
    if after != wanted or list(after) != list(before):
        raise SopsFileError(
            "sops-file-invalid", f"{path}: sops.age could not be edited"
        )
    _write(path, changed.encode("utf-8"))


def add_recipients(
    path: Path, recipients: Sequence[str], identities: Sequence[str]
) -> list[str]:
    """Give the file the ``recipients`` it lacks, opening its data key with
    one of ``identities`` (a local holder); the recipients added."""
    from piceli.hosts.age import AgeError, rewrap_stanzas

    wanted = _check_recipients(recipients, "sops-rewrap-failed")
    info = inspect(path)
    if not info.exists:
        raise SopsFileError("sops-file-missing", f"{path} does not exist")
    missing = [r for r in wanted if r not in info.recipients]
    if not missing:
        return []
    try:
        entries = rewrap_stanzas(stanzas(path), identities, missing)
    except AgeError:
        raise SopsFileError(
            "sops-rewrap-failed", f"no local age identity opens {path}"
        ) from None
    add_entries(path, entries)
    return missing


def _identities(text: str) -> list[str]:
    from piceli.hosts.age import AgeError, check_identity

    out = []
    for line in text.splitlines():
        line = line.strip()
        if not line.startswith(_KEY_PREFIX):
            continue
        try:
            out.append(check_identity(line))
        except AgeError:
            continue
    return out


def _read(path: str) -> str:
    try:
        return Path(path).expanduser().read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return ""


def local_identities(environ: Mapping[str, str]) -> list[str]:
    """The age identities sops would use here: ``SOPS_AGE_KEY``,
    ``SOPS_AGE_KEY_FILE`` and sops' default key file (``sops/age/keys.txt``
    under ``XDG_CONFIG_HOME``, else the user's configuration directory).
    A file that is missing or unreadable gives nothing."""
    texts = [environ.get("SOPS_AGE_KEY") or ""]
    if environ.get("SOPS_AGE_KEY_FILE"):
        texts.append(_read(environ["SOPS_AGE_KEY_FILE"]))
    home = environ.get("HOME") or ""
    if environ.get("XDG_CONFIG_HOME"):
        defaults = [os.path.join(environ["XDG_CONFIG_HOME"], "sops", "age", "keys.txt")]
    elif home:
        defaults = [os.path.join(home, ".config", "sops", "age", "keys.txt")]
        if sys.platform == "darwin":
            defaults.insert(
                0,
                os.path.join(
                    home, "Library", "Application Support", "sops", "age", "keys.txt"
                ),
            )
    else:
        defaults = []
    texts += [_read(p) for p in defaults]
    out: list[str] = []
    for text in texts:
        for identity in _identities(text):
            if identity not in out:
                out.append(identity)
    return out
