"""Cluster nodes that run on another host (`cluster create --node-host`).

A node placed on another host is created, started, stopped and destroyed
by ltvm on that host, reached over ssh as the user running this ltvm.
This host keeps a copy of the node's record (vm_state.remote_dir()), in
which the node's IP is spelled ``IP~HOST``: every ssh, scp and tar stream
to that spelling goes through HOST (vm_net.ssh_target), so deploy, exec,
llmount and the rest reach the node as they reach a local one.

The two hosts' VM subnets are separate networks (both are usually
192.168.100.0/24), so the nodes talk to each other on a network they
share across hosts: for now the InfiniBand fabric of a passthrough NIC
(`--node-nic NODE=passthrough:BDF`), whose IPoIB interface gets an
address from --cluster-subnet.  /etc/hosts on every node names the
others by those addresses, and LNet runs o2ib on that device.
"""

from __future__ import annotations

import ipaddress
import os
import re
import shlex
import subprocess

# IP~HOST: a VM on HOST.  "~" appears in neither an IP nor an ssh
# destination we accept.
SEP = "~"

# user@host or host: what `--node-host` accepts, and what ends up in an
# ssh command line and a ProxyCommand, so nothing shell- or ssh-special.
_HOST_RE = re.compile(
    r"^(?:[A-Za-z_][A-Za-z0-9_.-]{0,31}@)?[A-Za-z0-9][A-Za-z0-9.-]{0,252}$"
)

SSH_HOST_OPTS = [
    "-o",
    "BatchMode=yes",
    "-o",
    "ConnectTimeout=10",
    "-o",
    "ServerAliveInterval=15",
    "-o",
    "ServerAliveCountMax=4",
]


class RemoteHostError(RuntimeError):
    """ltvm on a node's host failed, or the host could not be reached."""


def valid_host(host: str) -> bool:
    return bool(_HOST_RE.match(host or ""))


def check_host(host: str) -> str:
    if not valid_host(host):
        raise ValueError(
            f"{host!r} is not an ssh destination ltvm accepts "
            f"(host or user@host)"
        )
    return host


def join(ip: str, host: str) -> str:
    """The address ltvm records for a VM *ip* on *host*."""
    return f"{ip}{SEP}{check_host(host)}" if host else ip


def split(addr: object) -> tuple[str, str]:
    """(ip, host) of a recorded address; host is "" for a local VM.

    Anything but a str (a test's mock) is a local address, as it is.
    """
    if not isinstance(addr, str):
        return addr, ""  # type: ignore[return-value]
    ip, sep, host = addr.partition(SEP)
    return (ip, host) if sep else (addr, "")


def host_of(vm: object) -> str:
    """The host a VM record says it runs on, "" for this one."""
    host = getattr(vm, "remote_host", "")
    return host if isinstance(host, str) else ""


def is_remote(addr: str) -> bool:
    return SEP in (addr or "")


def as_user() -> list[str]:
    """Prefix running ssh as the user behind `sudo ltvm`.

    The other host trusts that user's ssh key, not root's.
    """
    user = os.environ.get("SUDO_USER", "")
    if os.geteuid() == 0 and user and user != "root" and _USER_RE.match(user):
        return ["sudo", "-n", "-H", "-u", user, "--"]
    return []


_USER_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_.-]{0,31}$")


def proxy_opts(host: str) -> list[str]:
    """ssh options that reach a VM on *host* through *host*.

    A ProxyCommand rather than ProxyJump so the hop to the host runs in
    BatchMode: sshpass answers the VM's password prompt, and must never
    see one from the host.
    """
    hop = shlex.join(
        [*as_user(), "ssh", *SSH_HOST_OPTS, "-W", "%h:%p", check_host(host)]
    )
    return ["-o", f"ProxyCommand={hop}"]


def via(addr: str) -> tuple[str, list[str]]:
    """(ip, extra ssh options) for a recorded VM address.

    For a tool that runs ssh itself (rsync -e): a node on another host
    is reached at its own IP through that host.
    """
    ip, host = split(addr)
    return ip, proxy_opts(host) if host else []


