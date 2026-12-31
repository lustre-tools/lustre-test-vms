"""Mandatory subtests: what a change touches (suite_changes) and what the
user asks for run whatever --dial does, and the dial ranks only the
rest.  Changes are read from throwaway git repos; the LU-20869 case
(5d9b09774d, sanity 123ac and 123ad) is fixture data taken from it."""

from __future__ import annotations

import argparse
import json
import subprocess
from pathlib import Path
from typing import Any

import pytest

from ltvm_pkg import (
    queue_base,
    queue_command,
    queue_plan,
    queue_summary,
    vm_state,
)
from ltvm_pkg import suite_changes as sc
from ltvm_pkg import suite_plan as sp
from ltvm_pkg import suite_shape as ss
from ltvm_pkg.queue_job import Job
from ltvm_pkg.vm_state import EXIT_ERROR, EXIT_OK

FIX = Path(__file__).parent / "fixtures" / "suite" / "lu20869"
# The subtests the fixture's run_test lines name.
LU20869 = ["123aa", "123ab", "123ac", "123ad"]


@pytest.fixture(autouse=True)
def _store(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("LTVM_SUITE_TIMINGS", str(tmp_path / "timings.json"))


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        check=True,
        capture_output=True,
        text=True,
    ).stdout


def _repo(tmp_path: Path, files: dict[str, str]) -> Path:
    repo = tmp_path / "lustre"
    (repo / "lustre" / "tests").mkdir(parents=True)
    _git(repo, "init", "-q")
    _commit(repo, files, "base")
    return repo


def _commit(repo: Path, files: dict[str, str | None], msg: str) -> None:
    for name, text in files.items():
        p = repo / "lustre" / "tests" / name
        if text is None:
            p.unlink()
            continue
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", msg)


def _lu20869(tmp_path: Path) -> Path:
    repo = _repo(
        tmp_path, {"sanity.sh": (FIX / "sanity-before.sh").read_text()}
    )
    _commit(
        repo,
        {"sanity.sh": (FIX / "sanity-after.sh").read_text()},
        (FIX / "message.txt").read_text(),
    )
    return repo


class TestFunctions:
    def test_bodies_and_the_lines_outside(self) -> None:
        text = (
            "X=1\n"
            "f() { echo one; }\n"
            "function g {\n\techo g\n}\n"
            "test_1() {\n\tf\n} # end\n"
            'run_test 1 "one"\n'
        )
        funcs, top = sc.functions(text)
        assert funcs == {
            "f": "f() { echo one; }\n",
            "g": "function g {\n\techo g\n}\n",
            "test_1": "test_1() {\n\tf\n} # end\n",
        }
        assert top == ["X=1", 'run_test 1 "one"']

    @pytest.mark.parametrize(
        "first",
        [
            "test_1() (\n\ttrue\n)\n",  # sanity 133f
            "test_1() {\n\ttrue\n\t}\n",  # recovery-small 57
            "test_1() {\n\ttrue\n}; # done\n",
        ],
    )
    def test_an_oddly_closed_function_ends(self, first: str) -> None:
        second = "test_2() {\n\tfalse\n}\n"
        funcs, top = sc.functions(
            f'{first}run_test 1 "one"\n{second}run_test 2 "two"\n'
        )
        assert funcs == {"test_1": first, "test_2": second}
        assert top == ['run_test 1 "one"', 'run_test 2 "two"']


class TestCompareScript:
    def _ch(self, old: str, new: str) -> sc.Changes:
        ch = sc.Changes("a", "b")
        sc.compare_script(ch, "sanity", "sanity.sh", old, new)
        return ch

    def test_a_moved_function_is_no_change(self) -> None:
        a = 'test_1() {\n\ttrue\n}\nrun_test 1 "x"\n'
        b = 'test_2() {\n\tfalse\n}\nrun_test 2 "y"\n'
        ch = self._ch(a + b, b + a)
        assert ch.wants == {} and ch.helpers == []

    def test_changed_subtest_helper_and_run_test_line(self) -> None:
        old = (
            "helper() {\n\techo 1\n}\n"
            'test_1() {\n\thelper\n}\nrun_test 1 "x"\n'
            'test_2() {\n\ttrue\n}\nrun_test 2 "y"\n'
            'test_3() {\n\ttrue\n}\nrun_test 3 "z"\n'
            "ALWAYS_EXCEPT=1\n"
        )
        new = (
            old.replace("echo 1", "echo 2")
            .replace('run_test 2 "y"', 'run_test 2 "why"')
            .replace("test_3() {\n\ttrue", "test_3() {\n\tfalse")
            .replace("ALWAYS_EXCEPT=1", "ALWAYS_EXCEPT=2")
        )
        ch = self._ch(old, new)
        assert ch.wants == {
            "sanity": {
                "2": ["run_test 2 line changed in sanity.sh"],
                "3": ["test_3 changed in sanity.sh"],
            }
        }
        assert ch.helpers == [
            {
                "file": "sanity.sh",
                "name": "helper",
                "change": "changed",
                "users": ["1"],
            },
            {
                "file": "sanity.sh",
                "name": None,
                "change": "2 lines outside functions",
                "users": [],
            },
        ]


