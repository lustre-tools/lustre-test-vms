"""What came of a suite queue: each subtest's last word over its jobs'
attempts, the mandatory subtests' outcomes, the cost, summary.json, its
printed form, and the exit status.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from . import (
    ltsh_preflight,
    queue_base,
    random_order,
    suite_plan,
    suite_require,
    suite_run,
    suite_shape,
)
from .queue_base import (
    FRAMEWORK_STEPS,
    _fmt,
    job_shape,
    sibling_exclusions,
    subname,
    suite_label,
    wait_label,
)
from .queue_job import Job
from .vm_state import EXIT_ERROR, EXIT_OK, EXIT_UNMET

# Skips the run's own exclusions make (EXCEPT, ALWAYS_EXCEPT, SLOW,
# whose message replaces the other two): not the shape's doing, so not
# a placed subtest's error.
_EXCLUDED_SKIP = re.compile(r"^skipping ((ALWAYS )?excluded|SLOW) test ")


@dataclass
class Result:
    """One row of an attempt's results; *path* is the results.yml that
    has it, None for a subtest the attempt left without a row."""

    attempt: dict[str, Any]
    name: str
    row: dict[str, Any]
    path: Path | None = None


def job_results(qdir: Path, job: Job) -> dict[str, dict[str, Any]]:
    """Each subtest's last word over the job's attempts.  In a job of an
    inner suite, the outer suite's rows are keyed SUITE/NAME."""
    return job_history(qdir, job)[1]


def job_history(
    qdir: Path, job: Job
) -> tuple[list[Result], dict[str, dict[str, Any]]]:
    """Every result of every attempt in the order they came, and
    job_results(), whose rows are some of the same objects."""
    history: list[Result] = []
    out: dict[str, dict[str, Any]] = {}
    nested = bool(job.outer)
    # Siblings a job excluded (--only 75 --except 75a) are recorded as
    # skipped; they are another job's.
    others = set(job.except_ or []) - set(job.tests or [])
    protected: set[str] = set()
    for att in job.attempts:
        excluded = others | set(sibling_exclusions(job, att.get("only")))
        if att.get("dest") and (
            not att.get("timewarp_requested") or not att.get("collection_error")
        ):
            dest = qdir / att["dest"]
            files = (
                suite_run._discover_results(dest)[0]
                if att.get("timewarp_requested")
                else suite_run._results_files(dest)
            )
            for p in files:
                for s in suite_run.read_results(p):
                    for t in s["subtests"]:
                        name = subname(t["name"])
                        label = s["name"]
                        if nested and t.get("within"):
                            label = suite_label(job)
                        elif nested:
                            name = f"{label}/{name}"
                        if name in excluded:
                            continue
                        row = {"suite": label, **t, "job": job.id}
                        history.append(Result(att, name, row, p))
                        if name in protected and t.get("status") in (
                            "PASS",
                            "SKIP",
                        ):
                            continue
                        if t.get("status") or name not in out:
                            out[name] = row
                        if (
                            att.get("timewarp_requested")
                            and att.get("verdict") == "cleanup-failed"
                            and t.get("status") not in (None, "PASS", "SKIP")
                        ):
                            protected.add(name)
        if (stopped := att.get("interrupted")) and out.get(stopped, {}).get(
            "status", True
        ):
            row = {
                "suite": suite_label(job),
                "name": f"test_{stopped}",
                "status": None,
                "error": att.get("hung")
                or f"guest run {att['verdict']} after this subtest started",
                "job": job.id,
            }
            history.append(Result(att, stopped, row))
            out[stopped] = row
    return history, out


def not_run(job: Job, results: dict[str, dict[str, Any]]) -> list[str]:
    """Planned subtests with no result at all: the suite stopped early,
    or a later run began past them.  A finished run leaves every planned
    subtest a result, a skip included."""
    if job.state not in ("done", "failed") or job.tests is None:
        return []
    skipped: set[str] = set()
    if job.attempts and job.attempts[-1].get("verdict") == "skip":
        skipped.update(job.attempts[-1].get("only") or job.tests)
    return [t for t in job.tests if t not in results and t not in skipped]


def outer_result(
    job: Job, results: dict[str, dict[str, Any]]
) -> dict[str, Any] | None:
    """What a job of an inner suite says of the outer subtest: its own
    row, but FAIL when anything inside failed, since sanity-compr's
    sanityn returns 0 whatever happened.  None before the job has run."""
    missing = not_run(job, results)
    label = job_label(job, results, missing)
    if label in ("pending", "running", "not run"):
        return None
    outer = job.outer or {}
    test = outer["subtest"]
    row = {
        "suite": outer["suite"],
        "name": f"test_{test}",
        "job": job.id,
        "status": "PASS",
        **results.get(suite_label(job), {}),
    }
    bad = [
        n
        for n, r in results.items()
        if "/" not in n and r.get("status") not in ("PASS", "SKIP")
    ] + missing
    if bad:
        row.update(status="FAIL", error=f"failed inside: {' '.join(bad)}")
    elif label == "skip":
        row["status"] = "SKIP"
    elif label != "pass" and row["status"] in ("PASS", "SKIP"):
        row.update(status="FAIL", error=f"its job ended with {label}")
    return row


