"""The search behind `ltvm bisect`: what each tested commit's runs say,
which commits the next round tests, and when the search is done.

Nothing here runs anything.  bisect.py builds and runs the commits this
picks and feeds back what each run found, so the search logic is tested
on simulated outcomes alone.

**Outcomes.**  A run of the test on one commit is one of:

- ``pass``: every decisive subtest has a result and all passed, in
  every ONLY_REPEAT iteration;
- ``fail``: a decisive subtest failed, or the guest crashed or hung
  while one ran;
- ``skip``: a decisive subtest skipped (the framework's own reason), and
  none failed;
- ``missing``: the run finished and a decisive subtest has no result at
  all: it does not exist at that commit;
- ``infra``: the machine could not be made or deployed, the run died or
  was lost before a decisive subtest ended, its results could not be
  copied back, or auster's setup failed.  Tells nothing about the commit.

A commit's verdict comes from all of its runs:

- ``bad``: at least one failure.  A failure is taken as proof: the test
  must not fail on good commits (the endpoint check runs the good commit
  as many times as any other good verdict needs, which catches a test
  that fails there too);
- ``good``: no failure in at least ``needed`` passing runs;
- ``build-failed``, ``skip``, ``missing``: the commit cannot be tested,
  as `git bisect skip` treats it;
- ``unclear``: neither of the above after ``infra_retries`` runs lost to
  infrastructure ("could not tell");
- ``pending``: more runs are needed (fewer passes than ``needed`` so
  far, or a lost run still to retry).

Only ``good`` and ``bad`` move the boundary.  The other three that end a
commit's testing leave it inside the range, and the report says when
they make the first bad commit ambiguous.

**Flaky failures.**  With a failure rate P (the chance one run of the
test, all its ONLY_REPEAT iterations together, fails on a bad commit)
and a confidence C, ``good`` needs ``runs_for(P, C)`` passing runs: a
bad commit passes that many times with probability at most 1 - C.  A
search judges many commits, though, and with P = 0.5 one in five
searches over 120 commits went wrong that way in simulation.  Given a
single regression and a test that never fails on a good commit, the
answer is wrong only if the last good commit is itself bad, and which
commit ends as the last good one depends on the outcomes, so any of
the K commits below the bad endpoint could.  Before the search ends,
that commit is run until it has n passes with K (1 - P)^n <= 1 - C: the
first n runs of any one bad commit all pass with chance (1 - P)^n
however the search chose to run it, so over all K the answer is wrong
with chance at most 1 - C.  A failure there moves the boundary down and
the search goes on.  Without P (a number of repeats instead), the
report gives the failure rate p with K (1 - p)^n = 1 - C: a last good
commit failing more often than that would have shown, at C, whichever
commit it turned out to be.

A bad commit above the first bad one can pass its first runs by chance
as well.  With P, such a commit is run until it fails or has the n passes
too, and only then does it contradict the answer (``inconsistent``).
"""

from __future__ import annotations

import math
from dataclasses import asdict, dataclass, field
from typing import Any

from .flake_stats import runs_for

# A run's outcome.
PASS = "pass"
FAIL = "fail"
SKIP = "skip"
MISSING = "missing"
INFRA = "infra"
RUN_OUTCOMES = (PASS, FAIL, SKIP, MISSING, INFRA)

# A commit's verdict.
GOOD = "good"
BAD = "bad"
BUILD_FAILED = "build-failed"
UNCLEAR = "unclear"
PENDING = "pending"
UNTESTED = "untested"
# Verdicts that end a commit's testing without placing it.
UNTESTABLE = (BUILD_FAILED, SKIP, MISSING, UNCLEAR)

DEFAULT_CONFIDENCE = 0.95


