"""ltvm bisect: find the commit that broke a test, several commits a round.

`git bisect` tests one commit at a time.  With VMs to spare, testing N
commits a round cuts the range N + 1 ways: an 8 way split finds the
culprit among 3,000 commits in about 4 rounds where halving takes 12.

Each round (bisect_search picks the commits):

- the commits are spread over the hosts (``--host``, this one by
  default) by their VM slots, a commit's runs all on one host so it is
  built once;
- on each host every commit is checked out in a worktree of its own and
  built (bisect_hosts), the builds in parallel;
- each commit that built gets its runs as jobs of one `ltvm suite
  queue` per host, a shape per commit that carries its tree, so the
  queue's admission, disk floor, memory watcher, fair share, crash
  capture and inputs.json apply as to any queue;
- each run is judged on the decisive subtests (``--judge``, else
  ``--only``) into one outcome (bisect_search: pass, fail, skip,
  missing, infra), and the round's results narrow the range.

The first round also runs the good and bad endpoints, as many times as
any other verdict needs: a test that fails on the good commit, or passes
on the bad one, stops the bisect before any later verdict leans on it.

Everything goes in the bisect directory: bisect.json (the state,
rewritten on every change; ``ltvm bisect resume`` reads it), bisect.log,
builds/<commit>.log, rounds/<n>/<host>/ (each host's queue, as `suite
queue` leaves it, fetched back from a remote host) and report.json.  A
resumed bisect neither rebuilds nor reruns a commit already decided:
every run's outcome is kept, and the verdicts are recomputed from them.
"""

from __future__ import annotations

import argparse
import contextlib
import json
import math
import os
import secrets
import shlex
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any

from . import (
    bisect_hosts,
    queue_base,
    queue_command,
    run_end,
    suite_plan,
    suite_run,
    suite_schedule,
    suite_shape,
)
from .bisect_hosts import Git, Host, HostError
from .bisect_search import (
    FAIL,
    INFRA,
    MISSING,
    PASS,
    SKIP,
    CommitSearch,
    Policy,
    Tally,
    confidence_line,
)
from .processes import die
from .queue_job import Job, dumps, read_state
from .queue_plan import plan_timewarp, plan_timewarp_only
from .vm_state import EXIT_ERROR, EXIT_OK

STATE = "bisect.json"
# What its queues take of it as it is.
TIMEWARP = ("timewarp", "timewarp_budget")
# The state's layout and the rules its runs were judged and counted by.
# A bisect started under other rules is not resumed under these.
STATE_VERSION = 2
LOG = "bisect.log"
REPORT = "report.json"
LOCK = ".runner.lock"
DEFAULT_WAYS = 4
DEFAULT_PREFIX = "ltvmb"
# A job's estimate, for the queue's job limit (4x, at least an hour
# more) when --job-timeout is not given.
DEFAULT_EST = 600
POLL_S = 30
# A queue whose runner has not taken its lock this long after it was
# started is dead.
START_GRACE_S = 90
# Polls of a host that fail in a row, and copies of its queue, before
# the round is left open for resume.
POLL_FAILURES = 10
COPY_TRIES = 3
MAX_RELAUNCH = 3
SCRIPT_SUITE = "ltvm-bisect"
# The skip the generated suite reports when the script did not reach the
# guest: infrastructure, not the commit.
SCRIPT_MISSING = "ltvm bisect: the script is not installed"
SCRIPT_FILE = "ltvm-bisect-script"
# Exit status of a --script that cannot test the commit (git bisect's).
SCRIPT_SKIP_RC = 125
EXIT_STOPPED = 3
EXIT_AMBIGUOUS = 4


class QueueLost(Exception):
    """A host's queue could not be followed or copied back: the round
    is left open for resume, not judged on what is missing."""


class Stopped(KeyboardInterrupt):
    pass


def _on_sigterm(signum: int, frame: Any) -> None:
    raise Stopped()


def now() -> float:
    return time.time()


def _fmt(seconds: float | None) -> str:
    return queue_base._fmt(seconds)


def short(sha: str) -> str:
    return sha[:12]


# -- judging a queue's runs ---------------------------------------------


def matches(name: str, word: str, exact: bool = False) -> bool:
    """Whether result row *name* is subtest *word*: the name itself, or
    (unless *exact*) a lettered subtest of a bare number or one within a
    span (60-70), as ONLY selects them."""
    if exact:
        return name == word
    return bool(suite_plan.framework_only([name], word))


def suite_blocks(dest: Path, suite: str | None) -> list[dict[str, Any]]:
    """The run's results for *suite* (every suite when None): another
    suite's block (an inner auster, a stray results.yml) is not this
    run's evidence."""
    out: list[dict[str, Any]] = []
    if not dest.is_dir():
        return out
    for p in suite_run._results_files(dest):
        for s in suite_run.read_results(p):
            if suite is None or s.get("name") == suite:
                out.append(s)
    return out


def framework_state(blocks: list[dict[str, Any]]) -> tuple[str | None, str]:
    """The setup step's status (None when there is no setup row) and the
    suite's own status ("" until the suite writes one at its end)."""
    setup: str | None = None
    status = ""
    for s in blocks:
        if s.get("status") in STATUSES:
            status = str(s["status"])
        for t in s["subtests"]:
            if suite_plan.subtest_name(t["name"]) == "setup":
                setup = str(t.get("status") or "")
    return setup, status


# What test-framework writes as a subtest's status; anything else (none,
# or a line cut short) means the subtest did not finish.
STATUSES = ("PASS", "FAIL", "SKIP")
VERDICTS = ("done", "crash", "timeout", "skip", "setup-fail")


def _stopped_in(
    dest: Path,
    att: dict[str, Any],
    suite: str | None,
    rows: list[dict[str, Any]],
    iterations: int,
) -> str | None:
    """The subtest that the run was in when it broke off."""
    return run_end.look(
        run_end.logs(dest, str(att.get("run_id") or "")),
        suite,
        [(r["name"], r.get("status")) for r in rows if not r.get("within")],
        iterations,
    ).stopped_in


