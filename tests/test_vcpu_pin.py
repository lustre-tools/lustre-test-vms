"""--pin: each vCPU on a host core of its own (vcpu_pin.py)."""

from __future__ import annotations

import argparse
import importlib.machinery
import importlib.util
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from ltvm_pkg import qemu_run, vcpu_pin, vm_cluster, vm_commands
from ltvm_pkg.vcpu_pin import Plan, choose
from ltvm_pkg.vm_options import VMOptions
from ltvm_pkg.vm_state import VMInfo
from tests.test_qemu_run import (  # noqa: F401
    _force_linux_host,
    _LaunchHarness,
    _make_vm,
    _run_launch,
    tmp_vmdir,
)

# Two nodes of four cores, SMT pairs (n, n + 8): node 0 has CPUs 0-3 and
# 8-11, node 1 has 4-7 and 12-15.
CORES = [(c, c + 8) for c in range(8)]
NODES = {c: (0 if c % 8 < 4 else 1) for c in range(16)}


@pytest.fixture(scope="module")
def parser() -> argparse.ArgumentParser:
    loader = importlib.machinery.SourceFileLoader(
        "ltvm_cli_pin", str(Path(__file__).resolve().parent.parent / "ltvm")
    )
    spec = importlib.util.spec_from_loader("ltvm_cli_pin", loader)
    assert spec is not None
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod.build_parser()


class TestCpulist:
    @pytest.mark.parametrize(
        "text,cpus",
        [
            ("0-3,8", [0, 1, 2, 3, 8]),
            ("5", [5]),
            ("", []),
            ("0,2-3\n", [0, 2, 3]),
        ],
    )
    def test_round_trip(self, text: str, cpus: list[int]) -> None:
        assert vcpu_pin.parse_cpulist(text) == cpus
        assert vcpu_pin.parse_cpulist(vcpu_pin.format_cpulist(cpus)) == cpus

    def test_format(self) -> None:
        assert vcpu_pin.format_cpulist([9, 8, 1, 0, 3]) == "0-1,3,8-9"


class TestChoose:
    def test_one_node_least_busy(self) -> None:
        busy = {c: 0.0 for c in range(16)}
        busy.update({0: 0.9, 1: 0.9, 2: 0.9})  # node 0 is busy
        got = choose(2, CORES, NODES, set(), busy)
        assert got == Plan((4, 5), (12, 13), 1)
        assert got.cpus == [4, 5, 12, 13]

    def test_busy_sibling_counts_against_its_core(self) -> None:
        busy = {12: 1.0}  # core 4's sibling
        got = choose(1, CORES[4:], NODES, set(), busy)
        assert isinstance(got, Plan) and got.vcpu_cpus == (5,)

    def test_held_cores_are_skipped(self) -> None:
        # Another VM holds three of node 0's cores (by either thread)
        held = {0, 9, 2}
        got = choose(2, CORES, NODES, held, {}, node=-1)
        assert isinstance(got, Plan)
        assert held.isdisjoint(got.cpus)
        assert got.node == 1

    def test_host_node_confines(self) -> None:
        got = choose(3, CORES, NODES, set(), {5: 1.0}, node=1)
        assert got == Plan((4, 6, 7), (12, 14, 15), 1)

    def test_host_node_too_small(self) -> None:
        got = choose(3, CORES, NODES, {4, 5}, {}, node=1)
        assert got == "host node 1 has 2 free cores for 3 vCPUs"

    def test_spans_nodes_when_none_fits(self) -> None:
        got = choose(6, CORES, NODES, set(), {})
        assert isinstance(got, Plan)
        assert got.node == -1 and len(got.vcpu_cpus) == 6

    def test_too_few_free(self) -> None:
        got = choose(3, CORES, NODES, set(range(16)) - {0, 8, 5, 13}, {})
        assert got == "2 free cores on this host for 3 vCPUs"

    def test_no_smt(self) -> None:
        got = choose(2, [(0,), (1,), (2,)], {}, set(), {0: 0.5})
        assert got == Plan((1, 2), (), 0)
        assert isinstance(got, Plan) and got.rest == (1, 2)