@dataclass
class Policy:
    """How many runs a verdict needs.

    ``repeats`` is the runs started per commit in its first round;
    ``needed`` the passing runs that make it good.  With ``fail_rate``
    both come from runs_for(fail_rate, confidence) unless given."""

    repeats: int = 1
    needed: int = 1
    fail_rate: float | None = None
    confidence: float = DEFAULT_CONFIDENCE
    infra_retries: int = 1
    # Whether a run whose auster setup failed counts as a failure (the
    # commit breaks the mount) rather than as infrastructure.
    setup_fail_is_bad: bool = False

    @classmethod
    def make(
        cls,
        repeats: int | None = None,
        fail_rate: float | None = None,
        confidence: float = DEFAULT_CONFIDENCE,
        infra_retries: int = 1,
        iterations: int = 1,
        setup_fail_is_bad: bool = False,
    ) -> Policy:
        """The policy for --repeats, --fail-rate and --confidence.  With
        a failure rate, ``needed`` is runs_for(rate, confidence) runs.
        A run is one trial whatever its ONLY_REPEAT *iterations*: they
        share a boot, so they are not independent."""
        if not 0 < confidence < 1:
            raise ValueError("--confidence must be between 0 and 1")
        if iterations < 1:
            raise ValueError("--iterations must be at least 1")
        if repeats is not None and repeats < 1:
            raise ValueError("--repeats must be at least 1")
        if infra_retries < 0:
            raise ValueError("--infra-retries must be 0 or more")
        if fail_rate is not None:
            if not 0 < fail_rate <= 1:
                raise ValueError("--fail-rate must be above 0 and at most 1")
            needed = runs_for(fail_rate, confidence) or 1
            runs = repeats or needed
        else:
            runs = repeats or 1
            needed = runs
        return cls(
            repeats=runs,
            needed=needed,
            fail_rate=fail_rate,
            confidence=confidence,
            infra_retries=infra_retries,
            setup_fail_is_bad=setup_fail_is_bad,
        )

    def max_runs(self) -> int:
        """Runs after which a commit still short of a verdict (passes
        mixed with skips, say) counts as could-not-tell."""
        return 2 * max(self.repeats, self.needed) + self.infra_retries + 2

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> Policy:
        return cls(**{k: d[k] for k in asdict(cls()) if k in d})


@dataclass
class Tally:
    """What one commit's runs found, over every round."""

    passes: int = 0  # passing runs
    failures: int = 0  # failing runs, crashes and hangs included
    crashes: int = 0  # of the failures, guest crashes or hangs
    skips: int = 0  # runs whose decisive subtest skipped
    missing: int = 0  # runs with no result for a decisive subtest
    infra: int = 0  # runs that told nothing about the commit
    runs: int = 0  # runs counted, of every outcome
    build: str | None = None  # "ok", "failed", or None before a build
    skip_reasons: list[str] = field(default_factory=list)

    def add(
        self,
        outcome: str,
        trials: int = 1,
        crash: bool = False,
        reason: str | None = None,
    ) -> None:
        if outcome not in RUN_OUTCOMES:
            raise ValueError(f"unknown run outcome {outcome!r}")
        self.runs += 1
        if outcome == PASS:
            self.passes += 1
        elif outcome == FAIL:
            self.failures += 1
            if crash:
                self.crashes += 1
        elif outcome == SKIP:
            self.skips += 1
            if reason and reason not in self.skip_reasons:
                self.skip_reasons.append(reason)
        elif outcome == MISSING:
            self.missing += 1
        else:
            self.infra += 1

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> Tally:
        return cls(**{k: d[k] for k in asdict(cls()) if k in d})


def verdict(t: Tally, policy: Policy) -> str:
    """The commit's verdict from its runs (see the module docstring)."""
    if t.build == "failed":
        return BUILD_FAILED
    if t.failures:
        return BAD
    if t.passes >= policy.needed:
        return GOOD
    if t.passes == 0 and t.skips and t.skips >= t.missing:
        return SKIP
    if t.passes == 0 and t.missing:
        return MISSING
    if t.runs == 0:
        return UNTESTED
    if t.infra > policy.infra_retries or t.runs >= policy.max_runs():
        return UNCLEAR
    return PENDING


def runs_wanted(t: Tally, policy: Policy, iterations: int = 1) -> int:
    """How many more runs a pending or untested commit should get: the
    rest of its first round's runs, or enough to reach ``needed``."""
    v = verdict(t, policy)
    if v not in (PENDING, UNTESTED):
        return 0
    short = max(0, policy.needed - t.passes)
    if v == UNTESTED:
        return policy.repeats
    return max(1, short)