class TestTrailers:
    def test_only_with_testlist_is_wanted_and_the_rest_reported(
        self,
    ) -> None:
        ch = sc.Changes("a", "b")
        sc.read_trailers(ch, "5d9b09774d27", (FIX / "message.txt").read_text())
        assert ch.wants == {
            "sanity": {
                "123ac": ["Test-Parameters ONLY of 5d9b09774d"],
                "123ad": ["Test-Parameters ONLY of 5d9b09774d"],
            }
        }
        assert ch.notes == [
            "5d9b09774d: Test-Parameters directives not used: clientarch, "
            "clientdistro, fstype, mdscount, mdtcount, trivial"
        ]

    def test_forms_continuations_and_nothing_runs(self, tmp_path: Path) -> None:
        mark = tmp_path / "ran"
        msg = (
            "x\n\n"
            "Test-Parameters: testlist=conf-sanity,sanity-sec \\\n"
            '    env=ONLY="0 108a",ONLY_MINUTES=30\n'
            "Test-Parameters: testlist=sanity env=ONLY=66,HONOR_EXCEPT=y\n"
            "Test-Parameters: testlist=sanity-pfl\n"
            "Test-Parameters: env=ONLY=5\n"
            f'Test-Parameters: testlist=sanity env=ONLY="$(touch {mark})"\n'
            'Test-Parameters: testlist=sanity env=ONLY="1\n'
        )
        ch = sc.Changes("a", "b")
        sc.read_trailers(ch, "c" * 40, msg)
        assert not mark.exists()
        r = "Test-Parameters ONLY of cccccccccc"
        assert ch.wants == {
            "conf-sanity": {"0": [r], "108a": [r]},
            "sanity-sec": {"0": [r], "108a": [r]},
            "sanity": {"66": [r]},
        }
        text = "\n".join(ch.notes)
        assert "whole suites sanity-pfl" in text
        assert "ONLY=5 names no testlist" in text
        assert "words not read: $(touch" in text
        assert "cannot read Test-Parameters" in text
        assert "env HONOR_EXCEPT, env ONLY_MINUTES" in text


