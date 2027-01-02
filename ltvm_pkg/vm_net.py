"""Networking, DNS, and SSH registry management."""

from __future__ import annotations

import hashlib
import logging
import os
import signal
import socket
import subprocess
import sys
import tempfile
import time
from collections.abc import Iterable, Iterator, Sequence
from contextlib import contextmanager, suppress
from contextvars import ContextVar
from pathlib import Path
from typing import IO, TYPE_CHECKING, Any

from . import bridge_addresses, guest_commands, rootless, vm_state
from .lockfiles import lock_file
from .nic_allocation import alloc_vm_addresses as alloc_vm_addresses
from .nic_allocation import nic_network_problem as nic_network_problem
from .priv import atomic_write as _priv_atomic_write
from .priv import ensure_dir as _ensure_dir
from .priv import sudo_ready, sudo_run
from .processes import die, is_running, run
from .vm_state import (
    MARKER,
    ROOT_PASSWORD,
    VM_DIR,
    VMInfo,
    VMNotFound,
    accel_for,
    subnet_for_nic,
)

log = logging.getLogger(__name__)

_IP_LOCK_PATH = VM_DIR / ".ip-alloc.lock"
_HOSTS_LOCK_PATH = VM_DIR / ".hosts.lock"

# Host /etc/hosts path -- module-level so tests can monkey-patch a
# tmp file instead of the real system file.  All readers/writers in
# this package import HOSTS_FILE rather than hard-coding the literal.
HOSTS_FILE = Path("/etc/hosts")

# Shell for a guest whose image has no /etc/hosts, or an empty one:
# write targets/common/hosts there.
GUEST_HOSTS_DEFAULT_SCRIPT = (
    "[ -s /etc/hosts ] || printf '%s\\n' "
    "'127.0.0.1\tlocalhost' "
    "'::1\tlocalhost ip6-localhost ip6-loopback' "
    "'ff02::1\tip6-allnodes' "
    "'ff02::2\tip6-allrouters' > /etc/hosts"
)

# Shared SSH client options for all sshpass-driven ssh/scp calls.
# Kept here so call sites can't diverge (one was omitting
# UserKnownHostsFile=/dev/null, silently polluting known_hosts on
# every deploy).
SSH_OPTS = [
    "-o",
    "StrictHostKeyChecking=no",
    "-o",
    "UserKnownHostsFile=/dev/null",
    "-o",
    "LogLevel=ERROR",
]

if TYPE_CHECKING:
    from . import fast_copy


# Fails a dead guest's ssh in 30s, so a command's own timeout only has
# to bound a command that is still running.
SSH_KEEPALIVE_OPTS = [
    "-o",
    "ServerAliveInterval=10",
    "-o",
    "ServerAliveCountMax=3",
]


_DEPLOY_CONTROL: ContextVar[tuple[str, str] | None] = ContextVar(
    "deploy_control", default=None
)


@contextmanager
def fork_source_ssh(vm: VMInfo) -> Iterator[None]:
    """Share SSH authentication across the deploy of a disposable source."""
    if not vm.fork_ram or vm.fork_mb:
        yield
        return
    with tempfile.TemporaryDirectory(prefix="ltvm-ssh-", dir="/tmp") as tmp:
        endpoint, opts = ssh_endpoint(vm.ssh_host)
        control = str(Path(tmp) / "ssh")
        token = _DEPLOY_CONTROL.set((vm.ssh_host, control))
        try:
            yield
        finally:
            _DEPLOY_CONTROL.reset(token)
            if Path(control).exists():
                with suppress(OSError, subprocess.TimeoutExpired):
                    subprocess.run(
                        [
                            "ssh",
                            *opts,
                            "-S",
                            control,
                            "-O",
                            "exit",
                            f"root@{endpoint}",
                        ],
                        timeout=2,
                        capture_output=True,
                    )


def sshpass_argv() -> list[str]:
    """The ``sshpass`` prefix of an ssh or scp command line.

    The password goes through the environment (``-e``), never argv:
    argv is what ``ps`` shows and what a TimeoutExpired or
    CalledProcessError prints, and agents put those in transcripts and
    bug reports.
    """
    os.environ["SSHPASS"] = ROOT_PASSWORD
    return ["sshpass", "-e"]


def ssh_endpoint(host: str) -> tuple[str, list[str]]:
    """The address and ssh options that reach a VM's ssh_host.

    A fork is a forward on this host with a pinned key.  A cluster node
    on another host, IP~HOST (remote_host.join), is reached through HOST.
    """
    if not host.startswith("ltvm-fork/"):
        from . import remote_host

        ip, via = remote_host.split(host)
        return ip, SSH_OPTS + remote_host.proxy_opts(via) if via else SSH_OPTS
    control = _DEPLOY_CONTROL.get()
    vm = VMInfo.load(host.removeprefix("ltvm-fork/"))
    if not vm.fork_ram or not 0 < vm.ssh_port < 65536:
        raise ValueError(f"{vm.name} has no fork SSH endpoint")
    opts = [
        "-F",
        "/dev/null",
        "-o",
        f"Port={vm.ssh_port}",
        "-o",
        f"HostKeyAlias={vm.name}",
    ]
    if vm.fork_mb:
        opts += [
            "-o",
            "StrictHostKeyChecking=yes",
            "-o",
            f"UserKnownHostsFile={vm.fork_key_path}",
            "-o",
            "GlobalKnownHostsFile=/dev/null",
            "-o",
            "HostKeyAlgorithms=ssh-ed25519",
        ]
    if control is not None and control[0] == host:
        opts += [
            "-o",
            "ControlMaster=auto",
            "-o",
            f"ControlPath={control[1]}",
            "-o",
            "ControlPersist=30",
        ]
    return "127.0.0.1", opts + SSH_OPTS


def sshpass_ssh_argv(
    ip: str,
    command: str,
    *,
    extra_opts: list[str] | None = None,
) -> list[str]:
    """argv for `sshpass ssh [opts] -- root@<ip> <command>`.

    *ip* is anything ssh_endpoint() resolves: a VM's ssh_host.
    """
    ip, opts = ssh_endpoint(ip)
    opts = opts + (extra_opts or [])
    return [
        *sshpass_argv(),
        "ssh",
        *opts,
        # Or ssh takes a command that starts with "-" as options of its own.
        "--",
        f"root@{ip}",
        command,
    ]


# What the connection to a guest's command agent may take, each of connecting
# and its first word.  After that ssh gets to try, and to say what is wrong.
_AGENT_TIMEOUT = 2.0


def _agent_address(host: str) -> tuple[str, int, str] | None:
    """The address of the agent of guest_commands.py in the VM with the
    ssh_host *host*, and the ssh host key that the guest has to have, or ""
    for any.  None if there cannot be one: for a node on another host, whose
    agent answers to that host only."""
    from . import remote_host

    if not host.startswith("ltvm-fork/"):
        ip, via = remote_host.split(host)
        return None if via else (ip, guest_commands.PORT, "")
    try:
        vm = VMInfo.load(host.removeprefix("ltvm-fork/"))
        # The port may be another fork's by now, which ssh would notice too.
        key = vm.fork_key_path.read_text().split()[2] if vm.fork_mb else ""
    except (OSError, VMNotFound):
        return None
    return ("127.0.0.1", vm.command_port, key) if vm.command_port else None


