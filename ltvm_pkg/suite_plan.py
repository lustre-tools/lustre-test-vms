"""Plan an `ltvm suite queue`: which subtests each job runs, and how long
each job should take.

A suite is cut into contiguous runs of its subtests, in the order the
suite runs them, because a subtest often leaves state its successor
expects (conf-sanity 57a leaves a failnode on ost1 that 57b's reformat
clears).  Subtests sharing a number (56a, 56b, ...) are never split, which
also keeps `--only` exact: the framework runs every 56* subtest for an
ONLY entry of "56".

The order comes from the suite script's run_test lines, merged with the
subtests in `<suite>.d/*.ltsh` files (LU-20455) the way ltsh.sh merges
them: each file subtest runs just before the first script subtest that
sorts after it.

Durations come from the local timing store, which every collected run
feeds; then CI's mean times from suite-data/ci-timings.json, a snapshot
that ships with ltvm, scaled to local speed (local runs take about half
CI's time, 0.2x to 0.9x per job); then a flat default.
"""

from __future__ import annotations

import fcntl
import json
import math
import os
import re
import statistics
import threading
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

# A subtest whose duration nothing knows.  The December run on Sookie
# averaged 6 s per sanity subtest; most suites run longer ones.
DEFAULT_SUBTEST_SECONDS = 10.0
# CI's mean scaled to a local run when no local run says better.
CI_SCALE = 0.5
# What a job costs outside its subtests: llmountcleanup, auster -r's
# format and mount, the final cleanup and module unload.
JOB_OVERHEAD_SECONDS = 90.0
# Recent durations kept per subtest.
KEEP = 5
# Results files the store remembers having read, so a second collect of
# a run does not count it twice.
SEEN_MAX = 2000

_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._+-]*$")
_ENV_RE = re.compile(r"^([A-Za-z_][A-Za-z0-9_]*)=(.*)$", re.S)
_SUBTEST_RE = re.compile(r"^[0-9A-Za-z_]+$")
_RUN_TEST = re.compile(r"^\s*run_test(?:_must_fail|_should_fail)?\s+(\S+)")
# A suite that only runs another (parallel-scale-nfsv3.sh runs
# parallel-scale-nfs.sh): its subtests are that one's.
_WRAPS = re.compile(r"^\s*\$\{?LUSTRE\}?/tests/([A-Za-z0-9_.-]+)\.sh\b")
_LTSH_FUNC = re.compile(r"^test_([0-9A-Za-z_]+)\s*\(\)")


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
    is too small."""

    suite: str
    env: list[str] = field(default_factory=list)
    shape: str | None = None
    kind: str = "single"
    extra: list[Selection] = field(default_factory=list)
    placed: bool = False

    @property
    def base_tag(self) -> str:
        """The suite, plus its environment."""
        if not self.env:
            return self.suite
        parts = [self.suite]
        for e in self.env:
            k, _, v = e.partition("=")
            parts.append(re.sub(r"[^A-Za-z0-9._-]", "-", f"{k}-{v}"))
        return "+".join(parts)

    @property
    def tag(self) -> str:
        """The job id stem: base_tag, plus the shape unless that is the
        plain single VM."""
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
    d = tree / "lustre" / "tests" / f"{suite}.d"
    names: list[str] = []
    if not d.is_dir():
        return names
    for f in sorted(d.glob("*.ltsh")):
        for line in f.read_text(errors="replace").splitlines():
            m = _LTSH_FUNC.match(line)
            if m and m.group(1) not in names:
                names.append(m.group(1))
    return sorted(names, key=sort_key)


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
    unique: list[str] = []
    for n in out:
        if n not in unique:
            unique.append(n)
    return unique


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
    for line in path.read_text(errors="replace").splitlines():
        w = _WRAPS.match(line)
        if w and wraps is None:
            wraps = w.group(1)
        m = _RUN_TEST.match(line)
        if not m:
            continue
        name = m.group(1)
        if not _SUBTEST_RE.match(name):
            return None
        if name not in names:
            names.append(name)
    if not names and wraps and wraps != suite and _depth < 2:
        return list_subtests(tree, wraps, _depth + 1)
    merged = merge_ltsh(names, ltsh_subtests(tree, suite))
    return merged or None


def basetest(name: str) -> str:
    """test-framework.sh's basetest: 56 for 56a; ONLY=56 runs all 56*."""
    if name[:1].islower():
        return name
    m = re.match(r"[^a-zA-Z]*", name)
    return m.group(0) if m else name


