"""Plan an `ltvm suite queue`: which subtests each job runs, and how long
each job should take.

A suite is cut into contiguous runs of its subtests, in the order the
suite runs them, because a subtest often leaves state its successor
expects (conf-sanity 57a leaves a failnode on ost1 that 57b's reformat
clears).  A bare number stays with its lettered siblings unless one
needs its own guest.  A job that runs the bare number excludes siblings
outside that job, since ONLY=56 runs every 56* subtest.

The order comes from the suite script's run_test lines, merged with the
subtests in `<suite>.d/*.ltsh` files (LU-20455) the way ltsh.sh merges
them: each file subtest runs just before the first script subtest that
sorts after it.

Durations come from the local timing store, which every collected run
feeds; then CI's mean times from suite-data/ci-timings.json, a snapshot
that ships with ltvm, scaled to local speed (local runs take about half
CI's time, 0.2x to 0.9x per job); then a flat default.

`--dial` leaves out the subtests with the fewest estimated catches per
GB-hour, by suite-data/dial-values.json, another bundled snapshot.
Subtests a change touches or the user asks for (MustRun) are set
aside first and always run; the dial ranks only the rest.
"""

from __future__ import annotations

import fcntl
import hashlib
import json
import math
import os
import re
import statistics
import threading
from collections.abc import Callable, Collection, Mapping
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

from . import ltsh_header, suite_shape

# A subtest whose duration nothing knows.  The December run on Sookie
# averaged 6 s per sanity subtest; most suites run longer ones.
DEFAULT_SUBTEST_SECONDS = 10.0
# CI's mean scaled to a local run when no local run says better.
CI_SCALE = 0.5
# Seconds of subtests CI does not run, or runs for 24 hours where
# suite_shape.SUITE_ENV asks for less.
OWN_SECONDS: dict[str, dict[str, float]] = {
    "dne_sanity": {"sanity": 7200},
    "recovery-double-scale": {"pairwise_fail": 2700},
    "recovery-mds-scale": {"failover_mds": 2100},
    "recovery-oss-scale": {"failover_ost": 2100},
    "recovery-random-scale": {"fail_client_mds": 2100},
}
# What a job costs outside its subtests, measured on Sookie (December
# 2026).  A suite's first job mounts afresh: llmountcleanup of what the
# VM ran before, auster -r's format and mount, the final cleanup (22 to
# 24 s as a VM's first job, 46 s after another suite).  Its later jobs
# run on the mount the one before left, where the queue keeps mounts.
MOUNT_JOB_SECONDS = 46.0
KEPT_MOUNT_JOB_SECONDS = 7.0
# Recent durations kept per subtest.
KEEP = 5
# Results files the store remembers having read, so a second collect of
# a run does not count it twice.
SEEN_MAX = 2000

_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._+-]*$")
_ENV_RE = re.compile(r"^([A-Za-z_][A-Za-z0-9_]*)=(.*)$", re.S)
_SUBTEST_RE = re.compile(r"^[0-9A-Za-z_]+$")
_LTSH_FUNC = ltsh_header.FUNCTION
_LTSH_SUITE = re.compile(
    r"""(?m)^[ \t]*LTSH_SUITE=['"]?([0-9A-Za-z_.-]+)['"]?(?=[ \t#;]|$)"""
)
_RUN_TEST = re.compile(r"^\s*run_test(?:_must_fail|_should_fail)?\s+(\S+)")
# A suite that only runs another (parallel-scale-nfsv3.sh runs
# parallel-scale-nfs.sh): its subtests are that one's.
_WRAPS = re.compile(r"^\s*\$\{?LUSTRE\}?/tests/([A-Za-z0-9_.-]+)\.sh\b")


class PlanError(ValueError):
    pass


# -- suite specs ---------------------------------------------------------


@dataclass
class SuiteSpec:
    """One suite to run, with its environment and the shape it runs on:
    `sanity-sec:SHARED_KEY=true`, `sanity:A=1,B=2`, `sanity-krb5@cluster`.

    *shape* names one of the queue's shapes (None: the queue's default)
    and *kind* is that shape's kind.  *extra* holds selections that
    belong to this spec alone: a file's entry for it, or its share of a
    split between shapes.  *placed* marks a split's `shapes` list: the
    file put these subtests on this shape, so a skip may mean the shape
    is too small.

    *outer* is set for the inner suite of a subtest that runs another
    suite (suite_nested): the outer suite and that subtest.  *nested* is
    the outer suite's own mark: "cut" when the inner suites are specs of
    their own, "whole" when a subtest still runs one."""

    suite: str
    env: list[str] = field(default_factory=list)
    shape: str | None = None
    kind: str = "single"
    extra: list[Selection] = field(default_factory=list)
    placed: bool = False
    outer: tuple[str, str] | None = None
    nested: str = ""

    @property
    def label(self) -> str:
        """What reports, selections and the timing store call the suite:
        sanity-compr/sanity for the sanity that sanity-compr runs."""
        return "/".join(self.outer) if self.outer else self.suite

    @property
    def base_tag(self) -> str:
        """The suite, plus its environment."""
        name = self.label.replace("/", ".")
        if not self.env:
            return name
        parts = [name]
        for e in self.env:
            k, _, v = e.partition("=")
            parts.append(re.sub(r"[^A-Za-z0-9._-]", "-", f"{k}-{v}"))
        return "+".join(parts)

    @property
    def tag(self) -> str:
        """The suite and shape label, also used as the ID stem for a plan."""
        if self.shape in (None, "single"):
            return self.base_tag
        return f"{self.base_tag}+{self.shape}"


_SHAPE_NAME_RE = re.compile(r"^[a-z][a-z0-9-]*$")


def parse_spec(text: str) -> SuiteSpec:
    head, sep, envs = text.partition(":")
    suite, at, shape = head.partition("@")
    if not _NAME_RE.match(suite):
        raise PlanError(f"bad suite {suite!r}: use letters, digits and ._+-")
    if at and not _SHAPE_NAME_RE.match(shape):
        raise PlanError(f"bad shape {shape!r} in {text!r}: use a-z, 0-9, -")
    env = [e for e in envs.split(",") if e] if sep else []
    for e in env:
        if not _ENV_RE.match(e):
            raise PlanError(f"bad environment {e!r} in {text!r}: want VAR=val")
    return SuiteSpec(suite, env, shape if at else None)


def subtest_name(name: str) -> str:
    """A subtest as run_test and --only name it: 51f, not test_51f."""
    return name[5:] if name.startswith("test_") else name


def _words(spec: str) -> list[str]:
    return [w for w in re.split(r"[,\s]+", spec) if w]


def parse_limits(
    items: list[str], option: str = "--subtests"
) -> dict[str, list[str]]:
    """`SUITE=LIST` options: suite -> its list items.

    Items are separated by commas or spaces; each is a subtest or a range
    `A..B` of the suite's run order, inclusive, either end optional.
    """
    out: dict[str, list[str]] = {}
    for item in items:
        suite, sep, spec = item.partition("=")
        if not sep or not _NAME_RE.match(suite):
            raise PlanError(f"{option} wants SUITE=LIST, not {item!r}")
        words = _words(spec)
        if not words:
            raise PlanError(f"{option} {item!r} lists no subtests")
        out.setdefault(suite, []).extend(words)
    return out


