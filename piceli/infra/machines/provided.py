"""Secrets a person provides (a provider's token), kept as sops files (0.109.0).

A :class:`Provided` declares one value only a person can make, such as a
mail provider's SMTP (Simple Mail Transfer Protocol) token::

    mail = Provided("mail", keys=["smtp_token"], purpose="SMTP relay login",
                    consumers=[host, cluster], recipients=["age1..."])

The value lives in one sops file, ``secrets/<name>.yaml`` next to the module
that declares it, encrypted with age to every consumer: a ``NixHost`` (its
``age_identity`` credential), a ``Cluster`` (its GitOps controller's
identity, :func:`gitops_age_identity`) or a literal ``age1...`` recipient,
and to the extra ``recipients`` (the owner's key).

- ``piceli secrets provide REF NAME`` asks each key with a hidden prompt and
  writes the file from public keys only (:func:`write`).
- ``piceli secrets status`` shows one ``provided`` row per declaration
  (:func:`check`: ``present``, ``missing``, ``incomplete``, ``rewrap`` or
  ``damaged``).
- ``piceli secrets rewrap REF`` adds the recipient of a new consumer
  (:func:`rewrap_local`, :func:`rewrap_via`): only public material is added,
  the values do not change.
- :meth:`Provided.sops` binds one key into a pipeline like a hand-written
  ``Sops`` source.

Private keys are read in memory only, to derive a recipient or to open a
file's data key; nothing here prints or returns a value. Importing this
module is side-effect free.
"""

from __future__ import annotations

import re
import sys
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, Any, NamedTuple

from piceli.infra.machines.model import InfraError

if TYPE_CHECKING:
    from piceli.k8s.release_secret_spec import SopsSecretSpec

__all__ = [
    "Consumer",
    "FileCheck",
    "Provided",
    "audience",
    "check",
    "gitops_age_identity",
    "holders",
    "recipients_of",
    "resolve",
    "rewrap_local",
    "rewrap_via",
    "waiting_note",
    "write",
]

#: A key of the sops file: a YAML-safe identifier (no dot: ``Sops(key=)``
#: splits on dots).
_KEY = re.compile(r"[A-Za-z_][A-Za-z0-9_-]{0,62}")
_SUFFIXES = (".yaml", ".yml")


def gitops_age_identity(cluster_name: str) -> str:
    """The local credential (kind ``age-identity``) of a cluster's GitOps controller."""
    return f"{cluster_name}-gitops-age"


def _invalid(message: str) -> InfraError:
    return InfraError("provided-invalid", message)


def _check_recipient(text: Any, what: str) -> str:
    """``text`` if it is an age X25519 recipient (``age1...``)."""
    from piceli.hosts.age import AgeError, bech32_decode

    message = f"{what} is an age recipient (age1...)"
    if not isinstance(text, str) or text != text.strip().lower():
        raise _invalid(message)
    try:
        hrp, raw = bech32_decode(text)
    except AgeError:
        raise _invalid(message) from None
    if hrp != "age" or len(raw) != 32:
        raise _invalid(message)
    return text


def _caller_dir() -> Path | None:
    """The directory of the first calling file outside this module."""
    frame = sys._getframe(1)
    while frame is not None:
        name = str(frame.f_globals.get("__name__", ""))
        generated = frame.f_code.co_filename.startswith("<")
        if name != __name__ and not generated:
            path = frame.f_globals.get("__file__")
            return Path(path).resolve().parent if isinstance(path, str) else None
        frame = frame.f_back  # type: ignore[assignment]
    return None  # pragma: no cover


