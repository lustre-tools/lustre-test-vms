"""Rate estimates, tally accounting, and stop rules for the flake farm."""

from __future__ import annotations

import json
import math
import random

import pytest

from ltvm_pkg import flake_stats as stats
from ltvm_pkg.flake_stats import StopRule, Tally


@pytest.mark.parametrize(
    "k, n, expected",
    [
        (0, 0, (0.0, 1.0)),
        (0, 10, (0.0, 0.2775)),
        (5, 10, (0.2366, 0.7634)),
        (10, 10, (0.7225, 1.0)),
    ],
)
def test_wilson(k: int, n: int, expected: tuple[float, float]) -> None:
    assert stats.wilson(k, n) == pytest.approx(expected, abs=5e-5)


@pytest.mark.parametrize("k, n", [(-1, 10), (0, -1), (11, 10), (1, 0)])
def test_wilson_rejects_invalid_counts(k: int, n: int) -> None:
    with pytest.raises(ValueError):
        stats.wilson(k, n)


def test_wilson_accepts_custom_quantile() -> None:
    assert stats.wilson(2, 10, 0) == (0.2, 0.2)


def test_z_for() -> None:
    assert stats.z_for(0.95) == pytest.approx(1.959964)
    assert stats.z_for(0.90) == pytest.approx(1.644854)
    assert stats.z_for(math.nextafter(1, 0)) > 8


@pytest.mark.parametrize("confidence", [-0.1, 0.0, 1.0, 1.1, math.nan])
def test_invalid_confidence(confidence: float) -> None:
    with pytest.raises(ValueError):
        stats.z_for(confidence)
    with pytest.raises(ValueError):
        stats.runs_for(0.1, confidence)


@pytest.mark.parametrize(
    "rate, expected",
    [
        (-0.1, None),
        (0.0, None),
        (1e-12, 2_995_732_273_553),
        (0.01, 299),
        (0.1, 29),
        (1.0, 1),
        (1.2, 1),
    ],
)
def test_runs_for(rate: float, expected: int | None) -> None:
    assert stats.runs_for(rate) == expected


def test_runs_for_custom_confidence_and_smallest_positive_rate() -> None:
    assert stats.runs_for(0.5, 0.875) == 3
    runs = stats.runs_for(math.nextafter(0, 1))
    assert runs is not None and runs > 10**323
    assert stats.runs_for(math.nextafter(1, 0), math.nextafter(0, 1)) == 1


