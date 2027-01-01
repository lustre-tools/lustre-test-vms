"""--random-order: the seed, the order, the hook that runs a suite in
it, what a run records, and how results and retries read it.  The hook
runs here under bash against a stand-in for test-framework.sh."""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest

from ltvm_pkg import (
    queue_base,
    queue_command,
    queue_ops,
    queue_plan,
    queue_summary,
    run_record,
    suite_run,
)
from ltvm_pkg import random_order as ro
from ltvm_pkg import suite_queue as sq
from ltvm_pkg.queue_job import Job
from tests.test_suite_plan import results_yml
from tests.test_suite_queue import FakeOps, _job, _pass, _queue

RID = "sanity-20261218-120000"
NAMES = [f"{n}{c}" for n in range(1, 40) for c in ("", "a", "b")]


class TestOrder:
    def test_same_seed_same_order(self) -> None:
        assert ro.order(7, "sanity", NAMES) == ro.order(7, "sanity", NAMES)

    def test_a_permutation_unlike_file_order(self) -> None:
        got = ro.order(7, "sanity", NAMES)
        assert sorted(got) == sorted(NAMES)
        assert got != NAMES

    def test_seeds_and_suites_differ(self) -> None:
        a = ro.order(7, "sanity", NAMES)
        assert a != ro.order(8, "sanity", NAMES)
        assert a != ro.order(7, "sanityn", NAMES)

    def test_a_subset_keeps_its_relative_order(self) -> None:
        whole = ro.order(123, "sanity", NAMES)
        part = NAMES[5:30:3]
        assert ro.order(123, "sanity", part) == [t for t in whole if t in part]

    def test_input_order_does_not_matter(self) -> None:
        assert ro.order(5, "s", NAMES) == ro.order(5, "s", NAMES[::-1])

    def test_a_repeated_name_stays_together(self) -> None:
        got = ro.order(5, "s", ["1", "2", "1", "3"])
        i = got.index("1")
        assert got[i : i + 2] == ["1", "1"]

    def test_key_is_sha256_of_seed_suite_name(self) -> None:
        import hashlib

        want = hashlib.sha256(b"42:sanity:27a").hexdigest()
        assert ro.key(42, "sanity", "27a") == want


class TestSeed:
    def test_parse(self) -> None:
        assert ro.parse_seed("0") == 0
        assert ro.parse_seed("123456789") == 123456789

    @pytest.mark.parametrize("bad", ["-1", "abc", "1e3", str(ro.SEED_LIMIT)])
    def test_refused(self, bad: str) -> None:
        with pytest.raises(argparse.ArgumentTypeError):
            ro.parse_seed(bad)

    def test_from_args(self) -> None:
        ns = argparse.Namespace
        assert ro.from_args(ns(random_order=False, random_seed=None)) is None
        assert ro.from_args(ns(random_order=False, random_seed=9)) == 9
        assert ro.from_args(ns(random_order=True, random_seed=9)) == 9
        got = ro.from_args(ns(random_order=True, random_seed=None))
        assert got is not None and 0 <= got < ro.SEED_LIMIT
        assert ro.from_args(ns()) is None

    def test_cli_takes_the_options(self) -> None:
        ltvm = Path(__file__).resolve().parent.parent / "ltvm"
        r = subprocess.run(
            [str(ltvm), "suite", "run", "--help"],
            capture_output=True,
            text=True,
            env={**os.environ, "LTVM_NO_UPDATE": "1"},
        )
        assert r.returncode == 0, r.stderr
        assert "--random-order" in r.stdout and "--random-seed" in r.stdout


class TestReplay:
    def test_the_seed_replaces_random_order(self) -> None:
        argv = ["suite", "run", "vm1", "sanity", "--random-order", "--wait"]
        assert ro.replay_command(argv, 12) == (
            "ltvm suite run vm1 sanity --wait --random-seed 12"
        )

    def test_an_old_seed_is_replaced(self) -> None:
        argv = ["suite", "run", "--random-seed", "3", "vm1", "sanity"]
        assert ro.replay_command(argv, 3).endswith("vm1 sanity --random-seed 3")
        argv = ["suite", "run", "--random-seed=3", "vm1", "sanity"]
        assert ro.replay_command(argv, 3) == (
            "ltvm suite run vm1 sanity --random-seed 3"
        )

    def test_dropped_options_and_quoting(self) -> None:
        argv = [
            "suite",
            "queue",
            "sanity",
            "--subtests",
            "sanity=0a 1",
            "--queue-dir",
            "/x/q",
            "--dry-run",
            "--random-order",
        ]
        got = ro.replay_command(
            argv, 4, drop=("--queue-dir",), drop_flags=("--dry-run",)
        )
        assert got == (
            "ltvm suite queue sanity --subtests 'sanity=0a 1' --random-seed 4"
        )


