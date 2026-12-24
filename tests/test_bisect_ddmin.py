"""The ddmin reducer of `ltvm bisect subtests`, against simulated runs."""

from __future__ import annotations

import random

import pytest

from ltvm_pkg.bisect_ddmin import CONFIRM, Reducer, case_key, chunks
from ltvm_pkg.bisect_search import FAIL, INFRA, PASS, SKIP, Policy, Tally


def names(n: int) -> list[str]:
    return [f"{i}a" for i in range(1, n + 1)]


def simulate(
    cands: list[str],
    needs: set[str],
    policy: Policy,
    fail_rate: float = 1.0,
    rng: random.Random | None = None,
    untestable: set[tuple[str, ...]] | None = None,
    max_rounds: int = 60,
) -> tuple[dict, int, int]:
    """Run the reducer to its end: a case fails (at *fail_rate*) when it
    holds everything in *needs*.  The result, rounds and runs."""
    rng = rng or random.Random(1)
    tallies: dict[str, Tally] = {}
    rounds = runs = 0
    while rounds < max_rounds:
        p = Reducer(cands, policy, tallies).plan()
        if not p.runs:
            return p.result, rounds, runs
        rounds += 1
        for key, n in p.runs.items():
            case = p.cases[key]
            t = tallies.setdefault(key, Tally())
            for _ in range(n):
                runs += 1
                if untestable and case in untestable:
                    t.add(SKIP, reason="skipped")
                elif needs <= set(case) and rng.random() < fail_rate:
                    t.add(FAIL)
                else:
                    t.add(PASS)
    raise AssertionError("did not finish")


ONE = Policy.make(repeats=1)


class TestChunks:
    def test_even(self) -> None:
        assert chunks(("a", "b", "c", "d"), 2) == [("a", "b"), ("c", "d")]

    def test_uneven_keeps_order(self) -> None:
        got = chunks(tuple("abcde"), 3)
        assert [x for c in got for x in c] == list("abcde")
        assert sorted(len(c) for c in got) == [1, 2, 2]

    def test_more_parts_than_items(self) -> None:
        assert chunks(("a", "b"), 4) == [("a",), ("b",)]


class TestDeterministic:
    @pytest.mark.parametrize(
        "n,needs",
        [
            (1, {"1a"}),
            (8, {"5a"}),
            (40, {"17a"}),
            (40, {"3a", "31a"}),
            (40, {"3a", "4a", "39a"}),
            (100, {"51a"}),
        ],
    )
    def test_finds_exactly_what_is_needed(
        self, n: int, needs: set[str]
    ) -> None:
        res, rounds, runs = simulate(names(n), needs, ONE)
        assert res["status"] == "found"
        assert set(res["needs"]) == needs
        assert res["unresolved"] == []

    def test_one_culprit_in_log_rounds(self) -> None:
        # One needed subtest among 64: a part fails each step, so the
        # set halves each round (plus the check and the confirmation).
        _, rounds, _ = simulate(names(64), {"23a"}, ONE)
        assert rounds <= 1 + 6 + 1

    def test_confirmation_runs_are_fresh(self) -> None:
        # The answer's removals are run again under keys of their own.
        res, _, _ = simulate(names(16), {"4a", "9a"}, ONE)
        assert res["confidence"]["fresh_passes"] >= 1
        assert res["confidence"]["removals"] == 2

    def test_a_removal_failing_in_confirmation_reduces_further(self) -> None:
        # 3a is not needed but its removal was unlucky in the reduce
        # step: the fresh runs catch it and the search goes on.
        cands = names(4)
        tallies: dict[str, Tally] = {}
        full = tuple(cands)
        alone: tuple[str, ...] = ()
        for c, o in ((full, FAIL), (alone, PASS)):
            tallies.setdefault(case_key(c), Tally()).add(o)
        # The reduce step: halves pass (wrongly for the first), so ddmin
        # cuts to singletons; all pass; complements: only 3a's removal
        # (wrongly) passes.
        for c in (
            ("1a", "2a"),
            ("3a", "4a"),
            ("1a",),
            ("2a",),
            ("3a",),
            ("4a",),
        ):
            tallies.setdefault(case_key(c), Tally()).add(PASS)
        for c in (("2a", "3a", "4a"), ("1a", "3a", "4a"), ("1a", "2a", "4a")):
            tallies.setdefault(case_key(c), Tally()).add(PASS)
        tallies.setdefault(case_key(("1a", "2a", "3a")), Tally()).add(PASS)
        p = Reducer(cands, ONE, tallies).plan()
        assert p.steps[-1].kind == "confirm"
        # Fresh runs: dropping 4a fails this time.
        for key, n in p.runs.items():
            t = tallies.setdefault(key, Tally())
            t.add(FAIL if p.cases[key] == ("1a", "2a", "3a") else PASS)
        p = Reducer(cands, ONE, tallies).plan()
        assert any(s.why == "a removal fails after all" for s in p.steps)

    def test_answer_keeps_suite_order(self) -> None:
        res, _, _ = simulate(names(20), {"18a", "2a"}, ONE)
        assert res["needs"] == ["2a", "18a"]

    def test_first_round_checks_both_ends(self) -> None:
        p = Reducer(names(5), ONE).plan()
        assert set(p.cases.values()) == {tuple(names(5)), ()}

    def test_fails_alone_stops(self) -> None:
        res, rounds, _ = simulate(names(5), set(), ONE)
        assert res["status"] == "stopped"
        assert "fails alone" in res["reason"]
        assert rounds == 1

    def test_no_dependency_stops(self) -> None:
        res, _, _ = simulate(names(5), {"x"}, ONE)
        assert res["status"] == "stopped"
        assert "no dependency" in res["reason"]

    def test_no_candidates(self) -> None:
        p = Reducer([], ONE).plan()
        assert p.result["status"] == "stopped"

    def test_untestable_alone_stops(self) -> None:
        res, _, _ = simulate(names(4), {"2a"}, ONE, untestable={()})
        assert res["status"] == "stopped"
        assert "alone could not be tested" in res["reason"]

    def test_untestable_case_counts_as_passing(self) -> None:
        # 4a..: the half holding the culprit cannot be tested alone, so
        # ddmin keeps going on complements and still narrows the set.
        cands = names(8)
        res, _, _ = simulate(cands, {"6a"}, ONE, untestable={tuple(cands[4:])})
        assert res["status"] == "found"
        assert "6a" in res["needs"]

    def test_unresolved_elements_are_named(self) -> None:
        # Removing 2a cannot be tested, so whether 2a is needed is open.
        cands = ["1a", "2a"]
        res, _, _ = simulate(cands, {"1a"}, ONE, untestable={("1a",)})
        assert res["status"] == "found"
        assert res["needs"] == ["1a", "2a"]
        assert res["unresolved"] == ["2a"]

    def test_resume_reuses_tallies(self) -> None:
        # Replaying from the same tallies plans the same next step.
        tallies: dict[str, Tally] = {}
        cands = names(16)
        for _ in range(3):
            p = Reducer(cands, ONE, tallies).plan()
            for key, n in p.runs.items():
                t = tallies.setdefault(key, Tally())
                for _ in range(n):
                    t.add(FAIL if "9a" in p.cases[key] else PASS)
        a = Reducer(cands, ONE, tallies).plan()
        b = Reducer(cands, ONE, dict(tallies)).plan()
        assert a.runs == b.runs
        assert [s.to_dict() for s in a.steps] == [s.to_dict() for s in b.steps]

    def test_infra_is_retried_not_judged(self) -> None:
        tallies: dict[str, Tally] = {}
        cands = names(4)
        tallies[case_key(tuple(cands))] = Tally()
        tallies[case_key(tuple(cands))].add(INFRA)
        p = Reducer(cands, ONE, tallies).plan()
        assert tuple(cands) in p.cases.values()


