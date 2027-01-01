"""When a running suite counts as hung (suite_watch)."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from ltvm_pkg import suite_plan, suite_watch
from ltvm_pkg.suite_watch import Watch, limit_seconds, usual_seconds


def _banner(test: str, suite: str = "sanity") -> str:
    return f"== {suite} test {test}: does things ==== 12:00:00 (1798758622)"


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


@pytest.fixture
def clock() -> Clock:
    return Clock()


@pytest.fixture(autouse=True)
def usual(monkeypatch: pytest.MonkeyPatch) -> dict[str, list[int]]:
    """The local durations of sanity's subtests; CI has none."""
    tests = {"0a": [1, 2, 1], "24": [120], "56": [4000], "setup": [20]}
    monkeypatch.setattr(
        suite_plan.TimingStore,
        "load",
        lambda self: {"fstypes": {"ldiskfs": {"sanity": tests}}},
    )
    monkeypatch.setattr(suite_plan, "ci_means", lambda suite: {})
    return tests


@pytest.mark.parametrize(
    ("known", "trouble", "limit"),
    [
        (1, False, 1800),  # a short one still gets 30 minutes
        (240, False, 2400),
        (4000, False, 7600),  # a long one an hour more, not 10 times
        (None, False, 1800),
        (1, True, 300),
        (120, True, 360),
        (None, True, 300),
        (4000, True, 7600),
    ],
)
def test_limit(known: float | None, trouble: bool, limit: float) -> None:
    assert limit_seconds(known, trouble) == limit


