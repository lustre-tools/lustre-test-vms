"""Save a mounted VM and start isolated workers from its RAM and disks."""

from __future__ import annotations

import base64
import contextlib
import ctypes
import errno
import fcntl
import functools
import hashlib
import json
import math
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import uuid
from collections.abc import Callable, Iterator
from dataclasses import asdict, dataclass, replace
from pathlib import Path
from typing import Any

from . import (
    disk_floor,
    fork_net,
    guest_reclaim,
    host_dump,
    host_map_count,
    mem_packing,
    mem_pool,
    mem_snapshot_qmp,
    qemu_run,
    suite_run,
    vm_claim,
    vm_launch,
    vm_state,
    whpx_state,
)
from .host_setup import is_macos
from .nic_spec import NicSpec
from .vm_net import _ip_alloc_lock
from .vm_state import QEMU_IMG, ClusterInfo, VMInfo
from .vm_state import _atomic_write as atomic_write

SOURCE_NODES = "LTVM_FORK_SOURCE_NODES"
DEPLOY_STAMP = "LTVM_FORK_DEPLOY_STAMP"
RAM = "guest.ram"
STATE = "devices.state"
ROOT = "root.qcow2"
MANIFEST = "manifest.json"
_BUDGETS = "working-set.json"
_TIMEOUT = 30
MFD_CLOEXEC = 1
PR_SET_DUMPABLE = 4
_CLOCK = """
import sys
import time
from pathlib import Path

behind_ns = int(sys.argv[1])
ping_was = sys.argv[2]
ping = Path('/sys/fs/lustre/ping_interval')
floor = Path('/sys/module/ptlrpc/parameters/ldlm_enqueue_min')
multiplier = ping.with_name('evict_multiplier')


def restart_stats():
    # They print their age in wall time, which the step made longer than
    # the guest's uptime.
    for root in ('/sys/kernel/debug/lustre', '/proc/fs/lustre'):
        for path in Path(root).rglob('*stats'):
            try:
                if 'elapsed_time' in path.read_text():
                    path.write_text('clear')
            except (OSError, UnicodeDecodeError):
                pass


def step():
    if behind_ns > 0:
        # Python 3.6 has no clock_settime_ns.
        time.clock_settime(time.CLOCK_REALTIME, time.time() + behind_ns / 1e9)
        restart_stats()


if not ping_was:
    # The server gives late clients three ping intervals before it evicts.
    step()
else:
    # Lustre keeps export deadlines in wall time, and the first request
    # after a step can evict every other export. Newer servers fix the
    # deadline at each ping, so the pings must come before the step. With a
    # multiplier they work it out at each check, so the pings must follow it.
    at_check = multiplier.exists()
    limit = multiplier if at_check else floor
    was = limit.read_text()
    limit.write_text(str(max(behind_ns, 0) // 10**9 + 1 + int(was)))
    try:
        if at_check:
            step()
        time.sleep(2.2)
        if not at_check:
            step()
    finally:
        limit.write_text(was)
if ping_was:
    ping.write_text(ping_was)
""".lstrip()
# A cluster fork's nodes each have a management segment of their own, all
# with the same subnet.  Software that picks interfaces by subnet (Open MPI)
# takes it for a shared one and hangs, so route the peers' management
# addresses over the segment they do share.
_ROUTES = r"""
#!/bin/bash
sed -n 's/^10\.77\.0\.\([0-9]*\)[[:space:]].*/\1/p' /etc/hosts |
while read -r node; do
	[[ $(ip -4 -o addr show dev eth0) == *" 10.78.0.$node/"* ]] ||
		ip route replace "10.78.0.$node" via "10.77.0.$node" dev eth1
done
""".lstrip()
_PORT = "/dev/virtio-ports/org.ltvm.fork"

