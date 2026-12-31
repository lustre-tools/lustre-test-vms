"""`ltvm suite results` and `ltvm suite logs`, and the commands that
leave a results directory for them to read."""

from __future__ import annotations

import argparse
import gzip
import importlib.machinery
import importlib.util
import json
import os
import sys
from pathlib import Path
from typing import Any

import pytest

from ltvm_pkg import (
    completion,
    failure_capture,
    queue_base,
    queue_command,
    run_console,
    suite_results,
    suite_run,
)
from ltvm_pkg.vm_state import VMInfo
from tests.results_fixture import Attempt, attempt, job, queue
from tests.test_suite_queue import FakeOps, _job, _pass, _queue

REPO = Path(__file__).resolve().parent.parent


@pytest.fixture(scope="module")
def ltvm() -> Any:
    loader = importlib.machinery.SourceFileLoader(
        "ltvm_cli_results", str(REPO / "ltvm")
    )
    spec = importlib.util.spec_from_loader(loader.name, loader)
    assert spec is not None
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


@pytest.fixture
def qdir(tmp_path: Path) -> Path:
    """Two suites; sanity's 2 crashed a server and passed on a retry."""
    nodes = ["cl1-c1", "cl1-oss1"]
    a = Attempt(tmp_path / "jobs/sanity", "s1", nodes)
    a.test("1", "FAIL", "not today")
    a.start_test("2")
    a.crash("cl1-oss1")
    a.write()
    failure = tmp_path / "jobs/sanity/failure"
    failure.mkdir()
    (failure / "debug_log.cl1-c1.log.gz").write_bytes(
        gzip.compress(b"00000100:1\n00000100:2 evicting\n")
    )
    b = Attempt(tmp_path / "jobs/sanity.retry", "s2", nodes)
    b.test("2")
    b.finish()
    b.write()
    c = Attempt(tmp_path / "jobs/pfl", "s3", ["q9"], "sanity-pfl")
    c.test("1")
    c.finish()
    c.write()
    queue(
        tmp_path,
        [
            job(
                "sanity",
                ["1", "2"],
                [
                    attempt(a, tmp_path, "crash", rebooted=["cl1-oss1"]),
                    attempt(b, tmp_path, "done", 2),
                ],
            ),
            job(
                "pfl",
                ["1"],
                [attempt(c, tmp_path, "done")],
                suite="sanity-pfl",
                tag="sanity-pfl",
            ),
        ],
    )
    return tmp_path


