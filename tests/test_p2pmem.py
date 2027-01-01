"""--p2pmem: spec parsing, checks, QEMU arguments and image metadata."""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import patch

import pytest

from ltvm_pkg import p2pmem, shmrdma
from ltvm_pkg.nic_spec import NicSpec
from ltvm_pkg.vm_state import VMInfo
from tests.test_qemu_run import (  # noqa: F401
    _force_linux_host,
    _LaunchHarness,
    _make_vm,
    _run_launch,
    tmp_vmdir,
)

# tmp_path too: a short one, as own_daemon binds unix sockets under it
from tests.test_shmrdma import own_daemon, tmp_path  # noqa: F401


class TestParse:
    @pytest.mark.parametrize(
        ("raw", "mb", "near", "canon"),
        [
            ("64M", 64, "auto", "64M"),
            ("64", 64, "auto", "64M"),
            ("1G", 1024, "auto", "1G"),
            ("2m", 2, "auto", "2M"),
            ("256M:near=none", 256, "none", "256M:near=none"),
            ("256M:near=eth2", 256, "eth2", "256M:near=eth2"),
            ("256M:near=auto", 256, "auto", "256M"),
        ],
    )
    def test_good(self, raw: str, mb: int, near: str, canon: str) -> None:
        p = p2pmem.parse(raw)
        assert (p.size_mb, p.near) == (mb, near)
        assert str(p) == canon
        assert p2pmem.parse(str(p)) == p

    @pytest.mark.parametrize(
        "raw",
        [
            "",
            "1M",
            "96M",
            "128K",
            "x",
            "64M:near=wlan0",
            "64M:far=eth0",
            "64M:near",
            "128G",
            # a BAR is no disk, which is rounded down to a whole MiB
            "2.9M",
            "65537K",
            "65536.5M",
        ],
    )
    def test_bad(self, raw: str) -> None:
        with pytest.raises(p2pmem.P2PMemError):
            p2pmem.parse(raw)


class TestProblem:
    def test_near_needs_an_rdma_nic(self) -> None:
        nics = [NicSpec.parse("tcp"), NicSpec.parse("shmrdma")]
        assert p2pmem.problem("64M:near=eth2", "", nics) is None
        assert "eth1" in (p2pmem.problem("64M:near=eth1", "", nics) or "")
        assert p2pmem.problem("64M:near=eth0", "auto", []) is None
        assert p2pmem.problem("64M:near=eth0", "", []) is not None

    def test_auto_and_none_need_nothing(self) -> None:
        assert p2pmem.problem("64M", "", []) is None
        assert p2pmem.problem("64M:near=none", "", []) is None

    def test_bad_spec(self) -> None:
        assert p2pmem.problem("3M", "", []) is not None


class TestQemuPlan:
    def _vm(
        self, spec: str, shm: str = "auto", nics: tuple[NicSpec, ...] = ()
    ) -> VMInfo:
        return VMInfo(
            name="co1-a",
            ip="192.168.100.50",
            p2pmem=spec,
            shmrdma=shm,
            nics=list(nics),
        )

    def test_none_without_p2pmem(self) -> None:
        assert p2pmem.qemu_plan(self._vm(""), "memory-backend-memfd") is None

    def test_root_bus(self) -> None:
        plan = p2pmem.qemu_plan(
            self._vm("64M:near=none"), "memory-backend-memfd"
        )
        assert plan is not None and plan.near is None
        joined = " ".join(plan.args)
        assert "memory-backend-memfd,id=p2pmem0,size=64M,share=on" in joined
        assert "ivshmem-plain,id=p2pmemdev0,memdev=p2pmem0" in joined
        assert "x3130" not in joined and "bus=" not in joined

    def test_auto_is_eth0s_device(self) -> None:
        plan = p2pmem.qemu_plan(self._vm("64M"), "memory-backend-memfd")
        assert plan is not None
        assert plan.near == "eth0" and plan.rdma_bus == "p2pdn1"
        joined = " ".join(plan.args)
        assert "x3130-upstream,id=p2psw0,bus=p2prp0" in joined
        assert "ivshmem-plain,id=p2pmemdev0,memdev=p2pmem0,bus=p2pdn0" in (
            joined
        )

    def test_auto_without_eth0_device(self) -> None:
        nics = (NicSpec.parse("tcp"), NicSpec.parse("shmrdma"))
        plan = p2pmem.qemu_plan(self._vm("64M", "", nics), "x")
        assert plan is not None and plan.near == "eth2"

    def test_auto_without_any_rdma_device(self) -> None:
        plan = p2pmem.qemu_plan(self._vm("64M", ""), "x")
        assert plan is not None and plan.near is None


class _QemuOnly(_LaunchHarness):
    """Keep the QEMU call, not a later chown of its QMP socket."""

    def subprocess_run(self, qemu_args, **kwargs):  # type: ignore[no-untyped-def]
        if "-machine" in qemu_args:
            return super().subprocess_run(qemu_args, **kwargs)
        return super().run(qemu_args)


def test_launch_puts_device_under_the_switch(
    tmp_vmdir: Path,  # noqa: F811
    own_daemon: object,  # noqa: F811
) -> None:
    vm = _make_vm(tmp_vmdir)
    vm.shmrdma = "auto"
    vm.p2pmem = "64M"
    vm.save()
    h = _QemuOnly()
    with (
        patch("ltvm_pkg.shmrdma.vm_has_kmod", return_value=True),
        patch("ltvm_pkg.shmrdma_req.refusal", return_value=None),
    ):
        _run_launch(vm, h)
    argv = h.qemu_argv or []
    devs = [argv[i + 1] for i, a in enumerate(argv) if a == "-device"]
    port = next(i for i, d in enumerate(devs) if d.startswith("xio3130"))
    rdma = next(i for i, d in enumerate(devs) if "tag=shmrdma" in d)
    # the switch exists before the device QEMU is told to put on it
    assert port < rdma
    assert devs[rdma].endswith(",bus=p2pdn1")
    assert any(d.startswith("ivshmem-plain") for d in devs)
    assert "nokaslr" in argv[argv.index("-append") + 1].split()
    assert VMInfo.load(vm.name).p2pmem == "64M"


def test_image_has_p2pmem(tmp_path: Path) -> None:  # noqa: F811
    img = tmp_path / "base-1.ext4"
    img.write_bytes(b"")
    (tmp_path / "current.ext4").symlink_to(img.name)

    def meta(d: dict[str, bool]) -> None:
        (tmp_path / "meta.json").write_text(json.dumps(d))

    meta({"p2pmem_kmod": True})
    assert shmrdma.image_has_p2pmem(img) is True
    assert shmrdma.image_has_p2pmem(tmp_path / "current.ext4") is True
    meta({"shmrdma_kmod": True})
    assert shmrdma.image_has_p2pmem(img) is False
    other = tmp_path / "base-0.ext4"
    other.write_bytes(b"")
    assert shmrdma.image_has_p2pmem(other) is None