def judge_attempt(
    qdir: Path,
    att: dict[str, Any],
    decisive: list[str],
    setup_fail_is_bad: bool = False,
    iterations: int = 1,
    suite: str | None = None,
    exact: bool = False,
) -> dict[str, Any]:
    """One attempt of a job, judged on the *decisive* subtests (a bare
    number stands for each of its lettered subtests, a span for each
    subtest in it): its outcome and why.  A pass needs every one of them
    passed in each of *iterations* and the suite to have ended."""
    verdict = str(att.get("verdict") or "")
    dest = qdir / str(att.get("dest") or "")
    out: dict[str, Any] = {"verdict": verdict, "dest": str(dest)}
    if att.get("collected") is False or not verdict:
        # Not copied whole: what is there may be cut short.
        why = verdict or "unrun"
        if att.get("collected") is False:
            why += ", and its results were not copied"
        out.update(outcome=INFRA, why=f"the run ended {why}")
        return out
    blocks = suite_blocks(dest, suite)
    rows: list[dict[str, Any]] = []
    every: list[dict[str, Any]] = []
    for s in blocks:
        for t in s["subtests"]:
            name = suite_plan.subtest_name(t["name"])
            every.append({**t, "name": name})
            if any(matches(name, w, exact) for w in decisive):
                rows.append({**t, "name": name})
    failed = [r for r in rows if r.get("status") == "FAIL"]
    if failed and (verdict in VERDICTS or att.get("collected") is True):
        # A failure the test wrote down stands, however the run ended,
        # once its results are known to be this attempt's.
        out.update(outcome=FAIL)
        out["why"] = "; ".join(
            f"{r['name']}: {r.get('error') or r.get('status')}" for r in failed
        )[:300]
        return out
    if verdict not in VERDICTS:
        out.update(outcome=INFRA, why=f"the run ended {verdict}")
        return out
    crashed = bool(att.get("rebooted")) or verdict in ("crash", "timeout")
    how = "crashed" if verdict != "timeout" else "hung past the job limit"
    unfinished = [r for r in rows if r.get("status") not in STATUSES]
    if crashed:
        # An earlier ltvm did not record it for a bisect's job.
        inside = att.get("interrupted") or _stopped_in(
            dest, att, suite, every, iterations
        )
        culprits = [inside] if inside else []
        # One of a suite that runs inside that subtest may decide.
        culprits += [
            r["name"]
            for r in unfinished
            if suite_plan.subtest_name(r.get("within") or "") == inside
        ]
        for name in culprits:
            if any(matches(name, w, exact) for w in decisive):
                out.update(outcome=FAIL, crash=True)
                out["why"] = f"the guest {how} during {name}"
                return out
    if verdict == "skip":
        out.update(outcome=SKIP, why="the suite skipped itself")
        return out
    setup, status = framework_state(blocks)
    ended = bool(status)
    if verdict == "setup-fail":
        if setup == "PASS" and ended and not rows:
            # The suite set up and ran none of them: ONLY named nothing
            # that exists at this commit.
            out.update(
                outcome=MISSING,
                why=f"no result for {' '.join(decisive)} (not at this commit?)",
            )
            return out
        if setup_fail_is_bad and setup != "PASS" and not rows:
            # Its setup step failed, or the mount failed before the
            # suite could write one.
            out.update(outcome=FAIL, why="the suite's setup failed")
            return out
        out.update(
            outcome=INFRA,
            why="auster's setup failed"
            + (" (its setup step failed)" if setup == "FAIL" else ""),
        )
        return out
    if verdict != "done":
        out.update(outcome=INFRA, why=f"the run ended {verdict}")
        return out
    if unfinished:
        out.update(
            outcome=INFRA,
            why=f"{unfinished[0]['name']} has no status in a finished run",
        )
        return out
    if not ended:
        out.update(outcome=INFRA, why="the suite did not write its status")
        return out
    if status == "FAIL" and not any(r.get("status") == "FAIL" for r in every):
        # The suite failed with no subtest failed: it stopped part way.
        out.update(outcome=INFRA, why="the suite failed with no failed subtest")
        return out
    absent = [
        w
        for w in decisive
        if not any(matches(r["name"], w, exact) for r in rows)
    ]
    if absent:
        out.update(
            outcome=MISSING,
            why=f"no result for {' '.join(absent)} (not at this commit?)",
        )
        return out
    skipped = [r for r in rows if r.get("status") == "SKIP"]
    if any(SCRIPT_MISSING in str(r.get("error") or "") for r in skipped):
        out.update(outcome=INFRA, why="the --script was not installed")
        return out
    if skipped:
        out.update(
            outcome=SKIP,
            why="; ".join(
                f"{r['name']}: {r.get('error') or 'skipped'}" for r in skipped
            )[:300],
        )
        return out
    counts: dict[str, int] = {}
    for r in rows:
        counts[r["name"]] = counts.get(r["name"], 0) + 1
    short_of = [n for n, k in counts.items() if k < max(1, iterations)]
    if short_of:
        out.update(
            outcome=INFRA,
            why=f"{short_of[0]} ran {counts[short_of[0]]} of "
            f"{iterations} iterations",
        )
        return out
    out.update(outcome=PASS)
    return out


def judge_queue(
    qdir: Path,
    decisive: list[str],
    setup_fail_is_bad: bool = False,
    iterations: int = 1,
    exact: bool = False,
) -> list[dict[str, Any]]:
    """Every run of a finished (or given up) queue: one record per job,
    from its last attempt that was not evicted; a job never run is
    infrastructure."""
    try:
        state = read_state(qdir / queue_base.STATE)
    except (OSError, ValueError):
        return []
    out: list[dict[str, Any]] = []
    jobs: list[Job] = state.get("jobs") or []
    for job in jobs:
        ours = job.bisect or {}
        commit = ours.get("commit")
        if not commit:
            continue
        atts = [a for a in job.attempts if a.get("verdict") != "evicted"]
        done = [a for a in atts if a.get("verdict")]
        if not done:
            rec: dict[str, Any] = {
                "outcome": INFRA,
                "why": f"never ran (job {job.state})",
                "verdict": None,
                "dest": None,
            }
        else:
            rec = judge_attempt(
                qdir,
                done[-1],
                decisive,
                setup_fail_is_bad,
                iterations,
                job.suite,
                exact,
            )
        rec["commit"] = commit
        if ours.get("case"):
            rec["case"] = ours["case"]
        rec["job"] = job.id
        out.append(rec)
    return out


# -- the generated suite for --script ------------------------------------

SCRIPT_SUITE_TEXT = """#!/bin/bash
# Written by ltvm bisect: runs the bisect's --script as subtest 1.
LUSTRE=${LUSTRE:-$(dirname $0)/..}
. $LUSTRE/tests/test-framework.sh
init_test_env "$@"
init_logging
build_test_filter
check_and_setup_lustre

test_1() {
	local rc=0

	[[ -f $LUSTRE/tests/%(file)s ]] || skip "%(missing)s"
	bash $LUSTRE/tests/%(file)s || rc=$?
	(( rc == 0 )) && return 0
	(( rc == %(skip)d )) && skip "the script exited %(skip)d"
	error "the script exited $rc"
}
run_test 1 "ltvm bisect --script"

if declare -F complete_test >/dev/null; then
	complete_test $SECONDS
else
	complete $SECONDS
fi
check_and_cleanup_lustre
exit_status
"""


def install_script(host: Host, tree: str, script: str) -> None:
    """Put the --script and the suite that runs it into every staging
    of *tree*, after its build: deploy ships the staging whole."""
    suite = SCRIPT_SUITE_TEXT % {
        "file": SCRIPT_FILE,
        "skip": SCRIPT_SKIP_RC,
        "missing": SCRIPT_MISSING,
    }
    t = shlex.quote(tree)
    found = host.sh(
        f"find {t}/.ltvm-staging -mindepth 7 -maxdepth 7 -type d "
        r"\( -path '*/usr/lib64/lustre/tests' -o -path '*/usr/lib/lustre/tests' \)",
        timeout=120,
    ).split()
    if not found:
        raise HostError(f"{host.name}: no staging under {tree}")
    for d in found:
        q = shlex.quote(d)
        for name, text, mode in (
            (f"{SCRIPT_SUITE}.sh", suite, "755"),
            (SCRIPT_FILE, script, "755"),
        ):
            host.sh(
                f"cat > {q}/{name} <<'LTVM_BISECT_EOF'\n{text}\n"
                f"LTVM_BISECT_EOF\nchmod {mode} {q}/{name} && "
                f"test -s {q}/{name}",
                timeout=120,
            )


# -- the run --------------------------------------------------------------