class TestBetween:
    def test_lu20869(self, tmp_path: Path) -> None:
        repo = _lu20869(tmp_path)
        ch = sc.between(repo, "HEAD~1", "HEAD")
        assert ch.wants == {
            "sanity": {
                "123ac": [
                    "test_123ac changed in sanity.sh",
                    f"Test-Parameters ONLY of {ch.head[:10]}",
                ],
                "123ad": [
                    "test_123ad changed in sanity.sh",
                    f"Test-Parameters ONLY of {ch.head[:10]}",
                ],
            }
        }
        assert [(h["name"], h["users"]) for h in ch.helpers] == [
            ("test_123a_base", ["123aa", "123ab", "123ac"]),
            ("test_batch_statahead", ["123ad"]),
        ]

    def test_ltsh_files_libraries_and_the_working_tree(
        self, tmp_path: Path
    ) -> None:
        moved = "test_5() {\n\ttrue\n}\n"
        repo = _repo(
            tmp_path,
            {
                "sanity.sh": moved + 'run_test 5 "five"\nrun_test 6 "six"\n',
                "test-framework.sh": "lib() {\n\ttrue\n}\n",
                "sanity.d/test_6.ltsh": "test_6() {\n\ttrue\n}\n",
                "prog.c": "int x;\n",
            },
        )
        # 5 moves to a .ltsh file; a library function and a C file change.
        _commit(
            repo,
            {
                "sanity.sh": 'run_test 6 "six"\n',
                "sanity.d/test_5.ltsh": moved,
                "test-framework.sh": "lib() {\n\tfalse\n}\n",
                "prog.c": "int y;\n",
            },
            "move 5",
        )
        # Uncommitted: 6 changes, and a new file nobody added.
        (repo / "lustre/tests/sanity.d/test_6.ltsh").write_text(
            "test_6() {\n\tfalse\n}\n"
        )
        (repo / "lustre/tests/sanity.d/test_7.ltsh").write_text(
            "test_7() {\n\ttrue\n}\n"
        )
        ch = sc.since(repo, "HEAD~1")
        assert ch.head == "working tree"
        assert ch.wants == {
            "sanity": {
                "5": ["sanity.d/test_5.ltsh added"],
                "6": ["sanity.d/test_6.ltsh changed"],
                "7": ["sanity.d/test_7.ltsh added"],
            }
        }
        assert ch.helpers == [
            {
                "file": "test-framework.sh",
                "name": "lib",
                "change": "changed",
                "users": [],
            }
        ]
        assert ch.notes == [
            "1 other test files changed, not mapped to subtests: prog.c"
        ]

    def test_a_bad_revision(self, tmp_path: Path) -> None:
        repo = _repo(tmp_path, {"sanity.sh": 'run_test 1 "x"\n'})
        with pytest.raises(sc.ChangeError, match="no merge base"):
            sc.since(repo, "nosuchbranch")


# The LU-20869 subtests ranked so that --dial 50 drops 123ac and 123ad.
VALUES = {"sanity": {"123aa": 9.0, "123ab": 8.0, "123ac": 0.1, "123ad": 0.1}}


def _plan(
    repo: Path, dial: sp.Dial, req: sp.MustRun | None
) -> list[dict[str, Any]]:
    store = sp.TimingStore(repo.parent / "t.json")
    return sp.plan(
        [sp.SuiteSpec("sanity")],
        repo,
        100 * 3600,
        store=store,
        ci=lambda s: {t: 60.0 for t in LU20869},
        dial=dial,
        must_run=req,
    )


class TestPlan:
    def test_lu20869_keeps_its_own_subtests(self, tmp_path: Path) -> None:
        repo = _lu20869(tmp_path)
        before = sp.Dial(50, VALUES, {"single": 2.0})
        jobs = _plan(repo, before, None)
        assert before.record["left_out_by"] == {"sanity": ["123ac", "123ad"]}
        assert jobs[0].only == ["123aa", "123ab"]

        ch = sc.between(repo, "HEAD~1", "HEAD")
        req = sp.MustRun(ch.wants, ch.helpers, ch.notes)
        after = sp.Dial(50, VALUES, {"single": 2.0})
        jobs = _plan(repo, after, req)
        assert jobs[0].only == ["123aa", "123ac", "123ad"]
        r = after.record
        # The budget is half of the two ranked subtests' cost.
        assert (r["subtests"], r["left_out"]) == (2, 1)
        assert r["gb_hours"] == round(2 * 30 / 3600 * 2, 3)
        assert r["mandatory"] == {
            "subtests": 2,
            "gb_hours": round(2 * 30 / 3600 * 2, 3),
        }
        rows = {x["subtest"]: x for x in after.rows}
        assert rows["123ac"]["decision"] == sp.MANDATORY
        assert rows["123ac"]["rank"] is None
        assert rows["123ac"]["value"] == 0.1
        assert "test_123ac changed" in rows["123ac"]["why"]
        assert [s["subtest"] for s in req.record["subtests"]] == [
            "123ac",
            "123ad",
        ]

    def test_names_not_in_the_plan(self, tmp_path: Path) -> None:
        repo = _repo(
            tmp_path,
            {
                "sanity.sh": 'run_test 1 "x"\nrun_test 2 "y"\n',
                "sanity-pfl.sh": 'run_test 1 "x"\n',
            },
        )
        req = sp.MustRun(
            {
                "sanity": {"2": ["r"], "9": ["r"]},
                "sanity-pfl": {"1": ["r"]},
                "nosuch": {"1": ["r"]},
            }
        )
        sp.plan(
            [sp.SuiteSpec("sanity", extra=[sp.Selection(["1"])])],
            repo,
            3600,
            ci=None,
            must_run=req,
        )
        assert [
            (m["suite"], m["name"], m["why"]) for m in req.record["not_planned"]
        ] == [
            ("nosuch", "1", "no such suite"),
            ("sanity", "2", "outside the selection"),
            ("sanity", "9", "no such subtest"),
            ("sanity-pfl", "1", "suite not in the plan"),
        ]


