"""Save a mounted VM and start isolated workers from its RAM and disks."""

from __future__ import annotations

import base64
import contextlib
import errno
import hashlib
import json
import math
import os
import shutil
import socket
import subprocess
import sys
import time
from dataclasses import asdict, dataclass, replace
from pathlib import Path
from typing import Any

from . import mem_packing, mem_snapshot_qmp, qemu_run, suite_run
from .vm_net import _ip_alloc_lock
from .vm_state import QEMU_IMG, VMInfo
from .vm_state import _atomic_write as atomic_write

SOURCE_RAM = "LTVM_FORK_SOURCE_RAM"
DEPLOY_STAMP = "LTVM_FORK_DEPLOY_STAMP"
RAM = "guest.ram"
STATE = "devices.state"
ROOT = "root.qcow2"
MANIFEST = "manifest.json"
_TIMEOUT = 30
_GUEST = r"""
#!/bin/bash
set -euo pipefail
exec 3<>/dev/virtio-ports/org.ltvm.fork
service=sshd.service
if ! systemctl is-active --quiet "$service"; then
	service=ssh.service
fi
ssh_socket=
if systemctl is-active --quiet ssh.socket; then
	ssh_socket=ssh.socket
	systemctl stop "$ssh_socket"
fi
start_ssh() {
	if [[ -n $ssh_socket ]]; then
		systemctl start "$ssh_socket"
	fi
	systemctl start "$service"
}
systemctl stop "$service"
sync
printf 'QUIESCED\n' >&3
while ! read -r name address mac entropy <&3; do sleep 0.1; done
if [[ $name == abort ]]; then
	start_ssh
	printf 'RESUMED\n' >&3
	exit
fi
trap 'printf "ERROR\n" >&3' ERR

python3 - "$entropy" <<'PY'
import base64
import fcntl
import os
import struct
import sys

seed = base64.b64decode(sys.argv[1], validate=True)
assert len(seed) == 64
with open('/dev/random', 'wb', buffering=0) as device:
    fcntl.ioctl(device, 0x40085203, struct.pack('ii', len(seed) * 8, len(seed)) + seed)
    fcntl.ioctl(device, 0x5207)
fd = os.open('/var/lib/systemd/random-seed', os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
with os.fdopen(fd, 'wb') as saved:
    saved.write(os.getrandom(512))
PY
hostnamectl set-hostname "$name"
sed -i '/^10\.77\.0\.15[[:space:]]/d' /etc/hosts
printf '10.77.0.15 %s\n' "$name" >> /etc/hosts
if ! ip link set dev eth0 address "$mac"; then
	ip link set dev eth0 down
	ip link set dev eth0 address "$mac"
	ip link set dev eth0 up
fi
ip address add "$address/24" dev eth0
rm -f /etc/ssh/ssh_host_*key /etc/ssh/ssh_host_*key.pub
ssh-keygen -q -A
start_ssh
printf 'HOSTKEY ' >&3
cat /etc/ssh/ssh_host_ed25519_key.pub >&3
printf 'READY\n' >&3
""".lstrip()


def file_id(path: Path) -> list[Any]:
    st = path.stat()
    return [
        str(path.resolve()),
        st.st_dev,
        st.st_ino,
        st.st_size,
        st.st_mtime_ns,
    ]


def staging_id(staging: Path) -> str:
    """Identify the staged build that the normal deploy will stream."""
    digest = hashlib.sha256()
    for path in sorted(staging.rglob("*")):
        if path.is_symlink():
            mark: Any = os.readlink(path)
        elif path.is_file():
            st = path.stat()
            mark = [
                st.st_dev,
                st.st_ino,
                st.st_size,
                st.st_mode,
                st.st_mtime_ns,
                st.st_ctime_ns,
            ]
        else:
            continue
        digest.update(
            json.dumps([str(path.relative_to(staging)), mark]).encode()
        )
    return digest.hexdigest()


def _qemu_img(*args: str) -> None:
    r = subprocess.run(
        [QEMU_IMG, *args], capture_output=True, text=True, timeout=120
    )
    if r.returncode:
        raise RuntimeError(r.stderr.strip() or f"qemu-img {args[0]} failed")


