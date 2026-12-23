"""Who may approve, and whether a signature is theirs.

The approvers list is a file in the format of OpenSSH's ``allowed_signers``::

    alice@example.org namespaces="piceli-approve-v1" ssh-ed25519 AAAA...
    bob@example.org sk-ssh-ed25519@openssh.com AAAA...

A signature is what ``ssh-keygen -Y sign -n piceli-approve-v1`` writes. Three
key types count: ``ssh-ed25519`` and the two hardware types
``sk-ssh-ed25519@openssh.com`` and ``sk-ecdsa-sha2-nistp256@openssh.com``. A
hardware signature carries flags; one made without a touch is refused.

Anything unexpected in the list or the signature (an unknown option, a
certificate, bytes after the end) is refused, never ignored.

Importing this module is side-effect free.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import re
import struct
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

from piceli.artifacts.file_signing import (
    _BEGIN,
    _END,
    _HASH,
    _MAGIC,
    _VERSION,
    SigningError,
    _read_string,
    _signed_data,
    _verify_raw,
)

#: The purpose an approval is signed for: a signature of a file or of a Git
#: commit, made with the same key, never counts.
PURPOSE = "piceli-approve-v1"
PLAIN = "ssh-ed25519"
HARDWARE_ED25519 = "sk-ssh-ed25519@openssh.com"
HARDWARE_ECDSA = "sk-ecdsa-sha2-nistp256@openssh.com"
HARDWARE = frozenset({HARDWARE_ED25519, HARDWARE_ECDSA})
KEY_TYPES = frozenset({PLAIN, *HARDWARE})
_CURVE = b"nistp256"
_TOUCHED = 0x01
_MAX_LIST = 256 * 1024
_MAX_SIGNATURE = 16 * 1024
_WHO = re.compile(r"[A-Za-z0-9][A-Za-z0-9@._+-]{0,127}")


class ApprovalError(ValueError):
    """An approval cannot count. ``code`` is a registered error code."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


@dataclass(frozen=True)
class Approver:
    """One person's key."""

    who: str
    key_type: str
    blob: bytes

    @property
    def hardware(self) -> bool:
        return self.key_type in HARDWARE

    @property
    def fingerprint(self) -> str:
        """As ``ssh-keygen -l`` prints it."""
        digest = base64.b64encode(hashlib.sha256(self.blob).digest()).decode()
        return "SHA256:" + digest.rstrip("=")


def _fields(blob: bytes, count: int) -> list[bytes]:
    """Exactly ``count`` length-prefixed values, and nothing after them."""
    found = []
    offset = 0
    for _ in range(count):
        value, offset = _read_string(blob, offset)
        found.append(value)
    if offset != len(blob):
        raise ValueError("bytes after the end")
    return found


def _key_parts(blob: bytes, key_type: str) -> list[bytes]:
    """The parts of a public key after its type; ``ValueError`` when malformed."""
    kind, *parts = _fields(
        blob, {PLAIN: 2, HARDWARE_ED25519: 3, HARDWARE_ECDSA: 4}[key_type]
    )
    if kind != key_type.encode():
        raise ValueError("another key type")
    if key_type == HARDWARE_ECDSA:
        if parts[0] != _CURVE or len(parts[1]) != 65 or parts[1][0] != 4:
            raise ValueError("not a P-256 point")
    elif len(parts[0]) != 32:
        raise ValueError("not an ed25519 key")
    return parts


def parse_approvers(text: str) -> tuple[Approver, ...]:
    """The approvers of an ``allowed_signers`` text; refuses what it cannot honour."""
    found = []
    for number, line in enumerate(text.splitlines(), 1):
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        parts = line.split()
        who = parts[0]
        options = parts[1:2] if len(parts) > 1 and parts[1] not in KEY_TYPES else []
        key = parts[1 + len(options) :]
        try:
            if not _WHO.fullmatch(who):
                raise ValueError("the first word names one person")
            for option in options:
                wanted = re.fullmatch(r'namespaces="([^"]+)"', option)
                if wanted is None:
                    raise ValueError("the only option understood is namespaces=")
                if PURPOSE not in wanted[1].split(","):
                    raise ValueError(f"namespaces does not name {PURPOSE}")
            if len(key) < 2 or key[0] not in KEY_TYPES:
                raise ValueError(
                    f"the key type is one of {', '.join(sorted(KEY_TYPES))}"
                )
            blob = base64.b64decode(key[1], validate=True)
            _key_parts(blob, key[0])
        except (ValueError, binascii.Error, SigningError) as error:
            detail = "not a public key"
            if type(error) is ValueError:
                detail = str(error)
            raise ApprovalError(
                "approvers-invalid", f"approvers list, line {number}: {detail}"
            ) from None
        found.append(Approver(who, key[0], blob))
    if not found:
        raise ApprovalError("approvers-invalid", "the approvers list names nobody")
    return tuple(found)


