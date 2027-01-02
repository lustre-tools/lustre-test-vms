"""A VM "v" that has nothing but a cfg/local.sh, for the tests of what a
deploy and a mount do to that file: the shell that they send is run here,
against one in the test's own directory."""

from __future__ import annotations

import shlex
import subprocess
from pathlib import Path
from typing import Any

import pytest

from ltvm_pkg import (
    deploy,
    lustre_deploy,
    lustre_mount,
    suite_run,
    vm_cluster,
)
from ltvm_pkg.local_sh import LNET_PROBE
from ltvm_pkg.vm_state import ClusterInfo, VMInfo, load_nodes
from tests.fake_guests import command
from tests.test_cluster_deploy_steps import Host

LIB = "/usr/lib64/lustre"
# The lines of the stock file that matter here.
STOCK = (
    "MDSCOUNT=${MDSCOUNT:-1}\nOSTCOUNT=${OSTCOUNT:-2}\n"
    "FSTYPE=${FSTYPE:-ldiskfs}\nNETTYPE=${NETTYPE:-tcp}\n"
    "MGSNID=${MGSNID:-vm@$NETTYPE}\n"
    "FORCE_LARGE_NID=${FORCE_LARGE_NID:-false}\n"
)
ETH0 = "2: eth0    inet 10.0.0.9/24 brd 10.0.0.255 scope global\n"
READ_LOCAL_SH = deploy.read_local_sh
PROBE_MGS_LNET = vm_cluster.probe_mgs_lnet
WRITE_CLUSTER_LOCAL_SH = vm_cluster._write_cluster_local_sh


class GuestCfg:
    """Its root is where `ltvm` keeps its records too."""

    def __init__(self, root: Path, mp: pytest.MonkeyPatch, **vm: Any) -> None:
        self.host = Host(root, mp)
        given = {"mdt_disks": 1, "ost_disks": 2, "disk_size": 500 << 20}
        self.host.vm("v", **{**given, **vm})
        (root / "zfs-rocky9").mkdir()
        self.root = root
        self.cfg = root / LIB[1:] / "tests/cfg/local.sh"
        self.cfg.parent.mkdir(parents=True)
        self.files = root / "ost-files"
        # What the guest says of its lnet.conf and its addresses.
        self.net = f"\n--\n{ETH0}"
        self.sent: list[str] = []
        for module in (deploy, lustre_mount, vm_cluster):
            mp.setattr(module, "run_ssh", self.run_ssh)
        mp.setattr(deploy, "_stream_tree", self._copy)
        mp.setattr(deploy, "verify_deployed_modules", lambda *a: None)
        mp.setattr(deploy, "require_zfs_modules", lambda *a: None)
        mp.setattr(lustre_deploy, "deploy_to_vm", deploy.deploy_to_vm)
        # conftest stubs the one and Host the other.
        mp.setattr(lustre_deploy, "read_local_sh", READ_LOCAL_SH)
        mp.setattr(vm_cluster, "probe_mgs_lnet", PROBE_MGS_LNET)
        mp.setattr(
            vm_cluster, "_write_cluster_local_sh", WRITE_CLUSTER_LOCAL_SH
        )
        # The host's free space must not decide these tests.
        mp.setattr(deploy, "OST_FILE_RESERVE_KB", 0)
        mp.setattr(deploy, "OST_FILE_MIN_KB", 1024)

    @property
    def vm(self) -> VMInfo:
        return VMInfo.load("v")

    def _copy(self, *_a: Any, **_kw: Any) -> None:
        self.cfg.write_text(STOCK)

    def run_ssh(
        self, ip: str, script: str, timeout: float = 30, **kw: Any
    ) -> subprocess.CompletedProcess[str]:
        """Run what names the file or the OSTs' files, and only that: the
        rest of a deploy is about modules."""
        self.sent.append(script)
        out = ""
        if script == LNET_PROBE:
            assert ip == self.vm.ssh_host
            out = self.net
        elif "cfg/local.sh" in script or deploy.OST_FILE_DIR in script:
            return self._run(script)
        return subprocess.CompletedProcess([], 0, out, "")

    def _run(self, script: str) -> subprocess.CompletedProcess[str]:
        for there, here in (
            (LNET_PROBE, f"printf %s {shlex.quote(self.net)}"),
            (suite_run.active_run_check(), ""),
            (deploy.OST_FILE_DIR, str(self.files)),
            (LIB, str(self.root / LIB[1:])),
            ("/sys/module", str(self.root / "module")),
            ("/proc/mounts", "/dev/null"),
        ):
            script = script.replace(there, here)
        assert "rmmod" not in script and "umount" not in script
        return subprocess.run(
            ["bash", "-c", script], capture_output=True, text=True
        )

    def source(self, *names: str, **env: str) -> str:
        """What a shell that reads the file, with *env*, has in them."""
        words = " ".join(f'"${{{name}-}}"' for name in names)
        return subprocess.run(
            ["bash", "-c", f". {self.cfg}; echo {words}"],
            capture_output=True,
            text=True,
            check=True,
            env={"PATH": "/usr/bin:/bin", **env},
        ).stdout.strip()

    def edit(self, old: str, new: str) -> None:
        text = self.cfg.read_text()
        assert old in text
        self.cfg.write_text(text.replace(old, new))

    def send(self, **own: Any) -> dict[str, Any]:
        """deploy_to_vm(), which is the half of a deploy in the guest."""
        staging = self.root / "staging"
        staging.mkdir(exist_ok=True)
        return deploy.deploy_to_vm(self.vm, staging, **own)

    def deploy(self, *options: str) -> dict[str, Any]:
        """`ltvm deploy-lustre`, and the settings on record after it."""
        assert self.ltvm_deploy(*options) == 0
        return load_nodes("v").settings()

    def ltvm_deploy(self, *options: str) -> int:
        tree = ("--lustre-tree", str(self.host.tree))
        return command("deploy-lustre", "v", *tree, *options)

    def look(self, name: str = "v") -> lustre_mount._Found:
        """What `llmount` asks before it mounts."""
        c = load_nodes(name)
        return lustre_mount._look(c, c.local_node(), "rhel")

    def cluster(self, **settings: Any) -> ClusterInfo:
        """The record of a cluster "c" that "v" is the only node of."""
        node = {
            "name": "v",
            "ip": self.vm.ip,
            "roles": ["mgs", "mds", "oss", "client"],
            "mdt_disks": 1,
            "ost_disks": 2,
        }
        c = ClusterInfo("c", [node], **settings)
        c.save()
        return c

    def deploy_cluster(self, *options: str) -> dict[str, Any]:
        """`ltvm cluster deploy`, and the settings on record after it."""
        tree = ("--lustre-tree", str(self.host.tree))
        assert command("cluster", "deploy", "c", *tree, *options) == 0
        return ClusterInfo.load("c").settings()