class TestCommand:
    def _args(self, repo: Path, *extra: str) -> argparse.Namespace:
        from tests.test_parser_coverage import ltvm

        return ltvm.build_parser().parse_args(
            [
                "suite",
                "queue",
                "sanity",
                "--lustre-tree",
                str(repo),
                "--no-ci",
                "--dry-run",
                *extra,
            ]
        )

    def test_dry_run_shows_what_is_mandatory_and_why(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        repo = _lu20869(tmp_path)
        monkeypatch.setattr(sp, "dial_values", lambda fs: (VALUES, "x"))
        args = self._args(
            repo,
            "--dial",
            "50",
            "--changed-since",
            "HEAD~1",
            "--must-run",
            "sanity=123aa",
        )
        assert queue_command.cmd_suite_queue(args) == 0
        out = capsys.readouterr().out
        assert "mandatory: 3 subtests run whatever --dial does" in out
        assert "  sanity 123aa: --must-run" in out
        assert (
            "  sanity 123ac: test_123ac changed in sanity.sh; "
            "Test-Parameters ONLY of" in out
        )
        assert (
            "  sanity.sh test_123a_base: changed, used by 3 subtests: "
            "123aa 123ab 123ac" in out
        )
        assert "mandatory, outside the budget and not ranked: 3 subtests" in out
        assert out.isascii()

        args = self._args(repo, "--json", "--changed-since", "HEAD~1")
        assert queue_command.cmd_suite_queue(args) == 0
        got = json.loads(capsys.readouterr().out)
        assert got["must_run"]["since"]["rev"] == "HEAD~1"
        assert {s["subtest"] for s in got["must_run"]["subtests"]} == {
            "123ac",
            "123ad",
        }

    @pytest.mark.parametrize(
        "extra, msg",
        [
            (["--must-run", "sanity=999"], "no such subtest"),
            (["--must-run", "sanity-pfl=1"], "no such suite"),
            (["--changed-since", "nosuch"], "no merge base"),
        ],
    )
    def test_refused(
        self,
        tmp_path: Path,
        capsys: pytest.CaptureFixture[str],
        extra: list[str],
        msg: str,
    ) -> None:
        repo = _lu20869(tmp_path)
        with pytest.raises(SystemExit):
            queue_command.cmd_suite_queue(self._args(repo, *extra))
        assert msg in capsys.readouterr().err

    def test_resume_takes_neither(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        from tests.test_parser_coverage import ltvm

        args = ltvm.build_parser().parse_args(
            [
                "suite",
                "queue",
                "--resume",
                str(tmp_path),
                "--must-run",
                "sanity=1",
            ]
        )
        with pytest.raises(SystemExit):
            queue_command.cmd_suite_queue(args)
        assert "--resume keeps the queue's own plan" in capsys.readouterr().err


class TestPlanCost:
    """The dry run's cost: ranked, mandatory, always run and the jobs'
    fixed setup, in GB-hours of guest RAM."""

    def test_parts_add_up_to_the_jobs(self) -> None:
        cfg: dict[str, Any] = {"vcpus": 4, "mem": 2048, "mdt_disks": 1}
        cfg["shapes"] = ss.shapes_from_args([], {**cfg, "ost_disks": 2})
        over = 90.0
        jobs = [
            Job(
                id="1",
                suite="sanity",
                shape="single",
                setup=over,
                est=3600 + over,
                weights={"1": 1800.0, "2": 1800.0},
            ),
            Job(
                id="1",
                suite="sanity",
                shape="cluster",
                setup=over,
                est=1800 + over,
                weights={"3": 1800.0},
            ),
        ]
        rows = [
            {"decision": sp.KEPT, "cost_gb_h": 1.0},
            {"decision": sp.LEFT_OUT, "cost_gb_h": 5.0},
            {"decision": sp.MANDATORY, "cost_gb_h": 1.0},
        ]
        req = {"subtests": [{"suite": "sanity", "subtest": "2"}]}
        c = queue_plan.plan_cost(jobs, cfg, rows, req)
        # 2 GB for an hour and 6 GB for half an hour, plus 90 s on each.
        assert c["fixed"] == round(over / 3600 * (2 + 6), 3)
        assert c["total"] == round(2 + 3 + c["fixed"], 3)
        assert (c["ranked"], c["mandatory"], c["always"]) == (1.0, 1.0, 3.0)
        assert c["shapes"]["cluster"]["jobs"] == 1
        line = queue_plan.cost_lines(c)[0]
        assert line.startswith("cost by ltvm's estimate: 5.2 GB-hours")
        assert "1.0 ranked and kept by the dial, 1.0 mandatory" in line
        assert "0.2 fixed setup (2 jobs)" in line
        bare = queue_plan.plan_cost(jobs, cfg)
        assert bare["ranked"] is None and bare["always"] == 5.0
        assert "5.0 subtests" in queue_plan.cost_lines(bare)[0]

    def test_dry_run_prints_it(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        repo = _lu20869(tmp_path)
        monkeypatch.setattr(sp, "dial_values", lambda fs: (VALUES, "x"))
        args = TestCommand()._args(
            repo, "--dial", "50", "--changed-since", "HEAD~1"
        )
        assert queue_command.cmd_suite_queue(args) == 0
        out = capsys.readouterr().out
        assert "jobs, " in out and " GB-hours" in out
        assert "resource target 85%" in out and "expected finish" in out
        assert "cost by ltvm's estimate: " in out
        assert " mandatory, " in out.splitlines()[-1]
        args = TestCommand()._args(repo, "--json", "--dial", "50")
        assert queue_command.cmd_suite_queue(args) == 0
        got = json.loads(capsys.readouterr().out)["plan_cost"]
        assert got["mandatory"] == 0 and got["ranked"] > 0


class TestMustRunRecord:
    def test_reads_old_and_new_queues(self) -> None:
        rec = {"subtests": [{"suite": "sanity", "subtest": "1"}]}
        assert queue_summary.must_run_record({"must_run": rec}) == rec
        assert queue_summary.must_run_record({"required": rec}) == rec
        assert queue_summary.must_run_record({}) is None


def _mandatory_queue(
    tmp_path: Path,
    rows: list[tuple[str, str, int]],
    require: str | None = None,
    key: str = "must_run",
) -> tuple[Any, Any]:
    """A queue of one sanity job of 1 2 3, 2 mandatory, whose run gives
    *rows*; run to its end."""
    from tests.test_suite_queue import FakeOps, _job, _queue

    jobs = [_job("sanity", ["1", "2", "3"], 60)]
    ops = FakeOps({"sanity": [{"verdict": "done", "results": rows}]})
    cfg = {"require": require} if require else {}
    q = _queue(tmp_path, jobs, ops, max_vms=1, **cfg)
    q.state[key] = {
        "subtests": [
            {
                "suite": "sanity",
                "subtest": "2",
                "jobs": ["sanity"],
                "reasons": ["--must-run"],
            }
        ]
    }
    q.run()
    return q, queue_summary.summarize(tmp_path, q.state)


class TestMandatoryChecked:
    """The queue checks its mandatory subtests' outcomes, as suite run
    checks the subtests it was asked for."""

    def test_a_pass_passes(self, tmp_path: Path) -> None:
        _, s = _mandatory_queue(
            tmp_path, [("1", "PASS", 1), ("2", "PASS", 1), ("3", "SKIP", 1)]
        )
        assert s["result"] == "pass" and s["fail_reasons"] == []
        assert s["mandatory"]["counts"]["passed"] == 1
        assert s["jobs"][0]["mandatory"][0]["result"] == "passed"
        assert queue_summary.queue_exit(s) == EXIT_OK

    def test_a_skip_fails_the_queue(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        q, s = _mandatory_queue(
            tmp_path, [("1", "PASS", 1), ("2", "SKIP", 1), ("3", "PASS", 1)]
        )
        # The job itself passed; only the mandatory check fails it.
        assert s["jobs"][0]["result"] == "pass"
        assert s["fail_reasons"] == [queue_summary.MANDATORY_UNMET]
        assert [m["name"] for m in s["mandatory"]["unmet"]] == ["2"]
        assert queue_summary.queue_exit(s) == vm_state.EXIT_UNMET
        queue_summary.print_summary(s)
        out = capsys.readouterr().out
        assert "mandatory: 0 of 1 passed (--require pass)" in out
        assert "MANDATORY NOT PASSED: sanity 2 skipped" in out
        assert "result: fail (mandatory subtest not passed)" in out
        log = (tmp_path / queue_base.LOG).read_text()
        assert "sanity mandatory 2 skipped; the queue fails" in log

    def test_require_ran_allows_the_skip_loudly(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        q, s = _mandatory_queue(
            tmp_path,
            [("1", "PASS", 1), ("2", "SKIP", 1), ("3", "PASS", 1)],
            require="ran",
        )
        assert s["result"] == "pass" and queue_summary.queue_exit(s) == EXIT_OK
        queue_summary.print_summary(s)
        out = capsys.readouterr().out
        assert "warning: mandatory subtest not passed: sanity 2 skipped" in out
        log = (tmp_path / queue_base.LOG).read_text()
        assert "mandatory 2 skipped; allowed by --require ran" in log

    def test_require_ran_still_wants_a_result(self, tmp_path: Path) -> None:
        _, s = _mandatory_queue(
            tmp_path, [("1", "PASS", 1), ("3", "PASS", 1)], require="ran"
        )
        assert s["mandatory"]["unmet"][0]["result"] == "missing"
        assert queue_summary.MANDATORY_UNMET in s["fail_reasons"]

    def test_require_none_only_reports(self, tmp_path: Path) -> None:
        _, s = _mandatory_queue(
            tmp_path,
            [("1", "PASS", 1), ("2", "SKIP", 1), ("3", "PASS", 1)],
            require="none",
        )
        assert s["mandatory"]["not_passed"] and s["result"] == "pass"

    def test_a_failure_wins(self, tmp_path: Path) -> None:
        _, s = _mandatory_queue(
            tmp_path, [("1", "FAIL", 1), ("2", "SKIP", 1), ("3", "PASS", 1)]
        )
        assert s["fail_reasons"] == [
            queue_summary.JOB_FAILED,
            queue_summary.MANDATORY_UNMET,
        ]
        assert queue_summary.queue_exit(s) == EXIT_ERROR

    def test_a_failed_mandatory_subtest(self, tmp_path: Path) -> None:
        _, s = _mandatory_queue(
            tmp_path, [("1", "PASS", 1), ("2", "FAIL", 1), ("3", "PASS", 1)]
        )
        assert s["mandatory"]["unmet"][0]["result"] == "failed"
        assert queue_summary.queue_exit(s) == EXIT_ERROR

    def test_an_old_queue_is_checked_too(self, tmp_path: Path) -> None:
        _, s = _mandatory_queue(
            tmp_path,
            [("1", "PASS", 1), ("2", "SKIP", 1), ("3", "PASS", 1)],
            key="required",
        )
        assert s["fail_reasons"] == [queue_summary.MANDATORY_UNMET]

    def test_ordinary_skips_keep_their_handling(self, tmp_path: Path) -> None:
        _, s = _mandatory_queue(
            tmp_path, [("1", "SKIP", 1), ("2", "PASS", 1), ("3", "SKIP", 1)]
        )
        assert s["result"] == "pass"

    def test_a_suite_that_skipped_itself(self, tmp_path: Path) -> None:
        from tests.test_suite_queue import FakeOps, _job, _queue

        jobs = [_job("sanity", ["1", "2"], 60)]
        ops = FakeOps({"sanity": [{"verdict": "done", "suite_status": "SKIP"}]})
        q = _queue(tmp_path, jobs, ops, max_vms=1)
        q.state["must_run"] = {
            "subtests": [
                {
                    "suite": "sanity",
                    "subtest": "2",
                    "jobs": ["sanity"],
                    "reasons": ["changed"],
                }
            ]
        }
        q.run()
        s = queue_summary.summarize(tmp_path, q.state)
        m = s["mandatory"]["tests"][0]
        assert (m["result"], m["reason"]) == (
            "skipped",
            "the suite skipped itself",
        )
        assert s["fail_reasons"] == [queue_summary.MANDATORY_UNMET]

    def test_the_option(self, tmp_path: Path) -> None:
        args = TestCommand()._args(tmp_path, "--require", "ran")
        assert args.require == "ran"
        args = TestCommand()._args(tmp_path)
        assert args.require is None
