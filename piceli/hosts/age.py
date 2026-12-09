"""age X25519 identities: a host's bootstrap secret for sops-nix (0.24.0).

``piceli secrets age NAME --generate`` keeps an identity in Piceli's local
credentials and prints its recipient (``age1...``) for ``.sops.yaml``;
``piceli host secrets`` puts it on the host as sops-nix's
``sops.age.keyFile``. The encoding is age's: Bech32 (BIP 173, without its
90-character limit) of the 32-byte X25519 scalar under the upper-case
``AGE-SECRET-KEY-`` prefix, and of the public key under ``age``.

0.109.0: :func:`encrypt`, :func:`decrypt` and :func:`rewrap_stanzas` are
age v1 (https://age-encryption.org/v1) for X25519 recipients only, with
``cryptography``: a provided secret's sops file gets a new recipient by
opening the sops data key from one existing stanza and wrapping it again,
as ``sops updatekeys`` does. Other stanza types (scrypt, ssh) are skipped.

Importing this module is side-effect free.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import os
import re
from collections.abc import Sequence

__all__ = [
    "AgeError",
    "bech32_decode",
    "bech32_encode",
    "check_identity",
    "decrypt",
    "encrypt",
    "generate_identity",
    "recipient",
    "rewrap_stanzas",
]

_CHARSET = "qpzry9x8gf2tvdw0s3jn54khce6mua7l"
_GENERATOR = (0x3B6A57B2, 0x26508E6D, 0x1EA119FA, 0x3D4233DD, 0x2A1462B3)
SECRET_PREFIX = "AGE-SECRET-KEY-"
PUBLIC_PREFIX = "age"


class AgeError(ValueError):
    """Not an age identity (the code is ``infra-credential-invalid``)."""

    code = "infra-credential-invalid"


def _polymod(values: list[int]) -> int:
    check = 1
    for value in values:
        top = check >> 25
        check = (check & 0x1FFFFFF) << 5 ^ value
        for i in range(5):
            if (top >> i) & 1:
                check ^= _GENERATOR[i]
    return check


def _expand(hrp: str) -> list[int]:
    return [ord(c) >> 5 for c in hrp] + [0] + [ord(c) & 31 for c in hrp]


def _convert(data: bytes | list[int], source: int, target: int, pad: bool) -> list[int]:
    acc, bits, out = 0, 0, []
    for value in data:
        acc = (acc << source) | value
        bits += source
        while bits >= target:
            bits -= target
            out.append((acc >> bits) & ((1 << target) - 1))
    if pad and bits:
        out.append((acc << (target - bits)) & ((1 << target) - 1))
    elif not pad and (bits >= source or (acc << (target - bits)) & ((1 << target) - 1)):
        raise AgeError("bech32: bad padding")
    return out


def bech32_encode(hrp: str, data: bytes) -> str:
    """Lower-case Bech32 of ``data`` (8-bit bytes) under ``hrp``."""
    hrp = hrp.lower()
    words = _convert(data, 8, 5, True)
    check = _polymod(_expand(hrp) + words + [0] * 6) ^ 1
    words += [(check >> 5 * (5 - i)) & 31 for i in range(6)]
    return hrp + "1" + "".join(_CHARSET[w] for w in words)


def bech32_decode(text: str) -> tuple[str, bytes]:
    """``(hrp, bytes)`` of a Bech32 string (one case only, checksum checked)."""
    if text.lower() != text and text.upper() != text:
        raise AgeError("bech32: mixed case")
    lowered = text.lower()
    hrp, sep, rest = lowered.rpartition("1")
    if not sep or not hrp or len(rest) < 6 or any(c not in _CHARSET for c in rest):
        raise AgeError("bech32: malformed")
    if any(not 33 <= ord(c) <= 126 for c in hrp):
        raise AgeError("bech32: malformed")
    words = [_CHARSET.index(c) for c in rest]
    if _polymod(_expand(hrp) + words) != 1:
        raise AgeError("bech32: bad checksum")
    return hrp, bytes(_convert(words[:-6], 5, 8, False))


def generate_identity() -> str:
    """A new identity, ``AGE-SECRET-KEY-1...`` (never printed by Piceli)."""
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey

    raw = X25519PrivateKey.generate().private_bytes(
        serialization.Encoding.Raw,
        serialization.PrivateFormat.Raw,
        serialization.NoEncryption(),
    )
    return bech32_encode(SECRET_PREFIX, raw).upper()


def _scalar(identity: str) -> bytes:
    try:
        hrp, raw = bech32_decode(identity.strip())
    except AgeError:
        raise AgeError("not an age identity (AGE-SECRET-KEY-1...)") from None
    if (
        hrp != SECRET_PREFIX.lower()
        or len(raw) != 32
        or identity.strip() != identity.strip().upper()
    ):
        raise AgeError("not an age identity (AGE-SECRET-KEY-1...)")
    return raw


def check_identity(identity: str) -> str:
    """The identity, normalised (upper case, stripped); ``AgeError`` otherwise."""
    _scalar(identity)
    return identity.strip()


def recipient(identity: str) -> str:
    """The identity's public key, ``age1...`` (what ``.sops.yaml`` lists)."""
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey

    public = (
        X25519PrivateKey.from_private_bytes(_scalar(identity))
        .public_key()
        .public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)
    )
    return bech32_encode(PUBLIC_PREFIX, public)