def _ignore_shared(vm: VMInfo) -> None:
    mem_snapshot_qmp.default_qmp(
        vm,
        "migrate-set-capabilities",
        {"capabilities": [{"capability": "x-ignore-shared", "state": True}]},
    )


def _identity_socket(vm: VMInfo) -> socket.socket:
    sock = socket.socket(socket.AF_UNIX)
    try:
        sock.settimeout(_TIMEOUT)
        sock.connect(str(vm.identity_path))
        return sock
    except BaseException:
        sock.close()
        raise


def _quiesce(vm: VMInfo) -> None:
    with _identity_socket(vm) as sock, sock.makefile("rb") as stream:
        r = suite_run._ssh(
            vm.name,
            "umask 077; cat > /run/ltvm-fork.sh && "
            "systemd-run --quiet --no-block --unit=ltvm-fork "
            "/bin/bash /run/ltvm-fork.sh",
            stdin=_GUEST,
        )
        if r.returncode or stream.readline(128) != b"QUIESCED\n":
            raise RuntimeError(
                f"could not quiesce {vm.name}: {r.stderr.strip()}"
            )


def _identify(vm: VMInfo) -> None:
    seed = base64.b64encode(os.urandom(64)).decode("ascii")
    with _identity_socket(vm) as sock, sock.makefile("rb") as stream:
        sock.sendall(f"{vm.name} {vm.ip} {vm.mac} {seed}\n".encode())
        key = stream.readline(256).decode("ascii").split()
        if len(key) < 3 or key[:2] != ["HOSTKEY", "ssh-ed25519"]:
            raise RuntimeError(f"{vm.name} did not supply its SSH host key")
        if stream.readline(128) != b"READY\n":
            raise RuntimeError(f"{vm.name} did not finish setting its identity")
    atomic_write(
        vm.fork_key_path, f"{vm.name} {' '.join(key[1:3])}\n", mode=0o600
    )


def _unquiesce(vm: VMInfo) -> None:
    with _identity_socket(vm) as sock, sock.makefile("rb") as stream:
        sock.settimeout(2)
        sock.sendall(b"abort\n")
        if stream.readline(128) == b"QUIESCED\n":
            stream.readline(128)


def _disk(index: int) -> str:
    return f"disk{index}.raw"


def _freeze_disks(vm: VMInfo, partial: Path, final: Path) -> None:
    base = partial / "base.ext4"
    try:
        os.link(vm.image, base)
    except OSError as e:
        if e.errno not in (errno.EXDEV, errno.EPERM, errno.EACCES):
            raise
        subprocess.run(
            ["cp", "--sparse=always", "--reflink=auto", vm.image, str(base)],
            check=True,
            timeout=120,
        )
    _copy_disk(vm.overlay_path, partial / ROOT, reflink="auto")
    _qemu_img(
        "rebase",
        "-u",
        "-f",
        "qcow2",
        "-F",
        "raw",
        "-b",
        str(final / base.name),
        str(partial / ROOT),
    )
    for i, disk in enumerate(vm.disk_paths(), 1):
        _copy_disk(disk, partial / _disk(i), reflink="auto")
    for path in partial.iterdir():
        if path != base or base.stat().st_nlink == 1:
            path.chmod(0o400)


def _copy_disk(source: Path, dest: Path, *, reflink: str) -> None:
    r = subprocess.run(
        [
            "cp",
            "--sparse=always",
            f"--reflink={reflink}",
            str(source),
            str(dest),
        ],
        capture_output=True,
        text=True,
        timeout=120,
    )
    if r.returncode:
        raise RuntimeError(f"could not copy {source}: {r.stderr.strip()}")


def _check_layout(vm: VMInfo) -> None:
    if vm.ost_pi or vm.nvme_paths():
        raise ValueError(f"{vm.name}: NVMe disks cannot be forked")


