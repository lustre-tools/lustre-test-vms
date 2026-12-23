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

from . import ltsh_header
from .ltsh_checks import require_value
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


def _minimum(value: str) -> int | None:
    try:
        bound = require_value("mdtcount", value)
    except ValueError:
        return None
    assert isinstance(bound, tuple)
    op, raw = bound
    count = int(raw)
    if op == ">":
        return count + 1
    return count if op in {">=", "=="} else None


def ltsh_needs(text: str) -> dict[str, int]:
    """Legacy MDT minimum hints, for callers that only accept a minimum."""
    headers, _ = ltsh_header.parse(Path(), text)
    return {
        test: need
        for test, header in headers.items()
        if not header.errors
        and (value := header.values.get("requires.mdtcount")) is not None
        and (need := _minimum(value)) is not None
    }


@functools.lru_cache(maxsize=64)
def _mdt_needs(tree: str, suite: str) -> dict[str, int]:
    root = Path(tree)
    script = suite_script(root, suite)
    if script is None:
        return {}
    text = script.read_text(errors="replace")
    out = script_needs(text)
    headers, _ = ltsh_header.read(root, suite)
    if not headers and not out and "run_test" not in text:
        inner = wrapped_suite(root, suite)
        if inner and inner != suite:
            return _mdt_needs(tree, inner)
    fragments: dict[Path, dict[str, int]] = {}
    for name, header in headers.items():
        if header.errors:
            continue
        if value := header.values.get("requires.mdtcount"):
            out.pop(name, None)
            if (need := _minimum(value)) is not None:
                out[name] = need
        else:
            if header.path not in fragments:
                fragments[header.path] = script_needs(
                    header.path.read_text(errors="replace")
                )
            if need := fragments[header.path].get(name):
                out[name] = need
    return out


def mdt_needs(tree: Path, suite: str) -> dict[str, int]:
    """Subtest -> MDTs it needs to run, for the subtests of *suite* in
    *tree* that say so; read once per tree and suite."""
    try:
        return dict(_mdt_needs(str(tree), suite))
    except OSError:
        return {}
