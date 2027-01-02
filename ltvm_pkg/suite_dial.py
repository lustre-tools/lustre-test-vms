"""The dial of `ltvm suite queue`: --dial's options, its table of one row
per subtest, its lines in the plan, and `ltvm suite dial`, which
explains it.  suite_plan does the choosing.
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import textwrap
from pathlib import Path
from typing import Any

from . import suite_plan, suite_shape
from .processes import die
from .vm_state import EXIT_OK


def dial_from_args(
    args: argparse.Namespace, cfg: dict[str, Any]
) -> suite_plan.Dial | None:
    """The --dial, with each queue shape's GB of RAM and, for
    --dial-rotate, the key: --dial-key, else the tree's HEAD commit."""
    pct = getattr(args, "dial", None)
    rotate = getattr(args, "dial_rotate", None)
    key = getattr(args, "dial_key", None)
    table = getattr(args, "dial_table", None)
    if pct is None:
        if rotate is not None or key is not None or table is not None:
            die("--dial-rotate, --dial-key and --dial-table go with --dial")
        return None
    if table is not None and table.endswith(".json"):
        die("--dial-table names the TSV file; the JSON goes beside it")
    if not 1 <= pct <= 100:
        die("--dial wants a percentage from 1 to 100")
    if rotate is not None and rotate < 2:
        die("--dial-rotate wants 2 or more")
    if key is not None and rotate is None:
        die("--dial-key goes with --dial-rotate")
    if rotate and key is None and cfg.get("image_lustre"):
        key = str(cfg["image_lustre"]["version"])
    if rotate and key is None:
        tree = cfg["lustre_tree"]
        try:
            key = subprocess.run(
                ["git", "-C", tree, "rev-parse", "HEAD"],
                capture_output=True,
                text=True,
                check=True,
            ).stdout.strip()
        except (OSError, subprocess.CalledProcessError):
            die(
                f"--dial-rotate: cannot read the HEAD commit of {tree}; "
                "give --dial-key"
            )
    fstype = "zfs" if cfg["zfs"] else "ldiskfs"
    try:
        values, generated = suite_plan.dial_values(fstype)
    except suite_plan.PlanError as e:
        die(str(e))
    return suite_plan.Dial(
        pct,
        values,
        {
            name: suite_shape.size(shape)[2] / 1024
            for name, shape in cfg["shapes"].items()
        },
        rotate or 0,
        key or "",
        generated,
    )


DIAL_TABLE = "dial-table.tsv"


def write_dial_table(rows: list[dict[str, Any]], tsv: Path) -> Path:
    """The dial's rows as TSV in *tsv* and as JSON beside it; returns
    the TSV's absolute path."""
    tsv = Path(os.path.abspath(os.path.expanduser(str(tsv))))
    tsv.parent.mkdir(parents=True, exist_ok=True)
    cols = suite_plan.DIAL_TABLE_COLUMNS

    def cell(v: Any) -> str:
        if v is None:
            return ""
        if isinstance(v, float):
            return f"{v:.6g}"
        return str(v)

    lines = ["\t".join(cols)]
    lines += ["\t".join(cell(r[c]) for c in cols) for r in rows]
    tsv.write_text("\n".join(lines) + "\n")
    tsv.with_suffix(".json").write_text(
        json.dumps({"columns": list(cols), "rows": rows}, indent=1)
    )
    return tsv


def dial_lines(d: dict[str, Any]) -> list[str]:
    """The dial's record in a few lines."""

    def pct(x: float | None) -> str:
        return "-" if x is None else f"{x * 100:.0f}%"

    by = sorted(d["left_out_by"].items(), key=lambda kv: -len(kv[1]))
    shown = ", ".join(f"{tag} {len(names)}" for tag, names in by[:6])
    if len(by) > 6:
        shown += ", ..."
    out = [
        f"dial {d['pct']}%: keeps {pct(d['gb_share_kept'])} of the GB-hours "
        f"({d['gb_hours_kept']:.1f} of {d['gb_hours']:.1f} by ltvm's "
        f"estimate) and an estimated {pct(d['catch_share_kept'])} of their "
        f"catches (Autotest data of {d['values_generated'] or '?'})",
        f"  {d['left_out']} of {d['subtests']} subtests left out"
        + (f": {shown}" if shown else ""),
    ]
    if d["rotate"]:
        out.append(
            f"  {d['rotated_in']} more run by rotation (1 in {d['rotate']}, "
            f"key {d['key']})"
        )
    m = d.get("mandatory") or {}
    if m.get("subtests"):
        out.append(
            f"  mandatory, outside the budget and not ranked: "
            f"{m['subtests']} subtests, {m['gb_hours']:.1f} GB-hours"
        )
    a = d["always_run"]
    always = a["no_value"] + a["no_suite"]
    if always or a["whole_suite_jobs"]:
        whole = a["whole_suite_jobs"]
        out.append(
            f"  always run, with no catch data: {always} subtests"
            + (
                f" and {whole} whole-suite job{'' if whole == 1 else 's'}"
                if whole
                else ""
            )
        )
    curve = d.get("curve") or []
    if curve:
        out.append("  other settings for this selection, without rotation:")
        out.append("    --dial     " + "".join(f"{c['pct']:>5}" for c in curve))
        out.append(
            "    GB-hours   "
            + "".join(f"{pct(c['gb_share']):>5}" for c in curve)
        )
        out.append(
            "    catches    "
            + "".join(f"{pct(c['catch_share']):>5}" for c in curve)
        )
    if d.get("table"):
        out.append(
            f"  per subtest: {d['table']} (and .json); "
            "ltvm suite dial explains it"
        )
    return out