@dataclass
class Selection:
    """Which of a suite's subtests to run: only these (None: all), less
    these.  A selection from a file drops names the suite does not have,
    since such a file is written for a tree that has moved on; one from
    the command line refuses them."""

    only: list[str] | None = None
    exclude: list[str] = field(default_factory=list)
    strict: bool = True


def _read_selection_file(path: Path) -> dict[str, Any]:
    try:
        data = json.loads(path.read_text())
    except (OSError, ValueError) as e:
        raise PlanError(f"cannot read {path}: {e}") from None
    if not isinstance(data, dict):
        raise PlanError(f"{path}: want an object keyed by suite")
    return data


# A subtests file's key for the shapes its `shapes` lists name,
# {NAME: SPEC}; keys starting with "_" are not suites.
FILE_SHAPES = "_shapes"


def load_file_shapes(path: Path) -> dict[str, str]:
    """The shape specs a subtests file carries, {NAME: SPEC}."""
    raw = _read_selection_file(path).get(FILE_SHAPES, {})
    if not isinstance(raw, dict) or not all(
        isinstance(k, str) and "=" not in k and isinstance(v, str)
        for k, v in raw.items()
    ):
        raise PlanError(f"{path}: {FILE_SHAPES} wants {{NAME: SPEC}}")
    return dict(raw)


def _file_key(path: Path, key: str) -> SuiteSpec:
    """A file's suite key: a suite, or a suite with its environment
    (`sanity-sec:SHARED_KEY=true`), as on the command line."""
    try:
        spec = parse_spec(key)
    except PlanError:
        raise PlanError(f"{path}: bad suite {key!r}") from None
    if spec.shape is not None:
        raise PlanError(f"{path}: {key!r}: a file names no shape")
    return spec


def _names(path: Path, suite: str, value: Any) -> list[str]:
    if isinstance(value, str):
        value = _words(value)
    if not isinstance(value, list) or not all(
        isinstance(v, str) for v in value
    ):
        raise PlanError(f"{path}: {suite} wants a list of subtests")
    return [subtest_name(v) for v in value]


def load_selection_file(
    path: Path, key: str | None = None, invert: bool = False
) -> dict[str, Selection]:
    """Selections from a JSON file: {suite: [subtests]}, or with *key*,
    {suite: {key: [subtests], ...}} (the cluster subsets file:
    {suite: {"cluster": [...], "single": [...], "unsure": [...]}}).
    *invert* makes the lists exclusions: everything but them.

    Keyed as the file keys them; a key may carry the suite's
    environment, `sanity-sec:SHARED_KEY=true` (parse_spec reads it)."""
    data = _read_selection_file(path)
    out: dict[str, Selection] = {}
    for suite, value in data.items():
        if suite.startswith("_"):
            continue
        _file_key(path, suite)
        if key is not None:
            if not isinstance(value, dict):
                raise PlanError(
                    f"{path}: {suite} is not an object with {key!r}"
                )
            value = value.get(key, [])
        names = _names(path, suite, value)
        out[suite] = (
            Selection(None, names, strict=False)
            if invert
            else Selection(names, [], strict=False)
        )
    return out


@dataclass
class Split:
    """A file entry's subtests by shape: `single` runs on single VMs,
    each list in *shapes* on the queue shape it is named for, and the
    rest of the suite (its `cluster` and `unsure` lists, and any subtest
    in no list) on a cluster.  *whole* runs all the rest on the cluster
    as one suite."""

    spec: SuiteSpec
    single: list[str]
    cluster: list[str]
    unsure: list[str]
    whole: bool
    shapes: dict[str, list[str]] = field(default_factory=dict)


def load_split_file(path: Path, tree: Path | None = None) -> dict[str, Split]:
    """The cluster subsets file read for a split between shapes:
    {suite: {"single": [...], "cluster": [...], "unsure": [...],
    "whole_suite_on_cluster": bool, "shapes": {NAME: [...]}}}, keyed as
    the file keys them; a top-level `_shapes` gives the specs of those
    shapes (load_file_shapes).  A name in a `shapes` list goes to that shape
    whatever else lists it, and may be in only one; a name in the
    single list and in the cluster or unsure list goes to the cluster.

    With *tree*, each list is first read against the suite's subtests
    as a selection is: a group number (56) stands for its subtests (56a,
    56b) unless the suite has a 56 of its own, and names it lacks are
    dropped.  So the overlaps are between subtests, not spellings."""
    data = _read_selection_file(path)
    out: dict[str, Split] = {}
    for suite, value in data.items():
        if suite.startswith("_"):
            continue
        spec = _file_key(path, suite)
        if not isinstance(value, dict):
            raise PlanError(f"{path}: {suite} is not an object of lists")
        tests = list_subtests(tree, spec.suite) if tree else None

        def names(label: str, raw: Any) -> list[str]:
            got = _names(path, label, raw)
            if tests is None:
                return got
            return select(tests, got, spec.suite, strict=False)

        lists = {
            k: names(suite, value.get(k, []))
            for k in ("single", "cluster", "unsure")
        }
        named = value.get("shapes") or {}
        if not isinstance(named, dict):
            raise PlanError(f"{path}: {suite}: shapes wants {{NAME: [...]}}")
        shapes: dict[str, list[str]] = {}
        placed: dict[str, str] = {}
        for name, raw in named.items():
            if not _SHAPE_NAME_RE.match(str(name)):
                raise PlanError(f"{path}: {suite}: bad shape {name!r}")
            shapes[name] = names(f"{suite} {name}", raw)
            for t in shapes[name]:
                if t in placed:
                    raise PlanError(
                        f"{path}: {suite} {t} is in shapes {placed[t]} "
                        f"and {name}"
                    )
                placed[t] = name
        held = set(lists["cluster"]) | set(lists["unsure"])
        out[suite] = Split(
            spec,
            [t for t in lists["single"] if t not in held and t not in placed],
            [t for t in lists["cluster"] if t not in placed],
            [t for t in lists["unsure"] if t not in placed],
            bool(value.get("whole_suite_on_cluster")),
            shapes,
        )
    return out


def resolve(
    tests: list[str] | None, sel: Selection, suite: str
) -> tuple[list[str] | None, list[str]]:
    """Apply a selection to the suite's run order.  Returns the subtests
    to run, in run order (None: the whole suite, unknown), and what is
    left to exclude by EXCEPT because the order was unknown."""
    if tests is None:
        only = select(None, sel.only, suite) if sel.only is not None else None
        exclude = [subtest_name(w) for w in sel.exclude]
        if only is not None:
            return [t for t in only if t not in exclude], []
        return None, exclude
    picked = (
        select(tests, sel.only, suite, sel.strict)
        if sel.only is not None
        else list(tests)
    )
    drop = set(select(tests, sel.exclude, suite, sel.strict))
    return [t for t in picked if t not in drop], []


