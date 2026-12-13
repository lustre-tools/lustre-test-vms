"""ltvm suite waits: where runs taken with --wait-census spent their time.

Reads the census each node logged (wait_census) beside the run's own
results, and splits each subtest's wall time three ways:

- sleep: covered by at least one logged `sleep` on any node (the union,
  so overlapping sleeps count once);
- other idle: not in a sleep, and every node used less than --idle-cpu
  CPUs in that second (a timeout in the kernel, a remote command);
- busy: the rest.

Subtest windows come from the suite log's banners (a whole-second
epoch) and results.yml's durations (whole seconds), so each is good to
about a second; the time outside every window is the run's setup and
cleanup, reported as "(outside subtests)".

Sleeps are then grouped by call site: the file and line that called
sleep, with the framework helpers above it.  A site in test-framework.sh
is a framework site, whose fix pays out in every subtest that reaches
it; the rest are test bodies, and `bash -c` strings (a do_facet command
run on the same node) where the stack ends at the process boundary.
"""

from __future__ import annotations

import argparse
import bisect
import json
import re
import statistics
import sys
from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from . import wait_census

FRAMEWORK_FILE = "test-framework.sh"
# The framework's subtest runner: a helper chain stops below these, so
# check_grant called from run_one is its own helper.
RUNNERS = {"run_one", "run_one_logged", "run_test", "run_test_filtered", "main"}
OUTSIDE = "(outside subtests)"

# `bash -c` strings the framework builds, by the helper that builds them:
# their sleeps have no stack, so the string names the helper.
COMMAND_HELPERS: list[tuple[re.Pattern[str], str]] = [
    (re.compile(r"^set -f; e=\S+\s+st\(\) \{"), "wait_import_state_cmd"),
]

# A wait whose length scales with a Lustre timeout is marked with it, so
# a short-timeouts profile can be priced.  First match wins; each entry
# is (label, functions in the stack, words in the call site's lines).
TUNABLES: list[tuple[str, re.Pattern[str], re.Pattern[str]]] = [
    (
        "eviction (ldlm_enqueue_min, lock callback)",
        re.compile(r"evict"),
        re.compile(r"evict|ldlm_enqueue_min|lock_timeout|lru_max_age"),
    ),
    (
        "adaptive timeouts (at_min, at_max)",
        re.compile(r"^$"),
        re.compile(r"\bat_(min|max|history)\b|\bAT_MAX\b"),
    ),
    (
        "recovery window (RECOVERY_TIMEOUT, max_recovery_time)",
        re.compile(r"recovery"),
        re.compile(r"recovery_time|RECOVERY_TIMEOUT|recovery_status"),
    ),
    (
        "reconnect (obd_timeout through the pinger and connect timeouts)",
        re.compile(
            r"import_state|reconnect|^clients?_up$|^all_mds_up$|osp_active"
            r"|osc_import"
        ),
        re.compile(r"^$"),
    ),
    (
        "obd_timeout (TIMEOUT)",
        re.compile(r"^$"),
        re.compile(r"\bTIMEOUT\b|obd_timeout|sys\.timeout|\btimeout\b"),
    ),
]


# -- intervals --------------------------------------------------------


class Spans:
    """Disjoint, sorted [lo, hi) intervals, with prefix sums."""

    def __init__(self, pairs: Iterable[tuple[float, float]] = ()) -> None:
        merged: list[list[float]] = []
        for lo, hi in sorted(p for p in pairs if p[1] > p[0]):
            if merged and lo <= merged[-1][1]:
                merged[-1][1] = max(merged[-1][1], hi)
            else:
                merged.append([lo, hi])
        self.lo = [m[0] for m in merged]
        self.hi = [m[1] for m in merged]
        self.cum = [0.0]
        for a, b in merged:
            self.cum.append(self.cum[-1] + b - a)

    def pairs(self) -> list[tuple[float, float]]:
        return list(zip(self.lo, self.hi))

    def _upto(self, t: float) -> float:
        """Length covered before *t*."""
        i = bisect.bisect_right(self.lo, t)
        if i == 0:
            return 0.0
        return self.cum[i - 1] + min(t, self.hi[i - 1]) - self.lo[i - 1]

    def length(self, lo: float, hi: float) -> float:
        if hi <= lo:
            return 0.0
        return max(0.0, self._upto(hi) - self._upto(lo))

    def intersect(self, other: Spans) -> Spans:
        out: list[tuple[float, float]] = []
        a, b = self.pairs(), other.pairs()
        i = j = 0
        while i < len(a) and j < len(b):
            lo = max(a[i][0], b[j][0])
            hi = min(a[i][1], b[j][1])
            if lo < hi:
                out.append((lo, hi))
            if a[i][1] < b[j][1]:
                i += 1
            else:
                j += 1
        return Spans(out)


