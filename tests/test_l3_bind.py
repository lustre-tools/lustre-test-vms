"""--l3-bind: each VM's QEMU on one L3 cache group (l3_bind.py)."""

from __future__ import annotations

import argparse
import importlib.machinery
import importlib.util
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from ltvm_pkg import l3_bind, mem_snapshot, qemu_run, vm_cluster, vm_commands
from ltvm_pkg.l3_bind import Choice, choose
from ltvm_pkg.vcpu_pin import Plan
from ltvm_pkg.vm_options import VMOptions
from ltvm_pkg.vm_state import VMInfo
from tests.test_qemu_run import (  # noqa: F401
    _force_linux_host,
    _LaunchHarness,
    _make_vm,
    _run_launch,
    tmp_vmdir,
)

# Four L3 groups of 2 cores (4 threads), SMT pairs (n, n + 8); groups
# 0 and 1 on node 0, 2 and 3 on node 1.
GROUPS = [(0, 1, 8, 9), (2, 3, 10, 11), (4, 5, 12, 13), (6, 7, 14, 15)]
NODES = {c: (0 if c % 8 < 4 else 1) for c in range(16)}


@pytest.fixture(scope="module")
def parser() -> argparse.ArgumentParser:
    loader = importlib.machinery.SourceFileLoader(
        "ltvm_cli_l3", str(Path(__file__).resolve().parent.parent / "ltvm")
    )
    spec = importlib.util.spec_from_loader("ltvm_cli_l3", loader)
    assert spec is not None
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod.build_parser()


def _sysfs(root: Path, groups: list[str], ncpu: int) -> None:
    """cpuN/cache/index3/shared_cpu_list for each CPU in *groups*."""
    for text in groups:
        for cpu in l3_bind.parse_cpulist(text):
            d = root / f"cpu{cpu}" / "cache" / "index3"
            d.mkdir(parents=True)
            d.joinpath("shared_cpu_list").write_text(text + "\n")
    for cpu in range(ncpu):
        (root / f"cpu{cpu}").mkdir(exist_ok=True)


class TestGroups:
    def test_from_sysfs(self, tmp_path: Path) -> None:
        _sysfs(tmp_path, ["0-1,8-9", "2-3,10-11"], 16)
        with (
            patch.object(l3_bind, "SYS_CPU", tmp_path),
            patch.object(
                l3_bind.os,
                "sched_getaffinity",
                create=True,
                return_value=set(range(16)),
            ),
        ):
            assert l3_bind.l3_groups() == [(0, 1, 8, 9), (2, 3, 10, 11)]

    def test_only_allowed_cpus(self, tmp_path: Path) -> None:
        _sysfs(tmp_path, ["0-1,8-9", "2-3,10-11"], 16)
        with (
            patch.object(l3_bind, "SYS_CPU", tmp_path),
            patch.object(
                l3_bind.os,
                "sched_getaffinity",
                create=True,
                return_value={0, 1, 8},
            ),
        ):
            assert l3_bind.l3_groups() == [(0, 1, 8)]

    def test_no_l3(self, tmp_path: Path) -> None:
        (tmp_path / "cpu0").mkdir()
        with (
            patch.object(l3_bind, "SYS_CPU", tmp_path),
            patch.object(
                l3_bind.os, "sched_getaffinity", create=True, return_value={0}
            ),
        ):
            assert l3_bind.l3_groups() == []

    def test_no_affinity_call(self, tmp_path: Path) -> None:
        _sysfs(tmp_path, ["0-1", "2-3"], 4)
        with (
            patch.object(l3_bind, "SYS_CPU", tmp_path),
            patch.object(l3_bind, "os", MagicMock(spec=[])),
        ):
            assert l3_bind.l3_groups() == []