def select(
    tests: list[str] | None, words: list[str], suite: str, strict: bool = True
) -> list[str]:
    """The subtests *words* name, in run order.  Without the suite's own
    list only plain names can be given, and are taken as they are."""
    if tests is None:
        if any(".." in w for w in words):
            raise PlanError(
                f"{suite}: cannot read its subtests, so a range cannot be "
                "resolved; list the subtests"
            )
        return [subtest_name(w) for w in words]
    index = {t: i for i, t in enumerate(tests)}
    members: dict[str, list[int]] = {}
    for i, t in enumerate(tests):
        members.setdefault(basetest(t), []).append(i)

    def find(name: str) -> list[int] | None:
        """The subtest, or every subtest of a group named by its number
        (56 for 56a, 56b...), as the framework's ONLY=56 would run."""
        name = subtest_name(name)
        if name in index:
            return [index[name]]
        if name in members:
            return members[name]
        if strict:
            raise PlanError(f"{suite} has no subtest {name!r}")
        return None

    picked: set[int] = set()
    for w in words:
        if ".." in w:
            a, _, b = w.partition("..")
            lo_s = find(a) if a else [0]
            hi_s = find(b) if b else [len(tests) - 1]
            if lo_s is None or hi_s is None:
                continue
            lo, hi = min(lo_s), max(hi_s)
            if lo > hi:
                raise PlanError(f"{suite}: {w} runs backwards")
            picked.update(range(lo, hi + 1))
        else:
            found = find(w)
            if found is not None:
                picked.update(found)
    return [tests[i] for i in sorted(picked)]


# -- the suite's subtests ------------------------------------------------


def suite_script(tree: Path, suite: str) -> Path | None:
    tests = tree / "lustre" / "tests"
    for p in (tests / f"{suite}.sh", tests / suite):
        if p.is_file():
            return p
    return None


def sort_key(name: str) -> str:
    """ltsh.sh's ltsh_sort_key: the number zero-padded, then the suffix
    with its case inverted, so 230a-z sort before 230A-Z; compared as C
    strings.  Names without a number sort last."""
    m = re.match(r"[0-9]*", name)
    num = m.group(0) if m else ""
    if not num:
        return "~" + name
    return f"{int(num):010d}" + name[len(num) :].swapcase()


def ltsh_subtests(tree: Path, suite: str) -> list[str]:
    """The subtests defined in `<suite>.d/*.ltsh`, in run order."""
    headers, _ = ltsh_header.read(tree, suite)
    return sorted(headers, key=lambda name: (sort_key(name), name))


def merge_ltsh(script: list[str], files: list[str]) -> list[str]:
    """ltsh.sh's ltsh_merge_list: each file subtest goes before the first
    numbered script subtest that sorts after it, the rest at the end."""
    out: list[str] = []
    nxt = 0
    for name in script:
        if name[:1].isdigit():
            key = sort_key(name)
            while nxt < len(files) and sort_key(files[nxt]) < key:
                out.append(files[nxt])
                nxt += 1
        out.append(name)
    out.extend(files[nxt:])
    return list(dict.fromkeys(out))


def list_subtests(tree: Path, suite: str, _depth: int = 0) -> list[str] | None:
    """The suite's subtests in run order, or None when the script cannot
    be read or names a subtest through a variable (pjdfstest): such a
    suite runs whole.  A script with no run_test of its own that runs
    another suite's script lists that one's."""
    path = suite_script(tree, suite)
    if path is None:
        return None
    names: list[str] = []
    wraps: str | None = None
    text = path.read_text(errors="replace")
    try:
        order = ltsh_header.script_order(text)
    except ValueError:
        order = []
    for line in text.splitlines():
        w = _WRAPS.match(line)
        if w and wraps is None:
            wraps = w.group(1)
        m = _RUN_TEST.match(line)
        if not m:
            continue
        name = m.group(1)
        if not _SUBTEST_RE.match(name):
            if not order:
                return None
            names.extend(t for t in order if t not in names)
            continue
        if name not in names:
            names.append(name)
    alias = _LTSH_SUITE.search(text)
    if alias and alias[1] != suite:
        wraps = alias[1]
    files = ltsh_subtests(tree, suite)
    if not names and not files and wraps and wraps != suite and _depth < 2:
        return list_subtests(tree, wraps, _depth + 1)
    found = list(dict.fromkeys(merge_ltsh(names, files)))
    if order:
        rank = {test: i for i, test in enumerate(dict.fromkeys(order))}
        found.sort(key=lambda t: (rank.get(t, len(rank)), t))
    return found or None


def wrapped_suite(tree: Path, suite: str) -> str | None:
    """The suite whose script *suite*'s script runs, if it runs one."""
    path = suite_script(tree, suite)
    if path is None:
        return None
    text = path.read_text(errors="replace")
    if (alias := _LTSH_SUITE.search(text)) and alias[1] != suite:
        return alias[1]
    for line in text.splitlines():
        w = _WRAPS.match(line)
        if w:
            return w.group(1) if w.group(1) != suite else None
    return None


def basetest(name: str) -> str:
    """test-framework.sh's basetest: 56 for 56a; ONLY=56 runs all 56*."""
    if not name[:1].isdigit():
        return name
    m = re.match(r"[^a-zA-Z]*", name)
    return m.group(0) if m else name


def groups(tests: list[str]) -> list[list[str]]:
    """The units a job split never cuts: consecutive subtests sharing a
    basetest when the bare number is one of them (185 with 185a), since
    --only 185 runs 185a too; every other subtest alone.  Lettered
    subtests without a bare number (32a, 32b) are named one by one, so
    they split like any others."""
    out: list[list[str]] = []
    for t in tests:
        if out and basetest(out[-1][-1]) == basetest(t):
            out[-1].append(t)
        else:
            out.append([t])
    split: list[list[str]] = []
    for g in out:
        if any(t == basetest(t) for t in g):
            split.append(g)
        else:
            split.extend([t] for t in g)
    return split


# -- the timing store ----------------------------------------------------


def timings_path() -> Path:
    env = os.environ.get("LTVM_SUITE_TIMINGS")
    if env:
        return Path(env)
    base = os.environ.get("XDG_STATE_HOME") or str(
        Path.home() / ".local" / "state"
    )
    return Path(base) / "ltvm" / "suite-timings.json"


_STORE_LOCK = threading.Lock()
# An fstype, then for a shape other than the plain single VM its tag
# (suite_shape.tag): ldiskfs, zfs, ldiskfs@cluster,
# ldiskfs@cluster:clients=3.
_STORE_KEY_RE = re.compile(r"^[a-z0-9]+(@[A-Za-z0-9:=,+._-]+)?$")


STORE_VERSION = 2


