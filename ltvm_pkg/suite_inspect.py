"""Offline inspection of the queue's subtest placement."""

from __future__ import annotations

import argparse
import json
import re
from dataclasses import asdict
from pathlib import Path
from typing import Any

from . import ltsh_checks, ltsh_placement, suite_needs, suite_plan, suite_shape
from .ltsh_header import Header
from .suite_queue import fit_shapes, zfs_shape_problem

_METADATA = {
    "summary": "framework banner",
    "jira": "framework banner",
    "commit": "history and framework banner",
    "description": "reader context",
    "keywords": "search metadata",
    "fsck": "framework cleanup",
    "expect": "framework result handling",
}
_PENDING = "handled elsewhere, pending"
_PENDING_SHAPES = ("NUMA", "small OST", "larger MDT", "separate MGS")


def _suites(tree: Path) -> list[str]:
    paths = tree / "lustre" / "tests"
    names = {p.stem for p in paths.glob("*.d") if any(p.glob("*.ltsh"))}
    markers = re.compile(
        r"^\s*(?:run_test\b|run_test_\w+\s|init_test_env\b)", re.M
    )
    for path in paths.glob("*.sh"):
        if path.stem in names:
            continue
        text = path.read_text(errors="replace")
        if markers.search(text) or suite_plan.wrapped_suite(tree, path.stem):
            names.add(path.stem)
    return sorted(names)


def _unused(header: Header | None) -> dict[str, str]:
    if header is None:
        return {}
    return {
        key: (
            _PENDING
            if key.removeprefix("requires.") in ltsh_checks.PENDING
            else _METADATA[key]
        )
        for key in header.values
        if key in _METADATA
        or key.removeprefix("requires.") in ltsh_checks.PENDING
    }


def _row(
    spec: suite_plan.SuiteSpec,
    original: str,
    test: str,
    needs: suite_needs.Needs | None,
    inventory: ltsh_placement.Inventory,
    base_exception: str = "",
) -> dict[str, Any]:
    header = needs.header if needs else None
    tables = ltsh_placement.comparisons(
        spec.suite, test, needs or suite_needs.Needs()
    )
    row: dict[str, Any] = {
        "suite": spec.suite,
        "subtest": test,
        "source": str(header.path.relative_to(inventory.tree))
        if header
        else None,
        "header": header.values if header else None,
        "unused": _unused(header),
        "tables": tables,
    }
    if header:
        row.update(
            start=header.start,
            end=header.end,
            modifies=sorted(header.modifies)
            if header.modifies is not None
            else None,
            observes=sorted(header.observes)
            if header.observes is not None
            else None,
            parallel=header.parallel,
            state_changes=sorted(header.state_changes),
            reformat_group=ltsh_placement.isolated(header),
            expect=header.values.get("expect") or "pass",
        )
    if base_exception and not (header and header.errors):
        return {**row, "result": "skip", "reasons": [base_exception]}
    try:
        result = ltsh_placement.choose(spec, test, inventory, needs, original)
    except (suite_shape.ShapeError, suite_plan.PlanError) as exc:
        return {**row, "result": "cannot place", "reasons": [str(exc)]}
    findings = result.findings
    if (
        needs
        and needs.slow
        and not inventory.cfg["shapes"][result.name].get("slow")
        and "SLOW=yes" not in spec.env
        and not any(f.status == "error" for f in findings)
    ):
        findings = [ltsh_checks.Finding("slow", "skip", "skipping SLOW test")]
    blocking = [
        f.reason for f in findings if f.status in {"error", "skip", "skip_env"}
    ]
    conditional = [
        f.reason for f in findings if f.status in {"unknown", "pending"}
    ]
    intended_skip = any(
        f.field in {"always_except", "PARALLEL", "slow"} for f in findings
    )
    outcome = (
        "error"
        if any(f.status == "error" for f in findings)
        else "skip"
        if intended_skip
        else "cannot place"
        if blocking
        else "conditional"
        if conditional or _PENDING in row["unused"].values()
        else "run"
        if header
        else "no header"
    )
    assigned = inventory.cfg["shapes"][result.name]
    base = inventory.cfg["shapes"][original]
    changed = {k: v for k, v in assigned.items() if base.get(k) != v}
    return {
        **row,
        "result": outcome,
        "reasons": blocking + conditional,
        "shape_name": result.name,
        "shape": assigned,
        "changes": changed,
        "target": result.target,
        "kernel": result.kernel,
        "facts": asdict(result.machine)
        | {
            "tools": sorted(result.machine.tools)
            if result.machine.tools is not None
            else None,
        },
        "checks": [asdict(f) for f in findings],
    }