@dataclass(frozen=True)
class Provided:
    """A secret a person provides, kept in a sops file encrypted to its consumers.

    :param name: A credential-style name (``mail``): lower-case letters,
        digits, ``.``, ``_`` or ``-``.
    :param keys: The values it holds, each asked for by ``piceli secrets
        provide`` (default: one, ``value``).
    :param purpose: What it is for (``piceli secrets status`` shows it).
    :param consumers: What reads it: a ``NixHost`` (its ``age_identity``), a
        ``Cluster`` (its GitOps controller's identity) or an ``age1...``
        recipient.
    :param recipients: More ``age1...`` recipients (the owner's own key).
    :param file: The sops file, relative to ``base`` (default
        ``secrets/<name>.yaml``).
    :param base: The directory ``file`` is relative to (default: the
        directory of the module that declares it, where a pipeline's
        ``Sops`` paths are relative to as well).
    """

    name: str
    keys: Sequence[str] = ("value",)
    purpose: str = ""
    consumers: Sequence[Any] = ()
    recipients: Sequence[str] = ()
    file: str | None = None
    base: Path | None = field(default=None, kw_only=True, compare=False)

    def __post_init__(self) -> None:
        from piceli.hosts.model import NixHost
        from piceli.infra import Cluster
        from piceli.profiles import ProfileError, check_name

        try:
            check_name(self.name)
        except (ProfileError, TypeError):
            raise _invalid(
                "Provided(name=) is a credential name (lower-case letters, digits, "
                "'.', '_' or '-')"
            ) from None
        if isinstance(self.keys, str) or not isinstance(self.keys, Sequence):
            raise _invalid('Provided(keys=) is a list of names (["smtp_token"])')
        keys = tuple(self.keys)
        if not keys or not all(
            isinstance(k, str) and _KEY.fullmatch(k) and k != "sops" for k in keys
        ):
            raise _invalid(
                "Provided(keys=) is a non-empty list of identifiers (letters, "
                "digits, '_' or '-'; not 'sops')"
            )
        if len(set(keys)) != len(keys):
            raise _invalid("Provided(keys=): a key is listed twice")
        object.__setattr__(self, "keys", keys)
        if not isinstance(self.purpose, str):
            raise _invalid("Provided(purpose=) is text")
        if isinstance(self.consumers, str) or not isinstance(self.consumers, Sequence):
            raise _invalid("Provided(consumers=) is a list")
        consumers = tuple(self.consumers)
        for item in consumers:
            if isinstance(item, NixHost):
                if item.age_identity is None:
                    raise _invalid(
                        f"Provided(consumers=): NixHost {item.name} has no "
                        "age_identity, so nothing tells its age recipient"
                    )
            elif isinstance(item, str):
                _check_recipient(item, "a Provided(consumers=) string")
            elif not isinstance(item, Cluster):
                raise _invalid(
                    "Provided(consumers=) holds NixHost, Cluster or age1... recipients"
                )
        object.__setattr__(self, "consumers", consumers)
        if isinstance(self.recipients, str) or not isinstance(
            self.recipients, Sequence
        ):
            raise _invalid("Provided(recipients=) is a list of age1... recipients")
        recipients = tuple(
            _check_recipient(r, "Provided(recipients=)") for r in self.recipients
        )
        object.__setattr__(self, "recipients", recipients)
        if not consumers and not recipients:
            raise _invalid(
                "Provided needs at least one consumer or recipient: nobody could "
                "open its file"
            )
        file = self.file if self.file is not None else f"secrets/{self.name}.yaml"
        posix = PurePosixPath(file) if isinstance(file, str) else None
        if (
            posix is None
            or not file
            or posix.is_absolute()
            or ".." in posix.parts
            or "\\" in file
            or posix.suffix not in _SUFFIXES
        ):
            raise _invalid(
                "Provided(file=) is a relative .yaml path inside the declaring "
                "module's directory (no '..')"
            )
        object.__setattr__(self, "file", str(posix))
        base = self.base
        if base is None:
            base = _caller_dir()
        elif not isinstance(base, (str, Path)):
            raise _invalid("Provided(base=) is a directory")
        object.__setattr__(self, "base", None if base is None else Path(base))

    @property
    def path(self) -> Path:
        """Where the sops file is on this machine."""
        return (self.base if self.base is not None else Path.cwd()) / str(self.file)

    def sops(self, key: str | None = None, **options: Any) -> SopsSecretSpec:
        """A ``Sops`` source of one key, as a pipeline's ``Secrets`` takes it.

        ``key`` defaults to the only key; ``options`` go to ``Sops`` (for
        example ``sops_sha256=``).
        """
        if key is None:
            if len(self.keys) != 1:
                raise _invalid(
                    f"Provided {self.name} has the keys {', '.join(self.keys)}: "
                    f'name one, .sops("{self.keys[0]}")'
                )
            key = self.keys[0]
        if key not in self.keys:
            raise _invalid(
                f"Provided {self.name} has no key {key!r}; its keys: "
                + ", ".join(self.keys)
            )
        from piceli.pipeline.secrets import Sops

        return Sops(str(self.file), key, **options)

    def describe(self) -> dict[str, Any]:
        """Plain data: names, labels and public recipients only."""
        return {
            "kind": "provided",
            "name": self.name,
            "keys": list(self.keys),
            "purpose": self.purpose,
            "file": self.file,
            "consumers": [
                {"label": label, "kind": kind, "identity": identity}
                for label, kind, identity in (_named(c) for c in self.consumers)
            ],
            "recipients": list(self.recipients),
        }


# ------------------------------------------------------------- consumers


class Consumer(NamedTuple):
    """What reads a provided secret, and its recipient on this machine.

    ``kind`` is ``host``, ``cluster`` or ``recipient`` (a literal one);
    ``identity`` the local credential that holds its age identity;
    ``recipient`` its ``age1...`` key (``None`` when that identity is not
    stored here); ``problem`` ``missing`` or ``damaged`` then.
    """

    label: str
    kind: str
    identity: str | None
    recipient: str | None
    problem: str | None = None