def groups(tests: list[str]) -> list[list[str]]:
    """Consecutive subtests sharing a basetest."""
    out: list[list[str]] = []
    for t in tests:
        if out and basetest(out[-1][-1]) == basetest(t):
            out[-1].append(t)
        else:
            out.append([t])
    return out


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


class TimingStore:
    """Recent local durations per fstype, suite and subtest, in one JSON
    file under ltvm's state directory (`LTVM_SUITE_TIMINGS` moves it).
    A shape other than the plain single VM keeps its own under
    `<fstype>@<shape tag>`, since a subtest's time on a cluster differs.

    Writes are read-merge-replace under a flock, so queue workers and
    separate `suite collect` runs can all add to it.
    """

    def __init__(self, path: Path | None = None) -> None:
        self.path = path or timings_path()

    def load(self) -> dict[str, Any]:
        try:
            data = json.loads(self.path.read_text())
        except (OSError, ValueError):
            return {"version": 1, "fstypes": {}, "seen": []}
        if not isinstance(data, dict) or not isinstance(
            data.get("fstypes"), dict
        ):
            return {"version": 1, "fstypes": {}, "seen": []}
        data.setdefault("seen", [])
        return data

    def durations(self, fstype: str, suite: str) -> dict[str, list[int]]:
        return dict(self.load()["fstypes"].get(fstype, {}).get(suite, {}))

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
                rows = [
                    (subtest_name(t["name"]), int(t["duration"]))
                    for t in s.get("subtests", [])
                    if t.get("status") and str(t.get("duration", "")).isdigit()
                ]
                if not rows:
                    continue
                key = "|".join(
                    [
                        s["name"],
                        str(s.get("submission", "")),
                        str(len(rows)),
                        str(sum(d for _, d in rows)),
                    ]
                )
                if key in seen:
                    continue
                seen.append(key)
                suite = fs.setdefault(s["name"], {})
                for name, d in rows:
                    suite[name] = (suite.get(name, []) + [d])[-KEEP:]
                    added += 1
            data["seen"] = seen[-SEEN_MAX:]
            tmp = self.path.with_name(f".{self.path.name}.{os.getpid()}")
            with open(tmp, "w") as f:
                f.write(json.dumps(data, sort_keys=True))
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, self.path)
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
    return {k: float(v) for k, v in _ci_cache.get(suite, {}).items()}


