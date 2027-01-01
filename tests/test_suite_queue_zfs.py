"""suite_queue: ZFS-only subtests of an ldiskfs queue run on a VM with
ZFS targets when the Lustre build has ZFS, and skip with a note when not."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from ltvm_pkg import (
    disk_usage,
    queue_command,
    queue_ops,
    queue_plan,
    sizes,
    suite_fork,
    suite_needs,
    suite_plan,
)
from ltvm_pkg import suite_shape as ss
from ltvm_pkg.queue_job import Job
from tests.test_parser_coverage import ltvm
from tests.test_suite_plan import _script, _tree

HEADER = """\
# ---
# summary: zfs only
# duration: 77
# requires:
#   mds1_fstype: [zfs]
# ...
test_2() { :; }
"""


@pytest.fixture(autouse=True)
def _env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("LTVM_SUITE_TIMINGS", str(tmp_path / "timings.json"))
    monkeypatch.setattr(ss, "kdump_mem", lambda: 0)
    monkeypatch.setitem(ss.SUBTEST_NEEDS, "fixture", {"3": "zfs"})


def _plan(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    *extra: str,
    suite: str = "fixture",
) -> tuple[dict[str, Any], str]:
    tree = _tree(
        tmp_path,
        {
            "fixture.sh": _script(["1", "3", "4"]),
            "fixture.d/test_2.ltsh": HEADER,
        },
    )
    argv = ["suite", "queue", suite, "--lustre-tree", str(tree)]
    args = ltvm.build_parser().parse_args(
        [*argv, "--dry-run", "--json", *extra]
    )
    assert queue_command.cmd_suite_queue(args) == 0
    out, err = capsys.readouterr()
    return json.loads(out), err


def _by_test(plan: dict[str, Any]) -> dict[str, str]:
    return {t: j["shape"] for j in plan["jobs"] for t in j["tests"]}


def test_zfs_only_subtests_get_zfs_targets(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(queue_plan, "zfs_shape_problem", lambda *_: None)
    plan, err = _plan(tmp_path, capsys)
    where = _by_test(plan)
    assert where["1"] == where["4"] == "single"
    assert where["2"] != "single" and where["3"] != "single"
    assert "will skip" not in err


def test_without_zfs_the_header_subtest_stays(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        queue_plan, "zfs_shape_problem", lambda *_: "no ZFS here"
    )
    plan, err = _plan(tmp_path, capsys)
    assert set(_by_test(plan).values()) == {"single"}
    assert "2" in _by_test(plan) and not plan.get("excluded")
    assert "2 ZFS-only subtests will skip, no ZFS here" in err


def test_a_zfs_queue_keeps_them_in_place(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    plan, err = _plan(tmp_path, capsys, "--zfs")
    assert set(_by_test(plan).values()) == {"single"}
    assert "will skip" not in err


def test_a_tree_without_a_build_has_no_zfs(tmp_path: Path) -> None:
    cfg = {"lustre_tree": str(tmp_path)}
    assert queue_plan.zfs_shape_problem(cfg, ss.single_default(cfg))
    assert queue_plan.zfs_shape_problem(
        {**cfg, "interop": {}, "image_lustre": {"x": 1}}, {}
    )


def test_the_shape_deploys_zfs_on_an_ordinary_vm() -> None:
    cfg: dict[str, Any] = {"lustre_tree": "/t"}
    shapes = ss.shapes_from_args(
        ["z=single:zfs=1", "s=single:zfs=1,mem=3000"], cfg
    )
    cfg["shapes"] = shapes
    z = shapes["z"]
    assert z["mem"] == ss.SINGLE_MEM_ZFS
    assert shapes["s"]["mem"] == 3000
    ops = queue_ops.Ops(cfg, Path("/q"))
    assert "--zfs" in ops.deploy_argv("v", "z")
    assert "--zfs" not in ops.deploy_argv("v", "single")
    assert ss.tag(z, cfg) == "single:zfs=1"
    assert (
        suite_fork.job_problem(cfg, z, Job(id="1", suite="s")) == "ZFS mounts"
    )
    assert disk_usage.queue_memory(z, cfg, disk_usage.ORDINARY) is None


def test_old_disk_profiles_still_match() -> None:
    spec = ss.single_default({})
    old = {k: v for k, v in spec.items() if k != "zfs"}
    assert disk_usage.profile(spec, {}) == disk_usage.profile(old, {})
    assert disk_usage.profile({**spec, "zfs": 1}, {}) != disk_usage.profile(
        old, {}
    )


def test_pi_disks_refuse_zfs() -> None:
    with pytest.raises(ss.ShapeError, match="ldiskfs"):
        ss.parse("single:osts=2,ost_pi=mixed,zfs=1", {})


def test_header_run_times_and_both_names_of_pi(tmp_path: Path) -> None:
    pi = HEADER.replace("mds1_fstype: [zfs]", "devices: [t10pi]")
    tree = _tree(
        tmp_path,
        {"a.d/test_2.ltsh": HEADER, "b.d/test_2.ltsh": pi},
    )
    assert suite_needs.durations(tree, "a") == {"2": 77.0}
    assert suite_needs.read(tree, "a")["2"].fstype == ["zfs"]
    assert suite_needs.read(tree, "b")["2"].devices == ["pi"]


def test_a_header_run_time_reaches_the_plan(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(queue_plan, "zfs_shape_problem", lambda *_: None)
    monkeypatch.setattr(suite_plan, "CI_SCALE", 1.0)
    plan, _ = _plan(tmp_path, capsys)
    weights = {k: v for j in plan["jobs"] for k, v in j["weights"].items()}
    assert weights["2"] == 77.0
    assert weights["1"] == suite_plan.DEFAULT_SUBTEST_SECONDS


def test_an_ldiskfs_shape_of_a_zfs_queue_has_its_times(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """They are under its own backend, not under the queue's."""
    monkeypatch.setattr(queue_plan, "zfs_shape_problem", lambda *_: None)
    key = "ldiskfs@cluster:zfs=-1"
    (tmp_path / "timings.json").write_text(
        json.dumps({"version": 2, "fstypes": {key: {"fixture": {"1": [500]}}}})
    )
    shape = ("--shape", "alt=cluster:mdt_fs=ldiskfs,ost_fs=ldiskfs")
    plan, _ = _plan(tmp_path, capsys, "--zfs", *shape, suite="fixture@alt")
    weights = {k: v for j in plan["jobs"] for k, v in j["weights"].items()}
    assert weights["1"] == 500