def agent_connection(
    host: str, timeout: float = _AGENT_TIMEOUT
) -> socket.socket | None:
    """A connection for one command to the agent in a VM, or None: one made
    by an older ltvm has none until its next start, and then ssh will do."""
    where = _agent_address(host)
    if where is None:
        return None
    return guest_commands.connect(*where, min(_AGENT_TIMEOUT, timeout))


def command_argv(
    host: str, command: str | None, *, extra_opts: list[str] | None = None
) -> list[str]:
    """argv of a process that runs *command* on a VM, as sshpass_ssh_argv()
    has it but without an ssh login where the VM's agent answers.  Without
    a command it is for rsync -e, which adds the host and the command."""
    where, conn = _agent_address(host), agent_connection(host)
    if where is not None and conn is not None:
        conn.close()
        ip, port, key = where
        argv = [sys.executable, "-I", "-S", guest_commands.__file__]
        # It looks at the key again: the port may change hands meanwhile.
        argv += [ip, str(port), key or "-"]
        return argv if command is None else [*argv, f"root@{ip}", command]
    argv = sshpass_ssh_argv(host, command or "", extra_opts=extra_opts)
    return argv if command is not None else argv[:-3]


def sshpass_scp_argv(
    src: str,
    dst: str,
    *,
    extra_opts: list[str] | None = None,
) -> list[str]:
    """argv for `sshpass scp [opts] <src> <dst>`.

    Either src or dst may be a `root@host:/path` remote spec; scp
    figures out the direction itself.
    """
    if src.startswith("root@") and dst.startswith("root@"):
        raise ValueError("scp copies to or from one VM, not between two")
    remote = src if src.startswith("root@") else dst
    host, sep, path = remote.partition(":")
    ip, opts = ssh_endpoint(host.removeprefix("root@"))
    if host.startswith("root@") and sep:
        target = f"root@{ip}:{path}"
        src, dst = (target, dst) if remote == src else (src, target)
    opts = opts + (extra_opts or [])
    return [
        *sshpass_argv(),
        "scp",
        *opts,
        src,
        dst,
    ]


@contextmanager
def _ip_alloc_lock() -> Iterator[None]:
    """Exclusive file lock serialising IP allocation across concurrent creates."""
    _ensure_dir(_IP_LOCK_PATH.parent)
    with lock_file(_IP_LOCK_PATH):
        yield


@contextmanager
def _hosts_lock() -> Iterator[None]:
    """Exclusive file lock serialising /etc/hosts and ~/.ssh/config edits.

    `cmd_cluster_create` spawns N parallel `sudo ltvm create` subprocesses,
    each of which calls register_ssh_name(); without this lock the unsynchronised
    read-modify-write on /etc/hosts silently drops entries.
    """
    _ensure_dir(_HOSTS_LOCK_PATH.parent)
    with lock_file(_HOSTS_LOCK_PATH):
        yield


def _atomic_write(path: Path, content: str) -> None:
    """Write *content* to *path* atomically.

    Thin wrapper over ``priv.atomic_write`` that preserves the
    target's existing mode when the file already exists, falling
    back to 0o644.  Sudo-elevates the write when the parent dir
    isn't user-writable (e.g. /etc/hosts).
    """
    mode = 0o644
    try:
        mode = path.stat().st_mode & 0o777
    except FileNotFoundError:
        pass
    _priv_atomic_write(path, content, mode=mode)


def _chown_to_real_user(path: Path) -> None:
    """Chown *path* to ``SUDO_USER`` when running under sudo.

    Every write into ``~/.ssh/`` from ltvm goes through tempfile +
    rename as root, so without this the user's own dotfiles end up
    root-owned and unreadable to their normal-shell ssh -- which then
    falls through to password auth and "Permission denied".  Callers
    in register/unregister and any future writer should run this
    after each atomic write.
    """
    sudo_user = os.environ.get("SUDO_USER")
    if not sudo_user or sudo_user == "root":
        return
    import pwd as _pwd

    try:
        pw = _pwd.getpwnam(sudo_user)
    except KeyError:
        return
    try:
        os.chown(path, pw.pw_uid, pw.pw_gid)
    except OSError:
        pass


def tap_for_name(name: str) -> str:
    suffix = name
    if len(suffix) > 11:
        suffix = hashlib.md5(name.encode()).hexdigest()[:11]
    return f"tap-{suffix}"


def extra_tap_for_name(name: str, idx: int) -> str:
    """Return the TAP device name for extra NIC ``idx`` (1-based).

    The mgmt NIC (idx 0, eth0) lives at ``tap_for_name(name)``; extra
    NICs use ``tap_for_name(name) + "-<idx>"`` so that prefix-matching
    against ``tap-<vm>`` finds all of a VM's TAPs (used in cmd_doctor
    for orphan detection).  The Linux interface-name limit is 15 chars
    including the NUL, so we hash-compress the name portion if the
    combined name would overflow -- same fallback as ``tap_for_name``
    uses for long VM names on its own.
    """
    if idx < 1:
        raise ValueError(f"extra NIC index must be >= 1, got {idx}")
    base = tap_for_name(name)
    suffix = f"-{idx}"
    if len(base) + len(suffix) <= 15:
        return base + suffix
    # base is already at its 15-char limit; re-hash with the index
    # folded in so the combined ifname fits.
    h = hashlib.md5(f"{name}|{idx}".encode()).hexdigest()
    return f"tap-{h[: 11 - len(suffix)]}{suffix}"


def taps_for_vm(name: str, extra_nics: int) -> set[str]:
    """Every TAP ifname a VM with *extra_nics* extra NICs will own."""
    taps = {tap_for_name(name)}
    for idx in range(1, extra_nics + 1):
        taps.add(extra_tap_for_name(name, idx))
    return taps


def check_tap_collision(name: str, extra_nics: int) -> None:
    """Refuse a VM whose TAP names would collide with an existing VM's.

    ``extra_tap_for_name(n, i)`` is ``tap_for_name(n) + "-<i>"``, which
    is character-for-character ``tap_for_name(f"{n}-{i}")``.  So
    "co2-mds" with two extra NICs and a VM literally named "co2-mds-2"
    both claim ``tap-co2-mds-2`` -- and the project's own co<N>-<role>
    convention makes numbered suffixes ordinary.  Nothing detected
    this: whoever started second ran ``ip link del`` on the other's
    live TAP, then recreated it, and the two QEMUs fought over one
    device (the loser's TUNSETIFF fails EBUSY).  kill_qemu and
    cmd_doctor's orphan sweep deleted the wrong VM's TAP for the same
    reason.

    Checked at create time so the readable ``tap-<name>-<idx>`` scheme
    (which cmd_doctor prefix-matches to find a VM's TAPs) can stay.
    """
    mine = taps_for_vm(name, extra_nics)
    for other in VMInfo.all_names():
        if other == name:
            continue
        try:
            vm = VMInfo.load(other)
        except (VMNotFound, ValueError):
            continue
        if vm.fork_ram:
            continue
        theirs = taps_for_vm(other, len(vm.nics))
        clash = mine & theirs
        if clash:
            die(
                f"VM name {name!r} would collide with existing VM "
                f"{other!r} on TAP device(s) {', '.join(sorted(clash))}.\n"
                f"  Both map to the same host interface name, so "
                f"starting one would tear down the other's network.\n"
                f"  Pick a different name (avoid a '-<digit>' suffix "
                f"that matches another VM's extra-NIC index)."
            )


