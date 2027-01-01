"""One job's life in the suite queue, from its start to its verdict:
what Queue.follow and Queue.finish_attempt leave on disk, in the log and
in the queue's hands, for the user and for a later --resume.

The guest is test_suite_queue_watch's scripted one, on a fake clock that
only waits and sleeps move, so no test takes real time."""

from __future__ import annotations

import errno
import json
import os
import re
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from ltvm_pkg import (
    queue_base,
    queue_command,
    queue_summary,
    queue_watch,
    suite_results,
    suite_run,
    vm_claim,
)
from ltvm_pkg import suite_plan as sp
from ltvm_pkg import suite_queue as sq
from ltvm_pkg.mem_watch import Action
from ltvm_pkg.queue_job import Job, read_state
from ltvm_pkg.suite_run import RunStatus, Unreachable
from tests.results_fixture import agrees
from tests.test_suite_queue import _job, _pass
from tests.test_suite_queue_watch import WatchOps, _watched

MINUTE = 60.0


class Clock:
    """The queue's now() and sleep()."""

    def __init__(self) -> None:
        self.t = 1_800_000_000.0

    def __call__(self) -> float:
        return self.t

    def sleep(self, seconds: float) -> None:
        self.t += seconds


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Clock:
    c = Clock()
    monkeypatch.setattr(queue_base, "now", c)
    monkeypatch.setenv("LTVM_SUITE_TIMINGS", str(tmp_path / "timings.json"))
    return c


# A look that gets no answer.
SILENT: dict[str, Any] = {"silent": True}


def running(test: str = "", **found: Any) -> dict[str, Any]:
    """A look that finds the run going, in *test*."""
    current = f"== sanity test {test}: x ==" if test else ""
    return {"state": "running", "current": current, **found}


class Guest(WatchOps):
    """WatchOps on a fake clock.  A script's `looks` are what the queue
    finds each time it asks after the run, in order; the script's
    verdict is what every later look finds.  A look's `then` is called
    as it is taken, for what happens at that moment.  A wait for a run
    still going takes the time it was given, or the script's `window` if
    that is shorter; one for a run that ends takes `ends_after`
    seconds."""

    def __init__(
        self, clock: Clock, scripts: dict[str, list[dict[str, Any]]]
    ) -> None:
        super().__init__(scripts)
        self.clock = clock

    def _going(self, s: dict[str, Any]) -> bool:
        return bool(s.get("looks")) or s["verdict"] in ("hang", "lost")

    def wait(self, vm: str, run_id: str, seconds: int) -> str | None:  # type: ignore[override]
        if run_id not in self.runs:
            return None
        _, s = self.runs[run_id]
        window = min(seconds, s.get("window", seconds))
        self.clock.sleep(window if self._going(s) else s.get("ends_after", 30))
        said = s.get("said")
        if vm in self.unreachable:
            raise Unreachable(f"{vm}: no answer", stdout=said or "")
        return said

    def status(self, vm: str, run_id: str) -> RunStatus | None:
        assert vm not in self.paused_now, "status of a paused guest"
        if run_id not in self.runs:
            return None
        _, s = self.runs[run_id]
        if not s.get("looks"):
            return super().status(vm, run_id)
        look = dict(s["looks"].pop(0))
        if then := look.pop("then", None):
            then()
        if look.get("silent"):
            raise Unreachable(f"{vm}: no answer")
        return RunStatus(run_id, **look)

    def collect(
        self,
        vm: str,
        run_id: str,
        dest: Path,
        terminal: RunStatus | None = None,
    ) -> bool:
        """A script's `files` come with the copy too."""
        ok = super().collect(vm, run_id, dest, terminal=terminal)
        for name, text in self.runs[run_id][1].get("files", {}).items():
            (dest / name).write_text(text)
        return ok

    def commands(self, *names: str) -> list[str]:
        return [w.split()[0] for w, _ in self.calls if w.split()[0] in names]


def _story(
    tmp_path: Path,
    clock: Clock,
    attempts: list[dict[str, Any]],
    tests: list[str] | None = None,
    **cfg: Any,
) -> tuple[sq.Queue, Job, Guest]:
    """A queue of one job, `sanity`, whose attempts play *attempts*."""
    job = _job("sanity", tests or ["1", "2", "3"], 60)
    vars(job).update(cfg.pop("job", {}))
    ops = Guest(clock, {"sanity": attempts})
    q = _watched(tmp_path, [job], ops, max_vms=1, **cfg)
    q.sleep = clock.sleep
    return q, job, ops


def log(where: Path) -> list[str]:
    """queue.log without the times, and run ids without theirs."""
    text = (where / queue_base.LOG).read_text()
    lines = [line.split(" ", 1)[1] for line in text.splitlines()]
    return [re.sub(r"\.\d{8}-\d{6}", ".RUN", line) for line in lines]


def on_disk(where: Path) -> dict[str, Any]:
    """The first job as queue.json has it: what --resume would read."""
    job: dict[str, Any] = json.loads((where / queue_base.STATE).read_text())[
        "jobs"
    ][0]
    return job


def _work(q: sq.Queue) -> None:
    """The one job on its machine's worker, in this thread."""
    q.scheduler.reserve_job("tt-q1", q.jobs()[0])
    q.worker(1)


def result(q: sq.Queue) -> dict[str, Any]:
    """The first job as the summary reports it."""
    job: dict[str, Any] = queue_summary.summarize(q.qdir, q.state)["jobs"][0]
    agrees(q.qdir)
    return job


def verdicts(job: Job) -> list[str]:
    return [a["verdict"] for a in job.attempts]


CRASH = {
    "verdict": "crash",
    "results": [("1", "PASS", 3)],
    "unfinished": "2",
}
HANG = {
    "verdict": "hang",
    "results": [("1", "PASS", 3)],
    "current": "== sanity test 2: x ==",
}


class TestEnd:
    """A run that ends by itself."""

    def test_a_clean_pass(self, tmp_path: Path, clock: Clock) -> None:
        q, job, ops = _story(
            tmp_path, clock, [{**_pass(["1", "2", "3"]), "ends_after": 90}]
        )
        q.run()
        saved = on_disk(tmp_path)
        assert saved == job.as_dict()
        assert saved["state"] == "done" and saved["vm"] is None
        (att,) = saved["attempts"]
        assert att["verdict"] == "done" and att["rc"] == 0
        assert att["counts"] == {"PASS": 3}
        assert att["ended"] - att["started"] == 90
        assert att["collected"] is True and att["ending"] is True
        assert (tmp_path / att["dest"] / "logs" / "results.yml").is_file()
        assert log(tmp_path) == [
            "tt-q1: creating",
            "tt-q1: deploying",
            "tt-q1: up after 0s",
            "tt-q1: start sanity (est 1m00s, attempt 1)",
            "tt-q1: sanity done in 1m30s: 3 pass, 0 fail, 0 skip",
            "tt-q1: destroyed",
        ]
        assert ops.commands("save_crash", "save_console", "remove") == [
            "save_console",
            "remove",
        ]
        assert result(q)["result"] == "pass"
        assert set(sp.TimingStore().durations("ldiskfs", "sanity")) == {
            "1",
            "2",
            "3",
        }

    def test_a_failed_subtest(self, tmp_path: Path, clock: Clock) -> None:
        """A result like any other: no retry.  The run stays in the
        guest, and the next job does not trust its mount."""
        failing = {
            "verdict": "done",
            "rc": 1,
            "results": [("1", "PASS", 3), ("2", "FAIL", 5), ("3", "PASS", 3)],
        }
        q, job, ops = _story(tmp_path, clock, [failing])
        q.state["jobs"].append(_job("sanity.next", ["4"], 50))
        ops.scripts["sanity.next"] = [_pass(["4"])]
        q.run()
        assert on_disk(tmp_path) == job.as_dict() and job.state == "done"
        (att,) = job.attempts
        assert att["verdict"] == "done" and att["rc"] == 1
        assert att["counts"] == {"PASS": 2, "FAIL": 1}
        assert "tt-q1: sanity done in 30s: 2 pass, 1 fail, 0 skip" in log(
            tmp_path
        )
        # The machine is kept, and only the passing job's run removed.
        assert ops.commands("create", "reuse", "remove") == [
            "create",
            "remove",
        ]
        assert result(q)["result"] == "fail"