# -- reading a run ----------------------------------------------------


@dataclass
class Frame:
    func: str
    file: str
    line: int


@dataclass
class Sleep:
    node: str
    t0: float
    t1: float
    rc: int
    args: str
    suite: str
    test: str
    pid: int
    frames: list[Frame]
    command: str

    @property
    def secs(self) -> float:
        return max(0.0, self.t1 - self.t0)


def parse_stack(text: str) -> list[Frame]:
    """func@file:line<func@file:line..., innermost first."""
    out = []
    for part in text.split("<") if text else []:
        func, _, where = part.partition("@")
        file, _, line = where.rpartition(":")
        try:
            n = int(line)
        except ValueError:
            n = 0
        out.append(Frame(func, file or "-", n))
    return out


def parse_sleeps(text: str, node: str) -> list[Sleep]:
    out = []
    for line in text.splitlines():
        f = line.split("\t")
        if len(f) < 9:
            continue
        try:
            t0, t1, rc, pid = float(f[0]), float(f[1]), int(f[2]), int(f[6])
        except ValueError:
            continue
        out.append(
            Sleep(
                node, t0, t1, rc, f[3], f[4], f[5], pid, parse_stack(f[7]), f[8]
            )
        )
    return out


def parse_cpu(text: str) -> tuple[int, list[tuple[float, float]]]:
    """(ncpu, [(time, busy CPUs over the interval ending then)])."""
    ncpu = 1
    prev: tuple[float, int, int] | None = None
    out: list[tuple[float, float]] = []
    for line in text.splitlines():
        if line.startswith("# ncpu"):
            try:
                ncpu = max(1, int(line.split()[2]))
            except (IndexError, ValueError):
                pass
            continue
        f = line.split()
        if len(f) < 9:
            continue
        try:
            t = float(f[0])
            v = [int(x) for x in f[1:9]]
        except ValueError:
            continue
        # user nice system idle iowait irq softirq steal: idle is the
        # 4th; iowait counts as work (the guest's disk is the host's).
        total, idle = sum(v), v[3]
        if prev is not None and t > prev[0] and total > prev[1]:
            busy = 1 - (idle - prev[2]) / (total - prev[1])
            out.append((t, max(0.0, busy) * ncpu))
        prev = (t, total, idle)
    return ncpu, out


def idle_spans(samples: list[tuple[float, float]], cpus: float) -> Spans:
    """Seconds in which the node used fewer than *cpus* CPUs."""
    pairs = []
    for (t_prev, _), (t, busy) in zip(samples, samples[1:]):
        if busy < cpus:
            pairs.append((t_prev, t))
    return Spans(pairs)


_BANNER = re.compile(r"^== (\S+) test (\S+): .*\((\d+)\)\s*$")


@dataclass
class Window:
    suite: str
    name: str
    lo: float
    hi: float
    status: str


@dataclass
class Run:
    path: Path
    run_id: str
    lo: float
    hi: float
    nodes: list[str]
    exec_node: str
    sleeps: list[Sleep]
    idle: Spans | None
    exec_cpu: list[tuple[float, float]]
    windows: list[Window]


def _read(path: Path) -> str:
    try:
        return path.read_text(errors="replace")
    except OSError:
        return ""