def passes_for(fail_rate: float, err: float) -> int:
    """The fewest passes n with (1 - fail_rate)^n <= err, computed in
    logs so that a tiny err does not round 1 - err to 1."""
    if fail_rate >= 1:
        return 1
    if err >= 1:
        return 1
    try:
        return max(1, math.ceil(math.log(err) / math.log1p(-fail_rate)))
    except (ValueError, OverflowError, ZeroDivisionError):
        return 1 << 30


def fmt_chance(p: float) -> str:
    """A probability as a percentage, kept nonzero when it is tiny."""
    pct = 100 * p
    if pct == 0 or pct >= 0.01:
        return f"{pct:.3g}%"
    return f"{pct:.2e}%"


def miss_chance(passes: int, fail_rate: float | None) -> float | None:
    """The chance a commit failing at *fail_rate* passed *passes* times."""
    if fail_rate is None:
        return None
    return (1 - fail_rate) ** passes


def rate_bound(passes: int, confidence: float, k: int = 1) -> float | None:
    """The highest failure rate p at which a commit passing *passes*
    times is not ruled out at *confidence*, when it could have been any
    of *k* commits: k (1 - p)^passes = 1 - confidence."""
    if passes < 1:
        return None
    return -math.expm1(math.log((1 - confidence) / max(1, k)) / passes)


# -- the commit search ----------------------------------------------------


def split_points(candidates: list[int], k: int) -> list[int]:
    """*k* of *candidates* (sorted indices) that cut them into k + 1
    parts as equal as they can be; all of them when there are no more
    than k."""
    n = len(candidates)
    if k <= 0 or n == 0:
        return []
    if n <= k:
        return list(candidates)
    out: list[int] = []
    for j in range(1, k + 1):
        pos = round(j * (n + 1) / (k + 1)) - 1
        pos = min(max(pos, 0), n - 1)
        if candidates[pos] not in out:
            out.append(candidates[pos])
    # Rounding can land two cuts on one commit: fill from the middle out.
    rest = [c for c in candidates if c not in out]
    mid = len(rest) / 2
    rest.sort(key=lambda c: abs(candidates.index(c) - mid))
    while len(out) < k and rest:
        out.append(rest.pop(0))
    return sorted(out)


@dataclass
class Bounds:
    lo: int  # the last good commit below hi
    hi: int  # the first bad commit
    # Good verdicts above hi: the test passed where it should have failed.
    conflicts: list[int]


