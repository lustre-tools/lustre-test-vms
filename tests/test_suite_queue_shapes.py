"""suite_queue: subtests placed on NUMA, cgroup v1, separate MGS and
o2ib machines."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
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
        ("rdma", "--shmrdma"),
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


def test_remote_rdma_is_a_cluster_on_shmrdma() -> None:
    shapes = ss.shapes_from_args([], CFG)
    name = ss.fit_need("single", ss.parse_need("remote,rdma"), shapes)
    assert name
    spec = shapes[name]
    assert (spec["kind"], spec["clients"], spec["rdma"]) == ("cluster", 1, 1)
    argv = sq.Ops({**CFG, "shapes": shapes}, Path("/q")).create_argv("v", name)
    assert "--shmrdma" in argv
    assert suite_fork.shared_ram(argv)


@pytest.mark.parametrize(
    "spec", ["single:numa=5", "single:numa=0", "cluster:rdma=1,nics=2"]
)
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


@pytest.mark.parametrize("header", [False, True])
@pytest.mark.parametrize("problem", [None, "no rdma here"])
def test_o2ib_subtests_go_to_rdma_where_the_host_has_it(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    header: bool,
    problem: str | None,
) -> None:
    monkeypatch.setattr(sq, "rdma_shape_problem", lambda cfg: problem)
    test = "900" if header else "313"
    scripts = {"sanity-lnet.sh": _script(["1"] if header else ["1", test])}
    if header:
        scripts["sanity-lnet.d/test_900.ltsh"] = (
            "# ---\n# summary: rdma\n# requires:\n#   nettype: [o2ib]\n"
            "#   remote_client: true\n# ...\ntest_900() { :; }\n"
        )
    tree = _tree(tmp_path, scripts)
    where, err = _plan(tree, capsys, "sanity-lnet")
    assert where["1"] == "single"
    text = ["suite", "queue", "--lustre-tree", str(tree), "--dry-run"]
    args = ltvm.build_parser().parse_args([*text, "--no-ci", "sanity-lnet"])
    assert sq.cmd_suite_queue(args) == 0
    plan = capsys.readouterr().out
    if problem:
        assert where[test] == "single"
        assert "1 InfiniBand subtests will skip, no rdma here" in err
    else:
        assert where[test] != "single"
        assert "o2ib on shmrdma" in plan
        assert "InfiniBand" not in err


def test_the_separate_mgs_subtest(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    tree = _tree(tmp_path, {"sanity.sh": _script(["1", "27N"])})
    where, _ = _plan(tree, capsys, "sanity")
    assert where["1"] == "single" != where["27N"]


def test_rdma_needs_a_private_socket_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from ltvm_pkg import shmrdma, shmrdma_req

    target = SimpleNamespace(problem=None)
    monkeypatch.setattr(shmrdma_req, "resolve_target", lambda *a: target)
    monkeypatch.setattr(shmrdma_req, "refusal", lambda *a, **k: None)
    shared = tmp_path / "shared"
    shared.mkdir()
    shared.chmod(0o777)
    monkeypatch.setattr(shmrdma, "run_dir", lambda uid, create: shared / "d")
    assert "is writable by other users" in (sq.rdma_shape_problem({}) or "")