class TestFlaky:
    def test_flaky_dependency_found_with_a_fail_rate(self) -> None:
        pol = Policy.make(fail_rate=0.5, confidence=0.95)
        right = 0
        for seed in range(40):
            res, _, _ = simulate(
                names(24),
                {"7a", "19a"},
                pol,
                fail_rate=0.5,
                rng=random.Random(seed),
            )
            if res["status"] == "found" and set(res["needs"]) == {"7a", "19a"}:
                right += 1
        assert right >= 34

    def test_confidence_is_reported(self) -> None:
        pol = Policy.make(fail_rate=0.5, confidence=0.95)
        res, _, _ = simulate(names(8), {"3a"}, pol, fail_rate=0.5)
        c = res["confidence"]
        assert c["fail_rate"] == 0.5
        assert c["removals"] == 1
        # One removal at the first confirmation, whose share of 0.05 is
        # half: 0.5^n <= 0.025 at n = 6.
        assert c["fresh_passes"] >= 6
        assert c["wrong_chance"] == pytest.approx(0.05)

    def test_confirmation_counts_runs(self) -> None:
        pol = Policy.make(repeats=4)
        res, _, _ = simulate(names(8), {"3a"}, pol)
        assert res["runs"] >= 4
        assert res["failed"] >= 1


