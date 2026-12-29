"""A VM whose memory the host does not merge (--no-ksm)."""

from __future__ import annotations

import argparse
import importlib.machinery
import importlib.util
import json
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from ltvm_pkg import qemu_run, vm_cluster, vm_commands
from ltvm_pkg.vm_options import VMOptions
from ltvm_pkg.vm_state import VMInfo
from tests.test_qemu_run import (  # noqa: F401
    _force_linux_host,
    _LaunchHarness,
    _make_vm,
    _run_launch,
    tmp_vmdir,
)


@pytest.fixture(scope="module")
def parser() -> argparse.ArgumentParser:
    loader = importlib.machinery.SourceFileLoader(
        "ltvm_cli_no_ksm", str(Path(__file__).resolve().parent.parent / "ltvm")
    )
    spec = importlib.util.spec_from_loader("ltvm_cli_no_ksm", loader)
    assert spec is not None
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod.build_parser()


class TestParser:
    def test_create(self, parser: argparse.ArgumentParser) -> None:
        assert parser.parse_args(["create", "co1-x"]).no_ksm is False
        assert parser.parse_args(["create", "co1-x", "--no-ksm"]).no_ksm

    def test_cluster_create(self, parser: argparse.ArgumentParser) -> None:
        argv = ["cluster", "create", "co1", "mgs+mds:co1-mds:1"]
        assert parser.parse_args(argv).no_ksm is False
        assert parser.parse_args([*argv, "--no-ksm"]).no_ksm

    def test_vm_set(self, parser: argparse.ArgumentParser) -> None:
        assert parser.parse_args(["vm", "set", "co1-x"]).ksm is None
        a = parser.parse_args(["vm", "set", "co1-x", "--ksm", "off"])
        assert a.ksm == "off"
        with pytest.raises(SystemExit):
            parser.parse_args(["vm", "set", "co1-x", "--ksm", "maybe"])


def test_info_round_trip(tmp_vmdir: Path) -> None:  # noqa: F811
    vm = _make_vm(tmp_vmdir)
    assert vm.no_ksm is False
    vm.no_ksm = True
    vm.save()
    assert VMInfo.load(vm.name).no_ksm is True


def test_old_info_is_merged(tmp_vmdir: Path) -> None:  # noqa: F811
    vm = _make_vm(tmp_vmdir)
    vm.no_ksm = True
    vm.save()
    text = vm.info_path.read_text()
    vm.info_path.write_text(
        "".join(ln for ln in text.splitlines(True) if "NO_KSM" not in ln)
    )
    assert VMInfo.load(vm.name).no_ksm is False


def _machine(vm: VMInfo) -> str:
    h = _LaunchHarness()
    _run_launch(vm, h)
    argv = h.qemu_argv or []
    return argv[argv.index("-machine") + 1]


class TestLaunch:
    def test_plain_vm_says_nothing(self, tmp_vmdir: Path) -> None:  # noqa: F811
        assert "mem-merge" not in _machine(_make_vm(tmp_vmdir))

    def test_no_ksm_turns_merging_off(self, tmp_vmdir: Path) -> None:  # noqa: F811
        vm = _make_vm(tmp_vmdir)
        vm.no_ksm = True
        assert _machine(vm).endswith(",mem-merge=off")

    def test_with_numa_nodes(self, tmp_vmdir: Path) -> None:  # noqa: F811
        vm = _make_vm(tmp_vmdir)
        vm.vcpus = 4
        vm.numa_nodes = 2
        vm.no_ksm = True
        assert ",mem-merge=off" in _machine(vm)