class TestTally:
    def test_events_count_separately(self) -> None:
        tally = Tally()
        tally.add_iteration("42a", "PASS", 10)
        tally.add_iteration("42a", "FAIL", None)
        tally.add_iteration("42b", "SKIP", 100)
        tally.add_crash()
        tally.add_infra()

        assert tally.iterations == 3
        assert (
            tally.failures == tally.crashes == tally.skips == tally.infra == 1
        )
        assert tally.reproductions == 2
        assert tally.by_subtest == {"42a": {"iterations": 2, "failures": 1}}
        assert tally.timed == 1
        assert tally.iter_seconds == tally.mean_seconds == 10
        assert tally.iter_sq == 100
        assert tally.stdev_seconds is None

    @pytest.mark.parametrize("status", ["IGNORE", "TIMEOUT", "LBUG", "CRASH"])
    def test_other_iteration_statuses(self, status: str) -> None:
        tally = Tally()
        tally.add_iteration("42a", status, 1.5)

        assert tally.iterations == tally.failures == tally.reproductions == 1
        assert tally.by_subtest == {"42a": {"iterations": 1, "failures": 1}}
        assert tally.crashes == tally.skips == tally.infra == 0
        assert tally.mean_seconds == 1.5

    def test_a_crash_is_a_reproducing_iteration(self) -> None:
        tally = Tally()
        tally.add_iteration("42a", "PASS", 10)
        tally.add_crash("42a")
        tally.add_crash()

        assert tally.iterations == 3
        assert tally.crashes == 2
        assert tally.failures == 0
        assert tally.reproductions == 2
        assert tally.by_subtest == {"42a": {"iterations": 2, "failures": 1}}
        assert tally.timed == 1

    def test_pass_then_crash_is_half(self) -> None:
        tally = Tally()
        tally.add_iteration("42a", "PASS", 10)
        tally.add_crash("42a")
        result = stats.rate(tally)
        assert result["iterations"] == 2
        assert result["rate"] == 0.5
        assert "note" not in result

    def test_timing_uses_only_timed_iterations(self) -> None:
        tally = Tally()
        assert tally.mean_seconds is None
        assert tally.stdev_seconds is None
        tally.add_iteration("42a", "PASS", None)
        tally.add_iteration("42a", "PASS", 0.0)
        tally.add_iteration("42a", "FAIL", 4.0)

        assert tally.timed == 2
        assert tally.mean_seconds == 2
        assert tally.stdev_seconds == pytest.approx(math.sqrt(8))

    def test_variance_roundoff(self) -> None:
        tally = Tally(timed=3, iter_seconds=0.3, iter_sq=0.02999999999999999)
        assert tally.stdev_seconds == 0

    def test_merge_sums_counts_without_sharing_subtest_dicts(self) -> None:
        first = Tally()
        first.add_iteration("42a", "PASS", 2)
        first.add_iteration("42b", "PASS", None)
        first.add_iteration("42a", "SKIP", None)
        first.add_infra()
        second = Tally()
        second.add_iteration("42a", "FAIL", 4)
        second.add_iteration("42c", "PASS", None)
        second.add_crash()
        second.add_infra()

        merged = first.merge(second)
        assert merged == Tally(
            iterations=5,
            failures=1,
            crashes=1,
            skips=1,
            infra=2,
            iter_seconds=6,
            iter_sq=20,
            by_subtest={
                "42a": {"iterations": 2, "failures": 1},
                "42b": {"iterations": 1, "failures": 0},
                "42c": {"iterations": 1, "failures": 0},
            },
            timed=2,
        )
        merged.add_iteration("42b", "FAIL", None)
        merged.add_iteration("42c", "FAIL", None)
        assert first.iterations == 2
        assert second.iterations == 3
        assert first.by_subtest["42a"] == {"iterations": 1, "failures": 0}
        assert first.by_subtest["42b"]["failures"] == 0
        assert second.by_subtest["42c"]["failures"] == 0

    def test_round_trip(self) -> None:
        tally = Tally(crashes=2, skips=3, infra=4)
        tally.add_iteration("42a", "FAIL", 1.5)
        assert Tally.from_dict(json.loads(json.dumps(tally.to_dict()))) == tally

    def test_missing_keys(self) -> None:
        assert Tally.from_dict({}) == Tally()
        assert Tally.from_dict({"iterations": 4, "iter_seconds": 10}) == Tally(
            iterations=4, iter_seconds=10
        )
        restored = Tally.from_dict({"by_subtest": {"42a": {"iterations": 1}}})
        assert restored.by_subtest == {"42a": {"iterations": 1, "failures": 0}}


def test_rate() -> None:
    tally = Tally(iterations=9, failures=1, crashes=1)
    tally.add_iteration("42a", "PASS", 12)

    result = stats.rate(tally, 0.90)
    assert result["iterations"] == 10
    assert result["reproductions"] == 2
    assert result["rate"] == 0.2
    assert (result["low"], result["high"]) == pytest.approx(
        stats.wilson(2, 10, stats.z_for(0.90))
    )
    assert result["confidence"] == 0.90
    assert result["mean_seconds"] == 12
    assert result["stdev_seconds"] is None
    assert result["per_hour"] == 300
    assert result["runs_for_95"] == 14
    assert "note" not in result
    assert json.loads(json.dumps(result)) == result


def test_rate_without_reproductions_or_timing() -> None:
    empty = stats.rate(Tally(infra=3, skips=2))
    assert empty == {
        "iterations": 0,
        "reproductions": 0,
        "rate": None,
        "low": 0.0,
        "high": 1.0,
        "confidence": 0.95,
        "mean_seconds": None,
        "stdev_seconds": None,
        "per_hour": None,
        "interval": "wilson",
        "runs_for_95": None,
    }
    passes = stats.rate(Tally(iterations=10))
    assert passes["rate"] == 0.0
    assert passes["low"] == 0.0
    assert passes["high"] == pytest.approx(0.2775, abs=5e-5)
    assert passes["runs_for_95"] is None


def test_rate_with_zero_duration() -> None:
    tally = Tally()
    tally.add_iteration("42a", "PASS", 0)
    result = stats.rate(tally)
    assert result["mean_seconds"] == 0.0
    assert result["per_hour"] is None


def test_rate_caps_reproductions() -> None:
    # A state file from before crashes counted as iterations.
    tally = Tally(crashes=2)
    empty = stats.rate(tally)
    assert empty["reproductions"] == 2
    assert empty["rate"] is None
    assert (empty["low"], empty["high"]) == (0.0, 1.0)
    assert empty["runs_for_95"] is None
    assert "note" in empty

    tally.add_iteration("42a", "PASS", None)
    result = stats.rate(tally)
    assert result["reproductions"] == 2
    assert result["rate"] == 1.0
    assert (result["low"], result["high"]) == stats.wilson(
        1, 1, stats.z_for(0.95)
    )
    assert result["runs_for_95"] == 1
    assert stats.format_lines(result)[-1] == result["note"]