def host_ltvm_argv(
    host: str,
    args: list[str],
    *,
    sudo: bool = False,
    env: dict[str, str] | None = None,
) -> list[str]:
    """argv running `ltvm ARGS` on *host* over ssh.

    The remote command line is quoted here: ssh hands it to the remote
    shell.  With *sudo*, ltvm runs as root there (a passthrough NIC
    needs it), found on the user's PATH as root's PATH may not hold it.
    *env* is set for the remote ltvm.
    """
    pre = ["env", *(f"{k}={v}" for k, v in sorted((env or {}).items()))]
    if len(pre) == 1:
        pre = []
    for k in env or {}:
        if not re.match(r"^[A-Z_][A-Z0-9_]*$", k):
            raise ValueError(f"bad environment name {k!r}")
    if sudo:
        cmd = (
            "sudo -n "
            + shlex.join(pre)
            + ' "$(command -v ltvm)" '
            + shlex.join(args)
        )
    else:
        cmd = shlex.join([*pre, "ltvm", *args])
    return [*as_user(), "ssh", *SSH_HOST_OPTS, check_host(host), cmd]


def run_host_ltvm(
    host: str, args: list[str], *, sudo: bool = False, timeout: int = 600
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        host_ltvm_argv(host, args, sudo=sudo),
        capture_output=True,
        text=True,
        timeout=timeout,
    )


def fetch_record(host: str, name: str) -> str:
    """The text of VM *name*'s record on *host*."""
    r = run_host_ltvm(host, ["vm", "record", name], timeout=60)
    if r.returncode != 0:
        raise RemoteHostError(
            f"{host}: ltvm vm record {name}: "
            f"{(r.stderr or r.stdout).strip()[-500:]}"
        )
    return r.stdout


def mirror_record(host: str, name: str) -> None:
    """Copy VM *name*'s record from *host* into this host's remote dir."""
    from .vm_state import VMInfo, remote_dir

    text = fetch_record(host, name)
    vals = dict(line.split("=", 1) for line in text.splitlines() if "=" in line)
    if vals.get("NAME") != name or not vals.get("IP"):
        raise RemoteHostError(f"{host}: no usable record for {name}")
    ip, _ = split(vals["IP"])
    ipaddress.ip_address(ip)  # a record is data: refuse anything else
    remote_dir().mkdir(parents=True, exist_ok=True)
    path = remote_dir() / f"{name}.info"
    tmp = path.with_suffix(".tmp")
    tmp.write_text(text)
    tmp.replace(path)
    # Rewrite through VMInfo, so the copy holds IP~HOST and REMOTE_HOST
    # in the one format load() reads.
    vm = VMInfo.load(name)
    vm.ip = join(ip, host)
    vm.remote_host = host
    vm.pid = 0
    vm.save()


def drop_record(name: str) -> None:
    from .vm_state import remote_dir

    (remote_dir() / f"{name}.info").unlink(missing_ok=True)


# -- the cluster network ------------------------------------------------------
DEFAULT_CLUSTER_SUBNET = "10.199.0.0/24"


def cluster_addresses(names: list[str], subnet: str) -> dict[str, str]:
    """An address in *subnet* for every node, in node order, from .1."""
    net = ipaddress.ip_network(subnet, strict=True)
    if net.version != 4:
        raise ValueError(f"--cluster-subnet {subnet}: IPv4 only")
    hosts = net.hosts()
    out: dict[str, str] = {}
    for name in names:
        try:
            out[name] = str(next(hosts))
        except StopIteration:
            raise ValueError(
                f"--cluster-subnet {subnet} is too small for {len(names)} nodes"
            ) from None
    return out


def ib_subnet(subnet: str) -> str:
    """The InfiniBand subnet of a cluster that mixes fabrics.

    Ethernet is the network every node of such a cluster shares, and it
    takes --cluster-subnet; the nodes with a VF are on InfiniBand too,
    in the subnet of the same size right after it.
    """
    net = ipaddress.ip_network(subnet, strict=True)
    nxt = int(net.broadcast_address) + 1
    if nxt >= 2**32:
        raise ValueError(f"--cluster-subnet {subnet}: no subnet after it")
    return str(ipaddress.ip_network((nxt, net.prefixlen)))