class TestSecondReview:
    def test_failing_alone_in_confirmation_stops(self) -> None:
        cands = ["51f"]
        tallies: dict[str, Tally] = {}
        tallies.setdefault(case_key(("51f",)), Tally()).add(FAIL)
        tallies.setdefault(case_key(()), Tally()).add(PASS)
        tallies.setdefault(case_key((), CONFIRM), Tally()).add(FAIL)
        p = Reducer(cands, ONE, tallies).plan()
        assert not p.runs
        assert p.result["status"] == "stopped"
        assert "alone" in p.result["reason"]

    def test_a_stop_the_check_shows_needs_no_more_runs(self) -> None:
        pol = Policy.make(fail_rate=0.01, repeats=1)
        tallies: dict[str, Tally] = {}
        tallies.setdefault(case_key(()), Tally()).add(FAIL)
        tallies.setdefault(case_key(("1a", "2a")), Tally()).add(PASS)
        p = Reducer(["1a", "2a"], pol, tallies).plan()
        assert not p.runs and p.result["status"] == "stopped"

    def test_a_short_confirmation_is_unresolved(self) -> None:
        pol = Policy.make(fail_rate=0.5, infra_retries=0)
        cands = ["1a", "2a"]
        r = Reducer(cands, pol)
        need = r.confirm_needed(2, 1)
        tallies: dict[str, Tally] = {}
        for _ in range(pol.needed):
            tallies.setdefault(case_key(("1a", "2a")), Tally()).add(FAIL)
            tallies.setdefault(case_key(()), Tally()).add(PASS)
            tallies.setdefault(case_key(("1a",)), Tally()).add(PASS)
            tallies.setdefault(case_key(("2a",)), Tally()).add(PASS)
        a = tallies.setdefault(case_key(("2a",), CONFIRM), Tally())
        b = tallies.setdefault(case_key(("1a",), CONFIRM), Tally())
        for _ in range(need - 1):
            a.add(PASS)
        a.add(INFRA)
        for _ in range(need):
            b.add(PASS)
        res = Reducer(cands, pol, tallies, confirm_runs=0).plan().result
        assert res["status"] == "found"
        assert res["unresolved"] == ["1a"]
        assert "confidence" not in res

    def test_a_contradiction_at_fail_rate_one(self) -> None:
        pol = Policy.make(fail_rate=1.0, repeats=2)
        tallies: dict[str, Tally] = {}
        t = tallies.setdefault(case_key(("1a", "2a")), Tally())
        t.add(PASS)
        t.add(FAIL)
        res = Reducer(["1a", "2a"], pol, tallies).plan().result
        assert res["status"] == "inconsistent"

    def test_the_answer_counts_runs_of_every_phase(self) -> None:
        # AB fails, A and B pass, then A fails fresh while confirming AB.
        tallies: dict[str, Tally] = {}
        for c, o in (
            (("1a", "2a"), FAIL),
            ((), PASS),
            (("1a",), PASS),
            (("2a",), PASS),
        ):
            tallies.setdefault(case_key(c), Tally()).add(o)
        tallies.setdefault(case_key(("1a",), CONFIRM), Tally()).add(FAIL)
        tallies.setdefault(case_key((), CONFIRM), Tally()).add(PASS)
        res = Reducer(["1a", "2a"], ONE, tallies).plan().result
        assert res["needs"] == ["1a"]
        assert res["failed"] == 1 and res["runs"] == 2

    def test_repeated_confirmations_stay_within_the_bound(self) -> None:
        # The review's case: every prefix of six fails at P, nothing
        # else does, and the reduction's own runs are all lost.  The
        # answer is wrong when a nonminimal prefix is accepted.
        pol = Policy.make(fail_rate=0.5, confidence=0.95, infra_retries=0)
        cands = names(6)
        wrong = 0
        trials = 400
        for seed in range(trials):
            rng = random.Random(seed)
            tallies: dict[str, Tally] = {}
            res = None
            for _ in range(200):
                p = Reducer(cands, pol, tallies).plan()
                if not p.runs:
                    res = p.result
                    break
                for key, n in p.runs.items():
                    case = p.cases[key]
                    t = tallies.setdefault(key, Tally())
                    prefix = tuple(cands[: len(case)]) == case and case
                    for _ in range(n):
                        if (
                            key.startswith(("s",))
                            and case
                            and len(case) < 6
                            and not key.startswith(CONFIRM)
                        ):
                            t.add(INFRA)
                        elif prefix and rng.random() < 0.5:
                            t.add(FAIL)
                        else:
                            t.add(PASS)
            assert res is not None
            if res["status"] == "found" and res["needs"] != ["1a"]:
                wrong += 1
        assert wrong / trials <= 0.05

    def test_a_contradiction_across_phases(self) -> None:
        pol = Policy.make(fail_rate=1.0, repeats=1)
        tallies: dict[str, Tally] = {}
        for c, o in (
            (("1a", "2a"), FAIL),
            ((), PASS),
            (("1a",), PASS),
            (("2a",), PASS),
        ):
            tallies.setdefault(case_key(c), Tally()).add(o)
        tallies.setdefault(case_key(("1a",), CONFIRM), Tally()).add(FAIL)
        res = Reducer(["1a", "2a"], pol, tallies).plan().result
        assert res["status"] == "inconsistent"
        assert res["conflicts"] == [case_key(("1a",))]

    def test_a_tiny_error_share_without_a_rate(self) -> None:
        pol = Policy.make(repeats=1, confidence=0.9999999999999999)
        tallies: dict[str, Tally] = {}
        tallies.setdefault(case_key(("1a",)), Tally()).add(FAIL)
        tallies.setdefault(case_key(()), Tally()).add(PASS)
        tallies.setdefault(case_key((), CONFIRM), Tally()).add(PASS)
        res = Reducer(["1a"], pol, tallies, confirm_runs=0).plan().result
        assert res["status"] == "found"
        assert res["confidence"]["rate_bound"] is not None
