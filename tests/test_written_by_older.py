"""What an earlier ltvm wrote is still resumed, judged and shown: the
directories in fixtures/written_by, whose README says how they came to
be."""

from __future__ import annotations

import argparse
import json
import subprocess
from pathlib import Path
from typing import Any

import pytest

from ltvm_pkg import bisect as bi
from ltvm_pkg import (
    queue_base,
    queue_command,
    queue_control,
    queue_watch,
    suite_plan,
    suite_results,
    suite_run,
    suite_shape,
)
from ltvm_pkg import suite_flake as sf
from ltvm_pkg.bisect_search import FAIL, PASS
from tests.ltvm_script import load_ltvm
from tests.test_bisect import Fake
from tests.test_suite_flake import FakeOps as FarmOps
from tests.test_suite_flake import Guest, guest  # noqa: F401
from tests.test_suite_plan import _script, _tree, results_yml
from tests.test_suite_queue import FakeOps, _pass

WRITTEN = Path(__file__).parent / "fixtures" / "written_by"


def copy(name: str, root: Path) -> Path:
    """The directory *name* as if it had been written under *root*."""
    for src in (WRITTEN / name).rglob("*"):
        if src.is_file():
            dst = root / src.relative_to(WRITTEN)
            dst.parent.mkdir(parents=True, exist_ok=True)
            dst.write_text(src.read_text().replace("@ROOT@", str(root)))
    return root / name


