"""The subtests a suite leaves out unless SLOW=yes, read from its scripts.

A suite names them in EXCEPT_SLOW, some for ZFS only:

    [ "$SLOW" = "no" ] && EXCEPT_SLOW="45 69 106"
    if [[ "$mds1_FSTYPE" == "zfs" ]]; then
        [[ "$SLOW" == "no" ]] && EXCEPT_SLOW="$EXCEPT_SLOW 51b"
    fi

and a `.ltsh` file by `slow: true` in its header.  The framework skips a
subtest that either one names, so both count here.  An assignment under a
condition other than SLOW or the backend (sanity's list for one CI
host) is not read.
"""

from __future__ import annotations

import re
from collections.abc import Collection
from pathlib import Path

from . import suite_plan

# What a subtest that only runs with SLOW=yes takes when nothing knows
# better: they are left out because they take minutes.
DEFAULT_SECONDS = 300.0

_SLOW_NO = r"""\[\[?\s*"?\$\{?SLOW\}?"?\s*==?\s*"?no"?\s*\]\]?"""
_SET = re.compile(r"""^EXCEPT_SLOW(\+?)=(?:"([^"]*)"|'([^']*)'|(\S*))""")
_GUARD = re.compile(rf"^{_SLOW_NO}\s*&&\s*")
_IF_SLOW = re.compile(rf"^if\s+{_SLOW_NO}\s*;?\s*(?:then)?$")
_IF_ZFS = re.compile(
    r"""^if\s+\[\[?\s*"?\$\{?(?:mds1|ost1)_FSTYPE\}?"?\s*==?\s*"?zfs"?"""
    r"""\s*\]\]?\s*;?\s*(?:then)?$"""
)


def script_slow(text: str, fstype: str) -> list[str]:
    """The names in EXCEPT_SLOW with SLOW=no on *fstype* targets."""
    out: list[str] = []
    # For each open `if`: does its body run, and is SLOW=no in it?
    ifs: list[tuple[bool, bool]] = []
    for raw in text.splitlines():
        line = raw.strip()
        if re.match(r"if\b", line):
            if not re.search(r";\s*fi\b", line):
                slow = bool(_IF_SLOW.match(line))
                zfs = bool(_IF_ZFS.match(line)) and fstype == "zfs"
                ifs.append((slow or zfs, slow))
            continue
        if re.match(r"(?:else|elif)\b", line) and ifs:
            ifs[-1] = (False, False)
            continue
        if re.match(r"fi\b", line) and ifs:
            ifs.pop()
            continue
        guard = _GUARD.match(line)
        m = _SET.match(line[guard.end() :] if guard else line)
        if (
            not m
            or not (guard or any(slow for _, slow in ifs))
            or not all(runs for runs, _ in ifs)
        ):
            continue
        words = re.split(r"[\s+,]+", m[2] or m[3] or m[4] or "")
        if not m[1] and not any("EXCEPT_SLOW" in w for w in words):
            out = []
        out += [w for w in words if w and "$" not in w and w not in out]
    return out


def slow_subtests(
    tree: Path, suite: str, fstype: str, headers: Collection[str] = ()
) -> list[str]:
    """The subtests of *suite* that SLOW=no leaves out, in run order.
    *headers* are those whose `.ltsh` header says `slow: true`.  A bare
    number names its lettered subtests too, as in the framework."""
    tests = suite_plan.list_subtests(tree, suite) or []
    path = suite_plan.suite_script(tree, suite)
    if path is None:
        return []
    names = set(script_slow(path.read_text(errors="replace"), fstype))
    return [
        t
        for t in tests
        if t in names or suite_plan.basetest(t) in names or t in headers
    ]