class TestFullResults:
    """--full-results saves more of a failed attempt, before its
    machine goes and before its consoles, which the task dump adds to."""

    FAILING = {
        "verdict": "done",
        "rc": 1,
        "results": [("1", "PASS", 3), ("2", "FAIL", 5)],
    }

    @pytest.mark.parametrize(
        "script,how",
        [
            (FAILING, {"stuck": False, "rebooted": []}),
            (HANG, {"stuck": True, "rebooted": []}),
            (CRASH, {"stuck": True, "rebooted": ["tt-q1"]}),
        ],
    )
    def test_a_failed_attempt(
        self,
        tmp_path: Path,
        clock: Clock,
        script: dict[str, Any],
        how: dict[str, Any],
    ) -> None:
        q, job, ops = _story(
            tmp_path,
            clock,
            [script],
            job={"max_attempts": 1},
            full_results=True,
            job_timeout=5,
        )
        q.run()
        assert ops.failures == [(tmp_path / job.attempts[0]["dest"], how)]
        order = ops.commands("save_failure", "save_console", "destroy")
        assert order[:3] == ["save_failure", "save_console", "destroy"]
        result(q)

    def test_not_a_passing_one_nor_unasked(
        self, tmp_path: Path, clock: Clock
    ) -> None:
        for name in "ab":
            (tmp_path / name).mkdir()
        q, job, ops = _story(
            tmp_path / "a", clock, [_pass(["1", "2", "3"])], full_results=True
        )
        q.run()
        assert verdicts(job) == ["done"] and ops.failures == []
        q, job, ops = _story(tmp_path / "b", clock, [self.FAILING])
        q.run()
        assert verdicts(job)[0] == "done" and ops.failures == []


class TestCrash:
    """A node that rebooted under its run."""

    def test_goes_on_after_the_subtest_it_stopped_in(
        self, tmp_path: Path, clock: Clock
    ) -> None:
        q, job, ops = _story(tmp_path, clock, [CRASH, _pass(["3"])])
        q.run()
        assert verdicts(job) == ["crash", "done"]
        first, second = job.attempts
        assert first["rebooted"] == ["tt-q1"]
        assert first["rc"] is None and first["counts"] == {"PASS": 1}
        assert first["interrupted"] == "2" and second["only"] == ["3"]
        assert [a["dest"] for a in job.attempts] == [
            "jobs/sanity",
            "jobs/sanity.retry",
        ]
        # One subtest of 10 s and a mount of its own.
        assert job.est == 10 + sp.MOUNT_JOB_SECONDS
        assert job.setup == sp.MOUNT_JOB_SECONDS
        assert log(tmp_path)[3:8] == [
            "tt-q1: start sanity (est 1m00s, attempt 1)",
            "tt-q1: tt-q1 rebooted under sanity",
            "tt-q1: sanity crash in 2 after 30s; going on with the 1 "
            "subtests left",
            "tt-q1: destroyed",
            "tt-q1: creating",
        ]
        # The dump is saved before the machine that holds it goes.
        assert ops.commands("save_crash", "save_console", "destroy")[:3] == [
            "save_crash",
            "save_console",
            "destroy",
        ]
        assert q.state["vms"][0]["crash_dest"] == "jobs/sanity"
        assert on_disk(tmp_path) == job.as_dict()
        # The rest passed, and the crash is still a failure.
        assert result(q)["result"] == "fail"

    def test_the_second_crash_is_the_last(
        self, tmp_path: Path, clock: Clock
    ) -> None:
        again = {**CRASH, "results": [], "unfinished": "3"}
        q, job, ops = _story(
            tmp_path,
            clock,
            [CRASH, again, _pass(["4"])],
            tests=["1", "2", "3", "4"],
        )
        q.run()
        assert verdicts(job) == ["crash", "crash"]
        assert job.state == "failed" and job.vm is None
        assert job.only == ["3", "4"]
        assert log(tmp_path)[-2:] == [
            "tt-q1: sanity crash in 3 after 30s; failed",
            "tt-q1: destroyed",
        ]
        assert result(q)["result"] == "crash"
        assert len(ops.scripts["sanity"]) == 1

    @pytest.mark.parametrize(
        "log_name", ["console.tt-q1.log", "sanity.suite_log.tt-q1.log"]
    )
    def test_the_subtest_it_stopped_in_is_in_the_logs(
        self, tmp_path: Path, clock: Clock, log_name: str
    ) -> None:
        """The crashed guest had not written its last results, and no
        look saw where it was."""
        q, job, ops = _story(
            tmp_path,
            clock,
            [{**CRASH, "unfinished": None}, _pass(["3"])],
        )

        def save(vm: str, dest: Path, *a: Any) -> None:
            if job.attempts[-1]["n"] == 1:
                mark = "[  61.0] Lustre: DEBUG MARKER: "
                prefix = mark if log_name.startswith("console") else ""
                (dest / log_name).write_text(
                    f"{prefix}== sanity test 1: a ==== 12:00:00 (1)\n"
                    f"{prefix}== sanity test 2: b ==== 12:00:03 (4)\n"
                )

        ops.save_console = save  # type: ignore[method-assign]
        q.run()
        assert verdicts(job) == ["crash", "done"]
        assert job.attempts[0]["interrupted"] == "2"
        assert job.attempts[1]["only"] == ["3"]
        assert result(q)["result"] == "fail"

    def test_a_crash_in_no_known_subtest_is_still_a_failure(
        self, tmp_path: Path, clock: Clock
    ) -> None:
        """Between two subtests, say.  Every one has passed by the end,
        so only the run says it."""
        q, job, ops = _story(
            tmp_path,
            clock,
            [{**CRASH, "unfinished": None}, _pass(["2", "3"])],
        )
        q.run()
        assert verdicts(job) == ["crash", "done"]
        assert "interrupted" not in job.attempts[0]
        assert job.attempts[1]["only"] == ["2", "3"]
        assert result(q)["result"] == "fail"
        summary = queue_summary.summarize(tmp_path, q.state)
        assert [(f["status"], f["error"]) for f in summary["failures"]] == [
            ("crash", "in no known subtest")
        ]
        (sanity,) = suite_results.document(tmp_path)["test_sets"]
        assert sanity["status"] == "FAIL"
        assert "crash" in sanity["errors"][0]["error"]

    @pytest.mark.parametrize("how", ["crash", "hang", "lost", "died"])
    def test_a_run_that_got_to_no_subtest_ends_the_job(
        self, tmp_path: Path, clock: Clock, how: str
    ) -> None:
        q, job, ops = _story(
            tmp_path,
            clock,
            [{"verdict": how}, _pass(["1", "2", "3"])],
            job_timeout=30,
        )
        q.run()
        verdict = "timeout" if how == "hang" else how
        assert verdicts(job) == [verdict] and job.state == "failed"
        assert ops.commands("start") == ["start"]
        assert result(q)["result"] == verdict

    @pytest.mark.parametrize("how", ["crash", "died", "timeout"])
    def test_a_job_of_one_attempt_does_not_go_on(
        self, tmp_path: Path, clock: Clock, how: str
    ) -> None:
        script = {
            "crash": CRASH,
            "died": {**CRASH, "verdict": "died"},
            "timeout": HANG,
        }[how]
        q, job, ops = _story(
            tmp_path,
            clock,
            [script, _pass(["3"])],
            job={"max_attempts": 1},
            job_timeout=5,
        )
        q.run()
        assert verdicts(job) == [how]
        assert job.state == "failed"
        assert job.only == ["1", "2", "3"]
        # What ltvm bisect judges it by.
        assert job.attempts[0]["interrupted"] == "2"
        assert len(ops.scripts["sanity"]) == 1
        assert ops.commands("create", "destroy") == ["create", "destroy"]

    def test_a_server_that_crashed_under_a_run_still_going(
        self, tmp_path: Path, clock: Clock
    ) -> None:
        """The run lives on a cluster's client."""
        first = {
            "verdict": "hang",
            "results": [("1", "PASS", 3)],
            "looks": [running("1"), running("2", rebooted=["tt-q1-oss1"])],
        }
        q, job, ops = _story(tmp_path, clock, [first, _pass(["3"])])
        q.run()
        assert verdicts(job) == ["crash", "done"]
        assert job.attempts[0]["rebooted"] == ["tt-q1-oss1"]
        # Subtest 2 was the last seen, and no result says otherwise.
        assert job.attempts[1]["only"] == ["3"]
        assert "tt-q1: tt-q1-oss1 rebooted under sanity" in log(tmp_path)

    def test_a_reboot_found_as_the_run_ended_keeps_its_results(
        self, tmp_path: Path, clock: Clock
    ) -> None:
        first = {**_pass(["1", "2", "3"]), "verdict": "done-crash"}
        q, job, ops = _story(tmp_path, clock, [first])
        # Another job of the suite, for the machine or its mount.
        q.jobs().append(_job("sanity.next", ["4"], 50))
        ops.scripts["sanity.next"] = [_pass(["4"])]
        q.run()
        assert verdicts(job) == ["done"] and job.state == "done"
        assert log(tmp_path)[4:8] == [
            "tt-q1: tt-q1-oss1 rebooted under sanity",
            "tt-q1: sanity done in 30s: 3 pass, 0 fail, 0 skip; a node "
            "rebooted, so the machine is remade",
            "tt-q1: destroyed",
            "tt-q1: creating",
        ]
        assert ops.commands("save_crash", "create", "reuse") == [
            "create",
            "save_crash",
            "create",
        ]
        # Its times are not kept, and its run directory is.
        assert set(sp.TimingStore().durations("ldiskfs", "sanity")) == {"4"}
        (removed,) = [w for w, _ in ops.calls if w.startswith("remove")]
        assert "sanity.next" in removed

    def test_a_node_crashed_for_want_of_a_power_service_is_told_once(
        self, tmp_path: Path, clock: Clock
    ) -> None:
        off = {"crashed_off": ["tt-q1-mds1"]}
        script = {
            **_pass(["1", "2", "3"]),
            "looks": [running("1", **off), running("2", **off)],
        }
        q, job, ops = _story(tmp_path, clock, [script])
        q.run()
        assert job.attempts[0]["crashed_off"] == ["tt-q1-mds1"]
        assert verdicts(job) == ["done"]
        said = [line for line in log(tmp_path) if "power" in line]
        assert said == [
            "tt-q1: sanity crashed tt-q1-mds1 instead of cutting its power: "
            "no host power service in reach"
        ]