# ------------------------------------------------------------------ age v1

VERSION_LINE = b"age-encryption.org/v1"
X25519_LABEL = b"age-encryption.org/v1/X25519"
ARMOR_BEGIN = "-----BEGIN AGE ENCRYPTED FILE-----"
ARMOR_END = "-----END AGE ENCRYPTED FILE-----"
_CHUNK = 64 * 1024
_TAG = 16
_COLUMNS = 64
_B64 = re.compile(rb"[A-Za-z0-9+/]*")


def _hkdf(ikm: bytes, salt: bytes, info: bytes) -> bytes:
    """HKDF-SHA256 (RFC 5869), 32 bytes."""
    prk = hmac.new(salt or b"\0" * 32, ikm, hashlib.sha256).digest()
    return hmac.new(prk, info + b"\x01", hashlib.sha256).digest()


def _b64(raw: bytes) -> bytes:
    return base64.b64encode(raw).rstrip(b"=")


def _unb64(text: bytes) -> bytes:
    if not _B64.fullmatch(text) or len(text) % 4 == 1:
        raise AgeError("age: bad base64")
    raw = base64.b64decode(text + b"=" * (-len(text) % 4))
    if _b64(raw) != text:
        raise AgeError("age: non-canonical base64")
    return raw


def _aead(key: bytes) -> object:
    from cryptography.hazmat.primitives.ciphers.aead import ChaCha20Poly1305

    return ChaCha20Poly1305(key)


def _open(key: bytes, nonce: bytes, data: bytes) -> bytes:
    from cryptography.exceptions import InvalidTag

    try:
        return bytes(_aead(key).decrypt(nonce, data, None))  # type: ignore[attr-defined]
    except InvalidTag:
        raise AgeError("age: authentication failed") from None


def _public(text: str) -> bytes:
    try:
        hrp, raw = bech32_decode(text.strip())
    except AgeError:
        raise AgeError("not an age recipient (age1...)") from None
    if hrp != PUBLIC_PREFIX or len(raw) != 32 or text.strip() != text.strip().lower():
        raise AgeError("not an age recipient (age1...)")
    return raw


def _stanza(file_key: bytes, to: bytes) -> bytes:
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric.x25519 import (
        X25519PrivateKey,
        X25519PublicKey,
    )

    ephemeral = X25519PrivateKey.generate()
    share = ephemeral.public_key().public_bytes(
        serialization.Encoding.Raw, serialization.PublicFormat.Raw
    )
    shared = ephemeral.exchange(X25519PublicKey.from_public_bytes(to))
    wrap = _hkdf(shared, share + to, X25519_LABEL)
    body = _b64(_aead(wrap).encrypt(b"\0" * 12, file_key, None))  # type: ignore[attr-defined]
    lines = [body[i : i + _COLUMNS] for i in range(0, len(body), _COLUMNS)]
    if not lines or len(lines[-1]) == _COLUMNS:
        lines.append(b"")  # the body ends with a line shorter than 64
    return b"-> X25519 " + _b64(share) + b"\n" + b"\n".join(lines) + b"\n"


def _armor(raw: bytes) -> str:
    text = base64.b64encode(raw).decode("ascii")
    lines = [text[i : i + _COLUMNS] for i in range(0, len(text), _COLUMNS)]
    return "\n".join([ARMOR_BEGIN, *lines, ARMOR_END]) + "\n"


def _dearmor(text: str) -> bytes:
    lines = text.strip().replace("\r\n", "\n").split("\n")
    if len(lines) < 2 or lines[0] != ARMOR_BEGIN or lines[-1] != ARMOR_END:
        raise AgeError("age: not an armored age file")
    body = lines[1:-1]
    if any(len(line) > _COLUMNS for line in body) or any(
        len(line) != _COLUMNS for line in body[:-1]
    ):
        raise AgeError("age: bad armor")
    try:
        return base64.b64decode("".join(body).encode("ascii"), validate=True)
    except (ValueError, UnicodeEncodeError):
        raise AgeError("age: bad armor") from None


