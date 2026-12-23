"""SSH keys for approval tests, hardware ones included (made in software)."""

from __future__ import annotations

import base64
import hashlib
import struct
from collections.abc import Callable
from dataclasses import dataclass

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.asymmetric.utils import decode_dss_signature
from cryptography.hazmat.primitives.hashes import SHA256

from piceli.approval.keys import HARDWARE_ECDSA, HARDWARE_ED25519, PLAIN, PURPOSE

APPLICATION = b"ssh:"
TOUCHED = 0x01


def string(value: bytes) -> bytes:
    return struct.pack(">I", len(value)) + value


def mpint(value: int) -> bytes:
    return string(value.to_bytes(value.bit_length() // 8 + 1, "big"))


@dataclass
class Key:
    kind: str
    blob: bytes
    raw_sign: Callable[[bytes], bytes]

    def line(self, who: str = "alice", options: str = "") -> str:
        text = base64.b64encode(self.blob).decode()
        return " ".join(item for item in (who, options, self.kind, text) if item)

    def sign(
        self,
        data: bytes,
        *,
        purpose: str = PURPOSE,
        flags: int = TOUCHED,
        tail: bytes = b"",
    ) -> str:
        """What ``ssh-keygen -Y sign`` writes for ``data``."""
        signed = b"SSHSIG" + b"".join(
            map(
                string,
                (purpose.encode(), b"", b"sha512", hashlib.sha512(data).digest()),
            )
        )
        if self.kind == PLAIN:
            signature = string(PLAIN.encode()) + string(self.raw_sign(signed))
        else:
            counter = bytes([flags]) + struct.pack(">I", 7)
            message = (
                hashlib.sha256(APPLICATION).digest()
                + counter
                + hashlib.sha256(signed).digest()
            )
            signature = (
                string(self.kind.encode()) + string(self.raw_sign(message)) + counter
            )
        blob = (
            b"SSHSIG"
            + struct.pack(">I", 1)
            + b"".join(
                map(string, (self.blob, purpose.encode(), b"", b"sha512", signature))
            )
            + tail
        )
        text = base64.b64encode(blob).decode()
        lines = [text[index : index + 70] for index in range(0, len(text), 70)]
        return "\n".join(
            ["-----BEGIN SSH SIGNATURE-----", *lines, "-----END SSH SIGNATURE-----", ""]
        )


def _raw(key: Ed25519PrivateKey) -> bytes:
    return key.public_key().public_bytes(
        serialization.Encoding.Raw, serialization.PublicFormat.Raw
    )


def plain() -> Key:
    key = Ed25519PrivateKey.generate()
    return Key(PLAIN, string(PLAIN.encode()) + string(_raw(key)), key.sign)


def hardware() -> Key:
    key = Ed25519PrivateKey.generate()
    parts = (HARDWARE_ED25519.encode(), _raw(key), APPLICATION)
    return Key(HARDWARE_ED25519, b"".join(map(string, parts)), key.sign)


def hardware_ecdsa() -> Key:
    key = ec.generate_private_key(ec.SECP256R1())
    point = key.public_key().public_bytes(
        serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint
    )

    def sign(message: bytes) -> bytes:
        r, s = decode_dss_signature(key.sign(message, ec.ECDSA(SHA256())))
        return mpint(r) + mpint(s)

    parts = (HARDWARE_ECDSA.encode(), b"nistp256", point, APPLICATION)
    return Key(HARDWARE_ECDSA, b"".join(map(string, parts)), sign)