def _short(recipient: str) -> str:
    return f"{recipient[:10]}...{recipient[-4:]}"


def _named(item: Any) -> tuple[str, str, str | None]:
    """``(label, kind, identity)`` of a declared consumer."""
    if isinstance(item, str):
        return _short(item), "recipient", None
    from piceli.hosts.model import NixHost

    if isinstance(item, NixHost):
        return item.name, "host", item.age_identity
    return item.name, "cluster", gitops_age_identity(item.name)


def _stored_recipient(identity: str) -> tuple[str | None, str | None]:
    """``(recipient, problem)`` of the age identity stored as ``identity``."""
    from piceli.hosts.age import AgeError, recipient
    from piceli.infra.machines.credential_protection import unavailable
    from piceli.infra.machines.credentials import credential_present, load_credential

    try:
        if not credential_present(identity):
            return None, "missing"
        value = load_credential(identity, "age-identity")
        try:
            return recipient(value), None
        finally:
            del value
    except (InfraError, AgeError, ValueError) as error:
        if isinstance(error, InfraError) and unavailable(error):
            raise
        return None, "damaged"


def resolve(provided: Provided) -> list[Consumer]:
    """Each consumer, then each extra recipient, with its recipient here."""
    found: list[Consumer] = []
    for item in provided.consumers:
        label, kind, identity = _named(item)
        if identity is None:
            found.append(Consumer(label, kind, None, item))
            continue
        public, problem = _stored_recipient(identity)
        found.append(Consumer(label, kind, identity, public, problem))
    for item in provided.recipients:
        found.append(Consumer(_short(item), "recipient", None, item))
    return found


def _join(words: Sequence[str]) -> str:
    if len(words) <= 1:
        return "".join(words)
    return ", ".join(words[:-1]) + " and " + words[-1]


def audience(consumers: Sequence[Consumer]) -> str:
    """``web-1, a-cluster and 1 recipient``: who a file is for."""
    named = [c.label for c in consumers if c.kind != "recipient"]
    literal = len({c.recipient for c in consumers if c.kind == "recipient"})
    if literal:
        named.append(f"{literal} recipient" + ("s" if literal > 1 else ""))
    return _join(named) or "nobody"


def waiting_note(waiting: Sequence[Consumer]) -> str:
    """What a consumer without a stored identity waits for."""
    names = [f"{c.identity} ({c.label})" for c in waiting if c.identity]
    many = len(names) > 1
    return (
        f"age identit{'ies' if many else 'y'} {_join(names)} "
        f"{'are' if many else 'is'} not stored here: piceli secrets setup "
        "generates it (piceli secrets age NAME --generate)"
    )


# ------------------------------------------------------------- the file


@dataclass(frozen=True)
class FileCheck:
    """What a provided secret's file holds against its declaration.

    ``state``: ``present``, ``missing`` (no file), ``incomplete`` (a
    declared key is not in it), ``rewrap`` (a consumer's recipient is not
    in it) or ``damaged`` (not a readable sops file). ``lacking``: declared
    keys the file lacks; ``absent``: resolvable consumers it is not
    encrypted to; ``extra``: recipients in it that nothing declares (only
    told when every consumer resolves here).
    """

    state: str
    detail: str | None
    consumers: tuple[Consumer, ...]
    lacking: tuple[str, ...] = ()
    absent: tuple[Consumer, ...] = ()
    extra: tuple[str, ...] = ()

    @property
    def waiting(self) -> tuple[Consumer, ...]:
        return tuple(c for c in self.consumers if c.recipient is None)


def check(provided: Provided) -> FileCheck:
    """The state of ``provided``'s file (it is read, never decrypted)."""
    from piceli.infra.machines.sops_files import SopsFileError, inspect

    consumers = tuple(resolve(provided))
    waiting = [c for c in consumers if c.recipient is None]
    note = waiting_note(waiting) if waiting else None
    path = provided.path
    if not path.is_file():
        return FileCheck("missing", note, consumers)
    try:
        found = inspect(path)
    except SopsFileError as error:
        return FileCheck("damaged", f"{error} [{error.code}]", consumers)
    if not found.exists:
        return FileCheck("missing", note, consumers)
    held = set(found.keys)
    have = set(found.recipients)
    lacking = tuple(k for k in provided.keys if k not in held)
    resolvable: dict[str, Consumer] = {}
    for consumer in consumers:
        if consumer.recipient is not None:
            resolvable.setdefault(consumer.recipient, consumer)
    absent = tuple(c for r, c in resolvable.items() if r not in have)
    extra = () if waiting else tuple(r for r in found.recipients if r not in resolvable)
    if lacking:
        word = "key" if len(lacking) == 1 else "keys"
        return FileCheck(
            "incomplete", f"lacks the {word} {', '.join(lacking)}",
            consumers, lacking, absent, extra,
        )  # fmt: skip
    if absent:
        total = len(resolvable)
        detail = (
            f"encrypted to {total - len(absent)} of {total} consumers; not to "
            + _join([c.label for c in absent])
        )
        if note:
            detail += f"; {note}"
        return FileCheck("rewrap", detail, consumers, (), absent, extra)
    return FileCheck("present", note, consumers, (), (), extra)