class TestHang:
    """A run still going when its job's time is up."""

    def test_goes_on_after_the_subtest_it_hung_in(
        self, tmp_path: Path, clock: Clock
    ) -> None:
        q, job, ops = _story(
            tmp_path, clock, [HANG, _pass(["3"])], job_timeout=10
        )
        q.run()
        assert verdicts(job) == ["timeout", "done"]
        first = job.attempts[0]
        # Looks two minutes apart, none past the limit, and one more
        # second to be over it.
        assert first["ended"] - first["started"] == 10 * MINUTE + 1
        assert job.attempts[1]["only"] == ["3"]
        # Every attempt keeps its console; the first its dump too.
        assert ops.commands("save_crash", "save_console") == [
            "save_crash",
            "save_console",
            "save_console",
        ]
        assert (
            "tt-q1: sanity timeout in 2 after 10m01s; going on with the 1 "
            "subtests left" in log(tmp_path)
        )
        # The hung subtest has no result, which is a failure.
        assert result(q)["result"] == "fail"

    @pytest.mark.parametrize(
        ("env", "verdict"),
        [
            (["DURATION=7200"], "done"),
            (["smoke_DURATION=7200"], "done"),
            (["DURATION=60", "smoke_DURATION=7200"], "done"),
            (["X=7200"], "timeout"),
        ],
    )
    def test_a_run_asked_to_go_on_for_a_while(
        self, tmp_path: Path, clock: Clock, env: list[str], verdict: str
    ) -> None:
        """Two hours, in a job with an estimate of a minute."""
        looks = [running("1") for _ in range(60)]
        script = {**_pass(["1", "2", "3"]), "looks": looks}
        q, job, ops = _story(tmp_path, clock, [script, _pass(["2", "3"])])
        job.env = env
        q.run()
        assert verdicts(job)[0] == verdict

    def test_the_furthest_subtest_seen_counts(
        self, tmp_path: Path, clock: Clock
    ) -> None:
        """No result came back, so what the looks saw says where it
        hung; a line of an earlier subtest, of another suite's or of
        none this job has does not move it."""
        others = "== sanityn test 4: y ==\n== sanity test 99: z =="
        hang = {
            "verdict": "hang",
            "looks": [
                running("1"),
                running("3"),
                running("2"),
                running(),
                {"state": "running", "current": others},
            ],
        }
        q, job, ops = _story(
            tmp_path,
            clock,
            [hang, _pass(["4"])],
            tests=["1", "2", "3", "4"],
            job_timeout=20,
        )
        q.run()
        assert job.attempts[1]["only"] == ["4"]

    def test_time_paused_is_not_the_jobs(
        self, tmp_path: Path, clock: Clock
    ) -> None:
        """Half an hour held by the memory watcher in a job of ten
        minutes."""

        def act(what: str) -> Callable[[], None]:
            assert q.watch is not None
            watch = q.watch
            return lambda: watch.act(Action(what, "tt-q1", "vm", "t"), clock())

        script: dict[str, Any] = {**_pass(["1", "2", "3"]), "ends_after": 60}
        q, job, ops = _story(tmp_path, clock, [script], job_timeout=10)
        script["looks"] = [
            running("1"),
            running("1", then=act("pause")),
            running("2"),
        ]
        naps = []

        def sleep(seconds: float) -> None:
            naps.append(seconds)
            clock.sleep(seconds)
            if len(naps) == 1800:
                act("resume")()

        q.sleep = sleep
        q.run()
        att = job.attempts[0]
        assert verdicts(job) == ["done"]
        assert set(naps) == {1} and len(naps) == 1800
        assert att["paused_s"] == 1800 and att["pauses"] == 1
        assert att["ended"] - att["started"] == 1800 + 7 * MINUTE

    def test_a_pause_ends_a_spell_of_silence(
        self, tmp_path: Path, clock: Clock
    ) -> None:
        """A paused guest cannot answer, so the ten minutes it may be
        silent for start over once it goes on."""
        script: dict[str, Any] = dict(_pass(["1", "2", "3"]))
        q, job, ops = _story(tmp_path, clock, [script])
        assert q.watch is not None
        watch = q.watch

        def pause() -> None:
            watch.act(Action("pause", "tt-q1", "vm", "t"), clock())

        def sleep(seconds: float) -> None:
            clock.sleep(seconds)
            if seconds == 1:
                watch.act(Action("resume", "tt-q1", "vm", "t"), clock())

        q.sleep = sleep
        script["looks"] = [
            *[SILENT] * 4,
            {**SILENT, "then": pause},
            *[SILENT] * 4,
        ]
        q.run()
        assert verdicts(job) == ["done"]


