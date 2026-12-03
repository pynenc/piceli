"""Small ELF files (with a GNU build id note) built in memory for tests."""

from __future__ import annotations

import struct


def note(order: str, build_id: bytes, name: bytes = b"GNU\x00", kind: int = 3) -> bytes:
    body = build_id + b"\x00" * (-len(build_id) % 4)
    return struct.pack(order + "III", len(name), len(build_id), kind) + name + body


def elf(
    build_id: bytes,
    *,
    bits: int = 64,
    order: str = "<",
    where: str = "section",
    name: bytes = b"GNU\x00",
    kind: int = 3,
) -> bytes:
    """An ELF file whose only content is one note, in a note section
    (``where="section"``, as a ``.debug`` file keeps it) or in a note
    segment (``where="segment"``)."""
    wide = bits == 64
    header_size = 64 if wide else 52
    data = note(order, build_id, name, kind)
    ident = (
        b"\x7fELF"
        + bytes([2 if wide else 1, 1 if order == "<" else 2, 1])
        + b"\x00" * 9
    )
    table = header_size + len(data)
    table += -table % 8
    padding = b"\x00" * (table - header_size - len(data))
    if where == "section":
        phoff, phentsize, phnum = 0, 0, 0
        shoff, shentsize, shnum = table, 64 if wide else 40, 2
        if wide:
            null = b"\x00" * 64
            section = struct.pack(
                order + "IIQQQQIIQQ", 0, 7, 2, 0, header_size, len(data), 0, 0, 4, 0
            )
        else:
            null = b"\x00" * 40
            section = struct.pack(
                order + "IIIIIIIIII", 0, 7, 2, 0, header_size, len(data), 0, 0, 4, 0
            )
        tail = null + section
    else:
        shoff, shentsize, shnum = 0, 0, 0
        phoff, phentsize, phnum = table, 56 if wide else 32, 1
        if wide:
            tail = struct.pack(
                order + "IIQQQQQQ", 4, 4, header_size, 0, 0, len(data), len(data), 4
            )
        else:
            tail = struct.pack(
                order + "IIIIIIII", 4, header_size, 0, 0, len(data), len(data), 4, 4
            )
    if wide:
        head = struct.pack(
            order + "HHIQQQIHHHHHH",
            3, 62, 1, 0, phoff, shoff, 0, 64, phentsize, phnum, shentsize, shnum, 0,
        )  # fmt: skip
    else:
        head = struct.pack(
            order + "HHIIIIIHHHHHH",
            3, 3, 1, 0, phoff, shoff, 0, 52, phentsize, phnum, shentsize, shnum, 0,
        )  # fmt: skip
    return ident + head + data + padding + tail


def hex_id(seed: int, size: int = 20) -> str:
    """A build id (hex) made of ``seed``."""
    return (f"{seed:02x}" * size)[: size * 2]