def mac_for_name(name: str) -> str:
    # Every VM directory of a host shares one bridge.
    if VM_DIR != bridge_addresses.HOST_STATE:
        name = f"{VM_DIR}|{name}"
    h = hashlib.md5(name.encode()).hexdigest()
    return f"AA:FC:00:{h[0:2]}:{h[2:4]}:{h[4:6]}"


def extra_mac_for_name(name: str, idx: int) -> str:
    """Return a deterministic MAC for extra NIC ``idx`` (1-based).

    Keys on ``(name, idx)`` so each extra NIC has a distinct MAC that
    doesn't collide with the mgmt NIC (idx 0, ``mac_for_name``) or
    with any other VM's NICs.  Uses the same AA:FC:00 locally-administered
    prefix as the mgmt NIC.
    """
    if idx < 1:
        raise ValueError(f"extra NIC index must be >= 1, got {idx}")
    h = hashlib.md5(f"{name}|nic{idx}".encode()).hexdigest()
    return f"AA:FC:00:{h[0:2]}:{h[2:4]}:{h[4:6]}"


def _net_of(ip: str) -> str:
    """Return the /24 prefix an address belongs to ('a.b.c.d' -> 'a.b.c')."""
    return ip.rsplit(".", 1)[0]


def _used_ips_by_net(exclude_name: str) -> dict[str, set[str]]:
    """Return the in-use addresses of every VM, bucketed by their /24.

    Scans both the primary mgmt IP (``VMInfo.ip``) and any per-extra-NIC
    IPs (``VMInfo.nic_ips``).  Uniqueness is per-network: extras now live
    on a network of their own, so the same host octet on mgmt and on the
    extra network is legal and must not read as a collision.  Each
    address is filed under its own prefix, which also files the extras of
    a pre-fix VM (allocated from the mgmt /24) under mgmt, where they
    really are.
    """
    used: dict[str, set[str]] = {}
    for n in VMInfo.all_names():
        if n == exclude_name:
            continue
        try:
            vm = VMInfo.load(n)
        except VMNotFound:
            continue
        except ValueError as e:
            # VMInfo.load deliberately fails loud on a corrupt int
            # field (see TestVMInfoLoadCorruption) -- but that must
            # stay scoped to the damaged VM.  This walk feeds every
            # `ltvm create`, so letting it out would mean one
            # truncated .info file makes IP allocation, and therefore
            # VM creation, impossible host-wide.  Skip the casualty
            # and keep its address out of the free pool by warning.
            log.warning(
                "skipping corrupt VM state for %r during IP scan: %s", n, e
            )
            continue
        if vm.fork_ram:
            continue
        for ip in [vm.ip, *vm.nic_ips]:
            if ip:
                used.setdefault(_net_of(ip), set()).add(ip)
    return used


def _validate_explicit_ip(ip: str) -> None:
    """Reject a --ip that isn't a host address on the VM subnet.

    Unvalidated, the value goes straight onto QEMU's kernel cmdline as
    ``fc_ip=<value>`` and into /etc/hosts as ``<value>\t<name>``, so
    ``ltvm create foo --ip banana`` produced a VM that never got an
    address and an /etc/hosts line that resolved a name to garbage.
    """
    import ipaddress

    try:
        addr = ipaddress.IPv4Address(ip)
    except ipaddress.AddressValueError:
        die(f"--ip {ip!r} is not a valid IPv4 address")
    # Read the mgmt prefix at call time, not from the import-time
    # snapshot: --ip pins the mgmt NIC, and subnet_for_nic(0) is the
    # one place that says which /24 that is.
    mgmt = subnet_for_nic(0)
    net = ipaddress.IPv4Network(f"{mgmt}.0/24")
    if addr not in net:
        die(f"--ip {ip} is outside the VM subnet {net}")
    if ip == f"{mgmt}.1":
        die(f"--ip {ip} is the bridge gateway address")
    if addr == net.network_address or addr == net.broadcast_address:
        die(f"--ip {ip} is a network/broadcast address")


def _candidates(name: str, subnet: str) -> Iterator[str]:
    """Every address *name* may get in *subnet*, in order of preference.

    From a starting octet that is the name's own, so that a VM created
    again gets the same address when it is free."""
    first = int(hashlib.md5(name.encode()).hexdigest()[:4], 16)
    for delta in range(244):
        yield f"{subnet}.{(first + delta) % 244 + 10}"


def macs_for_name(name: str, count: int) -> frozenset[str]:
    """The MACs of a VM *name* with *count* NICs, which were those of an
    earlier VM of the name too: the host's neighbor table still has them
    after a destroy, and an address with one of them is free for this VM."""
    extra = (extra_mac_for_name(name, idx) for idx in range(1, count))
    return frozenset(mac.lower() for mac in (mac_for_name(name), *extra))


def probe_addresses(
    name: str,
    count: int,
    explicit_ip: str | None,
    private_nics: tuple[int, ...] = (),
) -> None:
    """Look whether the addresses are free that alloc_ip() will take,
    unless another create gets there first."""
    used = _used_ips_by_net(name)
    addresses = [
        next(
            (
                ip
                for ip in _candidates(name, subnet_for_nic(idx))
                if ip not in used.get(subnet_for_nic(idx), set())
            ),
            "",
        )
        if idx or not explicit_ip
        else explicit_ip
        for idx in range(count)
        if idx not in private_nics
    ]
    bridge_addresses.probe(addresses, macs_for_name(name, count))