def read_approvers(path: Path, *, hardware_only: bool = False) -> tuple[Approver, ...]:
    """The approvers in ``path``; with ``hardware_only`` every key must be one."""
    try:
        data = path.expanduser().read_bytes()
        if len(data) > _MAX_LIST:
            raise ValueError
        text = data.decode()
    except (OSError, ValueError):
        raise ApprovalError(
            "approvers-invalid", f"cannot read the approvers list {path}"
        ) from None
    found = parse_approvers(text)
    plain = sorted(item.who for item in found if not item.hardware)
    if hardware_only and plain:
        raise ApprovalError(
            "approvers-invalid",
            "--hardware-keys-only, and these approvers have a key that is not a "
            f"hardware key: {', '.join(plain)}",
        )
    return found


def _ecdsa_valid(point: bytes, message: bytes, signature: bytes) -> bool:
    from cryptography.exceptions import InvalidSignature
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.hazmat.primitives.asymmetric.utils import encode_dss_signature
    from cryptography.hazmat.primitives.hashes import SHA256

    r, s = (int.from_bytes(item, "big") for item in _fields(signature, 2))
    try:
        ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), point).verify(
            encode_dss_signature(r, s), message, ec.ECDSA(SHA256())
        )
    except (InvalidSignature, ValueError):
        return False
    return True


def _hardware_valid(approver: Approver, signed: bytes, signature: bytes) -> bool:
    kind, offset = _read_string(signature, 0)
    value, offset = _read_string(signature, offset)
    if kind != approver.key_type.encode() or len(signature) != offset + 5:
        return False
    flags = signature[offset]
    if not flags & _TOUCHED:
        raise ApprovalError(
            "approval-not-touched",
            "the hardware key signed without a touch, so nobody is known to have "
            "approved this",
        )
    parts = _key_parts(approver.blob, approver.key_type)
    message = (
        hashlib.sha256(parts[-1]).digest()
        + signature[offset : offset + 5]
        + hashlib.sha256(signed).digest()
    )
    if approver.key_type == HARDWARE_ECDSA:
        return _ecdsa_valid(parts[1], message, value)
    return _verify_raw(parts[0], message, value)


def approver_of(armored: str, data: bytes, approvers: Sequence[Approver]) -> Approver:
    """Whose valid signature of ``data`` this is.

    :raises ApprovalError: ``approval-invalid`` or ``approval-not-touched``.
    """
    refused = ApprovalError(
        "approval-invalid",
        "this is not an approver's signature of this request",
    )
    text = armored.strip()
    if (
        len(text) > _MAX_SIGNATURE
        or not text.startswith(_BEGIN)
        or not text.endswith(_END)
    ):
        raise refused
    try:
        blob = base64.b64decode(
            "".join(text[len(_BEGIN) : -len(_END)].split()), validate=True
        )
        if blob[:6] != _MAGIC or struct.unpack(">I", blob[6:10])[0] != _VERSION:
            raise refused
        key, purpose, reserved, algorithm, signature = _fields(blob[10:], 5)
        if (purpose, reserved, algorithm) != (PURPOSE.encode(), b"", _HASH):
            raise refused
        approver = next((item for item in approvers if item.blob == key), None)
        if approver is None:
            raise refused
        signed = _signed_data(PURPOSE, hashlib.sha512(data).digest())
        if approver.hardware:
            valid = _hardware_valid(approver, signed, signature)
        else:
            kind, value = _fields(signature, 2)
            valid = kind == PLAIN.encode() and _verify_raw(
                _key_parts(approver.blob, PLAIN)[0], signed, value
            )
    except ApprovalError:
        raise
    except (ValueError, struct.error):
        raise refused from None
    if not valid:
        raise refused
    return approver