def test_the_timing_store_keeps_its_times(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "suite-timings.json"
    path.write_text((WRITTEN / path.name).read_text())
    monkeypatch.setenv("LTVM_SUITE_TIMINGS", str(path))
    (tmp_path / "run").mkdir()
    (tmp_path / "run" / "results.yml").write_text(
        results_yml("sanity", [("27a", "PASS", 22)], "later")
    )
    assert suite_run.learn(tmp_path / "run", {"kind": "single"}) == 1
    store = suite_plan.TimingStore()
    assert store.durations("ldiskfs", "sanity") == {"1": [3], "27a": [20, 22]}
    assert store.durations("ldiskfs@cluster", "sanity") == {
        "1": [3],
        "27a": [40],
    }


@pytest.mark.parametrize(
    ("zfs", "spec", "key"),
    [
        (False, "single", "ldiskfs"),
        (False, "single:mdts=4", "ldiskfs@single:mdts=4"),
        (False, "single:zfs=1", "ldiskfs@single:zfs=1"),
        (False, "cluster", "ldiskfs@cluster"),
        (False, "cluster:ost_fs=zfs", "ldiskfs@cluster:ost_fs=zfs"),
        (True, "single", "zfs"),
        (True, "cluster:slow=1", "zfs@cluster:slow=1"),
        (
            True,
            "cluster:mdt_fs=ldiskfs,ost_fs=ldiskfs",
            "ldiskfs@cluster:zfs=-1",
        ),
    ],
)
def test_a_plan_reads_the_times_a_queue_wrote(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    zfs: bool,
    spec: str,
    key: str,
) -> None:
    """*key* is where an earlier ltvm's queue put those of a shape."""
    monkeypatch.setenv("LTVM_SUITE_TIMINGS", str(tmp_path / "t.json"))
    cfg = {"zfs": zfs, "mdt_disks": 2, "ost_disks": 4}
    shape = suite_shape.parse(spec, cfg)
    tree = _tree(tmp_path, {"a.sh": _script(["1"])})
    (tmp_path / "t.json").write_text(
        json.dumps(
            {"version": 2, "fstypes": {key: {"a": {"1": [77]}}}, "seen": []}
        )
    )
    (job,) = suite_plan.plan(
        [suite_plan.SuiteSpec("a", shape="x", kind=shape["kind"])],
        tree,
        3600,
        ci=None,
        fstype="zfs" if zfs else "ldiskfs",
        shape_keys={"x": suite_shape.timings_key(shape, cfg)},
    )
    assert job.weights == {"1": 77.0}
    (tmp_path / "run").mkdir()
    (tmp_path / "run" / "results.yml").write_text(
        results_yml("a", [("1", "PASS", 79)], "later")
    )
    assert suite_run.learn(tmp_path / "run", shape, cfg) == 1
    store = suite_plan.TimingStore()
    assert store.load()["fstypes"] == {key: {"a": {"1": [77, 79]}}}


class TestQueue:
    def test_it_is_shown(self, tmp_path: Path, capsys: Any) -> None:
        qdir = copy("queue", tmp_path)
        assert queue_control.cmd_queue_status(str(qdir), True) == 0
        jobs = json.loads(capsys.readouterr().out)["jobs"]
        assert {k: n for k, n in jobs.items() if n} == {
            "total": 2,
            "waiting": 1,
            "running": 1,
        }
        doc = suite_results.document(qdir)
        assert doc["session"]["status"] != "PASS"

    def test_it_is_resumed(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: Any
    ) -> None:
        qdir = copy("queue", tmp_path)
        cfg = json.loads((qdir / queue_base.STATE).read_text())["config"]
        ops = FakeOps({"sanity.1of2": [_pass(["3"])]})
        ops.cfg = cfg
        ops.vms = {"tt-q1"}
        ops.runs["sanity.2of2.20270101-124635"] = ("tt-q1", _pass(["4", "5"]))
        monkeypatch.setattr(queue_command, "Ops", lambda cfg, qdir: ops)
        monkeypatch.setattr(queue_watch.QueueWatch, "for_queue", lambda q: None)
        monkeypatch.setattr(
            queue_watch.DiskWatch,
            "for_queue",
            lambda q: queue_watch.DiskWatch(q, 0),
        )
        args = (
            load_ltvm()
            .build_parser()
            .parse_args(["suite", "queue", "--resume", str(qdir), "--json"])
        )
        # A subtest crashed.
        assert queue_command.cmd_suite_queue(args) == 1
        summary = json.loads(capsys.readouterr().out)
        first, second = summary["jobs"]
        assert [a["verdict"] for a in first["attempts"]] == ["crash", "done"]
        assert [a["verdict"] for a in second["attempts"]] == ["done"]
        assert [(f["name"], f["status"]) for f in summary["failures"]] == [
            ("test_2", "unfinished")
        ]


class TestFarm:
    def test_it_is_shown(self, tmp_path: Path, capsys: Any) -> None:
        fdir = copy("farm", tmp_path)
        then = json.loads((fdir / sf.SUMMARY).read_text())
        assert sf.cmd_status(str(fdir), True) == 0
        now = json.loads(capsys.readouterr().out)
        assert sf.cmd_collect(str(fdir), True) == 0
        assert json.loads((fdir / sf.SUMMARY).read_text()) == now
        assert now.pop("runner_alive") is False
        assert now == then

    def test_it_is_released(
        self,
        tmp_path: Path,
        guest: Guest,  # noqa: F811
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        fdir = copy("farm", tmp_path)
        ops = FarmOps(sf.load(fdir)["config"], fdir, guest)
        ops.vms = {"ltvmf1"}
        monkeypatch.setattr(sf.queue_ops, "Ops", lambda cfg, d: ops)
        assert sf.cmd_thaw(str(fdir), False) == 0
        assert guest.thawed == [["ltvmf1"]]
        assert sf.cmd_release(str(fdir), False) == 0
        assert ops.vms == set()
        assert sf.load(fdir)["workers"]["ltvmf1"]["state"] == sf.RELEASED


class TestBisect:
    @pytest.fixture
    def shas(self, tmp_path: Path) -> list[str]:
        """The repository that it bisected."""
        repo = str(tmp_path / "repo")
        env = {
            **{f"GIT_{w}_NAME": "t" for w in ("AUTHOR", "COMMITTER")},
            **{f"GIT_{w}_EMAIL": "t@t" for w in ("AUTHOR", "COMMITTER")},
            **{
                f"GIT_{w}_DATE": "2026-01-01T00:00:00Z"
                for w in ("AUTHOR", "COMMITTER")
            },
            "HOME": str(tmp_path),
            "PATH": "/usr/bin:/bin",
        }

        def git(*args: str) -> str:
            argv = ["git", "-C", repo, *args]
            return subprocess.run(
                argv, check=True, env=env, capture_output=True, text=True
            ).stdout

        Path(repo).mkdir()
        git("init", "-q")
        for i in range(4):
            (Path(repo) / "f").write_text(f"{i}\n")
            git("add", "f")
            git("commit", "-qm", f"c{i}")
        return git("rev-list", "--reverse", "HEAD").split()

    @pytest.mark.parametrize("consoles", ["kept", "quiet", "none"])
    def test_a_crash_is_judged_as_it_was(
        self, tmp_path: Path, shas: list[str], consoles: str
    ) -> None:
        """Its queue did not say which subtest a run stopped in.  Before
        2026-12-31 it did not keep the consoles either, and a guest's
        loglevel can keep the markers from one."""
        qdir = copy("bisect", tmp_path) / "rounds/1/local"
        for path in list(qdir.rglob("console.*.log")):
            if consoles == "quiet":
                path.write_text("[  0.0] booting\n")
            elif consoles == "none":
                path.unlink()
        got = {r["commit"]: r for r in bi.judge_queue(qdir, ["27"])}
        assert [(s, got[s]["outcome"]) for s in shas if s in got] == [
            (shas[0], PASS),
            (shas[2], FAIL),
            (shas[3], FAIL),
        ]
        assert got[shas[2]]["why"].startswith("the guest crashed during 27a")
        doc = suite_results.document(qdir)
        crashed = [
            t["name"]
            for s in doc["test_sets"]
            for t in s["subtests"]
            if t["status"] == "CRASH"
        ]
        assert crashed == ["test_27a"] * 2

    def test_it_is_resumed(
        self,
        tmp_path: Path,
        shas: list[str],
        monkeypatch: pytest.MonkeyPatch,
        capsys: Any,
    ) -> None:
        bdir = copy("bisect", tmp_path)
        fake = Fake(4, 2)
        fake.commits = shas
        fake.trees = json.loads((bdir / bi.STATE).read_text())["worktrees"]
        fake.install(monkeypatch)
        monkeypatch.setattr(bi, "POLL_S", 0)
        args = argparse.Namespace(dir=str(bdir), ways=None, json=True)
        assert bi.cmd_bisect_resume(args) == bi.EXIT_OK
        capsys.readouterr()
        assert bi.cmd_bisect_status(args) == bi.EXIT_OK
        result = json.loads(capsys.readouterr().out)["result"]
        assert result["first_bad"] == shas[2]
        assert result["last_good"] == shas[1]
        # The round that had run was not run again.
        assert len(fake.queues) == 1
