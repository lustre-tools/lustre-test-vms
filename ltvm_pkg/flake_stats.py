"""Count flake farm results, estimate failure rates, and apply stop rules."""

from __future__ import annotations

import math
from dataclasses import asdict, dataclass, field
from statistics import NormalDist
from typing import Any


def wilson(k: int, n: int, z: float = 1.96) -> tuple[float, float]:
    if not 0 <= k <= n:
        raise ValueError("counts must satisfy 0 <= k <= n")
    if n == 0:
        return 0.0, 1.0

    z = abs(z)
    fraction = k / n
    adjustment = z * z / n
    center = fraction + adjustment / 2
    margin = z * math.sqrt((fraction * (1 - fraction) + adjustment / 4) / n)
    scale = 1 + adjustment
    low = max(0.0, (center - margin) / scale) if k else 0.0
    high = min(1.0, (center + margin) / scale) if k < n else 1.0
    return low, high


def _check_confidence(confidence: float) -> None:
    if not 0 < confidence < 1:
        raise ValueError("confidence must be between 0 and 1")


def z_for(confidence: float) -> float:
    _check_confidence(confidence)
    return -NormalDist().inv_cdf((1 - confidence) / 2)


def runs_for(rate: float, confidence: float = 0.95) -> int | None:
    _check_confidence(confidence)
    if rate <= 0:
        return None
    if rate >= 1:
        return 1

    target = -math.log1p(-confidence)
    single = -math.log1p(-rate)
    try:
        return max(1, math.ceil(target / single))
    except OverflowError:
        target_num, target_den = target.as_integer_ratio()
        single_num, single_den = single.as_integer_ratio()
        numerator = target_num * single_den
        denominator = target_den * single_num
        return (numerator + denominator - 1) // denominator


@dataclass
class Tally:
    iterations: int = 0
    failures: int = 0
    crashes: int = 0
    skips: int = 0
    infra: int = 0
    iter_seconds: float = 0.0
    iter_sq: float = 0.0
    by_subtest: dict[str, dict[str, int]] = field(default_factory=dict)
    timed: int = 0

    def add_iteration(
        self, subtest: str, status: str, seconds: float | None
    ) -> None:
        if status == "SKIP":
            self.skips += 1
            return

        counts = self.by_subtest.setdefault(
            subtest, {"iterations": 0, "failures": 0}
        )
        self.iterations += 1
        counts["iterations"] += 1
        if status != "PASS":
            self.failures += 1
            counts["failures"] += 1
        if seconds is not None:
            self.timed += 1
            self.iter_seconds += seconds
            self.iter_sq += seconds * seconds

    def add_crash(self, subtest: str | None = None) -> None:
        """Count a crash as a trial that reproduced."""
        self.crashes += 1
        self.iterations += 1
        if subtest is not None:
            counts = self.by_subtest.setdefault(
                subtest, {"iterations": 0, "failures": 0}
            )
            counts["iterations"] += 1
            counts["failures"] += 1

    def add_infra(self) -> None:
        self.infra += 1

    def merge(self, other: Tally) -> Tally:
        by_subtest = {
            name: counts.copy() for name, counts in self.by_subtest.items()
        }
        for name, counts in other.by_subtest.items():
            merged = by_subtest.setdefault(
                name, {"iterations": 0, "failures": 0}
            )
            merged["iterations"] += counts["iterations"]
            merged["failures"] += counts["failures"]
        return Tally(
            iterations=self.iterations + other.iterations,
            failures=self.failures + other.failures,
            crashes=self.crashes + other.crashes,
            skips=self.skips + other.skips,
            infra=self.infra + other.infra,
            iter_seconds=self.iter_seconds + other.iter_seconds,
            iter_sq=self.iter_sq + other.iter_sq,
            by_subtest=by_subtest,
            timed=self.timed + other.timed,
        )

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> Tally:
        return cls(
            iterations=d.get("iterations", 0),
            failures=d.get("failures", 0),
            crashes=d.get("crashes", 0),
            skips=d.get("skips", 0),
            infra=d.get("infra", 0),
            iter_seconds=d.get("iter_seconds", 0.0),
            iter_sq=d.get("iter_sq", 0.0),
            by_subtest={
                name: {
                    "iterations": counts.get("iterations", 0),
                    "failures": counts.get("failures", 0),
                }
                for name, counts in d.get("by_subtest", {}).items()
            },
            timed=d.get("timed", 0),
        )

    @property
    def reproductions(self) -> int:
        return self.failures + self.crashes

    @property
    def mean_seconds(self) -> float | None:
        return self.iter_seconds / self.timed if self.timed else None

    @property
    def stdev_seconds(self) -> float | None:
        if self.timed < 2:
            return None
        mean = self.iter_seconds / self.timed
        variance = (self.iter_sq - self.iter_seconds * mean) / (self.timed - 1)
        return math.sqrt(max(0.0, variance))


def first_failure_interval(
    n: int, confidence: float = 0.95
) -> tuple[float, float]:
    """Interval for the failure rate from n iterations to the first
    failure, by inverting the two tails of the geometric distribution."""
    _check_confidence(confidence)
    if n < 1:
        raise ValueError("the first failure needs at least one iteration")
    tail = (1 - confidence) / 2
    low = -math.expm1(math.log1p(-tail) / n)
    high = 1.0 if n == 1 else -math.expm1(math.log(tail) / (n - 1))
    return low, high