def dial_explanation(meta: dict[str, Any], fstype: str) -> list[str]:
    """How --dial works, in paragraphs, with the bundled file's figures
    for *fstype*."""
    n = meta["backends"].get(fstype) or {"suites": 0, "subtests": 0}
    alpha = meta.get("alpha")
    alpha_s = f"{alpha:,.0f}" if isinstance(alpha, (int, float)) else "?"
    pair = "zfs and zfs DNE" if fstype == "zfs" else "ldiskfs and ldiskfs DNE"
    return [
        "ltvm suite queue --dial PCT runs the subtests with the most "
        "estimated bugs caught per GB-hour of VM RAM, until PCT% of the "
        "GB-hours of the subtests it has data for is spent.",
        f"Value.  Each subtest has a value: the estimated bugs it catches "
        f"per run on this backend ({fstype}).  It is a shrunk catch rate, "
        f"(catches + alpha x suite rate) / (runs + alpha), where catches "
        f"and runs are the subtest's own record in Autotest review testing "
        f"from {meta.get('bugs_from')} to {meta.get('bugs_to')}, the suite "
        f"rate is its suite's average, and alpha is {alpha_s} runs.  A "
        f"catch is a failure Rainshadow traced to a fault in the patch "
        f"under test.  The two configurations of the backend ({pair}) "
        f"are summed.  A subtest with few runs is pulled toward its "
        f"suite's rate; one with many keeps its own.",
        f"The values ship with ltvm in {meta['path']}, made "
        f"{meta.get('generated')}: {n['subtests']} subtests of "
        f"{n['suites']} suites for {fstype}.  ltvm asks no service for "
        f"them.",
        "Cost.  A subtest costs GB-hours: ltvm's estimated seconds for it "
        "times the RAM of the shape it runs on, summed over all the "
        "shape's nodes, so a subtest on a 4-node cluster pays for every "
        "node.  The seconds come from Autotest's mean times scaled to "
        "this host (ci), else this host's recent runs (local), else a "
        "single VM's times for a cluster shape with none of its own "
        "(single), else 10 seconds (default).",
        "Budget.  The subtests with a value are ranked by value per "
        "GB-hour, best first.  The dial takes them in that order while "
        "they fit in PCT% of their total GB-hours.  One that does not fit "
        "is left out and the next one tried, so a cheaper one further "
        "down can still fit.  At 100 nothing is left out.  A subtest "
        "estimated at 0 seconds costs nothing and ranks first.",
        "Always run.  These run outside the budget: subtests the data "
        "has no value for (added since, or not run in review testing), "
        "suites the data lacks, and suites ltvm runs whole because it "
        "cannot list their subtests.  Having no data says nothing about "
        "their worth.",
        "Rotation.  With --dial-rotate N, a left-out subtest still runs "
        "when the SHA-1 of the key, suite and subtest is 0 mod N.  The key "
        "is the Lustre tree's HEAD commit, or --dial-key.  The same commit "
        "always gets the same extra slice and an amended one another.  "
        "The slice does not count against the budget.",
        "Share of catches.  The plan reports the share of the summed "
        "value of the subtests with data that the kept ones hold.  If "
        "last year's review testing predicts this run, that is the share "
        "of this run's catches on those subtests, on this backend, that "
        "the dial keeps.  It is an estimate, not a guarantee: a new bug "
        "can fail a low-ranked subtest, and subtests with no data are not "
        "in it.  Autotest still runs every subtest on the pushed patch.",
        "Output.  With --dial the plan prints the shares kept, the "
        "subtests left out, and what --dial 10, 20 ... 100 would keep of "
        "the same selection.  The queue writes one row per subtest of the "
        f"plan to {DIAL_TABLE} and dial-table.json in its directory: the "
        "estimate and its source, the cost, the value (also per 10,000 "
        "runs), value per GB-hour, rank, the GB-hour and catch shares of "
        "every subtest up to that rank, and the decision.  A dry run "
        "writes them with --dial-table FILE, or prints them with --json.",
    ]


def cmd_suite_dial(args: argparse.Namespace) -> int:
    fstype = "zfs" if args.zfs else "ldiskfs"
    try:
        meta = suite_plan.dial_meta()
    except suite_plan.PlanError as e:
        die(str(e))
    paras = dial_explanation(meta, fstype)
    if args.json:
        print(
            json.dumps(
                {"fstype": fstype, **meta, "explanation": paras}, indent=2
            )
        )
        return EXIT_OK
    print(
        "\n\n".join(
            textwrap.fill(p, 72, break_on_hyphens=False, break_long_words=False)
            for p in paras
        )
    )
    return EXIT_OK