def test_rate_stopped_on_failure() -> None:
    tally = Tally()
    tally.add_iteration("42a", "PASS", None)
    tally.add_iteration("42a", "FAIL", None)
    result = stats.rate(tally, stopped_on_failure=True)
    assert result["interval"] == "geometric"
    assert result["rate"] is None
    assert "runs_for_95" not in result
    assert result["trials_to_failure"] == 2
    assert (result["low"], result["high"]) == pytest.approx(
        stats.first_failure_interval(2)
    )
    assert "stopped at the first failure" in result["note"]
    assert stats.format_lines(result)[-1] == result["note"]
    assert json.loads(json.dumps(result)) == result

    fixed = stats.rate(tally)
    assert fixed["interval"] == "wilson"
    assert fixed["rate"] == 0.5
    assert "note" not in fixed

    passes = Tally(iterations=10)
    result = stats.rate(passes, stopped_on_failure=True)
    assert result["interval"] == "wilson"
    assert "note" not in result


@pytest.mark.parametrize(
    "tally, single",
    [
        (Tally(iterations=40, failures=3), True),
        (Tally(iterations=40, failures=1), False),
    ],
)
def test_rate_stopped_on_failure_without_an_interval(
    tally: Tally, single: bool
) -> None:
    result = stats.rate(tally, stopped_on_failure=True, single_subtest=single)
    assert result["interval"] is None
    assert result["rate"] is result["low"] is result["high"] is None
    assert "runs_for_95" not in result
    assert "counts give no rate" in result["note"]
    n = tally.failures
    unit = "reproduction" if n == 1 else "reproductions"
    assert stats.format_lines(result)[0] == (
        f"40 iterations, {n} {unit}: stopped at the failure limit, so no rate"
    )


def test_rate_stopped_on_failure_extends_the_cap_note() -> None:
    result = stats.rate(Tally(iterations=1, crashes=2), stopped_on_failure=True)
    assert result["note"].startswith("Reproductions exceed")
    assert "farm stopped at a failure" in result["note"]


def test_first_failure_interval() -> None:
    low, high = stats.first_failure_interval(1)
    assert low == pytest.approx(0.025)
    assert high == 1.0
    # P(N <= n) = 1 - (1 - p)^n and P(N >= n) = (1 - p)^(n - 1) are
    # each 2.5% at the two ends.
    low, high = stats.first_failure_interval(412)
    assert 1 - (1 - low) ** 412 == pytest.approx(0.025)
    assert (1 - high) ** 411 == pytest.approx(0.025)
    with pytest.raises(ValueError):
        stats.first_failure_interval(0)
    with pytest.raises(ValueError):
        stats.first_failure_interval(5, 1.0)


def _first_failure(rng: random.Random, p: float) -> int:
    n = 1
    while rng.random() >= p:
        n += 1
    return n


@pytest.mark.parametrize("p", [0.02, 0.1])
def test_first_failure_coverage_simulated(p: float) -> None:
    """One worker stopping at the first failure: the reported interval
    holds the true rate about 95% of the time, where a Wilson interval
    over the same counts falls well short and its point rate runs high."""
    rng = random.Random(20261217)
    runs = 2000
    covered = wilson_covered = 0
    point_sum = 0.0
    for _ in range(runs):
        tally = Tally(iterations=_first_failure(rng, p), failures=1)
        result = stats.rate(tally, stopped_on_failure=True)
        covered += result["low"] <= p <= result["high"]
        fixed = stats.rate(tally)
        wilson_covered += fixed["low"] <= p <= fixed["high"]
        point_sum += fixed["rate"]
    assert covered / runs >= 0.94
    assert wilson_covered / runs < 0.91
    assert point_sum / runs > 2 * p


@pytest.mark.parametrize("p", [0.001, 0.01, 0.05, 0.3])
def test_first_failure_coverage_exact(p: float) -> None:
    # Sum P(first failure on iteration n) = p (1 - p)^(n - 1) over the n
    # whose interval holds p, leaving out a tail below 1e-12.
    last = math.ceil(math.log(1e-12) / math.log1p(-p))
    covered = math.fsum(
        p * (1 - p) ** (n - 1)
        for n in range(1, last + 1)
        if (bounds := stats.first_failure_interval(n))[0] <= p <= bounds[1]
    )
    assert covered >= 0.95


