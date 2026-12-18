"""`ltvm bisect subtests`: find the earlier subtests a failing subtest
needs, by delta debugging (bisect_ddmin) over them, several cases a round.

It is `ltvm bisect commits` with one commit and many cases: the same
hosts, worktree builds, one `ltvm suite queue` per host and round, run
judging, state, resume, status and stop (bisect.py).  The differences:
the commit is built once on every host that runs cases; a unit of work
is a case (some candidates, then the subtest), keyed by `case_key`; and
the search is the Reducer's.
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any

from ltvm_pkg import bisect_hosts, suite_plan, suite_queue
from ltvm_pkg.bisect import (
    EXIT_OK,
    INFRA,
    STATE,
    STATE_VERSION,
    Bisect,
    Host,
    _counts,
    _fmt,
    _run,
    _words,
    bisect_id,
    default_bdir,
    hosts_from_args,
    judge_queue,
    now,
    run_config,
    short,
    suite_name,
)
from ltvm_pkg.bisect_ddmin import (
    CONFIRM,
    FINAL,
    Case,
    Plan,
    Reducer,
    case_key,
)
from ltvm_pkg.bisect_search import Policy, Tally
from ltvm_pkg.qemu_run import die

KIND = "subtests"


def tag_of(key: str) -> str:
    """The phase a case key's runs belong to (see case_key)."""
    for tag in (CONFIRM, FINAL):
        if key.startswith(tag + "-"):
            return tag
    return ""


def shown_verdict(red: Reducer, case: Case, st: Any) -> str:
    """A case's verdict as a step judged it: a confirmation's removal is
    good only with the fresh passes that confirmation needed."""
    v = red.verdict(case, st.tag)
    if st.tag == CONFIRM and v == "good":
        if red.tally(case, CONFIRM).passes < st.need:
            return "short"
    return v


def show(case: list[str] | Case, limit: int = 6) -> str:
    """A case for a log line: its subtests, or the ends and a count."""
    c = list(case)
    if not c:
        return "(none)"
    if len(c) <= limit:
        return " ".join(c)
    return f"{c[0]}..{c[-1]} ({len(c)})"