class TestChoose:
    def test_fewest_bound_vcpus(self) -> None:
        got = choose(4, GROUPS, [4, 0, 4, 4], {}, NODES)
        assert got == Choice((2, 3, 10, 11), 0)

    def test_tie_goes_to_least_busy(self) -> None:
        busy = {0: 0.9, 2: 0.5, 6: 0.1}
        got = choose(2, GROUPS, [0, 0, 0, 0], busy, NODES)
        assert got == Choice((4, 5, 12, 13), 1)

    def test_bound_count_beats_busy(self) -> None:
        busy = {c: 0.0 for c in range(16)}
        busy.update({4: 1.0, 5: 1.0})
        got = choose(2, GROUPS, [2, 2, 0, 2], busy, NODES)
        assert isinstance(got, Choice) and got.cpus == (4, 5, 12, 13)

    def test_spreads_two_per_group(self) -> None:
        load = [0, 0, 0, 0]
        picks = []
        for _ in range(8):
            got = choose(4, GROUPS, load, {}, NODES)
            assert isinstance(got, Choice)
            i = GROUPS.index(got.cpus)
            load[i] += 4
            picks.append(i)
        assert sorted(picks) == [0, 0, 1, 1, 2, 2, 3, 3]

    def test_node_with_room_wins_a_tie(self) -> None:
        free = {0: 500, 1: 4000}
        got = choose(2, GROUPS, [0] * 4, {}, NODES, -1, 2048, free)
        assert got == Choice((4, 5, 12, 13), 1)
        # Room does not beat fewer bound vCPUs
        got = choose(2, GROUPS, [0, 4, 4, 4], {}, NODES, -1, 2048, free)
        assert got == Choice((0, 1, 8, 9), 0)

    def test_memless_node_avoided(self) -> None:
        # Node 1 has no memory: its groups lose even with no VMs on them
        got = choose(2, GROUPS, [8, 8, 0, 0], {}, NODES, memless={1})
        assert got == Choice((0, 1, 8, 9), 0)
        # ... unless nothing else fits
        got = choose(2, GROUPS, [0] * 4, {}, NODES, node=1, memless={1})
        assert got == Choice((4, 5, 12, 13), 1)

    def test_too_many_vcpus(self) -> None:
        got = choose(6, GROUPS, [0] * 4, {}, NODES)
        assert got == "6 vCPUs, and an L3 group has at most 4 CPUs"

    def test_host_node_confines(self) -> None:
        got = choose(2, GROUPS, [0, 0, 4, 0], {}, NODES, node=1)
        assert got == Choice((6, 7, 14, 15), 1)

    def test_host_node_without_a_group(self) -> None:
        got = choose(2, GROUPS, [0] * 4, {}, NODES, node=3)
        assert got == "host node 3 has no L3 group of 2 CPUs"

    def test_group_across_nodes(self) -> None:
        got = choose(2, [(3, 4)], [0], {}, NODES)
        assert got == Choice((3, 4), -1)


def test_node_free_from_sysfs(tmp_path: Path) -> None:
    for n, kb in ((0, 2048000), (1, 512)):
        d = tmp_path / f"node{n}"
        d.mkdir()
        d.joinpath("meminfo").write_text(
            f"Node {n} MemTotal:       16000000 kB\n"
            f"Node {n} MemFree:        {kb} kB\n"
        )
    with patch.object(l3_bind, "SYS_NODE", tmp_path):
        assert l3_bind.node_free_mb() == {0: 2000, 1: 0}


def test_memless_nodes_from_sysfs(tmp_path: Path) -> None:
    for n, kb in ((0, 16000000), (1, 0)):
        d = tmp_path / f"node{n}"
        d.mkdir()
        d.joinpath("meminfo").write_text(
            f"Node {n} MemTotal:       {kb} kB\nNode {n} MemFree:        0 kB\n"
        )
    with patch.object(l3_bind, "SYS_NODE", tmp_path):
        assert l3_bind.memless_nodes() == {1}