class Bisect:
    """The state, the rounds and the hosts.  One lock guards the state;
    every change is saved before it is acted on."""

    def __init__(self, bdir: Path, state: dict[str, Any], use_json: bool):
        self.bdir = bdir
        self.state = state
        self.use_json = use_json
        self.files = queue_base.RunnerFiles(bdir, LOG, use_json)
        self.lock = self.files.lock
        self.hosts = [Host.from_dict(h) for h in state["hosts"]]
        self.gits = {
            h.name: Git(h, Path(state["repo"]), bdir) for h in self.hosts
        }
        self.sleep = time.sleep
        self.stopping = False
        # The notes already logged, so each is said once a runner.
        self.noted: set[str] = set()
        # Rounds judged before this runner: a resume tries every host
        # again.
        self.judged_before = sum(
            1 for r in state.get("rounds") or [] if r.get("judged")
        )

    @property
    def cfg(self) -> dict[str, Any]:
        c: dict[str, Any] = self.state["config"]
        return c

    def log(self, msg: str) -> None:
        self.files.log(msg)

    def save(self) -> bool:
        with self.lock:
            return self.files.write(STATE, json.dumps(self.state, indent=1))

    # -- verdicts

    def policy(self) -> Policy:
        return Policy.from_dict(self.cfg["policy"])

    def tallies(self) -> dict[str, Tally]:
        """Each commit's tally, recomputed from every build and run kept."""
        out: dict[str, Tally] = {}
        for sha, b in (self.state.get("builds") or {}).items():
            t = out.setdefault(sha, Tally())
            if b.get("ok"):
                t.build = "ok"
            elif b.get("kind", bisect_hosts.CODE) == bisect_hosts.CODE:
                t.build = "failed"
        for r in self.state.get("runs") or []:
            out.setdefault(r["commit"], Tally()).add(
                r["outcome"],
                crash=bool(r.get("crash")),
                reason=r.get("why"),
            )
        return out

    def search(self) -> CommitSearch:
        return CommitSearch(
            self.state["commits"],
            self.policy(),
            self.tallies(),
            check_ends=bool(self.cfg.get("check_ends", True)),
        )

    # -- the rounds

    def run(self) -> int:
        if not self.save():
            self.log("nothing is started without a record of it")
            return EXIT_ERROR
        while not self.stopping:
            rnd = self.current_round()
            if rnd is None:
                search = self.search()
                plan = search.next_round(int(self.cfg["ways"]))
                if not plan:
                    break
                rnd = self.new_round(search, plan)
            if not self.run_round(rnd):
                return self.held()
        return self.finish()

    def held(self) -> int:
        """A round could not be finished: keep it, and everything it
        needs, for resume."""
        self.save()
        self.log(
            "round left open (its queues or results could not be reached); "
            f"continue with: ltvm bisect resume {self.bdir}"
        )
        return EXIT_ERROR

    def current_round(self) -> dict[str, Any] | None:
        rounds = self.state["rounds"]
        if rounds and not rounds[-1].get("judged"):
            r: dict[str, Any] = rounds[-1]
            return r
        return None

    def new_round(
        self, search: CommitSearch, plan: dict[int, int]
    ) -> dict[str, Any]:
        n = len(self.state["rounds"]) + 1
        commits = self.state["commits"]
        want = {commits[i]: runs for i, runs in plan.items()}
        hosts = self.assign(want)
        b = search.bounds()
        rnd: dict[str, Any] = {
            "n": n,
            "started": now(),
            "ended": None,
            "range": [commits[b.lo], commits[b.hi], b.hi - b.lo - 1],
            "runs": want,
            "hosts": hosts,
            "queues": {},
            "judged": False,
        }
        with self.lock:
            self.state["rounds"].append(rnd)
            self.save()
        where = "; ".join(
            f"{h}: {' '.join(short(s) for s in shas)}"
            for h, shas in hosts.items()
            if shas
        )
        self.log(
            f"round {n}: {b.hi - b.lo - 1} commits between "
            f"{short(commits[b.lo])} and {short(commits[b.hi])}; testing "
            f"{len(want)} ({sum(want.values())} runs): {where}"
        )
        return rnd

    def lost_hosts(self) -> set[str]:
        """The hosts where no run of their last round finished on a VM;
        none when that is all of them.  A run whose setup failed counts
        as finished: the commit may not mount."""
        last: dict[str, tuple[int, bool]] = {}
        for r in self.state["runs"]:
            n = r["round"]
            if n <= self.judged_before:
                continue
            seen, ran = last.get(r["host"], (0, False))
            if n > seen:
                ran = False
            ran = ran or r["outcome"] != INFRA or r.get("verdict") in VERDICTS
            last[r["host"]] = (n, ran)
        lost = {h for h, (_, ran) in last.items() if not ran}
        return lost if len(lost) < len(self.hosts) else set()

    def assign(self, want: dict[str, int]) -> dict[str, list[str]]:
        """Spread the commits over the hosts by VM slots, keeping a
        commit on the host that built it before, and giving none to a
        host that loses its runs."""
        lost = self.lost_hosts()
        for name in sorted(lost):
            self.note_once(
                f"{name}: gets no more commits (no run of its last round "
                "finished on a VM); a resume tries it again"
            )
        load = {h.name: 0.0 for h in self.hosts if h.name not in lost}
        slots = {h.name: h.vms for h in self.hosts}
        out: dict[str, list[str]] = {h.name: [] for h in self.hosts}
        builds = self.state.get("builds") or {}
        for sha, runs in sorted(want.items(), key=lambda kv: -kv[1]):
            prev = (builds.get(sha) or {}).get("host")
            if prev in load and (builds.get(sha) or {}).get("ok"):
                name = prev
            else:
                name = min(load, key=lambda h: (load[h] + runs) / slots[h])
            out[name].append(sha)
            load[name] += runs
        return out

    def run_round(self, rnd: dict[str, Any]) -> bool:
        """Build, run and judge a round.  False when a host's queue was
        lost track of: the round stays open."""
        threads = []
        errors: list[str] = []
        lost: list[str] = []
        for h in self.hosts:
            shas = rnd["hosts"].get(h.name) or []
            if not shas:
                continue

            def go(h: Host = h, shas: list[str] = shas) -> None:
                try:
                    self.host_round(h, rnd, shas)
                except QueueLost as e:
                    lost.append(f"{h.name}: {e}")
                    self.log(f"{h.name}: round {rnd['n']}: {e}")
                except Exception as e:  # noqa: BLE001
                    # Before its queue started: what it was to run is
                    # charged to infrastructure.
                    errors.append(f"{h.name}: {e}")
                    self.log(f"{h.name}: round {rnd['n']}: {e}")

            t = threading.Thread(target=go, name=h.name, daemon=True)
            threads.append(t)
            t.start()
        for t in threads:
            while t.is_alive():
                t.join(1)
        if self.stopping:
            return True
        if lost:
            return False
        self.judge_round(rnd, errors)
        return True

    def host_round(self, h: Host, rnd: dict[str, Any], shas: list[str]) -> None:
        q = rnd["queues"].get(h.name)
        if q is None or not q.get("qdir") and not q.get("skipped"):
            built = self.build_all(h, rnd, self.to_build(h, rnd, shas))
            if not built:
                self.log(f"{h.name}: nothing built; no runs")
                with self.lock:
                    rnd["queues"][h.name] = {"skipped": True}
                    self.save()
                return
            q = self.start_round_queue(h, rnd, built)
        if q.get("skipped"):
            return
        self.follow_queue(h, rnd, q)

    # -- building

    def to_build(
        self, h: Host, rnd: dict[str, Any], units: list[str]
    ) -> list[str]:
        """The commits *h* builds for the round's *units* (its commits)."""
        return units

    def build_key(self, h: Host, sha: str) -> str:
        """Where a build is kept in the state: a commit is built on one
        host."""
        return sha

    def worktree_for(self, h: Host, sha: str, taken: set[str]) -> str:
        """The worktree *sha* builds in on *h*: the one holding it
        already, else the free one holding the commit nearest it (the
        least to rebuild), else a new one."""
        with self.lock:
            wts: dict[str, str | None] = self.state["worktrees"].setdefault(
                h.name, {}
            )
            for path, held in wts.items():
                if held == sha and path not in taken:
                    taken.add(path)
                    return path
            order = {s: i for i, s in enumerate(self.state["commits"])}
            free = [p for p in wts if p not in taken]
            if free:
                path = min(
                    free,
                    key=lambda p: abs(
                        order.get(wts[p] or "", -(10**9)) - order[sha]
                    ),
                )
            else:
                path = self.new_worktree_path(h, len(wts))
            wts[path] = None
            taken.add(path)
            self.save()
            return path

    def new_worktree_path(self, h: Host, n: int) -> str:
        """A path for a new worktree that nothing holds yet."""
        bid = self.state["id"]
        known = set(self.state["worktrees"].get(h.name) or {})
        if h.remote:
            base = h.work_dir(bid, self.bdir)
            pattern = f"{base}/wt-{{}}"
        else:
            root = Path(
                self.cfg.get("worktree_dir") or Path(self.state["repo"]).parent
            )
            pattern = str(root / f"wt-bisect-{bid}-{{}}")
        k = n + 1
        while True:
            path = pattern.format(k)
            if path not in known and not self.gits[h.name].exists(path):
                return path
            k += 1

    def build_all(
        self, h: Host, rnd: dict[str, Any], shas: list[str]
    ) -> dict[str, str]:
        """Check out and build each of *shas* on *h*, at most h.builds at
        once; the trees of those that built."""
        self.gits[h.name].ensure(shas)
        taken: set[str] = set()
        trees = {sha: self.worktree_for(h, sha, taken) for sha in shas}
        sem = threading.Semaphore(h.builds)
        built: dict[str, str] = {}

        def one(sha: str) -> None:
            try:
                one_build(sha)
            except Exception as e:  # noqa: BLE001
                # Charged to the host by judge_round, with the cause.
                self.log(f"{h.name}: {short(sha)}: {e}")
                with self.lock:
                    rnd.setdefault("build_errors", {})[
                        self.build_key(h, sha)
                    ] = str(e)[:300]
                    self.save()

        def one_build(sha: str) -> None:
            tree = trees[sha]
            key = self.build_key(h, sha)
            prev = self.state["builds"].get(key) or {}
            if (
                prev.get("host") == h.name
                and prev.get("tree") == tree
                and self.state["worktrees"][h.name].get(tree) == sha
                and (prev.get("round") == rnd["n"] or prev.get("ok"))
                and (not prev.get("ok") or self.gits[h.name].holds(tree, sha))
            ):
                # Built in this round before a resume, or built before
                # and still checked out there, unchanged.
                if prev.get("ok"):
                    built[sha] = tree
                return
            log = self.bdir / "builds" / f"{short(sha)}.{h.name}.log"
            log.parent.mkdir(parents=True, exist_ok=True)
            start = log.stat().st_size if log.exists() else 0
            took = 0.0
            with sem:
                if self.stopping:
                    return
                try:
                    self.gits[h.name].worktree(tree, sha)
                    with self.lock:
                        self.state["worktrees"][h.name][tree] = sha
                        self.save()
                    self.log(f"{h.name}: building {short(sha)} in {tree}")
                    ok, took = bisect_hosts.build(
                        h,
                        tree,
                        log,
                        self.cfg.get("target"),
                        self.cfg.get("kernel"),
                        bool(self.cfg.get("zfs")),
                        self.cfg.get("configure"),
                    )
                    if ok and self.cfg.get("script") is not None:
                        install_script(h, tree, self.cfg["script"])
                except Exception as e:  # noqa: BLE001
                    with open(log, "a") as f:
                        f.write(f"ltvm bisect: {e}\n")
                    ok = False
            kind = bisect_hosts.BUILT
            if not ok:
                try:
                    with open(log, errors="replace") as f:
                        f.seek(start)
                        text = f.read()
                except OSError:
                    text = ""
                kind = bisect_hosts.build_failure(text)
            self.log(
                f"{h.name}: {short(sha)} "
                + (
                    "built"
                    if ok
                    else "did not build"
                    + (
                        ""
                        if kind == bisect_hosts.CODE
                        else " (the host's doing, not the code's)"
                    )
                    + f"; see {log}"
                )
                + f" in {_fmt(took)}"
            )
            with self.lock:
                self.state["builds"][key] = {
                    "host": h.name,
                    "ok": ok,
                    "kind": kind,
                    "seconds": round(took, 1),
                    "log": str(log),
                    "tree": tree,
                    "round": rnd["n"],
                }
                rnd.setdefault("build_seconds", {})[key] = round(took, 1)
                self.save()
            if ok:
                built[sha] = tree

        threads = [
            threading.Thread(target=one, args=(s,), daemon=True) for s in shas
        ]
        for t in threads:
            t.start()
        for t in threads:
            while t.is_alive():
                t.join(1)
        return built

    # -- the queue

    def queue_units(
        self, h: Host, rnd: dict[str, Any], built: dict[str, str]
    ) -> list[dict[str, Any]]:
        """What the host's queue runs this round: per commit that built,
        its runs of the test on its own tree."""
        return [
            {
                "id": short(sha),
                "tree": tree,
                "only": list(self.cfg["only"]),
                "runs": int(rnd["runs"][sha]),
                "bisect": {"commit": sha},
            }
            for sha, tree in built.items()
        ]

    def snapshot_refusal(self, h: Host) -> str | None:
        """Why the runs on *h* cannot start from a memory snapshot of
        their machine's first mount, or None when they can.  A restore
        brings back the mount as it was before any run, so it stands in
        for a fresh VM; runs that may share a VM have none to stand in
        for."""
        c = self.cfg
        if not c.get("snapshots"):
            return "--no-snapshots"
        if not c.get("fresh_vm"):
            return "runs may share a VM"
        why = suite_shape.snapshot_shape_refusal(
            {"keep_mounted": True},
            c["shape"],
        )
        if why:
            return why
        if not h.remote:
            from .mem_snapshot import host_problems

            problems = host_problems()
            if problems:
                return problems[0]
        return None

    def note_once(self, msg: str) -> None:
        if msg not in self.noted:
            self.noted.add(msg)
            self.log(msg)

    def make_queue(
        self, h: Host, rnd: dict[str, Any], built: dict[str, str]
    ) -> tuple[dict[str, Any], str]:
        """The queue.json for the round's runs on *h*, and where it goes
        there."""
        c = self.cfg
        base = h.work_dir(self.state["id"], self.bdir)
        qdir = f"{base}/rounds/{rnd['n']}/{h.name}"
        shape0 = c["shape"]
        shapes: dict[str, dict[str, Any]] = {}
        jobs: list[Job] = []
        env = list(c.get("env") or [])
        if int(c.get("iterations") or 1) > 1:
            env.append(f"ONLY_REPEAT={int(c['iterations'])}")
        for u in self.queue_units(h, rnd, built):
            sha = u["bisect"]["commit"]
            name = f"c{short(sha)}"
            shapes[name] = {**shape0, "lustre_tree": u["tree"]}
            only = u["only"]
            for k in range(u["runs"]):
                jobs.append(
                    Job(
                        id=f"{u['id']}-r{rnd['n']}-{k + 1}",
                        tag=c["suite"],
                        kind=shape0["kind"],
                        shape=name,
                        suite=c["suite"],
                        env=env,
                        tests=only,
                        only=only,
                        except_=list(u.get("except") or []),
                        weights={},
                        est=int(c.get("est") or DEFAULT_EST),
                        sources={},
                        placed=False,
                        state="pending",
                        attempts=[],
                        max_attempts=1,
                        fresh=bool(c.get("fresh_vm")),
                        bisect={**u["bisect"], "round": rnd["n"]},
                    )
                )
        cluster = shape0["kind"] == suite_shape.CLUSTER
        no_snap = self.snapshot_refusal(h)
        # A run that gets a machine of its own gains nothing from a
        # snapshot, which costs its first job about 20 s.
        snap = no_snap is None and len(jobs) > h.vms
        if no_snap is None:
            self.note_once(
                f"{h.name}: each machine is saved after its first mount, "
                "and restored for every later run"
            )
        elif c.get("snapshots") and c.get("fresh_vm"):
            self.note_once(
                f"{h.name}: no memory snapshots ({no_snap}); each run "
                "creates, deploys and mounts"
            )
        cfg: dict[str, Any] = {
            # Deploys take each shape's own tree.  An ltvm that does not
            # know that deploys this, which does not exist, and fails.
            "lustre_tree": f"{qdir}/each-shape-has-its-own-tree",
            "target": c.get("target"),
            "kernel": c.get("kernel"),
            "vcpus": c.get("vcpus"),
            "mem": c.get("mem"),
            "mdt_disks": c.get("mdt_disks"),
            "ost_disks": c.get("ost_disks"),
            "disk_size": c.get("disk_size"),
            "root_size": None,
            "disk_cache": None,
            "no_ksm": False,
            "create_opts": [],
            # The trees are built with --configure already; deploy given
            # it again would build again, and lose an installed --script.
            "deploy_opts": [],
            "zfs": bool(c.get("zfs")),
            # Which of these run at once is the queue's to decide, from the
            # room its host has: vms= and clusters= only cap it.
            "resource_target": suite_schedule.DEFAULT_TARGET,
            "max_vms": h.vms,
            "chunk_minutes": float(queue_command.DEFAULT_CHUNK_MINUTES),
            "target_minutes": None,
            "prefix": h.prefix,
            "slow": bool(c.get("slow")),
            # With snapshots every run starts from a restore: its jobs
            # are fresh, and a fresh job never takes a kept mount.
            # Without, each run formats.
            "keep_mounted": snap,
            "snapshots": snap,
            "debug_logs": bool(c.get("debug_logs")),
            "short_timeouts": bool(c.get("short_timeouts")),
            **{k: c[k] for k in TIMEWARP if c.get(k) is not None},
            "real_nids": c.get("real_nids"),
            "job_timeout": c.get("job_timeout"),
            # --job-timeout is its limit: a script is one subtest, however
            # long it takes.
            "hang_minutes": 0,
            "create_wait": 1800,
            "max_clusters": h.clusters if cluster else 0,
            "placed_skips_fail": False,
            "weight": 1.0,
            "disk_floor": c.get("disk_floor"),
            "cluster_create_opts": [],
            "cluster_deploy_opts": [],
            "shapes": shapes,
            "default_shape": next(iter(shapes)),
            "owner": f"suite-queue:{qdir}",
        }
        plan_timewarp(cfg, jobs)
        return {
            "version": 1,
            "config": cfg,
            "jobs": jobs,
            "vms": [],
            "started": now(),
            "finished": None,
            "bisect": {"dir": str(self.bdir), "round": rnd["n"]},
        }, qdir

    def local_qdir(self, h: Host, rnd: dict[str, Any]) -> Path:
        return self.bdir / "rounds" / str(rnd["n"]) / h.name

    def start_round_queue(
        self, h: Host, rnd: dict[str, Any], built: dict[str, str]
    ) -> dict[str, Any]:
        state, qdir = self.make_queue(h, rnd, built)
        local = self.local_qdir(h, rnd)
        local.mkdir(parents=True, exist_ok=True)
        try:
            queue_base.write_whole(local / queue_base.STATE, dumps(state))
        except OSError as e:
            raise QueueLost(f"cannot write its queue: {e.strerror}") from e
        if h.remote:
            h.run(["mkdir", "-p", qdir], timeout=120, check=True)
            h.rsync_to(local / queue_base.STATE, f"{qdir}/{queue_base.STATE}")
        q = {
            "qdir": qdir,
            "started": now(),
            "ended": None,
            "launches": 1,
            "launched": now(),
            "jobs": len(state["jobs"]),
        }
        # Recorded before it starts: a queue that runs is never planned
        # again over itself, nor started again before its grace ends.
        with self.lock:
            rnd["queues"][h.name] = q
            if not self.save():
                del rnd["queues"][h.name]
                raise QueueLost("its queue is not started without a record")
        self.launch(h, q)
        self.log(
            f"{h.name}: queue of {len(state['jobs'])} runs on up to "
            f"{h.vms} VMs in {qdir}"
        )
        return q

    def launch(self, h: Host, q: dict[str, Any]) -> None:
        """Start the queue's runner.  A launch whose reply was lost may
        still have started it, so a failure here is left to the polls
        (which start it again once the grace has passed), and the grace
        runs from when the launch returned, however long it took."""
        try:
            bisect_hosts.start_queue(h, q["qdir"])
        except HostError as e:
            self.log(f"{h.name}: starting its queue: {e}")
        with self.lock:
            q["launched"] = now()
            self.save()

    def copied_whole(self, h: Host, rnd: dict[str, Any]) -> bool:
        """Whether the local copy of the host's queue has its state and
        each attempt's results directory, as copied."""
        local = self.local_qdir(h, rnd)
        try:
            st = read_state(local / queue_base.STATE)
        except (OSError, ValueError):
            return False
        for job in st.get("jobs") or []:
            for a in job.attempts:
                if (
                    a.get("collected")
                    and not (local / str(a.get("dest"))).is_dir()
                ):
                    return False
        return True

    def follow_queue(
        self, h: Host, rnd: dict[str, Any], q: dict[str, Any]
    ) -> None:
        """Wait for the host's queue to end (starting it again if its
        runner died), then copy it back."""
        last_start = float(q.get("launched") or 0.0)
        failures = 0
        if q.get("copied") and not self.copied_whole(h, rnd):
            with self.lock:
                q["copied"] = False
                self.save()
        while q.get("ended") is None and not q.get("copied"):
            if self.stopping:
                return
            try:
                st = bisect_hosts.queue_state(h, q["qdir"])
                failures = 0
            except HostError as e:
                failures += 1
                if failures > POLL_FAILURES:
                    raise QueueLost(f"cannot see its queue: {e}") from e
                self.log(f"{h.name}: {e}; trying again")
                self.sleep(POLL_S)
                continue
            if st == "done":
                break
            if st == "dead" and now() - last_start > START_GRACE_S:
                if int(q.get("launches") or 1) >= MAX_RELAUNCH:
                    self.log(
                        f"{h.name}: its queue died {q['launches']} times; "
                        "judging what it left"
                    )
                    break
                self.log(f"{h.name}: its queue's runner is gone; resuming it")
                with self.lock:
                    q["launches"] = int(q.get("launches") or 1) + 1
                    q["launched"] = now()
                    self.save()
                self.launch(h, q)
                last_start = float(q["launched"])
            self.sleep(POLL_S)
        if h.remote and not q.get("copied"):
            for attempt in range(COPY_TRIES):
                try:
                    h.rsync_from(q["qdir"], self.local_qdir(h, rnd))
                    with self.lock:
                        q["copied"] = True
                        q["ended"] = q.get("ended") or now()
                        self.save()
                    break
                except HostError as e:
                    if attempt == COPY_TRIES - 1:
                        raise QueueLost(f"cannot copy its queue: {e}") from e
                    self.log(f"{h.name}: {e}; trying again")
                    self.sleep(POLL_S)
        with self.lock:
            q["ended"] = q.get("ended") or now()
            self.save()
        self.log(
            f"{h.name}: queue ended after {_fmt(q['ended'] - q['started'])}"
        )

    def judge_round(self, rnd: dict[str, Any], errors: list[str]) -> None:
        c = self.cfg
        decisive = list(c["judge"])
        records: list[dict[str, Any]] = []
        for h in self.hosts:
            q = rnd["queues"].get(h.name)
            shas = rnd["hosts"].get(h.name) or []
            if not shas:
                continue
            builds = {s: self.state["builds"].get(s) or {} for s in shas}
            judged: list[dict[str, Any]] = [
                {
                    "commit": s,
                    "outcome": INFRA,
                    "why": f"the build failed on the host; see {b.get('log')}",
                    "job": None,
                    "dest": None,
                }
                for s, b in builds.items()
                if b.get("round") == rnd["n"]
                and not b.get("ok")
                and b.get("kind") == bisect_hosts.HOST
            ]
            if q and q.get("qdir") and q.get("ended"):
                judged += judge_queue(
                    self.local_qdir(h, rnd),
                    decisive,
                    bool(self.policy().setup_fail_is_bad),
                    int(c.get("iterations") or 1),
                )
            seen = {r["commit"] for r in judged}
            for sha in shas:
                b = builds[sha]
                code_failed = (
                    b.get("round") == rnd["n"]
                    and not b.get("ok")
                    and b.get("kind", bisect_hosts.CODE) == bisect_hosts.CODE
                )
                if sha not in seen and not code_failed:
                    # The host failed before its queue ran this commit.
                    judged.append(
                        {
                            "commit": sha,
                            "outcome": INFRA,
                            "why": "the host's round failed: "
                            + (
                                (rnd.get("build_errors") or {}).get(
                                    self.build_key(h, sha)
                                )
                                or "; ".join(errors)
                                or "queue not run"
                            ),
                            "job": None,
                            "dest": None,
                        }
                    )
            for r in judged:
                r["round"] = rnd["n"]
                r["host"] = h.name
            records += judged
        with self.lock:
            # Judged from scratch: a round judged before a stop and
            # judged again on resume counts its runs once.
            self.state["runs"] = [
                r for r in self.state["runs"] if r.get("round") != rnd["n"]
            ] + records
            rnd["judged"] = True
            rnd["ended"] = now()
            self.save()
        search = self.search()
        lines = []
        for sha in rnd["runs"]:
            t = search.tallies.get(sha) or Tally()
            i = self.state["commits"].index(sha)
            lines.append(f"{short(sha)} {search.verdict_of(i)} ({_counts(t)})")
        self.log(
            f"round {rnd['n']} done in {_fmt(rnd['ended'] - rnd['started'])}: "
            + "; ".join(lines)
        )

    # -- the end

    def report(self) -> dict[str, Any]:
        return build_report(self)

    def report_text(self, rep: dict[str, Any]) -> list[str]:
        return report_lines(rep)

    def finish(self) -> int:
        report = self.report()
        written = self.files.write(REPORT, json.dumps(report, indent=1))
        with self.lock:
            self.state["finished"] = now() if not self.stopping else None
            self.state["result"] = report["result"]
            written = self.save() and written
        if self.stopping:
            return EXIT_ERROR
        if written and not self.cfg.get("keep_worktrees"):
            self.remove_worktrees()
        if self.use_json:
            print(json.dumps(report, indent=2))
        else:
            print("\n".join(self.report_text(report)))
        if not written:
            print(
                f"error: no room in {self.bdir} for the result.  Free some, "
                f"and write it with: ltvm bisect resume {self.bdir}",
                file=sys.stderr,
            )
            return EXIT_ERROR
        st = report["result"]["status"]
        if st == "found":
            return EXIT_OK
        if st in ("ambiguous", "inconsistent"):
            return EXIT_AMBIGUOUS
        return EXIT_STOPPED

    def remove_worktrees(self) -> None:
        for h in self.hosts:
            for path in list(self.state["worktrees"].get(h.name) or {}):
                try:
                    self.gits[h.name].remove_worktree(path)
                except HostError as e:
                    self.log(f"{h.name}: could not remove {path}: {e}")
                    continue
                with self.lock:
                    del self.state["worktrees"][h.name][path]
                    self.save()
        self.log("worktrees removed")


