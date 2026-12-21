"""bisect_search: verdicts, the N-way split, and whole searches over
simulated commits (deterministic, flaky, untestable)."""

from __future__ import annotations

import random

import pytest

from ltvm_pkg import bisect_search as bs
from ltvm_pkg.bisect_search import (
    BAD,
    BUILD_FAILED,
    FAIL,
    GOOD,
    INFRA,
    MISSING,
    PASS,
    PENDING,
    SKIP,
    UNCLEAR,
    UNTESTED,
    CommitSearch,
    Policy,
    Tally,
)


def commits(n: int) -> list[str]:
    return [f"{i:040x}" for i in range(n)]


def drive(
    n: int,
    first_bad: int,
    policy: Policy,
    ways: int,
    rate: float = 1.0,
    untestable: dict[int, str] | None = None,
    seed: int = 0,
    check_ends: bool = True,
    iterations: int = 1,
) -> tuple[CommitSearch, int, int]:
    """Run a whole search: commit i fails at *rate* when i >= first_bad.
    Returns the search, its rounds and the runs it spent."""
    rng = random.Random(seed)
    s = CommitSearch(
        commits(n), policy, check_ends=check_ends, iterations=iterations
    )
    rounds = runs = 0
    untestable = untestable or {}
    while True:
        plan = s.next_round(ways)
        if not plan:
            break
        rounds += 1
        assert rounds < 60, "the search does not end"
        for i, k in plan.items():
            t = s.slot(i)
            kind = untestable.get(i)
            if kind == "build":
                t.build = "failed"
                continue
            for _ in range(k):
                runs += 1
                if kind:
                    t.add(kind)
                elif i >= first_bad and rng.random() < rate:
                    t.add(FAIL)
                else:
                    t.add(PASS, iterations)
    return s, rounds, runs


class TestPolicy:
    def test_repeats_alone(self) -> None:
        p = Policy.make(repeats=3)
        assert (p.repeats, p.needed) == (3, 3)

    def test_a_fail_rate_sets_the_runs(self) -> None:
        p = Policy.make(fail_rate=0.5, confidence=0.95)
        # 0.5^5 = 3.1% < 5% <= 0.5^4
        assert (p.repeats, p.needed) == (5, 5)

    def test_iterations_are_not_trials(self) -> None:
        # ONLY_REPEAT iterations share a boot: a run is one trial.
        p = Policy.make(fail_rate=0.5, iterations=5)
        assert (p.repeats, p.needed) == (5, 5)
        p = Policy.make(repeats=2, iterations=3)
        assert (p.repeats, p.needed) == (2, 2)
        t = Tally()
        t.add(PASS, trials=3)
        assert t.passes == 1

    def test_a_certain_failure_needs_one_run(self) -> None:
        assert Policy.make(fail_rate=1.0).needed == 1

    @pytest.mark.parametrize(
        "kw",
        [
            {"confidence": 1.0},
            {"fail_rate": 0.0},
            {"fail_rate": 1.5},
            {"repeats": 0},
            {"iterations": 0},
            {"infra_retries": -1},
        ],
    )
    def test_bad_values(self, kw: dict) -> None:
        with pytest.raises(ValueError):
            Policy.make(**kw)

    def test_round_trip(self) -> None:
        p = Policy.make(fail_rate=0.3, infra_retries=2)
        assert Policy.from_dict(p.to_dict()) == p


class TestVerdict:
    p = Policy.make(repeats=2)

    def v(self, **kw: object) -> str:
        t = Tally(**kw)  # type: ignore[arg-type]
        return bs.verdict(t, self.p)

    def test_categories(self) -> None:
        assert self.v() == UNTESTED
        assert self.v(build="failed", passes=3, runs=3) == BUILD_FAILED
        assert self.v(failures=1, passes=5, runs=6) == BAD
        assert self.v(passes=2, runs=2) == GOOD
        assert self.v(passes=1, runs=1) == PENDING
        assert self.v(skips=2, runs=2) == SKIP
        assert self.v(missing=1, runs=1) == MISSING
        assert self.v(infra=1, runs=1) == PENDING
        assert self.v(infra=2, runs=2) == UNCLEAR

    def test_skips_never_count_as_passes(self) -> None:
        assert self.v(passes=1, skips=5, runs=6) == PENDING
        # ... but a commit cannot stay pending for ever.
        assert self.v(passes=1, skips=6, runs=7) == UNCLEAR

    def test_a_crash_is_a_failure(self) -> None:
        t = Tally()
        t.add(FAIL, crash=True)
        assert t.crashes == 1 and bs.verdict(t, self.p) == BAD

    def test_unknown_outcome(self) -> None:
        with pytest.raises(ValueError):
            Tally().add("maybe")

    def test_runs_wanted(self) -> None:
        p = Policy.make(fail_rate=0.5)
        t = Tally()
        assert bs.runs_wanted(t, p) == 5
        t.add(PASS)
        t.add(PASS)
        t.add(INFRA)
        assert bs.runs_wanted(t, p) == 3
        t.add(FAIL)
        assert bs.runs_wanted(t, p) == 0