@contextmanager
def alloc_ip(
    name: str,
    count: int = 1,
    explicit_ip: str | None = None,
    *,
    private_nics: tuple[int, ...] = (),
) -> Iterator[list[str]]:
    """Context manager that allocates *count* unique IPs for *name* under
    an exclusive lock held until the ``with`` block exits.

    Returns a list of IPs of length *count*.  Element 0 is the mgmt IP
    (eth0); remaining elements are for extra NICs (eth1, eth2, ...).

    Element *i* comes from ``subnet_for_nic(i)``: mgmt from the mgmt
    /24, every extra NIC from the shared extra /24.  Uniqueness is
    checked within a network only, so the mgmt NIC and the first extra
    normally share a host octet (the scan is seeded from the same
    per-name hash on both networks), while two extras of one VM -- on
    one network -- always get different ones.

    ``explicit_ip`` (optional) pins the mgmt IP; extras are still
    auto-allocated.  Pass None to auto-allocate all IPs.

    Usage::

        with alloc_ip(name, count=1 + len(extras)) as ips:
            vm = VMInfo(..., ip=ips[0], nic_ips=ips[1:], ...)
            vm.save()   # lock released after this block
    """
    if count < 1:
        raise ValueError(f"alloc_ip count must be >= 1, got {count}")
    probe_addresses(name, count, explicit_ip, private_nics)
    info = vm_state.SOCKETS / f"{name}.info"
    with (
        _ip_alloc_lock(),
        bridge_addresses.reserve(info, macs_for_name(name, count)) as bridge,
    ):
        used = _used_ips_by_net(name)
        ips: list[str] = []
        if explicit_ip:
            _validate_explicit_ip(explicit_ip)
            if explicit_ip in used.get(
                _net_of(explicit_ip), set()
            ) or not bridge.take(explicit_ip):
                die(f"IP {explicit_ip} already used by another VM")
            ips.append(explicit_ip)
            used.setdefault(_net_of(explicit_ip), set()).add(explicit_ip)

        for idx in range(len(ips), count):
            subnet = subnet_for_nic(idx)
            taken = used.setdefault(subnet, set())
            for ip in _candidates(name, subnet):
                if ip not in taken and (idx in private_nics or bridge.take(ip)):
                    ips.append(ip)
                    taken.add(ip)
                    break
            else:
                die(f"No free IP addresses available in {subnet}.0/24")
        yield ips


def reload_dns() -> None:
    """SIGHUP ltvm's dnsmasq to re-read /etc/hosts.

    Linux runs ltvm-dnsmasq.service on the qemu-bridge interface; macOS
    runs its own dnsmasq under launchd bound to the socket_vmnet gateway
    IP so guests can resolve each other by name (their resolv.conf
    points at fc_gw, where nothing else is listening).  Both pick up
    new /etc/hosts entries on SIGHUP -- only the pidfile differs.

    A Linux host an older ltvm set up still serves the bridge from the
    host's own dnsmasq.service until `ltvm install --network` moves it,
    so that one is signalled there.  Otherwise no other dnsmasq is: the
    host may run its own, or libvirt's, for other things.
    """
    from .host_setup import (
        DNSMASQ_PID_PATH,
        LEGACY_DNSMASQ_CONF,
        LTVM_DNSMASQ_PID,
        is_macos,
    )

    pid_paths: list[Path]
    if is_macos():
        pid_paths, use_pgrep = [DNSMASQ_PID_PATH], True
    elif LTVM_DNSMASQ_PID.exists() or not LEGACY_DNSMASQ_CONF.exists():
        pid_paths, use_pgrep = [LTVM_DNSMASQ_PID], False
    else:
        pid_paths = [Path("/run/dnsmasq.pid"), Path("/run/dnsmasq/dnsmasq.pid")]
        use_pgrep = True
    pid: int | None = None
    pid_err: str | None = None
    for pid_path in pid_paths:
        if not pid_path.exists():
            continue
        try:
            pid = int(pid_path.read_text().strip())
            break
        except (ValueError, OSError) as e:
            pid_err = f"read {pid_path}: {e}"
    if pid is None:
        tried = ", ".join(str(p) for p in pid_paths)
        if not use_pgrep:
            raise RuntimeError(
                f"failed to reload dnsmasq: pidfile {tried} unusable "
                f"({pid_err or 'missing'}) -- is ltvm-dnsmasq running?"
            )
        r = run(["pgrep", "-x", "dnsmasq"])
        if r.returncode == 0 and r.stdout.strip():
            pid = int(r.stdout.strip().splitlines()[0])
        else:
            raise RuntimeError(
                "failed to reload dnsmasq: "
                f"pidfile {tried} unusable ({pid_err or 'missing'}) "
                f"and pgrep -x dnsmasq returned rc={r.returncode}"
            )
    # dnsmasq runs as root, so signalling it from an unprivileged user
    # gets EPERM.  Try the cheap path first; fall back to ``sudo kill``.
    try:
        os.kill(pid, signal.SIGHUP)
        return
    except PermissionError:
        pass
    except OSError as e:
        raise RuntimeError(
            f"failed to reload dnsmasq: kill SIGHUP {pid}: {e}"
        ) from e
    r = sudo_run(["kill", "-HUP", str(pid)], check=False, quiet=True)
    if r.returncode != 0:
        raise RuntimeError(
            f"failed to reload dnsmasq: sudo kill SIGHUP {pid} "
            f"rc={r.returncode}: {(r.stderr or '').strip()}"
        )


# ── SSH name / key management ────────────────────────────


def _real_user_ssh_dir() -> tuple[str, Path]:
    """Return (username, ~/.ssh) for the human invoking ltvm.

    Three cases:
      * Plain ``ltvm`` as user X -> (X, ~X/.ssh).  The common path
        once the privilege model lets every command run as the user.
      * ``sudo ltvm`` from user X -> (X, ~X/.ssh) via SUDO_USER, so
        the user's own ssh config / known_hosts get the entries.
      * Truly running as root with no SUDO_USER -> ('root', /root/.ssh).
    """
    real_user = os.environ.get("SUDO_USER")
    if not real_user:
        import getpass

        real_user = getpass.getuser()
    if real_user == "root":
        return real_user, Path("/root/.ssh")
    return real_user, Path(f"~{real_user}").expanduser() / ".ssh"


def _may_edit_etc_hosts() -> bool:
    """Can /etc/hosts be rewritten without asking for a password?

    _atomic_write renames a tempfile into the file's directory, so a
    user who owns /etc/hosts but not /etc still needs sudo.
    """
    return os.access(HOSTS_FILE.parent, os.W_OK) or sudo_ready()


def register_ssh_name(name: str, ip: str) -> None:
    """Add DNS and ~/.ssh/config entries for a VM.

    On a shared host dnsmasq takes the name from ``hosts.d``; /etc/hosts
    is updated as well when that needs no password prompt.
    """
    with _hosts_lock():
        _register_ssh_name_locked(name, ip)


def _register_ssh_name_locked(name: str, ip: str) -> None:
    shared = rootless.hosts_dir_writable()
    published = False
    if shared:
        try:
            rootless.write_hosts_entry(name, ip, MARKER)
            published = True
        except OSError as e:
            log.warning(
                "could not publish %s in %s: %s", name, rootless.HOSTS_DIR, e
            )
    if not shared or _may_edit_etc_hosts():
        # dnsmasq watches hosts.d: a name published there needs no reload.
        _register_etc_hosts(name, ip, reload=not published)
    _register_ssh_config(name, ip)