class TestRunScript:
    def _script(self, **kw: Any) -> str:
        return suite_run.run_script(
            RID, "/usr/lib64/lustre", "sanity", suite_run.RunOptions(**kw)
        )

    def test_file_order_has_no_hook(self) -> None:
        s = self._script()
        assert "LTVM_RANDOM" not in s and ro.HOOK_FILE not in s

    def test_seed_on_the_auster_line_only(self) -> None:
        s = self._script(random_seed=77, reuse=True, keep_mounted=True)
        d = f"/root/ltvm-suite/{RID}"
        auster = next(x for x in s.splitlines() if "auster -k" in x)
        assert auster.startswith(
            f"LTVM_RANDOM_SEED=77 LTVM_RANDOM_SUITE=sanity "
            f"LTVM_RANDOM_HOOK={d}/{ro.HOOK_FILE} "
            f"LTVM_RANDOM_LOG={d}/{ro.ORDER_FILE} bash "
        )
        reuse = next(x for x in s.splitlines() if "mounted.env" in x)
        assert "LTVM_RANDOM" not in reuse

    def test_hook_and_config_line_come_before_auster(self) -> None:
        s = self._script(random_seed=1, random_record={"seed": 1})
        lines = s.splitlines()
        d = f"/root/ltvm-suite/{RID}"
        hook = lines.index(f"cat > {d}/{ro.HOOK_FILE} <<'LTVM_RANDOM_ORDER'")
        rec = lines.index(f"cat > {d}/{ro.RECORD_FILE} <<'LTVM_RANDOM_RECORD'")
        cfg = next(i for i, x in enumerate(lines) if ro.CONFIG_MARK in x)
        auster = next(i for i, x in enumerate(lines) if "auster -k" in x)
        cd = next(i for i, x in enumerate(lines) if x.startswith("cd "))
        assert cd < hook < rec < cfg < auster

    def test_config_line_added_once(self, tmp_path: Path) -> None:
        """The run.sh lines run against a scratch tests dir: the hook is
        written, local.sh gets the line once however often it runs, and
        the line sources nothing unless the hook variable is set."""
        d = tmp_path / "run"
        d.mkdir()
        (tmp_path / "cfg").mkdir()
        local = tmp_path / "cfg" / "local.sh"
        local.write_text("FSNAME=lustre\n")
        script = "\n".join(ro.run_lines(str(d), {"seed": 1}))
        for _ in range(2):
            subprocess.run(["bash", "-c", script], cwd=tmp_path, check=True)
        text = local.read_text()
        assert text.count(ro.CONFIG_MARK) == 1
        assert (d / ro.HOOK_FILE).read_text() == ro.HOOK
        assert json.loads((d / ro.RECORD_FILE).read_text()) == {"seed": 1}
        r = subprocess.run(
            ["bash", "-c", f". {local}; echo ok"],
            capture_output=True,
            text=True,
            env={k: v for k, v in os.environ.items() if k != ro.ENV_HOOK},
        )
        assert r.stdout == "ok\n"

    def test_mount_only_takes_no_seed(self) -> None:
        with pytest.raises(ValueError):
            self._script(keep_mounted=True, mount_only=True, random_seed=1)


# A stand-in for test-framework.sh and a suite script: run_test prints
# what it runs, and first (as master's does) runs the .ltsh subtests that
# sort before it, here one must_fail subtest the first time.
FRAMEWORK = r"""
run_test() {
	[[ -n "$LTSH_RUNNING" ]] || ltsh_run_before $1
	echo "RUN $1 ${ERROR_TYPE:-FAIL} $2"
}
run_test_must_fail() {
	local ERROR_TYPE=PASS
	run_test "$@"
}
LTSH_DONE=false
ltsh_run_before() {
	$LTSH_DONE && return 0
	LTSH_DONE=true
	local LTSH_RUNNING=true
	run_test_must_fail 9z "from ltsh"
}
complete_test() { echo "COMPLETE"; }
TESTSUITE=demo
. "$HOOK"
run_test 1 "one"
run_test_must_fail 2 "two"
run_test 3a "three a"
echo TOPLEVEL
run_test 10 "ten"
complete_test $SECONDS
echo END
"""
SUITE_TESTS = ["1", "2", "3a", "10", "9z"]