class TimingStore:
    """Recent local durations per fstype, suite and subtest, in one JSON
    file under ltvm's state directory (`LTVM_SUITE_TIMINGS` moves it).
    A shape other than the plain single VM keeps its own under
    `<fstype>@<shape tag>`, since a subtest's time on a cluster differs.

    Writes are read-merge-replace under a flock, so queue workers and
    separate `suite collect` runs can all add to it.

    A skipped subtest is not recorded: its 0 s says nothing about what
    it costs when it runs.  Version 1 files recorded skips as 0 s; they
    cannot be told from passes that took under a second, so every 0 in
    a version 1 file is dropped as it is read.
    """

    def __init__(self, path: Path | None = None) -> None:
        self.path = path or timings_path()

    def load(self) -> dict[str, Any]:
        try:
            data = json.loads(self.path.read_text())
        except (OSError, ValueError):
            return {"version": STORE_VERSION, "fstypes": {}, "seen": []}
        if not isinstance(data, dict) or not isinstance(
            data.get("fstypes"), dict
        ):
            return {"version": STORE_VERSION, "fstypes": {}, "seen": []}
        data.setdefault("seen", [])
        if data.get("version", 1) < 2:
            for suites in data["fstypes"].values():
                for tests in suites.values():
                    for name in list(tests):
                        kept = [d for d in tests[name] if d]
                        if kept:
                            tests[name] = kept
                        else:
                            del tests[name]
            data["version"] = STORE_VERSION
        return data

    def durations(self, fstype: str, suite: str) -> dict[str, list[int]]:
        return dict(self.load()["fstypes"].get(fstype, {}).get(suite, {}))

    def timewarp_rates(self) -> dict[str, list[float]]:
        return dict(self.load().get("timewarp_rates", {}))

    def record_timewarp_rate(self, key: str, value: float) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        lock = self.path.with_name(self.path.name + ".lock")
        with _STORE_LOCK, open(lock, "a") as lf:
            fcntl.flock(lf, fcntl.LOCK_EX)
            data = self.load()
            rates = data.setdefault("timewarp_rates", {})
            rates[key] = (rates.get(key, []) + [round(value, 3)])[-KEEP:]
            self._write(data)

    def _write(self, data: dict[str, Any]) -> None:
        tmp = self.path.with_name(f".{self.path.name}.{os.getpid()}")
        with open(tmp, "w") as f:
            f.write(json.dumps(data, sort_keys=True))
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, self.path)

    def record(self, fstype: str, suites: list[dict[str, Any]]) -> int:
        """Add the subtests of parsed results.yml suites; returns how
        many durations were added."""
        if not _STORE_KEY_RE.match(fstype):
            raise ValueError(f"bad fstype {fstype!r}")
        self.path.parent.mkdir(parents=True, exist_ok=True)
        lock = self.path.with_name(self.path.name + ".lock")
        added = 0
        with _STORE_LOCK, open(lock, "a") as lf:
            fcntl.flock(lf, fcntl.LOCK_EX)
            data = self.load()
            seen: list[str] = data["seen"]
            fs = data["fstypes"].setdefault(fstype, {})
            for s in suites:
                by_label: dict[str, list[tuple[str, int]]] = {}
                for t in s.get("subtests", []):
                    if (
                        t.get("status")
                        and t["status"] != "SKIP"
                        and str(t.get("duration", "")).isdigit()
                    ):
                        label = s["name"]
                        if t.get("within"):
                            label += "/" + subtest_name(t["within"])
                        by_label.setdefault(label, []).append(
                            (subtest_name(t["name"]), int(t["duration"]))
                        )
                for label, rows in by_label.items():
                    key = "|".join(
                        [
                            label,
                            str(s.get("submission", "")),
                            str(len(rows)),
                            str(sum(d for _, d in rows)),
                        ]
                    )
                    if key in seen:
                        continue
                    seen.append(key)
                    suite = fs.setdefault(label, {})
                    for name, d in rows:
                        suite[name] = (suite.get(name, []) + [d])[-KEEP:]
                        added += 1
            data["seen"] = seen[-SEEN_MAX:]
            self._write(data)
        return added


# -- estimates -----------------------------------------------------------


SUITE_DATA = Path(__file__).with_name("suite-data")
CI_TIMINGS = SUITE_DATA / "ci-timings.json"
_ci_cache: dict[str, dict[str, float]] | None = None


def ci_means(suite: str) -> dict[str, float]:
    """CI's mean seconds per subtest of *suite* from the bundled snapshot,
    or {} for a suite it does not have."""
    global _ci_cache
    if _ci_cache is None:
        try:
            _ci_cache = json.loads(CI_TIMINGS.read_text()).get("suites", {})
        except (OSError, ValueError):
            _ci_cache = {}
    own = {t: s / CI_SCALE for t, s in OWN_SECONDS.get(suite, {}).items()}
    return {k: float(v) for k, v in _ci_cache.get(suite, {}).items()} | own


def estimate(
    tests: list[str],
    local: dict[str, list[int]],
    ci: dict[str, float],
    fallback: dict[str, list[int]] | None = None,
) -> tuple[dict[str, float], dict[str, str]]:
    """Seconds per subtest and where each figure came from (ci, local,
    single, default). Use the local median for the requested shape.
    Scale Autotest's timings for unseen tests using the ratio over
    matched local tests. Use a single VM's history as a fallback for a
    cluster with little history of its own."""
    med = {t: float(statistics.median(v)) for t, v in local.items() if v}
    fb = {
        t: float(statistics.median(v)) for t, v in (fallback or {}).items() if v
    }
    reference = med if sum(ci.get(t, 0) > 0 for t in med) >= 5 else fb
    both = [t for t in reference if ci.get(t, 0) > 0]
    scale = CI_SCALE
    if len(both) >= 5:
        scale = min(
            2.0,
            max(
                0.1, sum(reference[t] for t in both) / sum(ci[t] for t in both)
            ),
        )
    secs: dict[str, float] = {}
    src: dict[str, str] = {}
    for t in tests:
        if t in med:
            secs[t], src[t] = med[t], "local"
        elif t in ci:
            secs[t], src[t] = ci[t] * scale, "ci"
        elif t in fb:
            secs[t], src[t] = fb[t], "single"
        else:
            secs[t], src[t] = DEFAULT_SUBTEST_SECONDS, "default"
    return secs, src


# -- the plan ------------------------------------------------------------


def split(
    grouped: list[list[str]], secs: dict[str, float], chunk: float
) -> list[list[str]]:
    """Contiguous runs of *grouped*, each about *chunk* seconds.

    The count is fixed first (total over chunk, rounded up), then each
    cut goes where the running total passes the next equal share, so
    the pieces come out even rather than all full but the last.
    """
    weights = [sum(secs[t] for t in g) for g in grouped]
    total = sum(weights)
    n = max(1, min(len(grouped), math.ceil(total / chunk))) if chunk else 1
    buckets: list[list[str]] = [[]]
    done = 0.0
    for g, w in zip(grouped, weights):
        target = total * len(buckets) / n
        if buckets[-1] and len(buckets) < n and done + w / 2 > target:
            buckets.append([])
        buckets[-1].extend(g)
        done += w
    return buckets


@dataclass
class _Resolved:
    """A spec after its selections: the subtests it runs (None: the
    whole suite) and their estimates."""

    spec: SuiteSpec
    env: list[str]
    listed: list[str] | None
    tests: list[str] | None
    limited: bool
    secs: dict[str, float]
    src: dict[str, str]
    isolated: dict[str, tuple[str, str]] = field(default_factory=dict)
    must_run: dict[str, list[str]] = field(default_factory=dict)
    variances: dict[str, float] = field(default_factory=dict)
    left_out: list[str] = field(default_factory=list)

    def shape_of(self, test: str | None) -> str:
        placed = self.isolated.get(test or "")
        return placed[0] if placed else self.spec.shape or "single"