@dataclass
class Template:
    path: Path
    vm: VMInfo
    working_mb: int
    seconds: float
    key: dict[str, Any]
    references: int = 0

    @classmethod
    def load(cls, path: Path) -> Template:
        saved = json.loads((path / MANIFEST).read_text())
        return cls(
            path,
            VMInfo(**saved["vm"]),
            saved["working_mb"],
            saved["seconds"],
            saved["key"],
        )

    def measure_worker(self, vm: VMInfo) -> None:
        held = mem_packing.pss_mb(vm.pid)
        if held:
            # The first measured worker is mounted and idle. Allow it
            # to double its working set as the suite faults in pages.
            self.working_mb = min(vm.mem, 2 * held)
            vm._update_fields({"FORK_MB": str(self.working_mb)})
            vm.fork_mb = self.working_mb

    def launch(self, name: str, wait: int) -> VMInfo:
        _check_layout(self.vm)
        disk = self.path / ROOT
        st = disk.stat()
        mac = bytes([2]) + os.urandom(5)
        vm = replace(
            self.vm,
            name=name,
            pid=0,
            ssh_port=0,
            ip=f"10.77.0.{16 + mac[-1] % 230}",
            mac=mac.hex(":"),
            image_id=f"{st.st_size}:{st.st_mtime_ns}",
            created=int(time.time()),
            last_boot=0,
            pin_cpus="",
            l3_cpus="",
            fork_ram=str(self.path / RAM),
            fork_mb=self.working_mb,
        )
        with _ip_alloc_lock():
            if (
                vm.info_path.exists()
                or vm.overlay_path.exists()
                or any(p.exists() for p in vm.disk_paths())
            ):
                raise FileExistsError(f"VM artifacts already exist for {name}")
            # The usual destroy path finds any partially created disks.
            vm.save()
        _overlay(vm.overlay_path, disk, "qcow2")
        for i, disk in enumerate(vm.disk_paths(), 1):
            _overlay(disk, self.path / _disk(i), "raw")
        qemu_run.launch_qemu(vm, wait_seconds=wait, incoming=True)
        _ignore_shared(vm)
        mem_snapshot_qmp.load_ram(
            vm,
            self.path / STATE,
            mapped_ram=False,
            timeout=_TIMEOUT,
            alive=lambda: qemu_run.is_running(vm),
        )
        mem_snapshot_qmp.default_qmp(vm, "cont")
        _identify(vm)
        return vm


def _overlay(path: Path, backing: Path, fmt: str) -> None:
    _qemu_img(
        "create", "-q", "-f", "qcow2", "-F", fmt, "-b", str(backing), str(path)
    )


def freeze(
    vm: VMInfo,
    partial: Path,
    final: Path,
    key: dict[str, Any],
    mount_base: str,
    started: float,
    boot_args: str = "",
) -> Template:
    published = False
    try:
        _check_layout(vm)
        _quiesce(vm)
        mem_snapshot_qmp.pause_all([vm])
        held = mem_packing.pss_mb(vm.pid) or vm.mem
        working_mb = min(vm.mem, math.ceil(held * 1.25))
        _ignore_shared(vm)
        mem_snapshot_qmp.save_ram(
            vm, partial / STATE, mapped_ram=False, timeout=_TIMEOUT
        )
        _freeze_disks(vm, partial, final)
        elapsed = round(time.monotonic() - started, 3)
        manifest = {
            "key": key,
            "boot_args": boot_args,
            "vm": asdict(vm),
            "working_mb": working_mb,
            "mount_base": mount_base,
            "seconds": elapsed,
            "files": sorted(p.name for p in partial.iterdir()),
        }
        (partial / MANIFEST).write_text(json.dumps(manifest, indent=2) + "\n")
        (partial / MANIFEST).chmod(0o400)
        partial.rename(final)
        published = True
        qemu_run.kill_qemu(vm)
    except BaseException:
        try:
            if qemu_run.is_running(vm):
                try:
                    mem_snapshot_qmp.resume_all([vm])
                finally:
                    _unquiesce(vm)
        except (OSError, RuntimeError) as error:
            print(f"could not resume the fork source: {error}", file=sys.stderr)
        finally:
            shutil.rmtree(final if published else partial, ignore_errors=True)
        raise
    return Template(final, vm, working_mb, elapsed, key)


def collect_unused(root: Path, keep: set[Path]) -> None:
    """Remove only templates with no VM or queue holding a reference."""
    if not root.is_dir():
        return
    for path in root.iterdir():
        if path.is_dir() and path not in keep:
            shutil.rmtree(path)
    with contextlib.suppress(OSError):
        root.rmdir()
