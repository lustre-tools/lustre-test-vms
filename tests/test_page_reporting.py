"""Free page reporting: a balloon that returns freed guest memory."""

from __future__ import annotations

import argparse
import importlib.machinery
import importlib.util
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from ltvm_pkg import page_reporting, vm_cluster, vm_commands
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
        "ltvm_cli_page_reporting",
        str(Path(__file__).resolve().parent.parent / "ltvm"),
    )
    spec = importlib.util.spec_from_loader("ltvm_cli_page_reporting", loader)
    assert spec is not None
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod.build_parser()


@pytest.fixture
def site(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    conf = tmp_path / "ltvm.conf"
    monkeypatch.setenv("LTVM_SITE_CONFIG", str(conf))
    return conf


class TestParser:
    def test_create(self, parser: argparse.ArgumentParser) -> None:
        get = lambda *a: parser.parse_args(["create", "co1-x", *a])  # noqa: E731
        assert get().page_reporting is None
        assert get("--page-reporting").page_reporting is True
        assert get("--no-page-reporting").page_reporting is False

    def test_cluster_create(self, parser: argparse.ArgumentParser) -> None:
        argv = ["cluster", "create", "co1", "mgs+mds:co1-mds:1"]
        assert parser.parse_args(argv).page_reporting is None
        a = parser.parse_args([*argv, "--no-page-reporting"])
        assert a.page_reporting is False

    def test_vm_set(self, parser: argparse.ArgumentParser) -> None:
        assert parser.parse_args(["vm", "set", "x"]).page_reporting is None
        a = parser.parse_args(["vm", "set", "x", "--page-reporting", "off"])
        assert a.page_reporting == "off"
        with pytest.raises(SystemExit):
            parser.parse_args(["vm", "set", "x", "--page-reporting", "maybe"])


class TestInfo:
    def test_round_trip(self, tmp_vmdir: Path) -> None:  # noqa: F811
        vm = _make_vm(tmp_vmdir)
        for value in (True, False, None):
            vm.page_reporting = value
            vm.save()
            assert VMInfo.load(vm.name).page_reporting is value

    def test_old_info_follows_the_host(self, tmp_vmdir: Path) -> None:  # noqa: F811
        vm = _make_vm(tmp_vmdir)
        vm.page_reporting = False
        vm.save()
        text = vm.info_path.read_text()
        vm.info_path.write_text(
            "".join(
                ln for ln in text.splitlines(True) if "PAGE_REPORTING" not in ln
            )
        )
        assert VMInfo.load(vm.name).page_reporting is None


class TestSiteDefault:
    def test_no_file(self, site: Path) -> None:
        assert page_reporting.site_default() is page_reporting.DEFAULT

    def test_off(self, site: Path) -> None:
        site.write_text("[memory]\npage_reporting = off\n")
        assert page_reporting.site_default() is False

    def test_bad_value_is_the_default(self, site: Path) -> None:
        site.write_text("[memory]\npage_reporting = sometimes\n")
        assert page_reporting.site_default() is page_reporting.DEFAULT


@pytest.fixture(autouse=True)
def _linux_host() -> object:
    """The balloon is Linux-only; the launch tests mean a Linux host."""
    with patch.object(page_reporting, "is_macos", return_value=False):
        yield


def _argv(vm: VMInfo) -> list[str]:
    h = _LaunchHarness()
    _run_launch(vm, h)
    return h.qemu_argv or []


class TestLaunch:
    def test_on_adds_the_balloon(self, tmp_vmdir: Path) -> None:  # noqa: F811
        vm = _make_vm(tmp_vmdir)
        vm.page_reporting = True
        argv = _argv(vm)
        i = argv.index(page_reporting.DEVICE)
        assert argv[i - 1] == "-device"
        assert "free-page-reporting=on" in page_reporting.DEVICE
        assert "deflate-on-oom=on" in page_reporting.DEVICE

    def test_off_adds_nothing(self, tmp_vmdir: Path) -> None:  # noqa: F811
        vm = _make_vm(tmp_vmdir)
        vm.page_reporting = False
        assert not any("virtio-balloon" in a for a in _argv(vm))

    def test_default_follows_the_host(
        self,
        tmp_vmdir: Path,  # noqa: F811
        site: Path,
    ) -> None:
        vm = _make_vm(tmp_vmdir)
        site.write_text("[memory]\npage_reporting = off\n")
        assert not any("virtio-balloon" in a for a in _argv(vm))
        site.write_text("[memory]\npage_reporting = on\n")
        assert page_reporting.DEVICE in _argv(vm)

    def test_named_on_macos_is_noted(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        vm = VMInfo(name="m", ip="", page_reporting=True)
        with (
            patch.object(page_reporting, "is_macos", return_value=True),
            patch.object(
                page_reporting, "macos_qemu_releases", return_value=False
            ),
        ):
            assert page_reporting.qemu_args(vm) == []
            vm.page_reporting = None
            assert page_reporting.qemu_args(vm) == []
        assert capsys.readouterr().err.count("own QEMU on macOS") == 1

    def test_macos_needs_the_patched_qemu(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        for name, content, has in (
            ("ltvm", b"x" * 9000 + page_reporting._RELEASES + b"\0", True),
            ("homebrew", b"x" * 9000, False),
            ("empty", b"", False),
        ):
            (tmp_path / name).write_bytes(content)
            assert page_reporting._has_release(str(tmp_path / name)) is has
        assert not page_reporting._has_release("/no/such/qemu")
        vm = VMInfo(name="m", ip="", arch="aarch64")
        monkeypatch.setattr(page_reporting, "is_macos", lambda: True)
        assert page_reporting.qemu_args(vm) == []
        monkeypatch.setattr(
            page_reporting, "macos_qemu_releases", lambda _arch: True
        )
        assert page_reporting.DEVICE in page_reporting.qemu_args(vm)

    def test_marker_is_in_the_patch(self) -> None:
        """The text looked for is the one the patched QEMU carries."""
        patch_file = (
            Path(__file__).parents[1]
            / "shmrdma/macos/qemu-hvf-release-ram.patch"
        )
        assert page_reporting._RELEASES in patch_file.read_bytes()


class TestVmSet:
    def _set(
        self,
        tmp_vmdir: Path,  # noqa: F811
        value: str,
        was: bool | None,
    ) -> VMInfo:
        vm = _make_vm(tmp_vmdir)
        vm.page_reporting = was
        vm.save()
        ns = argparse.Namespace(
            name=vm.name, vcpus=None, mem=None, page_reporting=value
        )
        with patch.object(vm_commands, "is_running", return_value=False):
            vm_commands.cmd_set(ns)
        return VMInfo.load(vm.name)

    def test_off(
        self,
        tmp_vmdir: Path,  # noqa: F811
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        assert self._set(tmp_vmdir, "off", None).page_reporting is False
        assert "page reporting default -> off" in capsys.readouterr().out

    def test_default(self, tmp_vmdir: Path) -> None:  # noqa: F811
        assert self._set(tmp_vmdir, "default", False).page_reporting is None

    def test_same_is_no_change(
        self,
        tmp_vmdir: Path,  # noqa: F811
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        assert self._set(tmp_vmdir, "on", True).page_reporting is True
        assert "no change" in capsys.readouterr().out


class TestCluster:
    def _argv(self, **kw: object) -> list[str]:
        node = vm_cluster.parse_node_spec("oss:k-oss:2")
        with patch.object(vm_cluster, "_run_prefixed") as run:
            run.return_value = MagicMock(returncode=0, stdout="", stderr="")
            vm_cluster._create_one_node(node, VMOptions(**kw))  # type: ignore[arg-type]
        return list(run.call_args.args[0])

    def test_reaches_each_node(self) -> None:
        assert "--page-reporting" in self._argv(page_reporting=True)
        assert "--no-page-reporting" in self._argv(page_reporting=False)

    def test_not_given_adds_nothing(self) -> None:
        argv = self._argv()
        assert "--page-reporting" not in argv
        assert "--no-page-reporting" not in argv


@pytest.mark.parametrize(
    "flag,want",
    [
        ("--page-reporting", True),
        ("--no-page-reporting", False),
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
    assert seen and seen[0].page_reporting is want