def estimate(
    tests: list[str],
    local: dict[str, list[int]],
    ci: dict[str, float],
    fallback: dict[str, list[int]] | None = None,
) -> tuple[dict[str, float], dict[str, str]]:
    """Seconds per subtest and where each figure came from (local, ci,
    single, default).  CI means are scaled by this suite's own local/CI
    ratio where five or more subtests have both, else by CI_SCALE.
    *fallback* is a single VM's times, for a cluster shape that has
    none of its own: after CI's, which come from clusters."""
    med = {t: float(statistics.median(v)) for t, v in local.items() if v}
    fb = {
        t: float(statistics.median(v)) for t, v in (fallback or {}).items() if v
    }
    both = [t for t in med if t in ci and ci[t] > 0]
    scale = CI_SCALE
    if len(both) >= 5:
        total_ci = sum(ci[t] for t in both)
        if total_ci > 0:
            scale = min(2.0, max(0.1, sum(med[t] for t in both) / total_ci))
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
) -> list[dict[str, Any]]:
    """The jobs for *specs*, in suite order.  Each job is a dict kept in
    the queue's state file: id, kind (single or cluster: the workers that
    run it), shape (the queue's name for what it runs on), suite, env,
    tests (its subtests, None when unknown),
    only (what --only gets; None runs the whole suite), weights (seconds
    per subtest), est (seconds, with JOB_OVERHEAD_SECONDS) and sources
    (how many subtest figures came from where).

    *selections* narrows suites to some of their subtests, each of a
    suite's selections in turn, and so do a spec's own extra selections
    (a file's entry, a split between shapes) and its ONLY, EXCEPT,
    START_AT or STOP_AT; a suite left with nothing gets no job.

    Timings come from the store under the spec's shape (*shape_tags*
    maps a shape to suite_shape.tag; '' or missing is the plain single
    VM's, which a cluster shape falls back to after CI's).  A job also gets "except":
    subtests of a group whose bare number it runs (185 with 185a) but
    which the selection left out, since --only 185 would run them.

    Where the suite's order cannot be read, the selection goes to auster
    as ONLY and EXCEPT words in the job's env, which the runner turns
    into auster's options."""
    selections = selections or {}
    store = store or TimingStore()
    tags = [s.tag for s in specs]
    dup = {t for t in tags if tags.count(t) > 1}
    if dup:
        raise PlanError(f"queued twice: {', '.join(sorted(dup))}")
    jobs: list[dict[str, Any]] = []
    ci_cache: dict[str, dict[str, float]] = {}
    for spec in specs:
        listed = list_subtests(tree, spec.suite)
        if listed is None and suite_script(tree, spec.suite) is None:
            raise PlanError(
                f"no {spec.suite}.sh in {tree / 'lustre' / 'tests'}"
            )
        env, vars_ = _split_selection(spec.env)
        given = selections.get(spec.suite, [])
        sels = [given] if isinstance(given, Selection) else list(given)
        sels += spec.extra
        shape = spec.shape or "single"
        kind = spec.kind
        stag = (shape_tags or {}).get(shape, "")
        if "ONLY" in vars_ or "EXCEPT" in vars_:
            sels.append(
                Selection(
                    _words(vars_["ONLY"]) if "ONLY" in vars_ else None,
                    _words(vars_.get("EXCEPT", "")),
                )
            )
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
                tests = (
                    got if tests is None else [t for t in tests if t in keep]
                )
        if tests is not None and unexcluded:
            tests = [t for t in tests if t not in set(unexcluded)]
            unexcluded = []
        if tests == []:
            continue
        if tests is None:
            limited = False
            if unexcluded:
                env.append("EXCEPT=" + " ".join(unexcluded))
        local = store.durations(
            f"{fstype}@{stag}" if stag else fstype, spec.suite
        )
        single = store.durations(fstype, spec.suite) if stag else {}
        # Asked once per suite, by the first of its specs (one per
        # shape) whose own timings fall short.
        missing = tests is None or any(t not in local for t in tests)
        if ci and missing and spec.suite not in ci_cache:
            ci_cache[spec.suite] = ci(spec.suite)
        ci_s = ci_cache.get(spec.suite, {})
        if tests is None:
            # Run whole; guess its length from whatever is known.
            secs, src = estimate(
                list(local) or list(ci_s) or list(single), local, ci_s, single
            )
            est = sum(secs.values()) or chunk_seconds
            jobs.append(
                _job(
                    spec,
                    env,
                    kind,
                    spec.tag,
                    None,
                    None,
                    {},
                    est,
                    _count(src),
                )
            )
            continue
        secs, src = estimate(tests, local, ci_s, single)
        pieces = split(groups(tests), secs, chunk_seconds)
        for i, piece in enumerate(pieces):
            n = len(pieces)
            jid = spec.tag if n == 1 else f"{spec.tag}.{i + 1}of{n}"
            only = piece if (n > 1 or limited) else None
            w = {t: round(secs[t], 1) for t in piece}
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
                    spec,
                    env,
                    kind,
                    jid,
                    piece,
                    only,
                    w,
                    sum(w.values()),
                    _count({t: src[t] for t in piece}),
                    extra,
                )
            )
    return jobs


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
) -> dict[str, Any]:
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
        "est": round(subtest_seconds + JOB_OVERHEAD_SECONDS),
        "sources": sources,
        "placed": spec.placed,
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