class TestNoAnswer:
    """Looks at the run that fail."""

    def test_a_spell_of_silence_is_waited_out(
        self, tmp_path: Path, clock: Clock
    ) -> None:
        """Two spells of six minutes: together past the ten a node may
        be silent for, but it answered between them."""
        spell = [SILENT] * 4
        script = {
            **_pass(["1", "2", "3"]),
            "looks": [*spell, running("1"), *spell, running("2")],
        }
        q, job, ops = _story(tmp_path, clock, [script])
        q.run()
        assert verdicts(job) == ["done"]
        att = job.attempts[0]
        assert att["ended"] - att["started"] > 2 * 6 * MINUTE
        assert ops.commands("create") == ["create"]
        assert not [line for line in log(tmp_path) if "lost" in line]

    def test_a_node_silent_for_ten_minutes_is_lost(
        self, tmp_path: Path, clock: Clock
    ) -> None:
        script = {
            "verdict": "lost",
            "results": [("1", "PASS", 3)],
            "looks": [running("2")],
        }
        q, job, ops = _story(tmp_path, clock, [script, _pass(["3"])])
        q.run()
        assert verdicts(job) == ["lost", "done"]
        first, second = job.attempts
        # Nothing was copied; subtest 2 was the last seen.
        assert "collected" not in first and first["counts"] == {}
        assert not (tmp_path / first["dest"] / "logs").exists()
        assert first["interrupted"] == "2" and second["only"] == ["3"]
        assert ops.commands("save_crash", "save_console") == [
            "save_console",
            "save_console",
        ]
        lines = log(tmp_path)
        assert "tt-q1: lost (tt-q1: no answer)" in lines
        # A look every 130 s from the first silent one, at 240 s.
        assert (
            "tt-q1: sanity lost in 2 after 14m50s; going on with the 1 "
            "subtests left" in lines
        )

    def test_what_the_wait_printed_before_it_broke_counts(
        self, tmp_path: Path, clock: Clock
    ) -> None:
        script = {"verdict": "lost", "said": "== sanity test 2: x ==\n"}
        q, job, ops = _story(tmp_path, clock, [script, _pass(["3"])])
        ops_wait = ops.wait

        def broken(vm: str, run_id: str, seconds: int) -> str | None:
            raise Unreachable("ssh died", stdout=ops_wait(vm, run_id, seconds))

        ops.wait = broken  # type: ignore[assignment]
        q.run()
        assert job.attempts[0]["interrupted"] == "2"
        assert job.attempts[1]["only"] == ["3"]

    def test_a_run_that_is_no_longer_there(
        self, tmp_path: Path, clock: Clock
    ) -> None:
        q, job, ops = _story(tmp_path, clock, [HANG, _pass(["1", "2", "3"])])
        ops_status = ops.status
        first = True

        def gone(vm: str, run_id: str) -> RunStatus | None:
            nonlocal first
            found, first = (None if first else ops_status(vm, run_id)), False
            return found

        ops.status = gone  # type: ignore[method-assign]
        q.run()
        assert verdicts(job)[0] == "vanished"
        assert job.attempts[0]["rc"] is None
        assert ops.commands("create") == ["create", "create"]


class TestEvicted:
    """The memory watcher takes the machine under the job."""

    def _evict(self, q: sq.Queue, clock: Clock) -> Callable[[], None]:
        assert q.watch is not None
        watch = q.watch
        return lambda: watch.act(Action("kill", "tt-q1", "vm", "t"), clock())

    @pytest.mark.parametrize(
        "found",
        [
            running("2"),
            SILENT,
            # Its results were about to be copied from a dead guest.
            {"state": "done", "rc": 0},
            {"state": "died", "rebooted": ["tt-q1"]},
        ],
        ids=["running", "silent", "done", "crashed"],
    )
    def test_requeued_whole_on_a_new_machine(
        self, tmp_path: Path, clock: Clock, found: dict[str, Any]
    ) -> None:
        script: dict[str, Any] = {"verdict": "hang", "evict": True}
        q, job, ops = _story(tmp_path, clock, [script, CRASH, _pass(["3"])])
        script["looks"] = [
            running("1"),
            {**found, "then": self._evict(q, clock)},
        ]
        q.run()
        # The eviction does not count as a crash.
        assert verdicts(job) == ["evicted", "crash", "done"]
        first = job.attempts[0]
        assert first["counts"] == {} and first["lost_s"] == 4 * MINUTE
        assert "collected" not in first
        # Settled at once, whatever the look found.
        assert first["ended"] - first["started"] == 4 * MINUTE
        assert job.attempts[1]["only"] == ["1", "2", "3"]
        assert job.evictions == 1 and "no_evict" not in vars(job)
        assert ops.commands("kill", "save_crash", "create")[:3] == [
            "create",
            "kill",
            "create",
        ]
        assert (
            "tt-q1: sanity evicted after 4m00s of work; requeued whole "
            "(eviction 1)" in log(tmp_path)
        )

    def test_a_timewarp_run_has_no_clock_figures(
        self, tmp_path: Path, clock: Clock
    ) -> None:
        script: dict[str, Any] = {"verdict": "hang", "evict": True}
        q, job, ops = _story(
            tmp_path, clock, [script, _pass(["1", "2", "3"])], timewarp=True
        )
        script["looks"] = [running("1", then=self._evict(q, clock))]
        q.run()
        assert verdicts(job) == ["evicted", "done"]
        assert job.attempts[0]["timewarp"] == {"incomplete": True}


