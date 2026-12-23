"""What a Lustre change asks `ltvm suite queue` to run: the subtests it
touches and the subtests its commits ask for, for --changed-since.

A changed `<suite>.d/*.ltsh` file makes every subtest it defines
mandatory.  In `<suite>.sh` each side's functions are compared by body,
so a function moved but otherwise unchanged is no change: a test_X that
changed, X being one of the script's run_test names, is mandatory, and
so is a subtest whose run_test line changed.  A changed function that
is not a subtest (a helper, test_123a_base) and changed lines outside
any function are reported with the subtests of that script that use
them, and not made mandatory.  Changed functions in other shell files
of lustre/tests (test-framework.sh) are reported the same way, and
other changed test files by name.

The commits' Test-Parameters trailers are read as data, never run:
the ONLY words of one with a testlist are mandatory in each of its
suites.  A testlist without ONLY asks for a whole suite, which the
queue runs anyway, so it is only reported, as is every other directive
(fstype, mdtcount, ONLY_REPEAT ...).
"""

from __future__ import annotations

import re
import shlex
import subprocess
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path

from .suite_plan import (
    _LTSH_FUNC,
    _NAME_RE,
    _RUN_TEST,
    _SUBTEST_RE,
    list_subtests,
)

TESTS = "lustre/tests/"
_DEF = re.compile(
    r"^(?:function\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*\(\s*\)\s*(.*)$"
)
_DEF_KW = re.compile(r"^function\s+([A-Za-z_][A-Za-z0-9_]*)\s*(\{.*)?$")
_END = re.compile(r"^\}\s*(?:#.*)?$")
_END_SUBSHELL = re.compile(r"^\)\s*(?:#.*)?$")
_TRAILER = re.compile(r"(?im)^test-parameters:[ \t]*(.*)$")
_ENV_ITEM = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")
_SCRIPT = re.compile(r"^lustre/tests/([A-Za-z0-9][A-Za-z0-9._+-]*)\.sh$")
_LTSH = re.compile(
    r"^lustre/tests/([A-Za-z0-9][A-Za-z0-9._+-]*)\.d/[^/]+\.ltsh$"
)
# Helper users listed per helper before "...".
USERS_SHOWN = 12


class ChangeError(ValueError):
    pass


@dataclass
class Changes:
    """*wants*: {suite: {subtest or ONLY word: [reasons]}}.  *helpers*:
    changed code that is not a subtest, {file, name, change, users}
    (name None for lines outside functions).  *notes*: what was read
    but not used."""

    base: str
    head: str
    wants: dict[str, dict[str, list[str]]] = field(default_factory=dict)
    helpers: list[dict[str, object]] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)

    def want(self, suite: str, name: str, reason: str) -> None:
        reasons = self.wants.setdefault(suite, {}).setdefault(name, [])
        if reason not in reasons:
            reasons.append(reason)


def _git(tree: Path, *args: str, check: bool = True) -> str | None:
    p = subprocess.run(
        ["git", "-C", str(tree), *args],
        capture_output=True,
        text=True,
        errors="replace",
    )
    if p.returncode != 0:
        if check:
            raise ChangeError(
                f"git {' '.join(args[:2])} in {tree}: "
                f"{p.stderr.strip() or 'failed'}"
            )
        return None
    return p.stdout


def functions(text: str) -> tuple[dict[str, str], list[str]]:
    """A shell file's functions, {name: text from the definition to the
    closing brace in column 0, or parenthesis for a subshell body}, and
    the lines outside them.  A run_test line in column 0 ends a function
    whose brace is written another way.  A name defined twice gets both
    texts."""
    funcs: dict[str, str] = {}
    top: list[str] = []
    name: str | None = None
    body: list[str] = []
    end = _END
    for line in text.splitlines():
        if name is not None and _RUN_TEST.match(line):
            funcs[name] = funcs.get(name, "") + "\n".join(body) + "\n"
            name = None
        if name is None:
            m = _DEF.match(line) or _DEF_KW.match(line)
            if not m:
                top.append(line)
                continue
            n = m.group(1)
            rest = re.split(r"(?:^|[ \t]+)#", m.group(2) or "", maxsplit=1)[
                0
            ].rstrip()
            if rest.endswith("}") and rest.count("{") == rest.count("}"):
                funcs[n] = funcs.get(n, "") + line + "\n"
                continue
            name, body = n, [line]
            end = _END_SUBSHELL if rest.startswith("(") else _END
            continue
        body.append(line)
        if end.match(line):
            funcs[name] = funcs.get(name, "") + "\n".join(body) + "\n"
            name = None
    if name is not None:
        funcs[name] = funcs.get(name, "") + "\n".join(body) + "\n"
    return funcs, top


