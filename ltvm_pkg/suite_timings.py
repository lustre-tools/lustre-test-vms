"""ltvm suite timings: show the local timing store (suite_plan.TimingStore)
and add old results to it.
"""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path

from . import suite_plan, suite_run, suite_shape
from .processes import die
from .queue_base import _fmt
from .vm_state import EXIT_OK


def _import_results(root: Path) -> tuple[list[Path], int]:
    if suite_run.inside_stage(root):
        return [], 0
    files: list[Path] = []
    skipped = 0
    for directory, dirs, names in os.walk(root):
        suite_run.prune_stages(directory, dirs)
        dirs.sort()
        if "results.yml" in names:
            if suite_run.RESULT_CLOCK_MARKER in names:
                skipped += 1
            else:
                files.append(Path(directory) / "results.yml")
    return sorted(files), skipped


def cmd_suite_timings(args: argparse.Namespace) -> int:
    store = suite_plan.TimingStore()
    shape = getattr(args, "shape", None) or ""
    fstype = suite_shape.store_key(args.fs, "" if shape == "single" else shape)
    added = 0
    skipped_timewarp = 0
    for d in args.import_dirs or []:
        root = Path(os.path.expanduser(d))
        if not root.is_dir():
            die(f"{root} is not a directory")
        paths, skipped = _import_results(root)
        skipped_timewarp += skipped
        for p in paths:
            suites = suite_run.read_results(p)
            added += store.record(fstype, suites)
    data = store.load()["fstypes"].get(fstype, {})
    names = args.suites or sorted(data)
    out = []
    for name in names:
        subs = data.get(name, {})
        med = {t: float(sorted(v)[len(v) // 2]) for t, v in subs.items() if v}
        out.append(
            {
                "suite": name,
                "subtests": len(med),
                "total_s": round(sum(med.values())),
                "median_s": dict(
                    sorted(med.items(), key=lambda kv: kv[1], reverse=True)
                ),
            }
        )
    if args.json:
        print(
            json.dumps(
                {
                    "store": str(store.path),
                    "fstype": fstype,
                    "added": added,
                    **(
                        {"skipped_timewarp": skipped_timewarp}
                        if skipped_timewarp
                        else {}
                    ),
                    "suites": out,
                },
                indent=2,
            )
        )
        return EXIT_OK
    if args.import_dirs:
        print(f"added {added} durations to {store.path}")
        if skipped_timewarp:
            print(f"skipped {skipped_timewarp} timewarp results files")
    if not out:
        print(f"no {fstype} timings in {store.path}")
    for s in out:
        print(
            f"{s['suite']:<28} {s['subtests']:>5} subtests, "
            f"{_fmt(s['total_s'])} by local medians"
        )
        if args.suites:
            for t, v in list(s["median_s"].items())[:10]:
                print(f"    {t:<12} {_fmt(v):>7}")
    return EXIT_OK