def outer_results(
    jobs: list[Job],
    results: dict[str, dict[str, dict[str, Any]]],
    excluded: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Each outer subtest over the jobs its inner suite was cut into (one
    entry per suite, environment and subtest)."""
    parts: dict[tuple[str, ...], list[Job]] = {}
    for job in jobs:
        if job.outer:
            key = (suite_label(job), *sorted(job.env or []))
            parts.setdefault(key, []).append(job)
    out = []
    for mine in parts.values():
        rows = [outer_result(j, results[j.id]) for j in mine]
        ran = [r for r in rows if r]
        bad = [r for r in ran if r["status"] not in ("PASS", "SKIP")]
        tags = {j.tag for j in mine}
        broken = [
            f"failed before the run: {x['subtest']}"
            for x in excluded
            if x["status"] == "FAIL" and x["tag"] in tags
        ]
        if bad or broken:
            status = "FAIL"
        elif len(ran) < len(rows):
            status = "not run"
        elif all(r["status"] == "SKIP" for r in ran):
            status = "SKIP"
        else:
            status = "PASS"
        out.append(
            {
                **(mine[0].outer or {}),
                "env": mine[0].env or [],
                "shape": job_shape(mine[0]),
                "inner_suite": mine[0].suite,
                "status": status,
                "duration": sum(
                    int(r["duration"])
                    for r in ran
                    if str(r.get("duration", "")).isdigit()
                ),
                "error": "; ".join(
                    dict.fromkeys(
                        [
                            str(r.get("error") or r["status"] or "unfinished")
                            for r in bad
                        ]
                        + broken
                    )
                ),
                "jobs": [j.id for j in mine],
                "failed_jobs": [r["job"] for r in bad],
            }
        )
    return out


def broke_off(att: dict[str, Any]) -> bool:
    """Whether the attempt's run ended before its time: it crashed, hung,
    died, or could not be started or copied.  An eviction is ltvm's own
    doing."""
    return att.get("verdict") not in (None, "done", "skip", "evicted")


def in_no_subtest(job: Job, history: list[Result]) -> list[dict[str, Any]]:
    """The attempts before the last that broke off in no known subtest,
    so that no subtest's result says it."""
    known = [r.attempt for r in history if not r.row.get("status")]
    return [
        a
        for a in job.attempts[:-1]
        if broke_off(a) and not any(a is k for k in known)
    ]


def job_label(
    job: Job,
    results: dict[str, dict[str, Any]],
    missing: list[str] | None = None,
) -> str:
    if not job.attempts:
        return "not run" if job.state != "pending" else "pending"
    last = job.attempts[-1]["verdict"]
    if job.state == "running":
        return "running"
    if any(a.get("uncollected_failure") for a in job.attempts):
        return "fail"
    if last in ("done", "skip"):
        bad = (
            missing
            or any(broke_off(a) for a in job.attempts)
            or any(
                not r.get("status") or r["status"] not in ("PASS", "SKIP")
                for r in results.values()
            )
        )
        if bad:
            return "fail"
        return "skip" if last == "skip" else "pass"
    return str(last)


def _default_size(cfg: dict[str, Any], shape: str) -> tuple[int, int, int]:
    """Nodes, vCPUs and MB of *shape* as the queue's config defines it,
    for a VM whose own size was not recorded."""
    spec = (cfg.get("shapes") or {}).get(shape)
    if not spec:
        spec = (
            suite_shape.cluster_default(cfg)
            if shape == suite_shape.CLUSTER
            else suite_shape.single_default(cfg)
        )
    return suite_shape.size(spec)


def placed_skip(job: Job, r: dict[str, Any]) -> bool:
    """A skip of a subtest the split file put on this job's shape, for
    a reason other than the run's own exclusions: the shape may be too
    small for it."""
    return (
        bool(job.placed)
        and r.get("status") == "SKIP"
        and not _EXCLUDED_SKIP.match(str(r.get("error") or ""))
    )


# Why a queue failed (summary.json's fail_reasons).
JOB_FAILED = "a job failed"
PLACED_SKIPPED = "a subtest skipped on the shape it was placed on"
MANDATORY_UNMET = "mandatory subtest not passed"


def mandatory_report(
    qdir: Path,
    state: dict[str, Any],
    results: dict[str, dict[str, dict[str, Any]]] | None = None,
    job: Job | None = None,
) -> dict[str, Any] | None:
    """Each mandatory subtest's outcome (suite_require's report) in
    every queued selection that runs it, only *job*'s with *job*, and
    those that do not meet the queue's --require; None for a queue
    without mandatory subtests.  *results* is job_results by job id."""
    rec = must_run_record(state)
    if not rec:
        return None
    mode = (state.get("config") or {}).get(
        "require"
    ) or suite_require.DEFAULT_MODE
    cache = dict(results or {})
    jobs: list[Job] = state["jobs"]
    tests: list[dict[str, Any]] = []
    for m in rec.get("subtests", ()):
        name = m["subtest"]
        for tag in m.get("jobs") or []:
            runs = [
                j
                for j in jobs
                if (j.tag or j.suite) == tag
                and (
                    j.tests is None
                    or name in j.tests
                    or runs_outer(j, m["suite"], name)
                )
            ]
            if job is not None and all(j is not job for j in runs):
                continue
            rows = []
            for j in runs:
                if j.id not in cache:
                    cache[j.id] = job_results(qdir, j)
                if runs_outer(j, m["suite"], name):
                    if row := outer_result(j, cache[j.id]):
                        rows.append(row)
                elif name in cache[j.id]:
                    rows.append(cache[j.id][name])
            entry = suite_require.outcome(name, rows)
            if not rows and any(
                j.attempts and j.attempts[-1].get("verdict") == "skip"
                for j in runs
            ):
                entry.update(
                    result=suite_require.SKIPPED,
                    reason="the suite skipped itself",
                )
            elif not rows:
                entry["reason"] = "no result: its job did not reach it"
            tests.append(
                {
                    "suite": m["suite"],
                    "tag": tag,
                    **entry,
                    "jobs": [j.id for j in runs],
                    "why": m.get("reasons") or [],
                }
            )
    if job is None:
        excluded = (state.get("config") or {}).get("header_exclusions", ())
        for wanted in rec.get("not_planned", ()):
            for row in excluded:
                if (
                    row["suite"] != wanted["suite"]
                    or row["subtest"] != wanted["name"]
                ):
                    continue
                entry = suite_require.outcome(
                    row["subtest"],
                    [{"status": row["status"], "error": row["reason"]}],
                )
                tests.append(
                    {
                        "suite": row["suite"],
                        "tag": row["tag"],
                        **entry,
                        "jobs": [],
                        "why": wanted.get("reasons") or [],
                    }
                )
    if not tests:
        return None
    report = {"require": mode, **suite_require.tally(tests)}
    report["unmet"] = suite_require.unmet(report, mode)
    return report


def runs_outer(job: Job, suite: str, test: str) -> bool:
    """Is the job a share of *suite*'s *test*, which runs a suite?"""
    return job.outer == {"suite": suite, "subtest": test}


def mandatory_line(m: dict[str, Any]) -> str:
    return f"{m['tag']} {suite_require.describe(m)}"


def _order_check(qdir: Path, att: dict[str, Any]) -> dict[str, Any]:
    """A random-order attempt's check of its order, for the summary."""
    if not att.get("dest"):
        return {}
    rep = random_order.report(qdir / att["dest"])
    if rep is None:
        return {}
    keep = ("applied", "matches", "planned", "started", "hook")
    return {"random_order": {k: rep[k] for k in keep if k in rep}}


def summarize(qdir: Path, state: dict[str, Any]) -> dict[str, Any]:
    jobs: list[Job] = state["jobs"]
    suites: dict[str, dict[str, Any]] = {}
    jobs_out: list[dict[str, Any]] = []
    failures: list[dict[str, Any]] = []
    placed_skips: list[dict[str, Any]] = []
    check_placed = bool((state.get("config") or {}).get("placed_skips_fail"))
    busy: dict[str, float] = {}
    results: dict[str, dict[str, dict[str, Any]]] = {}

    def bucket(
        tag: str, suite: str, shape: str, env: list[str]
    ) -> dict[str, Any]:
        return suites.setdefault(
            tag,
            {
                "suite": suite,
                "env": env,
                "shape": shape,
                "pass": 0,
                "fail": 0,
                "skip": 0,
                "unfinished": 0,
                "not_run": 0,
                "jobs": 0,
                "jobs_failed": 0,
            },
        )

    for job in jobs:
        history, res = job_history(qdir, job)
        results[job.id] = res
        missing = not_run(job, res)
        label = job_label(job, res, missing)
        tag = job.tag or job.suite
        s = bucket(tag, suite_label(job), job_shape(job), job.env or [])
        s["jobs"] += 1
        if label not in ("pass", "fail", "skip"):
            s["jobs_failed"] += 1
        for name, r in res.items():
            st = r.get("status")
            if job.outer and name == suite_label(job):
                continue  # outer_results
            if name.rpartition("/")[2] in FRAMEWORK_STEPS and st in (
                "PASS",
                "SKIP",
            ):
                continue
            if not st:
                s["unfinished"] += 1
                failures.append({**r, "status": "unfinished"})
            elif st == "PASS":
                s["pass"] += 1
            elif st == "SKIP":
                s["skip"] += 1
                if check_placed and placed_skip(job, r):
                    placed_skips.append(
                        {
                            "suite": suite_label(job),
                            "name": name,
                            "shape": job_shape(job),
                            "error": r.get("error", ""),
                            "job": job.id,
                        }
                    )
            else:
                s["fail"] += 1
                failures.append(r)
        for att in job.attempts:
            if att.get("uncollected_failure"):
                s["fail"] += 1
                failures.append(
                    {
                        "suite": suite_label(job),
                        "name": f"run {att['run_id']}",
                        "status": "results unavailable",
                        "error": f"completed with rc={att.get('rc')}",
                        "job": job.id,
                    }
                )
        failures += [
            {
                "suite": suite_label(job),
                "name": f"run {att['run_id']}",
                "status": att["verdict"],
                "error": "in no known subtest",
                "job": job.id,
            }
            for att in in_no_subtest(job, history)
        ]
        if check_placed and job.placed and label == "skip":
            # The suite skipped itself before any subtest (too few
            # clients for it, say): every placed subtest went unrun.
            placed_skips.append(
                {
                    "suite": suite_label(job),
                    "name": " ".join(job.tests or []) or "(suite)",
                    "shape": job_shape(job),
                    "error": "the suite skipped itself",
                    "job": job.id,
                }
            )
        s["not_run"] += len(missing)
        for t in missing:
            failures.append(
                {
                    "suite": suite_label(job),
                    "name": f"test_{t}",
                    "status": "not run",
                    "job": job.id,
                }
            )
        wall = 0.0
        for att in job.attempts:
            if att.get("ended"):
                took = att["ended"] - att["started"]
                wall += took
                sh = str(att.get("shape") or job_shape(job))
                busy[sh] = busy.get(sh, 0.0) + took
        jobs_out.append(
            {
                "id": job.id,
                "suite": suite_label(job),
                "shape": job_shape(job),
                "result": label,
                "state": job.state,
                "est_s": job.est,
                "wall_s": round(wall),
                "evictions": int(job.evictions or 0),
                "attempts": [
                    {
                        "vm": a["vm"],
                        "verdict": a["verdict"],
                        "wall_s": (
                            round(a["ended"] - a["started"])
                            if a.get("ended")
                            else None
                        ),
                        "paused_s": a.get("paused_s") or 0,
                        "dir": a.get("dest") or a.get("diagnostics"),
                        **(
                            {"run_id": a["run_id"], "rc": a.get("rc")}
                            if a.get("uncollected_failure")
                            else {}
                        ),
                        **(
                            {"collection_error": a["collection_error"]}
                            if a.get("collection_error")
                            else {}
                        ),
                        **(
                            {"cleanup_unconfirmed": True}
                            if a.get("cleanup_unconfirmed")
                            else {}
                        ),
                        **(
                            {"timewarp_requested": True}
                            if a.get("timewarp_requested")
                            else {}
                        ),
                        **(
                            {"timewarp": a["timewarp"]}
                            if "timewarp" in a
                            else {}
                        ),
                        **(
                            {"lost_s": a["lost_s"]}
                            if a.get("verdict") == "evicted"
                            else {}
                        ),
                        **(
                            {"mount_state": a["mount_state"]}
                            if a.get("mount_state")
                            else {}
                        ),
                        **({"start": a["start"]} if a.get("start") else {}),
                        **_order_check(qdir, a),
                    }
                    for a in job.attempts
                ],
            }
        )
    cfg = state.get("config") or {}
    excluded = cfg.get("header_exclusions") or []
    for row in excluded:
        outcome = row["status"].lower()
        info = bucket(row["tag"], row["suite"], row["shape"], [])
        info[outcome] += 1
        if outcome == "fail":
            failures.append(
                {
                    "suite": row["suite"],
                    "name": f"test_{row['subtest']}"
                    if row["subtest"] != "(suite)"
                    else "(suite)",
                    "status": "FAIL",
                    "error": row["reason"],
                    "job": "pre-run",
                }
            )
    outers = outer_results(jobs, results, excluded)
    for o in outers:
        # Beside the outer suite's other subtests, if any ran.
        tag = next(
            (
                (j.tag or j.suite)
                for j in jobs
                if j.suite == o["suite"] and not j.outer and j.env == o["env"]
            ),
            suite_plan.SuiteSpec(o["suite"], o["env"]).tag,
        )
        o["tag"] = tag
        info = bucket(tag, o["suite"], o["shape"], o["env"])
        kind = {"not run": "not_run"}.get(o["status"], o["status"].lower())
        info[kind] += 1
        if o["status"] == "FAIL":
            failures.append(
                {
                    **o,
                    "name": f"test_{o['subtest']}",
                    "job": ", ".join(o["failed_jobs"]) or "pre-run",
                }
            )
    mandatory = mandatory_report(qdir, state, results)
    for j in jobs_out:
        mine = [
            m
            for m in (mandatory or {}).get("tests", [])
            if j["id"] in m["jobs"]
        ]
        if mine:
            j["mandatory"] = mine
    t_end = state.get("finished") or queue_base.now()
    cost = _cost(state, busy, t_end)
    started = state.get("started")
    out: dict[str, Any] = {
        "memory_watch": _watch_summary(state, busy),
        "queue_dir": str(qdir),
        "wall_s": round(t_end - started) if started else None,
        "suites": list(suites.values()),
        "slow_left_out": [
            f"{suite_label(job)} {name.removeprefix('test_')}"
            for job in jobs
            for name, r in results[job.id].items()
            if r.get("status") == "SKIP"
            and str(r.get("error") or "").startswith("skipping SLOW test ")
        ],
        "suite_tags": list(suites),
        "jobs": jobs_out,
        "failures": [
            {
                "suite": f["suite"],
                "name": f["name"],
                "status": f["status"],
                "duration": f.get("duration"),
                "error": f.get("error", ""),
                "job": f["job"],
            }
            for f in failures
        ],
        "placed_skips": placed_skips,
        "mount_state_changes": [
            {
                "job": j.id,
                "vm": a["vm"],
                "changed": a["mount_state"]["changed"],
                "suspects": a["mount_state"].get("suspects") or [],
            }
            for j in jobs
            for a in j.attempts
            if (a.get("mount_state") or {}).get("changed")
        ],
        "cost": cost,
    }
    if outers:
        out["nested"] = outers
    snaps = _snapshot_summary(state)
    if snaps:
        out["snapshots"] = snaps
    ro = (state.get("config") or {}).get("random_order")
    if ro:
        checks = [
            (j["id"], a["random_order"])
            for j in jobs_out
            for a in j["attempts"]
            if "random_order" in a
        ]
        out["random_order"] = {
            **ro,
            "attempts_checked": len(checks),
            "not_as_planned": sorted(
                {jid for jid, c in checks if not c["matches"]}
            ),
        }
    if state.get("dial"):
        out["dial"] = state["dial"]
    must_run = must_run_record(state)
    if must_run:
        out["must_run"] = must_run
    if mandatory:
        out["mandatory"] = mandatory
    reasons = []
    if any(row["status"] == "FAIL" for row in excluded) or not all(
        j["result"] in ("pass", "skip") for j in jobs_out
    ):
        reasons.append(JOB_FAILED)
    if placed_skips:
        reasons.append(PLACED_SKIPPED)
    if mandatory and mandatory["unmet"]:
        reasons.append(MANDATORY_UNMET)
    out["result"] = "fail" if reasons else "pass"
    out["fail_reasons"] = reasons
    preflight = []
    for job in jobs:
        for attempt in job.attempts:
            if not attempt.get("dest"):
                continue
            report = qdir / attempt["dest"] / ltsh_preflight.REPORT
            if report.is_file():
                for line in report.read_text(errors="replace").splitlines():
                    parts = line.split("\t", 2)
                    if len(parts) == 3:
                        test, key, message = parts
                        preflight.append(
                            {
                                "job": job.id,
                                "suite": suite_label(job),
                                "subtest": test,
                                "field": key,
                                "message": message,
                            }
                        )
    if preflight:
        out["header_preflight"] = preflight
        if cfg.get("verbose_exclusions"):
            out["verbose_exclusions"] = True
    if excluded:
        out["excluded"] = excluded
        if cfg.get("verbose_exclusions"):
            out["verbose_exclusions"] = True
    if cfg.get("image_lustre"):
        out["image_lustre"] = cfg["image_lustre"]
    if cfg.get("interop"):
        out["interop"] = {
            **cfg["interop"],
            "client_tree": cfg.get("lustre_tree"),
            "client_target": cfg.get("target"),
            "client_kernel": cfg.get("kernel"),
        }
    return out


def _snapshot_summary(state: dict[str, Any]) -> dict[str, Any] | None:
    """How the attempts of a --snapshots queue started, and what the
    snapshots and restores took."""
    if not (state.get("config") or {}).get("snapshots"):
        return None
    jobs: list[Job] = state["jobs"]
    starts: dict[str, int] = {}
    restore_s: list[float] = []
    for j in jobs:
        for a in j.attempts:
            st = a.get("start") or {}
            how = str(st.get("from") or "unknown")
            starts[how] = starts.get(how, 0) + 1
            if st.get("restore_s") is not None:
                restore_s.append(float(st["restore_s"]))
    taken = [r["snapshot"] for r in state["vms"] if r.get("snapshot")]
    off = {
        r["name"]: r["snapshot_off"]
        for r in state["vms"]
        if r.get("snapshot_off")
    }

    def mean(xs: list[float]) -> float | None:
        return round(sum(xs) / len(xs), 1) if xs else None

    return {
        "starts": starts,
        "taken": len(taken),
        "mount_s": mean([float(t.get("mount_s") or 0) for t in taken]),
        "save_s": mean([float(t.get("save_s") or 0) for t in taken]),
        "bytes": mean([float(t.get("bytes") or 0) for t in taken]),
        "restores": len(restore_s),
        "restore_s": mean(restore_s),
        "restore_max_s": max(restore_s) if restore_s else None,
        "without": off,
    }


def _watch_summary(
    state: dict[str, Any], busy: dict[str, float]
) -> dict[str, Any] | None:
    """Evictions and pauses, and the test work they cost: an evicted
    attempt's run, less its time paused, is run again; a pause holds
    the machine with its job stopped."""
    jobs: list[Job] = state["jobs"]
    atts = [a for j in jobs for a in j.attempts]
    events = state.get("watch_events") or []
    if not events and not any(
        a.get("verdict") == "evicted" or a.get("pauses") for a in atts
    ):
        return None
    test_s = sum(busy.values())
    lost = sum(
        float(a.get("lost_s") or 0)
        for a in atts
        if a.get("verdict") == "evicted"
    )
    paused = sum(float(a.get("paused_s") or 0) for a in atts)
    kinds: dict[str, int] = {}
    for e in events:
        key = f"{e['kind']}_{e['what']}"
        kinds[key] = kinds.get(key, 0) + 1
    return {
        "evictions": sum(1 for a in atts if a.get("verdict") == "evicted"),
        "pauses": sum(int(a.get("pauses") or 0) for a in atts),
        "evicted_work_s": round(lost),
        "paused_s": round(paused),
        "test_s": round(test_s),
        "evicted_share": round(lost / test_s, 4) if test_s else None,
        "actions": kinds,
    }


def _cost(
    state: dict[str, Any], busy: dict[str, float], t_end: float
) -> dict[str, Any]:
    """Machine time per shape and in all.  A machine costs from QEMU's
    start (the first node's, on a cluster) to its destroy; before it,
    create waited for host memory, or failed.  vm_hours counts each
    node (a 4-node cluster's hour is 4 VM-hours), vcpu_hours and
    gb_hours the guests' vCPUs and RAM summed over its nodes; busy,
    setup and idle are shares of the machine's own time."""
    cfg = state.get("config") or {}
    keys = (
        "machine",
        "vm",
        "vcpu",
        "mb",
        "setup",
        "wait",
        "busy",
    )
    per: dict[str, dict[str, float]] = {}
    made: dict[str, list[int]] = {}

    def acc(shape: str) -> dict[str, float]:
        return per.setdefault(shape, {k: 0.0 for k in keys})

    by_reason: dict[str, dict[str, float]] = {}
    for rec in state["vms"]:
        shape = str(rec.get("shape") or "single")
        nodes = int(rec.get("nodes") or 1)
        m = made.setdefault(shape, [0, 0])
        m[0] += 1
        m[1] += nodes
        a = acc(shape)
        end = rec["destroyed"] or t_end
        born = rec.get("booted") or (rec["up"] and rec["created"])
        if not born:
            continue
        waited = max(0.0, born - rec["created"])
        a["wait"] += waited
        r = by_reason.setdefault(shape, {})
        waits = rec.get("waits")
        if waits is None:
            r["unknown"] = r.get("unknown", 0.0) + waited
        else:
            for reason, secs in waits.items():
                r[reason] = r.get(reason, 0.0) + float(secs)
            rest = waited - sum(float(v) for v in waits.values())
            if rest > 0:
                r["create"] = r.get("create", 0.0) + rest
        life = max(0.0, end - born)
        a["machine"] += life
        a["vm"] += life * nodes
        a["setup"] += max(0.0, (rec["up"] or end) - born)
        _, vcpus, mb = _default_size(cfg, shape)
        a["vcpu"] += life * float(rec["vcpus"] or vcpus)
        a["mb"] += life * float(rec["mem"] or mb)
    for shape, b in busy.items():
        acc(shape)["busy"] += b

    def out(
        a: dict[str, float], m: list[int], why: dict[str, float]
    ) -> dict[str, Any]:
        return {
            "machines_made": m[0],
            "vms_made": m[1],
            "machine_hours": round(a["machine"] / 3600, 3),
            "vm_hours": round(a["vm"] / 3600, 3),
            "vcpu_hours": round(a["vcpu"] / 3600, 3),
            "gb_hours": round(a["mb"] / 1024 / 3600, 3),
            "busy_hours": round(a["busy"] / 3600, 3),
            "setup_hours": round(a["setup"] / 3600, 3),
            "idle_hours": round(
                max(0.0, a["machine"] - a["busy"] - a["setup"]) / 3600, 3
            ),
            "busy_share": (
                round(a["busy"] / a["machine"], 3) if a["machine"] else None
            ),
            # All of the wait before boot, whatever held it, as
            # wait_hours_by_reason splits it.
            "memory_wait_hours": round(a["wait"] / 3600, 3),
            "wait_hours_by_reason": {
                k: round(v / 3600, 3) for k, v in why.items() if v > 0
            },
        }

    total = {k: sum(a[k] for a in per.values()) for k in keys}
    m_total = [
        sum(m[0] for m in made.values()),
        sum(m[1] for m in made.values()),
    ]
    why_total: dict[str, float] = {}
    for r in by_reason.values():
        for k, v in r.items():
            why_total[k] = why_total.get(k, 0.0) + v
    cost = out(total, m_total, why_total)
    cost["shapes"] = {
        shape: out(a, made.get(shape, [0, 0]), by_reason.get(shape, {}))
        for shape, a in per.items()
    }
    return cost


def _cost_line(label: str, c: dict[str, Any]) -> str:
    share = (
        f"{c['busy_share'] * 100:.0f}%" if c["busy_share"] is not None else "-"
    )
    over = (
        f"{c['vms_made']} VMs"
        if c["vms_made"] == c["machines_made"]
        else f"{c['machines_made']} machine"
        f"{'' if c['machines_made'] == 1 else 's'}, {c['vms_made']} VMs"
    )
    return (
        f"  {label:<10} {c['vm_hours']:.2f} VM-h over {over}: "
        f"{c['vcpu_hours']:.2f} vCPU-h, {c['gb_hours']:.2f} GB-h; "
        f"busy {share} (create+deploy {c['setup_hours']:.2f} h, "
        f"idle {c['idle_hours']:.2f} h of {c['machine_hours']:.2f} h)"
    )


def print_summary(summary: dict[str, Any]) -> None:
    print_exclusions(
        summary.get("excluded", []),
        {j["suite"] for j in summary["jobs"]},
        verbose=bool(summary.get("verbose_exclusions")),
    )
    print(
        f"queue {summary['queue_dir']}: {len(summary['jobs'])} jobs, "
        f"wall {_fmt(summary['wall_s'])}"
    )
    if preflight := summary.get("header_preflight"):
        print(f"  {len(preflight)} deployed-header preflight warnings")
        if summary.get("verbose_exclusions"):
            for row in preflight:
                print(
                    f"  {row['suite']} {row['subtest']} {row['field']}: {row['message']}"
                )
    io = summary.get("interop")
    if io:
        sides = [
            f"{what} {io[key] or '?'}"
            for what, key in (
                ("servers", "server_version"),
                ("MDS", "mds_version"),
                ("OSS", "oss_version"),
                ("MGS", "mgs_version"),
                ("clients", "client_version"),
            )
            if key in io
        ]
        print(f"  interop: {', '.join(sides)}")
    print(
        f"  {'suite':<32} {'pass':>5} {'fail':>5} {'skip':>5} "
        f"{'unfin':>5} {'norun':>5}  jobs"
    )
    for tag, s in zip(summary["suite_tags"], summary["suites"]):
        bad = (
            f" ({s['jobs_failed']} did not finish)" if s["jobs_failed"] else ""
        )
        print(
            f"  {tag:<32} {s['pass']:>5} {s['fail']:>5} {s['skip']:>5} "
            f"{s['unfinished']:>5} {s['not_run']:>5}  {s['jobs']}{bad}"
        )
    if slow := summary.get("slow_left_out"):
        print(f"  left out without --slow: {', '.join(slow)}")
    print(f"  {'job':<32} {'result':<12} {'est':>7} {'wall':>7}  machine")
    for j in summary["jobs"]:
        vms = ",".join(a["vm"] for a in j["attempts"]) or "-"
        print(
            f"  {j['id']:<32} {j['result']:<12} {_fmt(j['est_s']):>7} "
            f"{_fmt(j['wall_s']):>7}  {vms}"
        )
    for f in summary["failures"]:
        print(
            f"  {f['status']} {f['suite']} {f['name']} "
            f"({f.get('duration') or '?'}s, {f['job']}): {f['error']}"
        )
    placed = summary.get("placed_skips") or []
    if placed:
        print(
            f"  {len(placed)} subtests skipped on the shape the subtests "
            f"file put them on (an error: the shape may be too small)"
        )
    for f in placed:
        print(
            f"  SKIP@{f['shape']} {f['suite']} {f['name']} ({f['job']}): "
            f"{f['error']}"
        )
    mand = summary.get("mandatory")
    if mand:
        c = mand["counts"]
        print(
            f"  mandatory: {c['passed']} of {len(mand['tests'])} passed "
            f"(--require {mand['require']})"
        )
        unmet = mand["unmet"]
        for m in mand["not_passed"]:
            loud = (
                "MANDATORY NOT PASSED"
                if m in unmet
                else "warning: mandatory subtest not passed"
            )
            print(f"  {loud}: {mandatory_line(m)}; {'; '.join(m['why'])}")
    sn = summary.get("snapshots")
    for m in summary.get("mount_state_changes") or []:
        left = "; ".join(
            f"{c['name']} {c['was']} to {c['now']}" for c in m["changed"]
        )
        hint = f" (ltsh: {', '.join(m['suspects'])})" if m["suspects"] else ""
        after = (
            "the next job restored the snapshot"
            if sn and m["vm"] not in sn["without"]
            else "mount not reused"
        )
        print(f"  {m['job']} passed but left {left}{hint}; {after}")
    if sn:
        how = ", ".join(f"{n} {k}" for k, n in sorted(sn["starts"].items()))
        print(
            f"  snapshots: {sn['taken']} taken (mount {_fmt(sn['mount_s'])}, "
            f"save {_fmt(sn['save_s'])} each), {sn['restores']} restores "
            f"({_fmt(sn['restore_s'])} each); jobs started by {how}"
        )
        for name, why in sorted(sn["without"].items()):
            print(f"  {name} ran without a snapshot: {why}")
    c = summary["cost"]
    shapes = c.get("shapes") or {}
    if len(shapes) > 1:
        for name, sc in shapes.items():
            print(_cost_line(name, sc))
    print(_cost_line("total", c))
    w = summary.get("memory_watch")
    if w:
        share = (
            f", {w['evicted_share'] * 100:.1f}% of test time"
            if w["evicted_share"] is not None
            else ""
        )
        builds = w["actions"].get("build_kill", 0)
        print(
            f"  memory watch: {w['evictions']} evictions lost "
            f"{_fmt(w['evicted_work_s'])} of test work{share}; "
            f"{w['pauses']} pauses held jobs {_fmt(w['paused_s'])}"
            + (f"; {builds} builds killed" if builds else "")
        )
    if c["memory_wait_hours"]:
        why = c.get("wait_hours_by_reason") or {}
        parts = ", ".join(
            f"{h:.2f} h {wait_label(r)}"
            for r, h in sorted(why.items(), key=lambda w: -w[1])
        )
        print(
            f"  machines waited {c['memory_wait_hours']:.2f} h before "
            "boot (not counted)" + (f": {parts}" if parts else "")
        )
    d = summary.get("dial")
    if d:
        where = d.get("table") or (
            f"{Path(summary['queue_dir']) / 'summary.json'}, under "
            "dial.left_out_by"
        )
        print(
            f"  dial {d['pct']}%: {d['left_out']} subtests left out of this "
            f"run, listed in {where}"
        )
    ro = summary.get("random_order")
    if ro:
        off = ro["not_as_planned"]
        print(
            f"  random order: seed {ro['seed']}; "
            + (
                f"warning: {len(off)} job(s) did not run in the planned "
                f"order ({', '.join(off)})"
                if off
                else f"{ro['attempts_checked']} attempts ran in the planned order"
            )
        )
        print(f"  replay: {ro['replay']}")
    if summary.get("fail_reasons"):
        print(f"  result: fail ({'; '.join(summary['fail_reasons'])})")


def must_run_record(state: dict[str, Any]) -> dict[str, Any] | None:
    """The queue's mandatory subtests; queues written before --must-run
    was named keep them as `required`."""
    return state.get("must_run") or state.get("required")


def print_exclusions(
    rows: list[dict[str, str]], suites: set[str], *, verbose: bool = False
) -> None:
    for status, label in (("SKIP", "skips"), ("FAIL", "failures")):
        found = [row for row in rows if row["status"] == status]
        if found:
            print(f"{len(found)} pre-run {label}")
            if verbose:
                for row in found:
                    print(
                        f"  {status} {row['tag']} {row['subtest']}: {row['reason']}"
                    )
    for suite in dict.fromkeys(row["suite"] for row in rows):
        if suite not in suites:
            print(f"{suite}: all selected subtests left out before the run")


def queue_exit(summary: dict[str, Any]) -> int:
    """EXIT_UNMET when nothing failed but a mandatory subtest did not
    meet --require; a failed job or placed skip is EXIT_ERROR."""
    reasons = summary.get("fail_reasons") or []
    if not reasons:
        return EXIT_OK
    return EXIT_UNMET if reasons == [MANDATORY_UNMET] else EXIT_ERROR