def plan(
    specs: list[SuiteSpec],
    tree: Path,
    chunk_seconds: float,
    *,
    fstype: str = "ldiskfs",
    selections: Mapping[str, Selection | list[Selection]] | None = None,
    store: TimingStore | None = None,
    ci: Callable[[str], dict[str, float]] | None = ci_means,
    shape_tags: Mapping[str, str] | None = None,
    dial: Dial | None = None,
    subtest_shape: Callable[[SuiteSpec, str], tuple[str, str] | None]
    | None = None,
    left_out: Callable[[SuiteSpec, str], Collection[str]] | None = None,
    must_run: MustRun | None = None,
    omit: Callable[[SuiteSpec, str], bool] | None = None,
    fills: Callable[[str, str], bool] | None = None,
    keeps_mount: Callable[[str], bool] | None = None,
    chunk_by_kind: Mapping[str, float] | None = None,
    wall_factor: Callable[[str, str], float] | None = None,
) -> list[dict[str, Any]]:
    """The jobs for *specs*, in suite order.  Each job is a dict kept in
    the queue's state file: id, kind (single or cluster: the workers that
    run it), shape (the queue's name for what it runs on), suite, env,
    tests (its subtests, None when unknown),
    only (what --only gets; None runs the whole suite), weights (seconds
    per subtest), setup (seconds outside the subtests), est (seconds,
    with setup) and sources (how many subtest figures came from where).

    The first job of each suite, environment and shape gets
    MOUNT_JOB_SECONDS of setup, and its later jobs
    KEPT_MOUNT_JOB_SECONDS, unless *keeps_mount* says that shape's jobs
    do not leave their mount for the next.

    *selections* narrows suites to some of their subtests, each of a
    suite's selections in turn, and so do a spec's own extra selections
    (a file's entry, a split between shapes) and its ONLY, EXCEPT,
    START_AT or STOP_AT; a suite left with nothing gets no job.

    Timings come from the store under the spec's shape (*shape_tags*
    maps a shape to suite_shape.tag; '' or missing is the plain single
    VM's, which a cluster shape falls back to after CI's).  A job also gets "except":
    subtests of a group whose bare number it runs (185 with 185a) but
    which the selection left out, since --only 185 would run them.

    *subtest_shape* may move a selected subtest to another shape, given
    as (name, kind).  The suite's subtests moved to one shape run there
    together, in their order, cut at *chunk_seconds* like any run; those
    jobs are marked placed, so a skip there is reported.  The shape
    sets the subtest's dial cost.

    *omit* removes subtests that fail preflight while retaining them
    in the source order used to exclude siblings of a bare number.
    *fills* groups subtests that fill a target into jobs with full setup time.

    Where the suite's order cannot be read, the selection goes to auster
    as ONLY and EXCEPT words in the job's env, which the runner turns
    into auster's options.

    *left_out* names the subtests the framework will skip on a shape
    (those that need SLOW=yes): they stay in their jobs, which list them
    as left_out, and cost nothing.

    *must_run* marks the subtests that run whatever the dial does (see
    mark_must_run; its record is left in must_run.record).  *dial* then
    leaves out others across all the specs at once (see apply_dial), and
    its record is left in dial.record."""
    resolved = _resolve_specs(
        specs,
        tree,
        chunk_seconds,
        fstype,
        selections or {},
        store or TimingStore(),
        ci,
        shape_tags or {},
    )
    if omit is not None:
        for r in resolved:
            if r.tests is not None:
                kept = [t for t in r.tests if not omit(r.spec, t)]
                r.limited |= len(kept) != len(r.tests)
                r.tests = kept
    if subtest_shape is not None:
        for r in resolved:
            r.isolated = {
                t: shape
                for t in r.tests or []
                if (shape := subtest_shape(r.spec, t)) is not None
            }
    if left_out is not None:
        for r in resolved:
            for t in r.tests or []:
                if t in left_out(r.spec, r.shape_of(t)):
                    r.left_out.append(t)
                    r.secs[t], r.src[t] = 0.0, "left-out"
                    r.variances.pop(t, None)
    if must_run is not None:
        must_run.record = mark_must_run(resolved, must_run, tree)
    if dial is not None:
        dial.record = apply_dial(resolved, dial)
    jobs: list[dict[str, Any]] = []
    mounted: set[tuple[str, str, tuple[str, ...]]] = set()

    def setup(spec: SuiteSpec, env: list[str]) -> float:
        shape = spec.shape or "single"
        suite = spec.outer[0] if spec.outer else spec.suite
        key = (shape, suite, tuple(sorted(env)))
        if key in mounted:
            return KEPT_MOUNT_JOB_SECONDS
        if keeps_mount is None or keeps_mount(shape):
            mounted.add(key)
        return MOUNT_JOB_SECONDS

    limits = chunk_by_kind or {}
    for r in resolved:
        spec, env, listed, tests = r.spec, r.env, r.listed, r.tests
        factor = (
            wall_factor(spec.suite, r.shape_of(None)) if wall_factor else 1.0
        )
        if tests is None:
            jobs.append(
                _job(
                    spec,
                    env,
                    spec.kind,
                    spec.tag,
                    None,
                    None,
                    {},
                    (sum(r.secs.values()) or chunk_seconds) * factor,
                    _count(r.src),
                    setup=setup(spec, env),
                )
            )
            if factor != 1.0:
                jobs[-1]["wall_factor"] = factor
            continue
        if not tests:
            continue
        secs, src = r.secs, r.src
        pieces: list[tuple[list[str], tuple[str, str] | None, bool]] = []
        sections: dict[tuple[tuple[str, str] | None, bool], list[str]] = {}
        for t in tests:
            filling = bool(
                fills and fills(spec.suite, t) and t not in r.left_out
            )
            sections.setdefault((r.isolated.get(t), filling), []).append(t)
        # an empty job would run the whole suite
        if base := sections.pop((None, False), []):
            sections = {(None, False): base, **sections}
        for (target, filling), run_ in sections.items():
            shape_name, kind = target or (r.shape_of(None), spec.kind)
            placed_factor = (
                wall_factor(spec.suite, shape_name) if wall_factor else 1.0
            )
            pieces.extend(
                (piece, target, filling)
                for piece in split(
                    groups(run_),
                    secs,
                    limits.get(kind, chunk_seconds) / placed_factor,
                )
            )
        for i, (piece, isolated, filling) in enumerate(pieces):
            n = len(pieces)
            jid = spec.tag if n == 1 else f"{spec.tag}.{i + 1}of{n}"
            job_spec = (
                replace(spec, shape=isolated[0], kind=isolated[1], placed=True)
                if isolated
                else spec
            )
            only = piece if (n > 1 or r.limited or isolated) else None
            multiplier = (
                wall_factor(spec.suite, job_spec.shape or "single")
                if wall_factor
                else 1.0
            )
            w = {t: round(secs[t] * multiplier, 1) for t in piece}
            bare = {t for t in piece if t[:1].isdigit() and t == basetest(t)}
            extra = (
                [
                    t
                    for t in listed or []
                    if t != basetest(t)
                    and basetest(t) in bare
                    and t not in piece
                ]
                if only
                else []
            )
            jobs.append(
                _job(
                    job_spec,
                    env,
                    job_spec.kind,
                    jid,
                    piece,
                    only,
                    w,
                    sum(w.values()),
                    _count({t: src[t] for t in piece}),
                    extra,
                    setup=MOUNT_JOB_SECONDS
                    if filling
                    else setup(job_spec, env),
                )
            )
            if filling:
                jobs[-1]["reformat"] = True
            if out := [t for t in piece if t in r.left_out]:
                jobs[-1]["left_out"] = out
            variance = sum(r.variances.get(t, 0.0) for t in piece)
            if multiplier != 1.0:
                jobs[-1]["wall_factor"] = multiplier
            if variance:
                jobs[-1]["spread"] = round(
                    0.674 * math.sqrt(variance) * multiplier, 1
                )
    return jobs