def windows_of(run: Path, hi: float) -> list[Window]:
    """Each subtest's [start, end) from the banners and results.yml."""
    from .suite_run import parse_results

    info: dict[tuple[str, str], tuple[int | None, str]] = {}
    for y in sorted(run.rglob("results.yml")):
        for s in parse_results(_read(y)):
            for t in s["subtests"]:
                try:
                    d: int | None = int(t.get("duration") or "")
                except ValueError:
                    d = None
                info[(s["name"], t["name"])] = (d, t.get("status") or "")
    starts: list[tuple[float, str, str]] = []
    for log in sorted(run.rglob("*.suite_log.*.log")):
        seen: set[tuple[str, str]] = set()
        for line in _read(log).splitlines():
            m = _BANNER.match(line)
            if not m:
                continue
            key = (m.group(1), "test_" + m.group(2))
            if key in seen:
                continue  # a repeat (ONLY_REPEAT): the first one counts
            seen.add(key)
            starts.append((float(m.group(3)), key[0], key[1]))
    starts.sort()
    out = []
    for i, (lo, suite, name) in enumerate(starts):
        nxt = starts[i + 1][0] if i + 1 < len(starts) else hi
        dur, status = info.get((suite, name), (None, ""))
        end = nxt if dur is None else min(lo + dur + 1, nxt)
        out.append(Window(suite, name, lo, max(lo, min(end, hi)), status))
    return out


def load_run(path: Path, idle_cpu: float) -> Run:
    waits = path / "waits"
    nodes = sorted(p.name for p in waits.iterdir() if p.is_dir())
    exec_node = next(
        (n for n in nodes if _read(waits / n / "role").strip() == "exec"),
        nodes[0] if nodes else "",
    )
    sleeps: list[Sleep] = []
    idle: Spans | None = None
    exec_cpu: list[tuple[float, float]] = []
    t_min, t_max = float("inf"), 0.0
    for n in nodes:
        sleeps += parse_sleeps(_read(waits / n / "sleeps.log"), n)
        _, samples = parse_cpu(_read(waits / n / "cpu.log"))
        if samples:
            t_min = min(t_min, samples[0][0])
            t_max = max(t_max, samples[-1][0])
            s = idle_spans(samples, idle_cpu)
            idle = s if idle is None else idle.intersect(s)
        if n == exec_node:
            exec_cpu = samples
    try:
        lo = float(_read(path / "started").strip())
    except ValueError:
        lo = t_min if t_min != float("inf") else 0.0
    try:
        hi = (path / "done").stat().st_mtime
    except OSError:
        hi = t_max or max((s.t1 for s in sleeps), default=lo)
    return Run(
        path,
        path.name,
        lo,
        hi,
        nodes,
        exec_node,
        sleeps,
        idle,
        exec_cpu,
        windows_of(path, hi),
    )


def find_runs(dirs: list[Path]) -> list[Path]:
    """Every collected census run under *dirs*."""
    found: set[Path] = set()
    for d in dirs:
        if (d / "waits").is_dir() and wait_census.enabled(d):
            found.add(d)
            continue
        for w in d.rglob("waits"):
            if w.is_dir() and wait_census.enabled(w.parent):
                found.add(w.parent)
    return sorted(found)


# -- splitting time ---------------------------------------------------


@dataclass
class Split:
    wall: float = 0.0
    sleep: float = 0.0
    idle: float = 0.0
    busy: float = 0.0
    cpu: float = 0.0  # CPU-seconds on the exec node
    sampled: float = 0.0  # seconds with a CPU sample

    def add(self, o: Split) -> None:
        for k in ("wall", "sleep", "idle", "busy", "cpu", "sampled"):
            setattr(self, k, getattr(self, k) + getattr(o, k))

    def as_dict(self) -> dict[str, float]:
        return {
            "wall": round(self.wall, 1),
            "sleep": round(self.sleep, 1),
            "other_idle": round(self.idle, 1),
            "busy": round(self.busy, 1),
            "exec_cpu_seconds": round(self.cpu, 1),
        }


def _cpu_in(samples: list[tuple[float, float]], lo: float, hi: float) -> float:
    total = 0.0
    for (tp, _), (t, busy) in zip(samples, samples[1:]):
        a, b = max(tp, lo), min(t, hi)
        if b > a:
            total += busy * (b - a)
    return total