def inspect(args: argparse.Namespace) -> tuple[list[dict[str, Any]], list[str]]:
    tree = Path(args.lustre_tree).expanduser().resolve()
    if not (tree / "lustre" / "tests").is_dir():
        return [], [f"{tree}: no lustre/tests directory"]
    cfg = {
        "lustre_tree": str(tree),
        "zfs": args.zfs,
        "target": args.target,
        "kernel": args.kernel,
    }
    cfg["shapes"] = suite_shape.shapes_from_args([], cfg)
    cfg["default_shape"] = suite_shape.SINGLE
    if not args.zfs:
        cfg["zfs_problem"] = zfs_shape_problem(
            cfg, cfg["shapes"][suite_shape.SINGLE]
        )
    inventory = ltsh_placement.Inventory(tree, cfg)
    specs = [args.suite] if args.suite else _suites(tree)
    errors: list[str] = []
    rows: list[dict[str, Any]] = []
    for text in specs:
        try:
            raw = suite_plan.parse_spec(text)
            if args.parallel:
                raw.env.append("PARALLEL=yes")
            suite = raw.suite
            listed = suite_plan.list_subtests(tree, suite) or []
            origin = ltsh_placement.suite_source(tree, suite)
            headers, problems = suite_needs.read_with_errors(tree, origin)
            errors.extend(problems)
            listed = list(
                dict.fromkeys(
                    [*listed, *sorted(headers, key=suite_plan.sort_key)]
                )
            )
            if (
                not listed
                and suite_plan.suite_script(tree, suite) is None
                and not problems
            ):
                raise suite_plan.PlanError(f"{suite}: no such suite")
            if args.subtests:
                listed = suite_plan.select(listed, args.subtests, suite)
            spec = fit_shapes([raw], cfg)[0]
            original = raw.shape or cfg["default_shape"]
            rows.extend(
                _row(
                    spec,
                    original,
                    test,
                    headers.get(test),
                    inventory,
                    ltsh_placement.base_exception(test, headers),
                )
                for test in listed
            )
        except (OSError, suite_plan.PlanError) as exc:
            errors.append(str(exc))
    return rows, errors


def _print_row(row: dict[str, Any]) -> None:
    print(f"{row['suite']} {row['subtest']}  {row['result']}")
    if row["source"]:
        print(f"  {row['source']}")
        for field, value in row["header"].items():
            print(f"  {field} = {value!r}")
    if "shape" in row:
        tag = suite_shape.tag(row["shape"])
        print(
            f"  {row['shape_name']} ({tag or 'default layout'}), {row['target']} {row['kernel']}"
        )
    for reason in row["reasons"]:
        print(f"  {reason}")
    for check in row.get("checks", []):
        if check["status"] == "met":
            print(f"  met {check['reason']}")
    for key, why in row["unused"].items():
        print(f"  {key} unused by placement ({why})")
    for status, entries in row["tables"].items():
        for entry in entries:
            print(f"  table {status}: {entry}")


def command(args: argparse.Namespace) -> int:
    rows, errors = inspect(args)
    failed = bool(
        errors or any(r["result"] in {"error", "cannot place"} for r in rows)
    )
    if args.json:
        print(
            json.dumps(
                {
                    "subtests": rows,
                    "errors": errors,
                    "pending_shapes": dict.fromkeys(_PENDING_SHAPES, _PENDING),
                },
                indent=2,
            )
        )
    else:
        for row in rows:
            _print_row(row)
        for reason in errors:
            print(reason)
        print(f"{', '.join(_PENDING_SHAPES)} ({_PENDING})")
    return int(failed)
