"""The complete Windows QEMU command line and QMP endpoint of a WHPX VM.

Run with LTVM_WRITE_GOLDEN=1 to rewrite tests/fixtures/whpx/launch.json
after an intended change to the command line.
"""

from __future__ import annotations

import json
import os
from collections.abc import Iterator
from contextlib import nullcontext
from pathlib import Path
from typing import Any

import pytest

from ltvm_pkg import (
    bridge_addresses,
    host_dump,
    image_store,
    kernel_store,
    launch_hold,
    qemu_run,
    vm_commands,
    vm_launch,
    whpx,
    whpx_placement,
    whpx_qmp,
)
from ltvm_pkg.nic_spec import NicSpec
from ltvm_pkg.vm_state import VMInfo
from tests.conftest import _returns

GOLDEN = Path(__file__).parent / "fixtures" / "whpx" / "launch.json"
CREDENTIALS = ".co1-single.qmp-golden"

PLAIN: dict[str, Any] = {
    "mdt_disks": 1,
    "ost_disks": 2,
    "nics": [NicSpec(type="tcp"), NicSpec(type="softroce")],
    "nic_ips": ["10.0.0.5", "10.0.1.5"],
}
CASES: dict[str, dict[str, Any]] = {
    "x86_64": PLAIN,
    "x86_64-kdump": {"kdump": True, "disable_nesting": True},
    "x86_64-numa-shared": {
        "shmrdma": "auto",
        "vcpus": 4,
        "numa_nodes": 2,
        "numa_dist": "10,20;20,10",
        "host_node": 0,
        "p2pmem": "64M:near=eth0",
        "nics": [
            NicSpec.parse("shmnet:socket=//./pipe/other"),
            NicSpec.parse("shmrdma"),
        ],
        "nic_ips": ["10.0.0.5", "10.0.1.5"],
    },
    "x86_64-ram-dir": {**PLAIN, "p2pmem": "64M"},
    "x86_64-pinned": PLAIN,
    "x86_64-incoming": PLAIN,
    "x86_64-pinned-incoming": PLAIN,
    "x86_64-options": {
        "mdt_disks": 1,
        "disk_prealloc": "full",
        "disk_cache": "none",
        "nvme_sizes": [1 << 30],
        "eth0_speed": 0,
        "page_reporting": False,
        "kernel_args": "slub_debug=FZPU",
    },
    "aarch64": {**PLAIN, "arch": "aarch64"},
    "aarch64-incoming": {**PLAIN, "arch": "aarch64"},
}
# The cases above are VMs made before ltvm recorded a machine type. Their
# command line must never change: their memory snapshots depend on it.
Q35 = {"machine": "pc-q35-11.2"}
CASES |= {
    "recorded-x86_64": {**PLAIN, **Q35},
    "recorded-x86_64-ram-dir": {**CASES["x86_64-ram-dir"], **Q35},
    "recorded-x86_64-incoming": {**PLAIN, **Q35},
    "recorded-x86_64-options": {**CASES["x86_64-options"], **Q35},
    "recorded-aarch64": {**CASES["aarch64"], "machine": "virt-11.2"},
}