def _counts(t: Tally) -> str:
    parts = [f"{t.passes} pass", f"{t.failures} fail"]
    for n, what in (
        (t.crashes, "crash"),
        (t.skips, "skip"),
        (t.missing, "missing"),
        (t.infra, "infra"),
    ):
        if n:
            parts.append(f"{n} {what}")
    if t.build == "failed":
        parts.append("build failed")
    return ", ".join(parts)


# -- the report -----------------------------------------------------------


def subjects(repo: str, shas: list[str]) -> dict[str, str]:
    if not shas:
        return {}
    res = {}
    for i in range(0, len(shas), 500):
        try:
            out = bisect_hosts.git(
                repo,
                "log",
                "--no-walk=unsorted",
                "--format=%H %s",
                *shas[i : i + 500],
            )
        except HostError:
            continue
        for line in out.splitlines():
            sha, _, subj = line.partition(" ")
            res[sha] = subj
    return res


def build_report(b: Bisect) -> dict[str, Any]:
    s = b.search()
    result = s.result()
    commits = b.state["commits"]
    tested = [c for c in commits if c in s.tallies]
    subj = subjects(b.state["repo"], tested + [commits[0], commits[-1]])
    runs_by: dict[str, list[dict[str, Any]]] = {}
    for r in b.state.get("runs") or []:
        runs_by.setdefault(r["commit"], []).append(r)
    rows = []
    for i, sha in enumerate(commits):
        if sha not in s.tallies:
            continue
        t = s.tallies[sha]
        build = (b.state.get("builds") or {}).get(sha) or {}
        rows.append(
            {
                "index": i,
                "commit": sha,
                "subject": subj.get(sha, ""),
                "verdict": s.verdict_of(i),
                "tally": t.to_dict(),
                "build": build,
                "runs": runs_by.get(sha, []),
            }
        )
    rounds = []
    for rnd in b.state["rounds"]:
        bs = list((rnd.get("build_seconds") or {}).values())
        qs = [
            q["ended"] - q["started"]
            for q in rnd["queues"].values()
            if q.get("ended") and q.get("started")
        ]
        rounds.append(
            {
                "n": rnd["n"],
                "commits": len(rnd["runs"]),
                "runs": sum(rnd["runs"].values()),
                "range": rnd.get("range"),
                "wall_s": (rnd["ended"] - rnd["started"])
                if rnd.get("ended")
                else None,
                "build_s_max": max(bs) if bs else None,
                "build_s_sum": sum(bs) if bs else None,
                "queue_s_max": max(qs) if qs else None,
            }
        )
    for key in ("first_bad", "last_good"):
        if result.get(key):
            result[f"{key}_subject"] = subj.get(result[key]) or subjects(
                b.state["repo"], [result[key]]
            ).get(result[key], "")
    return {
        "dir": str(b.bdir),
        "test": {
            "suite": b.cfg["suite"],
            "only": b.cfg["only"],
            "judge": b.cfg["judge"],
            "script": b.cfg.get("script_path"),
        },
        "good": commits[0],
        "bad": commits[-1],
        "commits": len(commits) - 2,
        "policy": b.cfg["policy"],
        "shared_boots": not b.cfg.get("fresh_vm"),
        "result": result,
        "rounds": rounds,
        "tested": rows,
    }