class TestLoad:
    def test_running_bound_and_pinned_peers(
        self,
        tmp_vmdir: Path,  # noqa: F811
    ) -> None:
        VMInfo(name="b1", ip="1", pid=41, vcpus=4, l3_cpus="0-1,8-9").save()
        VMInfo(name="dead", ip="2", pid=42, vcpus=4, l3_cpus="2-3").save()
        # A pinned VM whose cores straddle groups 2 and 3
        VMInfo(name="p1", ip="3", pid=43, vcpus=2, pin_cpus="5-6").save()
        VMInfo(name="self", ip="4", pid=44, vcpus=4, l3_cpus="6-7").save()
        with patch.object(
            qemu_run, "is_running", side_effect=lambda vm: vm.pid != 42
        ):
            assert l3_bind.group_load("self", GROUPS) == [4, 0, 2, 2]


class TestWanted:
    def _conf(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, text: str):
        conf = tmp_path / "ltvm.conf"
        conf.write_text(text)
        monkeypatch.setenv("LTVM_SITE_CONFIG", str(conf))

    def test_site_default(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        self._conf(monkeypatch, tmp_path, "")
        assert l3_bind.site_default() is l3_bind.DEFAULT_ON
        self._conf(monkeypatch, tmp_path, "[host]\nl3_bind = off\n")
        assert l3_bind.site_default() is False
        self._conf(monkeypatch, tmp_path, "[host]\nl3_bind = on\n")
        assert l3_bind.site_default() is True
        self._conf(monkeypatch, tmp_path, "[host]\nl3_bind = maybe\n")
        assert l3_bind.site_default() is l3_bind.DEFAULT_ON

    def test_vm_overrides_site(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        self._conf(monkeypatch, tmp_path, "[host]\nl3_bind = off\n")
        with patch.object(l3_bind, "unsupported", return_value=None):
            assert not l3_bind.wanted(VMInfo(name="a", ip="1"))
            assert l3_bind.wanted(VMInfo(name="a", ip="1", l3_bind=True))
        self._conf(monkeypatch, tmp_path, "[host]\nl3_bind = on\n")
        with patch.object(l3_bind, "unsupported", return_value=None):
            assert l3_bind.wanted(VMInfo(name="a", ip="1"))
            assert not l3_bind.wanted(VMInfo(name="a", ip="1", l3_bind=False))

    @pytest.mark.parametrize("host", ["macos", "wsl2", "vm", "one"])
    def test_unsupported_hosts(
        self, host: str, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        _sysfs(tmp_path, ["0-3"] if host == "one" else ["0-1", "2-3"], 4)
        with (
            patch.object(l3_bind, "SYS_CPU", tmp_path),
            patch.object(l3_bind, "is_macos", return_value=host == "macos"),
            patch.object(l3_bind, "is_wsl2", return_value=host == "wsl2"),
            patch.object(l3_bind, "host_is_vm", return_value=host == "vm"),
            patch.object(
                l3_bind.os,
                "sched_getaffinity",
                create=True,
                return_value={0, 1, 2, 3},
            ),
        ):
            assert l3_bind.unsupported() is not None
            assert not l3_bind.wanted(VMInfo(name="a", ip="1", l3_bind=True))
            assert "--l3-bind does nothing here" in capsys.readouterr().err
            # Not asked for by name: no note
            assert not l3_bind.wanted(VMInfo(name="a", ip="1"))
            assert capsys.readouterr().err == ""

    def test_bare_metal_with_groups(self, tmp_path: Path) -> None:
        _sysfs(tmp_path, ["0-1", "2-3"], 4)
        with (
            patch.object(l3_bind, "SYS_CPU", tmp_path),
            patch.object(l3_bind, "is_macos", return_value=False),
            patch.object(l3_bind, "is_wsl2", return_value=False),
            patch.object(l3_bind, "host_is_vm", return_value=False),
            patch.object(
                l3_bind.os,
                "sched_getaffinity",
                create=True,
                return_value={0, 1, 2, 3},
            ),
        ):
            assert l3_bind.unsupported() is None

    def test_big_vm_starts_unbound(self) -> None:
        vm = VMInfo(name="a", ip="1", vcpus=8)
        with (
            patch.object(l3_bind, "wanted", return_value=True),
            patch.object(l3_bind, "l3_groups", return_value=GROUPS),
            patch.object(l3_bind, "group_load", return_value=[0] * 4),
            patch.object(l3_bind, "cpu_busy", return_value={}),
            patch.object(l3_bind, "cpu_nodes", return_value=NODES),
            patch.object(l3_bind, "node_free_mb", return_value={}),
        ):
            assert l3_bind.plan_for(vm) is None


def test_host_is_vm(tmp_path: Path) -> None:
    info = tmp_path / "cpuinfo"
    with patch.object(l3_bind, "CPUINFO", info):
        assert l3_bind.host_is_vm() is False
        info.write_text("processor\t: 0\nflags\t\t: fpu vme sse2\n")
        assert l3_bind.host_is_vm() is False
        info.write_text("flags\t\t: fpu vme hypervisor sse2\n")
        assert l3_bind.host_is_vm() is True


class TestPrefix:
    def test_taskset(self) -> None:
        with patch.object(l3_bind.shutil, "which", return_value="/bin/x"):
            got = l3_bind.launch_prefix(Choice((4, 5, 12, 13), 1))
        assert got == ["taskset", "-c", "4-5,12-13"]

    def test_none(self) -> None:
        assert l3_bind.launch_prefix(None) == []

    def test_host_node_without_qemu_numa(self) -> None:
        with patch.object(l3_bind.shutil, "which", return_value="/bin/x"):
            got = l3_bind.launch_prefix(Choice((4, 5), 1), 1, False)
        assert got == ["numactl", "--physcpubind=4-5", "--membind=1"]


def test_info_round_trip(tmp_vmdir: Path) -> None:  # noqa: F811
    vm = _make_vm(tmp_vmdir)
    vm.save()
    got = VMInfo.load(vm.name)
    assert got.l3_bind is None and got.l3_cpus == ""
    for value in (True, False):
        vm.l3_bind = value
        vm.l3_cpus = "4-7,68-71"
        vm.save()
        got = VMInfo.load(vm.name)
        assert got.l3_bind is value and got.l3_cpus == "4-7,68-71"


def test_snapshot_ignores_placement(tmp_vmdir: Path) -> None:  # noqa: F811
    vm = _make_vm(tmp_vmdir)
    saved = mem_snapshot.config_of(vm)
    vm.l3_bind = False
    vm.l3_cpus = "4-7"
    assert mem_snapshot.config_changes(saved, vm) == []


class TestLaunch:
    def _argv(
        self, vm: VMInfo, choice: Choice | None, pin: Plan | None = None
    ) -> list[str]:
        h = _LaunchHarness()
        with (
            patch.object(l3_bind, "plan_for", return_value=choice),
            patch.object(qemu_run.vcpu_pin, "plan_for", return_value=pin),
            patch.object(qemu_run.vcpu_pin, "apply"),
            patch.object(l3_bind.shutil, "which", return_value="/bin/x"),
        ):
            vm.save()
            _run_launch(vm, h)
        return h.qemu_argv or []

    def test_bound_launch_records_the_group(
        self,
        tmp_vmdir: Path,  # noqa: F811
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        vm = _make_vm(tmp_vmdir)
        argv = self._argv(vm, Choice((4, 5, 12, 13), 1))
        assert argv[:3] == ["taskset", "-c", "4-5,12-13"]
        assert VMInfo.load(vm.name).l3_cpus == "4-5,12-13"
        assert "bound to L3 group 4-5,12-13 (host node 1)" in (
            capsys.readouterr().out
        )

    def test_unbound_launch(self, tmp_vmdir: Path) -> None:  # noqa: F811
        vm = _make_vm(tmp_vmdir)
        argv = self._argv(vm, None)
        assert argv[0] != "taskset"
        assert VMInfo.load(vm.name).l3_cpus == ""

    def test_pin_wins(self, tmp_vmdir: Path) -> None:  # noqa: F811
        vm = _make_vm(tmp_vmdir)
        with patch.object(qemu_run.vcpu_pin.shutil, "which", return_value="x"):
            argv = self._argv(
                vm, Choice((0, 1, 8, 9), 0), Plan((4, 5), (12, 13), 1)
            )
        assert argv[:3] == ["taskset", "-c", "4-5,12-13"]
        assert VMInfo.load(vm.name).l3_cpus == ""

    def test_host_node_uses_the_group(self, tmp_vmdir: Path) -> None:  # noqa: F811
        vm = _make_vm(tmp_vmdir)
        vm.host_node = 1
        with (
            patch("ltvm_pkg.qemu_run.host_node_cpus", return_value="4-7"),
            patch("ltvm_pkg.qemu_run.qemu_binds_numa", return_value=True),
        ):
            argv = self._argv(vm, Choice((4, 5, 12, 13), 1))
        assert argv[:3] == ["taskset", "-c", "4-5,12-13"]


def test_stop_frees_the_group(tmp_vmdir: Path) -> None:  # noqa: F811
    vm = _make_vm(tmp_vmdir)
    vm.l3_cpus = "4-5,12-13"
    vm.save()
    with (
        patch.object(qemu_run, "is_running", return_value=False),
        patch.object(qemu_run, "is_macos", return_value=True),
    ):
        qemu_run.kill_qemu(vm)
    assert VMInfo.load(vm.name).l3_cpus == ""


class TestParser:
    def test_create(self, parser: argparse.ArgumentParser) -> None:
        assert parser.parse_args(["create", "co1-x"]).l3_bind is None
        a = parser.parse_args(["create", "co1-x", "--l3-bind"])
        assert a.l3_bind is True
        a = parser.parse_args(["create", "co1-x", "--no-l3-bind"])
        assert a.l3_bind is False

    def test_cluster_create(self, parser: argparse.ArgumentParser) -> None:
        argv = ["cluster", "create", "co1", "mgs+mds:co1-mds:1"]
        assert parser.parse_args(argv).l3_bind is None
        assert parser.parse_args([*argv, "--no-l3-bind"]).l3_bind is False

    def test_vm_set(self, parser: argparse.ArgumentParser) -> None:
        a = parser.parse_args(["vm", "set", "co1-x", "--l3-bind", "off"])
        assert a.l3_bind == "off"
        with pytest.raises(SystemExit):
            parser.parse_args(["vm", "set", "co1-x", "--l3-bind", "maybe"])


def test_vm_set(
    tmp_vmdir: Path,  # noqa: F811
    capsys: pytest.CaptureFixture[str],
) -> None:
    vm = _make_vm(tmp_vmdir)
    vm.save()
    with patch.object(vm_commands, "is_running", return_value=False):
        for value in ("off", "default"):
            vm_commands.cmd_set(
                argparse.Namespace(
                    name=vm.name, vcpus=None, mem=None, l3_bind=value
                )
            )
            want = False if value == "off" else None
            assert VMInfo.load(vm.name).l3_bind is want
    out = capsys.readouterr().out
    assert "l3 bind default -> off" in out and "l3 bind off -> default" in out


class TestCluster:
    def _argv(self, **kw: object) -> list[str]:
        node = vm_cluster.parse_node_spec("oss:k-oss:2")
        with patch.object(vm_cluster, "_run_prefixed") as run:
            run.return_value = MagicMock(returncode=0, stdout="", stderr="")
            vm_cluster._create_one_node(node, VMOptions(**kw))  # type: ignore[arg-type]
        return list(run.call_args.args[0])

    def test_reaches_each_node(self) -> None:
        assert "--l3-bind" in self._argv(l3_bind=True)
        assert "--no-l3-bind" in self._argv(l3_bind=False)

    def test_not_given_adds_nothing(self) -> None:
        argv = self._argv()
        assert "--l3-bind" not in argv and "--no-l3-bind" not in argv
