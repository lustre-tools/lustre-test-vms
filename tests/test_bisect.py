"""ltvm bisect: judging runs, the rounds over fake hosts (builds and
queues simulated), resume, the git transfer and the CLI.  No VM, ssh or
build is touched."""

from __future__ import annotations

import argparse
import itertools
import json
import os
import shutil
import signal
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from ltvm_pkg import bisect as bi
from ltvm_pkg import bisect_hosts as bh
from ltvm_pkg import (
    mem_snapshot,
    queue_base,
    run_console,
    suite_run,
    suite_schedule,
)
from ltvm_pkg.bisect_search import FAIL, INFRA, MISSING, PASS, SKIP
from ltvm_pkg.queue_base import try_runner_lock
from ltvm_pkg.queue_job import Job
from tests.test_suite_plan import results_yml
from tests.test_suite_queue import FakeOps, _queue

# -- judging --------------------------------------------------------------


def _att(
    tmp: Path,
    verdict: str,
    rows: list[tuple[str, str, int]],
    unfinished: str | None = None,
    suite_status: str | None = "PASS",
    name: str = "a1",
    **extra: Any,
) -> dict[str, Any]:
    dest = tmp / "jobs" / name
    (dest / "logs").mkdir(parents=True)
    text = results_yml("sanity", rows, "now")
    if unfinished:
        text += (
            f"        -\n            name: test_{unfinished}\n"
            "            status: \n"
        )
    if suite_status:
        # The suite's own status, as auster writes it at the end.
        text = text.replace(
            "        submission: now\n",
            f"        submission: now\n        status: {suite_status}\n",
        )
    (dest / "logs" / "results.yml").write_text(text)
    return {"verdict": verdict, "dest": f"jobs/{name}", **extra}


def _crashed(
    tmp: Path,
    only: str,
    began: list[str],
    rows: list[tuple[str, str, int]],
    kind: str = "single",
    iterations: int = 1,
) -> dict[str, Any]:
    """A bisect's job through the queue itself, which judges it after a
    crash: *only* is its ONLY, *began* the markers on the client's console
    ("27a", or "sanityn 1" of another suite), *rows* the results that
    reached the guest's disk."""
    job = Job(
        id="a1",
        kind=kind,
        shape=kind,
        suite="sanity",
        tests=[only],
        only=[only],
        est=60,
        env=[f"ONLY_REPEAT={iterations}"] if iterations > 1 else [],
        max_attempts=1,
        bisect={"commit": "c0"},
    )
    ops = FakeOps({"a1": [{"verdict": "crash", "results": rows}]})

    def save_console(vm: str, dest: Path, *a: Any) -> None:
        # Where run_console puts them for a VM and for a cluster's nodes.
        nodes = [vm] if kind == "single" else [f"{vm}-mds1", f"{vm}-c1"]
        text = ""
        for i, mark in enumerate(began):
            suite, _, test = mark.rpartition(" ")
            text += (
                f"[  {i}.0] Lustre: DEBUG MARKER: == {suite or 'sanity'} "
                f"test {test}: x ==== 12:00:0{i} (180000000{i})\n"
            )
        for node in nodes:
            (dest / run_console.file_name(node)).write_text(text)

    ops.save_console = save_console  # type: ignore[method-assign]
    tmp.mkdir(exist_ok=True)
    _queue(tmp, [job], ops, max_vms=1, max_clusters=1).run()
    (judged,) = bi.judge_queue(tmp, [only], iterations=iterations)
    return judged


class TestACrashNoRowTellsOf:
    """results.yml gets a subtest's row when it ends, and the copy of a
    crashed guest's can be shorter still.  Seen on sanity 857."""

    @pytest.mark.parametrize("kind", ["single", "cluster"])
    @pytest.mark.parametrize("only", ["27a", "27", "20-30"])
    def test_in_the_subtest_is_a_failure(
        self, tmp_path: Path, kind: str, only: str
    ) -> None:
        r = _crashed(
            tmp_path, only, ["26", "27a"], [("setup", "PASS", 1)], kind
        )
        assert r["outcome"] == FAIL and r["crash"]
        assert r["why"] == "the guest crashed during 27a"

    def test_in_another_says_nothing_of_it(self, tmp_path: Path) -> None:
        r = _crashed(tmp_path, "27", ["27a", "28"], [("27a", "PASS", 1)])
        assert r["outcome"] == INFRA

    def test_after_the_subtest_ended(self, tmp_path: Path) -> None:
        # 857 passed; the guest crashed later, in the suite's cleanup.
        r = _crashed(tmp_path, "857", ["857"], [("857", "PASS", 1)])
        assert r["outcome"] == INFRA

    @pytest.mark.parametrize(
        ("began", "status", "iterations", "outcome"),
        [(3, "PASS", 5, FAIL), (2, "PASS", 5, FAIL)]
        # Its last round was over, and a skip has no other.
        + [(2, "PASS", 2, INFRA), (2, "SKIP", 5, INFRA)],
    )
    def test_in_a_later_round(
        self,
        tmp_path: Path,
        began: int,
        status: str,
        iterations: int,
        outcome: str,
    ) -> None:
        rows = [("1", "PASS", 1), ("1", status, 1)]
        r = _crashed(tmp_path, "1", ["1"] * began, rows, iterations=iterations)
        assert r["outcome"] == outcome

    def test_in_another_suite(self, tmp_path: Path) -> None:
        r = _crashed(tmp_path, "857", ["1", "sanityn 857"], [])
        assert r["outcome"] == INFRA