def report_lines(rep: dict[str, Any]) -> list[str]:
    r = rep["result"]
    out: list[str] = []
    st = r["status"]
    if st == "found":
        out.append(
            f"First bad commit: {r['first_bad']} {r.get('first_bad_subject', '')}"
        )
        out.append(f"Last good commit: {r['last_good']}")
    elif st == "ambiguous":
        out.append(
            f"The first bad commit is one of {len(r['candidates'])}; the "
            "commits between could not be tested:"
        )
        for sha in r["candidates"]:
            why = r["untestable"].get(sha, "bad")
            out.append(f"  {short(sha)}  {why}")
    elif st == "inconsistent":
        mixed = [c for c in r["conflicts"] if c == r["first_bad"]]
        later = [c for c in r["conflicts"] if c != r["first_bad"]]
        if mixed:
            out.append(
                f"No single first bad commit: the test both passed and "
                f"failed on {short(mixed[0])}, which --fail-rate 1 rules "
                "out."
            )
        if later:
            out.append(
                f"No single first bad commit: the test failed on "
                f"{short(r['first_bad'])} but passed on commits after it "
                f"({' '.join(short(c) for c in later)}).  It may break and "
                "recover more than once in the range, or fail less often "
                "than --fail-rate says."
            )
    elif st == "stopped":
        out.append(f"Stopped: {r['reason']}")
    else:
        out.append(
            f"Still searching: {r.get('remaining')} commits in the range"
        )
    if (
        st in ("found", "ambiguous", "searching")
        and r.get("confidence")
        and not r.get("conflicts")
    ):
        if rep.get("shared_boots") and r["confidence"].get("fail_rate") is None:
            out.append(
                "Runs of a commit could share a VM, so they are not "
                "independent and no failure rate is ruled out; give "
                "--fresh-vm or --fail-rate for a bound."
            )
        else:
            out.append(confidence_line(r["confidence"]))
    for sha in r.get("conflicts") or [] if st != "inconsistent" else []:
        if sha == r.get("first_bad") or sha in (r.get("candidates") or []):
            continue
        out.append(
            f"warning: {short(sha)} passed above the first bad commit: the "
            "failure may be rarer than the policy assumes, or the test "
            "flips back and forth"
        )
    out.append("")
    out.append(f"{'commit':12}  {'verdict':12}  runs")
    for row in rep["tested"]:
        t = Tally.from_dict(row["tally"])
        out.append(
            f"{short(row['commit']):12}  {row['verdict']:12}  {_counts(t)}"
            f"  {row['subject'][:50]}"
        )
        for run in row["runs"]:
            if run["outcome"] in (FAIL, SKIP, MISSING, INFRA) and run.get(
                "why"
            ):
                out.append(f"{'':14}{run['outcome']}: {run['why'][:100]}")
    out.append("")
    for rnd in rep["rounds"]:
        out.append(
            f"round {rnd['n']}: {rnd['commits']} commits, {rnd['runs']} runs, "
            f"{_fmt(rnd['wall_s'])} (builds up to {_fmt(rnd['build_s_max'])}, "
            f"queues up to {_fmt(rnd['queue_s_max'])})"
        )
    out.append(f"Logs and results: {rep['dir']}")
    return out


