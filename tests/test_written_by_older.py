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
from ltvm_pkg import suite_plan, suite_run
from ltvm_pkg.bisect_search import FAIL, PASS
from tests.test_bisect import Fake
from tests.test_suite_plan import results_yml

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
    assert suite_run.learn(tmp_path / "run", shape_tag="") == 1
    store = suite_plan.TimingStore()
    assert store.durations("ldiskfs", "sanity") == {"1": [3], "27a": [20, 22]}
    assert store.durations("ldiskfs@cluster", "sanity") == {
        "1": [3],
        "27a": [40],
    }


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
