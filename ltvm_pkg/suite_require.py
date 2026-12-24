"""The subtests a suite run asked for, and what became of each.

auster's results.yml has a row for the framework's setup and cleanup
as well as for each subtest, and a subtest it never reached, or a name
the suite does not have, has no row at all.  So a run asked for
`--only "24H 100 99999"` could end with two PASS rows (setup and
cleanup), two SKIPs and exit 0 although nothing requested had run.

For a run given an explicit selection (--only, or ONLY= and
<suite>_ONLY= in its environment) `suite run` resolves that selection
against the deployed test scripts before it starts the run, the way
test-framework.sh's build_test_filter reads ONLY (a bare number names
its lettered subtests, N-M a numeric span), narrows it by --except,
--start-at and --stop-at, and saves it in the run as requested.json.
judge() joins it to the parsed results: each requested subtest passed,
failed, skipped (with the framework's reason) or is missing (no row:
a name the suite does not have, or the run stopped before it).
Unless --require none, a run whose requested subtests are not met
exits 5.  `suite queue` judges its mandatory subtests with the same
outcome, tally and unmet.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

from . import suite_plan

# Rows test-framework.sh writes around the subtests (check_and_setup_lustre
# and check_and_cleanup_lustre), not subtests anything asked for.
FRAMEWORK_ROWS = frozenset({"setup", "cleanup"})

REQUESTED_FILE = "requested.json"

# --require: "pass" (the default) wants every requested subtest to
# pass; "ran" lets one skip (the framework said why) but not fail or go
# missing; "none" only reports.
REQUIRE_MODES = ("pass", "ran", "none")
DEFAULT_MODE = "pass"

PASSED, FAILED, SKIPPED, MISSING = "passed", "failed", "skipped", "missing"


def is_framework(name: str) -> bool:
    return suite_plan.subtest_name(name) in FRAMEWORK_ROWS


def _words(value: str) -> list[str]:
    return [w for w in re.split(r"[\s,+]+", value) if w]


def suite_vars(env: list[str], suite: str, kind: str) -> str:
    """The value of <suite>_ONLY or <suite>_EXCEPT (*kind*) in *env*,
    which the framework honours in either case, as it does."""
    name = suite.replace("-", "_") + "_" + kind
    values: dict[str, str] = {}
    for item in env:
        k, _, v = item.partition("=")
        if k in (name, name.upper()):
            values[k] = v
    return values.get(name, "") or values.get(name.upper(), "")


def selection(
    suite: str,
    only: str | None,
    except_: str | None,
    start_at: str | None,
    stop_at: str | None,
    env: list[str],
) -> dict[str, str] | None:
    """The run's explicit selection, or None for a whole-suite run (a
    span or an exclusion alone narrows a suite; it requests nothing)."""
    words = " ".join(
        w for w in (only or "", suite_vars(env, suite, "ONLY")) if w
    )
    if not words.strip():
        return None
    out = {"only": words}
    excl = " ".join(
        w for w in (except_ or "", suite_vars(env, suite, "EXCEPT")) if w
    )
    if excl:
        out["except"] = excl
    if start_at:
        out["start_at"] = start_at
    if stop_at:
        out["stop_at"] = stop_at
    return out


def resolve(
    suite: str, sel: dict[str, str], listed: list[str] | None
) -> dict[str, Any]:
    """The requested subtests, in run order, and the words that name
    none of the suite's.  *listed* is the suite's run order
    (suite_plan.list_subtests); None when it cannot be read, and then
    each word stands for itself and judge() matches rows the way the
    framework would."""
    words = _words(sel["only"])
    out: dict[str, Any] = {
        "suite": suite,
        **sel,
        "listed": listed is not None,
        "tests": [],
        "unknown": [],
    }
    if listed is None:
        out["tests"] = [suite_plan.subtest_name(w) for w in words]
        return out
    picked: set[str] = set()
    for w in words:
        hit = suite_plan.framework_only(listed, suite_plan.subtest_name(w))
        if hit:
            picked.update(hit)
        elif w not in out["unknown"]:
            out["unknown"].append(w)
    if "except" in sel:
        picked -= set(
            suite_plan.framework_only(
                listed,
                " ".join(
                    suite_plan.subtest_name(w) for w in _words(sel["except"])
                ),
            )
        )
    if "start_at" in sel or "stop_at" in sel:
        span = f"{sel.get('start_at', '')}..{sel.get('stop_at', '')}"
        try:
            inside = suite_plan.select(listed, [span], suite, strict=False)
        except suite_plan.PlanError:
            inside = []
        if inside:
            picked &= set(inside)
    out["tests"] = [t for t in listed if t in picked]
    return out


def save(dest: Path, requested: dict[str, Any]) -> None:
    (dest / REQUESTED_FILE).write_text(json.dumps(requested, indent=1) + "\n")


def load(root: Path) -> dict[str, Any] | None:
    try:
        data = json.loads((root / REQUESTED_FILE).read_text())
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) and "tests" in data else None


def _matches(word: str, name: str) -> bool:
    """A row the framework would have run for ONLY=*word*."""
    return bool(suite_plan.framework_only([name], word))


def verdict(rows: list[dict[str, Any]]) -> tuple[str, str | None]:
    """One subtest's result and reason from its results rows."""
    if not rows:
        return MISSING, "no result: the run ended before it"
    for r in rows:
        if not r.get("status"):
            return FAILED, "unfinished: the suite stopped during it"
    for r in rows:
        if r["status"] not in ("PASS", "SKIP"):
            return FAILED, r.get("error") or r["status"]
    if all(r["status"] == "PASS" for r in rows):
        return PASSED, None
    skip = next(r for r in rows if r["status"] == "SKIP")
    return SKIPPED, skip.get("error") or None