def narrow(
    spec: SuiteSpec, listed: list[str] | None, sels: list[Selection]
) -> tuple[list[str], list[str] | None, bool]:
    """Apply *sels*, the spec's own extra selections and those in its
    environment to the suite's run order *listed*.  Returns the
    environment left, the subtests to run (None: the whole suite, its
    order unknown) and whether anything selected them."""
    env, vars_ = _split_selection(suite_shape.suite_env(spec.suite, spec.env))
    sels = [*sels, *spec.extra]
    only = _words(vars_["ONLY"]) if "ONLY" in vars_ else None
    if listed is not None:
        env, suite_only = _take_suite_only(env, spec.suite)
        if suite_only:
            picked = select(listed, only or [], spec.suite)
            only = picked + framework_only(listed, suite_only)
    if only is not None or "EXCEPT" in vars_:
        sels.append(Selection(only, _words(vars_.get("EXCEPT", ""))))
    if listed is not None and ("START_AT" in vars_ or "STOP_AT" in vars_):
        span = f"{vars_.get('START_AT', '')}..{vars_.get('STOP_AT', '')}"
        sels.append(Selection([span]))
    elif "START_AT" in vars_ or "STOP_AT" in vars_:
        env += [
            f"{k}={vars_[k]}" for k in ("START_AT", "STOP_AT") if k in vars_
        ]
    limited = bool(sels)
    tests = listed
    unexcluded: list[str] = []
    for sel in sels:
        # Each against the whole suite, so a strict name is checked
        # against all its subtests; what they leave is what all keep.
        got, left = resolve(listed, sel, spec.suite)
        unexcluded += left
        if got is not None:
            keep = set(got)
            tests = got if tests is None else [t for t in tests if t in keep]
    if tests is not None and unexcluded:
        tests = [t for t in tests if t not in set(unexcluded)]
        unexcluded = []
    if tests is None:
        limited = False
        if unexcluded:
            env.append("EXCEPT=" + " ".join(unexcluded))
    return env, tests, limited


def _resolve_specs(
    specs: list[SuiteSpec],
    tree: Path,
    chunk_seconds: float,
    fstype: str,
    selections: Mapping[str, Selection | list[Selection]],
    store: TimingStore,
    ci: Callable[[str], dict[str, float]] | None,
    shape_tags: Mapping[str, str],
) -> list[_Resolved]:
    """plan's first pass: each spec's subtests and their estimates."""
    tags = [s.tag for s in specs]
    dup = {t for t in tags if tags.count(t) > 1}
    if dup:
        raise PlanError(f"queued twice: {', '.join(sorted(dup))}")
    out: list[_Resolved] = []
    ci_cache: dict[str, dict[str, float]] = {}
    for spec in specs:
        listed = list_subtests(tree, spec.suite)
        if listed is None and suite_script(tree, spec.suite) is None:
            raise PlanError(
                f"no {spec.suite}.sh in {tree / 'lustre' / 'tests'}"
            )
        given = selections.get(spec.label, [])
        sels = [given] if isinstance(given, Selection) else list(given)
        shape = spec.shape or "single"
        stag = shape_tags.get(shape, "")
        env, tests, limited = narrow(spec, listed, sels)
        if tests == []:
            continue

        def known(key: str, spec: SuiteSpec = spec) -> dict[str, list[int]]:
            """The inner suite's own times where a nested run has none."""
            return {
                **store.durations(key, spec.suite),
                **store.durations(key, spec.label),
            }

        local = known(f"{fstype}@{stag}" if stag else fstype)
        single = known(fstype) if stag else {}
        # Asked once per suite, by its first spec.
        if ci and spec.suite not in ci_cache:
            ci_cache[spec.suite] = ci(spec.suite)
        ci_s = ci_cache.get(spec.suite, {})
        # Run whole: guess its length from whatever is known.
        names = (
            tests
            if tests is not None
            else list(local) or list(ci_s) or list(single)
        )
        secs, src = estimate(names, local, ci_s, single)
        # Approximate job spread by treating available per-subtest variances as independent.
        variances = {
            t: statistics.variance(values)
            for t in names
            if len(values := local.get(t) or single.get(t) or []) > 1
        }
        out.append(
            _Resolved(
                spec,
                env,
                listed,
                tests,
                limited,
                secs,
                src,
                variances=variances,
            )
        )
    return out


# -- mandatory subtests -------------------------------------------------


# The reason a subtest named by --must-run carries.
ASKED = "--must-run"


@dataclass
class MustRun:
    """Subtests that run whatever the dial does: those a change touches
    and those asked for by name (suite_changes, --must-run).

    *wants* is {suite: {name: [reasons]}}, a name being a subtest or a
    group number (56 for 56a, 56b...) as ONLY reads it.  *helpers* and
    *notes* are what the change touched that names no subtest, carried
    into the record for the plan to show.  mark_must_run leaves in
    *record* what it found in which spec, and what it could not place."""

    wants: Mapping[str, Mapping[str, list[str]]]
    helpers: list[dict[str, Any]] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    since: dict[str, str] = field(default_factory=dict)
    record: dict[str, Any] = field(default_factory=dict)


def mark_must_run(
    resolved: list[_Resolved], req: MustRun, tree: Path
) -> dict[str, Any]:
    """Mark each resolved spec's mandatory subtests, and return the record:
    `subtests` (suite, subtest, the specs that run it, reasons) and
    `not_planned` (suite, name, reasons, why: the suite is not queued,
    the selection leaves it out, or the suite has no such subtest)."""
    found: list[dict[str, Any]] = []
    missing: list[dict[str, Any]] = []
    for suite in sorted(req.wants):
        rs = [r for r in resolved if r.spec.label == suite]
        listed = rs[0].listed if rs else list_subtests(tree, suite)
        for name, reasons in req.wants[suite].items():
            tests = (
                select(listed, [name], suite, strict=False)
                if listed is not None
                else [subtest_name(name)]
            )
            if not tests:
                missing.append(
                    {
                        "suite": suite,
                        "name": name,
                        "reasons": list(reasons),
                        "why": "no such subtest",
                    }
                )
                continue
            for t in tests:
                tags = []
                for r in rs:
                    if r.tests is None:
                        tags.append(r.spec.tag)
                    elif t in r.tests:
                        tags.append(r.spec.tag)
                        got = r.must_run.setdefault(t, [])
                        got += [x for x in reasons if x not in got]
                for r in resolved:
                    if r.spec.outer == (suite, t):
                        tags.append(r.spec.tag)
                        for inner in r.tests or []:
                            r.must_run.setdefault(inner, []).extend(reasons)
                if tags:
                    prev = next(
                        (
                            f
                            for f in found
                            if f["suite"] == suite and f["subtest"] == t
                        ),
                        None,
                    )
                    if prev:
                        prev["reasons"] += [
                            x for x in reasons if x not in prev["reasons"]
                        ]
                    else:
                        found.append(
                            {
                                "suite": suite,
                                "subtest": t,
                                "jobs": tags,
                                "reasons": list(reasons),
                            }
                        )
                    continue
                missing.append(
                    {
                        "suite": suite,
                        "name": t,
                        "reasons": list(reasons),
                        "why": (
                            "outside the selection"
                            if rs
                            else "suite not in the plan"
                            if listed is not None
                            or suite_script(tree, suite) is not None
                            else "no such suite"
                        ),
                    }
                )
    return {
        "since": dict(req.since),
        "subtests": found,
        "not_planned": missing,
        "helpers": list(req.helpers),
        "notes": list(req.notes),
    }