class Deps(Bisect):
    """A subtests search: units are cases, all on one commit."""

    @property
    def commit(self) -> str:
        c: str = self.state["commits"][0]
        return c

    def case(self, key: str) -> list[str]:
        out: list[str] = self.state["cases"][key]
        return out

    def reducer(self) -> Reducer:
        return Reducer(
            self.cfg["candidates"],
            self.policy(),
            self.tallies(),
            iterations=int(self.cfg.get("iterations") or 1),
        )

    def tallies(self) -> dict[str, Tally]:
        out: dict[str, Tally] = {}
        for r in self.state.get("runs") or []:
            if not r.get("case"):
                continue
            out.setdefault(r["case"], Tally()).add(
                r["outcome"],
                crash=bool(r.get("crash")),
                reason=r.get("why"),
            )
        return out

    def build_failed(self) -> str | None:
        """Why the search cannot go on: the commit did not compile."""
        for b in (self.state.get("builds") or {}).values():
            if not b.get("ok") and b.get("kind") == bisect_hosts.CODE:
                return (
                    f"{short(self.commit)} does not build; see {b.get('log')}"
                )
        return None

    # -- the rounds

    def run(self) -> int:
        while not self.stopping:
            rnd = self.current_round()
            if rnd is None and self.build_failed():
                # Only once any open round is settled: its queue may
                # still be using the worktree.
                break
            if rnd is None:
                p = self.reducer().plan()
                if not p.runs:
                    break
                rnd = self.new_case_round(p)
            if not self.run_round(rnd):
                return self.held()
        return self.finish()

    def new_case_round(self, p: Plan) -> dict[str, Any]:
        n = len(self.state["rounds"]) + 1
        step = p.steps[-1]
        want = dict(p.runs)
        with self.lock:
            for key, case in p.cases.items():
                self.state["cases"][key] = list(case)
        hosts = self.assign(want)
        rnd: dict[str, Any] = {
            "n": n,
            "started": now(),
            "ended": None,
            "range": None,
            "step": step.to_dict(),
            "runs": want,
            "hosts": hosts,
            "queues": {},
            "judged": False,
        }
        with self.lock:
            self.state["rounds"].append(rnd)
            self.save()
        what = {
            "check": "check: the subtest after all candidates, and alone",
            "reduce": f"{len(step.current)} subtests in {step.n} parts",
            "confirm": f"confirm {show(step.current)} with fresh runs",
        }[step.kind]
        self.log(
            f"round {n}: {what}; {len(want)} cases, "
            f"{sum(want.values())} runs on "
            + ", ".join(f"{h} {len(ks)}" for h, ks in hosts.items() if ks)
        )
        return rnd

    def assign(self, want: dict[str, int]) -> dict[str, list[str]]:
        """Spread the cases over the hosts by VM slots."""
        load = {h.name: 0.0 for h in self.hosts}
        slots = {h.name: h.vms for h in self.hosts}
        out: dict[str, list[str]] = {h.name: [] for h in self.hosts}
        for key, runs in sorted(want.items(), key=lambda kv: -kv[1]):
            name = min(load, key=lambda h: (load[h] + runs) / slots[h])
            out[name].append(key)
            load[name] += runs
        return out

    def to_build(
        self, h: Host, rnd: dict[str, Any], units: list[str]
    ) -> list[str]:
        return [self.commit]

    def build_key(self, h: Host, sha: str) -> str:
        # The one commit is built on every host that runs cases.
        return f"{sha}@{h.name}"

    def queue_units(
        self, h: Host, rnd: dict[str, Any], built: dict[str, str]
    ) -> list[dict[str, Any]]:
        tree = built[self.commit]
        target = self.cfg["subtest"]
        order = list(self.cfg.get("order") or [])
        out = []
        for key in rnd["hosts"].get(h.name) or []:
            only = [*self.case(key), target]
            out.append(
                {
                    "id": key,
                    "tree": tree,
                    "only": only,
                    "except": siblings_ran(order, only),
                    "runs": int(rnd["runs"][key]),
                    "bisect": {"commit": self.commit, "case": key},
                }
            )
        return out

    def judge_round(self, rnd: dict[str, Any], errors: list[str]) -> None:
        decisive = [self.cfg["subtest"]]
        records: list[dict[str, Any]] = []
        for h in self.hosts:
            keys = rnd["hosts"].get(h.name) or []
            if not keys:
                continue
            q = rnd["queues"].get(h.name)
            judged: list[dict[str, Any]] = []
            if q and q.get("qdir") and q.get("ended"):
                judged = [
                    r
                    for r in judge_queue(
                        self.local_qdir(h, rnd),
                        decisive,
                        bool(self.policy().setup_fail_is_bad),
                        int(self.cfg.get("iterations") or 1),
                        exact=True,
                    )
                    if r.get("case") in keys
                ]
            got: dict[str, int] = {}
            for r in judged:
                got[r["case"]] = got.get(r["case"], 0) + 1
            b = self.state["builds"].get(self.build_key(h, self.commit)) or {}
            err = (rnd.get("build_errors") or {}).get(
                self.build_key(h, self.commit)
            )
            why = (
                f"the build failed; see {b.get('log')}"
                if b.get("round") == rnd["n"] and not b.get("ok")
                else "the host's round failed: "
                + (err or "; ".join(errors) or "queue not run")
            )
            for key in keys:
                if got.get(key):
                    continue
                judged.append(
                    {
                        "commit": self.commit,
                        "case": key,
                        "outcome": INFRA,
                        "why": why,
                        "job": None,
                        "dest": None,
                    }
                )
            for r in judged:
                r["round"] = rnd["n"]
                r["host"] = h.name
            records += judged
        with self.lock:
            self.state["runs"] = [
                r for r in self.state["runs"] if r.get("round") != rnd["n"]
            ] + records
            rnd["judged"] = True
            rnd["ended"] = now()
            self.save()
        red = self.reducer()
        lines = []
        for key in rnd["runs"]:
            case, tag = tuple(self.case(key)), tag_of(key)
            t = red.tally(case, tag)
            if tag:
                # Judged against the confirmation's own count, not here.
                lines.append(f"[{show(case)}] ({tag}) {_counts(t)}")
            else:
                lines.append(
                    f"[{show(case)}] {red.verdict(case)} ({_counts(t)})"
                )
        self.log(
            f"round {rnd['n']} done in {_fmt(rnd['ended'] - rnd['started'])}: "
            + "; ".join(lines)
        )

    # -- the report

    def report(self) -> dict[str, Any]:
        return deps_report(self)

    def report_text(self, rep: dict[str, Any]) -> list[str]:
        return deps_report_lines(rep)


