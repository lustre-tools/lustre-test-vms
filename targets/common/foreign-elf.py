#!/usr/bin/env python3
"""ELF files built for another architecture than this machine's.

  foreign-elf.py check FILE   exit 0 if FILE is an ELF for another arch,
                              3 if it is not
  foreign-elf.py strip DIR..  delete every such ELF under the DIRs

Used by cross-host-tools.sh on a kernel build tree made on another
architecture, whose host programs cannot run here.
"""

from __future__ import annotations

import os
import struct
import sys

HOST = {"x86_64": 62, "aarch64": 183, "arm64": 183}[os.uname().machine]


def machine(path: str) -> int | None:
    try:
        with open(path, "rb") as f:
            head = f.read(20)
    except OSError:
        return None
    if len(head) < 20 or head[:4] != b"\x7fELF":
        return None
    return struct.unpack("<H", head[18:20])[0]


def main() -> int:
    if sys.argv[1] == "check":
        m = machine(sys.argv[2])
        return 0 if m is not None and m != HOST else 3
    removed = 0
    for top in sys.argv[2:]:
        for d, _, files in os.walk(top):
            for name in files:
                p = os.path.join(d, name)
                if os.path.islink(p):
                    continue
                m = machine(p)
                if m is not None and m != HOST:
                    os.unlink(p)
                    removed += 1
    print(f"  removed {removed} foreign ELF files")
    return 0


if __name__ == "__main__":
    sys.exit(main())