def judge(
    requested: dict[str, Any], suites: list[dict[str, Any]]
) -> dict[str, Any]:
    """Each requested subtest's result against the parsed results
    (suite_run.parse_results), with counts and the ones that did not
    pass."""
    rows = [
        {**t, "name": suite_plan.subtest_name(t["name"])}
        for s in suites
        for t in s["subtests"]
        if not is_framework(t["name"])
    ]
    tests: list[dict[str, Any]] = []
    for name in requested["tests"]:
        if requested.get("listed", True):
            mine = [r for r in rows if r["name"] == name]
        else:
            mine = [r for r in rows if _matches(name, r["name"])]
        entry = outcome(name, mine)
        if entry["result"] == MISSING and not requested.get("listed", True):
            entry["reason"] = (
                "no result (the suite's subtests could not be listed)"
            )
        tests.append(entry)
    for word in requested.get("unknown", []):
        tests.append(
            {
                "name": word,
                "result": MISSING,
                "reason": f"{requested['suite']} has no such subtest",
            }
        )
    if not tests:
        tests.append(
            {
                "name": requested["only"],
                "result": MISSING,
                "reason": "no subtest left after --except, --start-at "
                "and --stop-at",
            }
        )
    return {"selection": requested["only"], **tally(tests)}


def outcome(name: str, rows: list[dict[str, Any]]) -> dict[str, Any]:
    """*name*'s entry in a report: its result, and the reason unless it
    passed."""
    result, reason = verdict(rows)
    entry: dict[str, Any] = {"name": name, "result": result}
    if reason:
        entry["reason"] = reason
    return entry


def tally(tests: list[dict[str, Any]]) -> dict[str, Any]:
    """A report of *tests* (outcome entries): them, counts by result,
    and the ones that did not pass."""
    counts = {k: 0 for k in (PASSED, FAILED, SKIPPED, MISSING)}
    for t in tests:
        counts[t["result"]] += 1
    return {
        "tests": tests,
        "counts": counts,
        "not_passed": [t for t in tests if t["result"] != PASSED],
    }


def unmet(report: dict[str, Any] | None, mode: str) -> list[dict[str, Any]]:
    """The subtests of *report* that do not meet --require *mode*."""
    if report is None or mode == "none":
        return []
    return [
        t
        for t in report["tests"]
        if t["result"] != PASSED
        and not (mode == "ran" and t["result"] == SKIPPED)
    ]


def describe(t: dict[str, Any]) -> str:
    reason = t.get("reason")
    return f"{t['name']} {t['result']}" + (f" ({reason})" if reason else "")
