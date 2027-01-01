"""Which subtest a run stopped in (run_end), for the suite queue and for
`ltvm bisect`, each from the same few lines of the framework's."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from ltvm_pkg import bisect as bi
from ltvm_pkg import log_cuts, queue_base, queue_summary, run_end
from ltvm_pkg.bisect_search import FAIL, INFRA
from ltvm_pkg.queue_job import Job
from tests.test_suite_plan import results_yml
from tests.test_suite_queue import FakeOps, _queue

EPOCH = 1798000000
# A run's own line in a kernel log is written with its id, which the
# queue makes up.
OURS, OTHERS = "<this run>", "ltvm: suite run another.20270101-120000"
CONSOLE, OTHER_NODE = "console.ltvmb1.log", "console.ltvmb1-oss1.log"
DUMP, SUITE_LOG = "crash-dmesg.txt", "logs/sanity.suite_log.ltvmb1.log"
CLEANUP = ["== sanity test complete, duration 9 sec ==== 12:00:08 (1798000008)"]
CLEANUP += ["=== sanity: start cleanup 12:00:09 (1798000009) ==="]


def begins(name: str, at: int, suite: str = "sanity", again: str = "") -> str:
    """The framework's line as a subtest starts."""
    return f"== {suite} test {name}: x{again} ==== 12:00:00 ({EPOCH + at})"


def text(name: str, lines: list[str], run_id: str) -> str:
    if name == SUITE_LOG:
        return "".join(f"{line}\n" for line in lines)
    return "".join(
        f"[  1.0] ltvm: suite run {run_id}\n"
        if line == OURS
        else f"[  1.0] {line}\n"
        if line == OTHERS
        else f"[  1.0] Lustre: DEBUG MARKER: {line.strip()}\n"
        for line in lines
    )


class Ops(FakeOps):
    """The run leaves *files* (each a list of lines) in its results, the
    nodes' own once its end is known."""

    def __init__(self, files: dict[str, list[str]], **script: Any) -> None:
        super().__init__({"a1": [script]})
        self.files = files

    def leave(self, dest: Path, run_id: str) -> None:
        for name, lines in self.files.items():
            (dest / name).parent.mkdir(parents=True, exist_ok=True)
            (dest / name).write_text(text(name, lines, run_id))

    def collect(self, vm: str, run_id: str, dest: Path, **kw: Any) -> bool:
        ok = super().collect(vm, run_id, dest, **kw)
        stray = self.runs[run_id][1].get("stray")
        if stray:
            (dest / "logs" / "other").mkdir()
            (dest / "logs" / "other" / "results.yml").write_text(
                results_yml(*stray, "now")
            )
        self.leave(dest, run_id)
        return ok


def crash(
    tmp: Path, job: dict[str, Any], files: dict[str, list[str]], **script: Any
) -> Job:
    """A job whose run crashed, through the queue."""
    entry = Job.from_dict(
        {
            "id": "a1",
            "tag": "sanity",
            "kind": "single",
            "suite": "sanity",
            "env": [],
            "est": 60,
            "state": "pending",
            "attempts": [],
            "only": job["tests"],
            **job,
        }
    )
    script = {"verdict": "crash", "results": [("setup", "PASS", 1)], **script}
    _queue(
        tmp, [entry], Ops(files, **script), max_vms=1, job_timeout=0.0001
    ).run()
    return entry


def bisect(
    tmp: Path,
    only: list[str],
    files: dict[str, list[str]],
    judge: str | None = None,
    iterations: int = 1,
    env: tuple[str, ...] = (),
    **script: Any,
) -> dict[str, Any]:
    """That of a bisect's job, and judged again as an earlier ltvm on the
    job's host would have left it."""
    more = [f"ONLY_REPEAT={iterations}"] if iterations > 1 else []
    ours = {"max_attempts": 1, "bisect": {"commit": "c0"}}
    crash(tmp, {"tests": only, "env": [*env, *more], **ours}, files, **script)
    decisive = [judge] if judge else only
    (now,) = bi.judge_queue(tmp, decisive, iterations=iterations)
    path = tmp / queue_base.STATE
    state = json.loads(path.read_text())
    state["jobs"][0]["attempts"][0].pop("interrupted", None)
    path.write_text(json.dumps(state))
    (older,) = bi.judge_queue(tmp, decisive, iterations=iterations)
    if "current" not in script:
        assert older == now
    return now