def encrypt(payload: bytes, recipients: Sequence[str]) -> str:
    """``payload`` as an armored age file (``age -a``) to X25519 ``recipients``."""
    keys = [_public(r) for r in recipients]
    if not keys:
        raise AgeError("age: no recipient")
    file_key = os.urandom(16)
    header = (
        VERSION_LINE + b"\n" + b"".join(_stanza(file_key, k) for k in keys) + b"---"
    )
    mac = hmac.new(_hkdf(file_key, b"", b"header"), header, hashlib.sha256).digest()
    nonce = os.urandom(16)
    aead = _aead(_hkdf(file_key, nonce, b"payload"))
    chunks = [payload[i : i + _CHUNK] for i in range(0, len(payload), _CHUNK)] or [b""]
    body = b"".join(
        aead.encrypt(  # type: ignore[attr-defined]
            i.to_bytes(11, "big") + (b"\x01" if i == len(chunks) - 1 else b"\0"),
            chunk,
            None,
        )
        for i, chunk in enumerate(chunks)
    )
    return _armor(header + b" " + _b64(mac) + b"\n" + nonce + body)


def _parse(raw: bytes) -> tuple[list[tuple[list[bytes], bytes]], bytes, bytes, bytes]:
    """``(stanzas, header up to ---, mac, payload)`` of a binary age file."""
    end = raw.find(b"\n--- ")
    if not raw.startswith(VERSION_LINE + b"\n") or end < 0:
        raise AgeError("age: not an age v1 file")
    newline = raw.find(b"\n", end + 1)
    if newline < 0:
        raise AgeError("age: truncated header")
    header = raw[: end + 4]
    mac = _unb64(raw[end + 5 : newline])
    lines = raw[len(VERSION_LINE) + 1 : end + 1].split(b"\n")[:-1]
    stanzas: list[tuple[list[bytes], bytes]] = []
    i = 0
    while i < len(lines):
        args = lines[i].split(b" ")
        if args[0] != b"->" or len(args) < 2:
            raise AgeError("age: malformed stanza")
        i += 1
        body = b""
        while True:
            if i >= len(lines):
                raise AgeError("age: malformed stanza")
            line, i = lines[i], i + 1
            body += line
            if len(line) < _COLUMNS:
                break
        stanzas.append((args[1:], _unb64(body)))
    return stanzas, header, mac, raw[newline + 1 :]


def _file_key(
    stanzas: list[tuple[list[bytes], bytes]], identities: Sequence[str]
) -> bytes | None:
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric.x25519 import (
        X25519PrivateKey,
        X25519PublicKey,
    )

    for identity in identities:
        secret = X25519PrivateKey.from_private_bytes(_scalar(identity))
        own = secret.public_key().public_bytes(
            serialization.Encoding.Raw, serialization.PublicFormat.Raw
        )
        for args, body in stanzas:
            if args[0] != b"X25519" or len(args) != 2 or len(body) != 32:
                continue
            share = _unb64(args[1])
            if len(share) != 32:
                continue
            try:
                shared = secret.exchange(X25519PublicKey.from_public_bytes(share))
            except ValueError:  # an all-zero shared secret
                continue
            try:
                return _open(_hkdf(shared, share + own, X25519_LABEL), b"\0" * 12, body)
            except AgeError:
                continue
    return None


def decrypt(armored: str | bytes, identities: Sequence[str]) -> bytes:
    """The payload of an age file (armored, or binary bytes); ``AgeError``
    when no identity opens it or it was changed."""
    if isinstance(armored, bytes) and armored.startswith(VERSION_LINE):
        raw = armored
    else:
        text = (
            armored.decode("ascii", "replace")
            if isinstance(armored, bytes)
            else armored
        )
        raw = _dearmor(text)
    stanzas, header, mac, rest = _parse(raw)
    file_key = _file_key(stanzas, identities)
    if file_key is None:
        raise AgeError("no identity opens it")
    expected = hmac.new(
        _hkdf(file_key, b"", b"header"), header, hashlib.sha256
    ).digest()
    if not hmac.compare_digest(expected, mac):
        raise AgeError("age: header changed")
    nonce, body = rest[:16], rest[16:]
    if len(nonce) != 16 or not body:
        raise AgeError("age: truncated payload")
    key = _hkdf(file_key, nonce, b"payload")
    size = _CHUNK + _TAG
    pieces = [body[i : i + size] for i in range(0, len(body), size)]
    out = []
    for i, piece in enumerate(pieces):
        last = i == len(pieces) - 1
        chunk = _open(key, i.to_bytes(11, "big") + (b"\x01" if last else b"\0"), piece)
        if last and not chunk and i > 0:
            raise AgeError("age: empty last chunk")
        out.append(chunk)
    return b"".join(out)


def rewrap_stanzas(
    stanzas: Sequence[str], identities: Sequence[str], recipients: Sequence[str]
) -> list[dict[str, str]]:
    """``[{"recipient", "enc"}]``: the payload (a sops data key) of the first
    stanza an identity opens, encrypted again to each recipient alone."""
    for r in recipients:
        _public(r)
    for identity in identities:
        _scalar(identity)
    for stanza in stanzas:
        try:
            data_key = decrypt(stanza, identities)
        except AgeError:
            continue
        return [
            {"recipient": r.strip(), "enc": encrypt(data_key, [r])} for r in recipients
        ]
    raise AgeError("no identity opens it")