@pytest.mark.parametrize(
    "need",
    [
        "mdsnodes: 1000",
        "mdtcount: '>= 1000'",
        "nics: '> 1000'",
        "memory: 1000T",
        "target_size: 1000T",
    ],
)
def test_a_machine_nobody_has_is_not_built(
    need: str, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    tree = _tree(
        tmp_path,
        {"a.d/test_2.ltsh": HEADER.replace("mds1_fstype: [zfs]", need)},
    )
    needs = suite_needs.read(tree, "a")["2"]
    cfg: dict[str, Any] = {"shapes": ss.shapes_from_args([], {})}
    with pytest.raises(ss.ShapeError, match="is over"):
        suite_needs.fit("a", "single", needs, cfg)


def test_the_planner_has_creates_limit_on_a_disk(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Two planners had a 100 GiB of their own."""
    monkeypatch.setattr(sizes, "DISK_MAX", 2 << 30)
    suite_needs._check_ceilings({"disk": "2G"}, {"disk": "1G"})
    with pytest.raises(ss.ShapeError, match="disk=3G is over 2G"):
        suite_needs._check_ceilings({"disk": "3G"}, {"disk": "1G"})
    package = Path(suite_needs.__file__).parent
    assert [
        f.name for f in package.rglob("*.py") if "100 << 30" in f.read_text()
    ] == []