SETUP = ("setup", "PASS", 1)
BISECT: dict[str, tuple[dict[str, Any], str, str]] = {
    # An exact name is also a group.
    "a member of a group whose own name passed": (
        {
            "only": ["185"],
            "files": {CONSOLE: [begins("185", 1), begins("185a", 2)]},
            "results": [SETUP, ("185", "PASS", 1)],
        },
        FAIL,
        "185a",
    ),
    # The script's order, not ONLY's.
    "the later of two named the other way round": (
        {
            "only": ["64e", "64d"],
            "judge": "64e",
            "files": {CONSOLE: [begins("64d", 1), begins("64e", 2)]},
            "results": [SETUP, ("64d", "PASS", 1)],
        },
        FAIL,
        "64e",
    ),
    "and its PASS did not reach the disk": (
        {
            "only": ["64e", "64d"],
            "judge": "64d",
            "files": {CONSOLE: [begins("64d", 1), begins("64e", 2)]},
        },
        INFRA,
        "",
    ),
    "and only its name did": (
        {
            "only": ["64e", "64d"],
            "judge": "64d",
            "files": {CONSOLE: [begins("64d", 1), begins("64e", 2)]},
            "unfinished": "64d",
        },
        INFRA,
        "",
    ),
    "the console ends before the kernel log": (
        {
            "only": ["51f", "857"],
            "judge": "857",
            "files": {
                CONSOLE: [begins("51f", 1)],
                DUMP: [begins("51f", 1), begins("857", 2)],
            },
            "results": [SETUP, ("51f", "PASS", 1)],
        },
        FAIL,
        "857",
    ),
    "the console has the suite's setup alone": (
        {
            "only": ["857"],
            "files": {
                CONSOLE: [f"=== sanity: start setup 12:00:00 ({EPOCH}) ==="],
                DUMP: [begins("857", 2)],
            },
        },
        FAIL,
        "857",
    ),
    "another suite's line": (
        {"only": ["857"], "files": {DUMP: [begins("857", 1, "sanityn")]}},
        INFRA,
        "",
    ),
    "another suite's PASS": (
        {
            "only": ["857"],
            "files": {SUITE_LOG: [begins("857", 1)]},
            "stray": ("sanityn", [("857", "PASS", 1)]),
        },
        FAIL,
        "857",
    ),
    "an earlier run on the VM": (
        {
            "only": ["1", "2", "3"],
            "judge": "3",
            "files": {DUMP: [OTHERS, begins("3", 1), OURS, begins("1", 5)]},
        },
        INFRA,
        "",
    ),
    "an earlier run and none of this one": (
        {"only": ["3"], "files": {DUMP: [OTHERS, begins("3", 1)]}},
        INFRA,
        "",
    ),
    "a round that ONLY_MINUTES let begin": (
        {
            "only": ["1"],
            "env": ("ONLY_MINUTES=30",),
            "iterations": 3,
            "files": {
                CONSOLE: [
                    begins("1", 1),
                    begins("1", 2, again=" (repeat 2/3 iter, 0/30 min)"),
                ]
            },
            "results": [SETUP, ("1", "PASS", 1)],
        },
        FAIL,
        "1",
    ),
    "cleanup": (
        {"only": ["27a"], "files": {SUITE_LOG: [begins("27a", 1), *CLEANUP]}},
        INFRA,
        "",
    ),
    "a subtest the run left out": (
        {
            "only": ["27a"],
            "files": {SUITE_LOG: ["SKIP: sanity test_27a excluded"]},
        },
        INFRA,
        "",
    ),
    "a result that is in the suite's log alone": (
        {
            "only": ["27a"],
            "files": {SUITE_LOG: [begins("27a", 1), "PASS 27a (3s)"]},
        },
        INFRA,
        "",
    ),
    "a later one that SANITY_ONLY added": (
        {
            "only": ["27a"],
            "env": ("SANITY_ONLY=27b",),
            "files": {DUMP: [begins("27a", 1), begins("27b", 2)]},
        },
        INFRA,
        "",
    ),
    "one node's console is shorter": (
        {
            "only": ["27"],
            "judge": "27b",
            "files": {
                "console.ltvmb1-a.log": [begins("27b", 2)],
                "console.ltvmb1-b.log": [begins("27a", 1), begins("27b", 2)],
            },
        },
        FAIL,
        "27b",
    ),
    "one node's console is shorter, the other first": (
        {
            "only": ["27"],
            "judge": "27b",
            "files": {
                "console.ltvmb1-b.log": [begins("27b", 2)],
                "console.ltvmb1-a.log": [begins("27a", 1), begins("27b", 2)],
            },
        },
        FAIL,
        "27b",
    ),
    "one node's console stopped earlier": (
        {
            "only": ["27"],
            "judge": "27a",
            "files": {
                CONSOLE: [begins("27a", 1), begins("27b", 2)],
                OTHER_NODE: [begins("26", 0), begins("27a", 1)],
            },
        },
        INFRA,
        "",
    ),
}