def _run_tests(lines: list[str]) -> list[str]:
    return [m.group(1) for x in lines if (m := _RUN_TEST.match(x))]


def _uses(funcs: dict[str, str], word: str, subtests: set[str]) -> list[str]:
    """The subtests whose own function names *word*."""
    pat = re.compile(rf"(?<![A-Za-z0-9_]){re.escape(word)}(?![A-Za-z0-9_])")
    out = []
    for n, body in funcs.items():
        if not n.startswith("test_") or n[5:] not in subtests or n == word:
            continue
        # The definition line names the function itself.
        if pat.search(body.split("\n", 1)[-1]):
            out.append(n[5:])
    return out


def _significant(lines: list[str]) -> Counter[str]:
    return Counter(
        s for x in lines if (s := x.strip()) and not s.startswith("#")
    )


def compare_script(
    ch: Changes,
    suite: str,
    path: str,
    old: str,
    new: str,
    fragments: dict[str, str] | None = None,
    listed: list[str] | None = None,
) -> None:
    """A suite script's change: its subtests and helpers."""

    old_f, old_top = functions(old)
    new_f, new_top = functions(new)
    subtests = set(_run_tests(new_top))
    for n, body in new_f.items():
        if old_f.get(n) == body:
            continue
        what = "added" if n not in old_f else "changed"
        if n.startswith("test_") and n[5:] in subtests:
            ch.want(suite, n[5:], f"test_{n[5:]} {what} in {path}")
        elif what == "changed":
            users = _uses(new_f, n, subtests)
            if fragments and listed:
                touched = set(users) | set(_uses(fragments, n, set(listed)))
                users = [test for test in listed if test in touched]
            ch.helpers.append(
                {"file": path, "name": n, "change": what, "users": users}
            )
    # A subtest removed, or moved to a .ltsh file, is no helper.
    gone = subtests | set(_run_tests(old_top))
    for n in old_f:
        if n not in new_f and not (n.startswith("test_") and n[5:] in gone):
            ch.helpers.append(
                {"file": path, "name": n, "change": "removed", "users": []}
            )
    a, b = _significant(old_top), _significant(new_top)
    moved = (b - a) + (a - b)
    other = 0
    for line, count in moved.items():
        rt = _run_tests([line])
        if rt and rt[0] in subtests:
            ch.want(suite, rt[0], f"run_test {rt[0]} line changed in {path}")
        elif not rt:
            other += count
    if other:
        ch.helpers.append(
            {
                "file": path,
                "name": None,
                "change": f"{other} lines outside functions",
                "users": [],
            }
        )


def compare_library(ch: Changes, path: str, old: str, new: str) -> None:
    """A shell file that is not a suite: its changed functions."""
    old_f, old_top = functions(old)
    new_f, new_top = functions(new)
    for n in sorted(set(old_f) | set(new_f)):
        if old_f.get(n) == new_f.get(n) or n not in old_f:
            continue
        ch.helpers.append(
            {
                "file": path,
                "name": n,
                "change": "changed" if n in new_f else "removed",
                "users": [],
            }
        )
    a, b = _significant(old_top), _significant(new_top)
    other = sum(((b - a) + (a - b)).values())
    if other:
        ch.helpers.append(
            {
                "file": path,
                "name": None,
                "change": f"{other} lines outside functions",
                "users": [],
            }
        )


def read_trailers(ch: Changes, commit: str, message: str) -> None:
    """The Test-Parameters of one commit message, as data."""
    text = re.sub(r"\\\n[ \t]*", " ", message)
    short = commit[:10]
    unused: set[str] = set()
    for value in _TRAILER.findall(text):
        try:
            words = shlex.split(value, comments=False, posix=True)
        except ValueError:
            ch.notes.append(f"{short}: cannot read Test-Parameters {value!r}")
            continue
        suites: list[str] = []
        only: list[str] = []
        for w in words:
            k, sep, v = w.partition("=")
            if not sep:
                unused.add(k)
            elif k == "testlist":
                suites += [
                    s.removesuffix(".sh") for s in v.split(",") if s.strip()
                ]
            elif k == "env":
                items: list[str] = []
                for part in v.split(","):
                    if _ENV_ITEM.match(part.strip()) or not items:
                        items.append(part.strip())
                    else:
                        items[-1] += " " + part
                for item in items:
                    name, _, val = item.partition("=")
                    if name == "ONLY":
                        only += val.split()
                    elif name:
                        unused.add(f"env {name}")
            else:
                unused.add(k)
        bad = [s for s in suites if not _NAME_RE.match(s)]
        bad += [n for n in only if not _SUBTEST_RE.match(n)]
        if bad:
            ch.notes.append(
                f"{short}: Test-Parameters words not read: {' '.join(bad)}"
            )
        suites = [s for s in suites if _NAME_RE.match(s)]
        only = [n for n in only if _SUBTEST_RE.match(n)]
        if only and suites:
            for s in suites:
                for n in only:
                    ch.want(s, n, f"Test-Parameters ONLY of {short}")
        elif only:
            ch.notes.append(
                f"{short}: Test-Parameters ONLY={' '.join(only)} names no "
                "testlist, not used"
            )
        elif suites:
            ch.notes.append(
                f"{short}: Test-Parameters asks for whole suites "
                f"{' '.join(suites)}; the queue runs what it queued of them"
            )
    if unused:
        ch.notes.append(
            f"{short}: Test-Parameters directives not used: "
            + ", ".join(sorted(unused))
        )


