"""The module that speeds up page faults in a 64K-page guest on a Mac.

QEMU keeps the page tables such a guest runs on (docs/HVF_64K.md).  With
pt64k/ltvm_pt64k.c in it the guest fills in most of their entries itself.
"""

from __future__ import annotations

import base64
import gzip
import hashlib
import subprocess
import sys
from pathlib import Path

from . import artifact_lock, guest_kmod
from .qemu_run import kernel_has_64k_pages
from .vm_net import run_ssh
from .vm_state import VMInfo, accel_for

SRC = Path(__file__).resolve().parents[1] / "pt64k"
FILES = ("Kbuild", "ltvm_pt64k.c")
CONF = "/etc/modules-load.d/ltvm-pt64k.conf"


def wanted(arch: str, kernel: str) -> bool:
    return accel_for(arch) == "hvf" and kernel_has_64k_pages(kernel)


def digest() -> str:
    """Of the module's source, for the key of a fork template."""
    sha = hashlib.sha256()
    for name in FILES:
        sha.update((SRC / name).read_bytes())
    return sha.hexdigest()


def _script(kver: str, module: bytes) -> str:
    """Install the module where every later boot loads it, and load it.

    One that is loaded already stays, even if it is an older one: the next
    boot replaces it.
    """
    ko = f"/lib/modules/{kver}/extra/ltvm_pt64k.ko"
    data = base64.b64encode(gzip.compress(module, mtime=0)).decode()
    return (
        f"mkdir -p {Path(ko).parent} && "
        f"echo {data} | base64 -d | gzip -d > {ko}.new && "
        f"if cmp -s {ko}.new {ko}; then rm {ko}.new; "
        f"else mv {ko}.new {ko} && depmod {kver}; fi && "
        f"echo ltvm_pt64k > {CONF} && modprobe ltvm_pt64k"
    )


def install(vm: VMInfo) -> None:
    """Best effort: without the module the guest works, but is slower."""
    if not wanted(vm.arch, vm.kernel):
        return
    try:
        with artifact_lock.using(Path(vm.kernel)):
            ko = guest_kmod.build(
                vm, SRC, FILES, "ltvm_pt64k", "the page fault module"
            )
        r = run_ssh(vm.ssh_host, _script(vm.kver, ko.read_bytes()), timeout=60)
        if r.returncode:
            why = (r.stderr or r.stdout or "").strip()
            if "No such device" in why:
                why = "its QEMU is too old for it; run ./ltvm install"
            raise RuntimeError(why)
    except (OSError, RuntimeError, subprocess.SubprocessError) as e:
        print(
            f"warning: '{vm.name}' runs without ltvm's page fault module, so "
            f"starting processes in it is slower: {e}",
            file=sys.stderr,
        )