@pytest.mark.parametrize("case", BISECT)
def test_bisect_judges_it(tmp_path: Path, case: str) -> None:
    how, outcome, inside = BISECT[case]
    got = bisect(tmp_path, **how)
    assert got["outcome"] == outcome, got
    if inside:
        assert got["why"] == f"the guest crashed during {inside}"


@pytest.mark.parametrize("only", ["27", "20-30"])
def test_what_the_runner_saw_is_enough(tmp_path: Path, only: str) -> None:
    """Of a group or a span, whose members no plan has."""
    got = bisect(tmp_path, [only], {}, verdict="hang", current=begins("27a", 1))
    assert got["outcome"] == FAIL
    assert got["why"] == "the guest hung past the job limit during 27a"


def test_a_copy_that_failed_is_not_opened(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    got = bisect(tmp_path, ["27a"], {CONSOLE: [begins("27a", 1)]})
    assert got["outcome"] == FAIL
    path = tmp_path / queue_base.STATE
    state = json.loads(path.read_text())
    (att,) = state["jobs"][0]["attempts"]
    att["collected"] = False
    path.write_text(json.dumps(state))

    def read(*a: Any) -> None:
        raise PermissionError("results.yml")

    monkeypatch.setattr(bi.suite_run, "read_results", read)
    monkeypatch.setattr(run_end, "logs", read)
    (got,) = bi.judge_queue(tmp_path, ["27a"])
    assert got["outcome"] == INFRA


def going_on(
    tmp: Path, files: dict[str, list[str]], tests: str = "1 2 3", **how: Any
) -> tuple[Any, Any]:
    """What an ordinary job has left after a crash, and the subtest that
    takes the blame."""
    job = how.pop("job", {})
    results = [SETUP, ("1", "PASS", 1)]
    script = {"results": results, **how}
    done = crash(tmp, {"tests": tests.split(), **job}, files, **script)
    second = done.attempts[1]["only"] if len(done.attempts) > 1 else []
    return second, done.attempts[0].get("interrupted")


class TestAnOrdinaryJob:
    @pytest.fixture(autouse=True)
    def _pass_the_rest(self, monkeypatch: pytest.MonkeyPatch) -> None:
        start = Ops.start

        def again(ops: Ops, vm: str, job: Job, *a: Any, **kw: Any) -> None:
            if not ops.scripts[job.id]:
                ops.files = {}
                rows = [(t, "PASS", 1) for t in job.only or []]
                ops.scripts[job.id] = [{"verdict": "done", "results": rows}]
            start(ops, vm, job, *a, **kw)

        monkeypatch.setattr(Ops, "start", again)

    def test_the_kernel_log_goes_on_after_the_console(
        self, tmp_path: Path
    ) -> None:
        files = {
            CONSOLE: [begins("1", 1)],
            DUMP: [OURS, begins("1", 1), begins("2", 2)],
        }
        assert going_on(tmp_path, files) == (["3"], "2")

    def test_an_earlier_run_on_the_vm(self, tmp_path: Path) -> None:
        files = {
            DUMP: [OTHERS, begins("3", 1), OURS, begins("1", 5), begins("2", 6)]
        }
        assert going_on(tmp_path, files) == (["3"], "2")

    def test_an_earlier_run_before_runs_were_noted(
        self, tmp_path: Path
    ) -> None:
        """The guest's own clock says when this one started."""
        files = {
            DUMP: [begins("3", 1), begins("1", 5), begins("2", 6)],
            "started": [],
        }

        class Started(Ops):
            def leave(self, dest: Path, run_id: str) -> None:
                super().leave(dest, run_id)
                (dest / "started").write_text(f"{EPOCH + 4}\n")

        job = Job.from_dict(
            {
                "id": "a1",
                "suite": "sanity",
                "kind": "single",
                "tests": ["1", "2", "3"],
                "only": ["1", "2", "3"],
                "env": [],
                "est": 60,
                "state": "pending",
                "attempts": [],
            }
        )
        ops = Started(files, verdict="crash", results=[("1", "PASS", 1)])
        _queue(tmp_path, [job], ops, max_vms=1, job_timeout=0.0001).run()
        assert job.attempts[0]["interrupted"] == "2"
        assert job.attempts[1]["only"] == ["3"]

    def test_another_suites_results(self, tmp_path: Path) -> None:
        stray = ("sanityn", [("3", "PASS", 1)])
        files = {CONSOLE: [OURS, begins("1", 1), begins("2", 2)]}
        assert going_on(tmp_path, files, stray=stray) == (["3"], "2")

    @pytest.mark.parametrize("selected", [True, False])
    def test_rounds_need_a_selection(
        self, tmp_path: Path, selected: bool
    ) -> None:
        """The framework repeats nothing in a run of the whole suite, so
        a crash after its last subtest is not that one's."""
        job = {"env": ["ONLY_REPEAT=3"], "tests": ["1"]}
        if not selected:
            job["only"] = None
        got = going_on(tmp_path, {CONSOLE: [OURS, begins("1", 1)]}, job=job)
        assert got == ([], "1" if selected else None)

    def test_rounds_end_with_the_suite(self, tmp_path: Path) -> None:
        job = {"env": ["ONLY_REPEAT=3"], "tests": ["1"]}
        files = {CONSOLE: [OURS, begins("1", 1), *CLEANUP]}
        assert going_on(tmp_path, files, job=job) == ([], None)

    def test_a_suite_that_runs_anothers_script(self, tmp_path: Path) -> None:
        job = {"suite": "parallel-scale-nfsv3"}
        files = {CONSOLE: [OURS, begins("2", 2, "parallel-scale-nfs")]}
        assert going_on(tmp_path, files, job=job) == (["3"], "2")

    def test_subtests_named_as_the_frameworks_own_steps(
        self, tmp_path: Path
    ) -> None:
        """run_test test_setup runs test_test_setup."""
        rows = [SETUP, ("test_setup", "PASS", 1), ("test_cleanup", "PASS", 1)]
        done = crash(
            tmp_path,
            {"tests": ["test_setup", "test_cleanup"]},
            {},
            verdict="done",
            results=rows,
        )
        assert [a["verdict"] for a in done.attempts] == ["done"]
        state = json.loads((tmp_path / queue_base.STATE).read_text())
        state["jobs"] = [done]
        (suite,) = queue_summary.summarize(tmp_path, state)["suites"]
        assert suite["pass"] == 2


def scan(*lines: str) -> log_cuts.Cuts:
    return log_cuts.scan("\n".join(lines).encode(), console=False)


class TestLooks:
    """What the runner sees while it waits."""

    def test_a_guest_back_without_the_end_of_its_log(self) -> None:
        old = run_end.both(scan(begins("1", 1), begins("2", 2)), None, "sanity")
        got = run_end.both(scan(begins("1", 1)), old, "sanity")
        assert got
        seen = run_end.look([got], "sanity", [])
        assert (seen.stopped_in, seen.began) == ("2", {"1", "2"})

    def test_lines_of_another_suite_alone(self) -> None:
        assert (
            run_end.both(scan(begins("1", 1, "sanityn")), None, "sanity")
            is None
        )
        old = scan(begins("2", 2))
        got = run_end.both(scan(begins("1", 9, "sanityn")), old, "sanity")
        assert got and run_end.look([got], "sanity", []).stopped_in == "2"