def _register_etc_hosts(name: str, ip: str, *, reload: bool = True) -> None:
    hosts = HOSTS_FILE
    marker_line = f"{MARKER}:{name}"

    # /etc/hosts — always replace any existing entry for this name so the
    # write is idempotent.  The _hosts_lock above serialises read-modify-write
    # against concurrent register/unregister calls (notably from parallel
    # `sudo ltvm create` subprocesses spawned by `ltvm cluster create`).
    hosts_text = hosts.read_text() if hosts.exists() else ""
    new_entry = f"{ip}\t{name} {marker_line}\n"
    # Strip only lines whose marker matches EXACTLY (anchored to
    # end-of-line).  A plain substring check would strip lines for
    # sibling-named VMs: "# qemu-vm:co1" is a substring of
    # "# qemu-vm:co1-single", so registering/unregistering co1 would
    # silently corrupt the co1-single entry.
    filtered = [
        ln
        for ln in hosts_text.splitlines(keepends=True)
        if not ln.rstrip("\n").endswith(marker_line)
    ]
    # A hand-edited /etc/hosts often has no trailing newline on its
    # last line; keepends preserves that, so appending would splice
    # our entry onto it ("10.0.0.1 foo192.168.100.42\tco1 # ...") and
    # break both names at once -- and leave a marker that is no longer
    # at end-of-line, so unregister could never remove it again.
    if filtered and not filtered[-1].endswith("\n"):
        filtered[-1] += "\n"
    _atomic_write(hosts, "".join(filtered) + new_entry)
    if not reload:
        return
    # Registration must not stop here either, for the same reason
    # unregister_vm doesn't (below).  reload_dns() raises when dnsmasq
    # is not running -- as on an EL host an older ltvm set up, after a
    # reboot: it started the host's dnsmasq without enabling it.  The
    # VM by this point has booted, answered SSH and been written to
    # /etc/hosts; raising here reached cmd_create's `except
    # BaseException`, which rolled the working VM back and re-raised.
    # A stale DNS cache is not worth a destroyed VM: the host resolves
    # the VM through /etc/hosts regardless, and `ltvm install --verify`
    # reports dnsmasq.
    try:
        reload_dns()
    except RuntimeError as e:
        log.warning(
            "could not reload dnsmasq after registering %s: %s -- "
            "guest-to-guest name resolution may be stale until dnsmasq "
            "is running again",
            name,
            e,
        )


def _register_ssh_config(name: str, ip: str) -> None:
    marker_line = f"{MARKER}:{name}"
    # ~/.ssh/config — read existing content, strip any old block for this
    # host, then append the (possibly updated) block atomically.
    real_user, ssh_dir = _real_user_ssh_dir()
    ssh_dir.mkdir(parents=True, exist_ok=True)
    ssh_cfg = ssh_dir / "config"
    cfg_text = ssh_cfg.read_text() if ssh_cfg.exists() else ""

    host_line = f"Host {name} {marker_line}"
    block = (
        f"\n{host_line}\n"
        f"\tHostName {ip}\n"
        f"\tUser root\n"
        f"\tStrictHostKeyChecking no\n"
        f"\tUserKnownHostsFile /dev/null\n"
        f"\tLogLevel ERROR\n"
        f"\tServerAliveInterval 5\n"
        f"\tServerAliveCountMax 3\n"
        f"\tConnectTimeout 5\n"
    )
    # Always strip any old block for this host before appending, so that
    # IP changes (e.g. destroy + recreate with --ip) are picked up.
    stripped_lines: list[str] = []
    skip = False
    for line in cfg_text.splitlines():
        if host_line in line:
            skip = True
            if stripped_lines and stripped_lines[-1] == "":
                stripped_lines.pop()
            continue
        if skip:
            if line.startswith("\t") or line == "":
                continue
            skip = False
        stripped_lines.append(line)
    cfg_text = "\n".join(stripped_lines) + ("\n" if stripped_lines else "")
    _atomic_write(ssh_cfg, cfg_text + block)
    ssh_cfg.chmod(0o600)
    _chown_to_real_user(ssh_cfg)


def unregister_ssh_name(name: str, own_ip: str | None = None) -> None:
    """Remove /etc/hosts and ~/.ssh/config entries for a VM.

    With *own_ip*, only those for that address: a VM of the same name in
    another VM directory may have replaced them with its own.
    """
    with _hosts_lock():
        _unregister_ssh_name_locked(name, own_ip)


def _unregister_ssh_name_locked(name: str, own_ip: str | None = None) -> None:
    marker = f"{MARKER}:{name}"

    # Capture the IP from /etc/hosts BEFORE we strip the entry, so we
    # can also nuke the matching ~/.ssh/known_hosts records.  Without
    # that, the next `ltvm create <samename>` boots a VM with a fresh
    # SSH host key and the user's ssh hits "WARNING: REMOTE HOST
    # IDENTIFICATION HAS CHANGED" instead of just connecting.
    hosts = HOSTS_FILE
    shared = rootless.hosts_dir_writable()
    ip: str | None = rootless.read_hosts_ip(name) if shared else None
    unpublished = False
    if shared and own_ip in (None, ip):
        try:
            rootless.remove_hosts_entry(name)
            unpublished = True
        except PermissionError:
            # Another user's entry in the sticky hosts.d.
            unpublished = (
                sudo_run(
                    ["rm", "-f", str(rootless.hosts_file(name))],
                    check=False,
                    quiet=True,
                ).returncode
                == 0
            )
        except OSError as e:
            log.warning(
                "could not remove %s from %s: %s", name, rootless.HOSTS_DIR, e
            )
    if own_ip is not None:
        ip = own_ip
    elif ip is None and hosts.exists():
        for line in hosts.read_text().splitlines():
            stripped = line.rstrip("\r\n")
            if stripped.endswith(marker):
                parts = stripped.split()
                if parts:
                    ip = parts[0]
                break

    # /etc/hosts (atomic write to avoid races with parallel destroys).
    # Anchor the marker match to end-of-line: see the prefix-collision
    # comment in _register_ssh_name_locked above.
    hosts_text = hosts.read_text() if hosts.exists() else ""
    lines = [
        line
        for line in hosts_text.splitlines(keepends=True)
        if not line.rstrip("\r\n").endswith(marker)
        or (own_ip is not None and line.split()[0] != own_ip)
    ]
    stale = "".join(lines) != hosts_text
    if stale and shared and not _may_edit_etc_hosts():
        log.warning(
            "left %s in %s: removing it needs root "
            "(`ltvm doctor --fix` as a sudoer)",
            name,
            hosts,
        )
    elif stale and unpublished:
        _atomic_write(hosts, "".join(lines))
    elif stale:
        _atomic_write(hosts, "".join(lines))
        # Teardown must not stop here.  reload_dns() raises when
        # dnsmasq isn't running (e.g. host rebooted without it coming
        # back), and cmd_destroy calls us from a `finally` *after* the
        # disks and .info are already gone -- so a raise here strands
        # the ~/.ssh/config block and known_hosts entries forever and
        # reports a destroy that mostly succeeded as a traceback.  A
        # stale DNS cache is the least of the caller's problems.
        try:
            reload_dns()
        except RuntimeError as e:
            log.warning(
                "could not reload dnsmasq after removing %s: %s", name, e
            )

    # ~/.ssh/config -- remove block.  Same root-owns-the-file footgun
    # as register, so we chown back to the real user after writing.
    _, ssh_dir = _real_user_ssh_dir()
    ssh_cfg = ssh_dir / "config"
    if ssh_cfg.exists():
        lines = ssh_cfg.read_text().splitlines()
        out: list[str] = []
        skip = False
        for line, following in zip(lines, [*lines[1:], ""]):
            if f"Host {name} {marker}" in line and (
                own_ip is None or following.split() == ["HostName", own_ip]
            ):
                skip = True
                if out and out[-1] == "":
                    out.pop()
                continue
            if skip:
                if line.startswith("\t") or line == "":
                    continue
                skip = False
            out.append(line)
        _atomic_write(ssh_cfg, "\n".join(out) + "\n")
        _chown_to_real_user(ssh_cfg)

    # ~/.ssh/known_hosts -- drop entries by name AND by ip so a
    # recreate doesn't trip the "host key changed" guard.  ssh-keygen
    # handles the file format (hashed-host entries, comments, etc.)
    # and is a no-op if the file doesn't exist.
    known = ssh_dir / "known_hosts"
    if known.exists():
        for target in (name, ip):
            if not target:
                continue
            try:
                subprocess.run(
                    ["ssh-keygen", "-q", "-R", target, "-f", str(known)],
                    check=False,
                    capture_output=True,
                )
            except OSError:
                pass
        _chown_to_real_user(known)
        backup = known.with_name(known.name + ".old")
        if backup.exists():
            _chown_to_real_user(backup)