def ipoib_script(addr: str, prefix: int) -> str:
    """link_script() for a node's passthrough InfiniBand VF."""
    return link_script(addr, prefix)


def _address_link(addr: str, prefix: int, mac: str, var: str) -> str:
    """Shell finding a node's link to the other hosts into $*var* and
    giving it *addr*.

    With *mac*, the link is the Ethernet NIC with that address (a
    tcp:lan= NIC); without, the IPoIB netdev of the first non-emulated
    RDMA device (not rxe*, not shmrdma*).  The address is set
    persistently through NetworkManager where the image has it, else for
    this boot with ip(8) plus an rc.local line.  Each link has its own
    connection and rc.local tag, so a node can have both.
    """
    a = shlex.quote(f"{addr}/{prefix}")
    if mac:
        m = shlex.quote(mac.lower())
        find = (
            f"{var}=; for n in /sys/class/net/*; do "
            f'[ "$(cat "$n/address" 2>/dev/null)" = {m} ] && '
            f'{var}=$(basename "$n") && break; done; '
            f'[ -n "${var}" ] || {{ echo "no NIC with MAC "{m} >&2; exit 3; }}; '
        )
        con_type, con = "ethernet", "ltvm-cluster"
    else:
        find = (
            f"{var}=; for d in /sys/class/infiniband/*; do "
            '[ -e "$d" ] || continue; b=$(basename "$d"); '
            'case "$b" in rxe*|shmrdma*) continue;; esac; '
            f'for n in "$d"/device/net/*; do [ -e "$n" ] && {var}=$(basename "$n") && break; done; '
            f'[ -n "${var}" ] && break; done; '
            f'[ -n "${var}" ] || {{ echo "no InfiniBand netdev" >&2; exit 3; }}; '
            "modprobe ib_ipoib 2>/dev/null || true; "
        )
        con_type, con = "infiniband", "ltvm-cluster-ib"
    dev = f'"${var}"'
    return (
        find
        + "if command -v nmcli >/dev/null && nmcli -t general status >/dev/null 2>&1; then "
        f'nmcli -t -f NAME con show | grep -qx "{con}" && '
        f"nmcli con delete {con} >/dev/null; "
        f"nmcli con add type {con_type} con-name {con} ifname {dev} "
        f"ipv4.method manual ipv4.addresses {a} ipv6.method disabled "
        "connection.autoconnect yes >/dev/null; "
        f"nmcli con up {con} >/dev/null; "
        "else "
        f"ip addr flush dev {dev}; ip addr add {a} dev {dev}; ip link set {dev} up; "
        "f=/etc/rc.d/rc.local; [ -e $f ] || f=/etc/rc.local; "
        f"sed -i '/# {con}$/d' $f; "
        f'echo "ip addr add {a} dev ${var}; ip link set ${var} up # {con}" >> $f; '
        "fi; "
    )


