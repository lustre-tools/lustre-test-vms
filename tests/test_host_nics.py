"""Host devices for VMs' NICs (`ltvm install --allow-nic`)."""

from __future__ import annotations

import errno
import os
import subprocess
from pathlib import Path

import pytest

from ltvm_pkg import host_nics, qemu_run, rootless
from ltvm_pkg.nic_spec import NicSpec, NicSpecError
from ltvm_pkg.vm_state import VMInfo

MAC1, MAC2 = "aa:fc:00:00:00:01", "aa:fc:00:00:00:02"
BDF = "0000:3b:00.2"


@pytest.fixture
def host(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A host with interface eno1, bridge br0 and no port yet."""
    net, dev, pci = tmp_path / "net", tmp_path / "dev", tmp_path / "pci"
    (net / "eno1").mkdir(parents=True)
    (net / "br0" / "bridge").mkdir(parents=True)
    dev.mkdir()
    pci.mkdir()
    monkeypatch.setattr(host_nics, "SYS_NET", net)
    monkeypatch.setattr(host_nics, "DEV", dev)
    monkeypatch.setattr(host_nics, "SYS_PCI", pci)
    monkeypatch.setattr(host_nics, "SOCKETS", tmp_path)

    def set_mac(_fd: int, port: str, mac: str) -> None:
        (net / port / "address").write_text(mac + "\n")

    monkeypatch.setattr(host_nics, "_set_mac", set_mac)
    for name, path in (
        ("CONF", "ltvm/host-nics.conf"),
        ("SCRIPT", "ltvm/host-nics.sh"),
        ("UNIT", "unit"),
        ("UDEV_RULE", "rule"),
        ("LIMITS", "limits"),
    ):
        monkeypatch.setattr(host_nics, name, tmp_path / path)
    monkeypatch.setattr(
        host_nics,
        "FILES",
        tuple(
            tmp_path / p
            for p in (
                "ltvm/host-nics.conf",
                "ltvm/host-nics.sh",
                "unit",
                "rule",
                "limits",
            )
        ),
    )
    return tmp_path


def add_ports(host: Path, count: int, iface: str = "eno1") -> None:
    for i in range(count):
        port = host / "net" / f"ltvmt{i}"
        port.mkdir()
        (port / f"lower_{iface}").mkdir()
        (port / "ifindex").write_text(f"{100 + i}\n")
        (port / "address").write_text(f"02:00:00:00:00:{i:02x}\n")
        (host / "dev" / f"tap{100 + i}").touch()


def port_mac(host: Path, port: str) -> str:
    return (host / "net" / port / "address").read_text().strip()


class TestTakePort:
    def test_two_vms_get_two_ports(self, host: Path) -> None:
        add_ports(host, 2)
        with host_nics.Ports() as ports:
            ports.take("eno1", MAC1.upper())
            ports.take("eno1", MAC2)
            assert port_mac(host, "ltvmt0") == MAC1
            assert port_mac(host, "ltvmt1") == MAC2
            with pytest.raises(host_nics.NicUnavailable, match="--nic-ports"):
                ports.take("eno1", "aa:fc:00:00:00:03")

    def test_a_port_is_free_again_and_keeps_its_vm(self, host: Path) -> None:
        add_ports(host, 2)
        with host_nics.Ports() as ports:
            ports.take("eno1", MAC2)
            ports.take("eno1", MAC1)
        # The interface takes MAC1 once, so MAC1 goes where it was.
        with host_nics.Ports() as ports:
            ports.take("eno1", MAC1)
            assert port_mac(host, "ltvmt1") == MAC1
            assert port_mac(host, "ltvmt0") == MAC2

    def test_qemu_holds_the_port_after_ltvm_is_done(self, host: Path) -> None:
        add_ports(host, 1)
        with host_nics.Ports() as ports:
            ports.take("eno1", MAC1)
            qemu = subprocess.Popen(
                ["sleep", "60"], pass_fds=ports.fds, stdout=subprocess.DEVNULL
            )
        try:
            with pytest.raises(host_nics.NicUnavailable):
                host_nics.take_port("eno1", MAC2)
        finally:
            qemu.kill()
            qemu.wait()
        for fd in host_nics.take_port("eno1", MAC2):
            os.close(fd)

    def test_no_access_says_so(
        self, host: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        add_ports(host, 1)

        def refuse(_fd: int, _port: str, _mac: str) -> None:
            raise PermissionError(errno.EACCES, "denied")

        monkeypatch.setattr(host_nics, "_set_mac", refuse)
        with pytest.raises(host_nics.NicUnavailable, match="log in again"):
            host_nics.take_port("eno1", MAC1)


class TestProblem:
    def _why(self, spec: str) -> str:
        return host_nics.problem(NicSpec.parse(spec))

    def test_interface(self, host: Path) -> None:
        assert "no interface eth9" in self._why("tcp:lan=eth9")
        assert self._why("tcp:lan=eno1").endswith(
            "sudo ltvm install --allow-nic tcp:lan=eno1"
        )
        add_ports(host, 1)
        assert self._why("tcp:lan=eno1") == ""
        assert self._why("tcp") == ""

    def test_bridge(self, host: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        acl = host / "bridge.conf"
        acl.write_text("allow fcbr0\n")
        monkeypatch.setattr(rootless, "bridge_helper", lambda: Path("/h"))
        monkeypatch.setattr(rootless, "bridge_acl", lambda _h=None: acl)
        assert "--allow-nic tcp:lan=br0" in self._why("tcp:lan=br0")
        rootless.allow_bridge("br0")
        assert self._why("tcp:lan=br0") == ""

    @pytest.mark.parametrize(
        ("mark", "master", "says"),
        [
            ("brport", "br0", "port of bridge br0; name the bridge: "),
            ("bonding_slave", "bond0", "port of bond bond0; name the bond"),
        ],
    )
    def test_member_port(
        self, host: Path, mark: str, master: str, says: str
    ) -> None:
        port = host / "net" / "eno1"
        (host / "net" / master).mkdir(exist_ok=True)
        (port / "master").symlink_to(f"../{master}")
        (port / mark).mkdir()
        assert says in self._why("tcp:lan=eno1")

    def test_pci_device(
        self, host: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        spec = f"passthrough:{BDF}"
        nic = NicSpec.parse(spec)
        assert "no such PCI device" in self._why(spec)
        dev = host / "pci" / BDF
        dev.mkdir()
        assert "IOMMU" in self._why(spec)
        (host / "groups" / "7").mkdir(parents=True)
        (dev / "iommu_group").symlink_to(host / "groups" / "7")
        assert "--allow-nic" in self._why(spec)
        assert host_nics.needs_root(nic)
        (host / "drivers" / "vfio-pci").mkdir(parents=True)
        (dev / "driver").symlink_to(host / "drivers" / "vfio-pci")
        (host / "dev" / "vfio").mkdir()
        (host / "dev" / "vfio" / "7").touch()
        limits = [(1 << 16, 1 << 23)]
        monkeypatch.setattr(
            host_nics.resource, "getrlimit", lambda _r: limits[-1]
        )
        assert "log in again" in self._why(spec)
        limits.append((1 << 16, host_nics.resource.RLIM_INFINITY))
        assert self._why(spec) == ""
        assert not host_nics.needs_root(nic)


class TestInstall:
    @pytest.fixture(autouse=True)
    def _tools(self, monkeypatch: pytest.MonkeyPatch) -> list[list[str]]:
        self.ran: list[list[str]] = []

        def run(argv: list[str]) -> subprocess.CompletedProcess[str]:
            self.ran.append(argv)
            return subprocess.CompletedProcess(argv, 0, "", "")

        monkeypatch.setattr(host_nics, "_run", run)
        monkeypatch.setattr(host_nics.shutil, "which", lambda n: f"/bin/{n}")
        return self.ran

    def test_names_are_kept_and_added_to(self, host: Path) -> None:
        dev = host / "pci" / BDF
        (dev / "iommu_group").mkdir(parents=True)
        host_nics.install(["tcp:lan=eno1"], 3)
        host_nics.install([f"passthrough:{BDF}", "tcp:lan=eno1"])
        assert host_nics.allowed() == (
            ["tcp:lan=eno1", f"passthrough:{BDF}"],
            3,
        )
        script = host_nics.SCRIPT.read_text()
        assert script.count("port eno1 ltvmt") == 3
        assert f"vfio {BDF}\n" in script
        assert subprocess.run(["sh", "-n", host_nics.SCRIPT]).returncode == 0
        rule = host_nics.UDEV_RULE.read_text()
        assert 'KERNELS=="ltvmt*", GROUP="ltvm", MODE="0660"' in rule
        assert f"/%k/devices/{BDF}" in rule
        assert "@ltvm - memlock unlimited" in host_nics.LIMITS.read_text()
        assert ["systemctl", "enable", "unit"] in self.ran
        assert ["/bin/sh", str(host_nics.SCRIPT)] in self.ran

    def test_a_bridge_needs_only_the_helpers_acl(
        self, host: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        acl = host / "bridge.conf"
        monkeypatch.setattr(rootless, "bridge_acl", lambda _h=None: acl)
        host_nics.install(["tcp:lan=br0"])
        assert acl.read_text() == "allow br0\n"
        assert not host_nics.SCRIPT.exists()

    @pytest.mark.parametrize("spec", ["tcp:lan=eth9", f"passthrough:{BDF}"])
    def test_a_device_the_host_lacks(self, host: Path, spec: str) -> None:
        with pytest.raises(host_nics.NicUnavailable, match="this host has no"):
            host_nics.install([spec])
        assert not host_nics.CONF.exists()

    @pytest.mark.parametrize(
        "spec", ["tcp", "shmnet", "tcp:lan=eno1,speed=1000", "eno1"]
    )
    def test_only_a_device_is_named(self, spec: str) -> None:
        with pytest.raises(NicSpecError):
            host_nics.parse(spec)

    def test_remove(self, host: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(
            rootless, "bridge_acl", lambda _h=None: host / "none"
        )
        host_nics.install(["tcp:lan=eno1"])
        add_ports(host, 2)
        gone = host_nics.remove()
        assert ["ip", "link", "del", "ltvmt1"] in self.ran
        assert str(host_nics.CONF) in gone and str(host_nics.UNIT) in gone
        # Udev must have forgotten the unit before a device moves, or
        # that event starts it and everything is set up again.
        reload = (
            len(self.ran)
            - 1
            - self.ran[::-1].index(["udevadm", "control", "--reload"])
        )
        assert reload < self.ran.index(["ip", "link", "del", "ltvmt0"])


class TestLaunch:
    def test_refusals(
        self, host: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        vm = VMInfo(name="a", ip="1.2.3.4", nics=[NicSpec.parse("tcp")])
        assert qemu_run._lan_refusal(vm, False) == ""
        vm.nics = [NicSpec.parse("tcp:lan=eno1")]
        assert "--allow-nic" in qemu_run._lan_refusal(vm, True)
        add_ports(host, 1)
        assert qemu_run._lan_refusal(vm, True) == ""
        monkeypatch.setattr(
            rootless,
            "readiness",
            lambda: rootless.Readiness(problems=["not in the group"]),
        )
        assert "not in the group" in qemu_run._lan_refusal(vm, False)
        vm.fork_ram = "x"
        assert "fork" in qemu_run._lan_refusal(vm, True)