# Shell that adds the keys on stdin, one on each line, to root's
# authorized_keys unless the file has them already: create, start and
# snapshot restore all call deploy_ssh_key on a guest that may keep the
# file.
ADD_KEY_COMMAND = (
    "mkdir -p ~/.ssh && chmod 700 ~/.ssh && "
    "f=~/.ssh/authorized_keys && touch $f && "
    'if [ -n "$(tail -c1 $f)" ]; then echo >> $f; fi && '
    'while IFS= read -r k; do [ -z "$k" ] || grep -qxF -- "$k" $f || '
    "printf '%s\\n' \"$k\" >> $f || exit 1; done && chmod 600 $f"
)


def add_root_keys(ip: str, keys: Iterable[str]) -> str:
    """Let *keys* log in as root on a VM: why it failed, or ""."""
    # Over stdin, so that no character in a key's comment can break the
    # shell quoting.
    text = "".join(f"{key}\n" for key in keys)
    try:
        r = run_ssh(ip, ADD_KEY_COMMAND, stdin=text)
    except subprocess.TimeoutExpired:
        return f"timed out for {ip}"
    # A full disk or a read-only remount fails the write, and would leave
    # a VM that looks provisioned and has no key.
    if r.returncode != 0:
        err = (r.stderr or r.stdout or "").strip()
        return f"failed on {ip} (rc={r.returncode}): {err}"
    return ""


def deploy_ssh_key(ip: str) -> None:
    """Copy the invoking user's SSH public key to the VM."""
    _, ssh_dir = _real_user_ssh_dir()
    pubkey = None
    for f in sorted(ssh_dir.glob("id_*.pub")):
        pubkey = f
        break
    if not pubkey:
        return
    problem = add_root_keys(ip, pubkey.read_text().splitlines())
    if problem:
        die(f"SSH key deployment {problem}")


# ssh's messages for a connection that never reached the login, so the
# remote command did not run and running it again is safe.  A guest
# just booted, or one of several booting at once, can be slow to send
# its banner inside ConnectTimeout.
_SSH_NOT_CONNECTED = (
    "during banner exchange",
    "kex_exchange_identification",
    "ssh: connect to host",
)
# Waits before each retry of a connection that never got in.
SSH_CONNECT_RETRY_DELAYS = (2, 5, 10)


# Open connections that run_ssh uses in place of a login, by ssh_host
# (fast_copy.session).
SESSIONS: dict[str, fast_copy.GuestSession] = {}


def open_session(host: str) -> fast_copy.GuestSession | None:
    """The connection open to *host*, if it still works."""
    session = SESSIONS.get(host)
    return None if session is None or session.lost() else session


def ssh_never_connected(returncode: int, stderr: str | None) -> bool:
    """True when ssh failed before the remote command could start."""
    return (
        returncode == 255
        and isinstance(stderr, str)
        and any(m in stderr for m in _SSH_NOT_CONNECTED)
    )


def run_ssh(
    ip: str,
    command: str,
    timeout: float = 120,
    *,
    stdin: str | int | None = None,
    stream: IO[str] | None = None,
    retry_connect: bool = True,
    extra_opts: Sequence[str] = (),
    start_new_session: bool = False,
    login: bool = False,
) -> subprocess.CompletedProcess:
    """Run a command on a VM with timeout, and *stdin* as its standard
    input: text, or 0 for our own.

    The VM's agent runs it where there is one, in a few ms
    (guest_commands.py).  Otherwise, or with *login*, which is for finding
    out whether ssh works, an ssh login does, which takes 0.1 s or more.
    What is said here of ssh goes for both.

    Output is captured unless *stream* is given: the remote stdout then
    goes to *stream* and its stderr to ours as it is written, and the
    result has only what ssh itself had to say, as ``stderr``.  That is
    for a long remote command whose progress is the point, such as
    llmount.sh: captured, its output would arrive all at once when it
    finished.

    A run whose connection never got in is retried, with
    SSH_CONNECT_RETRY_DELAYS between the tries, unless *retry_connect*
    is False: a probe that must give up on a dead node at once.

    *extra_opts* win over the limits here on a login and on a dead guest:
    ssh takes the first of each option.
    """
    if (
        stream is None
        and not isinstance(stdin, int)
        and (session := open_session(ip)) is not None
    ):
        return session.run(command, timeout, stdin=stdin)
    if not login and (conn := agent_connection(ip, timeout)) is not None:
        return _run_by_agent(conn, ip, command, timeout, stdin, stream)
    # Any bytes the guest prints must do, as they do in an open session.
    how: dict[str, Any] = {"timeout": timeout, "errors": "replace"}
    if isinstance(stdin, str):
        how["input"] = stdin
    if start_new_session:
        how["start_new_session"] = True
    opts = [*extra_opts, "-o", "ConnectTimeout=5", *SSH_KEEPALIVE_OPTS]

    def once() -> subprocess.CompletedProcess:
        if stream is None:
            return run(sshpass_ssh_argv(ip, command, extra_opts=opts), **how)
        # Our own buffered output has to land before the child's.
        sys.stdout.flush()
        sys.stderr.flush()
        # The guest's stderr is not captured, so ssh's own messages go
        # to a file: they say whether it got in.
        with tempfile.NamedTemporaryFile("r", errors="replace") as said:
            argv = sshpass_ssh_argv(
                ip, command, extra_opts=[*opts, "-E", said.name]
            )
            r = run(argv, **how, capture_output=False, stdout=stream)
            r.stderr = said.read() or None
        return r

    try:
        r = once()
        for delay in SSH_CONNECT_RETRY_DELAYS if retry_connect else ():
            if not ssh_never_connected(r.returncode, r.stderr):
                break
            print(
                f"ssh {ip}: {_one_line(r.stderr)}; retrying in {delay}s",
                file=sys.stderr,
            )
            time.sleep(delay)
            r = once()
    except subprocess.TimeoutExpired as e:
        raise SshTimeout(ip, command, e.timeout, e.output, e.stderr) from None
    if stream is not None and r.stderr:
        print(r.stderr, end="", file=sys.stderr)
    return r


