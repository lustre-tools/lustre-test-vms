"""Which earlier subtests a failing subtest needs: delta debugging (ddmin)
over the subtests that run before it, several cases a round.

Pure: given every case's tally so far it says what to run next, or the
answer.  `ltvm bisect subtests` (bisect_deps.py) runs the cases.

A case is a subset of the candidates, run in the suite's own order with
the failing subtest after them on a VM of its own; its verdict (from
bisect_search) is bad when the subtest failed, good after enough passes.
Before reducing, the whole sequence must fail and the subtest alone must
pass, or there is nothing to find.  Then ddmin (Zeller and Hildebrandt,
"Simplifying and Isolating Failure-Inducing Input", 2002): cut the set
into n parts, keep a part that fails alone, else a complement that
fails, else cut finer; when every single removal passes, the set is
1-minimal.  Each step's cases run together, so one step is one round.
A case that cannot be tested (skip, missing, unclear) counts as not
failing, as ddmin's unresolved outcome does, and the subtest it would
have dropped is reported as unresolved.

**Confirmation.**  Which set ddmin ends on depends on the outcomes, so
the passes that let it stop say less than they seem to: of many cases
tried, one that does fail can pass its runs by chance.  The answer is
therefore checked with fresh runs once it is fixed: each single removal
(the set less one subtest) is run again, under a key of its own so that
only runs made after the set was chosen count, until all of them have n
passes with |set| (1 - P)^n <= 1 - C.  A removal that fails then is a
smaller failing set, and the search goes on from it.  The set's own runs
are topped up to the policy's count to report how often it fails.
"""

from __future__ import annotations

import hashlib
import math
from dataclasses import dataclass, field
from typing import Any

from ltvm_pkg.bisect_search import (
    BAD,
    GOOD,
    PENDING,
    UNTESTABLE,
    UNTESTED,
    Policy,
    Tally,
    passes_for,
    runs_wanted,
    verdict,
)

Case = tuple[str, ...]
CONFIRM = "confirm"
# Extra runs of the answer, to report how often it fails.
FINAL = "final"
TAGS = (CONFIRM + "-", FINAL + "-")


def case_key(case: Case, tag: str = "") -> str:
    """A stable name for a case: its subtests in order, hashed, and the
    phase whose runs it counts (confirmation runs are kept apart)."""
    h = hashlib.sha1(" ".join(case).encode()).hexdigest()[:10]
    return f"{tag + '-' if tag else ''}s{len(case)}-{h}"


def chunks(items: Case, n: int) -> list[Case]:
    """*items* cut into *n* runs as even as possible, in order."""
    out: list[Case] = []
    start = 0
    for i in range(n):
        end = start + (len(items) - start) // (n - i)
        out.append(items[start:end])
        start = end
    return [c for c in out if c]


@dataclass
class Step:
    """One step: the set being reduced, the granularity, and the cases
    it tests (with the tag their runs are kept under)."""

    kind: str  # check, reduce, confirm
    current: Case
    n: int
    cases: list[Case]
    tag: str = ""
    chose: Case | None = None
    why: str = ""
    need: int = 0  # fresh passes a confirmation's removal needs

    def to_dict(self) -> dict[str, Any]:
        return {
            "kind": self.kind,
            "current": list(self.current),
            "n": self.n,
            "cases": [list(c) for c in self.cases],
            "tag": self.tag,
            "need": self.need,
            "chose": list(self.chose) if self.chose is not None else None,
            "why": self.why,
        }


@dataclass
class Plan:
    """What to run next ({key: runs}, with each key's subtests in
    ``cases``), or the result when ``runs`` is empty."""

    runs: dict[str, int] = field(default_factory=dict)
    cases: dict[str, Case] = field(default_factory=dict)
    steps: list[Step] = field(default_factory=list)
    result: dict[str, Any] = field(default_factory=dict)