def split(run: Run, sleeps: Spans, lo: float, hi: float) -> Split:
    wall = max(0.0, hi - lo)
    s = sleeps.length(lo, hi)
    if run.idle is not None:
        idle_all = run.idle.length(lo, hi)
        both = run.idle.intersect(sleeps).length(lo, hi)
        other = max(0.0, idle_all - both)
    else:
        other = 0.0
    return Split(
        wall=wall,
        sleep=s,
        idle=other,
        busy=max(0.0, wall - s - other),
        cpu=_cpu_in(run.exec_cpu, lo, hi),
    )


# -- call sites -------------------------------------------------------


def _norm_command(cmd: str) -> str:
    return re.sub(r"\s+", " ", cmd).strip()[:80]


def site_of(ev: Sleep) -> tuple[str, str, str, str]:
    """(kind, site, helper chain, helper) for one sleep.

    kind is framework, test or command; the chain is the framework
    functions from the one that slept outwards; the helper is the
    outermost of them, the one test code called."""
    fr = ev.frames
    if not fr or (fr[0].func == "main" and fr[0].file in ("-", "")):
        cmd = _norm_command(ev.command)
        helper = next((h for r, h in COMMAND_HELPERS if r.search(cmd)), "")
        return "command", "bash -c: " + cmd, helper, helper
    top = fr[0]
    site = f"{top.file}:{top.line}"
    chain: list[str] = []
    for f in fr:
        if f.file != FRAMEWORK_FILE or (chain and f.func in RUNNERS):
            break
        chain.append(f.func)
    if top.file == FRAMEWORK_FILE:
        return "framework", site, "<".join(chain), chain[-1]
    return "test", site, top.func, ""


class Source:
    """Lines of the Lustre tests directory, by file name."""

    def __init__(self, root: Path | None) -> None:
        self.root = root
        self.files: dict[str, list[str]] = {}

    def line(self, file: str, n: int) -> str:
        if self.root is None or n <= 0 or "/" in file:
            return ""
        if file not in self.files:
            self.files[file] = _read(self.root / file).splitlines()
        lines = self.files[file]
        return lines[n - 1].strip() if n <= len(lines) else ""


def tunable_of(ev: Sleep, src: Source) -> str:
    """Which timeout a sleep's length scales with, or ''."""
    funcs = [f.func for f in ev.frames] + [site_of(ev)[3]]
    text = [src.line(f.file, f.line) for f in ev.frames[:4]]
    text.append(ev.command)
    for label, fn_re, text_re in TUNABLES:
        if fn_re.pattern != "^$" and any(fn_re.search(f) for f in funcs):
            return label
        if text_re.pattern != "^$" and any(text_re.search(t) for t in text):
            return label
    return ""


@dataclass
class Site:
    kind: str
    site: str
    chain: str
    helper: str
    secs: list[float] = field(default_factory=list)
    asked: float = 0.0
    subtests: set[str] = field(default_factory=set)
    suites: set[str] = field(default_factory=set)
    nodes: set[str] = field(default_factory=set)
    tunable: str = ""
    text: str = ""
    # Seconds by suite, and by "<suite> (outside subtests)".
    by_suite: dict[str, float] = field(default_factory=dict)

    def row(self) -> dict[str, Any]:
        return {
            "kind": self.kind,
            "site": self.site,
            "chain": self.chain,
            "helper": self.helper,
            "calls": len(self.secs),
            "subtests": len(self.subtests),
            "suites": sorted(self.suites),
            "nodes": sorted(self.nodes),
            "seconds": round(sum(self.secs), 1),
            "median": round(statistics.median(self.secs), 2)
            if self.secs
            else 0,
            "asked": round(self.asked, 1),
            "tunable": self.tunable,
            "by_suite": {
                k: round(v, 1) for k, v in sorted(self.by_suite.items())
            },
            "line": self.text,
        }


def _asked(args: str) -> float:
    """Seconds a sleep's arguments ask for (5, 0.5, 2m, 1h)."""
    total = 0.0
    for w in args.split():
        m = re.fullmatch(r"(\d*\.?\d+)([smhd]?)", w)
        if m:
            mult = {"": 1, "s": 1, "m": 60, "h": 3600, "d": 86400}[m.group(2)]
            total += float(m.group(1)) * mult
    return total