class TestCommands:
    def _run(
        self,
        ltvm: Any,
        capsys: pytest.CaptureFixture[str],
        *argv: Any,
        rc: int = 0,
    ) -> str:
        args = ltvm.build_parser().parse_args(["suite", *map(str, argv)])
        assert args.func(args) == rc
        cap = capsys.readouterr()
        return cap.err if rc else cap.out

    def test_results(
        self, ltvm: Any, qdir: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        got = json.loads(self._run(ltvm, capsys, "results", qdir))
        assert got["session"]["status"] == "FAIL"
        assert [(s["id"], s["status"]) for s in got["test_sets"]] == [
            ("sanity", "FAIL"),
            ("sanity-pfl", "PASS"),
        ]
        (failed,) = got["failures"]
        assert (failed["test_set"], failed["name"]) == ("sanity", "test_1")
        assert failed["error"] == "not today" and failed["logs"]
        (crashed,) = got["superseded"]
        assert (crashed["name"], crashed["status"]) == ("test_2", "CRASH")
        assert got["crashes"][0]["function"] == "osd_trans_start"
        whole = json.loads(self._run(ltvm, capsys, "results", qdir, "--all"))
        assert whole["runs"] and whole["logs"]

    def test_logs_of_the_session_a_suite_and_a_subtest(
        self, ltvm: Any, qdir: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        def logs(*argv: Any) -> list[dict[str, Any]]:
            out = json.loads(self._run(ltvm, capsys, "logs", qdir, *argv))
            return list(out["logs"])

        every = logs()
        assert "queue.log" in [x["id"] for x in every]
        for x in every:
            assert (qdir / x["path"]).stat().st_size == x["size"]
        assert len({x["id"] for x in every}) == len(every)
        assert {x["run"] for x in logs("sanity-pfl")} == {"s3"}
        assert [x["node"] for x in logs("sanity", "--kind", "console")] == [
            "cl1-c1",
            "cl1-oss1",
        ] * 2
        mine = logs("sanity", "2", "--node", "cl1-oss1")
        assert [(x["kind"], x["status"], x["final"]) for x in mine] == [
            ("console", "CRASH", False),
            ("console", "PASS", True),
        ]
        assert logs("sanity", "test_2", "--node", "cl1-oss1") == mine
        assert logs("sanity", "2", "--run", "s2", "--node", "cl1-oss1") == [
            mine[1]
        ]

    def test_printing(
        self, ltvm: Any, qdir: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        crash = ("logs", qdir, "sanity", "2", "--run", "s1", "--print")
        one = self._run(
            ltvm, capsys, *crash, "--node", "cl1-oss1", "--kind", "console"
        )
        assert one.startswith("[") and "ASSERTION(" in one
        assert "sanity test 1:" not in one
        both = self._run(ltvm, capsys, *crash, "--kind", "console")
        assert both.count("==> jobs/sanity/console.cl1-") == 2
        lines = self._run(
            ltvm, capsys, *crash, "--node", "cl1-oss1", "--grep", "lbug"
        ).splitlines()
        assert len(lines) == 3 and all("bug" in x.lower() for x in lines)
        # A compressed one is read as its text.
        text = self._run(
            ltvm,
            capsys,
            "logs",
            qdir,
            "--id",
            "jobs/sanity/failure/debug_log.cl1-c1.log.gz",
            "--print",
        )
        assert text == "00000100:1\n00000100:2 evicting\n"

    def test_a_dump_is_not_searched_unless_asked(
        self, ltvm: Any, qdir: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        (core,) = qdir.rglob("vmcore")

        def lines(*argv: str) -> int:
            out = self._run(
                ltvm, capsys, "logs", qdir, "--grep", "^kdump", *argv
            )
            return int(json.loads(out)["matched"])

        assert lines() == 0
        assert lines("--kind", "vmcore") == 1
        assert lines("--id", core.relative_to(qdir).as_posix()) == 1

    @pytest.mark.parametrize(
        "argv", [["results"], ["logs"], ["logs", "--print"]]
    )
    def test_a_reader_that_leaves_is_no_error(
        self,
        ltvm: Any,
        qdir: Path,
        monkeypatch: pytest.MonkeyPatch,
        argv: list[str],
    ) -> None:
        args = ltvm.build_parser().parse_args(
            ["suite", argv[0], str(qdir), *argv[1:]]
        )
        read, write = os.pipe()
        os.close(read)
        with open(write, "w") as out, monkeypatch.context() as mp:
            mp.setattr(sys, "stdout", out)
            assert args.func(args) == 0

    def test_by_the_id_of_a_cut(
        self, ltvm: Any, qdir: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        brief = json.loads(self._run(ltvm, capsys, "results", qdir))
        for log in brief["failures"][0]["logs"]:
            if log.get("ranges") == []:
                continue
            text = self._run(
                ltvm, capsys, "logs", qdir, "--id", log["id"], "--print"
            )
            assert len(text.encode()) == log["size"] > 0

    def test_grep(
        self, ltvm: Any, qdir: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        got = json.loads(
            self._run(
                ltvm,
                capsys,
                "logs",
                qdir,
                "--kind",
                "debug_log",
                "--kind",
                "console",
                "--grep",
                r"EVICTING\|osd_trans_start.*LBUG",
            )
        )
        assert got["matched"] == len(got["matches"]) == 2
        assert {m["node"] for m in got["matches"]} == {"cl1-c1", "cl1-oss1"}
        m = next(m for m in got["matches"] if "evicting" in m["text"])
        assert m["line"] == 2 and m["id"].endswith("debug_log.cl1-c1.log.gz")
        assert len(got["searched"]) > 5

    @pytest.mark.parametrize(
        "argv,rc,said",
        [
            (["results", "NONE"], 2, "not a directory"),
            (["logs", "Q", "sanityn"], 2, "there is sanity, sanity-pfl"),
            (["logs", "Q", "sanity", "99"], 2, "no subtest '99' in sanity"),
            (["logs", "Q", "--id", "x"], 2, "no log 'x'"),
            (["logs", "Q", "--node", "x", "--print"], 2, "no log matches"),
            (["logs", "Q", "--grep", "("], 1, "--grep '('"),
        ],
    )
    def test_what_is_not_there(
        self,
        ltvm: Any,
        qdir: Path,
        capsys: pytest.CaptureFixture[str],
        argv: list[str],
        rc: int,
        said: str,
    ) -> None:
        argv = [str(qdir) if a == "Q" else a for a in argv]
        err = self._run(ltvm, capsys, *argv, rc=rc)
        assert said in json.loads(err)["error"]

    def test_completion(self, qdir: Path) -> None:
        args = argparse.Namespace(dir=str(qdir), suite="sanity")
        assert completion.complete_log_suites(parsed_args=args) == [
            "sanity",
            "sanity-pfl",
        ]
        assert set(completion.complete_log_subtests(parsed_args=args)) == {
            "1",
            "2",
        }
        assert "debug_log" in completion.complete_log_kinds(parsed_args=args)
        assert completion.complete_log_nodes(parsed_args=args) == [
            "cl1-c1",
            "cl1-oss1",
            "q9",
        ]
        args = argparse.Namespace(dir=None)
        assert completion.complete_log_suites(parsed_args=args) == []


class TestQueueWritesIt:
    def test_when_it_ends_and_not_before(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        (tmp_path / "results.json").write_text("{}")
        ops = FakeOps({"sanity": [_pass(["1"])]})
        q = _queue(tmp_path, [_job("sanity", ["1"], 60)], ops, max_vms=1)
        there: list[bool] = []
        real = q.run

        def run() -> None:
            there.append((tmp_path / "results.json").exists())
            real()

        monkeypatch.setattr(q, "run", run)
        held = open(tmp_path / queue_base.LOCK, "a")
        assert queue_command._run_held(q, held) == 0
        doc = json.loads((tmp_path / "results.json").read_text())
        assert there == [False]
        assert doc["session"]["status"] == "PASS"
        assert doc["session"]["counts"] == {"PASS": 1}

    def test_the_option_is_kept_and_can_be_added(
        self, ltvm: Any, tmp_path: Path
    ) -> None:
        parse = ltvm.build_parser().parse_args
        cfg: dict[str, Any] = {"full_results": True}
        args = parse(["suite", "queue", "--resume", "x"])
        queue_command.change_resumed(args, cfg)
        assert cfg["full_results"] is True
        cfg = {}
        args = parse(["suite", "queue", "--resume", "x", "--full-results"])
        queue_command.change_resumed(args, cfg)
        assert cfg["full_results"] is True


class TestRunWritesIt:
    """suite_run.finish_results, the last step of `suite run --wait` and
    `suite collect`."""

    @pytest.fixture
    def target(self) -> suite_run.SuiteTarget:
        vm = VMInfo("co1-single", ip="10.0.0.5", os_id="rocky9")
        vm.save()
        vm.log_path.parent.mkdir(parents=True, exist_ok=True)
        vm.log_path.write_text("before\n")
        return suite_run.SuiteTarget(
            "co1-single", "vm", "co1-single", ["co1-single"]
        )

    @pytest.fixture
    def captured(self, monkeypatch: pytest.MonkeyPatch) -> list[bool]:
        out: list[bool] = []
        monkeypatch.setattr(
            failure_capture,
            "capture",
            lambda t, run_id, dest, *, stuck, rebooted: out.append(stuck),
        )
        return out

    def _run(self, root: Path, status: str = "PASS") -> Attempt:
        a = Attempt(root, "sanity-1", ["co1-single"])
        a.test("1", status, "bad" if status == "FAIL" else "")
        a.finish(status, int(status == "FAIL"))
        a.write(consoles=False)
        return a

    @pytest.mark.parametrize("full", [False, True])
    def test_a_failed_run(
        self,
        tmp_path: Path,
        target: suite_run.SuiteTarget,
        captured: list[bool],
        full: bool,
    ) -> None:
        marks = run_console.mark(target.nodes)
        a = self._run(tmp_path, "FAIL")
        with open(VMInfo.load("co1-single").log_path, "a") as f:
            f.write(a.consoles["co1-single"])
        status = suite_run.RunStatus("sanity-1", "done", rc=1)
        summary = suite_run.summarize(tmp_path)
        why = suite_run.fail_reasons(status, summary)
        assert why == ["exit status 1", "a subtest failed"]
        suite_run.finish_results(target, status, tmp_path, full, marks, why)
        doc = json.loads((tmp_path / "results.json").read_text())
        assert doc["session"]["status"] == "FAIL"
        assert doc["session"]["fail_reasons"] == why
        t = doc["test_sets"][0]["subtests"][0]
        (console,) = [x for x in t["logs"] if x["kind"] == "console"]
        text = b"".join(suite_results.read_log(tmp_path, console))
        assert b"sanity test 1:" in text and b"before" not in text
        assert captured == ([False] if full else [])
        assert suite_results.load(tmp_path) == doc

    def test_a_passing_run_needs_no_more(
        self,
        tmp_path: Path,
        target: suite_run.SuiteTarget,
        captured: list[bool],
    ) -> None:
        self._run(tmp_path)
        status = suite_run.RunStatus("sanity-1", "done", rc=0)
        assert not suite_run.fail_reasons(status, suite_run.summarize(tmp_path))
        suite_run.finish_results(target, status, tmp_path, True, None, [])
        assert captured == []
        doc = json.loads((tmp_path / "results.json").read_text())
        assert doc["session"]["status"] == "PASS"

    @pytest.mark.parametrize(
        "state,rebooted,session,subtest",
        [
            ("running", [], "RUNNING", "RUNNING"),
            ("timeout", [], "FAIL", "TIMEOUT"),
            ("died", ["co1-single"], "FAIL", "CRASH"),
            ("lost", [], "FAIL", "ABORT"),
        ],
    )
    def test_one_that_has_not_ended(
        self,
        tmp_path: Path,
        target: suite_run.SuiteTarget,
        captured: list[bool],
        state: str,
        rebooted: list[str],
        session: str,
        subtest: str,
    ) -> None:
        a = Attempt(tmp_path, "sanity-1", ["co1-single"])
        a.start_test("1")
        a.write(consoles=False)
        status = suite_run.RunStatus("sanity-1", state, rebooted=rebooted)
        why = [] if state == "running" else [state]
        suite_run.finish_results(target, status, tmp_path, True, None, why)
        assert captured == [True]
        doc = json.loads((tmp_path / "results.json").read_text())
        assert doc["session"]["status"] == session
        assert doc["test_sets"][0]["subtests"][0]["status"] == subtest

    def test_the_option_needs_wait(self) -> None:
        with pytest.raises(SystemExit):
            suite_run.cmd_suite_run(
                argparse.Namespace(
                    suite="sanity", timeout=None, wait=False, full_results=True
                )
            )


@pytest.mark.parametrize(
    "state,rc,failures,unfinished",
    [
        ("done", 0, [], []),
        ("done", 1, [], []),
        ("done", 0, [1], []),
        ("done", 0, [], [1]),
        ("died", None, [], []),
    ],
)
def test_there_is_a_reason_exactly_when_the_run_failed(
    state: str, rc: int | None, failures: list, unfinished: list
) -> None:
    status = suite_run.RunStatus("r", state, rc=rc)
    summary = {"failures": failures, "unfinished": unfinished}
    assert bool(suite_run.fail_reasons(status, summary)) == suite_run.failed(
        status, summary
    )