class Reducer:
    def __init__(
        self,
        candidates: list[str],
        policy: Policy,
        tallies: dict[str, Tally] | None = None,
        iterations: int = 1,
        confirm_runs: int | None = None,
    ):
        self.candidates: Case = tuple(candidates)
        self.policy = policy
        self.tallies = tallies or {}
        self.iterations = max(1, iterations)
        # Runs of the final set, to report how often it fails.
        self.confirm_runs = (
            confirm_runs if confirm_runs is not None else policy.repeats
        )

    def tally(self, case: Case, tag: str = "") -> Tally:
        return self.tallies.get(case_key(case, tag)) or Tally()

    def verdict(self, case: Case, tag: str = "") -> str:
        return verdict(self.tally(case, tag), self.policy)

    def allowance(self, attempt: int) -> float:
        """The share of 1 - C the *attempt*-th confirmation may spend:
        (1 - C) / (j (j + 1)), which sums to 1 - C over every attempt
        the search could make, fixed before any outcome."""
        return (1 - self.policy.confidence) / (attempt * (attempt + 1))

    def confirm_needed(self, size: int, attempt: int = 1) -> int:
        """Fresh passes each removal of a set of *size* needs at the
        *attempt*-th confirmation: with --fail-rate P,
        size (1 - P)^n <= allowance(attempt); else the policy's."""
        p = self.policy
        if p.fail_rate is None:
            return p.needed
        target = self.allowance(attempt) / max(1, size)
        return max(p.needed, passes_for(p.fail_rate, target))

    def _undecided(self, cases: list[Case], tag: str = "") -> dict[Case, int]:
        out: dict[Case, int] = {}
        for c in cases:
            if self.verdict(c, tag) in (PENDING, UNTESTED):
                out[c] = max(1, runs_wanted(self.tally(c, tag), self.policy))
        return out

    def _ask(self, p: Plan, want: dict[Case, int], tag: str = "") -> None:
        for c, n in want.items():
            k = case_key(c, tag)
            p.runs[k] = n
            p.cases[k] = c

    def observed(self, case: Case) -> Tally:
        """Every run of *case*, whichever phase ran it."""
        out = Tally()
        for tag in ("", CONFIRM, FINAL):
            t = self.tally(case, tag)
            out.passes += t.passes
            out.failures += t.failures
            out.crashes += t.crashes
            out.skips += t.skips
            out.missing += t.missing
            out.infra += t.infra
            out.runs += t.runs
        return out

    def contradiction(self) -> list[str]:
        """With --fail-rate 1, the cases (keys without their phase) that
        both passed and failed, over every phase."""
        if self.policy.fail_rate is None or self.policy.fail_rate < 1:
            return []
        seen: dict[str, list[int]] = {}
        for key, t in self.tallies.items():
            base = key.split("-", 1)[1] if key.startswith(TAGS) else key
            pf = seen.setdefault(base, [0, 0])
            pf[0] += t.passes
            pf[1] += t.failures
        return sorted(k for k, (ps, fs) in seen.items() if ps and fs)

    def plan(self) -> Plan:
        """Replay the search from the tallies: every decided step again,
        then the first step still waiting for runs (or the answer)."""
        p = Plan()
        full, alone = self.candidates, ()
        check = Step("check", full, 1, [full, alone])
        p.steps.append(check)
        if not self.candidates:
            p.result = {"status": "stopped", "reason": "no candidates"}
            return p
        mixed = self.contradiction()
        if mixed:
            p.result = {
                "status": "inconsistent",
                "reason": "a case both passed and failed, which "
                "--fail-rate 1 rules out",
                "conflicts": mixed,
            }
            return p
        vf, va = self.verdict(full), self.verdict(alone)
        # A stop the endpoints already show needs no more runs of either.
        stop = None
        if va == BAD:
            stop = "the subtest fails alone: it needs none of the others"
        elif va in UNTESTABLE:
            stop = f"the subtest alone could not be tested ({va})"
        elif vf == GOOD:
            stop = (
                "the subtest passed after all the candidates: no dependency "
                "shown (give --fail-rate if it fails rarely)"
            )
        elif vf in UNTESTABLE:
            stop = f"the whole sequence could not be tested ({vf})"
        if stop:
            p.result = {"status": "stopped", "reason": stop}
            return p
        want = self._undecided([full, alone])
        if want:
            self._ask(p, want)
            p.result = {"status": "searching"}
            return p
        check.chose = full
        current = full
        attempt = 0
        while True:
            current = self._reduce(p, current)
            if p.runs:
                p.result = {"status": "searching", "current": list(current)}
                return p
            attempt += 1
            nxt = self._confirm(p, current, attempt)
            if p.runs:
                p.result = {"status": "searching", "current": list(current)}
                return p
            if nxt is None:
                break
            if not nxt:
                p.result = {
                    "status": "stopped",
                    "reason": "the subtest failed alone in a confirmation "
                    "run: it needs none of the others",
                }
                return p
            current = nxt
        need = self.confirm_needed(len(current), attempt)
        unresolved = [
            x
            for x in current
            if self.tally(self._without(current, x), CONFIRM).passes < need
        ]
        t = self.observed(current)
        p.result = {
            "status": "found",
            "needs": list(current),
            "unresolved": unresolved,
            "failed": t.failures,
            "runs": t.passes + t.failures,
            "lost": t.runs - t.passes - t.failures,
        }
        if not unresolved:
            p.result["confidence"] = self.confidence(current, attempt)
        return p

    @staticmethod
    def _without(current: Case, x: str) -> Case:
        return tuple(y for y in current if y != x)

    def _reduce(self, p: Plan, current: Case) -> Case:
        """ddmin from *current* (known to fail) down to a set no step
        could shrink; asks for runs in *p* when a step is undecided."""
        n = 2
        while len(current) > 1:
            n = min(n, len(current))
            parts = chunks(current, n)
            comps: list[Case] = []
            if n > 2:
                for part in parts:
                    rest = tuple(x for x in current if x not in part)
                    if rest and rest not in parts and rest not in comps:
                        comps.append(rest)
            step = Step("reduce", current, n, parts + comps)
            p.steps.append(step)
            want = self._undecided(step.cases)
            if want:
                self._ask(p, want)
                return current
            bad_parts = [c for c in parts if self.verdict(c) == BAD]
            if bad_parts:
                step.chose, step.why = bad_parts[0], "a part fails"
                current, n = bad_parts[0], 2
                continue
            bad_comps = [c for c in comps if self.verdict(c) == BAD]
            if bad_comps:
                step.chose, step.why = bad_comps[0], "a complement fails"
                current, n = bad_comps[0], max(n - 1, 2)
                continue
            if n >= len(current):
                step.why = "no smaller set fails"
                break
            step.why = "nothing smaller fails; cutting finer"
            n = min(2 * n, len(current))
        return current

    def _confirm(self, p: Plan, current: Case, attempt: int) -> Case | None:
        """Fresh runs of each single removal of *current*, and more of
        *current* itself (under a key of their own, so they never change
        a step already decided).  A removal that fails is returned, to
        reduce from; None when the set holds."""
        removals = [self._without(current, x) for x in current]
        step = Step("confirm", current, len(current), removals, tag=CONFIRM)
        p.steps.append(step)
        bad = [r for r in removals if self.verdict(r, CONFIRM) == BAD]
        if bad:
            step.chose, step.why = bad[0], "a removal fails after all"
            return bad[0]
        need = self.confirm_needed(len(current), attempt)
        step.need = need
        want: dict[Case, int] = {}
        short = 0
        for r in removals:
            t = self.tally(r, CONFIRM)
            if t.passes >= need:
                continue
            short += 1
            if self.verdict(r, CONFIRM) in UNTESTABLE:
                continue
            if t.runs - t.passes > self.policy.infra_retries:
                continue  # it keeps telling nothing: left unresolved
            want[r] = need - t.passes
        if want:
            self._ask(p, want, CONFIRM)
        o = self.observed(current)
        seen = o.passes + o.failures
        lost = o.runs - seen
        if seen < self.confirm_runs and lost <= self.policy.infra_retries:
            self._ask(p, {current: self.confirm_runs - seen}, FINAL)
        if not p.runs:
            step.why = (
                f"each removal passed {need} fresh runs"
                if not short
                else f"{short} removals could not get {need} fresh passes"
            )
        return None

    def confidence(self, current: Case, attempt: int = 1) -> dict[str, Any]:
        """How far "each of these is needed" can be trusted.  Each
        confirmation may spend allowance(j) of 1 - C, and those shares sum
        to 1 - C, so with --fail-rate the chance the search names a
        subtest that is not needed is at most 1 - C, however many
        confirmations it took.  Without one, the failure rate ruled out."""
        removals = [self._without(current, x) for x in current]
        passes = [self.tally(r, CONFIRM).passes for r in removals]
        n = min(passes) if passes else 0
        pol = self.policy
        out: dict[str, Any] = {
            "removals": len(removals),
            "fresh_passes": n,
            "confirmations": attempt,
            "confidence": pol.confidence,
        }
        if pol.fail_rate is not None:
            out["fail_rate"] = pol.fail_rate
            out["wrong_chance"] = 1 - pol.confidence
        else:
            out["rate_bound"] = (
                -math.expm1(
                    math.log(self.allowance(attempt) / max(1, len(removals)))
                    / n
                )
                if n
                else None
            )
        return out