class TestBudget:
    def test_counts_in_full(self, tmp_vmdir: Path) -> None:  # noqa: F811
        vm = _make_vm(tmp_vmdir)
        assert vm.unmerged_ram is False
        vm.no_ksm = True
        assert vm.unmerged_ram is True
        assert qemu_run.charged_mb(vm.mem, vm.unmerged_ram, 2.0) == 2 * vm.mem

    def test_running_vm_is_charged_overcommit_times(
        self,
        tmp_vmdir: Path,  # noqa: F811
    ) -> None:
        VMInfo(
            name="k-off", ip="10.0.0.9", pid=42, mem=4096, no_ksm=True
        ).save()
        VMInfo(name="k-on", ip="10.0.0.8", pid=43, mem=1024).save()
        with patch.object(qemu_run, "is_running", return_value=True):
            got = dict(qemu_run.running_vm_memory(overcommit=2.0))
        assert got == {"k-off": 8192, "k-on": 1024}

    @pytest.mark.usefixtures("reserved_packing")
    def test_live_room_takes_what_is_left_whole(
        self,
        tmp_vmdir: Path,  # noqa: F811
    ) -> None:
        VMInfo(
            name="k-off", ip="10.0.0.9", pid=42, mem=4096, no_ksm=True
        ).save()
        VMInfo(name="k-on", ip="10.0.0.8", pid=43, mem=4096).save()
        with (
            patch.object(qemu_run, "is_running", return_value=True),
            patch.object(qemu_run, "resident_mb", return_value=1096),
            patch.object(qemu_run, "_memory_overcommit", return_value=2.0),
            patch.object(
                qemu_run,
                "live_memory",
                return_value=qemu_run.LiveMemory(20000),
            ),
        ):
            room = qemu_run.live_headroom()
        # 3000 MiB to come from each: whole for k-off, half for k-on.
        assert room is not None
        assert room[0] == 20000 - 3000 - 1500 - 1024

    def test_list_reports_it(
        self,
        tmp_vmdir: Path,  # noqa: F811
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        from ltvm_pkg.qemu_run import MemoryBudget

        VMInfo(
            name="k-off", ip="10.0.0.9", pid=42, mem=4096, no_ksm=True
        ).save()
        VMInfo(name="k-on", ip="10.0.0.8", pid=43, mem=1024).save()
        budget = MemoryBudget(11264, "MemTotal", 1024, 2.0)
        with (
            patch(
                "ltvm_pkg.vm_commands.is_running",
                side_effect=lambda vm: vm.pid > 0,
            ),
            patch("ltvm_pkg.vm_commands._rss_mb", return_value=900),
            patch("ltvm_pkg.qemu_run.guest_memory_budget", return_value=budget),
        ):
            vm_commands.cmd_list(argparse.Namespace(json=True))
            data = json.loads(capsys.readouterr().out)
            vm_commands.cmd_list(argparse.Namespace(json=False))
            text = capsys.readouterr().out
        flags = {v["name"]: v["no_ksm"] for v in data["vms"]}
        assert flags == {"k-off": True, "k-on": False}
        assert data["totals"]["mem_used_mb"] == 2 * 4096 + 1024
        lines = {ln.split()[0]: ln for ln in text.splitlines() if ln.strip()}
        assert lines["k-off"].endswith(" no-ksm")
        assert "no-ksm" not in lines["k-on"]


class TestVmSet:
    def _set(self, tmp_vmdir: Path, ksm: str, no_ksm: bool) -> VMInfo:  # noqa: F811
        vm = _make_vm(tmp_vmdir)
        vm.no_ksm = no_ksm
        vm.save()
        ns = argparse.Namespace(name=vm.name, vcpus=None, mem=None, ksm=ksm)
        with patch.object(vm_commands, "is_running", return_value=False):
            vm_commands.cmd_set(ns)
        return VMInfo.load(vm.name)

    def test_off(
        self,
        tmp_vmdir: Path,  # noqa: F811
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        assert self._set(tmp_vmdir, "off", False).no_ksm is True
        assert "ksm on -> off" in capsys.readouterr().out

    def test_on(self, tmp_vmdir: Path) -> None:  # noqa: F811
        assert self._set(tmp_vmdir, "on", True).no_ksm is False

    def test_same_is_no_change(
        self,
        tmp_vmdir: Path,  # noqa: F811
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        assert self._set(tmp_vmdir, "off", True).no_ksm is True
        assert "no change" in capsys.readouterr().out

    def test_macos_says_it_does_nothing(
        self,
        tmp_vmdir: Path,  # noqa: F811
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        with patch.object(vm_commands, "is_macos", return_value=True):
            self._set(tmp_vmdir, "off", False)
        assert "does nothing on macOS" in capsys.readouterr().err


def test_macos_leaves_the_machine_alone() -> None:
    assert qemu_run.mem_merge_arg(True) == ",mem-merge=off"
    assert qemu_run.mem_merge_arg(False) == ""
    with patch.object(qemu_run, "is_macos", return_value=True):
        assert qemu_run.mem_merge_arg(True) == ""


def test_ignored_on_an_existing_vm_is_reported(
    tmp_vmdir: Path,  # noqa: F811
    capsys: pytest.CaptureFixture[str],
) -> None:
    vm = _make_vm(tmp_vmdir)
    vm.save()
    args = argparse.Namespace(no_ksm=True)
    vm_commands._warn_ignored_resource_flags(
        vm, args, ["ltvm", "create", vm.name, "--no-ksm"]
    )
    assert "--no-ksm" in capsys.readouterr().err


class TestCluster:
    def _argv(self, **kw: object) -> list[str]:
        node = vm_cluster.parse_node_spec("oss:k-oss:2")
        with patch.object(vm_cluster, "_run_prefixed") as run:
            run.return_value = MagicMock(returncode=0, stdout="", stderr="")
            vm_cluster._create_one_node(node, VMOptions(**kw))  # type: ignore[arg-type]
        return list(run.call_args.args[0])

    def test_reaches_each_node(self) -> None:
        assert "--no-ksm" in self._argv(no_ksm=True)

    def test_not_given_adds_nothing(self) -> None:
        assert "--no-ksm" not in self._argv()

    def test_dry_run_names_it(
        self,
        tmp_vmdir: Path,  # noqa: F811
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        args = argparse.Namespace(
            name="k",
            nodes=["mgs+mds:k-mds1:1", "client:k-c"],
            vcpus=2,
            mem=None,
            os=None,
            arch=None,
            disk_size=None,
            nic=None,
            disk_dir=None,
            disk_cache=None,
            disk_prealloc=None,
            no_ksm=True,
            dry_run=True,
            owner_id="test",
        )
        vm_cluster.cmd_cluster_create(args)
        assert "ksm:     off" in capsys.readouterr().out

    def test_memory_check_counts_nodes_in_full(self) -> None:
        from ltvm_pkg.qemu_run import MemoryBudget

        nodes = [
            vm_cluster.parse_node_spec("mgs+mds:k-mds1:1"),
            vm_cluster.parse_node_spec("client:k-c"),
        ]
        # 8 GiB budget, 16 GiB limit: two 6 GiB nodes fit merged, not in full.
        budget = MemoryBudget(9216, "MemTotal", 1024, 2.0)
        with (
            patch("ltvm_pkg.qemu_run.guest_memory_budget", return_value=budget),
            patch("ltvm_pkg.qemu_run.running_vm_memory", return_value=[]),
        ):
            vm_cluster._require_cluster_memory(nodes, 6144, {}, None, 0)
            with pytest.raises(SystemExit):
                vm_cluster._require_cluster_memory(
                    nodes, 6144, {}, None, 0, unmerged_ram=True
                )