class TestSplit:
    def test_equal_parts(self) -> None:
        pts = bs.split_points(list(range(1, 10)), 2)
        assert pts == [3, 7]

    @pytest.mark.parametrize(
        "n,k", [(1, 3), (5, 5), (100, 7), (3000, 8), (9, 8)]
    )
    def test_distinct_and_spread(self, n: int, k: int) -> None:
        cand = list(range(10, 10 + n))
        pts = bs.split_points(cand, k)
        assert len(pts) == min(n, k) == len(set(pts))
        assert all(p in cand for p in pts)
        if n > k:
            gaps = [b - a for a, b in zip([9, *pts], [*pts, 10 + n])]
            assert max(gaps) - min(gaps) <= 2

    def test_nothing(self) -> None:
        assert bs.split_points([], 3) == []
        assert bs.split_points([1, 2], 0) == []


class TestSearch:
    def test_deterministic_eight_ways(self) -> None:
        for first in (1, 2, 1500, 2999, 3001):
            s, rounds, _ = drive(3002, first, Policy.make(), ways=8)
            r = s.result()
            assert r["status"] == "found", r
            assert r["first_bad"] == commits(3002)[first]
            assert r["last_good"] == commits(3002)[first - 1]
            # The first round runs the ends and six points.
            assert rounds <= 5

    def test_one_way_is_a_plain_bisect(self) -> None:
        _, rounds, _ = drive(3002, 1234, Policy.make(), ways=1)
        # ends (2 rounds of one) plus log2(3000) halvings
        assert 11 <= rounds <= 13

    def test_more_ways_fewer_rounds(self) -> None:
        r1 = drive(1000, 333, Policy.make(), ways=2)[1]
        r8 = drive(1000, 333, Policy.make(), ways=8)[1]
        assert r8 < r1

    def test_flaky_failures_are_found_at_the_promised_rate(self) -> None:
        p = Policy.make(fail_rate=0.5, confidence=0.95)
        wrong = stopped = inconsistent = 0
        for seed in range(200):
            s, _, _ = drive(120, 61, p, ways=4, rate=0.5, seed=seed)
            r = s.result()
            if r["status"] == "stopped":
                # The bad endpoint passed its 5 runs (3.1%): a stop that
                # says so, not a wrong answer.
                assert "on the bad commit" in r["reason"]
                stopped += 1
                continue
            # Right or wrong, a contradiction is no answer: there is one
            # regression here.
            inconsistent += r["status"] == "inconsistent"
            wrong += r["first_bad"] != commits(120)[61]
        # The last good commit is confirmed to 95% over every commit
        # that could have ended as it; without that this went wrong 38
        # times in 200.
        assert wrong <= 10
        assert stopped <= 15
        # A bad commit above the first bad one that passed its first
        # runs by chance is run again; without that 5 of the 200 did.
        assert inconsistent <= 2

    def test_flaky_without_a_policy_goes_wrong_more(self) -> None:
        loose = sum(
            drive(120, 61, Policy.make(), ways=4, rate=0.5, seed=s)[0]
            .result()
            .get("first_bad")
            != commits(120)[61]
            for s in range(100)
        )
        assert loose > 30

    def test_confidence_reported(self) -> None:
        p = Policy.make(fail_rate=0.5)
        s, _, _ = drive(50, 20, p, ways=4, rate=1.0)
        c = s.result()["confidence"]
        k = c["could_end_good"]
        assert k == 49
        n = c["last_good_passes"]
        assert n > 5 and k * 0.5**n <= 0.05 < k * 0.5 ** (n - 1)
        assert c["wrong_chance"] == pytest.approx(k * 0.5**n)
        assert (
            "the chance the boundary is wrong is at most"
            in bs.confidence_line(c)
        )

    def test_repeats_without_a_rate_give_a_bound(self) -> None:
        s, _, _ = drive(50, 20, Policy.make(repeats=3), ways=4)
        c = s.result()["confidence"]
        assert c["rate_bound"] == pytest.approx(1 - (0.05 / 49) ** (1 / 3))
        assert "would have shown" in bs.confidence_line(c)

    def test_a_build_failure_next_to_the_boundary_is_ambiguous(self) -> None:
        s, _, _ = drive(40, 20, Policy.make(), ways=3, untestable={19: "build"})
        r = s.result()
        assert r["status"] == "ambiguous"
        assert r["candidates"] == commits(40)[19:21]
        assert r["untestable"] == {commits(40)[19]: BUILD_FAILED}

    def test_skips_and_missing_are_skipped_like_git_bisect(self) -> None:
        s, _, _ = drive(
            40, 25, Policy.make(), ways=3, untestable={10: SKIP, 30: MISSING}
        )
        assert s.result()["first_bad"] == commits(40)[25]

    def test_infrastructure_is_retried_then_unclear(self) -> None:
        s, _, _ = drive(
            40, 20, Policy.make(infra_retries=1), ways=3, untestable={19: INFRA}
        )
        r = s.result()
        assert r["status"] == "ambiguous"
        assert r["untestable"] == {commits(40)[19]: UNCLEAR}
        assert s.tally(19).infra == 2

    def test_good_endpoint_fails(self) -> None:
        s, rounds, _ = drive(40, 0, Policy.make(), ways=3)
        r = s.result()
        assert r["status"] == "stopped"
        assert "fails on the good commit" in r["reason"]
        assert rounds == 1

    def test_bad_endpoint_passes(self) -> None:
        s, _, _ = drive(40, 99, Policy.make(repeats=2), ways=3)
        r = s.result()
        assert r["status"] == "stopped"
        assert "passed 2 times on the bad commit" in r["reason"]

    def test_endpoint_that_cannot_build(self) -> None:
        s, _, _ = drive(40, 10, Policy.make(), ways=3, untestable={0: "build"})
        assert "could not be tested" in s.result()["reason"]

    def test_no_check_ends(self) -> None:
        s = CommitSearch(commits(10), Policy.make(), check_ends=False)
        plan = s.next_round(3)
        assert 0 not in plan and 9 not in plan and len(plan) == 3
        s2, _, _ = drive(10, 1, Policy.make(), ways=3, check_ends=False)
        r = s2.result()
        assert r["first_bad"] == commits(10)[1]
        assert r["confidence"]["assumed_good"]
        assert "without a run" in bs.confidence_line(r["confidence"])

    def test_first_round_runs_ends_and_points(self) -> None:
        s = CommitSearch(commits(100), Policy.make(repeats=3))
        plan = s.next_round(6)
        assert plan[0] == plan[99] == 3
        assert len(plan) == 6

    def test_pending_commits_go_first(self) -> None:
        p = Policy.make(fail_rate=0.5)
        s = CommitSearch(commits(30), p)
        for i in (0,):
            for _ in range(5):
                s.slot(i).add(PASS)
        s.slot(29).add(FAIL)
        s.slot(15).add(PASS)
        s.slot(15).add(INFRA)
        plan = s.next_round(3)
        assert plan[15] == 4
        assert len(plan) == 3

    def test_a_good_above_the_first_bad_is_a_conflict(self) -> None:
        s = CommitSearch(commits(10), Policy.make())
        s.slot(0).add(PASS)
        s.slot(9).add(FAIL)
        s.slot(4).add(FAIL)
        s.slot(3).add(PASS)
        s.slot(6).add(PASS)
        assert s.bounds().conflicts == [6]
        assert s.result()["status"] == "inconsistent"
        assert s.result()["conflicts"] == [commits(10)[6]]
        assert s.result()["first_bad"] == commits(10)[4]

    def flaky_conflict(self, **kw: int) -> CommitSearch:
        """4 is the first bad commit, 3 the confirmed last good one, and
        6 passed the 5 runs a good verdict needs."""
        s = CommitSearch(commits(10), Policy.make(fail_rate=0.5, **kw))
        need = s.final_needed()
        assert need is not None and need > 5
        for i, passes in ((0, 5), (3, need), (6, 5)):
            for _ in range(passes):
                s.slot(i).add(PASS)
        s.slot(4).add(FAIL)
        s.slot(9).add(FAIL)
        assert s.bounds().conflicts == [6]
        return s

    def test_a_flaky_conflict_is_run_again(self) -> None:
        s = self.flaky_conflict()
        need = s.final_needed()
        assert need is not None
        assert s.next_round(4) == {6: need - 5}
        assert s.result()["status"] == "searching"
        s.slot(6).add(FAIL)
        assert s.next_round(4) == {}
        r = s.result()
        assert r["status"] == "found" and r["first_bad"] == commits(10)[4]
        assert "confidence" in r

    def test_a_conflict_that_keeps_passing_is_real(self) -> None:
        s = self.flaky_conflict()
        for _ in range(s.next_round(4)[6]):
            s.slot(6).add(PASS)
        assert s.next_round(4) == {}
        r = s.result()
        assert r["status"] == "inconsistent"
        assert r["conflicts"] == [commits(10)[6]]

    def test_a_conflict_whose_runs_are_lost_stays(self) -> None:
        s = self.flaky_conflict(infra_retries=1)
        for _ in range(2):
            s.slot(6).add(INFRA)
        assert s.next_round(4) == {}
        assert s.result()["status"] == "inconsistent"

    def test_conflicts_run_at_most_ways_a_round(self) -> None:
        s = self.flaky_conflict()
        for i in (5, 7, 8):
            for _ in range(5):
                s.slot(i).add(PASS)
        assert list(s.next_round(2)) == [5, 6]

    def test_resume_neither_reruns_nor_rebuilds(self) -> None:
        """A search rebuilt from the tallies plans what is left only."""
        p = Policy.make()
        s = CommitSearch(commits(20), p)
        first = s.next_round(4)
        for i in first:
            s.slot(i).add(FAIL if i >= 7 else PASS)
        again = CommitSearch(commits(20), p, tallies=dict(s.tallies))
        assert not set(again.next_round(4)) & set(first)

    def test_rounds_estimate(self) -> None:
        from ltvm_pkg.bisect import rounds_estimate

        assert rounds_estimate(3000, 8) == 4
        assert rounds_estimate(3000, 1) == 12