class TestJudge:
    def test_pass_on_the_decisive_subtest(self, tmp_path: Path) -> None:
        a = _att(tmp_path, "done", [("64d", "FAIL", 3), ("64e", "PASS", 2)])
        r = bi.judge_attempt(tmp_path, a, ["64e"])
        assert r["outcome"] == PASS

    def test_fail(self, tmp_path: Path) -> None:
        a = _att(tmp_path, "done", [("64d", "PASS", 3), ("64e", "FAIL", 2)])
        r = bi.judge_attempt(tmp_path, a, ["64d", "64e"])
        assert r["outcome"] == FAIL and "64e" in r["why"]

    def test_every_iteration_must_pass(self, tmp_path: Path) -> None:
        a = _att(tmp_path, "done", [("1", "PASS", 1)] * 3)
        assert bi.judge_attempt(tmp_path, a, ["1"])["outcome"] == PASS
        b = _att(
            tmp_path,
            "done",
            [("1", "PASS", 1), ("1", "FAIL", 1), ("1", "PASS", 1)],
            name="a2",
        )
        assert bi.judge_attempt(tmp_path, b, ["1"])["outcome"] == FAIL
        c = _att(
            tmp_path,
            "done",
            [("1", "PASS", 1), ("1", "SKIP", 0)],
            name="a3",
        )
        assert bi.judge_attempt(tmp_path, c, ["1"])["outcome"] == SKIP

    def test_a_crash_during_it_is_a_failure(self, tmp_path: Path) -> None:
        a = _att(tmp_path, "crash", [], unfinished="857", suite_status=None)
        r = bi.judge_attempt(tmp_path, a, ["857"])
        assert r["outcome"] == FAIL and r["crash"]
        h = _att(
            tmp_path,
            "timeout",
            [],
            unfinished="857",
            suite_status=None,
            name="h",
        )
        assert "hung" in bi.judge_attempt(tmp_path, h, ["857"])["why"]

    def test_a_crash_before_it_says_nothing(self, tmp_path: Path) -> None:
        a = _att(tmp_path, "crash", [], unfinished="51f", suite_status=None)
        assert bi.judge_attempt(tmp_path, a, ["857"])["outcome"] == INFRA

    def test_a_dead_run_says_nothing(self, tmp_path: Path) -> None:
        a = _att(tmp_path, "died", [], unfinished="857", suite_status=None)
        assert bi.judge_attempt(tmp_path, a, ["857"])["outcome"] == INFRA
        for v in ("lost", "launch-failed", "collection-failed", "vanished"):
            r = bi.judge_attempt(tmp_path, {"verdict": v, "dest": "x"}, ["1"])
            assert r["outcome"] == INFRA

    def test_skips(self, tmp_path: Path) -> None:
        a = _att(tmp_path, "done", [("24H", "SKIP", 0)])
        r = bi.judge_attempt(tmp_path, a, ["24H"])
        assert r["outcome"] == SKIP
        s = bi.judge_attempt(tmp_path, {"verdict": "skip", "dest": "x"}, ["1"])
        assert s["outcome"] == SKIP

    def test_one_of_two_skipped_is_not_a_pass(self, tmp_path: Path) -> None:
        a = _att(tmp_path, "done", [("1", "PASS", 1), ("2", "SKIP", 0)])
        assert bi.judge_attempt(tmp_path, a, ["1", "2"])["outcome"] == SKIP

    def test_missing(self, tmp_path: Path) -> None:
        a = _att(tmp_path, "done", [("1", "PASS", 1)])
        r = bi.judge_attempt(tmp_path, a, ["1", "999"])
        assert r["outcome"] == MISSING and "999" in r["why"]

    def test_nothing_ran_after_a_good_setup_is_missing(
        self, tmp_path: Path
    ) -> None:
        a = _att(tmp_path, "setup-fail", [("setup", "PASS", 9)])
        assert bi.judge_attempt(tmp_path, a, ["999"])["outcome"] == MISSING

    def test_a_failed_setup(self, tmp_path: Path) -> None:
        a = _att(tmp_path, "setup-fail", [("setup", "FAIL", 9)])
        assert bi.judge_attempt(tmp_path, a, ["1"])["outcome"] == INFRA
        r = bi.judge_attempt(tmp_path, a, ["1"], setup_fail_is_bad=True)
        assert r["outcome"] == FAIL

    def test_a_bare_number_needs_every_letter(self, tmp_path: Path) -> None:
        a = _att(tmp_path, "done", [("64a", "PASS", 1), ("64b", "SKIP", 0)])
        assert bi.judge_attempt(tmp_path, a, ["64"])["outcome"] == SKIP
        b = _att(
            tmp_path, "done", [("64a", "PASS", 1)], unfinished="64b", name="b"
        )
        assert bi.judge_attempt(tmp_path, b, ["64"])["outcome"] == INFRA

    def test_a_status_cut_short_is_not_a_failure(self, tmp_path: Path) -> None:
        a = _att(tmp_path, "done", [("setup", "PASS", 1)], unfinished="1")
        p = tmp_path / "jobs" / "a1" / "logs" / "results.yml"
        rows = [
            t
            for s in suite_run.parse_results(p.read_text())
            for t in s["subtests"]
            if t["name"] == "test_1"
        ]
        assert rows and rows[0]["status"] == ""
        r = bi.judge_attempt(tmp_path, a, ["1"])
        assert r["outcome"] == INFRA and "no status" in r["why"]

    def test_a_written_failure_outlives_a_died_run(
        self, tmp_path: Path
    ) -> None:
        # Test 1 failed, then the run died in test 2: the failure the
        # test wrote down, copied whole, stands.
        a = _att(
            tmp_path,
            "died",
            [("1", "FAIL", 1)],
            unfinished="2",
            suite_status=None,
            collected=True,
        )
        assert bi.judge_attempt(tmp_path, a, ["1"])["outcome"] == FAIL
        b = _att(
            tmp_path,
            "died",
            [("1", "FAIL", 1)],
            suite_status=None,
            collected=False,
            name="b",
        )
        assert bi.judge_attempt(tmp_path, b, ["1"])["outcome"] == INFRA

    def test_a_pass_needs_every_iteration(self, tmp_path: Path) -> None:
        a = _att(tmp_path, "done", [("1", "PASS", 1)])
        r = bi.judge_attempt(tmp_path, a, ["1"], iterations=5)
        assert r["outcome"] == INFRA and "1 of 5" in r["why"]
        b = _att(tmp_path, "done", [("1", "PASS", 1)] * 5, name="b")
        assert (
            bi.judge_attempt(tmp_path, b, ["1"], iterations=5)["outcome"]
            == PASS
        )

    def test_another_suite_is_not_evidence(self, tmp_path: Path) -> None:
        a = _att(tmp_path, "done", [("1", "FAIL", 1)])
        r = bi.judge_attempt(tmp_path, a, ["1"], suite="sanity-compr")
        assert r["outcome"] != FAIL
        assert (
            bi.judge_attempt(tmp_path, a, ["1"], suite="sanity")["outcome"]
            == FAIL
        )

    def test_an_old_failure_does_not_judge_a_failed_launch(
        self, tmp_path: Path
    ) -> None:
        # Left in the directory by an earlier attempt; this one never
        # collected anything.
        a = _att(tmp_path, "launch-failed", [("1", "FAIL", 1)])
        assert bi.judge_attempt(tmp_path, a, ["1"])["outcome"] == INFRA

    def test_a_suite_failing_with_no_failed_subtest(
        self, tmp_path: Path
    ) -> None:
        # The child exited after 64a: the suite failed, 64b never ran.
        a = _att(tmp_path, "done", [("64a", "PASS", 1)], suite_status="FAIL")
        assert bi.judge_attempt(tmp_path, a, ["64"])["outcome"] == INFRA

    def test_a_mount_failure_before_any_setup_row(self, tmp_path: Path) -> None:
        a = _att(tmp_path, "setup-fail", [], suite_status=None)
        assert bi.judge_attempt(tmp_path, a, ["1"])["outcome"] == INFRA
        r = bi.judge_attempt(tmp_path, a, ["1"], setup_fail_is_bad=True)
        assert r["outcome"] == FAIL

    def test_a_missing_script_is_infrastructure(self, tmp_path: Path) -> None:
        a = _att(tmp_path, "done", [("1", "SKIP", 0)])
        p = tmp_path / "jobs" / "a1" / "logs" / "results.yml"
        p.write_text(
            p.read_text().replace(
                "status: SKIP\n",
                f"status: SKIP\n            error: {bi.SCRIPT_MISSING}\n",
            )
        )
        assert bi.judge_attempt(tmp_path, a, ["1"])["outcome"] == INFRA

    def test_suite_name_drops_sh(self) -> None:
        assert bi.suite_name("sanity.sh") == "sanity"
        assert bi.suite_name("sanity") == "sanity"

    def test_a_pass_needs_the_suite_to_end(self, tmp_path: Path) -> None:
        a = _att(tmp_path, "done", [("1", "PASS", 1)], suite_status=None)
        assert bi.judge_attempt(tmp_path, a, ["1"])["outcome"] == INFRA

    def test_setup_fail_is_bad_needs_a_failed_setup(
        self, tmp_path: Path
    ) -> None:
        # Setup passed and test 1 never finished: not the commit's
        # failure, even with --setup-fail-is-bad.
        a = _att(
            tmp_path,
            "setup-fail",
            [("setup", "PASS", 1)],
            unfinished="1",
            suite_status=None,
        )
        r = bi.judge_attempt(tmp_path, a, ["1"], setup_fail_is_bad=True)
        assert r["outcome"] == INFRA

    def test_an_uncopied_crash_says_nothing(self, tmp_path: Path) -> None:
        a = _att(
            tmp_path,
            "timeout",
            [],
            unfinished="857",
            suite_status=None,
            collected=False,
        )
        assert bi.judge_attempt(tmp_path, a, ["857"])["outcome"] == INFRA

    def test_a_bare_number_takes_its_letters(self, tmp_path: Path) -> None:
        a = _att(tmp_path, "done", [("64a", "PASS", 1), ("64b", "FAIL", 1)])
        assert bi.judge_attempt(tmp_path, a, ["64"])["outcome"] == FAIL
        assert bi.matches("64b", "64") and not bi.matches("640", "64")
        assert not bi.matches("64b", "64a")

    def test_a_span_takes_the_subtests_in_it(self, tmp_path: Path) -> None:
        a = _att(
            tmp_path,
            "done",
            [("60a", "PASS", 3), ("65", "FAIL", 2)],
            suite_status="FAIL",
        )
        assert bi.judge_attempt(tmp_path, a, ["60-70"])["outcome"] == FAIL
        b = _att(
            tmp_path, "done", [("60a", "PASS", 3), ("70", "PASS", 2)], name="b"
        )
        assert bi.judge_attempt(tmp_path, b, ["60-70"])["outcome"] == PASS
        assert bi.judge_attempt(tmp_path, b, ["80-90"])["outcome"] == MISSING

    def test_exact_is_the_name_alone(self) -> None:
        assert bi.matches("64", "64", exact=True)
        assert not bi.matches("64b", "64", exact=True)

    def test_judge_queue(self, tmp_path: Path) -> None:
        a = _att(tmp_path, "done", [("1", "PASS", 1)])
        state = {
            "jobs": [
                {
                    "id": "j1",
                    "suite": "sanity",
                    "state": "done",
                    "attempts": [{"verdict": "evicted", "dest": "x"}, a],
                    "bisect": {"commit": "c1"},
                },
                {
                    "id": "j2",
                    "suite": "sanity",
                    "state": "pending",
                    "attempts": [],
                    "bisect": {"commit": "c2"},
                },
                {
                    "id": "other",
                    "suite": "sanity",
                    "state": "done",
                    "attempts": [a],
                },
            ]
        }
        (tmp_path / queue_base.STATE).write_text(json.dumps(state))
        out = bi.judge_queue(tmp_path, ["1"])
        assert [(r["commit"], r["outcome"]) for r in out] == [
            ("c1", PASS),
            ("c2", INFRA),
        ]


# -- the runner over fake hosts ------------------------------------------


def sha(i: int) -> str:
    return f"{i:040x}"


