"""The panics in a kernel log or a serial console, and the line that
says why."""

from __future__ import annotations

import re
from typing import Any

from .host_dump import POWER_OFF

PANIC = b"Kernel panic - not syncing"
_BOOT = b"Linux version "
# How far before a panic its cause may be printed: an assertion comes
# with a stack, and other CPUs print too.
_WINDOW = 64 << 10

# The most telling first: an LBUG follows its assertion, and an oops
# comes with the panic it causes.
_CAUSES = [
    ("assertion", re.compile(r"\bASSERTION\(.*\bfailed\b")),
    ("lbug", re.compile(r"\bLBUG\b")),
    ("bug", re.compile(r"\bkernel BUG at \S+")),
    (
        "oops",
        re.compile(
            r"\bBUG: (unable to handle|kernel NULL|KASAN)|"
            r"\bUnable to handle kernel |\bgeneral protection fault\b"
        ),
    ),
    ("oops", re.compile(r"\bInternal error: |\bOops: ")),
    ("lockup", re.compile(r"\b(soft ?lockup|hard LOCKUP)\b", re.I)),
    ("hung_task", re.compile(r"\bhung_task: blocked tasks\b")),
]
# LustreError: 1234:0:(osd_handler.c:1234:osd_trans_start()) ...
_LUSTRE = re.compile(r"\(([\w.-]+:\d+):(\w+)\(\)\)")
# RIP: 0010:ll_foo+0x12/0x80 [lustre], and arm64's "pc : ll_foo+0x12".
_AT = re.compile(r"\b(?:RIP: \w+:|pc : )([\w.]+)\+0x")
_STAMP = re.compile(r"^(?:<\d>)?\[ *\d+\.\d+\](?:\[ *\w+\])? ?")


def panics(data: bytes) -> list[int]:
    """Where each panic is printed, leaving out those `ltvm-power off`
    makes to cut a node's power."""
    out = []
    at = 0
    while (at := data.find(PANIC, at)) >= 0:
        boot = max(0, data.rfind(_BOOT, 0, at))
        if POWER_OFF not in data[boot:at]:
            out.append(at)
        at += len(PANIC)
    return out


def describe(data: bytes, at: int) -> dict[str, Any]:
    """Why the kernel panicked at *at*: `line`, its `kind`, and the
    `function` where that is printed."""
    end = data.find(b"\n", at)
    end = len(data) if end < 0 else end
    start = max(0, at - _WINDOW, data.rfind(_BOOT, 0, at))
    text = data[start:end].decode(errors="replace")
    lines = [_STAMP.sub("", ln).strip() for ln in text.splitlines()]
    kind, i = "panic", len(lines) - 1
    # What was printed before the panic says more than its own line,
    # which may be all there is ("hung_task: blocked tasks").
    for where in (range(i), [i]):
        for name, pattern in _CAUSES:
            found = [n for n in where if pattern.search(lines[n])]
            if found and kind == "panic":
                # The last one is the panic's; earlier ones were survived.
                kind, i = name, found[-1]
    out: dict[str, Any] = {"kind": kind, "line": lines[i]}
    if m := _LUSTRE.search(lines[i]):
        out["at"], out["function"] = m[1], m[2]
    else:
        # An oops prints its registers after its first line.
        if m := _AT.search("\n".join(lines[i:])):
            out["function"] = m[1]
    return out