def _subtest_at(run: Run, t: float) -> Window | None:
    starts = [w.lo for w in run.windows]
    i = bisect.bisect_right(starts, t) - 1
    if i >= 0 and run.windows[i].lo <= t < run.windows[i].hi:
        return run.windows[i]
    return None


# -- the report -------------------------------------------------------


def analyse(runs: list[Run], src: Source) -> dict[str, Any]:
    total = Split()
    by_suite: dict[str, Split] = defaultdict(Split)
    subtests: list[dict[str, Any]] = []
    sites: dict[tuple[str, str, str], Site] = {}
    run_rows = []
    for run in runs:
        spans = Spans((s.t0, s.t1) for s in run.sleeps)
        run_total = split(run, spans, run.lo, run.hi)
        total.add(run_total)
        covered = Split()
        suite_name = run.windows[0].suite if run.windows else run.run_id
        for w in run.windows:
            sp = split(run, spans, w.lo, w.hi)
            covered.add(sp)
            by_suite[w.suite].add(sp)
            subtests.append(
                {
                    "run": run.run_id,
                    "suite": w.suite,
                    "subtest": w.name,
                    "status": w.status,
                    **sp.as_dict(),
                }
            )
        outside = Split()
        outside.add(run_total)
        for k in ("wall", "sleep", "idle", "busy", "cpu"):
            setattr(
                outside, k, max(0.0, getattr(outside, k) - getattr(covered, k))
            )
        by_suite[f"{suite_name} {OUTSIDE}"].add(outside)
        run_rows.append(
            {
                "run": run.run_id,
                "path": str(run.path),
                "nodes": run.nodes,
                "exec_node": run.exec_node,
                "sleep_calls": len(run.sleeps),
                **run_total.as_dict(),
            }
        )
        for ev in run.sleeps:
            kind, site, chain, helper = site_of(ev)
            key = (kind, site, chain)
            s = sites.get(key)
            if s is None:
                s = sites[key] = Site(kind, site, chain, helper)
                s.tunable = tunable_of(ev, src)
                if ev.frames and kind != "command":
                    s.text = src.line(ev.frames[0].file, ev.frames[0].line)
            s.secs.append(ev.secs)
            s.asked += _asked(ev.args)
            hit = _subtest_at(run, ev.t0)
            # auster's own setup runs with TESTSUITE=auster.
            own = ev.suite if ev.suite not in ("", "auster") else ""
            suite = hit.suite if hit else (own or suite_name)
            test = ev.test or (hit.name if hit else "")
            bucket = suite if hit else f"{suite} {OUTSIDE}"
            s.subtests.add(f"{suite} {test}" if test and hit else bucket)
            s.suites.add(suite)
            s.by_suite[bucket] = s.by_suite.get(bucket, 0.0) + ev.secs
            s.nodes.add(ev.node)
    site_rows = sorted(
        (s.row() for s in sites.values()), key=lambda r: -r["seconds"]
    )
    helpers: dict[str, dict[str, Any]] = {}
    for s in sites.values():
        if s.kind != "framework":
            continue
        h = helpers.setdefault(
            s.helper,
            {
                "helper": s.helper,
                "calls": 0,
                "seconds": 0.0,
                "sites": 0,
                "subtests": set(),
                "tunable": s.tunable,
            },
        )
        h["calls"] += len(s.secs)
        h["seconds"] += sum(s.secs)
        h["sites"] += 1
        h["subtests"] |= s.subtests
    helper_rows = sorted(
        (
            {
                **h,
                "seconds": round(h["seconds"], 1),
                "subtests": len(h["subtests"]),
            }
            for h in helpers.values()
        ),
        key=lambda r: -r["seconds"],
    )
    tunables: dict[str, float] = defaultdict(float)
    for s in sites.values():
        tunables[s.tunable or "(fixed, or not a timeout)"] += sum(s.secs)
    by_kind: dict[str, float] = defaultdict(float)
    for s in sites.values():
        by_kind[s.kind] += sum(s.secs)
    return {
        "runs": run_rows,
        "total": total.as_dict(),
        "suites": {k: v.as_dict() for k, v in sorted(by_suite.items())},
        "subtests": subtests,
        "sites": site_rows,
        "helpers": helper_rows,
        "sleep_by_kind": {k: round(v, 1) for k, v in by_kind.items()},
        "sleep_by_tunable": {k: round(v, 1) for k, v in tunables.items()},
    }