class TestCopy:
    """What the copy of the run says about it, or its lack."""

    def test_a_crash_that_could_not_be_copied(
        self, tmp_path: Path, clock: Clock
    ) -> None:
        """Whatever came is kept: it is all there is of the crash."""
        first = {**CRASH, "collect_fails": True, "partial": True}
        q, job, ops = _story(tmp_path, clock, [first, _pass(["3"])])
        q.run()
        assert verdicts(job) == ["crash", "done"]
        att = job.attempts[0]
        assert att["collected"] is False and att["counts"] == {"PASS": 1}
        assert (tmp_path / att["dest"] / "logs" / "results.yml").is_file()
        assert "tt-q1: could not collect sanity.RUN" in log(tmp_path)

    def test_a_pass_that_could_not_be_copied(
        self, tmp_path: Path, clock: Clock
    ) -> None:
        """Half a copy is not the run's result, so it goes, and the job
        has none: its subtests ran, so they do not run again."""
        first = {
            **_pass(["1"]),
            "collect_fails": True,
            "partial": True,
        }
        q, job, ops = _story(tmp_path, clock, [first, _pass(["1", "2", "3"])])
        q.run()
        assert verdicts(job) == ["collection-failed"]
        assert job.state == "failed" and len(ops.scripts["sanity"]) == 1
        att = job.attempts[0]
        assert att["counts"] == {} and att["collected"] is False
        # Only what was saved for diagnosis since.
        assert not (tmp_path / att["dest"]).exists()

    @pytest.mark.parametrize(
        "ran, tests, ended",
        [
            (["1", "2", "3"], True, [("done", None)]),
            (["1"], True, [("died", None), ("done", ["2", "3"])]),
            # A suite run whole: its own row has no status, and nobody
            # knows what is left of it.
            (["1"], False, [("died", None)]),
        ],
    )
    def test_auster_killed(
        self,
        tmp_path: Path,
        clock: Clock,
        ran: list[str],
        tests: bool,
        ended: list[tuple[str, list[str] | None]],
    ) -> None:
        """rc 137: all of its subtests may have had their results."""
        q, job, ops = _story(
            tmp_path,
            clock,
            [{**_pass(ran), "rc": 137}, _pass(["1", "2", "3"])],
            job={} if tests else {"tests": None, "only": None},
        )
        q.run()
        assert [(a["verdict"], a["only"]) for a in job.attempts][1:] == ended[
            1:
        ]
        assert verdicts(job) == [verdict for verdict, _ in ended]
        assert job.attempts[0]["rc"] == 137

    @pytest.mark.parametrize("timewarp", [False, True])
    def test_a_run_that_did_not_start(
        self, tmp_path: Path, clock: Clock, timewarp: bool
    ) -> None:
        """Nothing to copy.  A start whose answer was lost may have
        begun the suite, so it is not tried again."""
        q, job, ops = _story(
            tmp_path, clock, [_pass(["1", "2", "3"])], timewarp=timewarp
        )
        tries = []

        def refused(*a: Any, **kw: Any) -> None:
            tries.append(a)
            raise RuntimeError("no such suite")

        ops.start = refused  # type: ignore[method-assign]
        q.run()
        assert verdicts(job) == ["launch-failed"] and len(tries) == 1
        assert job.state == "failed"
        first = job.attempts[0]
        assert "collected" not in first or first["collected"] is False
        assert "collection_error" not in first
        assert "tt-q1: sanity did not start: no such suite" in log(tmp_path)
        assert ops.commands("create", "save_console") == [
            "create",
            "save_console",
        ]

    def test_targets_that_could_not_be_reformatted(
        self, tmp_path: Path, clock: Clock
    ) -> None:
        first = {**_pass(["1", "2", "3"]), "files": {"reformat-error": ""}}
        q, job, ops = _story(tmp_path, clock, [first, _pass(["3"])])
        q.run()
        assert verdicts(job)[0] == "cleanup-failed"
        assert log(tmp_path)[4:6] == [
            "tt-q1: sanity could not reformat the filled targets",
            "tt-q1: sanity cleanup-failed after 30s; failed",
        ]
        assert ops.commands("save_crash", "save_console") == ["save_console"]

    def test_another_order_than_planned_is_told(
        self, tmp_path: Path, clock: Clock
    ) -> None:
        planned = {"seed": 7, "suite": "sanity", "planned": ["3", "1", "2"]}
        script = {
            **_pass(["1", "2", "3"]),
            "files": {"random-order.json": json.dumps(planned)},
        }
        q, job, ops = _story(tmp_path, clock, [script])
        q.run()
        assert log(tmp_path)[-2].startswith(
            "tt-q1: sanity random order: seed 7, NOT applied"
        )

    @pytest.mark.parametrize(
        "zfs, spec, tag",
        [
            # The run says what it was on.
            (False, {}, "wbcfs"),
            (False, {"zfs": 1}, "ldiskfs@single:zfs=1"),
            (True, {}, "zfs"),
            (True, {"zfs": -1}, "ldiskfs@single:zfs=-1"),
        ],
    )
    def test_the_backend_its_times_are_kept_under(
        self,
        tmp_path: Path,
        clock: Clock,
        monkeypatch: pytest.MonkeyPatch,
        zfs: bool,
        spec: dict[str, Any],
        tag: str,
    ) -> None:
        script = {**_pass(["1", "2", "3"]), "files": {"fstype": "wbcfs\n"}}
        q, job, ops = _story(tmp_path, clock, [script], zfs=zfs)
        single = ops.spec("single")
        monkeypatch.setattr(ops, "spec", lambda shape: {**single, **spec})
        q.run()
        store = sp.TimingStore()
        assert store.durations(tag, "sanity") == {"1": [3], "2": [3], "3": [3]}


class Killed(BaseException):
    """The runner's process dies here."""


def _reopen(q: sq.Queue, clock: Clock) -> sq.Queue:
    """`--resume`: a new runner, with the state on disk and the guests
    as they are."""
    state = read_state(q.qdir / queue_base.STATE)
    q.ops.cfg = state["config"]
    new = sq.Queue(q.qdir, state, q.ops)
    new.disk = queue_watch.DiskWatch(new, 0)
    new.sleep = clock.sleep
    queue_command.prepare_resume(new)
    return new


def die_once_saved(q: sq.Queue, when: Callable[[Job], bool]) -> None:
    """The state the runner wrote last is the first that *when*
    holds for."""
    save, dead = q.save, False

    def dying(force: bool = False) -> bool:
        nonlocal dead
        if dead:
            raise Killed
        ok = save(force)
        if when(q.jobs()[0]):
            dead = True
            raise Killed
        return ok

    q.save = dying  # type: ignore[method-assign]


def die_in(ops: Guest, what: str) -> None:
    """... or it dies in the call *what*, before that does anything."""
    real = getattr(ops, what)

    def dying(*a: Any, **kw: Any) -> None:
        setattr(ops, what, real)
        raise Killed

    setattr(ops, what, dying)


