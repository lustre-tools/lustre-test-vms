"""Header checks and ordering shared by the cuts of a suite queue."""

from __future__ import annotations

import sys
from collections import defaultdict
from pathlib import Path
from typing import Any

from . import (
    ltsh_header,
    ltsh_placement,
    random_order,
    suite_needs,
    suite_plan,
    suite_shape,
)


class QueueHeaders:
    def __init__(self, tree: Path, cfg: dict[str, Any]) -> None:
        self.inventory = ltsh_placement.Inventory(tree, cfg)
        self.suites: dict[str, dict[str, suite_needs.Needs]] = {}
        self.original: dict[str, str] = {}
        self.placed: dict[tuple[str, str], str | None] = {}
        self.predictions: dict[tuple[str, str, str], dict[str, str]] = {}
        self.exclusions: list[dict[str, str]] = []
        self.problems: dict[str, list[str]] = {}
        self.diagnostics: dict[str, dict[str, list[str]]] = defaultdict(dict)

    def load(self, specs: list[suite_plan.SuiteSpec]) -> None:
        tree = self.inventory.tree
        for suite in dict.fromkeys(spec.suite for spec in specs):
            origin = ltsh_placement.suite_source(tree, suite)
            self.suites[suite], errors = suite_needs.read_with_errors(
                tree, origin
            )
            if errors:
                self.problems[suite] = errors

    def needs(self, suite: str, test: str) -> suite_needs.Needs | None:
        return self.suites[suite].get(test)

    def durations(self, suite: str) -> dict[str, float]:
        return {
            t: n.duration for t, n in self.suites[suite].items() if n.duration
        }

    def exclude(
        self,
        spec: suite_plan.SuiteSpec,
        test: str,
        reason: str,
        status: str = "SKIP",
    ) -> bool:
        key = spec.tag, test
        if key not in self.placed or self.placed[key] is not None:
            self.placed[key] = None
            self.exclusions.append(
                {
                    "suite": spec.label,
                    "tag": spec.tag,
                    "shape": spec.shape or suite_shape.SINGLE,
                    "subtest": test,
                    "status": status,
                    "reason": reason,
                }
            )
        return True

    def leave(
        self, spec: suite_plan.SuiteSpec, test: str, kind: str, reason: str
    ) -> bool:
        """Run it where it always ran, so that Lustre records the outcome."""
        self.diagnostics[kind].setdefault(f"{spec.tag} {test}", []).append(
            reason
        )
        self.placed[spec.tag, test] = spec.shape or self.original[spec.tag]
        return False

    def check(
        self, spec: suite_plan.SuiteSpec, test: str, *, slow: bool = False
    ) -> bool:
        key = spec.tag, test
        if key in self.placed:
            return self.placed[key] is None
        if errors := self.problems.get(spec.suite):
            return self.exclude(spec, test, "\n".join(errors), "FAIL")
        if reason := ltsh_placement.base_exception(
            test, self.suites[spec.suite]
        ):
            return self.leave(spec, test, "expected skips", reason)
        needs = self.needs(spec.suite, test)
        if needs is None or needs.header is None:
            return False
        header = needs.header
        if header.errors:
            return self.leave(
                spec,
                test,
                "header errors",
                f"{header.path.name}: " + "; ".join(header.errors),
            )
        if slow:
            return self.exclude(spec, test, "skipping SLOW test (use --slow)")
        tables = ltsh_placement.comparisons(spec.suite, test, needs)
        for status, action in (
            ("overridden", ".ltsh requirements override"),
            ("redundant", "redundant table entries"),
        ):
            if values := tables[status]:
                self.diagnostics[action][f"{spec.base_tag} {test}"] = values
        try:
            result = ltsh_placement.choose(
                spec, test, self.inventory, needs, self.original[spec.tag]
            )
        except suite_shape.ShapeError as exc:
            return self.leave(
                spec, test, "cannot fit .ltsh requirements", str(exc)
            )
        except suite_plan.PlanError as exc:
            return self.exclude(spec, test, str(exc))
        predictions = {}
        for finding in result.findings:
            status = finding.status
            if (
                status == "skip"
                and needs.wants_rdma
                and self.inventory.cfg.get("rdma_problem")
                and finding.field not in {"always_except", "PARALLEL"}
            ):
                status = "unknown"
            if status in {"error", "skip"}:
                return self.leave(
                    spec,
                    test,
                    "header errors" if status == "error" else "expected skips",
                    finding.reason,
                )
            if status in {"unknown", "pending"}:
                self.diagnostics["requirements left to Lustre"].setdefault(
                    f"{spec.tag} {test}", []
                ).append(finding.reason)
            predictions[finding.field] = status
        self.placed[key] = result.name
        self.predictions[spec.suite, result.name, test] = predictions
        return False

    def fills(self, suite: str, test: str) -> bool:
        needs = self.needs(suite, test)
        return bool(needs and needs.fills)

    def job_checks(self, jobs: list[dict[str, Any]]) -> None:
        for job in jobs:
            tests = job.get("tests") or []
            plan = self.suites[job["suite"]]
            if check := {
                t: {
                    k[9:]: v
                    for k, v in header.values.items()
                    if k.startswith("requires.") and k != "requires.reason"
                }
                for t in tests
                if t in plan and (header := plan[t].header) is not None
            }:
                job["header_checks"] = {
                    t: {
                        k: self.predictions.get(
                            (job["suite"], job["shape"], t), {}
                        ).get(k, "unknown")
                        for k in req
                    }
                    for t, req in check.items()
                }

    def order_jobs(self, seed: int, jobs: list[dict[str, Any]]) -> None:
        tree = self.inventory.tree
        order_by_suite = {}
        for suite, entries in self.suites.items():
            origin = ltsh_placement.suite_source(tree, suite)
            script = suite_plan.suite_script(tree, origin)
            boundaries = ltsh_header.script_boundaries(
                script.read_text(errors="replace") if script else ""
            )
            if boundaries or entries:
                order_by_suite[suite] = random_order.header_order(
                    seed,
                    suite,
                    suite_plan.list_subtests(tree, suite) or [],
                    {t: n.header for t, n in entries.items() if n.header},
                    boundaries,
                )
        for job in jobs:
            suite = job["suite"]
            listed = order_by_suite.get(suite)
            tests = job.get("only") or job.get("tests")
            if listed and tests:
                selected = set(tests)
                job["order"] = [t for t in listed if t in selected]
            else:
                job["order"] = (
                    random_order.order(seed, suite, tests)
                    if tests is not None
                    else None
                )

    def report(self, *, verbose: bool) -> None:
        for kind, messages in self.diagnostics.items():
            print(
                f"note: {kind} for {len(messages)} subtest(s)", file=sys.stderr
            )
            if verbose:
                for test, details in messages.items():
                    print(
                        f"  {test}: {kind} {', '.join(details)}",
                        file=sys.stderr,
                    )
