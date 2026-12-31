"""suite_queue: subtests placed on NUMA, cgroup v1, separate MGS and
o2ib machines."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest

from ltvm_pkg import (
    queue_command,
    queue_ops,
    queue_plan,
    shmrdma,
    suite_fork,
    suite_plan,
)
from ltvm_pkg import suite_shape as ss
from ltvm_pkg.queue_attempts import Attempts
from ltvm_pkg.queue_job import Job
from tests.host_marks import x86_host  # noqa: F401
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
@pytest.mark.usefixtures("x86_host")
def test_a_device_need_makes_a_vm_with_the_device(
    need: str, option: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(suite_fork, "is_macos", lambda: False)
    monkeypatch.setattr(shmrdma, "replaceable", lambda *a: None)
    shapes = ss.shapes_from_args([], CFG)
    name = ss.fit_need("single", ss.parse_need(need), shapes)
    assert name and name != "single"
    argv = queue_ops.Ops({**CFG, "shapes": shapes}, Path("/q")).create_argv(
        "v", name
    )
    assert option in argv
    job = Job(id="1", suite="sanity", tests=["1"], env=[])
    assert suite_fork.job_problem(CFG, shapes[name], job) is None
    if need.startswith("numa"):
        monkeypatch.setattr(suite_fork, "is_macos", lambda: True)
        why = suite_fork.job_problem(CFG, shapes[name], job)
        assert why and "NUMA" in why
    assert ss.tag(shapes[name], CFG) != ss.tag(shapes["single"], CFG)


def test_remote_rdma_is_a_cluster_on_shmrdma() -> None:
    shapes = ss.shapes_from_args([], CFG)
    name = ss.fit_need("single", ss.parse_need("remote,rdma"), shapes)
    assert name
    spec = shapes[name]
    assert (spec["kind"], spec["clients"], spec["rdma"]) == ("cluster", 1, 1)
    argv = queue_ops.Ops({**CFG, "shapes": shapes}, Path("/q")).create_argv(
        "v", name
    )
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
    assert queue_command.cmd_suite_queue(args) == 0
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
    monkeypatch.setattr(queue_plan, "rdma_shape_problem", lambda cfg: problem)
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
    assert queue_command.cmd_suite_queue(args) == 0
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
    assert "is writable by other users" in (
        queue_plan.rdma_shape_problem({}) or ""
    )


def test_server_target_is_the_server_nodes_own(tmp_path: Path) -> None:
    """Autotest runs one distro on the clients and another on the
    servers, from one Lustre tree."""
    s = ss.parse("cluster:target=ubuntu2404,server_target=rocky9", CFG)
    ops = queue_ops.Ops(
        {**CFG, "lustre_tree": "/t", "shapes": {"m": s}}, tmp_path
    )
    argv = ops.create_argv("v", "m")
    assert argv[argv.index("--target") + 1] == "ubuntu2404"
    at = [i for i, a in enumerate(argv) if a == "--node-target"]
    assert [argv[i + 1] for i in at] == ["v-mds1=rocky9", "v-oss1=rocky9"]
    assert len(ops.deploy_argvs("v", "m")) == 1
    assert ss.tag(s) == "cluster:target=ubuntu2404,server_target=rocky9"


def test_krb5_is_set_up_after_the_deploy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    shapes = {n: ss.parse(f"cluster:krb5={n}", CFG) for n in "01"}
    ops = queue_ops.Ops(
        {**CFG, "lustre_tree": "/t", "shapes": shapes}, tmp_path
    )
    ran: list[list[str]] = []
    ok = True

    def run(name: str, argv: list[str], *_: object) -> bool:
        ran.append(argv[:2])
        return ok

    monkeypatch.setattr(ops, "_ltvm", run)
    assert ops.deploy("v", "1")
    assert ran == [["cluster", "deploy"], ["cluster", "krb5"]]
    ran.clear()
    assert ops.deploy("v", "0") and ran == [["cluster", "deploy"]]
    ran.clear()
    ok = False
    assert not ops.deploy("v", "1") and ran == [["cluster", "deploy"]]


@pytest.mark.parametrize(
    "spec",
    [
        "single:krb5=1",
        "cluster:krb5=1,ssk=1",
        "cluster:krb5=1,servers=combined",
        "cluster:server_target=a b",
    ],
)
def test_bad_cluster_settings(spec: str) -> None:
    with pytest.raises(ss.ShapeError):
        ss.parse(spec, CFG)


def test_an_interop_queue_has_its_own_server_target() -> None:
    cfg = {**CFG, "interop": {"label": "s2.17-c2.15"}}
    with pytest.raises(ss.ShapeError, match="--server-target"):
        ss.parse("cluster:server_target=rocky9", cfg)


def test_the_pi_tests_run_on_osts_of_one_interval() -> None:
    assert ss.PRESETS[ss.PI].endswith("ost_pi=4096")


def test_the_o2ib_preset_keeps_a_whole_suite_on_rdma(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    tree = _tree(tmp_path, {"sanity.sh": _script(["1", "24H", "77a"])})
    text = ["suite", "queue", "--lustre-tree", str(tree), "--dry-run"]
    args = ltvm.build_parser().parse_args([*text, "--no-ci", "sanity@o2ib"])
    assert queue_command.cmd_suite_queue(args) == 0
    plan = capsys.readouterr().out
    assert "o2ib (2 VMs (1 server x 2 MDT + 4 OST, 1 client)" in plan
    assert "pi-rdma (1 VM" in plan
    assert plan.count("o2ib on shmrdma") == 2


@pytest.mark.parametrize(
    "shape,refused", [("o2ib", True), ("ib", True), ("single", False)]
)
def test_an_rdma_shape_is_refused_before_a_machine_is_made(
    shape: str,
    refused: bool,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    shapes = ss.shapes_from_args(
        ["ib=single:rdma=1,target=rocky8"], CFG, ["o2ib"]
    )
    asked: list[dict[str, Any]] = []

    def problem(cfg: dict[str, Any]) -> str:
        asked.append(cfg)
        return "no shmrdma here"

    monkeypatch.setattr(queue_plan, "rdma_shape_problem", problem)
    cfg = {**CFG, "shapes": shapes, "target": "rocky9", "kernel": "k9"}
    kind = shapes[shape]["kind"]
    jobs = [Job(id="1", suite="sanity", shape=shape, kind=kind)]
    if not refused:
        queue_plan.check_rdma(cfg, jobs)
        assert not asked
        return
    with pytest.raises(SystemExit):
        queue_plan.check_rdma(cfg, jobs)
    assert f"shape {shape}: no shmrdma here" in capsys.readouterr().err
    own = shape == "ib"
    assert asked == [
        {
            "target": "rocky8" if own else "rocky9",
            "kernel": None if own else "k9",
        }
    ]


@pytest.mark.usefixtures("x86_host")
def test_an_rdma_cluster_forks_only_from_a_private_vm_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    shapes = ss.shapes_from_args([], CFG, ["o2ib", "interop"])
    cfg = {**CFG, "shapes": shapes, "target": "rocky9"}
    job = Job(id="1", suite="sanity", tests=["1"], env=[])
    monkeypatch.setattr(suite_fork, "arch_for", lambda *a: "x86_64")
    monkeypatch.setattr(suite_fork, "is_macos", lambda: False)
    sockets = tmp_path / "v" / "sockets"
    sockets.mkdir(parents=True)
    monkeypatch.setattr(suite_fork.vm_state, "SOCKETS", sockets)
    assert suite_fork.job_problem(cfg, shapes["o2ib"], job) is None
    (tmp_path / "v").chmod(0o777)
    why = suite_fork.job_problem(cfg, shapes["o2ib"], job)
    assert why == "a VM directory other users can replace"
    assert suite_fork.job_problem(cfg, shapes["interop"], job) is None


def test_a_cluster_node_gets_a_subtests_memory_and_disk() -> None:
    """sanity 51f holds 100000 files open: a 1536 MiB client dies of it."""
    shapes = ss.shapes_from_args([], CFG, ["o2ib"])
    name = ss.subtest_shape("sanity", "51f", "o2ib", shapes)
    assert name and name != "o2ib"
    assert shapes[name] == {**shapes["o2ib"], "mem": 2560 + ss.kdump_mem()}
    name = ss.subtest_shape("sanity", "300k", "o2ib", shapes)
    assert name and shapes[name] == {**shapes["o2ib"], "disk": "5G"}
    for test in ("1", "24H", "27T", "300m"):
        assert ss.subtest_shape("sanity", test, "o2ib", shapes) is None


class TestSuiteShape:
    """The shape and environment a suite has by itself."""

    def _jobs(
        self, tree: Path, capsys: pytest.CaptureFixture[str], *words: str
    ) -> tuple[list[dict[str, Any]], str]:
        argv = ["suite", "queue", "--lustre-tree", str(tree), "--dry-run"]
        args = ltvm.build_parser().parse_args(
            [*argv, "--no-ci", "--json", *words]
        )
        assert queue_command.cmd_suite_queue(args) == 0
        out = capsys.readouterr()
        return json.loads(out.out)["jobs"], out.err

    @pytest.mark.parametrize("suite", sorted(ss.SUITE_SHAPE))
    def test_every_shape_parses_and_registers(self, suite: str) -> None:
        shapes = ss.shapes_from_args([], CFG)
        name = ss.suite_shape(suite, shapes, CFG)
        assert name in shapes
        assert ss.suite_shape(suite, shapes, CFG) == name

    @pytest.mark.parametrize(
        ("env", "limit"),
        [(["DURATION=1800"], 8400), (["DURATION=86400"], 90000), ([], 8400)],
    )
    def test_a_longer_duration_raises_the_time_limit(
        self, env: list[str], limit: int
    ) -> None:
        attempts = SimpleNamespace(q=SimpleNamespace(cfg={}))
        job = Job(id="1", suite="sanity", est=2100, env=env)
        assert Attempts.job_timeout(cast(Attempts, attempts), job) == limit

    def test_own_seconds_replace_autotests(self) -> None:
        means = suite_plan.ci_means("recovery-mds-scale")
        assert means["failover_mds"] * suite_plan.CI_SCALE == 2100

    def test_a_plain_suite_has_none(self) -> None:
        assert ss.suite_shape("sanity", {}, CFG) is None
        assert ss.suite_env("sanity", ["A=1"]) == ["A=1"]

    def test_named_suite_gets_its_shape(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        tree = _tree(tmp_path, {"scrub-performance": _script(["1"])})
        jobs, _ = self._jobs(tree, capsys, "scrub-performance")
        assert [j["shape"] for j in jobs] == ["single-slow1"]

    @pytest.mark.parametrize(
        "words",
        [
            ["scrub-performance@single"],
            ["--default-shape", "single", "scrub-performance"],
        ],
    )
    def test_a_given_shape_wins(
        self,
        tmp_path: Path,
        capsys: pytest.CaptureFixture[str],
        words: list[str],
    ) -> None:
        tree = _tree(tmp_path, {"scrub-performance": _script(["1"])})
        jobs, _ = self._jobs(tree, capsys, *words)
        assert [j["shape"] for j in jobs] == ["single"]

    def test_env_defaults_give_way_to_the_suites_own(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        suite = "recovery-mds-scale"
        tree = _tree(tmp_path, {suite: _script(["failover_mds"])})
        jobs, _ = self._jobs(tree, capsys, suite)
        assert "DURATION=1800" in jobs[0]["env"]
        jobs, _ = self._jobs(tree, capsys, f"{suite}:DURATION=86400")
        env = jobs[0]["env"]
        assert [e for e in env if e.startswith("DURATION=")] == [
            "DURATION=86400"
        ]
        assert "FAILURE_MODE=HARD" in env

    @pytest.mark.parametrize("built", [False, True])
    def test_selinux_suite_without_the_image(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
        built: bool,
    ) -> None:
        problem = None if built else "no selinux image"
        monkeypatch.setattr(queue_plan, "variant_problem", lambda c, s: problem)
        tree = _tree(tmp_path, {"sanity-selinux": _script(["1"])})
        jobs, err = self._jobs(tree, capsys, "sanity-selinux")
        assert jobs[0]["shape"].endswith("selinux1" if built else "single")
        assert ("sanity-selinux will skip" in err) is not built

    def test_no_empty_job_when_every_subtest_has_a_need(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        monkeypatch.setattr(queue_plan, "zfs_shape_problem", lambda *_: None)
        tree = _tree(tmp_path, {"sanity-lsnapshot": _script(["0", "1a"])})
        jobs, _ = self._jobs(tree, capsys, "sanity-lsnapshot")
        assert [j["tests"] for j in jobs] == [["0", "1a"]]


@pytest.mark.parametrize(
    "kind,flag",
    [("single", "--create-opt"), ("cluster", "--cluster-create-opt")],
)
@pytest.mark.usefixtures("x86_host")
def test_create_overrides_match_fork_planning(
    kind, flag, tmp_path, monkeypatch
):
    monkeypatch.setattr(suite_fork, "is_macos", lambda: False)
    parser = ltvm.build_parser()
    args = parser.parse_args(
        [
            "suite",
            "queue",
            "--lustre-tree",
            str(tmp_path),
            "sanity@" + kind,
            f"{flag}=--vcpus",
            f"{flag}=8",
            f"{flag}=--mem=4096",
            f"{flag}=--disk-size=1g",
        ]
    )
    cfg = queue_command.config_from_args(args)
    ops = queue_ops.Ops(cfg, tmp_path)
    shape = ops.spec(kind)
    nodes, cpus, mem = ss.size(shape)
    launch = ltvm.parse_cli(parser, ops.create_argv("co1", kind))
    assert cpus == nodes * launch.vcpus == nodes * 8
    assert mem == nodes * launch.mem == nodes * 4096
    assert launch.disk_size == shape["disk"] == "1G"
    assert (
        suite_fork.job_problem(
            cfg, shape, Job(id="1", suite="sanity", tests=["0"])
        )
        is None
    )
    assert ops.spec("single" if kind == "cluster" else "cluster")["vcpus"] == 4


@pytest.mark.parametrize(
    "option",
    ["--create-opt=--owner=other", "--cluster-create-opt=--owner-id=other"],
)
def test_queue_owner_cannot_be_overridden(option, tmp_path):
    args = ltvm.build_parser().parse_args(
        ["suite", "queue", "--lustre-tree", str(tmp_path), "sanity", option]
    )
    with pytest.raises(SystemExit):
        queue_command.config_from_args(args)


@pytest.mark.parametrize(
    "opts",
    [
        ["--shmrdma=/run/own.sock"],
        ["--nic", "shmnet:socket=/run/own.sock"],
        ["--node-nic=co1-c1=shmnet"],
        ["--no-ksm"],
    ],
)
def test_unmerged_even_when_ineligible_for_a_private_switch(opts):
    cfg = {"cluster_create_opts": opts}
    assert queue_ops.unmerged(cfg, ss.cluster_default(cfg))
    assert not queue_ops.unmerged(cfg, ss.single_default(cfg))
    assert suite_fork.split_switch_opts(opts)[0] == []


@pytest.mark.parametrize(
    "kind,flag",
    [("single", "--create-opt"), ("cluster", "--cluster-create-opt")],
)
@pytest.mark.usefixtures("x86_host")
def test_disk_options_reach_the_same_template(
    tmp_path, monkeypatch, kind, flag
):
    from ltvm_pkg import disk_floor

    monkeypatch.setattr(suite_fork, "is_macos", lambda: False)
    args = ["suite", "queue", "--lustre-tree", str(tmp_path), "sanity@" + kind]
    parser = ltvm.build_parser()

    def ops(*extra):
        return queue_ops.Ops(
            queue_command.config_from_args(
                parser.parse_args(args + list(extra))
            ),
            tmp_path,
        )

    direct = ops("--root-size=12G", "--disk-cache=writeback")
    forwarded = ops(
        flag + "=--root-size", flag + "=12G", flag + "=--disk-cache=writeback"
    )
    assert direct.create_argv("template", kind) == forwarded.create_argv(
        "template", kind
    )
    assert disk_floor.Growth.capacity(
        direct.spec(kind), direct.cfg
    ) == disk_floor.Growth.capacity(forwarded.spec(kind), forwarded.cfg)
    assert (
        suite_fork.job_problem(
            forwarded.cfg, forwarded.spec(kind), Job(id="1", suite="sanity")
        )
        is None
    )
    other = "cluster" if kind == "single" else "single"
    assert "--root-size" not in forwarded.create_argv("template", other)


@pytest.mark.parametrize(
    "target,expected", [("rocky9", "pinned"), ("rocky8", None)]
)
def test_template_uses_the_kernel_selected_for_create(
    target, expected, tmp_path, monkeypatch
):
    args = ltvm.build_parser().parse_args(
        [
            "suite",
            "queue",
            "--lustre-tree",
            str(tmp_path),
            "--kernel",
            "pinned",
            "--shape",
            f"named=cluster:target={target}",
            "sanity@named",
        ]
    )
    cfg = queue_command.config_from_args(args)
    ops = queue_ops.Ops(cfg, tmp_path)
    argv = ops.create_argv("template", "named")
    assert (
        argv[argv.index("--kernel") + 1] if "--kernel" in argv else None
    ) == expected
    monkeypatch.setattr(suite_fork, "resolve_os_artifacts", lambda *a, **kw: kw)
    assert suite_fork.artifacts(cfg, ops.spec("named"))[2]["kernel"] == expected
    assert ss.guests(cfg, ops.spec("named"))["client"][1] == expected
