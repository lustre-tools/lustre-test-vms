"""What a cluster shape says per server role, from the shape's SPEC to
`cluster create`, `cluster deploy` and the cluster block in local.sh."""

from __future__ import annotations

import argparse
import re
import subprocess
import tempfile
from pathlib import Path
from typing import Any

import pytest

from ltvm_pkg import (
    cluster_failover,
    disk_floor,
    queue_ops,
    queue_plan,
    suite_fork,
    vm_cluster,
    vm_state,
)
from ltvm_pkg import suite_shape as ss
from ltvm_pkg.queue_job import Job
from ltvm_pkg.vm_state import ClusterInfo, ClusterNode
from tests.test_parser_coverage import ltvm

CFG: dict[str, Any] = {
    "vcpus": 4,
    "mem": 1792,
    "mdt_disks": 2,
    "ost_disks": 4,
    "lustre_tree": "/t",
}


def _ops(spec: str, **cfg: Any) -> queue_ops.Ops:
    full = {**CFG, **cfg}
    shapes = {"s": ss.parse(spec, full)}
    return queue_ops.Ops({**full, "shapes": shapes}, Path("/q"))


def _options(argv: list[str], flag: str) -> list[str]:
    return [argv[i + 1] for i, a in enumerate(argv) if a == flag]


def _cluster(argv: list[str]) -> ClusterInfo:
    """The cluster a `cluster create` of *argv* would record."""
    args = ltvm.build_parser().parse_args(argv)
    nodes: list[ClusterNode] = [
        vm_cluster.parse_node_spec(s) for s in args.specs
    ]
    for i, n in enumerate(nodes):
        n.ip = f"10.0.0.{i + 1}"
        n.mgt_disk = args.mgt_disk and n.is_mgs
    pairs = dict(p.split("=") for p in args.failover or [])
    nodes += vm_cluster.failover_partners(nodes, pairs)
    return ClusterInfo(name=args.name, nodes=[vars(n) for n in nodes])


def _vars(text: str) -> dict[str, str]:
    return dict(re.findall(r"^(?:export )?(\w+)=(.*)$", text, re.M))


@pytest.mark.parametrize(
    "spec,mgsdev,ost1",
    [
        ("cluster:mgs=disk", "/dev/vdd", "/dev/vdb"),
        ("cluster:mgs=disk,servers=combined", "/dev/vdd", "/dev/vde"),
        ("cluster:mgs=oss", "/dev/vdb", "/dev/vdc"),
        ("cluster:mgs=separate", "/dev/vdb", "/dev/vdb"),
        ("cluster:mgs=combined", None, "/dev/vdb"),
    ],
)
def test_where_the_mgt_is(spec: str, mgsdev: str | None, ost1: str) -> None:
    ops = _ops(spec)
    cluster = _cluster(ops.create_argv("v", "s"))
    got = _vars(vm_cluster.generate_local_sh(cluster))
    assert got.get("MGSDEV") == mgsdev
    # MDT0 keeps its name wherever the MGT is.
    assert (got["MDSDEV1"], got["OSTDEV1"]) == ("/dev/vdb", ost1)
    targets = 2 + 4 + bool(mgsdev)
    counts = re.findall(r"COUNT:-(\d+)}", got["MDSCOUNT"] + got["OSTCOUNT"])
    assert sum(map(int, counts)) + cluster.mgs_node().own_mgt == targets
    assert disk_floor.data_disks(ops.spec("s")) == targets


def test_the_mgt_disk_fails_over_with_its_host() -> None:
    ops = _ops("cluster:mgs=disk,failover=mds")
    cluster = _cluster(ops.create_argv("v", "s"))
    got = _vars(vm_cluster.generate_local_sh(cluster))
    assert got["mgsfailover_HOST"] == got["mds1failover_HOST"] == "v-mds1f"
    facets = cluster_failover.node_facets(cluster)
    assert facets["v-mds1"] == ["mgs", "mds1", "mds2"]


def test_mgt_disk_shows_and_keys_the_timings() -> None:
    s = ss.parse("cluster:mgs=disk", CFG)
    assert ss.tag(s) == "cluster:mgs=disk"
    assert "MGT on its own disk" in ss.describe(s)


def test_the_most_nodes_autotest_gives() -> None:
    """8 MDS, 4 OSS and 4 clients, each server with a failover partner."""
    ops = _ops("cluster:mds=8,mdts=1,oss=4,osts=2,clients=4,failover=mds+oss")
    cluster = _cluster(ops.create_argv("v", "s"))
    assert len(cluster.get_nodes()) == 28 == ss.size(ops.spec("s"))[0]
    got = _vars(vm_cluster.generate_local_sh(cluster))
    assert got["mds8_HOST"] == "v-mds8"
    assert (got["ost4_HOST"], got["ost8_HOST"]) == ("v-oss2", "v-oss4")
    assert got["RCLIENTS"] == '"v-c2 v-c3 v-c4"'


