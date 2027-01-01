#!/usr/bin/env python3
"""Whether two builds of one kernel version have the same core.

    scripts/kernel_layout_diff.py OLD NEW [--pahole COMMAND]

OLD and NEW are kernel artifact directories (with vmlinux and build-tree/).
For a change to targets/common/kernel-modules.keep: dropping a module can
change a structure that the rest of the kernel uses, which only a header's
IS_ENABLED() or a hidden symbol shows.  Compares, for what vmlinux has:

- the checksum of each exported symbol (CONFIG_MODVERSIONS), which covers
  the types it uses, all the way down;
- the members of each structure in its BTF, which names the cause.

Exits 1 when either differs.  Exported symbols that are gone are listed and
are no difference: mostly library code that only a dropped module used.
"""

from __future__ import annotations

import argparse
import re
import shlex
import subprocess
import sys
from pathlib import Path


def exports(kernel: Path) -> dict[str, str]:
    """vmlinux's exported symbols and their checksums."""
    out = {}
    with (kernel / "build-tree" / "Module.symvers").open() as f:
        for line in f:
            crc, name, where = line.rstrip("\n").split("\t")[:3]
            if where == "vmlinux":
                out[name] = crc
    return out


def structs(text: str) -> dict[str, list[list[str]]]:
    """Each structure's members, from pahole's output, by name; a name can
    have several definitions."""
    out: dict[str, list[list[str]]] = {}
    name, body = "", []
    for line in text.splitlines():
        if m := re.match(r"(?:struct|union) (\w+) \{", line):
            name, body = m[1], []
        elif line.startswith("}"):
            if name:
                out.setdefault(name, []).append(body)
            name = ""
        elif name and (member := re.sub(r"/\*.*?\*/", "", line).strip()):
            body.append(member)
    return out


def _members(definitions: list[list[str]]) -> list[str]:
    return [m for body in definitions for m in body]


def report(
    old: dict[str, str],
    new: dict[str, str],
    old_structs: dict[str, list[list[str]]],
    new_structs: dict[str, list[list[str]]],
) -> tuple[list[str], bool]:
    """The lines to print, and whether the core is the same."""
    both = old.keys() & new.keys()
    changed = sorted(n for n in both if old[n] != new[n])
    lines = [
        f"{len(both)} symbols exported by both, {len(changed)} with another "
        f"checksum"
    ]
    lines += [f"  {n}" for n in changed[:20]]
    if gone := sorted(old.keys() - new.keys()):
        lines.append(f"{len(gone)} no longer exported: {' '.join(gone)}")
    differ = sorted(
        n
        for n in old_structs.keys() & new_structs.keys()
        if old_structs[n] != new_structs[n]
    )
    lines.append(f"{len(differ)} structures laid out otherwise")
    for name in differ:
        was, now = _members(old_structs[name]), _members(new_structs[name])
        lines.append(f"  {name}")
        lines += [f"    - {m}" for m in was if m not in now]
        lines += [f"    + {m}" for m in now if m not in was]
    return lines, not changed and not differ


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    ap.add_argument("old", type=Path)
    ap.add_argument("new", type=Path)
    ap.add_argument(
        "--pahole",
        default="pahole",
        help="the pahole to run, with options (default: %(default)s)",
    )
    args = ap.parse_args(argv)
    found = []
    for kernel in (args.old, args.new):
        r = subprocess.run(
            [*shlex.split(args.pahole), "-F", "btf", str(kernel / "vmlinux")],
            capture_output=True,
            text=True,
            errors="replace",
        )
        if r.returncode or not r.stdout:
            print(f"pahole failed on {kernel}: {r.stderr}", file=sys.stderr)
            return 2
        found.append(structs(r.stdout))
    lines, same = report(exports(args.old), exports(args.new), *found)
    print("\n".join(lines))
    return 0 if same else 1


if __name__ == "__main__":
    sys.exit(main())