class TestResume:
    """--resume after the runner died, wherever it was."""

    @pytest.mark.parametrize(
        "point, left, starts, machines",
        [
            # Nothing of the run exists yet: the job starts over.
            ("assigned", "assigned", 1, 1),
            ("running", "running", 1, 2),
            ("start", "running", 1, 2),
            # The run is in the guest: the new runner follows it.
            ("wait", "running", 1, 1),
            ("status", "running", 1, 1),
            ("collect", "running", 1, 1),
            ("record", "running", 1, 1),
            ("judged", "running", 1, 1),
            # Only the machine is left to destroy.
            ("settled", "done", 1, 1),
            ("remove_run", "done", 1, 1),
            ("destroy", "done", 1, 1),
        ],
    )
    def test_a_passing_job_passes_once(
        self,
        tmp_path: Path,
        clock: Clock,
        point: str,
        left: str,
        starts: int,
        machines: int,
    ) -> None:
        q, job, ops = _story(tmp_path, clock, [_pass(["1", "2", "3"])])
        saved: dict[str, Callable[[Job], bool]] = {
            "assigned": lambda j: j.state == "assigned",
            "running": lambda j: j.state == "running",
            "judged": lambda j: bool(j.attempts and verdicts(j)[-1]),
            "settled": lambda j: j.state == "done",
        }
        if point in saved:
            die_once_saved(q, saved[point])
        else:
            die_in(ops, point)
        with pytest.raises(Killed):
            _work(q)
        assert on_disk(tmp_path)["state"] == left

        new = _reopen(q, clock)
        new.run()
        job = new.jobs()[0]
        assert job.state == "done" and job.vm is None
        assert verdicts(job) == ["done"]
        assert job.attempts[0]["counts"] == {"PASS": 3}
        assert ops.commands("start") == ["start"] * starts
        assert ops.commands("create") == ["create"] * machines
        assert ops.vms == set()
        assert on_disk(tmp_path) == job.as_dict()
        assert result(new)["result"] == "pass"

    @pytest.mark.parametrize("cap", [None, 1])
    def test_an_attempt_judged_but_not_settled(
        self, tmp_path: Path, clock: Clock, cap: int | None
    ) -> None:
        """The runner died between writing the verdict and deciding on
        the job.  The machine is still there, so a job that may go on is
        judged again; one of a single attempt keeps that one's
        verdict."""
        q, job, ops = _story(
            tmp_path,
            clock,
            [CRASH, _pass(["3"])],
            job={"max_attempts": cap} if cap else {},
        )
        die_once_saved(q, lambda j: bool(verdicts(j)[-1:] == ["crash"]))
        with pytest.raises(Killed):
            _work(q)
        assert on_disk(tmp_path)["state"] == "running"
        new = _reopen(q, clock)
        new.run()
        job = new.jobs()[0]
        if cap:
            assert verdicts(job) == ["crash"] and job.state == "failed"
            assert "sanity: its attempt ended crash" in log(tmp_path)
            assert ops.commands("start") == ["start"]
        else:
            assert verdicts(job) == ["crash", "done"]
            assert job.attempts[1]["only"] == ["3"]
            assert job.state == "done"

    def test_an_attempt_judged_and_its_guest_gone_since(
        self, tmp_path: Path, clock: Clock
    ) -> None:
        q, job, ops = _story(tmp_path, clock, [CRASH, _pass(["1", "2", "3"])])
        die_once_saved(q, lambda j: bool(verdicts(j)[-1:] == ["crash"]))
        with pytest.raises(Killed):
            _work(q)
        ops.vms.clear()
        new = _reopen(q, clock)
        new.run()
        job = new.jobs()[0]
        assert verdicts(job) == ["crash"] and job.state == "failed"
        assert ops.commands("start") == ["start"]
        assert "sanity: its attempt ended crash" in log(tmp_path)

    def test_the_run_ended_and_the_guest_is_gone_since(
        self, tmp_path: Path, clock: Clock
    ) -> None:
        """--resume saw that the run failed, then lost the guest: a
        retry that passes would hide the failure."""
        failed = {"verdict": "done", "rc": 1, "results": [("1", "FAIL", 1)]}
        q, job, ops = _story(tmp_path, clock, [failed, _pass(["1", "2", "3"])])
        die_in(ops, "wait")
        with pytest.raises(Killed):
            _work(q)
        new = _reopen(q, clock)
        assert new.jobs()[0].attempts[0]["seen_done"] == {"rc": 1}
        ops.unreachable.add("tt-q1")
        new.run()
        job = new.jobs()[0]
        assert verdicts(job) == ["collection-failed"]
        assert job.attempts[0]["rc"] == 1 and job.state == "failed"
        assert (
            "tt-q1: sanity collection-failed after 0s; failed (rc=1, results "
            "not collected)" in log(tmp_path)
        )

    def test_ctrl_c_leaves_the_run_for_the_next_runner(
        self, tmp_path: Path, clock: Clock
    ) -> None:
        """What a worker still does after the stop never reaches the
        state the runner saved."""
        script: dict[str, Any] = dict(_pass(["1", "2", "3"]))
        q, job, ops = _story(tmp_path, clock, [script])
        script["looks"] = [running("1"), running("2", then=q.stop)]
        _work(q)
        assert job.state == "done"
        saved = on_disk(tmp_path)
        assert saved["state"] == "running" and saved["vm"] == "tt-q1"
        assert [a["verdict"] for a in saved["attempts"]] == [None]
        # The machine is the next runner's.
        assert ops.vms == {"tt-q1"}
        new = _reopen(q, clock)
        new.run()
        assert verdicts(new.jobs()[0]) == ["done"]
        assert ops.commands("create", "start") == ["create", "start"]


class Stops(list[bool]):
    """What the guest answers to each request to stop its clock; yes,
    once these are used up."""

    asked = 0

    def ask(self, vm: str, run_id: str) -> bool:
        self.asked += 1
        return self.pop(0) if self else True


@pytest.fixture
def stops(monkeypatch: pytest.MonkeyPatch) -> Stops:
    answers = Stops()
    monkeypatch.setattr(suite_run, "stop_clock", answers.ask)
    return answers


