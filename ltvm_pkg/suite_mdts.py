"""How many MDTs each subtest of a suite needs, read from its scripts.

The queue's single VM has 2 MDTs.  A subtest that skips with fewer than
3 or 4 runs on a 4-MDT VM instead (suite_shape.SUBTEST_NEEDS's
`mdts>=4`), and only those subtests: a 4-MDT VM holds more memory for
its whole life.  The scripts say which subtests those are, in two ways:

- a `.ltsh` file's YAML header, `requires: mdtcount: N` (README-ltsh.md),
  for the file or for one subtest, the subtest's keys over the file's;
- in the suite script, a guard in the subtest's function that skips on
  MDSCOUNT: `[ $MDSCOUNT -lt 4 ] && skip "needs >= 4 MDTs"`,
  `(( MDSCOUNT >= 3 )) || skip ...`.

Reading them keeps up with the tree, where a table would go stale as
subtests are added.  A guard written some other way is not seen; the
subtest then runs where the rest of its suite does, and skips there.
"""

from __future__ import annotations

import functools
import re
from pathlib import Path
from typing import Any

import yaml

from .suite_plan import suite_script, wrapped_suite

_FUNC = re.compile(r"^test_([0-9A-Za-z_]+)\s*\(\)")
_SKIP = re.compile(r"\bskip(?:_env)?\b")
# `$MDSCOUNT -lt 4`, `MDSCOUNT >= 3`, `${MDSCOUNT} -ge 2`
_COMPARE = re.compile(
    r"\$?\{?MDSCOUNT\}?\s*(-lt|-le|-ge|-gt|<=|>=|<|>)\s*([0-9]+)"
)
# What the comparison must say for the subtest to run, given whether a
# true comparison skips (`&& skip`) or a false one does (`|| skip`).
_SKIP_WHEN_TRUE = {"-lt": 0, "<": 0, "-le": 1, "<=": 1}
_SKIP_WHEN_FALSE = {"-ge": 0, ">=": 0, "-gt": 1, ">": 1}


def _guard_need(line: str) -> int | None:
    """The MDT count a guard line asks for, or None if it is not one."""
    m = _COMPARE.search(line)
    if not m or not _SKIP.search(line[m.end() :]):
        return None
    op, n = m.group(1), int(m.group(2))
    between = line[m.end() : _SKIP.search(line, m.end()).start()]  # type: ignore[union-attr]
    if "&&" in between and op in _SKIP_WHEN_TRUE:
        return n + _SKIP_WHEN_TRUE[op]
    if "||" in between and op in _SKIP_WHEN_FALSE:
        return n + _SKIP_WHEN_FALSE[op]
    return None


def script_needs(text: str) -> dict[str, int]:
    """Subtest -> MDTs its function's MDSCOUNT guard asks for."""
    out: dict[str, int] = {}
    test: str | None = None
    lines = text.splitlines()
    i = 0
    while i < len(lines):
        line = lines[i]
        i += 1
        if m := _FUNC.match(line):
            test = m.group(1)
            continue
        if line.startswith("}"):
            test = None
            continue
        if test is None or "MDSCOUNT" not in line:
            continue
        # A guard may break after its && or ||.
        while line.rstrip().endswith(("&&", "||", "\\")) and i < len(lines):
            line = line.rstrip().rstrip("\\") + " " + lines[i].strip()
            i += 1
        need = _guard_need(line)
        if need is not None and need > out.get(test, 0):
            out[test] = need
    return out


def _headers(text: str) -> list[tuple[dict[str, Any], str | None]]:
    """Each YAML header in an .ltsh file, in order, with the subtest
    whose function comes next with only comments and blank lines
    between (None when code or another header comes first)."""
    out: list[tuple[dict[str, Any], str | None]] = []
    block: list[str] | None = None
    pending: dict[str, Any] | None = None

    def settle(test: str | None) -> None:
        nonlocal pending
        if pending is not None:
            out.append((pending, test))
            pending = None

    for line in text.splitlines():
        s = line.strip()
        if block is not None:
            if s == "# ...":
                try:
                    data = yaml.safe_load("\n".join(block))
                except yaml.YAMLError:
                    data = None
                pending = data if isinstance(data, dict) else {}
                block = None
            elif s.startswith("#"):
                block.append(s[2:] if s.startswith("# ") else s[1:])
            continue
        if s == "# ---":
            settle(None)
            block = []
        elif m := _FUNC.match(line):
            settle(m.group(1))
        elif s and not s.startswith("#"):
            settle(None)
    settle(None)
    return out


def _count(requires: Any) -> int | None:
    if not isinstance(requires, dict):
        return None
    try:
        return int(requires["mdtcount"])
    except (KeyError, TypeError, ValueError):
        return None


def ltsh_needs(text: str) -> dict[str, int]:
    """Subtest -> mdtcount an .ltsh file's headers require of it.  The
    first header is the file's, whose keys every subtest takes unless
    its own entry under `subtests:`, or its own header before its
    function, says otherwise."""
    names = [
        m.group(1) for line in text.splitlines() if (m := _FUNC.match(line))
    ]
    headers = _headers(text)
    if not headers:
        return {}
    first = headers[0][0]
    base = _count(first.get("requires"))
    own: dict[str, int | None] = {}
    subs = first.get("subtests")
    if isinstance(subs, dict):
        for name, sub in subs.items():
            if isinstance(sub, dict) and "requires" in sub:
                own[str(name)] = _count(sub["requires"])
    for data, test in headers[1:]:
        if test is not None and "requires" in data:
            own[test] = _count(data["requires"])
    out = {}
    for name in names:
        # A subtest's requires that names no mdtcount keeps the file's.
        n = own.get(name)
        if n is None:
            n = base
        if n:
            out[name] = n
    return out


@functools.lru_cache(maxsize=64)
def _mdt_needs(tree: str, suite: str) -> dict[str, int]:
    root = Path(tree)
    script = suite_script(root, suite)
    if script is None:
        return {}
    text = script.read_text(errors="replace")
    out = script_needs(text)
    if not out and "run_test" not in text:
        inner = wrapped_suite(root, suite)
        if inner and inner != suite:
            return _mdt_needs(tree, inner)
    d = root / "lustre" / "tests" / f"{suite}.d"
    for f in sorted(d.glob("*.ltsh")) if d.is_dir() else []:
        for name, n in ltsh_needs(f.read_text(errors="replace")).items():
            out[name] = max(n, out.get(name, 0))
    return out


def mdt_needs(tree: Path, suite: str) -> dict[str, int]:
    """Subtest -> MDTs it needs to run, for the subtests of *suite* in
    *tree* that say so; read once per tree and suite."""
    try:
        return dict(_mdt_needs(str(tree), suite))
    except OSError:
        return {}