class TestReviewCases:
    def test_a_failing_good_end_stops_while_the_bad_end_waits(self) -> None:
        s = CommitSearch(commits(2), Policy.make(infra_retries=1))
        s.slot(0).add(FAIL)
        s.slot(1).add(INFRA)
        assert s.next_round(4) == {}
        assert s.result()["status"] == "stopped"

    def test_a_passing_bad_end_stops_while_the_good_end_waits(self) -> None:
        s = CommitSearch(commits(2), Policy.make(infra_retries=1))
        s.slot(0).add(INFRA)
        s.slot(1).add(PASS)
        assert s.result()["status"] == "stopped"

    def test_the_bound_holds_over_the_whole_search(self) -> None:
        # Commits 0..64, only 0 good, a 50% failure, one way at a time:
        # with the bound over the commits judged good this went wrong
        # 7.7% of the time; over every commit that could end as the
        # last good one it stays within 5%.
        p = Policy.make(fail_rate=0.5, confidence=0.95)
        wrong = 0
        n = 400
        for seed in range(n):
            s, _, _ = drive(65, 1, p, ways=1, rate=0.5, seed=seed)
            r = s.result()
            if r["status"] == "found" and r["first_bad"] != commits(65)[1]:
                wrong += 1
        assert wrong / n <= 0.05

    def test_confirmation_gives_up_on_runs_that_tell_nothing(self) -> None:
        p = Policy.make(fail_rate=0.5, infra_retries=1)
        s = CommitSearch(commits(3), p)
        for _ in range(5):
            s.slot(0).add(PASS)
            s.slot(1).add(PASS)
        s.slot(2).add(FAIL)
        assert s.next_round(1) == {1: s.final_needed() - 5}
        for _ in range(3):
            s.slot(1).add(INFRA)
        assert s.next_round(1) == {}
        r = s.result()
        assert r["status"] == "stopped" and "could not get" in r["reason"]

    def test_status_of_a_new_search_lists_nothing_tested(self) -> None:
        s = CommitSearch(commits(3), Policy.make())
        s.result()
        assert s.tallies == {}