_GUEST = (
    r"""
#!/bin/bash
set -euo pipefail
exec 3<>/dev/virtio-ports/org.ltvm.fork
trap 'printf "ERROR\n" >&3' ERR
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
# Workers wait for every import to ping before they set the clock.
ping_param=/sys/fs/lustre/ping_interval
ping_was=
if [[ -e $ping_param ]]; then
	ping_was=$(< "$ping_param")
	echo 1 > "$ping_param"
	sleep "$((ping_was + 1))"
fi
if grep -q ' fc_ip=10\.78\.' /proc/cmdline; then
	cat > /usr/local/sbin/ltvm-fork-routes <<'EOF'
@ROUTES@EOF
	chmod 755 /usr/local/sbin/ltvm-fork-routes
	cat > /etc/systemd/system/ltvm-fork-routes.service <<'EOF'
[Unit]
After=rc-local.service
[Service]
Type=oneshot
ExecStart=/usr/local/sbin/ltvm-fork-routes
[Install]
WantedBy=multi-user.target
EOF
	systemctl enable --quiet --now ltvm-fork-routes.service
fi
gateway=${1:-}
if [[ -n $gateway ]]; then
	# Wait for the host to close SSH before taking its link down.
	read -r ready <&3
	[[ $ready == disconnect ]]
	prefix=$2
	old_ip=$3
	if systemctl is-active --quiet NetworkManager; then
		nmcli device set eth0 managed no
	fi
	ip link set eth0 down
	ip addr flush dev eth0
fi
sync
printf 'QUIESCED\n' >&3
while ! read -r name address mac entropy host_ns <&3; do sleep 0.1; done
if [[ $name == abort ]]; then
	if [[ -n $ping_was ]]; then
		echo "$ping_was" > "$ping_param"
	fi
	start_ssh
	printf 'RESUMED\n' >&3
	exit
fi
python3 - "$((host_ns - $(date +%s%N)))" "$ping_was" <<'PY' &
@CLOCK@PY
clock=$!
# A session saved open has lost its peer, and would hold off time warp.
pkill -KILL -x 'sshd(-session|-auth)?' || true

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
if [[ $name != - ]]; then
	hostnamectl set-hostname "$name"
	if [[ -n $gateway ]]; then
		awk -v old="$old_ip" '$1 != old' /etc/hosts >/run/ltvm-hosts
		cat /run/ltvm-hosts >/etc/hosts
	else
		sed -i '/^10\.77\.0\.15[[:space:]]/d' /etc/hosts
	fi
	printf '%s %s\n' "$address" "$name" >> /etc/hosts
	if ! ip link set dev eth0 address "$mac"; then
		ip link set dev eth0 down
		ip link set dev eth0 address "$mac"
		ip link set dev eth0 up
	fi
	if [[ -n $gateway ]]; then
		ip addr add "$address/$prefix" dev eth0
		ip link set eth0 up
		ip route replace default via "$gateway"
	else
		# Refresh the Slirp ARP entry restored with the template MAC.
		ip neigh flush to 10.77.0.2 dev eth0
		ping -c 1 -W 1 -I eth0 10.77.0.2 >/dev/null || true
		ip neigh show to 10.77.0.2 dev eth0 | grep -q ' lladdr '
	fi
fi
rm -f /etc/ssh/ssh_host_*key /etc/ssh/ssh_host_*key.pub
ssh-keygen -q -A
# A power cut must not lose the key the host is about to pin.
sync -f /etc
wait "$clock"
start_ssh
printf 'HOSTKEY ' >&3
cat /etc/ssh/ssh_host_ed25519_key.pub >&3
printf 'READY\n' >&3
""".lstrip()
    .replace("@CLOCK@", _CLOCK)
    .replace("@ROUTES@", _ROUTES)
)


def guest_script_id() -> str:
    """Identify what a guest runs as it is saved, and goes on in a fork."""
    return hashlib.sha256(_GUEST.encode()).hexdigest()


CHECKOUT = Path(__file__).resolve().parent.parent
CPUINFO = Path("/proc/cpuinfo")
# What `-cpu host` shows a guest. Clock speeds in cpuinfo vary by the read.
_CPU_FIELDS = {
    "vendor_id",
    "cpu family",
    "model",
    "model name",
    "stepping",
    "microcode",
    "flags",
    # arm64's names
    "CPU implementer",
    "CPU architecture",
    "CPU variant",
    "CPU part",
    "CPU revision",
    "Features",
}


@functools.cache
def code_id(checkout: Path) -> str:
    """Identify the ltvm code and guest files of *checkout*, "" if gone."""
    package = checkout / "ltvm_pkg"
    if not package.is_dir():
        return ""
    digest = hashlib.sha256()
    for path in [checkout / "ltvm", *sorted(package.rglob("*"))]:
        name = path.relative_to(checkout)
        # A git hook rewrites _build_info.py at every commit, and Finder a
        # .DS_Store whenever it likes.
        if (
            "__pycache__" in name.parts
            or name.name == ".DS_Store"
            or name.name == "_build_info.py"
            or not path.is_file()
        ):
            continue
        content = hashlib.sha256(path.read_bytes()).hexdigest()
        digest.update(f"{name}\0{content}\n".encode())
    return digest.hexdigest()