@pytest.mark.parametrize(
    "spec,zfs_queue,deploy,tag",
    [
        ("cluster", False, [], "cluster"),
        ("cluster", True, ["--zfs"], "cluster"),
        ("cluster:zfs=1", False, ["--zfs"], "cluster:zfs=1"),
        # The same machine by another name has the same timings.
        ("cluster:mdt_fs=zfs,ost_fs=zfs", False, ["--zfs"], "cluster:zfs=1"),
        ("cluster:mdt_fs=ldiskfs", False, [], "cluster"),
        (
            "cluster:ost_fs=zfs",
            False,
            ["--fstype", "ldiskfs", "--ost-fstype=zfs"],
            "cluster:ost_fs=zfs",
        ),
        (
            "cluster:mdt_fs=zfs",
            False,
            ["--fstype", "zfs", "--ost-fstype=ldiskfs"],
            "cluster:zfs=1,ost_fs=ldiskfs",
        ),
        (
            "cluster:mdt_fs=ldiskfs",
            True,
            ["--fstype", "ldiskfs", "--ost-fstype=zfs"],
            "cluster:zfs=-1,ost_fs=zfs",
        ),
        (
            "cluster:mgs=disk,mgt_fs=zfs",
            False,
            ["--fstype", "ldiskfs", "--mgt-fstype=zfs"],
            "cluster:mgs=disk,mgt_fs=zfs",
        ),
        (
            "cluster:mdt_fs=wbcfs,ost_fs=wbcfs",
            False,
            ["--fstype", "wbcfs"],
            "cluster:mdt_fs=wbcfs,ost_fs=wbcfs",
        ),
    ],
)
def test_backends_reach_the_deploy(
    spec: str, zfs_queue: bool, deploy: list[str], tag: str
) -> None:
    ops = _ops(spec, zfs=zfs_queue)
    argv = ops.deploy_argv("v", "s")
    assert argv == ["cluster", "deploy", "v", "--lustre-tree", "/t", *deploy]
    ltvm.build_parser().parse_args(argv)
    assert ss.tag(ops.spec("s")) == tag


@pytest.mark.parametrize(
    "spec",
    [
        "cluster:mdt_fs=xfs",
        "cluster:zfs=1,mdt_fs=ldiskfs",
        "cluster:mgt_fs=zfs",
        "cluster:mdt_fs=wbcfs,failover=mds",
        "cluster:mdt_fs=wbcfs,mgs=disk",
        "cluster:ost_fs=zfs,ost_pi=4096,osts=1",
        "single:ost_fs=zfs",
    ],
)
def test_bad_backends(spec: str) -> None:
    with pytest.raises(ss.ShapeError):
        ss.parse(spec, CFG)


def test_a_mixed_cluster_is_no_fork() -> None:
    job = Job(id="1", suite="sanity", tests=["1"], env=[])
    assert not suite_fork.job_problem(CFG, ss.parse("cluster", CFG), job)
    for spec in ("ost_fs=zfs", "mdt_fs=wbcfs,ost_fs=wbcfs"):
        s = ss.parse(f"cluster:{spec}", CFG)
        assert suite_fork.job_problem(CFG, s, job)


def _sourced(text: str, env: str = "") -> list[str]:
    """MDS and OST backends the framework gets from local.sh, in the
    shell that reads it and in a script that one starts."""
    show = (
        '. "$0"; echo "${MDSFSTYPE:-$FSTYPE} ${OSTFSTYPE:-$FSTYPE}"; '
        "export FSTYPE"
    )
    save = "_ltvm_env_FSTYPE=${FSTYPE-}\n"
    script = f'{env} bash -c \'{show}; bash -c "$1" "$0"\' "$0" \'{show}\''
    with tempfile.NamedTemporaryFile("w", suffix=".sh") as f:
        f.write(save + text)
        f.flush()
        out = subprocess.run(
            ["bash", "-c", script, f.name],
            capture_output=True,
            text=True,
            check=True,
        )
    return out.stdout.splitlines()


def test_local_sh_names_each_backend() -> None:
    cluster = _cluster(_ops("cluster").create_argv("v", "s"))
    text = vm_cluster.generate_local_sh(
        cluster, fstype="ldiskfs", fstypes={"ost": "zfs"}
    )
    assert _sourced(text) == ["ldiskfs zfs"] * 2
    # A job's FSTYPE still wins, for every target.
    assert _sourced(text, "FSTYPE=zfs") == ["zfs zfs"] * 2


