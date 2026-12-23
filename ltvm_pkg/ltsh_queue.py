"""Header preflight and ordering shared by the cuts of a suite queue."""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Any

from . import ltsh_placement, random_order, suite_needs, suite_plan, suite_shape


class QueueHeaders:
    def __init__(self, tree: Path, cfg: dict[str, Any]) -> None:
        self.inventory = ltsh_placement.Inventory(tree, cfg)
        self.suites: dict[str, dict[str, suite_needs.Needs]] = {}
        self.original: dict[str, str] = {}
        self.placed: dict[tuple[str, str], str | None] = {}
        self.exclusions: list[dict[str, str]] = []

    def load(self, specs: list[suite_plan.SuiteSpec]) -> None:
        tree = self.inventory.tree
        for suite in dict.fromkeys(spec.suite for spec in specs):
            origin = ltsh_placement.suite_source(tree, suite)
            self.suites[suite], errors = suite_needs.read_with_errors(
                tree, origin
            )
            if errors:
                raise suite_plan.PlanError("\n".join(errors))

    def needs(self, suite: str, test: str) -> suite_needs.Needs | None:
        return self.suites[suite].get(test)

    def durations(self, suite: str) -> dict[str, float]:
        return {
            t: n.duration for t, n in self.suites[suite].items() if n.duration
        }

    def _exclude(
        self, spec: suite_plan.SuiteSpec, test: str, reason: str
    ) -> None:
        self.placed[spec.tag, test] = None
        self.exclusions.append(
            {"suite": spec.tag, "subtest": test, "reason": reason}
        )
        print(
            f"{spec.suite} {test}: excluded before run: {reason}",
            file=sys.stderr,
        )

    def omit(self, spec: suite_plan.SuiteSpec, test: str) -> bool:
        key = spec.tag, test
        if key in self.placed:
            return self.placed[key] is None
        if reason := ltsh_placement.base_exception(
            test, self.suites[spec.suite]
        ):
            self._exclude(spec, test, reason)
            return True
        needs = self.needs(spec.suite, test)
        if needs is None or needs.header is None:
            return False
        tables = ltsh_placement.comparisons(spec.suite, test, needs)
        for status, action in (
            ("overridden", ".ltsh requirements override"),
            ("redundant", "redundant table entries"),
        ):
            if values := tables[status]:
                print(
                    f"{spec.suite} {test}: {action} {', '.join(values)}",
                    file=sys.stderr,
                )
        try:
            result = ltsh_placement.choose(
                spec, test, self.inventory, needs, self.original[spec.tag]
            )
        except (suite_shape.ShapeError, suite_plan.PlanError) as exc:
            self._exclude(spec, test, str(exc))
            return True
        for finding in result.findings:
            if finding.status in {"error", "skip", "skip_env"}:
                self._exclude(spec, test, finding.reason)
                return True
            if finding.status == "unknown":
                print(f"{spec.suite} {test}: {finding.reason}", file=sys.stderr)
        self.placed[key] = result.name
        return False

    def standalone(self, suite: str, test: str) -> bool:
        needs = self.needs(suite, test)
        return bool(
            needs and needs.header and ltsh_placement.isolated(needs.header)
        )

    def fresh_jobs(self, jobs: list[dict[str, Any]]) -> None:
        for job in jobs:
            if any(
                self.standalone(job["suite"], test)
                for test in job.get("tests") or []
            ):
                job["fresh"] = True

    def order_jobs(self, seed: int, jobs: list[dict[str, Any]]) -> None:
        tree = self.inventory.tree
        order_by_suite = {
            suite: random_order.header_order(
                seed,
                suite,
                suite_plan.list_subtests(tree, suite) or [],
                {t: n.header for t, n in entries.items() if n.header},
            )
            for suite, entries in self.suites.items()
            if entries
        }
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
