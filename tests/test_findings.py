"""findings.settle: the one loop that says, repairs and counts."""

from __future__ import annotations

import ast
import subprocess
from collections.abc import Callable, Iterator
from pathlib import Path

import pytest

import ltvm_pkg
from ltvm_pkg.findings import (
    NO_REPAIR,
    Finding,
    advice,
    fact,
    guard,
    issue,
    settle,
)

PACKAGE = Path(ltvm_pkg.__file__).parent


def _raises(e: Exception) -> Callable[[], str]:
    def repair() -> str:
        raise e

    return repair


def _settle(*found: Finding, fix: bool) -> tuple[int, int, list[str]]:
    said: list[str] = []
    issues, unfixed = settle(found, fix, say=said.append)
    return issues, unfixed, said


def test_only_issues_are_counted() -> None:
    found = fact("all well"), advice("slow", how="do so"), issue("a", "b")
    assert _settle(*found, fix=False) == (
        2,
        0,
        ["all well", "note: slow", "  fix: do so", "a", "b"],
    )


def test_a_repair_that_worked() -> None:
    found = (
        issue("broken", how="by hand", repair=lambda: "mended"),
        advice("slow", repair=lambda: "sped up"),
    )
    assert _settle(*found, fix=True) == (
        1,
        0,
        ["broken", "  fixed: mended", "note: slow", "  fixed: sped up"],
    )


@pytest.mark.parametrize(
    "e",
    [
        OSError("read-only"),
        RuntimeError("still there"),
        subprocess.CalledProcessError(1, ["usermod"]),
    ],
)
def test_a_repair_that_failed_is_never_fixed(e: Exception) -> None:
    """Advice that could not be done fails doctor --fix too: it was asked
    to do it."""
    found = issue("a", "b", repair=_raises(e)), advice("c", repair=_raises(e))
    no = f"  NOT fixed: {e}"
    assert _settle(*found, fix=True) == (2, 3, ["a", "b", no, "note: c", no])


def test_an_issue_without_a_repair_is_not_fixed() -> None:
    """Regression: several checks counted no failure for theirs, so
    `doctor --fix` said that all was fixed and exited 0."""
    found = issue("a"), issue("b", how="by hand"), advice("c", how="maybe")
    assert _settle(*found, fix=True) == (
        2,
        2,
        [
            "a",
            f"  NOT fixed: {NO_REPAIR}",
            "b",
            "  NOT fixed: by hand",
            "note: c",
            "  fix: maybe",
        ],
    )


def test_a_repair_runs_before_the_next_check_looks() -> None:
    done: list[str] = []

    def found() -> Iterator[Finding]:
        yield issue("a", repair=lambda: done.append("a") or "")
        yield fact(f"by now: {done}")

    said: list[str] = []
    settle(found(), True, say=said.append)
    assert said[-1] == "by now: ['a']"


def test_a_check_that_raises_is_one_finding() -> None:
    def breaks(what: str) -> Iterator[Finding]:
        yield fact(what)
        raise FileNotFoundError("no `ip`")

    def found() -> Iterator[Finding]:
        yield from guard("the bridge", breaks, "looking")
        yield issue("the next one")

    said: list[str] = []
    assert settle(found(), False, say=said.append) == (2, 0)
    assert said == [
        "looking",
        "could not check the bridge: FileNotFoundError: no `ip`",
        "the next one",
    ]


def _functions(name: str) -> list[ast.FunctionDef]:
    tree = ast.parse((PACKAGE / name).read_text())
    return [n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef)]


def _checks() -> list[tuple[str, ast.FunctionDef]]:
    """Every function that finds something for doctor."""
    return [
        (f.name, fn)
        for f in sorted(PACKAGE.glob("*.py"))
        if f.name != "findings.py"
        for fn in _functions(f.name)
        if fn.returns is not None and "Finding" in ast.unparse(fn.returns)
    ]


def test_every_check_of_doctor_returns_findings() -> None:
    """The check below sees a check by its return type, and each runs
    under guard(): one that raised took doctor's whole report along."""
    found = {fn.name for name, fn in _checks() if name == "vm_commands.py"}
    calls = [
        n.value
        for f in _functions("vm_commands.py")
        if f.name in ("_run_checks", "_check_names_and_taps")
        for n in f.body + [s for i in f.body for s in ast.walk(i)]
        if isinstance(n, ast.YieldFrom)
    ]
    ran = {
        ast.unparse(c.args[1])
        for c in calls
        if isinstance(c, ast.Call) and ast.unparse(c.func) == "guard"
    }
    direct = [c for c in map(ast.unparse, calls) if not c.startswith("guard(")]
    assert direct == ["_check_names('ssh config', ssh_dir / 'config', in_use)"]
    ran = {name for name in ran if name.startswith("_check_")}
    assert len(ran) > 15 and ran <= found


def test_no_check_says_or_counts_anything_itself() -> None:
    """Each check had its own loop that printed, repaired and counted,
    and they had drifted: some printed "fixed" for a repair that failed,
    some left a failure out of the count."""
    for name, fn in _checks():
        called = {
            n.func.id
            for n in ast.walk(fn)
            if isinstance(n, ast.Call) and isinstance(n.func, ast.Name)
        }
        assert not called & {"print", "settle"}, (name, fn.name)
        args = {a.arg for a in [*fn.args.args, *fn.args.kwonlyargs]}
        assert "fix" not in args, (name, fn.name)