def _run_hook(
    tmp_path: Path, suite: str, path: str | None = None
) -> tuple[list[str], Path]:
    hook = tmp_path / "hook.sh"
    hook.write_text(ro.HOOK)
    log = tmp_path / "order"
    env = {
        "PATH": path if path is not None else os.environ["PATH"],
        "HOOK": str(hook),
        ro.ENV_SEED: "31337",
        ro.ENV_SUITE: suite,
        ro.ENV_LOG: str(log),
    }
    r = subprocess.run(
        ["bash", "-c", FRAMEWORK],
        capture_output=True,
        text=True,
        env=env,
        check=True,
    )
    return r.stdout.splitlines(), log


class TestHook:
    def test_runs_every_subtest_once_in_the_seed_order(
        self, tmp_path: Path
    ) -> None:
        out, log = _run_hook(tmp_path, "demo")
        want = ro.order(31337, "demo", SUITE_TESTS)
        ran = [x.split()[1] for x in out if x.startswith("RUN ")]
        assert ran == want
        assert log.read_text().split() == want
        # Code between the run_test lines runs before every subtest,
        # and the suite's own end after them.
        assert out[0] == "TOPLEVEL"
        assert out[-2:] == ["COMPLETE", "END"]
        assert any(x.startswith("ltvm random order, seed 31337") for x in out)

    def test_must_fail_and_ltsh_subtests_keep_their_kind(
        self, tmp_path: Path
    ) -> None:
        out, _ = _run_hook(tmp_path, "demo")
        kinds = {x.split()[1]: x.split()[2] for x in out if x[:4] == "RUN "}
        assert kinds == {
            "1": "FAIL",
            "2": "PASS",
            "3a": "FAIL",
            "10": "FAIL",
            "9z": "PASS",
        }

    def test_another_suite_is_left_in_file_order(self, tmp_path: Path) -> None:
        out, log = _run_hook(tmp_path, "sanity")
        ran = [x.split()[1] for x in out if x.startswith("RUN ")]
        assert ran == ["9z", "1", "2", "3a", "10"]
        assert out.index("TOPLEVEL") == 4
        assert not log.exists()

    def test_without_python_the_order_is_the_same(self, tmp_path: Path) -> None:
        tools = ["bash", "tail", "sha256sum", "cut", "sort", "awk", "cat"]
        found = {t: shutil.which(t) for t in tools}
        if not all(found.values()):
            pytest.skip("needs coreutils' sha256sum")
        bin_dir = tmp_path / "bin"
        bin_dir.mkdir()
        for t, p in found.items():
            (bin_dir / t).symlink_to(p)  # type: ignore[arg-type]
        out, _ = _run_hook(tmp_path, "demo", path=str(bin_dir))
        ran = [x.split()[1] for x in out if x.startswith("RUN ")]
        assert ran == ro.order(31337, "demo", SUITE_TESTS)


def _collected(
    root: Path,
    planned: list[str] | None,
    started: list[str],
    hooked: list[str] | None,
    suite: str = "sanity",
) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    (root / ro.RECORD_FILE).write_text(
        json.dumps(ro.record(5, suite, planned, "ltvm suite run x"))
    )
    (root / "out").write_text(
        "".join(f"== {suite} test {t}: x ======== 10:00:00\n" for t in started)
    )
    if hooked is not None:
        (root / ro.ORDER_FILE).write_text("\n".join(hooked) + "\n")
    logs = root / "logs"
    logs.mkdir(exist_ok=True)
    (logs / "results.yml").write_text(
        results_yml(suite, [(t, "PASS", 1) for t in started], "now")
    )
    return root


class TestReport:
    def test_matches(self, tmp_path: Path) -> None:
        planned = ro.order(5, "sanity", ["1", "2", "3", "4"])
        root = _collected(tmp_path, planned, planned, planned + ["99"])
        rep = ro.report(root)
        assert rep is not None
        assert rep["matches"] and rep["applied"]
        assert rep["started"] == {"matches": True, "checked": 4}
        assert "4 subtests started in the planned order" in ro.describe(rep)

    def test_a_different_start_order_is_reported(self, tmp_path: Path) -> None:
        root = _collected(
            tmp_path, ["3", "1", "2"], ["3", "2", "1"], ["3", "1", "2"]
        )
        rep = ro.report(root)
        assert rep is not None and not rep["matches"]
        assert rep["started"]["first_difference"] == {
            "position": 1,
            "expected": "1",
            "ran": "2",
        }
        assert "ORDER DIFFERS" in ro.describe(rep)

    def test_not_applied_without_the_hooks_file(self, tmp_path: Path) -> None:
        root = _collected(tmp_path, ["3", "1"], ["1", "3"], None)
        rep = ro.report(root)
        assert rep is not None and not rep["applied"] and not rep["matches"]
        assert "NOT applied" in ro.describe(rep)

    def test_a_run_cut_short_still_matches(self, tmp_path: Path) -> None:
        planned = ["4", "2", "9", "1"]
        root = _collected(tmp_path, planned, ["4", "2"], planned)
        rep = ro.report(root)
        assert rep is not None and rep["matches"]

    def test_file_order_runs_have_none(self, tmp_path: Path) -> None:
        assert ro.report(tmp_path) is None


