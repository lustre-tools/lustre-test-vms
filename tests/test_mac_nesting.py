"""--nesting: Arm EL2 for a guest on a Mac, off unless asked for."""

import argparse
import importlib.machinery
import importlib.util
from pathlib import Path

import pytest

from ltvm_pkg import vm_fork
from ltvm_pkg.vm_state import VMInfo
from tests.test_qemu_run import _make_vm, tmp_vmdir  # noqa: F401


@pytest.fixture(scope="module")
def parser() -> argparse.ArgumentParser:
    path = str(Path(__file__).resolve().parent.parent / "ltvm")
    loader = importlib.machinery.SourceFileLoader("ltvm_cli_nesting", path)
    spec = importlib.util.spec_from_loader(loader.name, loader)
    assert spec is not None
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    p: argparse.ArgumentParser = module.build_parser()
    return p


def test_vm_set_option(parser: argparse.ArgumentParser) -> None:
    assert parser.parse_args(["vm", "set", "x"]).nesting is None
    a = parser.parse_args(["vm", "set", "x", "--nesting", "on"])
    assert a.nesting == "on"


@pytest.mark.parametrize(("ask", "want"), [("on", True), ("off", False)])
def test_vm_set_saves_it(
    tmp_vmdir: Path,  # noqa: F811
    parser: argparse.ArgumentParser,
    capsys: pytest.CaptureFixture[str],
    ask: str,
    want: bool,
) -> None:
    from ltvm_pkg import vm_commands

    vm = _make_vm(tmp_vmdir)
    vm.nesting = not want
    vm.save()
    vm_commands.cmd_set(
        parser.parse_args(["vm", "set", vm.name, "--nesting", ask])
    )
    assert VMInfo.load(vm.name).nesting is want
    assert f"-> {ask}" in capsys.readouterr().out


def test_a_vm_made_before_the_option_has_none(tmp_vmdir: Path) -> None:  # noqa: F811
    vm = _make_vm(tmp_vmdir)
    vm.nesting = True
    vm.save()
    info = next(tmp_vmdir.rglob(f"{vm.name}.info"))
    kept = [
        line
        for line in info.read_text().splitlines()
        if not line.startswith("NESTING=")
    ]
    info.write_text("\n".join(kept) + "\n")
    assert VMInfo.load(vm.name).nesting is False


def test_a_template_is_keyed_on_the_gic(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The two GICs save different state."""
    monkeypatch.setattr(vm_fork, "code_id", lambda checkout: "same")
    monkeypatch.setattr(vm_fork, "_cpu_id", dict)
    site = tmp_path / "ltvm.conf"
    monkeypatch.setenv("LTVM_SITE_CONFIG", str(site))
    saved = vm_fork.host_inputs()
    assert not vm_fork.host_changed(saved)
    site.write_text("[host]\ngic = qemu\n")
    assert vm_fork.host_changed(saved)
