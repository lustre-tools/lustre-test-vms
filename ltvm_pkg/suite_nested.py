"""Subtests that run another whole suite: sanity-compr's `sanity` runs
sanity.sh, sanity-dom's `sanity` a list of its subtests.

Such a subtest holds a VM for as long as the inner suite takes, so the
queue cuts the inner suite as if it were queued.  Each job still runs
the outer suite's own subtest (suite_run.run_script's *outer*), with
<INNER>_ONLY set to the job's share, so the layout and environment are
what the outer suite gives, whatever they are.

What ltvm has to know is only which subtests the outer suite would run
and that running its function several times is the same as once.  Both
are read from the function, which must consist of the statements below;
anything else leaves the subtest whole, with the reason.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path

from . import ltsh_header
from .suite_plan import list_subtests, suite_script

_FUNC = re.compile(r"^test_([0-9A-Za-z_]+)\s*\(\)\s*\{?\s*$")
_RUNS = re.compile(
    r"(?:\b(?:bash|sh|run_nested_suite)\s+(?:\S*/)?"
    r"|(?<![.\w] )\$\{?LUSTRE\}?/tests/)"
    r"([A-Za-z0-9_-]+)\.sh\b"
)
_TEXT = r'"([^"$`]*)"'
_LOCAL = re.compile(rf"local (\w+)={_TEXT}$")
# The server version a list depends on.  The tree under test has these
# subtests in its own list, so its own servers are new enough.
_VERSION_ADDS = re.compile(
    r"(?:\(\( \$?\w+_VERSION >= \$\(version_code [\w.-]+\) \)\)|"
    r"\[\[? \"?\$\w+_VERSION\"? -ge \$\(version_code [\w.-]+\) \]\]?)"
    rf" && (\w+)\+={_TEXT}$"
)
_DEFAULT_ONLY = re.compile(r"export (\w+_ONLY)=\$\{\1:-\$(\w+)\}$")
_EXPORT = re.compile(r'export (\w+)=(?:"[^"`(]*"|[\w./:-]*)$')
_RUN = re.compile(
    r"(?:(?!EXCEPT|START_AT|STOP_AT)\w+="
    r'(?:"[^"`(]*"|\$\{[^}`(]*\}|[\w./:-]*) )*'
    # test-framework's run_nested_suite (LU-21643) is bash with a results
    # file of the inner suite's own (suite_run.read_results).
    r"(?:bash|sh|run_nested_suite) "
    r"(?:\$\{?LUSTRE\}?/tests/|\./)?([A-Za-z0-9_-]+)\.sh"
    r'(?: \|\| (?:error(?: "(?:[^"`(]*|\$\(nested_suite_failures [\w.-]+\))")+'
    r"|return [0-9]+))?$"
)
_RETURN = re.compile(r"return(?: [0-9]+)?$")
_FIXED = re.compile(r"(?:^| )(?:\w+_)?ONLY=")
_SELECTS = re.compile(r"(?:^|_)(?:ONLY|EXCEPT)$|^(?:START|STOP)_AT$")


@dataclass(frozen=True)
class Nested:
    """Outer subtest *subtest* runs suite *suite*: the subtests *words*
    names as ONLY would, or all of them (None).  *versioned* says the
    words depend on the servers' version.  *problem* is why the subtest
    cannot be cut."""

    subtest: str
    suite: str
    words: str | None = None
    versioned: bool = False
    problem: str | None = None


def only_var(suite: str, lower: bool = False) -> str:
    """The framework's variable that selects *suite*'s subtests alone.
    A plain ONLY reaches the inner suite too, which then runs nothing.
    The framework also reads it with the suite in lower case, first."""
    name = suite.replace("-", "_")
    return (name if lower else name.upper()) + "_ONLY"


def _functions(text: str) -> dict[str, list[str]]:
    out: dict[str, list[str]] = {}
    body: list[str] | None = None
    for line in text.splitlines():
        if m := _FUNC.match(line):
            body = out[m[1]] = []
        elif line.startswith("}"):
            body = None
        elif body is not None and not line.lstrip().startswith("#"):
            body.append(line)
    return out


def _statements(body: list[str]) -> list[str]:
    """The body's logical lines, each with its spaces collapsed."""
    out: list[str] = []
    held = ""
    for line in body:
        line = held + line.strip()
        if line.endswith("\\"):
            held = line[:-1] + " "
        elif line.endswith(("&&", "||")):
            held = line + " "
        else:
            held = ""
            out.append(" ".join(line.split()))
    if held:
        out.append(" ".join(held.split()))
    return [s for s in out if s and s != "{"]


def _read(subtest: str, inner: str, body: list[str]) -> Nested | None:
    lists: dict[str, str] = {}
    words: str | None = None
    versioned = False
    runs = 0

    def whole(problem: str) -> Nested:
        return Nested(subtest, inner, problem=problem)

    statements = _statements(body)
    for s in statements:
        if (m := _RUNS.search(s)) and _FIXED.search(s[: m.start()]):
            # sanity-compr fsx: ONLY=fsx bash sanity-benchmark.sh
            return None
        if m and s.endswith("&"):
            return whole(f"it runs {inner}.sh in the background")
    for s in statements:
        if m := _LOCAL.match(s):
            lists[m[1]] = m[2]
        elif (m := _VERSION_ADDS.match(s)) and m[1] in lists:
            lists[m[1]] += m[2]
            versioned = True
        elif (
            (m := _DEFAULT_ONLY.match(s))
            and m[1] == only_var(inner)
            and m[2] in lists
        ):
            words = " ".join(lists[m[2]].split())
        elif (m := _EXPORT.match(s)) and not _SELECTS.search(m[1]):
            continue
        elif (m := _RUN.match(s)) and m[1] == inner:
            runs += 1
        elif not _RETURN.match(s):
            return whole(f"ltvm does not know what this does: {s}")
    if runs != 1:
        return whole(f"it runs {inner}.sh {runs} times")
    return Nested(subtest, inner, words, versioned)


def find(tree: Path, suite: str) -> list[Nested]:
    """The subtests of *suite* that run another suite, in run order.
    One that fixes the inner subtests itself (ONLY=fsx) is not among
    them: there is nothing to cut."""
    script = suite_script(tree, suite)
    tests = list_subtests(tree, suite) if script else None
    if script is None or tests is None:
        return []
    paths = {h.path for h in ltsh_header.read(tree, suite)[0].values()}
    bodies: dict[str, list[str]] = {}
    for path in [script, *sorted(paths)]:
        bodies.update(_functions(path.read_text(errors="replace")))
    out = []
    for test in tests:
        body = bodies.get(test, [])
        for name in _RUNS.findall("\n".join(body)):
            if name != suite and list_subtests(tree, name):
                if found := _read(test, name, body):
                    out.append(found)
                break
    return out