class TestScoring:
    def test_results_out_of_file_order_score_per_subtest(
        self, tmp_path: Path
    ) -> None:
        """summarize and the requested check read rows by name, so a
        shuffled results.yml scores like a file-order one."""
        planned = ["5", "0a", "3", "1"]
        root = _collected(tmp_path, planned, planned, planned)
        (root / "logs" / "results.yml").write_text(
            results_yml(
                "sanity",
                [("5", "PASS", 1), ("0a", "FAIL", 2), ("3", "SKIP", 0)],
                "now",
            )
        )
        (root / "requested.json").write_text(
            json.dumps(
                {
                    "suite": "sanity",
                    "only": "0a 1 3 5",
                    "listed": True,
                    "tests": ["0a", "1", "3", "5"],
                    "unknown": [],
                }
            )
        )
        s = suite_run.summarize(root)
        assert s["counts"] == {"PASS": 1, "FAIL": 1, "SKIP": 1}
        by = {t["name"]: t["result"] for t in s["requested"]["tests"]}
        assert by == {
            "0a": "failed",
            "1": "missing",
            "3": "skipped",
            "5": "passed",
        }
        assert s["random_order"]["seed"] == 5


class TestRecord:
    def test_subtest_order_in_inputs(self, tmp_path: Path) -> None:
        env = {ro.ENV_SEED: "8", ro.ENV_SUITE: "sanity"}
        assert run_record.subtest_order(tmp_path, {}) == {"state": "file order"}
        assert run_record.subtest_order(tmp_path, env)["state"] == (
            "seeded, not applied"
        )
        (tmp_path / ro.ORDER_FILE).write_text("2\n1\n")
        assert run_record.subtest_order(tmp_path, env) == {
            "state": "seeded",
            "seed": 8,
            "ordered": 2,
        }

    def test_seed_differs_but_run_paths_do_not(self) -> None:
        def rec(seed: str, rid: str) -> dict[str, Any]:
            return {
                "env": {
                    ro.ENV_SEED: seed,
                    ro.ENV_HOOK: f"/root/ltvm-suite/{rid}/{ro.HOOK_FILE}",
                    ro.ENV_LOG: f"/root/ltvm-suite/{rid}/{ro.ORDER_FILE}",
                }
            }

        assert run_record.diff(rec("1", "a"), rec("1", "b")) == []
        assert run_record.diff(rec("1", "a"), rec("2", "a")) == [
            f"env.{ro.ENV_SEED}: 1 -> 2"
        ]


SEED = 99


def _seeded(tmp_path: Path, jobs: list[Job], ops: FakeOps) -> sq.Queue:
    return _queue(
        tmp_path,
        jobs,
        ops,
        max_vms=1,
        random_order={"seed": SEED, "replay": "ltvm suite queue x"},
    )