# -- commands -------------------------------------------------------------


def _bdir_of(where: str) -> Path:
    p = Path(os.path.abspath(os.path.expanduser(where)))
    if not (p / STATE).exists():
        die(f"{p} holds no bisect ({STATE} missing)")
    return p


def bisect_id(bdir: Path) -> str:
    """The bisect's name in worktree and remote paths: its directory's
    name and a random part, so two bisects never share one."""
    return f"{bdir.name}-{secrets.token_hex(3)}"


def default_bdir() -> Path:
    return suite_run.results_root() / time.strftime("bisect-%Y%m%d-%H%M%S")


def commit_range(repo: Path, good: str, bad: str) -> list[str]:
    """good, then the first-parent commits after it up to bad."""
    try:
        g = bisect_hosts.git(
            repo, "rev-parse", "--verify", f"{good}^{{commit}}"
        ).strip()
        b = bisect_hosts.git(
            repo, "rev-parse", "--verify", f"{bad}^{{commit}}"
        ).strip()
    except HostError as e:
        die(str(e))
    if (
        subprocess.run(
            ["git", "-C", str(repo), "merge-base", "--is-ancestor", g, b],
            capture_output=True,
        ).returncode
        != 0
    ):
        die(f"{short(g)} is not an ancestor of {short(b)}")
    mid = bisect_hosts.git(
        repo, "rev-list", "--first-parent", "--reverse", f"{g}..{b}"
    ).split()
    first = mid[0] if mid else None
    parent = (
        bisect_hosts.git(repo, "rev-parse", f"{first}^1").strip()
        if first
        else None
    )
    if not mid or mid[-1] != b or parent != g:
        die(
            f"{short(g)} is not on the first-parent line of {short(b)}: "
            "give a good commit that is (a merge's first parent, not a "
            "side branch)"
        )
    return [g, *mid]