def deps_report(d: Deps) -> dict[str, Any]:
    red = d.reducer()
    p = red.plan()
    result = dict(p.result)
    failed = d.build_failed()
    if failed:
        result = {"status": "stopped", "reason": failed}
    conf = result.get("confidence")
    if (
        conf
        and not d.cfg.get("fresh_vm")
        and conf.get("rate_bound") is not None
    ):
        # Runs that could share a VM are not independent: no bound.
        result["confidence"] = {**conf, "rate_bound": None}
    if result.get("status") == "found":
        seq = [*result["needs"], d.cfg["subtest"]]
        result["sequence"] = seq
        result["only"] = " ".join(seq)
        result["except"] = " ".join(
            siblings_ran(list(d.cfg.get("order") or []), seq)
        )
    runs_by: dict[str, list[dict[str, Any]]] = {}
    for r in d.state.get("runs") or []:
        if r.get("case"):
            runs_by.setdefault(r["case"], []).append(r)
    steps = []
    for st in p.steps:
        sd = st.to_dict()
        sd["verdicts"] = [
            {
                "case": case_key(c, st.tag),
                "subtests": list(c),
                "verdict": shown_verdict(red, c, st),
                "tally": red.tally(c, st.tag).to_dict(),
            }
            for c in st.cases
        ]
        steps.append(sd)
    cases = [
        {
            "case": key,
            "subtests": subs,
            "fresh": bool(tag_of(key)),
            "verdict": red.verdict(tuple(subs), tag_of(key)),
            "tally": red.tally(tuple(subs), tag_of(key)).to_dict(),
            "runs": runs_by.get(key, []),
        }
        for key, subs in d.state["cases"].items()
    ]
    rounds = []
    for rnd in d.state["rounds"]:
        bs = list((rnd.get("build_seconds") or {}).values())
        qs = [
            q["ended"] - q["started"]
            for q in rnd["queues"].values()
            if q.get("ended") and q.get("started")
        ]
        rounds.append(
            {
                "n": rnd["n"],
                "step": (rnd.get("step") or {}).get("kind"),
                "cases": len(rnd["runs"]),
                "runs": sum(rnd["runs"].values()),
                "wall_s": (rnd["ended"] - rnd["started"])
                if rnd.get("ended")
                else None,
                "build_s_max": max(bs) if bs else None,
                "queue_s_max": max(qs) if qs else None,
            }
        )
    return {
        "dir": str(d.bdir),
        "kind": KIND,
        "test": {
            "suite": d.cfg["suite"],
            "subtest": d.cfg["subtest"],
            "candidates": len(d.cfg["candidates"]),
        },
        "commit": d.commit,
        "policy": d.cfg["policy"],
        "shared_boots": not d.cfg.get("fresh_vm"),
        "result": result,
        "steps": steps,
        "rounds": rounds,
        "cases": cases,
    }