class TestClockStop:
    """A --timewarp run, whose end counts only once the guest says its
    clock is back to ordinary time.  A runner that stops, or takes the
    run over, asks for that first (clock_stop_requested)."""

    def _adopted(
        self,
        tmp_path: Path,
        clock: Clock,
        script: dict[str, Any],
        *rest: dict[str, Any],
        **cfg: Any,
    ) -> tuple[sq.Queue, Job, Guest]:
        """A resumed queue about to follow the run of *script*."""
        q, job, ops = _story(
            tmp_path, clock, [script, *rest], timewarp=True, **cfg
        )
        assert q.machines.bring_up("tt-q1", 1)
        q.scheduler.reserve_job("tt-q1", job)
        assert q.attempts.launch("tt-q1", job) is None
        looks = script.pop("looks", None)
        new = _reopen(q, clock)
        job = new.jobs()[0]
        assert job.attempts[0]["clock_stop_requested"] is True
        if looks:
            script["looks"] = looks
        return new, job, ops

    def test_asked_until_the_guest_answers(
        self, tmp_path: Path, clock: Clock, stops: Stops
    ) -> None:
        """No answer to the request, but the run is there: ask again,
        ten seconds apart.  Then one whose answer was lost and which the
        next look shows."""
        stops += [False, False, False]
        script = {
            **_pass(["1", "2", "3"]),
            "looks": [
                running("1"),
                SILENT,
                running("1", clock_stopped=True),
            ],
        }
        q, job, ops = self._adopted(tmp_path, clock, script)
        assert q.attempts.follow("tt-q1", job).verdict == "done"
        att = job.attempts[0]
        assert att["ended"] - att["started"] == 2 * queue_base.RETRY_PAUSE + 30
        assert stops == [] and "cleanup_unconfirmed" not in att

    @pytest.mark.parametrize(
        "looks, verdict, rebooted",
        [
            ([{"state": "died"}], "cleanup-failed", None),
            ([{"state": "died", "rebooted": ["tt-q1"]}], "crash", ["tt-q1"]),
        ],
    )
    def test_the_run_ended_without_an_answer(
        self,
        tmp_path: Path,
        clock: Clock,
        stops: Stops,
        looks: list[dict[str, Any]],
        verdict: str,
        rebooted: list[str] | None,
    ) -> None:
        stops += [False]
        script = {
            "verdict": "died",
            "results": [("1", "PASS", 3)],
            "looks": looks,
        }
        q, job, ops = self._adopted(tmp_path, clock, script)
        outcome = q.attempts.follow("tt-q1", job)
        att = job.attempts[0]
        assert (outcome.verdict, outcome.rebuild) == (verdict, True)
        assert att["cleanup_unconfirmed"] is True
        assert att.get("rebooted") == rebooted
        assert job.state == "pending" and job.only == ["2", "3"]

    def test_never_answered_while_the_run_goes_on(
        self, tmp_path: Path, clock: Clock, stops: Stops
    ) -> None:
        stops += [False] * 100
        script = {**HANG, "looks": [running("1")]}
        q, job, ops = self._adopted(
            tmp_path, clock, script, _pass(["3"]), job_timeout=1
        )
        assert q.attempts.follow("tt-q1", job).verdict == "verification-failed"
        att = job.attempts[0]
        assert att["cleanup_unconfirmed"] is True
        assert att["ended"] - att["started"] == MINUTE + queue_base.RETRY_PAUSE
        assert att["collection_error"] == "terminal verification failed"
        assert "dest" not in att

    def test_out_of_time_on_the_first_request(
        self, tmp_path: Path, clock: Clock, stops: Stops
    ) -> None:
        """An adopted run already past its limit gets one request, one
        look and then the timeout, which asks once more."""
        stops += [False, False]
        q, job, ops = self._adopted(
            tmp_path, clock, dict(HANG), _pass(["3"]), job_timeout=1
        )
        clock.sleep(2 * MINUTE)
        assert q.attempts.follow("tt-q1", job).verdict == "timeout"
        assert stops == []
        assert job.attempts[0]["cleanup_unconfirmed"] is True
        # No look after an answered request saw subtest 2 start.
        assert job.only == ["2", "3"]

    @pytest.mark.parametrize(
        "limit, verdict, minutes",
        [(5, "verification-failed", 5), (60, "lost", 10)],
    )
    def test_a_guest_that_answers_nothing(
        self,
        tmp_path: Path,
        clock: Clock,
        stops: Stops,
        limit: int,
        verdict: str,
        minutes: int,
    ) -> None:
        stops += [False] * 1000
        q, job, ops = self._adopted(
            tmp_path, clock, dict(HANG), job_timeout=limit
        )
        ops.unreachable.add("tt-q1")
        assert q.attempts.follow("tt-q1", job).verdict == verdict
        att = job.attempts[0]
        assert att["ended"] - att["started"] == minutes * MINUTE + 10
        said = any("no clock stop acknowledgement" in x for x in log(tmp_path))
        assert said == (verdict == "lost")

    def test_answered_to_the_next_runner(
        self, tmp_path: Path, clock: Clock, stops: Stops
    ) -> None:
        """The runner gave up on the clock, wrote that down and died;
        the next one gets its answer."""
        stops += [False] * 7
        script = {**_pass(["1", "2", "3"]), "looks": [SILENT] * 7}
        q, job, ops = self._adopted(tmp_path, clock, script, job_timeout=1)
        die_once_saved(
            q, lambda j: bool(j.attempts[0].get("cleanup_unconfirmed"))
        )
        with pytest.raises(Killed):
            q.attempts.follow("tt-q1", job)
        saved = on_disk(tmp_path)["attempts"][0]
        assert saved["cleanup_unconfirmed"] is True and stops == []
        new = _reopen(q, clock)
        new.run()
        att = new.jobs()[0].attempts[0]
        assert att["verdict"] == "done"
        assert "cleanup_unconfirmed" not in att

    def test_a_run_the_stop_kept_from_starting(
        self, tmp_path: Path, clock: Clock, stops: Stops
    ) -> None:
        """The request beat the launch, so there is no run: the attempt
        never was, and the machine is remade."""
        q, job, ops = self._adopted(
            tmp_path, clock, dict(HANG), _pass(["1", "2", "3"])
        )
        ops.runs.clear()
        outcome = q.attempts.follow("tt-q1", job)
        assert (outcome.verdict, outcome.rebuild) == ("unstarted", True)
        assert job.attempts == [] and job.state == "pending"
        assert on_disk(tmp_path) == job.as_dict()
        q.machines.tear_down("tt-q1")
        q.run()
        assert verdicts(job) == ["done"]

    def test_a_restore_takes_the_run_back(
        self, tmp_path: Path, clock: Clock, stops: Stops
    ) -> None:
        """The guest ended, then a memory restore brought back a moment
        of the run before its end: what was seen since is void, and the
        clock has to be stopped again."""
        end = {"state": "done", "rc": 0, "clock_stopped": True}
        script = {
            "verdict": "hang",
            "window": 10,
            "looks": [
                {**end, "current": "== sanity test 3: x =="},
                # Under the lock, before the copy.
                running("1"),
                running("2", clock_stopped=True),
                {**end, "current": "== sanity test 3: x =="},
                {**end, "clock_stopped": False},
                {"state": "died", "clock_stopped": True},
            ],
        }
        q, job, ops = _story(
            tmp_path, clock, [script, _pass(["2", "3"])], timewarp=True
        )
        q.run()
        (first,) = job.attempts
        assert first["verdict"] == "died"
        assert first["clock_stop_requested"] is True
        # Once per restore.
        assert stops.asked == 2
        # The last timeline showed no subtest, so where it was is not
        # known.
        assert "interrupted" not in first and job.state == "failed"

    @pytest.mark.parametrize("stopped", [False, True])
    def test_the_look_before_the_copy_finds_it_dead(
        self, tmp_path: Path, clock: Clock, stops: Stops, stopped: bool
    ) -> None:
        end = {"state": "done", "rc": 0, "clock_stopped": True}
        script = {
            "verdict": "died",
            "looks": [end, {"state": "died", "clock_stopped": stopped}],
        }
        q, job, ops = _story(
            tmp_path, clock, [script, _pass(["1", "2", "3"])], timewarp=True
        )
        q.run()
        first = job.attempts[0]
        assert first["verdict"] == "died" and first["rc"] is None
        assert first.get("cleanup_unconfirmed") == (None if stopped else True)

    def test_the_guest_is_silent_after_a_restore_during_the_copy(
        self,
        tmp_path: Path,
        clock: Clock,
        stops: Stops,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Nothing is known of the run then, so it is followed again."""
        end = {"state": "done", "rc": 0, "clock_stopped": True}
        script = {**_pass(["1", "2", "3"]), "looks": [end, end, SILENT]}
        q, job, ops = _story(tmp_path, clock, [script], timewarp=True)
        copy, tries = ops.collect, []

        def changing(*a: Any, **kw: Any) -> bool:
            tries.append(kw)
            if len(tries) == 1:
                raise suite_run.TerminalChanged("sanity")
            return copy(*a, **kw)

        monkeypatch.setattr(ops, "collect", changing)
        q.run()
        assert verdicts(job) == ["done"] and len(tries) == 2
        assert ops.commands("create") == ["create"]

    def test_a_run_followed_again_can_be_evicted(
        self,
        tmp_path: Path,
        clock: Clock,
        stops: Stops,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """The watcher leaves an attempt alone while it is copied, and
        not once it goes on."""
        end = {"state": "done", "rc": 0, "clock_stopped": True}
        script: dict[str, Any] = {"verdict": "hang", "evict": True}
        q, job, ops = _story(
            tmp_path, clock, [script, _pass(["1", "2", "3"])], timewarp=True
        )
        assert q.watch is not None
        watch = q.watch

        def evict() -> None:
            watch.act(Action("kill", "tt-q1", "vm", "t"), clock())

        script["looks"] = [
            end,
            end,
            running("1", clock_stopped=True),
            running("1", clock_stopped=True, then=evict),
        ]
        copy = ops.collect

        def changing(*a: Any, **kw: Any) -> bool:
            if script["looks"]:
                evict()  # refused
                raise suite_run.TerminalChanged("sanity")
            return copy(*a, **kw)

        monkeypatch.setattr(ops, "collect", changing)
        q.run()
        assert verdicts(job) == ["evicted", "done"]
        assert ops.commands("kill") == ["kill"]

    def test_evicted_as_its_end_is_confirmed(
        self, tmp_path: Path, clock: Clock, stops: Stops
    ) -> None:
        """Killed between the look that saw the end and the copy: the
        results are gone with the machine, whatever the look said."""
        end = {"state": "done", "rc": 0, "clock_stopped": True}
        script: dict[str, Any] = {"verdict": "hang", "evict": True}
        q, job, ops = _story(
            tmp_path, clock, [script, _pass(["1", "2", "3"])], timewarp=True
        )
        assert q.watch is not None
        watch = q.watch

        def evict() -> None:
            watch.act(Action("kill", "tt-q1", "vm", "t"), clock())

        script["looks"] = [end, {**end, "then": evict}]
        q.run()
        assert verdicts(job) == ["evicted", "done"]
        assert "dest" not in job.attempts[0]

    @pytest.mark.parametrize("stopped", [False, True])
    @pytest.mark.parametrize("rebooted", [[], ["tt-q1"]])
    def test_a_restore_during_the_copy(
        self,
        tmp_path: Path,
        clock: Clock,
        stops: Stops,
        monkeypatch: pytest.MonkeyPatch,
        stopped: bool,
        rebooted: list[str],
    ) -> None:
        """... and the run it brought back died."""
        end = {"state": "done", "rc": 0, "clock_stopped": True}
        dead = {
            "state": "died",
            "rebooted": rebooted,
            "clock_stopped": stopped,
        }
        script = {"verdict": "died", "looks": [end, end, dead]}
        q, job, ops = _story(
            tmp_path, clock, [script, _pass(["1", "2", "3"])], timewarp=True
        )
        copy = ops.collect
        tries = []

        def changing(*a: Any, **kw: Any) -> bool:
            tries.append(kw)
            if len(tries) == 1:
                raise suite_run.TerminalChanged("sanity")
            return copy(*a, **kw)

        monkeypatch.setattr(ops, "collect", changing)
        q.run()
        first = job.attempts[0]
        assert first["verdict"] == ("crash" if rebooted else "died")
        assert first.get("cleanup_unconfirmed") == (None if stopped else True)
        # The first copy had to match the end that was seen; the second
        # is of a run that has none.
        assert tries[0]["terminal"].rc == 0 and "terminal" not in tries[1]

    @pytest.mark.parametrize("where", ["look", "ordinary time", "copy"])
    def test_an_end_that_cannot_be_confirmed(
        self,
        tmp_path: Path,
        clock: Clock,
        stops: Stops,
        monkeypatch: pytest.MonkeyPatch,
        where: str,
    ) -> None:
        """An end seen and taken back over and over: a minute after the
        first, the queue gives up on it."""
        end = {"state": "done", "rc": 0, "clock_stopped": True}
        back = running("2", clock_stopped=True)
        flips = {
            "look": [end, back],
            "ordinary time": [end, {**end, "clock_stopped": False}],
            "copy": [end, end, back],
        }[where]
        script = {"verdict": "hang", "looks": flips * 20, "window": 20}
        q, job, ops = _story(
            tmp_path,
            clock,
            [script, _pass(["1", "2", "3"])],
            timewarp=True,
            job_timeout=60,
        )

        def changing(*a: Any, **kw: Any) -> bool:
            raise suite_run.TerminalChanged("sanity")

        monkeypatch.setattr(ops, "collect", changing)
        assert q.machines.bring_up("tt-q1", 1)
        assert q.attempts.launch("tt-q1", job) is None
        assert q.attempts.follow("tt-q1", job).verdict == "verification-failed"
        att = job.attempts[0]
        # First seen at 20 s.
        assert 80 < att["ended"] - att["started"] <= 100
        assert att["cleanup_unconfirmed"] is True
        # Nor is what it ran.
        assert "interrupted" not in att and job.state == "failed"

    def test_the_guest_is_deployed_to_as_the_run_ends(
        self, tmp_path: Path, clock: Clock, stops: Stops
    ) -> None:
        """Somebody holds the machine's lock for a while: the copy
        waits for it."""
        q, job, ops = _story(
            tmp_path, clock, [_pass(["1", "2", "3"])], timewarp=True
        )
        held = [True, True, False]
        real = vm_claim.deploy_lock

        def lock(vm: str, **kw: Any) -> Any:
            if held.pop(0):
                raise vm_claim.DeployInProgress("held")
            assert kw == {"required": True}
            return real(vm, **kw)

        with pytest.MonkeyPatch.context() as m:
            m.setattr(vm_claim, "deploy_lock", lock)
            q.run()
        assert verdicts(job) == ["done"]
        att = job.attempts[0]
        assert (
            att["ended"] - att["started"] == 3 * 30 + 2 * queue_base.RETRY_PAUSE
        )

    @pytest.mark.parametrize(
        "found, rebooted, confirmed",
        [
            ({"state": "running"}, None, False),
            ({"state": "running", "clock_stopped": True}, None, True),
            ({"state": "died", "rebooted": ["tt-q1"]}, ["tt-q1"], False),
            (SILENT, None, False),
        ],
    )
    def test_the_clock_is_stopped_before_a_hung_run_is_copied(
        self,
        tmp_path: Path,
        clock: Clock,
        stops: Stops,
        found: dict[str, Any],
        rebooted: list[str] | None,
        confirmed: bool,
    ) -> None:
        stops += [False]
        going = running("2", clock_stopped=True)
        script = {**HANG, "looks": [going] * 5 + [found]}
        q, job, ops = _story(
            tmp_path,
            clock,
            [script, _pass(["3"])],
            timewarp=True,
            job_timeout=8,
        )
        q.run()
        first = job.attempts[0]
        assert first["verdict"] == "timeout" and stops == []
        assert first["clock_stop_requested"] is True
        assert first.get("rebooted") == rebooted
        assert first.get("cleanup_unconfirmed") == (None if confirmed else True)
        assert first["counts"] == {"PASS": 1}
        assert job.attempts[1]["only"] == ["3"]

    def test_a_stop_that_could_not_be_written_down(
        self,
        tmp_path: Path,
        clock: Clock,
        stops: Stops,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        q, job, ops = _story(
            tmp_path,
            clock,
            [HANG, _pass(["3"])],
            timewarp=True,
            job_timeout=5,
        )
        replace, full = os.replace, []

        def writing(src: Any, dst: Any) -> None:
            att = job.attempts[-1] if job.attempts else {}
            if att.get("clock_stop_requested") and not full:
                full.append(dst)
                raise OSError(errno.ENOSPC, "No space left on device")
            replace(src, dst)

        monkeypatch.setattr(os, "replace", writing)
        q.run()
        assert len(full) == 1 and verdicts(job) == ["timeout", "done"]
        assert (
            "tt-q1: clock stop intent for sanity.RUN-timewarp was not saved"
            in log(tmp_path)
        )
        assert on_disk(tmp_path) == job.as_dict()