def _h(secs: float) -> str:
    return f"{secs / 3600:.2f}"


def _pct(part: float, whole: float) -> str:
    return f"{100 * part / whole:.0f}%" if whole else "-"


def print_report(rep: dict[str, Any], top: int) -> None:
    t = rep["total"]
    w = t["wall"]
    print(
        f"{len(rep['runs'])} run(s), {_h(w)} h of wall time: "
        f"{_pct(t['sleep'], w)} in sleeps ({_h(t['sleep'])} h), "
        f"{_pct(t['other_idle'], w)} other idle ({_h(t['other_idle'])} h), "
        f"{_pct(t['busy'], w)} busy ({_h(t['busy'])} h)"
    )
    print("\nBy suite (hours; outside subtests is setup and cleanup)")
    print(f"  {'suite':<42} {'wall':>6} {'sleep':>6} {'idle':>6} {'busy':>6}")
    for name, s in rep["suites"].items():
        print(
            f"  {name:<42} {_h(s['wall']):>6} {_h(s['sleep']):>6} "
            f"{_h(s['other_idle']):>6} {_h(s['busy']):>6}"
        )
    print("\nSubtests waiting longest (seconds: sleep + other idle)")
    print(f"  {'subtest':<32} {'wall':>6} {'sleep':>6} {'idle':>6} {'busy':>6}")
    rows = sorted(
        rep["subtests"], key=lambda r: -(r["sleep"] + r["other_idle"])
    )[:top]
    for r in rows:
        name = f"{r['suite']} {r['subtest'].removeprefix('test_')}"
        print(
            f"  {name:<32} {r['wall']:>6.0f} {r['sleep']:>6.0f} "
            f"{r['other_idle']:>6.0f} {r['busy']:>6.0f}"
        )
    print("\nFramework helpers that slept (hours over all their sites)")
    print(f"  {'helper':<34} {'hours':>6} {'calls':>7} {'subtests':>8}")
    for h in rep["helpers"][:top]:
        print(
            f"  {h['helper']:<34} {_h(h['seconds']):>6} {h['calls']:>7} "
            f"{h['subtests']:>8}"
        )
    for kind, title in (
        ("framework", "Framework call sites"),
        ("test", "Test-body call sites"),
        ("command", "bash -c commands (no stack past the process)"),
    ):
        rows = [r for r in rep["sites"] if r["kind"] == kind][:top]
        if not rows:
            continue
        print(f"\n{title} (sleep seconds; median per call)")
        for r in rows:
            where = r["site"] + (f" {r['chain']}" if r["chain"] else "")
            print(
                f"  {r['seconds']:>8.0f} s {r['calls']:>6} calls "
                f"{r['subtests']:>4} subtests  med {r['median']:>6.2f}  {where}"
            )
            extra = [x for x in (r["tunable"], r["line"][:90]) if x]
            if extra:
                print(f"  {'':>8}   {' | '.join(extra)}")
    print("\nSleep time by the timeout it scales with (hours)")
    for k, v in sorted(rep["sleep_by_tunable"].items(), key=lambda kv: -kv[1]):
        print(f"  {_h(v):>6}  {k}")


def cmd_suite_waits(args: argparse.Namespace) -> int:
    dirs = [Path(d).expanduser() for d in args.dirs]
    paths = find_runs(dirs)
    if not paths:
        print(
            "no runs with a wait census under "
            + ", ".join(str(d) for d in dirs)
            + " (run them with --wait-census)",
            file=sys.stderr,
        )
        return 1
    runs = [load_run(p, args.idle_cpu) for p in paths]
    src = Source(Path(args.source).expanduser() if args.source else None)
    rep = analyse(runs, src)
    if args.output:
        Path(args.output).write_text(json.dumps(rep, indent=1) + "\n")
    if getattr(args, "json", False):
        print(json.dumps(rep, indent=1))
    else:
        print_report(rep, args.top)
    return 0