def test_usual_is_the_longest_on_any_shape(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The median of each, so that one run that hung does not count."""
    monkeypatch.setattr(
        suite_plan.TimingStore,
        "load",
        lambda self: {
            "fstypes": {
                "ldiskfs": {"sanity": {"1": [10, 9000, 12]}},
                "zfs@cluster": {"sanity": {"1": [40]}},
                "zfs": {"sanityn": {"1": [999]}},
            }
        },
    )
    assert usual_seconds("sanity", "1") == 40
    monkeypatch.setattr(suite_plan, "ci_means", lambda suite: {"1": 55.0})
    assert usual_seconds("sanity", "1") == 55
    assert usual_seconds("sanity", "2") is None


def test_a_subtest_past_its_limit_is_hung(clock: Clock) -> None:
    w = Watch([], "sanity", clock=clock)
    assert w.look(_banner("0a")) == ""
    clock.now += 1800
    assert w.look(_banner("0a")) == ""
    clock.now += 1
    assert w.look(_banner("0a")) == (
        "sanity test 0a has run for 30m and usually takes 1s"
    )
    # The next subtest starts again.
    assert w.look(_banner("24")) == ""
    clock.now += 1800
    assert w.look(_banner("24")) == ""


def test_each_round_of_a_repeated_subtest_has_the_limit(clock: Clock) -> None:
    """ONLY_REPEAT prints the same banner each time, and the probe cuts a
    long one before the round's number and time."""
    w = Watch([], "sanity", clock=clock)
    for started in range(5):
        assert w.look(_banner("0a"), started) == ""
        clock.now += 1000
    clock.now += 801
    assert w.look(_banner("0a"), started)


def test_setup_and_cleanup_have_limits_too(clock: Clock) -> None:
    w = Watch([], "sanity", clock=clock)
    assert w.look("") == ""
    clock.now += 1801
    assert w.look("").startswith("sanity setup has run for 30m and usually")
    done = "== sanity test complete, duration 6 sec == 12:00:00 (1)"
    assert w.look(done) == ""
    clock.now += 1801  # not on record
    assert w.look(done) == "sanity cleanup has run for 30m"


def test_any_banner_is_progress(clock: Clock) -> None:
    """A subtest that prints `== ` lines of its own is still going, and
    is still the one that is named."""
    w = Watch([], "sanity", clock=clock)
    w.look(_banner("0a"))
    clock.now += 1500
    assert w.look("== step 2") == ""
    clock.now += 1500
    assert w.look("== step 2") == ""
    clock.now += 301
    assert w.look("== step 2").startswith("sanity test 0a has run")


def test_time_held_paused_does_not_count(clock: Clock) -> None:
    w = Watch([], "sanity", clock=clock)
    w.look(_banner("0a"), paused=50)
    clock.now += 3000
    assert w.look(_banner("0a"), paused=50 + 1500) == ""
    assert w.look(_banner("0a"), paused=50 + 1000)


@pytest.mark.parametrize(
    ("minutes", "after", "hung"),
    [(2, 119, False), (2, 121, True), (0, 10**6, False)],
)
def test_minutes_replace_the_limit(
    clock: Clock, minutes: float, after: float, hung: bool
) -> None:
    w = Watch([], "sanity", clock=clock, minutes=minutes)
    w.look(_banner("56"))
    clock.now += after
    assert bool(w.look(_banner("56"))) is hung


def test_minutes_leave_setup_its_time(clock: Clock) -> None:
    """Formatting and mounting take over a minute on a good day."""
    w = Watch([], "sanity", clock=clock, minutes=1)
    w.look("")
    clock.now += 1800
    assert w.look("") == ""
    clock.now += 1
    assert w.look("")


def test_a_run_asked_to_go_on_for_a_while(clock: Clock) -> None:
    w = Watch([], "sanity", env=["A=1", "DURATION=7200"], clock=clock)
    w.look(_banner("0a"))
    clock.now += 7200 + 3600
    assert w.look(_banner("0a")) == ""
    clock.now += 1
    assert w.look(_banner("0a"))


@pytest.mark.parametrize(
    ("suite", "env", "after"),
    [
        ("recovery-mds-scale", [], 86400),
        ("recovery-mds-scale", ["DURATION=1800"], 1800 + 3600),
        ("recovery-double-scale", ["FAILOVER_PERIOD=1200"], 86400),
        ("lnet-selftest", ["smoke_DURATION=7200"], 7200 + 3600),
        (
            "lnet-selftest",
            ["DURATION=60", "smoke_DURATION=7200"],
            7200 + 3600,
        ),
        ("parallel-scale", [], 1800),
    ],
)
def test_suites_that_go_on_for_a_day(
    clock: Clock, suite: str, env: list[str], after: float
) -> None:
    w = Watch([], suite, env=env, clock=clock)
    w.look(_banner("fail", suite))
    clock.now += after
    assert w.look(_banner("fail", suite)) == ""
    clock.now += 3601
    assert w.look(_banner("fail", suite))


class TestConsoles:
    @pytest.fixture(autouse=True)
    def _vms(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self.logs = {n: tmp_path / f"{n}.log" for n in ("mds", "oss")}
        for log in self.logs.values():
            log.write_text("INFO: task old:1 blocked for more than 120 sec\n")

        def load(name: str) -> Any:
            if name not in self.logs:
                raise suite_watch.VMNotFound(name)
            return SimpleNamespace(log_path=self.logs[name])

        monkeypatch.setattr(suite_watch.VMInfo, "load", load)
        monkeypatch.setattr(suite_watch.remote_host, "host_of", lambda vm: None)

    def _print(self, node: str, text: str) -> None:
        with open(self.logs[node], "a") as f:
            f.write(text)

    BLOCKED = (
        "[  1.2] INFO: task ll_ost_io00_001:4242 blocked for more than "
        "122 seconds.\n"
    )

    def test_what_the_kernels_report(self) -> None:
        w = Watch(["mds", "oss", "gone"], "sanity")
        assert w.reports() == []  # nothing from before the watch
        self._print("oss", self.BLOCKED)
        self._print("mds", "LustreError: 7:0:(a.c:1:f()) LBUG\n")
        assert w.reports() == [
            "mds: LBUG",
            "oss: task ll_ost_io00_001:4242 blocked for over 122s",
        ]
        assert w.reports() == []
        self._print("mds", "Kernel panic - not syncing: LBUG\r\n")
        assert w.reports() == ["mds: kernel panic: LBUG"]

    def test_from_the_runs_launch(self) -> None:
        w = Watch(["mds"], "sanity", marks={"mds": {"offset": 0}})
        assert w.reports() == ["mds: task old:1 blocked for over 120s"]

    def test_a_line_is_read_whole(self) -> None:
        w = Watch(["mds"], "sanity")
        self._print("mds", self.BLOCKED[:40])
        assert w.reports() == []
        self._print("mds", self.BLOCKED[40:])
        assert len(w.reports()) == 1

    def test_a_log_that_started_again(self) -> None:
        w = Watch(["mds"], "sanity")
        self.logs["mds"].write_text("LBUG\n")
        assert w.reports() == ["mds: LBUG"]

    def test_a_power_cut_is_no_crash(self) -> None:
        """ltvm-power's way to cut a node's power, until it boots."""
        w = Watch(["mds", "oss"], "sanity")
        panic = "Kernel panic - not syncing: sysrq triggered crash\n"
        end = f"---[ end {panic.strip()} ]---\n"
        self._print("mds", "ltvm-power: off\n")
        assert w.reports() == []
        self._print("mds", panic + end)
        assert w.reports() == [] and not w.panicked
        self._print("mds", "Linux version 5.14.0\n" + panic)
        assert w.reports() == ["mds: kernel panic: sysrq triggered crash"]
        assert w.panicked == {"mds"}

    def test_a_subtests_name_is_no_report(self) -> None:
        w = Watch(["mds"], "sanity")
        self._print(
            "mds",
            "Lustre: DEBUG MARKER: == sanity test 27r: (shouldn't LBUG) ==\n",
        )
        assert w.reports() == []

    def test_an_earlier_report_does_not_shorten_the_limit(
        self, clock: Clock
    ) -> None:
        """Neither one from before a watch that starts again, nor one since
        the last look, when the subtest is a new one."""
        w = Watch(["mds"], "sanity", marks={"mds": {"offset": 0}}, clock=clock)
        assert w.look(_banner("0a")) == ""
        assert w.new_reports and not w.trouble
        clock.now += 1000
        self._print("mds", self.BLOCKED)
        assert w.look(_banner("24")) == ""
        assert w.new_reports and not w.trouble
        clock.now += 1000
        assert w.look(_banner("24")) == ""

    def test_a_blocked_task_shortens_the_limit(self, clock: Clock) -> None:
        w = Watch(["mds", "oss"], "sanity", clock=clock)
        w.look(_banner("0a"))
        self._print("oss", self.BLOCKED)
        clock.now += 300
        assert w.look(_banner("0a")) == ""
        assert w.new_reports
        clock.now += 1
        assert w.look(_banner("0a")) == (
            "sanity test 0a has run for 5m and usually takes 1s; "
            "oss: task ll_ost_io00_001:4242 blocked for over 122s"
        )
        assert not w.new_reports
        # It says nothing of the next subtest.
        assert w.look(_banner("24")) == ""
        clock.now += 1800
        assert w.look(_banner("24")) == ""