class Fake:
    """Builds and queues for a bisect: commit index >= first_bad fails;
    the indices in no_build do not build."""

    def __init__(self, n: int, first_bad: int) -> None:
        self.commits = [sha(i) for i in range(n)]
        self.first_bad = first_bad
        self.no_build: set[int] = set()
        self.trees: dict[str, str] = {}
        self.builds: list[tuple[str, str]] = []
        self.queues: list[str] = []
        self.removed: list[str] = []
        self.oracle = self.default_oracle

    def default_oracle(
        self, i: int, job: dict[str, Any]
    ) -> list[tuple[str, str, int]]:
        status = "FAIL" if i >= self.first_bad else "PASS"
        return [(t, status, 2) for t in job["only"]]

    def install(self, mp: pytest.MonkeyPatch) -> None:
        # The host's own rsync is not under test.
        mp.setattr(bh, "check_tools", lambda h: None)
        # Whether this host can take memory snapshots is not under test.
        mp.setattr(mem_snapshot, "host_problems", lambda: [])
        mp.setattr(bh.Git, "ensure", lambda g, shas: None)
        mp.setattr(
            bh.Git, "worktree", lambda g, p, s: self.trees.__setitem__(p, s)
        )
        mp.setattr(
            bh.Git, "remove_worktree", lambda g, p: self.removed.append(p)
        )
        mp.setattr(bh.Git, "holds", lambda g, p, s: self.trees.get(p) == s)
        mp.setattr(bh, "build", self.build)
        mp.setattr(bh, "start_queue", self.start_queue)
        mp.setattr(
            bh,
            "queue_state",
            lambda h, q: (
                "done" if (Path(q) / "summary.json").exists() else "dead"
            ),
        )

    def build(self, host: bh.Host, tree: str, log: Path, *a: Any, **k: Any):
        s = self.trees[tree]
        self.builds.append((host.name, s))
        if self.commits.index(s) in self.no_build:
            log.parent.mkdir(parents=True, exist_ok=True)
            log.write_text("llite/file.c:1:1: error: bad\n")
            return False, 2.0
        return True, 2.0

    def start_queue(self, host: bh.Host, qdir: str) -> None:
        self.queues.append(qdir)
        q = Path(qdir)
        state = json.loads((q / queue_base.STATE).read_text())
        for job in state["jobs"]:
            sha_ = job["bisect"]["commit"]
            tree = state["config"]["shapes"][job["shape"]]["lustre_tree"]
            assert self.trees[tree] == sha_
            i = self.commits.index(sha_)
            dest = q / "jobs" / job["id"] / "logs"
            dest.mkdir(parents=True)
            (dest / "results.yml").write_text(
                results_yml(job["suite"], self.oracle(i, job), "now")
                + "        status: PASS\n"
            )
            job["attempts"] = [{"verdict": "done", "dest": f"jobs/{job['id']}"}]
            job["state"] = "done"
        (q / queue_base.STATE).write_text(json.dumps(state))
        (q / "summary.json").write_text("{}")


def _args(tmp: Path, repo: Path, **kw: Any) -> argparse.Namespace:
    base = dict(
        lustre_tree=str(repo),
        good=None,
        bad=None,
        suite="sanity",
        only=["1"],
        judge=None,
        script=None,
        env=None,
        iterations=1,
        repeats=None,
        fail_rate=None,
        confidence=0.95,
        infra_retries=1,
        setup_fail_is_bad=False,
        ways=3,
        no_check_ends=False,
        os_target="rocky9",
        kernel=None,
        zfs=False,
        configure=None,
        shape=None,
        vcpus=None,
        mem=None,
        mdt_disks=None,
        ost_disks=None,
        disk_size=None,
        fresh_vm=False,
        slow=False,
        short_timeouts=False,
        real_nids=False,
        debug_logs=False,
        job_timeout=None,
        disk_floor=None,
        host=None,
        max_vms=2,
        prefix=None,
        dir=str(tmp / "bisect"),
        worktree_dir=str(tmp / "wt"),
        keep_worktrees=False,
        no_snapshots=False,
        dry_run=False,
        json=True,
    )
    base.update(kw)
    return argparse.Namespace(**base)