class TestQueue:
    def test_jobs_start_with_their_seed_and_order(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        got: dict[str, Any] = {}

        def fake_start(
            t: Any, run_id: str, suite: str, options: suite_run.RunOptions
        ) -> None:
            got.update(vars(options))

        monkeypatch.setattr(sq.suite_run, "start", fake_start)
        ops = queue_ops.Ops(
            {"random_order": {"seed": SEED, "replay": "r"}}, tmp_path
        )
        monkeypatch.setattr(ops, "_t", lambda vm: None)
        monkeypatch.setattr(ops, "spec", lambda shape: {"kind": "single"})
        job = _job("sanity", ["1", "2", "3", "4"], 60)
        ops.start("vm1", job, "rid")
        assert got["random_seed"] == SEED
        rec = got["random_record"]
        assert rec["planned"] == ro.order(SEED, "sanity", ["1", "2", "3", "4"])
        assert rec["replay"] == (
            "ltvm suite run VM sanity --only '1 2 3 4' --random-seed 99"
        )

    def test_file_order_queue_passes_no_seed(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        got: dict[str, Any] = {}
        monkeypatch.setattr(
            sq.suite_run,
            "start",
            lambda t, rid, suite, options: got.update(vars(options)),
        )
        ops = queue_ops.Ops({}, tmp_path)
        monkeypatch.setattr(ops, "_t", lambda vm: None)
        monkeypatch.setattr(ops, "spec", lambda shape: {"kind": "single"})
        ops.start("vm1", _job("sanity", ["1"], 60), "rid")
        assert got["random_seed"] is None and got["random_record"] is None

    def test_a_crash_goes_on_after_the_crashed_subtest_in_run_order(
        self, tmp_path: Path
    ) -> None:
        tests = ["1", "2", "3", "4", "5", "6"]
        order = ro.order(SEED, "sanity", tests)
        done, crashed = order[:2], order[2]
        jobs = [_job("sanity", tests, 60)]
        ops = FakeOps(
            {
                "sanity": [
                    {
                        "verdict": "crash",
                        "results": [(t, "PASS", 1) for t in done],
                        "unfinished": crashed,
                    },
                    _pass(order[3:]),
                ]
            }
        )
        q = _seeded(tmp_path, jobs, ops)
        q.run()
        job = jobs[0]
        assert job.state == "done"
        assert job.attempts[0]["interrupted"] == crashed
        assert job.attempts[1]["only"] == order[3:]
        s = queue_summary.summarize(tmp_path, q.state)
        assert s["suites"][0]["pass"] == 5
        assert s["random_order"]["seed"] == SEED

    def test_a_hang_goes_on_after_the_hung_subtest_in_run_order(
        self, tmp_path: Path
    ) -> None:
        tests = ["1", "2", "3", "4", "5"]
        order = ro.order(SEED, "sanity", tests)
        hung = order[1]
        jobs = [_job("sanity", tests, 60)]
        ops = FakeOps(
            {
                "sanity": [
                    {
                        "verdict": "hang",
                        "results": [(order[0], "PASS", 1)],
                        "current": f"== sanity test {hung}: hangs == 10:00:00",
                    },
                    _pass(order[2:]),
                ]
            }
        )
        q = _seeded(tmp_path, jobs, ops)
        q.attempts.job_timeout = lambda job: -1  # type: ignore[method-assign]
        q.run()
        assert jobs[0].attempts[1]["only"] == order[2:]

    def test_summary_flags_a_job_not_run_in_order(self, tmp_path: Path) -> None:
        tests = ["1", "2", "3"]
        order = ro.order(SEED, "sanity", tests)
        jobs = [_job("sanity", tests, 60)]
        ops = FakeOps({"sanity": [_pass(order)]})
        q = _seeded(tmp_path, jobs, ops)
        q.run()
        dest = tmp_path / jobs[0].attempts[0]["dest"]
        _collected(dest, order, order[::-1], order)
        s = queue_summary.summarize(tmp_path, q.state)
        assert s["random_order"]["not_as_planned"] == ["sanity"]
        att = s["jobs"][0]["attempts"][0]
        assert att["random_order"]["matches"] is False

    def test_config_and_plan_lines(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(
            sq.sys,
            "argv",
            ["ltvm", "suite", "queue", "sanity", "--random-order", "-n"],
        )
        cfg = queue_command.random_order_config(
            argparse.Namespace(random_order=True, random_seed=None)
        )
        seed = cfg["random_order"]["seed"]
        assert cfg["random_order"]["replay"] == (
            f"ltvm suite queue sanity --random-seed {seed}"
        )
        assert queue_command.random_order_config(argparse.Namespace()) == {}
        lines = queue_plan.random_order_lines(cfg)
        assert lines[0].startswith(f"random order: seed {seed}")

    def test_resume_refuses_a_new_order(self, tmp_path: Path) -> None:
        args = argparse.Namespace(
            json=False,
            status=None,
            stop=None,
            set_dir=None,
            suites=[],
            resume=str(tmp_path),
            subtests_key=None,
            subtests_file=None,
            dial=None,
            changed_since=None,
            must_run=[],
            random_order=True,
            random_seed=None,
        )
        with pytest.raises(SystemExit):
            queue_command.cmd_suite_queue(args)

    def test_run_order(self) -> None:
        cfg = {"random_order": {"seed": SEED}}
        job = Job(id="1", suite="sanity")
        assert queue_base.run_order({}, job, ["2", "1"]) == ["2", "1"]
        assert queue_base.run_order(cfg, job, None) is None
        assert queue_base.run_order(cfg, job, ["1", "2", "3"]) == ro.order(
            SEED, "sanity", ["1", "2", "3"]
        )