class TestReReview:
    def test_tiny_error_budget(self) -> None:
        pol = Policy.make(fail_rate=0.5, confidence=0.9999999999999)
        s = CommitSearch([f"c{i}" for i in range(2049)], pol)
        n = s.final_needed()
        assert n is not None and 2048 * 0.5**n <= 1 - 0.9999999999999 + 1e-18
        assert bs.passes_for(1.0, 1e-30) == 1

    def test_tiny_chance_is_shown(self) -> None:
        assert bs.fmt_chance(2 / 262144) != "0%"
        assert "e-" in bs.fmt_chance(2 / 262144)

    def test_a_mixed_commit_contradicts_fail_rate_one(self) -> None:
        pol = Policy.make(fail_rate=1.0, repeats=2)
        s = CommitSearch(["g", "x", "b"], pol)
        for o in (PASS, PASS):
            s.slot(0).add(o)
        s.slot(1).add(PASS)
        s.slot(1).add(FAIL)
        for o in (FAIL, FAIL):
            s.slot(2).add(o)
        r = s.result()
        assert r["status"] == "inconsistent"
        assert "x" in r["conflicts"]

    def test_confirmation_honours_infra_retries(self) -> None:
        pol = Policy.make(fail_rate=0.5, infra_retries=0)
        commits = ["g", "x", "b"]
        s = CommitSearch(commits, pol)
        for _ in range(s.final_needed() - 1):
            s.slot(0).add(PASS)
        s.slot(0).add(INFRA)
        s.slot(2).add(FAIL)
        assert s.confirm_stuck(0)
