"""suite_queue with job shapes: single VMs and clusters in one queue,
the split of a suite between them, timings and cost per shape.  ltvm and
the guest are replaced, as in test_suite_queue."""

from __future__ import annotations

import argparse
import copy
import json
import os
import signal
import subprocess
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from ltvm_pkg import (
    podman_run,
    queue_base,
    queue_command,
    queue_ops,
    queue_plan,
    queue_summary,
    suite_timings,
    suite_watch,
    vm_fork,
)
from ltvm_pkg import suite_plan as sp
from ltvm_pkg import suite_queue as sq
from ltvm_pkg import suite_shape as ss
from ltvm_pkg.queue_job import Job, dumps
from ltvm_pkg.vm_state import (
    EXIT_ERROR,
    EXIT_OK,
    ClusterInfo,
    ClusterNotFound,
    VMInfo,
    VMNotFound,
)
from tests.test_suite_plan import _script, _tree
from tests.test_suite_queue import FakeOps, _args, _job, _pass, _queue

CFG: dict[str, Any] = {"vcpus": 2, "mem": 3072, "mdt_disks": 1, "ost_disks": 2}


@pytest.fixture(autouse=True)
def _store(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("LTVM_SUITE_TIMINGS", str(tmp_path / "timings.json"))


def _cjob(jid: str, tests: list[str], est: int, shape: str = "cluster"):
    j = _job(jid, tests, est)
    j.shape = shape
    j.kind = "cluster" if shape.startswith("c") else "single"
    return j


def _shapes(*defs: str, wanted: tuple[str, ...] = ()) -> dict[str, Any]:
    return ss.shapes_from_args(list(defs), CFG, wanted)


class TestShapes:
    def test_the_default_cluster_is_octobers(self) -> None:
        c = _shapes()["cluster"]
        assert ss.node_specs("q-cl1", c) == [
            "mgs+mds:q-cl1-mds1:2",
            "oss:q-cl1-oss1:4",
            "client:q-cl1-c1",
            "client:q-cl1-c2",
        ]
        assert ss.size(c) == (4, 8, 6144)
        assert ss.tag(c) == "cluster"
        assert ss.failover_pairs("q-cl1", c) == []

    def test_counts_mgs_and_failover(self) -> None:
        c = ss.parse("cluster:mds=2,clients=3,mgs=separate,failover=mds", CFG)
        assert ss.node_specs("x", c) == [
            "mgs:x-mgs",
            "mds:x-mds1:2",
            "mds:x-mds2:2",
            "oss:x-oss1:4",
            "client:x-c1",
            "client:x-c2",
            "client:x-c3",
        ]
        assert ss.failover_pairs("x", c) == [
            "x-mds1f=x-mds1",
            "x-mds2f=x-mds2",
        ]
        assert ss.node_names("x", c)[-1] == "x-mds2f"
        assert ss.size(c)[0] == 9
        assert ss.tag(c) == "cluster:mds=2,clients=3,mgs=separate,failover=mds"
        c = ss.parse("cluster:mgs=oss", CFG)
        assert ss.node_specs("x", c)[1] == "mgs+oss:x-oss1:4"

    def test_mdt_placement_defaults_to_round_robin(self) -> None:
        """Autotest's placement needs no option and keys no timings;
        the old one is asked for, passed to deploy and kept apart."""
        c = ss.parse("cluster:mds=2", CFG)
        assert c["mdt_placement"] == "round-robin"
        assert ss.deploy_args(c) == []
        assert ss.tag(c) == "cluster:mds=2"
        assert "consecutive" not in ss.describe(c)
        c = ss.parse("cluster:mds=2,mdt_placement=consecutive", CFG)
        assert ss.deploy_args(c) == ["--mdt-placement", "consecutive"]
        assert ss.tag(c) == "cluster:mds=2,mdt_placement=consecutive"
        assert "MDTs consecutive" in ss.describe(c)
        with pytest.raises(ss.ShapeError):
            ss.parse("cluster:mdt_placement=striped", CFG)
        # A queue.json written before the setting existed.
        old = {k: v for k, v in c.items() if k != "mdt_placement"}
        assert ss.deploy_args(old) == []
        assert ss.tag(old) == "cluster:mds=2"

    def test_a_separate_mgt_on_a_single_vm(self) -> None:
        s = ss.parse("single:mgs=1,mdts=4", CFG)
        assert ss.single_env(s) == ["MDSCOUNT=4", "MGSDEV=/dev/vdf"]
        # Against the queue's own single VM: 4 MDTs is a layout of its
        # own, not the plain VM's timings.
        assert ss.tag(s, CFG) == "single:mdts=4,mgs=1"
        assert ss.tag(ss.parse("single:mdts=1", CFG), CFG) == ""
        assert ss.single_env(_shapes()["single"]) == []
        assert ss.tag(_shapes()["single"], CFG) == ""
        assert ss.tag(ss.parse("cluster:nics=2", CFG)) == "cluster:nics=2"
        ops = queue_ops.Ops({**CFG, "shapes": {"mgt": s}}, Path("/q"))
        argv = ops.create_argv("v", "mgt")
        assert argv[argv.index("--mdt-disks") + 1] == "5"

    def test_fs2_disks_on_a_single_vm(self) -> None:
        s = ss.parse("single:fs2=1", CFG)
        # vdb the MDT, vdc fs2mds; vdd vde the OSTs, vdf vdg fs2/fs3ost.
        assert ss.single_disks(s) == (2, 4)
        assert ss.single_env(s) == [
            "MDSCOUNT=1",
            "OSTCOUNT=2",
            "ost3_dev=/tmp/ltvm-ost3",
            "ost4_dev=/tmp/ltvm-ost4",
            "fs2mds_DEV=/dev/vdc",
            "fs2ost_DEV=/dev/vdf",
            "fs3ost_DEV=/dev/vdg",
        ]
        s = ss.parse("single:fs2=1,mgs=1,mdts=2", CFG)
        assert ss.single_disks(s) == (4, 4)
        assert ss.single_env(s) == [
            "MDSCOUNT=2",
            "MGSDEV=/dev/vdd",
            "OSTCOUNT=2",
            "ost3_dev=/tmp/ltvm-ost3",
            "ost4_dev=/tmp/ltvm-ost4",
            "fs2mds_DEV=/dev/vde",
            "fs2ost_DEV=/dev/vdh",
            "fs3ost_DEV=/dev/vdi",
        ]
        assert ss.tag(s, CFG) == "single:mdts=2,mgs=1,fs2=1"
        ops = queue_ops.Ops({**CFG, "shapes": {"fs2": s}}, Path("/q"))
        argv = ops.create_argv("v", "fs2")
        assert argv[argv.index("--mdt-disks") + 1] == "4"
        assert argv[argv.index("--ost-disks") + 1] == "4"
        assert "--nic" not in argv
        assert "fs2 disks" in ss.describe(s)

    def test_a_lowercase_disk_size_is_accepted(self) -> None:
        cfg = {**CFG, "disk_size": "2g"}
        assert ss.parse("single:fs2=1", cfg)["disk"] == "2G"
        assert ss.parse("cluster:clients=1", cfg)["disk"] == "2G"
        assert ss.parse("single:disk=400m", CFG)["disk"] == "400M"

    def test_a_single_shape_sets_its_own_disk_size(self) -> None:
        s = ss.parse("single:disk=400M", CFG)
        ops = queue_ops.Ops({**CFG, "shapes": {"small": s}}, Path("/q"))
        argv = ops.create_argv("v", "small")
        assert argv[argv.index("--disk-size") + 1] == "400M"
        cfg = {**CFG, "disk_size": "3G"}
        ops = queue_ops.Ops(
            {**cfg, "shapes": ss.shapes_from_args([], cfg)}, Path("/q")
        )
        argv = ops.create_argv("v", "single")
        assert argv[argv.index("--disk-size") + 1] == "3G"
        with pytest.raises(ss.ShapeError):
            ss.parse("single:disk=big", CFG)

    @pytest.mark.parametrize("kind", ["single", "cluster"])
    @pytest.mark.parametrize(
        "size",
        ["3000", "1T", "200G", "101G", "4096K", "1M", "0G"]
        + ["64M", "100G", "3g"],
    )
    def test_a_shape_takes_the_disk_sizes_create_takes(
        self, kind: str, size: str
    ) -> None:
        from ltvm_pkg import disk_floor, vm_commands

        try:
            want = vm_commands._parse_disk_size(size)
        except SystemExit:
            with pytest.raises(ss.ShapeError, match="disk"):
                ss.parse(f"{kind}:disk={size}", CFG)
            with pytest.raises(ss.ShapeError, match="disk"):
                ss.shapes_from_args([], {**CFG, "disk_size": size})
            return
        shape = ss.parse(f"{kind}:disk={size}", CFG)
        assert ss._disk_bytes(shape["disk"]) == want
        assert disk_floor.disk_size(shape) == want

    def test_resuming_a_queue_with_a_refused_disk_size_says_so(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        monkeypatch.setattr(queue_command, "_run", lambda q, held: 0)
        shapes = ss.shapes_from_args([], CFG)
        shapes["old"] = {**shapes["single"], "disk": "3000"}
        shapes["unused"] = {**shapes["single"], "disk": "1T"}
        job = _cjob("a", ["1"], 60, "old")
        state = {"config": {**CFG, "shapes": shapes}, "jobs": [job], "vms": []}
        (tmp_path / queue_base.STATE).write_text(dumps(state))
        with pytest.raises(SystemExit):
            queue_command.cmd_suite_queue(
                _args(resume=str(tmp_path), suites=[], json=False, max_vms=None)
            )
        err = capsys.readouterr().err
        assert "'old'" in err and "not 3000" in err
        with pytest.raises(ss.ShapeError):
            ss._disk_bytes("3000")

    def test_resuming_may_turn_the_hang_limit_off(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        ran: list[dict[str, Any]] = []
        monkeypatch.setattr(
            queue_command, "_run", lambda q, held: ran.append(q.cfg) or 0
        )
        cfg = {**CFG, "shapes": ss.shapes_from_args([], CFG)}
        job = _cjob("a", ["1"], 60, "single")
        for given, want in ((None, 45.0), (0.0, 0.0)):
            state = {"config": {**cfg, "hang_minutes": 45.0}, "jobs": [job]}
            (tmp_path / queue_base.STATE).write_text(
                dumps({**state, "vms": []})
            )
            queue_command.cmd_suite_queue(
                _args(
                    resume=str(tmp_path),
                    suites=[],
                    json=False,
                    max_vms=None,
                    hang_minutes=given,
                )
            )
            assert ran.pop()["hang_minutes"] == want

    def test_a_disk_need_wants_a_suffix(self) -> None:
        assert ss.parse_need("disk>=5G") == [("disk", ">=", "5G")]
        with pytest.raises(ss.ShapeError):
            ss.parse_need("disk>=3000")

    def test_slow_and_nics_key_their_own_timings(self) -> None:
        s = ss.parse("single:slow=1,nics=2", CFG)
        assert ss.tag(s, CFG) == "single:nics=2,slow=1"
        assert ss.nic_args(s) == ["--nic", "tcp:net=tcp0"] * 2
        assert ss.nic_args(ss.parse("single", CFG)) == []
        assert ss.single_env(s) == []
        assert "SLOW=yes" in ss.describe(s)
        c = ss.parse("cluster:slow=1", CFG)
        assert ss.tag(c) == "cluster:slow=1"
        assert "SLOW=yes" in ss.describe(c)
        # A shape kept in an older queue.json lacks the new keys and
        # keeps its tag.
        old = {k: v for k, v in ss.parse("cluster", CFG).items()}
        del old["slow"]
        assert ss.tag(old) == "cluster"
        old = {**ss.parse("single:mdts=4", CFG)}
        del old["fs2"], old["slow"]
        assert ss.tag(old, CFG) == "single:mdts=4"

    def test_an_ipv6_cluster_gets_a_nic_and_deploys_on_ipv6(self) -> None:
        c = ss.parse("cluster:ipv6=1", CFG)
        # eth0 has no IPv6 address, so one NIC beside it carries LNet.
        assert ss.nic_args(c) == ["--nic", "tcp:net=tcp0"]
        assert ss.deploy_args(c) == ["--ip-family", "ipv6"]
        assert ss.tag(c) == "cluster:ipv6=1"
        assert "IPv6 NIDs" in ss.describe(c)
        c = ss.parse("cluster:ipv6=1,nics=2", CFG)
        assert ss.nic_args(c) == ["--nic", "tcp:net=tcp0"] * 2
        plain = ss.parse("cluster", CFG)
        assert ss.nic_args(plain) == [] and ss.deploy_args(plain) == []
        # A shape kept in an older queue.json has no ipv6 key.
        old = dict(plain)
        del old["ipv6"]
        assert ss.deploy_args(old) == [] and ss.tag(old) == "cluster"

    def test_the_ipv6_preset_is_review_dne_ipv6(self) -> None:
        c = _shapes(wanted=("ipv6",))["ipv6"]
        # Autotest: 2 MDS nodes with 4 MDTs, 1 OSS with 8 OSTs, 2 clients.
        assert ss.node_specs("x", c) == [
            "mgs+mds:x-mds1:2",
            "mds:x-mds2:2",
            "oss:x-oss1:8",
            "client:x-c1",
            "client:x-c2",
        ]
        assert c["ipv6"] == 1
        assert ss.tag(c) == "cluster:mds=2,osts=8,ipv6=1"
        # --shape replaces a preset of the same name.
        shapes = _shapes("ipv6=cluster:clients=3", wanted=("ipv6",))
        assert shapes["ipv6"]["ipv6"] == 0

    @pytest.mark.parametrize(
        "spec",
        [
            "single:fs2=2",
            "single:slow=yes",
            "cluster:fs2=1",
            "pair",
            "cluster:clients=x",
            "cluster:color=red",
            "cluster:mgs=moon",
            "cluster:failover=client",
            "cluster:clients=0",
            "single:mgs=2",
            "single:clients=2",
            "single:ipv6=1",
            "cluster:ipv6=2",
        ],
    )
    def test_refused(self, spec: str) -> None:
        with pytest.raises(ss.ShapeError):
            ss.parse(spec, CFG)

    def test_named_shapes(self) -> None:
        shapes = _shapes("c3=cluster:clients=3", "cluster=cluster:oss=2")
        assert shapes["c3"]["clients"] == 3
        assert shapes["cluster"]["oss"] == 2
        with pytest.raises(ss.ShapeError):
            _shapes("C3=cluster")


class TestClusterOps:
    def _ops(self, **cfg: Any) -> queue_ops.Ops:
        base = {
            **CFG,
            "owner": "suite-queue:/q",
            "target": "rocky9",
            "lustre_tree": "/t",
            "create_wait": 60,
            "zfs": False,
        }
        base.update(cfg)
        base["shapes"] = ss.shapes_from_args(
            list(cfg.get("defs", [])), base, cfg.get("wanted", ())
        )
        return queue_ops.Ops(base, Path("/q"))

    @pytest.mark.parametrize("source", [None, Path("/q/source.json")])
    def test_queue_never_nests_a_cluster_fork(self, source, monkeypatch):
        ops = self._ops()
        calls = []
        monkeypatch.setattr(
            ops, "_ltvm", lambda *args: calls.append(args) or True
        )
        assert ops.create("co1-cl", "cluster", source)
        _, argv, _, env = calls.pop()
        assert ("--no-fork" in argv) == (source is None)
        assert env.get(vm_fork.SOURCE_NODES) == (
            str(source) if source else None
        )
        assert "--require-new" not in argv
        assert ops.create("co1-single", "single", source)
        single = calls.pop()[1]
        assert "--no-fork" not in single
        assert "--require-new" in single
        assert "--require-new" not in ops.create_argv("co1-single")

    @pytest.mark.parametrize(
        "fork,snapshots,disable",
        [(True, False, False), (False, False, True), (True, True, True)],
    )
    def test_ordinary_cluster_boot_policy(
        self, fork, snapshots, disable, monkeypatch
    ):
        ops = self._ops(fork=fork, snapshots=snapshots, zfs=True)
        calls = []
        monkeypatch.setattr(
            ops, "_ltvm", lambda *args: calls.append(args) or True
        )
        assert ops.create("co1-cl", "cluster")
        _, argv, _, env = calls.pop()
        assert ("--no-fork" in argv) is disable
        assert vm_fork.SOURCE_NODES not in env

    def test_create_and_deploy_argv(self) -> None:
        ops = self._ops(cluster_create_opts=["--pin"], zfs=True)
        assert ops.create_argv("q-cl1", "cluster") == [
            "cluster",
            "create",
            "q-cl1",
            "--target",
            "rocky9",
            "--vcpus",
            "2",
            "--mem",
            "1536",
            "--disk-size",
            "3G",
            "--pin",
            "--wait",
            "60",
            "mgs+mds:q-cl1-mds1:2",
            "oss:q-cl1-oss1:4",
            "client:q-cl1-c1",
            "client:q-cl1-c2",
        ]
        assert ops.deploy_argv("q-cl1", "cluster") == [
            "cluster",
            "deploy",
            "q-cl1",
            "--lustre-tree",
            "/t",
            "--zfs",
        ]
        ops = self._ops(defs=["seq=cluster:mds=2,mdt_placement=consecutive"])
        assert ops.deploy_argv("q-cl1", "seq")[-2:] == [
            "--mdt-placement",
            "consecutive",
        ]
        ops = self._ops(defs=["fo=cluster:failover=mds,nics=2"])
        argv = ops.create_argv("q-cl1", "fo")
        assert argv[-2:] == ["--failover", "q-cl1-mds1f=q-cl1-mds1"]
        # Two LNet NICs: two beside eth0, both on tcp0.
        assert argv.count("--nic") == 2
        assert argv[argv.index("--nic") + 1] == "tcp:net=tcp0"

    def test_an_ipv6_shape_creates_nics_and_deploys_on_ipv6(self) -> None:
        ops = self._ops(wanted=["ipv6"])
        argv = ops.create_argv("q-cl1", "ipv6")
        assert argv.count("--nic") == 1
        assert argv[argv.index("--nic") + 1] == "tcp:net=tcp0"
        assert argv[-5:] == [
            "mgs+mds:q-cl1-mds1:2",
            "mds:q-cl1-mds2:2",
            "oss:q-cl1-oss1:8",
            "client:q-cl1-c1",
            "client:q-cl1-c2",
        ]
        assert ops.deploy_argv("q-cl1", "ipv6") == [
            "cluster",
            "deploy",
            "q-cl1",
            "--lustre-tree",
            "/t",
            "--ip-family",
            "ipv6",
        ]
        assert "--ip-family" not in ops.deploy_argv("q-cl1", "cluster")

    def _fake_state(
        self,
        monkeypatch: pytest.MonkeyPatch,
        vms: dict[str, str | None],
        cluster: str | None,
    ) -> None:
        def vm_load(name: str) -> Any:
            if name not in vms:
                raise VMNotFound(name)
            return SimpleNamespace(
                owner_id=vms[name], vcpus=2, mem=2048, last_boot=100.0
            )

        def cl_load(name: str) -> Any:
            if cluster is None:
                raise ClusterNotFound(name)
            return SimpleNamespace(
                owner_id=cluster,
                get_nodes=lambda: [SimpleNamespace(name=n) for n in vms],
            )

        monkeypatch.setattr(VMInfo, "load", staticmethod(vm_load))
        monkeypatch.setattr(ClusterInfo, "load", staticmethod(cl_load))

    def test_owned_only_when_the_cluster_and_every_node_are(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        ops = self._ops()
        me = ops.owner
        nodes = ss.node_names("q-cl1", ops.spec("cluster"))
        self._fake_state(monkeypatch, {n: me for n in nodes}, me)
        assert ops.owned("q-cl1", "cluster") is True
        assert ops.resources("q-cl1", "cluster") == (8, 8192, 100.0, 4)
        self._fake_state(monkeypatch, {n: me for n in nodes}, "other")
        assert ops.owned("q-cl1", "cluster") is False
        # No record, but a node of its names belongs to someone else.
        self._fake_state(monkeypatch, {nodes[2]: "other"}, None)
        assert ops.owned("q-cl1", "cluster") is False
        self._fake_state(monkeypatch, {}, None)
        assert ops.owned("q-cl1", "cluster") is None
        assert not ops.exists("q-cl1", "cluster")

    def test_destroy_leaves_nodes_that_are_not_ours(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        ops = self._ops()
        nodes = ss.node_names("q-cl1", ops.spec("cluster"))
        # A create that failed left two of its nodes: one ours, one not.
        self._fake_state(
            monkeypatch, {nodes[0]: ops.owner, nodes[1]: "other"}, None
        )
        ran: list[list[str]] = []
        monkeypatch.setattr(
            ops, "_ltvm", lambda name, argv, timeout: ran.append(argv) or True
        )
        assert ops.destroy("q-cl1", "cluster")
        assert ran == [["destroy", nodes[0]]]
        self._fake_state(monkeypatch, {n: ops.owner for n in nodes}, ops.owner)
        ran.clear()
        ops.destroy("q-cl1", "cluster")
        assert ran[0] == ["cluster", "destroy", "q-cl1"]

    def test_a_jobs_shape_puts_its_mgt_in_the_environment(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        got: list[dict[str, Any]] = []
        monkeypatch.setattr(
            sq.suite_run,
            "start",
            lambda t, rid, suite, options: got.append(vars(options)),
        )
        ops = self._ops(defs=["mgt=single:mgs=1"])
        job = _cjob("conf-sanity+mgt", ["5f"], 60, shape="mgt")
        job.env = ["A=1"]
        ops.start("tt-q1", job, "x.1")
        assert got[0]["env"] == ["MDSCOUNT=1", "MGSDEV=/dev/vdc", "A=1"]
        assert got[0]["slow"] is False

    def test_a_slow_shape_runs_its_jobs_with_slow(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        got: list[dict[str, Any]] = []
        monkeypatch.setattr(
            sq.suite_run,
            "start",
            lambda t, rid, suite, options: got.append(vars(options)),
        )
        ops = self._ops(defs=["slow=single:slow=1", "sc=cluster:slow=1"])
        ops.start("tt-q1", _cjob("conf-sanity+slow", ["45"], 60, "slow"), "a")
        ops.start("tt-q1", _cjob("sanityn+sc", ["33a"], 60, "sc"), "b")
        ops.start("tt-q1", _job("conf-sanity.1of1", ["1"], 60), "c")
        assert [g["slow"] for g in got] == [True, True, False]
        assert got[0]["env"] == []


class TestSelinuxShapes:
    """selinux=1 boots a cluster's clients (a single VM whole) on the
    target's selinux variant, ssk=1 runs the jobs with SHARED_KEY=true,
    and target= gives the shape its own OS target; dne-selinux-ssk is
    Autotest's review-dne-selinux-ssk layout under one name."""

    def _ops(self, *defs: str, wanted: tuple[str, ...] = (), **cfg: Any):
        base = {
            **CFG,
            "owner": "suite-queue:/q",
            "target": "rocky9",
            "kernel": "5.14-rhel9.7",
            "lustre_tree": "/t",
            "create_wait": 60,
            "zfs": False,
            **cfg,
        }
        base["shapes"] = ss.shapes_from_args(list(defs), base, wanted)
        return queue_ops.Ops(base, Path("/q"))

    def test_the_preset_is_autotests_layout(self) -> None:
        s = ss.shapes_from_args([], CFG, ["dne-selinux-ssk"])["dne-selinux-ssk"]
        assert ss.node_specs("x", s) == [
            "mgs+mds:x-mds1:2",
            "mds:x-mds2:2",
            "oss:x-oss1:8",
            "client:x-c1",
            "client:x-c2",
        ]
        assert s["target"] == "rocky8"
        assert ss.env(s) == ["SHARED_KEY=true"]
        assert ss.tag(s) == (
            "cluster:mds=2,osts=8,selinux=1,ssk=1,target=rocky8"
        )
        d = ss.describe(s)
        assert "SELinux-enforcing clients" in d
        assert "SHARED_KEY=true" in d and "rocky8" in d

    def test_a_preset_is_made_only_when_named(self) -> None:
        assert set(ss.shapes_from_args([], CFG)) == {"single", "cluster"}
        shapes = ss.shapes_from_args(
            ["dne-selinux-ssk=cluster:selinux=1"], CFG, ["dne-selinux-ssk"]
        )
        # --shape redefines a preset.
        assert shapes["dne-selinux-ssk"]["mds"] == 1
        assert shapes["dne-selinux-ssk"]["ssk"] == 0

    def test_config_adds_the_presets_its_suites_name(self) -> None:
        args = argparse.Namespace(
            lustre_tree="/t",
            prefix=None,
            max_vms=None,
            max_clusters=None,
            chunk_minutes=20,
            os_target=None,
            kernel=None,
            vcpus=2,
            mem=3072,
            mdt_disks=1,
            ost_disks=2,
            disk_size=None,
            root_size=None,
            disk_cache=None,
            no_ksm=False,
            create_opt=[],
            deploy_opt=[],
            zfs=False,
            slow=False,
            debug_logs=False,
            job_timeout=None,
            create_wait=1800,
            shape=[],
            default_shape=None,
            suites=["sanity-selinux@dne-selinux-ssk", "sanity"],
        )
        cfg = queue_command.config_from_args(args)
        assert set(cfg["shapes"]) == {"single", "cluster", "dne-selinux-ssk"}
        args.suites = ["sanity"]
        assert set(queue_command.config_from_args(args)["shapes"]) == {
            "single",
            "cluster",
        }
        args.default_shape = "dne-selinux-ssk"
        assert (
            "dne-selinux-ssk" in queue_command.config_from_args(args)["shapes"]
        )

    def test_clients_boot_selinux_on_the_shapes_target(self) -> None:
        ops = self._ops(wanted=("dne-selinux-ssk",))
        argv = ops.create_argv("q-cl1", "dne-selinux-ssk")
        assert argv[argv.index("--target") + 1] == "rocky8"
        # The queue's kernel is a rocky9 one: not for rocky8 nodes.
        assert "--kernel" not in argv
        pairs = [
            argv[i + 1] for i, a in enumerate(argv) if a == "--node-variant"
        ]
        assert pairs == ["q-cl1-c1=selinux", "q-cl1-c2=selinux"]
        assert "--variant" not in argv
        # The queue's own shapes are as before.
        argv = ops.create_argv("q-cl1", "cluster")
        assert "--node-variant" not in argv
        assert argv[argv.index("--kernel") + 1] == "5.14-rhel9.7"

    def test_a_single_vm_boots_selinux_whole(self) -> None:
        ops = self._ops("se=single:selinux=1")
        argv = ops.create_argv("q1", "se")
        assert argv[argv.index("--variant") + 1] == "selinux"
        assert argv[2] == "rocky9"
        assert ss.tag(ops.spec("se"), CFG) == "single:selinux=1"
        assert ss.env(ops.spec("se")) == []
        assert ss.build_args("q1", ops.spec("single")) == []

    def test_a_shape_on_the_queues_own_target_keeps_its_kernel(self) -> None:
        ops = self._ops("se=cluster:selinux=1,target=rocky9")
        argv = ops.create_argv("q-cl1", "se")
        assert argv[argv.index("--kernel") + 1] == "5.14-rhel9.7"

    def test_ssk_jobs_run_with_shared_key(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        got: list[dict[str, Any]] = []
        monkeypatch.setattr(
            sq.suite_run,
            "start",
            lambda t, rid, suite, options: got.append(vars(options)),
        )
        ops = self._ops(wanted=("dne-selinux-ssk",))
        job = _cjob("sanity-sec+dne", ["0"], 60, shape="dne-selinux-ssk")
        job.env = ["SK_FLAVOR=ski"]
        ops.start("q-cl1", job, "a")
        assert got[0]["env"] == ["SHARED_KEY=true", "SK_FLAVOR=ski"]

    @pytest.mark.parametrize(
        "spec",
        [
            "single:ssk=1",
            "cluster:selinux=2",
            "cluster:ssk=yes",
            "cluster:target=rocky 8",
        ],
    )
    def test_refused(self, spec: str) -> None:
        with pytest.raises(ss.ShapeError):
            ss.parse(spec, CFG)

    def test_a_missing_variant_image_stops_the_queue_early(
        self,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        from ltvm_pkg import vm_state

        seen: list[tuple[str, Any, str]] = []

        def resolve(
            target: str,
            arch: str = "",
            kernel: Any = None,
            variant: str = "base",
        ) -> Any:
            seen.append((target, kernel, variant))
            raise FileNotFoundError("no image")

        monkeypatch.setattr(vm_state, "resolve_os_artifacts", resolve)
        ops = self._ops(wanted=("dne-selinux-ssk",))
        jobs = [
            _cjob("a", ["1"], 60, shape="dne-selinux-ssk"),
            _cjob("b", ["2"], 60),
        ]
        with pytest.raises(SystemExit):
            queue_plan.check_variants(ops.cfg, jobs)
        assert seen == [("rocky8", None, "selinux")]
        err = capsys.readouterr().err
        assert "ltvm build image rocky8 --variant selinux" in err
        # Nothing to check without a selinux shape.
        seen.clear()
        queue_plan.check_variants(ops.cfg, [_cjob("b", ["2"], 60)])
        assert seen == []


class TestMixedQueue:
    def test_each_job_runs_on_its_shape(self, tmp_path: Path) -> None:
        jobs = [
            _job("rs.1of2", ["0a", "0b"], 300),
            _job("rs.2of2", ["1", "2"], 200),
            _cjob("rs+cluster", ["61d", "66b"], 250),
            _cjob("sn+cluster", ["0"], 100),
        ]
        ops = FakeOps({j.id: [_pass(j.tests)] for j in jobs})
        q = _queue(tmp_path, jobs, ops, max_vms=1, max_clusters=1)
        q.run()
        assert all(j.state == "done" for j in jobs)
        on = {j.id: j.attempts[0]["vm"] for j in jobs}
        assert on == {
            "rs.1of2": "tt-q1",
            "rs.2of2": "tt-q1",
            "rs+cluster": "tt-q-cl1",
            "sn+cluster": "tt-q-cl1",
        }
        # Each machine made once and reused for its shape's jobs.
        assert sorted(ops.made) == [
            ("tt-q-cl1", "cluster"),
            ("tt-q1", "single"),
        ]
        assert ops.vms == set()
        recs = {r["name"]: r for r in q.state["vms"]}
        assert recs["tt-q-cl1"]["nodes"] == 4 and recs["tt-q1"]["nodes"] == 1
        # Timings go under each shape's key.
        store = sp.TimingStore()
        on_cluster = store.load()["fstypes"]["ldiskfs@cluster"]
        assert {s: set(t) for s, t in on_cluster.items()} == {
            "rs+cluster": {"61d", "66b"},
            "sn+cluster": {"0"},
        }
        assert set(store.durations("ldiskfs", "rs")) == {
            "0a",
            "0b",
            "1",
            "2",
        }

    def test_no_cluster_slot_no_cluster_job_taken(self, tmp_path: Path) -> None:
        jobs = [_job("a", ["1"], 60), _cjob("b+cluster", ["1"], 90)]
        ops = FakeOps({"a": [_pass(["1"])]})
        q = _queue(tmp_path, jobs, ops, max_vms=2, max_clusters=1)
        q.scheduler.refresh_resources()
        assert q.scheduler.take_ready("tt-q1", "single") is jobs[0]
        assert q.scheduler.take_ready("tt-q1", "single") is None
        assert q.scheduler.take_ready("tt-q-cl1", "cluster") is jobs[1]

    def test_a_slot_switches_shape_within_its_kind(
        self, tmp_path: Path
    ) -> None:
        jobs = [
            _job("a", ["1"], 300),
            _cjob("b+mgt", ["5f"], 100, shape="mgt"),
            _job("c", ["2"], 200),
        ]
        ops = FakeOps({j.id: [_pass(j.tests)] for j in jobs})
        q = _queue(
            tmp_path,
            jobs,
            ops,
            max_vms=1,
            shapes=_shapes("mgt=single:mgs=1"),
        )
        q.run()
        assert all(j.state == "done" for j in jobs)
        # Both single-shape jobs on one VM, then that VM remade as mgt.
        assert ops.made == [("tt-q1", "single"), ("tt-q1", "mgt")]
        assert [r["shape"] for r in q.state["vms"]] == ["single", "mgt"]

    def test_a_crashed_cluster_is_remade_and_the_job_retried(
        self, tmp_path: Path
    ) -> None:
        crash = {
            "verdict": "crash",
            "results": [("1", "PASS", 3)],
            "unfinished": "2",
        }
        jobs = [_cjob("rs+cluster", ["1", "2", "3"], 300)]
        ops = FakeOps({"rs+cluster": [crash, _pass(["2", "3"])]})
        q = _queue(tmp_path, jobs, ops, max_vms=1, max_clusters=1)
        q.run()
        assert jobs[0].state == "done"
        assert ops.made == [("tt-q-cl1", "cluster")] * 2
        assert ("save_crash", "tt-q-cl1") in ops.calls

    def test_resume_follows_a_cluster_run_and_destroys_strays(
        self, tmp_path: Path
    ) -> None:
        jobs = [_cjob("a+cluster", ["1"], 60), _job("b", ["1"], 60)]
        ops = FakeOps({"b": [_pass(["1"])]})
        q = _queue(tmp_path, jobs, ops, max_vms=1, max_clusters=1)
        t0 = queue_base.now()
        q.state["vms"] = [
            {
                "name": "tt-q-cl1",
                "index": 1,
                "shape": "cluster",
                "created": t0,
                "up": t0,
                "destroyed": None,
                "result": "up",
            },
            {
                "name": "tt-q1",
                "index": 1,
                "shape": "single",
                "created": t0,
                "up": t0,
                "destroyed": None,
                "result": "up",
            },
        ]
        ops.vms = {"tt-q-cl1", "tt-q1"}
        jobs[0].state = "running"
        jobs[0].vm = "tt-q-cl1"
        jobs[0].attempts = [
            {
                "n": 1,
                "vm": "tt-q-cl1",
                "shape": "cluster",
                "run_id": "a.1",
                "only": ["1"],
                "started": t0,
                "ended": None,
                "verdict": None,
                "dest": "jobs/a",
            }
        ]
        ops.runs["a.1"] = ("tt-q-cl1", _pass(["1"]))
        queue_command.prepare_resume(q)
        assert ("destroy", "tt-q1") in ops.calls
        assert ("destroy", "tt-q-cl1") not in ops.calls
        q.run()
        assert [j.state for j in jobs] == ["done", "done"]
        assert jobs[1].attempts[0]["vm"] == "tt-q1"
        assert ops.vms == set()


def test_setup_and_cleanup_count_only_when_they_fail(tmp_path: Path) -> None:
    jobs = [_job("sanity", ["1"], 60)]
    rows = [("setup", "PASS", 4), ("1", "PASS", 3), ("cleanup", "FAIL", 2)]
    ops = FakeOps({"sanity": [{"verdict": "done", "results": rows}]})
    q = _queue(tmp_path, jobs, ops, max_vms=1)
    q.run()
    s = queue_summary.summarize(tmp_path, q.state)["suites"][0]
    assert (s["pass"], s["fail"]) == (1, 1)


class TestCostPerShape:
    def test_cluster_hours_count_every_node(self, tmp_path: Path) -> None:
        single = _job("a", ["1"], 60)
        cl = _cjob("b+cluster", ["1"], 60)
        for j, vm, sh in ((single, "v1", "single"), (cl, "c1", "cluster")):
            j.state = "done"
            j.attempts = [
                {
                    "vm": vm,
                    "shape": sh,
                    "started": 1100.0,
                    "ended": 1700.0,
                    "verdict": "done",
                    "dest": f"jobs/{j.id}",
                }
            ]
        recs = [
            {
                "name": "v1",
                "shape": "single",
                "nodes": 1,
                "created": 1000.0,
                "booted": 1000.0,
                "up": 1100.0,
                "destroyed": 1900.0,
                "vcpus": 2,
                "mem": 3072,
            },
            {
                "name": "c1",
                "shape": "cluster",
                "nodes": 4,
                "created": 1000.0,
                "booted": 1000.0,
                "up": 1100.0,
                "destroyed": 1900.0,
                "vcpus": 8,
                "mem": 8192,
            },
        ]
        state = {
            "config": {},
            "jobs": [single, cl],
            "vms": recs,
            "started": 1000.0,
            "finished": 2000.0,
        }
        c = queue_summary.summarize(tmp_path, state)["cost"]
        h = 900 / 3600
        assert c["shapes"]["cluster"]["vm_hours"] == round(4 * h, 3)
        assert c["shapes"]["cluster"]["machine_hours"] == round(h, 3)
        assert c["shapes"]["cluster"]["vcpu_hours"] == round(8 * h, 3)
        assert c["shapes"]["cluster"]["gb_hours"] == round(8 * h, 3)
        assert c["shapes"]["cluster"]["busy_share"] == round(600 / 900, 3)
        assert c["shapes"]["single"]["vm_hours"] == round(h, 3)
        assert c["vm_hours"] == round(5 * h, 3)
        assert c["vcpu_hours"] == round(10 * h, 3)
        assert c["vms_made"] == 5 and c["machines_made"] == 2
        assert c["busy_share"] == round(1200 / 1800, 3)

    def test_print_has_a_line_per_shape(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        jobs = [_job("a", ["1"], 60), _cjob("b+cluster", ["1"], 60)]
        ops = FakeOps({j.id: [_pass(["1"])] for j in jobs})
        q = _queue(tmp_path, jobs, ops, max_vms=1, max_clusters=1)
        q.run()
        queue_summary.print_summary(queue_summary.summarize(tmp_path, q.state))
        out = capsys.readouterr().out
        assert "  single " in out and "  cluster " in out
        cluster = next(
            x for x in out.splitlines() if x.startswith("  cluster ")
        )
        assert "1 machine, 4 VMs" in cluster and "  total " in out


SUBSETS = {
    "rs": {
        "single": ["0a", "0b", "75", "80"],
        "cluster": ["75a", "61d"],
        "unsure": ["80"],
        "whole_suite_on_cluster": False,
    },
    "sec:SHARED_KEY=true": {
        "single": [],
        "cluster": ["1", "2"],
        "whole_suite_on_cluster": True,
    },
    "sec": {"single": ["1"], "cluster": ["2"]},
    "krb": {"single": [], "cluster": ["1"]},
}


def _subsets_tree(tmp_path: Path) -> tuple[Path, Path]:
    tree = _tree(
        tmp_path,
        {
            "rs.sh": _script(["0a", "0b", "61d", "75", "75a", "80", "90"]),
            "sec.sh": _script(["1", "2"]),
            "krb.sh": _script(["1"]),
            "plain.sh": _script(["1", "2"]),
        },
    )
    f = tmp_path / "subsets.json"
    f.write_text(json.dumps(SUBSETS))
    return tree, f


def _split(tmp_path: Path, suites: list[str], **kw: Any):
    tree, f = _subsets_tree(tmp_path)
    cfg = {
        **CFG,
        "shapes": _shapes(*kw.pop("defs", [])),
        "default_shape": kw.pop("default", "single"),
        "lustre_tree": str(tree),
    }
    args = _args(
        suites=suites, subtests_file=str(f), subtests_key="split", **kw
    )
    specs, sel = queue_plan.selections_from_args(args, cfg)
    jobs = sp.plan(specs, tree, 3600, selections=sel, ci=None)
    return args, specs, jobs, tree


class TestSplit:
    def test_every_subtest_once_on_the_shape_its_list_says(
        self, tmp_path: Path
    ) -> None:
        _, specs, jobs, _ = _split(tmp_path, ["rs"])
        by = {j.shape: j for j in jobs}
        assert set(by) == {"single", "cluster"}
        # 80 is in single and unsure: the cluster has it.  90 is in no
        # list: the cluster too.
        assert by["single"].only == ["0a", "0b", "75"]
        assert by["cluster"].only == ["61d", "75a", "80", "90"]
        assert by["single"].kind == "single"
        assert by["cluster"].kind == "cluster"
        assert by["cluster"].id == "rs+cluster"
        # --only 75 would run 75a too, which is the cluster's.
        assert by["single"].except_ == ["75a"]
        assert by["cluster"].except_ == []
        ran = [t for j in jobs for t in j.only]
        assert sorted(ran) == sorted(sp.list_subtests(_tree_of(tmp_path), "rs"))

    def test_file_keys_with_environment_and_whole_suites(
        self, tmp_path: Path
    ) -> None:
        _, specs, jobs, _ = _split(
            tmp_path, ["sec", "sec:SHARED_KEY=true", "krb", "plain"]
        )
        got = {(j.id, j.shape): j.only for j in jobs}
        assert got == {
            ("sec", "single"): ["1"],
            ("sec+cluster", "cluster"): ["2"],
            # Whole on the cluster, as one suite: no --only.
            ("sec+SHARED_KEY-true+cluster", "cluster"): None,
            ("krb+cluster", "cluster"): None,
            # No entry: whole, on the default shape.
            ("plain", "single"): None,
        }

    def test_with_no_suites_the_file_queues_its_entries(
        self, tmp_path: Path
    ) -> None:
        _, specs, jobs, _ = _split(tmp_path, [])
        assert {s.base_tag for s in specs} == {
            "rs",
            "sec",
            "sec+SHARED_KEY-true",
            "krb",
        }

    def test_a_named_shape_overrides_the_split(self, tmp_path: Path) -> None:
        _, specs, jobs, _ = _split(
            tmp_path,
            ["rs@c3"],
            defs=["c3=cluster:clients=3"],
            subtests=["rs=0a..61d"],
        )
        assert [(j.id, j.shape, j.kind) for j in jobs] == [
            ("rs+c3", "c3", "cluster")
        ]
        assert jobs[0].only == ["0a", "0b", "61d"]

    def test_command_line_narrows_both_shapes(self, tmp_path: Path) -> None:
        _, _, jobs, _ = _split(tmp_path, ["rs"], subtests=["rs=0b..75a"])
        assert {j.shape: j.only for j in jobs} == {
            "single": ["0b", "75"],
            "cluster": ["61d", "75a"],
        }

    def test_unknown_shape_refused(self, tmp_path: Path) -> None:
        with pytest.raises(sp.PlanError, match="no such shape"):
            _split(tmp_path, ["rs@nope"])

    def test_subtests_in_no_list_are_reported(self, tmp_path: Path) -> None:
        args, specs, _, tree = _split(tmp_path, ["rs", "sec"])
        assert queue_plan.unclassified(args, specs, tree) == {"rs": ["90"]}

    def test_a_single_key_reads_a_file_with_environment_keys(
        self, tmp_path: Path
    ) -> None:
        tree, f = _subsets_tree(tmp_path)
        args = _args(
            suites=["sec:SHARED_KEY=true", "sec"],
            subtests_file=str(f),
            subtests_key="cluster",
        )
        specs, sel = queue_plan.selections_from_args(args, {})
        jobs = sp.plan(specs, tree, 3600, selections=sel, ci=None)
        assert {j.id: j.only for j in jobs} == {
            "sec+SHARED_KEY-true": ["1", "2"],
            "sec": ["2"],
        }


class TestSplitToNamedShapes:
    def _run(self, tmp_path: Path, entry: dict[str, Any], defs: list[str]):
        tree = _tree(
            tmp_path,
            {"cs.sh": _script(["1", "5f", "21d", "24a", "30", "30a", "40"])},
        )
        f = tmp_path / "subsets.json"
        f.write_text(json.dumps({"cs": entry}))
        cfg = {**CFG, "shapes": _shapes(*defs), "default_shape": "single"}
        args = _args(suites=["cs"], subtests_file=str(f), subtests_key="split")
        specs, sel = queue_plan.selections_from_args(args, cfg)
        return sp.plan(specs, tree, 3600, selections=sel, ci=None)

    def test_a_shapes_list_takes_its_subtests_from_the_others(
        self, tmp_path: Path
    ) -> None:
        jobs = self._run(
            tmp_path,
            {
                "single": ["1", "5f", "21d", "30"],
                "cluster": ["40", "24a"],
                "shapes": {"mgt": ["5f", "21d"], "c3": ["30a", "24a"]},
            },
            ["mgt=single:mgs=1", "c3=cluster:clients=3"],
        )
        got = {j.shape: (j.only, j.except_) for j in jobs}
        assert got == {
            "single": (["1", "30"], ["30a"]),
            "mgt": (["5f", "21d"], []),
            "c3": (["24a", "30a"], []),
            "cluster": (["40"], []),
        }
        ran = sorted(t for j in jobs for t in j.only)
        assert ran == sorted(["1", "5f", "21d", "24a", "30", "30a", "40"])

    def test_a_whole_suite_cluster_leaves_out_a_shapes_list(
        self, tmp_path: Path
    ) -> None:
        jobs = self._run(
            tmp_path,
            {
                "cluster": ["1"],
                "whole_suite_on_cluster": True,
                "shapes": {"fo": ["40"]},
            },
            ["fo=cluster:failover=mds"],
        )
        got = {j.shape: j.only for j in jobs}
        assert got == {
            "fo": ["40"],
            "cluster": ["1", "5f", "21d", "24a", "30", "30a"],
        }

    def test_a_subtest_in_two_shapes_lists_is_refused(
        self, tmp_path: Path
    ) -> None:
        with pytest.raises(sp.PlanError, match="in shapes"):
            self._run(
                tmp_path,
                {"shapes": {"a": ["40"], "b": ["40"]}},
                ["a=single:mgs=1", "b=cluster:clients=3"],
            )

    def test_a_shape_the_queue_lacks_is_refused(self, tmp_path: Path) -> None:
        with pytest.raises(sp.PlanError, match="no such shape"):
            self._run(tmp_path, {"shapes": {"mgt": ["5f"]}}, [])


def _tree_of(tmp_path: Path) -> Path:
    return tmp_path / "tree"


class TestTimingsPerShape:
    def test_a_cluster_estimates_from_its_own_then_ci_then_single(
        self, tmp_path: Path
    ) -> None:
        tree = _tree(tmp_path, {"rs.sh": _script(["1", "2", "3", "4"])})
        store = sp.TimingStore()
        mk = lambda rows: [  # noqa: E731
            {"name": "rs", "submission": str(len(rows)), "subtests": rows}
        ]
        store.record(
            "ldiskfs",
            mk(
                [
                    {"name": f"test_{t}", "status": "PASS", "duration": 5}
                    for t in ("1", "2", "3")
                ]
            ),
        )
        store.record(
            "ldiskfs@cluster",
            mk([{"name": "test_1", "status": "PASS", "duration": 50}]),
        )
        spec = sp.SuiteSpec("rs", shape="cluster", kind="cluster")
        jobs = sp.plan(
            [spec],
            tree,
            36000,
            ci=lambda s: {"2": 40.0},
            shape_tags={"cluster": "cluster"},
        )
        assert jobs[0].weights == {"1": 50.0, "2": 20.0, "3": 5.0, "4": 10.0}
        assert jobs[0].sources == {
            "local": 1,
            "ci": 1,
            "single": 1,
            "default": 1,
        }

    def test_learn_files_a_cluster_run_under_its_shape(
        self, tmp_path: Path
    ) -> None:
        from tests.test_suite_plan import results_yml

        d = tmp_path / "run" / "logs"
        d.mkdir(parents=True)
        (d / "results.yml").write_text(
            results_yml("rs", [("1", "PASS", 7)], "x")
        )
        assert (
            sq.suite_run.learn(tmp_path / "run", "ldiskfs", shape_tag="cluster")
            == 1
        )
        assert sp.TimingStore().durations("ldiskfs@cluster", "rs") == {"1": [7]}
        assert sp.TimingStore().durations("ldiskfs", "rs") == {}

    def test_timings_command_reads_a_shape(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        sp.TimingStore().record(
            "ldiskfs@cluster",
            [
                {
                    "name": "rs",
                    "subtests": [
                        {"name": "test_1", "status": "PASS", "duration": 9}
                    ],
                }
            ],
        )
        args = argparse.Namespace(
            fs="ldiskfs",
            shape="cluster",
            import_dirs=None,
            suites=["rs"],
            json=True,
        )
        assert suite_timings.cmd_suite_timings(args) == 0
        out = json.loads(capsys.readouterr().out)
        assert out["fstype"] == "ldiskfs@cluster"
        assert out["suites"][0]["median_s"] == {"1": 9.0}


class TestCommandWithShapes:
    def test_nested_sanity_gets_memory_without_a_wrapper_filter(
        self, tmp_path: Path
    ) -> None:
        script = tmp_path / "lustre" / "tests" / "sanity-compr.sh"
        script.parent.mkdir(parents=True)
        script.write_text("run_test sanity example\nrun_test sanityn example\n")
        cfg = {"shapes": ss.shapes_from_args([], {}), "default_shape": "single"}
        specs = queue_plan.fit_shapes([sp.SuiteSpec("sanity-compr")], cfg)
        [job] = sp.plan(specs, tmp_path, 2400, ci=None)
        assert job.only is None
        assert cfg["shapes"][job.shape]["mem"] == 3072

    @pytest.mark.parametrize("option", ["--mem", "--me"])
    def test_floor_respects_suite_only_and_overrides_low_create_memory(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str], option: str
    ) -> None:
        from tests.test_parser_coverage import ltvm

        script = tmp_path / "lustre" / "tests" / "sanity.sh"
        script.parent.mkdir(parents=True)
        script.write_text(
            "run_test 51e example\nrun_test 51f example\nrun_test 398d example\n"
        )
        args = ltvm.build_parser().parse_args(
            [
                "suite",
                "queue",
                "sanity:SANITY_ONLY=51f+398d",
                "--lustre-tree",
                str(tmp_path),
                "--shape",
                "single-mem2560=single:osts=4",
                "--mem",
                "4096",
                f"--create-opt={option}=2048",
                "--dial",
                "100",
                "--dry-run",
                "--no-ci",
                "--json",
            ]
        )
        assert queue_command.cmd_suite_queue(args) == 0
        out = json.loads(capsys.readouterr().out)
        jobs = out["jobs"]
        assert [(j["only"], j["shape"], j["env"]) for j in jobs] == [
            (["398d"], "single", []),
            (["51f"], "single-mem2560-2", []),
        ]
        assert {
            row["subtest"]: row["shape_gb"] for row in out["dial_table"]
        } == {
            "51f": 2.5,
            "398d": 2.0,
        }
        ops = queue_ops.Ops(out["config"], tmp_path)
        for job, mem in zip(jobs, (2048, 2560), strict=True):
            argv = ops.create_argv("test-q1", job["shape"])
            assert argv[argv.index("--mem") + 1] == str(mem)
            assert not any(a.startswith(f"{option}=") for a in argv)

    @pytest.mark.parametrize(
        ("layout", "big_shape", "mem"),
        [
            ("single:mem=2048,mgs=1", "chosen-mem2560", 2560),
            ("single:mem=4096,mgs=1", "chosen", 4096),
            ("cluster:mem=2048", "chosen-mem2560", 2560),
            ("cluster:mem=4096", "chosen", 4096),
        ],
    )
    def test_memory_floor_for_selected_subtests(
        self,
        tmp_path: Path,
        capsys: pytest.CaptureFixture[str],
        layout: str,
        big_shape: str,
        mem: int,
    ) -> None:
        from tests.test_parser_coverage import ltvm

        script = tmp_path / "lustre" / "tests" / "sanity.sh"
        script.parent.mkdir(parents=True)
        runs = ["50", "51e", "51f", "51g", "398c", "398d", "400"]
        script.write_text("".join(f"run_test {t} example\n" for t in runs))
        args = ltvm.build_parser().parse_args(
            [
                "suite",
                "queue",
                "sanity@chosen",
                "--lustre-tree",
                str(tmp_path),
                "--shape",
                f"chosen={layout}",
                "--subtests",
                "sanity=51e..398d",
                "--dry-run",
                "--no-ci",
                "--json",
            ]
        )
        assert queue_command.cmd_suite_queue(args) == 0
        out = json.loads(capsys.readouterr().out)
        jobs = out["jobs"]
        if big_shape == "chosen":
            assert [(j["tests"], j["shape"]) for j in jobs] == [
                (runs[1:-1], "chosen")
            ]
            return
        assert [(j["only"], j["shape"], j["placed"]) for j in jobs] == [
            (["51e", "51g", "398d"], "chosen", False),
            (["51f", "398c"], big_shape, True),
        ]
        cfg = out["config"]
        assert cfg["shapes"][big_shape] == {
            **cfg["shapes"]["chosen"],
            "mem": mem,
        }
        argv = queue_ops.Ops(cfg, tmp_path).create_argv("test-q1", big_shape)
        assert argv[argv.index("--mem") + 1] == str(mem)

    @pytest.mark.parametrize("zfs", [True, False])
    def test_memory_floor_above_the_default_gets_a_fresh_vm(
        self,
        tmp_path: Path,
        capsys: pytest.CaptureFixture[str],
        zfs: bool,
    ) -> None:
        from tests.test_parser_coverage import ltvm

        script = tmp_path / "lustre" / "tests" / "sanity.sh"
        script.parent.mkdir(parents=True)
        runs = ["50", "51f", "51g", "398c", "400"]
        script.write_text("".join(f"run_test {t} example\n" for t in runs))
        args = ltvm.build_parser().parse_args(
            [
                "suite",
                "queue",
                "sanity",
                "--lustre-tree",
                str(tmp_path),
                *(["--zfs"] if zfs else []),
                "--dry-run",
                "--no-ci",
                "--json",
            ]
        )
        assert queue_command.cmd_suite_queue(args) == 0
        out = json.loads(capsys.readouterr().out)
        assert [(j["only"], j["shape"], j["placed"]) for j in out["jobs"]] == [
            (["50", "51g", "400"], "single", False),
            (["51f", "398c"], "single-mem2560", True),
        ]
        assert [bool(j.get("fresh")) for j in out["jobs"]] == [False, True]
        shapes = out["config"]["shapes"]
        assert shapes["single"]["mem"] == (2048 if zfs else 1792)
        assert shapes["single-mem2560"]["mem"] == 2560

    def test_dry_run_split(
        self,
        tmp_path: Path,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        tree, f = _subsets_tree(tmp_path)
        from tests.test_parser_coverage import ltvm

        args = ltvm.build_parser().parse_args(
            [
                "suite",
                "queue",
                "rs",
                "--lustre-tree",
                str(tree),
                "--subtests-file",
                str(f),
                "--subtests-key",
                "split",
                "--max-clusters",
                "2",
                "--shape",
                "cluster=cluster:clients=3",
                "--dry-run",
                "--no-ci",
                "--json",
            ]
        )
        assert queue_command.cmd_suite_queue(args) == 0
        cap = capsys.readouterr()
        out = json.loads(cap.out)
        assert {j["shape"] for j in out["jobs"]} == {"single", "cluster"}
        assert out["config"]["max_clusters"] == 2
        assert out["config"]["shapes"]["cluster"]["clients"] == 3
        assert out["unclassified"] == {"rs": ["90"]}
        assert "in no list" in cap.err

    def test_cluster_jobs_need_a_cluster_slot(self, tmp_path: Path) -> None:
        tree, f = _subsets_tree(tmp_path)
        from tests.test_parser_coverage import ltvm

        args = ltvm.build_parser().parse_args(
            [
                "suite",
                "queue",
                "krb@cluster",
                "--lustre-tree",
                str(tree),
                "--max-clusters",
                "0",
                "--dry-run",
                "--no-ci",
            ]
        )
        with pytest.raises(SystemExit):
            queue_command.cmd_suite_queue(args)

    def test_refuses_an_existing_cluster_name(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        tree, _ = _subsets_tree(tmp_path)
        monkeypatch.setattr(
            queue_ops.Ops,
            "exists",
            lambda self, vm, shape="single": vm == "tt-q-cl1",
        )
        from tests.test_parser_coverage import ltvm

        args = ltvm.build_parser().parse_args(
            [
                "suite",
                "queue",
                "krb@cluster",
                "plain",
                "--lustre-tree",
                str(tree),
                "--prefix",
                "tt-q",
                "--no-ci",
                "--queue-dir",
                str(tmp_path / "q"),
            ]
        )
        with pytest.raises(SystemExit):
            queue_command.cmd_suite_queue(args)


class TestReviewFixes2:
    """The second review's findings."""

    def test_a_server_crash_while_the_run_goes_is_a_crash(
        self, tmp_path: Path
    ) -> None:
        crash = {
            "verdict": "server-crash",
            "results": [("1", "PASS", 3)],
            "unfinished": "2",
        }
        jobs = [_cjob("rs+cluster", ["1", "2", "3"], 300)]
        ops = FakeOps({"rs+cluster": [crash, _pass(["3"])]})
        q = _queue(tmp_path, jobs, ops, max_vms=1, max_clusters=1)
        q.run()
        assert jobs[0].state == "done"
        assert [a["verdict"] for a in jobs[0].attempts] == ["crash", "done"]
        assert jobs[0].attempts[0]["rebooted"] == ["tt-q-cl1-oss1"]
        assert jobs[0].attempts[1]["only"] == ["3"]
        assert ("save_crash", "tt-q-cl1") in ops.calls
        assert ops.made == [("tt-q-cl1", "cluster")] * 2

    def test_a_server_that_panics_and_stays_down_is_a_crash(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Its console says so; no status does."""
        found = iter([{"tt-q-cl1-oss1"}])

        def reports(watch: suite_watch.Watch) -> list[str]:
            watch.panicked = next(found, set())
            return []

        monkeypatch.setattr(suite_watch.Watch, "reports", reports)
        hang = {"verdict": "hang", "results": [("1", "PASS", 3)]}
        jobs = [_cjob("rs+cluster", ["1", "2"], 300)]
        ops = FakeOps({"rs+cluster": [hang, _pass(["2"])]})
        q = _queue(tmp_path, jobs, ops, max_vms=1, max_clusters=1)
        q.run()
        assert [a["verdict"] for a in jobs[0].attempts] == ["crash", "done"]
        assert jobs[0].attempts[0]["rebooted"] == ["tt-q-cl1-oss1"]
        assert ("save_crash", "tt-q-cl1") in ops.calls

    def test_a_reboot_found_when_the_run_ends_remakes_the_cluster(
        self, tmp_path: Path
    ) -> None:
        done_crash = {**_pass(["1"]), "verdict": "done-crash"}
        jobs = [_cjob("a+cluster", ["1"], 300), _cjob("b+cluster", ["1"], 60)]
        ops = FakeOps({"a+cluster": [done_crash], "b+cluster": [_pass(["1"])]})
        q = _queue(tmp_path, jobs, ops, max_vms=1, max_clusters=1)
        q.run()
        assert [j.state for j in jobs] == ["done", "done"]
        assert len(jobs[0].attempts) == 1
        assert ("save_crash", "tt-q-cl1") in ops.calls
        # Not reused for b, and its times kept out of the store.
        assert ops.made == [("tt-q-cl1", "cluster")] * 2
        assert sp.TimingStore().load()["fstypes"] == {
            "ldiskfs@cluster": {"b+cluster": {"1": [3]}}
        }

    def test_a_timeout_saves_crash_dumps(self, tmp_path: Path) -> None:
        jobs = [_cjob("a+cluster", ["1", "2"], 60)]
        hang = {"verdict": "hang", "results": [], "current": ""}
        ops = FakeOps({"a+cluster": [hang, _pass(["1", "2"])]})
        q = _queue(tmp_path, jobs, ops, max_clusters=1, job_timeout=1e-9)
        q.run()
        assert ("save_crash", "tt-q-cl1") in ops.calls
        assert jobs[0].attempts[0]["verdict"] == "timeout"

    def test_overlap_is_between_subtests_not_spellings(
        self, tmp_path: Path
    ) -> None:
        tree = _tree(tmp_path, {"cs.sh": _script(["1", "56a", "56b", "57"])})
        f = tmp_path / "s.json"

        def plan(entry: dict[str, Any], defs: list[str] = []) -> Any:
            f.write_text(json.dumps({"cs": entry}))
            cfg = {**CFG, "shapes": _shapes(*defs), "lustre_tree": str(tree)}
            args = _args(
                suites=["cs"], subtests_file=str(f), subtests_key="split"
            )
            specs, sel = queue_plan.selections_from_args(args, cfg)
            jobs = sp.plan(specs, tree, 3600, selections=sel, ci=None)
            return {j.shape: j.only for j in jobs}, queue_plan.unclassified(
                args, specs, tree
            )

        got, left = plan({"single": ["1", "56"], "cluster": ["56a", "57"]})
        assert got == {"single": ["1", "56b"], "cluster": ["56a", "57"]}
        assert left == {}
        got, _ = plan(
            {"single": ["1", "56a", "57"], "shapes": {"x": ["56"]}},
            ["x=cluster:clients=3"],
        )
        assert got == {"single": ["1", "57"], "x": ["56a", "56b"]}
        with pytest.raises(sp.PlanError, match="in shapes"):
            plan(
                {"shapes": {"x": ["56"], "y": ["56b"]}},
                ["x=cluster:clients=3", "y=single:mgs=1"],
            )

    def test_a_shapes_only_entry_is_queued_with_no_suites_named(
        self, tmp_path: Path
    ) -> None:
        tree, _ = _subsets_tree(tmp_path)
        f = tmp_path / "s.json"
        f.write_text(json.dumps({"krb": {"shapes": {"c3": ["1"]}}}))
        cfg = {
            **CFG,
            "shapes": _shapes("c3=cluster:clients=3"),
            "lustre_tree": str(tree),
        }
        args = _args(subtests_file=str(f), subtests_key="split")
        specs, _ = queue_plan.selections_from_args(args, cfg)
        assert [(s.suite, s.shape) for s in specs] == [
            ("krb", "c3"),
            ("krb", "cluster"),
        ]

    def test_a_single_vm_is_never_looked_up_as_a_cluster(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def no(name: str) -> Any:
            raise AssertionError(f"looked up cluster {name}")

        monkeypatch.setattr(ClusterInfo, "load", staticmethod(no))
        ops = queue_ops.Ops({}, Path("/q"))
        ops.kinds["tt-q1"] = "single"
        assert ops._t("tt-q1").kind == "vm"

    def test_a_cluster_that_will_not_go_names_cluster_destroy(
        self, tmp_path: Path
    ) -> None:
        crash = {"verdict": "crash", "results": [], "unfinished": "1"}
        jobs = [_cjob("a+cluster", ["1"], 60)]
        ops = FakeOps({"a+cluster": [dict(crash), _pass(["1"])]})
        ops.fail_destroy = {"tt-q-cl1"}
        q = _queue(tmp_path, jobs, ops, max_clusters=1)
        q.run()
        assert (
            "ltvm cluster destroy tt-q-cl1"
            in (tmp_path / queue_base.LOG).read_text()
        )

    def test_setup_and_cleanup_alone_are_a_setup_failure(
        self, tmp_path: Path
    ) -> None:
        steps = {
            "verdict": "done",
            "results": [("setup", "PASS", 4), ("cleanup", "PASS", 1)],
        }
        jobs = [_job("sanity", ["1"], 60)]
        ops = FakeOps({"sanity": [steps]})
        q = _queue(tmp_path, jobs, ops, max_vms=1)
        q.run()
        assert [a["verdict"] for a in jobs[0].attempts] == ["setup-fail"]

    def test_excluded_siblings_are_neither_counted_nor_timed(
        self, tmp_path: Path
    ) -> None:
        job = _job("sanity", ["75"], 60)
        job.except_ = ["75a"]
        rows = [("75", "PASS", 5), ("75a", "SKIP", 0)]
        ops = FakeOps({"sanity": [{"verdict": "done", "results": rows}]})
        q = _queue(tmp_path, [job], ops, max_vms=1)
        q.run()
        s = queue_summary.summarize(tmp_path, q.state)["suites"][0]
        assert (s["pass"], s["skip"]) == (1, 0)
        assert sp.TimingStore().durations("ldiskfs", "sanity") == {"75": [5]}

    def test_ci_is_asked_once_for_a_suite_on_two_shapes(
        self, tmp_path: Path
    ) -> None:
        tree = _tree(tmp_path, {"rs.sh": _script(["1", "2"])})
        sp.TimingStore().record(
            "ldiskfs",
            [
                {
                    "name": "rs",
                    "subtests": [
                        {"name": f"test_{t}", "status": "PASS", "duration": 5}
                        for t in ("1", "2")
                    ],
                }
            ],
        )
        asked: list[str] = []

        def ci(suite: str) -> dict[str, float]:
            asked.append(suite)
            return {"1": 100.0, "2": 100.0}

        specs = [
            sp.SuiteSpec("rs", shape="single", extra=[sp.Selection(["1"])]),
            sp.SuiteSpec(
                "rs",
                shape="cluster",
                kind="cluster",
                extra=[sp.Selection(["2"])],
            ),
        ]
        jobs = sp.plan(
            specs, tree, 3600, ci=ci, shape_tags={"cluster": "cluster"}
        )
        assert asked == ["rs"]
        assert jobs[0].sources == {"local": 1}
        assert jobs[1].sources == {"ci": 1}

    def test_one_cluster_create_at_a_time(self, tmp_path: Path) -> None:
        jobs = [_cjob(f"c{i}+cluster", ["1"], 60) for i in range(3)] + [
            _job(f"s{i}", ["1"], 60) for i in range(3)
        ]
        ops = FakeOps({j.id: [_pass(["1"])] for j in jobs})
        ops.create_seconds = 0.05
        # Two single VMs are made at once however the threads are run.
        ops.overlap = {"single": 2}
        q = _queue(tmp_path, jobs, ops, max_vms=3, max_clusters=3)
        q.run()
        assert all(j.state == "done" for j in jobs)
        assert ops.most_in_create["cluster"] == 1
        assert ops.most_in_create["single"] > 1


class TestChildren:
    def test_a_create_past_its_time_is_killed_with_its_group(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        pidfile = tmp_path / "grandchild"
        monkeypatch.setattr(
            "ltvm_pkg.vm_cluster._ltvm",
            lambda: [
                "bash",
                "-c",
                f"sleep 300 & echo $! > {pidfile}; wait",
                "x",
            ],
        )
        monkeypatch.setattr(
            queue_ops, "kill_group", lambda pg, child: os.killpg(pg, 9)
        )
        seen: list[Any] = []
        ops = queue_ops.Ops({}, tmp_path)
        ops.on_child = lambda name, child: seen.append(child)
        t0 = time.monotonic()
        assert not ops._ltvm("tt-q-cl1", [], 1)
        assert time.monotonic() - t0 < 30
        assert seen[0]["pid"] > 0 and seen[-1] is None
        grandchild = int(pidfile.read_text())
        for _ in range(50):
            try:
                os.kill(grandchild, 0)
            except ProcessLookupError:
                break
            time.sleep(0.1)
        else:
            raise AssertionError("the per-node create outlived the timeout")

    def test_a_cancelled_child_can_stop_its_build(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        stopped = tmp_path / "stopped"
        ready = tmp_path / "ready"
        monkeypatch.setattr(
            "ltvm_pkg.vm_cluster._ltvm",
            lambda: [
                "bash",
                "-c",
                f"trap 'sleep 3; touch {stopped}; exit 1' TERM;"
                f" touch {ready}; while :; do sleep 0.1; done",
                "x",
            ],
        )
        ops = queue_ops.Ops({}, tmp_path)
        ops.cancel = cancel = threading.Event()

        def stop() -> None:
            while not ready.exists():
                time.sleep(0.05)
            cancel.set()

        threading.Thread(target=stop, daemon=True).start()
        assert not ops._ltvm("tt-q-1", [], 60)
        assert stopped.exists()

    def test_a_child_that_ends_on_sigterm_costs_no_grace(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(
            "ltvm_pkg.vm_cluster._ltvm", lambda: ["sleep", "300"]
        )
        ops = queue_ops.Ops({}, tmp_path)
        t0 = time.monotonic()
        assert not ops._ltvm("tt-q-1", [], 0.1)
        assert time.monotonic() - t0 < 10

    def test_a_cancelled_child_that_ends_on_sigterm_costs_no_grace(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        kills: list[int] = []
        killpg = os.killpg

        def spy(pgid: int, sig: int) -> None:
            kills.append(sig)
            killpg(pgid, sig)

        monkeypatch.setattr(os, "killpg", spy)
        p = subprocess.Popen(["sleep", "300"], start_new_session=True)
        ops = queue_ops.Ops({}, tmp_path)
        ops.cancel = threading.Event()
        ops.cancel.set()
        assert ops._wait_child(p, 60) is None
        assert signal.SIGKILL not in kills

    def test_the_grace_outlasts_a_build_stopping_its_container(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # podman_run's handler: podman exec at most _STOP_SECONDS + 5,
        # podman rm at most 30, then _GRACE_SECONDS.
        stop = podman_run._STOP_SECONDS + 5 + 30 + podman_run._GRACE_SECONDS
        clock = [0.0]
        sent: list[int] = []

        def killpg(pgid: int, sig: int) -> None:
            if clock[0] > stop:
                raise ProcessLookupError
            sent.append(sig)

        monkeypatch.setattr(os, "killpg", killpg)
        monkeypatch.setattr(
            queue_base,
            "time",
            SimpleNamespace(
                monotonic=lambda: clock[0],
                sleep=lambda s: clock.__setitem__(0, clock[0] + s),
            ),
        )
        queue_base.kill_group(4242)
        assert clock[0] > stop
        assert signal.SIGKILL not in sent

    def test_failover_clusters_get_two_waits(self) -> None:
        cfg = {**CFG, "create_wait": 100}
        cfg["shapes"] = ss.shapes_from_args(["fo=cluster:failover=mds"], cfg)
        ops = queue_ops.Ops(cfg, Path("/q"))
        assert ops.create_timeout("single") == 1000
        assert ops.create_timeout("cluster") == 1900
        assert ops.create_timeout("fo") == 2000

    def test_resume_stops_the_dead_runners_children_first(
        self, tmp_path: Path
    ) -> None:
        p = subprocess.Popen(["sleep", "300"], start_new_session=True)
        try:
            jobs = [_job("a", ["1"], 60)]
            ops = FakeOps({})
            q = _queue(tmp_path, jobs, ops, max_vms=1)
            t0 = queue_base.now()
            child = {"pid": p.pid, "start": queue_base.proc_start(p.pid)}
            q.state["vms"] = [
                {
                    "name": "tt-q1",
                    "index": 1,
                    "shape": "single",
                    "created": t0,
                    "up": None,
                    "destroyed": None,
                    "result": "creating",
                    "child": child,
                },
            ]
            ops.existing = {"tt-q1"}
            # A pid that is no longer that process is left alone.
            assert not queue_base.stop_child({**child, "start": "0"})
            # A dead runner's children are init's, which reaps them; here
            # the test is their parent and must.
            reaper = threading.Thread(target=p.wait, daemon=True)
            reaper.start()
            queue_command.prepare_resume(q)
            reaper.join(10)
            assert p.returncode is not None and p.returncode != 0
            assert "child" not in q.state["vms"][0]
            assert ("destroy", "tt-q1") in ops.calls
        finally:
            if p.poll() is None:
                p.kill()

    def test_the_state_names_a_running_child(self, tmp_path: Path) -> None:
        q = _queue(tmp_path, [], FakeOps({}))
        q.vm_record("tt-q1", 1)
        q.ops.on_child("tt-q1", {"pid": 5, "start": "9"})  # type: ignore[misc]
        saved = json.loads((tmp_path / queue_base.STATE).read_text())
        assert saved["vms"][0]["child"] == {"pid": 5, "start": "9"}
        q.ops.on_child("tt-q1", None)  # type: ignore[misc]
        assert "child" not in q.state["vms"][0]


class TestCombinedServers:
    """servers=combined: the MDS and OSS roles on one host, for subtests
    that need only the client apart from the servers."""

    def test_two_and_three_node_shapes(self) -> None:
        c2 = ss.parse("cluster:servers=combined,clients=1", CFG)
        assert ss.node_specs("x", c2) == [
            "mgs+mds+oss:x-srv:2:4",
            "client:x-c1",
        ]
        assert ss.node_names("x", c2) == ["x-srv", "x-c1"]
        assert ss.size(c2) == (2, 4, 3072)
        assert ss.tag(c2) == "cluster:clients=1,servers=combined"
        assert "1 server x 2 MDT + 4 OST, 1 client" in ss.describe(c2)
        c3 = ss.parse("cluster:servers=combined", CFG)
        assert ss.node_specs("x", c3)[1:] == ["client:x-c1", "client:x-c2"]
        assert ss.size(c3)[0] == 3

    def test_the_node_spec_is_one_cluster_create_takes(self) -> None:
        from ltvm_pkg import vm_cluster

        c2 = ss.parse("cluster:servers=combined,clients=1,mdts=1,osts=3", CFG)
        node = vm_cluster.parse_node_spec(ss.node_specs("x", c2)[0])
        assert node.roles == ["mgs", "mds", "oss"]
        assert (node.mdt_disks, node.ost_disks) == (1, 3)

    def test_a_separate_mgs(self) -> None:
        c = ss.parse("cluster:servers=combined,mgs=separate", CFG)
        assert ss.node_specs("x", c)[:2] == ["mgs:x-mgs", "mds+oss:x-srv:2:4"]

    @pytest.mark.parametrize(
        "spec",
        [
            "cluster:servers=both",
            "cluster:servers=combined,mds=2",
            "cluster:servers=combined,oss=2",
            "cluster:servers=combined,mgs=oss",
            "cluster:servers=combined,failover=mds",
            "single:servers=combined",
        ],
    )
    def test_refused(self, spec: str) -> None:
        with pytest.raises(ss.ShapeError):
            ss.parse(spec, CFG)

    def test_an_older_shape_without_the_key_is_separate(self) -> None:
        old = dict(ss.parse("cluster", CFG))
        del old["servers"]
        assert ss.tag(old) == "cluster"
        assert ss.node_specs("x", old)[0] == "mgs+mds:x-mds1:2"

    def test_cluster_create_gets_the_combined_node(self) -> None:
        c2 = ss.parse("cluster:servers=combined,clients=1", CFG)
        ops = queue_ops.Ops({**CFG, "shapes": {"c2": c2}}, Path("/q"))
        argv = ops.create_argv("q-cl1", "c2")
        assert "mgs+mds+oss:q-cl1-srv:2:4" in argv
        assert "client:q-cl1-c1" in argv
        assert "oss:q-cl1-oss1:4" not in argv


class TestQueueDefaults:
    def _parse(self, *extra: str) -> argparse.Namespace:
        from tests.test_parser_coverage import ltvm

        return ltvm.build_parser().parse_args(["suite", "queue", "x", *extra])

    def test_four_vcpus_and_forty_minute_chunks(self) -> None:
        args = self._parse()
        assert args.vcpus is None
        # unset, so --target-minutes can tell it was not given
        assert args.chunk_minutes is None
        assert queue_command.DEFAULT_CHUNK_MINUTES == 40.0
        assert args.placed_skips_fail is None
        cfg = {**CFG, "vcpus": args.vcpus}
        shapes = ss.shapes_from_args(
            ["c2=cluster:servers=combined,clients=1"], cfg
        )
        assert shapes["single"]["vcpus"] == 4
        assert shapes["cluster"]["vcpus"] == 4
        assert shapes["c2"]["vcpus"] == 4
        assert ss.size(shapes["cluster"])[1] == 16

    def test_vcpus_queue_wide_and_per_shape(self) -> None:
        args = self._parse(
            "--vcpus",
            "2",
            "--shape",
            "cpu8=single:vcpus=8",
            "--shape",
            "c3=cluster:servers=combined,vcpus=6",
        )
        cfg = {**CFG, "vcpus": args.vcpus}
        shapes = ss.shapes_from_args(args.shape, cfg)
        # An explicit lower count is allowed, for single and cluster.
        assert shapes["single"]["vcpus"] == 2
        assert shapes["cluster"]["vcpus"] == 2
        assert shapes["cpu8"]["vcpus"] == 8
        assert shapes["c3"]["vcpus"] == 6
        # A vCPU count does not key timings.
        assert ss.tag(shapes["cpu8"], cfg) == ""
        assert ss.tag(shapes["cluster"], cfg) == "cluster"

    def test_memory_defaults(self) -> None:
        assert ss.single_default({})["mem"] == 1792
        assert ss.single_default({"zfs": False})["mem"] == 1792
        assert ss.single_default({"zfs": True})["mem"] == 2048
        assert ss.cluster_default({})["mem"] == 1536
        assert ss.cluster_default({"zfs": True})["mem"] == 1536
        for spec in (
            "cluster:clients=3",
            "cluster:servers=combined,clients=1",
            "cluster:servers=combined,clients=2,mgs=separate",
        ):
            assert ss.parse(spec, {})["mem"] == 1536
        assert ss.parse("cluster:mem=2048", {})["mem"] == 2048

    def test_kdump_hosts_get_the_crash_kernels_memory_back(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(ss.host_dump, "site_kdump", lambda: True)
        assert ss.single_default({})["mem"] == 2304
        assert ss.single_default({"zfs": True})["mem"] == 2560
        assert ss.single_default({"mem": 4096})["mem"] == 4096
        assert ss.cluster_default({})["mem"] == 2048
        assert ss.parse("cluster:mem=1536", {})["mem"] == 1536
        shapes = {"single": ss.single_default({})}
        big = ss.fit_need("single", ss.parse_need("mem>=2560"), shapes)
        assert big is not None and shapes[big]["mem"] == 3072
        assert ss.subtest_shape("sanity", "51f", "single", shapes) == big

    def test_explicit_memory_wins(self) -> None:
        args = self._parse("--mem", "4096", "--zfs")
        cfg = {"mem": args.mem, "zfs": args.zfs}
        assert ss.single_default(cfg)["mem"] == 4096
        # --mem is per single VM; a cluster node takes its shape's mem=.
        assert ss.cluster_default(cfg)["mem"] == 1536
        assert ss.parse("cluster:mem=1024", cfg)["mem"] == 1024
        assert ss.parse("single:mem=2048", cfg)["mem"] == 2048
        assert self._parse().mem is None

    def test_accounting_falls_back_to_the_shape_size(self) -> None:
        cfg = {"zfs": True}
        cfg["shapes"] = ss.shapes_from_args(
            ["c2=cluster:servers=combined,clients=1"], cfg
        )
        assert queue_summary._default_size(cfg, "single") == (1, 4, 2048)
        assert queue_summary._default_size(cfg, "cluster") == (4, 16, 6144)
        assert queue_summary._default_size(cfg, "c2") == (2, 8, 3072)
        assert queue_summary._default_size({}, "cluster") == (4, 16, 6144)
        assert queue_summary._default_size({}, "single") == (1, 4, 1792)

    def test_cluster_nodes_take_the_queue_vcpus(self) -> None:
        assert ss.DEFAULT_VCPUS == 4
        assert ss.cluster_default({})["vcpus"] == 4
        assert ss.cluster_default({"vcpus": 1})["vcpus"] == 1

    def test_placed_skips_default_on_with_split(self, tmp_path: Path) -> None:
        def cfg(**kw: Any) -> dict[str, Any]:
            return _config(tmp_path, **kw)

        assert cfg(subtests_key="split")["placed_skips_fail"] is True
        assert cfg(subtests_key="single")["placed_skips_fail"] is False
        assert cfg()["placed_skips_fail"] is False
        assert (
            cfg(subtests_key="split", placed_skips_fail=False)[
                "placed_skips_fail"
            ]
            is False
        )
        assert cfg(placed_skips_fail=True)["placed_skips_fail"] is True


def _config(tmp_path: Path, **kw: Any) -> dict[str, Any]:
    """config_from_args on the queue's arguments, defaults and *kw*."""
    base = dict(
        lustre_tree=str(tmp_path),
        prefix=None,
        max_vms=None,
        max_clusters=None,
        chunk_minutes=40.0,
        os_target=None,
        kernel=None,
        vcpus=None,
        mem=None,
        mdt_disks=1,
        ost_disks=2,
        disk_size=None,
        root_size=None,
        disk_cache=None,
        no_ksm=False,
        create_opt=None,
        deploy_opt=None,
        zfs=False,
        slow=False,
        debug_logs=False,
        job_timeout=None,
        create_wait=1800,
    )
    base.update(kw)
    return queue_command.config_from_args(argparse.Namespace(**base))


class TestPlacedSubtests:
    def _jobs(
        self, tmp_path: Path, scripts: dict[str, str], entry: dict[str, Any]
    ) -> list[Job]:
        tree = _tree(tmp_path, scripts)
        f = tmp_path / "subsets.json"
        f.write_text(json.dumps(entry))
        cfg = {
            **CFG,
            "shapes": _shapes(
                "c2=cluster:servers=combined,clients=1",
                "c3=cluster:servers=combined",
            ),
            "default_shape": "single",
            "lustre_tree": str(tree),
        }
        args = _args(subtests_file=str(f), subtests_key="split")
        specs, sel = queue_plan.selections_from_args(args, cfg)
        return sp.plan(specs, tree, 3600, selections=sel, ci=None)

    def test_shapes_lists_mark_their_jobs(self, tmp_path: Path) -> None:
        jobs = self._jobs(
            tmp_path,
            {"rs.sh": _script(["1", "2", "3", "4"])},
            {
                "rs": {
                    "single": ["1"],
                    "cluster": ["2", "3", "4"],
                    "shapes": {"c2": ["2"], "c3": ["3"]},
                }
            },
        )
        got = {j.shape: (j.only, j.placed) for j in jobs}
        assert got == {
            "single": (["1"], False),
            "c2": (["2"], True),
            "c3": (["3"], True),
            "cluster": (["4"], False),
        }

    def test_a_whole_suite_all_on_shapes_leaves_no_rest(
        self, tmp_path: Path
    ) -> None:
        """When the suite's subtests can be listed; one whose list
        cannot be read keeps a rest job, since the file may not name
        them all."""
        jobs = self._jobs(
            tmp_path,
            {
                "nfs.sh": 'for t in 1 2; do run_test $t "x"; done\n',
                "ssk.sh": _script(["1", "2"]),
            },
            {
                "nfs": {
                    "cluster": ["1", "2"],
                    "whole_suite_on_cluster": True,
                    "shapes": {"c3": ["1", "2"]},
                },
                "ssk": {
                    "cluster": ["1", "2"],
                    "whole_suite_on_cluster": True,
                    "shapes": {"c2": ["1", "2"]},
                },
            },
        )
        assert sorted((j.id, j.only) for j in jobs) == [
            ("nfs+c3", ["1", "2"]),
            ("nfs+cluster", None),
            ("ssk+c2", ["1", "2"]),
        ]
        rest = next(j for j in jobs if j.id == "nfs+cluster")
        assert "EXCEPT=1 2" in rest.env

    def test_a_wrapper_suite_lists_what_it_runs(self, tmp_path: Path) -> None:
        jobs = self._jobs(
            tmp_path,
            {
                "nfs.sh": _script(["1", "2"]),
                "nfsv3.sh": ". $LUSTRE/tests/test-framework.sh\n"
                "$LUSTRE/tests/nfs.sh 3\n",
            },
            {
                "nfsv3": {
                    "cluster": ["1", "2"],
                    "whole_suite_on_cluster": True,
                    "shapes": {"c3": ["1", "2"]},
                },
            },
        )
        assert [(j.id, j.only) for j in jobs] == [("nfsv3+c3", ["1", "2"])]

    def test_an_unlistable_whole_suite_with_names_left_keeps_its_rest(
        self, tmp_path: Path
    ) -> None:
        jobs = self._jobs(
            tmp_path,
            {"nfs.sh": 'for t in 1 2; do run_test $t "x"; done\n'},
            {
                "nfs": {
                    "cluster": ["1", "2"],
                    "whole_suite_on_cluster": True,
                    "shapes": {"c3": ["1"]},
                },
            },
        )
        rest = [j for j in jobs if j.shape == "cluster"]
        assert len(rest) == 1 and rest[0].only is None
        assert "EXCEPT=1" in rest[0].env


def _skips_state(tmp_path: Path, check: bool) -> dict[str, Any]:
    rows = [
        ("1", "PASS", "", ""),
        ("2", "SKIP", "Need two or more clients, have 1", ""),
        ("3", "SKIP", "skipping ALWAYS excluded test 3", ""),
        ("4", "SKIP", "skipping SLOW test 4", ""),
    ]
    dest = tmp_path / "jobs" / "rs+c2" / "logs"
    dest.mkdir(parents=True)
    out = ["Tests:", "-", "        name: rs", "        SubTests:"]
    for name, status, err, _ in rows:
        out += [
            "        -",
            f"            name: test_{name}",
            f"            status: {status}",
            "            duration: 1",
            f"            error: '{err}'",
        ]
    (dest / "results.yml").write_text("\n".join(out) + "\n")
    placed = _cjob("rs+c2", ["1", "2", "3", "4"], 60, shape="c2")
    placed.placed = True
    placed.suite = "rs"
    placed.state = "done"
    placed.attempts = [
        {
            "vm": "q-cl1",
            "verdict": "done",
            "dest": "jobs/rs+c2",
            "started": 1.0,
            "ended": 2.0,
        }
    ]
    rest = copy.deepcopy(placed)
    rest.id = "rs+cluster"
    rest.tag = "rs+cluster"
    rest.shape = "cluster"
    rest.placed = False
    return {
        "config": {**CFG, "placed_skips_fail": check},
        "jobs": [placed, rest],
        "vms": [],
        "started": 0.0,
        "finished": 3.0,
    }


class TestPlacedSkips:
    def test_a_skip_on_its_shape_is_an_error(self, tmp_path: Path) -> None:
        s = queue_summary.summarize(tmp_path, _skips_state(tmp_path, True))
        # The excluded subtest is the run's choice; the rest job's own
        # skips are not placed ones.
        assert [(p["name"], p["shape"]) for p in s["placed_skips"]] == [
            ("2", "c2"),
        ]
        assert s["placed_skips"][0]["error"].startswith("Need two")
        # Still counted as skips in the suite's row.
        assert s["suites"][0]["skip"] == 3

    def test_a_suite_skipping_itself_on_its_shape_is_an_error(
        self, tmp_path: Path
    ) -> None:
        state = _skips_state(tmp_path, True)
        state["jobs"][0].attempts[0]["verdict"] = "skip"
        state["jobs"][0].attempts[0]["dest"] = "jobs/none"
        state["jobs"] = state["jobs"][:1]
        s = queue_summary.summarize(tmp_path, state)
        assert [(p["name"], p["error"]) for p in s["placed_skips"]] == [
            ("1 2 3 4", "the suite skipped itself")
        ]

    def test_off_reports_none(self, tmp_path: Path) -> None:
        s = queue_summary.summarize(tmp_path, _skips_state(tmp_path, False))
        assert s["placed_skips"] == []

    def test_printed_and_the_queue_fails(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        s = queue_summary.summarize(tmp_path, _skips_state(tmp_path, True))
        queue_summary.print_summary(s)
        out = capsys.readouterr().out
        assert "1 subtests skipped on the shape" in out
        assert "SKIP@c2 rs 2 (rs+c2): Need two or more clients" in out
        state = _skips_state(tmp_path / "again", True)
        ops = FakeOps({})
        q = sq.Queue(tmp_path / "again", state, ops)
        q.run = lambda: None  # type: ignore[method-assign]
        held = open(tmp_path / "lock", "a")
        assert queue_command._run(q, held) == EXIT_ERROR
        state = _skips_state(tmp_path / "third", False)
        q = sq.Queue(tmp_path / "third", state, FakeOps({}))
        q.run = lambda: None  # type: ignore[method-assign]
        assert queue_command._run(q, open(tmp_path / "lock2", "a")) == EXIT_OK


class TestFileShapes:
    """A subtests file's `_shapes` define the shapes its lists name."""

    def _file(self, tmp_path: Path, shapes: Any) -> Path:
        f = tmp_path / "subsets.json"
        f.write_text(
            json.dumps(
                {
                    "_shapes": shapes,
                    "rs": {"single": ["1"], "shapes": {"c2": ["2"]}},
                }
            )
        )
        return f

    def test_the_file_defines_its_shapes(self, tmp_path: Path) -> None:
        f = self._file(tmp_path, {"c2": "cluster:servers=combined,clients=1"})
        cfg = _config(tmp_path, subtests_file=str(f), subtests_key="split")
        assert cfg["shapes"]["c2"]["servers"] == "combined"
        assert cfg["shapes"]["c2"]["clients"] == 1
        assert ss.size(cfg["shapes"]["c2"]) == (2, 8, 3072)

    def test_a_shape_flag_of_the_same_name_wins(self, tmp_path: Path) -> None:
        f = self._file(tmp_path, {"c2": "cluster:servers=combined,clients=1"})
        cfg = _config(
            tmp_path,
            subtests_file=str(f),
            subtests_key="split",
            shape=["c2=cluster:clients=1"],
        )
        assert cfg["shapes"]["c2"]["servers"] == "separate"

    def test_only_a_split_reads_them(self, tmp_path: Path) -> None:
        f = self._file(tmp_path, {"c2": "cluster:servers=combined,clients=1"})
        cfg = _config(tmp_path, subtests_file=str(f), subtests_key="single")
        assert "c2" not in cfg["shapes"]

    def test_a_shape_flag_replaces_a_bad_file_spec(
        self, tmp_path: Path
    ) -> None:
        f = self._file(tmp_path, {"c2": "cluster:servers=many"})
        cfg = _config(
            tmp_path,
            subtests_file=str(f),
            subtests_key="split",
            shape=["c2=cluster:clients=1"],
        )
        assert cfg["shapes"]["c2"]["clients"] == 1

    @pytest.mark.parametrize(
        "bad", [["c2"], None, False, {"c2=cluster:clients": "1"}, {"c2": 1}]
    )
    def test_bad_shapes_are_refused(self, tmp_path: Path, bad: Any) -> None:
        f = self._file(tmp_path, bad)
        with pytest.raises(sp.PlanError, match="_shapes wants"):
            sp.load_file_shapes(f)

    def test_a_bad_spec_is_refused(self, tmp_path: Path) -> None:
        f = self._file(tmp_path, {"c2": "cluster:servers=many"})
        with pytest.raises(SystemExit):
            _config(tmp_path, subtests_file=str(f), subtests_key="split")

    def test_a_disk_size_with_spaces_is_taken(self, tmp_path: Path) -> None:
        f = self._file(tmp_path, {"c2": "cluster:servers=combined,clients=1"})
        cfg = _config(
            tmp_path,
            subtests_file=str(f),
            subtests_key="split",
            disk_size="3g ",
        )
        assert cfg["shapes"]["c2"]["disk"] == "3G"
        assert cfg["shapes"]["single"]["disk"] == "3G"

    def test_the_loaders_skip_it(self, tmp_path: Path) -> None:
        f = self._file(tmp_path, {"c2": "cluster:servers=combined,clients=1"})
        assert list(sp.load_split_file(f)) == ["rs"]
        assert list(sp.load_selection_file(f, "single")) == ["rs"]
        assert sp.load_file_shapes(tmp_path / "subsets.json") == {
            "c2": "cluster:servers=combined,clients=1"
        }

    def test_the_bundled_file_needs_no_shape_flags(
        self, tmp_path: Path
    ) -> None:
        f = sp.SUITE_DATA / "cluster-subsets.json"
        data = json.loads(f.read_text())
        named = {
            n
            for k, v in data.items()
            if not k.startswith("_")
            for n in (v.get("shapes") or {})
        }
        assert named == set(sp.load_file_shapes(f))
        assert {"c2", "c3"} <= named
        cfg = _config(tmp_path, subtests_file=str(f), subtests_key="split")
        assert cfg["shapes"]["c2"]["servers"] == "combined"
        assert cfg["shapes"]["c3"]["clients"] == 2
        # Every suite the file names plans onto shapes the queue knows.
        args = _args(subtests_file=str(f), subtests_key="split")
        specs, _ = queue_plan.selections_from_args(args, cfg)
        assert {x.shape for x in specs} == named | {"single", "cluster"}
        assert all(x.kind == cfg["shapes"][x.shape]["kind"] for x in specs)


@pytest.mark.parametrize(
    ("suite", "options", "expected"),
    [
        (
            "sanity",
            [],
            {
                "60": "single",
                **dict.fromkeys(("77k", "77l", "77m", "77n", "77o"), "pi"),
            },
        ),
        (
            "sanity",
            ["--timewarp"],
            {
                "60": "single",
                **dict.fromkeys(("77k", "77l", "77m", "77n", "77o"), "pi"),
            },
        ),
        (
            "sanity@pi512",
            [],
            dict.fromkeys(("60", "77k", "77l", "77m", "77n", "77o"), "pi512"),
        ),
        (
            "sanity@pi4096",
            ["--subtests", "sanity=77k..77n"],
            dict.fromkeys(("77k", "77l", "77m", "77n"), "pi4096"),
        ),
        (
            "sanity",
            ["--zfs"],
            dict.fromkeys(("60", "77k", "77l", "77m", "77n", "77o"), "single"),
        ),
    ],
)
def test_pi_subtest_routing(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    suite: str,
    options: list[str],
    expected: dict[str, str],
) -> None:
    from tests.test_parser_coverage import ltvm

    tests_dir = tmp_path / "lustre" / "tests"
    tests_dir.mkdir(parents=True)
    (tests_dir / "sanity.sh").write_text(
        "".join(
            f"run_test {n} example\n"
            for n in ("60", "77k", "77l", "77m", "77n", "77o")
        )
    )
    args = ltvm.build_parser().parse_args(
        [
            "suite",
            "queue",
            suite,
            "--lustre-tree",
            str(tmp_path),
            "--dry-run",
            "--no-ci",
            "--json",
            *options,
        ]
    )
    assert queue_command.cmd_suite_queue(args) == 0
    data = json.loads(capsys.readouterr().out)
    assert {n: j["shape"] for j in data["jobs"] for n in j["tests"]} == expected
    ops = queue_ops.Ops(data["config"], tmp_path)
    for shape in set(expected.values()) - {"single"}:
        argv = ops.create_argv("sample-vm", shape)
        assert argv[argv.index("--ost-pi") + 1] == ops.spec(shape)["ost_pi"]
        assert "--timewarp" not in argv
        assert (
            ss.snapshot_shape_refusal(data["config"], ops.spec(shape))
            == "NVMe PI disks"
        )
