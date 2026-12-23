"""suite_queue: subtests placed on NUMA, cgroup v1 and separate MGS
machines."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from ltvm_pkg import suite_fork
from ltvm_pkg import suite_queue as sq
from ltvm_pkg import suite_shape as ss
from tests.test_parser_coverage import ltvm
from tests.test_suite_plan import _script, _tree

CFG: dict[str, Any] = {"vcpus": 4, "mem": 1792, "mdt_disks": 2, "ost_disks": 4}


@pytest.fixture(autouse=True)
def _store(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("LTVM_SUITE_TIMINGS", str(tmp_path / "timings.json"))


@pytest.mark.parametrize(
    "need,option",
    [
        ("numa>=2", "--numa-nodes=2"),
        ("cgroup1", f"--kernel-args={ss.CGROUP1_KERNEL_ARGS}"),
    ],
)
def test_a_device_need_makes_an_ordinary_vm(need: str, option: str) -> None:
    shapes = ss.shapes_from_args([], CFG)
    name = ss.fit_need("single", ss.parse_need(need), shapes)
    assert name and name != "single"
    argv = sq.Ops({**CFG, "shapes": shapes}, Path("/q")).create_argv("v", name)
    assert option in argv
    job = {"suite": "sanity", "tests": ["1"], "env": []}
    assert suite_fork.job_problem(CFG, shapes[name], job)
    assert ss.tag(shapes[name], CFG) != ss.tag(shapes["single"], CFG)


@pytest.mark.parametrize("spec", ["single:numa=5", "single:numa=0"])
def test_bad_settings(spec: str) -> None:
    with pytest.raises(ss.ShapeError):
        ss.parse(spec, CFG)


def _plan(
    tree: Path, capsys: pytest.CaptureFixture[str], suite: str
) -> tuple[dict[str, str], str]:
    argv = ["suite", "queue", "--lustre-tree", str(tree), "--dry-run"]
    args = ltvm.build_parser().parse_args([*argv, "--no-ci", "--json", suite])
    assert sq.cmd_suite_queue(args) == 0
    out = capsys.readouterr()
    jobs = json.loads(out.out)["jobs"]
    return {t: j["shape"] for j in jobs for t in j["tests"]}, out.err


def test_the_separate_mgs_subtest(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    tree = _tree(tmp_path, {"sanity.sh": _script(["1", "27N"])})
    where, _ = _plan(tree, capsys, "sanity")
    assert where["1"] == "single" != where["27N"]
