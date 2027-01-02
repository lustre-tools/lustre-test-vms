"""Tests for ltvm_pkg/vm_net.py: TAP/MAC, IP allocation, hosts/ssh registry."""

from __future__ import annotations

import ast
import errno
import os
import shutil
import subprocess
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

import pytest

from ltvm_pkg import bridge_addresses, vm_net, vm_state
from ltvm_pkg.nic_spec import NicSpec
from ltvm_pkg.vm_state import VMInfo

# ── deterministic name → tap / mac ───────────────────────


class TestTapForName:
    """tap_for_name is deterministic and obeys the 15-char ifname limit."""

    def test_short_name_passthrough(self) -> None:
        assert vm_net.tap_for_name("co1-mds") == "tap-co1-mds"

    def test_long_name_is_hashed(self) -> None:
        """Names longer than 11 chars fall back to an md5-truncated suffix."""
        tap = vm_net.tap_for_name("co123-very-long-name-indeed")
        # Linux interface names cap at 15 (IFNAMSIZ=16 incl. nul)
        assert len(tap) <= 15
        assert tap.startswith("tap-")
        # Deterministic: the same input always yields the same hash
        assert vm_net.tap_for_name("co123-very-long-name-indeed") == tap

    def test_different_long_names_get_different_taps(self) -> None:
        a = vm_net.tap_for_name("x" * 30)
        b = vm_net.tap_for_name("y" * 30)
        assert a != b


class TestExtraTapForName:
    """extra_tap_for_name builds ifnames for extra NICs under the 15-char limit."""

    def test_appends_index_for_short_names(self) -> None:
        """Short VM names: tap-<name>-<idx>."""
        assert vm_net.extra_tap_for_name("co1-mds", 1) == "tap-co1-mds-1"
        assert vm_net.extra_tap_for_name("co1-mds", 2) == "tap-co1-mds-2"

    def test_stays_under_15_chars(self) -> None:
        """Long names fall back to a hash so the full ifname fits IFNAMSIZ."""
        long = "x" * 30
        for idx in (1, 9, 10):
            name = vm_net.extra_tap_for_name(long, idx)
            assert len(name) <= 15, name
            assert name.startswith("tap-")
            assert name.endswith(f"-{idx}")

    def test_different_index_different_name(self) -> None:
        assert vm_net.extra_tap_for_name(
            "co1-mds", 1
        ) != vm_net.extra_tap_for_name("co1-mds", 2)

    def test_distinct_from_mgmt_tap(self) -> None:
        """The mgmt TAP (tap_for_name) must not collide with any extras."""
        mgmt = vm_net.tap_for_name("co1-mds")
        for idx in (1, 2, 3):
            assert vm_net.extra_tap_for_name("co1-mds", idx) != mgmt

    def test_index_zero_is_rejected(self) -> None:
        """Index 0 is the mgmt NIC; use tap_for_name instead."""
        with pytest.raises(ValueError):
            vm_net.extra_tap_for_name("co1-mds", 0)


class TestExtraMacForName:
    """extra_mac_for_name produces deterministic, non-colliding MACs."""

    def test_prefix_is_locally_administered(self) -> None:
        mac = vm_net.extra_mac_for_name("co1-mds", 1)
        assert mac.startswith("AA:FC:00:")

    def test_distinct_from_mgmt_mac(self) -> None:
        """Must not collide with the mgmt NIC MAC for the same VM."""
        assert vm_net.extra_mac_for_name("co1-mds", 1) != vm_net.mac_for_name(
            "co1-mds"
        )

    def test_different_index_different_mac(self) -> None:
        assert vm_net.extra_mac_for_name(
            "co1-mds", 1
        ) != vm_net.extra_mac_for_name("co1-mds", 2)

    def test_deterministic(self) -> None:
        assert vm_net.extra_mac_for_name(
            "co1-mds", 1
        ) == vm_net.extra_mac_for_name("co1-mds", 1)

    def test_index_zero_is_rejected(self) -> None:
        with pytest.raises(ValueError):
            vm_net.extra_mac_for_name("co1-mds", 0)