def rate(
    t: Tally,
    confidence: float = 0.95,
    stopped_on_failure: bool = False,
    single_subtest: bool = True,
) -> dict[str, Any]:
    iterations = t.iterations
    reproductions = t.reproductions
    counted = min(reproductions, iterations)
    mean = t.mean_seconds
    stats: dict[str, Any] = {
        "iterations": iterations,
        "reproductions": reproductions,
        "confidence": confidence,
        "mean_seconds": mean,
        "stdev_seconds": t.stdev_seconds,
        "per_hour": 3600 / mean if mean is not None and mean > 0 else None,
    }
    notes = []
    # Only state files written before crashes counted as iterations.
    if reproductions > iterations:
        notes.append(
            "Reproductions exceed completed iterations. "
            "The rate and interval cap the count at the number of iterations."
        )
    if stopped_on_failure and counted:
        # The run's length depended on its outcome, so reproductions
        # over iterations is not a binomial estimate.
        stats["interval"] = None
        stats["rate"] = None
        stats["low"] = stats["high"] = None
        if counted == 1 and reproductions == 1 and single_subtest:
            stats["interval"] = "geometric"
            stats["trials_to_failure"] = iterations
            stats["low"], stats["high"] = first_failure_interval(
                iterations, confidence
            )
            notes.append(
                "The farm stopped at the first failure, so the interval "
                "comes from the number of iterations to it and assumes "
                "independent iterations."
            )
        else:
            notes.append(
                "The farm stopped at a failure, so the counts give no rate."
            )
        notes.append("For a rate, run with --failures 0 --iterations N.")
    else:
        point = counted / iterations if iterations else None
        low, high = wilson(counted, iterations, z_for(confidence))
        stats["interval"] = "wilson"
        stats["rate"] = point
        stats["low"] = low
        stats["high"] = high
        stats["runs_for_95"] = runs_for(point) if point is not None else None
    if notes:
        stats["note"] = " ".join(notes)
    return stats


@dataclass
class StopRule:
    failures: int | None = 1
    iterations: int | None = None
    seconds: float | None = None

    def __post_init__(self) -> None:
        limits = self.to_dict()
        if all(value is None for value in limits.values()):
            raise ValueError("at least one stop limit is required")
        for name, value in limits.items():
            if value is not None and not value > 0:
                raise ValueError(f"{name} must be greater than zero")

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> StopRule:
        return cls(
            failures=d.get("failures", 1),
            iterations=d.get("iterations"),
            seconds=d.get("seconds"),
        )

    def describe(self) -> str:
        limits = []
        if self.failures == 1:
            limits.append("at the first failure")
        elif self.failures is not None:
            limits.append(f"after {self.failures} failures")
        if self.iterations is not None:
            unit = "iteration" if self.iterations == 1 else "iterations"
            limits.append(f"after {self.iterations} {unit}")
        if self.seconds is not None:
            limits.append(f"after {_duration(self.seconds)}")
        return "stop " + ", or ".join(limits)


def stop_reason(rule: StopRule, total: Tally, elapsed: float) -> str | None:
    if rule.failures is not None and total.reproductions >= rule.failures:
        return "failures"
    if rule.iterations is not None and total.iterations >= rule.iterations:
        return "iterations"
    if rule.seconds is not None and elapsed >= rule.seconds:
        return "time"
    return None


def batch_repeat(rule: StopRule, total: Tally, running: int, batch: int) -> int:
    if rule.iterations is None:
        return batch
    remaining = rule.iterations - total.iterations
    if remaining <= 0:
        return 0
    return min(batch, (remaining + running - 1) // running)


def _duration(seconds: float) -> str:
    if not math.isfinite(seconds):
        return f"{seconds:g}s"
    if round(seconds, 1) < 60:
        return f"{seconds:.1f}".removesuffix(".0") + "s"
    minutes, remainder = divmod(round(seconds), 60)
    if minutes < 60:
        return f"{minutes}m{remainder:02d}s"
    hours, minutes = divmod(minutes, 60)
    return f"{hours}h{minutes:02d}m"


def _percent(fraction: float) -> str:
    percent = 100 * fraction
    return f"{percent:.2g}%" if percent < 10 else f"{percent:.0f}%"


def format_lines(stats: dict[str, Any]) -> list[str]:
    iterations = stats["iterations"]
    reproductions = stats["reproductions"]
    unit = "iteration" if iterations == 1 else "iterations"
    first = f"{iterations} {unit}"
    confidence = f"{100 * stats['confidence']:g}%"
    if stats.get("interval") == "geometric":
        low = _percent(stats["low"])
        high = _percent(stats["high"])
        first += (
            f" to the first reproduction: rate {low} to {high}"
            f" ({confidence}, from iterations to first failure)"
        )
    else:
        if reproductions:
            unit = "reproduction" if reproductions == 1 else "reproductions"
            first += f", {reproductions} {unit}"
        else:
            first += ", no reproduction"
        if stats.get("interval") is None and reproductions:
            first += ": stopped at the failure limit, so no rate"
        elif stats["rate"] is None:
            first += ": rate unavailable"
        elif reproductions:
            point = _percent(stats["rate"])
            low = _percent(stats["low"])
            high = _percent(stats["high"])
            first += f": rate {point} ({confidence} CI {low} to {high})"
        else:
            first += f": rate below {_percent(stats['high'])} at {confidence}"

    lines = [first]
    if stats["mean_seconds"] is not None:
        timing = f"mean iteration {_duration(stats['mean_seconds'])}"
        if stats["stdev_seconds"] is not None:
            timing += f" (sd {_duration(stats['stdev_seconds'])})"
        if stats["per_hour"] is not None:
            timing += f", {stats['per_hour']:.0f}/h per worker"
        lines.append(timing)
    if "note" in stats:
        lines.append(stats["note"])
    return lines