class TestDeployBackends:
    def _get(
        self, spec: str = "cluster", fstype: str | None = None, **args: Any
    ) -> tuple[str, dict[str, str]]:
        cluster = _cluster(_ops(spec).create_argv("v", "s"))
        cluster.fstype, cluster.fstypes = "ldiskfs", {"ost": "zfs"}
        ns = argparse.Namespace(**args)
        return vm_cluster._backends(ns, cluster, fstype, "rhel")

    def test_a_plain_deploy_keeps_them(self) -> None:
        assert self._get() == ("ldiskfs", {"ost": "zfs"})

    def test_fstype_is_for_every_target(self) -> None:
        assert self._get(fstype="zfs") == ("zfs", {})
        assert self._get(fstype="zfs", mdt_fstype="ldiskfs") == (
            "zfs",
            {"mdt": "ldiskfs"},
        )

    def test_one_kind_leaves_the_others(self) -> None:
        got = self._get("cluster:mgs=disk", mgt_fstype="zfs")
        assert got == ("ldiskfs", {"ost": "zfs", "mgt": "zfs"})

    @pytest.mark.parametrize(
        "spec,args",
        [
            ("cluster", {"mgt_fstype": "zfs"}),
            ("cluster:mgs=disk", {"fstype": "wbcfs"}),
            ("cluster:failover=oss", {"ost_fstype": "wbcfs"}),
        ],
    )
    def test_refused(self, spec: str, args: dict[str, str]) -> None:
        with pytest.raises(SystemExit):
            self._get(spec, **args)

    def test_the_record_keeps_them(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(vm_state, "SOCKETS", tmp_path)
        cluster = _cluster(_ops("cluster:mgs=disk").create_argv("v", "s"))
        cluster.fstypes = {"ost": "zfs"}
        cluster.save()
        got = ClusterInfo.load("v")
        assert got.fstypes == {"ost": "zfs"}
        assert got.mgs_node().own_mgt


def test_headers_are_checked_against_each_backend(tmp_path: Path) -> None:
    from ltvm_pkg import ltsh_header, ltsh_placement

    spec = ss.parse("cluster:ost_fs=zfs", CFG)
    place = ltsh_placement.Inventory(tmp_path, {**CFG, "shapes": {"s": spec}})
    machine, _ = place.machine(
        ltsh_header.Header(tmp_path / "test_1.ltsh", {}),
        spec,
        {},
        "rocky9",
        None,
    )
    assert machine.fstypes == {"mds1": "ldiskfs", "ost1": "zfs"}


def _node_options(argv: list[str]) -> dict[str, list[str]]:
    ltvm.build_parser().parse_args(argv)
    return {
        w: _options(argv, f"--node-{w}")
        for w in ("target", "kernel", "variant")
    }


def test_each_server_role_has_its_own_build() -> None:
    ops = _ops(
        "cluster:mds=2,mgs=separate,target=ubuntu2404,server_target=rocky9,"
        "server_kernel=5.14-rhel9.9,oss_target=rocky8,mds_kernel=5.14-rhel9.8,"
        "mgs_variant=selinux"
    )
    argv = ops.create_argv("v", "s")
    assert _options(argv, "--target") == ["ubuntu2404"]
    assert _node_options(argv) == {
        "target": [
            "v-mgs=rocky9",
            "v-mds1=rocky9",
            "v-mds2=rocky9",
            "v-oss1=rocky8",
        ],
        # Not the OSS: the kernel is one of rocky9's.
        "kernel": [
            "v-mgs=5.14-rhel9.9",
            "v-mds1=5.14-rhel9.8",
            "v-mds2=5.14-rhel9.8",
        ],
        "variant": ["v-mgs=selinux"],
    }
    assert ss.guests(ops.cfg, ops.spec("s")) == {
        "client": ("ubuntu2404", None, "base"),
        "mgs": ("rocky9", "5.14-rhel9.9", "selinux"),
        "mds": ("rocky9", "5.14-rhel9.8", "base"),
        "oss": ("rocky8", None, "base"),
    }
    assert len(ops.deploy_argvs("v", "s")) == 1


@pytest.mark.parametrize(
    "spec,cluster_wide,nodes",
    [
        ("selinux=1", [], ["v-c1=selinux", "v-c2=selinux"]),
        ("server_variant=selinux", [], ["v-mds1=selinux", "v-oss1=selinux"]),
        ("oss_variant=selinux", [], ["v-oss1=selinux"]),
        (
            "selinux=1,mds_variant=selinux",
            [],
            ["v-c1=selinux", "v-c2=selinux", "v-mds1=selinux"],
        ),
        ("variant=mofed-24", ["mofed-24"], []),
        (
            "variant=mofed-24,server_variant=base",
            ["mofed-24"],
            ["v-mds1=base", "v-oss1=base"],
        ),
    ],
)
def test_variants(spec: str, cluster_wide: list[str], nodes: list[str]) -> None:
    ops = _ops(f"cluster:{spec}")
    argv = ops.create_argv("v", "s")
    assert _options(argv, "--variant") == cluster_wide
    assert _node_options(argv)["variant"] == nodes
    shape = ops.spec("s")
    assert ss.tag(shape) == f"cluster:{spec}"
    assert ss.describe(shape) != ss.describe(ss.parse("cluster", CFG))
    job = Job(id="1", suite="sanity", tests=["1"], env=[])
    problem = suite_fork.job_problem(CFG, shape, job)
    assert bool(problem) == bool(nodes)


def test_a_single_vm_boots_its_variant() -> None:
    ops = _ops("single:variant=mofed-24")
    assert _options(ops.create_argv("v", "s"), "--variant") == ["mofed-24"]
    assert ss.tag(ops.spec("s"), CFG) == "single:variant=mofed-24"


@pytest.mark.parametrize(
    "spec",
    [
        "cluster:variant=selinux",
        "cluster:variant=mofed-24,selinux=1",
        "single:variant=selinux",
        "single:server_variant=selinux",
        "cluster:servers=combined,mds_target=rocky9",
        "cluster:mgs_target=rocky9",
        "cluster:mgs=disk,mgs_kernel=k",
        "cluster:oss_kernel=a b",
    ],
)
def test_bad_builds(spec: str) -> None:
    with pytest.raises(ss.ShapeError):
        ss.parse(spec, CFG)


def test_a_missing_server_image_stops_the_queue_early(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def resolve(target: str, *, kernel: str | None, **_: str) -> None:
        if kernel == "5.14-rhel9.4":
            raise FileNotFoundError(target)

    monkeypatch.setattr(vm_state, "resolve_os_artifacts", resolve)
    job = Job(id="1", suite="sanity", shape="s", kind="cluster")
    good = _ops("cluster:mds_kernel=5.14-rhel9.8,target=rocky9")
    queue_plan.check_variants(good.cfg, [job])
    bad = _ops("cluster:mds_kernel=5.14-rhel9.4,target=rocky9")
    with pytest.raises(SystemExit):
        queue_plan.check_variants(bad.cfg, [job])
    err = capsys.readouterr().err
    assert "ltvm build image rocky9 --kernel 5.14-rhel9.4" in err


@pytest.mark.parametrize(
    "spec,node,roles",
    [
        ("run_from=mds1", "v-mds1", "mgs+mds+client"),
        ("mds=2,run_from=mds2", "v-mds2", "mds+client"),
        ("oss=2,run_from=oss2", "v-oss2", "oss+client"),
        ("mgs=separate,run_from=mgs", "v-mgs", "mgs+client"),
        (
            "servers=combined,clients=1,run_from=mds1",
            "v-srv",
            "mgs+mds+oss+client",
        ),
    ],
)
def test_suites_run_from_a_server(spec: str, node: str, roles: str) -> None:
    ops = _ops(f"cluster:{spec}")
    argv = ops.create_argv("v", "s")
    assert any(a.split(":")[:2] == [roles, node] for a in argv)
    cluster = _cluster(argv)
    assert cluster.local_node().name == node
    shape = ops.spec("s")
    assert ss.tag(shape) != "cluster"
    assert "run from" in ss.describe(shape)
    # The shape's own clients are the remote ones.
    text = vm_cluster.generate_local_sh(cluster)
    remote = " ".join(f"v-c{i}" for i in range(1, shape["clients"] + 1))
    assert f'RCLIENTS="{remote}"' in text


@pytest.mark.parametrize(
    "spec",
    [
        "single:run_from=mds1",
        "cluster:run_from=c1",
        "cluster:run_from=mds2",
        "cluster:run_from=mgs",
        "cluster:servers=combined,run_from=oss1",
        "cluster:run_from=mds1,ssk=1",
        "cluster:run_from=mds1,failover=mds",
    ],
)
def test_bad_run_from(spec: str) -> None:
    with pytest.raises(ss.ShapeError):
        ss.parse(spec, CFG)


def test_no_run_from_in_an_interop_queue() -> None:
    cfg = {**CFG, "interop": {"label": "s1-c2", "server_tree": "/s"}}
    with pytest.raises(ss.ShapeError):
        ss.parse("cluster:run_from=mds1", cfg)
