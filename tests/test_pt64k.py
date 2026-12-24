"""The guest module for 64K-page guests on a Mac (ltvm_pkg/pt64k.py)."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from ltvm_pkg import pt64k
from ltvm_pkg.vm_state import VMInfo
from tests.test_qemu_run import _arm64_image


def _vm(kernel: Path | str = "") -> VMInfo:
    return VMInfo(
        name="co1", ip="", arch="aarch64", kernel=str(kernel), kver="5.14.0"
    )


@pytest.mark.parametrize(
    ("size", "accel", "wanted"),
    [("64k", "hvf", True), ("64k", "tcg", False), ("4k", "hvf", False)],
)
def test_only_64k_guests_on_a_mac(
    tmp_path: Path, size: str, accel: str, wanted: bool
) -> None:
    kernel = tmp_path / "vmlinuz"
    kernel.write_bytes(_arm64_image(size, False))
    with (
        patch.object(pt64k, "accel_for", return_value=accel),
        patch.object(
            pt64k.guest_kmod, "build", side_effect=RuntimeError("no")
        ) as build,
    ):
        assert pt64k.wanted("aarch64", str(kernel)) is wanted
        pt64k.install(_vm(kernel))
    assert build.called is wanted


@pytest.mark.parametrize("before", [None, b"old", b"new module"])
def test_the_script_installs_and_loads_it(
    tmp_path: Path, before: bytes | None
) -> None:
    """Run it in a shell, on a tree of its own.  depmod runs only when the
    file is another one, and the module is loaded every time."""
    extra = tmp_path / "lib/modules/5.14.0/extra"
    ko = extra / "ltvm_pt64k.ko"
    if before is not None:
        extra.mkdir(parents=True)
        ko.write_bytes(before)
    conf = tmp_path / "pt64k.conf"
    log = tmp_path / "log"
    bindir = tmp_path / "bin"
    bindir.mkdir()
    for name in ("depmod", "modprobe"):
        tool = bindir / name
        tool.write_text(f'#!/bin/sh\necho "{name} $@" >> {log}\n')
        tool.chmod(0o755)
    script = (
        pt64k._script("5.14.0", b"new module")
        .replace("/lib/modules", f"{tmp_path}/lib/modules")
        .replace(pt64k.CONF, str(conf))
    )
    env = {**os.environ, "PATH": f"{bindir}:{os.environ['PATH']}"}
    subprocess.run(["sh", "-c", script], env=env, check=True)
    assert ko.read_bytes() == b"new module"
    assert [p.name for p in extra.iterdir()] == [ko.name]
    assert conf.read_text() == "ltvm_pt64k\n"
    same = before == b"new module"
    assert log.read_text().splitlines() == (
        ([] if same else ["depmod 5.14.0"]) + ["modprobe ltvm_pt64k"]
    )


@pytest.mark.parametrize(
    ("stderr", "says"),
    [
        ("modprobe: could not insert: No such device", "run ./ltvm install"),
        ("disk full", "disk full"),
    ],
)
def test_a_failure_is_a_warning(
    tmp_path: Path, capsys: Any, stderr: str, says: str
) -> None:
    ko = tmp_path / "ltvm_pt64k.ko"
    ko.write_bytes(b"module")
    result = subprocess.CompletedProcess([], 1, "", stderr)
    with (
        patch.object(pt64k, "wanted", return_value=True),
        patch.object(pt64k.guest_kmod, "build", return_value=ko),
        patch.object(pt64k, "run_ssh", return_value=result),
    ):
        pt64k.install(_vm())
    err = capsys.readouterr().err
    assert "'co1' runs without" in err
    assert says in err