def _run_by_agent(
    conn: socket.socket,
    ip: str,
    command: str,
    timeout: float,
    stdin: str | int | None,
    stream: IO[str] | None,
) -> subprocess.CompletedProcess:
    """run_ssh(), with the same results, over a connection to the agent."""
    out: int | bytearray = bytearray()
    err: int | bytearray = bytearray()
    if stream is not None:
        sys.stdout.flush()
        sys.stderr.flush()
        out, err = stream.fileno(), sys.stderr.fileno()
    lost = ""
    try:
        rc = guest_commands.run(
            conn,
            command,
            stdin=stdin if isinstance(stdin, int) else (stdin or "").encode(),
            stdout=out,
            stderr=err,
            timeout=timeout,
        )
    except guest_commands.TimedOut:
        raise SshTimeout(
            ip, command, timeout, _bytes(out), _bytes(err)
        ) from None
    except guest_commands.Lost:
        rc = 255
        lost = f"Connection to {ip} closed by remote host.\n"
    except BrokenPipeError:
        # Whoever read our output has gone, and would end ssh as well.
        rc = 128 + signal.SIGPIPE
    if stream is None:
        return subprocess.CompletedProcess(
            command, rc, _text(out), _text(err) + lost
        )
    if lost:
        print(lost, end="", file=sys.stderr)
    return subprocess.CompletedProcess(command, rc, None, lost or None)


def _bytes(captured: int | bytearray) -> bytes | None:
    return None if isinstance(captured, int) else bytes(captured)


def _text(captured: int | bytearray) -> str:
    """As subprocess makes it: any bytes will do, and lines end in \\n."""
    text = (_bytes(captured) or b"").decode(errors="replace")
    return text.replace("\r\n", "\n").replace("\r", "\n")


class SshFailed(RuntimeError):
    """ssh reached no shell on the node."""

    def __init__(self, ip: str, r: subprocess.CompletedProcess[str]) -> None:
        why = (r.stderr or "").strip() or f"rc={r.returncode}"
        super().__init__(f"ssh root@{ip}: {why}")


class SshTimeout(subprocess.TimeoutExpired):
    """run_ssh's TimeoutExpired, which names the remote command only.

    The full argv is dozens of ssh options, and callers print the
    exception as it is.
    """

    def __init__(
        self,
        ip: str,
        command: str,
        timeout: float,
        output: str | bytes | None = None,
        stderr: str | bytes | None = None,
    ) -> None:
        shown = " ".join(command.split())
        if len(shown) > 100:
            shown = shown[:97] + "..."
        super().__init__(
            f"ssh root@{ip} {shown}", timeout, output=output, stderr=stderr
        )

    def __str__(self) -> str:
        return f"`{self.cmd}` timed out after {self.timeout:g}s"


def provision_vm_ssh(
    vm: VMInfo,
    timeout: int = 30,
    *,
    register_before_wait: bool = False,
) -> None:
    """Run the standard post-launch SSH provisioning sequence.

    1. wait_for_ssh
    2. register_ssh_name (/etc/hosts + ~/.ssh/config)
    3. install_agent
    4. deploy_ssh_key (invoking user's pubkey)

    `register_before_wait` flips the first two steps: cmd_start wants
    /etc/hosts populated even if wait_for_ssh times out, so the user
    can `ssh root@<name>` to diagnose a stalled boot.
    """
    if vm.fork_ram:
        wait_for_ssh(vm.ssh_host, timeout, vm=vm)
        install_agent(vm.ssh_host)
        return
    if register_before_wait:
        register_ssh_name(vm.name, vm.ip)
        wait_for_ssh(vm.ip, timeout, vm=vm)
    else:
        wait_for_ssh(vm.ip, timeout, vm=vm)
        register_ssh_name(vm.name, vm.ip)
    install_agent(vm.ip)
    deploy_ssh_key(vm.ip)


def install_agent(host: str) -> None:
    """Put the agent of guest_commands.py into a VM that has none or an
    older one.  Commands go over ssh where that fails."""
    conn = agent_connection(host)
    if conn is not None:
        conn.close()
        return
    path = guest_commands.PROGRAM + ".new"
    try:
        r = run_ssh(
            host,
            f"mkdir -p {os.path.dirname(path)} && cat > {path} && "
            # The shell would run the last command in its own place, and
            # its environment is what --install reads.
            f"python3 -I -S {path} --install $$ || exit 1",
            stdin=Path(guest_commands.__file__).read_text(),
            timeout=30,
            retry_connect=False,
            login=True,
        )
        if r.returncode:
            log.debug("%s: no command agent: %s", host, _one_line(r.stderr))
    except subprocess.TimeoutExpired as e:
        log.debug("%s: no command agent: %s", host, e)


# ssh stops before connecting with these, so waiting cannot help.
# "Load key" and "no such identity" are not here: ssh carries on to
# password auth after printing them.
_SSH_PERMANENT_ERRORS = (
    "Bad owner or permissions on",
    "Bad configuration option",
    "bad configuration options",
    "Can't open user config file",
    "Too many authentication failures",
)

# sshpass exits 3 when it cannot set up the pty it drives ssh through.
_SSHPASS_PERMANENT_ERRORS = ("pseudo terminal",)


def ssh_permanent_failure(returncode: int, stderr: str) -> bool:
    """True when an ssh probe failed for a reason retrying cannot fix.

    Boot-time failures (connection refused or timed out, no route,
    kex_exchange_identification, connection closed or reset, permission
    denied) all return False.
    """
    if returncode == 255:
        return any(e in stderr for e in _SSH_PERMANENT_ERRORS)
    if returncode == 3:
        return any(e in stderr for e in _SSHPASS_PERMANENT_ERRORS)
    return False


def _one_line(text: str) -> str:
    return "; ".join(ln.strip() for ln in text.splitlines() if ln.strip())


