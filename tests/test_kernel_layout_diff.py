"""scripts/kernel_layout_diff.py, which compares two builds of a kernel."""

from __future__ import annotations

import importlib.util
from pathlib import Path
from types import ModuleType

import pytest

SCRIPT = Path(__file__).parent.parent / "scripts" / "kernel_layout_diff.py"

NET_DEVICE = """\
struct net_device {
	char                       name[16];             /*     0    16 */
	struct tipc_bearer *       tipc_ptr;             /*    16     8 */

	/* size: 24, cachelines: 1, members: 2 */
};
struct list_head {
	struct list_head *         next;                 /*     0     8 */
};
"""


@pytest.fixture(scope="module")
def diff() -> ModuleType:
    spec = importlib.util.spec_from_file_location("kernel_layout_diff", SCRIPT)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _kernel(root: Path, name: str, symvers: str, types: str) -> Path:
    kernel = root / name
    (kernel / "build-tree").mkdir(parents=True)
    (kernel / "build-tree" / "Module.symvers").write_text(symvers)
    (kernel / "vmlinux").write_text(types)
    return kernel


def _run(diff: ModuleType, tmp_path: Path, old: Path, new: Path) -> int:
    """With a pahole that prints the "vmlinux" it is given."""
    pahole = tmp_path / "pahole"
    pahole.write_text('#!/bin/sh\n[ "$1 $2" = "-F btf" ] && cat "$3"\n')
    pahole.chmod(0o755)
    code: int = diff.main([str(old), str(new), "--pahole", str(pahole)])
    return code


def test_the_same_core(
    diff: ModuleType, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Modules' own symbols, offsets and lost exports do not count."""
    old = _kernel(
        tmp_path,
        "old",
        "0x1\tdev_open\tvmlinux\tEXPORT_SYMBOL\t\n"
        "0x2\tbtree_init\tvmlinux\tEXPORT_SYMBOL\t\n"
        "0x3\tnfs_x\tfs/nfs/nfs\tEXPORT_SYMBOL\t\n",
        NET_DEVICE,
    )
    new = _kernel(
        tmp_path,
        "new",
        "0x1\tdev_open\tvmlinux\tEXPORT_SYMBOL\t\n"
        "0x9\tnfs_x\tfs/nfs/nfs\tEXPORT_SYMBOL\t\n",
        NET_DEVICE,
    )
    assert _run(diff, tmp_path, old, new) == 0
    assert "1 no longer exported: btree_init" in capsys.readouterr().out


def test_names_the_member_a_dropped_module_took(
    diff: ModuleType, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    line = "\tdev_open\tvmlinux\tEXPORT_SYMBOL\t\n"
    old = _kernel(tmp_path, "old", "0x1" + line, NET_DEVICE)
    without = "".join(
        ln for ln in NET_DEVICE.splitlines(True) if "tipc" not in ln
    )
    new = _kernel(tmp_path, "new", "0x2" + line, without)
    assert _run(diff, tmp_path, old, new) == 1
    out = capsys.readouterr().out.splitlines()
    assert "  dev_open" in out
    assert out[-2].strip() == "net_device"
    assert out[-1].split() == "- struct tipc_bearer * tipc_ptr;".split()


def test_says_when_pahole_fails(
    diff: ModuleType, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    kernel = _kernel(tmp_path, "k", "", "")
    assert _run(diff, tmp_path, kernel, kernel) == 2
    assert "pahole failed" in capsys.readouterr().err