def link_script(
    addr: str,
    prefix: int,
    mac: str = "",
    ib_addr: str = "",
    lnet: tuple[str, ...] = (),
) -> str:
    """Shell run on a node: put its addresses on its links to the other
    hosts and run LNet there.

    *addr* goes on the Ethernet NIC with MAC *mac* (a tcp:lan= NIC), or
    without *mac* on the IPoIB netdev of its VF.  *ib_addr*, with *mac*,
    puts the node on InfiniBand too (a cluster that mixes fabrics).
    *lnet* names the nets LNet runs, of "o2ib" and "tcp"; by default the
    one its link carries.  Prints the netdevs.
    """
    script = "set -e; "
    # Each net LNet can run here, and the shell variable naming its netdev.
    nets: dict[str, str] = {}
    if mac:
        script += _address_link(addr, prefix, mac, "edev")
        nets["tcp"] = "edev"
        if ib_addr:
            script += _address_link(ib_addr, prefix, "", "idev")
            nets["o2ib"] = "idev"
    else:
        script += _address_link(addr, prefix, "", "idev")
        nets["o2ib"] = "idev"
    wanted = list(lnet) or list(nets)[:1]
    missing = [n for n in wanted if n not in nets]
    if missing:
        raise ValueError(
            f"LNet on {', '.join(missing)}: the node has no such link"
        )
    # o2ib first: a node's first net is the one its own NID is taken from.
    wanted.sort(key=lambda n: n != "o2ib")
    fmt = ",".join(f"{n}0(%s)" for n in wanted)
    args = " ".join(f'"${nets[n]}"' for n in wanted)
    devs = " ".join(f"${v}" for v in nets.values())
    return (
        script
        # LNet on the links: the nodes reach each other only there.  An
        # image's own emitter may predate passthrough NICs and write
        # nothing, and rc.local leaves an existing file alone.
        + f"printf 'options lnet networks=\"{fmt}\"\\n' {args} "
        "> /etc/modprobe.d/lnet.conf; "
        f'echo "{devs}"'
    )


# -- nodes on other hosts, as the cluster commands see them ------------------
def remote_nodes(names: list[str]) -> tuple[list[str], dict[str, list[str]]]:
    """Split VM *names* into this host's and, per host, other hosts'."""
    from .vm_state import VMInfo, VMNotFound

    local: list[str] = []
    by_host: dict[str, list[str]] = {}
    for name in names:
        try:
            host = host_of(VMInfo.load(name))
        except (VMNotFound, ValueError):
            host = ""
        if host:
            by_host.setdefault(host, []).append(name)
        else:
            local.append(name)
    return local, by_host


def needs_root(name: str) -> bool:
    """Does the VM's own host need root to run it (a passthrough NIC,
    or one on a host interface)?"""
    from .vm_state import VMInfo

    try:
        return any(n.needs_root for n in VMInfo.load(name).nics)
    except Exception:
        return False


def on_hosts(
    action: str, by_host: dict[str, list[str]], *extra: str
) -> list[str]:
    """Run `ltvm ACTION [EXTRA] NAME...` on each host for its nodes.

    Prints each host's output; returns the names whose host failed.
    """
    failed: list[str] = []
    for host, names in by_host.items():
        sudo = any(needs_root(n) for n in names)
        try:
            r = run_host_ltvm(
                host, [action, *extra, *names], sudo=sudo, timeout=1800
            )
        except subprocess.TimeoutExpired:
            failed += names
            continue
        out = (r.stdout + r.stderr).strip()
        for line in out.splitlines():
            print(f"  {host}: {line}")
        _LISTS.pop(host, None)
        if r.returncode != 0:
            failed += names
        elif action == "destroy":
            for name in names:
                drop_record(name)
    return failed


_LISTS: dict[str, tuple[float, list[dict] | None]] = {}
_LIST_TTL = 20.0


def _host_vms(host: str) -> list[dict] | None:
    """`ltvm list` on *host*, at most _LIST_TTL seconds old."""
    import json
    import time

    seen = _LISTS.get(host)
    if seen and time.monotonic() - seen[0] < _LIST_TTL:
        return seen[1]
    try:
        r = run_host_ltvm(host, ["list", "--json"], timeout=60)
        vms = json.loads(r.stdout).get("vms", []) if r.returncode == 0 else None
    except (subprocess.TimeoutExpired, ValueError):
        vms = None
    _LISTS[host] = (time.monotonic(), vms)
    return vms


def node_up(vm: object) -> bool:
    """Is this VM running: its QEMU here, or on its own host?"""
    host = host_of(vm)
    if host:
        return state(getattr(vm, "name", ""), host) == "up"
    from .qemu_run import is_running

    return is_running(vm)  # type: ignore[arg-type]


def state(name: str, host: str) -> str:
    """Whether VM *name* on *host* is "up", "down", "missing" or "unknown"."""
    vms = _host_vms(host)
    if vms is None:
        return "unknown"
    for vm in vms:
        if vm.get("name") == name:
            return "up" if vm.get("status") == "running" else "down"
    return "missing"