class TestMacForName:
    """mac_for_name is deterministic and stays in the AA:FC:00 locally-adminned range."""

    def test_format_and_prefix(self) -> None:
        mac = vm_net.mac_for_name("co1-mds")
        parts = mac.split(":")
        assert len(parts) == 6
        assert parts[0] == "AA"
        assert parts[1] == "FC"
        assert parts[2] == "00"
        # Remaining octets are hex chars
        for p in parts[3:]:
            assert len(p) == 2
            int(p, 16)  # raises on non-hex

    def test_deterministic(self) -> None:
        assert vm_net.mac_for_name("co2-oss") == vm_net.mac_for_name("co2-oss")

    def test_distinct_names_distinct_macs(self) -> None:
        assert vm_net.mac_for_name("a") != vm_net.mac_for_name("b")

    def test_a_private_vm_directory_has_its_own(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        """Regression: VMs of one name in two VM directories shared a MAC
        on the one bridge.  The shared directory's MACs do not change."""
        monkeypatch.setattr(vm_net, "VM_DIR", bridge_addresses.HOST_STATE)
        shared = vm_net.mac_for_name("co1-mds")
        assert shared == "AA:FC:00:e0:bd:22"
        macs = {shared}
        for user in ("alice", "bob"):
            monkeypatch.setattr(vm_net, "VM_DIR", tmp_path / user)
            macs.add(vm_net.mac_for_name("co1-mds"))
        assert len(macs) == 3
        assert all(m.startswith("AA:FC:00:") for m in macs)


# ── alloc_ip ─────────────────────────────────────────────


@pytest.fixture
def tmp_vmdir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Redirect VM_DIR, SOCKETS, and the lock path into tmp_path.

    alloc_ip looks up existing VMs via VMInfo.all_names()/load(), which
    read from SOCKETS.  The lock file is stored relative to VM_DIR.

    Pin ``LTVM_SUBNET`` so the tests assert against a known subnet
    regardless of host -- on macOS the default is the socket_vmnet
    gateway (192.168.105) instead of the Linux bridge default
    (192.168.100), and the tests below pre-baked the latter.
    """
    sockets = tmp_path / "sockets"
    sockets.mkdir()
    lock_path = tmp_path / ".ip-alloc.lock"
    hosts_lock = tmp_path / ".hosts.lock"
    # SUBNET is a module-level constant frozen at import time, so
    # LTVM_SUBNET in env is too late.  Patch the resolved value; both
    # SUBNET and EXTRA_SUBNET_BASE are read at call time through
    # vm_state.subnet_for_nic(), so patching vm_state alone is enough.
    with (
        patch("ltvm_pkg.vm_state.SUBNET", "192.168.100"),
        patch("ltvm_pkg.vm_state.EXTRA_SUBNET", "172.16.100"),
        patch("ltvm_pkg.vm_state.VM_DIR", tmp_path),
        patch("ltvm_pkg.vm_state.SOCKETS", sockets),
        patch("ltvm_pkg.vm_net._IP_LOCK_PATH", lock_path),
        patch("ltvm_pkg.vm_net._HOSTS_LOCK_PATH", hosts_lock),
    ):
        yield tmp_path


class TestAllocIp:
    """alloc_ip avoids collisions and respects explicit IPs.

    alloc_ip yields a list of length ``count`` (default 1); element 0
    is the mgmt IP, remaining elements are for extra --nic NICs.
    """

    def test_detects_only_legacy_qemu_bridge_nics(self, tmp_path: Path) -> None:
        proc = tmp_path / "21"
        proc.mkdir()
        (proc / "cmdline").write_bytes(
            b"\0".join(
                [
                    b"qemu-system-x86_64",
                    b"-append",
                    b"fc_ip=192.168.100.77 fc_nics=tcp,tcp fc_nic_ips=172.16.100.7,172.16.100.8",
                    b"-netdev",
                    b"bridge,id=net0,br=fcbr0",
                    b"-netdev",
                    b"vhost-user,id=net1,chardev=char1",
                    b"-netdev",
                    b"tap,id=net2,br=fcbr0",
                ]
            )
        )
        assert bridge_addresses._booting_addresses(tmp_path) == {
            "192.168.100.77",
            "172.16.100.8",
        }

    def test_ping_fallback_checks_arp_only_peers(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(bridge_addresses, "_arping", lambda: None)

        def probe(argv, **kwargs):
            if argv[0] == "ping":
                return subprocess.CompletedProcess(argv, 1, "", "")
            assert argv == [
                "ip",
                "-j",
                "neigh",
                "show",
                "to",
                "192.168.100.77",
                "dev",
                "fcbr0",
            ]
            return subprocess.CompletedProcess(
                argv,
                0,
                '[{"lladdr":"aa:fc:00:00:00:01","state":["REACHABLE"]}]',
                "",
            )

        monkeypatch.setattr(bridge_addresses.subprocess, "run", probe)
        assert bridge_addresses._answers("192.168.100.77")
        # The VM's own entry from before it stopped is not a conflict.
        vm = VMInfo(name="a", ip="192.168.100.77", mac="AA:FC:00:00:00:01")
        own = bridge_addresses._own_macs(vm)
        assert not bridge_addresses._answers(vm.ip, own)
        assert bridge_addresses._answers(
            vm.ip, frozenset({"aa:fc:00:00:00:02"})
        )

    @pytest.mark.parametrize("answered", [True, False])
    def test_arping_that_cannot_probe_falls_back_to_ping(
        self, monkeypatch: pytest.MonkeyPatch, answered: bool
    ) -> None:
        monkeypatch.setattr(bridge_addresses, "_arping", lambda: "arping")

        def probe(argv, **kwargs):
            if argv[0] == "arping":
                return subprocess.CompletedProcess(
                    argv, 2, "", "arping: socket: Operation not permitted"
                )
            if argv[0] == "ping":
                return subprocess.CompletedProcess(argv, int(not answered))
            return subprocess.CompletedProcess(argv, 0, "[]", "")

        monkeypatch.setattr(bridge_addresses.subprocess, "run", probe)
        assert bridge_addresses._answers("192.168.100.77") is answered

    def test_a_host_that_cannot_probe_warns_once(
        self, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        monkeypatch.setattr(bridge_addresses, "_arping", lambda: None)
        monkeypatch.setattr(bridge_addresses, "_warned", set())

        def probe(argv, **kwargs):
            raise FileNotFoundError(argv[0])

        monkeypatch.setattr(bridge_addresses.subprocess, "run", probe)
        assert not bridge_addresses._answers("192.168.100.77")
        assert not bridge_addresses._answers("192.168.100.78")
        assert caplog.text.count("Cannot probe") == 1

    def test_shared_bridge_lease_survives_until_destroy(
        self, tmp_vmdir: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        shared = tmp_vmdir / "shared"
        shared.mkdir()
        monkeypatch.setattr(bridge_addresses, "HOST_STATE", shared)
        monkeypatch.setattr(bridge_addresses, "enabled", lambda: True)
        monkeypatch.setattr(bridge_addresses, "_booting_addresses", set)
        monkeypatch.setattr(bridge_addresses, "_answers", lambda *_: False)

        with vm_net.alloc_ip("alice", explicit_ip="192.168.100.77") as ips:
            alice = VMInfo(name="alice", ip=ips[0])
            alice.save()
        info = alice.info_path
        other = tmp_vmdir / "other-sockets"
        other.mkdir()
        monkeypatch.setattr(vm_state, "SOCKETS", other)
        with (
            pytest.raises(SystemExit),
            vm_net.alloc_ip("bob", explicit_ip=alice.ip),
        ):
            pytest.fail("separate VM directory took an occupied bridge address")

        info.unlink()
        bridge_addresses.release(info, [alice.ip])
        assert not list((shared / ".fcbr0-addresses").iterdir())
        with vm_net.alloc_ip("bob", explicit_ip=alice.ip) as ips:
            assert ips == [alice.ip]
        assert not list((shared / ".fcbr0-addresses").iterdir())

    def test_a_vm_made_again_has_its_address_at_once(
        self, tmp_vmdir: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """For a minute after a destroy the host's neighbor table still
        has the VM's own MACs, and its create took another address, after
        up to three seconds of looking."""
        with vm_net.alloc_ip("alice", 2) as ips:
            before = ips
        looked: list[str] = []

        def answers(ip: str, own: frozenset[str]) -> bool:
            looked.append(ip)
            return not gone <= own

        monkeypatch.setattr(bridge_addresses, "HOST_STATE", tmp_vmdir)
        monkeypatch.setattr(bridge_addresses, "enabled", lambda: True)
        monkeypatch.setattr(bridge_addresses, "_booting_addresses", set)
        monkeypatch.setattr(bridge_addresses, "_answers", answers)
        gone = {
            vm_net.mac_for_name("alice").lower(),
            vm_net.extra_mac_for_name("alice", 1).lower(),
        }
        with vm_net.alloc_ip("alice", 2) as ips:
            assert ips == before
        assert sorted(looked) == sorted(before)
        # To any other VM, the address is taken while they are there.
        with (
            pytest.raises(SystemExit),
            vm_net.alloc_ip("bob", explicit_ip=before[0]),
        ):
            pytest.fail("bob took an address that alice's MAC answers at")

    def test_bridge_skips_an_answering_legacy_address(
        self, tmp_vmdir: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        with vm_net.alloc_ip("alice") as ips:
            occupied = ips[0]
        monkeypatch.setattr(bridge_addresses, "HOST_STATE", tmp_vmdir)
        monkeypatch.setattr(bridge_addresses, "enabled", lambda: True)
        monkeypatch.setattr(bridge_addresses, "_booting_addresses", set)
        monkeypatch.setattr(
            bridge_addresses, "_answers", lambda ip, _own: ip == occupied
        )
        with vm_net.alloc_ip("alice") as ips:
            assert ips != [occupied]
        with (
            pytest.raises(SystemExit),
            vm_net.alloc_ip("alice", explicit_ip=occupied),
        ):
            pytest.fail(
                "explicit address was accepted despite a live ARP reply"
            )

    def test_start_rechecks_legacy_conflicts_and_skips_private_forks(
        self, tmp_vmdir: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        vm = VMInfo(name="alice", ip="192.168.100.77")
        vm.save()
        monkeypatch.setattr(bridge_addresses, "HOST_STATE", tmp_vmdir)
        monkeypatch.setattr(bridge_addresses, "enabled", lambda: True)
        monkeypatch.setattr(
            bridge_addresses, "_booting_addresses", lambda: {vm.ip}
        )
        monkeypatch.setattr(
            bridge_addresses, "_answers", lambda *a, **kw: False
        )
        with pytest.raises(bridge_addresses.AddressError, match=vm.ip):
            bridge_addresses.verify_start(vm)
        vm.fork_ram = "private"
        assert not bridge_addresses.vm_ips(vm)
        bridge_addresses.verify_start(vm)

    @pytest.mark.parametrize(
        ("netdev", "clash"),
        [
            ("bridge,id=net0,br=fcbr0", True),
            ("tap,id=net0,helper=/h,br=fcbr0,vhost=on", True),
            # A guest that is not on the bridge.
            ("user,id=net0,ipv6=off", False),
        ],
    )
    @pytest.mark.parametrize("nic", [0, 1])
    def test_start_refuses_the_mac_of_a_running_vm(
        self,
        bridge_host: Path,
        running_qemu: Any,
        netdev: str,
        clash: bool,
        nic: int,
    ) -> None:
        """Regression: a VM of the same name in another VM directory got
        its own address, but the same MAC on one bridge."""
        vm = VMInfo(
            name="alice",
            ip="192.168.100.77",
            mac="AA:FC:00:00:00:01",
            nics=[NicSpec("tcp")],
            nic_ips=["172.16.100.77"],
        )
        mac = [vm.mac, vm_net.extra_mac_for_name("alice", 1)][nic]
        running_qemu("alice", netdev, mac)
        if not clash:
            bridge_addresses.verify_start(vm)
            return
        with pytest.raises(
            bridge_addresses.AddressError, match=f"MAC {mac.lower()}"
        ):
            bridge_addresses.verify_start(vm)

    def test_start_ignores_a_tap_of_the_same_name(
        self, bridge_host: Path, running_qemu: Any
    ) -> None:
        """Only a start that makes its own TAPs minds those; the bridge
        helper lets the kernel name them."""
        running_qemu("alice", mac="AA:FC:00:00:00:02")
        bridge_addresses.verify_start(
            VMInfo(
                name="alice",
                ip="192.168.100.77",
                tap="tap-alice",
                mac="AA:FC:00:00:00:01",
            )
        )

    @pytest.fixture
    def bridge_host(
        self, tmp_vmdir: Path, monkeypatch: pytest.MonkeyPatch
    ) -> Path:
        """A host with fcbr0 whose shared state is still missing."""
        shared = tmp_vmdir / "shared"
        monkeypatch.setattr(bridge_addresses, "HOST_STATE", shared)
        monkeypatch.setattr(bridge_addresses, "enabled", lambda: True)
        monkeypatch.setattr(bridge_addresses, "_booting_addresses", set)
        monkeypatch.setattr(bridge_addresses, "_answers", lambda *_: False)
        monkeypatch.setattr(bridge_addresses, "_warned", set())
        monkeypatch.setattr(bridge_addresses, "_silent", {})
        return shared

    @pytest.mark.parametrize(
        "problem", ["missing", "unwritable", "wrong group", "world writable"]
    )
    def test_an_unusable_registry_does_not_stop_vms(
        self,
        bridge_host: Path,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
        problem: str,
    ) -> None:
        registry = bridge_host / ".fcbr0-addresses"
        if problem != "missing":
            registry.mkdir(parents=True)
            registry.chmod(0o2770)
        if problem == "unwritable":
            # Of the registry only: the VMs' own directory is asked too.
            real_access = os.access
            monkeypatch.setattr(
                os,
                "access",
                lambda p, mode, **kw: (
                    p != registry and real_access(p, mode, **kw)
                ),
            )
        elif problem == "world writable":
            registry.chmod(0o2777)
        elif problem == "wrong group":
            real = os.fstat

            def fstat(fd: int) -> os.stat_result:
                st = real(fd)
                return os.stat_result((*st[:5], st.st_gid + 1, *st[6:]))

            monkeypatch.setattr(bridge_addresses.os, "fstat", fstat)
        with vm_net.alloc_ip("alice") as ips:
            alice = VMInfo(name="alice", ip=ips[0])
            alice.save()
        bridge_addresses.verify_start(alice)
        with vm_net.alloc_ip("bob") as ips:
            assert ips != [alice.ip]
        bridge_addresses.release(alice.info_path, [alice.ip])
        assert caplog.text.count("ltvm install") == 1

    def test_without_a_registry_a_conflict_still_refuses(
        self, bridge_host: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        vm = VMInfo(name="alice", ip="192.168.100.77")
        vm.save()
        monkeypatch.setattr(
            bridge_addresses, "_answers", lambda ip, _own: ip == vm.ip
        )
        with pytest.raises(bridge_addresses.AddressError, match=vm.ip):
            bridge_addresses.verify_start(vm)
        monkeypatch.setattr(bridge_addresses, "_answers", lambda *_: False)
        monkeypatch.setattr(
            bridge_addresses, "_booting_addresses", lambda: {vm.ip}
        )
        with (
            pytest.raises(SystemExit),
            vm_net.alloc_ip("bob", explicit_ip=vm.ip),
        ):
            pytest.fail("took the address of a running VM")

    def test_a_lease_that_cannot_be_written_does_not_stop_a_vm(
        self,
        bridge_host: Path,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        bridge_host.mkdir()

        def full(*_: object) -> None:
            raise OSError(errno.ENOSPC, "No space left on device")

        monkeypatch.setattr(Path, "symlink_to", full)
        with vm_net.alloc_ip("alice", explicit_ip="192.168.100.77") as ips:
            assert ips == ["192.168.100.77"]
        assert "No space left" in caplog.text

    def test_first_vm_gets_an_ip(self, tmp_vmdir: Path) -> None:
        """With no peers, alloc_ip picks a hash-derived IP in the subnet."""
        with vm_net.alloc_ip("first-vm") as ips:
            assert len(ips) == 1
            ip = ips[0]
            assert ip.startswith("192.168.100.")
            octet = int(ip.rsplit(".", 1)[1])
            assert 10 <= octet < 254

    def test_collision_skips_to_next_free(self, tmp_vmdir: Path) -> None:
        """A peer holding the hash-derived IP forces alloc_ip to walk."""
        with vm_net.alloc_ip("repeat") as first_list:
            first = first_list[0]
            blocker = VMInfo(name="blocker", ip=first)
            blocker.save()
        with vm_net.alloc_ip("repeat") as second_list:
            assert second_list[0] != first

    def test_explicit_ip_respected(self, tmp_vmdir: Path) -> None:
        with vm_net.alloc_ip("explicit", explicit_ip="192.168.100.77") as ips:
            assert ips == ["192.168.100.77"]

    def test_explicit_ip_in_use_dies(self, tmp_vmdir: Path) -> None:
        """Explicit IP conflict with a live VM errors loudly."""
        other = VMInfo(name="existing", ip="192.168.100.42")
        other.save()
        with pytest.raises(SystemExit):
            with vm_net.alloc_ip("new", explicit_ip="192.168.100.42"):
                pass

    def test_explicit_ip_same_name_allowed(self, tmp_vmdir: Path) -> None:
        """Re-allocating the same IP to the same VM name is a no-op, not error."""
        existing = VMInfo(name="me", ip="192.168.100.99")
        existing.save()
        with vm_net.alloc_ip("me", explicit_ip="192.168.100.99") as ips:
            assert ips == ["192.168.100.99"]

    def test_returns_unique_ips_for_many_names(self, tmp_vmdir: Path) -> None:
        """Allocate 10 VMs; all IPs should be distinct and in-subnet."""
        ips = []
        for i in range(10):
            with vm_net.alloc_ip(f"vm{i}") as a:
                ip = a[0]
                ips.append(ip)
                VMInfo(name=f"vm{i}", ip=ip).save()
        assert len(set(ips)) == 10
        for ip in ips:
            assert ip.startswith("192.168.100.")

    def test_mgmt_and_extras_are_on_separate_networks(
        self, tmp_vmdir: Path
    ) -> None:
        """The mgmt NIC keeps the mgmt /24; every extra NIC shares one
        network of its own.  Two scope-link routes for the MGMT prefix
        were what made the guest send peer traffic out eth0."""
        with vm_net.alloc_ip("multinic", count=4) as ips:
            assert len(ips) == 4
            assert ips[0].startswith("192.168.100.")
            for extra in ips[1:]:
                assert extra.startswith("172.16.100.")

    def test_extras_of_one_vm_get_distinct_octets(
        self, tmp_vmdir: Path
    ) -> None:
        """Sharing a network means the extras must not share an
        address -- eth1 and eth2 are different hosts on one subnet."""
        with vm_net.alloc_ip("multinic", count=4) as ips:
            extras = ips[1:]
            assert len(set(extras)) == len(extras)

    def test_extras_get_distinct_ipv6_addresses(self, tmp_vmdir: Path) -> None:
        """The IPv6 addresses are derived from the IPv4 ones, so two
        extras on one VM inherit the IPv4 allocator's uniqueness."""
        from ltvm_pkg.vm_state import EXTRA_SUBNET6, nic_ip6

        with vm_net.alloc_ip("multinic", count=3) as ips:
            ip6s = [nic_ip6(ip) for ip in ips[1:]]
        assert len(set(ip6s)) == 2
        for a in ip6s:
            assert a.startswith(EXTRA_SUBNET6 + ":")
            assert len(a) == 39
            assert "::" not in a

    def test_same_octet_reused_across_networks(self, tmp_vmdir: Path) -> None:
        """An address is only unique within its own network: the mgmt
        NIC and the first extra normally take the same host octet on
        their two different networks."""
        with vm_net.alloc_ip("multinic", count=2) as ips:
            assert ips[0].rsplit(".", 1)[1] == ips[1].rsplit(".", 1)[1]

    def test_peer_extra_net_ip_blocks_only_that_net(
        self, tmp_vmdir: Path
    ) -> None:
        """Uniqueness is enforced per network: a peer's eth1 address
        blocks that address on the extra network only."""
        with vm_net.alloc_ip("mine", count=2) as probe:
            want_mgmt, want_extra = probe[0], probe[1]
        peer = VMInfo(name="peer", ip="10.0.0.9", nic_ips=[want_extra])
        peer.save()
        with vm_net.alloc_ip("mine", count=2) as ips:
            assert ips[0] == want_mgmt  # untouched network, same octet
            assert ips[1] != want_extra
            assert ips[1].startswith("172.16.100.")

    def test_count_gt_1_skips_peers_nic_ips(self, tmp_vmdir: Path) -> None:
        """A pre-fix VM's extras sit on the mgmt /24.  They must still
        block the mgmt allocation, so old and new VMs can coexist."""
        peer = VMInfo(
            name="peer",
            ip="192.168.100.50",
            nic_ips=["192.168.100.51", "192.168.100.52"],
        )
        peer.save()
        for name in ("a", "b", "c"):
            with vm_net.alloc_ip(name, count=3) as ips:
                assert ips[0] not in {
                    "192.168.100.50",
                    "192.168.100.51",
                    "192.168.100.52",
                }
                VMInfo(name=name, ip=ips[0], nic_ips=ips[1:]).save()

    def test_explicit_ip_with_count_gt_1_pins_mgmt_only(
        self, tmp_vmdir: Path
    ) -> None:
        """When both explicit_ip and count>1 are given, explicit pins
        the mgmt slot; extras are auto-allocated and distinct."""
        with vm_net.alloc_ip(
            "hybrid", count=3, explicit_ip="192.168.100.200"
        ) as ips:
            assert ips[0] == "192.168.100.200"
            assert len(ips) == 3
            assert len(set(ips)) == 3
            assert "192.168.100.200" not in ips[1:]

    def test_count_zero_rejected(self, tmp_vmdir: Path) -> None:
        with pytest.raises(ValueError):
            with vm_net.alloc_ip("x", count=0):
                pass


# ── _atomic_write ────────────────────────────────────────


class TestAtomicWrite:
    """_atomic_write writes via tmpfile + rename and preserves mode."""

    def test_creates_file(self, tmp_path: Path) -> None:
        target = tmp_path / "out.txt"
        vm_net._atomic_write(target, "hello\n")
        assert target.read_text() == "hello\n"

    def test_overwrites_atomically(self, tmp_path: Path) -> None:
        target = tmp_path / "out.txt"
        target.write_text("old\n")
        vm_net._atomic_write(target, "new\n")
        assert target.read_text() == "new\n"

    def test_preserves_existing_mode(self, tmp_path: Path) -> None:
        """If the target exists, chmod copies its mode onto the tmpfile."""
        target = tmp_path / "out.txt"
        target.write_text("old")
        target.chmod(0o600)
        vm_net._atomic_write(target, "new")
        mode = target.stat().st_mode & 0o777
        assert mode == 0o600

    def test_no_leftover_tmp_on_success(self, tmp_path: Path) -> None:
        target = tmp_path / "out.txt"
        vm_net._atomic_write(target, "x")
        leftovers = [p for p in tmp_path.iterdir() if p.name.startswith(".")]
        assert leftovers == []


# ── register / unregister ssh name ───────────────────────


class TestSshRegistry:
    """register_ssh_name and unregister_ssh_name manage /etc/hosts + ssh config."""

    @pytest.fixture
    def fake_paths(self, tmp_vmdir: Path, tmp_path: Path):
        """Redirect /etc/hosts and ~/.ssh/config into the tmp tree."""
        fake_hosts = tmp_path / "etc-hosts"
        fake_hosts.write_text("127.0.0.1 localhost\n")
        fake_ssh = tmp_path / "home" / ".ssh"
        fake_ssh.mkdir(parents=True)

        # vm_net.HOSTS_FILE is the module constant every caller reads
        # for /etc/hosts, so redirecting it is enough.  We still need a
        # Path router for the remaining literal (/run/dnsmasq.pid) so
        # reload_dns doesn't blow up before its own patch takes effect.
        real_path = vm_net.Path

        class _PathRouter(type(real_path)):
            def __call__(cls, *a, **k):
                if a and a[0] == "/run/dnsmasq.pid":
                    return tmp_path / "dnsmasq.pid"
                return real_path(*a, **k)

        with (
            patch("ltvm_pkg.vm_net.HOSTS_FILE", fake_hosts),
            patch(
                "ltvm_pkg.vm_net._real_user_ssh_dir",
                return_value=("nobody", fake_ssh),
            ),
            patch("ltvm_pkg.vm_net.reload_dns"),
            patch(
                "ltvm_pkg.vm_net.Path",
                new=_PathRouter("Path", (real_path,), {}),
            ),
            # Tests run unprivileged; swallow chown so the non-root
            # fallback path doesn't leak a PermissionError.
            patch("ltvm_pkg.vm_net.os.chown"),
        ):
            yield fake_hosts, fake_ssh

    def test_register_adds_hosts_entry(self, fake_paths) -> None:
        fake_hosts, fake_ssh = fake_paths
        vm_net.register_ssh_name("co1-single", "192.168.100.50")
        hosts_text = fake_hosts.read_text()
        assert "192.168.100.50" in hosts_text
        assert "co1-single" in hosts_text
        assert "# qemu-vm:co1-single" in hosts_text
        assert "127.0.0.1 localhost" in hosts_text

    def test_register_is_idempotent(self, fake_paths) -> None:
        """Registering the same name twice leaves only one entry."""
        fake_hosts, _ = fake_paths
        vm_net.register_ssh_name("co1-single", "192.168.100.50")
        vm_net.register_ssh_name("co1-single", "192.168.100.50")
        matching = [
            ln
            for ln in fake_hosts.read_text().splitlines()
            if "# qemu-vm:co1-single" in ln
        ]
        assert len(matching) == 1

    def test_re_register_updates_ip(self, fake_paths) -> None:
        """A second register with a new IP replaces the old entry."""
        fake_hosts, _ = fake_paths
        vm_net.register_ssh_name("co1-single", "192.168.100.50")
        vm_net.register_ssh_name("co1-single", "192.168.100.77")
        hosts = fake_hosts.read_text()
        assert "192.168.100.77" in hosts
        assert "192.168.100.50" not in hosts

    def test_register_writes_ssh_config_block(self, fake_paths) -> None:
        """The ~/.ssh/config block has HostName, User, and key options."""
        _, fake_ssh = fake_paths
        vm_net.register_ssh_name("co1-mds", "10.0.0.5")
        cfg = (fake_ssh / "config").read_text()
        assert "Host co1-mds # qemu-vm:co1-mds" in cfg
        assert "HostName 10.0.0.5" in cfg
        assert "User root" in cfg
        assert "StrictHostKeyChecking no" in cfg
        assert "ConnectTimeout 5" in cfg

    def test_register_ssh_config_0600(self, fake_paths) -> None:
        """The ssh config file mode is locked down to 0600."""
        _, fake_ssh = fake_paths
        vm_net.register_ssh_name("co1-mds", "10.0.0.5")
        mode = (fake_ssh / "config").stat().st_mode & 0o777
        assert mode == 0o600

    def test_unregister_removes_hosts_entry(self, fake_paths) -> None:
        fake_hosts, _ = fake_paths
        vm_net.register_ssh_name("to-rm", "10.0.0.10")
        assert "to-rm" in fake_hosts.read_text()
        vm_net.unregister_ssh_name("to-rm")
        assert "to-rm" not in fake_hosts.read_text()
        # localhost is preserved
        assert "127.0.0.1 localhost" in fake_hosts.read_text()

    def test_unregister_removes_ssh_config_block(self, fake_paths) -> None:
        _, fake_ssh = fake_paths
        vm_net.register_ssh_name("to-rm", "10.0.0.10")
        vm_net.unregister_ssh_name("to-rm")
        cfg = (fake_ssh / "config").read_text()
        assert "to-rm" not in cfg
        assert "10.0.0.10" not in cfg

    def test_unregister_missing_is_noop(self, fake_paths) -> None:
        """Unregistering a VM that was never registered is a no-op."""
        vm_net.unregister_ssh_name("never-existed")  # must not raise

    def test_unregister_leaves_another_address_alone(self, fake_paths) -> None:
        """A VM of the same name in another VM directory took the entry."""
        fake_hosts, fake_ssh = fake_paths
        vm_net.register_ssh_name("co1", "10.0.0.10")
        before = fake_hosts.read_text(), (fake_ssh / "config").read_text()
        vm_net.unregister_ssh_name("co1", "10.0.0.1")
        after = fake_hosts.read_text(), (fake_ssh / "config").read_text()
        assert after == before
        vm_net.unregister_ssh_name("co1", "10.0.0.10")
        assert "co1" not in fake_hosts.read_text()
        assert "co1" not in (fake_ssh / "config").read_text()

    def test_register_two_vms_keeps_both(self, fake_paths) -> None:
        """Two distinct VMs get two distinct ssh config blocks."""
        _, fake_ssh = fake_paths
        vm_net.register_ssh_name("co1-mds", "10.0.0.1")
        vm_net.register_ssh_name("co1-oss", "10.0.0.2")
        cfg = (fake_ssh / "config").read_text()
        assert "Host co1-mds" in cfg
        assert "Host co1-oss" in cfg
        assert "HostName 10.0.0.1" in cfg
        assert "HostName 10.0.0.2" in cfg


# ── the guest password stays out of argv ─────────────────


SENTINEL_PASSWORD = "pw-sentinel-7f3a9c"


class TestPasswordNotInArgv:
    """argv is what ps shows and what a TimeoutExpired prints; agents
    pasted the guest password into bug reports from those."""

    @pytest.fixture(autouse=True)
    def _sentinel(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(vm_net, "ROOT_PASSWORD", SENTINEL_PASSWORD)
        # setenv first, so teardown restores whatever was there before.
        monkeypatch.setenv("SSHPASS", "")
        monkeypatch.delenv("SSHPASS")

    def test_ssh_argv(self) -> None:
        argv = vm_net.sshpass_ssh_argv("10.0.0.5", "true")
        assert argv[:2] == ["sshpass", "-e"]
        assert SENTINEL_PASSWORD not in " ".join(argv)
        assert os.environ["SSHPASS"] == SENTINEL_PASSWORD

    def test_scp_argv(self) -> None:
        argv = vm_net.sshpass_scp_argv("/a", "root@10.0.0.5:/b")
        assert argv[:2] == ["sshpass", "-e"]
        assert SENTINEL_PASSWORD not in " ".join(argv)

    def test_suite_rsync_argv(self) -> None:
        from ltvm_pkg import suite_run

        t = MagicMock(exec_node="co1-c")
        with patch.object(
            suite_run.VMInfo,
            "load",
            return_value=suite_run.VMInfo("co1-c", "10.0.0.5"),
        ):
            argv = suite_run.rsync_argv(t, "run1", Path("/tmp/x"))
        assert "sshpass -e ssh" in " ".join(argv)
        assert SENTINEL_PASSWORD not in " ".join(argv)

    def test_timeout_message(self) -> None:
        """What `error: ... {e}` printed was the whole sshpass argv."""

        def fake_run(cmd: list[str], **kw: Any) -> None:
            raise subprocess.TimeoutExpired(cmd, kw["timeout"])

        with patch("ltvm_pkg.vm_net.run", side_effect=fake_run):
            with pytest.raises(subprocess.TimeoutExpired) as exc:
                vm_net.run_ssh("10.0.0.5", "depmod -a && ldconfig", timeout=60)
        text = f"{exc.value} {exc.value!r} {exc.value.cmd}"
        assert SENTINEL_PASSWORD not in text
        assert str(exc.value) == (
            "`ssh root@10.0.0.5 depmod -a && ldconfig` timed out after 60s"
        )
        assert exc.value.timeout == 60

    def test_timeout_message_shortens_a_long_script(self) -> None:
        err = vm_net.SshTimeout("10.0.0.5", "x " * 500, 5)
        assert len(str(err)) < 160

    def test_password_still_reaches_sshpass(self) -> None:
        """sshpass -e reads SSHPASS from the environment it inherits."""
        argv = vm_net.sshpass_ssh_argv("10.0.0.5", "true")
        r = subprocess.run(
            ["sh", "-c", 'printf %s "$SSHPASS"'],
            capture_output=True,
            text=True,
            check=True,
        )
        assert argv[1] == "-e"
        assert r.stdout == SENTINEL_PASSWORD


# ── run_ssh command structure ────────────────────────────


class TestRunSsh:
    """run_ssh passes the right sshpass/ssh args and respects timeout."""

    def test_includes_sshpass_and_options(self) -> None:
        captured: list[str] = []

        def fake_run(cmd, timeout=None, **kw):
            captured.extend(cmd)
            r = MagicMock()
            r.returncode = 0
            return r

        with patch("ltvm_pkg.vm_net.run", side_effect=fake_run):
            vm_net.run_ssh("10.0.0.5", "ls /tmp", timeout=30)
        assert captured[0] == "sshpass"
        assert "ssh" in captured
        assert "root@10.0.0.5" in captured
        assert "ls /tmp" in captured
        # Options we care about
        joined = " ".join(captured)
        assert "StrictHostKeyChecking=no" in joined
        assert "UserKnownHostsFile=/dev/null" in joined
        assert "ConnectTimeout=5" in joined

    def test_timeout_forwarded(self) -> None:
        seen = {}

        def fake_run(cmd, timeout=None, **kw):
            seen["timeout"] = timeout
            r = MagicMock()
            r.returncode = 0
            return r

        with patch("ltvm_pkg.vm_net.run", side_effect=fake_run):
            vm_net.run_ssh("10.0.0.5", "whoami", timeout=42)
        assert seen["timeout"] == 42

    def test_stream_writes_output_as_the_command_runs(
        self, tmp_path: Path
    ) -> None:
        """With stream=, stdout goes to that file and stderr to ours,
        neither captured: llmount.sh's progress used to arrive in one
        block when it finished."""
        out = tmp_path / "out"
        with (
            patch.object(
                vm_net,
                "sshpass_ssh_argv",
                return_value=["sh", "-c", "echo progress"],
            ),
            out.open("w") as f,
        ):
            r = vm_net.run_ssh("10.0.0.5", "llmount", stream=f)
        assert r.returncode == 0
        assert r.stdout is None
        assert r.stderr is None
        assert out.read_text() == "progress\n"

    def test_stream_flushes_our_own_output_first(self) -> None:
        """Python's buffered prints must precede the child's output."""
        flushed: list[str] = []
        stream = MagicMock()
        with (
            patch("ltvm_pkg.vm_net.run") as run,
            patch.object(vm_net.sys, "stdout") as out,
            patch.object(vm_net.sys, "stderr") as err,
        ):
            out.flush.side_effect = lambda: flushed.append("stdout")
            err.flush.side_effect = lambda: flushed.append("stderr")
            run.side_effect = lambda *a, **k: (
                flushed.append("run") or (subprocess.CompletedProcess([], 0))
            )
            vm_net.run_ssh("10.0.0.5", "llmount", stream=stream)
        assert flushed == ["stdout", "stderr", "run"]
        kwargs = run.call_args.kwargs
        assert kwargs["capture_output"] is False
        assert kwargs["stdout"] is stream

    def test_a_streamed_command_is_retried_until_it_gets_in(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capfd: pytest.CaptureFixture[str],
    ) -> None:
        """Only a captured one was: ssh's message was not seen, and `vm
        exec` took a refused connection for a guest that had crashed."""
        sshd_up = tmp_path / "up"
        ssh = (
            f"[ -e {sshd_up} ] && {{ echo out; echo of the guest >&2; "
            'echo "Connection closed" >"$1"; exit 255; }; '
            f'touch {sshd_up}; echo "ssh: connect to host x: refused" >"$1"; '
            "exit 255"
        )

        def argv(ip: str, command: str, *, extra_opts: list[str]) -> list[str]:
            assert extra_opts[-2] == "-E"
            return ["sh", "-c", ssh, "ssh", extra_opts[-1]]

        monkeypatch.setattr(vm_net, "sshpass_ssh_argv", argv)
        monkeypatch.setattr(vm_net.time, "sleep", lambda s: None)
        with (tmp_path / "out").open("w") as f:
            r = vm_net.run_ssh("10.0.0.5", "x", stream=f)
        assert r.returncode == 255 and r.stderr == "Connection closed\n"
        assert (tmp_path / "out").read_text() == "out\n"
        err = capfd.readouterr().err
        assert "refused; retrying in 2s" in err and "of the guest" in err
        assert err.endswith("Connection closed\n")

    def test_retries_a_connection_that_never_got_in(self) -> None:
        """Regression: cluster deploy lost two of four nodes booted
        together to "Connection timed out during banner exchange"."""
        results = [
            subprocess.CompletedProcess(
                [], 255, "", "Connection timed out during banner exchange\n"
            ),
            subprocess.CompletedProcess(
                [],
                255,
                "",
                "ssh: connect to host 10.0.0.5 port 22: Connection refused\n",
            ),
            subprocess.CompletedProcess([], 0, "ok\n", ""),
        ]
        sleeps: list[float] = []
        with (
            patch("ltvm_pkg.vm_net.run", side_effect=results) as run,
            patch.object(vm_net.time, "sleep", sleeps.append),
        ):
            r = vm_net.run_ssh("10.0.0.5", "depmod -a")
        assert r.returncode == 0
        assert run.call_count == 3
        assert sleeps == list(vm_net.SSH_CONNECT_RETRY_DELAYS[:2])

    def test_stdin_is_sent_again_with_a_retry(self) -> None:
        """Regression: the steps of a cluster deploy that send text had
        their own ssh, which gave up at a slow sshd."""
        slow = subprocess.CompletedProcess(
            [], 255, "", "Connection timed out during banner exchange\n"
        )
        done = subprocess.CompletedProcess([], 0, "", "")
        with (
            patch("ltvm_pkg.vm_net.run", side_effect=[slow, done]) as run,
            patch.object(vm_net.time, "sleep"),
        ):
            r = vm_net.run_ssh("10.0.0.5", "cat > /f", stdin="text")
        assert r is done
        assert [c.kwargs["input"] for c in run.call_args_list] == ["text"] * 2

    def test_stdin_goes_to_an_open_session(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        session = MagicMock()
        session.lost.return_value = False
        monkeypatch.setitem(vm_net.SESSIONS, "10.0.0.5", session)
        r = vm_net.run_ssh("10.0.0.5", "cat > /f", 30, stdin="text")
        assert r is session.run.return_value
        session.run.assert_called_once_with("cat > /f", 30, stdin="text")

    def test_output_that_is_not_utf8(self) -> None:
        argv = ["sh", "-c", "printf 'a\\377b'"]
        with patch.object(vm_net, "sshpass_ssh_argv", return_value=argv):
            assert vm_net.run_ssh("10.0.0.5", "dmesg").stdout == "a\ufffdb"

    @pytest.mark.skipif(not shutil.which("ssh"), reason="asks ssh itself")
    @pytest.mark.host_tools("ssh")
    def test_a_command_is_not_an_option_of_ssh(self) -> None:
        """`cluster exec c oss --json 'lctl dl'` printed ssh's usage."""
        argv = vm_net.sshpass_ssh_argv("10.0.0.5", "--json 'lctl dl'")
        ssh = argv[argv.index("ssh") :]
        r = subprocess.run(["ssh", "-G", *ssh[1:]], capture_output=True)
        assert r.returncode == 0, r.stderr

    def test_no_other_function_runs_ssh_and_waits(self) -> None:
        """Seven did, each without some of: the limit on a login, the one
        on a dead guest, and the retry."""
        why = {
            # the output goes straight to a file, and can be gigabytes
            "suite_capture.py:_ssh_to_file",
            # stops when a node crashes
            "lustre_mount.py:run",
        }
        package = Path(vm_net.__file__).parent
        found = set()
        for f in package.rglob("*.py"):
            for node in ast.walk(ast.parse(f.read_text())):
                if not isinstance(
                    node, (ast.FunctionDef, ast.AsyncFunctionDef)
                ):
                    continue
                calls = {
                    getattr(c.func, "attr", getattr(c.func, "id", ""))
                    for c in ast.walk(node)
                    if isinstance(c, ast.Call)
                }
                if {"sshpass_ssh_argv", "run"} <= calls:
                    found.add(f"{f.relative_to(package)}:{node.name}")
        ours = {"vm_net.py:run_ssh", "vm_net.py:once"}
        assert ours <= found
        assert found - ours <= why

    def test_a_failure_after_login_is_not_retried(self) -> None:
        """255 from the remote side, or a dropped session, may come
        after the command ran; running it twice is not safe."""
        for err in ("", "Connection to 10.0.0.5 closed by remote host.\n"):
            with (
                patch(
                    "ltvm_pkg.vm_net.run",
                    return_value=subprocess.CompletedProcess([], 255, "", err),
                ) as run,
                patch.object(vm_net.time, "sleep") as sleep,
            ):
                r = vm_net.run_ssh("10.0.0.5", "lctl dl")
            assert r.returncode == 255
            assert run.call_count == 1
            sleep.assert_not_called()

    def test_gives_up_after_the_retries(self) -> None:
        failed = subprocess.CompletedProcess(
            [], 255, "", "kex_exchange_identification: read: reset\n"
        )
        with (
            patch("ltvm_pkg.vm_net.run", return_value=failed) as run,
            patch.object(vm_net.time, "sleep"),
        ):
            r = vm_net.run_ssh("10.0.0.5", "true")
        assert r.returncode == 255
        assert run.call_count == 1 + len(vm_net.SSH_CONNECT_RETRY_DELAYS)

    def test_a_probe_can_skip_the_retries(self) -> None:
        failed = subprocess.CompletedProcess(
            [], 255, "", "ssh: connect to host 10.0.0.5 port 22: timed out\n"
        )
        with (
            patch("ltvm_pkg.vm_net.run", return_value=failed) as run,
            patch.object(vm_net.time, "sleep") as sleep,
        ):
            r = vm_net.run_ssh("10.0.0.5", "true", retry_connect=False)
        assert r.returncode == 255
        assert run.call_count == 1
        sleep.assert_not_called()

    def test_no_stream_captures(self) -> None:
        with patch.object(
            vm_net, "sshpass_ssh_argv", return_value=["sh", "-c", "echo hi"]
        ):
            r = vm_net.run_ssh("10.0.0.5", "whoami")
        assert r.stdout == "hi\n"


def test_fork_deploy_shares_only_its_source_connection(monkeypatch, tmp_path):
    source = VMInfo("vf1", "10.77.0.15", fork_ram="/ram", ssh_port=1234)
    other = VMInfo("vf2", "10.77.0.15", fork_ram="/ram2", ssh_port=1235)
    monkeypatch.setattr(
        VMInfo, "load", {source.name: source, other.name: other}.__getitem__
    )
    monkeypatch.setattr(vm_net.tempfile, "tempdir", str(tmp_path / ("a" * 108)))

    with vm_net.fork_source_ssh(source):
        opts = vm_net.ssh_endpoint(source.ssh_host)[1]
        assert "ControlMaster=auto" in opts
        assert any(o.startswith("ControlPath=/tmp/ltvm-ssh-") for o in opts)
        assert (
            "ControlMaster=auto" not in vm_net.ssh_endpoint(other.ssh_host)[1]
        )

    assert "ControlMaster=auto" not in vm_net.ssh_endpoint(source.ssh_host)[1]
    source.fork_mb = 512
    with vm_net.fork_source_ssh(source):
        assert (
            "ControlMaster=auto" not in vm_net.ssh_endpoint(source.ssh_host)[1]
        )


def test_initial_fork_ssh_probe_uses_short_timeout(monkeypatch):
    seen = []

    def ssh(ip, command, *, timeout, retry_connect, login):
        assert login  # an agent that answers says nothing of sshd
        seen.append(timeout)
        return subprocess.CompletedProcess([], 0)

    monkeypatch.setattr(vm_net, "run_ssh", ssh)
    vm_net.wait_for_ssh("ltvm-fork/vf1")
    vm_net.wait_for_ssh("192.0.2.1")
    assert seen == [1, 5]