def _cpu_id() -> dict[str, str]:
    if is_macos():
        try:
            r = subprocess.run(
                [
                    "sysctl",
                    "machdep.cpu.brand_string",
                    "hw.model",
                    "hw.optional",
                ],
                capture_output=True,
                text=True,
                timeout=10,
            )
        except subprocess.TimeoutExpired as e:
            raise OSError(str(e)) from e
        pairs = (line.partition(":") for line in r.stdout.splitlines())
        return {name: value.strip() for name, _, value in pairs}
    try:
        first = CPUINFO.read_text().split("\n\n", 1)[0]
    except OSError:
        return {}
    pairs = (line.partition(":") for line in first.splitlines())
    fields = {name.strip(): value.strip() for name, _, value in pairs}
    return {k: v for k, v in fields.items() if k in _CPU_FIELDS}


def host_inputs() -> dict[str, Any]:
    """What a template takes from ltvm and the host, for its key."""
    host = os.uname()
    return {
        "code": [str(CHECKOUT), code_id(CHECKOUT)],
        "kernel": [host.release, host.version],
        "cpu": _cpu_id(),
        # The settings of /etc/ltvm.conf that reach a forked guest.
        "site": {
            "kdump": host_dump.site_kdump(),
            "tick": qemu_run.periodic_tick(),
            "guest_reclaim": guest_reclaim.site_default(),
            "disk_cache": vm_state.default_disk_cache(),
        },
    }


def host_changed(saved: dict[str, Any]) -> bool:
    """Whether no queue on this host can match *saved* any more.  Another
    checkout's templates stay while that checkout has the same code."""
    checkout, code = saved["code"]
    return code_id(Path(checkout)) != code or any(
        saved[k] != v for k, v in host_inputs().items() if k != "code"
    )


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
    marks: list[tuple[list[str], Any]] = []
    dirs = [""]
    while dirs:
        below = dirs.pop()
        with os.scandir(f"{staging}/{below}") as entries:
            for entry in entries:
                rel = below + entry.name
                if entry.is_symlink():
                    marks.append((rel.split("/"), os.readlink(entry.path)))
                elif entry.is_dir():
                    dirs.append(rel + "/")
                elif entry.is_file():
                    marks.append((rel.split("/"), entry.stat()))
    for parts, mark in sorted(marks, key=lambda m: m[0]):
        if isinstance(mark, os.stat_result):
            st = mark
            mark = [
                st.st_dev,
                st.st_ino,
                st.st_size,
                st.st_mode,
                st.st_mtime_ns,
                st.st_ctime_ns,
            ]
        digest.update(json.dumps(["/".join(parts), mark]).encode())
    return digest.hexdigest()


def _qemu_img(*args: str) -> None:
    r = subprocess.run(
        [QEMU_IMG, *args], capture_output=True, text=True, timeout=120
    )
    if r.returncode:
        raise RuntimeError(r.stderr.strip() or f"qemu-img {args[0]} failed")