@pytest.fixture
def repo(tmp_path: Path) -> tuple[Path, list[str]]:
    """A git repository with 30 commits."""
    r = tmp_path / "repo"
    r.mkdir()
    env = {
        "GIT_AUTHOR_NAME": "t",
        "GIT_AUTHOR_EMAIL": "t@t",
        "GIT_COMMITTER_NAME": "t",
        "GIT_COMMITTER_EMAIL": "t@t",
        "HOME": str(tmp_path),
        "PATH": "/usr/bin:/bin",
    }
    subprocess.run(["git", "init", "-q", str(r)], check=True, env=env)
    for i in range(30):
        (r / "f").write_text(f"{i}\n")
        subprocess.run(["git", "-C", str(r), "add", "f"], check=True, env=env)
        subprocess.run(
            ["git", "-C", str(r), "commit", "-qm", f"c{i}"], check=True, env=env
        )
    out = subprocess.run(
        ["git", "-C", str(r), "rev-list", "--reverse", "HEAD"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.split()
    return r, out


@pytest.fixture
def fake(monkeypatch: pytest.MonkeyPatch, repo: tuple[Path, list[str]]) -> Fake:
    f = Fake(30, 17)
    f.commits = repo[1]
    f.install(monkeypatch)
    monkeypatch.setattr(bi.Bisect, "sleep", lambda self, s: None, raising=False)
    monkeypatch.setattr(bi.time, "sleep", lambda s: None)
    return f


def _report(tmp: Path) -> dict[str, Any]:
    return json.loads((tmp / "bisect" / bi.REPORT).read_text())


class TestRun:
    def test_finds_the_first_bad_commit(
        self,
        tmp_path: Path,
        repo: tuple[Path, list[str]],
        fake: Fake,
        capsys: Any,
    ) -> None:
        r, shas = repo
        rc = bi.cmd_bisect_commits(
            _args(tmp_path, r, good=shas[2], bad=shas[-1])
        )
        assert rc == bi.EXIT_OK
        rep = _report(tmp_path)
        assert rep["result"]["status"] == "found"
        assert rep["result"]["first_bad"] == shas[17]
        assert rep["result"]["last_good"] == shas[16]
        assert rep["result"]["first_bad_subject"].startswith("c17")
        assert rep["commits"] == 26
        # each commit built once
        built = [s for _, s in fake.builds]
        assert len(built) == len(set(built))
        # worktrees beside, removed at the end
        assert fake.removed and all("wt-bisect-" in p for p in fake.removed)
        assert (
            json.loads(capsys.readouterr().out)["result"]["status"] == "found"
        )
        lines = bi.report_lines(rep)
        assert lines[0].startswith(f"First bad commit: {shas[17]}")

    def test_the_queue_it_writes(
        self, tmp_path: Path, repo: tuple[Path, list[str]], fake: Fake
    ) -> None:
        r, shas = repo
        bi.cmd_bisect_commits(
            _args(
                tmp_path,
                r,
                good=shas[0],
                bad=shas[-1],
                only=["64d 64e"],
                judge=["64e"],
                iterations=3,
                fresh_vm=True,
                prefix="co110-b",
                configure="--disable-gss",
            )
        )
        q = json.loads(Path(fake.queues[0], queue_base.STATE).read_text())
        cfg = q["config"]
        assert cfg["lustre_tree"].endswith("each-shape-has-its-own-tree")
        assert cfg["prefix"] == "co110-b"
        # A script may take as long as --job-timeout allows.
        assert cfg["hang_minutes"] == 0
        # How many run at once is up to the host's room; vms= is a cap.
        assert cfg["resource_target"] == suite_schedule.DEFAULT_TARGET
        assert (cfg["max_vms"], cfg["max_clusters"]) == (2, 0)
        # Fresh runs start from a restore of the commit's first mount.
        assert cfg["snapshots"] is True and cfg["keep_mounted"] is True
        # The builds took --configure; a deploy given it would build again.
        assert cfg["deploy_opts"] == []
        job = q["jobs"][0]
        assert job["max_attempts"] == 1 and job["fresh"] is True
        assert job["only"] == ["64d", "64e"]
        assert "ONLY_REPEAT=3" in job["env"]
        assert all("lustre_tree" in s for s in cfg["shapes"].values())

    def _queue_cfg(
        self, tmp_path: Path, repo: tuple[Path, list[str]], fake: Fake, **kw
    ) -> dict[str, Any]:
        r, shas = repo
        bi.cmd_bisect_commits(
            _args(tmp_path, r, good=shas[0], bad=shas[-1], **kw)
        )
        q = json.loads(Path(fake.queues[0], queue_base.STATE).read_text())
        cfg: dict[str, Any] = q["config"]
        return cfg

    def _log(self, tmp_path: Path) -> str:
        return (tmp_path / "bisect" / bi.LOG).read_text()

    def test_snapshots_by_default_for_fresh_runs(
        self, tmp_path: Path, repo: tuple[Path, list[str]], fake: Fake
    ) -> None:
        cfg = self._queue_cfg(tmp_path, repo, fake, fail_rate=0.5)
        assert cfg["snapshots"] is True and cfg["keep_mounted"] is True
        assert "saved after its first mount" in self._log(tmp_path)

    def test_no_snapshots_when_each_run_has_a_vm(
        self, tmp_path: Path, repo: tuple[Path, list[str]], fake: Fake
    ) -> None:
        # Three commits a round, one run each, on up to three VMs.
        cfg = self._queue_cfg(
            tmp_path, repo, fake, fresh_vm=True, host=["local:vms=3"]
        )
        assert cfg["snapshots"] is False and cfg["keep_mounted"] is False

    def test_no_snapshots(
        self, tmp_path: Path, repo: tuple[Path, list[str]], fake: Fake
    ) -> None:
        cfg = self._queue_cfg(
            tmp_path, repo, fake, fail_rate=0.5, no_snapshots=True
        )
        assert cfg["snapshots"] is False and cfg["keep_mounted"] is False
        log = self._log(tmp_path)
        assert "memory snapshots" not in log and "first mount" not in log

    def test_runs_that_share_a_vm_take_none(
        self, tmp_path: Path, repo: tuple[Path, list[str]], fake: Fake
    ) -> None:
        cfg = self._queue_cfg(tmp_path, repo, fake)
        assert cfg["snapshots"] is False and cfg["keep_mounted"] is False

    def test_a_shape_without_snapshots_falls_back(
        self, tmp_path: Path, repo: tuple[Path, list[str]], fake: Fake
    ) -> None:
        cfg = self._queue_cfg(
            tmp_path,
            repo,
            fake,
            fresh_vm=True,
            shape="cluster:mds=1,failover=mds",
        )
        assert cfg["snapshots"] is False and cfg["keep_mounted"] is False
        log = self._log(tmp_path)
        assert "local: no memory snapshots (failover pairs" in log
        assert "each run creates, deploys and mounts" in log
        assert log.count("no memory snapshots") == 1

    def test_a_host_without_snapshots_falls_back(
        self,
        tmp_path: Path,
        repo: tuple[Path, list[str]],
        fake: Fake,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setattr(
            mem_snapshot, "host_problems", lambda: ["no rootless VMs"]
        )
        cfg = self._queue_cfg(tmp_path, repo, fake, fresh_vm=True)
        assert cfg["snapshots"] is False and cfg["keep_mounted"] is False
        assert "no memory snapshots (no rootless VMs)" in self._log(tmp_path)

    def test_an_older_state_resumes_without_snapshots(
        self, tmp_path: Path, repo: tuple[Path, list[str]], fake: Fake
    ) -> None:
        b = bi.Bisect(
            tmp_path,
            {
                "id": "x",
                "repo": str(repo[0]),
                "hosts": [bh.parse_host("local", 2, "t").to_dict()],
                "config": {"fresh_vm": True, "shape": {"kind": "single"}},
            },
            True,
        )
        assert b.snapshot_refusal(b.hosts[0]) == "--no-snapshots"

    def test_a_build_failure_leaves_a_range(
        self, tmp_path: Path, repo: tuple[Path, list[str]], fake: Fake
    ) -> None:
        r, shas = repo
        fake.no_build = {16}
        rc = bi.cmd_bisect_commits(
            _args(tmp_path, r, good=shas[0], bad=shas[-1])
        )
        assert rc == bi.EXIT_AMBIGUOUS
        res = _report(tmp_path)["result"]
        assert res["candidates"] == shas[16:18]
        assert res["untestable"] == {shas[16]: "build-failed"}

    def test_good_endpoint_failing_stops(
        self, tmp_path: Path, repo: tuple[Path, list[str]], fake: Fake
    ) -> None:
        r, shas = repo
        fake.first_bad = 0
        rc = bi.cmd_bisect_commits(
            _args(tmp_path, r, good=shas[0], bad=shas[-1])
        )
        assert rc == bi.EXIT_STOPPED
        assert (
            "fails on the good commit" in _report(tmp_path)["result"]["reason"]
        )

    def _resumed(self, tmp_path: Path) -> int:
        return bi.cmd_bisect_resume(
            argparse.Namespace(
                dir=str(tmp_path / "bisect"), ways=None, json=True
            )
        )

    def test_nothing_starts_without_room_for_its_record(
        self,
        tmp_path: Path,
        repo: tuple[Path, list[str]],
        fake: Fake,
        no_room: set[str],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        r, shas = repo
        args = _args(tmp_path, r, good=shas[0], bad=shas[-1])
        no_room.add(bi.STATE)
        assert bi.cmd_bisect_commits(args) == bi.EXIT_ERROR
        assert fake.builds == []
        shutil.rmtree(tmp_path / "bisect")

        # Then a disk that fills as the commits build, for the bisect's
        # record of a queue or for the queue itself.
        no_room.clear()
        make = bi.Bisect.make_queue
        full = [bi.STATE, queue_base.STATE]

        def fill(self: bi.Bisect, *a: Any) -> Any:
            no_room.clear()
            no_room.update(full[:1])
            return make(self, *a)

        monkeypatch.setattr(bi.Bisect, "make_queue", fill)
        assert bi.cmd_bisect_commits(args) == bi.EXIT_ERROR
        assert "without a record" in self._log(tmp_path)
        full.pop(0)
        no_room.clear()
        assert self._resumed(tmp_path) == bi.EXIT_ERROR
        assert "cannot write its queue" in self._log(tmp_path)
        assert fake.queues == []
        full.clear()
        no_room.clear()
        assert self._resumed(tmp_path) == bi.EXIT_OK
        assert _report(tmp_path)["result"]["first_bad"] == shas[17]

    @pytest.mark.parametrize("name", [bi.STATE, bi.REPORT])
    def test_no_room_for_the_result(
        self,
        tmp_path: Path,
        repo: tuple[Path, list[str]],
        fake: Fake,
        no_room: set[str],
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
        name: str,
    ) -> None:
        """It is told, and the worktrees stay for the resume."""
        r, shas = repo
        finish = bi.Bisect.finish

        def fill(self: bi.Bisect) -> int:
            no_room.add(name)
            return finish(self)

        with monkeypatch.context() as m:
            m.setattr(bi.Bisect, "finish", fill)
            rc = bi.cmd_bisect_commits(
                _args(tmp_path, r, good=shas[0], bad=shas[-1])
            )
        assert rc == bi.EXIT_ERROR and fake.removed == []
        out = capsys.readouterr()
        assert json.loads(out.out)["result"]["first_bad"] == shas[17]
        assert f"ltvm bisect resume {tmp_path / 'bisect'}" in out.err
        no_room.clear()
        queues = len(fake.queues)
        assert self._resumed(tmp_path) == bi.EXIT_OK
        assert len(fake.queues) == queues and fake.removed
        assert _report(tmp_path)["result"]["first_bad"] == shas[17]

    def test_resume_after_a_stop(
        self,
        tmp_path: Path,
        repo: tuple[Path, list[str]],
        fake: Fake,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        r, shas = repo
        real = bi.Bisect.judge_round
        calls = {"n": 0}

        def judge(self: bi.Bisect, rnd: dict, errors: list) -> None:
            calls["n"] += 1
            if rnd["n"] == 2 and calls["n"] == 2:
                raise bi.Stopped()
            real(self, rnd, errors)

        monkeypatch.setattr(bi.Bisect, "judge_round", judge)
        rc = bi.cmd_bisect_commits(
            _args(tmp_path, r, good=shas[0], bad=shas[-1])
        )
        assert rc == bi.EXIT_ERROR
        state = json.loads((tmp_path / "bisect" / bi.STATE).read_text())
        assert len(state["rounds"]) == 2 and not state["rounds"][1]["judged"]
        builds, queues = len(fake.builds), len(fake.queues)
        rc = bi.cmd_bisect_resume(
            argparse.Namespace(
                dir=str(tmp_path / "bisect"), ways=None, json=True
            )
        )
        assert rc == bi.EXIT_OK
        assert _report(tmp_path)["result"]["first_bad"] == shas[17]
        state = json.loads((tmp_path / "bisect" / bi.STATE).read_text())
        # Round 2 was neither rebuilt nor rerun.
        r2 = set(state["rounds"][1]["runs"])
        later = [s for _, s in fake.builds[builds:]]
        assert not r2 & set(later)
        assert fake.queues[queues - 1] not in fake.queues[queues:]
        # and no commit ran in two rounds
        seen: dict[str, int] = {}
        for rec in state["runs"]:
            seen.setdefault(rec["commit"], rec["round"])
            assert seen[rec["commit"]] == rec["round"]

    def test_flaky_with_a_fail_rate(
        self, tmp_path: Path, repo: tuple[Path, list[str]], fake: Fake
    ) -> None:
        r, shas = repo
        import random

        rng = random.Random(3)

        def oracle(i: int, job: dict) -> list:
            bad = i >= fake.first_bad and rng.random() < 0.5
            return [(t, "FAIL" if bad else "PASS", 2) for t in job["only"]]

        fake.oracle = oracle
        rc = bi.cmd_bisect_commits(
            _args(tmp_path, r, good=shas[0], bad=shas[-1], fail_rate=0.5)
        )
        rep = _report(tmp_path)
        if rc == bi.EXIT_OK:
            assert rep["result"]["first_bad"] == shas[17]
            c = rep["result"]["confidence"]
            assert c["wrong_chance"] <= 0.05
        else:
            assert rep["result"]["status"] == "stopped"

    def test_two_hosts(
        self,
        tmp_path: Path,
        repo: tuple[Path, list[str]],
        fake: Fake,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        r, shas = repo
        remote_root = tmp_path / "remote"

        def run(
            h: bh.Host,
            cmd: list,
            timeout: float = 600,
            out: Any = None,
            check: bool = False,
        ) -> subprocess.CompletedProcess:
            if cmd[:2] == ["sh", "-c"]:
                # Tool checks and path tests: everything there, no path.
                return subprocess.CompletedProcess(cmd, 0, "no\nok\n")
            assert cmd[:2] == ["mkdir", "-p"]
            Path(cmd[2]).mkdir(parents=True, exist_ok=True)
            return subprocess.CompletedProcess(cmd, 0, "")

        monkeypatch.setattr(bh.Host, "run", run)
        monkeypatch.setattr(bh, "check_controller", lambda hosts: None)
        monkeypatch.setattr(
            bh.Host, "rsync_to", lambda h, src, dest: shutil.copy(src, dest)
        )
        monkeypatch.setattr(
            bh.Host,
            "rsync_from",
            lambda h, src, dest: shutil.copytree(src, dest, dirs_exist_ok=True),
        )
        hosts = [
            "local:vms=1,prefix=co110-b",
            f"far:ssh=u@far,dir={remote_root},ltvm=/x/ltvm,vms=3,prefix=co111-b",
        ]
        rc = bi.cmd_bisect_commits(
            _args(tmp_path, r, good=shas[0], bad=shas[-1], host=hosts, ways=4)
        )
        assert rc == bi.EXIT_OK
        assert _report(tmp_path)["result"]["first_bad"] == shas[17]
        where = {h for h, _ in fake.builds}
        assert where == {"local", "far"}
        far = [q for q in fake.queues if q.startswith(str(remote_root))]
        assert far and all("/rounds/" in q for q in far)
        # the far host got three times the local host's runs
        state = json.loads((tmp_path / "bisect" / bi.STATE).read_text())
        rnd = state["rounds"][0]
        n = {h: sum(rnd["runs"][s] for s in v) for h, v in rnd["hosts"].items()}
        assert n["far"] >= 2 * n["local"]

    def test_a_host_that_loses_its_runs_gets_no_more(
        self,
        tmp_path: Path,
        repo: tuple[Path, list[str]],
        fake: Fake,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        r, shas = repo

        def ensure(g: bh.Git, s: list) -> None:
            if g.host.remote:
                raise bh.HostError("ssh: no route to host")

        monkeypatch.setattr(bh.Git, "ensure", ensure)
        monkeypatch.setattr(bh, "check_controller", lambda hosts: None)
        monkeypatch.setattr(bh, "check_tools", lambda h: None)
        monkeypatch.setattr(bh.Git, "exists", lambda g, p: False)
        hosts = ["local:vms=1", "far:ssh=u@far,dir=/x,ltvm=/x/ltvm,vms=3"]
        rc = bi.cmd_bisect_commits(
            _args(tmp_path, r, good=shas[0], bad=shas[-1], host=hosts, ways=4)
        )
        assert rc == bi.EXIT_OK
        assert _report(tmp_path)["result"]["first_bad"] == shas[17]
        bdir = tmp_path / "bisect"
        state = json.loads((bdir / bi.STATE).read_text())
        far = [n["n"] for n in state["rounds"] if n["hosts"]["far"]]
        assert far == [1]
        assert "far: gets no more commits" in (bdir / bi.LOG).read_text()
        # A new runner (resume) tries it again.
        b = bi.Bisect(bdir, state, True)
        assert b.assign({shas[1]: 1})["far"] == [shas[1]]

    def test_a_host_given_commits_that_do_not_mount_keeps_its_work(
        self,
        tmp_path: Path,
        repo: tuple[Path, list[str]],
        fake: Fake,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        r, shas = repo

        def start(host: bh.Host, qdir: str) -> None:
            fake.start_queue(host, qdir)
            if not (host.remote and "/rounds/1/" in qdir):
                return
            state = json.loads((Path(qdir) / queue_base.STATE).read_text())
            for job in state["jobs"]:
                att = job["attempts"][0]
                att["verdict"] = "setup-fail"
                (Path(qdir) / att["dest"] / "logs/results.yml").unlink()
            (Path(qdir) / queue_base.STATE).write_text(json.dumps(state))

        monkeypatch.setattr(bh, "start_queue", start)
        monkeypatch.setattr(bh, "check_controller", lambda hosts: None)
        monkeypatch.setattr(bh, "check_tools", lambda h: None)
        monkeypatch.setattr(bh.Git, "exists", lambda g, p: False)
        monkeypatch.setattr(
            bh.Host,
            "run",
            lambda h, cmd, **k: Path(cmd[2]).mkdir(parents=True, exist_ok=True),
        )
        monkeypatch.setattr(
            bh.Host, "rsync_to", lambda h, src, dest: shutil.copy(src, dest)
        )
        monkeypatch.setattr(
            bh.Host,
            "rsync_from",
            lambda h, src, dest: shutil.copytree(src, dest, dirs_exist_ok=True),
        )
        far = f"far:ssh=u@far,dir={tmp_path / 'remote'},ltvm=/x/ltvm,vms=2"
        rc = bi.cmd_bisect_commits(
            _args(
                tmp_path,
                r,
                good=shas[0],
                bad=shas[-1],
                host=["local:vms=2", far],
                ways=4,
            )
        )
        assert rc == bi.EXIT_OK
        state = json.loads((tmp_path / "bisect" / bi.STATE).read_text())
        first = [
            x for x in state["runs"] if x["round"] == 1 and x["host"] == "far"
        ]
        assert first and all(x["outcome"] == INFRA for x in first)
        assert state["rounds"][1]["hosts"]["far"]

    def test_script_mode(
        self,
        tmp_path: Path,
        repo: tuple[Path, list[str]],
        fake: Fake,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        r, shas = repo
        script = tmp_path / "t.sh"
        script.write_text("test -e $MOUNT\n")
        installed: list[str] = []
        monkeypatch.setattr(
            bi, "install_script", lambda h, tree, text: installed.append(text)
        )
        rc = bi.cmd_bisect_commits(
            _args(
                tmp_path,
                r,
                good=shas[0],
                bad=shas[-1],
                suite=None,
                only=None,
                script=str(script),
            )
        )
        assert rc == bi.EXIT_OK
        assert installed and installed[0] == "test -e $MOUNT\n"
        q = json.loads(Path(fake.queues[0], queue_base.STATE).read_text())
        assert q["jobs"][0]["suite"] == bi.SCRIPT_SUITE
        assert q["jobs"][0]["only"] == ["1"]

    def test_dry_run(
        self,
        tmp_path: Path,
        repo: tuple[Path, list[str]],
        fake: Fake,
        capsys: Any,
    ) -> None:
        r, shas = repo
        rc = bi.cmd_bisect_commits(
            _args(
                tmp_path,
                r,
                good=shas[0],
                bad=shas[-1],
                dry_run=True,
                fail_rate=0.5,
            )
        )
        assert rc == bi.EXIT_OK
        out = json.loads(capsys.readouterr().out)
        assert out["commits"] == 28 and len(out["first_round"]) == 3
        assert not fake.builds and not (tmp_path / "bisect").exists()

    def test_status(
        self,
        tmp_path: Path,
        repo: tuple[Path, list[str]],
        fake: Fake,
        capsys: Any,
    ) -> None:
        r, shas = repo
        bi.cmd_bisect_commits(_args(tmp_path, r, good=shas[0], bad=shas[-1]))
        capsys.readouterr()
        bi.cmd_bisect_status(
            argparse.Namespace(dir=str(tmp_path / "bisect"), json=True)
        )
        st = json.loads(capsys.readouterr().out)
        assert st["runner"] is False and st["result"]["status"] == "found"


class TestArgs:
    def test_bad_combinations(self, tmp_path: Path, repo: Any) -> None:
        r, shas = repo
        for kw in (
            {"script": "x", "suite": "sanity"},
            {"suite": None},
            {"only": ["1"], "judge": ["2"]},
            {"fail_rate": 2.0},
            {"ways": 0},
        ):
            with pytest.raises(SystemExit):
                bi.config_from_args(_args(tmp_path, r, **kw))

    @pytest.mark.parametrize("size", ["3000", "10M", "200G", "1T", "big"])
    def test_disk_size_is_checked_up_front(
        self,
        tmp_path: Path,
        repo: Any,
        capsys: pytest.CaptureFixture[str],
        size: str,
    ) -> None:
        """create would refuse it, once the first build is done."""
        r, _ = repo
        with pytest.raises(SystemExit):
            bi.config_from_args(_args(tmp_path, r, disk_size=size))
        assert "--disk-size" in capsys.readouterr().err
        assert bi.config_from_args(_args(tmp_path, r, disk_size="3g"))

    def test_judge_may_name_part_of_a_span(
        self, tmp_path: Path, repo: Any
    ) -> None:
        r, shas = repo
        cfg = bi.config_from_args(
            _args(tmp_path, r, only=["60-70"], judge=["65 66a"])
        )
        assert cfg["judge"] == ["65", "66a"]
        with pytest.raises(SystemExit):
            bi.config_from_args(
                _args(tmp_path, r, only=["60-70"], judge=["71"])
            )

    def test_range_must_be_a_line(self, repo: Any) -> None:
        r, shas = repo
        with pytest.raises(SystemExit):
            bi.commit_range(r, shas[5], shas[2])
        assert bi.commit_range(r, shas[2], shas[5]) == shas[2:6]

    def test_hosts(self) -> None:
        h = bh.parse_host(
            "sk:ssh=p@s,port=22163,dir=/d,ltvm=/d/ltvm,vms=6", 2, "b"
        )
        assert (h.ssh, h.port, h.vms, h.prefix, h.remote) == (
            "p@s",
            22163,
            6,
            "b",
            True,
        )
        assert h.argv(["ls", "a b"])[-1] == "ls 'a b'"
        assert "-p" in h.argv(["x"])
        assert bh.parse_host("local", 2, "b").argv(["x"]) == ["x"]
        for bad in (
            "sk",
            "local,ssh=x",
            "me@local,dir=/d",
            "-oProxyCommand=x,dir=/d",
            "local:ssh=x",
            "sk:ssh=x",
            "x:vms=0",
            "x:foo=1",
            "sk:ssh=a,dir=rel,ltvm=l",
            ":vms=1",
        ):
            with pytest.raises(ValueError):
                bh.parse_host(bad, 2, "b")


class TestGit:
    def test_bundle_holds_only_what_is_missing(
        self, tmp_path: Path, repo: Any
    ) -> None:
        r, shas = repo
        refs_before = subprocess.run(
            ["git", "-C", str(r), "for-each-ref"],
            capture_output=True,
            text=True,
        ).stdout
        g = bh.Git(bh.Host("far", ssh="x", dir="/d", ltvm="l"), r, tmp_path)
        full = g._bundle([shas[10]], [], [])
        thin = g._bundle([shas[20]], [], [shas[10]])
        assert thin.stat().st_size < full.stat().st_size
        dest = tmp_path / "dest.git"
        subprocess.run(["git", "init", "-q", "--bare", str(dest)], check=True)
        for b in (full, thin):
            subprocess.run(
                [
                    "git",
                    "-C",
                    str(dest),
                    "fetch",
                    "-q",
                    str(b),
                    "+refs/ltvm-bisect/*:refs/ltvm-bisect/*",
                ],
                check=True,
            )
        assert (
            subprocess.run(
                [
                    "git",
                    "-C",
                    str(dest),
                    "cat-file",
                    "-e",
                    f"{shas[20]}^{{commit}}",
                ]
            ).returncode
            == 0
        )
        # the user's repository gained no ref
        assert (
            refs_before
            == subprocess.run(
                ["git", "-C", str(r), "for-each-ref"],
                capture_output=True,
                text=True,
            ).stdout
        )

    def test_local_worktree(self, tmp_path: Path, repo: Any) -> None:
        r, shas = repo
        g = bh.Git(bh.Host("local"), r, tmp_path)
        wt = str(tmp_path / "wt-1")
        g.worktree(wt, shas[3])
        assert (Path(wt) / "f").read_text() == "3\n"
        g.worktree(wt, shas[7])
        assert (Path(wt) / "f").read_text() == "7\n"
        assert (r / "f").read_text() == "29\n"
        g.remove_worktree(wt)
        assert not Path(wt).exists()

    def test_nearest_worktree_is_reused(
        self, tmp_path: Path, repo: Any
    ) -> None:
        r, shas = repo
        state = {
            "id": "b1",
            "repo": str(r),
            "config": {"worktree_dir": str(tmp_path)},
            "hosts": [bh.Host("local").to_dict()],
            "commits": shas,
            "worktrees": {"local": {"/w1": shas[3], "/w2": shas[20]}},
        }
        b = bi.Bisect(tmp_path, state, True)
        taken: set[str] = set()
        assert b.worktree_for(b.hosts[0], shas[18], taken) == "/w2"
        assert b.worktree_for(b.hosts[0], shas[19], taken) == "/w1"
        new = b.worktree_for(b.hosts[0], shas[5], taken)
        assert new.endswith("wt-bisect-b1-3")
        # A worktree still holding the commit is the one it gets.
        b.state["worktrees"]["local"]["/w1"] = shas[3]
        assert b.worktree_for(b.hosts[0], shas[3], set()) == "/w1"

    def test_a_path_that_is_not_ours_is_refused(
        self, tmp_path: Path, repo: Any
    ) -> None:
        r, shas = repo
        g = bh.Git(bh.Host("local"), r, tmp_path)
        other = tmp_path / "someone"
        other.mkdir()
        (other / "keep").write_text("x")
        with pytest.raises(bh.HostError):
            g.worktree(str(other), shas[3])
        with pytest.raises(bh.HostError):
            g.remove_worktree(str(other))
        assert (other / "keep").exists()

    def test_a_side_branch_good_commit_is_refused(
        self, tmp_path: Path, repo: Any
    ) -> None:
        r, shas = repo
        env = {
            "GIT_AUTHOR_NAME": "t",
            "GIT_AUTHOR_EMAIL": "t@t",
            "GIT_COMMITTER_NAME": "t",
            "GIT_COMMITTER_EMAIL": "t@t",
            "HOME": str(tmp_path),
            "PATH": "/usr/bin:/bin",
        }

        def g(*a: str) -> str:
            return subprocess.run(
                ["git", "-C", str(r), *a],
                check=True,
                env=env,
                capture_output=True,
                text=True,
            ).stdout.strip()

        g("checkout", "-q", "-b", "side", shas[10])
        (r / "s").write_text("s\n")
        g("add", "s")
        g("commit", "-qm", "side")
        side = g("rev-parse", "HEAD")
        g("checkout", "-q", "-")
        g("merge", "-q", "--no-ff", "-m", "merge", "side")
        merge = g("rev-parse", "HEAD")
        with pytest.raises(SystemExit):
            bi.commit_range(r, side, merge)
        assert bi.commit_range(r, shas[28], merge)[0] == shas[28]


class TestBuildFailures:
    @pytest.mark.parametrize(
        "text,kind",
        [
            ("configure: error: no kernel\n", bh.CODE),
            ("llite/file.c:12:3: error: unknown type\n", bh.CODE),
            ("make[2]: *** [Makefile:9: all] Error 2\n", bh.HOST),
            ('modpost: "ldiskfs_x" [osd_ldiskfs.ko] undefined!\n', bh.CODE),
            ("error: Kernel build-tree not found: /x\n", bh.HOST),
            ("Error: short-name resolution enforced\n", bh.HOST),
            ("", bh.HOST),
        ],
    )
    def test_kind(self, text: str, kind: str) -> None:
        assert bh.build_failure(text) == kind

    def test_a_host_failure_is_retried_not_skipped(
        self,
        tmp_path: Path,
        repo: tuple[Path, list[str]],
        fake: Fake,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        r, shas = repo
        failed: set[str] = set()

        def build(host: bh.Host, tree: str, log: Path, *a: Any, **k: Any):
            s = fake.trees[tree]
            fake.builds.append((host.name, s))
            if s == shas[16] and s not in failed:
                failed.add(s)
                log.parent.mkdir(parents=True, exist_ok=True)
                log.write_text("error: Kernel build-tree not found\n")
                return False, 1.0
            return True, 2.0

        monkeypatch.setattr(bh, "build", build)
        rc = bi.cmd_bisect_commits(
            _args(tmp_path, r, good=shas[0], bad=shas[-1])
        )
        assert rc == bi.EXIT_OK
        assert _report(tmp_path)["result"]["first_bad"] == shas[17]
        assert [s for _, s in fake.builds].count(shas[16]) == 2

    def test_host_failures_on_an_endpoint_stop_it(
        self,
        tmp_path: Path,
        repo: tuple[Path, list[str]],
        fake: Fake,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        r, shas = repo

        def build(host: bh.Host, tree: str, log: Path, *a: Any, **k: Any):
            log.parent.mkdir(parents=True, exist_ok=True)
            log.write_text("error: Kernel build-tree not found\n")
            return False, 1.0

        monkeypatch.setattr(bh, "build", build)
        rc = bi.cmd_bisect_commits(
            _args(tmp_path, r, good=shas[0], bad=shas[-1])
        )
        assert rc == bi.EXIT_STOPPED
        assert "(unclear)" in _report(tmp_path)["result"]["reason"]


class TestReview:
    """Cases from the review of the first version."""

    def test_judging_a_round_twice_counts_its_runs_once(
        self,
        tmp_path: Path,
        repo: tuple[Path, list[str]],
        fake: Fake,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        r, shas = repo
        real = bi.Bisect.judge_round
        calls = {"n": 0}

        def judge(self: bi.Bisect, rnd: dict, errors: list) -> None:
            calls["n"] += 1
            real(self, rnd, errors)
            if calls["n"] == 1:
                # Stopped after the runs were saved, before the next
                # round: as if the round were never marked judged.
                rnd["judged"] = False
                self.save()
                raise KeyboardInterrupt

        monkeypatch.setattr(bi.Bisect, "judge_round", judge)
        a = _args(tmp_path, r, good=shas[0], bad=shas[-1])
        assert bi.cmd_bisect_commits(a) == bi.EXIT_ERROR
        before = json.loads((tmp_path / "bisect" / bi.STATE).read_text())
        n1 = len(before["runs"])
        assert (
            bi.cmd_bisect_resume(
                argparse.Namespace(
                    dir=str(tmp_path / "bisect"), ways=None, json=True
                )
            )
            == bi.EXIT_OK
        )
        after = json.loads((tmp_path / "bisect" / bi.STATE).read_text())
        r1 = [x for x in after["runs"] if x["round"] == 1]
        assert len(r1) == n1
        assert len({x["job"] for x in r1}) == len(r1)

    def test_a_lost_queue_leaves_the_round_for_resume(
        self,
        tmp_path: Path,
        repo: tuple[Path, list[str]],
        fake: Fake,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        r, shas = repo

        def state(h: bh.Host, q: str) -> str:
            raise bh.HostError("ssh: no route to host")

        monkeypatch.setattr(bh, "queue_state", state)
        a = _args(tmp_path, r, good=shas[0], bad=shas[-1])
        assert bi.cmd_bisect_commits(a) == bi.EXIT_ERROR
        st = json.loads((tmp_path / "bisect" / bi.STATE).read_text())
        assert st["runs"] == [] and not st["rounds"][0]["judged"]
        monkeypatch.setattr(
            bh,
            "queue_state",
            lambda h, q: (
                "done" if (Path(q) / "summary.json").exists() else "dead"
            ),
        )
        n = len(fake.queues)
        assert (
            bi.cmd_bisect_resume(
                argparse.Namespace(
                    dir=str(tmp_path / "bisect"), ways=None, json=True
                )
            )
            == bi.EXIT_OK
        )
        # Round 1's queue was followed, not planned and started again.
        assert not any("/rounds/1/" in q for q in fake.queues[n:])
        assert _report(tmp_path)["result"]["first_bad"] == shas[17]

    def test_a_host_failing_before_its_queue_is_charged(
        self,
        tmp_path: Path,
        repo: tuple[Path, list[str]],
        fake: Fake,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        r, shas = repo

        def ensure(g: bh.Git, s: list) -> None:
            raise bh.HostError("cannot reach the repository")

        monkeypatch.setattr(bh.Git, "ensure", ensure)
        a = _args(tmp_path, r, good=shas[0], bad=shas[-1], infra_retries=1)
        assert bi.cmd_bisect_commits(a) == bi.EXIT_STOPPED
        rep = _report(tmp_path)
        assert "could not be tested (unclear)" in rep["result"]["reason"]
        assert len(rep["rounds"]) == 2

    def test_a_worker_error_is_charged_with_its_cause(
        self,
        tmp_path: Path,
        repo: tuple[Path, list[str]],
        fake: Fake,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        r, shas = repo

        def worktree_for(self: bi.Bisect, h: bh.Host, sha: str, t: set) -> str:
            raise bh.HostError("git worktree: index.lock exists")

        monkeypatch.setattr(bi.Bisect, "worktree_for", worktree_for)
        a = _args(tmp_path, r, good=shas[0], bad=shas[-1], infra_retries=0)
        bi.cmd_bisect_commits(a)
        st = json.loads((tmp_path / "bisect" / bi.STATE).read_text())
        assert st["runs"]
        assert all("index.lock" in x["why"] for x in st["runs"])

    def test_a_launch_that_fails_is_left_to_the_polls(
        self,
        tmp_path: Path,
        repo: tuple[Path, list[str]],
        fake: Fake,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        r, shas = repo
        real = bh.start_queue
        calls = {"n": 0}

        def start(h: bh.Host, q: str) -> None:
            calls["n"] += 1
            real(h, q)
            if calls["n"] == 1:
                raise bh.HostError("ssh: reply lost")

        monkeypatch.setattr(bh, "start_queue", start)
        a = _args(tmp_path, r, good=shas[0], bad=shas[-1])
        assert bi.cmd_bisect_commits(a) == bi.EXIT_OK
        st = json.loads((tmp_path / "bisect" / bi.STATE).read_text())
        assert not any(x["outcome"] == INFRA for x in st["runs"])

    def test_disk_floor_as_the_parser_gives_it(self, tmp_path: Path) -> None:
        for v in ("0", "15", "15G", "500M"):
            ns = _args(tmp_path, Path("."), good="a", bad="b")
            ns.disk_floor = v
            assert bi.config_from_args(ns)["disk_floor"] == v

    def test_an_older_state_is_not_resumed(self, tmp_path: Path) -> None:
        d = tmp_path / "b"
        d.mkdir()
        (d / bi.STATE).write_text(json.dumps({"version": 1}))
        with pytest.raises(SystemExit):
            bi.load_state(d)

    def test_the_controller_needs_rsync_for_a_remote_host(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(
            bh.shutil, "which", lambda t: None if t == "rsync" else "/x"
        )
        bh.check_controller([bh.parse_host("local", 1, "p")])
        with pytest.raises(bh.HostError, match="rsync"):
            bh.check_controller(
                [bh.parse_host("far:ssh=me@far,dir=/d,ltvm=l", 1, "p")]
            )

    def test_a_local_host_needs_rsync_but_not_flock(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """macOS has no flock command."""
        monkeypatch.setattr(
            bh.shutil, "which", lambda t: None if t == "flock" else "/x"
        )
        bh.check_tools(bh.Host("local"))
        monkeypatch.setattr(bh.shutil, "which", lambda t: None)
        with pytest.raises(bh.HostError, match="rsync is needed"):
            bh.check_tools(bh.Host("local"))

    def test_the_state_of_a_queue_on_this_host(self, tmp_path: Path) -> None:
        h = bh.Host("local")
        assert bh.queue_state(h, str(tmp_path)) == "dead"
        runner = try_runner_lock(tmp_path)
        assert runner is not None
        assert bh.queue_state(h, str(tmp_path)) == "running"
        (tmp_path / "summary.json").touch()
        assert bh.queue_state(h, str(tmp_path)) == "running"
        (tmp_path / "summary.json").write_text("{}")
        assert bh.queue_state(h, str(tmp_path)) == "done"
        (tmp_path / "summary.json").unlink()
        runner.close()
        assert bh.queue_state(h, str(tmp_path)) == "dead"

    @pytest.mark.skipif(os.geteuid() == 0, reason="root reads any file")
    def test_a_lock_it_cannot_read_is_an_error(self, tmp_path: Path) -> None:
        (tmp_path / ".runner.lock").touch(0o000)
        with pytest.raises(bh.HostError, match="cannot test the lock"):
            bh.queue_state(bh.Host("local"), str(tmp_path))

    @pytest.mark.skipif(
        shutil.which("flock") is None, reason="needs flock (not on macOS)"
    )
    def test_queue_state_tells_a_missing_flock_from_a_live_runner(
        self, tmp_path: Path
    ) -> None:
        q = tmp_path / "q"
        q.mkdir()
        (q / ".runner.lock").write_text("")
        # Another host's script, run on this one.
        h = bh.Host("far", ssh="me@far")
        flock = "flock -n"

        def sh(self: bh.Host, script: str, **k: Any) -> str:
            script = script.replace("flock -n", flock)
            return subprocess.run(
                ["sh", "-c", script], capture_output=True, text=True
            ).stdout

        with pytest.MonkeyPatch.context() as mp:
            mp.setattr(bh.Host, "sh", sh)
            assert bh.queue_state(h, str(q)) == "dead"
            flock = "no-such-flock -n"
            with pytest.raises(bh.HostError):
                bh.queue_state(h, str(q))

    @pytest.mark.parametrize(
        "text,kind",
        [
            (
                "foo.c:3:1: fatal error: No space left on device\n"
                "make[2]: *** [Makefile:123: foo.o] Error 1\n",
                bh.HOST,
            ),
            ("cc1: out of memory allocating 65536 bytes\n", bh.HOST),
            ("make[2]: *** [Makefile:1: a.o] Error 1\n", bh.HOST),
        ],
    )
    def test_the_host_s_trouble_wins(self, text: str, kind: str) -> None:
        assert bh.build_failure(text) == kind

    def test_only_this_build_s_log_is_read(
        self,
        tmp_path: Path,
        repo: tuple[Path, list[str]],
        fake: Fake,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        r, shas = repo
        # An old line in the log from an earlier build must not make a
        # host failure look like the code's.
        logs = tmp_path / "bisect" / "builds"
        logs.mkdir(parents=True)
        for s in shas:
            (logs / f"{s[:12]}.local.log").write_text("x.c:1:1: error: old\n")
        tries: dict[str, int] = {}

        def build(host: bh.Host, tree: str, log: Path, *a: Any, **k: Any):
            s = fake.trees[tree]
            tries[s] = tries.get(s, 0) + 1
            if tries[s] == 1:
                with open(log, "a") as f:
                    f.write("error: Kernel build-tree not found\n")
                return False, 1.0
            return True, 1.0

        monkeypatch.setattr(bh, "build", build)
        a = _args(tmp_path, r, good=shas[0], bad=shas[-1], infra_retries=2)
        assert bi.cmd_bisect_commits(a) == bi.EXIT_OK

    @pytest.mark.parametrize(
        "kw",
        [
            {"only": ["  "]},
            {"shape": "single:target=rocky8"},
            {"arch": "aarch64"},
        ],
    )
    def test_bad_arguments(self, tmp_path: Path, repo: Any, kw: dict) -> None:
        with pytest.raises(SystemExit):
            bi.config_from_args(_args(tmp_path, repo[0], **kw))

    def test_no_vms(self, tmp_path: Path, repo: Any) -> None:
        with pytest.raises(SystemExit):
            bi.hosts_from_args(_args(tmp_path, repo[0], max_vms=0))

    def test_resume_wants_ways(
        self, tmp_path: Path, repo: Any, fake: Fake
    ) -> None:
        r, shas = repo
        bi.cmd_bisect_commits(_args(tmp_path, r, good=shas[0], bad=shas[-1]))
        with pytest.raises(SystemExit):
            bi.cmd_bisect_resume(
                argparse.Namespace(
                    dir=str(tmp_path / "bisect"), ways=0, json=True
                )
            )

    def test_two_bisects_with_one_name_share_no_path(
        self, tmp_path: Path
    ) -> None:
        a = bi.bisect_id(tmp_path / "x" / "run")
        b = bi.bisect_id(tmp_path / "y" / "run")
        assert a != b and a.startswith("run-")

    def test_the_bundle_carries_the_version_tags(
        self, tmp_path: Path, repo: Any
    ) -> None:
        r, shas = repo
        env = {
            "GIT_COMMITTER_NAME": "t",
            "GIT_COMMITTER_EMAIL": "t@t",
            "HOME": str(tmp_path),
            "PATH": "/usr/bin:/bin",
        }
        subprocess.run(
            ["git", "-C", str(r), "tag", "-a", "-m", "v", "2.17.50", shas[5]],
            check=True,
            env=env,
        )
        g = bh.Git(bh.Host("far", ssh="x", dir="/d", ltvm="l"), r, tmp_path)
        assert g._version_tags([shas[10], shas[12]]) == ["2.17.50"]
        b = g._bundle([shas[10]], ["2.17.50"], [])
        dest = tmp_path / "dest.git"
        subprocess.run(["git", "init", "-q", "--bare", str(dest)], check=True)
        subprocess.run(
            [
                "git",
                "-C",
                str(dest),
                "fetch",
                "-q",
                str(b),
                "+refs/ltvm-bisect/*:refs/ltvm-bisect/*",
                "+refs/tags/*:refs/tags/*",
            ],
            check=True,
        )
        out = subprocess.run(
            ["git", "-C", str(dest), "describe", "--match", "[0-9]*", shas[10]],
            capture_output=True,
            text=True,
        ).stdout.strip()
        assert out.startswith("2.17.50-5-g")


class TestStop:
    """`bisect stop` signals the runner that holds the lock, and nothing
    that merely has its pid."""

    # Holds the runner lock as `bisect` does, until it is signalled.
    _RUNNER = """
import signal, sys
from pathlib import Path
from ltvm_pkg import queue_base
held = queue_base._lock(Path(sys.argv[1]))
print("up", flush=True)
signal.pause()
"""

    @pytest.fixture
    def bdir(self, tmp_path: Path) -> Path:
        (tmp_path / bi.STATE).write_text('{"hosts": [], "rounds": []}')
        return tmp_path

    @pytest.fixture
    def kills(self, monkeypatch: pytest.MonkeyPatch) -> list[tuple[int, int]]:
        """The signals sent.  None is delivered, so the wait for the
        runner to go is cut short."""
        sent: list[tuple[int, int]] = []
        t = itertools.count(step=30)
        monkeypatch.setattr(bi.os, "kill", lambda *a: sent.append(a))
        monkeypatch.setattr(bi.time, "monotonic", lambda: next(t))
        monkeypatch.setattr(bi.time, "sleep", lambda s: None)
        return sent

    def _stop(self, bdir: Path, queues: bool = False) -> int:
        return bi.cmd_bisect_stop(
            argparse.Namespace(dir=str(bdir), queues=queues)
        )

    def test_stops_the_runner(self, bdir: Path, capsys: Any) -> None:
        with subprocess.Popen(
            [sys.executable, "-c", self._RUNNER, str(bdir)],
            cwd=Path(bi.__file__).parent.parent,
            stdout=subprocess.PIPE,
            text=True,
        ) as p:
            try:
                assert p.stdout is not None
                assert p.stdout.readline() == "up\n"
                assert self._stop(bdir) == bi.EXIT_OK
                assert p.wait(timeout=30) == -signal.SIGTERM
            finally:
                p.kill()
        assert f"stopped the bisect runner of {bdir}" in capsys.readouterr().out

    def test_no_runner(
        self, bdir: Path, kills: list[tuple[int, int]], capsys: Any
    ) -> None:
        """The lock file outlives its runner, whose pid may be reused."""
        queue_base._lock(bdir).close()
        assert self._stop(bdir) == bi.EXIT_OK
        assert kills == []
        assert "no runner is working on" in capsys.readouterr().out

    @pytest.mark.parametrize(
        "change",
        [
            {"start": "another process"},
            {"start": None},
            {"host": "another host"},
            {"pid": None},
        ],
        ids=["reused-pid", "no-start", "other-host", "no-pid"],
    )
    def test_a_runner_it_cannot_tell_is_not_signalled(
        self,
        bdir: Path,
        kills: list[tuple[int, int]],
        capsys: Any,
        change: dict[str, Any],
    ) -> None:
        with queue_base._lock(bdir):
            info = queue_base.runner_info(bdir)
            assert info is not None
            (bdir / queue_base.LOCK).write_text(json.dumps({**info, **change}))
            assert self._stop(bdir) == bi.EXIT_ERROR
        assert kills == []
        assert "not signalled" in capsys.readouterr().out

    def test_a_runner_that_stays_is_an_error(
        self, bdir: Path, kills: list[tuple[int, int]], capsys: Any
    ) -> None:
        with queue_base._lock(bdir):
            assert self._stop(bdir) == bi.EXIT_ERROR
        assert kills == [(os.getpid(), signal.SIGTERM)]
        assert "is still running" in capsys.readouterr().out

    def test_queues(
        self, bdir: Path, capsys: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """--queues stops the last round's queues that have not ended,
        and one that cannot be stopped does not spare the next."""
        hosts = [bh.Host(n, ssh=n).to_dict() for n in ("a", "b", "c", "d")]
        rounds = [
            {"queues": {"a": {"qdir": "/old"}}},
            {
                "queues": {
                    "a": {"qdir": "/a", "ended": True},
                    "b": {"qdir": "/b"},
                    "c": {"qdir": "/c"},
                    "d": {"qdir": None},
                }
            },
        ]
        (bdir / bi.STATE).write_text(
            json.dumps({"hosts": hosts, "rounds": rounds})
        )
        asked: list[tuple[str, str]] = []

        def stop_queue(host: bh.Host, qdir: str) -> None:
            asked.append((host.name, qdir))
            if host.name == "b":
                raise bh.HostError("no route")

        monkeypatch.setattr(bh, "stop_queue", stop_queue)
        assert self._stop(bdir) == bi.EXIT_OK
        assert asked == []
        assert self._stop(bdir, queues=True) == bi.EXIT_ERROR
        assert asked == [("b", "/b"), ("c", "/c")]
        out = capsys.readouterr().out
        assert "b: could not stop its queue: no route" in out
        assert "c: stopped its queue /c" in out