def between(tree: Path, old: str, new: str | None = None) -> Changes:
    """What changed in *tree* from commit *old* to commit *new*, or to
    the working tree (untracked files of lustre/tests included) when
    *new* is None, and the Test-Parameters of the commits after *old*
    up to *new* or HEAD."""
    base = _git(tree, "rev-parse", "--verify", f"{old}^{{commit}}") or ""
    base = base.strip()
    head = (
        _git(tree, "rev-parse", "--verify", f"{new or 'HEAD'}^{{commit}}") or ""
    ).strip()
    ch = Changes(base, head if new else "working tree")
    args = ["diff", "--name-status", "--no-renames", "-z", base]
    if new:
        args.append(head)
    out = _git(tree, *args, "--", TESTS) or ""
    fields = out.split("\0")
    paths: list[str] = []
    for status, path in zip(fields[::2], fields[1::2]):
        if status:
            paths.append(path)
    if not new:
        untracked = _git(
            tree,
            "ls-files",
            "--others",
            "--exclude-standard",
            "-z",
            "--",
            TESTS,
        )
        paths += [p for p in (untracked or "").split("\0") if p]

    def read(rev: str | None, path: str) -> str:
        if rev is None:
            try:
                return (tree / path).read_text(errors="replace")
            except OSError:
                return ""
        return _git(tree, "show", f"{rev}:{path}", check=False) or ""

    others: list[str] = []
    for path in sorted(set(paths)):
        m = _LTSH.match(path)
        if m:
            text = read(head if new else None, path)
            name = path[len(TESTS) :]
            what = "added" if not read(base, path) else "changed"
            for line in text.splitlines():
                f = _LTSH_FUNC.match(line)
                if f:
                    ch.want(m.group(1), f.group(1), f"{name} {what}")
            continue
        old_text = read(base, path)
        new_text = read(head if new else None, path)
        m = _SCRIPT.match(path)
        fragments = (
            sorted((tree / TESTS / f"{m[1]}.d").glob("*.ltsh")) if m else []
        )
        if m and (
            fragments
            or _run_tests(new_text.splitlines())
            or _run_tests(old_text.splitlines())
        ):
            bodies = {}
            for fragment in fragments:
                text = read(
                    head if new else None, str(fragment.relative_to(tree))
                )
                bodies.update(functions(text)[0])
            compare_script(
                ch,
                m[1],
                path[len(TESTS) :],
                old_text,
                new_text,
                bodies,
                list_subtests(tree, m[1]) if fragments else None,
            )
        elif path.endswith(".sh") or path.endswith(".bash"):
            compare_library(ch, path[len(TESTS) :], old_text, new_text)
        else:
            others.append(path[len(TESTS) :])
    if others:
        shown = " ".join(others[:8]) + (" ..." if len(others) > 8 else "")
        ch.notes.append(
            f"{len(others)} other test files changed, not mapped to "
            f"subtests: {shown}"
        )
    log = _git(tree, "log", "--format=%H%x00%B%x1e", f"{base}..{head}") or ""
    for entry in log.split("\x1e"):
        commit, sep, message = entry.strip("\n").partition("\0")
        if sep:
            read_trailers(ch, commit, message)
    return ch


def since(tree: Path, rev: str) -> Changes:
    """--changed-since REV: from where HEAD left REV (their merge base)
    to the working tree, which is what a queue deploys."""
    base = _git(tree, "merge-base", rev, "HEAD", check=False)
    if not base:
        raise ChangeError(
            f"--changed-since: {rev!r} has no merge base with HEAD in {tree}"
        )
    return between(tree, base.strip())