@pytest.fixture
def host(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> list[list[str]]:
    """A WSL2 host whose launches are recorded instead of started."""
    sockets = tmp_path / "sockets"
    sockets.mkdir()
    monkeypatch.setattr("ltvm_pkg.vm_state.VM_DIR", tmp_path)
    monkeypatch.setattr("ltvm_pkg.vm_state.SOCKETS", sockets)
    monkeypatch.setattr(qemu_run, "GATEWAY", "192.168.100.1")
    monkeypatch.setenv("LTVM_WHPX_STORE", "/mnt/c/s")
    monkeypatch.setenv("LTVM_WHPX_QEMU", "/mnt/c/qemu")
    for module in ("guest_reclaim", "page_reporting", "vm_launch"):
        monkeypatch.setattr(f"ltvm_pkg.{module}.is_macos", _returns(False))
    monkeypatch.setattr(image_store, "check_backing", _returns())
    monkeypatch.setattr(kernel_store, "check_kernel", _returns())
    monkeypatch.setattr(launch_hold, "_launch_lock", nullcontext)
    for name in (
        "host_problem",
        "ensure_qemu",
        "vm_problem",
        "prepare_memory_check",
        "memory_shortfall",
        "pin_vm",
    ):
        monkeypatch.setattr(whpx, name, _returns())
    monkeypatch.setattr(
        qemu_run,
        "machine_types",
        lambda qemu: {
            "virt-11.2" if "aarch64" in qemu else "pc-q35-11.2": True
        },
    )
    monkeypatch.setattr(whpx, "network_launch", nullcontext)
    monkeypatch.setattr(whpx, "ensure_network", _returns("C:/s/guest/sock"))
    monkeypatch.setattr(
        whpx, "cached_kernel", _returns(Path("/mnt/c/s/kernels/vmlinuz-1"))
    )
    monkeypatch.setattr(
        whpx,
        "ensure_shmrdmad",
        lambda sock: ("//./pipe/ltvm" if not sock else sock, 77),
    )
    monkeypatch.setattr(whpx_placement, "plan_for", _returns())
    monkeypatch.setattr(whpx_placement, "apply", _returns(True))
    monkeypatch.setattr(
        whpx_qmp, "create_credentials", _returns(sockets / CREDENTIALS)
    )
    monkeypatch.setattr(
        whpx_qmp, "object_arg", _returns("tls-creds-x509,id=ltvm-qmp")
    )
    monkeypatch.setattr(host_dump, "start_watcher", _returns())
    monkeypatch.setattr(vm_commands, "qmp_execute", _returns())
    monkeypatch.setattr(Path, "exists", _returns(True))
    launches: list[list[str]] = []

    def start(
        _vm: VMInfo, argv: list[str], _log: Any, **_kw: Any
    ) -> tuple[int, int]:
        launches.append(list(argv))
        return 4242, 27608

    monkeypatch.setattr(whpx, "start", start)
    return launches


@pytest.fixture(scope="module")
def golden() -> Iterator[dict[str, Any]]:
    if not os.environ.get("LTVM_WRITE_GOLDEN"):
        yield json.loads(GOLDEN.read_text())
        return
    fresh: dict[str, Any] = {}
    yield fresh
    GOLDEN.write_text(json.dumps(fresh, indent=1, sort_keys=True) + "\n")


@pytest.mark.parametrize("case", CASES)
def test_launch(
    host: list[list[str]],
    golden: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
    case: str,
) -> None:
    if "ram-dir" in case:
        monkeypatch.setattr(whpx, "file_ram_dir", _returns(Path("/mnt/c/r,f")))
    if "pinned" in case:
        monkeypatch.setattr(whpx_placement, "plan_for", _returns(object()))
    fields: dict[str, Any] = {
        "name": "co1-single",
        "ip": "192.168.100.50",
        "mac": "AA:FC:00:01:02:03",
        "arch": "x86_64",
        "backend": "whpx",
        "kdump": False,
        "vcpus": 2,
        "mem": 2048,
        "kernel": "/k/vmlinuz",
        **CASES[case],
    }
    vm = VMInfo(**fields)
    vm_launch.launch_qemu(vm, incoming=case.endswith("-incoming"))
    (argv,) = host
    got = {
        "argv": argv,
        "qmp": whpx.monitor_address(vm).port,
        "watch": whpx.monitor_address(vm, watch=True).port,
        "credentials": Path(whpx.monitor_address(vm).credentials or "").name,
    }
    if os.environ.get("LTVM_WRITE_GOLDEN"):
        golden[case] = got
    assert got == golden[case]


@pytest.mark.parametrize("case", [c for c in CASES if "recorded" in c])
def test_what_a_recorded_machine_type_changes(
    golden: dict[str, Any], case: str
) -> None:
    old = golden[case.removeprefix("recorded-")]["argv"]
    new = golden[case]["argv"]
    want = []
    for flag, arg in zip(["", *old], old):
        if flag == "-machine":
            model, comma, options = arg.partition(",")
            typed = {"q35": "pc-q35-11.2,hpet=off", "virt": "virt-11.2"}
            arg = typed[model] + comma + options
        elif arg.startswith("virtio-net-pci,"):
            arg = arg.replace("host_mtu=65521", "host_mtu=65521,romfile=")
        want.append(arg)
    assert new == want != old


def test_a_cold_start_leaves_a_machine_type_windows_qemu_lacks(
    host: list[list[str]], monkeypatch: pytest.MonkeyPatch
) -> None:
    asked = []

    def newest(arch: str, qemu: str) -> str:
        asked.append((arch, qemu))
        return "pc-q35-11.2"

    monkeypatch.setattr(qemu_run, "newest_machine", newest)
    monkeypatch.setattr(VMInfo, "_update_fields", _returns())
    vm = VMInfo(
        name="co1-single",
        ip="192.168.100.50",
        arch="x86_64",
        kernel="/k",
        backend="whpx",
        machine="pc-q35-12.0",
    )
    vm_launch.launch_qemu(vm, incoming=True)
    assert "pc-q35-12.0,hpet=off" in host[0]
    vm_launch.launch_qemu(vm)
    assert "pc-q35-11.2,hpet=off" in host[1]
    assert asked == [("x86_64", "/mnt/c/qemu/qemu-system-x86_64.exe")]


def test_an_address_in_use_stops_the_launch(
    host: list[list[str]],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    def taken(vm: VMInfo) -> None:
        raise bridge_addresses.AddressError(f"IP {vm.ip} already used")

    monkeypatch.setattr(bridge_addresses, "verify_start", taken)
    vm = VMInfo(name="co1-a", ip="192.168.100.50", kernel="/k", backend="whpx")
    with pytest.raises(SystemExit):
        vm_launch.launch_qemu(vm)
    assert "192.168.100.50 already used" in capsys.readouterr().err
    assert host == []


def test_endpoint_of_a_saved_record(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The keys in a record that a running guest has on disk."""
    monkeypatch.setattr("ltvm_pkg.vm_state.SOCKETS", tmp_path)
    (tmp_path / "co1-single.info").write_text(
        "NAME=co1-single\n"
        "IP=192.168.100.50\n"
        "MAC=AA:FC:00:01:02:03\n"
        "PID=4242\n"
        "BACKEND=whpx\n"
        "BACKEND_STORE=/mnt/d/old\n"
        "BACKEND_QMP_PORT=45001\n"
        "BACKEND_PID=27608\n"
        f"BACKEND_QMP_TLS={CREDENTIALS}\n"
        "WHPX_SHM_CLIENT=/mnt/c/q/shmrdmad.exe\n"
        "WHPX_SHM_PIPE=//./pipe/ltvm\n"
    )
    address = whpx_qmp.Address(45001, tmp_path / CREDENTIALS)
    assert whpx.qmp_address(tmp_path / "co1-single.qmp") == address
    vm = VMInfo.load("co1-single")
    assert whpx.monitor_address(vm) == address
    assert whpx.monitor_address(vm, watch=True).port == 45301
    assert vm.overlay_path == Path("/mnt/d/old/overlays/co1-single.qcow2")
