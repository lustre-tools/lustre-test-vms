"""The results document (suite_results) of queues and runs as they are
left on disk."""

from __future__ import annotations

import gzip
import json
import os
import shutil
from pathlib import Path
from typing import Any

import pytest

from ltvm_pkg import failure_capture, log_cuts, suite_results
from tests.results_fixture import (
    EPOCH,
    LBUG,
    Attempt,
    agrees,
    attempt,
    job,
    queue,
    text_of,
)


def by_name(doc: dict[str, Any], i: int = 0) -> dict[str, dict[str, Any]]:
    """The final subtests of a test set."""
    return {
        t["name"].removeprefix("test_"): t
        for t in doc["test_sets"][i]["subtests"]
        if t["final"]
    }


def log_of(t: dict[str, Any], kind: str, node: str) -> dict[str, Any]:
    (log,) = [x for x in t["logs"] if (x["kind"], x["node"]) == (kind, node)]
    return log


class TestQueue:
    def test_one_suite_of_two_jobs_and_a_retry(self, tmp_path: Path) -> None:
        a = Attempt(tmp_path / "jobs/sanity.1of2", "s1", ["q1"])
        a.step("setup")
        a.test("0a")
        a.test("1", "FAIL", "it's not 7")
        a.excluded("2")
        a.step("cleanup")
        a.finish("FAIL", 1)
        a.write()
        hung = Attempt(tmp_path / "jobs/sanity.2of2", "s2", ["q2"])
        hung.step("setup")
        hung.test("3")
        hung.start_test("4")
        hung.write()
        again = Attempt(tmp_path / "jobs/sanity.2of2.retry", "s2b", ["q3"])
        again.test("5", "SKIP", "needs >= 3 MDTs")
        again.finish()
        again.write()
        queue(
            tmp_path,
            [
                job(
                    "sanity.1of2",
                    ["0a", "1", "2"],
                    [attempt(a, tmp_path, "done")],
                ),
                job(
                    "sanity.2of2",
                    ["3", "4", "5"],
                    [
                        attempt(hung, tmp_path, "timeout"),
                        attempt(again, tmp_path, "done", 2),
                    ],
                ),
            ],
        )
        doc = suite_results.document(tmp_path)
        assert doc["schema"] == "ltvm-results/1"
        (sanity,) = doc["test_sets"]
        assert sanity["name"] == "sanity" and sanity["status"] == "FAIL"
        assert sanity["runs"] == ["s1", "s2", "s2b"]
        assert sanity["counts"] == {
            "PASS": 2,
            "FAIL": 1,
            "SKIP": 2,
            "TIMEOUT": 1,
        }
        assert doc["session"]["counts"] == sanity["counts"]
        assert [t["name"] for t in sanity["subtests"]] == [
            "test_setup",
            "test_0a",
            "test_1",
            "test_2",
            "test_cleanup",
            "test_setup",
            "test_3",
            "test_4",
            "test_5",
        ]
        agrees(tmp_path)
        tests = by_name(doc)
        failed = tests["1"]
        assert failed["error"] == "it's not 7" and failed["return_code"] == 1
        assert failed["started"] == EPOCH + 3 and failed["run"] == "s1"
        assert sorted(x["kind"] for x in failed["logs"]) == [
            "console",
            "debug_log",
            "dmesg",
            "suite_log",
            "test_log",
        ]
        # Each log a consumer gets by path and ranges is this subtest's.
        for log in failed["logs"]:
            text = text_of(tmp_path, log)
            assert log["size"] == len(text) > 0
            assert " 1 " in text and "0a" not in text and "_2 " not in text
        assert (
            text_of(tmp_path, log_of(failed, "console", "q1"))
            .splitlines()[0]
            .startswith(
                "[   63.000001] Lustre: DEBUG MARKER: == sanity test 1:"
            )
        )
        # One left out by the run has the line that says so.
        (line,) = text_of(
            tmp_path, log_of(tests["2"], "console", "q1")
        ).splitlines()
        assert line.endswith("skipping excluded test 2")
        # The hung subtest's logs go to their end.
        console = log_of(tests["4"], "console", "q2")
        assert tests["4"]["status"] == "TIMEOUT" and console["open"] is True
        whole = (tmp_path / console["path"]).read_bytes().decode()
        assert whole.endswith(text_of(tmp_path, console))
        assert {r["id"]: r["verdict"] for r in doc["runs"]} == {
            "s1": "done",
            "s2": "timeout",
            "s2b": "done",
        }

    def test_a_server_crashed_and_the_rest_passed(self, tmp_path: Path) -> None:
        nodes = ["cl1-c1", "cl1-oss1"]
        a = Attempt(tmp_path / "jobs/sanity", "s1", nodes)
        a.test("1")
        a.start_test("2")
        a.crash("cl1-oss1")
        a.print("cl1-c1", "Lustre: lustre-OST0000: Connection was lost")
        a.write()
        b = Attempt(tmp_path / "jobs/sanity.retry", "s2", nodes)
        b.test("3")
        b.finish()
        b.write()
        queue(
            tmp_path,
            [
                job(
                    "sanity",
                    ["1", "2", "3"],
                    [
                        attempt(
                            a,
                            tmp_path,
                            "crash",
                            rebooted=["cl1-oss1"],
                            interrupted="2",
                        ),
                        attempt(b, tmp_path, "done", 2),
                    ],
                )
            ],
        )
        doc = suite_results.document(tmp_path)
        agrees(tmp_path)
        assert doc["session"]["status"] == "FAIL"
        assert doc["session"]["counts"] == {"PASS": 2, "CRASH": 1}
        assert doc["test_sets"][0]["errors"] == []
        first = by_name(doc)["2"]
        assert (first["status"], first["final"]) == ("CRASH", True)
        assert first["crashed"] == ["cl1-oss1"]
        server = text_of(tmp_path, log_of(first, "console", "cl1-oss1"))
        assert "ASSERTION( oh->ot_handle ) failed" in server
        assert "Linux version" in server and "test 1:" not in server
        client = text_of(tmp_path, log_of(first, "console", "cl1-c1"))
        assert client.splitlines()[-1].endswith("Connection was lost")
        crash = doc["runs"][0]["crashes"][0]
        assert crash["node"] == "cl1-oss1" and crash["kind"] == "assertion"
        assert crash["subtest"] == "test_2"
        assert first["error"] == crash["line"]
        assert crash["function"] == "osd_trans_start"
        assert crash["at"] == "osd_handler.c:1889"
        assert crash["line"].startswith("LustreError: 4411:0:(osd_handler.c")
        logs = {x["id"]: x for x in doc["logs"]}
        assert text_of(tmp_path, logs[crash["kernel_log"]]) == LBUG
        assert logs[crash["vmcore"]]["node"] == "cl1-oss1"
        assert not doc["runs"][0]["missing"] and not doc["runs"][1]["crashes"]
        roles = {n["name"]: n["roles"] for n in doc["runs"][0]["nodes"]}
        assert roles == {"cl1-c1": ["client"], "cl1-oss1": ["oss"]}
        node = doc["runs"][0]["nodes"][1]
        assert node["nids"] == ["192.168.101.3@tcp"]
        assert (node["distro"], node["arch"]) == ("Rocky 9.7", "x86_64")
        assert doc["session"]["lustre"]["builds"] == [
            {
                "version": "2.17.61_1_gabc",
                "commit": "abc",
                "roles": ["client", "oss"],
            }
        ]

    def test_a_subtest_passes_with_a_dead_server_and_the_next_hangs(
        self, tmp_path: Path
    ) -> None:
        nodes = ["cl1-c1", "cl1-oss1"]
        a = Attempt(tmp_path / "jobs/sanity", "s1", nodes)
        a.start_test("1")
        a.crash("cl1-oss1")
        a.mute.add("cl1-oss1")
        a.end_row("PASS", 9, 0, "")
        a.start_test("2")
        a.write()
        crashed = attempt(
            a, tmp_path, "crash", rebooted=["cl1-oss1"], interrupted="2"
        )
        queue(tmp_path, [job("sanity", ["1", "2"], [crashed])])
        doc = suite_results.document(tmp_path)
        agrees(tmp_path)
        first, second = by_name(doc)["1"], by_name(doc)["2"]
        assert (first["status"], second["status"]) == ("PASS", "CRASH")
        assert first["crashed"] == ["cl1-oss1"] and "crashed" not in second
        crash = doc["runs"][0]["crashes"][0]
        assert (crash["node"], crash["subtest"]) == ("cl1-oss1", "test_1")

    def test_results_lost_with_the_client(self, tmp_path: Path) -> None:
        """A client that crashes loses what it had not written: the
        console, which the host has, says which subtest it was in."""
        a = Attempt(tmp_path / "jobs/sanity", "s1", ["q1"])
        a.test("1")
        a.start_test("2")
        a.crash("q1")
        a.write(results=False)
        queue(
            tmp_path,
            [
                job(
                    "sanity",
                    ["1", "2", "3"],
                    [attempt(a, tmp_path, "crash", rebooted=["q1"])],
                    state="failed",
                )
            ],
        )
        doc = suite_results.document(tmp_path)
        agrees(tmp_path)
        assert {n: t["status"] for n, t in by_name(doc).items()} == {
            "1": "NOT_RUN",
            "2": "CRASH",
            "3": "NOT_RUN",
        }
        assert {
            "kind": "results",
            "why": "the run left none, or no copy of them",
        } in (doc["runs"][0]["missing"])
        assert doc["test_sets"][0]["errors"] == [
            {"run": "s1", "error": "job sanity ended with: crash"}
        ]

    def test_a_lost_node_that_panicked_is_a_crash(self, tmp_path: Path) -> None:
        """And one whose power the suite cut is not."""
        for name, off, status in (
            ("a", "", "CRASH"),
            ("b", "ltvm-power: off\n", "ABORT"),
        ):
            root = tmp_path / name
            a = Attempt(root / "jobs/sanity", "s1", ["q1", "q2"])
            a.start_test("2")
            a.print("q2", off + LBUG)
            a.write()
            queue(
                root,
                [
                    job(
                        "sanity",
                        ["2"],
                        [attempt(a, root, "lost", interrupted="2")],
                        state="failed",
                    )
                ],
            )
            doc = suite_results.document(root)
            agrees(root)
            (t,) = doc["test_sets"][0]["subtests"]
            assert t["status"] == status and t["final"]
            assert bool(doc["runs"][0]["crashes"]) == (status == "CRASH")

    def test_a_suite_that_skipped_itself(self, tmp_path: Path) -> None:
        a = Attempt(tmp_path / "jobs/lnet", "s1", ["q1"], "lnet-selftest")
        a.finish("SKIP")
        a.write()
        queue(
            tmp_path,
            [
                job(
                    "lnet",
                    ["smoke"],
                    [attempt(a, tmp_path, "skip")],
                    suite="lnet-selftest",
                    tag="lnet-selftest",
                )
            ],
        )
        doc = suite_results.document(tmp_path)
        agrees(tmp_path)
        assert doc["test_sets"][0]["status"] == "SKIP"
        assert doc["test_sets"][0]["subtests"] == []
        assert doc["session"]["status"] == "PASS"

    def test_a_suite_inside_a_subtest(self, tmp_path: Path) -> None:
        """A job of sanity-compr's sanity: the inner suite is a set of
        its own, and the subtest that ran it one of the outer's."""
        a = Attempt(tmp_path / "jobs/c1", "s1", ["q1"], "sanity-compr")
        a.step("setup")
        a.start_test("sanity")
        a.test("0a", suite="sanity")
        a.test("1", "FAIL", "bad", suite="sanity")
        a.end_row("PASS", 9)
        a.step("cleanup")
        a.finish()
        a.write()
        queue(
            tmp_path,
            [
                job(
                    "c1",
                    ["0a", "1"],
                    [attempt(a, tmp_path, "done")],
                    tag="sanity-compr/sanity",
                    outer={"suite": "sanity-compr", "subtest": "sanity"},
                )
            ],
        )
        doc = suite_results.document(tmp_path)
        agrees(tmp_path)
        inner, outer = doc["test_sets"]
        assert inner["name"] == "sanity-compr/sanity"
        assert outer["name"] == "sanity-compr"
        (ran,) = outer["subtests"]
        assert ran["name"] == "test_sanity" and ran["status"] == "FAIL"
        assert ran["inner_test_set"] == inner["id"]
        failed = by_name(doc)["1"]
        text = text_of(tmp_path, log_of(failed, "console", "q1"))
        assert "sanity test 1:" in text and "0a" not in text
        assert "cleanup" not in text
        assert log_of(failed, "test_log", "q1")["name"].startswith(
            "sanity.test_1."
        )

    def test_iterations_have_cuts_of_their_own(self, tmp_path: Path) -> None:
        a = Attempt(tmp_path / "jobs/sanity", "s1", ["q1"])
        a.test("7")
        a.test("7")
        a.test("7", "FAIL", "third")
        a.finish("FAIL", 1)
        a.write()
        queue(tmp_path, [job("sanity", ["7"], [attempt(a, tmp_path, "done")])])
        doc = suite_results.document(tmp_path)
        agrees(tmp_path)
        rows = doc["test_sets"][0]["subtests"]
        assert [(t["iteration"], t["status"], t["final"]) for t in rows] == [
            (1, "PASS", False),
            (2, "PASS", False),
            (3, "FAIL", True),
        ]
        for kind in ("console", "suite_log", "test_log"):
            texts = [text_of(tmp_path, log_of(t, kind, "q1")) for t in rows]
            assert "repeat" not in texts[0]
            assert "(repeat 2/3" in texts[1] and "(repeat 3" not in texts[1]
            assert "(repeat 3/3" in texts[2] and "(repeat 2" not in texts[2]
        assert len({x["id"] for t in rows for x in t["logs"]}) == 3 * 3 + 2

    def test_a_console_without_markers_says_so(self, tmp_path: Path) -> None:
        """A node booted with loglevel=4, say."""
        a = Attempt(tmp_path / "jobs/sanity", "s1", ["q1", "q2"])
        a.mute.add("q2")
        a.test("1", "FAIL", "x")
        a.finish("FAIL", 1)
        a.write()
        queue(tmp_path, [job("sanity", ["1"], [attempt(a, tmp_path, "done")])])
        t = by_name(suite_results.document(tmp_path))["1"]
        quiet = log_of(t, "console", "q2")
        assert quiet["ranges"] == [] and quiet["size"] == 0
        assert quiet["why"] == "the node printed no line for this subtest"
        assert log_of(t, "console", "q1")["ranges"]
        # A file of its own the node did leave is found all the same.
        assert log_of(t, "dmesg", "q2")["size"]

    def test_what_a_console_lacks_is_said(self, tmp_path: Path) -> None:
        a = Attempt(tmp_path / "jobs/sanity", "s1", ["q1", "q2", "q3"])
        a.test("1")
        a.test("2")
        a.finish()
        a.write()
        dest = tmp_path / "jobs/sanity"
        rec = json.loads((dest / "console.json").read_text())
        text = (dest / "console.q1.log").read_text()
        rec["nodes"]["q1"] |= {"left_out": 99, "gap_at": text.index("1 does")}
        rec["nodes"]["q2"]["restarted"] = True
        rec["nodes"]["q3"] = {"error": "VM 'q3' not found"}
        (dest / "console.q3.log").unlink()
        (dest / "console.json").write_text(json.dumps(rec))
        queue(
            tmp_path,
            [job("sanity", ["1", "2"], [attempt(a, tmp_path, "done")])],
        )
        doc = suite_results.document(tmp_path)
        tests = by_name(doc)
        assert log_of(tests["1"], "console", "q1")["left_out"] == 99
        assert "left_out" not in log_of(tests["2"], "console", "q1")
        files = {x["name"]: x for x in doc["logs"]}
        assert files["console.q1.log"]["left_out"] == 99
        assert files["console.q2.log"]["restarted"] is True
        assert doc["runs"][0]["missing"] == [
            {"kind": "console", "node": "q3", "why": "VM 'q3' not found"}
        ]

    def test_fork_hostnames_are_the_nodes(self, tmp_path: Path) -> None:
        a = Attempt(
            tmp_path / "jobs/sanity", "s1", ["q7"], hosts={"q7": "tmpl-1"}
        )
        a.test("1", "FAIL", "x")
        a.finish("FAIL", 1)
        a.write()
        queue(tmp_path, [job("sanity", ["1"], [attempt(a, tmp_path, "done")])])
        doc = suite_results.document(tmp_path)
        t = by_name(doc)["1"]
        assert {x["node"] for x in t["logs"]} == {"q7"}
        assert doc["runs"][0]["nodes"][0]["hostname"] == "tmpl-1"

    def test_while_it_runs_and_after_its_runner_died(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        a = Attempt(tmp_path / "jobs/a", "s1", ["q1"])
        a.test("1", "FAIL", "x")
        a.finish("FAIL", 1)
        a.write()
        going = {**attempt(a, tmp_path, None), "run_id": "s2", "dest": "jobs/b"}
        jobs = [
            job("a", ["1"], [attempt(a, tmp_path, "done")]),
            job("b", ["2", "3"], [going], state="running"),
            job("c", ["4"], [], state="pending"),
            # taken by a worker that still makes its machine
            job("d", ["5"], [], state="running"),
        ]
        queue(tmp_path, jobs, finished=None)
        monkeypatch.setattr(
            suite_results.queue_base, "runner_alive", lambda q: True
        )
        doc = suite_results.document(tmp_path)
        assert doc["session"]["status"] == "RUNNING"
        assert doc["session"]["ended"] is None
        assert doc["test_sets"][0]["status"] == "RUNNING"
        assert doc["test_sets"][0]["counts"] == {"FAIL": 1, "PENDING": 4}
        assert doc["test_sets"][0]["errors"] == []
        assert [r["verdict"] for r in doc["runs"]] == ["done", None]
        assert doc["runs"][1]["missing"] == []
        monkeypatch.undo()
        doc = suite_results.document(tmp_path)
        assert doc["session"]["status"] == "UNFINISHED"
        assert doc["test_sets"][0]["status"] == "UNFINISHED"

    def test_results_that_could_not_be_collected(self, tmp_path: Path) -> None:
        a = Attempt(tmp_path / "jobs/sanity", "s1", ["q1"])
        a.write()
        att = attempt(
            a,
            tmp_path,
            "collection-rejected",
            uncollected_failure=True,
            collection_error="destination contains timewarp results",
            rc=1,
        )
        att["diagnostics"] = att.pop("dest")
        queue(tmp_path, [job("sanity", None, [att], state="failed")])
        doc = suite_results.document(tmp_path)
        assert doc["session"]["status"] == "FAIL"
        assert (
            "could not be collected"
            in doc["test_sets"][0]["errors"][0]["error"]
        )
        assert {
            "kind": "results",
            "why": "destination contains timewarp results",
        } in doc["runs"][0]["missing"]

    def test_subtests_left_out_before_the_run(self, tmp_path: Path) -> None:
        a = Attempt(tmp_path / "jobs/sanity", "s1", ["q1"])
        a.test("1")
        a.finish()
        a.write()
        state = queue(
            tmp_path, [job("sanity", ["1"], [attempt(a, tmp_path, "done")])]
        )
        state["config"]["header_exclusions"] = [
            {
                "suite": "sanity",
                "subtest": "9",
                "status": "SKIP",
                "reason": "needs zfs",
                "tag": "sanity",
                "shape": "single",
            }
        ]
        (tmp_path / "queue.json").write_text(json.dumps(state))
        doc = suite_results.document(tmp_path)
        agrees(tmp_path)
        assert by_name(doc)["9"]["error"] == "needs zfs"
        assert by_name(doc)["9"]["run"] is None


class TestCaptured:
    """What --full-results saved, and what it could not."""

    def _run(self, tmp_path: Path) -> Path:
        a = Attempt(tmp_path / "jobs/s", "s1", ["cl1-c1", "cl1-oss1"])
        a.test("1", "FAIL", "bad")
        a.finish("FAIL", 1)
        a.write()
        # Without the option these stay in the guest.
        for log in a.dest.rglob("*.debug_log.*"):
            log.unlink()
        queue(
            tmp_path,
            [job("s", ["1"], [attempt(a, tmp_path, "done", rc=1)])],
        )
        return a.dest

    def test_not_asked_for(self, tmp_path: Path) -> None:
        self._run(tmp_path)
        (run,) = suite_results.document(tmp_path)["runs"]
        assert run["missing"] == [
            {"kind": "debug_log", "why": "not asked for (--full-results)"}
        ]

    def test_the_logs_and_the_gaps(self, tmp_path: Path) -> None:
        dest = self._run(tmp_path)
        (log,) = dest.rglob("sanity.test_1.test_log.*")
        name = "sanity.test_1.debug_log.cl1-oss1.1798690801.log.gz"
        (log.parent / name).write_bytes(gzip.compress(b"00000100:2\n"))
        (dest / "failure").mkdir()
        text = os.urandom(1 << 21).hex().encode()
        cut = gzip.compress(text)
        tasks = dest / "failure/tasks.cl1-oss1.log.gz"
        tasks.write_bytes(cut[: len(cut) // 2])
        gap = {"kind": "tasks", "node": "cl1-c1", "why": "no answer in 60s"}
        (dest / "failure.json").write_text(
            json.dumps({"files": [], "missing": [gap], "seconds": 9})
        )
        doc = suite_results.document(tmp_path)
        assert doc["runs"][0]["missing"] == [gap]
        (saved,) = [x for x in doc["logs"] if x["kind"] == "tasks"]
        assert saved["node"] == "cl1-oss1"
        # One cut short is read as far as it goes.
        got = b"".join(suite_results.read_log(tmp_path, saved))
        assert text.startswith(got) and len(got) > len(text) // 3
        (t,) = doc["test_sets"][0]["subtests"]
        (dk,) = [x for x in t["logs"] if x["kind"] == "debug_log"]
        assert (dk["node"], dk["name"]) == ("cl1-oss1", name)


class TestRun:
    """The directory `suite run --wait` or `suite collect` leaves."""

    def test_its_results(self, tmp_path: Path) -> None:
        root = tmp_path / "r"
        a = Attempt(root, "sanity-1", ["co1-single"])
        a.step("setup")
        a.test("1", "FAIL", "x")
        a.finish("FAIL", 1)
        a.write()
        suite_results.note_status(
            root,
            run_id="sanity-1",
            target="co1-single",
            state="done",
            rc=1,
            ended=EPOCH + 60,
            fail_reasons=["a subtest failed"],
        )
        doc = suite_results.document(root)
        s = doc["session"]
        assert (s["kind"], s["id"], s["status"]) == ("run", "sanity-1", "FAIL")
        assert s["target"] == "rocky9" and s["fstype"] == "ldiskfs"
        assert s["ended"] == EPOCH + 60 and s["started"] == EPOCH
        assert doc["test_sets"][0]["counts"] == {"FAIL": 1}
        assert doc["test_sets"][0]["env"] == []
        t = by_name(doc)["1"]
        assert "test 1:" in text_of(root, log_of(t, "console", "co1-single"))

    @pytest.mark.parametrize(
        "state,rebooted,status",
        [("died", ["co1-single"], "CRASH"), ("lost", [], "ABORT")],
    )
    def test_one_that_did_not_end(
        self, tmp_path: Path, state: str, rebooted: list[str], status: str
    ) -> None:
        a = Attempt(tmp_path, "sanity-1", ["co1-single"])
        a.start_test("1")
        a.write()
        suite_results.note_status(
            tmp_path,
            run_id="sanity-1",
            state=state,
            rebooted=rebooted,
            fail_reasons=[state],
            ended=EPOCH,
        )
        doc = suite_results.document(tmp_path)
        assert by_name(doc)["1"]["status"] == status
        assert doc["session"]["status"] == "FAIL"

    def test_requested_subtests_it_never_reached(self, tmp_path: Path) -> None:
        a = Attempt(tmp_path, "sanity-1", ["co1-single"])
        a.test("1")
        a.finish()
        a.write()
        (tmp_path / "requested.json").write_text(
            json.dumps(
                {
                    "suite": "sanity",
                    "only": "1 2",
                    "tests": ["1", "2"],
                    "unknown": [],
                }
            )
        )
        doc = suite_results.document(tmp_path)
        assert by_name(doc)["2"]["status"] == "NOT_RUN"

    def test_an_older_ltvms_results(self, tmp_path: Path) -> None:
        """Without the consoles, the status or the inputs."""
        a = Attempt(tmp_path, "sanity-1", ["co1-single"])
        a.test("1")
        a.finish()
        a.write(consoles=False)
        (tmp_path / "inputs.json").unlink()
        doc = suite_results.document(tmp_path)
        assert doc["session"]["status"] == "PASS"
        assert doc["test_sets"][0]["name"] == "sanity"
        assert doc["runs"][0]["missing"] == [
            {"kind": "console", "why": "no console was saved with this run"}
        ]

    def test_an_older_ltvms_run_that_lost_its_results(
        self, tmp_path: Path
    ) -> None:
        a = Attempt(tmp_path, "sanity-1", ["co1-single"])
        a.test("1")
        a.start_test("2")
        a.crash("co1-single")
        a.write(results=False)
        (tmp_path / "inputs.json").unlink()
        suite_results.note_status(tmp_path, run_id="sanity-1", state="crash")
        doc = suite_results.document(tmp_path)
        assert doc["test_sets"][0]["name"] == "sanity"
        assert by_name(doc)["2"]["status"] == "CRASH"

    def test_a_crash_in_a_later_round(self, tmp_path: Path) -> None:
        """Its results have the rounds that passed."""
        a = Attempt(tmp_path, "sanity-1", ["co1-single"])
        a.test("1")
        a.start_test("1")
        a.crash("co1-single")
        a.write()
        suite_results.note_status(
            tmp_path, run_id="sanity-1", state="crash", rebooted=["co1-single"]
        )
        doc = suite_results.document(tmp_path)
        assert [
            (t["name"], t["status"], t["final"])
            for t in doc["test_sets"][0]["subtests"]
        ] == [("test_1", "PASS", False), ("test_1", "CRASH", True)]

    def test_not_a_results_directory(self, tmp_path: Path) -> None:
        with pytest.raises(suite_results.NoResults, match="neither"):
            suite_results.document(tmp_path)
        with pytest.raises(suite_results.NoResults, match="not a directory"):
            suite_results.document(tmp_path / "none")


def test_the_documentation_names_every_status_and_kind() -> None:
    doc = Path(__file__).parent.parent / "docs/CI_RESULTS.md"
    text = doc.read_text()
    assert f'"{suite_results.SCHEMA}"' in text
    for name in (
        *suite_results.FAILED,
        *suite_results._KINDS.values(),
        *failure_capture.KINDS,
        failure_capture.OPTION,
    ):
        assert f"`{name}`" in text, name


class TestOnDisk:
    def _queue(self, root: Path) -> None:
        a = Attempt(root / "jobs/sanity", "s1", ["q1"])
        a.test("1", "FAIL", "x")
        a.finish("FAIL", 1)
        a.write()
        queue(root, [job("sanity", ["1"], [attempt(a, root, "done")])])

    def test_a_copy_elsewhere_reads_the_same(self, tmp_path: Path) -> None:
        here, there = tmp_path / "queue-1", tmp_path / "other" / "queue-1"
        here.mkdir()
        self._queue(here)
        doc = suite_results.write(here)
        assert doc is not None
        shutil.copytree(here, there)
        shutil.rmtree(here)
        assert suite_results.load(there) == doc
        (there / "results.json").unlink()
        again = suite_results.document(there)
        assert {**again, "generated": 0} == {**doc, "generated": 0}
        assert str(tmp_path) not in json.dumps(doc)
        log = log_of(by_name(doc)["1"], "console", "q1")
        text = b"".join(suite_results.read_log(there, log)).decode()
        assert text == text_of(there, log)

    def test_a_kept_document_of_a_queue_resumed_since(
        self, tmp_path: Path
    ) -> None:
        self._queue(tmp_path)
        suite_results.write(tmp_path)
        state = json.loads((tmp_path / "queue.json").read_text())
        state["finished"] = None
        (tmp_path / "queue.json").write_text(json.dumps(state))
        assert suite_results.load(tmp_path)["session"]["status"] == "UNFINISHED"

    def test_a_log_outside_the_directory_is_refused(
        self, tmp_path: Path
    ) -> None:
        with pytest.raises(suite_results.NoResults, match="outside"):
            list(suite_results.read_log(tmp_path, {"path": "../x"}))

    def test_a_failure_costs_only_the_document(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        self._queue(tmp_path)

        def broken(*a: Any, **kw: Any) -> None:
            raise RuntimeError("a bug")

        monkeypatch.setattr(log_cuts, "scan", broken)
        assert suite_results.write(tmp_path) is None
        assert "a bug" in capsys.readouterr().err