class TestHostReaders:
    def test_cores_from_sysfs(self, tmp_path: Path) -> None:
        for cpu in range(4):
            topo = tmp_path / f"cpu{cpu}" / "topology"
            topo.mkdir(parents=True)
            topo.joinpath("thread_siblings_list").write_text(
                f"{cpu % 2},{cpu % 2 + 2}\n"
            )
        with (
            patch.object(vcpu_pin, "SYS_CPU", tmp_path),
            patch.object(
                vcpu_pin.os,
                "sched_getaffinity",
                create=True,
                return_value={0, 1, 2, 3},
            ),
        ):
            assert vcpu_pin.host_cores() == [(0, 2), (1, 3)]
        # A cpuset that splits a core leaves that core out.
        with (
            patch.object(vcpu_pin, "SYS_CPU", tmp_path),
            patch.object(
                vcpu_pin.os,
                "sched_getaffinity",
                create=True,
                return_value={0, 1, 2},
            ),
        ):
            assert vcpu_pin.host_cores() == [(0, 2)]

    def test_nodes_from_sysfs(self, tmp_path: Path) -> None:
        for n, cpus in ((0, "0-1,4-5"), (1, "2-3,6-7")):
            (tmp_path / f"node{n}").mkdir()
            (tmp_path / f"node{n}" / "cpulist").write_text(cpus + "\n")
        with patch.object(vcpu_pin, "SYS_NODE", tmp_path):
            nodes = vcpu_pin.cpu_nodes()
        assert nodes == {0: 0, 1: 0, 4: 0, 5: 0, 2: 1, 3: 1, 6: 1, 7: 1}

    def test_busy_from_proc_stat(self, tmp_path: Path) -> None:
        stat = tmp_path / "stat"
        samples = [
            "cpu  9 9 9 9 9 9 9 9\n"
            "cpu0 100 0 0 100 0 0 0 0 0 0\n"
            "cpu1 100 0 0 100 0 0 0 0 0 0\n",
            "cpu  9 9 9 9 9 9 9 9\n"
            "cpu0 175 0 0 125 0 0 0 0 0 0\n"
            "cpu1 100 0 0 200 0 0 0 0 0 0\n",
        ]

        def sleep(_s: float) -> None:
            stat.write_text(samples[1])

        stat.write_text(samples[0])
        with (
            patch.object(vcpu_pin, "PROC_STAT", stat),
            patch.object(vcpu_pin.time, "sleep", side_effect=sleep),
        ):
            assert vcpu_pin.cpu_busy() == {0: 0.75, 1: 0.0}


class TestHeld:
    def test_only_running_peers_hold(self, tmp_vmdir: Path) -> None:  # noqa: F811
        VMInfo(name="p-run", ip="10.0.0.2", pid=41, pin_cpus="4-5").save()
        VMInfo(name="p-dead", ip="10.0.0.3", pid=42, pin_cpus="6-7").save()
        VMInfo(name="p-self", ip="10.0.0.4", pid=43, pin_cpus="0-1").save()
        with patch.object(
            qemu_run, "is_running", side_effect=lambda vm: vm.pid != 42
        ):
            assert vcpu_pin.held_cpus("p-self") == {4, 5}


