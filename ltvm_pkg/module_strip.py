"""A kernel module without its debug info, made on any host.

The host's strip knows only its own architecture's ELF, and macOS has
none, so this drops the debug sections itself: their contents go, and
their headers become unused (SHT_NULL) entries.  The section numbers stay
as they were, so no symbol or relocation has to be rewritten.  .BTF, the
build ID, the symbol table and the relocations of everything that is
loaded are kept.
"""

from __future__ import annotations

import hashlib
import struct

_SIGNED = b"~Module signature appended~\n"
_DEBUG = (b".debug_", b".rela.debug_", b".rel.debug_", b".gnu.debuglto_")
_SHF_ALLOC = 2
_SHT_NOBITS = 8
# The parts of .modinfo that modules.* are made from.
_INDEXED = (b"alias=", b"softdep=", b"weakdep=", b"depends=", b"name=")

Buffer = bytes | memoryview


def _sections(data: memoryview) -> list[tuple[bytes, tuple[int, ...]]] | None:
    """Every section's name and header, or None for anything but a
    little-endian ELF64 relocatable file."""
    if len(data) < 64 or bytes(data[:6]) != b"\x7fELF\x02\x01":
        return None
    if struct.unpack_from("<H", data, 0x10)[0] != 1:
        return None
    (shoff,) = struct.unpack_from("<Q", data, 0x28)
    entsize, num, strndx = struct.unpack_from("<HHH", data, 0x3A)
    if entsize != 64 or not num or strndx >= num:
        return None
    if shoff + num * entsize > len(data):
        return None
    heads = [
        struct.unpack_from("<IIQQQQIIQQ", data, shoff + i * entsize)
        for i in range(num)
    ]
    for h in heads:
        if h[1] != _SHT_NOBITS and h[4] + h[5] > len(data):
            return None
    names = bytes(data[heads[strndx][4] : heads[strndx][4] + heads[strndx][5]])
    return [(names[h[0] : names.find(b"\0", h[0])], h) for h in heads]


def without_debug_info(data: memoryview) -> list[Buffer]:
    """*data*, a .ko, in pieces that joined are the module to install.

    A signed module, or one this does not understand, comes back whole: a
    signature covers every byte before it.
    """
    if bytes(data[-len(_SIGNED) :]) == _SIGNED:
        return [data]
    sections = _sections(data)
    if sections is None:
        return [data]
    head = bytearray(data[:64])
    pieces: list[Buffer] = [head]
    pos = 64
    table = bytearray()
    for name, h in sections:
        kind, flags, off, size, align = h[1], h[2], h[4], h[5], h[8]
        if name.startswith(_DEBUG) and not flags & _SHF_ALLOC:
            table += bytes(64)
            continue
        if kind and kind != _SHT_NOBITS and size:
            if pad := -pos % (align or 1):
                pieces.append(bytes(pad))
                pos += pad
            pieces.append(data[off : off + size])
            off, pos = pos, pos + size
        elif kind:
            off = pos
        table += struct.pack("<IIQQQQIIQQ", *h[:4], off, *h[5:])
    if pad := -pos % 8:
        pieces.append(bytes(pad))
        pos += pad
    struct.pack_into("<Q", head, 0x28, pos)
    pieces.append(bytes(table))
    return pieces


def depmod_signature(data: memoryview) -> str:
    """A hash of what depmod reads from a module.  While it stays the same
    for every module, so do modules.dep, modules.alias and the others.

    __versions names every symbol the module imports, with its CRC.  A
    module without one is hashed whole, which only costs a depmod.
    """
    sections = _sections(data)
    parts = {name: h for name, h in sections or []}
    h = hashlib.sha256()
    if b"__versions" not in parts or b".modinfo" not in parts:
        h.update(data)
        return h.hexdigest()
    for name in (
        b"__versions",
        b"__ksymtab_strings",
        b"__kcrctab",
        b"__kcrctab_gpl",
    ):
        if s := parts.get(name):
            h.update(name + b"\0" + bytes(data[s[4] : s[4] + s[5]]))
    s = parts[b".modinfo"]
    for entry in bytes(data[s[4] : s[4] + s[5]]).split(b"\0"):
        if entry.startswith(_INDEXED):
            h.update(entry + b"\0")
    return h.hexdigest()