class TestStopRule:
    @pytest.mark.parametrize(
        "failures, iterations, seconds",
        [
            (None, None, None),
            (0, 1, None),
            (-1, 1, None),
            (1, 0, None),
            (1, -1, None),
            (1, None, 0),
            (1, None, -1),
            (1, None, math.nan),
        ],
    )
    def test_validation(
        self,
        failures: int | None,
        iterations: int | None,
        seconds: float | None,
    ) -> None:
        with pytest.raises(ValueError):
            StopRule(failures, iterations, seconds)

    def test_round_trip_and_missing_keys(self) -> None:
        rule = StopRule(failures=None, iterations=500, seconds=14.2)
        assert (
            StopRule.from_dict(json.loads(json.dumps(rule.to_dict()))) == rule
        )
        assert StopRule.from_dict({}) == StopRule(failures=1)
        assert StopRule.from_dict({"iterations": 10}) == StopRule(iterations=10)
        assert StopRule.from_dict({"failures": None, "seconds": 5}) == StopRule(
            failures=None, seconds=5
        )

    def test_describe(self) -> None:
        assert StopRule().describe() == "stop at the first failure"
        assert StopRule(failures=2).describe() == "stop after 2 failures"
        assert (
            StopRule(failures=None, iterations=1).describe()
            == "stop after 1 iteration"
        )
        assert (
            StopRule(iterations=500, seconds=7200).describe()
            == "stop at the first failure, or after 500 iterations, or after 2h00m"
        )
        assert (
            StopRule(failures=None, seconds=185).describe()
            == "stop after 3m05s"
        )


def test_stop_reason_precedence() -> None:
    rule = StopRule(failures=2, iterations=10, seconds=60)
    tally = Tally(iterations=10, failures=1, crashes=1)
    assert stats.stop_reason(rule, tally, 60) == "failures"
    tally.crashes = 0
    assert stats.stop_reason(rule, tally, 60) == "iterations"
    tally.iterations = 9
    assert stats.stop_reason(rule, tally, 60) == "time"
    assert stats.stop_reason(rule, tally, 59.9) is None


def test_stop_reason_ignores_infra_and_unset_limits() -> None:
    assert stats.stop_reason(StopRule(), Tally(infra=100), 100) is None
    rule = StopRule(failures=None, seconds=0.5)
    tally = Tally(iterations=100, failures=99, crashes=50)
    assert stats.stop_reason(rule, tally, 0.4) is None
    assert stats.stop_reason(rule, tally, 0.5) == "time"


@pytest.mark.parametrize(
    "cap, done, running, batch, expected",
    [
        (None, 100, 4, 20, 20),
        (10, 10, 3, 20, 0),
        (10, 11, 3, 20, 0),
        (10, 9, 20, 20, 1),
        (10, 3, 3, 20, 3),
        (10, 4, 3, 20, 2),
        (10, 3, 1, 20, 7),
        (10, 3, 3, 2, 2),
    ],
)
def test_batch_repeat(
    cap: int | None, done: int, running: int, batch: int, expected: int
) -> None:
    rule = StopRule(iterations=cap)
    assert (
        stats.batch_repeat(rule, Tally(iterations=done), running, batch)
        == expected
    )


def test_format_lines_with_reproductions_and_timing() -> None:
    tally = Tally(
        iterations=412,
        failures=3,
        timed=2,
        iter_seconds=28.4,
        iter_sq=2 * 14.2**2 + 1.1**2,
    )
    assert stats.format_lines(stats.rate(tally)) == [
        "412 iterations, 3 reproductions: rate 0.73% (95% CI 0.25% to 2.1%)",
        "mean iteration 14.2s (sd 1.1s), 254/h per worker",
    ]


def test_format_lines_without_reproductions_or_iterations() -> None:
    assert stats.format_lines(stats.rate(Tally(iterations=412))) == [
        "412 iterations, no reproduction: rate below 0.92% at 95%"
    ]
    assert stats.format_lines(stats.rate(Tally())) == [
        "0 iterations, no reproduction: rate unavailable"
    ]


def test_format_lines_whole_percentages_and_long_duration() -> None:
    tally = Tally()
    tally.add_iteration("42a", "FAIL", 3720)
    tally.add_iteration("42a", "PASS", None)
    assert stats.format_lines(stats.rate(tally)) == [
        "2 iterations, 1 reproduction: rate 50% (95% CI 9.5% to 91%)",
        "mean iteration 1h02m, 1/h per worker",
    ]


def test_format_lines_first_failure() -> None:
    tally = Tally(iterations=412, failures=1)
    assert stats.format_lines(stats.rate(tally, stopped_on_failure=True)) == [
        "412 iterations to the first reproduction: rate 0.0061% to 0.89%"
        " (95%, from iterations to first failure)",
        "The farm stopped at the first failure, so the interval comes from"
        " the number of iterations to it and assumes independent"
        " iterations. For a rate, run with --failures 0 --iterations N.",
    ]
