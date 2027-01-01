"""Guest reclaim: kernel arguments that make a guest give memory back."""

from __future__ import annotations

import argparse
from collections.abc import Iterator
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from ltvm_pkg import (
    guest_reclaim,
    host_ksm,
    page_reporting,
    vm_cluster,
    vm_commands,
)
from ltvm_pkg.vm_options import VMOptions
from ltvm_pkg.vm_state import VMInfo
from tests.ltvm_script import load_ltvm
from tests.test_qemu_run import (  # noqa: F401
    _force_linux_host,
    _LaunchHarness,
    _make_vm,
    _run_launch,
    tmp_vmdir,
)

ALL = (guest_reclaim.REPORTING_ORDER, guest_reclaim.INIT_ON_FREE)


@pytest.fixture(autouse=True)
def _ksm_runs() -> Iterator[None]:
    with patch.object(host_ksm, "running", return_value=True):
        yield


@pytest.fixture(autouse=True)
def _linux_host() -> Iterator[None]:
    """Guest reclaim is Linux-only; the launch tests mean a Linux host."""
    with (
        patch.object(guest_reclaim, "is_macos", return_value=False),
        patch.object(page_reporting, "is_macos", return_value=False),
    ):
        yield


@pytest.fixture(scope="module")
def parser() -> argparse.ArgumentParser:
    mod = load_ltvm()
    return mod.build_parser()