# -- the dial ------------------------------------------------------------


DIAL_VALUES = SUITE_DATA / "dial-values.json"
# Below this a subtest's cost counts as this, so value over cost stays
# finite.
_MIN_COST = 1e-9


def dial_values(
    fstype: str, path: Path | None = None
) -> tuple[dict[str, dict[str, float]], str]:
    """The bundled estimate of bugs caught per run of each subtest on
    *fstype* (ldiskfs or zfs), {suite: {subtest: value}}, and the date
    the file was made."""
    path = path or DIAL_VALUES
    try:
        data = json.loads(path.read_text())
        values = data["values"][fstype]
        out = {
            str(s): {subtest_name(str(t)): float(v) for t, v in subs.items()}
            for s, subs in values.items()
        }
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as e:
        raise PlanError(
            f"cannot read {fstype} values from {path}: {e}"
        ) from None
    return out, str(data.get("generated") or "")


def dial_meta(path: Path | None = None) -> dict[str, Any]:
    """What the values file says about itself: when it was made, the
    window of review testing it counts, alpha, and how many suites and
    subtests it has per backend."""
    path = path or DIAL_VALUES
    try:
        data = json.loads(path.read_text())
        counts = {
            fs: {
                "suites": len(v),
                "subtests": sum(len(x) for x in v.values()),
            }
            for fs, v in data["values"].items()
        }
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as e:
        raise PlanError(f"cannot read {path}: {e}") from None
    return {
        "path": str(path),
        "about": data.get("about"),
        "generated": data.get("generated"),
        "bugs_from": data.get("bugs_from"),
        "bugs_to": data.get("bugs_to"),
        "alpha": data.get("alpha"),
        "backends": counts,
    }


@dataclass
class Dial:
    """`suite queue --dial`: run the subtests with the most estimated
    catches per GB-hour of VM RAM, up to *pct* percent of the GB-hours of
    all the subtests the values cover.

    *values* is dial_values()'s table for the queue's fstype, *shape_gb*
    the GB of RAM of each queue shape, all its nodes.  With *rotate* N,
    a subtest the budget leaves out still runs when the SHA-1 of *key*,
    suite and subtest is 0 mod N, so each commit runs another slice.

    apply_dial leaves its summary in *record* and one row per subtest
    of the plan in *rows* (DIAL_TABLE_COLUMNS)."""

    pct: int
    values: Mapping[str, Mapping[str, float]]
    shape_gb: dict[str, float]
    rotate: int = 0
    key: str = ""
    generated: str = ""
    record: dict[str, Any] = field(default_factory=dict)
    rows: list[dict[str, Any]] = field(default_factory=list)


def rotated_in(key: str, suite: str, subtest: str, n: int) -> bool:
    digest = hashlib.sha1(f"{key}\t{suite}\t{subtest}".encode()).hexdigest()
    return int(digest, 16) % n == 0


DIAL_TABLE_COLUMNS = (
    "job_tag",
    "suite",
    "subtest",
    "shape",
    "est_s",
    "est_source",
    "shape_gb",
    "cost_gb_h",
    "value",
    "value_per_10k_runs",
    "value_per_gb_h",
    "rank",
    "cum_gb_share",
    "cum_catch_share",
    "why",
    "decision",
)
KEPT = "kept"
LEFT_OUT = "left out"
ROTATED_IN = "rotated in"
NO_VALUE = "always run: no value"
NO_SUITE = "always run: suite not in data"
WHOLE_SUITE = "always run: whole suite"
MANDATORY = "mandatory"
# The budgets the curve shows, in percent.
CURVE = tuple(range(10, 101, 10))


def _fill(costs: list[float], budget: float, everything: bool) -> list[bool]:
    """The budget rule over costs in rank order: take each that still
    fits, skip one that does not and go on.  A cost that fills the budget
    exactly fits, whatever the rounding of the running total."""
    used = 0.0
    limit = budget * (1 + 1e-9)
    out = []
    for c in costs:
        fits = everything or used + c <= limit
        if fits:
            used += c
        out.append(fits)
    return out