def suite_name(suite: str) -> str:
    """The suite as test-framework names it in its results: sanity, not
    sanity.sh."""
    return suite[:-3] if suite.endswith(".sh") else suite


def _words(values: list[str] | None) -> list[str]:
    return [w for v in values or [] for w in v.split()]


def config_from_args(args: argparse.Namespace) -> dict[str, Any]:
    """`bisect commits`: the test, then what every bisect takes."""
    script_text = None
    script_path = None
    if args.script:
        if args.suite or args.only or args.judge:
            die("--script is the test; give no --suite, --only or --judge")
        script_path = os.path.abspath(os.path.expanduser(args.script))
        try:
            script_text = Path(script_path).read_text()
        except OSError as e:
            die(f"cannot read --script: {e}")
        suite, only, judge = SCRIPT_SUITE, ["1"], ["1"]
    else:
        if not args.suite or not args.only:
            die(
                "give the test: --suite SUITE --only 'SUBTESTS', or --script FILE"
            )
        suite = suite_name(args.suite)
        only = _words(args.only)
        if not only:
            die("--only names no subtests")
        if args.judge is not None and not _words(args.judge):
            die("--judge names no subtests")
        judge = _words(args.judge) or only
        stray = [
            w for w in judge if not any(matches(w, o) or w == o for o in only)
        ]
        if stray:
            die(f"--judge {' '.join(stray)}: not in --only")
    if args.ways < 1:
        die("--ways must be at least 1")
    return {
        "suite": suite,
        "only": only,
        "judge": judge,
        "script": script_text,
        "script_path": script_path,
        "ways": args.ways,
        "check_ends": not args.no_check_ends,
        # Runs that share a boot are not independent trials, and the
        # confidence --fail-rate gives assumes they are.
        "fresh_vm": args.fresh_vm or args.fail_rate is not None,
        **run_config(args),
    }


def run_config(args: argparse.Namespace) -> dict[str, Any]:
    """The policy, builds, machines and runs, as every bisect takes them."""
    if getattr(args, "arch", None):
        die(
            "ltvm bisect builds and runs for each host's own architecture; "
            "--arch is not supported"
        )
    from .vm_commands import _parse_disk_size

    _parse_disk_size(args.disk_size)
    try:
        policy = Policy.make(
            repeats=args.repeats,
            fail_rate=args.fail_rate,
            confidence=args.confidence,
            infra_retries=args.infra_retries,
            iterations=args.iterations,
            setup_fail_is_bad=args.setup_fail_is_bad,
        )
    except ValueError as e:
        die(str(e))
    base = {
        "vcpus": args.vcpus,
        "mem": args.mem,
        "mdt_disks": args.mdt_disks,
        "ost_disks": args.ost_disks,
        "disk_size": args.disk_size,
        "zfs": args.zfs,
    }
    try:
        if args.shape:
            shape = suite_shape.parse(args.shape, base)
        else:
            shape = suite_shape.single_default(base)
    except suite_shape.ShapeError as e:
        die(str(e))
    if (
        args.os_target
        and shape.get("target")
        and shape["target"] != args.os_target
    ):
        die(
            f"--shape boots {shape['target']} but the builds are for "
            f"{args.os_target}: give --target {shape['target']} instead"
        )
    target = args.os_target or shape.get("target") or "rocky9"
    warp = {
        k: v
        for k in TIMEWARP
        if (v := getattr(args, k, None)) not in (None, False)
    }
    plan_timewarp_only(
        {**warp, "target": target, "shapes": {"bisect": shape}},
        [Job(id="", suite=args.suite, shape="bisect")],
    )
    env = list(args.env or [])
    if any(e.split("=", 1)[0] in ("ONLY_REPEAT", "ONLY_MINUTES") for e in env):
        die("give --iterations rather than ONLY_REPEAT or ONLY_MINUTES")
    if args.job_timeout is not None and not (
        math.isfinite(args.job_timeout) and args.job_timeout > 0
    ):
        die("--job-timeout must be a positive number of minutes")
    if args.disk_floor is not None:
        args.disk_floor = queue_command._disk_floor_arg(args.disk_floor)
    return {
        "env": env,
        "iterations": args.iterations,
        "policy": policy.to_dict(),
        "target": target,
        "kernel": args.kernel,
        "zfs": args.zfs,
        "configure": args.configure,
        "shape": shape,
        "slow": args.slow,
        "short_timeouts": args.short_timeouts,
        **warp,
        "real_nids": args.real_nids,
        "debug_logs": args.debug_logs,
        "job_timeout": args.job_timeout,
        "disk_floor": args.disk_floor,
        "est": DEFAULT_EST,
        "worktree_dir": (
            os.path.abspath(os.path.expanduser(args.worktree_dir))
            if args.worktree_dir
            else None
        ),
        "keep_worktrees": args.keep_worktrees,
        "snapshots": not getattr(args, "no_snapshots", False),
        **base,
    }