@pytest.fixture
def site(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    conf = tmp_path / "ltvm.conf"
    monkeypatch.setenv("LTVM_SITE_CONFIG", str(conf))
    return conf


def _modinfo(vm: VMInfo, *entries: bytes) -> None:
    """Give *vm*'s kernel a modules.builtin.modinfo holding *entries*."""
    vm.kver = "5.14.0-test"
    d = Path(vm.kernel).parent / "modules" / "lib" / "modules" / vm.kver
    d.mkdir(parents=True, exist_ok=True)
    (d / "modules.builtin.modinfo").write_bytes(
        b"\0".join([b"button.parm=lid_init_state:x", *entries]) + b"\0"
    )


ORDER_ENTRY = b"page_reporting.parm=page_reporting_order:Set page reporting"


class TestActive:
    @pytest.mark.parametrize(
        ("cmdline", "want"),
        [
            (" ".join(ALL), True),
            ("page_reporting.page_reporting_order=2 init_on_free=on", True),
            (" ".join(ALL) + " init_on_free=0", False),
            (" ".join(ALL) + " page_reporting.page_reporting_order=9", False),
            (guest_reclaim.INIT_ON_FREE, False),
            (guest_reclaim.REPORTING_ORDER, False),
            ("page_reporting.page_reporting_order=x init_on_free=1", False),
            ("", False),
        ],
    )
    def test_active(self, cmdline: str, want: bool) -> None:
        assert guest_reclaim.active(cmdline) is want

    def _proc(self, tmp_path: Path, *argv: str) -> Path:
        (tmp_path / "7").mkdir()
        (tmp_path / "7" / "cmdline").write_bytes(
            b"\0".join(a.encode() for a in argv) + b"\0"
        )
        return tmp_path

    def test_booted_with(self, tmp_path: Path) -> None:
        proc = self._proc(
            tmp_path,
            "qemu-system-x86_64",
            "-device",
            page_reporting.DEVICE,
            "-append",
            "console=ttyS0 quiet " + " ".join(ALL),
        )
        assert guest_reclaim.booted_with(7, proc)

    def test_booted_without_the_balloon(self, tmp_path: Path) -> None:
        proc = self._proc(
            tmp_path, "qemu-system-x86_64", "-append", " ".join(ALL)
        )
        assert not guest_reclaim.booted_with(7, proc)

    def test_gone(self, tmp_path: Path) -> None:
        assert not guest_reclaim.booted_with(7, tmp_path)

    def test_expected(self, tmp_vmdir: Path) -> None:  # noqa: F811
        vm = _make_vm(tmp_vmdir)
        _modinfo(vm, ORDER_ENTRY)
        with (
            patch.object(guest_reclaim, "is_macos", return_value=False),
            patch.object(page_reporting, "is_macos", return_value=False),
        ):
            assert guest_reclaim.expected(vm)
            vm.kernel_args = "init_on_free=0"
            assert not guest_reclaim.expected(vm)
            vm.kernel_args = ""
            vm.page_reporting = False
            assert not guest_reclaim.expected(vm)
            vm.page_reporting = None
            vm.guest_reclaim = False
            assert not guest_reclaim.expected(vm)


class TestParser:
    def test_create(self, parser: argparse.ArgumentParser) -> None:
        get = lambda *a: parser.parse_args(["create", "co1-x", *a])  # noqa: E731
        assert get().guest_reclaim is None
        assert get("--guest-reclaim").guest_reclaim is True
        assert get("--no-guest-reclaim").guest_reclaim is False

    def test_cluster_create(self, parser: argparse.ArgumentParser) -> None:
        argv = ["cluster", "create", "co1", "mgs+mds:co1-mds:1"]
        assert parser.parse_args(argv).guest_reclaim is None
        a = parser.parse_args([*argv, "--no-guest-reclaim"])
        assert a.guest_reclaim is False

    def test_vm_set(self, parser: argparse.ArgumentParser) -> None:
        assert parser.parse_args(["vm", "set", "x"]).guest_reclaim is None
        a = parser.parse_args(["vm", "set", "x", "--guest-reclaim", "off"])
        assert a.guest_reclaim == "off"
        with pytest.raises(SystemExit):
            parser.parse_args(["vm", "set", "x", "--guest-reclaim", "some"])


class TestInfo:
    def test_round_trip(self, tmp_vmdir: Path) -> None:  # noqa: F811
        vm = _make_vm(tmp_vmdir)
        for value in (True, False, None):
            vm.guest_reclaim = value
            vm.save()
            assert VMInfo.load(vm.name).guest_reclaim is value

    def test_init_on_free_round_trip(self, tmp_vmdir: Path) -> None:  # noqa: F811
        vm = _make_vm(tmp_vmdir)
        for value in (True, False, None):
            vm.init_on_free = value
            vm.save()
            assert VMInfo.load(vm.name).init_on_free is value

    def test_old_info_follows_the_host(self, tmp_vmdir: Path) -> None:  # noqa: F811
        vm = _make_vm(tmp_vmdir)
        vm.guest_reclaim = False
        vm.save()
        text = vm.info_path.read_text()
        vm.info_path.write_text(
            "".join(
                ln for ln in text.splitlines(True) if "GUEST_RECLAIM" not in ln
            )
        )
        assert VMInfo.load(vm.name).guest_reclaim is None


class TestSiteDefault:
    def test_no_file(self, site: Path) -> None:
        assert guest_reclaim.site_default() is guest_reclaim.DEFAULT

    def test_off(self, site: Path) -> None:
        site.write_text("[memory]\nguest_reclaim = off\n")
        assert guest_reclaim.site_default() is False

    def test_bad_value_is_the_default(self, site: Path) -> None:
        site.write_text("[memory]\nguest_reclaim = sometimes\n")
        assert guest_reclaim.site_default() is guest_reclaim.DEFAULT


class TestKernelArgs:
    @pytest.fixture(autouse=True)
    def _linux(self, site: Path) -> Iterator[None]:
        with patch.object(guest_reclaim, "is_macos", return_value=False):
            with patch.object(page_reporting, "is_macos", return_value=False):
                yield

    def _args(self, vm: VMInfo) -> list[str]:
        out = guest_reclaim.kernel_args(vm)
        assert out == "" or out.startswith(" ")
        return out.split()

    def test_all_parts(self, tmp_vmdir: Path) -> None:  # noqa: F811
        vm = _make_vm(tmp_vmdir)
        _modinfo(vm, ORDER_ENTRY)
        assert self._args(vm) == " ".join(ALL).split()

    def test_kernel_without_modinfo_gets_them_all(
        self,
        tmp_vmdir: Path,  # noqa: F811
    ) -> None:
        vm = _make_vm(tmp_vmdir)
        vm.kver = "4.18.0-old"
        assert self._args(vm) == " ".join(ALL).split()

    def test_kernel_without_the_order(self, tmp_vmdir: Path) -> None:  # noqa: F811
        vm = _make_vm(tmp_vmdir)
        _modinfo(vm)
        assert self._args(vm) == [guest_reclaim.INIT_ON_FREE]

    def test_no_reporting_no_order(self, tmp_vmdir: Path) -> None:  # noqa: F811
        vm = _make_vm(tmp_vmdir)
        _modinfo(vm, ORDER_ENTRY)
        vm.page_reporting = False
        args = self._args(vm)
        assert guest_reclaim.REPORTING_ORDER not in args
        assert guest_reclaim.INIT_ON_FREE in args

    def test_no_ksm_no_zeroing(self, tmp_vmdir: Path) -> None:  # noqa: F811
        vm = _make_vm(tmp_vmdir)
        _modinfo(vm, ORDER_ENTRY)
        vm.no_ksm = True
        args = self._args(vm)
        assert guest_reclaim.INIT_ON_FREE not in args
        assert guest_reclaim.REPORTING_ORDER in args

    @pytest.mark.parametrize("reclaim", [None, False])
    @pytest.mark.parametrize("no_ksm", [False, True])
    @pytest.mark.parametrize("asked", [False, True])
    def test_init_on_free_as_asked(
        self,
        tmp_vmdir: Path,  # noqa: F811
        asked: bool,
        no_ksm: bool,
        reclaim: bool | None,
    ) -> None:
        """The option decides, whatever KSM and guest reclaim say, and
        leaves the reporting order to guest reclaim."""
        vm = _make_vm(tmp_vmdir)
        _modinfo(vm, ORDER_ENTRY)
        vm.init_on_free = asked
        vm.no_ksm = no_ksm
        vm.guest_reclaim = reclaim
        args = self._args(vm)
        assert (guest_reclaim.INIT_ON_FREE in args) is asked
        assert (guest_reclaim.REPORTING_ORDER in args) is (reclaim is None)

    @pytest.mark.parametrize(
        ("running", "ksmtuned", "zeroed"),
        [
            (False, False, False),
            (None, False, False),
            (False, True, True),
        ],
    )
    def test_zeroing_needs_ksm_on_the_host(
        self,
        tmp_vmdir: Path,  # noqa: F811
        running: bool | None,
        ksmtuned: bool,
        zeroed: bool,
    ) -> None:
        vm = _make_vm(tmp_vmdir)
        _modinfo(vm, ORDER_ENTRY)
        with (
            patch.object(host_ksm, "running", return_value=running),
            patch.object(host_ksm, "ksmtuned_installed", return_value=ksmtuned),
        ):
            args = self._args(vm)
        assert (guest_reclaim.INIT_ON_FREE in args) is zeroed
        assert guest_reclaim.REPORTING_ORDER in args

    def test_off(self, tmp_vmdir: Path, site: Path) -> None:  # noqa: F811
        vm = _make_vm(tmp_vmdir)
        vm.guest_reclaim = False
        assert self._args(vm) == []
        vm.guest_reclaim = None
        site.write_text("[memory]\nguest_reclaim = off\n")
        assert self._args(vm) == []
        vm.guest_reclaim = True
        assert self._args(vm) != []

    def test_named_on_macos_is_noted(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        vm = VMInfo(name="m", ip="", guest_reclaim=True)
        with (
            patch.object(guest_reclaim, "is_macos", return_value=True),
            patch.object(
                page_reporting, "macos_qemu_releases", return_value=False
            ),
        ):
            assert guest_reclaim.kernel_args(vm) == ""
            vm.guest_reclaim = None
            assert guest_reclaim.kernel_args(vm) == ""
        assert capsys.readouterr().err.count("own QEMU on macOS") == 1


def _append(vm: VMInfo) -> str:
    h = _LaunchHarness()
    _run_launch(vm, h)
    argv = h.qemu_argv or []
    return argv[argv.index("-append") + 1]


class TestLaunch:
    def test_on_comes_before_the_users_args(
        self,
        tmp_vmdir: Path,  # noqa: F811
    ) -> None:
        vm = _make_vm(tmp_vmdir)
        _modinfo(vm, ORDER_ENTRY)
        vm.guest_reclaim = True
        vm.kernel_args = "init_on_free=0"
        line = _append(vm)
        assert guest_reclaim.REPORTING_ORDER in line
        assert line.index(guest_reclaim.INIT_ON_FREE) < line.index(
            "init_on_free=0"
        )

    def test_off_adds_nothing(self, tmp_vmdir: Path) -> None:  # noqa: F811
        vm = _make_vm(tmp_vmdir)
        vm.guest_reclaim = False
        line = _append(vm)
        assert "init_on_free" not in line
        assert "page_reporting_order" not in line


class TestVmSet:
    def _set(
        self,
        tmp_vmdir: Path,  # noqa: F811
        value: str,
        was: bool | None,
    ) -> VMInfo:
        vm = _make_vm(tmp_vmdir)
        vm.guest_reclaim = was
        vm.save()
        ns = argparse.Namespace(
            name=vm.name, vcpus=None, mem=None, guest_reclaim=value
        )
        with patch.object(vm_commands, "is_running", return_value=False):
            vm_commands.cmd_set(ns)
        return VMInfo.load(vm.name)

    def test_off(
        self,
        tmp_vmdir: Path,  # noqa: F811
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        assert self._set(tmp_vmdir, "off", None).guest_reclaim is False
        assert "guest reclaim default -> off" in capsys.readouterr().out

    def test_default(self, tmp_vmdir: Path) -> None:  # noqa: F811
        assert self._set(tmp_vmdir, "default", False).guest_reclaim is None

    def test_init_on_free(
        self,
        tmp_vmdir: Path,  # noqa: F811
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        vm = _make_vm(tmp_vmdir)
        vm.save()
        ns = argparse.Namespace(
            name=vm.name, vcpus=None, mem=None, init_on_free="off"
        )
        with patch.object(vm_commands, "is_running", return_value=False):
            vm_commands.cmd_set(ns)
        assert VMInfo.load(vm.name).init_on_free is False
        assert "init_on_free default -> off" in capsys.readouterr().out

    def test_same_is_no_change(
        self,
        tmp_vmdir: Path,  # noqa: F811
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        assert self._set(tmp_vmdir, "on", True).guest_reclaim is True
        assert "no change" in capsys.readouterr().out


class TestCluster:
    def _argv(self, **kw: object) -> list[str]:
        node = vm_cluster.parse_node_spec("oss:k-oss:2")
        with patch.object(vm_cluster, "_run_prefixed") as run:
            run.return_value = MagicMock(returncode=0, stdout="", stderr="")
            vm_cluster._create_one_node(node, VMOptions(**kw))  # type: ignore[arg-type]
        return list(run.call_args.args[0])

    def test_reaches_each_node(self) -> None:
        assert "--guest-reclaim" in self._argv(guest_reclaim=True)
        assert "--no-guest-reclaim" in self._argv(guest_reclaim=False)

    def test_not_given_adds_nothing(self) -> None:
        argv = self._argv()
        assert "--guest-reclaim" not in argv
        assert "--no-guest-reclaim" not in argv

    @pytest.mark.parametrize(
        ("flags", "want"),
        [
            ([], True),
            (["--no-guest-reclaim"], False),
            (["--no-ksm"], False),
            (["--no-init-on-free"], False),
        ],
    )
    def test_memory_check_knows_it(
        self, parser: argparse.ArgumentParser, flags: list[str], want: bool
    ) -> None:
        """The cluster-wide memory check counts the nodes with reclaim
        by its priors."""
        from ltvm_pkg.cli import cluster as cli_cluster

        args = parser.parse_args(
            ["cluster", "create", "k", "mgs+mds:k-mds:1", *flags]
        )
        with (
            patch.object(cli_cluster, "_cluster_privileges", return_value=None),
            patch.object(guest_reclaim, "is_macos", return_value=False),
            patch.object(page_reporting, "is_macos", return_value=False),
            patch.object(vm_cluster, "_require_cluster_disk"),
            patch.object(
                vm_cluster, "room_for", side_effect=SystemExit(0)
            ) as check,
        ):
            args.func(args)
            [vm] = check.call_args.args[0]
            assert guest_reclaim.expected(vm) is want


@pytest.mark.parametrize(
    "flag,want",
    [
        ("--guest-reclaim", True),
        ("--no-guest-reclaim", False),
        (None, None),
    ],
)
def test_cluster_cli_passes_it_on(
    parser: argparse.ArgumentParser, flag: str | None, want: bool | None
) -> None:
    """The cli wrapper rebuilds the namespace vm_cluster gets."""
    import ltvm_pkg.vm_cluster as vc

    argv = ["cluster", "create", "co1", "mgs+mds:co1-mds:1", "--dry-run"]
    if flag:
        argv.append(flag)
    args = parser.parse_args(argv)
    seen: list[argparse.Namespace] = []
    with patch.object(vc, "cmd_cluster_create", side_effect=seen.append):
        args.func(args)
    assert seen and seen[0].guest_reclaim is want