def deps_report_lines(rep: dict[str, Any]) -> list[str]:
    r = rep["result"]
    t = rep["test"]
    out: list[str] = []
    st = r["status"]
    if st == "found":
        out.append(
            f"{t['suite']} {t['subtest']} fails after: {' '.join(r['needs'])}"
        )
        lost = f", {r['lost']} told nothing" if r.get("lost") else ""
        exc = f" EXCEPT='{r['except']}'" if r.get("except") else ""
        out.append(
            f"Rerun it with ONLY='{r['only']}'{exc}: that sequence failed "
            f"{r['failed']} of {r['runs']} runs{lost}"
        )
        if r.get("unresolved"):
            out.append(
                "Not shown to be needed (dropping them could not get the "
                "fresh passes a verdict needs), kept in the sequence: "
                f"{' '.join(r['unresolved'])}"
            )
        c = r.get("confidence") or {}
        if c and rep.get("shared_boots") and c.get("fail_rate") is None:
            out.append(
                "Runs could share a VM (--reuse-vm), so they are not "
                "independent and no failure rate is ruled out"
            )
        elif c.get("fail_rate") is not None:
            out.append(
                f"Dropping any one of them passed {c['fresh_passes']} fresh "
                f"runs; at a failure rate of {100 * c['fail_rate']:g}% the "
                "chance that the search named one that is not needed is at "
                f"most {100 * c['wrong_chance']:.3g}% (over its "
                f"{c['confirmations']} confirmations)"
            )
        elif c.get("rate_bound") is not None:
            out.append(
                f"Dropping any one of them passed {c['fresh_passes']} fresh "
                f"runs: a failure rate above {100 * c['rate_bound']:.3g}% "
                f"would have shown at {100 * c['confidence']:g}% "
                "confidence.  Give --fail-rate for a probability"
            )
    elif st in ("stopped", "inconsistent"):
        out.append(
            ("Stopped" if st == "stopped" else "Inconsistent")
            + f": {r['reason']}"
        )
    else:
        cur = r.get("current")
        out.append(
            "Still searching"
            + (f": down to {len(cur)} subtests ({show(cur)})" if cur else "")
        )
    out.append("")
    for sd in rep["steps"]:
        head = {
            "check": "check",
            "reduce": f"{len(sd['current'])} in {sd['n']} parts",
            "confirm": "confirm",
        }[sd["kind"]]
        out.append(f"{head}:" + (f" {sd['why']}" if sd.get("why") else ""))
        for v in sd["verdicts"]:
            mark = "*" if sd.get("chose") == v["subtests"] else " "
            if sd.get("tag"):
                mark = "f" if mark == " " else mark
            out.append(
                f"  {mark} {v['verdict']:12} {_counts(Tally.from_dict(v['tally'])):28}"
                f" {show(v['subtests'], 8)}"
            )
    out.append("")
    for rnd in rep["rounds"]:
        out.append(
            f"round {rnd['n']} ({rnd['step']}): {rnd['cases']} cases, "
            f"{rnd['runs']} runs, {_fmt(rnd['wall_s'])} (build up to "
            f"{_fmt(rnd['build_s_max'])}, queues up to "
            f"{_fmt(rnd['queue_s_max'])})"
        )
    out.append(f"Logs and results: {rep['dir']}")
    return out


# -- the command ----------------------------------------------------------


def suite_order(repo: Path, sha: str, suite: str) -> list[str] | None:
    """The suite's subtests in run order at *sha*, from its scripts."""
    with tempfile.TemporaryDirectory(prefix="ltvm-bisect-") as tmp:
        arch = subprocess.run(
            ["git", "-C", str(repo), "archive", sha, "lustre/tests"],
            capture_output=True,
        )
        if arch.returncode != 0:
            return None
        subprocess.run(["tar", "-x", "-C", tmp], input=arch.stdout, check=True)
        return suite_plan.list_subtests(Path(tmp), suite)


def siblings_ran(order: list[str], only: list[str]) -> list[str]:
    """The subtests ONLY would run beyond *only*: a bare number runs its
    lettered subtests too.  They go in EXCEPT."""
    ran = suite_plan.framework_only(order, " ".join(only))
    return [t for t in ran if t not in only]


def selection_env(suite: str, env: list[str]) -> str | None:
    """The first --env setting that would change which subtests run."""
    pre = suite.upper().replace("-", "_")
    names = {"ONLY", "EXCEPT", "START_AT", "STOP_AT", "ALWAYS_EXCEPT"}
    names |= {f"{pre}_{v}" for v in ("ONLY", "EXCEPT", "START_AT", "STOP_AT")}
    for e in env:
        name = e.split("=", 1)[0].upper()
        if name in names or name.startswith(("ONLY_", "EXCEPT_")):
            return e
    return None


def candidates_for(
    order: list[str], suite: str, subtest: str, words: list[str]
) -> tuple[list[str], list[str]]:
    """The candidates before *subtest*, in run order, and those dropped
    for running after it."""
    try:
        target = suite_plan.select(order, [subtest], suite)
    except suite_plan.PlanError as e:
        die(str(e))
    if len(target) != 1:
        die(
            f"--subtest {subtest} names {len(target)} subtests of {suite} "
            f"({' '.join(target)}); give one"
        )
    at = order.index(target[0])
    try:
        picked = suite_plan.select(order, words, suite) if words else order[:at]
    except suite_plan.PlanError as e:
        die(str(e))
    before = [t for t in picked if order.index(t) < at]
    after = [t for t in picked if order.index(t) > at]
    return before, after


