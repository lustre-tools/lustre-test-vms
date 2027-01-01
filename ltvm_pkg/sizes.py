"""Sizes as people write them: the one reader of every option and every
``/etc/ltvm.conf`` setting that takes one.

A number, decimals allowed, then K, M, G or T, with or without iB or B,
in either case: ``16G``, ``16GB``, ``16 GiB``, ``1.5g``.  All are powers
of 1024.

What a number without a unit means is the setting's own: GiB for
``[storage] vm_free_floor``, MiB for ``[memory] reserve``, and an error
for ``--disk-size``.  So are its limits.

Two other readers stay, because what they read is not written for ltvm:
ltsh_checks.number does the arithmetic of Lustre's shell test framework,
overflow included, and build_volumes reads podman's tables, whose units
are powers of 1000.
"""

from __future__ import annotations

import re

MIB = 1 << 20
GIB = 1 << 30
UNITS = {"K": 1 << 10, "M": MIB, "G": GIB, "T": 1 << 40}

# A disk of a VM: an MDT, OST or NVMe one, and the root.
DISK_MIN = 64 * MIB
ROOT_MIN = GIB
DISK_MAX = 100 * GIB

# What int() and float() read, which is how --disk-size came to take
# +5G and 1_000M.
_NUMBER = r"\+?\d+(?:_\d+)*(?:\.\d+)?"
_SIZE = re.compile(rf"\s*({_NUMBER})\s*([KMGT]?)(i?B?)\s*", re.IGNORECASE)
_PERCENT = re.compile(rf"\s*({_NUMBER})\s*%\s*")


class SizeError(ValueError):
    pass


def parse(text: str, bare: str | None = None, lone_b: bool = False) -> int:
    """The bytes of a size.  *bare* is the unit of a number without one,
    a key of UNITS; None refuses such a number.  *lone_b* reads 15B as
    15, which --disk-floor and --zfs-arc-max have always done; the other
    settings refuse it, since it looks like bytes."""
    m = _SIZE.fullmatch(text)
    unit = (m[2].upper() or bare) if m else None
    if m is None or unit is None or (m[3] and not m[2] and not lone_b):
        raise SizeError(
            f"{text!r} is not a size (a number with M, G or T, e.g. 15G)"
        )
    number = float(m[1]) if "." in m[1] else int(m[1])
    return int(number * UNITS[unit])


def whole_mib(text: str) -> int:
    """The bytes of a disk, whose 1.1G is rounded down to a whole MiB."""
    return parse(text) // MIB * MIB


def disk(value: str | int, minimum: int = DISK_MIN) -> int:
    """The bytes of a VM's disk, within the limits of `ltvm create`.  An
    int is bytes already."""
    size = value if isinstance(value, int) else whole_mib(value)
    if size < minimum:
        raise SizeError(f"{value!r} is below the minimum of {label(minimum)}")
    if size > DISK_MAX:
        raise SizeError(f"{value!r} exceeds the maximum of {label(DISK_MAX)}")
    return size


def mib(text: str, total_mib: int | None) -> int:
    """The MiB of a setting that is MiB, a size, or a share (``10%``) of
    the host's *total_mib*, None when that is not known."""
    share = _PERCENT.fullmatch(text)
    if share and total_mib is not None:
        return int(total_mib * float(share[1]) / 100)
    try:
        return parse(text, bare="M") // MIB
    except SizeError:
        raise SizeError(
            f"must be MiB, NM, NG or N%, not {text.strip()!r}"
        ) from None


def label(nbytes: int) -> str:
    """A size as the user would have typed it: 8G, 512M."""
    if nbytes % GIB == 0:
        return f"{nbytes // GIB}G"
    return f"{nbytes // MIB}M"