def _ignore_shared(vm: VMInfo, enabled: bool = True) -> None:
    mem_snapshot_qmp.default_qmp(
        vm,
        "migrate-set-capabilities",
        {"capabilities": [{"capability": "x-ignore-shared", "state": enabled}]},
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


def seed_source_name(vm: VMInfo) -> None:
    # A restricted Slirp network has no DNS server.
    r = suite_run._ssh(
        vm.name,
        "cat >> /etc/hosts",
        stdin=f"\n{vm.ip} {vm.name}\n",
    )
    if r.returncode:
        raise RuntimeError(
            f"could not set hostname lookup on {vm.name}: {r.stderr.strip()}"
        )


# The test framework gives mkfs.lustre every address of `hostname -I` as a
# failover NID, the first one to be tried first.  Lustre does not listen on
# a cluster fork's management address, so a target would not be found again.
_HOSTNAME = r"""
#!/bin/bash
[[ $* == -I ]] || exec /usr/bin/hostname "$@"
/usr/bin/hostname -I | sed 's/10\.78\.0\.[0-9]* *//'
""".lstrip()


def hide_management_address(vm: VMInfo) -> None:
    r = suite_run._ssh(
        vm.name,
        "cat > /usr/local/bin/hostname && chmod 755 /usr/local/bin/hostname",
        stdin=_HOSTNAME,
    )
    if r.returncode:
        raise RuntimeError(
            f"could not install hostname on {vm.name}: {r.stderr.strip()}"
        )


def _quiesce(vm: VMInfo) -> str:
    args = ""
    if vm.cluster_fork:
        args = f" {vm_state.GATEWAY} {vm_state.PREFIX_LEN} {vm.ip}"
    with _identity_socket(vm) as sock, sock.makefile("rb") as stream:
        r = suite_run._ssh(
            vm.name,
            # sshd can be up before udev has made the port.
            f"udevadm settle --timeout=20 --exit-if-exists={_PORT}; "
            f"ls {_PORT} > /dev/null && "
            "umask 077 && cat /proc/cmdline && cat > /run/ltvm-fork.sh && "
            "systemd-run --quiet --no-block --unit=ltvm-fork "
            f"/bin/bash /run/ltvm-fork.sh{args}",
            stdin=_GUEST,
        )
        if vm.cluster_fork and not r.returncode:
            sock.sendall(b"disconnect\n")
        why = r.stderr.strip()
        if not r.returncode:
            try:
                said = stream.readline(128)
            except TimeoutError:
                why = f"it did not answer within {_TIMEOUT}s"
            else:
                if said == b"QUIESCED\n":
                    return r.stdout.strip()
                why = "a step failed in the guest"
        raise RuntimeError(f"could not quiesce {vm.name}: {why}")


def _identify(vm: VMInfo) -> None:
    seed = base64.b64encode(os.urandom(64)).decode("ascii")
    with _identity_socket(vm) as sock, sock.makefile("rb") as stream:
        name = "-" if vm.fork_network else vm.name
        sock.sendall(
            f"{name} {vm.ip} {vm.mac} {seed} {time.time_ns()}\n".encode()
        )
        key = stream.readline(256).decode("ascii").split()
        if len(key) < 3 or key[:2] != ["HOSTKEY", "ssh-ed25519"]:
            raise RuntimeError(f"{vm.name} did not supply its SSH host key")
        if stream.readline(128) != b"READY\n":
            raise RuntimeError(f"{vm.name} did not finish setting its identity")
    if vm.cluster_fork:
        return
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


_UNLINKABLE = (errno.EXDEV, errno.EPERM, errno.EACCES)


@functools.cache
def _can_link(image: Path, ident: str, cache: Path) -> bool:
    probe = cache / f".link-{uuid.uuid4().hex}"
    try:
        os.link(image, probe)
    except OSError as e:
        if e.errno not in _UNLINKABLE:
            raise
        return False
    probe.unlink()
    return True


def base_copy_bytes(image: Path, cache: Path) -> int:
    """The disk a new template in *cache* needs for a copy of *image*: 0
    when it can be linked, or another template already has the copy."""
    ident = template_id({"image": file_id(image)})
    if (cache / "bases" / ident).exists():
        return 0
    cache.mkdir(mode=0o700, parents=True, exist_ok=True)
    return (
        0 if _can_link(image, ident, cache) else disk_floor.allocated([image])
    )


def _freeze_base(image: str, base: Path) -> None:
    try:
        os.link(image, base)
        return
    except OSError as e:
        if e.errno not in _UNLINKABLE:
            raise
    source = Path(image)
    ident = file_id(source)
    with _base_store(base.parent.parent) as bases:
        cached = bases / template_id({"image": ident})
        if not cached.exists():
            with tempfile.TemporaryDirectory(prefix=".new-", dir=bases) as tmp:
                copy = Path(tmp) / "image"
                _copy_disk(source, copy, reflink="auto")
                if file_id(source) != ident:
                    raise RuntimeError(f"{source} changed during the copy")
                copy.chmod(0o400)
                copy.rename(cached)
        os.link(cached, base)


@contextlib.contextmanager
def _base_store(cache: Path) -> Iterator[Path]:
    bases = cache / "bases"
    bases.mkdir(exist_ok=True)
    with (bases / ".lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield bases


def expire_bases(cache: Path) -> None:
    if not (cache / "bases").is_dir():
        return
    with _base_store(cache) as bases:
        for image in bases.iterdir():
            if image.name.startswith(".new-") and image.is_dir():
                shutil.rmtree(image)
            elif (
                len(image.name) == 64
                and image.is_file()
                and image.stat().st_nlink == 1
            ):
                image.unlink()


def _freeze_disks(vm: VMInfo, partial: Path, base: Path) -> None:
    _copy_disk(vm.overlay_path, partial / ROOT, reflink="auto")
    _qemu_img(
        "rebase",
        "-u",
        "-f",
        "qcow2",
        "-F",
        "raw",
        "-b",
        str(base),
        str(partial / ROOT),
    )
    for i, disk in enumerate(vm.disk_paths(), 1):
        # A reflink would preserve the zero blocks allocated by formatting.
        _copy_disk(disk, partial / _disk(i), reflink="never")
    for path in partial.iterdir():
        path.chmod(0o400)


def _copy_disk(source: Path, dest: Path, *, reflink: str) -> None:
    # APFS clones a file for nothing, and cp copies where it cannot.
    how = ["-c"] if is_macos() else ["--sparse=always", f"--reflink={reflink}"]
    r = subprocess.run(
        ["cp", *how, str(source), str(dest)],
        capture_output=True,
        text=True,
        timeout=120,
    )
    if r.returncode:
        raise RuntimeError(f"could not copy {source}: {r.stderr.strip()}")


def free_zeros(path: Path) -> None:
    """Free the blocks of *path* that hold only zeros: of a guest's RAM,
    those are most.  QEMUs may have it mapped, and read the same."""
    if is_macos():
        return
    try:
        mode = path.stat().st_mode & 0o777
        path.chmod(0o600)
        try:
            subprocess.run(
                ["fallocate", "--dig-holes", str(path)],
                capture_output=True,
                timeout=120,
                check=True,
            )
        finally:
            path.chmod(mode)
    except (OSError, subprocess.SubprocessError) as e:
        print(f"The zeros in {path} stay on disk: {e}", file=sys.stderr)


def _check_layout(vm: VMInfo) -> None:
    if vm.backend:
        raise ValueError(f"{vm.name}: a WHPX VM cannot be forked")
    if vm.ost_pi or vm.nvme_paths():
        raise ValueError(f"{vm.name}: NVMe disks cannot be forked")


def _budget(vm: VMInfo, nodes: int) -> int:
    """What a fork of the template *vm* is expected to hold, in MiB,
    until its first worker is measured."""
    mb = math.ceil((mem_packing.pss_mb(vm.pid) or vm.mem) * 1.25)
    if is_macos():
        # An idle template there holds less than its suites will, and
        # no worker is measured (measure_workers).
        kind = mem_pool.NODE if nodes > 1 else mem_pool.SINGLE
        share, _ = mem_pool.prior(kind, False, guest_reclaim.expected(vm))
        mb = max(mb, math.ceil(share * mem_pool.basis(vm.mem)))
    return min(vm.mem, mb)


def _parallel(vms: list[VMInfo], operation: Callable[[VMInfo], object]) -> None:
    results = mem_snapshot_qmp.run_parallel(vms, operation)
    if any(results.values()):
        raise mem_snapshot_qmp.SnapshotQmpError(
            {
                name: str(error)
                for name, error in results.items()
                if error is not None
            }
        )


def template_id(key: dict[str, Any]) -> str:
    return hashlib.sha256(json.dumps(key, sort_keys=True).encode()).hexdigest()


@dataclass(frozen=True)
class Layout:
    mdts: int
    osts: int
    disk_size: int


def _grow_disks(vm: VMInfo) -> None:
    # The guest drops a disk's old size when the device tells it.
    for n in range(1, len(vm.disk_paths()) + 1):
        mem_snapshot_qmp.default_qmp(
            vm, "block_resize", {"device": f"disk{n}", "size": vm.disk_size}
        )


@dataclass
class Template:
    path: Path
    sources: list[VMInfo]
    budgets: list[int]
    seconds: float
    key: dict[str, Any]
    cluster: ClusterInfo | None = None
    references: int = 0
    measured: bool = False

    @property
    def working_mb(self) -> int:
        return sum(self.budgets)

    @classmethod
    def load(cls, path: Path) -> Template:
        saved = json.loads((path / MANIFEST).read_text())
        cluster = ClusterInfo(**saved["cluster"]) if saved["cluster"] else None
        if cluster:
            # Apart, as an older ltvm's ClusterInfo does not take it.
            cluster.ram = saved.get("cluster_ram", False)
        budgets = saved["budgets"]
        with contextlib.suppress(OSError, TypeError, ValueError):
            measured = json.loads((path / _BUDGETS).read_text())
            if len(measured) == len(budgets) and all(
                isinstance(mb, int) and 0 < mb <= vm["mem"]
                for mb, vm in zip(measured, saved["sources"], strict=True)
            ):
                budgets = measured
        return cls(
            path,
            [
                VMInfo(
                    **{
                        **vm,
                        "backend_state": whpx_state.State(),
                        "nics": [NicSpec(**n) for n in vm["nics"]],
                    }
                )
                for vm in saved["sources"]
            ],
            budgets,
            saved["seconds"],
            saved["key"],
            cluster,
        )

    def measure_workers(self, vms: list[VMInfo]) -> None:
        for i, vm in enumerate(vms):
            # On macOS the pages a fork still shares with its template are
            # file cache, so it holds almost nothing until its suite has
            # run a while: the template's budget stands.
            held = None if is_macos() else mem_packing.pss_mb(vm.pid)
            if held and not vm.shared_ram:
                # The first measured worker is mounted and idle. Allow it
                # to double its working set as the suite faults in pages.
                vm.fork_mb = min(vm.mem, 2 * held)
                vm._update_fields({"FORK_MB": str(vm.fork_mb)})
                self.budgets[i] = vm.fork_mb
        self.measured = True
        with contextlib.suppress(OSError):
            atomic_write(self.path / _BUDGETS, json.dumps(self.budgets) + "\n")

    def _worker(
        self,
        source: VMInfo,
        name: str,
        owner: str,
        link: Path | None,
        budget: int,
        layout: Layout | None = None,
    ) -> VMInfo:
        disk = (self.path / source.name / ROOT).stat()
        mac = bytes([2]) + os.urandom(5)
        if layout is not None:
            spare = len(source.disk_paths()) - layout.mdts - layout.osts
            if spare < 0 or layout.disk_size < source.disk_size:
                raise ValueError(f"{source.name} cannot hold {layout}")
            source = replace(
                source,
                mdt_disks=layout.mdts,
                ost_disks=layout.osts,
                spare_disks=spare,
                disk_size=layout.disk_size,
            )
        return replace(
            source,
            name=name,
            pid=0,
            ssh_port=0,
            command_port=0,
            owner_id=owner,
            creation_id="",
            # The saved RDMA device has GIDs of eth0's address.
            mac=source.mac if link or source.shared_ram else mac.hex(":"),
            image_id=f"{disk.st_size}:{disk.st_mtime_ns}",
            created=int(time.time()),
            last_boot=0,
            pin_cpus="",
            l3_cpus="",
            no_ksm="--no-ksm" in self.key.get("create", []),
            fork_ram=str(self.path / source.name / RAM),
            fork_mb=budget,
            fork_network=str(link) if link else "",
            fork_hostname=source.name if link else "",
        )

    def launch(
        self,
        name: str,
        owner: str,
        wait: int,
        *,
        layout: Layout | None = None,
        waits: dict[str, float] | None = None,
        stages: dict[str, float] | None = None,
    ) -> list[VMInfo]:
        """*layout* gives a fork of an unmounted template its own targets,
        on the first of the template's disks.  *waits* and *stages* get the
        seconds spent waiting, by reason, and in each step."""
        waits = {} if waits is None else waits
        stages = {} if stages is None else stages
        for source in self.sources:
            _check_layout(source)
        with contextlib.ExitStack() as stack:
            cluster = self.cluster
            shared = any(src.shared_ram for src in self.sources)
            # The device state the forks load has the offloads negotiated.
            vnet_hdr = fork_net.has_vnet_hdr(Path(self.sources[0].fork_network))
            link = (
                stack.enter_context(
                    fork_net.network(shared=shared, vnet_hdr=vnet_hdr)
                )
                if cluster
                else None
            )
            names = {
                src.name: name + src.name.removeprefix(cluster.name)
                if cluster
                else name
                for src in self.sources
            }
            vms = [
                self._worker(src, names[src.name], owner, link, budget, layout)
                for src, budget in zip(self.sources, self.budgets, strict=True)
            ]
            for vm in vms:
                if vm.disks_from:
                    vm.disks_from = names[vm.disks_from]
            record = (
                replace(
                    cluster,
                    name=name,
                    owner_id=owner,
                    nodes=[
                        {
                            **node,
                            **{
                                key: names[node[key]]
                                for key in ("name", "failover_for")
                                if key in node
                            },
                        }
                        for node in cluster.nodes
                    ],
                )
                if cluster
                else None
            )

            with _ip_alloc_lock():
                if record is not None and record.path.exists():
                    raise FileExistsError(f"cluster {name} already exists")
                for vm in vms:
                    if (
                        vm.info_path.exists()
                        or vm.overlay_path.exists()
                        or any(p.exists() for p in vm.disk_paths())
                    ):
                        raise FileExistsError(
                            f"VM artifacts already exist for {vm.name}"
                        )
                # An ordinary worker is claimed by its deploy, which a
                # fork does not have.
                argv = [a for cmd in self.key.get("deploy", []) for a in cmd]
                tree = (
                    argv[argv.index("--lustre-tree") + 1]
                    if "--lustre-tree" in argv
                    else None
                )
                for vm in vms:
                    vm_claim.auto_claim(vm.name, tree, owner=owner)
                # The usual destroy path finds any partially created disks.
                if record is not None:
                    record.save()
                for vm in vms:
                    vm.save()

            def overlays(vm: VMInfo) -> None:
                backing = Path(vm.fork_ram).parent
                _overlay(vm.overlay_path, backing / ROOT, "qcow2")
                for i, disk in enumerate(vm.disk_paths(), 1):
                    if vm.share_disks:
                        # Formatted disks hold a few MiB each.
                        _copy_disk(backing / _disk(i), disk, reflink="auto")
                        disk.chmod(0o644)
                    else:
                        _overlay(disk, backing / _disk(i), "raw")

            ram = {
                vm.name: stack.enter_context(memory_file(vm))
                for vm in vms
                if _fills_ram(vm)
            }

            with _timed(stages, "overlays"):
                _parallel(vms, overlays)
            _restore(
                vms,
                {v.name: Path(v.fork_ram).parent for v in vms},
                ram,
                wait,
                waits,
                stages,
                grow=[
                    vm
                    for vm, src in zip(vms, self.sources, strict=True)
                    if layout is not None and vm.disk_size != src.disk_size
                ],
            )
            return vms


def _restore(
    vms: list[VMInfo],
    sources: dict[str, Path],
    ram: dict[str, Path],
    wait: int,
    waits: dict[str, float],
    stages: dict[str, float],
    *,
    grow: list[VMInfo] | None = None,
) -> None:
    def load(vm: VMInfo) -> None:
        if _fills_ram(vm):
            # Once it was admitted, and before anything uses it.
            _copy_disk(Path(vm.fork_ram), ram[vm.name], reflink="never")
        _ignore_shared(vm)
        mem_snapshot_qmp.load_ram(
            vm,
            sources[vm.name] / STATE,
            mapped_ram=False,
            timeout=_TIMEOUT,
            alive=lambda: qemu_run.is_running(vm),
        )

    for vm in vms:
        # Only small reported ranges of private RAM split it much.
        if (
            not vm.shared_ram
            and guest_reclaim.REPORTING_ORDER in guest_reclaim.kernel_args(vm)
        ):
            host_map_count.warn_fork(vm.mem)
    with _timed(stages, "launch"):
        vm_launch.launch_together(
            vms, wait_seconds=wait, incoming=True, waits=waits, ram=ram
        )
    stages["launch"] -= sum(waits.values())
    with _timed(stages, "load"):
        _parallel(vms, load)
        mem_snapshot_qmp.resume_all(vms)
    for vm in grow or []:
        _grow_disks(vm)
    with _timed(stages, "identify"):
        _parallel(vms, _identify)


def _fills_ram(vm: VMInfo) -> bool:
    """Whether *vm*'s RAM is a copy of its template's file that ltvm makes.
    On macOS shared RAM is in the saved state (qemu_run._fork_ram_backend)."""
    return vm.shared_ram and not is_macos()


@contextlib.contextmanager
def memory_file(vm: VMInfo) -> Iterator[Path]:
    """An empty memory file for *vm*'s RAM.  QEMU opens it by this path and
    keeps it, so nothing is left behind when the VM ends."""
    # Some Python builds have no os.memfd_create.
    libc = ctypes.CDLL(None, use_errno=True)
    fd = libc.memfd_create(f"ltvm-{vm.name}".encode(), MFD_CLOEXEC)
    if fd < 0:
        raise OSError(ctypes.get_errno(), "memfd_create failed")
    # Once `sudo ltvm` goes on as its user, the kernel would keep that
    # user's QEMU and cp from this process's files in /proc.
    libc.prctl(PR_SET_DUMPABLE, 1, 0, 0, 0)
    try:
        os.ftruncate(fd, vm.mem << 20)
        yield Path(f"/proc/{os.getpid()}/fd/{fd}")
    finally:
        os.close(fd)


@contextlib.contextmanager
def _timed(stages: dict[str, float], stage: str) -> Iterator[None]:
    started = time.monotonic()
    yield
    stages[stage] = time.monotonic() - started


def _overlay(path: Path, backing: Path, fmt: str) -> None:
    _qemu_img(
        "create", "-q", "-f", "qcow2", "-F", fmt, "-b", str(backing), str(path)
    )


def check_mounts(vms: list[VMInfo], env: list[str]) -> dict[str, str]:
    exports: dict[str, str] = {}

    def check(vm: VMInfo) -> None:
        exports[vm.name] = suite_run.check_inherited_mount(vm, env)

    _parallel(vms, check)
    return exports


def _save_devices(vm: VMInfo, directory: Path) -> None:
    _ignore_shared(vm)
    mem_snapshot_qmp.save_ram(
        vm, directory / STATE, mapped_ram=False, timeout=_TIMEOUT
    )


def freeze_node(vm: VMInfo, source: Path, ram: Path) -> None:
    """Keep what fork_nodes() starts *vm* and its like from in the directory
    *source*.  It booted with its RAM in *ram*, and its QEMU ends."""
    _quiesce(vm)
    mem_snapshot_qmp.pause_all([vm])
    _save_devices(vm, source)
    qemu_run.kill_qemu(vm)
    # Only now has QEMU closed the root and RAM files.  The VM keeps its own:
    # a create that is killed here must leave one that can boot.
    _copy_disk(vm.overlay_path, source / ROOT, reflink="auto")
    # Most of the RAM is zero, which takes no room in the copy.
    _copy_disk(ram, source / RAM, reflink="never")


def fork_nodes(groups: dict[Path, list[VMInfo]], wait: int) -> None:
    """Start the VMs of *groups*, each from what freeze_node() kept in the
    directory of its group."""
    source = {vm.name: d for d, vms in groups.items() for vm in vms}
    vms = [vm for group in groups.values() for vm in group]

    def copy(vm: VMInfo) -> None:
        _copy_disk(source[vm.name] / ROOT, vm.overlay_path, reflink="auto")

    _parallel(vms, copy)
    ram = {name: d / RAM for name, d in source.items()}
    _restore(vms, source, ram, wait, {}, {})
    _parallel(vms, lambda vm: _ignore_shared(vm, False))


def freeze(
    vms: list[VMInfo],
    partial: Path,
    final: Path,
    key: dict[str, Any],
    mount_base: str,
    started: float,
    cluster: ClusterInfo | None,
    boot_args: dict[str, str],
    *,
    cancelled: Callable[[], bool] | None = None,
) -> Template:
    def check_cancelled() -> None:
        if cancelled is not None and cancelled():
            raise InterruptedError("fork preparation cancelled")

    def quiesce(vm: VMInfo) -> None:
        boot_args[vm.name] = _quiesce(vm)

    published = quiescing = False
    try:
        for vm in vms:
            _check_layout(vm)
        check_cancelled()
        quiescing = True
        _parallel(vms, quiesce)
        check_cancelled()
        mem_snapshot_qmp.pause_all(vms)
        # A fork with shared RAM has a copy of it that KSM cannot merge.
        budgets = [
            vm.mem if vm.shared_ram else _budget(vm, len(vms)) for vm in vms
        ]

        def save(vm: VMInfo) -> None:
            _save_devices(vm, partial / vm.name)

        _parallel(vms, save)
        check_cancelled()
        bases = {
            image: f"base{i}.ext4"
            for i, image in enumerate(dict.fromkeys(vm.image for vm in vms), 1)
        }
        for image, base in bases.items():
            check_cancelled()
            _freeze_base(image, partial / base)

        def disks(vm: VMInfo) -> None:
            check_cancelled()
            _freeze_disks(vm, partial / vm.name, final / bases[vm.image])

        _parallel(vms, disks)
        elapsed = round(time.monotonic() - started, 3)
        manifest = {
            "key": key,
            "boot_args": boot_args,
            # A fork starts with timewarp off: what makes it decides.  Its
            # guest is asked for the last deploy's settings: an older ltvm
            # reads this file too, to see which images and templates are in
            # use, and takes no field that it does not know.
            "sources": [
                {
                    k: v
                    for k, v in asdict(vm).items()
                    if k not in ("timewarp", "lustre", "resumes")
                }
                for vm in vms
            ],
            "budgets": budgets,
            "cluster": {k: v for k, v in cluster.record().items() if k != "ram"}
            if cluster
            else None,
            "cluster_ram": bool(cluster and cluster.ram),
            "mount_base": mount_base,
            "seconds": elapsed,
            "files": sorted(
                str(p.relative_to(partial))
                for p in partial.rglob("*")
                if p.is_file()
            ),
        }
        (partial / MANIFEST).write_text(json.dumps(manifest, indent=2) + "\n")
        (partial / MANIFEST).chmod(0o400)
        check_cancelled()
        partial.rename(final)
        published = True
        # The cache write lock covers publication until the source RAM is closed.
        _parallel(vms, qemu_run.kill_qemu)
        _parallel(vms, lambda vm: free_zeros(final / vm.name / RAM))
    except BaseException:
        try:
            if quiescing:
                running = [vm for vm in vms if qemu_run.is_running(vm)]
                try:
                    mem_snapshot_qmp.resume_all(running)
                finally:
                    _parallel(running, _unquiesce)
        except (OSError, RuntimeError) as error:
            print(f"could not resume the fork source: {error}", file=sys.stderr)
        finally:
            shutil.rmtree(final if published else partial, ignore_errors=True)
        raise
    return Template(final, vms, budgets, elapsed, key, cluster)
