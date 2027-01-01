"""ltvm bisect subtests: the runner over fake hosts (builds and queues
simulated), the candidates, resume and the report.  No VM, ssh or build
is touched."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any

import pytest

from ltvm_pkg import bisect as bi
from ltvm_pkg import bisect_deps as bd
from ltvm_pkg import suite_plan
from ltvm_pkg.bisect_ddmin import case_key
from tests.test_bisect import Fake, _args

SUBTESTS = ["0a", "0b", *[str(i) for i in range(1, 15)], "15a", "15b", "16"]


@pytest.fixture
def lrepo(tmp_path: Path) -> tuple[Path, str]:
    """A git repository with a sanity.sh of SUBTESTS."""
    r = tmp_path / "lrepo"
    t = r / "lustre" / "tests"
    t.mkdir(parents=True)
    body = "\n".join(
        f'test_{n}() {{ true; }}\nrun_test {n} "t {n}"' for n in SUBTESTS
    )
    (t / "sanity.sh").write_text(f"#!/bin/bash\n{body}\n")
    env = {
        "GIT_AUTHOR_NAME": "t",
        "GIT_AUTHOR_EMAIL": "t@t",
        "GIT_COMMITTER_NAME": "t",
        "GIT_COMMITTER_EMAIL": "t@t",
        "HOME": str(tmp_path),
        "PATH": "/usr/bin:/bin",
    }
    for cmd in (
        ["git", "init", "-q", str(r)],
        ["git", "-C", str(r), "add", "-A"],
        ["git", "-C", str(r), "commit", "-qm", "c0"],
    ):
        subprocess.run(cmd, check=True, env=env)
    sha = subprocess.run(
        ["git", "-C", str(r), "rev-parse", "HEAD"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()
    return r, sha


class DepFake(Fake):
    """The subtest fails when every one of *needs* ran before it."""

    def __init__(self, sha: str, target: str, needs: set[str]) -> None:
        super().__init__(1, 1)
        self.commits = [sha]
        self.target = target
        self.needs = needs
        self.cases: list[list[str]] = []

    def default_oracle(
        self, i: int, job: dict[str, Any]
    ) -> list[tuple[str, str, int]]:
        ran = [t for t in job["only"] if t != self.target]
        self.cases.append(ran)
        bad = self.needs <= set(ran)
        return [(t, "PASS", 1) for t in ran] + [
            (self.target, "FAIL" if bad else "PASS", 1)
        ]


@pytest.fixture
def dfake(monkeypatch: pytest.MonkeyPatch, lrepo: tuple[Path, str]) -> DepFake:
    f = DepFake(lrepo[1], "16", {"3", "12"})
    f.install(monkeypatch)
    monkeypatch.setattr(bi.Bisect, "sleep", lambda self, s: None, raising=False)
    monkeypatch.setattr(bi.time, "sleep", lambda s: None)
    return f


def _sargs(tmp: Path, repo: Path, **kw: Any) -> Any:
    a = _args(
        tmp,
        repo,
        commit="HEAD",
        subtest="16",
        candidates=None,
        reuse_vm=False,
        only=None,
    )
    for k, v in kw.items():
        setattr(a, k, v)
    return a


def _report(tmp: Path) -> dict[str, Any]:
    return json.loads((tmp / "bisect" / bi.REPORT).read_text())


class TestCandidates:
    def test_default_is_everything_before(self) -> None:
        before, after = bd.candidates_for(SUBTESTS, "sanity", "15a", [])
        assert before == SUBTESTS[: SUBTESTS.index("15a")]
        assert after == []

    def test_ranges_and_dropping_later_ones(self) -> None:
        before, after = bd.candidates_for(
            SUBTESTS, "sanity", "10", ["2..4", "0", "15"]
        )
        assert before == ["0a", "0b", "2", "3", "4"]
        assert after == ["15a", "15b"]

    def test_a_group_target_is_refused(self) -> None:
        with pytest.raises(SystemExit):
            bd.candidates_for(SUBTESTS, "sanity", "15", [])

    def test_suite_order_from_the_commit(self, lrepo: tuple[Path, str]) -> None:
        assert bd.suite_order(lrepo[0], lrepo[1], "sanity") == SUBTESTS


class TestRun:
    def test_finds_what_it_needs(
        self,
        tmp_path: Path,
        lrepo: tuple[Path, str],
        dfake: DepFake,
        capsys: Any,
    ) -> None:
        r, sha = lrepo
        rc = bi.cmd_bisect_subtests(_sargs(tmp_path, r))
        assert rc == bi.EXIT_OK
        rep = _report(tmp_path)
        res = rep["result"]
        assert res["status"] == "found"
        assert res["needs"] == ["3", "12"]
        assert res["only"] == "3 12 16"
        # Built once, on the one host.
        assert dfake.builds == [("local", sha)]
        # The first round ran all the candidates, and the subtest alone.
        assert SUBTESTS[:-1] in dfake.cases and [] in dfake.cases
        assert rep["steps"][0]["kind"] == "check"
        assert rep["steps"][-1]["kind"] == "confirm"
        text = "\n".join(bd.deps_report_lines(rep))
        assert "fails after: 3 12" in text

    def test_queue_jobs(
        self, tmp_path: Path, lrepo: tuple[Path, str], dfake: DepFake
    ) -> None:
        r, sha = lrepo
        bi.cmd_bisect_subtests(_sargs(tmp_path, r))
        q = json.loads(Path(dfake.queues[0], "queue.json").read_text())
        jobs = q["jobs"]
        assert all(j["fresh"] for j in jobs)
        assert all(j["max_attempts"] == 1 for j in jobs)
        assert all(j["only"][-1] == "16" for j in jobs)
        assert all(j["bisect"]["commit"] == sha for j in jobs)
        assert {j["bisect"]["case"] for j in jobs} == {
            bd.case_key(tuple(SUBTESTS[:-1])),
            bd.case_key(()),
        }

    def test_snapshots_unless_vms_are_reused(
        self, tmp_path: Path, lrepo: tuple[Path, str], dfake: DepFake
    ) -> None:
        r, _ = lrepo
        bi.cmd_bisect_subtests(_sargs(tmp_path, r, fail_rate=0.9))
        cfg = json.loads(Path(dfake.queues[0], "queue.json").read_text())[
            "config"
        ]
        assert cfg["snapshots"] is True and cfg["keep_mounted"] is True
        dfake.queues.clear()
        bi.cmd_bisect_subtests(
            _sargs(tmp_path, r, reuse_vm=True, dir=str(tmp_path / "b2"))
        )
        cfg = json.loads(Path(dfake.queues[0], "queue.json").read_text())[
            "config"
        ]
        assert cfg["snapshots"] is False and cfg["keep_mounted"] is False

    def test_fails_alone(
        self, tmp_path: Path, lrepo: tuple[Path, str], dfake: DepFake
    ) -> None:
        dfake.needs = set()
        rc = bi.cmd_bisect_subtests(_sargs(tmp_path, lrepo[0]))
        assert rc == bi.EXIT_STOPPED
        assert "fails alone" in _report(tmp_path)["result"]["reason"]

    def test_the_commit_does_not_build(
        self, tmp_path: Path, lrepo: tuple[Path, str], dfake: DepFake
    ) -> None:
        dfake.no_build = {0}
        rc = bi.cmd_bisect_subtests(_sargs(tmp_path, lrepo[0]))
        assert rc == bi.EXIT_STOPPED
        assert "does not build" in _report(tmp_path)["result"]["reason"]

    def test_one_host_only(
        self, tmp_path: Path, lrepo: tuple[Path, str]
    ) -> None:
        # Hosts that disagree about the failure would make cases disagree.
        with pytest.raises(SystemExit):
            bi.cmd_bisect_subtests(
                _sargs(
                    tmp_path,
                    lrepo[0],
                    host=["local", f"far:ssh=x@y,dir={tmp_path}/far,ltvm=/l"],
                )
            )

    def test_bare_number_siblings_are_excepted(self) -> None:
        order = ["185", "185a", "186", "857"]
        assert suite_plan.siblings(order, ["185", "857"]) == ["185a"]
        assert suite_plan.siblings(order, ["185a", "857"]) == []

    def test_selection_env_is_refused(self) -> None:
        assert bd.selection_env("sanity", ["SANITY_ONLY=51f"])
        assert bd.selection_env("sanity-lfsck", ["sanity_lfsck_except=1"])
        assert bd.selection_env("sanity", ["FOO=1"]) is None
        assert bd.selection_env("sanity", ["ONLY_51f=true"])
        assert bd.selection_env("sanity", ["SANITY_START_AT=857"])

    def test_phase_of_a_key(self) -> None:
        from ltvm_pkg.bisect_ddmin import CONFIRM, FINAL

        k = ("1a",)
        assert bd.tag_of(case_key(k, FINAL)) == FINAL
        assert bd.tag_of(case_key(k, CONFIRM)) == CONFIRM
        assert bd.tag_of(case_key(k)) == ""

    def test_an_earlier_subtests_state_is_refused(self, tmp_path: Path) -> None:
        with pytest.raises(SystemExit):
            bi.runner_for(tmp_path, {"kind": "subtests", "config": {}}, False)

    def test_stop_and_resume(
        self,
        tmp_path: Path,
        lrepo: tuple[Path, str],
        dfake: DepFake,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        r, _ = lrepo
        real = bd.Deps.judge_round
        calls = {"n": 0}

        def judge(self: bd.Deps, rnd: dict[str, Any], errors: list[str]):
            real(self, rnd, errors)
            calls["n"] += 1
            if calls["n"] == 2:
                raise KeyboardInterrupt

        monkeypatch.setattr(bd.Deps, "judge_round", judge)
        rc = bi.cmd_bisect_subtests(_sargs(tmp_path, r))
        assert rc == bi.EXIT_ERROR
        ran = len(dfake.cases)
        monkeypatch.setattr(bd.Deps, "judge_round", real)
        args = _sargs(tmp_path, r, dir=str(tmp_path / "bisect"), ways=None)
        rc = bi.cmd_bisect_resume(args)
        assert rc == bi.EXIT_OK
        assert _report(tmp_path)["result"]["needs"] == ["3", "12"]
        # Nothing decided before the stop ran again.
        st = json.loads((tmp_path / "bisect" / bi.STATE).read_text())
        before = {r["case"] for r in st["runs"] if r["round"] <= 2}
        after = {r["case"] for r in st["runs"] if r["round"] > 2}
        assert not before & after
        assert ran < len(dfake.cases)

    def test_status(
        self,
        tmp_path: Path,
        lrepo: tuple[Path, str],
        dfake: DepFake,
        capsys: Any,
    ) -> None:
        bi.cmd_bisect_subtests(_sargs(tmp_path, lrepo[0]))
        capsys.readouterr()
        args = _sargs(tmp_path, lrepo[0], dir=str(tmp_path / "bisect"))
        args.json = False
        assert bi.cmd_bisect_status(args) == bi.EXIT_OK
        out = capsys.readouterr().out
        assert "fails after: 3 12" in out and "runner: not running" in out

    def test_dry_run(
        self,
        tmp_path: Path,
        lrepo: tuple[Path, str],
        dfake: DepFake,
        capsys: Any,
    ) -> None:
        a = _sargs(tmp_path, lrepo[0], dry_run=True, candidates=["2..16"])
        assert bi.cmd_bisect_subtests(a) == bi.EXIT_OK
        out = json.loads(capsys.readouterr().out)
        assert out["candidates"] == [str(i) for i in range(2, 15)] + [
            "15a",
            "15b",
        ]
        assert len(out["first_round"]) == 2
        assert not (tmp_path / "bisect").exists()


class TestExactTarget:
    def test_a_sibling_does_not_judge_the_target(self, tmp_path: Path) -> None:
        from tests.test_bisect import _att

        a = _att(tmp_path, "done", [("185", "PASS", 1), ("185a", "FAIL", 1)])
        assert bi.judge_attempt(tmp_path, a, ["185"])["outcome"] == "fail"
        r = bi.judge_attempt(tmp_path, a, ["185"], exact=True)
        assert r["outcome"] == "pass"