class TestWanted:
    def _conf(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, text: str):
        conf = tmp_path / "ltvm.conf"
        conf.write_text(text)
        monkeypatch.setenv("LTVM_SITE_CONFIG", str(conf))

    def test_site_default(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        assert vcpu_pin.site_default() is False
        self._conf(monkeypatch, tmp_path, "[host]\npin = on\n")
        assert vcpu_pin.site_default() is True
        self._conf(monkeypatch, tmp_path, "[host]\npin = sometimes\n")
        assert vcpu_pin.site_default() is False

    def test_vm_overrides_site(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        self._conf(monkeypatch, tmp_path, "[host]\npin = on\n")
        with patch.object(vcpu_pin, "unsupported", return_value=None):
            assert vcpu_pin.wanted(VMInfo(name="a", ip="1"))
            assert not vcpu_pin.wanted(VMInfo(name="a", ip="1", pin=False))

    @pytest.mark.parametrize("host", ["is_macos", "is_wsl2"])
    def test_no_op_with_a_note(
        self, host: str, capsys: pytest.CaptureFixture[str]
    ) -> None:
        with (
            patch.object(vcpu_pin, "is_macos", return_value=host == "is_macos"),
            patch.object(vcpu_pin, "is_wsl2", return_value=host == "is_wsl2"),
        ):
            assert not vcpu_pin.wanted(VMInfo(name="a", ip="1", pin=True))
            assert "--pin does nothing here" in capsys.readouterr().err
            # Not asked for by name: no note
            assert vcpu_pin.wanted(VMInfo(name="a", ip="1")) is False
            assert capsys.readouterr().err == ""

    def test_too_few_starts_unpinned(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        vm = VMInfo(name="a", ip="1", vcpus=4, pin=True)
        with (
            patch.object(vcpu_pin, "unsupported", return_value=None),
            patch.object(vcpu_pin, "host_cores", return_value=CORES[:2]),
            patch.object(vcpu_pin, "cpu_nodes", return_value=NODES),
            patch.object(vcpu_pin, "held_cpus", return_value=set()),
            patch.object(vcpu_pin, "cpu_busy", return_value={}),
        ):
            assert vcpu_pin.plan_for(vm) is None
        assert "starts unpinned: 2 free cores" in capsys.readouterr().err


def test_info_round_trip(tmp_vmdir: Path) -> None:  # noqa: F811
    vm = _make_vm(tmp_vmdir)
    vm.save()
    got = VMInfo.load(vm.name)
    assert got.pin is None and got.pin_cpus == ""
    for value in (True, False):
        vm.pin = value
        vm.pin_cpus = "2-3,10-11"
        vm.save()
        got = VMInfo.load(vm.name)
        assert got.pin is value and got.pin_cpus == "2-3,10-11"


class TestLaunch:
    def _argv(
        self, vm: VMInfo, plan: Plan | None
    ) -> tuple[list[str], MagicMock]:
        h = _LaunchHarness()
        with (
            patch.object(vcpu_pin, "plan_for", return_value=plan),
            patch.object(vcpu_pin, "apply") as apply,
            patch.object(vcpu_pin.shutil, "which", return_value="/bin/taskset"),
        ):
            vm.save()
            _run_launch(vm, h)
        return h.qemu_argv or [], apply

    def test_pinned_launch(self, tmp_vmdir: Path) -> None:  # noqa: F811
        plan = Plan((4, 5), (12, 13), 1)
        argv, apply = self._argv(_make_vm(tmp_vmdir), plan)
        assert argv[:3] == ["taskset", "-c", "4-5,12-13"]
        assert apply.call_args.args[1] == plan

    def test_unpinned_launch(self, tmp_vmdir: Path) -> None:  # noqa: F811
        argv, apply = self._argv(_make_vm(tmp_vmdir), None)
        assert argv[0] != "taskset"
        apply.assert_not_called()

    def test_host_node_keeps_its_prefix(self, tmp_vmdir: Path) -> None:  # noqa: F811
        vm = _make_vm(tmp_vmdir)
        vm.host_node = 1
        with (
            patch("ltvm_pkg.qemu_run.host_node_cpus", return_value="4-7"),
            patch("ltvm_pkg.qemu_run.qemu_binds_numa", return_value=True),
        ):
            argv, apply = self._argv(vm, Plan((4, 5), (12, 13), 1))
        assert argv[:3] == ["taskset", "-c", "4-7"]
        apply.assert_called_once()


class TestApply:
    def _apply(
        self, vm: VMInfo, setaff: MagicMock, sudo: MagicMock | None = None
    ) -> bool:
        cpus = [
            {"cpu-index": 1, "thread-id": 202},
            {"cpu-index": 0, "thread-id": 201},
        ]
        with (
            patch("ltvm_pkg.vm_commands.qmp_execute", return_value=cpus),
            patch.object(
                vcpu_pin, "_threads", return_value=[200, 201, 202, 203]
            ),
            patch.object(vcpu_pin.os, "sched_setaffinity", setaff, create=True),
            patch("ltvm_pkg.priv.sudo_run", sudo or MagicMock()),
        ):
            return vcpu_pin.apply(vm, Plan((4, 5), (12, 13), 1))

    def test_pins_and_records(self, tmp_vmdir: Path) -> None:  # noqa: F811
        vm = _make_vm(tmp_vmdir)
        vm.pid = 200
        vm.save()
        setaff = MagicMock()
        assert self._apply(vm, setaff)
        calls = {c.args[0]: list(c.args[1]) for c in setaff.call_args_list}
        assert calls == {201: [4], 202: [5], 200: [12, 13], 203: [12, 13]}
        assert VMInfo.load(vm.name).pin_cpus == "4-5,12-13"

    def test_root_qemu_through_sudo(self, tmp_vmdir: Path) -> None:  # noqa: F811
        vm = _make_vm(tmp_vmdir)
        vm.pid = 200
        vm.save()
        sudo = MagicMock(return_value=MagicMock(returncode=0))
        assert self._apply(vm, MagicMock(side_effect=PermissionError), sudo)
        argvs = [c.args[0] for c in sudo.call_args_list]
        assert ["taskset", "-pc", "4", "201"] in argvs
        assert ["taskset", "-pc", "12-13", "200"] in argvs

    def test_qmp_failure_leaves_it_unpinned(
        self,
        tmp_vmdir: Path,  # noqa: F811
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        vm = _make_vm(tmp_vmdir)
        vm.save()
        with (
            patch(
                "ltvm_pkg.vm_commands.qmp_execute",
                side_effect=OSError("refused"),
            ),
            patch.object(vcpu_pin.time, "sleep"),
        ):
            assert not vcpu_pin.apply(vm, Plan((4,), (12,), 1))
        assert "left unpinned" in capsys.readouterr().err
        assert VMInfo.load(vm.name).pin_cpus == ""


def test_stop_frees_the_cores(tmp_vmdir: Path) -> None:  # noqa: F811
    vm = _make_vm(tmp_vmdir)
    vm.pin_cpus = "4-5,12-13"
    vm.save()
    with (
        patch.object(qemu_run, "is_running", return_value=False),
        patch.object(qemu_run, "is_macos", return_value=True),
    ):
        qemu_run.kill_qemu(vm)
    assert VMInfo.load(vm.name).pin_cpus == ""


class TestParser:
    def test_create(self, parser: argparse.ArgumentParser) -> None:
        assert parser.parse_args(["create", "co1-x"]).pin is None
        assert parser.parse_args(["create", "co1-x", "--pin"]).pin is True
        assert parser.parse_args(["create", "co1-x", "--no-pin"]).pin is False

    def test_cluster_create(self, parser: argparse.ArgumentParser) -> None:
        argv = ["cluster", "create", "co1", "mgs+mds:co1-mds:1"]
        assert parser.parse_args(argv).pin is None
        assert parser.parse_args([*argv, "--pin"]).pin is True

    def test_vm_set(self, parser: argparse.ArgumentParser) -> None:
        assert parser.parse_args(["vm", "set", "co1-x"]).pin is None
        a = parser.parse_args(["vm", "set", "co1-x", "--pin", "default"])
        assert a.pin == "default"
        with pytest.raises(SystemExit):
            parser.parse_args(["vm", "set", "co1-x", "--pin", "maybe"])


class TestVmSet:
    def test_on_then_default(
        self,
        tmp_vmdir: Path,  # noqa: F811
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        vm = _make_vm(tmp_vmdir)
        vm.save()
        with patch.object(vm_commands, "is_running", return_value=False):
            for value in ("on", "default"):
                vm_commands.cmd_set(
                    argparse.Namespace(
                        name=vm.name, vcpus=None, mem=None, pin=value
                    )
                )
                want = True if value == "on" else None
                assert VMInfo.load(vm.name).pin is want
        out = capsys.readouterr().out
        assert "pin default -> on" in out and "pin on -> default" in out


class TestCluster:
    def _argv(self, **kw: object) -> list[str]:
        node = vm_cluster.parse_node_spec("oss:k-oss:2")
        with patch.object(vm_cluster, "_run_prefixed") as run:
            run.return_value = MagicMock(returncode=0, stdout="", stderr="")
            vm_cluster._create_one_node(node, VMOptions(**kw))  # type: ignore[arg-type]
        return list(run.call_args.args[0])

    def test_reaches_each_node(self) -> None:
        assert "--pin" in self._argv(pin=True)
        assert "--no-pin" in self._argv(pin=False)

    def test_not_given_adds_nothing(self) -> None:
        argv = self._argv()
        assert "--pin" not in argv and "--no-pin" not in argv