def ssh_client_config_error(host: str) -> str | None:
    """Why ssh cannot parse its client config for *host*, or None.

    `ssh -G` reads the config the way a connection would and stops
    before connecting, so a broken config shows up without a VM.
    """
    try:
        r = subprocess.run(
            ["ssh", "-G", *SSH_OPTS, f"root@{host}"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=10,
        )
    except FileNotFoundError:
        return "ssh is not installed"
    except subprocess.TimeoutExpired:
        return "`ssh -G` did not finish in 10s"
    if r.returncode == 0:
        return None
    return _one_line(r.stderr or "") or f"`ssh -G` exited {r.returncode}"


# A guest whose console is still printing at the deadline is booting
# slowly, not stuck: wait on, up to this many times the budget.
SSH_WAIT_STRETCH = 5
# How recently the console must have grown to count as still booting.
_CONSOLE_QUIET_SECONDS = 60


def ssh_wait_cap(max_wait: int) -> int:
    """The longest wait_for_ssh waits, given a VM whose console moves."""
    return max_wait * SSH_WAIT_STRETCH


# An emulated (TCG) guest boots several times slower, and can be quiet
# on its console for minutes: Debian's kdump-tools rebuilds its
# initramfs at boot.
TCG_SSH_WAIT_FACTOR = 5


def emulated(arch: str) -> bool:
    """True when QEMU runs an *arch* guest under TCG, not KVM or HVF."""
    return accel_for(arch) == "tcg"


def ssh_wait_budget(max_wait: int, arch: str) -> int:
    """*max_wait*, scaled for an emulated guest unless LTVM_SSH_TIMEOUT
    was set explicitly."""
    if "LTVM_SSH_TIMEOUT" not in os.environ and emulated(arch):
        return max_wait * TCG_SSH_WAIT_FACTOR
    return max_wait


# Kernel arguments that set the console level themselves.  Without one
# the guest boots `quiet` (qemu_run's boot_args) until _seed_kdump_boot
# puts the kernel's own level back.
CONSOLE_LEVEL_ARGS = frozenset({"quiet", "debug", "loglevel"})


def sets_console_level(kernel_args: str) -> bool:
    """True when *kernel_args* choose the guest's console level."""
    names = {a.split("=", 1)[0] for a in kernel_args.split()}
    return bool(names & CONSOLE_LEVEL_ARGS)


def _quiet_boot_hint(vm: VMInfo | None) -> str:
    """For a boot that failed before ssh answered: what its console log
    lacks, and how to get it."""
    if vm is None or sets_console_level(vm.kernel_args):
        return ""
    return (
        "\n  the guest boots quiet, so its console log has panics, oopses "
        "and errors but not the kernel's boot messages; create it with "
        "--kernel-args loglevel=7 to see where a silent boot stops"
    )


def _console_size(vm: VMInfo | None) -> int:
    if vm is None:
        return -1
    try:
        return vm.log_path.stat().st_size
    except OSError:
        return -1


def wait_for_ssh(
    ip: str, max_wait: int = 30, *, vm: VMInfo | None = None
) -> None:
    """Wait for SSH to become available on a VM.

    `max_wait` is wall-clock seconds.  Each probe can take up to its
    own 5s connect timeout, so we track elapsed time explicitly rather
    than counting iterations -- the old "for _ in range(max_wait)"
    loop could actually wait up to 6*max_wait seconds while the error
    message claimed it gave up after `max_wait`.

    Given *vm*, a guest whose serial console grew in the last minute is
    still booting, so the wait goes on past `max_wait`, up to
    ssh_wait_cap(): on a loaded host a boot runs past two minutes and is
    fine, and failing it then made cluster create roll back every node.

    A FileNotFoundError here means sshpass/ssh aren't on PATH, which is
    a host-setup bug we want to surface immediately rather than masquerade
    as "SSH not ready".  So is an ssh that fails on this host before it
    connects (ssh_permanent_failure), and, given *vm*, a QEMU that has
    exited.  Otherwise the timeout error carries the last probe's stderr.
    """
    if vm is not None:
        max_wait = ssh_wait_budget(max_wait, vm.arch)
    # Announce the wait: this is the one step in create/start that can
    # take tens of seconds, and it is silent otherwise.  stderr, so
    # --json callers still get a clean stdout.
    more = ", longer while its console shows it booting" if vm else ""
    on = f"{vm.name} at {ip}" if vm else ip
    # Each line is one write, as several VMs are waited for in threads.
    print(
        f"waiting for ssh on {on} (up to {max_wait}s{more})...\n",
        end="",
        file=sys.stderr,
        flush=True,
    )
    start = time.monotonic()
    deadline = start + max_wait
    cap = start + ssh_wait_cap(max_wait)
    console = _console_size(vm)
    console_moved = start
    stretched = False
    last = ""
    while True:
        now = time.monotonic()
        if now >= deadline:
            if not (
                vm
                and now < cap
                and now - console_moved < _CONSOLE_QUIET_SECONDS
            ):
                break
            if not stretched:
                stretched = True
                print(
                    f"  {vm.name} is still booting (its console is moving); "
                    f"waiting up to {ssh_wait_cap(max_wait)}s\n",
                    end="",
                    file=sys.stderr,
                    flush=True,
                )
        probed = time.monotonic()
        # Slirp accepts the host connection while the guest is still
        # booting, so an early probe can otherwise wait for a banner.
        timeout = 1 if ip.startswith("ltvm-fork/") and probed - start < 5 else 5
        try:
            # retry_connect=False: this loop is the retry.  run_ssh's own
            # backoff (2+5+10s) slept through the moment sshd came up, on
            # every probe a booting guest refused.
            r = run_ssh(
                ip, "true", timeout=timeout, retry_connect=False, login=True
            )
            if r.returncode == 0:
                return
            err = _one_line(r.stderr or "")
            if ssh_permanent_failure(r.returncode, err):
                die(
                    f"ssh to {ip} fails on this host, not in the guest "
                    f"(rc={r.returncode}): {err}\n"
                    f"  fix the host's ssh setup; `ltvm doctor` checks "
                    f"the client config"
                )
            last = f"rc={r.returncode}: {err}" if err else f"rc={r.returncode}"
        except subprocess.TimeoutExpired:
            last = f"ssh probe timed out after {timeout}s"
        except FileNotFoundError as e:
            die(
                f"required command missing on host ({e}); is sshpass installed?"
            )
        if vm is not None and vm.pid > 0 and not is_running(vm):
            die(
                f"QEMU for {vm.name} exited while waiting for ssh on {ip}; "
                f"`ltvm vm console-log {vm.name}` shows why"
                f"{_quiet_boot_hint(vm)}"
            )
        size = _console_size(vm)
        if size != console:
            console, console_moved = size, time.monotonic()
        # Probe once a second, not a second after each probe: before the
        # guest answers ARP a probe takes 3s to fail ("No route to
        # host"), and a sleep on top of that only delays the next one.
        pause = 1 - (time.monotonic() - probed)
        if pause > 0:
            time.sleep(pause)
    elapsed = int(time.monotonic() - start)
    detail = f"; last ssh error: {last}" if last else ""
    die(
        f"SSH not ready after {elapsed}s on {on}{detail}\n"
        f"  if the guest is still booting, set LTVM_SSH_TIMEOUT to wait "
        f"longer{_quiet_boot_hint(vm)}"
    )