def apply_dial(resolved: list[_Resolved], dial: Dial) -> dict[str, Any]:
    """Leave out of *resolved* the subtests the dial does not keep, and
    return what it did, for the queue's state; dial.rows gets the table.

    A subtest with a value costs its estimated seconds times its shape's
    GB.  These are taken by value over cost, best first (ties in plan
    order), each while it still fits the budget; one that does not is
    left out and the next tried.  Mandatory subtests are set aside
    before the ranking, outside the budget, and the budget is PCT% of
    the rest.  Subtests the values do not cover (new ones, a suite they
    lack) and suites run whole always run.  The record's curve is what
    each of CURVE's budgets would keep of the same ranked subtests,
    without rotation."""
    items: list[tuple[_Resolved, str, float, float]] = []
    always: list[dict[str, Any]] = []
    mandatory: list[dict[str, Any]] = []

    def row(
        r: _Resolved, t: str | None, decision: str, **kw: Any
    ) -> dict[str, Any]:
        shape = r.shape_of(t)
        gb = dial.shape_gb.get(shape)
        secs = r.secs.get(t, 0.0) if t else sum(r.secs.values())
        out: dict[str, Any] = {c: None for c in DIAL_TABLE_COLUMNS}
        out.update(
            job_tag=r.spec.tag,
            suite=r.spec.label,
            subtest=t,
            shape=shape,
            est_s=round(secs, 1),
            est_source=r.src.get(t) if t else "whole",
            shape_gb=round(gb, 3) if gb is not None else None,
            cost_gb_h=(round(secs / 3600 * gb, 6) if gb is not None else None),
            decision=decision,
        )
        out.update(kw)
        return out

    for r in resolved:
        if r.tests is None:
            always.append(row(r, None, WHOLE_SUITE))
            continue
        # The values keep an inner subtest under the outer suite.
        vals = dial.values.get(
            r.spec.outer[0] if r.spec.outer else r.spec.suite
        )
        for t in r.tests:
            if t in r.must_run:
                v = vals.get(t) if vals else None
                mandatory.append(
                    row(
                        r,
                        t,
                        MANDATORY,
                        value=v,
                        value_per_10k_runs=(
                            round(v * 1e4, 6) if v is not None else None
                        ),
                        why="; ".join(r.must_run[t]),
                    )
                )
            elif vals is None:
                always.append(row(r, t, NO_SUITE))
            elif t in vals:
                shape = r.shape_of(t)
                if shape not in dial.shape_gb:
                    raise PlanError(f"--dial: no memory size for shape {shape}")
                gb = dial.shape_gb[shape]
                items.append((r, t, vals[t], r.secs[t] / 3600 * gb))
            else:
                always.append(row(r, t, NO_VALUE))
    # fsum: sum() rounds differently before Python 3.12, which moved
    # the budget enough to change what was kept.
    total = math.fsum(i[3] for i in items)
    value = math.fsum(i[2] for i in items)
    order = sorted(items, key=lambda i: -(i[2] / max(i[3], _MIN_COST)))
    costs = [i[3] for i in order]

    def shares(fit: list[bool]) -> tuple[float | None, float | None]:
        c = math.fsum(i[3] for i, f in zip(order, fit) if f)
        v = math.fsum(i[2] for i, f in zip(order, fit) if f)
        return (
            round(c / total, 4) if total else None,
            round(v / value, 4) if value else None,
        )

    curve = []
    for pct in CURVE:
        gb_share, catch_share = shares(
            _fill(costs, total * pct / 100, pct >= 100)
        )
        curve.append(
            {"pct": pct, "gb_share": gb_share, "catch_share": catch_share}
        )
    fit = _fill(costs, total * dial.pct / 100, dial.pct >= 100)
    kept_cost = kept_value = cum_cost = cum_value = 0.0
    rotated = 0
    out: dict[int, set[str]] = {}
    ranked: list[dict[str, Any]] = []
    for rank, ((r, t, v, c), f) in enumerate(zip(order, fit), 1):
        if f:
            decision = KEPT
        elif dial.rotate and rotated_in(dial.key, r.spec.label, t, dial.rotate):
            decision = ROTATED_IN
            rotated += 1
        else:
            decision = LEFT_OUT
            out.setdefault(id(r), set()).add(t)
        if decision != LEFT_OUT:
            kept_cost += c
            kept_value += v
        cum_cost += c
        cum_value += v
        ranked.append(
            row(
                r,
                t,
                decision,
                value=v,
                value_per_10k_runs=round(v * 1e4, 6),
                value_per_gb_h=(
                    float(f"{v / c:.6g}") if c >= _MIN_COST else None
                ),
                rank=rank,
                cum_gb_share=round(cum_cost / total, 6) if total else None,
                cum_catch_share=(
                    round(cum_value / value, 6) if value else None
                ),
            )
        )
    dial.rows = ranked + mandatory + always
    left_out: dict[str, list[str]] = {}
    for r in resolved:
        gone = out.get(id(r))
        if not gone or r.tests is None:
            continue
        left_out[r.spec.tag] = [t for t in r.tests if t in gone]
        r.tests = [t for t in r.tests if t not in gone]
        r.limited = True
    n_out = sum(len(v) for v in left_out.values())

    def count(decision: str) -> int:
        return sum(1 for x in always if x["decision"] == decision)

    return {
        "pct": dial.pct,
        "rotate": dial.rotate or None,
        "key": dial.key if dial.rotate else None,
        "values_generated": dial.generated,
        "subtests": len(items),
        "kept": len(items) - n_out,
        "rotated_in": rotated,
        "left_out": n_out,
        "gb_hours": round(total, 3),
        "gb_hours_kept": round(kept_cost, 3),
        "gb_share_kept": round(kept_cost / total, 4) if total else None,
        "catch_share_kept": round(kept_value / value, 4) if value else None,
        "always_run": {
            "no_value": count(NO_VALUE),
            "no_suite": count(NO_SUITE),
            "whole_suite_jobs": count(WHOLE_SUITE),
        },
        "mandatory": {
            "subtests": len(mandatory),
            "gb_hours": round(
                math.fsum(x["cost_gb_h"] or 0.0 for x in mandatory), 3
            ),
        },
        "curve": curve,
        "left_out_by": left_out,
    }


def _take_suite_only(env: list[str], suite: str) -> tuple[list[str], str]:
    name = suite.replace("-", "_") + "_ONLY"
    keys = {name, name.upper()}
    rest = []
    values = {}
    for item in env:
        k, _, v = item.partition("=")
        if k in keys:
            values[k] = v
        else:
            rest.append(item)
    return rest, values.get(name, "") or values.get(name.upper(), "")


def framework_only(tests: list[str], value: str) -> list[str]:
    """The framework unions suite-specific ONLY words with auster's ONLY."""
    names = set()
    ranges = []
    for word in _words(value.replace("+", " ")):
        if re.fullmatch(r"[0-9]+-[0-9]+", word):
            lo, hi = word.split("-")
            try:
                ranges.append(
                    (
                        int(lo, 8 if lo.startswith("0") else 10),
                        int(hi, 8 if hi.startswith("0") else 10),
                    )
                )
            except ValueError:
                continue
        else:
            names.add(word)
    out = []
    for test in tests:
        base = basetest(test)
        if (
            test in names
            or base in names
            or (
                base.isdigit()
                and any(lo <= int(base) <= hi for lo, hi in ranges)
            )
        ):
            out.append(test)
    return out


def _split_selection(env: list[str]) -> tuple[list[str], dict[str, str]]:
    """Take ONLY, EXCEPT, START_AT and STOP_AT out of a spec's env."""
    rest: list[str] = []
    found: dict[str, str] = {}
    for item in env:
        k, _, v = item.partition("=")
        if k in ("ONLY", "EXCEPT", "START_AT", "STOP_AT"):
            if v:
                found[k] = v
        else:
            rest.append(item)
    return rest, found


def _count(src: dict[str, str]) -> dict[str, int]:
    out: dict[str, int] = {}
    for v in src.values():
        out[v] = out.get(v, 0) + 1
    return out


def _job(
    spec: SuiteSpec,
    env: list[str],
    kind: str,
    jid: str,
    tests: list[str] | None,
    only: list[str] | None,
    weights: dict[str, float],
    subtest_seconds: float,
    sources: dict[str, int],
    except_: list[str] | None = None,
    setup: float = MOUNT_JOB_SECONDS,
) -> dict[str, Any]:
    nested: dict[str, Any] = {}
    if spec.outer:
        nested["outer"] = {"suite": spec.outer[0], "subtest": spec.outer[1]}
    elif spec.nested == "whole":
        nested["nested"] = "whole"
    return {
        "id": jid,
        "tag": spec.tag,
        "kind": kind,
        "shape": spec.shape or "single",
        "suite": spec.suite,
        "env": env,
        "tests": tests,
        "only": only,
        "except": list(except_ or []),
        "weights": weights,
        "setup": setup,
        "est": round(subtest_seconds + setup),
        "sources": sources,
        "placed": spec.placed,
        **nested,
        "state": "pending",
        "attempts": [],
    }


def deal_order(jobs: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Longest first, so the long jobs start while there are VMs to share
    the short ones out at the end; ties keep plan order."""
    return sorted(jobs, key=lambda j: -j["est"])


FULL_SUITES = SUITE_DATA / "full-suites.json"


def review_suites(zfs: bool = False) -> list[str]:
    """The suites Autotest's review testing runs on a patch for the
    backend (enforced, on most review builds), from the bundled
    snapshot."""
    review = json.loads(FULL_SUITES.read_text()).get("review", {})
    return list(review.get("zfs" if zfs else "ldiskfs", []))


def full_suites(zfs: bool = False) -> list[str]:
    """Every suite Autotest's full groups ran for the backend
    (full-zfs-part-N for ZFS, full-part-N for ldiskfs), from the
    bundled snapshot, in group order."""
    groups = json.loads(FULL_SUITES.read_text()).get("groups", {})
    prefix = "full-zfs-part-" if zfs else "full-part-"
    out: list[str] = []
    for name in sorted(groups):
        if name.startswith(prefix):
            out += [s for s in groups[name] if s not in out]
    return out