class CommitSearch:
    """N-way bisect over ``commits`` (oldest first: the good endpoint,
    the commits after it, the bad endpoint last)."""

    def __init__(
        self,
        commits: list[str],
        policy: Policy,
        tallies: dict[str, Tally] | None = None,
        check_ends: bool = True,
        iterations: int = 1,
    ) -> None:
        if len(commits) < 2:
            raise ValueError("a bisect needs a good and a bad commit")
        self.commits = commits
        self.policy = policy
        self.tallies = tallies if tallies is not None else {}
        self.check_ends = check_ends
        self.iterations = iterations

    def tally(self, i: int) -> Tally:
        """Commit *i*'s tally, read only (an empty one if untested)."""
        return self.tallies.get(self.commits[i]) or Tally()

    def slot(self, i: int) -> Tally:
        """Commit *i*'s tally, to add runs to."""
        return self.tallies.setdefault(self.commits[i], Tally())

    def verdict_of(self, i: int) -> str:
        if not self.check_ends and i == 0 and not self.tally(0).runs:
            return GOOD
        if (
            not self.check_ends
            and i == len(self.commits) - 1
            and not self.tally(i).runs
        ):
            return BAD
        return verdict(self.tally(i), self.policy)

    def ends_problem(self) -> str | None:
        """Why the endpoints do not bound a regression, once both are
        decided: None while they do, or are still pending."""
        last = len(self.commits) - 1
        g, b = self.verdict_of(0), self.verdict_of(last)
        good, bad = self.commits[0][:12], self.commits[last][:12]
        if g == BAD:
            return (
                f"the test fails on the good commit {good}: it fails for "
                "another reason there, or the range is wrong"
            )
        if b == GOOD:
            n = self.tally(last).passes
            return (
                f"the test passed {n} times on the bad commit {bad}; give "
                "a lower --fail-rate or more --repeats, or check the range"
            )
        for v, name, which in ((g, good, "good"), (b, bad, "bad")):
            if v in UNTESTABLE:
                return f"the {which} commit {name} could not be tested ({v})"
        return None

    def bounds(self) -> Bounds:
        last = len(self.commits) - 1
        verdicts = [self.verdict_of(i) for i in range(len(self.commits))]
        bads = [i for i, v in enumerate(verdicts) if v == BAD]
        hi = bads[0] if bads else last
        goods = [i for i, v in enumerate(verdicts) if v == GOOD and i < hi]
        lo = goods[-1] if goods else 0
        conflicts = [i for i, v in enumerate(verdicts) if v == GOOD and i > hi]
        if self.policy.fail_rate is not None and self.policy.fail_rate >= 1:
            # Said to fail every time on a bad commit: a commit with both
            # passes and failures contradicts that.
            conflicts += [
                i
                for i in range(len(self.commits))
                if self.tally(i).passes
                and self.tally(i).failures
                and i not in conflicts
            ]
        return Bounds(lo, hi, sorted(conflicts))

    def ends_decided(self) -> bool:
        last = len(self.commits) - 1
        return self.verdict_of(0) not in (PENDING, UNTESTED) and (
            self.verdict_of(last) not in (PENDING, UNTESTED)
        )

    def next_round(self, ways: int) -> dict[int, int]:
        """The commits the next round tests, by index, with how many runs
        each gets.  Empty when the search is over (or stopped: see
        ends_problem)."""
        last = len(self.commits) - 1
        plan: dict[int, int] = {}
        if not self.ends_decided():
            for i in (0, last):
                want = runs_wanted(self.tally(i), self.policy, self.iterations)
                if want:
                    plan[i] = want
            if self.ends_problem():
                return {}
            # The first round also tests inside the range: its result
            # counts once the ends hold.
            ways = max(1, ways - len(plan))
        elif self.ends_problem():
            return {}
        b = self.bounds()
        inside = range(b.lo + 1, b.hi)
        pending = [i for i in inside if self.verdict_of(i) == PENDING]
        for i in pending[:ways]:
            plan[i] = runs_wanted(self.tally(i), self.policy, self.iterations)
        room = ways - min(len(pending), ways)
        untested = [i for i in inside if self.verdict_of(i) == UNTESTED]
        for i in split_points(untested, room):
            plan[i] = self.policy.repeats
        if not plan:
            for i in (b.lo, *b.conflicts):
                if len(plan) < ways:
                    plan.update(self.confirm(i))
        return dict(sorted(plan.items()))

    def could_end_good(self) -> int:
        """K: the commits that could end as the last good one, which is
        every commit below the bad endpoint.  Fixed before any outcome,
        so a bound over them holds whatever the search ran."""
        return len(self.commits) - 1

    def final_needed(self) -> int | None:
        """The passes the last good commit needs before the search ends,
        with --fail-rate: K (1 - P)^n <= 1 - confidence."""
        p = self.policy
        if p.fail_rate is None:
            return None
        target = (1 - p.confidence) / self.could_end_good()
        return max(p.needed, passes_for(p.fail_rate, target))

    def confirm_stuck(self, i: int) -> bool:
        """Whether the good commit *i* has had more runs that told
        nothing (lost, skipped, missing) than the retries allow while it
        is short of final_needed."""
        need = self.final_needed()
        t = self.tally(i)
        if need is None or t.passes >= need or self.verdict_of(i) != GOOD:
            return False
        return t.runs - t.passes - t.failures > self.policy.infra_retries

    def confirm(self, i: int) -> dict[int, int]:
        """More runs of the good commit *i*, when it has fewer passes
        than final_needed.  For the last good commit: a bad commit that
        passed its first runs is the one way the answer goes wrong, and
        it ends as the last good commit.  A failure there moves the
        boundary down.  For a good commit above the first bad one: a
        failure shows that it only passed by chance."""
        need = self.final_needed()
        t = self.tally(i)
        if need is None or (i == 0 and not self.check_ends and not t.runs):
            return {}
        if self.verdict_of(i) != GOOD or t.passes >= need:
            return {}
        if self.confirm_stuck(i):
            return {}
        return {i: need - t.passes}

    def done(self) -> bool:
        return not self.next_round(1)

    def result(self) -> dict[str, Any]:
        """The answer so far: the first bad commit, or the range it is
        in, with what keeps the range from being one commit."""
        out: dict[str, Any] = {}
        problem = self.ends_problem()
        if problem:
            out["status"] = "stopped"
            out["reason"] = problem
            return out
        b = self.bounds()
        out["last_good"] = self.commits[b.lo]
        out["conflicts"] = [self.commits[i] for i in b.conflicts]
        inside = list(range(b.lo + 1, b.hi))
        if self.done():
            if self.confirm_stuck(b.lo):
                out["status"] = "stopped"
                out["reason"] = (
                    f"the last good commit {self.commits[b.lo][:12]} could "
                    f"not get the {self.final_needed()} passes the answer "
                    "needs: its runs kept telling nothing"
                )
                return out
            if b.conflicts:
                # A pass above a failure: not one regression in this
                # range, or a failure rarer than the policy assumes.
                out["status"] = "inconsistent"
                out["first_bad"] = self.commits[b.hi]
                return out
            if not inside:
                out["status"] = "found"
                out["first_bad"] = self.commits[b.hi]
            else:
                out["status"] = "ambiguous"
                out["candidates"] = [
                    self.commits[i] for i in range(b.lo + 1, b.hi + 1)
                ]
                out["untestable"] = {
                    self.commits[i]: self.verdict_of(i) for i in inside
                }
        else:
            out["status"] = "searching"
            out["remaining"] = len(inside)
        if not b.conflicts:
            # Nothing can be claimed while the runs contradict the model.
            out["confidence"] = self.confidence(b.lo)
        return out

    def confidence(self, lo: int) -> dict[str, Any]:
        """How sure the boundary is: the last good commit's passes, and
        what they rule out."""
        t = self.tally(lo)
        assumed = not t.runs and lo == 0 and not self.check_ends
        p = self.policy
        out: dict[str, Any] = {
            "last_good_passes": t.passes,
            "assumed_good": assumed,
            "confidence": p.confidence,
        }
        k = self.could_end_good()
        out["could_end_good"] = k
        miss = miss_chance(t.passes, p.fail_rate)
        if miss is not None:
            out["fail_rate"] = p.fail_rate
            out["wrong_chance"] = min(1.0, k * miss)
        out["rate_bound"] = rate_bound(t.passes, p.confidence, k)
        return out


def confidence_line(c: dict[str, Any]) -> str:
    """The report's line on how sure the boundary is."""
    if c.get("assumed_good"):
        return (
            "The last good commit is the good endpoint, taken as good "
            "without a run (--no-check-ends)."
        )
    n = c["last_good_passes"]
    times = "once" if n == 1 else f"{n} times"
    if c.get("wrong_chance") is not None:
        return (
            f"The last good commit passed {times}; at a failure rate of "
            f"{100 * c['fail_rate']:g}% on bad commits the chance the "
            f"boundary is wrong is at most {fmt_chance(c['wrong_chance'])} "
            "(a union bound "
            f"over the {c['could_end_good']} commits that could have ended "
            "as the last good one)."
        )
    bound = c.get("rate_bound")
    if bound is None:
        return "The last good commit has no passing run."
    return (
        f"The last good commit passed {times}; a failure rate above "
        f"{100 * bound:.3g}% would have shown at "
        f"{100 * c['confidence']:g}% confidence over the "
        f"{c.get('could_end_good', 1)} commits it could have been.  Give "
        "--fail-rate for a probability."
    )