def recipients_of(provided: Provided) -> list[str]:
    """Every recipient the file is written to; ``provided-recipient-unknown``
    when a consumer's identity is not stored here (the file would miss it)."""
    consumers = resolve(provided)
    waiting = [c for c in consumers if c.recipient is None]
    if waiting:
        names = [c.identity for c in waiting if c.identity]
        raise InfraError(
            "provided-recipient-unknown",
            f"{provided.name}: {waiting_note(waiting)}; nothing was written",
            fields={"identities": names},
        )
    found: list[str] = []
    for consumer in consumers:
        if consumer.recipient is not None and consumer.recipient not in found:
            found.append(consumer.recipient)
    return found


def write(
    provided: Provided,
    values: Mapping[str, str],
    *,
    environ: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Encrypt ``values`` (every declared key) to every consumer and
    recipient, into ``provided.path``. Returns what was written (names and
    counts, never a value). :raises InfraError, SopsFileError:"""
    from piceli.infra.machines import sops_files

    if set(values) != set(provided.keys):
        raise InfraError(
            "provided-invalid",
            f"{provided.name} holds the keys {', '.join(provided.keys)}",
        )
    recipients = recipients_of(provided)
    path = provided.path
    path.parent.mkdir(parents=True, exist_ok=True)
    ordered = {key: values[key] for key in provided.keys}
    try:
        sops_files.encrypt_file(path, ordered, recipients, environ=environ)
    finally:
        del ordered
    consumers = resolve(provided)
    return {
        "name": provided.name,
        "file": provided.file,
        "path": str(path),
        "keys": list(provided.keys),
        "consumers": [c.label for c in consumers if c.kind != "recipient"],
        "recipients": len(recipients),
        "audience": audience(consumers),
    }


# ------------------------------------------------------------- re-wrap


def _public(consumers: Sequence[Consumer]) -> list[str]:
    return [c.recipient for c in consumers if c.recipient is not None]


def holders(environ: Mapping[str, str]) -> list[str]:
    """Every age identity this machine holds: sops' own (``SOPS_AGE_KEY``,
    ``SOPS_AGE_KEY_FILE``, its default key files), then each ``age-identity``
    credential of Piceli's store. In memory only; never printed."""
    from piceli.infra.machines import sops_files
    from piceli.infra.machines.credential_protection import unavailable
    from piceli.infra.machines.credentials import (
        credentials_dir,
        load_credential,
        stored_kind,
    )

    found = list(sops_files.local_identities(environ))
    directory = credentials_dir()
    if directory.is_dir():
        for path in sorted(directory.glob("*.json")):
            if not path.is_file() or path.name.startswith("."):
                continue
            try:
                if stored_kind(path.stem)[1] != "age-identity":
                    continue
                value = load_credential(path.stem, "age-identity")
            except InfraError as error:
                if unavailable(error):
                    raise
                continue
            if value not in found:
                found.append(value)
            del value
    return found


def rewrap_local(provided: Provided, environ: Mapping[str, str]) -> list[Consumer]:
    """Add every resolvable consumer the file lacks, opening its data key
    with an identity this machine holds (:func:`holders`). Returns the
    consumers added (none: nothing to do). :raises SopsFileError:"""
    from piceli.infra.machines import sops_files

    found = check(provided)
    if found.state != "rewrap":
        return []
    identities = holders(environ)
    try:
        sops_files.add_recipients(provided.path, _public(found.absent), identities)
    finally:
        del identities
    return list(found.absent)


def rewrap_via(provided: Provided, target: Any, **options: Any) -> list[Consumer]:
    """As :func:`rewrap_local`, but the data key is opened on a host
    (``target``: its ``SshTarget``) by its agent, with the host's own key
    file; only stanzas and public recipients travel. ``options`` go to
    :func:`piceli.hosts.remote.rewrap`. :raises SopsFileError, HostError:"""
    from piceli.hosts import remote
    from piceli.infra.machines import sops_files

    found = check(provided)
    if found.state != "rewrap":
        return []
    stanzas = sops_files.stanzas(provided.path)
    entries = remote.rewrap(target, stanzas, _public(found.absent), **options)
    sops_files.add_entries(provided.path, entries)
    return list(found.absent)