def cmd_bisect_subtests(args: argparse.Namespace) -> int:
    repo = Path(os.path.abspath(os.path.expanduser(args.lustre_tree)))
    try:
        top = bisect_hosts.git(repo, "rev-parse", "--show-toplevel").strip()
        sha = bisect_hosts.git(
            top, "rev-parse", "--verify", f"{args.commit}^{{commit}}"
        ).strip()
    except bisect_hosts.HostError as e:
        die(str(e))
    repo = Path(top)
    hosts = hosts_from_args(args)
    if len(hosts) > 1:
        die(
            "bisect subtests runs on one --host: a failure that one host "
            "shows and another does not would make its cases disagree"
        )
    if args.setup_fail_is_bad:
        die(
            "--setup-fail-is-bad is for bisect commits: a setup failure "
            "comes before any candidate could matter"
        )
    args.suite = suite_name(args.suite)
    clash = selection_env(args.suite, list(args.env or []))
    if clash:
        die(f"--env {clash}: the search sets which subtests run itself")
    if args.candidates is not None and not _words(args.candidates):
        die("--candidates names no subtests")
    order = suite_order(repo, sha, args.suite)
    if order is None:
        die(f"cannot read the subtests of {args.suite} at {short(sha)}")
    subtest = suite_plan.subtest_name(args.subtest)
    if subtest not in order:
        die(f"{args.suite} has no subtest {subtest} at {short(sha)}")
    cands, after = candidates_for(
        order, args.suite, subtest, _words(args.candidates)
    )
    if not cands:
        die(f"no candidates run before {subtest}")
    cfg = {
        "suite": args.suite,
        "subtest": subtest,
        "candidates": cands,
        "order": order,
        "only": [],
        "judge": [subtest],
        "fresh_vm": not args.reuse_vm,
        **run_config(args),
    }
    bdir = (
        Path(os.path.abspath(os.path.expanduser(args.dir)))
        if args.dir
        else default_bdir()
    )
    if (bdir / STATE).exists():
        die(
            f"{bdir} holds a bisect already; continue it with: ltvm bisect resume {bdir}"
        )
    if args.reuse_vm and args.fail_rate is not None:
        die(
            "--reuse-vm with --fail-rate: runs that share a boot are not "
            "the independent runs the confidence assumes"
        )
    pol = Policy.from_dict(cfg["policy"])
    if not args.dry_run:
        try:
            bisect_hosts.check_controller(hosts)
            for h in hosts:
                bisect_hosts.check_tools(h)
        except bisect_hosts.HostError as e:
            die(str(e))
    if args.dry_run:
        p = Reducer(cands, pol, iterations=cfg["iterations"]).plan()
        out = {
            "commit": sha,
            "subtest": subtest,
            "candidates": cands,
            "dropped_after": after,
            "first_round": dict(p.runs),
            "policy": cfg["policy"],
            "hosts": [h.to_dict() for h in hosts],
        }
        if args.json:
            print(json.dumps(out, indent=2))
        else:
            print(
                f"{len(cands)} candidates before {args.suite} {subtest} "
                f"at {short(sha)}: {show(cands, 12)}"
            )
            if after:
                print(f"dropped, as they run after it: {show(after)}")
            print(
                f"each case: {pol.repeats} runs, passing after {pol.needed} "
                "passing runs; "
                + ("a fresh VM each" if cfg["fresh_vm"] else "VMs reused")
            )
        return EXIT_OK
    if after:
        print(
            f"dropped, as they run after {subtest}: {show(after)}",
            file=sys.stderr,
        )
    bdir.mkdir(parents=True, exist_ok=True)
    state: dict[str, Any] = {
        "version": STATE_VERSION,
        "kind": KIND,
        "id": bisect_id(bdir),
        "repo": str(repo),
        "config": cfg,
        "hosts": [h.to_dict() for h in hosts],
        "commits": [sha],
        "cases": {},
        "builds": {},
        "runs": [],
        "rounds": [],
        "worktrees": {},
        "started": now(),
        "finished": None,
    }
    held = suite_queue._lock(bdir)
    d = Deps(bdir, state, args.json)
    d.save()
    d.log(
        f"subtests in {bdir}: what {args.suite} {subtest} needs of "
        f"{len(cands)} earlier subtests, at {short(sha)}, on "
        f"{', '.join(h.name for h in hosts)}"
    )
    return _run(d, held)