def hosts_from_args(args: argparse.Namespace) -> list[Host]:
    if args.max_vms < 1:
        die("--max-vms must be at least 1")
    prefix = args.prefix or DEFAULT_PREFIX
    try:
        return bisect_hosts.parse_hosts(
            args.host or ["local"], args.max_vms, prefix
        )
    except ValueError as e:
        die(str(e))


def cmd_bisect_commits(args: argparse.Namespace) -> int:
    repo = Path(os.path.abspath(os.path.expanduser(args.lustre_tree)))
    try:
        top = bisect_hosts.git(repo, "rev-parse", "--show-toplevel").strip()
    except HostError as e:
        die(str(e))
    repo = Path(top)
    cfg = config_from_args(args)
    hosts = hosts_from_args(args)
    commits = commit_range(repo, args.good, args.bad)
    bdir = (
        Path(os.path.abspath(os.path.expanduser(args.dir)))
        if args.dir
        else default_bdir()
    )
    if (bdir / STATE).exists():
        die(
            f"{bdir} holds a bisect already; continue it with: ltvm bisect resume {bdir}"
        )
    if not args.dry_run:
        try:
            bisect_hosts.check_controller(hosts)
            for h in hosts:
                bisect_hosts.check_tools(h)
        except HostError as e:
            die(str(e))
    if args.dry_run:
        s = CommitSearch(
            commits,
            Policy.from_dict(cfg["policy"]),
            check_ends=cfg["check_ends"],
        )
        plan = s.next_round(cfg["ways"])
        out = {
            "commits": len(commits) - 2,
            "rounds_estimate": rounds_estimate(len(commits) - 2, cfg["ways"]),
            "first_round": {commits[i]: n for i, n in plan.items()},
            "policy": cfg["policy"],
            "hosts": [h.to_dict() for h in hosts],
        }
        if args.json:
            print(json.dumps(out, indent=2))
        else:
            p = cfg["policy"]
            print(
                f"{len(commits) - 2} commits between {short(commits[0])} and "
                f"{short(commits[-1])}; about {out['rounds_estimate']} rounds "
                f"of {cfg['ways']}"
            )
            print(
                f"each commit: {p['repeats']} runs, good after {p['needed']} "
                "passing runs"
                + (
                    f"; the last good commit: {s.final_needed()} passes"
                    if s.final_needed()
                    else ""
                )
            )
            print(
                "first round: "
                + " ".join(f"{short(commits[i])}x{n}" for i, n in plan.items())
            )
        return EXIT_OK
    bdir.mkdir(parents=True, exist_ok=True)
    state: dict[str, Any] = {
        "version": STATE_VERSION,
        "kind": "commits",
        "id": bisect_id(bdir),
        "repo": str(repo),
        "config": cfg,
        "hosts": [h.to_dict() for h in hosts],
        "commits": commits,
        "builds": {},
        "runs": [],
        "rounds": [],
        "worktrees": {},
        "started": now(),
        "finished": None,
    }
    held = queue_base._lock(bdir)
    b = Bisect(bdir, state, args.json)
    b.log(
        f"bisect in {bdir}: {len(commits) - 2} commits between "
        f"{short(commits[0])} (good) and {short(commits[-1])} (bad), "
        f"{cfg['ways']} a round, on {', '.join(h.name for h in hosts)}"
    )
    return _run(b, held)


def rounds_estimate(n: int, ways: int) -> int:
    rounds = 0
    while n > 0:
        n = n // (ways + 1)
        rounds += 1
    return rounds


def _run(b: Bisect, held: Any) -> int:
    old = signal.signal(signal.SIGTERM, _on_sigterm)
    try:
        return b.run()
    except KeyboardInterrupt:
        b.stopping = True
        b.save()
        msg = (
            "stopped.  The round's queues go on and destroy their VMs when "
            f"done; continue with: ltvm bisect resume {b.bdir}"
        )
        b.log(msg)
        return EXIT_ERROR
    finally:
        signal.signal(signal.SIGTERM, old)
        held.close()


def load_state(bdir: Path) -> dict[str, Any]:
    try:
        state: dict[str, Any] = json.loads((bdir / STATE).read_text())
    except (OSError, ValueError) as e:
        die(f"{bdir / STATE}: {e}")
    if state.get("version") != STATE_VERSION:
        die(
            f"{bdir} was started by another version of ltvm bisect "
            f"(state version {state.get('version')}, this one reads "
            f"{STATE_VERSION}); start it again"
        )
    return state


def runner_for(bdir: Path, state: dict[str, Any], use_json: bool) -> Bisect:
    """The runner a bisect directory's state belongs to."""
    if state.get("kind") == "subtests":
        from ltvm_pkg.bisect_deps import Deps

        if "order" not in state.get("config", {}):
            die(
                f"{bdir} was started by an earlier ltvm bisect subtests, "
                "whose cases ran under other rules; start it again"
            )
        return Deps(bdir, state, use_json)
    return Bisect(bdir, state, use_json)


def cmd_bisect_subtests(args: argparse.Namespace) -> int:
    from ltvm_pkg.bisect_deps import cmd_bisect_subtests as cmd

    return cmd(args)


def cmd_bisect_resume(args: argparse.Namespace) -> int:
    bdir = _bdir_of(args.dir)
    held = queue_base._lock(bdir)
    state = load_state(bdir)
    if args.ways is not None:
        if state.get("kind") == "subtests":
            die(
                "--ways is for bisect commits; a subtests search runs each step whole"
            )
        if args.ways < 1:
            die("--ways must be at least 1")
        state["config"]["ways"] = args.ways
    b = runner_for(bdir, state, args.json)
    b.log(f"resuming {bdir}")
    return _run(b, held)


def cmd_bisect_status(args: argparse.Namespace) -> int:
    bdir = _bdir_of(args.dir)
    state = load_state(bdir)
    b = runner_for(bdir, state, args.json)
    rep = b.report()
    rep["runner"] = queue_base.runner_alive(bdir)
    if args.json:
        print(json.dumps(rep, indent=2))
    else:
        print("runner: " + ("running" if rep["runner"] else "not running"))
        print("\n".join(b.report_text(rep)))
    return EXIT_OK


def cmd_bisect_stop(args: argparse.Namespace) -> int:
    """SIGTERM the bisect's runner.  The round's queues go on, and end
    and destroy their VMs on their own; `resume` follows them.  With
    --queues they are stopped too (their VMs are left for resume)."""
    bdir = _bdir_of(args.dir)
    rc = EXIT_OK
    if queue_base.runner_alive(bdir):
        info = queue_base.runner_info(bdir) or {}
        pid = info.get("pid")
        if (
            isinstance(pid, int)
            and info.get("host") == os.uname().nodename
            and info.get("start")
            and queue_base.proc_start(pid) == info.get("start")
        ):
            with contextlib.suppress(ProcessLookupError):
                os.kill(pid, signal.SIGTERM)
            end = time.monotonic() + 60
            while queue_base.runner_alive(bdir) and time.monotonic() < end:
                time.sleep(0.2)
            if queue_base.runner_alive(bdir):
                print(
                    f"the bisect runner of {bdir} (pid {pid}) is still running"
                )
                rc = EXIT_ERROR
            else:
                print(f"stopped the bisect runner of {bdir} (pid {pid})")
        else:
            print(f"cannot tell the runner of {bdir} apart; not signalled")
            rc = EXIT_ERROR
    else:
        print(f"no runner is working on {bdir}")
    if args.queues:
        state = json.loads((bdir / STATE).read_text())
        hosts = {h["name"]: Host.from_dict(h) for h in state["hosts"]}
        for rnd in state["rounds"][-1:]:
            for name, q in rnd["queues"].items():
                if q.get("qdir") and not q.get("ended"):
                    try:
                        bisect_hosts.stop_queue(hosts[name], q["qdir"])
                    except HostError as e:
                        print(f"{name}: could not stop its queue: {e}")
                        rc = EXIT_ERROR
                        continue
                    print(f"{name}: stopped its queue {q['qdir']}")
    return rc
